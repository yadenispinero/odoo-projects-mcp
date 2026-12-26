from __future__ import annotations

import base64
import binascii
import json
import logging
import math
import os
import re
import socket
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any
from urllib.parse import urljoin

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from .admin import AdminPortMiddleware, create_admin_routes
from .activity import register_activity_tools
from .assets import register_asset_tools
from .editorial import register_editorial_tools
from .auth import BearerAuthMiddleware, UserDirectory, require_tool_access
from .config import InstanceDirectory, OdooInstance, load_instances
from .network import NetworkExposureError, check_network_exposure
from .mail_content import check_template_content
from .marked_text import MarkedTextError, convert_marked_text, pair_translation_terms
from .odoo_api import OdooApiError, OdooJson2

MAX_LIMIT = 100
TASK_STATES = frozenset({
    "01_in_progress", "02_changes_requested", "03_approved", "1_done", "1_canceled",
})
# Fields that always exist on project.task and are safe to request on any instance.
TASK_BASE_FIELDS = [
    "id", "name", "project_id", "description", "user_ids", "date_deadline", "stage_id", "active", "state",
    "priority", "parent_id",
]
# Subtask fields read when the instance has them: child_ids (the subtasks) and
# subtask_count. parent_id is in the base fields.
TASK_SUBTASK_FIELDS = ("child_ids", "subtask_count")
# Hours fields of the estimation method: allocated (planned), effective (actual) and
# remaining. `allocated_hours` belongs to the Project app from Odoo 17 on (Odoo 16 and
# earlier call it `planned_hours`, which these tools do not handle); `effective_hours`
# and `remaining_hours` come from Timesheets (hr_timesheet). They must be resolved per
# instance: requesting a missing field makes Odoo return HTTP 500,
# so reads include only the ones that actually exist. `allocated_hours` is also checked
# before writes, with a clear error when it is absent.
TASK_ESTIMATION_FIELDS = ("allocated_hours", "effective_hours", "remaining_hours")
# Task priority is a selection whose values differ by version: Odoo 18 and earlier have
# "0" (normal) and "1" (starred); Odoo 19 has "0" low, "1" medium, "2" high, "3" urgent.
# Writes validate against the instance's own selection (fields_get).
TASK_PRIORITY_DESCRIPTION = (
    "Task priority selection key, validated against this Odoo instance's own selection "
    "(Odoo 19: \"0\" Low priority, \"1\" Medium priority, \"2\" High priority, \"3\" Urgent). "
    "Accept the key as text or an integer; an unknown key is rejected before writing."
)
# Recurrence fields make a task repeat on a schedule (planning/task_recurrence).
# repeat_interval is a positive integer, repeat_unit is a selection (day/week/month/year),
# repeat_type is a selection (forever/until), and repeat_until is an ISO date required when
# repeat_type is "until". All are validated against the instance and rejected before writing.
RECURRENCE_DESCRIPTION = (
    "Task recurrence: recurring_task (true/false), repeat_interval (positive integer), "
    "repeat_unit selection (\"day\", \"week\", \"month\", \"year\"), repeat_type selection "
    "(\"forever\", \"until\"), and repeat_until (YYYY-MM-DD date, required when repeat_type is "
    "\"until\"). Validated against this Odoo instance; unknown values are rejected before writing."
)
# Session cache of project.task.priority values per instance, so reads and writes share
# one fields_get lookup. Keyed by instance name: {priority_key: priority_label}.
_PRIORITY_LABELS_CACHE: dict[str, dict[str, str]] = {}
# Optional task fields resolved per instance with fields_get (they may not exist on every
# Odoo): task dependencies (project_task_dependency) and the recurrence fields
# (planning/task_recurrence) that make a task repeat on a schedule. depend_on_ids is a
# many2many to project.task, set with Odoo's command protocol [[6, 0, ids]] (the complete
# dependency list); the recurrence fields configure the repeat schedule.
TASK_OPTIONAL_FIELDS = ("depend_on_ids", "recurring_task", "repeat_interval",
                        "repeat_unit", "repeat_type", "repeat_until")


def _task_read_fields(include_description: bool, available_estimation: list[str]) -> list[str]:
    """Fields for task reads: the always-present base fields plus the estimation fields
    that exist on this instance. `priority` is part of the base fields."""
    fields = [f for f in TASK_BASE_FIELDS if f != "description"] if not include_description else list(TASK_BASE_FIELDS)
    fields.extend(available_estimation)
    return fields


def _available_estimation_fields(metadata: dict[str, Any]) -> list[str]:
    return [f for f in TASK_ESTIMATION_FIELDS if f in metadata]


def _available_subtask_fields(metadata: dict[str, Any]) -> list[str]:
    return [f for f in TASK_SUBTASK_FIELDS if f in metadata]


def _available_task_optional_fields(metadata: dict[str, Any]) -> list[str]:
    """Task dependency and recurrence fields that exist on this instance."""
    return [f for f in TASK_OPTIONAL_FIELDS if f in metadata]


def _task_recurrence_interval(value: Any, label: str = "repeat_interval") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be a positive integer")
    if value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _task_selection_keys(metadata: dict[str, Any], field: str) -> list[str]:
    selection = (metadata.get(field) or {}).get("selection") or []
    return [str(item[0]) for item in selection if isinstance(item, (list, tuple)) and item]


def _check_task_selection(metadata: dict[str, Any], field: str, value: Any, label: str) -> None:
    """Reject a selection key this instance does not offer for the given recurrence field."""
    keys = _task_selection_keys(metadata, field)
    if keys and str(value) not in keys:
        offered = ", ".join(f'"{key}"' for key in keys)
        raise ValueError(
            f"{label} {value!r} is not offered by {field} on this Odoo instance; "
            f"use one of: {offered}. Nothing was written."
        )


def _priority_labels_from_metadata(metadata: dict[str, Any]) -> dict[str, str]:
    """project.task.priority selection keys and their Odoo labels from field metadata."""
    selection = (metadata.get("priority") or {}).get("selection") or []
    return {str(key): str(label) for key, label in selection if isinstance(key, (str, int))}


def _cached_priority_labels(instance: str, metadata: dict[str, Any]) -> dict[str, str]:
    """Priority labels for this instance, read once from fields_get and cached for the
    session (so reads and writes share one lookup). Returns an empty dict when the
    instance has no priority field, in which case priority_label is left empty on reads.
    """
    labels = _PRIORITY_LABELS_CACHE.get(instance)
    if labels is None:
        labels = _priority_labels_from_metadata(metadata)
        _PRIORITY_LABELS_CACHE[instance] = labels
    return labels


def _add_priority_labels(rows: list[dict[str, Any]], labels: dict[str, str]) -> None:
    """Attach the Odoo label for each row's priority, next to the priority key."""
    for row in rows:
        value = row.get("priority")
        if value is not None:
            row["priority_label"] = labels.get(str(value), "")
PROJECT_FIELDS = [
    "id", "name", "description", "active", "privacy_visibility", "user_id", "partner_id",
    "date_start", "date",
]
PAGE_FIELDS = ["id", "name", "url", "is_published", "view_id", "website_id"]
# website.seo.metadata mixin fields on website.page (and blog.post): translatable SEO
# text. Title and description are required to exist and be translatable; og_img is
# optional and only reported when present.
SEO_META_FIELDS = ("website_meta_title", "website_meta_description", "website_meta_keywords",
                   "website_meta_og_img")
SEO_TITLE_MAX = 60
SEO_DESCRIPTION_MAX = 160
BLOG_POST_FIELDS = [
    "id", "name", "subtitle", "content", "blog_id", "tag_ids", "author_id", "website_id",
    "website_meta_title", "website_meta_description", "website_meta_keywords", "website_meta_og_img",
    "seo_name", "is_published", "post_date", "published_date", "website_url",
]
CONTENT_FORMATS = frozenset({"html", "marked_text"})
BLOG_POST_SEARCH_FIELDS = [
    "id", "name", "subtitle", "blog_id", "tag_ids", "author_id", "website_id",
    "is_published", "post_date", "published_date", "website_url",
]
PURCHASE_ORDER_FIELDS = [
    "id", "name", "partner_id", "partner_ref", "date_order", "state", "invoice_status",
    "invoice_ids", "amount_untaxed", "amount_tax", "amount_total", "currency_id", "user_id",
]
PURCHASE_LINE_FIELDS_XMLRPC = [
    "id", "order_id", "product_id", "name", "product_qty", "product_uom", "price_unit",
    "date_planned", "taxes_id", "price_subtotal", "price_total",
]
PURCHASE_LINE_FIELDS_JSON2 = [
    "id", "order_id", "product_id", "name", "product_qty", "product_uom_id", "price_unit",
    "date_planned", "tax_ids", "price_subtotal", "price_total",
]
VENDOR_BILL_FIELDS = ["id", "name", "state", "move_type", "invoice_date", "ref", "amount_total"]
SUPPORT_TICKET_FIELDS = [
    "id", "name", "description", "priority", "team_id", "user_id", "partner_id", "stage_id",
]
SUPPORT_TICKET_PRIORITIES = frozenset({"0", "1", "2", "3"})
# Chatter entries that are real conversation: received/sent emails and posted
# messages or internal notes. Excludes "notification" (field tracking, system
# events). "email_outgoing" only exists from Odoo 17; older versions ignore it.
SUPPORT_TICKET_MESSAGE_TYPES = ["email", "comment", "email_outgoing"]
SUPPORT_TICKET_MESSAGE_FIELDS = [
    "id", "date", "author_id", "email_from", "message_type", "subtype_id", "is_internal", "body",
]
# Upper bound for chatter rows read to count messages of one search page
# (at most MAX_LIMIT tickets); exceeding it is reported instead of undercounting.
MAX_MESSAGES_COUNTED = 20000


def _limit(value: int) -> int:
    if value < 1 or value > MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    return value


def _offset(value: int) -> int:
    if value < 0:
        raise ValueError("offset must be zero or a positive integer")
    return value


def _positive_id(value: int, label: str = "id") -> int:
    if value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _positive_number(value: Any, label: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    if value < 0 or (value == 0 and not allow_zero):
        qualifier = "non-negative" if allow_zero else "greater than zero"
        raise ValueError(f"{label} must be {qualifier}")
    return float(value)


def _relation_ids(values: Any) -> list[int]:
    if not isinstance(values, (list, tuple)):
        return []
    ids: list[int] = []
    for value in values:
        record_id = value if isinstance(value, int) and not isinstance(value, bool) else (
            value[0] if isinstance(value, (list, tuple)) and value
            and isinstance(value[0], int) and not isinstance(value[0], bool) else None
        )
        if record_id is not None and record_id > 0:
            ids.append(record_id)
    return ids


def _purchase_datetime(value: str, label: str) -> str:
    return _validate_date(value, label) + " 00:00:00"


PARTNER_FIELDS = ["id", "name", "is_company", "parent_id", "email", "phone", "mobile", "website",
                  "street", "street2", "city", "zip", "country_id", "category_id", "active"]


async def _partner_read_fields(api) -> list[str]:
    """Partner fields that exist in this Odoo: `mobile` was removed from res.partner in Odoo 19."""
    metadata = await api.fields_get("res.partner", ["type"])
    return [name for name in PARTNER_FIELDS if name in metadata]


async def _check_partner_values(api, values: dict[str, Any]) -> None:
    if "mobile" in values and "mobile" not in await api.fields_get("res.partner", ["type"]):
        raise ValueError("This Odoo has no mobile field on contacts (Odoo 19+): use phone")


async def _purchase_order(api: OdooJson2, order_id: int, fields: list[str] | None = None) -> dict[str, Any]:
    return await api.read("purchase.order", _positive_id(order_id, "purchase_order_id"),
                          fields or PURCHASE_ORDER_FIELDS)


async def _require_editable_purchase_order(api: OdooJson2, order_id: int) -> dict[str, Any]:
    order = await _purchase_order(api, order_id, ["id", "state"])
    if order.get("state") not in {"draft", "sent"}:
        raise ValueError("Only draft or sent RFQs can be edited through the MCP")
    return order


async def _purchase_line_values(
    api: OdooJson2, product_id: int, quantity: Any, unit_price: Any,
    expected_date: str, description: str | None = None,
    fiscal_position_id: int | None = None,
) -> dict[str, Any]:
    product_id = _positive_id(product_id, "product_id")
    quantity = _positive_number(quantity, "quantity")
    unit_price = _positive_number(unit_price, "unit_price", allow_zero=True)
    expected_datetime = _purchase_datetime(expected_date, "expected_date")
    products = await api.search_read(
        "product.product", [["id", "=", product_id], ["purchase_ok", "=", True]],
        ["id", "name", "uom_id", "supplier_taxes_id"], 1,
    )
    if not products:
        raise ValueError(f"Product {product_id} does not exist or is not purchasable")
    product = products[0]
    unit_id = _relation_id(product.get("uom_id"))
    if unit_id is None:
        raise ValueError(f"Product {product_id} has no usable unit of measure")
    tax_ids = _relation_ids(product.get("supplier_taxes_id"))
    if fiscal_position_id and tax_ids:
        mapped = await api.call(
            "account.fiscal.position", "map_tax",
            {"ids": [_positive_id(fiscal_position_id, "fiscal_position_id")], "taxes": tax_ids},
        )
        if not isinstance(mapped, (list, tuple)):
            raise OdooApiError("Odoo returned an unexpected fiscal-position tax mapping")
        tax_ids = _relation_ids(mapped)

    values: dict[str, Any] = {
        "product_id": product_id,
        "product_qty": quantity,
        "price_unit": unit_price,
        "name": description.strip() if isinstance(description, str) and description.strip()
        else product.get("name", ""),
        "date_planned": expected_datetime,
    }
    if api.instance.api_type == "json2":
        values["product_uom_id"] = unit_id
        values["tax_ids"] = [[6, 0, tax_ids]]
    else:
        values["product_uom"] = unit_id
        values["taxes_id"] = [[6, 0, tax_ids]]
    return values


def _relation_id(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value > 0 else None
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], int):
        return value[0] if value[0] > 0 else None
    return None


async def _blog_for_website(api: OdooJson2, blog_id: int, website_id: int) -> None:
    blog = await api.read("blog.blog", blog_id, ["id", "website_id"])
    blog_website_id = _relation_id(blog.get("website_id"))
    if blog_website_id not in (None, website_id):
        raise ValueError("blog_id must belong to the selected website or have no website assigned")


def _website_domain(website_id: int) -> list:
    """Match records assigned to this website and records shared across websites."""
    return ["|", ["website_id", "=", website_id], ["website_id", "=", False]]


async def _blog_post_on_website(api: OdooJson2, post_id: int, website_id: int,
                                fields: list[str]) -> dict[str, Any]:
    posts = await api.search_read("blog.post", [
        ["id", "=", post_id], *_website_domain(website_id),
    ], fields, 1)
    if not posts:
        raise OdooApiError(f"No blog post {post_id} found on website {website_id}")
    return posts[0]


async def _blog_website_languages(api: OdooJson2, website_id: int) -> tuple[str, set[str]]:
    website = await api.read("website", website_id, ["language_ids", "default_lang_id"])
    language_ids = {
        item if isinstance(item, int) and not isinstance(item, bool)
        else item[0] for item in website.get("language_ids", [])
        if (isinstance(item, int) and not isinstance(item, bool))
        or (isinstance(item, (list, tuple)) and item
            and isinstance(item[0], int) and not isinstance(item[0], bool))
    }
    languages = await api.search_read("res.lang", [["active", "=", True]], ["id", "code"], 1000)
    active_website_codes = {
        item.get("code") for item in languages if item.get("id") in language_ids and item.get("code")
    }
    default_lang_id = _relation_id(website.get("default_lang_id"))
    default_lang = next((item.get("code") for item in languages if item.get("id") == default_lang_id), None)
    if not default_lang or default_lang not in active_website_codes:
        raise ValueError(f"Website {website_id} has no active primary language")
    return default_lang, active_website_codes


def _translation_terms_by_source(result: Any, source_lang: str, lang: str) -> dict[str, str]:
    if not isinstance(result, (list, tuple)) or not result or not isinstance(result[0], list):
        raise OdooApiError("Odoo returned an unexpected get_field_translations response")
    grouped: dict[str, dict[str, str]] = {}
    for row in result[0]:
        if not isinstance(row, dict) or not isinstance(row.get("source"), str):
            continue
        source = row["source"]
        row_lang = row.get("lang")
        value = row.get("value")
        if row_lang in (source_lang, lang):
            grouped.setdefault(source, {})[row_lang] = value if isinstance(value, str) and value else source
    return {
        values.get(source_lang, source): values.get(lang, source)
        for source, values in grouped.items()
    }


# website.page content lives in the view arch_db, where every translatable term is
# stored term-by-term (xml_translate). The term 'source' is always the en_US value
# (Odoo's base language), and a term is the serialized content of one translated
# element, so its first tag is the element tag. Headings come from the nearest
# preceding h1-h6 in the arch, which lets an operator identify a repeated term.
_PAGE_HEADING_TAG = re.compile(r'<(h[1-6])(?:\s[^>]*)?>', re.I)
_PAGE_TERM_ROOT_TAG = re.compile(r'^\s*<(\w+)')
_PAGE_CLOSING_HEADING = re.compile(r'</(h[1-6])>', re.I)
_PAGE_INLINE_TEXT = re.compile(r'<[^>]+>')
_PAGE_WHITESPACE = re.compile(r'\s+')


async def _website_active_languages(api: OdooJson2, website_id: int) -> set[str]:
    """Return the res.lang codes active on the website."""
    website = await api.read("website", website_id, ["language_ids", "default_lang_id"])
    language_ids = {_relation_id(item) for item in website.get("language_ids", [])}
    language_ids.discard(None)
    languages = await api.search_read(
        "res.lang", [["active", "=", True]], ["id", "code"], 1000,
    )
    return {
        item.get("code") for item in languages
        if item.get("id") in language_ids and isinstance(item.get("code"), str)
    }


def _page_nearest_heading(arch_db: str, pos: int) -> str | None:
    """Return the text of the nearest h1-h6 at or before pos, or None."""
    if pos < 0:
        return None
    last = None
    for match in _PAGE_HEADING_TAG.finditer(arch_db[:pos]):
        last = match
    if last is None:
        return None
    end_match = _PAGE_CLOSING_HEADING.search(arch_db[last.end():])
    if end_match is None:
        return None
    raw = arch_db[last.end():last.end() + end_match.start()]
    text = _PAGE_INLINE_TEXT.sub("", raw)
    return _PAGE_WHITESPACE.sub(" ", text).strip() or None


def _page_term_context(arch_db: str, terms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach best-effort context (element tag + nearest heading) to each term."""
    context: list[dict[str, Any]] = []
    for row in terms:
        source = row.get("source")
        if not isinstance(source, str):
            context.append({"tag": None, "heading": None})
            continue
        pos = arch_db.find(source.strip())
        root_match = _PAGE_TERM_ROOT_TAG.match(source)
        context.append({
            "tag": root_match.group(1) if root_match else None,
            "heading": _page_nearest_heading(arch_db, pos),
        })
    return context


def _page_terms_summary(arch_db: str, rows: list, source_lang: str) -> list[dict[str, Any]]:
    """Group raw get_field_translations rows into ordered terms with context + values.

    Each term's ``source`` is the base-language (arch) term, which is the escaped text
    as stored in the arch. The base language's own value in the raw rows is empty, so it
    is filled from ``source``; every other language keeps its stored (escaped) value, so
    an ``old_text`` copied from here matches what is written back.
    """
    sources_ordered: list[str] = []
    grouped: dict[str, list] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("source"), str):
            continue
        src = row["source"]
        if src not in grouped:
            sources_ordered.append(src)
            grouped[src] = []
        grouped[src].append(row)
    context = _page_term_context(arch_db, [{"source": src} for src in sources_ordered])
    terms: list[dict[str, Any]] = []
    for idx, src in enumerate(sources_ordered):
        rows_for_src = [r for r in grouped[src] if isinstance(r, dict)]
        values: dict[str, Any] = {}
        for r in rows_for_src:
            lang = r.get("lang")
            values[lang] = src if lang == source_lang else r.get("value")
        terms.append({
            "term_id": idx + 1,
            "source": src,
            "context": context[idx],
            "values": values,
            "translations": [{"lang": r.get("lang"), "value": values.get(r.get("lang"), "")}
                             for r in rows_for_src],
        })
    return terms


async def _page_languages(
    api: OdooJson2, website_id: int, requested: list[str] | None,
) -> tuple[str, list[str]]:
    """Resolve (source_language, languages) for a page's text fields.

    The arch_db source term is always en_US. ``requested`` (if given) is validated
    against the website's active languages; otherwise the active languages are used.
    """
    active = await _website_active_languages(api, website_id)
    if not active:
        raise ValueError(f"Website {website_id} has no active language")
    if requested:
        unknown = [lang for lang in requested if lang not in active]
        if unknown:
            raise ValueError(
                f"Language(s) {', '.join(sorted(unknown))} are not active on website {website_id}"
            )
        languages = list(requested)
    else:
        languages = sorted(active)
    # en_US is the arch_db source language and must be available for term mapping.
    if "en_US" not in languages:
        languages = ["en_US", *languages]
    return "en_US", languages


def _blog_content(content: str | None, content_format: str,
                  name: str | None) -> tuple[str | None, str | None]:
    """Return (content HTML, name) after applying the requested content format."""
    if content_format not in CONTENT_FORMATS:
        raise ValueError('content_format must be "html" or "marked_text"')
    if content_format == "html" or content is None:
        return content, name
    try:
        document = convert_marked_text(content)
    except MarkedTextError as exc:
        raise ValueError(str(exc)) from exc
    return document.html, name if name is not None else document.title


async def _primary_lang_context(api: OdooJson2, website_id: int, lang: str | None) -> dict[str, str] | None:
    """Return a write context for lang, which must be the website's primary language."""
    if lang is None:
        return None
    source_lang, _ = await _blog_website_languages(api, website_id)
    if lang != source_lang:
        raise ValueError(
            f"Website {website_id} primary language is {source_lang}, not {lang}; write the post in "
            f"{source_lang} and add {lang} with set_blog_post_translation"
        )
    return {"lang": source_lang}


def _image_info(image_base64: str, filename: str) -> tuple[bytes, str]:
    if not isinstance(filename, str) or not filename.strip() or len(filename) > 255:
        raise ValueError("filename must be a non-empty filename of at most 255 characters")
    if not isinstance(image_base64, str) or len(image_base64) > 7 * 1024 * 1024:
        raise ValueError("Image must be no larger than 5 MB")
    try:
        content = base64.b64decode(image_base64, validate=True)
    except (TypeError, binascii.Error) as exc:
        raise ValueError("image_base64 must contain valid base64 data") from exc
    if not content or len(content) > 5 * 1024 * 1024:
        raise ValueError("Image must be non-empty and no larger than 5 MB")
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif content.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        raise ValueError("Image must be a PNG, JPEG, or WebP file")
    suffix = os.path.splitext(filename)[1].lower()
    matching_suffix = {"image/png": {".png"}, "image/jpeg": {".jpg", ".jpeg"},
                       "image/webp": {".webp"}}
    if suffix not in matching_suffix[mime]:
        raise ValueError("filename extension must match the PNG, JPEG, or WebP image data")
    return content, mime


async def _website_url_base(api: OdooJson2, website_id: int) -> str:
    website = await api.read("website", website_id, ["domain"])
    domain = website.get("domain") or api.instance.base_url
    if isinstance(domain, str) and domain and not domain.startswith(("https://", "http://")):
        domain = "https://" + domain
    return domain.rstrip("/") + "/"


def _seo_value_matches(current: Any, old_value: str) -> bool:
    """True when the current SEO value equals old_value.

    Odoo returns False (JSON-2/XML-RPC) or None for an unset field; both count as empty,
    so old_value "" matches them.
    """
    if current is None or current is False:
        return old_value in (None, "")
    return str(current) == old_value


async def _page_seo_fields(api: OdooJson2) -> tuple[list[str], set[str]]:
    """Return (SEO metadata fields on website.page, the translatable ones), via fields_get.

    The three text fields (title, description, keywords) must exist and be translatable on
    this Odoo instance. website_meta_og_img is included whenever it exists; Odoo 17-19
    declare it as a plain (non-translatable) Char, so one value is shared by every
    language. Raises a clear error otherwise so writes never target a missing field.
    """
    metadata = await api.fields_get("website.page", ["type", "translate"])
    available: list[str] = []
    for field in ("website_meta_title", "website_meta_description", "website_meta_keywords"):
        info = metadata.get(field)
        if not isinstance(info, dict) or not info.get("translate"):
            raise OdooApiError(
                f"Field {field!r} is missing or not translatable on website.page in this "
                f"Odoo instance; cannot apply SEO metadata changes"
            )
        available.append(field)
    translatable = set(available)
    og_info = metadata.get("website_meta_og_img")
    if isinstance(og_info, dict):
        available.append("website_meta_og_img")
        if og_info.get("translate"):
            translatable.add("website_meta_og_img")
    return available, translatable


def _page_seo_warnings(field: str, new_value: str) -> list[str]:
    """Return non-blocking length warnings for a new SEO value."""
    warnings: list[str] = []
    if field == "website_meta_title" and len(new_value) > SEO_TITLE_MAX:
        warnings.append(
            f"website_meta_title is {len(new_value)} characters "
            f"(recommended max {SEO_TITLE_MAX})"
        )
    if field == "website_meta_description" and len(new_value) > SEO_DESCRIPTION_MAX:
        warnings.append(
            f"website_meta_description is {len(new_value)} characters "
            f"(recommended max {SEO_DESCRIPTION_MAX})"
        )
    return warnings


_COVER_IMAGE_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)")


def _cover_image_url(cover_properties: Any, base_url: str) -> str | None:
    """Return the absolute URL of a blog post cover image, or None without one."""
    if isinstance(cover_properties, str):
        try:
            cover_properties = json.loads(cover_properties or "{}")
        except json.JSONDecodeError:
            return None
    if not isinstance(cover_properties, dict):
        return None
    match = _COVER_IMAGE_URL.search(str(cover_properties.get("background-image") or ""))
    return urljoin(base_url, match.group(1).lstrip("/")) if match else None


def _absolute_blog_post_url(post: dict[str, Any], base_url: str) -> dict[str, Any]:
    path = post.get("website_url")
    if isinstance(path, str) and path:
        post["website_url"] = urljoin(base_url, path.lstrip("/"))
    return post


def _validate_date(value: str, label: str) -> str:
    try:
        date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must use YYYY-MM-DD format") from exc
    return value


def _validate_odoo_datetime_bound(value: str, label: str, *, end_of_day: bool) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must use YYYY-MM-DD or an ISO datetime")
    try:
        if len(value) == 10:
            date.fromisoformat(value)
            return value + (" 23:59:59" if end_of_day else " 00:00:00")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise ValueError(f"{label} must use YYYY-MM-DD or an ISO datetime") from exc


async def _discuss_channel_model(api: OdooJson2) -> str:
    """Odoo renamed mail.channel to discuss.channel in newer releases."""
    version = await api.version()
    info = version.get("server_version_info") or version.get("version_info")
    major = info[0] if isinstance(info, (list, tuple)) and info else None
    if major is None:
        match = re.match(r"\s*(\d+)", str(version.get("server_version") or version.get("version") or ""))
        major = int(match.group(1)) if match else 0
    return "discuss.channel" if major >= 17 else "mail.channel"


async def _helpdesk_model_names(api: OdooJson2) -> tuple[str, str]:
    """Resolve stage/team models from the installed helpdesk.ticket relations.

    Odoo Enterprise and OCA Helpdesk use different models while sharing
    helpdesk.ticket, so inspect that model rather than guessing from the edition.
    """
    ticket_fields = await api.fields_get("helpdesk.ticket", ["type", "relation"])
    team_model = (ticket_fields.get("team_id") or {}).get("relation")
    stage_model = (ticket_fields.get("stage_id") or {}).get("relation")
    allowed = {
        ("helpdesk.team", "helpdesk.stage"),
        ("helpdesk.ticket.team", "helpdesk.ticket.stage"),
    }
    if (team_model, stage_model) not in allowed:
        raise OdooApiError("This Helpdesk installation exposes unsupported team or stage models")
    return team_model, stage_model


async def _helpdesk_fields(api: OdooJson2, model: str, requested: list[str]) -> list[str]:
    metadata = await api.fields_get(model, ["type", "relation"])
    return [field for field in requested if field in metadata]


def _require_helpdesk_fields(model: str, metadata: dict[str, Any], requested: list[str]) -> None:
    missing = [field for field in requested if field not in metadata]
    if missing:
        raise ValueError(f"{model} does not support these fields: {', '.join(missing)}")


def _task_priority(value: Any) -> str:
    """Normalize a priority input ("2" or 2) to its selection key."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("priority must be a selection key such as \"0\" or \"1\"")
    key = str(value).strip()
    if not key.isdigit():
        raise ValueError(f"priority must be a selection key such as \"0\" or \"1\"; got {value!r}")
    return key


async def _check_task_write_fields(api: Any, values: dict[str, Any]) -> None:
    """Check task write fields against this instance before writing.

    `allocated_hours` is part of the Project app from Odoo 17 on (older versions name it
    `planned_hours`). `priority` keys differ by version, so they are checked against the
    instance's selection. `depend_on_ids` is a many2many set with Odoo's command protocol
    `[[6, 0, ids]]`, and the recurrence fields (`recurring_task`, `repeat_interval`,
    `repeat_unit`, `repeat_type`, `repeat_until`) may not exist or may offer different
    selection keys on every instance; all are validated against the instance's own
    fields_get. Raises before anything is written.
    """
    if not (set(values) & {"allocated_hours", "priority", "depend_on_ids", *TASK_OPTIONAL_FIELDS}):
        return
    metadata = await api.fields_get("project.task", ["type", "selection"])
    if "allocated_hours" in values and "allocated_hours" not in metadata:
        raise ValueError(
            "The Odoo instance has no 'project.task' field allocated_hours; nothing was "
            "written. 'allocated_hours' is part of the Project app from Odoo 17 on; Odoo 16 "
            "and earlier call it 'planned_hours', which these tools do not write."
        )
    if "priority" in values:
        selection = (metadata.get("priority") or {}).get("selection") or []
        keys = [str(item[0]) for item in selection if isinstance(item, (list, tuple)) and item]
        if keys and values["priority"] not in keys:
            offered = ", ".join(f'"{key}" ({label})' for key, label in selection)
            raise ValueError(
                f"priority {values['priority']!r} is not offered by this Odoo instance; "
                f"use one of: {offered}. Nothing was written."
            )
    if "depend_on_ids" in values and "depend_on_ids" not in metadata:
        raise ValueError(
            "The Odoo instance has no 'project.task' field depend_on_ids; nothing was "
            "written. Task dependencies come from the project_task_dependency module."
        )
    if "recurring_task" in values:
        if "recurring_task" not in metadata:
            raise ValueError(
                "The Odoo instance has no 'project.task' field recurring_task; nothing was "
                "written. Recurrence comes from the planning/task_recurrence module."
            )
        if not isinstance(values["recurring_task"], bool):
            raise ValueError("recurring_task must be true or false")
    if "repeat_interval" in values and "repeat_interval" not in metadata:
        raise ValueError(
            "The Odoo instance has no 'project.task' field repeat_interval; nothing was "
            "written."
        )
    if "repeat_unit" in values:
        if "repeat_unit" not in metadata:
            raise ValueError(
                "The Odoo instance has no 'project.task' field repeat_unit; nothing was "
                "written."
            )
        _check_task_selection(metadata, "repeat_unit", values["repeat_unit"], "repeat_unit")
    if "repeat_type" in values:
        if "repeat_type" not in metadata:
            raise ValueError(
                "The Odoo instance has no 'project.task' field repeat_type; nothing was "
                "written."
            )
        _check_task_selection(metadata, "repeat_type", values["repeat_type"], "repeat_type")
    if "repeat_until" in values and "repeat_until" not in metadata:
        raise ValueError(
            "The Odoo instance has no 'project.task' field repeat_until; nothing was "
            "written."
        )


def _helpdesk_stage_native_values(values: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Map stable stage inputs to each implementation's field names."""
    result = dict(values)
    if "mail_template_id" in result:
        target = "mail_template_id" if "mail_template_id" in metadata else "template_id"
        if target not in metadata:
            raise ValueError("This Helpdesk installation does not support stage email templates")
        result[target] = result.pop("mail_template_id")
    if "closed" in result:
        if "closed" in metadata:
            pass
        elif "fold" in metadata:
            if "fold" in result and result["fold"] != result["closed"]:
                raise ValueError("On this Helpdesk installation, fold and closed use the same stage setting")
            result["fold"] = result["closed"]
            result.pop("closed")
        else:
            raise ValueError("This Helpdesk installation does not support closed stages")
    return result


async def _require_helpdesk_mail_template(api: OdooJson2, template_id: int) -> None:
    template_id = _positive_id(template_id, "mail_template_id")
    fields = await api.fields_get("mail.template", ["type", "relation"])
    if "model" in fields:
        template = await api.read("mail.template", template_id, ["model"])
        model_name = template.get("model")
    elif "model_id" in fields:
        template = await api.read("mail.template", template_id, ["model_id"])
        model_id = _relation_id(template.get("model_id"))
        model_name = (await api.read("ir.model", model_id, ["model"])).get("model") if model_id else None
    else:
        raise ValueError("Could not verify the model of the selected email template")
    if model_name != "helpdesk.ticket":
        raise ValueError("mail_template_id must be an email template for helpdesk.ticket")


def _validate_lang_code(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z]{2,3}(?:_[A-Z]{2}|_[0-9]{3})?(?:@[a-z]+)?", value):
        raise ValueError("lang must use Odoo res.lang.code format, for example es_ES, es_419, or sr@latin")
    return value


def _future_blog_date(value: str) -> tuple[datetime, str]:
    if not isinstance(value, str):
        raise ValueError("post_date must be an ISO 8601 datetime with a timezone or UTC")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("post_date must be an ISO 8601 datetime with a timezone or UTC") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("post_date must include a timezone or Z for UTC")
    utc_date = parsed.astimezone(timezone.utc)
    if utc_date < datetime.now(timezone.utc) + timedelta(minutes=10):
        raise ValueError("post_date must be at least 10 minutes in the future")
    odoo_datetime = utc_date.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    return utc_date, odoo_datetime


def _odoo_datetime_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _validate_visibility(value: str) -> None:
    allowed = {"followers", "invited_users", "employees", "portal"}
    if value not in allowed:
        raise ValueError(f"privacy_visibility must be one of: {', '.join(sorted(allowed))}")


def create_server(instances: dict[str, OdooInstance] | None = None,
                  users: UserDirectory | None = None) -> FastMCP:
    configured = instances if instances is not None else load_instances()
    user_directory = users if users is not None else UserDirectory.load(
        required=False, instance_names=configured.keys()
    )
    mcp_path = os.getenv("MCP_PATH", "/mcp")
    mcp = FastMCP("Odoo Projects and Website", host=os.getenv("MCP_HOST", "127.0.0.1"),
                  port=int(os.getenv("MCP_PORT", "8000")), streamable_http_path=mcp_path,
                  stateless_http=True, json_response=True)

    def target(instance: str, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> OdooJson2:
        if instance not in configured:
            raise ValueError(f"Unknown Odoo instance {instance!r}; choose a configured instance explicitly")
        return OdooJson2(configured[instance], company=company)

    @mcp.tool()
    async def check_odoo_connection(instance: str, ctx: Context) -> dict[str, Any]:
        """Read the public Odoo version endpoint for a named instance; no writes are made."""
        require_tool_access("check_odoo_connection", instance)
        api = target(instance)
        try:
            version = await api.version()
            return {"instance": instance, "version": version.get("server_version", version.get("version")),
                    "version_info": version.get("server_version_info", version.get("version_info"))}
        finally:
            await api.close()

    @mcp.tool()
    async def list_companies(instance: str, ctx: Context) -> list[dict[str, Any]]:
        """List companies available to the configured Odoo user for explicit selection."""
        require_tool_access("list_companies", instance)
        if instance not in configured:
            raise ValueError(f"Unknown Odoo instance {instance!r}; choose a configured instance explicitly")
        api = OdooJson2(configured[instance], enforce_company=False)
        try:
            companies = await api.accessible_companies()
            restricted = configured[instance].company
            return [item for item in companies if not restricted or item["name"] == restricted]
        finally:
            await api.close()

    @mcp.tool()
    async def search_projects(instance: str, ctx: Context, query: str = "", limit: int = 20,
                             include_archived: bool = False, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Search Odoo projects by name."""
        require_tool_access("search_projects", instance)
        limit = _limit(limit)
        domain = [["name", "ilike", query]] if query else []
        api = target(instance, company)
        try:
            return await api.search_read(
                "project.project", domain, PROJECT_FIELDS, limit,
                context={"active_test": not include_archived},
            )
        finally:
            await api.close()

    @mcp.tool()
    async def get_project(instance: str, project_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Get one project by ID."""
        require_tool_access("get_project", instance)
        api = target(instance, company)
        try:
            return await api.read("project.project", _positive_id(project_id, "project_id"), PROJECT_FIELDS,
                                  context={"active_test": False})
        finally:
            await api.close()

    @mcp.tool()
    async def create_project(
        instance: str,
        name: str,
        ctx: Context,
        description: str = "",
        privacy_visibility: str | None = None,
        user_id: int | None = None,
        partner_id: int | None = None,
        date_start: str | None = None,
        date_end: str | None = None,
    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, int]:
        """Create a project using an explicit allowlist of general project fields."""
        require_tool_access("create_project", instance)
        if not name.strip():
            raise ValueError("name must not be empty")
        values: dict[str, Any] = {"name": name.strip()}
        if description:
            values["description"] = description
        if privacy_visibility is not None:
            _validate_visibility(privacy_visibility)
            values["privacy_visibility"] = privacy_visibility
        if user_id is not None:
            values["user_id"] = _positive_id(user_id, "user_id")
        if partner_id is not None:
            values["partner_id"] = _positive_id(partner_id, "partner_id")
        if date_start:
            values["date_start"] = _validate_date(date_start, "date_start")
        if date_end:
            values["date"] = _validate_date(date_end, "date_end")
        api = target(instance, company)
        try:
            return {"project_id": await api.create("project.project", values)}
        finally:
            await api.close()

    @mcp.tool()
    async def update_project(
        instance: str,
        project_id: int,
        ctx: Context,
        name: str | None = None,
        description: str | None = None,
        active: bool | None = None,
        privacy_visibility: str | None = None,
        user_id: int | None = None,
        partner_id: int | None = None,
        date_start: str | None = None,
        date_end: str | None = None,
    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Update only supplied general project fields from the tool's allowlist."""
        require_tool_access("update_project", instance)
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip():
                raise ValueError("name must not be empty")
            values["name"] = name.strip()
        if description is not None:
            values["description"] = description
        if active is not None:
            values["active"] = active
        if privacy_visibility is not None:
            _validate_visibility(privacy_visibility)
            values["privacy_visibility"] = privacy_visibility
        if user_id is not None:
            values["user_id"] = _positive_id(user_id, "user_id")
        if partner_id is not None:
            values["partner_id"] = _positive_id(partner_id, "partner_id")
        if date_start is not None:
            values["date_start"] = _validate_date(date_start, "date_start") if date_start else False
        if date_end is not None:
            values["date"] = _validate_date(date_end, "date_end") if date_end else False
        if not values:
            raise ValueError("Provide at least one project field to update")
        api = target(instance, company)
        try:
            return {"updated": await api.write("project.project", _positive_id(project_id, "project_id"), values)}
        finally:
            await api.close()

    @mcp.tool()
    async def archive_project(instance: str, project_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Archive a project and all its tasks by changing its active flag."""
        require_tool_access("archive_project", instance)
        api = target(instance, company)
        try:
            return {"archived": await api.write(
                "project.project", _positive_id(project_id, "project_id"), {"active": False}
            )}
        finally:
            await api.close()

    @mcp.tool()
    async def unarchive_project(instance: str, project_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Restore a project and all its tasks, including tasks archived individually beforehand."""
        require_tool_access("unarchive_project", instance)
        api = target(instance, company)
        try:
            return {"unarchived": await api.write(
                "project.project", _positive_id(project_id, "project_id"), {"active": True}
            )}
        finally:
            await api.close()

    @mcp.tool()
    async def search_tasks(instance: str, ctx: Context, query: str = "", project_id: int | None = None,
                          limit: int = 20, include_archived: bool = False, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None,
                          include_description: bool = True, overdue_only: bool = False) -> list[dict[str, Any]]:
        """Search Odoo tasks by name and optional project.

        include_description defaults to True; set it False to drop the (often large)
        description field from every row. overdue_only returns only tasks whose
        date_deadline is before today and whose state is not 1_done or 1_canceled.
        Every row also carries the task dependencies (depend_on_ids) and the recurrence
        fields (recurring_task, repeat_interval, repeat_unit, repeat_type, repeat_until)
        that exist on this Odoo instance.
        """
        require_tool_access("search_tasks", instance)
        domain: list = []
        if query:
            domain.append(["name", "ilike", query])
        if project_id is not None:
            domain.append(["project_id", "=", _positive_id(project_id, "project_id")])
        if overdue_only:
            today = date.today().isoformat()
            domain.append(["date_deadline", "<", today])
            domain.append(["state", "not in", ["1_done", "1_canceled"]])
        api = target(instance, company)
        try:
            metadata = await api.fields_get("project.task", ["type", "selection"])
            available = (_available_estimation_fields(metadata) + _available_subtask_fields(metadata)
                         + _available_task_optional_fields(metadata))
            rows = await api.search_read(
                "project.task", domain, _task_read_fields(include_description, available), _limit(limit),
                context={"active_test": not include_archived},
            )
            _add_priority_labels(rows, _cached_priority_labels(instance, metadata))
            return rows
        finally:
            await api.close()

    @mcp.tool()
    async def get_task(instance: str, task_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Get one task by ID.

        Returns the always-present task fields (including priority and parent_id, the
        parent task) plus the estimation hours (allocated, effective, remaining) and the
        subtask fields (child_ids, subtask_count) that exist on this Odoo instance, plus the
        task dependencies (depend_on_ids) and the recurrence fields (recurring_task,
        repeat_interval, repeat_unit, repeat_type, repeat_until) that exist on this instance,
        together with a priority_label carrying the Odoo label for the task's priority.
        """
        require_tool_access("get_task", instance)
        api = target(instance, company)
        try:
            metadata = await api.fields_get("project.task", ["type", "selection"])
            available = (_available_estimation_fields(metadata) + _available_subtask_fields(metadata)
                         + _available_task_optional_fields(metadata))
            task = await api.read("project.task", _positive_id(task_id, "task_id"),
                                  _task_read_fields(True, available),
                                  context={"active_test": False})
            _add_priority_labels([task], _cached_priority_labels(instance, metadata))
            return task
        finally:
            await api.close()

    async def _support_ticket_message_counts(api: OdooJson2, ticket_ids: list[int]) -> dict[int, int]:
        if not ticket_ids:
            return {}
        rows = await api.search_read(
            "mail.message",
            [["model", "=", "helpdesk.ticket"], ["res_id", "in", ticket_ids],
             ["message_type", "in", SUPPORT_TICKET_MESSAGE_TYPES]],
            ["res_id"], MAX_MESSAGES_COUNTED + 1, order="id asc",
        )
        if len(rows) > MAX_MESSAGES_COUNTED:
            raise OdooApiError("Too many ticket messages to count; use a smaller limit")
        counts = dict.fromkeys(ticket_ids, 0)
        for row in rows:
            if row.get("res_id") in counts:
                counts[row["res_id"]] += 1
        return counts

    @mcp.tool()
    async def search_discuss_channels(instance: str, ctx: Context, query: str = "",
                                     limit: int = 20, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Find Odoo Discuss channels by name so their messages can be read by channel ID."""
        require_tool_access("search_discuss_channels", instance)
        domain: list = [["name", "ilike", query]] if query else []
        api = target(instance, company)
        try:
            channel_model = await _discuss_channel_model(api)
            return await api.search_read(channel_model, domain,
                ["id", "name", "channel_type", "public"], _limit(limit), "name asc, id asc")
        finally:
            await api.close()

    @mcp.tool()
    async def get_discuss_channel_messages(instance: str, channel_id: int, date_from: str,
                                           date_to: str, ctx: Context, limit: int = 100,
                                           offset: int = 0, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Read Discuss channel messages within an inclusive ISO date/datetime range, oldest first.

        date_from and date_to accept YYYY-MM-DD or an Odoo datetime (YYYY-MM-DD HH:MM:SS).
        """
        require_tool_access("get_discuss_channel_messages", instance)
        channel_id = _positive_id(channel_id, "channel_id")
        limit, offset = _limit(limit), _offset(offset)
        start = _validate_odoo_datetime_bound(date_from, "date_from", end_of_day=False)
        end = _validate_odoo_datetime_bound(date_to, "date_to", end_of_day=True)
        if start > end:
            raise ValueError("date_from must be on or before date_to")
        api = target(instance, company)
        try:
            channel_model = await _discuss_channel_model(api)
            await api.read(channel_model, channel_id, ["id"])
            return await api.search_read("mail.message", [
                ["model", "=", channel_model], ["res_id", "=", channel_id],
                ["message_type", "in", ["email", "comment", "email_outgoing"]],
                ["date", ">=", start], ["date", "<=", end],
            ], ["id", "date", "author_id", "email_from", "message_type", "subtype_id", "body"],
                limit, "date asc, id asc", offset=offset)
        finally:
            await api.close()

    @mcp.tool()
    async def list_mail_template_models(instance: str, ctx: Context, query: str = "",
                                       limit: int = 100,
                                       company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """List Odoo model IDs and technical names to select a mail template's model_id."""
        require_tool_access("list_mail_template_models", instance)
        domain = [["model", "ilike", query]] if query else []
        api = target(instance, company)
        try:
            return await api.search_read("ir.model", domain, ["id", "model", "name"], _limit(limit), "model asc")
        finally:
            await api.close()

    @mcp.tool()
    async def search_mail_templates(instance: str, ctx: Context, query: str = "",
                                    model_id: int | None = None, include_archived: bool = False,
                                    limit: int = 20, offset: int = 0,
                                    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Search mail templates by name or subject, optionally scoped to an Odoo model."""
        require_tool_access("search_mail_templates", instance)
        domain: list = []
        if query:
            domain.extend(["|", ["name", "ilike", query], ["subject", "ilike", query]])
        if model_id is not None:
            domain.append(["model_id", "=", _positive_id(model_id, "model_id")])
        api = target(instance, company)
        try:
            return await api.search_read("mail.template", domain,
                ["id", "name", "model_id", "subject", "email_from", "active"], _limit(limit),
                offset=_offset(offset), context={"active_test": not include_archived})
        finally:
            await api.close()

    @mcp.tool()
    async def get_mail_template(instance: str, template_id: int, ctx: Context,
                                company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Read a mail template in the connection user's default Odoo language."""
        require_tool_access("get_mail_template", instance)
        api = target(instance, company)
        try:
            return await api.read("mail.template", _positive_id(template_id, "template_id"),
                ["id", "name", "model_id", "subject", "email_from", "email_to", "email_cc",
                 "reply_to", "body_html", "lang", "auto_delete", "use_default_to", "active"])
        finally:
            await api.close()

    @mcp.tool()
    async def create_mail_template(instance: str, name: str, model_id: int, subject: str,
                                  body_html: str, ctx: Context, email_from: str | None = None,
                                  email_to: str | None = None, email_cc: str | None = None,
                                  reply_to: str | None = None, lang: str | None = None,
                                  auto_delete: bool | None = None, use_default_to: bool | None = None,
                                  company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Create an active mail template for a selected Odoo model.

        body_html must not contain scripts, frames, embedded objects, forms, event handlers or
        javascript: URLs (error unsafe_content, nothing written). Returns template_id and
        warnings: external images (possible tracking), dynamic expressions Odoo will evaluate,
        and unescaped t-raw output, for a human to review before the template sends mail."""
        require_tool_access("create_mail_template", instance)
        if not name.strip(): raise ValueError("name must not be empty")
        if not subject.strip(): raise ValueError("subject must not be empty")
        model_id = _positive_id(model_id, "model_id")
        values: dict[str, Any] = {"name": name.strip(), "model_id": model_id,
                                  "subject": subject, "body_html": body_html, "active": True}
        for field, value in (("email_from", email_from), ("email_to", email_to),
                             ("email_cc", email_cc), ("reply_to", reply_to), ("lang", lang)):
            if value is not None: values[field] = value
        if auto_delete is not None: values["auto_delete"] = auto_delete
        if use_default_to is not None: values["use_default_to"] = use_default_to
        warnings = check_template_content(values)
        api = target(instance, company)
        try:
            await api.read("ir.model", model_id, ["id"])
            return {"template_id": await api.create("mail.template", values), "warnings": warnings}
        finally:
            await api.close()

    @mcp.tool()
    async def update_mail_template(instance: str, template_id: int, ctx: Context,
                                   name: str | None = None, model_id: int | None = None,
                                   subject: str | None = None, body_html: str | None = None,
                                   email_from: str | None = None, email_to: str | None = None,
                                   email_cc: str | None = None, reply_to: str | None = None,
                                   lang: str | None = None, auto_delete: bool | None = None,
                                   use_default_to: bool | None = None,
                                   company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Update supplied fields in the connection user's default language; use the translation tool for other languages.

        Content checks and warnings are the same as create_mail_template."""
        require_tool_access("update_mail_template", instance)
        template_id = _positive_id(template_id, "template_id")
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip(): raise ValueError("name must not be empty")
            values["name"] = name.strip()
        if model_id is not None: values["model_id"] = _positive_id(model_id, "model_id")
        if subject is not None: values["subject"] = subject
        for field, value in (("body_html", body_html), ("email_from", email_from),
                             ("email_to", email_to), ("email_cc", email_cc),
                             ("reply_to", reply_to), ("lang", lang)):
            if value is not None: values[field] = value
        if auto_delete is not None: values["auto_delete"] = auto_delete
        if use_default_to is not None: values["use_default_to"] = use_default_to
        if not values: raise ValueError("Provide at least one mail template field to update")
        warnings = check_template_content(values)
        api = target(instance, company)
        try:
            if model_id is not None: await api.read("ir.model", model_id, ["id"])
            await api.read("mail.template", template_id, ["id"])
            return {"updated": await api.write("mail.template", template_id, values), "warnings": warnings}
        finally:
            await api.close()

    @mcp.tool()
    async def archive_mail_template(instance: str, template_id: int, ctx: Context,
                                    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Archive a mail template without deleting it."""
        require_tool_access("archive_mail_template", instance)
        template_id = _positive_id(template_id, "template_id")
        api = target(instance, company)
        try:
            await api.read("mail.template", template_id, ["id"])
            return {"updated": await api.write("mail.template", template_id, {"active": False})}
        finally:
            await api.close()

    @mcp.tool()
    async def unarchive_mail_template(instance: str, template_id: int, ctx: Context,
                                      company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Reactivate an archived mail template."""
        require_tool_access("unarchive_mail_template", instance)
        template_id = _positive_id(template_id, "template_id")
        api = target(instance, company)
        try:
            await api.read("mail.template", template_id, ["id"])
            return {"updated": await api.write("mail.template", template_id, {"active": True})}
        finally:
            await api.close()

    @mcp.tool()
    async def get_mail_template_translation(instance: str, template_id: int, lang: str, ctx: Context,
                                            company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Read the translated name, subject, and HTML body for an active Odoo language."""
        require_tool_access("get_mail_template_translation", instance)
        _validate_lang_code(lang)
        api = target(instance, company)
        try:
            languages = await api.search_read("res.lang", [["code", "=", lang], ["active", "=", True]], ["code"], 1)
            if not languages: raise ValueError(f"Language {lang} is not installed or active in Odoo")
            template_id = _positive_id(template_id, "template_id")
            row = await api.read("mail.template", template_id, ["name", "subject", "body_html"], context={"lang": lang})
            return {"template_id": template_id, "lang": lang, **row}
        finally:
            await api.close()

    @mcp.tool()
    async def update_mail_template_translation(instance: str, template_id: int, lang: str, ctx: Context,
                                               name: str | None = None, subject: str | None = None,
                                               body_html: str | None = None,
                                               company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Update only translated name, subject, or body_html in one active Odoo language.

        Content checks and warnings are the same as create_mail_template."""
        require_tool_access("update_mail_template_translation", instance)
        _validate_lang_code(lang)
        values = {field: value for field, value in (("name", name), ("subject", subject), ("body_html", body_html))
                  if value is not None}
        if not values: raise ValueError("Provide at least one translated field: name, subject, or body_html")
        if name is not None and not name.strip(): raise ValueError("translated name must not be empty")
        if subject is not None and not subject.strip(): raise ValueError("translated subject must not be empty")
        warnings = check_template_content(values)
        api = target(instance, company)
        try:
            languages = await api.search_read("res.lang", [["code", "=", lang], ["active", "=", True]], ["code"], 1)
            if not languages: raise ValueError(f"Language {lang} is not installed or active in Odoo")
            template_id = _positive_id(template_id, "template_id")
            await api.read("mail.template", template_id, ["id"])
            return {"updated": await api.write("mail.template", template_id, values, context={"lang": lang}),
                    "warnings": warnings}
        finally:
            await api.close()

    @mcp.tool()
    async def search_partners(instance: str, ctx: Context, query: str = "",
                              email: str | None = None, phone: str | None = None,
                              include_archived: bool = False, limit: int = 20, offset: int = 0,
                              company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Search Odoo contacts and companies by name, email, or phone."""
        require_tool_access("search_partners", instance)
        domain: list = []
        if query:
            domain.extend(["|", "|", ["name", "ilike", query], ["email", "ilike", query], ["phone", "ilike", query]])
        if email:
            domain.append(["email", "ilike", email])
        if phone:
            domain.append(["phone", "ilike", phone])
        api = target(instance, company)
        try:
            return await api.search_read("res.partner", domain,
                await _partner_read_fields(api),
                _limit(limit), offset=_offset(offset), context={"active_test": not include_archived})
        finally:
            await api.close()

    @mcp.tool()
    async def get_partner(instance: str, partner_id: int, ctx: Context,
                          company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Read one Odoo contact or company by ID."""
        require_tool_access("get_partner", instance)
        api = target(instance, company)
        try:
            return await api.read("res.partner", _positive_id(partner_id, "partner_id"),
                await _partner_read_fields(api))
        finally:
            await api.close()

    @mcp.tool()
    async def create_partner(instance: str, name: str, ctx: Context, is_company: bool = False,
                             parent_id: int | None = None, email: str | None = None,
                             phone: str | None = None, mobile: str | None = None,
                             website: str | None = None, street: str | None = None,
                             street2: str | None = None, city: str | None = None,
                             zip_code: str | None = None, country_id: int | None = None,
                             category_ids: list[int] | None = None,
                             company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, int]:
        """Create a contact or company with explicitly supplied fields."""
        require_tool_access("create_partner", instance)
        if not name.strip():
            raise ValueError("name must not be empty")
        values: dict[str, Any] = {"name": name.strip(), "is_company": is_company}
        for field, value in (("parent_id", parent_id), ("country_id", country_id)):
            if value is not None:
                values[field] = _positive_id(value, field)
        for field, value in (("email", email), ("phone", phone), ("mobile", mobile),
                             ("website", website), ("street", street), ("street2", street2),
                             ("city", city), ("zip", zip_code)):
            if value is not None:
                values[field] = value
        if category_ids is not None:
            values["category_id"] = [[6, 0, [_positive_id(item, "category_id") for item in category_ids]]]
        api = target(instance, company)
        try:
            await _check_partner_values(api, values)
            return {"partner_id": await api.create("res.partner", values)}
        finally:
            await api.close()

    @mcp.tool()
    async def update_partner(instance: str, partner_id: int, ctx: Context,
                             name: str | None = None, is_company: bool | None = None,
                             parent_id: int | None = None, clear_parent: bool = False,
                             email: str | None = None, phone: str | None = None,
                             mobile: str | None = None, website: str | None = None,
                             street: str | None = None, street2: str | None = None,
                             city: str | None = None, zip_code: str | None = None,
                             country_id: int | None = None, clear_country: bool = False,
                             category_ids: list[int] | None = None,
                             company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Update supplied contact or company fields; empty strings clear text fields."""
        require_tool_access("update_partner", instance)
        if parent_id is not None and clear_parent:
            raise ValueError("Use either parent_id or clear_parent, not both")
        if country_id is not None and clear_country:
            raise ValueError("Use either country_id or clear_country, not both")
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip(): raise ValueError("name must not be empty")
            values["name"] = name.strip()
        if is_company is not None: values["is_company"] = is_company
        if parent_id is not None: values["parent_id"] = _positive_id(parent_id, "parent_id")
        if clear_parent: values["parent_id"] = False
        if country_id is not None: values["country_id"] = _positive_id(country_id, "country_id")
        if clear_country: values["country_id"] = False
        for field, value in (("email", email), ("phone", phone), ("mobile", mobile),
                             ("website", website), ("street", street), ("street2", street2),
                             ("city", city), ("zip", zip_code)):
            if value is not None: values[field] = value
        if category_ids is not None:
            values["category_id"] = [[6, 0, [_positive_id(item, "category_id") for item in category_ids]]]
        if not values:
            raise ValueError("Provide at least one partner field to update")
        api = target(instance, company)
        try:
            await api.read("res.partner", _positive_id(partner_id, "partner_id"), ["id"])
            await _check_partner_values(api, values)
            return {"updated": await api.write("res.partner", partner_id, values)}
        finally:
            await api.close()

    @mcp.tool()
    async def archive_partner(instance: str, partner_id: int, ctx: Context,
                              company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Archive a contact or company without deleting it."""
        require_tool_access("archive_partner", instance)
        partner_id = _positive_id(partner_id, "partner_id")
        api = target(instance, company)
        try:
            await api.read("res.partner", partner_id, ["id"])
            return {"updated": await api.write("res.partner", partner_id, {"active": False})}
        finally:
            await api.close()

    @mcp.tool()
    async def unarchive_partner(instance: str, partner_id: int, ctx: Context,
                                company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Reactivate an archived contact or company."""
        require_tool_access("unarchive_partner", instance)
        partner_id = _positive_id(partner_id, "partner_id")
        api = target(instance, company)
        try:
            await api.read("res.partner", partner_id, ["id"])
            return {"updated": await api.write("res.partner", partner_id, {"active": True})}
        finally:
            await api.close()

    @mcp.tool()
    async def search_crm_opportunities(instance: str, ctx: Context, query: str = "",
                                       limit: int = 20, offset: int = 0, include_archived: bool = False,
                                       company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Search CRM opportunities by title, newest first; optionally include archived records."""
        require_tool_access("search_crm_opportunities", instance)
        domain: list = [["type", "=", "opportunity"]]
        if query:
            domain.append(["name", "ilike", query])
        api = target(instance, company)
        try:
            return await api.search_read("crm.lead", domain,
                ["id", "name", "partner_id", "contact_name", "function", "email_from", "phone", "website", "expected_revenue",
                 "probability", "priority", "stage_id", "user_id", "team_id", "date_deadline",
                 "tag_ids", "source_id", "medium_id", "campaign_id", "active", "description"],
                _limit(limit), offset=_offset(offset), context={"active_test": not include_archived})
        finally:
            await api.close()

    @mcp.tool()
    async def get_crm_opportunity(instance: str, opportunity_id: int, ctx: Context,
                                  company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Read one CRM opportunity by ID."""
        require_tool_access("get_crm_opportunity", instance)
        api = target(instance, company)
        try:
            row = await api.read("crm.lead", _positive_id(opportunity_id, "opportunity_id"),
                ["id", "name", "partner_id", "contact_name", "function", "email_from", "phone", "website", "expected_revenue",
                 "probability", "priority", "stage_id", "user_id", "team_id", "date_deadline",
                 "tag_ids", "source_id", "medium_id", "campaign_id", "active", "description", "type"])
            if row.get("type") != "opportunity":
                raise ValueError("The selected CRM record is a lead, not an opportunity")
            return row
        finally:
            await api.close()

    @mcp.tool()
    async def list_crm_stages(instance: str, ctx: Context,
                              company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """List CRM stages and IDs, which are needed to create or move opportunities."""
        require_tool_access("list_crm_stages", instance)
        api = target(instance, company)
        try:
            return await api.search_read("crm.stage", [], ["id", "name", "sequence", "team_id"], 1000, "sequence asc, id asc")
        finally:
            await api.close()

    @mcp.tool()
    async def create_crm_opportunity(instance: str, name: str, ctx: Context,
                                     partner_id: int | None = None, email: str | None = None,
                                     contact_name: str | None = None, function: str | None = None,
                                     phone: str | None = None, website: str | None = None,
                                     expected_revenue: float | None = None,
                                     probability: float | None = None, priority: str | None = None,
                                     stage_id: int | None = None, user_id: int | None = None,
                                     team_id: int | None = None, date_deadline: str | None = None,
                                     description: str | None = None, tag_ids: list[int] | None = None,
                                     source_id: int | None = None, medium_id: int | None = None,
                                     campaign_id: int | None = None,
                                     company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, int]:
        """Create a CRM opportunity with explicitly supplied fields."""
        require_tool_access("create_crm_opportunity", instance)
        if not name.strip():
            raise ValueError("name must not be empty")
        values: dict[str, Any] = {"name": name.strip(), "type": "opportunity"}
        for field, value in (("partner_id", partner_id), ("stage_id", stage_id),
                             ("user_id", user_id), ("team_id", team_id), ("source_id", source_id),
                             ("medium_id", medium_id), ("campaign_id", campaign_id)):
            if value is not None:
                values[field] = _positive_id(value, field)
        if email is not None: values["email_from"] = email
        if contact_name is not None: values["contact_name"] = contact_name
        if function is not None: values["function"] = function
        if phone is not None: values["phone"] = phone
        if website is not None: values["website"] = website
        if expected_revenue is not None:
            values["expected_revenue"] = _positive_number(expected_revenue, "expected_revenue", allow_zero=True)
        if probability is not None:
            probability = _positive_number(probability, "probability", allow_zero=True)
            if probability > 100: raise ValueError("probability must be between 0 and 100")
            values["probability"] = probability
        if priority is not None:
            if priority not in {"0", "1", "2", "3"}: raise ValueError("priority must be one of: 0, 1, 2, 3")
            values["priority"] = priority
        if tag_ids is not None:
            values["tag_ids"] = [[6, 0, [_positive_id(tag_id, "tag_id") for tag_id in tag_ids]]]
        if date_deadline is not None: values["date_deadline"] = _validate_date(date_deadline, "date_deadline")
        if description is not None: values["description"] = description
        api = target(instance, company)
        try:
            return {"opportunity_id": await api.create("crm.lead", values)}
        finally:
            await api.close()

    @mcp.tool()
    async def update_crm_opportunity(instance: str, opportunity_id: int, ctx: Context,
                                     name: str | None = None, partner_id: int | None = None,
                                     email: str | None = None, contact_name: str | None = None,
                                     function: str | None = None, phone: str | None = None,
                                     website: str | None = None,
                                     expected_revenue: float | None = None, probability: float | None = None,
                                     priority: str | None = None, user_id: int | None = None,
                                     team_id: int | None = None, date_deadline: str | None = None,
                                     description: str | None = None, tag_ids: list[int] | None = None,
                                     source_id: int | None = None, medium_id: int | None = None,
                                     campaign_id: int | None = None,
                                     company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Update supplied CRM opportunity fields; use set_crm_opportunity_stage for stage changes."""
        require_tool_access("update_crm_opportunity", instance)
        record_id = _positive_id(opportunity_id, "opportunity_id")
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip(): raise ValueError("name must not be empty")
            values["name"] = name.strip()
        for field, value in (("partner_id", partner_id), ("user_id", user_id), ("team_id", team_id),
                             ("source_id", source_id), ("medium_id", medium_id), ("campaign_id", campaign_id)):
            if value is not None: values[field] = _positive_id(value, field)
        if email is not None: values["email_from"] = email
        if contact_name is not None: values["contact_name"] = contact_name
        if function is not None: values["function"] = function
        if phone is not None: values["phone"] = phone
        if website is not None: values["website"] = website
        if expected_revenue is not None:
            values["expected_revenue"] = _positive_number(expected_revenue, "expected_revenue", allow_zero=True)
        if probability is not None:
            probability = _positive_number(probability, "probability", allow_zero=True)
            if probability > 100: raise ValueError("probability must be between 0 and 100")
            values["probability"] = probability
        if priority is not None:
            if priority not in {"0", "1", "2", "3"}: raise ValueError("priority must be one of: 0, 1, 2, 3")
            values["priority"] = priority
        if tag_ids is not None:
            values["tag_ids"] = [[6, 0, [_positive_id(tag_id, "tag_id") for tag_id in tag_ids]]]
        if date_deadline is not None: values["date_deadline"] = _validate_date(date_deadline, "date_deadline") if date_deadline else False
        if description is not None: values["description"] = description
        if not values: raise ValueError("Provide at least one opportunity field to update")
        api = target(instance, company)
        try:
            record = await api.read("crm.lead", record_id, ["type"])
            if record.get("type") != "opportunity": raise ValueError("The selected CRM record is a lead, not an opportunity")
            return {"updated": await api.write("crm.lead", record_id, values)}
        finally:
            await api.close()

    @mcp.tool()
    async def archive_crm_opportunity(instance: str, opportunity_id: int, ctx: Context,
                                      company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Archive one CRM opportunity without deleting it."""
        require_tool_access("archive_crm_opportunity", instance)
        record_id = _positive_id(opportunity_id, "opportunity_id")
        api = target(instance, company)
        try:
            record = await api.read("crm.lead", record_id, ["type"])
            if record.get("type") != "opportunity": raise ValueError("The selected CRM record is a lead, not an opportunity")
            return {"updated": await api.write("crm.lead", record_id, {"active": False})}
        finally:
            await api.close()

    @mcp.tool()
    async def unarchive_crm_opportunity(instance: str, opportunity_id: int, ctx: Context,
                                        company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Restore one archived CRM opportunity."""
        require_tool_access("unarchive_crm_opportunity", instance)
        record_id = _positive_id(opportunity_id, "opportunity_id")
        api = target(instance, company)
        try:
            record = await api.read("crm.lead", record_id, ["type"])
            if record.get("type") != "opportunity": raise ValueError("The selected CRM record is a lead, not an opportunity")
            return {"updated": await api.write("crm.lead", record_id, {"active": True})}
        finally:
            await api.close()

    @mcp.tool()
    async def set_crm_opportunity_stage(instance: str, opportunity_id: int, stage_id: int,
                                        ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Move an opportunity to an existing CRM stage."""
        require_tool_access("set_crm_opportunity_stage", instance)
        record_id, stage_id = _positive_id(opportunity_id, "opportunity_id"), _positive_id(stage_id, "stage_id")
        api = target(instance, company)
        try:
            record = await api.read("crm.lead", record_id, ["type"])
            if record.get("type") != "opportunity": raise ValueError("The selected CRM record is a lead, not an opportunity")
            return {"updated": await api.write("crm.lead", record_id, {"stage_id": stage_id})}
        finally:
            await api.close()

    @mcp.tool()
    async def list_helpdesk_teams(instance: str, ctx: Context, query: str = "",
                                  include_archived: bool = False, limit: int = 50,
                                  company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """List Helpdesk teams and IDs, optionally including inactive teams."""
        require_tool_access("list_helpdesk_teams", instance)
        domain: list = [["name", "ilike", query]] if query else []
        api = target(instance, company)
        try:
            team_model, _ = await _helpdesk_model_names(api)
            fields = await _helpdesk_fields(api, team_model,
                ["id", "name", "description", "company_id", "active"])
            _require_helpdesk_fields(team_model, await api.fields_get(team_model), ["id", "name"])
            return await api.search_read(team_model, domain, fields, _limit(limit),
                "name asc, id asc", context={"active_test": not include_archived})
        finally:
            await api.close()

    @mcp.tool()
    async def list_helpdesk_stages(instance: str, ctx: Context, team_id: int | None = None,
                                   limit: int = 100,
                                   company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """List Helpdesk stages and IDs, optionally only stages assigned to a team."""
        require_tool_access("list_helpdesk_stages", instance)
        api = target(instance, company)
        try:
            team_model, stage_model = await _helpdesk_model_names(api)
            metadata = await api.fields_get(stage_model)
            domain: list = []
            if team_id is not None:
                if "team_ids" not in metadata: raise ValueError(f"{stage_model} does not support team assignments")
                await api.read(team_model, _positive_id(team_id, "team_id"), ["id"])
                domain = [["team_ids", "in", [_positive_id(team_id, "team_id")]]]
            fields = [field for field in ["id", "name", "sequence", "fold", "closed", "team_ids",
                                          "mail_template_id", "template_id"] if field in metadata]
            _require_helpdesk_fields(stage_model, metadata, ["id", "name"])
            rows = await api.search_read(stage_model, domain, fields, _limit(limit), "sequence asc, id asc")
            for row in rows:
                if "mail_template_id" not in row:
                    row["mail_template_id"] = row.pop("template_id", False)
                if "closed" not in row:
                    row["closed"] = bool(row.get("fold", False))
            return rows
        finally:
            await api.close()

    @mcp.tool()
    async def create_helpdesk_team(instance: str, name: str, ctx: Context,
                                   description: str | None = None, company_id: int | None = None,
                                   company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, int]:
        """Create a Helpdesk team. Odoo may display its description on public ticket forms."""
        require_tool_access("create_helpdesk_team", instance)
        if not name.strip(): raise ValueError("name must not be empty")
        values: dict[str, Any] = {"name": name.strip()}
        if description is not None: values["description"] = description
        if company_id is not None: values["company_id"] = _positive_id(company_id, "company_id")
        api = target(instance, company)
        try:
            team_model, _ = await _helpdesk_model_names(api)
            metadata = await api.fields_get(team_model)
            _require_helpdesk_fields(team_model, metadata, ["name"] + list(values.keys() - {"name"}))
            if company_id is not None:
                record = await api.read("res.company", company_id, ["id", "name"])
                restricted = configured[instance].company
                if restricted and record.get("name") != restricted:
                    raise ValueError(
                        f"MCP_COMPANY_RESTRICTED: Connection {instance!r} is restricted to company "
                        f"{restricted!r}; company_id {company_id} is another company"
                    )
            return {"team_id": await api.create(team_model, values)}
        finally:
            await api.close()

    @mcp.tool()
    async def update_helpdesk_team(instance: str, team_id: int, ctx: Context,
                                   name: str | None = None, description: str | None = None,
                                   company_id: int | None = None,
                                   company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Update a Helpdesk team's name, public-form description, or company."""
        require_tool_access("update_helpdesk_team", instance)
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip(): raise ValueError("name must not be empty")
            values["name"] = name.strip()
        if description is not None: values["description"] = description
        if company_id is not None: values["company_id"] = _positive_id(company_id, "company_id")
        if not values: raise ValueError("Provide at least one Helpdesk team field to update")
        team_id = _positive_id(team_id, "team_id")
        api = target(instance, company)
        try:
            team_model, _ = await _helpdesk_model_names(api)
            _require_helpdesk_fields(team_model, await api.fields_get(team_model), list(values))
            await api.read(team_model, team_id, ["id"])
            if company_id is not None:
                record = await api.read("res.company", company_id, ["id", "name"])
                restricted = configured[instance].company
                if restricted and record.get("name") != restricted:
                    raise ValueError(
                        f"MCP_COMPANY_RESTRICTED: Connection {instance!r} is restricted to company "
                        f"{restricted!r}; company_id {company_id} is another company"
                    )
            return {"updated": await api.write(team_model, team_id, values)}
        finally:
            await api.close()

    @mcp.tool()
    async def create_helpdesk_stage(instance: str, name: str, ctx: Context,
                                    sequence: int = 10, fold: bool | None = None,
                                    team_ids: list[int] | None = None,
                                    closed: bool | None = None,
                                    mail_template_id: int | None = None,
                                    clear_mail_template: bool = False,
                                    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, int]:
        """Create a stage. mail_template_id sends that email when a ticket reaches the stage.

        On OCA, closed is a separate setting from fold. On Enterprise, closed maps to fold.
        """
        require_tool_access("create_helpdesk_stage", instance)
        if not name.strip(): raise ValueError("name must not be empty")
        if isinstance(sequence, bool) or sequence < 0: raise ValueError("sequence must be zero or a positive integer")
        values: dict[str, Any] = {"name": name.strip(), "sequence": sequence}
        if fold is not None: values["fold"] = fold
        if team_ids is not None:
            values["team_ids"] = [[6, 0, [_positive_id(item, "team_id") for item in team_ids]]]
        if closed is not None: values["closed"] = closed
        if mail_template_id is not None and clear_mail_template:
            raise ValueError("Use either mail_template_id or clear_mail_template, not both")
        if mail_template_id is not None: values["mail_template_id"] = _positive_id(mail_template_id, "mail_template_id")
        if clear_mail_template: values["mail_template_id"] = False
        api = target(instance, company)
        try:
            team_model, stage_model = await _helpdesk_model_names(api)
            metadata = await api.fields_get(stage_model)
            values = _helpdesk_stage_native_values(values, metadata)
            _require_helpdesk_fields(stage_model, metadata, list(values))
            for team_id in team_ids or []: await api.read(team_model, _positive_id(team_id, "team_id"), ["id"])
            if mail_template_id is not None:
                await _require_helpdesk_mail_template(api, mail_template_id)
            return {"stage_id": await api.create(stage_model, values)}
        finally:
            await api.close()

    @mcp.tool()
    async def update_helpdesk_stage(instance: str, stage_id: int, ctx: Context,
                                    name: str | None = None, sequence: int | None = None,
                                    fold: bool | None = None, team_ids: list[int] | None = None,
                                    closed: bool | None = None,
                                    mail_template_id: int | None = None,
                                    clear_mail_template: bool = False,
                                    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Edit a Helpdesk stage; assigning mail_template_id sends its email on stage entry.

        On OCA, closed is separate from fold. On Enterprise, closed maps to fold.
        """
        require_tool_access("update_helpdesk_stage", instance)
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip(): raise ValueError("name must not be empty")
            values["name"] = name.strip()
        if sequence is not None:
            if isinstance(sequence, bool) or sequence < 0: raise ValueError("sequence must be zero or a positive integer")
            values["sequence"] = sequence
        if fold is not None: values["fold"] = fold
        if team_ids is not None:
            values["team_ids"] = [[6, 0, [_positive_id(item, "team_id") for item in team_ids]]]
        if closed is not None: values["closed"] = closed
        if mail_template_id is not None and clear_mail_template:
            raise ValueError("Use either mail_template_id or clear_mail_template, not both")
        if mail_template_id is not None: values["mail_template_id"] = _positive_id(mail_template_id, "mail_template_id")
        if clear_mail_template: values["mail_template_id"] = False
        if not values: raise ValueError("Provide at least one Helpdesk stage field to update")
        stage_id = _positive_id(stage_id, "stage_id")
        api = target(instance, company)
        try:
            team_model, stage_model = await _helpdesk_model_names(api)
            metadata = await api.fields_get(stage_model)
            values = _helpdesk_stage_native_values(values, metadata)
            _require_helpdesk_fields(stage_model, metadata, list(values))
            await api.read(stage_model, stage_id, ["id"])
            for team_id in team_ids or []: await api.read(team_model, _positive_id(team_id, "team_id"), ["id"])
            if mail_template_id is not None:
                await _require_helpdesk_mail_template(api, mail_template_id)
            return {"updated": await api.write(stage_model, stage_id, values)}
        finally:
            await api.close()

    @mcp.tool()
    async def search_support_tickets(instance: str, ctx: Context, query: str = "",
                                     team_id: int | None = None, limit: int = 20, offset: int = 0,
                                     include_description: bool = True, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Search installed Odoo Helpdesk tickets by subject and optional team, newest first.

        Each ticket includes message_count: emails, posted messages and internal notes in its
        chatter (system notifications excluded). Use offset to page past the first results and
        include_description=false to omit the long HTML description.
        """
        require_tool_access("search_support_tickets", instance)
        domain: list = []
        if query:
            domain.append(["name", "ilike", query])
        if team_id is not None:
            domain.append(["team_id", "=", _positive_id(team_id, "team_id")])
        fields = [f for f in SUPPORT_TICKET_FIELDS if include_description or f != "description"]
        api = target(instance, company)
        try:
            tickets = await api.search_read(
                "helpdesk.ticket", domain, fields, _limit(limit), offset=_offset(offset)
            )
            counts = await _support_ticket_message_counts(api, [t["id"] for t in tickets])
            for ticket in tickets:
                ticket["message_count"] = counts.get(ticket["id"], 0)
            return tickets
        finally:
            await api.close()

    @mcp.tool()
    async def get_support_ticket(instance: str, ticket_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Read one installed Odoo Helpdesk ticket by ID, including its message_count."""
        require_tool_access("get_support_ticket", instance)
        ticket_id = _positive_id(ticket_id, "ticket_id")
        api = target(instance, company)
        try:
            ticket = await api.read("helpdesk.ticket", ticket_id, SUPPORT_TICKET_FIELDS)
            counts = await _support_ticket_message_counts(api, [ticket_id])
            ticket["message_count"] = counts.get(ticket_id, 0)
            return ticket
        finally:
            await api.close()

    @mcp.tool()
    async def get_support_ticket_messages(instance: str, ticket_id: int, ctx: Context,
                                          limit: int = 50, offset: int = 0, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Read a Helpdesk ticket's conversation, oldest first.

        Returns emails, posted messages and internal notes (is_internal=true); system
        notifications such as stage changes are excluded. Bodies are Odoo HTML.
        """
        require_tool_access("get_support_ticket_messages", instance)
        ticket_id = _positive_id(ticket_id, "ticket_id")
        api = target(instance, company)
        try:
            await api.read("helpdesk.ticket", ticket_id, ["id"])
            return await api.search_read(
                "mail.message",
                [["model", "=", "helpdesk.ticket"], ["res_id", "=", ticket_id],
                 ["message_type", "in", SUPPORT_TICKET_MESSAGE_TYPES]],
                SUPPORT_TICKET_MESSAGE_FIELDS, _limit(limit), order="date asc, id asc",
                offset=_offset(offset),
            )
        finally:
            await api.close()

    @mcp.tool()
    async def update_support_ticket(instance: str, ticket_id: int, ctx: Context,
                                    name: str | None = None, description: str | None = None,
                                    priority: str | None = None, team_id: int | None = None,
                                    user_id: int | None = None,
                                    stage_id: int | None = None,
                                    clear_assignee: bool = False, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Update supplied ticket fields. Set clear_assignee to true to remove the current assignee."""
        require_tool_access("update_support_ticket", instance)
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip():
                raise ValueError("name must not be empty")
            values["name"] = name.strip()
        if description is not None:
            values["description"] = description
        if priority is not None:
            if priority not in SUPPORT_TICKET_PRIORITIES:
                raise ValueError("priority must be one of: 0, 1, 2, 3")
            values["priority"] = priority
        if team_id is not None:
            values["team_id"] = _positive_id(team_id, "team_id")
        if user_id is not None:
            if clear_assignee:
                raise ValueError("Use either user_id or clear_assignee, not both")
            values["user_id"] = _positive_id(user_id, "user_id")
        if stage_id is not None:
            values["stage_id"] = _positive_id(stage_id, "stage_id")
        if clear_assignee:
            values["user_id"] = False
        if not values:
            raise ValueError("Provide at least one ticket field to update")
        api = target(instance, company)
        try:
            return {"updated": await api.write(
                "helpdesk.ticket", _positive_id(ticket_id, "ticket_id"), values
            )}
        finally:
            await api.close()

    @mcp.tool()
    async def create_task(instance: str, name: str, project_id: int, ctx: Context, description: str = "",
                          date_deadline: str | None = None,
                          user_ids: list[int] | None = None, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None,
                          allocated_hours: float | None = None,
                          priority: Annotated[str | int | None, Field(description=TASK_PRIORITY_DESCRIPTION)] = None,
                          parent_id: int | None = None,
                          depend_on_ids: list[int] | None = None,
                          recurring_task: Annotated[bool | None, Field(description=RECURRENCE_DESCRIPTION)] = None,
                          repeat_interval: Annotated[int | None, Field(description=RECURRENCE_DESCRIPTION)] = None,
                          repeat_unit: Annotated[str | None, Field(description=RECURRENCE_DESCRIPTION)] = None,
                          repeat_type: Annotated[str | None, Field(description=RECURRENCE_DESCRIPTION)] = None,
                          repeat_until: Annotated[str | None, Field(description=RECURRENCE_DESCRIPTION)] = None) -> dict[str, int]:
        """Create a task with optional assignees, description, deadline, hours, priority, parent, dependencies and recurrence.

        parent_id is the ID of an existing task; the new task is created as its subtask.
        depend_on_ids is a list of task IDs that must be completed first; dependencies are
        set with Odoo's many2many command protocol [[6, 0, ids]] (the complete dependency
        list). The recurrence fields (recurring_task, repeat_interval, repeat_unit,
        repeat_type, repeat_until) make the task repeat on a schedule.

        allocated_hours is a non-negative number of hours (decimals allowed) written to
        project.task.allocated_hours. priority is a selection key checked against the
        instance (Odoo 19: "0" Low priority, "1" Medium priority, "2" High priority,
        "3" Urgent); an invalid value is rejected without creating anything.
        """
        require_tool_access("create_task", instance)
        if not name.strip():
            raise ValueError("name must not be empty")
        if priority is not None:
            priority = _task_priority(priority)
        if allocated_hours is not None:
            allocated_hours = _positive_number(allocated_hours, "allocated_hours", allow_zero=True)
        if repeat_interval is not None:
            repeat_interval = _task_recurrence_interval(repeat_interval)
        if repeat_until is not None:
            repeat_until = _validate_date(repeat_until, "repeat_until")
        depend_on_ids = [_positive_id(dep_id, "depend_on_ids") for dep_id in (depend_on_ids or [])]
        values: dict[str, Any] = {"name": name.strip(), "project_id": _positive_id(project_id, "project_id")}
        if parent_id is not None:
            values["parent_id"] = _positive_id(parent_id, "parent_id")
        if description:
            values["description"] = description
        if date_deadline:
            values["date_deadline"] = date_deadline
        if user_ids is not None:
            values["user_ids"] = [[6, 0, [_positive_id(user_id, "user_id") for user_id in user_ids]]]
        if depend_on_ids:
            values["depend_on_ids"] = [[6, 0, depend_on_ids]]
        if allocated_hours is not None:
            values["allocated_hours"] = allocated_hours
        if priority is not None:
            values["priority"] = priority
        if recurring_task is not None:
            values["recurring_task"] = recurring_task
        if repeat_interval is not None:
            values["repeat_interval"] = repeat_interval
        if repeat_unit is not None:
            values["repeat_unit"] = repeat_unit
        if repeat_type is not None:
            values["repeat_type"] = repeat_type
        if repeat_until is not None:
            values["repeat_until"] = repeat_until
        api = target(instance, company)
        try:
            await _check_task_write_fields(api, values)
            return {"task_id": await api.create("project.task", values)}
        finally:
            await api.close()

    @mcp.tool()
    async def update_task(instance: str, task_id: int, ctx: Context, name: str | None = None,
                          description: str | None = None, date_deadline: str | None = None,
                          project_id: int | None = None,
                          user_ids: list[int] | None = None, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None,
                          allocated_hours: float | None = None,
                          priority: Annotated[str | int | None, Field(description=TASK_PRIORITY_DESCRIPTION)] = None,
                          parent_id: int | None = None, clear_parent: bool = False,
                          depend_on_ids: list[int] | None = None,
                          recurring_task: Annotated[bool | None, Field(description=RECURRENCE_DESCRIPTION)] = None,
                          repeat_interval: Annotated[int | None, Field(description=RECURRENCE_DESCRIPTION)] = None,
                          repeat_unit: Annotated[str | None, Field(description=RECURRENCE_DESCRIPTION)] = None,
                          repeat_type: Annotated[str | None, Field(description=RECURRENCE_DESCRIPTION)] = None,
                          repeat_until: Annotated[str | None, Field(description=RECURRENCE_DESCRIPTION)] = None) -> dict[str, bool]:
        """Update only the supplied task fields.

        parent_id makes the task a subtask of that task (it cannot be the task itself);
        clear_parent=True removes the parent so it becomes a top-level task. Use one or
        the other, not both. depend_on_ids sets the complete dependency list with Odoo's
        many2many command protocol [[6, 0, ids]] (supplying the list adds or removes
        dependencies to match it). The recurrence fields (recurring_task, repeat_interval,
        repeat_unit, repeat_type, repeat_until) schedule task repetition.

        allocated_hours is a non-negative number of hours (decimals allowed) written to
        project.task.allocated_hours. priority is a selection key checked against the
        instance (Odoo 19: "0" Low priority, "1" Medium priority, "2" High priority,
        "3" Urgent); an invalid value is rejected before anything is written.
        """
        require_tool_access("update_task", instance)
        task_id = _positive_id(task_id, "task_id")
        if parent_id is not None and clear_parent:
            raise ValueError("Use either parent_id or clear_parent, not both")
        if parent_id is not None:
            parent_id = _positive_id(parent_id, "parent_id")
            if parent_id == task_id:
                raise ValueError("parent_id must not be the task itself")
        if priority is not None:
            priority = _task_priority(priority)
        if allocated_hours is not None:
            allocated_hours = _positive_number(allocated_hours, "allocated_hours", allow_zero=True)
        if repeat_interval is not None:
            repeat_interval = _task_recurrence_interval(repeat_interval)
        if repeat_until is not None:
            repeat_until = _validate_date(repeat_until, "repeat_until")
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip():
                raise ValueError("name must not be empty")
            values["name"] = name.strip()
        if description is not None:
            values["description"] = description
        if date_deadline is not None:
            values["date_deadline"] = date_deadline
        if project_id is not None:
            values["project_id"] = _positive_id(project_id, "project_id")
        if user_ids is not None:
            values["user_ids"] = [[6, 0, [_positive_id(user_id, "user_id") for user_id in user_ids]]]
        if depend_on_ids is not None:
            depend_on_ids = [_positive_id(dep_id, "depend_on_ids") for dep_id in depend_on_ids]
            values["depend_on_ids"] = [[6, 0, depend_on_ids]]
        if allocated_hours is not None:
            values["allocated_hours"] = allocated_hours
        if priority is not None:
            values["priority"] = priority
        if parent_id is not None:
            values["parent_id"] = parent_id
        if clear_parent:
            values["parent_id"] = False
        if recurring_task is not None:
            values["recurring_task"] = recurring_task
        if repeat_interval is not None:
            values["repeat_interval"] = repeat_interval
        if repeat_unit is not None:
            values["repeat_unit"] = repeat_unit
        if repeat_type is not None:
            values["repeat_type"] = repeat_type
        if repeat_until is not None:
            values["repeat_until"] = repeat_until
        if not values:
            raise ValueError("Provide at least one field to update")
        api = target(instance, company)
        try:
            await _check_task_write_fields(api, values)
            return {"updated": await api.write("project.task", task_id, values)}
        finally:
            await api.close()

    @mcp.tool()
    async def list_task_stages(instance: str, project_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """List active workflow stages assigned to a project."""
        require_tool_access("list_task_stages", instance)
        project_id = _positive_id(project_id, "project_id")
        api = target(instance, company)
        try:
            return await api.search_read(
                "project.task.type",
                [["project_ids", "=", project_id]],
                ["id", "name", "sequence", "fold"], 100, "sequence asc, id asc",
            )
        finally:
            await api.close()

    @mcp.tool()
    async def set_task_stage(instance: str, task_id: int, stage_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Move a task to a stage assigned to the same project."""
        require_tool_access("set_task_stage", instance)
        task_id = _positive_id(task_id, "task_id")
        stage_id = _positive_id(stage_id, "stage_id")
        api = target(instance, company)
        try:
            task = await api.read("project.task", task_id, ["id", "project_id"],
                                  context={"active_test": False})
            project_id = _relation_id(task.get("project_id"))
            if project_id is None:
                raise ValueError(f"Task {task_id} has no project, so a project stage cannot be selected")
            stage = await api.read("project.task.type", stage_id, ["id", "project_ids"])
            project_ids = stage.get("project_ids") or []
            if project_id not in project_ids:
                raise ValueError(f"Stage {stage_id} does not belong to project {project_id}")
            return {"updated": await api.write("project.task", task_id, {"stage_id": stage_id})}
        finally:
            await api.close()

    @mcp.tool()
    async def set_task_state(instance: str, task_id: int, state: str, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Set a task to one of Odoo 18/19's supported workflow states."""
        require_tool_access("set_task_state", instance)
        task_id = _positive_id(task_id, "task_id")
        if not isinstance(state, str) or state not in TASK_STATES:
            raise ValueError(f"state must be one of: {', '.join(sorted(TASK_STATES))}")
        api = target(instance, company)
        try:
            return {"updated": await api.write("project.task", task_id, {"state": state})}
        finally:
            await api.close()

    @mcp.tool()
    async def archive_task(instance: str, task_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Archive a task by changing only its active flag."""
        require_tool_access("archive_task", instance)
        api = target(instance, company)
        try:
            return {"archived": await api.write(
                "project.task", _positive_id(task_id, "task_id"), {"active": False}
            )}
        finally:
            await api.close()

    @mcp.tool()
    async def unarchive_task(instance: str, task_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Restore an archived task by changing only its active flag."""
        require_tool_access("unarchive_task", instance)
        api = target(instance, company)
        try:
            return {"unarchived": await api.write(
                "project.task", _positive_id(task_id, "task_id"), {"active": True}
            )}
        finally:
            await api.close()

    @mcp.tool()
    async def search_purchase_orders(instance: str, ctx: Context, query: str = "",
                                    vendor_id: int | None = None, limit: int = 20, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Search RFQs and purchase orders by reference/vendor and optional vendor ID."""
        require_tool_access("search_purchase_orders", instance)
        domain: list = []
        if query:
            domain = ["|", ["name", "ilike", query], ["partner_ref", "ilike", query]]
        if vendor_id is not None:
            domain.append(["partner_id", "=", _positive_id(vendor_id, "vendor_id")])
        api = target(instance, company)
        try:
            return await api.search_read(
                "purchase.order", domain, PURCHASE_ORDER_FIELDS, _limit(limit), "date_order desc, id desc"
            )
        finally:
            await api.close()

    @mcp.tool()
    async def search_purchase_representatives(instance: str, query: str, ctx: Context,
                                              limit: int = 20,
                                              company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Find active internal users by display name for assignment as purchase representatives."""
        require_tool_access("search_purchase_representatives", instance)
        if not query.strip():
            raise ValueError("query must not be empty")
        api = target(instance, company)
        try:
            return await api.search_read(
                "res.users", [["active", "=", True], ["share", "=", False],
                              ["name", "ilike", query.strip()]],
                ["id", "name"], _limit(limit), "name asc, id asc",
            )
        finally:
            await api.close()

    @mcp.tool()
    async def get_purchase_order(instance: str, purchase_order_id: int,
                                 ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Read one RFQ/purchase order and its item lines."""
        require_tool_access("get_purchase_order", instance)
        purchase_order_id = _positive_id(purchase_order_id, "purchase_order_id")
        api = target(instance, company)
        try:
            order = await _purchase_order(api, purchase_order_id)
            note_field = "note" if api.instance.api_type == "json2" else "notes"
            order[note_field] = (await api.read("purchase.order", purchase_order_id, [note_field])).get(note_field)
            lines: list[dict[str, Any]] = []
            line_fields = PURCHASE_LINE_FIELDS_JSON2 if api.instance.api_type == "json2" else PURCHASE_LINE_FIELDS_XMLRPC
            offset = 0
            while True:
                batch = await api.search_read(
                    "purchase.order.line", [["order_id", "=", purchase_order_id]],
                    line_fields, MAX_LIMIT, "sequence asc, id asc", offset=offset,
                )
                lines.extend(batch)
                if len(batch) < MAX_LIMIT:
                    break
                offset += MAX_LIMIT
                if offset >= 1000:
                    raise ValueError("This order has more than 1,000 lines; request a smaller scope in Odoo")
            return {"purchase_order": order, "lines": lines}
        finally:
            await api.close()

    @mcp.tool()
    async def create_purchase_order(instance: str, vendor_id: int,
                                    lines: list[dict[str, Any]], ctx: Context,
                                    vendor_reference: str = "", notes: str = "",
                                    order_date: str | None = None,
                                    currency_id: int | None = None, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Create a draft RFQ with product lines; every line needs product_id, quantity, unit_price, expected_date."""
        require_tool_access("create_purchase_order", instance)
        vendor_id = _positive_id(vendor_id, "vendor_id")
        if not isinstance(lines, list) or not 1 <= len(lines) <= MAX_LIMIT:
            raise ValueError(f"lines must contain between 1 and {MAX_LIMIT} purchase lines")
        api = target(instance, company)
        try:
            vendor = await api.read("res.partner", vendor_id, ["id", "property_account_position_id"])
            fiscal_position_id = _relation_id(vendor.get("property_account_position_id"))
            order_values: dict[str, Any] = {"partner_id": vendor_id}
            if vendor_reference:
                order_values["partner_ref"] = vendor_reference.strip()
            if notes:
                order_values["note" if api.instance.api_type == "json2" else "notes"] = notes
            if order_date is not None:
                order_values["date_order"] = _purchase_datetime(order_date, "order_date")
            if currency_id is not None:
                order_values["currency_id"] = _positive_id(currency_id, "currency_id")

            commands = []
            allowed_keys = {"product_id", "quantity", "unit_price", "expected_date", "description"}
            for index, line in enumerate(lines, start=1):
                if not isinstance(line, dict) or set(line) - allowed_keys:
                    raise ValueError(f"line {index} must be an object with only supported purchase-line fields")
                missing = {"product_id", "quantity", "unit_price", "expected_date"} - set(line)
                if missing:
                    raise ValueError(f"line {index} is missing required fields: {', '.join(sorted(missing))}")
                commands.append([0, 0, await _purchase_line_values(
                    api, line["product_id"], line["quantity"], line["unit_price"],
                    line["expected_date"], line.get("description"), fiscal_position_id,
                )])
            order_values["order_line"] = commands
            purchase_order_id = await api.create("purchase.order", order_values)
            order = await _purchase_order(api, purchase_order_id)
            return {"purchase_order_id": purchase_order_id, "name": order.get("name"),
                    "state": order.get("state"), "amount_total": order.get("amount_total"),
                    "currency_id": order.get("currency_id")}
        finally:
            await api.close()

    @mcp.tool()
    async def update_purchase_order(instance: str, purchase_order_id: int, ctx: Context,
                                    vendor_reference: str | None = None, notes: str | None = None,
                                    order_date: str | None = None, currency_id: int | None = None,
                                    user_id: int | None = None,
                                    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Update vendor reference, notes, date, currency, or purchase representative on a draft/sent RFQ."""
        require_tool_access("update_purchase_order", instance)
        purchase_order_id = _positive_id(purchase_order_id, "purchase_order_id")
        if instance not in configured:
            raise ValueError(f"Unknown Odoo instance {instance!r}; choose a configured instance explicitly")
        values: dict[str, Any] = {}
        if vendor_reference is not None:
            values["partner_ref"] = vendor_reference.strip()
        if notes is not None:
            values["note" if configured[instance].api_type == "json2" else "notes"] = notes
        if order_date is not None:
            values["date_order"] = _purchase_datetime(order_date, "order_date")
        if currency_id is not None:
            values["currency_id"] = _positive_id(currency_id, "currency_id")
        if user_id is not None:
            values["user_id"] = _positive_id(user_id, "user_id")
        if not values:
            raise ValueError("Provide at least one RFQ field to update")
        api = target(instance, company)
        try:
            await _require_editable_purchase_order(api, purchase_order_id)
            return {"updated": await api.write("purchase.order", purchase_order_id, values)}
        finally:
            await api.close()

    @mcp.tool()
    async def add_purchase_order_line(instance: str, purchase_order_id: int,
                                      product_id: int, quantity: float, unit_price: float,
                                      expected_date: str, ctx: Context,
                                      description: str | None = None, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, int]:
        """Add a purchasable product line to a draft/sent RFQ."""
        require_tool_access("add_purchase_order_line", instance)
        purchase_order_id = _positive_id(purchase_order_id, "purchase_order_id")
        api = target(instance, company)
        try:
            await _require_editable_purchase_order(api, purchase_order_id)
            order_context = await api.read("purchase.order", purchase_order_id, ["partner_id", "fiscal_position_id"])
            line_values = await _purchase_line_values(
                api, product_id, quantity, unit_price, expected_date, description,
                _relation_id(order_context.get("fiscal_position_id")),
            )
            line_values["order_id"] = purchase_order_id
            return {"purchase_order_line_id": await api.create("purchase.order.line", line_values)}
        finally:
            await api.close()

    @mcp.tool()
    async def update_purchase_order_line(instance: str, purchase_order_id: int,
                                         line_id: int, ctx: Context,
                                         quantity: float | None = None,
                                         unit_price: float | None = None,
                                         expected_date: str | None = None,
                                         description: str | None = None, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Update quantity, unit price, expected date, or description on an RFQ line."""
        require_tool_access("update_purchase_order_line", instance)
        purchase_order_id = _positive_id(purchase_order_id, "purchase_order_id")
        line_id = _positive_id(line_id, "line_id")
        values: dict[str, Any] = {}
        if quantity is not None:
            values["product_qty"] = _positive_number(quantity, "quantity")
        if unit_price is not None:
            values["price_unit"] = _positive_number(unit_price, "unit_price", allow_zero=True)
        if expected_date is not None:
            values["date_planned"] = _purchase_datetime(expected_date, "expected_date")
        if description is not None:
            if not description.strip():
                raise ValueError("description must not be empty")
            values["name"] = description.strip()
        if not values:
            raise ValueError("Provide at least one purchase-line field to update")
        api = target(instance, company)
        try:
            await _require_editable_purchase_order(api, purchase_order_id)
            line = await api.read("purchase.order.line", line_id, ["id", "order_id"])
            if _relation_id(line.get("order_id")) != purchase_order_id:
                raise ValueError(f"Line {line_id} does not belong to purchase order {purchase_order_id}")
            return {"updated": await api.write("purchase.order.line", line_id, values)}
        finally:
            await api.close()

    @mcp.tool()
    async def remove_purchase_order_line(instance: str, purchase_order_id: int,
                                         line_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Remove an item line from a draft/sent RFQ."""
        require_tool_access("remove_purchase_order_line", instance)
        purchase_order_id = _positive_id(purchase_order_id, "purchase_order_id")
        line_id = _positive_id(line_id, "line_id")
        api = target(instance, company)
        try:
            await _require_editable_purchase_order(api, purchase_order_id)
            line = await api.read("purchase.order.line", line_id, ["id", "order_id"])
            if _relation_id(line.get("order_id")) != purchase_order_id:
                raise ValueError(f"Line {line_id} does not belong to purchase order {purchase_order_id}")
            return {"removed": await api.unlink("purchase.order.line", line_id)}
        finally:
            await api.close()

    @mcp.tool()
    async def confirm_purchase_order(instance: str, purchase_order_id: int,
                                     ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Confirm a draft/sent RFQ into a purchase order; Odoo may route it for approval."""
        require_tool_access("confirm_purchase_order", instance)
        purchase_order_id = _positive_id(purchase_order_id, "purchase_order_id")
        api = target(instance, company)
        try:
            order = await _purchase_order(api, purchase_order_id, ["id", "name", "state"])
            if order.get("state") not in {"draft", "sent"}:
                raise ValueError("Only a draft or sent RFQ can be confirmed")
            await api.call("purchase.order", "button_confirm", {"ids": [purchase_order_id]})
            updated = await _purchase_order(api, purchase_order_id, ["id", "name", "state"])
            return {"purchase_order_id": purchase_order_id, "name": updated.get("name"),
                    "state": updated.get("state")}
        finally:
            await api.close()

    @mcp.tool()
    async def create_vendor_bill_from_purchase_order(instance: str, purchase_order_id: int,
                                                     ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Create the draft vendor bill from invoiceable lines on a confirmed purchase order."""
        require_tool_access("create_vendor_bill_from_purchase_order", instance)
        purchase_order_id = _positive_id(purchase_order_id, "purchase_order_id")
        api = target(instance, company)
        try:
            order = await _purchase_order(
                api, purchase_order_id, ["id", "name", "state", "invoice_status", "invoice_ids"]
            )
            if order.get("state") not in {"purchase", "done"}:
                raise ValueError("A vendor bill can only be created from a confirmed purchase order")
            if order.get("invoice_status") != "to invoice":
                raise ValueError("This purchase order has no invoiceable quantity; check receipts and existing bills")
            existing_bill_ids = set(_relation_ids(order.get("invoice_ids")))
            action = await api.call("purchase.order", "action_create_invoice", {"ids": [purchase_order_id]})
            updated = await _purchase_order(api, purchase_order_id, ["id", "invoice_ids"])
            bill_ids = sorted(set(_relation_ids(updated.get("invoice_ids"))) - existing_bill_ids)
            if not bill_ids and isinstance(action, dict):
                action_id = action.get("res_id")
                if isinstance(action_id, int) and not isinstance(action_id, bool) and action_id > 0:
                    bill_ids = [action_id]
            if not bill_ids:
                raise OdooApiError("Odoo completed the invoice action but returned no new vendor bill")
            bills = [await api.read("account.move", bill_id, VENDOR_BILL_FIELDS) for bill_id in bill_ids]
            return {"purchase_order_id": purchase_order_id, "vendor_bills": bills,
                    "created_as_draft": all(bill.get("state") == "draft" for bill in bills)}
        finally:
            await api.close()

    @mcp.tool()
    async def list_websites(instance: str, ctx: Context, limit: int = 100, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """List Odoo websites so blog tools can target the correct site by ID."""
        require_tool_access("list_websites", instance)
        api = target(instance, company)
        try:
            return await api.search_read("website", [], ["id", "name", "domain"], _limit(limit), "id asc")
        finally:
            await api.close()

    @mcp.tool()
    async def search_blogs(instance: str, website_id: int, ctx: Context, query: str = "",
                           limit: int = 50, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """List blogs on one website, optionally matching a name."""
        require_tool_access("search_blogs", instance)
        website_id = _positive_id(website_id, "website_id")
        domain: list = _website_domain(website_id)
        if query:
            domain.append(["name", "ilike", query])
        api = target(instance, company)
        try:
            return await api.search_read("blog.blog", domain, ["id", "name", "subtitle", "website_id"],
                                         _limit(limit), "name asc")
        finally:
            await api.close()

    @mcp.tool()
    async def update_blog(instance: str, website_id: int, blog_id: int, lang: str, ctx: Context,
                          name: str | None = None, subtitle: str | None = None, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Rename a blog or change its subtitle in one active website language.

        The blog must belong to the selected website or have no website assigned. Renaming
        changes the blog's URL slug; Odoo redirects old post URLs that keep the same IDs.
        """
        require_tool_access("update_blog", instance)
        website_id = _positive_id(website_id, "website_id")
        blog_id = _positive_id(blog_id, "blog_id")
        _validate_lang_code(lang)
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip():
                raise ValueError("name must not be empty")
            values["name"] = name.strip()
        if subtitle is not None:
            values["subtitle"] = subtitle
        if not values:
            raise ValueError("Provide name or subtitle to update")
        api = target(instance, company)
        try:
            await _blog_for_website(api, blog_id, website_id)
            _, active_codes = await _blog_website_languages(api, website_id)
            if lang not in active_codes:
                raise ValueError(f"Language {lang} is not active on website {website_id}")
            return {"updated": await api.write("blog.blog", blog_id, values, context={"lang": lang})}
        finally:
            await api.close()

    @mcp.tool()
    async def search_blog_posts(instance: str, website_id: int, ctx: Context, query: str = "",
                                blog_id: int | None = None, limit: int = 20, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Search blog posts on the selected website; results include publish date and URL."""
        require_tool_access("search_blog_posts", instance)
        website_id = _positive_id(website_id, "website_id")
        domain: list = _website_domain(website_id)
        if blog_id is not None:
            domain.append(["blog_id", "=", _positive_id(blog_id, "blog_id")])
        if query:
            domain.extend(["|", ["name", "ilike", query], ["subtitle", "ilike", query]])
        api = target(instance, company)
        try:
            posts = await api.search_read("blog.post", domain, BLOG_POST_SEARCH_FIELDS, _limit(limit))
            base_url = await _website_url_base(api, website_id)
            return [_absolute_blog_post_url(post, base_url) for post in posts]
        finally:
            await api.close()

    @mcp.tool()
    async def get_blog_post(instance: str, website_id: int, post_id: int,
                            ctx: Context, lang: str | None = None, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Read an allowlisted set of fields from one post on the selected website.

        cover_image_url is the absolute URL of the cover image, or null without one;
        it can be used as website_meta_og_img.
        """
        require_tool_access("get_blog_post", instance)
        website_id = _positive_id(website_id, "website_id")
        post_id = _positive_id(post_id, "post_id")
        if lang is not None:
            _validate_lang_code(lang)
        api = target(instance, company)
        try:
            post = await _blog_post_on_website(api, post_id, website_id,
                                               BLOG_POST_FIELDS + ["cover_properties"])
            cover_properties = post.pop("cover_properties", None)
            if lang is not None:
                languages = await api.search_read(
                    "res.lang", [["code", "=", lang], ["active", "=", True]], ["id", "code"], 1
                )
                if not languages:
                    raise ValueError(f"Language {lang} is not installed or active in Odoo")
                post = await api.read("blog.post", post_id, BLOG_POST_FIELDS, context={"lang": lang})
            base_url = await _website_url_base(api, website_id)
            post["cover_image_url"] = _cover_image_url(cover_properties, base_url)
            return _absolute_blog_post_url(post, base_url)
        finally:
            await api.close()

    @mcp.tool()
    async def get_blog_post_translation_terms(
        instance: str, website_id: int, post_id: int, lang: str, ctx: Context,
    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Get HTML content terms in the website's primary language and their translation."""
        require_tool_access("get_blog_post_translation_terms", instance)
        website_id = _positive_id(website_id, "website_id")
        post_id = _positive_id(post_id, "post_id")
        _validate_lang_code(lang)
        api = target(instance, company)
        try:
            await _blog_post_on_website(api, post_id, website_id, ["id"])
            source_lang, active_codes = await _blog_website_languages(api, website_id)
            if lang not in active_codes:
                raise ValueError(f"Language {lang} is not active on website {website_id}")
            result = await api.get_field_translations(
                "blog.post", post_id, "content", [source_lang, lang],
            )
            return {
                "source_lang": source_lang,
                "lang": lang,
                "content_terms": _translation_terms_by_source(result, source_lang, lang),
            }
        finally:
            await api.close()

    @mcp.tool()
    async def set_blog_post_translation(
        instance: str, website_id: int, post_id: int, lang: str, subtitle: str,
        website_meta_title: str, website_meta_description: str, website_meta_keywords: str,
        ctx: Context, name: str | None = None, content_terms: dict[str, str] | None = None,
        content_marked_text: str | None = None, seo_name: str | None = None,
    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Write translatable fields and HTML content terms in one active website language.

        Pass either content_terms (source term -> translation) or content_marked_text:
        the translated marked text with the same blocks as the primary-language content,
        paired with its terms by position. An H1 line in it is the translated name unless
        name is given.
        """
        require_tool_access("set_blog_post_translation", instance)
        website_id = _positive_id(website_id, "website_id")
        post_id = _positive_id(post_id, "post_id")
        _validate_lang_code(lang)
        if (content_terms is None) == (content_marked_text is None):
            raise ValueError("Provide exactly one of content_terms or content_marked_text")
        translated_document = None
        if content_marked_text is not None:
            try:
                translated_document = convert_marked_text(content_marked_text)
            except MarkedTextError as exc:
                raise ValueError(str(exc)) from exc
            if name is None:
                name = translated_document.title
        elif not isinstance(content_terms, dict) or any(
            not isinstance(term, str) or not isinstance(translation, str)
            for term, translation in content_terms.items()
        ):
            raise ValueError("content_terms must be an object mapping source terms to translations")
        if name is None:
            raise ValueError("name is required unless content_marked_text has an H1 line")
        api = target(instance, company)
        try:
            post = await _blog_post_on_website(api, post_id, website_id, ["id"])
            source_lang, active_codes = await _blog_website_languages(api, website_id)
            if lang not in active_codes:
                raise ValueError(f"Language {lang} is not active on website {website_id}")
            current_terms_result = await api.get_field_translations(
                "blog.post", post["id"], "content", [source_lang, lang],
            )
            current_terms = _translation_terms_by_source(current_terms_result, source_lang, lang)
            if translated_document is not None:
                source_post = await api.read("blog.post", post["id"], ["content"],
                                             context={"lang": source_lang})
                try:
                    content_terms = pair_translation_terms(
                        source_post.get("content") or "", list(current_terms), translated_document,
                    )
                except MarkedTextError as exc:
                    raise ValueError(str(exc)) from exc
            unknown_terms = set(content_terms) - set(current_terms)
            if unknown_terms:
                raise ValueError("content_terms contains source terms not present in this blog post")
            if content_terms:
                await api.update_field_translations(
                    "blog.post", post["id"], "content", {lang: content_terms}, source_lang,
                )
            values: dict[str, Any] = {
                "name": name, "subtitle": subtitle,
                "website_meta_title": website_meta_title,
                "website_meta_description": website_meta_description,
                "website_meta_keywords": website_meta_keywords,
            }
            if seo_name is not None:
                values["seo_name"] = seo_name
            return {"updated": await api.write("blog.post", post["id"], values, context={"lang": lang})}
        finally:
            await api.close()

    @mcp.tool()
    async def set_blog_post_cover(
        instance: str, website_id: int, post_id: int, image_base64: str, filename: str,
        ctx: Context, set_og_image: bool = True,
    company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, str]:
        """Attach a public PNG, JPEG, or WebP image as a blog post cover."""
        require_tool_access("set_blog_post_cover", instance)
        website_id = _positive_id(website_id, "website_id")
        post_id = _positive_id(post_id, "post_id")
        content, mime = _image_info(image_base64, filename)
        api = target(instance, company)
        try:
            post = await _blog_post_on_website(api, post_id, website_id,
                                               ["id", "cover_properties"])
            cover = post.get("cover_properties") or "{}"
            if isinstance(cover, str):
                try:
                    cover = json.loads(cover)
                except json.JSONDecodeError as exc:
                    raise OdooApiError("Blog post cover properties are not valid JSON") from exc
            if not isinstance(cover, dict):
                raise OdooApiError("Blog post cover properties have an unexpected format")
            attachment_id = await api.create("ir.attachment", {
                "name": filename.strip(), "type": "binary", "datas": base64.b64encode(content).decode("ascii"),
                "mimetype": mime, "public": True, "res_model": "blog.post", "res_id": post_id,
            })
            image_url = f"/web/image/ir.attachment/{attachment_id}/datas"
            cover["background-image"] = f"url({image_url})"
            values: dict[str, Any] = {"cover_properties": json.dumps(cover, ensure_ascii=False)}
            if set_og_image:
                values["website_meta_og_img"] = image_url
            try:
                await api.write("blog.post", post_id, values)
            except Exception as write_error:
                try:
                    await api.unlink("ir.attachment", attachment_id)
                except Exception as cleanup_error:
                    raise OdooApiError(
                        "Blog cover update failed and the newly created attachment could not be removed"
                    ) from cleanup_error
                raise write_error
            return {"url": urljoin(await _website_url_base(api, website_id), image_url.lstrip("/"))}
        finally:
            await api.close()

    @mcp.tool()
    async def create_blog_post(instance: str, website_id: int, blog_id: int,
                               ctx: Context, name: str | None = None,
                               subtitle: str | None = None, content: str | None = None,
                               content_format: str = "html",
                               tag_ids: list[int] | None = None, author_id: int | None = None,
                               website_meta_title: str | None = None,
                               website_meta_description: str | None = None,
                               website_meta_keywords: str | None = None,
                               website_meta_og_img: str | None = None,
                               seo_name: str | None = None, lang: str | None = None, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, int]:
        """Create an unpublished blog post using only the documented content and SEO fields.

        content_format "html" (default) stores content as given; "marked_text" converts
        the generator's marked text to HTML, and its H1 line is the name unless name is given.
        lang, when given, must be the website's primary language; the post is then written
        in that language regardless of the Odoo user's language.
        """
        require_tool_access("create_blog_post", instance)
        website_id = _positive_id(website_id, "website_id")
        blog_id = _positive_id(blog_id, "blog_id")
        content, name = _blog_content(content, content_format, name)
        if name is None or not name.strip():
            raise ValueError("name must not be empty")
        values: dict[str, Any] = {"name": name.strip(), "blog_id": blog_id, "is_published": False}
        for field, value in {
            "subtitle": subtitle, "content": content, "website_meta_title": website_meta_title,
            "website_meta_description": website_meta_description,
            "website_meta_keywords": website_meta_keywords, "website_meta_og_img": website_meta_og_img,
            "seo_name": seo_name,
        }.items():
            if value is not None:
                values[field] = value
        if tag_ids is not None:
            values["tag_ids"] = [[6, 0, [_positive_id(tag_id, "tag_id") for tag_id in tag_ids]]]
        if author_id is not None:
            values["author_id"] = _positive_id(author_id, "author_id")
        if lang is not None:
            _validate_lang_code(lang)
        api = target(instance, company)
        try:
            await _blog_for_website(api, blog_id, website_id)
            context = await _primary_lang_context(api, website_id, lang)
            if context is None:
                return {"post_id": await api.create("blog.post", values)}
            return {"post_id": await api.create("blog.post", values, context=context)}
        finally:
            await api.close()

    @mcp.tool()
    async def update_blog_post(instance: str, website_id: int, post_id: int, ctx: Context,
                               name: str | None = None, subtitle: str | None = None,
                               content: str | None = None, content_format: str = "html",
                               blog_id: int | None = None,
                               tag_ids: list[int] | None = None, author_id: int | None = None,
                               website_meta_title: str | None = None,
                               website_meta_description: str | None = None,
                               website_meta_keywords: str | None = None,
                               website_meta_og_img: str | None = None,
                               seo_name: str | None = None, lang: str | None = None, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Edit allowlisted blog content and SEO fields; publication cannot be changed here.

        content_format "html" (default) stores content as given; "marked_text" converts
        the generator's marked text to HTML, and its H1 line is the name unless name is given.
        lang, when given, must be the website's primary language; fields are then written
        in that language regardless of the Odoo user's language.
        """
        require_tool_access("update_blog_post", instance)
        website_id = _positive_id(website_id, "website_id")
        post_id = _positive_id(post_id, "post_id")
        content, name = _blog_content(content, content_format, name)
        values: dict[str, Any] = {}
        if name is not None:
            if not name.strip():
                raise ValueError("name must not be empty")
            values["name"] = name.strip()
        for field, value in {
            "subtitle": subtitle, "content": content, "website_meta_title": website_meta_title,
            "website_meta_description": website_meta_description,
            "website_meta_keywords": website_meta_keywords, "website_meta_og_img": website_meta_og_img,
            "seo_name": seo_name,
        }.items():
            if value is not None:
                values[field] = value
        if blog_id is not None:
            blog_id = _positive_id(blog_id, "blog_id")
            values["blog_id"] = blog_id
        if tag_ids is not None:
            values["tag_ids"] = [[6, 0, [_positive_id(tag_id, "tag_id") for tag_id in tag_ids]]]
        if author_id is not None:
            values["author_id"] = _positive_id(author_id, "author_id")
        if not values:
            raise ValueError("Provide at least one blog post field to update")
        if lang is not None:
            _validate_lang_code(lang)
        api = target(instance, company)
        try:
            await _blog_post_on_website(api, post_id, website_id, ["id"])
            if blog_id is not None:
                await _blog_for_website(api, blog_id, website_id)
            context = await _primary_lang_context(api, website_id, lang)
            if context is None:
                return {"updated": await api.write("blog.post", post_id, values)}
            return {"updated": await api.write("blog.post", post_id, values, context=context)}
        finally:
            await api.close()

    @mcp.tool()
    async def publish_blog_post(instance: str, website_id: int, post_id: int,
                                ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Publish a blog post on the selected website. Requires blog_publisher."""
        require_tool_access("publish_blog_post", instance)
        website_id = _positive_id(website_id, "website_id")
        post_id = _positive_id(post_id, "post_id")
        api = target(instance, company)
        try:
            await _blog_post_on_website(api, post_id, website_id, ["id"])
            return {"published": await api.write("blog.post", post_id, {"is_published": True})}
        finally:
            await api.close()

    @mcp.tool()
    async def unpublish_blog_post(instance: str, website_id: int, post_id: int,
                                  ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Unpublish a blog post on the selected website. Requires blog_publisher."""
        require_tool_access("unpublish_blog_post", instance)
        website_id = _positive_id(website_id, "website_id")
        post_id = _positive_id(post_id, "post_id")
        api = target(instance, company)
        try:
            await _blog_post_on_website(api, post_id, website_id, ["id"])
            return {"unpublished": await api.write("blog.post", post_id, {"is_published": False})}
        finally:
            await api.close()

    @mcp.tool()
    async def schedule_blog_post(instance: str, website_id: int, post_id: int,
                                 post_date: str, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Schedule a blog post for at least ten minutes in the future."""
        require_tool_access("schedule_blog_post", instance)
        website_id = _positive_id(website_id, "website_id")
        post_id = _positive_id(post_id, "post_id")
        scheduled_utc, odoo_post_date = _future_blog_date(post_date)
        api = target(instance, company)
        try:
            post = await _blog_post_on_website(api, post_id, website_id, ["id", "is_published", "published_date"])
            current_date = _odoo_datetime_utc(post.get("published_date"))
            if post.get("is_published") and current_date is not None and current_date < datetime.now(timezone.utc):
                raise ValueError("Cannot schedule a blog post that is already published with a past date")
            await api.write("blog.post", post_id, {
                "published_date": odoo_post_date,
                "is_published": True,
            })
            return {
                "scheduled": True,
                "post_date": scheduled_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "is_published": True,
            }
        finally:
            await api.close()

    @mcp.tool()
    async def search_pages(instance: str, ctx: Context, query: str = "", limit: int = 20, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> list[dict[str, Any]]:
        """Search website pages by name or URL."""
        require_tool_access("search_pages", instance)
        domain: list = []
        if query:
            domain = ["|", ["name", "ilike", query], ["url", "ilike", query]]
        api = target(instance, company)
        try:
            return await api.search_read("website.page", domain, PAGE_FIELDS, _limit(limit))
        finally:
            await api.close()

    @mcp.tool()
    async def get_page(instance: str, page_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, Any]:
        """Get a website page's metadata by ID."""
        require_tool_access("get_page", instance)
        api = target(instance, company)
        try:
            return await api.read("website.page", _positive_id(page_id, "page_id"), PAGE_FIELDS)
        finally:
            await api.close()

    @mcp.tool()
    async def update_page_content(instance: str, page_id: int, html: str, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Replace a page's view architecture with supplied HTML. Test on a disposable page first."""
        require_tool_access("update_page_content", instance)
        if not html.strip():
            raise ValueError("html must not be empty")
        api = target(instance, company)
        try:
            page = await api.read("website.page", _positive_id(page_id, "page_id"), ["id", "view_id"])
            view_id = page.get("view_id")
            if not isinstance(view_id, list) or not view_id or not isinstance(view_id[0], int):
                raise OdooApiError("Page has no readable website view")
            return {"updated": await api.write("ir.ui.view", view_id[0], {"arch": html})}
        finally:
            await api.close()

    @mcp.tool()
    async def publish_page(instance: str, page_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Publish a website page as an explicit action."""
        require_tool_access("publish_page", instance)
        api = target(instance, company)
        try:
            return {"published": await api.write("website.page", _positive_id(page_id, "page_id"),
                                                  {"is_published": True})}
        finally:
            await api.close()

    @mcp.tool()
    async def unpublish_page(instance: str, page_id: int, ctx: Context, company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None) -> dict[str, bool]:
        """Unpublish a website page as an explicit action."""
        require_tool_access("unpublish_page", instance)
        api = target(instance, company)
        try:
            return {"unpublished": await api.write("website.page", _positive_id(page_id, "page_id"),
                                                    {"is_published": False})}
        finally:
            await api.close()

    @mcp.tool()
    async def get_page_texts(
        instance: str, page_id: int, ctx: Context,
        langs: Annotated[str | None, Field(description="Comma-separated Odoo lang codes to include, e.g. 'es_419,en_US'. Omit to use the website's active languages.")] = None,
        company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None,
    ) -> dict[str, Any]:
        """Read the translatable text terms of a website page, without changing anything.

        Each term is reported with its source text (en_US, the page base language), its
        value per language, and best-effort context (the element tag and nearest heading)
        so the exact text can be identified. Uses the page's own view and reads only.
        """
        require_tool_access("get_page_texts", instance)
        page_id = _positive_id(page_id, "page_id")
        requested = [lang.strip() for lang in langs.split(",") if lang.strip()] if langs else None
        if requested:
            for lang in requested:
                _validate_lang_code(lang)
        api = target(instance, company)
        try:
            page = await api.read("website.page", page_id, PAGE_FIELDS)
            website_id = _relation_id(page.get("website_id"))
            if not website_id:
                raise ValueError("Page has no website; there is nothing to translate against")
            view_id = _relation_id(page.get("view_id"))
            if not view_id:
                raise OdooApiError("Page has no readable website view")
            source_lang, languages = await _page_languages(api, website_id, requested)
            arch_db = await api.read("ir.ui.view", view_id, ["arch_db"], context={"lang": source_lang})
            arch_db = arch_db.get("arch_db") or ""
            result = await api.get_field_translations("ir.ui.view", view_id, "arch_db", languages)
            if not isinstance(result, (list, tuple)) or not result or not isinstance(result[0], list):
                raise OdooApiError("Odoo returned an unexpected get_field_translations response")
            terms = _page_terms_summary(arch_db, result[0], source_lang)
            return {
                "page": {k: page.get(k) for k in ("id", "name", "url", "is_published", "website_id")},
                "source_language": source_lang,
                "languages": languages,
                "terms": terms,
            }
        finally:
            await api.close()

    @mcp.tool()
    async def update_page_texts(
        instance: str, page_id: int, changes: list[dict[str, Any]], ctx: Context,
        dry_run: bool = True,
        company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None,
    ) -> dict[str, Any]:
        """Change translatable text on a website page, term by term.

        Each change is {"term_id": <id from get_page_texts>, "lang": <code>,
        "old_text": <current text>, "new_text": <replacement>}. old_text must match the
        term exactly (in `lang`, or the en_US source); a mismatch is rejected instead of
        silently ignored. Inline tags, attributes and order are preserved and the whole
        edit is a single write. dry_run returns the proposed diff without writing. Never
        edits a published page.
        """
        require_tool_access("update_page_texts", instance)
        page_id = _positive_id(page_id, "page_id")
        if not isinstance(changes, list) or not changes:
            raise ValueError("changes must be a non-empty list")
        for i, change in enumerate(changes):
            if not isinstance(change, dict):
                raise ValueError(f"changes[{i}] must be an object")
            lang = change.get("lang")
            if not isinstance(lang, str):
                raise ValueError(f"changes[{i}].lang must be a language code")
            _validate_lang_code(lang)
            old = change.get("old_text")
            new = change.get("new_text")
            if not isinstance(old, str) or not old.strip():
                raise ValueError(f"changes[{i}].old_text must be a non-empty string")
            if not isinstance(new, str) or not new.strip():
                raise ValueError(f"changes[{i}].new_text must be a non-empty string")
            if change.get("term_id") is not None:
                _positive_id(change["term_id"], f"changes[{i}].term_id")
        api = target(instance, company)
        try:
            page = await api.read("website.page", page_id, PAGE_FIELDS)
            if page.get("is_published"):
                raise ValueError(
                    "page is published; unpublish it or apply on a copy first "
                    "(never edit published pages)"
                )
            website_id = _relation_id(page.get("website_id"))
            view_id = _relation_id(page.get("view_id"))
            if not view_id:
                raise OdooApiError("Page has no readable website view")
            langs_in_changes = {change.get("lang") for change in changes}
            source_lang, languages = await _page_languages(api, website_id, sorted(langs_in_changes))
            result = await api.get_field_translations("ir.ui.view", view_id, "arch_db", languages)
            if not isinstance(result, (list, tuple)) or not result or not isinstance(result[0], list):
                raise OdooApiError("Odoo returned an unexpected get_field_translations response")
            terms = _page_terms_summary("", result[0], source_lang)
            by_id = {term["term_id"]: term for term in terms}
            proposed: list[dict[str, Any]] = []
            translations: dict[str, dict[str, str]] = {}
            for i, change in enumerate(changes):
                lang = change["lang"]
                old = change["old_text"]
                new = change["new_text"]
                term_id = change.get("term_id")
                if term_id is not None:
                    candidates = [by_id[term_id]] if term_id in by_id else []
                    if candidates and not (candidates[0]["source"] == old or candidates[0]["values"].get(lang) == old):
                        raise ValueError(
                            f"changes[{i}]: old_text {old!r} does not match term {term_id} "
                            f"in language {lang}"
                        )
                else:
                    candidates = [
                        term for term in terms
                        if term["source"] == old or term["values"].get(lang) == old
                    ]
                if not candidates:
                    label = f"term {term_id}" if term_id is not None else f"{lang} text {old!r}"
                    raise ValueError(
                        f"changes[{i}]: no translatable term found for {label}"
                    )
                for term in candidates:
                    keys = {term["source"], term["values"].get(lang), old}
                    keys.discard(None)
                    entry = translations.setdefault(lang, {})
                    for key in keys:
                        entry[key] = new
                proposed.append({
                    "term_id": candidates[0]["term_id"],
                    "lang": lang,
                    "old_text": old,
                    "new_text": new,
                })
            if dry_run:
                return {"dry_run": True, "page": {
                    "id": page.get("id"), "name": page.get("name"),
                    "url": page.get("url"), "is_published": page.get("is_published"),
                }, "proposed": proposed, "count": len(proposed)}
            await api.update_field_translations("ir.ui.view", view_id, "arch_db", translations)
            return {"dry_run": False, "updated": True, "applied": proposed}
        finally:
            await api.close()

    @mcp.tool()
    async def get_page_seo(
        instance: str, page_id: int, ctx: Context,
        langs: Annotated[str | None, Field(description="Comma-separated Odoo lang codes to include, e.g. 'es_ES,en_US'. Omit to use the website's active languages.")] = None,
        company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None,
    ) -> dict[str, Any]:
        """Read the SEO metadata of a website page per language, without changing anything.

        Returns website_meta_title, website_meta_description and website_meta_keywords (and
        website_meta_og_img when present) for each requested language, or the website's
        active languages plus the en_US source when langs is omitted. Each language is read
        with Odoo's lang context; a language without its own translation shows the en_US
        value. website_meta_og_img is not translatable in Odoo 17-19, so it is the same in
        every language (see translatable_fields). Never writes.
        """
        require_tool_access("get_page_seo", instance)
        page_id = _positive_id(page_id, "page_id")
        requested = [lang.strip() for lang in langs.split(",") if lang.strip()] if langs else None
        if requested:
            for lang in requested:
                _validate_lang_code(lang)
        api = target(instance, company)
        try:
            page = await api.read("website.page", page_id,
                                  ["id", "name", "url", "is_published", "website_id"])
            website_id = _relation_id(page.get("website_id"))
            if not website_id:
                raise ValueError("Page has no website; SEO metadata is not applicable")
            fields, translatable = await _page_seo_fields(api)
            source_lang, languages = await _page_languages(api, website_id, requested)
            seo: dict[str, dict[str, Any]] = {}
            for lang in languages:
                values = await api.read("website.page", page_id, fields, context={"lang": lang})
                seo[lang] = {field: values.get(field) for field in fields}
            return {
                "page": {k: page.get(k) for k in ("id", "name", "url", "is_published")},
                "source_language": source_lang,
                "languages": languages,
                "fields": fields,
                "translatable_fields": [f for f in fields if f in translatable],
                "seo": seo,
            }
        finally:
            await api.close()

    @mcp.tool()
    async def update_page_seo(
        instance: str, page_id: int, changes: list[dict[str, Any]], ctx: Context,
        dry_run: bool = True,
        company: Annotated[str | None, Field(description="Exact Odoo company name. Required when multiple companies are available; omit only when exactly one is available.")] = None,
    ) -> dict[str, Any]:
        """Change a website page's SEO metadata, field by field and language by language.

        Each change is {"lang": <code>, "field": "website_meta_title"|"website_meta_description"
        |"website_meta_keywords"|"website_meta_og_img", "old_value": <current text>,
        "new_value": <replacement>}. old_value must match the current value in that language
        exactly; a mismatch is rejected instead of silently ignored. lang must be active on
        the page's website, and each (lang, field) may appear only once. website_meta_og_img
        is not translatable in Odoo 17-19: it holds one value for all languages, is written
        without a lang context and may appear only once. Fields are written with
        the language context, so a published page can be edited (metadata does not change the
        visible content). Length advisories (title > 60, description > 160) are reported but
        never block. dry_run returns the proposed diff without writing.
        """
        require_tool_access("update_page_seo", instance)
        page_id = _positive_id(page_id, "page_id")
        if not isinstance(changes, list) or not changes:
            raise ValueError("changes must be a non-empty list")
        for i, change in enumerate(changes):
            if not isinstance(change, dict):
                raise ValueError(f"changes[{i}] must be an object")
            lang = change.get("lang")
            if not isinstance(lang, str):
                raise ValueError(f"changes[{i}].lang must be a language code")
            _validate_lang_code(lang)
            field = change.get("field")
            if not isinstance(field, str) or field not in SEO_META_FIELDS:
                raise ValueError(
                    f"changes[{i}].field must be one of {', '.join(SEO_META_FIELDS)}"
                )
            old = change.get("old_value")
            new = change.get("new_value")
            if not isinstance(old, str) or not isinstance(new, str):
                raise ValueError(f"changes[{i}].old_value and .new_value must be strings")
        api = target(instance, company)
        try:
            page = await api.read("website.page", page_id,
                                  ["id", "name", "url", "is_published", "website_id"])
            website_id = _relation_id(page.get("website_id"))
            if not website_id:
                raise ValueError("Page has no website; SEO metadata is not applicable")
            fields, translatable = await _page_seo_fields(api)
            valid_fields = set(fields)
            active = await _website_active_languages(api, website_id)
            proposed: list[dict[str, Any]] = []
            warnings: list[str] = []
            seen: dict[tuple[str | None, str], int] = {}
            for i, change in enumerate(changes):
                lang = change["lang"]
                field = change["field"]
                old = change["old_value"]
                new = change["new_value"]
                if field not in valid_fields:
                    raise ValueError(
                        f"changes[{i}].field {field!r} does not exist on website.page in this instance"
                    )
                if lang not in active:
                    raise ValueError(
                        f"changes[{i}].lang {lang!r} is not active on website {website_id}"
                    )
                is_translatable = field in translatable
                key = (lang if is_translatable else None, field)
                if key in seen:
                    where = f"in {lang}" if is_translatable else "(one value for all languages)"
                    raise ValueError(
                        f"changes[{i}] repeats {field} {where}, already changed by changes[{seen[key]}]"
                    )
                seen[key] = i
                current = await api.read("website.page", page_id, [field], context={"lang": lang})
                current = current.get(field)
                if not _seo_value_matches(current, old):
                    raise ValueError(
                        f"changes[{i}]: old_value {old!r} does not match the current "
                        f"{field} in {lang} ({current!r})"
                    )
                warnings.extend(_page_seo_warnings(field, new))
                proposed.append({
                    "index": i, "lang": lang if is_translatable else None, "field": field,
                    "old_value": old, "new_value": new,
                })
            if dry_run:
                return {"dry_run": True, "page": {
                    "id": page.get("id"), "name": page.get("name"),
                    "url": page.get("url"), "is_published": page.get("is_published"),
                }, "proposed": proposed, "count": len(proposed), "warnings": warnings}
            # Translatable fields: one write per language. Non-translatable ones (lang None):
            # one write without a lang context.
            by_lang: dict[str | None, list[tuple[str, Any]]] = {}
            for item in proposed:
                by_lang.setdefault(item["lang"], []).append((item["field"], item["new_value"]))
            applied: list[dict[str, Any]] = []
            for lang, pairs in by_lang.items():
                values = {field: value for field, value in pairs}
                await api.write("website.page", page_id, values,
                                context={"lang": lang} if lang else None)
                for field, value in pairs:
                    applied.append({"lang": lang, "field": field, "new_value": value})
            return {"dry_run": False, "updated": True, "applied": applied,
                    "count": len(applied), "warnings": warnings}
        finally:
            await api.close()

    register_asset_tools(mcp, target)
    register_editorial_tools(mcp, target)
    register_activity_tools(mcp, target)

    return mcp


def main() -> None:
    import uvicorn

    # Fail before loading anything if tokens or the admin page would leave this host unencrypted.
    try:
        warning = check_network_exposure(os.environ)
    except NetworkExposureError as exc:
        sys.exit(f"Refusing to start: {exc}")
    if warning:
        logging.getLogger(__name__).warning(warning)
    source_instances = load_instances()
    instance_directory = InstanceDirectory(
        os.getenv("ODOO_INSTANCES_STORE", "/data/odoo-instances.json"), source_instances
    )
    instances = instance_directory.active_instances()
    users = UserDirectory.load(required=True, instance_names=instance_directory.names(active_only=False))
    mcp = create_server(instances=instances, users=users)
    app = mcp.streamable_http_app()

    def refresh_instances(active_instances):
        instances.clear()
        instances.update(active_instances)

    app.router.routes.extend(create_admin_routes(
        users, instances.keys(), instance_directory=instance_directory,
        on_instances_changed=refresh_instances,
    ))
    app.add_middleware(BearerAuthMiddleware, directory=users, mcp_path=os.getenv("MCP_PATH", "/mcp"))
    host = os.getenv("MCP_HOST", "127.0.0.1")
    port = int(os.getenv("MCP_PORT", "8000"))
    admin_port = int(os.environ["MCP_ADMIN_PORT"]) if os.getenv("MCP_ADMIN_PORT") else None
    if admin_port is None:
        uvicorn.run(app, host=host, port=port)
        return
    if admin_port == port:
        raise ValueError("MCP_ADMIN_PORT must differ from MCP_PORT")
    # One server, two sockets: the admin port can then be published to loopback only.
    app.add_middleware(AdminPortMiddleware, admin_port=admin_port)
    sockets = [socket.create_server((host, port)),
               socket.create_server((os.getenv("MCP_ADMIN_HOST", host), admin_port))]
    uvicorn.Server(uvicorn.Config(app)).run(sockets=sockets)
