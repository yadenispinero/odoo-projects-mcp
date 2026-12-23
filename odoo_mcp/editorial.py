"""Narrow tools for the xopgi_editorial_desk Odoo 19 module."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import re
from typing import Annotated, Any
from urllib.parse import urlsplit

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from .auth import require_tool_access
from .odoo_api import OdooAccessError, OdooApiError, OdooJson2, OdooUserError

PUBLICATION = "editorial.publication"
VARIANT = "editorial.variant"
TRANS = frozenset({"title", "summary", "content", "body", "hashtags", "seo_title",
                   "meta_description", "seo_keywords", "seo_slug"})
PUB_WRITABLE = ("name", "angle", "body", "subject_id", "strategy_id", "campaign_id", "audience_ids",
                "author_id", "editor_id", "approver_id", "deadline", "priority", "stage_id")
VAR_WRITABLE = ("publication_id", "channel_id", "format_id", "brand_id", "dispatcher_id",
                "original_lang_id", "lang_ids", "story_type_id", "responsible_id", *sorted(TRANS),
                "media_type", "visual_brief", "planned_datetime")
PUB_READ = (*PUB_WRITABLE, "id", "distribution_state", "variant_count", "published_count", "funnel_stage", "entity_id")
VAR_READ = (*VAR_WRITABLE, "id", "state", "tracked_url", "frozen_tracked_url", "approved_by_id",
            "approved_date", "published_datetime", "published_url", "external_post_id", "error_message",
            "validation_message", "char_count", "funnel_stage", "campaign_id", "subject_id")
VARIANT_SUMMARY = ("id", "channel_id", "state", "planned_datetime")
PUBLISHED_READ = ("id", "state", "published_url", "external_post_id", "published_datetime", "approved_by_id")
# Variant summaries returned per publication; more are reported with variants_truncated.
MAX_VARIANT_SUMMARY = 100
OPTIONS = {
    "channels": ("editorial.channel", ["id", "name", "platform", "default_format_id", "format_ids", "brand_id",
                                       "dispatcher_id", "lang_ids"]),
    "subjects": ("editorial.subject", ["id", "name"]),
    "strategies": ("editorial.strategy", ["id", "name", "funnel_stage"]),
    "campaigns": ("utm.campaign", ["id", "name"]),
    "audiences": ("editorial.audience", ["id", "name"]),
    "formats": ("editorial.format", ["id", "name"]),
    "brands": ("editorial.brand", ["id", "name"]),
    "publishers": ("editorial.dispatcher", ["id", "name"]),
    "story_types": ("editorial.story.type", ["id", "name"]),
    "stages": ("editorial.stage", ["id", "name"]),
    "languages": ("res.lang", ["id", "name", "code"]),
}
# Publishing plan of each channel (module 0.3.0+): read for external planners such as n8n.
SLOT = "editorial.channel.slot"
PLAN_CHANNEL_FIELDS = ("auto_plan", "plan_tz", "min_gap_days")
MAX_PLAN_CHANNELS = 1000
MAX_PLAN_SLOTS = 5000
# Writable business fields of editorial.channel, taken from the module. Excluded: active (no
# channel archive tool), color (display only), and the computed allowed_format_ids/variant_count.
CHANNEL = "editorial.channel"
CHANNEL_WRITABLE = ("name", "sequence", "platform", "url", "platform_account_id", "brand_id", "dispatcher_id",
                    "lang_id", "lang_ids", "format_ids", "default_format_id", "utm_source_id", "utm_medium_id",
                    "asset_ref", "audience_ids", "audience_description", "content_focus", "promotion_strategy",
                    "tone", "narrator", "preferred_cta", "words_to_avoid", "mandatory_hashtags", "emoji_usage",
                    "action_button", "action_button_url", "design_guidelines_url")
CHANNEL_URLS = frozenset({"url", "action_button_url", "design_guidelines_url"})
CHANNEL_READ = ("id", *CHANNEL_WRITABLE, "active")
# Writable catalogs: key -> (model, allowlist, URL fields). Stages and languages stay read-only.
CATALOGS: dict[str, tuple[str, tuple[str, ...], frozenset[str]]] = {
    "subjects": ("editorial.subject", ("name", "url", "identity_url", "technical_info_url", "description",
                                       "brand_id", "entity_id"),
                 frozenset({"url", "identity_url", "technical_info_url"})),
    "strategies": ("editorial.strategy", ("name", "sequence", "funnel_stage", "description"), frozenset()),
    "audiences": ("editorial.audience", ("name", "description", "needs", "key_messages", "tone", "preferred_cta",
                                         "words_to_avoid"), frozenset()),
    "formats": ("editorial.format", ("name", "sequence", "min_chars", "max_chars", "needs_image", "image_spec",
                                     "needs_hashtags", "hashtag_min", "hashtag_max", "content_location",
                                     "writing_guidelines"), frozenset()),
    "brands": ("editorial.brand", ("name", "website", "colors", "text_color", "background_color", "typography",
                                   "identity_manual_url", "partner_id", "notes"),
               frozenset({"website", "identity_manual_url"})),
    "publishers": ("editorial.dispatcher", ("name", "sequence", "kind"), frozenset()),
    "story_types": ("editorial.story.type", ("name", "description"), frozenset()),
    "campaigns": ("utm.campaign", ("name",), frozenset()),
}
REFERENCE = "editorial.reference"
REFERENCE_READ = ("id", "name", "url", "role", "kind", "provider", "external_id", "publication_id", "variant_id",
                  "notes")
# References returned with one publication.
MAX_REFERENCES = 100
MAX_LIMIT = 100
MAX_ERROR_MESSAGE = 2000
VARIANT_STATES = frozenset({"draft", "ready", "written", "waiting_media", "waiting_translation",
                            "approved", "scheduled", "uploaded", "published", "error", "discarded"})
STATE_ACTIONS = {
    "ready": "action_ready",
    "written": "action_written",
    "waiting_media": "action_waiting_media",
    "waiting_translation": "action_waiting_translation",
    "discarded": "action_discard",
    "draft": "action_reset_draft",
}
# State each model method moves a variant to.
ACTION_TARGETS = {
    **{action: state for state, action in STATE_ACTIONS.items()},
    "action_schedule": "scheduled",
    "action_mark_uploaded": "uploaded",
    "mark_published": "published",
    "mark_error": "error",
}
# Allowed state changes, copied from the module's TRANSITIONS. Used only to pick the error code
# after Odoo has rejected a call; Odoo itself always decides the transition.
TRANSITIONS = {
    "draft": {"ready", "written", "discarded"},
    "ready": {"draft", "written", "discarded", "error"},
    "written": {"draft", "ready", "waiting_media", "waiting_translation", "approved", "discarded"},
    "waiting_media": {"written", "error", "discarded"},
    "waiting_translation": {"written", "error", "discarded"},
    "approved": {"written", "scheduled", "uploaded", "published", "discarded"},
    "scheduled": {"approved", "uploaded", "published", "error", "discarded"},
    "uploaded": {"scheduled", "published", "error", "discarded"},
    "published": {"error"},
    "error": {"draft", "ready", "written", "scheduled", "discarded"},
    "discarded": {"draft"},
}
MISSING_ERROR = "odoo.exceptions.MissingError"
# Odoo refuses these target states for a variant without an approver.
APPROVAL_REQUIRED_STATES = frozenset({"scheduled", "uploaded", "published"})
# The module keeps these fields unchanged while a variant is published or discarded.
LOCKED_STATES = frozenset({"published", "discarded"})
LOCKED_FIELDS = frozenset({"title", "summary", "content", "body", "hashtags", "format_id", "channel_id",
                           "brand_id", "story_type_id", "original_lang_id", "lang_ids", "planned_datetime",
                           "dispatcher_id", "seo_title", "seo_slug", "seo_keywords", "meta_description",
                           "media_type", "visual_brief"})
REVIEW_ONLY_STATES = {"approved": "Approval is a human-only action and cannot be set through this tool",
                      "scheduled": "Use schedule_editorial_variant to schedule an approved variant",
                      "uploaded": "Use mark_editorial_variant_uploaded to mark an uploaded variant",
                      "published": "Use mark_editorial_variant_published to record publication",
                      "error": "Use mark_editorial_variant_error to record a publishing error"}

COMPANY_DESCRIPTION = (
    "Exact Odoo company name. Required when multiple companies are available; "
    "omit only when exactly one is available."
)
CompanyArg = Annotated[str | None, Field(description=COMPANY_DESCRIPTION)]


class EditorialError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def _id(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EditorialError("invalid_value", f"{label} must be a positive integer")
    return value


def _limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LIMIT:
        raise EditorialError("invalid_value", f"limit must be between 1 and {MAX_LIMIT}")
    return value


def _offset(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EditorialError("invalid_value", "offset must be zero or a positive integer")
    return value


def _date(value: Any, label: str) -> str:
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise EditorialError("invalid_date", f"{label} must use YYYY-MM-DD") from None
    return value


def _utc(value: str, label: str = "datetime") -> tuple[str, str]:
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError
    except (TypeError, ValueError):
        raise EditorialError("invalid_datetime", f"{label} must be ISO 8601 with an explicit UTC offset") from None
    raw_offset = dt.strftime("%z")
    offset = raw_offset[:3] + ":" + raw_offset[3:] if raw_offset else "Z"
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), offset


async def _model_missing(api: OdooJson2, model: str) -> bool:
    """True only when Odoo confirms that the model is not installed."""
    try:
        rows = await api.search_read("ir.model", [["model", "=", model]], ["id"], 1)
    except OdooApiError:
        return False
    return not rows


async def _meta(api: OdooJson2, model: str) -> dict[str, Any]:
    try:
        return await api.fields_get(model, ["type", "relation", "selection", "readonly", "translate", "size"])
    except OdooAccessError:
        raise
    except OdooApiError as exc:
        if await _model_missing(api, model):
            raise EditorialError("module_not_installed",
                                 f"{model} does not exist: xopgi_editorial_desk is not installed") from exc
        raise


def _fields(meta: dict[str, Any], wanted: tuple[str, ...]) -> list[str]:
    """Keep the requested fields this database has; Odoo fails a read naming a missing one."""
    return [field for field in wanted if field == "id" or field in meta]


def _variant_ids(values: Any) -> list[int]:
    if not isinstance(values, list) or not values:
        raise EditorialError("invalid_value", "variant_ids must be a non-empty list of positive integer IDs")
    if len(values) > MAX_LIMIT:
        raise EditorialError("invalid_value", f"variant_ids cannot contain more than {MAX_LIMIT} IDs")
    ids = [_id(value, "variant_ids item") for value in values]
    if len(ids) != len(set(ids)):
        raise EditorialError("invalid_value", "variant_ids must not contain duplicates")
    return ids


def _state_error(exc: OdooApiError, ids: list[int], target: str,
                 before: dict[int, dict[str, Any]]) -> Exception:
    """Give an Odoo failure of a state method a stable code.

    The code comes from the states read before the call, never from Odoo's message, which is
    translated to the Odoo user's language. Odoo's message is kept in the error text.
    """
    if isinstance(exc, OdooAccessError):
        return exc
    states = {record_id: before.get(record_id, {}).get("state") for record_id in ids}
    if not isinstance(exc, OdooUserError):
        return EditorialError("odoo_error", f"{exc}. Affected variant IDs: {ids}; "
                                            "Odoo's result could not be confirmed")
    if exc.odoo_name == MISSING_ERROR:
        code = "not_found"
    else:
        # Odoo checks the transition first and the approver second.
        blocked = [record_id for record_id in ids if states[record_id] != target
                   and target not in TRANSITIONS.get(states[record_id], set())]
        unapproved = [record_id for record_id in ids
                      if states[record_id] != target and not before.get(record_id, {}).get("approved_by_id")]
        code = ("not_approved" if target in APPROVAL_REQUIRED_STATES and unapproved and not blocked
                else "invalid_transition")
    return EditorialError(code, f"{exc}. Requested state: {target}; states before the call: {states}. "
                                f"Failed variant IDs: {ids}; Odoo applied no changes to this batch")


def _write_error(exc: OdooApiError, state: Any, fields: set[str]) -> Exception:
    """Give an Odoo failure of a variant write a stable code from the state read before it."""
    if not isinstance(exc, OdooUserError):
        return exc
    if exc.odoo_name == MISSING_ERROR:
        return EditorialError("not_found", f"{exc}. Odoo applied no changes")
    if state in LOCKED_STATES and fields & LOCKED_FIELDS:
        locked = ", ".join(sorted(fields & LOCKED_FIELDS))
        return EditorialError("variant_locked", f"{exc}. The variant is {state}; these fields cannot "
                                                f"change: {locked}. Odoo applied no changes")
    return EditorialError("odoo_user_error", f"{exc}. Odoo applied no changes")


async def _variants_before(api: OdooJson2, meta: dict[str, Any], ids: list[int]) -> dict[int, dict[str, Any]]:
    rows = await api.search_read(VARIANT, [["id", "in", ids]],
                                 _fields(meta, ("id", "state", "approved_by_id", "planned_datetime",
                                                "published_datetime")),
                                 len(ids), "id asc")
    before = {row["id"]: row for row in rows}
    missing = [record_id for record_id in ids if record_id not in before]
    if missing:
        raise EditorialError("not_found", f"Variant IDs are unknown or inaccessible: {missing}")
    return before


async def _run_variant_action(api: OdooJson2, meta: dict[str, Any], action: str, ids: list[int],
                              before: dict[int, dict[str, Any]] | None = None,
                              **kwargs: Any) -> list[dict[str, Any]]:
    if before is None:
        before = await _variants_before(api, meta, ids)
    try:
        await api.call(VARIANT, action, {"ids": ids, **kwargs})
    except OdooApiError as exc:
        raise _state_error(exc, ids, ACTION_TARGETS[action], before) from exc
    rows = await api.search_read(VARIANT, [["id", "in", ids]], ["id", "state"], len(ids), "id asc")
    by_id = {row["id"]: row for row in rows}
    return [by_id[record_id] for record_id in ids if record_id in by_id]


def _http_url(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EditorialError("invalid_url", f"{label} must be an absolute http or https URL")
    try:
        parsed = urlsplit(value)
        valid = parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname) and parsed.username is None and parsed.password is None
    except ValueError:
        valid = False
    if not valid or any(ch.isspace() for ch in value):
        raise EditorialError("invalid_url", f"{label} must be an absolute http or https URL")
    return value


def _language_id(rows: list[dict[str, Any]], lang: str) -> int | None:
    return next((row["id"] for row in rows if row.get("code") == lang), None)


async def _exists(api: OdooJson2, model: str, ids: set[int]) -> None:
    if not ids:
        return
    rows = await api.search_read(model, [["id", "in", sorted(ids)]], ["id"], len(ids), "id asc")
    found = {row["id"] for row in rows}
    missing = sorted(ids - found)
    if missing:
        raise EditorialError("invalid_relation", f"Unknown or inaccessible {model} ID(s): {missing}")


async def _convert(api: OdooJson2, model: str, values: Any, allowed: tuple[str, ...], *, create: bool,
                   meta: dict[str, Any] | None = None, urls: frozenset[str] = frozenset()) -> dict[str, Any]:
    if not isinstance(values, dict) or not values:
        raise EditorialError("empty_values", "values must be a non-empty object")
    unknown = sorted(set(values) - set(allowed))
    if unknown:
        raise EditorialError("unknown_field", f"Fields not allowed: {', '.join(unknown)}")
    if meta is None:
        meta = await _meta(api, model)
    converted: dict[str, Any] = {}
    checks: dict[str, set[int]] = {}
    for field, value in values.items():
        info = meta.get(field)
        if not info:
            raise EditorialError("field_unavailable", f"Field {field} is not available in this Odoo database")
        if info.get("readonly"):
            raise EditorialError("field_unavailable", f"Field {field} is read-only in this Odoo database")
        if field in {"publication_id", "channel_id"} and not create:
            raise EditorialError("unknown_field", f"{field} can only be set when creating a variant")
        kind = info.get("type")
        if kind in ("many2one",):
            if value is None:
                converted[field] = False
            else:
                rid = _id(value, field); converted[field] = rid
                checks.setdefault(info["relation"], set()).add(rid)
        elif kind == "many2many":
            if not isinstance(value, list) or any(isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in value):
                raise EditorialError("invalid_value", f"{field} must be a list of positive integer IDs")
            converted[field] = [[6, 0, value]]
            checks.setdefault(info["relation"], set()).update(value)
        elif kind in {"char", "text", "html"}:
            if value is not None and not isinstance(value, str):
                raise EditorialError("invalid_value", f"{field} must be a string or null")
            if field in urls and value is not None:
                _http_url(value, field)
            converted[field] = value if value is not None else False
        elif kind == "integer":
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise EditorialError("invalid_value", f"{field} must be a non-negative integer or null")
            converted[field] = value if value is not None else False
        elif kind == "date":
            converted[field] = False if value is None else _date(value, field)
        elif kind == "selection":
            keys = {str(item[0]) for item in info.get("selection", []) if item}
            if value is not None and (not isinstance(value, str) or value not in keys):
                raise EditorialError("invalid_selection", f"{field} must be one of: {', '.join(sorted(keys))}")
            converted[field] = value or False
        elif kind == "boolean":
            if not isinstance(value, bool): raise EditorialError("invalid_value", f"{field} must be boolean")
            converted[field] = value
        elif kind == "datetime":
            converted[field] = False if value is None else _utc(value)[0]
        else:
            raise EditorialError("field_unavailable", f"Field type {kind!r} for {field} is not supported")
    for relation, ids in checks.items():
        await _exists(api, relation, ids)
    return converted


def _odoo_user_error(exc: OdooUserError) -> EditorialError:
    """Keep Odoo's message; the code comes from the exception class, not from its wording."""
    if exc.odoo_name == MISSING_ERROR:
        return EditorialError("not_found", f"{exc}. Odoo applied no changes")
    return EditorialError("odoo_user_error", f"{exc}. Odoo applied no changes")


def _check_required(values: dict[str, Any], required: tuple[str, ...], create: bool) -> None:
    """Required fields must be present on create and can never be cleared or blank."""
    for field in required:
        if field not in values:
            if create:
                raise EditorialError("invalid_value", f"{field} is required")
            continue
        value = values[field]
        if value is None or (isinstance(value, str) and not value.strip()):
            raise EditorialError("invalid_value", f"{field} is required and cannot be empty")


async def _save_record(api: OdooJson2, model: str, record_id: int | None, values: Any,
                       allowed: tuple[str, ...], urls: frozenset[str], required: tuple[str, ...],
                       read_fields: tuple[str, ...]) -> dict[str, Any]:
    """Create (record_id None) or update one catalog-like record and read it back."""
    meta = await _meta(api, model)
    create = record_id is None
    converted = await _convert(api, model, values, allowed, create=create, meta=meta, urls=urls)
    _check_required(values, required, create)
    try:
        if create:
            record_id = await api.create(model, converted)
        else:
            await api.write(model, record_id, converted)
    except OdooUserError as exc:
        raise _odoo_user_error(exc) from exc
    return await api.read(model, record_id, _fields(meta, read_fields))


def _catalog(catalog: Any) -> tuple[str, tuple[str, ...], frozenset[str]]:
    if not isinstance(catalog, str) or catalog not in CATALOGS:
        raise EditorialError("invalid_value", f"catalog must be one of: {', '.join(CATALOGS)}")
    return CATALOGS[catalog]


async def _set_publication_active(api: OdooJson2, publication_id: int, active: bool) -> dict[str, Any]:
    meta = await _meta(api, PUBLICATION)
    if "active" not in meta:
        raise EditorialError("field_unavailable", "editorial.publication has no active field in this database")
    try:
        await api.write(PUBLICATION, publication_id, {"active": active})
    except OdooUserError as exc:
        raise _odoo_user_error(exc) from exc
    return await api.read(PUBLICATION, publication_id, ["id", "active"], context={"active_test": False})


async def _lang(api: OdooJson2, lang: str | None) -> dict[str, str]:
    if lang is None: return {}
    if not isinstance(lang, str) or not lang:
        raise EditorialError("invalid_language", "lang must be an active res.lang code")
    rows = await api.search_read("res.lang", [["active", "=", True], ["code", "=", lang]], ["id"], 1)
    if not rows: raise EditorialError("invalid_language", f"Language {lang!r} is not active")
    return {"lang": lang}


async def _attach_variants(api: OdooJson2, var_meta: dict[str, Any], publications: list[dict[str, Any]]) -> None:
    """Add up to MAX_VARIANT_SUMMARY variant summaries to each publication.

    One query serves every publication; variants_truncated says when a publication has more.
    """
    if not publications:
        return
    fields = _fields(var_meta, (*VARIANT_SUMMARY, "publication_id"))
    pub_ids = [row["id"] for row in publications]
    per_pub = MAX_VARIANT_SUMMARY + 1
    total = per_pub * len(pub_ids)
    rows = await api.search_read(VARIANT, [["publication_id", "in", pub_ids]], fields, total,
                                 "publication_id asc, id asc")
    groups: dict[int, list[dict[str, Any]]] = {pub_id: [] for pub_id in pub_ids}
    if len(rows) >= total:
        # The shared limit may have cut some publications short: read each one on its own.
        for pub_id in pub_ids:
            groups[pub_id] = await api.search_read(VARIANT, [["publication_id", "=", pub_id]], fields,
                                                   per_pub, "id asc")
    else:
        for row in rows:
            pub = row.get("publication_id")
            pub_id = pub[0] if isinstance(pub, (list, tuple)) and pub else pub
            if pub_id in groups:
                groups[pub_id].append(row)
    for publication in publications:
        variants = groups[publication["id"]]
        for row in variants:
            row.pop("publication_id", None)
        publication["variants"] = variants[:MAX_VARIANT_SUMMARY]
        publication["variants_truncated"] = len(variants) > MAX_VARIANT_SUMMARY


def register_editorial_tools(mcp: FastMCP, target: Callable[..., OdooJson2]) -> None:
    def api_for(instance: str, company: str | None) -> OdooJson2:
        api = target(instance, company)
        if api.instance.api_type != "json2":
            raise EditorialError("unsupported_api", "Editorial Desk tools require an Odoo 19 JSON-2 connection")
        return api

    @mcp.tool()
    async def list_editorial_options(instance: str, ctx: Context, catalog: str | None = None,
                                     company: CompanyArg = None, include_archived: bool = False,
                                     details: bool = False) -> dict[str, Any]:
        """List IDs and labels from Editorial Desk catalogs and active languages.

        include_archived=True also lists archived records of catalogs that can be archived, each
        row then carrying its active flag, so a caller can match existing names before creating.
        details=True also returns the fields each catalog can be edited with (for channels, their
        style; for formats, lengths, hashtags and writing guidelines). Languages are always the
        active ones."""
        require_tool_access("list_editorial_options", instance)
        if catalog is not None and catalog not in OPTIONS: raise EditorialError("invalid_value", "Unknown catalog")
        if not isinstance(include_archived, bool):
            raise EditorialError("invalid_value", "include_archived must be boolean")
        if not isinstance(details, bool):
            raise EditorialError("invalid_value", "details must be boolean")
        api = api_for(instance, company)
        try:
            await _meta(api, VARIANT)
            result = {}
            for key, (model, fields) in OPTIONS.items():
                if catalog is None or catalog == key:
                    meta = await _meta(api, model)
                    wanted = tuple(fields)
                    if details and key == "channels":
                        wanted = (*wanted, *(f for f in CHANNEL_WRITABLE if f not in wanted))
                    elif details and key in CATALOGS:
                        wanted = (*wanted, *(f for f in CATALOGS[key][1] if f not in wanted))
                    available = _fields(meta, wanted)
                    context = None
                    if include_archived and key != "languages" and "active" in meta:
                        available.append("active")
                        context = {"active_test": False}
                    result[key] = await api.search_read(model, [["active", "=", True]] if key == "languages" else [],
                                                        available, 1000, "name asc, id asc", context=context)
            return result
        finally: await api.close()

    @mcp.tool()
    async def get_editorial_planning_config(instance: str, ctx: Context,
                                            company: CompanyArg = None) -> dict[str, Any]:
        """Read the publishing plan of the active channels and whether each format takes a slot.

        Each channel returns auto_plan, plan_tz (time zone of its slots), min_gap_days (0 = no
        minimum) and slots: [{weekday: 1 Monday..7 Sunday, hour: "HH:MM" local time}], sorted.
        Formats return takes_slot (false for comments). Read-only: choosing dates stays in the
        caller. With a module version without these fields, supported is false and the values
        are null."""
        require_tool_access("get_editorial_planning_config", instance); api = api_for(instance, company)
        try:
            await _meta(api, VARIANT)
            channel_meta = await _meta(api, CHANNEL)
            format_meta = await _meta(api, "editorial.format")
            supported = "slot_ids" in channel_meta
            plan_fields = [field for field in PLAN_CHANNEL_FIELDS if field in channel_meta]
            channels = await api.search_read(CHANNEL, [], ["id", "name", "platform", *plan_fields],
                                             MAX_PLAN_CHANNELS, "sequence asc, name asc, id asc")
            slots: dict[int, list[dict[str, Any]]] = {}
            if supported and channels:
                rows = await api.search_read(SLOT, [["channel_id", "in", [c["id"] for c in channels]]],
                                             ["id", "channel_id", "weekday", "hour"], MAX_PLAN_SLOTS,
                                             "channel_id asc, weekday asc, hour asc, id asc")
                for row in rows:
                    channel = row.get("channel_id")
                    channel_id = channel[0] if isinstance(channel, list) else channel
                    minutes = round(float(row.get("hour") or 0) * 60)
                    slots.setdefault(channel_id, []).append(
                        {"weekday": int(row["weekday"]), "hour": "%02d:%02d" % divmod(minutes, 60)})
            for channel in channels:
                for field in PLAN_CHANNEL_FIELDS:
                    value = channel.get(field) if field in plan_fields else None
                    channel[field] = None if field == "plan_tz" and value is False else value
                channel["slots"] = slots.get(channel["id"], []) if supported else None
            format_fields = ["id", "name", *(["takes_slot"] if "takes_slot" in format_meta else [])]
            formats = await api.search_read("editorial.format", [], format_fields, 1000, "sequence asc, name asc, id asc")
            for row in formats:
                row.setdefault("takes_slot", None)
            return {"supported": supported, "channels": channels, "formats": formats}
        finally: await api.close()

    @mcp.tool()
    async def create_editorial_channel(instance: str, values: dict[str, Any], ctx: Context,
                                       company: CompanyArg = None) -> dict[str, Any]:
        """Create a publishing channel from the channel field allowlist; name and platform are required.

        URL fields must be absolute http(s). Many2many lists (lang_ids, format_ids, audience_ids)
        set the whole list. Odoo adds the main language to lang_ids and the default format to a
        non-empty format_ids, and fills a missing UTM source/medium from the name and platform."""
        require_tool_access("create_editorial_channel", instance); api = api_for(instance, company)
        try:
            return await _save_record(api, CHANNEL, None, values, CHANNEL_WRITABLE, CHANNEL_URLS,
                                      ("name", "platform"), CHANNEL_READ)
        finally: await api.close()

    @mcp.tool()
    async def update_editorial_channel(instance: str, channel_id: int, values: dict[str, Any], ctx: Context,
                                       company: CompanyArg = None) -> dict[str, Any]:
        """Update caller-selected channel fields; many2many lists replace the whole list."""
        require_tool_access("update_editorial_channel", instance); rid = _id(channel_id, "channel_id")
        api = api_for(instance, company)
        try:
            return await _save_record(api, CHANNEL, rid, values, CHANNEL_WRITABLE, CHANNEL_URLS,
                                      ("name", "platform"), CHANNEL_READ)
        finally: await api.close()

    @mcp.tool()
    async def create_editorial_catalog_item(instance: str, catalog: str, values: dict[str, Any], ctx: Context,
                                            company: CompanyArg = None) -> dict[str, Any]:
        """Create one record in a catalog: subjects, strategies, audiences, formats, brands,
        publishers, story_types, or campaigns (name only). name is required; each catalog has
        its own field allowlist. Stages and languages cannot be created."""
        require_tool_access("create_editorial_catalog_item", instance)
        model, allowed, urls = _catalog(catalog)
        api = api_for(instance, company)
        try:
            return await _save_record(api, model, None, values, allowed, urls, ("name",), ("id", *allowed, "active"))
        finally: await api.close()

    @mcp.tool()
    async def update_editorial_catalog_item(instance: str, catalog: str, item_id: int, values: dict[str, Any],
                                            ctx: Context, company: CompanyArg = None) -> dict[str, Any]:
        """Update caller-selected fields of one catalog record (same catalogs and allowlists as create)."""
        require_tool_access("update_editorial_catalog_item", instance)
        model, allowed, urls = _catalog(catalog); rid = _id(item_id, "item_id")
        api = api_for(instance, company)
        try:
            return await _save_record(api, model, rid, values, allowed, urls, ("name",), ("id", *allowed, "active"))
        finally: await api.close()

    @mcp.tool()
    async def create_editorial_reference(instance: str, publication_id: int, url: str, role: str, ctx: Context,
                                         name: str | None = None, variant_id: int | None = None,
                                         kind: str | None = None, company: CompanyArg = None,
                                         notes: str | None = None) -> dict[str, Any]:
        """Link an external http(s) URL to a publication and optionally one of its variants.

        role is source, draft, media, or other; optional kind is document, image, video, audio,
        page, folder, or other (Odoo's default: document); optional notes is plain text. Odoo
        fills an empty name from the URL."""
        require_tool_access("create_editorial_reference", instance)
        values: dict[str, Any] = {"publication_id": _id(publication_id, "publication_id"),
                                  "url": _http_url(url, "url"), "role": role}
        if name is not None: values["name"] = name
        if kind is not None: values["kind"] = kind
        if notes is not None:
            if not isinstance(notes, str): raise EditorialError("invalid_value", "notes must be text")
            values["notes"] = notes
        if variant_id is not None: values["variant_id"] = _id(variant_id, "variant_id")
        api = api_for(instance, company)
        try:
            meta = await _meta(api, REFERENCE)
            converted = await _convert(api, REFERENCE, values, tuple(values), create=True, meta=meta)
            _check_required(values, ("role",), True)
            if "name" in values and not (converted.get("name") or "").strip():
                raise EditorialError("invalid_value", "name cannot be empty; omit it to let Odoo fill it")
            if variant_id is not None:
                rows = await api.search_read(VARIANT, [["id", "=", values["variant_id"]]],
                                             ["id", "publication_id"], 1)
                pub = rows[0].get("publication_id") if rows else None
                pub_id = pub[0] if isinstance(pub, (list, tuple)) and pub else pub
                if pub_id != values["publication_id"]:
                    raise EditorialError("invalid_relation", f"Variant {values['variant_id']} does not belong "
                                                             f"to publication {values['publication_id']}")
            try: rid = await api.create(REFERENCE, converted)
            except OdooUserError as exc: raise _odoo_user_error(exc) from exc
            return await api.read(REFERENCE, rid, _fields(meta, REFERENCE_READ))
        finally: await api.close()

    @mcp.tool()
    async def archive_editorial_publication(instance: str, publication_id: int, ctx: Context,
                                            company: CompanyArg = None) -> dict[str, Any]:
        """Archive one publication (active=False); its variants and references are kept."""
        require_tool_access("archive_editorial_publication", instance); rid = _id(publication_id, "publication_id")
        api = api_for(instance, company)
        try: return await _set_publication_active(api, rid, False)
        finally: await api.close()

    @mcp.tool()
    async def unarchive_editorial_publication(instance: str, publication_id: int, ctx: Context,
                                              company: CompanyArg = None) -> dict[str, Any]:
        """Restore one archived publication (active=True)."""
        require_tool_access("unarchive_editorial_publication", instance); rid = _id(publication_id, "publication_id")
        api = api_for(instance, company)
        try: return await _set_publication_active(api, rid, True)
        finally: await api.close()

    @mcp.tool()
    async def search_editorial_publications(instance: str, ctx: Context, stage_id: int | None = None,
            subject_id: int | None = None, strategy_id: int | None = None, campaign_id: int | None = None,
            deadline_from: str | None = None, deadline_to: str | None = None, query: str = "", limit: int = 20,
            offset: int = 0, company: CompanyArg = None, source_url: str | None = None,
            include_archived: bool = False) -> list[dict[str, Any]]:
        """Search publications by stage, subject, strategy, campaign, deadline range (YYYY-MM-DD),
        text, or the exact URL of one of their references (source_url). include_archived=True also
        returns archived publications, each with its active value. Each row carries up to 100
        variant summaries; variants_truncated is true when it has more."""
        require_tool_access("search_editorial_publications", instance)
        limit = _limit(limit); offset = _offset(offset)
        if not isinstance(include_archived, bool):
            raise EditorialError("invalid_value", "include_archived must be boolean")
        domain: list[Any] = []
        for field, val in (("stage_id", stage_id), ("subject_id", subject_id), ("strategy_id", strategy_id), ("campaign_id", campaign_id)):
            if val is not None: domain.append([field, "=", _id(val, field)])
        if deadline_from is not None: domain.append(["deadline", ">=", _date(deadline_from, "deadline_from")])
        if deadline_to is not None: domain.append(["deadline", "<=", _date(deadline_to, "deadline_to")])
        if not isinstance(query, str): raise EditorialError("invalid_value", "query must be text")
        if query: domain += ["|", ["name", "ilike", query], ["angle", "ilike", query]]
        if source_url is not None: domain.append(["reference_ids.url", "=", _http_url(source_url, "source_url")])
        api = api_for(instance, company)
        try:
            meta = await _meta(api, PUBLICATION); var_meta = await _meta(api, VARIANT)
            fields = _fields(meta, PUB_READ)
            context = None
            if include_archived:
                context = {"active_test": False}
                if "active" in meta: fields = [*fields, "active"]
            rows = await api.search_read(PUBLICATION, domain, fields, limit, "deadline asc, id desc",
                                         context=context, offset=offset)
            await _attach_variants(api, var_meta, rows)
            return rows
        finally: await api.close()

    @mcp.tool()
    async def get_editorial_publication(instance: str, publication_id: int, ctx: Context,
                                        company: CompanyArg = None) -> dict[str, Any]:
        """Read a publication, up to 100 variant summaries (variants_truncated is true when it has
        more) and up to 100 of its external references (references_truncated likewise)."""
        require_tool_access("get_editorial_publication", instance); rid = _id(publication_id, "publication_id")
        api = api_for(instance, company)
        try:
            meta = await _meta(api, PUBLICATION); var_meta = await _meta(api, VARIANT)
            row = await api.read(PUBLICATION, rid, _fields(meta, PUB_READ))
            await _attach_variants(api, var_meta, [row])
            ref_meta = await _meta(api, REFERENCE)
            refs = await api.search_read(REFERENCE, [["publication_id", "=", rid]], _fields(ref_meta, REFERENCE_READ),
                                         MAX_REFERENCES + 1, "sequence asc, id asc")
            row["references"] = refs[:MAX_REFERENCES]
            row["references_truncated"] = len(refs) > MAX_REFERENCES
            return row
        finally: await api.close()

    @mcp.tool()
    async def create_editorial_publication(instance: str, values: dict[str, Any], ctx: Context,
                                           company: CompanyArg = None) -> dict[str, Any]:
        """Create a publication using the publication field allowlist."""
        require_tool_access("create_editorial_publication", instance); api = api_for(instance, company)
        try:
            meta = await _meta(api, PUBLICATION)
            converted = await _convert(api, PUBLICATION, values, PUB_WRITABLE, create=True, meta=meta)
            if not converted.get("name"): raise EditorialError("invalid_value", "name is required")
            try: rid = await api.create(PUBLICATION, converted)
            except OdooUserError as exc: raise EditorialError("odoo_user_error", str(exc)) from exc
            return await api.read(PUBLICATION, rid, _fields(meta, PUB_READ))
        finally: await api.close()

    @mcp.tool()
    async def update_editorial_publication(instance: str, publication_id: int, values: dict[str, Any], ctx: Context,
                                           company: CompanyArg = None) -> dict[str, Any]:
        """Update caller-selected publication fields; stage changes only when explicitly sent."""
        require_tool_access("update_editorial_publication", instance); rid = _id(publication_id, "publication_id")
        api = api_for(instance, company)
        try:
            meta = await _meta(api, PUBLICATION)
            converted = await _convert(api, PUBLICATION, values, PUB_WRITABLE, create=False, meta=meta)
            try: await api.write(PUBLICATION, rid, converted)
            except OdooUserError as exc: raise EditorialError("odoo_user_error", str(exc)) from exc
            return await api.read(PUBLICATION, rid, _fields(meta, PUB_READ))
        finally: await api.close()

    @mcp.tool()
    async def search_editorial_variants(instance: str, ctx: Context, publication_id: int | None = None,
            channel_id: int | None = None, state: str | None = None, planned_from: str | None = None,
            planned_to: str | None = None, limit: int = 20, offset: int = 0,
            states: list[str] | None = None, dispatcher_id: int | None = None,
            platform: str | None = None, lang: str | None = None,
            has_published_url: bool | None = None, company: CompanyArg = None) -> list[dict[str, Any]]:
        """Search variants by publication, state(s), publisher, channel, platform, language,
        planned date range, and whether a published URL is present. Returned rows include the
        publisher and publishing outcome fields; platform is read from the related channel."""
        require_tool_access("search_editorial_variants", instance)
        limit = _limit(limit); offset = _offset(offset)
        domain: list[Any] = []
        for field, val in (("publication_id", publication_id), ("channel_id", channel_id), ("dispatcher_id", dispatcher_id)):
            if val is not None: domain.append([field, "=", _id(val, field)])
        if state is not None:
            if state not in VARIANT_STATES: raise EditorialError("invalid_state", f"Unknown variant state: {state}")
            domain.append(["state", "=", state])
        if states is not None:
            if not isinstance(states, list) or any(not isinstance(item, str) or item not in VARIANT_STATES for item in states):
                raise EditorialError("invalid_state", "states must be a list of supported variant states")
            domain.append(["state", "in", states])
        if planned_from is not None: domain.append(["planned_datetime", ">=", _utc(planned_from, "planned_from")[0]])
        if planned_to is not None: domain.append(["planned_datetime", "<=", _utc(planned_to, "planned_to")[0]])
        if platform is not None:
            if not isinstance(platform, str) or not platform.strip(): raise EditorialError("invalid_value", "platform must be non-empty text")
            domain.append(["channel_id.platform", "=", platform])
        if has_published_url is not None:
            if not isinstance(has_published_url, bool): raise EditorialError("invalid_value", "has_published_url must be boolean")
            domain.append(["published_url", "!=", False] if has_published_url else ["published_url", "=", False])
        api = api_for(instance, company)
        try:
            meta = await _meta(api, VARIANT)
            if lang is not None:
                if not isinstance(lang, str) or not lang: raise EditorialError("invalid_language", "lang must be an active res.lang code")
                langs = await api.search_read("res.lang", [["active", "=", True], ["code", "=", lang]], ["id", "code"], 1)
                lang_id = _language_id(langs, lang)
                if lang_id is None: raise EditorialError("invalid_language", f"Language {lang!r} is not active")
                domain.append(["lang_ids", "in", [lang_id]])
            rows = await api.search_read(VARIANT, domain, _fields(meta, VAR_READ), limit,
                                         "planned_datetime asc, id desc", offset=offset)
            channel_ids = sorted({_id(item[0], "channel_id") for row in rows
                                  if (item := row.get("channel_id")) and isinstance(item, (list, tuple))})
            platforms = {}
            if channel_ids:
                channels = await api.search_read("editorial.channel", [["id", "in", channel_ids]],
                                                 ["id", "platform"], len(channel_ids), "id asc")
                platforms = {row["id"]: row.get("platform") for row in channels}
            for row in rows:
                channel = row.get("channel_id")
                channel_pk = channel[0] if isinstance(channel, (list, tuple)) and channel else channel
                row["platform"] = platforms.get(channel_pk)
            return rows
        finally: await api.close()

    @mcp.tool()
    async def get_editorial_variant(instance: str, variant_id: int, ctx: Context, lang: str | None = None,
                                    company: CompanyArg = None) -> dict[str, Any]:
        """Read a variant, including state, approval and publishing status. Optional lang (an active
        res.lang code) reads the translatable texts in that language; Odoo falls back to the source text
        where a language has no translation."""
        require_tool_access("get_editorial_variant", instance); rid = _id(variant_id, "variant_id")
        api = api_for(instance, company)
        try:
            meta = await _meta(api, VARIANT)
            context = await _lang(api, lang)
            return await api.read(VARIANT, rid, _fields(meta, VAR_READ), context=context or None)
        finally: await api.close()

    @mcp.tool()
    async def create_editorial_variant(instance: str, values: dict[str, Any], ctx: Context, lang: str | None = None,
                                       company: CompanyArg = None) -> dict[str, Any]:
        """Create a publication variant. Channel and publication are required; optional lang selects an active translation."""
        require_tool_access("create_editorial_variant", instance); api = api_for(instance, company)
        try:
            meta = await _meta(api, VARIANT)
            context = await _lang(api, lang)
            converted = await _convert(api, VARIANT, values, VAR_WRITABLE, create=True, meta=meta)
            if not converted.get("publication_id") or not converted.get("channel_id"): raise EditorialError("invalid_value", "publication_id and channel_id are required")
            try: rid = await api.create(VARIANT, converted, context=context)
            except OdooUserError as exc: raise EditorialError("odoo_user_error", str(exc)) from exc
            return await api.read(VARIANT, rid, _fields(meta, VAR_READ), context=context)
        finally: await api.close()

    @mcp.tool()
    async def update_editorial_variant(instance: str, variant_id: int, values: dict[str, Any], ctx: Context, lang: str | None = None,
                                       company: CompanyArg = None) -> dict[str, Any]:
        """Update variant fields; edits that invalidate approval are reported with needs_review.
        Content fields of published or discarded variants cannot change (variant_locked)."""
        require_tool_access("update_editorial_variant", instance); rid = _id(variant_id, "variant_id")
        api = api_for(instance, company)
        try:
            meta = await _meta(api, VARIANT)
            context = await _lang(api, lang)
            converted = await _convert(api, VARIANT, values, VAR_WRITABLE, create=False, meta=meta)
            before = await api.read(VARIANT, rid, ["state"], context=context)
            try: await api.write(VARIANT, rid, converted, context=context)
            except OdooApiError as exc: raise _write_error(exc, before.get("state"), set(converted)) from exc
            row = await api.read(VARIANT, rid, _fields(meta, VAR_READ), context=context)
            row["needs_review"] = before.get("state") in {"approved", "scheduled"} and row.get("state") == "written"
            return row
        finally: await api.close()

    @mcp.tool()
    async def set_editorial_variant_planned_date(instance: str, variant_id: int, planned_datetime: str | None, ctx: Context,
                                                 company: CompanyArg = None) -> dict[str, Any]:
        """Set or clear planned_datetime. Input requires an ISO 8601 offset; output reports UTC and original offset.
        Changing the date keeps an existing approval."""
        require_tool_access("set_editorial_variant_planned_date", instance); rid = _id(variant_id, "variant_id")
        if planned_datetime is None: value, offset = False, None
        else: value, offset = _utc(planned_datetime, "planned_datetime")
        api = api_for(instance, company)
        try:
            await _meta(api, VARIANT)
            before = await api.read(VARIANT, rid, ["state"])
            try: await api.write(VARIANT, rid, {"planned_datetime": value})
            except OdooApiError as exc: raise _write_error(exc, before.get("state"), {"planned_datetime"}) from exc
            row = await api.read(VARIANT, rid, ["id", "planned_datetime", "state"])
            row["given_offset"] = offset; return row
        finally: await api.close()

    @mcp.tool()
    async def schedule_editorial_variant(instance: str, variant_id: int, ctx: Context,
                                         company: CompanyArg = None) -> dict[str, Any]:
        """Schedule an Odoo-approved variant by calling only Odoo's action_schedule.

        The variant must already have a future planned date (set with
        set_editorial_variant_planned_date); Odoo validates approval and transition rules."""
        require_tool_access("schedule_editorial_variant", instance); rid = _id(variant_id, "variant_id")
        api = api_for(instance, company)
        try:
            meta = await _meta(api, VARIANT)
            before = await _variants_before(api, meta, [rid])
            planned = before[rid].get("planned_datetime")
            if not planned:
                raise EditorialError("missing_planned_date", f"Variant {rid} has no planned date; set it with "
                                     "set_editorial_variant_planned_date first. Nothing was changed")
            try:
                planned_at = datetime.strptime(planned, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                planned_at = None
            if planned_at is not None and planned_at <= datetime.now(timezone.utc):
                raise EditorialError("past_datetime", f"Variant {rid} is planned for {planned} UTC, which is not "
                                     "in the future. Nothing was changed")
            await _run_variant_action(api, meta, "action_schedule", [rid], before)
            return await api.read(VARIANT, rid, _fields(meta, VAR_READ))
        finally: await api.close()

    @mcp.tool()
    async def set_editorial_variant_state(instance: str, variant_ids: list[int], state: str,
                                          ctx: Context, company: CompanyArg = None) -> dict[str, Any]:
        """Move variants to ready, written, waiting_media, waiting_translation, discarded, or draft.

        Approval, scheduling, uploading, publishing, and error reporting each have dedicated
        tools and cannot be selected here. Odoo enforces the allowed transition from each
        variant's current state."""
        require_tool_access("set_editorial_variant_state", instance)
        ids = _variant_ids(variant_ids)
        if state in REVIEW_ONLY_STATES:
            code = "human_approval_only" if state == "approved" else "use_dedicated_tool"
            raise EditorialError(code, REVIEW_ONLY_STATES[state])
        action = STATE_ACTIONS.get(state)
        if action is None:
            raise EditorialError("invalid_state", f"state must be one of: {', '.join(STATE_ACTIONS)}")
        api = api_for(instance, company)
        try:
            meta = await _meta(api, VARIANT)
            variants = await _run_variant_action(api, meta, action, ids)
            return {"requested_state": state, "variants": variants}
        finally:
            await api.close()

    @mcp.tool()
    async def mark_editorial_variant_uploaded(instance: str, variant_ids: list[int],
                                               ctx: Context, external_post_id: str | None = None,
                                               company: CompanyArg = None) -> dict[str, Any]:
        """Record that publisher automation uploaded variants without publishing them.
        external_post_id (the platform's id of the draft or private upload) needs exactly one variant;
        it is stored after the state change."""
        require_tool_access("mark_editorial_variant_uploaded", instance)
        ids = _variant_ids(variant_ids)
        if external_post_id is not None:
            if not isinstance(external_post_id, str) or not external_post_id.strip():
                raise EditorialError("invalid_value", "external_post_id must be non-empty text")
            if len(ids) != 1:
                raise EditorialError("invalid_value", "external_post_id needs exactly one variant")
        api = api_for(instance, company)
        try:
            meta = await _meta(api, VARIANT)
            variants = await _run_variant_action(api, meta, "action_mark_uploaded", ids)
            if external_post_id is not None:
                await api.write(VARIANT, ids[0], {"external_post_id": external_post_id.strip()})
                variants = [{**variants[0], "external_post_id": external_post_id.strip()}] if variants else variants
            return {"variants": variants}
        finally:
            await api.close()

    @mcp.tool()
    async def mark_editorial_variant_published(instance: str, variant_id: int, ctx: Context,
            published_url: str | None = None, external_post_id: str | None = None,
            published_datetime: str | None = None, company: CompanyArg = None) -> dict[str, Any]:
        """Record or update the publishing outcome for one variant. The URL must be http(s);
        an optional timestamp must include an ISO 8601 UTC offset. Repeating this call on an
        already published variant updates the supplied outcome values and keeps a recorded
        publication time unless a new one is given."""
        require_tool_access("mark_editorial_variant_published", instance)
        rid = _id(variant_id, "variant_id")
        kwargs: dict[str, Any] = {}
        if published_url is not None: kwargs["published_url"] = _http_url(published_url, "published_url")
        if external_post_id is not None:
            if not isinstance(external_post_id, str):
                raise EditorialError("invalid_value", "external_post_id must be text")
            kwargs["external_post_id"] = external_post_id
        if published_datetime is not None:
            kwargs["published_datetime"] = _utc(published_datetime, "published_datetime")[0]
        api = api_for(instance, company)
        try:
            meta = await _meta(api, VARIANT)
            before = await _variants_before(api, meta, [rid])
            # Odoo's mark_published sets the time to now when none is passed.
            if "published_datetime" not in kwargs and before[rid].get("published_datetime"):
                kwargs["published_datetime"] = before[rid]["published_datetime"]
            await _run_variant_action(api, meta, "mark_published", [rid], before, **kwargs)
            return await api.read(VARIANT, rid, _fields(meta, PUBLISHED_READ))
        finally:
            await api.close()

    @mcp.tool()
    async def mark_editorial_variant_error(instance: str, variant_ids: list[int], message: str,
                                           ctx: Context, company: CompanyArg = None) -> dict[str, Any]:
        """Record a plain-text publishing error (up to 2,000 characters); Odoo also posts it to chatter."""
        require_tool_access("mark_editorial_variant_error", instance)
        ids = _variant_ids(variant_ids)
        if not isinstance(message, str) or not message.strip():
            raise EditorialError("invalid_value", "message is required and must be non-empty plain text")
        if len(message) > MAX_ERROR_MESSAGE:
            raise EditorialError("invalid_value", f"message must be at most {MAX_ERROR_MESSAGE} characters")
        if re.search(r"<\s*/?\s*[A-Za-z][^>]*>", message):
            raise EditorialError("invalid_value", "message must be plain text, not HTML")
        if any(ord(char) < 32 and char not in "\n\r\t" for char in message):
            raise EditorialError("invalid_value", "message must be plain text without control characters")
        api = api_for(instance, company)
        try:
            meta = await _meta(api, VARIANT)
            variants = await _run_variant_action(api, meta, "mark_error", ids, message=message.strip())
            return {"variants": variants}
        finally:
            await api.close()
