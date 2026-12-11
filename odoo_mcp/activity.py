"""Mail activity (follow-up) tools for the MCP server.

These tools let Claude plan and maintain the ``mail.activity`` follow-ups that live in a
record's chatter (central model ``mail.activity``, linked by ``res_model`` + ``res_id``).
Activity types live in ``mail.activity.type`` and carry the model they apply to via
``res_model``. There is no generic model access: only the models in ``ACTIVITY_MODELS``
are reachable, types are resolved by name or id, and relations are checked for existence
before use. The tools never delete activities themselves. Marking one done calls Odoo's
``action_feedback``, which posts the note to the chatter; what happens to the activity
record then depends on the Odoo version: Odoo 19 always archives it, Odoo 17/18 archive it
only when its type has ``keep_done`` and delete it otherwise, and Odoo 16 and earlier
(no ``active`` field) always delete it. The chatter message is kept in every case.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date as date_cls
from typing import Annotated, Any

from pydantic import Field

from mcp.server.fastmcp import Context, FastMCP

from .auth import require_tool_access
from .odoo_api import OdooAccessError, OdooApiError, OdooJson2

ACTIVITY_MODEL = "mail.activity"
ACTIVITY_TYPE_MODEL = "mail.activity.type"
IR_MODEL_MODEL = "ir.model"
USERS_MODEL = "res.users"

DEFAULT_MODEL = "crm.lead"
# Business models whose activities the tools may read or write. Anything else (HR,
# applicants, accounting...) is refused even if it exists in ``ir.model``.
ACTIVITY_MODELS = (
    "crm.lead",
    "res.partner",
    "project.project",
    "project.task",
    "helpdesk.ticket",
    "purchase.order",
)
MAX_LIMIT = 100
ACTIVITY_READ_FIELDS = (
    "id", "res_model", "res_id", "activity_type_id", "user_id",
    "date_deadline", "summary", "note", "state", "active",
)

COMPANY_DESCRIPTION = (
    "Exact Odoo company name. Required when multiple companies are available; "
    "omit only when exactly one is available."
)
CompanyArg = Annotated[str | None, Field(description=COMPANY_DESCRIPTION)]


class ActivityToolError(ValueError):
    """User-facing validation error surfaced to the MCP caller."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _positive_id(value: Any, label: str) -> int:
    try:
        record_id = int(value)
    except (TypeError, ValueError):
        raise ActivityToolError("invalid_value", f"{label} must be a positive integer")
    if record_id <= 0:
        raise ActivityToolError("invalid_value", f"{label} must be a positive integer")
    return record_id


def _limit(value: int) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        raise ActivityToolError("invalid_value", "limit must be an integer")
    if limit < 1 or limit > MAX_LIMIT:
        raise ActivityToolError("invalid_value", f"limit must be between 1 and {MAX_LIMIT}")
    return limit


def _offset(value: int) -> int:
    try:
        offset = int(value)
    except (TypeError, ValueError):
        raise ActivityToolError("invalid_value", "offset must be a non-negative integer")
    if offset < 0:
        raise ActivityToolError("invalid_value", "offset must be a non-negative integer")
    return offset


def _many2one(value: Any) -> tuple[int | None, str | None]:
    """Split an Odoo many2one value (``[id, name]``, an id or ``False``) into id and name."""
    if isinstance(value, (list, tuple)) and value:
        return value[0], (value[1] if len(value) > 1 else None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value, None
    return None, None


async def _activity_fields(api: OdooJson2) -> set[str]:
    """Fields of ``mail.activity`` on this instance (``active`` is missing before Odoo 17)."""
    return set(await api.fields_get(ACTIVITY_MODEL, ["type"]))


def _validate_date(value: str, label: str) -> str:
    try:
        date_cls.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ActivityToolError("invalid_value", f"{label} must use YYYY-MM-DD format") from exc
    return value


async def _validate_model(
    api: OdooJson2, model: str
) -> tuple[str, int]:
    """Validate a model name exists in ``ir.model``; return ``(model_name, ir_model_id)``."""
    if not isinstance(model, str) or not model.strip():
        raise ActivityToolError("invalid_value", "model must be a model name like 'crm.lead'")
    model = model.strip()
    if model not in ACTIVITY_MODELS:
        allowed = ", ".join(ACTIVITY_MODELS)
        raise ActivityToolError(
            "invalid_value", f"Activities are only available on these models: {allowed}"
        )
    found = await api.search_read(IR_MODEL_MODEL, [["model", "=", model]], ["id", "model"], 1)
    if not found:
        raise ActivityToolError("invalid_value", f"Unknown Odoo model {model!r}")
    return model, found[0]["id"]


async def _require_exists(
    api: OdooJson2, model: str, record_id: int, fields: list[str], label: str,
) -> dict[str, Any]:
    """Read a record or raise a validation error when it does not exist."""
    try:
        return await api.read(model, record_id, fields)
    except OdooAccessError:
        raise
    except OdooApiError:
        raise ActivityToolError("invalid_value", f"{label} {record_id} does not exist")


async def _resolve_activity_type(
    api: OdooJson2, activity_type_id: int | str, model: str | None
) -> tuple[int, str | None]:
    """Resolve an activity type from an id or a name.

    When ``model`` is given the type must apply to that model (its ``res_model`` is empty or
    equals it); otherwise existence alone is checked. Returns ``(type_id, type_name)``.
    """
    type_id: int | None = None
    name: str | None = None
    if isinstance(activity_type_id, bool):
        raise ActivityToolError("invalid_value", "activity_type_id must be an id or a name")
    if isinstance(activity_type_id, int):
        type_id = activity_type_id
    elif isinstance(activity_type_id, str):
        stripped = activity_type_id.strip()
        try:
            type_id = int(stripped)
        except ValueError:
            name = stripped
    else:
        raise ActivityToolError("invalid_value", "activity_type_id must be an id or a name")

    if type_id is not None:
        try:
            typ = await api.read(ACTIVITY_TYPE_MODEL, type_id, ["id", "name", "res_model"])
        except OdooAccessError:
            raise
        except OdooApiError:
            raise ActivityToolError("invalid_value", f"activity_type_id {type_id} does not exist")
    else:
        name_domain: list = [["name", "=", name]]
        if model:
            name_domain += ["|", ["res_model", "=", False], ["res_model", "=", model]]
        types = await api.search_read(
            ACTIVITY_TYPE_MODEL, name_domain, ["id", "name", "res_model"], 100
        )
        if not types:
            label = f"model {model}" if model else "any model"
            raise ActivityToolError("invalid_value", f"activity type {name!r} not found on {label}")
        if len(types) > 1:
            ids = ", ".join(str(item["id"]) for item in types)
            raise ActivityToolError(
                "invalid_value",
                f"Activity type {name!r} is ambiguous ({ids}); pass an id",
            )
        typ = types[0]

    # Odoo returns False (not None) for an empty res_model: those types are global.
    if model and typ.get("res_model") and typ["res_model"] != model:
        raise ActivityToolError(
            "invalid_value",
            f"Activity type {typ['name']!r} does not apply to model {model}",
        )
    return typ["id"], typ.get("name")


async def _validate_user(api: OdooJson2, user_id: int) -> int:
    uid = _positive_id(user_id, "user_id")
    try:
        await api.read(USERS_MODEL, uid, ["id"])
    except OdooAccessError:
        raise
    except OdooApiError:
        raise ActivityToolError("invalid_value", f"user_id {uid} does not exist")
    return uid


def _summarize(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten many2one pairs into ids and names; Odoo already returns the names."""
    result = []
    for row in rows:
        type_id, type_name = _many2one(row.get("activity_type_id"))
        user_id, user_name = _many2one(row.get("user_id"))
        result.append({
            "id": row["id"],
            "res_model": row.get("res_model"),
            "res_id": row.get("res_id"),
            "activity_type_id": type_id,
            "activity_type": type_name,
            "user_id": user_id,
            "user": user_name,
            "date_deadline": row.get("date_deadline"),
            "summary": row.get("summary"),
            "note": row.get("note"),
            "state": row.get("state"),
            "active": row.get("active", True),
        })
    return result


async def _kept_when_done(api: OdooJson2, activity: dict[str, Any]) -> bool:
    """Whether Odoo archives (True) or deletes (False) the activity when marked done."""
    if "active" not in await _activity_fields(api):
        return False  # Odoo 16 and earlier: done activities are deleted
    type_fields = set(await api.fields_get(ACTIVITY_TYPE_MODEL, ["type"]))
    if "keep_done" not in type_fields:
        return True  # Odoo 19: always archived
    type_id, _ = _many2one(activity.get("activity_type_id"))
    if not type_id:
        return False
    typ = await api.read(ACTIVITY_TYPE_MODEL, type_id, ["keep_done"])
    return bool(typ.get("keep_done"))


def register_activity_tools(mcp: FastMCP, target: Callable[..., OdooJson2]) -> None:
    """Register the mail activity follow-up tools on ``mcp``."""

    @mcp.tool()
    async def list_activity_types(
        instance: str, ctx: Context, model: str = DEFAULT_MODEL,
        limit: int = 100, offset: int = 0, company: CompanyArg = None,
    ) -> list[dict[str, Any]]:
        """List ``mail.activity`` types that apply to a model (default ``crm.lead``; allowed:
        crm.lead, res.partner, project.project, project.task, helpdesk.ticket,
        purchase.order). Includes
        model-specific types and global types (res_model empty). Returns id and name."""
        require_tool_access("list_activity_types", instance)
        api = target(instance, company)
        try:
            await _validate_model(api, model)
            return await api.search_read(
                ACTIVITY_TYPE_MODEL,
                ["|", ["res_model", "=", False], ["res_model", "=", model]],
                ["id", "name"], _limit(limit), "name asc, id asc", offset=offset)
        finally:
            await api.close()

    @mcp.tool()
    async def search_activities(
        instance: str, ctx: Context,
        model: str | None = None, record_id: int | None = None,
        activity_type_id: int | str | None = None,
        date_from: str | None = None, date_to: str | None = None,
        limit: int = 50, offset: int = 0, company: CompanyArg = None,
    ) -> list[dict[str, Any]]:
        """List mail activities for a record (model + record_id) or of a given type within a
        date range. Returns id, res_model, res_id, activity_type_id, activity_type, user_id,
        user, date_deadline, summary, note, state and active. Archived (done) activities are
        excluded by default."""
        require_tool_access("search_activities", instance)
        if record_id is None and activity_type_id is None:
            raise ActivityToolError(
                "invalid_value", "Provide either record_id (with model) or activity_type_id"
            )
        api = target(instance, company)
        try:
            domain: list = [["res_model", "in", list(ACTIVITY_MODELS)]]
            if record_id is not None:
                if not model:
                    raise ActivityToolError(
                        "invalid_value", "model is required when searching by record"
                    )
                model, _ir_model_id = await _validate_model(api, model)
                rid = _positive_id(record_id, "record_id")
                domain += [["res_model", "=", model], ["res_id", "=", rid]]
            if activity_type_id is not None:
                type_id, _ = await _resolve_activity_type(api, activity_type_id, model)
                domain.append(["activity_type_id", "=", type_id])
            if date_from:
                domain.append(["date_deadline", ">=", _validate_date(date_from, "date_from")])
            if date_to:
                domain.append(["date_deadline", "<=", _validate_date(date_to, "date_to")])
            available = await _activity_fields(api)
            fields = [name for name in ACTIVITY_READ_FIELDS if name in available]
            rows = await api.search_read(
                ACTIVITY_MODEL, domain, fields,
                _limit(limit), "date_deadline asc, id asc", offset=offset,
            )
            return _summarize(rows)
        finally:
            await api.close()

    @mcp.tool()
    async def create_activity(
        instance: str, ctx: Context,
        model: str = DEFAULT_MODEL, record_id: int | None = None,
        activity_type_id: int | str | None = None,
        date_deadline: str | None = None, summary: str | None = None,
        note: str | None = None, user_id: int | None = None,
        company: CompanyArg = None,
    ) -> dict[str, Any]:
        """Create a mail activity on a record (default model ``crm.lead``). ``activity_type_id``
        is required (name or id) and must apply to the model; if the type does not exist the call
        fails without writing anything. ``date_deadline`` is YYYY-MM-DD (defaults to today).
        Returns the created activity id, res_model, res_id and activity_type_id."""
        require_tool_access("create_activity", instance)
        if record_id is None:
            raise ActivityToolError("invalid_value", "record_id is required")
        if activity_type_id is None:
            raise ActivityToolError("invalid_value", "activity_type_id is required")
        api = target(instance, company)
        try:
            model, ir_model_id = await _validate_model(api, model)
            rid = _positive_id(record_id, "record_id")
            await _require_exists(api, model, rid, ["id"], f"{model} record")
            type_id, type_name = await _resolve_activity_type(api, activity_type_id, model)
            values: dict[str, Any] = {
                "res_model_id": ir_model_id,
                "res_id": rid,
                "activity_type_id": type_id,
            }
            if date_deadline:
                values["date_deadline"] = _validate_date(date_deadline, "date_deadline")
            if summary is not None:
                values["summary"] = summary
            if note is not None:
                values["note"] = note
            if user_id is not None:
                values["user_id"] = await _validate_user(api, user_id)
            created_id = await api.create(ACTIVITY_MODEL, values)
            return {
                "id": created_id,
                "res_model": model,
                "res_id": rid,
                "activity_type_id": type_id,
                "activity_type": type_name,
            }
        finally:
            await api.close()

    @mcp.tool()
    async def update_activity(
        instance: str, ctx: Context, activity_id: int,
        date_deadline: str | None = None, summary: str | None = None,
        note: str | None = None, user_id: int | None = None,
        activity_type_id: int | str | None = None,
        company: CompanyArg = None,
    ) -> dict[str, Any]:
        """Update an open mail activity: date_deadline, summary, note, user_id or
        activity_type_id. Fails if the activity is archived/done."""
        require_tool_access("update_activity", instance)
        api = target(instance, company)
        try:
            aid = _positive_id(activity_id, "activity_id")
            fields = ["id", "state", "res_model", "res_id"]
            if "active" in await _activity_fields(api):
                fields.append("active")
            activity = await _require_exists(api, ACTIVITY_MODEL, aid, fields, "activity")
            if activity.get("res_model") not in ACTIVITY_MODELS:
                raise ActivityToolError(
                    "invalid_value", f"activity {aid} is on a model these tools do not manage"
                )
            if not activity.get("active", True):
                raise ActivityToolError(
                    "invalid_state",
                    f"activity {aid} is archived/done; create a new one with create_activity",
                )
            values: dict[str, Any] = {}
            if date_deadline is not None:
                values["date_deadline"] = _validate_date(date_deadline, "date_deadline")
            if summary is not None:
                values["summary"] = summary
            if note is not None:
                values["note"] = note
            if user_id is not None:
                values["user_id"] = await _validate_user(api, user_id)
            if activity_type_id is not None:
                type_id, _ = await _resolve_activity_type(
                    api, activity_type_id, activity.get("res_model")
                )
                values["activity_type_id"] = type_id
            if not values:
                raise ActivityToolError(
                    "invalid_value", "nothing to update: provide one of the fields"
                )
            await api.write(ACTIVITY_MODEL, aid, values)
            return {"updated": aid, **values}
        finally:
            await api.close()

    @mcp.tool()
    async def mark_activity_done(
        instance: str, ctx: Context, activity_id: int, note: str | None = None,
        company: CompanyArg = None,
    ) -> dict[str, Any]:
        """Mark a mail activity as done by calling Odoo ``action_feedback``, exactly like the
        'Done' button: posts its note/summary to the document chatter. Odoo then archives the
        activity (Odoo 19; Odoo 17/18 only when its type has keep_done) or deletes it (Odoo
        17/18 types without keep_done; Odoo 16 and earlier). ``kept`` in the result says
        whether the activity record is still there (archived)."""
        require_tool_access("mark_activity_done", instance)
        api = target(instance, company)
        try:
            aid = _positive_id(activity_id, "activity_id")
            activity = await _require_exists(
                api, ACTIVITY_MODEL, aid, ["id", "res_model", "activity_type_id"], "activity"
            )
            if activity.get("res_model") not in ACTIVITY_MODELS:
                raise ActivityToolError(
                    "invalid_value", f"activity {aid} is on a model these tools do not manage"
                )
            kept = await _kept_when_done(api, activity)
            payload: dict[str, Any] = {"ids": [aid]}
            if note is not None:
                payload["feedback"] = note
            await api.call(ACTIVITY_MODEL, "action_feedback", payload)
            return {"done": aid, "kept": kept}
        finally:
            await api.close()
