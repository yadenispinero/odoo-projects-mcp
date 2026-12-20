from __future__ import annotations

import re
from typing import Any
import xmlrpc.client

import httpx

from .config import OdooInstance


class OdooApiError(RuntimeError):
    """An Odoo API call failed without leaking authentication details."""


class OdooUserError(OdooApiError):
    """An Odoo business-rule UserError with the original user-facing message."""

    def __init__(self, message: str, odoo_name: str = "odoo.exceptions.UserError"):
        super().__init__(message)
        self.odoo_name = odoo_name


class OdooAccessError(OdooApiError):
    """The Odoo user of the connection lacks the permission for an operation."""


# Odoo business-rule exceptions whose message is meant for the user. AccessError and
# AccessDenied also derive from UserError in Odoo, but stay permission errors here.
ODOO_USER_ERRORS = frozenset({
    "odoo.exceptions.UserError",
    "odoo.exceptions.ValidationError",
    "odoo.exceptions.MissingError",
    "odoo.exceptions.RedirectWarning",
    "odoo.exceptions.LockError",
})

# Odoo's XML-RPC fault codes for AccessError and AccessDenied.
XMLRPC_ACCESS_DENIED = 3
XMLRPC_ACCESS_ERROR = 4

_DENIED_MODEL = re.compile(r"\(([a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+)\)")
_ALLOWED_GROUP = re.compile(r"^\t- (.+)$", re.MULTILINE)


def _access_error(instance: str, model: str, method: str, odoo_message: Any) -> OdooAccessError:
    """Explain an Odoo AccessError.

    Odoo's own message may name users and records, so only the model's technical name and
    the groups that allow the operation are taken from it. Both are found by their format,
    because the text is translated to the Odoo user's language.
    """
    text = odoo_message if isinstance(odoo_message, str) else ""
    denied = _DENIED_MODEL.search(text)
    on_model = f" on {denied.group(1)}" if denied and denied.group(1) != model else ""
    groups = [group.strip() for group in _ALLOWED_GROUP.findall(text)]
    if groups:
        solution = (
            "Ask an Odoo administrator to add that user to one of the groups that allow it: "
            + "; ".join(groups) + "."
        )
    else:
        solution = (
            "Ask an Odoo administrator to check that user's groups, record rules, and allowed "
            "companies."
        )
    return OdooAccessError(
        f"ODOO_PERMISSION_DENIED: Odoo refused {model}.{method}{on_model} on instance {instance!r}. "
        "The MCP role allows this tool, but the Odoo user of this connection does not have the "
        f"required permission in Odoo. {solution} Changing MCP roles will not fix it."
    )


class OdooJson2:
    def __init__(self, instance: OdooInstance, client: httpx.AsyncClient | None = None,
                 company: str | None = None, enforce_company: bool = True):
        requested = company.strip() if isinstance(company, str) and company.strip() else None
        if instance.company and requested and requested != instance.company:
            raise OdooApiError(
                f"MCP_COMPANY_RESTRICTED: Connection {instance.name!r} is restricted to company "
                f"{instance.company!r} and cannot be used for {requested!r}. Omit company, or use "
                "a connection that allows that company."
            )
        self.instance = instance
        self.client = client or httpx.AsyncClient(timeout=20.0, follow_redirects=False)
        self._owns_client = client is None
        self._default_lang: str | None = None
        self._default_lang_loaded = False
        self.requested_company = requested or instance.company
        self._uid: int | None = None
        self.enforce_company = enforce_company
        self.company_id: int | None = None
        self._company_loaded = False
        self._company_loading = False

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    async def version(self) -> dict[str, Any]:
        if self.instance.api_type == "xmlrpc":
            result = await self._xmlrpc_request("/xmlrpc/2/common", "version", ())
            if not isinstance(result, dict):
                raise OdooApiError("Odoo returned an unexpected XML-RPC version response")
            return result
        try:
            response = await self.client.get(f"{self.instance.base_url}/web/version")
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OdooApiError("Could not read Odoo version endpoint") from exc

    async def test_credentials(self) -> None:
        """Check the configured credential/database with a minimal authenticated read."""
        result = await self.search_read("project.project", [], ["id"], 1)
        if not isinstance(result, list):
            raise OdooApiError("Odoo returned an unexpected credential-check response")

    async def accessible_companies(self) -> list[dict[str, Any]]:
        """Companies the Odoo user may work in, ignoring any restriction of the connection."""
        await self._get_default_lang()
        return await self.search_read(
            "res.company", self._company_domain(), ["id", "name"], 1000, "name asc, id asc"
        )

    async def user_login(self) -> str | None:
        """Login of the Odoo user behind the connection, when Odoo lets the user read it."""
        await self._get_default_lang()
        if self._uid is None:
            return self.instance.username
        try:
            return (await self.read("res.users", self._uid, ["login"])).get("login")
        except OdooApiError:
            return self.instance.username

    def _company_domain(self) -> list[Any]:
        # Odoo administrators can read every company, including those they may not work in.
        return [["user_ids", "in", [self._uid]]] if self._uid is not None else []

    async def call(self, model: str, method: str, payload: dict[str, Any]) -> Any:
        if not self.instance.api_key:
            raise OdooApiError("No API key is configured for this Odoo instance")
        payload = dict(payload)
        if (model, method) != ("res.users", "context_get"):
            lang = await self._get_default_lang()
            if self.enforce_company and not self._company_loading:
                await self._ensure_company()
            context = dict(payload.get("context") or {})
            if lang:
                context.setdefault("lang", lang)
            if self.company_id is not None:
                # Never let a tool-supplied context widen the company scope.
                context["allowed_company_ids"] = [self.company_id]
            if context:
                payload["context"] = context
        if self.instance.api_type == "xmlrpc":
            if not self.instance.database or not self.instance.username:
                raise OdooApiError("XML-RPC requires a database and username/login")
            return await self._xmlrpc_call(model, method, payload)
        return await self._json2_request(model, method, payload)

    async def _ensure_company(self) -> None:
        if self._company_loaded or self._company_loading:
            return
        self._company_loading = True
        try:
            domain = self._company_domain()
            if self.requested_company:
                domain = [["name", "=", self.requested_company], *domain]
            companies = await self.search_read(
                "res.company", domain, ["id", "name"], 1000, "name asc, id asc"
            )
            if self.requested_company:
                if len(companies) != 1:
                    raise OdooApiError(
                        f"Company {self.requested_company!r} is unavailable or ambiguous for this Odoo user"
                    )
                selected = companies[0]
            elif len(companies) == 1:
                selected = companies[0]
            elif not companies:
                raise OdooApiError("The Odoo user cannot access any company")
            else:
                choices = ", ".join(str(item.get("name", item.get("id"))) for item in companies)
                raise OdooApiError(
                    f"This Odoo user can access multiple companies ({choices}); pass company explicitly"
                )
            self.company_id = selected["id"]
            self._company_loaded = True
        finally:
            self._company_loading = False

    async def _get_default_lang(self) -> str | None:
        if self._default_lang_loaded:
            return self._default_lang
        try:
            if self.instance.api_type == "xmlrpc":
                uid = self._uid = await self._xmlrpc_authenticate()
                context = await self._xmlrpc_request(
                    "/xmlrpc/2/object", "execute_kw",
                    (self.instance.database, uid, self.instance.api_key,
                     "res.users", "context_get", [], {}),
                )
            else:
                context = await self._json2_request("res.users", "context_get", {})
            if isinstance(context, dict) and isinstance(context.get("lang"), str):
                self._default_lang = context["lang"]
            if isinstance(context, dict) and isinstance(context.get("uid"), int):
                self._uid = context["uid"]
            self._default_lang_loaded = True
            return self._default_lang
        except OdooApiError:
            raise
        except Exception as exc:
            raise OdooApiError("Could not read the Odoo user's default language") from exc

    async def _json2_request(self, model: str, method: str, payload: dict[str, Any]) -> Any:
        headers = {"Authorization": f"Bearer {self.instance.api_key}", "Content-Type": "application/json"}
        if self.instance.database:
            headers["X-Odoo-Database"] = self.instance.database
        try:
            response = await self.client.post(
                f"{self.instance.base_url}/json/2/{model}/{method}", headers=headers, json=payload,
            )
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            if model.startswith("editorial."):
                try:
                    error = exc.response.json()
                except ValueError:
                    error = None
                if isinstance(error, dict) and error.get("name") in ODOO_USER_ERRORS:
                    message = error.get("message")
                    if isinstance(message, str) and message:
                        raise OdooUserError(message, error["name"]) from exc
            if exc.response.status_code == 403:
                try:
                    error = exc.response.json()
                except ValueError:
                    error = None
                if isinstance(error, dict) and error.get("name") == "odoo.exceptions.AccessError":
                    raise _access_error(
                        self.instance.name, model, method, error.get("message")
                    ) from exc
            raise OdooApiError(f"Odoo rejected {model}.{method} (HTTP {exc.response.status_code})") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise OdooApiError(f"Could not call Odoo method {model}.{method}") from exc

    async def _xmlrpc_authenticate(self) -> int:
        uid = await self._xmlrpc_request("/xmlrpc/2/common", "authenticate",
            (self.instance.database, self.instance.username, self.instance.api_key, {}))
        if not isinstance(uid, int) or uid <= 0:
            raise OdooApiError("Odoo XML-RPC authentication failed")
        return uid

    async def _xmlrpc_call(self, model: str, method: str, payload: dict[str, Any]) -> Any:
        """Call Odoo's XML-RPC external API; the API key is used as the password."""
        try:
            uid = await self._xmlrpc_authenticate()
            args, kwargs = self._xmlrpc_arguments(method, payload)
            return await self._xmlrpc_request("/xmlrpc/2/object", "execute_kw",
                (self.instance.database, uid, self.instance.api_key, model, method, args, kwargs))
        except OdooApiError:
            raise
        except Exception as exc:
            raise OdooApiError(f"Odoo rejected {model}.{method} over XML-RPC") from exc

    async def _xmlrpc_request(self, path: str, method: str, params: tuple[Any, ...]) -> Any:
        body = xmlrpc.client.dumps(params, methodname=method, allow_none=True).encode("utf-8")
        try:
            response = await self.client.post(
                f"{self.instance.base_url}{path}",
                headers={"Content-Type": "text/xml"}, content=body,
            )
            response.raise_for_status()
            values, _ = xmlrpc.client.loads(response.content)
            return values[0] if values else None
        except xmlrpc.client.Fault as exc:
            if exc.faultCode == XMLRPC_ACCESS_ERROR and method == "execute_kw":
                raise _access_error(
                    self.instance.name, params[3], params[4], exc.faultString
                ) from exc
            if exc.faultCode == XMLRPC_ACCESS_DENIED:
                raise OdooApiError(
                    f"Odoo rejected the login or API key of instance {self.instance.name!r}"
                ) from exc
            raise OdooApiError("Odoo returned an XML-RPC fault") from exc
        except (httpx.HTTPError, xmlrpc.client.Error, ValueError) as exc:
            raise OdooApiError("Could not complete the Odoo XML-RPC request") from exc

    @staticmethod
    def _xmlrpc_arguments(method: str, payload: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
        if method == "fields_get":
            kwargs = {key: payload[key] for key in ("attributes", "context") if key in payload}
            return [payload.get("allfields")], kwargs
        if method == "search_read":
            kwargs = {key: payload[key] for key in ("fields", "limit", "offset", "order", "context")
                      if key in payload}
            return [payload.get("domain", [])], kwargs
        if method == "read":
            kwargs = {"fields": payload.get("fields", [])}
            if "context" in payload:
                kwargs["context"] = payload["context"]
            return [payload["ids"]], kwargs
        if method == "create":
            vals_list = payload.get("vals_list", [])
            kwargs = {"context": payload["context"]} if "context" in payload else {}
            return [vals_list[0]], kwargs
        if method == "write":
            kwargs = {"context": payload["context"]} if "context" in payload else {}
            return [payload["ids"], payload["vals"]], kwargs
        if method == "action_feedback":
            kwargs = {"feedback": payload.get("feedback")} if "feedback" in payload else {}
            return [payload["ids"]], kwargs
        if method in {"button_confirm", "action_create_invoice"}:
            kwargs = {"context": payload["context"]} if "context" in payload else {}
            return [payload["ids"]], kwargs
        if method == "map_tax":
            kwargs = {"context": payload["context"]} if "context" in payload else {}
            return [payload["taxes"]], kwargs
        if method == "get_field_translations":
            kwargs = {"context": payload["context"]} if "context" in payload else {}
            return [payload["ids"], payload["field_name"], payload.get("langs")], kwargs
        if method == "update_field_translations":
            kwargs = {key: payload[key] for key in ("source_lang", "context") if key in payload}
            return [payload["ids"], payload["field_name"], payload["translations"]], kwargs
        if method == "copy":
            kwargs = {"context": payload["context"]} if "context" in payload else {}
            return [payload["ids"], payload.get("default")], kwargs
        if method == "unlink":
            kwargs = {"context": payload["context"]} if "context" in payload else {}
            return [payload["ids"]], kwargs
        raise OdooApiError(f"Unsupported XML-RPC method {method}")

    async def search_read(
        self, model: str, domain: list, fields: list[str], limit: int, order: str = "id desc",
        context: dict[str, Any] | None = None, offset: int = 0,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "domain": domain, "fields": fields, "limit": limit, "order": order,
        }
        if offset:
            payload["offset"] = offset
        if context is not None:
            payload["context"] = context
        result = await self.call(model, "search_read", payload)
        if not isinstance(result, list):
            raise OdooApiError(f"Unexpected response from {model}.search_read")
        return result

    async def read(self, model: str, record_id: int, fields: list[str],
                   context: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"ids": [record_id], "fields": fields}
        if context is not None:
            payload["context"] = context
        result = await self.call(model, "read", payload)
        if not isinstance(result, list) or not result:
            raise OdooApiError(f"No {model} record found with id {record_id}")
        return result[0]

    async def create(self, model: str, values: dict[str, Any],
                     context: dict[str, Any] | None = None) -> int:
        payload: dict[str, Any] = {"vals_list": [values]}
        if context is not None:
            payload["context"] = context
        result = await self.call(model, "create", payload)
        # JSON-2 returns one ID per vals_list entry, while XML-RPC create
        # returns the single ID directly.
        if isinstance(result, list) and len(result) == 1:
            result = result[0]
        if not isinstance(result, int) or isinstance(result, bool) or result < 1:
            raise OdooApiError(f"Unexpected response from {model}.create")
        return result

    async def write(self, model: str, record_id: int, values: dict[str, Any],
                    context: dict[str, Any] | None = None) -> bool:
        payload: dict[str, Any] = {"ids": [record_id], "vals": values}
        if context is not None:
            payload["context"] = context
        result = await self.call(model, "write", payload)
        if result is not True:
            raise OdooApiError(f"Unexpected response from {model}.write")
        return result

    async def unlink(self, model: str, record_id: int) -> bool:
        result = await self.call(model, "unlink", {"ids": [record_id]})
        if result is not True:
            raise OdooApiError(f"Unexpected response from {model}.unlink")
        return result

    async def fields_get(self, model: str, attributes: list[str] | None = None) -> dict[str, Any]:
        """Read model field metadata for code-defined compatibility checks."""
        payload = {"attributes": attributes or ["type", "relation"]}
        result = await self.call(model, "fields_get", payload)
        if not isinstance(result, dict):
            raise OdooApiError(f"Unexpected response from {model}.fields_get")
        return result

    async def get_field_translations(
        self, model: str, record_id: int, field_name: str, langs: list[str],
    ) -> Any:
        return await self.call(model, "get_field_translations", {
            "ids": [record_id], "field_name": field_name, "langs": langs,
        })

    async def update_field_translations(
        self, model: str, record_id: int, field_name: str, translations: dict[str, Any],
        source_lang: str | None = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "ids": [record_id], "field_name": field_name,
            "translations": translations,
        }
        # source_lang is only meaningful for the JSON-2 transport (Odoo 19), where
        # update_field_translations accepts it; XML-RPC rejects it, so omit it.
        if source_lang is not None:
            payload["source_lang"] = source_lang
        result = await self.call(model, "update_field_translations", payload)
        if result is not True:
            raise OdooApiError(f"Unexpected response from {model}.update_field_translations")
        return result
