import inspect
import json

import httpx
import pytest

from odoo_mcp.auth import ROLE_TOOLS, MCPUser, current_mcp_user
from odoo_mcp.config import OdooInstance
from odoo_mcp.editorial import (
    MAX_VARIANT_SUMMARY, PUB_READ, VAR_READ, EditorialError, _convert, _state_error, _utc,
)
from odoo_mcp.odoo_api import OdooAccessError, OdooApiError, OdooJson2, OdooUserError
from odoo_mcp.server import create_server

EDITORIAL_TOOLS = {tool for role, tools in ROLE_TOOLS.items() if role.startswith("editorial_")
                   for tool in tools} - {"list_companies"}
VIEWER_TOOLS = ROLE_TOOLS["editorial_viewer"] - {"list_companies"}
FUTURE = "2099-04-03 09:30:00"
# Catalog fields as the module and Odoo define them; reading any other field fails in Odoo.
CATALOG_FIELDS = {
    "editorial.channel": {"id", "name", "platform", "default_format_id", "format_ids", "allowed_format_ids",
                          "brand_id", "dispatcher_id", "lang_ids"},
    "editorial.strategy": {"id", "name", "funnel_stage"},
    "res.lang": {"id", "name", "code", "active"},
}


def tools_for(server):
    return {tool.name: tool.fn for tool in server._tool_manager.list_tools()}


def _meta_for(fields):
    meta = {field: {"type": "char"} for field in fields}
    meta.update({
        "id": {"type": "integer"}, "state": {"type": "selection"},
        "title": {"type": "char", "translate": True}, "responsible_id": {"type": "many2one", "relation": "res.users"},
        "planned_datetime": {"type": "datetime"}, "approved_by_id": {"type": "many2one", "relation": "res.users"},
        "channel_id": {"type": "many2one", "relation": "editorial.channel"},
        "publication_id": {"type": "many2one", "relation": "editorial.publication"},
    })
    return meta


class FakeOdoo:
    calls = []
    reads = []
    searches = []
    failure = None
    companies = []
    missing_fields = set()
    meta_failure = None
    model_installed = True
    variants = {}
    publication_variants = {}
    meta_overrides = {}
    existing = {}
    variant_publication = {}
    created = []
    contexts = []
    read_contexts = []

    def __init__(self, instance, company=None, **kwargs):
        self.instance = instance
        FakeOdoo.companies.append(company)

    async def close(self):
        pass

    async def fields_get(self, model, attributes=None):
        if self.meta_failure:
            raise self.meta_failure
        if model in self.meta_overrides:
            return self.meta_overrides[model]
        if model in CATALOG_FIELDS or model not in {"editorial.publication", "editorial.variant"}:
            return {field: {"type": "char"} for field in CATALOG_FIELDS.get(model, {"id", "name"})}
        wanted = PUB_READ if model == "editorial.publication" else VAR_READ
        return {key: value for key, value in _meta_for(wanted).items() if key not in self.missing_fields}

    async def call(self, model, method, payload):
        self.calls.append((model, method, payload))
        if self.failure:
            raise self.failure
        targets = {"action_ready": "ready", "action_written": "written", "action_waiting_media": "waiting_media",
                   "action_waiting_translation": "waiting_translation", "action_discard": "discarded",
                   "action_reset_draft": "draft", "action_mark_uploaded": "uploaded",
                   "mark_published": "published", "mark_error": "error", "action_schedule": "scheduled"}
        for record_id in payload["ids"]:
            self.variants[record_id]["state"] = targets[method]
        return True

    async def create(self, model, values, context=None):
        self.created.append((model, values))
        if self.failure:
            raise self.failure
        return 50

    async def write(self, model, record_id, values, context=None):
        self.calls.append((model, "write", {"ids": [record_id], "vals": values}))
        if self.failure:
            raise self.failure
        return True

    async def search_read(self, model, domain, fields, limit, order="id desc", context=None, offset=0):
        self.searches.append((model, domain, fields, limit))
        self.contexts.append((model, context))
        if model == "ir.model":
            return [{"id": 1}] if self.model_installed else []
        if model in self.existing and domain and domain[0][:2] == ["id", "in"]:
            return [{"id": rid} for rid in domain[0][2] if rid in self.existing[model]]
        if model == "editorial.variant" and domain and domain[0][:2] == ["id", "="]:
            pub_id = self.variant_publication.get(domain[0][2])
            return [{"id": domain[0][2], "publication_id": [pub_id, "Demo publication"]}] if pub_id else []
        allowed = CATALOG_FIELDS.get(model) if model.startswith("editorial.") or model == "res.lang" else None
        if model in self.meta_overrides:
            allowed = set(self.meta_overrides[model]) | {"id"}
        if model not in {"editorial.publication", "editorial.variant"}:
            allowed = allowed or {"id", "name"}
            if set(fields) - allowed:
                raise OdooApiError(f"Odoo rejected {model}.search_read (HTTP 500)")
        if model == "res.lang": return [{"id": 5, "code": "en_US"}]
        if model == "editorial.channel": return [{"id": 9, "platform": "linkedin"}]
        if model == "editorial.publication":
            return [{"id": pub_id} for pub_id in sorted(self.publication_variants)]
        if model == "editorial.variant":
            if domain and domain[0][0] == "publication_id":
                pub_ids = domain[0][2] if domain[0][1] == "in" else [domain[0][2]]
                rows = [{"id": vid, "publication_id": [pub_id, "Demo"], "state": "draft"}
                        for pub_id in sorted(pub_ids) for vid in self.publication_variants.get(pub_id, [])]
                return rows[:limit]
            if domain and domain[0][:2] == ["id", "in"]:
                return [{field: self.variants[record_id].get(field, False) for field in fields}
                        for record_id in sorted(self.variants) if record_id in domain[0][2]]
            return [{"id": 2, "channel_id": [9, "Demo channel"], "dispatcher_id": [7, "Demo publisher"],
                     "state": "scheduled", "planned_datetime": "2026-04-03 09:30:00",
                     "tracked_url": "https://example.com/?utm_source=demo", "published_url": False,
                     "external_post_id": False, "error_message": False}]
        return []

    async def read(self, model, record_id, fields, context=None):
        self.reads.append((model, record_id, list(fields)))
        self.read_contexts.append(context)
        row = dict(self.variants.get(record_id, {"id": record_id}))
        row.update({"published_url": "https://example.com/post", "external_post_id": "demo-1",
                    "published_datetime": "2026-04-03 09:30:00"})
        return row


def setup_tools(monkeypatch, role, state="scheduled", approved=True, planned=FUTURE):
    FakeOdoo.calls = []
    FakeOdoo.reads = []
    FakeOdoo.read_contexts = []
    FakeOdoo.searches = []
    FakeOdoo.failure = None
    FakeOdoo.companies = []
    FakeOdoo.missing_fields = set()
    FakeOdoo.meta_failure = None
    FakeOdoo.model_installed = True
    FakeOdoo.publication_variants = {}
    FakeOdoo.meta_overrides = {}
    FakeOdoo.existing = {}
    FakeOdoo.variant_publication = {}
    FakeOdoo.created = []
    FakeOdoo.contexts = []
    FakeOdoo.variants = {
        record_id: {"id": record_id, "state": state, "approved_by_id": [6, "Demo approver"] if approved else False,
                    "planned_datetime": planned, "published_datetime": False}
        for record_id in (2, 3)
    }
    monkeypatch.setattr("odoo_mcp.server.OdooJson2", FakeOdoo)
    tools = tools_for(create_server({"demo": OdooInstance("demo", "https://odoo.example.test")}))
    token = current_mcp_user.set(MCPUser(role, "digest", frozenset({role}), frozenset({"demo"})))
    return tools, token


async def run_tool(monkeypatch, role, name, *args, setup=None, **kwargs):
    tools, token = setup_tools(monkeypatch, role, **(setup or {}))
    try:
        return await tools[name](*args, ctx=None, **kwargs)
    finally:
        current_mcp_user.reset(token)


def test_utc_conversion_requires_offset_and_normalizes():
    assert _utc("2026-04-03T11:30:00+02:00") == ("2026-04-03 09:30:00", "+02:00")
    with pytest.raises(EditorialError, match="explicit UTC offset"):
        _utc("2026-04-03T11:30:00")


# Finding 4: codes come from the states read before the call, not from Odoo's wording.

@pytest.mark.parametrize("message", [
    "Variant is not approved",
    "Die Variante muss vor der Veröffentlichung freigegeben werden.",
    "Invalid state transition",
])
def test_state_error_code_ignores_message_language(message):
    before = {12: {"id": 12, "state": "error", "approved_by_id": False}}
    error = _state_error(OdooUserError(message), [12], "scheduled", before)
    assert error.code == "not_approved"
    assert message in str(error)
    assert "[12]" in str(error) and "no changes" in str(error)


@pytest.mark.parametrize("message", ["Variant is not approved", "La variante no puede cambiar de estado."])
def test_state_error_approved_variant_is_invalid_transition_whatever_the_text(message):
    before = {12: {"id": 12, "state": "approved", "approved_by_id": [6, "Demo approver"]}}
    error = _state_error(OdooUserError(message), [12], "ready", before)
    assert error.code == "invalid_transition"
    assert message in str(error) and "'approved'" in str(error)


def test_state_error_keeps_permission_errors_and_flags_unconfirmed_results():
    denied = OdooAccessError("ODOO_PERMISSION_DENIED: Odoo refused editorial.variant.action_ready")
    assert _state_error(denied, [12], "ready", {}) is denied
    network = _state_error(OdooApiError("Could not call Odoo method"), [12], "ready", {})
    assert network.code == "odoo_error" and "could not be confirmed" in str(network)


@pytest.mark.asyncio
async def test_update_on_approved_variant_with_approval_wording_is_not_misclassified(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_editor", state="approved")
    FakeOdoo.failure = OdooUserError("Approved variants cannot be modified")
    try:
        with pytest.raises(EditorialError) as caught:
            await tools["update_editorial_variant"]("demo", 2, {"title": "New"}, ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert caught.value.code == "odoo_user_error"
    assert "Approved variants cannot be modified" in str(caught.value)


@pytest.mark.asyncio
async def test_allowlist_relation_check_and_many2many_replace():
    class FakeOdoo:
        async def fields_get(self, model, attributes):
            return {
                "name": {"type": "char"},
                "audience_ids": {"type": "many2many", "relation": "editorial.audience"},
            }

        async def search_read(self, model, domain, fields, limit, order="id desc"):
            assert model == "editorial.audience"
            return [{"id": 4}]

    result = await _convert(FakeOdoo(), "editorial.publication", {"name": "A story", "audience_ids": [4]},
                           ("name", "audience_ids"), create=True)
    assert result == {"name": "A story", "audience_ids": [[6, 0, [4]]]}
    with pytest.raises(EditorialError, match="unknown_field"):
        await _convert(FakeOdoo(), "editorial.publication", {"state": "approved"}, ("name",), create=True)


# Roles: every editorial role can read; viewer keeps no write tools.

def test_editorial_roles_are_separate_from_viewer():
    assert "get_editorial_variant" in ROLE_TOOLS["editorial_viewer"]
    assert "schedule_editorial_variant" not in ROLE_TOOLS["editorial_editor"]
    assert ROLE_TOOLS["editorial_scheduler"] - VIEWER_TOOLS == {"schedule_editorial_variant", "list_companies"}
    assert "get_editorial_variant" not in ROLE_TOOLS["viewer"]


@pytest.mark.parametrize("role", ["editorial_editor", "editorial_catalog_editor", "editorial_scheduler",
                                  "editorial_status_editor", "editorial_publisher"])
def test_every_editorial_role_includes_the_viewer_read_tools(role):
    assert VIEWER_TOOLS <= ROLE_TOOLS[role]


def test_new_roles_include_reader_but_viewer_does_not_inherit_publish_tools():
    assert "set_editorial_variant_state" not in ROLE_TOOLS["viewer"]
    assert "mark_editorial_variant_published" not in ROLE_TOOLS["viewer"]
    assert "schedule_editorial_variant" not in ROLE_TOOLS["editorial_viewer"]


# Finding 1: every editorial tool takes company and passes it to the connection.

def test_every_editorial_tool_accepts_company(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_viewer")
    current_mcp_user.reset(token)
    for name in EDITORIAL_TOOLS:
        assert "company" in inspect.signature(tools[name]).parameters, name


@pytest.mark.asyncio
async def test_company_is_passed_to_the_odoo_connection(monkeypatch):
    await run_tool(monkeypatch, "editorial_viewer", "get_editorial_variant", "demo", 2, company="Demo Company")
    assert FakeOdoo.companies == ["Demo Company"]
    await run_tool(monkeypatch, "editorial_publisher", "mark_editorial_variant_uploaded", "demo", [2],
                   company="Demo Company")
    assert FakeOdoo.companies == ["Demo Company"]


# Finding 2: module_not_installed only for a model Odoo confirms is missing.

@pytest.mark.asyncio
async def test_missing_model_is_module_not_installed(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.meta_failure = OdooApiError("Odoo rejected editorial.variant.fields_get (HTTP 404)")
    FakeOdoo.model_installed = False
    try:
        with pytest.raises(EditorialError, match="module_not_installed"):
            await tools["get_editorial_variant"]("demo", 2, ctx=None)
    finally:
        current_mcp_user.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    OdooAccessError("ODOO_PERMISSION_DENIED: Odoo refused editorial.variant.fields_get"),
    OdooApiError("This Odoo user can access multiple companies (A, B); pass company explicitly"),
    OdooApiError("Could not call Odoo method editorial.variant.fields_get"),
    OdooApiError("Odoo rejected editorial.variant.fields_get (HTTP 500)"),
])
@pytest.mark.parametrize("tool,args", [("get_editorial_variant", ("demo", 2)), ("list_editorial_options", ("demo",))])
async def test_other_metadata_failures_are_reraised_unchanged(monkeypatch, failure, tool, args):
    tools, token = setup_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.meta_failure = failure
    try:
        with pytest.raises(OdooApiError) as caught:
            await tools[tool](*args, ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert caught.value is failure


# Finding 3: the scheduler only calls action_schedule.

def test_schedule_takes_no_planned_datetime(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_scheduler")
    current_mcp_user.reset(token)
    assert "planned_datetime" not in inspect.signature(tools["schedule_editorial_variant"]).parameters


@pytest.mark.asyncio
async def test_schedule_calls_only_action_schedule(monkeypatch):
    result = await run_tool(monkeypatch, "editorial_scheduler", "schedule_editorial_variant", "demo", 2,
                            setup={"state": "approved"})
    assert FakeOdoo.calls == [("editorial.variant", "action_schedule", {"ids": [2]})]
    assert result["state"] == "scheduled"


@pytest.mark.asyncio
@pytest.mark.parametrize("planned,code", [(False, "missing_planned_date"), ("2001-01-01 00:00:00", "past_datetime")])
async def test_schedule_requires_a_future_planned_date_before_calling_odoo(monkeypatch, planned, code):
    with pytest.raises(EditorialError) as caught:
        await run_tool(monkeypatch, "editorial_scheduler", "schedule_editorial_variant", "demo", 2,
                       setup={"state": "approved", "planned": planned})
    assert caught.value.code == code
    assert FakeOdoo.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state,code", [("error", "not_approved"), ("written", "invalid_transition"),
                                        ("draft", "invalid_transition")])
async def test_schedule_unapproved_variant_code_follows_odoo_check_order(monkeypatch, state, code):
    # Odoo checks the transition before the approver: only a variant whose state may move to
    # scheduled is reported as not approved.
    tools, token = setup_tools(monkeypatch, "editorial_scheduler", state=state, approved=False)
    FakeOdoo.failure = OdooUserError("Die Variante kann nicht eingeplant werden.")
    try:
        with pytest.raises(EditorialError) as caught:
            await tools["schedule_editorial_variant"]("demo", 2, ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert caught.value.code == code
    assert FakeOdoo.calls == [("editorial.variant", "action_schedule", {"ids": [2]})]


@pytest.mark.asyncio
async def test_missing_error_is_not_found(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_status_editor")
    FakeOdoo.failure = OdooUserError("Record does not exist", "odoo.exceptions.MissingError")
    try:
        with pytest.raises(EditorialError) as caught:
            await tools["set_editorial_variant_state"]("demo", [2], "discarded", ctx=None)
        assert caught.value.code == "not_found"
    finally:
        current_mcp_user.reset(token)
    tools, token = setup_tools(monkeypatch, "editorial_editor")
    FakeOdoo.failure = OdooUserError("Record does not exist", "odoo.exceptions.MissingError")
    try:
        with pytest.raises(EditorialError) as caught:
            await tools["set_editorial_variant_planned_date"]("demo", 2, None, ctx=None)
        assert caught.value.code == "not_found"
    finally:
        current_mcp_user.reset(token)


# Finding 5: UserError subclasses keep their message; AccessError stays a permission error.

def _api_with_error(status, name, message):
    def handler(request):
        if request.url.path.endswith("/res.users/context_get"):
            return httpx.Response(200, json={"lang": "en_US"})
        return httpx.Response(status, json={"name": name, "message": message})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OdooJson2(OdooInstance("test", "https://odoo.example.test", "secret"), client, enforce_company=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["odoo.exceptions.UserError", "odoo.exceptions.ValidationError",
                                  "odoo.exceptions.MissingError", "odoo.exceptions.RedirectWarning",
                                  "odoo.exceptions.LockError"])
async def test_user_error_subclasses_are_user_errors(name):
    api = _api_with_error(422, name, "Demo rule failed")
    with pytest.raises(OdooUserError, match="Demo rule failed") as caught:
        await api.call("editorial.variant", "action_ready", {"ids": [1]})
    assert caught.value.odoo_name == name
    await api.close()
    await api.client.aclose()


@pytest.mark.asyncio
async def test_access_error_stays_a_permission_error():
    api = _api_with_error(403, "odoo.exceptions.AccessError", "Not allowed")
    with pytest.raises(OdooAccessError) as caught:
        await api.call("editorial.variant", "action_ready", {"ids": [1]})
    assert not isinstance(caught.value, OdooUserError)
    assert str(caught.value).startswith("ODOO_PERMISSION_DENIED:")
    await api.client.aclose()


# Finding 6: read field lists are filtered against fields_get.

@pytest.mark.asyncio
async def test_reads_skip_fields_missing_from_the_database(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.missing_fields = {"frozen_tracked_url", "char_count", "entity_id"}
    FakeOdoo.publication_variants = {1: [2]}
    try:
        await tools["get_editorial_variant"]("demo", 2, ctx=None)
        await tools["get_editorial_publication"]("demo", 1, ctx=None)
        await tools["search_editorial_variants"]("demo", ctx=None)
        await tools["search_editorial_publications"]("demo", ctx=None)
    finally:
        current_mcp_user.reset(token)
    requested = [fields for _, _, fields in FakeOdoo.reads] + [fields for _, _, fields, _ in FakeOdoo.searches]
    for fields in requested:
        assert not FakeOdoo.missing_fields & set(fields)
    assert "tracked_url" in FakeOdoo.reads[0][2]


# Finding 7: variant_locked only for an Odoo user error on a locked state and field.

@pytest.mark.asyncio
async def test_locked_variant_user_error_is_variant_locked(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_editor", state="published")
    FakeOdoo.failure = OdooUserError("Die Variante ist veröffentlicht.")
    try:
        with pytest.raises(EditorialError) as caught:
            await tools["update_editorial_variant"]("demo", 2, {"title": "New"}, ctx=None)
        assert caught.value.code == "variant_locked"
        assert "Die Variante ist veröffentlicht." in str(caught.value)
        with pytest.raises(EditorialError) as caught:
            await tools["set_editorial_variant_planned_date"]("demo", 2, "2099-01-01T10:00:00Z", ctx=None)
        assert caught.value.code == "variant_locked"
        with pytest.raises(EditorialError) as caught:
            await tools["update_editorial_variant"]("demo", 2, {"responsible_id": None}, ctx=None)
        assert caught.value.code == "odoo_user_error"
    finally:
        current_mcp_user.reset(token)


@pytest.mark.asyncio
async def test_network_error_on_locked_variant_is_not_variant_locked(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_editor", state="published")
    failure = OdooApiError("Could not call Odoo method editorial.variant.write")
    FakeOdoo.failure = failure
    try:
        with pytest.raises(OdooApiError) as caught:
            await tools["update_editorial_variant"]("demo", 2, {"title": "New"}, ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert caught.value is failure


# Finding 8: publication search validation, one variant query, and visible truncation.

@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs,match", [
    ({"deadline_from": "03/04/2026"}, "invalid_date"),
    ({"deadline_to": "2026-13-01"}, "invalid_date"),
    ({"offset": -1}, "invalid_value"),
    ({"offset": True}, "invalid_value"),
])
async def test_publication_search_validates_dates_and_offset(monkeypatch, kwargs, match):
    with pytest.raises(EditorialError, match=match):
        await run_tool(monkeypatch, "editorial_viewer", "search_editorial_publications", "demo", **kwargs)
    assert FakeOdoo.searches == []


@pytest.mark.asyncio
async def test_publication_search_reads_variants_in_one_query(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.publication_variants = {1: [10, 11], 2: [12], 3: []}
    try:
        rows = await tools["search_editorial_publications"]("demo", ctx=None, deadline_from="2026-01-01")
    finally:
        current_mcp_user.reset(token)
    variant_queries = [s for s in FakeOdoo.searches if s[0] == "editorial.variant"]
    assert len(variant_queries) == 1
    assert ["deadline", ">=", "2026-01-01"] in [s for s in FakeOdoo.searches if s[0] == "editorial.publication"][0][1]
    by_id = {row["id"]: row for row in rows}
    assert [v["id"] for v in by_id[1]["variants"]] == [10, 11]
    assert [v["id"] for v in by_id[2]["variants"]] == [12]
    assert by_id[3]["variants"] == []
    assert not any(row["variants_truncated"] for row in rows)
    assert all("publication_id" not in v for row in rows for v in row["variants"])


@pytest.mark.asyncio
async def test_publication_search_by_source_url_and_archived(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.meta_overrides["editorial.publication"] = {**_meta_for(PUB_READ), "active": {"type": "boolean"}}
    try:
        await tools["search_editorial_publications"]("demo", ctx=None, source_url="https://example.com/thread-1",
                                                     include_archived=True)
        await tools["search_editorial_publications"]("demo", ctx=None)
    finally:
        current_mcp_user.reset(token)
    searches = [s for s in FakeOdoo.searches if s[0] == "editorial.publication"]
    contexts = [c for m, c in FakeOdoo.contexts if m == "editorial.publication"]
    assert ["reference_ids.url", "=", "https://example.com/thread-1"] in searches[0][1]
    assert "active" in searches[0][2] and contexts[0] == {"active_test": False}
    assert not any(isinstance(term, list) and term[0] == "reference_ids.url" for term in searches[1][1])
    assert "active" not in searches[1][2] and contexts[1] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs,match", [
    ({"source_url": "not a url"}, "invalid_url"),
    ({"include_archived": "yes"}, "invalid_value"),
])
async def test_publication_search_validates_source_url_and_archived(monkeypatch, kwargs, match):
    with pytest.raises(EditorialError, match=match):
        await run_tool(monkeypatch, "editorial_viewer", "search_editorial_publications", "demo", **kwargs)
    assert FakeOdoo.searches == []


@pytest.mark.asyncio
async def test_publication_variant_summaries_report_truncation(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.publication_variants = {1: list(range(100, 100 + MAX_VARIANT_SUMMARY + 5)), 2: [5]}
    try:
        rows = await tools["search_editorial_publications"]("demo", ctx=None)
        single = await tools["get_editorial_publication"]("demo", 1, ctx=None)
    finally:
        current_mcp_user.reset(token)
    by_id = {row["id"]: row for row in rows}
    assert len(by_id[1]["variants"]) == MAX_VARIANT_SUMMARY and by_id[1]["variants_truncated"] is True
    assert by_id[2]["variants"] == [{"id": 5, "state": "draft"}] and by_id[2]["variants_truncated"] is False
    assert len(single["variants"]) == MAX_VARIANT_SUMMARY and single["variants_truncated"] is True


# State methods.

@pytest.mark.asyncio
@pytest.mark.parametrize("state,method", [
    ("ready", "action_ready"), ("written", "action_written"),
    ("waiting_media", "action_waiting_media"),
    ("waiting_translation", "action_waiting_translation"),
    ("discarded", "action_discard"), ("draft", "action_reset_draft"),
])
async def test_set_state_calls_only_the_named_method(monkeypatch, state, method):
    result = await run_tool(monkeypatch, "editorial_status_editor", "set_editorial_variant_state",
                            "demo", [2, 3], state)
    assert FakeOdoo.calls == [("editorial.variant", method, {"ids": [2, 3]})]
    assert result["requested_state"] == state
    assert [row["id"] for row in result["variants"]] == [2, 3]
    assert all(row["state"] == state for row in result["variants"])


@pytest.mark.asyncio
async def test_set_state_rejects_approval_and_routes_other_states(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_status_editor")
    try:
        with pytest.raises(ValueError, match="human-only"):
            await tools["set_editorial_variant_state"]("demo", [2], "approved", ctx=None)
        with pytest.raises(ValueError, match="mark_editorial_variant_published"):
            await tools["set_editorial_variant_state"]("demo", [2], "published", ctx=None)
        with pytest.raises(ValueError, match="invalid_state"):
            await tools["set_editorial_variant_state"]("demo", [2], "made_up", ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.calls == []


@pytest.mark.asyncio
async def test_set_state_unknown_ids_make_no_call(monkeypatch):
    with pytest.raises(EditorialError, match=r"not_found.*\[99\]"):
        await run_tool(monkeypatch, "editorial_status_editor", "set_editorial_variant_state", "demo", [2, 99], "ready")
    assert FakeOdoo.calls == []


@pytest.mark.asyncio
async def test_batch_user_error_reports_all_failed_ids_and_no_partial_success(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_publisher", state="scheduled", approved=False)
    FakeOdoo.failure = OdooUserError("Variant must be approved before publishing")
    try:
        with pytest.raises(ValueError, match=r"not_approved: Variant must be approved.*\[2, 3\].*no changes"):
            await tools["mark_editorial_variant_uploaded"]("demo", [2, 3], ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.calls == [("editorial.variant", "action_mark_uploaded", {"ids": [2, 3]})]


@pytest.mark.asyncio
async def test_mark_published_validates_values_and_converts_datetime(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_publisher")
    try:
        with pytest.raises(ValueError, match="invalid_url"):
            await tools["mark_editorial_variant_published"]("demo", 2, ctx=None, published_url="file:///tmp/x")
        with pytest.raises(ValueError, match="explicit UTC offset"):
            await tools["mark_editorial_variant_published"]("demo", 2, ctx=None,
                published_datetime="2026-04-03T11:30:00")
        result = await tools["mark_editorial_variant_published"](
            "demo", 2, ctx=None, published_url="https://example.com/post", external_post_id="demo-1",
            published_datetime="2026-04-03T11:30:00+02:00")
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.calls == [("editorial.variant", "mark_published", {
        "ids": [2], "published_url": "https://example.com/post", "external_post_id": "demo-1",
        "published_datetime": "2026-04-03 09:30:00"})]
    assert result["state"] == "published"


@pytest.mark.asyncio
async def test_mark_error_uses_named_method_and_requires_plain_message(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_publisher")
    try:
        with pytest.raises(ValueError, match="message is required"):
            await tools["mark_editorial_variant_error"]("demo", [2], "  ", ctx=None)
        with pytest.raises(ValueError, match="at most 2000"):
            await tools["mark_editorial_variant_error"]("demo", [2], "x" * 2001, ctx=None)
        result = await tools["mark_editorial_variant_error"]("demo", [2, 3], "Publisher timeout", ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.calls == [("editorial.variant", "mark_error", {"ids": [2, 3], "message": "Publisher timeout"})]
    assert result["variants"][0]["state"] == "error"


@pytest.mark.asyncio
async def test_search_variant_filters_and_publisher_fields(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_viewer")
    try:
        rows = await tools["search_editorial_variants"](
            "demo", ctx=None, states=["scheduled", "uploaded"], dispatcher_id=7, channel_id=9,
            platform="linkedin", planned_from="2026-04-03T11:30:00+02:00",
            planned_to="2026-04-04T00:00:00Z", lang="en_US", has_published_url=False)
    finally:
        current_mcp_user.reset(token)
    domain = [s for s in FakeOdoo.searches if s[0] == "editorial.variant"][0][1]
    assert ["state", "in", ["scheduled", "uploaded"]] in domain
    assert ["dispatcher_id", "=", 7] in domain
    assert ["channel_id", "=", 9] in domain
    assert ["channel_id.platform", "=", "linkedin"] in domain
    assert ["planned_datetime", ">=", "2026-04-03 09:30:00"] in domain
    assert ["lang_ids", "in", [5]] in domain
    assert ["published_url", "=", False] in domain
    assert rows[0]["dispatcher_id"] == [7, "Demo publisher"]
    assert rows[0]["platform"] == "linkedin"
    assert rows[0]["tracked_url"].startswith("https://example.com/")


@pytest.mark.asyncio
async def test_list_options_reads_only_fields_each_catalog_has(monkeypatch):
    result = await run_tool(monkeypatch, "editorial_viewer", "list_editorial_options", "demo")
    assert set(result) == {"channels", "subjects", "strategies", "campaigns", "audiences", "formats",
                           "brands", "publishers", "story_types", "stages", "languages"}
    channel_fields = [s[2] for s in FakeOdoo.searches if s[0] == "editorial.channel"][0]
    assert "default_format_id" in channel_fields and "format_id" not in channel_fields


@pytest.mark.asyncio
async def test_repeated_mark_published_keeps_the_recorded_time(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_publisher", state="published")
    FakeOdoo.variants[2]["published_datetime"] = "2026-04-03 09:30:00"
    try:
        await tools["mark_editorial_variant_published"]("demo", 2, ctx=None,
                                                         published_url="https://example.com/fixed")
        await tools["mark_editorial_variant_published"]("demo", 2, ctx=None,
                                                         published_datetime="2026-04-05T10:00:00Z")
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.calls[0][2] == {"ids": [2], "published_url": "https://example.com/fixed",
                                    "published_datetime": "2026-04-03 09:30:00"}
    assert FakeOdoo.calls[1][2] == {"ids": [2], "published_datetime": "2026-04-05 10:00:00"}


# Channel, catalog, reference, and archive write tools.

NEW_CATALOG_TOOLS = {"create_editorial_channel", "update_editorial_channel", "create_editorial_catalog_item",
                     "update_editorial_catalog_item"}
NEW_EDITOR_TOOLS = {"create_editorial_reference", "archive_editorial_publication",
                    "unarchive_editorial_publication"}
CHANNEL_META = {
    "name": {"type": "char"}, "sequence": {"type": "integer"},
    "platform": {"type": "selection", "selection": [["linkedin", "LinkedIn"], ["other", "Other"]]},
    "url": {"type": "char"}, "action_button_url": {"type": "char"}, "design_guidelines_url": {"type": "char"},
    "tone": {"type": "char"}, "active": {"type": "boolean"},
    "emoji_usage": {"type": "selection", "selection": [["no", "No"], ["moderate", "Moderate"], ["yes", "Yes"]]},
    "brand_id": {"type": "many2one", "relation": "editorial.brand"},
    "default_format_id": {"type": "many2one", "relation": "editorial.format"},
    "format_ids": {"type": "many2many", "relation": "editorial.format"},
    "lang_ids": {"type": "many2many", "relation": "res.lang"},
    "allowed_format_ids": {"type": "many2many", "relation": "editorial.format", "readonly": True},
}
FORMAT_META = {
    "name": {"type": "char"}, "sequence": {"type": "integer"}, "min_chars": {"type": "integer"},
    "max_chars": {"type": "integer"}, "needs_hashtags": {"type": "boolean"}, "active": {"type": "boolean"},
    "needs_image": {"type": "selection", "selection": [["yes", "Yes"], ["optional", "Optional"], ["no", "No"]]},
}
BRAND_META = {"name": {"type": "char"}, "website": {"type": "char"}, "identity_manual_url": {"type": "char"},
              "partner_id": {"type": "many2one", "relation": "res.partner"}, "active": {"type": "boolean"}}
SUBJECT_META = {"name": {"type": "char"}, "url": {"type": "char"}, "active": {"type": "boolean"},
                "brand_id": {"type": "many2one", "relation": "editorial.brand"}}
REFERENCE_META = {
    "name": {"type": "char"}, "url": {"type": "char"}, "notes": {"type": "text"},
    "role": {"type": "selection", "selection": [["source", "Source"], ["draft", "Draft"], ["media", "Media"],
                                                ["other", "Other"]]},
    "kind": {"type": "selection", "selection": [["document", "Document"], ["image", "Image"]]},
    "provider": {"type": "selection", "readonly": True}, "external_id": {"type": "char", "readonly": True},
    "publication_id": {"type": "many2one", "relation": "editorial.publication"},
    "variant_id": {"type": "many2one", "relation": "editorial.variant"},
}


def setup_write_tools(monkeypatch, role):
    tools, token = setup_tools(monkeypatch, role)
    FakeOdoo.meta_overrides = {"editorial.channel": CHANNEL_META, "editorial.format": FORMAT_META,
                               "editorial.brand": BRAND_META, "editorial.subject": SUBJECT_META,
                               "editorial.reference": REFERENCE_META, "utm.campaign": {"name": {"type": "char"}}}
    FakeOdoo.existing = {"editorial.format": {3, 4}, "editorial.brand": {8}, "res.lang": {5},
                         "res.partner": {11}, "editorial.publication": {1, 6}}
    FakeOdoo.variant_publication = {2: 1, 3: 6}
    return tools, token


async def run_write(monkeypatch, role, tool_name, *args, **kwargs):
    tools, token = setup_write_tools(monkeypatch, role)
    try:
        return await tools[tool_name](*args, ctx=None, **kwargs)
    finally:
        current_mcp_user.reset(token)


def test_catalog_and_reference_roles():
    assert ROLE_TOOLS["editorial_catalog_editor"] - {"list_companies"} == VIEWER_TOOLS | NEW_CATALOG_TOOLS
    assert NEW_EDITOR_TOOLS <= ROLE_TOOLS["editorial_editor"]
    assert not NEW_CATALOG_TOOLS & ROLE_TOOLS["editorial_editor"]
    for role in ("viewer", "editorial_viewer", "editorial_scheduler", "editorial_status_editor",
                 "editorial_publisher"):
        assert not (NEW_CATALOG_TOOLS | NEW_EDITOR_TOOLS) & ROLE_TOOLS[role], role
    assert NEW_CATALOG_TOOLS | NEW_EDITOR_TOOLS <= ROLE_TOOLS["administrator"]


@pytest.mark.asyncio
async def test_viewer_cannot_create_channels(monkeypatch):
    with pytest.raises(PermissionError):
        await run_write(monkeypatch, "editorial_viewer", "create_editorial_channel", "demo",
                        {"name": "Demo channel", "platform": "linkedin"})
    assert FakeOdoo.created == []


@pytest.mark.asyncio
async def test_create_channel_converts_values_and_reads_back(monkeypatch):
    result = await run_write(monkeypatch, "editorial_catalog_editor", "create_editorial_channel", "demo", {
        "name": "Demo channel", "platform": "linkedin", "url": "https://example.com/demo", "sequence": 5,
        "format_ids": [3, 4], "default_format_id": 3, "lang_ids": [5], "emoji_usage": "moderate"})
    assert FakeOdoo.created == [("editorial.channel", {
        "name": "Demo channel", "platform": "linkedin", "url": "https://example.com/demo", "sequence": 5,
        "format_ids": [[6, 0, [3, 4]]], "default_format_id": 3, "lang_ids": [[6, 0, [5]]],
        "emoji_usage": "moderate"})]
    assert result["id"] == 50
    read_fields = [fields for model, _, fields in FakeOdoo.reads if model == "editorial.channel"][0]
    assert "active" in read_fields and "allowed_format_ids" not in read_fields
    assert set(read_fields) <= set(CHANNEL_META) | {"id"}


@pytest.mark.asyncio
@pytest.mark.parametrize("values,code", [
    ({"name": "Demo channel"}, "invalid_value"),
    ({"platform": "linkedin"}, "invalid_value"),
    ({"name": "  ", "platform": "linkedin"}, "invalid_value"),
    ({"name": "Demo channel", "platform": "made_up"}, "invalid_selection"),
    ({"name": "Demo channel", "platform": "linkedin", "allowed_format_ids": [3]}, "unknown_field"),
    ({"name": "Demo channel", "platform": "linkedin", "color": 2}, "unknown_field"),
    ({"name": "Demo channel", "platform": "linkedin", "url": "ftp://example.com/feed"}, "invalid_url"),
    ({"name": "Demo channel", "platform": "linkedin", "design_guidelines_url": "example.com"}, "invalid_url"),
    ({"name": "Demo channel", "platform": "linkedin", "format_ids": [3, 99]}, "invalid_relation"),
    ({"name": "Demo channel", "platform": "linkedin", "brand_id": 99}, "invalid_relation"),
    ({"name": "Demo channel", "platform": "linkedin", "sequence": -1}, "invalid_value"),
    ({}, "empty_values"),
])
async def test_create_channel_rejects_invalid_values(monkeypatch, values, code):
    with pytest.raises(EditorialError) as caught:
        await run_write(monkeypatch, "editorial_catalog_editor", "create_editorial_channel", "demo", values)
    assert caught.value.code == code
    assert FakeOdoo.created == []


@pytest.mark.asyncio
async def test_update_channel_writes_only_given_fields(monkeypatch):
    await run_write(monkeypatch, "editorial_catalog_editor", "update_editorial_channel", "demo", 9,
                    {"tone": "Plain", "action_button_url": None, "lang_ids": []})
    assert FakeOdoo.calls == [("editorial.channel", "write", {
        "ids": [9], "vals": {"tone": "Plain", "action_button_url": False, "lang_ids": [[6, 0, []]]}})]


@pytest.mark.asyncio
@pytest.mark.parametrize("values", [{"name": None}, {"platform": None}, {"name": ""}])
async def test_update_channel_cannot_clear_required_fields(monkeypatch, values):
    with pytest.raises(EditorialError, match="invalid_value"):
        await run_write(monkeypatch, "editorial_catalog_editor", "update_editorial_channel", "demo", 9, values)
    assert FakeOdoo.calls == []


@pytest.mark.asyncio
async def test_channel_odoo_errors_keep_message_and_code(monkeypatch):
    tools, token = setup_write_tools(monkeypatch, "editorial_catalog_editor")
    try:
        FakeOdoo.failure = OdooUserError("Record does not exist", "odoo.exceptions.MissingError")
        with pytest.raises(EditorialError) as caught:
            await tools["update_editorial_channel"]("demo", 9, {"tone": "Plain"}, ctx=None)
        assert caught.value.code == "not_found"
        FakeOdoo.failure = OdooUserError("Demo rule failed", "odoo.exceptions.ValidationError")
        with pytest.raises(EditorialError) as caught:
            await tools["create_editorial_channel"]("demo", {"name": "A", "platform": "other"}, ctx=None)
        assert caught.value.code == "odoo_user_error" and "Demo rule failed" in str(caught.value)
        failure = OdooApiError("Could not call Odoo method editorial.channel.write")
        FakeOdoo.failure = failure
        with pytest.raises(OdooApiError) as raised:
            await tools["update_editorial_channel"]("demo", 9, {"tone": "Plain"}, ctx=None)
        assert raised.value is failure
    finally:
        current_mcp_user.reset(token)


@pytest.mark.asyncio
async def test_create_catalog_items(monkeypatch):
    tools, token = setup_write_tools(monkeypatch, "editorial_catalog_editor")
    try:
        await tools["create_editorial_catalog_item"]("demo", "formats", {
            "name": "Demo format", "min_chars": 10, "max_chars": 300, "needs_image": "yes",
            "needs_hashtags": True}, ctx=None)
        await tools["create_editorial_catalog_item"]("demo", "campaigns", {"name": "Demo campaign"}, ctx=None)
        await tools["create_editorial_catalog_item"]("demo", "brands", {
            "name": "Demo brand", "website": "https://example.com", "partner_id": 11}, ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.created == [
        ("editorial.format", {"name": "Demo format", "min_chars": 10, "max_chars": 300, "needs_image": "yes",
                              "needs_hashtags": True}),
        ("utm.campaign", {"name": "Demo campaign"}),
        ("editorial.brand", {"name": "Demo brand", "website": "https://example.com", "partner_id": 11}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", ["stages", "languages", "channels", "made_up", None])
async def test_catalog_key_is_validated_before_any_call(monkeypatch, catalog):
    with pytest.raises(EditorialError) as caught:
        await run_write(monkeypatch, "editorial_catalog_editor", "create_editorial_catalog_item", "demo",
                        catalog, {"name": "Demo"})
    assert caught.value.code == "invalid_value"
    assert FakeOdoo.searches == [] and FakeOdoo.created == []


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog,values,code", [
    ("campaigns", {"name": "Demo", "title": "Other"}, "unknown_field"),
    ("brands", {"name": "Demo", "logo": "aGVsbG8="}, "unknown_field"),
    ("formats", {"name": "Demo", "active": False}, "unknown_field"),
    ("formats", {"min_chars": 10}, "invalid_value"),
    ("formats", {"name": "Demo", "max_chars": "300"}, "invalid_value"),
    ("brands", {"name": "Demo", "identity_manual_url": "javascript:alert(1)"}, "invalid_url"),
    ("subjects", {"name": "Demo", "url": "/relative/path"}, "invalid_url"),
    ("subjects", {"name": "Demo", "brand_id": 99}, "invalid_relation"),
    ("brands", {"name": "Demo", "partner_id": 12}, "invalid_relation"),
])
async def test_create_catalog_item_rejects_invalid_values(monkeypatch, catalog, values, code):
    with pytest.raises(EditorialError) as caught:
        await run_write(monkeypatch, "editorial_catalog_editor", "create_editorial_catalog_item", "demo",
                        catalog, values)
    assert caught.value.code == code
    assert FakeOdoo.created == []


@pytest.mark.asyncio
async def test_update_catalog_item(monkeypatch):
    await run_write(monkeypatch, "editorial_catalog_editor", "update_editorial_catalog_item", "demo",
                    "subjects", 7, {"url": "https://example.com/buy", "brand_id": 8})
    assert FakeOdoo.calls == [("editorial.subject", "write", {
        "ids": [7], "vals": {"url": "https://example.com/buy", "brand_id": 8}})]
    with pytest.raises(EditorialError, match="invalid_value"):
        await run_write(monkeypatch, "editorial_catalog_editor", "update_editorial_catalog_item", "demo",
                        "subjects", 0, {"name": "Demo"})
    with pytest.raises(EditorialError, match="invalid_value"):
        await run_write(monkeypatch, "editorial_catalog_editor", "update_editorial_catalog_item", "demo",
                        "subjects", 7, {"name": None})


@pytest.mark.asyncio
async def test_create_reference_for_publication_and_variant(monkeypatch):
    result = await run_write(monkeypatch, "editorial_editor", "create_editorial_reference", "demo", 1,
                             "https://example.com/draft", "draft", variant_id=2, name="Demo draft")
    assert FakeOdoo.created == [("editorial.reference", {
        "publication_id": 1, "url": "https://example.com/draft", "role": "draft", "name": "Demo draft",
        "variant_id": 2})]
    assert result["id"] == 50
    await run_write(monkeypatch, "editorial_editor", "create_editorial_reference", "demo", 1,
                    "https://example.com/image.png", "media", kind="image")
    assert FakeOdoo.created == [("editorial.reference", {
        "publication_id": 1, "url": "https://example.com/image.png", "role": "media", "kind": "image"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("args,kwargs,code", [
    ((1, "https://example.com/a", "source"), {"variant_id": 3}, "invalid_relation"),
    ((1, "https://example.com/a", "source"), {"variant_id": 99}, "invalid_relation"),
    ((99, "https://example.com/a", "source"), {}, "invalid_relation"),
    ((1, "file:///tmp/a", "source"), {}, "invalid_url"),
    ((1, "drive/folder", "source"), {}, "invalid_url"),
    ((1, "https://example.com/a", "attachment"), {}, "invalid_selection"),
    ((1, "https://example.com/a", None), {}, "invalid_value"),
    ((1, "https://example.com/a", "media"), {"kind": "spreadsheet"}, "invalid_selection"),
    ((1, "https://example.com/a", "source"), {"name": " "}, "invalid_value"),
])
async def test_create_reference_rejects_invalid_input(monkeypatch, args, kwargs, code):
    with pytest.raises(EditorialError) as caught:
        await run_write(monkeypatch, "editorial_editor", "create_editorial_reference", "demo", *args, **kwargs)
    assert caught.value.code == code
    assert FakeOdoo.created == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,active", [("archive_editorial_publication", False),
                                         ("unarchive_editorial_publication", True)])
async def test_archive_and_unarchive_publication(monkeypatch, tool, active):
    tools, token = setup_write_tools(monkeypatch, "editorial_editor")
    FakeOdoo.meta_overrides["editorial.publication"] = {"name": {"type": "char"}, "active": {"type": "boolean"}}
    try:
        result = await tools[tool]("demo", 1, ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.calls == [("editorial.publication", "write", {"ids": [1], "vals": {"active": active}})]
    assert result["id"] == 1
    assert FakeOdoo.reads[-1] == ("editorial.publication", 1, ["id", "active"])


@pytest.mark.asyncio
async def test_archive_publication_without_active_field(monkeypatch):
    tools, token = setup_write_tools(monkeypatch, "editorial_editor")
    FakeOdoo.meta_overrides["editorial.publication"] = {"name": {"type": "char"}}
    try:
        with pytest.raises(EditorialError, match="field_unavailable"):
            await tools["archive_editorial_publication"]("demo", 1, ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.calls == []


@pytest.mark.asyncio
async def test_list_options_details_adds_editable_fields(monkeypatch):
    tools, token = setup_write_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.meta_overrides["editorial.format"] = {**FORMAT_META, "writing_guidelines": {"type": "text"}}
    try:
        await tools["list_editorial_options"]("demo", ctx=None, catalog="formats", details=True)
        await tools["list_editorial_options"]("demo", ctx=None, catalog="channels", details=True)
        await tools["list_editorial_options"]("demo", ctx=None, catalog="formats")
        with pytest.raises(EditorialError, match="invalid_value"):
            await tools["list_editorial_options"]("demo", ctx=None, details="yes")
    finally:
        current_mcp_user.reset(token)
    fields = {model: [] for model in ("editorial.format", "editorial.channel")}
    for model, _, wanted, _ in FakeOdoo.searches:
        if model in fields: fields[model].append(wanted)
    assert {"min_chars", "max_chars", "needs_hashtags", "writing_guidelines"} <= set(fields["editorial.format"][0])
    assert "hashtag_max" not in fields["editorial.format"][0]       # the database has no such field
    assert {"tone", "url", "lang_ids"} <= set(fields["editorial.channel"][0])
    assert fields["editorial.format"][1] == ["id", "name"]


@pytest.mark.asyncio
async def test_get_publication_returns_references(monkeypatch):
    tools, token = setup_write_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.publication_variants = {1: []}
    try:
        row = await tools["get_editorial_publication"]("demo", 1, ctx=None)
    finally:
        current_mcp_user.reset(token)
    ref_search = [s for s in FakeOdoo.searches if s[0] == "editorial.reference"]
    assert ref_search and ref_search[0][1] == [["publication_id", "=", 1]]
    assert "notes" in ref_search[0][2] and "url" in ref_search[0][2]
    assert row["references"] == [] and row["references_truncated"] is False


@pytest.mark.asyncio
async def test_create_reference_with_notes(monkeypatch):
    await run_write(monkeypatch, "editorial_editor", "create_editorial_reference", "demo", 1,
                    "https://example.com/doc", "draft", notes="Demo warning")
    assert FakeOdoo.created == [("editorial.reference", {
        "publication_id": 1, "url": "https://example.com/doc", "role": "draft", "notes": "Demo warning"})]
    with pytest.raises(EditorialError, match="invalid_value"):
        await run_write(monkeypatch, "editorial_editor", "create_editorial_reference", "demo", 1,
                        "https://example.com/doc", "draft", notes=5)


@pytest.mark.asyncio
async def test_list_options_include_archived_uses_active_test_only_where_possible(monkeypatch):
    tools, token = setup_write_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.meta_overrides["editorial.stage"] = {"name": {"type": "char"}}
    try:
        archived = await tools["list_editorial_options"]("demo", ctx=None, include_archived=True)
        FakeOdoo.searches = []; FakeOdoo.contexts = []
        current = await tools["list_editorial_options"]("demo", ctx=None)
        with pytest.raises(EditorialError, match="invalid_value"):
            await tools["list_editorial_options"]("demo", ctx=None, include_archived="yes")
    finally:
        current_mcp_user.reset(token)
    assert set(archived) == set(current)
    assert all(context is None for _, context in FakeOdoo.contexts)
    assert all("active" not in fields for _, _, fields, _ in FakeOdoo.searches)


@pytest.mark.asyncio
async def test_list_options_include_archived_context_per_model(monkeypatch):
    tools, token = setup_write_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.meta_overrides["editorial.stage"] = {"name": {"type": "char"}}
    try:
        await tools["list_editorial_options"]("demo", ctx=None, include_archived=True)
    finally:
        current_mcp_user.reset(token)
    contexts = dict(FakeOdoo.contexts)
    fields = {model: f for model, _, f, _ in FakeOdoo.searches}
    for model in ("editorial.channel", "editorial.format", "editorial.brand", "editorial.subject"):
        assert contexts[model] == {"active_test": False}, model
        assert "active" in fields[model], model
    assert contexts["editorial.stage"] is None and "active" not in fields["editorial.stage"]
    assert contexts["res.lang"] is None and "active" not in fields["res.lang"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["editorial.channel", "editorial.format", "editorial.reference"])
async def test_user_errors_of_every_editorial_model_keep_their_message(model):
    api = _api_with_error(422, "odoo.exceptions.ValidationError", "Minimum is above maximum")
    with pytest.raises(OdooUserError, match="Minimum is above maximum"):
        await api.call(model, "create", {"vals_list": [{}]})
    await api.client.aclose()


@pytest.mark.asyncio
async def test_get_variant_reads_in_the_requested_language(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_viewer")
    try:
        await tools["get_editorial_variant"]("demo", 2, ctx=None, lang="en_US")
        await tools["get_editorial_variant"]("demo", 2, ctx=None)
        with pytest.raises(EditorialError, match="invalid_language"):
            await tools["get_editorial_variant"]("demo", 2, ctx=None, lang="")
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.read_contexts == [{"lang": "en_US"}, None]


@pytest.mark.asyncio
async def test_mark_uploaded_stores_the_external_post_id(monkeypatch):
    tools, token = setup_tools(monkeypatch, "editorial_publisher")
    try:
        with pytest.raises(ValueError, match="exactly one variant"):
            await tools["mark_editorial_variant_uploaded"]("demo", [2, 3], ctx=None, external_post_id="demo-7")
        with pytest.raises(ValueError, match="non-empty text"):
            await tools["mark_editorial_variant_uploaded"]("demo", [2], ctx=None, external_post_id=" ")
        assert FakeOdoo.calls == []
        result = await tools["mark_editorial_variant_uploaded"]("demo", [2], ctx=None, external_post_id=" demo-7 ")
    finally:
        current_mcp_user.reset(token)
    assert FakeOdoo.calls[-2:] == [("editorial.variant", "action_mark_uploaded", {"ids": [2]}),
                                   ("editorial.variant", "write", {"ids": [2], "vals": {"external_post_id": "demo-7"}})]
    assert result["variants"][0]["external_post_id"] == "demo-7"


PLAN_CHANNEL_META = {"name": {"type": "char"}, "platform": {"type": "selection"}, "sequence": {"type": "integer"},
                     "slot_ids": {"type": "one2many", "relation": "editorial.channel.slot"},
                     "auto_plan": {"type": "boolean"}, "plan_tz": {"type": "selection"},
                     "min_gap_days": {"type": "float"}}
SLOT_META = {"channel_id": {"type": "many2one", "relation": "editorial.channel"},
             "weekday": {"type": "selection"}, "hour": {"type": "float"}}


def _plan_rows(monkeypatch):
    original = FakeOdoo.search_read

    async def search_read(self, model, domain, fields, limit, order="id desc", context=None, offset=0):
        rows = {
            "editorial.channel": [
                {"id": 9, "name": "Demo page", "platform": "linkedin", "auto_plan": True,
                 "plan_tz": "Europe/Berlin", "min_gap_days": 2.0},
                {"id": 10, "name": "Demo blog", "platform": "blog", "auto_plan": False, "plan_tz": False,
                 "min_gap_days": 0.0},
            ],
            "editorial.channel.slot": [
                {"id": 1, "channel_id": [9, "Demo page"], "weekday": "2", "hour": 9.0},
                {"id": 2, "channel_id": [9, "Demo page"], "weekday": "4", "hour": 17.5},
                {"id": 3, "channel_id": [9, "Demo page"], "weekday": "5", "hour": 8 + 59.9999 / 60},
            ],
            "editorial.format": [{"id": 3, "name": "Demo post", "takes_slot": True},
                                 {"id": 4, "name": "Demo comment", "takes_slot": False}],
        }
        if model in rows:
            await original(self, model, domain, fields, limit, order, context, offset)
            return [{field: row[field] for field in fields if field in row} for row in rows[model]]
        return await original(self, model, domain, fields, limit, order, context, offset)

    monkeypatch.setattr(FakeOdoo, "search_read", search_read)


@pytest.mark.asyncio
async def test_planning_config_returns_slots_per_channel(monkeypatch):
    tools, token = setup_write_tools(monkeypatch, "editorial_viewer")
    FakeOdoo.meta_overrides.update({"editorial.channel": PLAN_CHANNEL_META, "editorial.channel.slot": SLOT_META,
                                    "editorial.format": {**FORMAT_META, "takes_slot": {"type": "boolean"}}})
    _plan_rows(monkeypatch)
    try:
        result = await tools["get_editorial_planning_config"]("demo", ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert result["supported"] is True
    page, blog = result["channels"]
    assert page["slots"] == [{"weekday": 2, "hour": "09:00"}, {"weekday": 4, "hour": "17:30"},
                             {"weekday": 5, "hour": "09:00"}]
    assert (page["auto_plan"], page["plan_tz"], page["min_gap_days"]) == (True, "Europe/Berlin", 2.0)
    assert blog["slots"] == [] and blog["plan_tz"] is None and blog["auto_plan"] is False
    assert [f["takes_slot"] for f in result["formats"]] == [True, False]
    slot_search = [s for s in FakeOdoo.searches if s[0] == "editorial.channel.slot"][0]
    assert slot_search[1] == [["channel_id", "in", [9, 10]]]
    assert not FakeOdoo.calls and not FakeOdoo.created


@pytest.mark.asyncio
async def test_planning_config_with_older_module_returns_nulls(monkeypatch):
    tools, token = setup_write_tools(monkeypatch, "editorial_viewer")
    _plan_rows(monkeypatch)
    try:
        result = await tools["get_editorial_planning_config"]("demo", ctx=None)
    finally:
        current_mcp_user.reset(token)
    assert result["supported"] is False
    assert all(c["slots"] is None and c["auto_plan"] is None and c["plan_tz"] is None
               and c["min_gap_days"] is None for c in result["channels"])
    assert all(f["takes_slot"] is None for f in result["formats"])
    assert not [s for s in FakeOdoo.searches if s[0] == "editorial.channel.slot"]
    channel_fields = [s[2] for s in FakeOdoo.searches if s[0] == "editorial.channel"][0]
    assert channel_fields == ["id", "name", "platform"]


def test_planning_config_is_a_read_tool_of_every_editorial_role():
    for role, tools in ROLE_TOOLS.items():
        if role.startswith("editorial_"):
            assert "get_editorial_planning_config" in tools, role
