import pytest

from odoo_mcp.activity import ActivityToolError
from odoo_mcp.auth import ROLE_TOOLS, MCPUser
from odoo_mcp.config import OdooInstance
from odoo_mcp.odoo_api import OdooApiError
from odoo_mcp.server import create_server

IR_MODEL = {"crm.lead": 100, "res.partner": 101}

ACTIVITY_TYPE_ROWS = [
    {"id": 1, "name": "Email", "res_model": None},      # global type
    {"id": 2, "name": "Call", "res_model": None},       # global type
    {"id": 3, "name": "WhatsApp", "res_model": "crm.lead"},
    {"id": 4, "name": "Quote", "res_model": "res.partner"},
]


class FakeOdoo:
    """In-memory Odoo with the records each test sets in ``data``."""

    calls: list = []
    data: dict = {}

    _counters: dict = {}

    def __init__(self, instance, company=None, **kwargs):
        self.instance = instance

    async def close(self):
        pass

    async def fields_get(self, model, attributes=None):
        return {}

    def _matches(self, row, domain):
        def parse(i):
            token = domain[i]
            if token in ("&", "|"):
                left, i = parse(i + 1)
                right, i = parse(i)
                return (left and right) if token == "&" else (left or right), i
            return self._leaf(row, token), i + 1
        i, result = 0, True
        while i < len(domain):
            value, i = parse(i)
            result = result and value
        return result

    def _leaf(self, row, cond):
        field, op, value = cond
        if value is False and op in ("=", "!="):
            return (not row.get(field)) == (op == "=")
        if op == "!=" and row.get(field) == value:
            return False
        if op == "in" and row.get(field) not in value:
            return False
        if op == "=" and row.get(field) != value:
            return False
        if op in (">=", "<=", ">", "<"):
            actual = row.get(field)
            if actual is None or not (
                (op == ">=" and actual >= value)
                or (op == "<=" and actual <= value)
                or (op == ">" and actual > value)
                or (op == "<" and actual < value)
            ):
                return False
        return True

    async def search_read(self, model, domain, fields, limit, order="id desc", context=None, offset=0):
        self.context = context or {}
        FakeOdoo.calls.append(("search_read", model, domain, context))
        rows = [r for r in FakeOdoo.data.get(model, []) if self._matches(r, domain)]
        # Odoo hides records whose `active` is False unless active_test is disabled.
        if self.context.get("active_test", True) is not False:
            rows = [r for r in rows if r.get("active", True)]
        if order.startswith("id "):
            rows.sort(key=lambda r: r["id"], reverse=order.startswith("id desc"))
        return [{f: row.get(f) for f in fields} for row in rows[offset:offset + limit]]

    async def read(self, model, record_id, fields, context=None):
        FakeOdoo.calls.append(("read", model, record_id, context))
        for row in FakeOdoo.data.get(model, []):
            if row["id"] == record_id:
                return {f: row.get(f) for f in fields}
        raise OdooApiError(f"No {model} record found with id {record_id}")

    async def create(self, model, values, context=None):
        FakeOdoo.calls.append(("create", model, values, context))
        counter = FakeOdoo._counters.setdefault(model, 899) + 1
        FakeOdoo._counters[model] = counter
        record = dict(values, id=counter, active=True)
        if model == "mail.activity" and values.get("res_model_id") in IR_MODEL.values():
            record["res_model"] = next(m for m, i in IR_MODEL.items() if i == values["res_model_id"])
        FakeOdoo.data.setdefault(model, []).append(record)
        return counter

    async def write(self, model, record_id, values, context=None):
        FakeOdoo.calls.append(("write", model, record_id, values, context))
        for row in FakeOdoo.data.get(model, []):
            if row["id"] == record_id:
                for key, value in values.items():
                    row[key] = value
                return True
        raise OdooApiError(f"No {model} record found with id {record_id}")

    async def call(self, model, method, payload):
        FakeOdoo.calls.append(("call", model, method, payload))
        if method == "action_feedback":
            aid = payload["ids"][0]
            for row in FakeOdoo.data.get(model, []):
                if row["id"] == aid:
                    row["active"] = False
                    break
            return 5000
        raise AssertionError(f"unsupported {model}.{method}")


@pytest.fixture
def odoo(monkeypatch):
    FakeOdoo.calls = []
    FakeOdoo._counters = {}
    FakeOdoo.data = {
        "ir.model": [{"id": value, "model": key} for key, value in IR_MODEL.items()],
        "mail.activity.type": list(ACTIVITY_TYPE_ROWS),
        "res.users": [{"id": 5, "name": "Admin"}, {"id": 6, "name": "Sales"}],
        "crm.lead": [{"id": 291, "name": "Carmen Celada"}],
        "mail.activity": [],
    }
    monkeypatch.setattr("odoo_mcp.server.OdooJson2", FakeOdoo)
    return FakeOdoo


def tools_for(role="activity_editor"):
    server = create_server({"demo": OdooInstance("demo", "https://odoo.example.test")})
    tools = {tool.name: tool.fn for tool in server._tool_manager.list_tools()}
    user = MCPUser(role, "digest", frozenset({role}), frozenset({"demo"}))
    return tools, user


async def call(tool, role="activity_editor", **kwargs):
    from odoo_mcp.auth import current_mcp_user
    tools, user = tools_for(role)
    token = current_mcp_user.set(user)
    try:
        return await tools[tool](instance="demo", ctx=None, **kwargs)
    finally:
        current_mcp_user.reset(token)


def creates(model):
    return [c for c in FakeOdoo.calls if c[0] == "create" and c[1] == model]


def calls(method):
    return [c for c in FakeOdoo.calls if c[0] == method]


@pytest.mark.asyncio
async def test_list_activity_types_includes_global_and_model_types(odoo):
    res = await call("list_activity_types", model="crm.lead")
    assert {(r["id"], r["name"]) for r in res} == {(1, "Email"), (2, "Call"), (3, "WhatsApp")}
    assert all(r["name"] != "Quote" for r in res)


@pytest.mark.asyncio
async def test_list_activity_types_rejects_unknown_model(odoo):
    with pytest.raises(ActivityToolError, match="Unknown"):
        await call("list_activity_types", model="bogus.model")


@pytest.mark.asyncio
async def test_create_activity_writes_res_model_id_res_id_and_type(odoo):
    result = await call("create_activity", model="crm.lead", record_id=291,
                        activity_type_id="WhatsApp", date_deadline="2026-06-15",
                        summary="Follow up", note="From the description")
    assert result["id"] and result["res_model"] == "crm.lead" and result["res_id"] == 291
    create = creates("mail.activity")[0]
    assert create[2] == {
        "res_model_id": 100,
        "res_id": 291,
        "activity_type_id": 3,
        "date_deadline": "2026-06-15",
        "summary": "Follow up",
        "note": "From the description",
    }
    assert create[3] is None


@pytest.mark.asyncio
async def test_create_activity_accepts_type_by_id(odoo):
    result = await call("create_activity", record_id=291, activity_type_id=3)
    assert result["activity_type_id"] == 3


@pytest.mark.asyncio
async def test_create_activity_rejects_unknown_type_without_writing(odoo):
    with pytest.raises(ActivityToolError, match="not found"):
        await call("create_activity", record_id=291, activity_type_id="Webinar")
    assert creates("mail.activity") == []


@pytest.mark.asyncio
async def test_create_activity_rejects_type_for_other_model(odoo):
    with pytest.raises(ActivityToolError, match="does not apply"):
        await call("create_activity", record_id=291, activity_type_id=4)
    assert creates("mail.activity") == []


@pytest.mark.asyncio
async def test_create_activity_requires_record_and_type(odoo):
    with pytest.raises(ActivityToolError, match="record_id is required"):
        await call("create_activity", activity_type_id=3)
    with pytest.raises(ActivityToolError, match="activity_type_id is required"):
        await call("create_activity", record_id=291)


@pytest.mark.asyncio
async def test_create_activity_validates_target_record_exists(odoo):
    with pytest.raises(ActivityToolError, match="does not exist"):
        await call("create_activity", record_id=999, activity_type_id=3)
    assert creates("mail.activity") == []


@pytest.mark.asyncio
async def test_create_activity_defaults_date_only_when_given(odoo):
    await call("create_activity", record_id=291, activity_type_id=3)
    assert "date_deadline" not in creates("mail.activity")[0][2]
    await call("create_activity", record_id=291, activity_type_id=3, date_deadline="2026-01-01")
    assert creates("mail.activity")[1][2]["date_deadline"] == "2026-01-01"


@pytest.mark.asyncio
async def test_create_activity_rejects_bad_date(odoo):
    with pytest.raises(ActivityToolError, match="YYYY-MM-DD"):
        await call("create_activity", record_id=291, activity_type_id=3, date_deadline="15/06/2026")


@pytest.mark.asyncio
async def test_create_activity_validates_assignee(odoo):
    result = await call("create_activity", record_id=291, activity_type_id=3, user_id=6)
    assert creates("mail.activity")[0][2]["user_id"] == 6
    before = len(creates("mail.activity"))
    with pytest.raises(ActivityToolError, match="does not exist"):
        await call("create_activity", record_id=291, activity_type_id=3, user_id=42)
    assert len(creates("mail.activity")) == before


@pytest.mark.asyncio
async def test_search_activities_by_record_enriches_names(odoo):
    await call("create_activity", record_id=291, activity_type_id=3,
               date_deadline="2026-06-15", summary="WhatsApp 1", user_id=5)
    await call("create_activity", record_id=291, activity_type_id=1,
               date_deadline="2026-06-16", summary="Email 2", user_id=6)
    res = await call("search_activities", model="crm.lead", record_id=291)
    assert {r["summary"]: r for r in res}  # non-empty
    whatsapp = next(r for r in res if r["summary"] == "WhatsApp 1")
    assert whatsapp["activity_type"] == "WhatsApp" and whatsapp["user"] == "Admin"
    email = next(r for r in res if r["summary"] == "Email 2")
    assert email["activity_type"] == "Email" and email["user"] == "Sales"
    assert all(r["active"] for r in res)


@pytest.mark.asyncio
async def test_search_activities_by_type_and_date_range(odoo):
    await call("create_activity", record_id=291, activity_type_id=3, date_deadline="2026-03-10")
    await call("create_activity", record_id=291, activity_type_id=3, date_deadline="2026-07-10")
    res = await call("search_activities", activity_type_id="WhatsApp",
                     date_from="2026-01-01", date_to="2026-04-30")
    assert len(res) == 1 and res[0]["date_deadline"] == "2026-03-10"


@pytest.mark.asyncio
async def test_search_activities_excludes_archived(odoo):
    created = await call("create_activity", record_id=291, activity_type_id=3)
    await call("mark_activity_done", activity_id=created["id"])
    res = await call("search_activities", model="crm.lead", record_id=291)
    assert res == []


@pytest.mark.asyncio
async def test_search_activities_requires_record_or_type(odoo):
    with pytest.raises(ActivityToolError, match="Provide either"):
        await call("search_activities")


@pytest.mark.asyncio
async def test_update_activity_changes_open_fields(odoo):
    created = await call("create_activity", record_id=291, activity_type_id=3,
                         date_deadline="2026-06-15", summary="Old")
    aid = created["id"]
    res = await call("update_activity", activity_id=aid, date_deadline="2026-08-01",
                     summary="New", note="Changed", user_id=6, activity_type_id=1)
    assert res["updated"] == aid and res["date_deadline"] == "2026-08-01"
    row = next(r for r in FakeOdoo.data["mail.activity"] if r["id"] == aid)
    assert row["summary"] == "New" and row["note"] == "Changed" and row["user_id"] == 6
    assert row["activity_type_id"] == 1 and row["active"] is True


@pytest.mark.asyncio
async def test_update_activity_rejects_archived(odoo):
    created = await call("create_activity", record_id=291, activity_type_id=3)
    await call("mark_activity_done", activity_id=created["id"])
    with pytest.raises(ActivityToolError, match="archived/done"):
        await call("update_activity", activity_id=created["id"], summary="X")


@pytest.mark.asyncio
async def test_update_activity_requires_a_field(odoo):
    created = await call("create_activity", record_id=291, activity_type_id=3)
    with pytest.raises(ActivityToolError, match="nothing to update"):
        await call("update_activity", activity_id=created["id"])


@pytest.mark.asyncio
async def test_mark_activity_done_calls_action_feedback(odoo):
    created = await call("create_activity", record_id=291, activity_type_id=3)
    res = await call("mark_activity_done", activity_id=created["id"], note="Done by chat")
    assert res == {"done": created["id"]}
    call_call = calls("call")[-1]
    assert call_call[1] == "mail.activity" and call_call[2] == "action_feedback"
    assert call_call[3] == {"ids": [created["id"]], "feedback": "Done by chat"}
    row = next(r for r in FakeOdoo.data["mail.activity"] if r["id"] == created["id"])
    assert row["active"] is False


@pytest.mark.asyncio
async def test_mark_activity_done_without_note(odoo):
    created = await call("create_activity", record_id=291, activity_type_id=3)
    await call("mark_activity_done", activity_id=created["id"])
    assert calls("call")[-1][3] == {"ids": [created["id"]]}


@pytest.mark.asyncio
async def test_mark_activity_done_rejects_missing_activity(odoo):
    with pytest.raises(ActivityToolError, match="does not exist"):
        await call("mark_activity_done", activity_id=777)


def test_activity_roles():
    activity_tools = {"list_activity_types", "search_activities", "create_activity",
                      "update_activity", "mark_activity_done"}
    assert ROLE_TOOLS["activity_editor"] - {"list_companies"} == activity_tools
    assert activity_tools <= ROLE_TOOLS["administrator"]
    # The role is separate: the general viewer does not get activity tools.
    assert not (ROLE_TOOLS["viewer"] & activity_tools)


@pytest.mark.asyncio
async def test_role_guards_writes(odoo):
    with pytest.raises(PermissionError):
        await call("create_activity", role="viewer", record_id=291, activity_type_id=3)
    assert creates("mail.activity") == []
