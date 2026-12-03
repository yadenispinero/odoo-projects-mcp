"""Mail activity (follow-up) tools for the MCP server.

These tools let Claude plan and maintain the ``mail.activity`` follow-ups that live in a
record's chatter (central model ``mail.activity``, linked by ``res_model`` + ``res_id``).
Activity types live in ``mail.activity.type`` and carry the model they apply to via
``res_model``. There is no generic model access: types are resolved by name or id, and
relations are checked for existence before use. Activities are never deleted; marking one
done archives it and posts its note to the chatter (Odoo's ``action_feedback``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date as date_cls
from typing import Annotated, Any

from pydantic import Field

from mcp.server.fastmcp import Context, FastMCP

from .auth import require_tool_access
from .odoo_api import OdooApiError, OdooJson2

ACTIVITY_MODEL = "mail.activity"
ACTIVITY_TYPE_MODEL = "mail.activity.type"
IR_MODEL_MODEL = "ir.model"
USERS_MODEL = "res.users"

DEFAULT_MODEL = "crm.lead"
MAX_LIMIT = 1000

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

    if model and typ.get("res_model") not in (None, model):
        raise ActivityToolError(
            "invalid_value",
            f"Activity type {typ['name']!r} does not apply to model {model}",
        )
    return typ["id"], typ.get("name")


async def _validate_user(api: OdooJson2, user_id: int) -> int:
    uid = _positive_id(user_id, "user_id")
    try:
        await api.read(USERS_MODEL, uid, ["id"])
    except OdooApiError:
        raise ActivityToolError("invalid_value", f"user_id {uid} does not exist")
    return uid


async def _enrich_summaries(api: OdooJson2, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach human-readable type and assignee names to activity rows."""
    type_ids = sorted({row["activity_type_id"] for row in rows if row.get("activity_type_id")})
    user_ids = sorted({row["user_id"] for row in rows if row.get("user_id")})
    type_names: dict[int, str] = {}
    if type_ids:
        for typ in await api.search_read(
            ACTIVITY_TYPE_MODEL, [["id", "in", type_ids]], ["id", "name"], len(type_ids)
        ):
            type_names[typ["id"]] = typ.get("name")
    user_names: dict[int, str] = {}
    if user_ids:
        for user in await api.search_read(
            USERS_MODEL, [["id", "in", user_ids]], ["id", "name"], len(user_ids)
        ):
            user_names[user["id"]] = user.get("name")
    return [
        {
            "id": row["id"],
            "res_model": row.get("res_model"),
            "res_id": row.get("res_id"),
            "activity_type_id": row.get("activity_type_id"),
            "activity_type": type_names.get(row.get("activity_type_id")),
            "user_id": row.get("user_id"),
            "user": user_names.get(row.get("user_id")),
            "date_deadline": row.get("date_deadline"),
            "summary": row.get("summary"),
            "note": row.get("note"),
            "state": row.get("state"),
            "active": row.get("active", True),
        }
        for row in rows
    ]


def register_activity_tools(mcp: FastMCP, target: Callable[..., OdooJson2]) -> None:
    """Register the mail activity follow-up tools on ``mcp``."""

    @mcp.tool()
    async def list_activity_types(
        instance: str, ctx: Context, model: str = DEFAULT_MODEL,
        limit: int = 100, offset: int = 0, company: CompanyArg = None,
    ) -> list[dict[str, Any]]:
        """List ``mail.activity`` types that apply to a model (default ``crm.lead``). Includes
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
            domain: list = []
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
            rows = await api.search_read(
                ACTIVITY_MODEL, domain,
                ["id", "res_model", "res_id", "activity_type_id", "user_id",
                 "date_deadline", "summary", "note", "state", "active"],
                _limit(limit), "date_deadline asc, id asc", offset=offset,
            )
            return await _enrich_summaries(api, rows)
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
            activity = await _require_exists(
                api, ACTIVITY_MODEL, aid, ["id", "active", "state", "res_model", "res_id"], "activity"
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
        """Mark a mail activity as done by calling Odoo ``action_feedback``: archives the
        activity and posts its note/summary to the document chatter, exactly like the 'Done'
        button. The activity is never deleted."""
        require_tool_access("mark_activity_done", instance)
        api = target(instance, company)
        try:
            aid = _positive_id(activity_id, "activity_id")
            await _require_exists(api, ACTIVITY_MODEL, aid, ["id"], "activity")
            payload: dict[str, Any] = {"ids": [aid]}
            if note is not None:
                payload["feedback"] = note
            await api.call(ACTIVITY_MODEL, "action_feedback", payload)
            return {"done": aid}
        finally:
            await api.close()
