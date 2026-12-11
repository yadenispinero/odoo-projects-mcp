"""Information asset register tools (module ``xopgi_sam``, Odoo 19).

The tools give narrow read/create/write/archive access to the register:

* ``maintenance.equipment`` limited to ``is_software_asset = True``;
* ``maintenance.equipment.category`` limited to ``sam_is_software_category = True``;
* read-only lookups of personal-data categories, technology types, client
  platforms and internal users.

Loading a spreadsheet, translating its labels and deciding whether a row is
created or updated is the caller's job.  There is no delete: assets are archived.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime
from typing import Annotated, Any

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from .auth import require_tool_access
from .odoo_api import OdooAccessError, OdooJson2

ASSET_MODEL = "maintenance.equipment"
CATEGORY_MODEL = "maintenance.equipment.category"
PERSONAL_DATA_MODEL = "xopgi.sam.personal.data.category"
TECHNOLOGY_TYPE_MODEL = "xopgi.sam.technology.type"
CLIENT_PLATFORM_MODEL = "xopgi.sam.implementation.type"
MAINTENANCE_TEAM_MODEL = "maintenance.team"
HR_EMPLOYEE_MODEL = "hr.employee"
HR_DEPARTMENT_MODEL = "hr.department"
REQUEST_MODEL = "maintenance.request"
STAGE_MODEL = "maintenance.stage"
BASE_LANG = "en_US"
MAX_LIMIT = 100

# Without this context (or an explicit is_software_asset condition) the module
# hides software assets from every search, including Odoo's own recomputations.
# The maintenance request module mirrors the equipment flag onto each request and
# hides requests without it, so the requests use the same context.
ASSET_CONTEXT: dict[str, Any] = {"default_is_software_asset": True}
REQUEST_CONTEXT = ASSET_CONTEXT

ASSET_FIELDS: tuple[str, ...] = (
    # basic data
    "sam_asset_code", "name", "category_id", "note", "url",
    # origin and deployment
    "sam_deployment_model", "sam_sourcing",
    # owners and third parties
    "owner_user_id", "sam_owner_partner_id", "technician_user_id", "partner_id", "sam_processor_id",
    # review
    "sam_last_review_date", "sam_next_review_date",
    # security
    "sam_classification", "sam_access_method", "sam_credentials_location", "sam_mfa", "sam_risk_level",
    # lifecycle
    "sam_lifecycle_state",
    # data protection
    "sam_personal_data_category_ids", "sam_legal_basis", "sam_data_location",
    "sam_retention_period", "sam_expiry_action",
    # maintenance fields (Part A)
    "sam_expiry_date", "warranty_date", "effective_date", "assign_date", "scrap_date",
    "cost", "partner_ref", "model", "serial_no",
    "maintenance_team_id", "technology_type_id", "implementation_type_id",
    "sam_ai_risk_category", "sam_ai_role",
    # recurring cost of the contract (xopgi_sam 3.5; on save the module empties the
    # fields of the license models the asset does not use)
    "sam_recurring", "sam_license_model", "sam_billing_cycle", "sam_flat_cost",
    "sam_purchased_seats", "sam_seat_unit_cost", "sam_estimated_usage_qty", "sam_usage_uom",
    "sam_usage_unit_cost", "sam_notice_period_days",
    # automatic renewal (xopgi_sam #52): unticked, the forecast stops at sam_expiry_date
    "sam_auto_renew",
    # owner set through the assigned employee (hr_maintenance; present only when the
    # module is installed, so effective_asset_fields drops them when they are absent)
    "equipment_assign_to", "employee_id", "department_id",
)
# Computed or related fields returned by get_information_asset but never written:
# they are not in ASSET_FIELDS, so convert_values rejects them as unknown_field.
ASSET_READONLY_FIELDS: tuple[str, ...] = (
    "sam_cycle_cost", "sam_cancellation_deadline", "sam_currency_id",
)
# owner_user_id is computed from the assigned employee by hr_maintenance and cannot
# be written directly; this message points the caller to the employee mechanism.
OWNER_USER_READONLY_MESSAGE = (
    "owner_user_id is read-only in this database: hr_maintenance computes it from the "
    "assigned employee (equipment_assign_to='employee' and employee_id). Set the owner "
    "with those fields; use search_information_asset_employees to find the employee."
)
CATEGORY_FIELDS: tuple[str, ...] = (
    "name", "sam_asset_type", "note", "sam_default_classification", "sam_review_interval_months",
    "sam_default_retention_period", "sam_default_expiry_action", "sam_normative_reference",
)
ASSET_SEARCH_FIELDS = ["id", "sam_asset_code", "name", "category_id", "sam_lifecycle_state", "active"]
CATEGORY_SEARCH_FIELDS = ["id", "name", "sam_asset_type", "sam_review_interval_months"]

# Records a relational field may point to.  A relation model missing here is
# never written.
RELATION_SCOPES: dict[str, list] = {
    CATEGORY_MODEL: [["sam_is_software_category", "=", True]],
    ASSET_MODEL: [["is_software_asset", "=", True]],
    "res.users": [["share", "=", False]],
    "res.partner": [],
    PERSONAL_DATA_MODEL: [],
    MAINTENANCE_TEAM_MODEL: [],
    HR_EMPLOYEE_MODEL: [],
    HR_DEPARTMENT_MODEL: [],
    "xopgi.sam.technology.type": [],
    "xopgi.sam.implementation.type": [],
}

# Fields of a maintenance request a caller may write.  `duration` is computed from
# schedule_date and schedule_end in Odoo 19 and is never sent.
REQUEST_WRITE_FIELDS: tuple[str, ...] = (
    "name", "equipment_id", "description", "request_date", "maintenance_type", "priority",
    "schedule_date", "schedule_end", "user_id", "maintenance_team_id",
    "recurring_maintenance", "repeat_interval", "repeat_unit", "repeat_type", "repeat_until",
    "employee_id",
)
REQUEST_READ_FIELDS = REQUEST_WRITE_FIELDS + (
    "id", "done", "close_date", "duration", "stage_id", "kanban_state", "archive",
)
REQUEST_SEARCH_FIELDS = ["id", "name", "equipment_id", "stage_id", "maintenance_type", "done",
                         "kanban_state", "schedule_date", "request_date", "archive"]
FIELD_ATTRIBUTES = ["type", "relation", "selection", "readonly", "string", "translate"]

COMPANY_DESCRIPTION = (
    "Exact Odoo company name. Required when multiple companies are available; "
    "omit only when exactly one is available."
)
CompanyArg = Annotated[str | None, Field(description=COMPANY_DESCRIPTION)]


class AssetToolError(ValueError):
    """Validation error with a stable ``code`` (also the message prefix)."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def _positive_id(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise AssetToolError("invalid_value", f"{label} must be a positive integer")
    return value


def _limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LIMIT:
        raise AssetToolError("invalid_value", f"limit must be between 1 and {MAX_LIMIT}")
    return value


def _offset(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AssetToolError("invalid_value", "offset must be zero or a positive integer")
    return value


def _lang(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z]{2,3}(?:_[A-Z]{2}|_[0-9]{3})?(?:@[a-z]+)?", value):
        raise AssetToolError("invalid_value", "lang must use Odoo res.lang.code format, for example es_ES")
    return value


def _ilike_exact(value: str) -> str:
    """Escape LIKE wildcards so ``=ilike`` matches the whole value literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _many2one_id(value: Any) -> int | None:
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], int):
        return value[0]
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def selection_values(metadata: dict[str, Any], field: str) -> set[str]:
    return {str(item[0]) for item in metadata.get(field, {}).get("selection") or []
            if isinstance(item, (list, tuple)) and item}


def convert_values(values: Any, allowed: tuple[str, ...], metadata: dict[str, Any],
                   ) -> tuple[dict[str, Any], dict[str, set[int]]]:
    """Validate caller values against an allowlist and Odoo field metadata.

    Returns the Odoo values and the IDs to check per relation model.  ``None``
    clears a field (except integers); many2many lists replace the whole set.
    """
    if not isinstance(values, dict):
        raise AssetToolError("invalid_value", "values must be an object of field names to values")
    if not values:
        raise AssetToolError("empty_values", "values must contain at least one field")
    unknown = sorted(set(values) - set(allowed))
    if unknown:
        raise AssetToolError("unknown_field", f"Field(s) not allowed: {', '.join(unknown)}. "
                             f"Allowed: {', '.join(allowed)}")
    converted: dict[str, Any] = {}
    relations: dict[str, set[int]] = {}
    for field, value in values.items():
        info = metadata.get(field)
        if not info:
            raise AssetToolError("field_unavailable", f"Field {field} does not exist in this Odoo database")
        if info.get("readonly"):
            # owner_user_id is computed from the assigned employee by hr_maintenance;
            # the caller must set the owner through the employee instead.
            if field == "owner_user_id":
                raise AssetToolError("field_unavailable", OWNER_USER_READONLY_MESSAGE)
            raise AssetToolError("field_unavailable",
                                 f"Field {field} is read-only in this Odoo database")
        kind = info.get("type")
        if kind in {"char", "text", "html"}:
            if value is None:
                converted[field] = False
            elif isinstance(value, str):
                converted[field] = value
            else:
                raise AssetToolError("invalid_value", f"{field} must be a string or null")
        elif kind == "selection":
            if value is None:
                converted[field] = False
            elif isinstance(value, str) and value in selection_values(metadata, field):
                converted[field] = value
            else:
                options = ", ".join(sorted(selection_values(metadata, field)))
                raise AssetToolError("invalid_selection",
                                     f"{field} must be one of the technical values: {options}")
        elif kind == "date":
            if value is None:
                converted[field] = False
            else:
                try:
                    if not isinstance(value, str) or len(value) != 10:
                        raise ValueError
                    date.fromisoformat(value)
                except ValueError:
                    raise AssetToolError("invalid_date", f"{field} must use YYYY-MM-DD format") from None
                converted[field] = value
        elif kind == "integer":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise AssetToolError("invalid_value", f"{field} must be a non-negative integer")
            converted[field] = value
        elif kind in {"float", "monetary"}:
            if value is None:
                converted[field] = False
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise AssetToolError("invalid_value", f"{field} must be a non-negative number")
            else:
                converted[field] = value
        elif kind == "boolean":
            if value is None:
                converted[field] = False
            elif isinstance(value, bool):
                converted[field] = value
            else:
                raise AssetToolError("invalid_value", f"{field} must be true or false")
        elif kind == "datetime":
            if value is None:
                converted[field] = False
            else:
                try:
                    if not isinstance(value, str) or len(value) != 19 or value[10] != " ":
                        raise ValueError
                    datetime.fromisoformat(value)
                except ValueError:
                    raise AssetToolError("invalid_date",
                                         f"{field} must use YYYY-MM-DD HH:MM:SS format (UTC)") from None
                converted[field] = value
        elif kind in {"many2one", "many2many"}:
            relation = info.get("relation")
            if relation not in RELATION_SCOPES:
                raise AssetToolError("field_unavailable", f"Field {field} points to an unsupported model")
            if kind == "many2one":
                if value is None:
                    converted[field] = False
                    continue
                record_id = _positive_id(value, field)
                relations.setdefault(relation, set()).add(record_id)
                converted[field] = record_id
            else:
                if not isinstance(value, list):
                    raise AssetToolError("invalid_value", f"{field} must be a list of IDs")
                ids = [_positive_id(item, field) for item in value]
                relations.setdefault(relation, set()).update(ids)
                converted[field] = [[6, 0, ids]]
        else:
            raise AssetToolError("field_unavailable", f"Field {field} has unsupported type {kind!r}")
    return converted, relations


def effective_asset_fields(metadata: dict[str, Any]) -> list[str]:
    """Asset fields that actually exist in this database.

    Declared fields are dropped when ``fields_get`` does not report them, so the
    hr_maintenance owner fields (equipment_assign_to, employee_id, department_id)
    are used only when that module is installed, and any field missing from a
    database simply is not accepted or returned.
    """
    present = set(metadata)
    return [field for field in ASSET_FIELDS if field in present]


def effective_asset_read_fields(metadata: dict[str, Any]) -> list[str]:
    """Writable plus read-only asset fields that exist in this database (for reads)."""
    present = set(metadata)
    return [*effective_asset_fields(metadata),
            *(field for field in ASSET_READONLY_FIELDS if field in present)]


def _and(conditions: list) -> list:
    return ["&"] * (len(conditions) - 1) + conditions


def _maintenance_date_domain(date_from: str | None, date_to: str | None) -> list:
    """Filter a request by schedule_date, or by request_date only when it has no schedule_date.

    Bounds are inclusive YYYY-MM-DD dates. schedule_date is a datetime (UTC), so the upper
    bound is compared with the end of that day.
    """
    for label, value in (("date_from", date_from), ("date_to", date_to)):
        if value is not None:
            try:
                if not isinstance(value, str) or len(value) != 10:
                    raise ValueError
                date.fromisoformat(value)
            except ValueError:
                raise AssetToolError("invalid_date", f"{label} must use YYYY-MM-DD format") from None
    if date_from is None and date_to is None:
        return []
    scheduled: list = [["schedule_date", "!=", False]]
    requested: list = [["schedule_date", "=", False]]
    if date_from is not None:
        scheduled.append(["schedule_date", ">=", f"{date_from} 00:00:00"])
        requested.append(["request_date", ">=", date_from])
    if date_to is not None:
        scheduled.append(["schedule_date", "<=", f"{date_to} 23:59:59"])
        requested.append(["request_date", "<=", date_to])
    return ["|", *_and(scheduled), *_and(requested)]


async def check_relations(api: OdooJson2, relations: dict[str, set[int]]) -> None:
    """Every referenced ID must exist, be active and lie inside its model's scope."""
    for model, ids in relations.items():
        wanted = sorted(ids)
        found = await api.search_read(model, [["id", "in", wanted], *RELATION_SCOPES[model]],
                                      ["id"], len(wanted), "id asc")
        missing = sorted(set(wanted) - {row["id"] for row in found})
        if missing:
            raise AssetToolError("invalid_relation",
                                 f"{model} ID(s) {missing} do not exist, are archived, or are outside "
                                 "the allowed records")


async def require_asset(api: OdooJson2, asset_id: int) -> dict[str, Any]:
    record = await api.read(ASSET_MODEL, asset_id, ["id", "is_software_asset", "active"],
                            context=dict(ASSET_CONTEXT, active_test=False))
    if not record.get("is_software_asset"):
        raise AssetToolError("out_of_scope", f"Record {asset_id} is not an information asset")
    return record


async def require_category(api: OdooJson2, category_id: int) -> dict[str, Any]:
    record = await api.read(CATEGORY_MODEL, category_id, ["id", "sam_is_software_category"])
    if not record.get("sam_is_software_category"):
        raise AssetToolError("out_of_scope", f"Category {category_id} is not an information asset category")
    return record


async def require_active_lang(api: OdooJson2, lang: str) -> None:
    found = await api.search_read("res.lang", [["code", "=", lang]], ["id"], 1)
    if not found:
        raise AssetToolError("invalid_value", f"Language {lang} is not active in this Odoo database")


def register_asset_tools(mcp: FastMCP, target: Callable[..., OdooJson2]) -> None:
    """Register the information asset tools on ``mcp``."""

    async def asset_metadata(api: OdooJson2) -> dict[str, Any]:
        return await api.fields_get(ASSET_MODEL, FIELD_ATTRIBUTES)

    @mcp.tool()
    async def search_information_assets(
        instance: str, ctx: Context, query: str = "", asset_code: str | None = None,
        category_id: int | None = None, lifecycle_state: str | None = None,
        include_archived: bool = False, limit: int = 20, offset: int = 0, company: CompanyArg = None,
    ) -> list[dict[str, Any]]:
        """Search information assets (xopgi_sam). `asset_code` is an exact match and the key to know
        whether an asset already exists; `query` matches name or code with ilike. Returns
        id, sam_asset_code, name, category_id, sam_lifecycle_state and active, ordered by code."""
        require_tool_access("search_information_assets", instance)
        domain: list = [["is_software_asset", "=", True]]
        if asset_code is not None:
            if not asset_code.strip():
                raise AssetToolError("invalid_value", "asset_code must not be empty")
            domain.append(["sam_asset_code", "=", asset_code.strip()])
        if query:
            domain += ["|", ["name", "ilike", query], ["sam_asset_code", "ilike", query]]
        if category_id is not None:
            domain.append(["category_id", "=", _positive_id(category_id, "category_id")])
        limit, offset = _limit(limit), _offset(offset)
        api = target(instance, company)
        try:
            if lifecycle_state is not None:
                metadata = await asset_metadata(api)
                if lifecycle_state not in selection_values(metadata, "sam_lifecycle_state"):
                    options = ", ".join(sorted(selection_values(metadata, "sam_lifecycle_state")))
                    raise AssetToolError("invalid_selection",
                                         f"lifecycle_state must be one of: {options}")
                domain.append(["sam_lifecycle_state", "=", lifecycle_state])
            return await api.search_read(
                ASSET_MODEL, domain, ASSET_SEARCH_FIELDS, limit, "sam_asset_code asc, id asc",
                context=dict(ASSET_CONTEXT, active_test=not include_archived), offset=offset,
            )
        finally:
            await api.close()

    @mcp.tool()
    async def get_information_asset(instance: str, asset_id: int, ctx: Context,
                                    company: CompanyArg = None) -> dict[str, Any]:
        """Read one information asset: every allowed field plus id and active. Relations come
        back as [id, name]; many2many fields as lists of IDs.

        Also returns the read-only recurring-cost results when the database has them:
        sam_cycle_cost (cost per billing cycle from the license model, 0 without sam_recurring),
        sam_cancellation_deadline (sam_expiry_date minus sam_notice_period_days, only with
        sam_recurring and sam_auto_renew) and sam_currency_id (the company currency of the amounts)."""
        require_tool_access("get_information_asset", instance)
        asset_id = _positive_id(asset_id, "asset_id")
        api = target(instance, company)
        try:
            await require_asset(api, asset_id)
            metadata = await asset_metadata(api)
            return await api.read(ASSET_MODEL, asset_id,
                                  ["id", "active", *effective_asset_read_fields(metadata)],
                                  context=dict(ASSET_CONTEXT, active_test=False))
        finally:
            await api.close()

    @mcp.tool()
    async def search_information_asset_categories(
        instance: str, ctx: Context, query: str = "", name: str | None = None, lang: str | None = None,
        limit: int = 50, offset: int = 0, company: CompanyArg = None,
    ) -> list[dict[str, Any]]:
        """Search information asset categories (sam_is_software_category only).

        Category names are translatable. With `name`, matches the exact name (case-insensitive) in
        en_US and in `lang`; each result gives `names` per language and `matched_langs`. When the
        match is only in `lang`, write name changes with that `lang`, otherwise the category is
        renamed for every language. `query` is an ilike search in `lang` (or en_US)."""
        require_tool_access("search_information_asset_categories", instance)
        langs = [BASE_LANG]
        if lang is not None and _lang(lang) != BASE_LANG:
            langs.append(lang)
        limit, offset = _limit(limit), _offset(offset)
        scope = [["sam_is_software_category", "=", True]]
        api = target(instance, company)
        try:
            matched: dict[int, list[str]] = {}
            if name is not None:
                if not name.strip():
                    raise AssetToolError("invalid_value", "name must not be empty")
                for code in langs:
                    rows = await api.search_read(
                        CATEGORY_MODEL, [*scope, ["name", "=ilike", _ilike_exact(name.strip())]], ["id"],
                        MAX_LIMIT, "id asc", context={"lang": code},
                    )
                    for row in rows:
                        matched.setdefault(row["id"], []).append(code)
                ids = sorted(matched)[offset:offset + limit]
            else:
                domain = [*scope, ["name", "ilike", query]] if query else scope
                rows = await api.search_read(
                    CATEGORY_MODEL, domain, ["id"], limit, "id asc",
                    context={"lang": langs[-1]}, offset=offset,
                )
                ids = [row["id"] for row in rows]
            if not ids:
                return []
            by_lang = {}
            for code in langs:
                by_lang[code] = {row["id"]: row for row in await api.search_read(
                    CATEGORY_MODEL, [["id", "in", ids]], CATEGORY_SEARCH_FIELDS, len(ids), "id asc",
                    context={"lang": code},
                )}
            results = []
            for record_id in ids:
                base = by_lang[BASE_LANG].get(record_id)
                if base is None:
                    continue
                result = dict(base)
                result["names"] = {code: by_lang[code].get(record_id, {}).get("name") for code in langs}
                if name is not None:
                    result["matched_langs"] = matched[record_id]
                results.append(result)
            return results
        finally:
            await api.close()

    @mcp.tool()
    async def list_information_asset_options(instance: str, ctx: Context,
                                             company: CompanyArg = None) -> dict[str, Any]:
        """Technical values and labels of every selection field the asset and category tools accept
        (from fields_get), plus the active personal-data categories, technology types and client
        platforms as {id, name}."""
        require_tool_access("list_information_asset_options", instance)
        api = target(instance, company)
        try:
            result: dict[str, Any] = {}
            for key, model, allowed in (("asset_fields", ASSET_MODEL, ASSET_FIELDS),
                                        ("category_fields", CATEGORY_MODEL, CATEGORY_FIELDS)):
                metadata = await api.fields_get(model, FIELD_ATTRIBUTES)
                result[key] = {
                    field: {"label": metadata[field].get("string"),
                            "values": [{"value": item[0], "label": item[1]}
                                       for item in metadata[field].get("selection") or []]}
                    for field in allowed
                    if metadata.get(field, {}).get("type") == "selection"
                }
            for key, model in (("personal_data_categories", PERSONAL_DATA_MODEL),
                               ("technology_types", TECHNOLOGY_TYPE_MODEL),
                               ("client_platforms", CLIENT_PLATFORM_MODEL),
                               ("maintenance_teams", MAINTENANCE_TEAM_MODEL)):
                result[key] = await api.search_read(model, [], ["id", "name"], 1000, "name asc, id asc")
            return result
        finally:
            await api.close()

    @mcp.tool()
    async def search_information_asset_users(instance: str, ctx: Context, query: str = "",
                                             limit: int = 20, company: CompanyArg = None,
                                             ) -> list[dict[str, Any]]:
        """Search active internal users by name, for owner_user_id and technician_user_id.
        Returns only id and name."""
        require_tool_access("search_information_asset_users", instance)
        domain: list = [["share", "=", False]]
        if query:
            domain.append(["name", "ilike", query])
        api = target(instance, company)
        try:
            return await api.search_read("res.users", domain, ["id", "name"], _limit(limit), "name asc, id asc")
        finally:
            await api.close()

    @mcp.tool()
    async def search_information_asset_employees(instance: str, ctx: Context, query: str = "",
                                                 limit: int = 20, company: CompanyArg = None,
                                                 ) -> list[dict[str, Any]]:
        """Search hr.employee records, for setting an asset owner through hr_maintenance.

        Returns only id, name and user_id. user_id is the employee's Odoo user, which
        hr_maintenance turns into owner_user_id when the employee is assigned to the asset."""
        require_tool_access("search_information_asset_employees", instance)
        domain: list = []
        if query:
            domain.append(["name", "ilike", query])
        api = target(instance, company)
        try:
            return await api.search_read(HR_EMPLOYEE_MODEL, domain, ["id", "name", "user_id"],
                                         _limit(limit), "name asc, id asc")
        finally:
            await api.close()

    @mcp.tool()
    async def create_information_asset(instance: str, values: dict[str, Any], ctx: Context,
                                       company: CompanyArg = None) -> dict[str, Any]:
        """Create an information asset (is_software_asset is always set).

        `values` takes only these fields: sam_asset_code, name (required), category_id, note, url,
        sam_deployment_model, sam_sourcing, owner_user_id, sam_owner_partner_id, technician_user_id,
        partner_id, sam_processor_id, sam_last_review_date, sam_next_review_date, sam_classification,
        sam_access_method, sam_credentials_location, sam_mfa, sam_risk_level, sam_lifecycle_state,
        sam_personal_data_category_ids, sam_legal_basis, sam_data_location, sam_retention_period,
        sam_expiry_action, sam_expiry_date, warranty_date, effective_date, assign_date, scrap_date,
        cost, partner_ref, model, serial_no, maintenance_team_id, technology_type_id,
        implementation_type_id, sam_ai_risk_category, sam_ai_role, and the recurring cost fields
        sam_recurring, sam_license_model, sam_billing_cycle, sam_flat_cost, sam_purchased_seats,
        sam_seat_unit_cost, sam_estimated_usage_qty, sam_usage_uom, sam_usage_unit_cost,
        sam_notice_period_days and sam_auto_renew. In databases with hr_maintenance also equipment_assign_to,
        employee_id and department_id. Unknown fields are an error (sam_cycle_cost,
        sam_cancellation_deadline and sam_currency_id are computed and read-only).
        Selections take the technical value (see list_information_asset_options); relations take
        IDs; many2many a list of IDs; dates YYYY-MM-DD. category_id must be an information asset
        category; user fields internal users.

        effective_date is required by Odoo. sam_expiry_date is tracked (it appears in the chatter)
        when the module gives it tracking. owner_user_id is read-only where hr_maintenance is
        installed: set the owner with equipment_assign_to="employee" and employee_id instead (find
        an employee with search_information_asset_employees).

        Without sam_asset_code, Odoo gives one from the category sequence. Omitted classification,
        deployment model, sourcing, retention and expiry action default from the category; omitted
        sam_processor_id defaults to partner_id. sam_next_review_date: a sent value is kept; if
        omitted, Odoo computes sam_last_review_date + the category's review interval (empty without
        a last review date). Never put credentials in sam_credentials_location: only where they are
        kept.

        Recurring cost: amounts (sam_flat_cost, sam_seat_unit_cost, sam_usage_unit_cost) are in the
        company currency and non-negative; sam_purchased_seats and sam_notice_period_days are
        non-negative integers. sam_license_model chooses which amount fields count (flat:
        sam_flat_cost; per_seat: sam_purchased_seats x sam_seat_unit_cost; usage:
        sam_estimated_usage_qty x sam_usage_unit_cost, with sam_usage_uom); on save the module
        empties the fields of the license models the asset does not use. The 24-month payment
        forecast is generated only with sam_recurring, a sam_billing_cycle, sam_expiry_date on or
        after today, a cost per cycle above 0, and sam_lifecycle_state other than retired (and an
        active asset). sam_expiry_date sets the billing day: payments fall on that date plus or
        minus whole billing cycles. sam_auto_renew (default true) says whether the contract renews
        at its end: true, there is a payment on sam_expiry_date and the forecast goes on after it;
        false, the contract ends on sam_expiry_date, the forecast stops there (only payments before
        that date, the last one a cycle earlier) and there is no cancellation deadline. Returns
        asset_id, sam_asset_code and sam_next_review_date."""
        require_tool_access("create_information_asset", instance)
        if not isinstance(values, dict) or not isinstance(values.get("name"), str) or not values["name"].strip():
            raise AssetToolError("invalid_value", "values.name is required")
        api = target(instance, company)
        try:
            metadata = await asset_metadata(api)
            converted, relations = convert_values(values, ASSET_FIELDS, metadata)
            converted["name"] = converted["name"].strip()
            await check_relations(api, relations)
            converted["is_software_asset"] = True
            asset_id = await api.create(ASSET_MODEL, converted, context=dict(ASSET_CONTEXT))
            created = await api.read(ASSET_MODEL, asset_id, ["sam_asset_code", "sam_next_review_date"],
                                     context=dict(ASSET_CONTEXT))
            wanted = converted.get("sam_next_review_date")
            if "sam_next_review_date" in converted and created.get("sam_next_review_date") != wanted:
                # Guard against a recompute replacing the sent value at creation.
                await api.write(ASSET_MODEL, asset_id, {"sam_next_review_date": wanted},
                                context=dict(ASSET_CONTEXT))
                created["sam_next_review_date"] = wanted
            return {"asset_id": asset_id, "sam_asset_code": created.get("sam_asset_code"),
                    "sam_next_review_date": created.get("sam_next_review_date")}
        finally:
            await api.close()

    @mcp.tool()
    async def update_information_asset(instance: str, asset_id: int, values: dict[str, Any], ctx: Context,
                                       company: CompanyArg = None) -> dict[str, Any]:
        """Update an information asset with the same field rules as create_information_asset.

        null clears a field; a many2many list replaces the whole set. Odoo refuses to change an
        assigned sam_asset_code. Changing category_id re-applies the new category's defaults to
        classification, deployment model, sourcing, retention and expiry action unless they are
        sent too; changing sam_last_review_date recomputes sam_next_review_date unless it is sent.
        Works on archived assets.

        The same maintenance fields as create are accepted (sam_expiry_date, warranty_date,
        effective_date, assign_date, scrap_date, cost, partner_ref, model, serial_no,
        maintenance_team_id, technology_type_id, implementation_type_id, sam_ai_risk_category,
        sam_ai_role). effective_date is required by Odoo and sam_expiry_date is tracked (it appears
        in the chatter) when the module gives it tracking. owner_user_id is read-only where
        hr_maintenance is installed: set the owner with equipment_assign_to="employee" and
        employee_id instead (find an employee with search_information_asset_employees).

        The recurring cost fields of create are accepted too (sam_recurring, sam_license_model,
        sam_billing_cycle, sam_flat_cost, sam_purchased_seats, sam_seat_unit_cost,
        sam_estimated_usage_qty, sam_usage_uom, sam_usage_unit_cost, sam_notice_period_days,
        sam_auto_renew); on
        save the module empties the fields of the license models the asset does not use, so
        changing sam_license_model drops the amounts of the previous model. The forecast is
        generated only with sam_recurring, a sam_billing_cycle, sam_expiry_date on or after today,
        a cost per cycle above 0 and sam_lifecycle_state other than retired; sam_expiry_date sets
        the billing day (payments fall on it plus or minus whole cycles). With sam_auto_renew false
        the contract ends on sam_expiry_date: the forecast stops at that date (nothing on it or
        after it) and sam_cancellation_deadline is empty. sam_cycle_cost,
        sam_cancellation_deadline and sam_currency_id are read-only (see get_information_asset).
        """
        require_tool_access("update_information_asset", instance)
        asset_id = _positive_id(asset_id, "asset_id")
        if isinstance(values, dict) and "name" in values and (
                not isinstance(values["name"], str) or not values["name"].strip()):
            raise AssetToolError("invalid_value", "name must not be empty")
        api = target(instance, company)
        try:
            metadata = await asset_metadata(api)
            converted, relations = convert_values(values, ASSET_FIELDS, metadata)
            await require_asset(api, asset_id)
            await check_relations(api, relations)
            return {"updated": await api.write(ASSET_MODEL, asset_id, converted,
                                               context=dict(ASSET_CONTEXT, active_test=False))}
        finally:
            await api.close()

    async def set_asset_active(tool: str, instance: str, asset_id: int, company: str | None,
                               active: bool) -> dict[str, Any]:
        require_tool_access(tool, instance)
        asset_id = _positive_id(asset_id, "asset_id")
        api = target(instance, company)
        try:
            await require_asset(api, asset_id)
            await api.write(ASSET_MODEL, asset_id, {"active": active},
                            context=dict(ASSET_CONTEXT, active_test=False))
            return {"asset_id": asset_id, "active": active}
        finally:
            await api.close()

    @mcp.tool()
    async def archive_information_asset(instance: str, asset_id: int, ctx: Context,
                                        company: CompanyArg = None) -> dict[str, Any]:
        """Archive an information asset (assets are never deleted)."""
        return await set_asset_active("archive_information_asset", instance, asset_id, company, False)

    @mcp.tool()
    async def unarchive_information_asset(instance: str, asset_id: int, ctx: Context,
                                          company: CompanyArg = None) -> dict[str, Any]:
        """Reactivate an archived information asset."""
        return await set_asset_active("unarchive_information_asset", instance, asset_id, company, True)

    async def request_metadata(api: OdooJson2) -> dict[str, Any]:
        return await api.fields_get(REQUEST_MODEL, FIELD_ATTRIBUTES)

    async def request_read_fields(api: OdooJson2) -> list[str]:
        # employee_id exists only with hr_maintenance: read only what the database has.
        metadata = await request_metadata(api)
        return [field for field in REQUEST_READ_FIELDS if field == "id" or field in metadata]

    async def require_request(api: OdooJson2, request_id: int) -> dict[str, Any]:
        try:
            record = await api.read(REQUEST_MODEL, request_id, ["id", "is_software_asset", "archive"],
                                    context=dict(REQUEST_CONTEXT))
        except OdooAccessError:
            raise
        except Exception:
            raise AssetToolError("invalid_request", f"Request {request_id} does not exist")
        if not record.get("id") or not record.get("is_software_asset"):
            if not record.get("id"):
                raise AssetToolError("invalid_request", f"Request {request_id} does not exist")
            raise AssetToolError("out_of_scope",
                                 f"Request {request_id} is not a software asset maintenance request")
        return record

    @mcp.tool()
    async def list_maintenance_stages(instance: str, ctx: Context,
                                      company: CompanyArg = None) -> list[dict[str, Any]]:
        """List maintenance request stages (id, name, sequence, done, fold), ordered by sequence then name."""
        require_tool_access("list_maintenance_stages", instance)
        api = target(instance, company)
        try:
            return await api.search_read(STAGE_MODEL, [], ["id", "name", "sequence", "done", "fold"],
                                         1000, "sequence asc, name asc, id asc")
        finally:
            await api.close()

    @mcp.tool()
    async def list_maintenance_teams(instance: str, ctx: Context,
                                     company: CompanyArg = None) -> list[dict[str, Any]]:
        """List maintenance teams (id, name)."""
        require_tool_access("list_maintenance_teams", instance)
        api = target(instance, company)
        try:
            return await api.search_read(MAINTENANCE_TEAM_MODEL, [], ["id", "name"], 1000, "name asc, id asc")
        finally:
            await api.close()

    @mcp.tool()
    async def search_asset_maintenance_requests(
        instance: str, ctx: Context, asset_id: int | None = None, stage_id: int | None = None,
        maintenance_type: str | None = None, done: bool | None = None, date_from: str | None = None,
        date_to: str | None = None, include_archived: bool = False, limit: int = 20, offset: int = 0,
        company: CompanyArg = None,
    ) -> list[dict[str, Any]]:
        """Search software asset maintenance requests (is_software_asset only, assets in scope).

        `asset_id` filters by the asset, `stage_id` by the stage, `maintenance_type` by its
        technical value (see list_information_asset_options), `done` by the closed flag.
        `date_from`/`date_to` filter by schedule_date, or request_date when there is none, and
        are inclusive (YYYY-MM-DD). Returns id, name, equipment_id, stage_id, maintenance_type,
        done, kanban_state, schedule_date, request_date and archive, ordered by schedule_date.
        Archived requests (archive = true) are left out unless include_archived is true."""
        require_tool_access("search_asset_maintenance_requests", instance)
        domain: list = [["is_software_asset", "=", True]]
        if asset_id is not None:
            domain.append(["equipment_id", "=", _positive_id(asset_id, "asset_id")])
        if stage_id is not None:
            domain.append(["stage_id", "=", _positive_id(stage_id, "stage_id")])
        if done is not None:
            domain.append(["done", "=", done])
        if not include_archived:
            # maintenance.request has no `active` field: it archives with `archive`.
            domain.append(["archive", "=", False])
        domain += _maintenance_date_domain(date_from, date_to)
        if maintenance_type is not None:
            api0 = target(instance, company)
            try:
                metadata = await request_metadata(api0)
                if maintenance_type not in selection_values(metadata, "maintenance_type"):
                    options = ", ".join(sorted(selection_values(metadata, "maintenance_type")))
                    raise AssetToolError("invalid_selection",
                                         f"maintenance_type must be one of: {options}")
            finally:
                await api0.close()
            domain.append(["maintenance_type", "=", maintenance_type])
        limit, offset = _limit(limit), _offset(offset)
        api = target(instance, company)
        try:
            return await api.search_read(
                REQUEST_MODEL, domain, REQUEST_SEARCH_FIELDS, limit,
                "schedule_date desc, id desc", context=dict(REQUEST_CONTEXT), offset=offset,
            )
        finally:
            await api.close()

    @mcp.tool()
    async def get_asset_maintenance_request(instance: str, request_id: int, ctx: Context,
                                            company: CompanyArg = None) -> dict[str, Any]:
        """Read one software asset maintenance request: the allowed fields plus id, done, close_date
        and duration. Relations come back as [id, name]."""
        require_tool_access("get_asset_maintenance_request", instance)
        request_id = _positive_id(request_id, "request_id")
        api = target(instance, company)
        try:
            await require_request(api, request_id)
            return await api.read(REQUEST_MODEL, request_id, await request_read_fields(api),
                                  context=dict(REQUEST_CONTEXT))
        finally:
            await api.close()

    @mcp.tool()
    async def create_asset_maintenance_request(instance: str, values: dict[str, Any], ctx: Context,
                                               company: CompanyArg = None) -> dict[str, Any]:
        """Create a software asset maintenance request (is_software_asset is always set).

        `values` takes only: name (required), equipment_id (required, an asset in scope),
        description, request_date, maintenance_type (corrective/preventive), priority, schedule_date,
        schedule_end, user_id (the technician), maintenance_team_id, recurring_maintenance,
        repeat_interval, repeat_unit, repeat_type, repeat_until, employee_id (only with hr_maintenance).
        Unknown fields are an error. Selections take the technical value; relations take IDs that
        must exist inside their scope. Dates and times use UTC YYYY-MM-DD HH:MM:SS. In Odoo 19
        duration is computed from schedule_date and schedule_end, so it is not accepted.

        The context default_is_software_asset is required: without it the module hides the request
        from every search. Returns request_id."""
        require_tool_access("create_asset_maintenance_request", instance)
        if not isinstance(values, dict) or not isinstance(values.get("name"), str) or not values["name"].strip():
            raise AssetToolError("invalid_value", "values.name is required")
        api = target(instance, company)
        try:
            metadata = await request_metadata(api)
            converted, relations = convert_values(values, REQUEST_WRITE_FIELDS, metadata)
            converted["name"] = converted["name"].strip()
            await check_relations(api, relations)
            converted["is_software_asset"] = True
            request_id = await api.create(REQUEST_MODEL, converted, context=dict(REQUEST_CONTEXT))
            return {"request_id": request_id}
        finally:
            await api.close()

    @mcp.tool()
    async def update_asset_maintenance_request(instance: str, request_id: int, values: dict[str, Any],
                                               ctx: Context, company: CompanyArg = None) -> dict[str, Any]:
        """Update a software asset maintenance request with the same field rules as create.

        null clears a field. equipment_id, when changed, must point to an asset in scope. Dates and
        times use UTC YYYY-MM-DD HH:MM:SS; duration is computed and not editable. Changing stage_id
        is done with set_asset_maintenance_request_stage, which also reports close_date and any
        recurring next request."""
        require_tool_access("update_asset_maintenance_request", instance)
        request_id = _positive_id(request_id, "request_id")
        if isinstance(values, dict) and "name" in values and (
                not isinstance(values["name"], str) or not values["name"].strip()):
            raise AssetToolError("invalid_value", "name must not be empty")
        api = target(instance, company)
        try:
            metadata = await request_metadata(api)
            converted, relations = convert_values(values, REQUEST_WRITE_FIELDS, metadata)
            await require_request(api, request_id)
            await check_relations(api, relations)
            return {"updated": await api.write(REQUEST_MODEL, request_id, converted,
                                               context=dict(REQUEST_CONTEXT))}
        finally:
            await api.close()

    @mcp.tool()
    async def set_asset_maintenance_request_stage(instance: str, request_id: int, stage_id: int,
                                                  ctx: Context, company: CompanyArg = None) -> dict[str, Any]:
        """Move a software asset maintenance request to a stage (this sets its state).

        stage_id must be a real stage. Returns the resulting request's done, close_date,
        recurring_maintenance and schedule_date plus stage_id.

        Odoo behaviour (19.0): reaching a done stage sets close_date to today; moving back to a
        non-done stage clears it. Every stage change resets kanban_state to normal. When a
        preventive request with recurring_maintenance reaches a done stage, Odoo first creates the
        next occurrence (schedule_date + repeat interval, default stage) and then closes this one;
        its id is returned as next_request_id. Corrective or non-recurring requests create none."""
        require_tool_access("set_asset_maintenance_request_stage", instance)
        request_id = _positive_id(request_id, "request_id")
        stage_id = _positive_id(stage_id, "stage_id")
        api = target(instance, company)
        try:
            await require_request(api, request_id)
            stages = await api.search_read(STAGE_MODEL, [["id", "=", stage_id]], ["id", "done"], 1)
            if not stages:
                raise AssetToolError("invalid_relation", f"Stage {stage_id} does not exist")
            before = await api.read(REQUEST_MODEL, request_id,
                                    ["maintenance_type", "recurring_maintenance", "equipment_id"],
                                    context=dict(REQUEST_CONTEXT))
            may_recur = (stages[0].get("done") and before.get("maintenance_type") == "preventive"
                         and before.get("recurring_maintenance"))
            last_id = request_id
            if may_recur:
                newest = await api.search_read(REQUEST_MODEL, [["is_software_asset", "=", True]], ["id"], 1,
                                               "id desc", context=dict(REQUEST_CONTEXT))
                last_id = max(request_id, newest[0]["id"] if newest else 0)
            await api.write(REQUEST_MODEL, request_id, {"stage_id": stage_id},
                            context=dict(REQUEST_CONTEXT))
            result = await api.read(REQUEST_MODEL, request_id, await request_read_fields(api),
                                    context=dict(REQUEST_CONTEXT))
            response: dict[str, Any] = {
                "request_id": request_id, "stage_id": stage_id,
                "done": result.get("done"), "close_date": result.get("close_date"),
                "recurring_maintenance": result.get("recurring_maintenance"),
                "schedule_date": result.get("schedule_date"), "kanban_state": result.get("kanban_state"),
                "next_request_id": None,
            }
            if may_recur:
                # Only a request created by this write: same asset, newer than every request before it.
                nexts = await api.search_read(
                    REQUEST_MODEL, [["is_software_asset", "=", True],
                                    ["equipment_id", "=", _many2one_id(before.get("equipment_id"))],
                                    ["maintenance_type", "=", "preventive"],
                                    ["id", ">", last_id]],
                    ["id"], 1, "id asc", context=dict(REQUEST_CONTEXT))
                if nexts:
                    response["next_request_id"] = nexts[0]["id"]
            return response
        finally:
            await api.close()

    @mcp.tool()
    async def set_asset_maintenance_request_kanban_state(instance: str, request_id: int, kanban_state: str,
                                                         ctx: Context, company: CompanyArg = None) -> dict[str, Any]:
        """Set the kanban state (normal, blocked or done) of a software asset maintenance request."""
        require_tool_access("set_asset_maintenance_request_kanban_state", instance)
        request_id = _positive_id(request_id, "request_id")
        api = target(instance, company)
        try:
            await require_request(api, request_id)
            metadata = await request_metadata(api)
            if kanban_state not in selection_values(metadata, "kanban_state"):
                options = ", ".join(sorted(selection_values(metadata, "kanban_state")))
                raise AssetToolError("invalid_selection",
                                     f"kanban_state must be one of: {options}")
            await api.write(REQUEST_MODEL, request_id, {"kanban_state": kanban_state},
                            context=dict(REQUEST_CONTEXT))
            return {"request_id": request_id, "kanban_state": kanban_state}
        finally:
            await api.close()

    async def set_request_active(tool: str, instance: str, request_id: int, company: str | None,
                                 active: bool) -> dict[str, Any]:
        require_tool_access(tool, instance)
        request_id = _positive_id(request_id, "request_id")
        api = target(instance, company)
        try:
            await require_request(api, request_id)
            # maintenance.request uses the `archive` field (True = archived), not `active`.
            # Like Odoo's own archive button, archiving also stops the recurrence.
            values: dict[str, Any] = {"archive": not active}
            if not active:
                values["recurring_maintenance"] = False
            await api.write(REQUEST_MODEL, request_id, values, context=dict(REQUEST_CONTEXT))
            return {"request_id": request_id, "archive": not active}
        finally:
            await api.close()

    @mcp.tool()
    async def archive_asset_maintenance_request(instance: str, request_id: int, ctx: Context,
                                                company: CompanyArg = None) -> dict[str, Any]:
        """Archive a software asset maintenance request (requests are never deleted). As Odoo's
        archive button does, this also sets recurring_maintenance to false, so no next occurrence
        is created; unarchiving does not turn it back on."""
        return await set_request_active("archive_asset_maintenance_request", instance, request_id, company, False)

    @mcp.tool()
    async def unarchive_asset_maintenance_request(instance: str, request_id: int, ctx: Context,
                                                  company: CompanyArg = None) -> dict[str, Any]:
        """Reactivate an archived software asset maintenance request."""
        return await set_request_active("unarchive_asset_maintenance_request", instance, request_id, company, True)

    async def category_values(api: OdooJson2, values: Any, lang: str | None,
                              ) -> tuple[dict[str, Any], dict[str, Any]]:
        metadata = await api.fields_get(CATEGORY_MODEL, FIELD_ATTRIBUTES)
        converted, relations = convert_values(values, CATEGORY_FIELDS, metadata)
        await check_relations(api, relations)
        if lang is not None:
            await require_active_lang(api, lang)
        return converted, metadata

    @mcp.tool()
    async def create_information_asset_category(instance: str, values: dict[str, Any], ctx: Context,
                                                lang: str | None = None,
                                                company: CompanyArg = None) -> dict[str, Any]:
        """Create an information asset category (sam_is_software_category is always set).

        `values` takes only: name (required), sam_asset_type, note, sam_default_classification,
        sam_review_interval_months, sam_default_retention_period, sam_default_expiry_action,
        sam_normative_reference. Translatable texts are written in `lang` (default: the Odoo
        user's language). Returns category_id."""
        require_tool_access("create_information_asset_category", instance)
        if lang is not None:
            _lang(lang)
        if not isinstance(values, dict) or not isinstance(values.get("name"), str) or not values["name"].strip():
            raise AssetToolError("invalid_value", "values.name is required")
        api = target(instance, company)
        try:
            converted, _ = await category_values(api, values, lang)
            converted["name"] = converted["name"].strip()
            converted["sam_is_software_category"] = True
            context = {"lang": lang} if lang else None
            return {"category_id": await api.create(CATEGORY_MODEL, converted, context=context)}
        finally:
            await api.close()

    @mcp.tool()
    async def update_information_asset_category(instance: str, category_id: int, values: dict[str, Any],
                                                ctx: Context, lang: str | None = None,
                                                company: CompanyArg = None) -> dict[str, Any]:
        """Update an information asset category with the same field rules as create.

        Translatable texts (name, retention period, expiry action) are written in `lang` only, or
        in en_US (the source value) without `lang`. Writing a Spanish name as en_US renames the
        category for every language without its own translation, so use the language
        search_information_asset_categories reported in matched_langs. null clears a translatable
        text in every language."""
        require_tool_access("update_information_asset_category", instance)
        category_id = _positive_id(category_id, "category_id")
        if lang is not None:
            _lang(lang)
        if isinstance(values, dict) and "name" in values and (
                not isinstance(values["name"], str) or not values["name"].strip()):
            raise AssetToolError("invalid_value", "name must not be empty")
        api = target(instance, company)
        try:
            await require_category(api, category_id)
            converted, metadata = await category_values(api, values, lang)
            # The module's category write() replaces the whole context, dropping `lang`, so
            # translated texts are written as translations rather than through write().
            translated = {field: value for field, value in converted.items()
                          if metadata[field].get("translate") and value is not False}
            plain = {field: value for field, value in converted.items() if field not in translated}
            if plain:
                await api.write(CATEGORY_MODEL, category_id, plain)
            for field, value in translated.items():
                await api.update_field_translations(CATEGORY_MODEL, category_id, field,
                                                    {lang or BASE_LANG: value})
            return {"updated": True}
        finally:
            await api.close()
