import pytest

from odoo_mcp.assets import ASSET_FIELDS, ASSET_READONLY_FIELDS, AssetToolError
from odoo_mcp.auth import ROLE_TOOLS, MCPUser, current_mcp_user
from odoo_mcp.config import OdooInstance
from odoo_mcp.server import create_server

SELECTION = [["in_use", "In Use"], ["retired", "Retired"]]

ASSET_META = {
    "sam_asset_code": {"type": "char"},
    "name": {"type": "char"},
    "category_id": {"type": "many2one", "relation": "maintenance.equipment.category"},
    "note": {"type": "html"},
    "url": {"type": "char"},
    "sam_deployment_model": {"type": "selection", "selection": [["saas", "SaaS"]]},
    "sam_sourcing": {"type": "selection", "selection": [["purchased", "Purchased"]]},
    "owner_user_id": {"type": "many2one", "relation": "res.users"},
    "sam_owner_partner_id": {"type": "many2one", "relation": "res.partner"},
    "technician_user_id": {"type": "many2one", "relation": "res.users"},
    "partner_id": {"type": "many2one", "relation": "res.partner"},
    "sam_processor_id": {"type": "many2one", "relation": "res.partner"},
    "sam_last_review_date": {"type": "date"},
    "sam_next_review_date": {"type": "date"},
    "sam_classification": {"type": "selection", "selection": [["internal", "Internal"]]},
    "sam_access_method": {"type": "selection", "selection": [["sso", "SSO"]]},
    "sam_credentials_location": {"type": "char"},
    "sam_mfa": {"type": "selection", "selection": [["yes", "Yes"]]},
    "sam_risk_level": {"type": "selection", "selection": [["low", "Low"]]},
    "sam_lifecycle_state": {"type": "selection", "selection": SELECTION, "string": "Lifecycle"},
    "sam_personal_data_category_ids": {"type": "many2many", "relation": "xopgi.sam.personal.data.category"},
    "sam_legal_basis": {"type": "selection", "selection": [["contract", "Contract"]]},
    "sam_data_location": {"type": "selection", "selection": [["eu", "EU"]]},
    "sam_retention_period": {"type": "char"},
    "sam_expiry_action": {"type": "text"},
    "sam_asset_type": {"type": "selection", "readonly": True, "selection": []},
    # Part A: maintenance fields
    "sam_expiry_date": {"type": "date", "tracking": True},
    "warranty_date": {"type": "date"},
    "effective_date": {"type": "date"},
    "assign_date": {"type": "date"},
    "scrap_date": {"type": "date"},
    "cost": {"type": "float"},
    "partner_ref": {"type": "char"},
    "model": {"type": "char"},
    "serial_no": {"type": "char"},
    "maintenance_team_id": {"type": "many2one", "relation": "maintenance.team"},
    "technology_type_id": {"type": "many2one", "relation": "xopgi.sam.technology.type"},
    "implementation_type_id": {"type": "many2one", "relation": "xopgi.sam.implementation.type"},
    "sam_ai_risk_category": {"type": "selection", "selection": [["low", "Low"], ["high", "High"]]},
    "sam_ai_role": {"type": "selection", "selection": [["provider", "Provider"], ["consumer", "Consumer"]]},
    # recurring cost of the contract (xopgi_sam 19.0, models/contract.py)
    "sam_recurring": {"type": "boolean", "string": "Recurring Cost"},
    "sam_license_model": {"type": "selection", "string": "License Model", "selection": [
        ["flat", "Flat fee"], ["per_seat", "Per seat"], ["usage", "Usage-based"]]},
    "sam_billing_cycle": {"type": "selection", "string": "Billing Cycle", "selection": [
        ["monthly", "Monthly"], ["quarterly", "Quarterly"], ["semiannual", "Every 6 months"],
        ["annual", "Annual"]]},
    "sam_flat_cost": {"type": "monetary"},
    "sam_purchased_seats": {"type": "integer"},
    "sam_seat_unit_cost": {"type": "monetary"},
    "sam_estimated_usage_qty": {"type": "float"},
    "sam_usage_uom": {"type": "char"},
    "sam_usage_unit_cost": {"type": "monetary"},
    "sam_notice_period_days": {"type": "integer"},
    "sam_auto_renew": {"type": "boolean", "string": "Auto-Renewal"},
    "sam_cycle_cost": {"type": "monetary", "readonly": True},
    "sam_cancellation_deadline": {"type": "date", "readonly": True},
    "sam_currency_id": {"type": "many2one", "relation": "res.currency", "readonly": True},
    # hr_maintenance owner (present only when that module is installed)
    "equipment_assign_to": {"type": "selection",
                            "selection": [["user", "User"], ["employee", "Employee"], ["department", "Department"]]},
    "employee_id": {"type": "many2one", "relation": "hr.employee"},
    "department_id": {"type": "many2one", "relation": "hr.department"},
}
CATEGORY_META = {
    "name": {"type": "char", "translate": True},
    "sam_asset_type": {"type": "selection", "selection": [["cloud_service", "Cloud service"]], "string": "Asset Type"},
    "note": {"type": "html"},
    "sam_default_classification": {"type": "selection", "selection": [["internal", "Internal"]]},
    "sam_review_interval_months": {"type": "integer"},
    "sam_default_retention_period": {"type": "char"},
    "sam_default_expiry_action": {"type": "text"},
    "sam_normative_reference": {"type": "char"},
}
# Real Odoo 19 metadata of maintenance.request (fields_get on a 19.0 database): no `active`
# field (it archives with `archive`), request_date is a date, repeat_interval an integer.
REQUEST_META = {
    "name": {"type": "char"}, "equipment_id": {"type": "many2one", "relation": "maintenance.equipment"},
    "description": {"type": "html"}, "request_date": {"type": "date"},
    "maintenance_type": {"type": "selection", "selection": [["corrective", "Corrective"], ["preventive", "Preventive"]]},
    "priority": {"type": "selection", "selection": [["0", "Very Low"], ["1", "Low"], ["2", "Normal"], ["3", "High"]]},
    "schedule_date": {"type": "datetime"}, "schedule_end": {"type": "datetime"},
    "user_id": {"type": "many2one", "relation": "res.users"},
    "maintenance_team_id": {"type": "many2one", "relation": "maintenance.team"},
    "recurring_maintenance": {"type": "boolean"},
    "repeat_interval": {"type": "integer"},
    "repeat_unit": {"type": "selection", "selection": [["day", "Days"], ["week", "Weeks"], ["month", "Months"], ["year", "Years"]]},
    "repeat_type": {"type": "selection", "selection": [["forever", "Forever"], ["until", "Until"]]},
    "repeat_until": {"type": "date"}, "employee_id": {"type": "many2one", "relation": "hr.employee"},
    "stage_id": {"type": "many2one", "relation": "maintenance.stage"},
    "kanban_state": {"type": "selection", "selection": [["normal", "In Progress"], ["blocked", "Blocked"], ["done", "Ready for next stage"]]},
    "done": {"type": "boolean", "readonly": True}, "close_date": {"type": "date"},
    "duration": {"type": "float", "readonly": True},
    "is_software_asset": {"type": "boolean"}, "archive": {"type": "boolean"},
}
STAGE_META = {
    "name": {"type": "char"}, "sequence": {"type": "integer"},
    "done": {"type": "boolean"}, "fold": {"type": "boolean"},
}
MAINTENANCE_TEAM_META = {"name": {"type": "char"}}
HR_EMPLOYEE_META = {"name": {"type": "char"}, "user_id": {"type": "many2one", "relation": "res.users"}}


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
        return {
            "maintenance.equipment": ASSET_META,
            "maintenance.equipment.category": CATEGORY_META,
            "maintenance.request": REQUEST_META,
            "maintenance.stage": STAGE_META,
            "maintenance.team": MAINTENANCE_TEAM_META,
            "hr.employee": HR_EMPLOYEE_META,
        }[model]

    def _matches(self, model, row, domain):
        """Evaluate an Odoo prefix domain ('&', '|' and implicit AND)."""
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
        for cond in [cond]:
            field, op, value = cond
            if value is False and op in ("=", "!="):
                # An unset field reads as False in Odoo.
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
            if op == "ilike":
                actual = row.get(field)
                if not actual or value.lower() not in str(actual).lower():
                    return False
            if op == "=ilike":
                lang = self.context.get("lang", "en_US")
                names = row.get("names", {})
                if names.get(lang, names.get("en_US", "")).lower() != value.replace("\\", "").lower():
                    return False
        return True

    async def search_read(self, model, domain, fields, limit, order="id desc", context=None, offset=0):
        self.context = context or {}
        FakeOdoo.calls.append(("search_read", model, domain, context))
        rows = [r for r in FakeOdoo.data.get(model, []) if self._matches(model, r, domain)]
        if order.startswith("id "):
            rows.sort(key=lambda r: r["id"], reverse=order.startswith("id desc"))
        lang = self.context.get("lang", "en_US")
        out = []
        for row in rows[offset:offset + limit]:
            item = {f: row.get(f) for f in fields}
            if "names" in row and "name" in fields:
                item["name"] = row["names"].get(lang, row["names"]["en_US"])
            out.append(item)
        return out

    async def read(self, model, record_id, fields, context=None):
        FakeOdoo.calls.append(("read", model, record_id, context))
        for row in FakeOdoo.data.get(model, []):
            if row["id"] == record_id:
                return {f: row.get(f) for f in fields}
        raise AssertionError(f"missing {model} {record_id}")

    async def create(self, model, values, context=None):
        FakeOdoo.calls.append(("create", model, values, context))
        counter = FakeOdoo._counters.setdefault(model, 899) + 1
        FakeOdoo._counters[model] = counter
        record = dict(values, id=counter)
        if model == "maintenance.request":
            record.setdefault("archive", False)
            record.setdefault("stage_id", 100)
        if model == "maintenance.equipment" and "sam_asset_code" not in values:
            record["sam_asset_code"] = "AST-001"
        FakeOdoo.data.setdefault(model, []).append(record)
        return counter

    async def write(self, model, record_id, values, context=None):
        FakeOdoo.calls.append(("write", model, record_id, values, context))
        for row in FakeOdoo.data.get(model, []):
            if row["id"] == record_id:
                if model == "maintenance.request" and "stage_id" in values:
                    # As Odoo 19: reset kanban_state, create the next preventive recurring
                    # request before closing, set/clear close_date by the stage's done flag.
                    stage = next(s for s in FakeOdoo.data["maintenance.stage"] if s["id"] == values["stage_id"])
                    values = dict(values)
                    values.setdefault("kanban_state", "normal")
                    if stage["done"] and row.get("maintenance_type") == "preventive" and row.get("recurring_maintenance"):
                        counter = FakeOdoo._counters.setdefault(model, 899) + 1
                        FakeOdoo._counters[model] = counter
                        FakeOdoo.data[model].append(dict(row, id=counter, stage_id=100, done=False, close_date=False))
                    row["done"] = stage["done"]
                    row["close_date"] = "2026-12-02" if stage["done"] else False
                for key, value in values.items():
                    row[key] = value
                return True
        raise AssertionError(f"missing {model} {record_id}")

    async def update_field_translations(self, model, record_id, field, translations, source_lang=None):
        FakeOdoo.calls.append(("translate", model, record_id, field, translations))
        return True


@pytest.fixture
def odoo(monkeypatch):
    FakeOdoo.calls = []
    FakeOdoo._counters = {}
    FakeOdoo.data = {
        "maintenance.equipment": [
            {"id": 1, "is_software_asset": True, "active": True, "name": "Vault"},
            {"id": 2, "is_software_asset": False, "active": True, "name": "Printer"},
        ],
        "maintenance.equipment.category": [
            {"id": 10, "sam_is_software_category": True, "names": {"en_US": "Cloud services", "es_ES": "Servicios en la nube"}},
            {"id": 11, "sam_is_software_category": False, "names": {"en_US": "Machines"}},
        ],
        "res.users": [{"id": 5, "share": False, "name": "Admin"}, {"id": 6, "share": True, "name": "Portal"}],
        "res.partner": [{"id": 7, "name": "Vendor"}],
        "xopgi.sam.personal.data.category": [{"id": 3, "name": "Contact data"}],
        "res.lang": [{"id": 1, "code": "es_ES"}],
        "maintenance.team": [{"id": 1, "name": "IT Support"}],
        "hr.employee": [{"id": 50, "name": "Alice", "user_id": 5}],
        "maintenance.stage": [
            {"id": 100, "name": "To Do", "sequence": 1, "done": False, "fold": True},
            {"id": 101, "name": "Done", "sequence": 2, "done": True, "fold": False},
        ],
        "maintenance.request": [],
        "xopgi.sam.technology.type": [{"id": 1, "name": "Cloud"}],
        "xopgi.sam.implementation.type": [{"id": 1, "name": "SaaS"}],
    }
    monkeypatch.setattr("odoo_mcp.server.OdooJson2", FakeOdoo)
    return FakeOdoo


def tools_for(role="asset_editor"):
    server = create_server({"demo": OdooInstance("demo", "https://odoo.example.test")})
    tools = {tool.name: tool.fn for tool in server._tool_manager.list_tools()}
    user = MCPUser(role, "digest", frozenset({role}), frozenset({"demo"}))
    return tools, user


async def call(tool, role="asset_editor", **kwargs):
    tools, user = tools_for(role)
    token = current_mcp_user.set(user)
    try:
        return await tools[tool](instance="demo", ctx=None, **kwargs)
    finally:
        current_mcp_user.reset(token)


def writes(model=None):
    return [c for c in FakeOdoo.calls if c[0] in {"create", "write", "translate"} and (model is None or c[1] == model)]


@pytest.mark.asyncio
async def test_create_asset_converts_allowed_values_and_sets_software_flag(odoo):
    result = await call("create_information_asset", values={
        "name": " Vault ", "category_id": 10, "owner_user_id": 5, "partner_id": 7,
        "sam_lifecycle_state": "in_use", "sam_personal_data_category_ids": [3],
        "sam_last_review_date": "2026-01-15", "sam_credentials_location": None,
    })
    create = writes()[0]
    assert create[1] == "maintenance.equipment"
    assert create[2] == {
        "name": "Vault", "category_id": 10, "owner_user_id": 5, "partner_id": 7,
        "sam_lifecycle_state": "in_use", "sam_personal_data_category_ids": [[6, 0, [3]]],
        "sam_last_review_date": "2026-01-15", "sam_credentials_location": False,
        "is_software_asset": True,
    }
    assert create[3] == {"default_is_software_asset": True}
    assert result == {"asset_id": 900, "sam_asset_code": "AST-001", "sam_next_review_date": None}


@pytest.mark.asyncio
async def test_create_asset_rewrites_next_review_date_if_odoo_replaced_it(odoo):
    original_create = FakeOdoo.create

    async def recomputing_create(self, model, values, context=None):
        record_id = await original_create(self, model, values, context)
        FakeOdoo.data[model][-1]["sam_next_review_date"] = "2027-01-15"
        return record_id

    odoo.create = recomputing_create
    try:
        result = await call("create_information_asset",
                            values={"name": "Vault", "sam_next_review_date": "2030-12-31"})
    finally:
        odoo.create = original_create
    assert writes()[-1][:4] == ("write", "maintenance.equipment", 900, {"sam_next_review_date": "2030-12-31"})
    assert result["sam_next_review_date"] == "2030-12-31"


@pytest.mark.parametrize("values, code", [
    ({"name": "X", "is_software_asset": False}, "unknown_field"),
    ({"name": "X", "sam_asset_type": "cloud_service"}, "unknown_field"),
    ({"name": "X", "sam_lifecycle_state": "In Use"}, "invalid_selection"),
    ({"name": "X", "sam_last_review_date": "15/01/2026"}, "invalid_date"),
    ({"name": "X", "category_id": "Cloud services"}, "invalid_value"),
    ({"name": "X", "sam_personal_data_category_ids": 3}, "invalid_value"),
    ({"name": "X", "category_id": 11}, "invalid_relation"),
    ({"name": "X", "owner_user_id": 6}, "invalid_relation"),
    ({"name": "X", "partner_id": 99}, "invalid_relation"),
    ({"category_id": 10}, "invalid_value"),
])
@pytest.mark.asyncio
async def test_create_asset_rejects_invalid_values_before_writing(odoo, values, code):
    with pytest.raises(AssetToolError) as error:
        await call("create_information_asset", values=values)
    assert error.value.code == code
    assert str(error.value).startswith(f"{code}: ")
    assert writes() == []


@pytest.mark.asyncio
async def test_unavailable_field_is_reported(odoo, monkeypatch):
    monkeypatch.delitem(ASSET_META, "sam_mfa")
    with pytest.raises(AssetToolError, match="field_unavailable"):
        await call("create_information_asset", values={"name": "X", "sam_mfa": "yes"})


@pytest.mark.asyncio
async def test_update_and_archive_only_touch_software_assets(odoo):
    for tool, kwargs in (("update_information_asset", {"values": {"name": "Paper"}}),
                         ("get_information_asset", {})):
        with pytest.raises(AssetToolError, match="out_of_scope"):
            await call(tool, asset_id=2, **kwargs)
    with pytest.raises(AssetToolError, match="out_of_scope"):
        await call("archive_information_asset", role="asset_archiver", asset_id=2)
    assert writes() == []

    assert await call("update_information_asset", asset_id=1,
                      values={"sam_personal_data_category_ids": [], "owner_user_id": None}) == {"updated": True}
    assert await call("archive_information_asset", role="asset_archiver", asset_id=1) == {
        "asset_id": 1, "active": False}
    assert [w[2:4] for w in writes()] == [
        (1, {"sam_personal_data_category_ids": [[6, 0, []]], "owner_user_id": False}),
        (1, {"active": False}),
    ]
    assert all(w[4]["default_is_software_asset"] for w in writes())


@pytest.mark.asyncio
async def test_search_assets_always_limits_to_software_assets(odoo):
    await call("search_information_assets", role="asset_viewer", asset_code="AST-001",
               lifecycle_state="in_use", include_archived=True)
    _, model, domain, context = FakeOdoo.calls[-1]
    assert model == "maintenance.equipment"
    assert domain == [["is_software_asset", "=", True], ["sam_asset_code", "=", "AST-001"],
                      ["sam_lifecycle_state", "=", "in_use"]]
    assert context == {"default_is_software_asset": True, "active_test": False}
    with pytest.raises(AssetToolError, match="invalid_selection"):
        await call("search_information_assets", role="asset_viewer", lifecycle_state="bogus")


@pytest.mark.asyncio
async def test_category_search_matches_in_both_languages_and_stays_in_scope(odoo):
    result = await call("search_information_asset_categories", role="asset_viewer",
                        name="servicios EN LA nube", lang="es_ES")
    assert result == [{
        "id": 10, "name": "Cloud services", "sam_asset_type": None, "sam_review_interval_months": None,
        "names": {"en_US": "Cloud services", "es_ES": "Servicios en la nube"},
        "matched_langs": ["es_ES"],
    }]
    name_searches = [c for c in FakeOdoo.calls if c[0] == "search_read" and any(
        cond[1] == "=ilike" for cond in c[2])]
    assert [c[3]["lang"] for c in name_searches] == ["en_US", "es_ES"]
    assert all(["sam_is_software_category", "=", True] in c[2] for c in name_searches)

    assert await call("search_information_asset_categories", role="asset_viewer", name="Machines") == []


@pytest.mark.asyncio
async def test_category_writes_use_the_requested_language(odoo):
    await call("update_information_asset_category", category_id=10, lang="es_ES",
               values={"name": "Servicios cloud", "sam_review_interval_months": 6})
    await call("create_information_asset_category", lang="es_ES", values={"name": "Bóveda"})
    await call("update_information_asset_category", category_id=10, values={"name": "Cloud"})
    assert writes() == [
        ("write", "maintenance.equipment.category", 10, {"sam_review_interval_months": 6}, None),
        ("translate", "maintenance.equipment.category", 10, "name", {"es_ES": "Servicios cloud"}),
        ("create", "maintenance.equipment.category",
         {"name": "Bóveda", "sam_is_software_category": True}, {"lang": "es_ES"}),
        ("translate", "maintenance.equipment.category", 10, "name", {"en_US": "Cloud"}),
    ]
    with pytest.raises(AssetToolError, match="out_of_scope"):
        await call("update_information_asset_category", category_id=11, values={"name": "X"})
    with pytest.raises(AssetToolError, match="invalid_value"):
        await call("update_information_asset_category", category_id=10, lang="de_DE", values={"name": "X"})
    with pytest.raises(AssetToolError, match="unknown_field"):
        await call("update_information_asset_category", category_id=10,
                   values={"sam_is_software_category": False})


@pytest.mark.asyncio
async def test_options_list_selection_values_and_lookups(odoo):
    result = await call("list_information_asset_options", role="asset_viewer")
    assert result["asset_fields"]["sam_lifecycle_state"] == {
        "label": "Lifecycle", "values": [{"value": "in_use", "label": "In Use"},
                                         {"value": "retired", "label": "Retired"}]}
    assert "sam_asset_type" not in result["asset_fields"]
    assert result["category_fields"]["sam_asset_type"]["values"] == [
        {"value": "cloud_service", "label": "Cloud service"}]
    assert result["personal_data_categories"] == [{"id": 3, "name": "Contact data"}]
    assert {"technology_types", "client_platforms"} <= result.keys()


@pytest.mark.asyncio
async def test_user_search_returns_internal_users_only(odoo):
    assert await call("search_information_asset_users", role="asset_viewer") == [{"id": 5, "name": "Admin"}]


READ_TOOLS = {"search_information_assets", "get_information_asset", "search_information_asset_categories",
              "list_information_asset_options", "search_information_asset_users"}
EDIT_TOOLS = {"create_information_asset", "update_information_asset",
              "create_information_asset_category", "update_information_asset_category"}
ARCHIVE_TOOLS = {"archive_information_asset", "unarchive_information_asset"}
EMPLOYEE_TOOL = {"search_information_asset_employees"}
MREAD_TOOLS = {"search_asset_maintenance_requests", "get_asset_maintenance_request",
               "list_maintenance_stages", "list_maintenance_teams"}
MEDIT_TOOLS = {"create_asset_maintenance_request", "update_asset_maintenance_request",
               "set_asset_maintenance_request_stage", "set_asset_maintenance_request_kanban_state"}
MARCHIVE_TOOLS = {"archive_asset_maintenance_request", "unarchive_asset_maintenance_request"}


def test_asset_roles():
    assert ROLE_TOOLS["asset_viewer"] - {"list_companies"} == READ_TOOLS | EMPLOYEE_TOOL | MREAD_TOOLS
    assert ROLE_TOOLS["asset_editor"] - {"list_companies"} == READ_TOOLS | EMPLOYEE_TOOL | EDIT_TOOLS
    assert ROLE_TOOLS["asset_maintenance_editor"] - {"list_companies"} == MREAD_TOOLS | MEDIT_TOOLS
    assert ROLE_TOOLS["asset_maintenance_archiver"] - {"list_companies"} == MARCHIVE_TOOLS
    assert ROLE_TOOLS["asset_archiver"] - {"list_companies"} == ARCHIVE_TOOLS
    all_asset = (READ_TOOLS | EDIT_TOOLS | ARCHIVE_TOOLS | EMPLOYEE_TOOL | MREAD_TOOLS |
                 MEDIT_TOOLS | MARCHIVE_TOOLS)
    assert all_asset <= ROLE_TOOLS["administrator"]
    for role in set(ROLE_TOOLS) - {"asset_viewer", "asset_editor", "asset_archiver",
                                   "asset_maintenance_editor", "asset_maintenance_archiver", "administrator"}:
        assert not ROLE_TOOLS[role] & all_asset, role


@pytest.mark.asyncio
async def test_viewer_cannot_write_assets(odoo):
    with pytest.raises(PermissionError):
        await call("create_information_asset", role="asset_viewer", values={"name": "X"})
    with pytest.raises(PermissionError):
        await call("archive_information_asset", role="asset_editor", asset_id=1)


def test_asset_field_allowlist_matches_task():
    assert len(ASSET_FIELDS) == 53 and "is_software_asset" not in ASSET_FIELDS


@pytest.mark.asyncio
async def test_create_asset_accepts_new_maintenance_fields(odoo):
    result = await call("create_information_asset", values={
        "name": "Server", "category_id": 10, "effective_date": "2026-01-01",
        "sam_expiry_date": "2027-04-30", "warranty_date": "2028-01-01", "scrap_date": None,
        "cost": 1200.5, "serial_no": "SN-1", "model": "X2000", "partner_ref": "V-9",
        "maintenance_team_id": 1, "technology_type_id": 1,
        "sam_ai_risk_category": "high", "sam_ai_role": "provider",
    })
    vals = writes()[0][2]
    assert result["asset_id"]
    assert vals["effective_date"] == "2026-01-01"
    assert vals["sam_expiry_date"] == "2027-04-30"
    assert vals["cost"] == 1200.5
    assert vals["maintenance_team_id"] == 1
    assert vals["sam_ai_role"] == "provider"
    assert writes()[0][3] == {"default_is_software_asset": True}


@pytest.mark.asyncio
async def test_new_field_rejects_bad_datetime_and_float(odoo):
    with pytest.raises(AssetToolError, match="invalid_date"):
        await call("create_information_asset", values={"name": "X", "effective_date": "2026-13-01"})
    with pytest.raises(AssetToolError, match="invalid_value"):
        await call("create_information_asset", values={"name": "X", "cost": -5})


@pytest.mark.asyncio
async def test_owner_user_is_readonly_and_explains_employee(odoo, monkeypatch):
    monkeypatch.setitem(ASSET_META["owner_user_id"], "readonly", True)
    with pytest.raises(AssetToolError, match="hr_maintenance") as exc:
        await call("create_information_asset", values={"name": "X", "owner_user_id": 5})
    assert exc.value.code == "field_unavailable"
    # update path too
    with pytest.raises(AssetToolError, match="hr_maintenance"):
        await call("update_information_asset", asset_id=1, values={"owner_user_id": 5})


@pytest.mark.asyncio
async def test_create_asset_with_employee_owner(odoo):
    result = await call("create_information_asset", values={
        "name": "Server", "category_id": 10, "effective_date": "2026-01-01",
        "equipment_assign_to": "employee", "employee_id": 50,
    })
    vals = writes()[0][2]
    assert vals["equipment_assign_to"] == "employee"
    assert vals["employee_id"] == 50


@pytest.mark.asyncio
async def test_employee_search_returns_id_name_and_user(odoo):
    res = await call("search_information_asset_employees", role="asset_viewer", query="Ali")
    assert res == [{"id": 50, "name": "Alice", "user_id": 5}]
    assert await call("search_information_asset_employees", role="asset_viewer", query="") == [
        {"id": 50, "name": "Alice", "user_id": 5}]
    assert await call("search_information_asset_employees", role="asset_viewer", query="zzz") == []


@pytest.mark.asyncio
async def test_options_includes_maintenance_teams_and_new_selections(odoo):
    res = await call("list_information_asset_options", role="asset_viewer")
    assert res["maintenance_teams"] == [{"id": 1, "name": "IT Support"}]
    assert "sam_ai_role" in res["asset_fields"]
    assert "equipment_assign_to" in res["asset_fields"]
    assert res["asset_fields"]["sam_ai_role"]["values"] == [
        {"value": "provider", "label": "Provider"}, {"value": "consumer", "label": "Consumer"}]
    assert res["asset_fields"]["equipment_assign_to"]["values"] == [
        {"value": "user", "label": "User"}, {"value": "employee", "label": "Employee"},
        {"value": "department", "label": "Department"}]


@pytest.mark.asyncio
async def test_create_request_sets_software_flag_and_requires_name(odoo):
    with pytest.raises(AssetToolError, match="invalid_value"):
        await call("create_asset_maintenance_request", role="asset_maintenance_editor",
                   values={"equipment_id": 1})
    res = await call("create_asset_maintenance_request", role="asset_maintenance_editor",
                     values={"name": "Fix it", "equipment_id": 1, "maintenance_type": "preventive",
                             "recurring_maintenance": True, "repeat_interval": 3,
                             "repeat_unit": "month", "schedule_date": "2026-06-01 09:00:00"})
    create = [c for c in writes() if c[0] == "create" and c[1] == "maintenance.request"][0]
    assert create[2]["is_software_asset"] is True
    assert create[3] == {"default_is_software_asset": True}
    assert create[2]["schedule_date"] == "2026-06-01 09:00:00"
    assert res["request_id"]


@pytest.mark.asyncio
async def test_request_equipment_out_of_scope(odoo):
    with pytest.raises(AssetToolError, match="invalid_relation"):
        await call("create_asset_maintenance_request", role="asset_maintenance_editor",
                   values={"name": "X", "equipment_id": 2})
    assert writes("maintenance.request") == []


async def new_request(**values):
    values = dict({"name": "A", "equipment_id": 1}, **values)
    return (await call("create_asset_maintenance_request", role="asset_maintenance_editor",
                       values=values))["request_id"]


def request_searches():
    return [c for c in FakeOdoo.calls if c[0] == "search_read" and c[1] == "maintenance.request"]


@pytest.mark.asyncio
async def test_search_requests_limited_to_software_and_hides_archived(odoo):
    await new_request()
    archived = await new_request(name="Old")
    FakeOdoo.data["maintenance.request"][-1]["archive"] = True
    res = await call("search_asset_maintenance_requests", role="asset_viewer")
    assert [r["name"] for r in res] == ["A"] and "active" not in res[0] and res[0]["archive"] is False
    domain, context = request_searches()[0][2:]
    assert ["is_software_asset", "=", True] in domain and ["archive", "=", False] in domain
    assert context == {"default_is_software_asset": True}
    res = await call("search_asset_maintenance_requests", role="asset_viewer", include_archived=True)
    assert {r["id"] for r in res} == {900, archived}
    assert ["archive", "=", False] not in request_searches()[-1][2]


@pytest.mark.asyncio
async def test_list_stages_reads_maintenance_stage(odoo):
    stages = await call("list_maintenance_stages", role="asset_viewer")
    assert [s["name"] for s in stages] == ["To Do", "Done"]
    assert [c[1] for c in FakeOdoo.calls if c[0] == "search_read"] == ["maintenance.stage"]


@pytest.mark.asyncio
async def test_date_filter_uses_request_date_only_without_schedule_date(odoo):
    in_range = await new_request(name="scheduled", schedule_date="2026-03-31 18:00:00", request_date="2025-01-01")
    await new_request(name="old schedule", schedule_date="2025-06-01 09:00:00", request_date="2027-03-01")
    unscheduled = await new_request(name="unscheduled", request_date="2026-03-10")
    await new_request(name="late request", request_date="2026-04-01")
    res = await call("search_asset_maintenance_requests", role="asset_viewer",
                     date_from="2026-03-01", date_to="2026-03-31")
    assert {r["id"] for r in res} == {in_range, unscheduled}
    with pytest.raises(AssetToolError, match="invalid_date"):
        await call("search_asset_maintenance_requests", role="asset_viewer", date_from="01/03/2026")


@pytest.mark.asyncio
async def test_float_null_clears_the_field(odoo):
    await call("update_information_asset", asset_id=1, values={"cost": None})
    assert writes()[-1][3] == {"cost": False}


def test_asset_editor_can_find_employees():
    assert "search_information_asset_employees" in ROLE_TOOLS["asset_editor"]


@pytest.mark.asyncio
async def test_get_request_reads_software_only_and_existing_fields(odoo, monkeypatch):
    request_id = await new_request()
    monkeypatch.delitem(REQUEST_META, "employee_id")  # no hr_maintenance
    res = await call("get_asset_maintenance_request", role="asset_viewer", request_id=request_id)
    assert res["name"] == "A" and res["archive"] is False
    assert "employee_id" not in res and "active" not in res
    FakeOdoo.data["maintenance.request"].append({"id": 5, "is_software_asset": False, "name": "Printer"})
    with pytest.raises(AssetToolError, match="out_of_scope"):
        await call("get_asset_maintenance_request", role="asset_viewer", request_id=5)


@pytest.mark.asyncio
async def test_set_stage_reports_the_new_recurring_request_only(odoo):
    current = await new_request(name="Current", maintenance_type="preventive", recurring_maintenance=True,
                                repeat_interval=1, repeat_unit="month", schedule_date="2026-06-01 09:00:00")
    # An older, later-dated request on the same asset must not be reported as the next one.
    await new_request(name="Existing", maintenance_type="preventive", recurring_maintenance=True,
                      schedule_date="2026-09-01 09:00:00")
    FakeOdoo.data["maintenance.request"][current - 900]["kanban_state"] = "blocked"
    stage = await call("set_asset_maintenance_request_stage", role="asset_maintenance_editor",
                       request_id=current, stage_id=101)
    assert stage["done"] is True and stage["close_date"] == "2026-12-02"
    assert stage["kanban_state"] == "normal"
    assert stage["next_request_id"] == 902
    back = await call("set_asset_maintenance_request_stage", role="asset_maintenance_editor",
                      request_id=current, stage_id=100)
    assert back["done"] is False and back["close_date"] is False and back["next_request_id"] is None
    with pytest.raises(AssetToolError, match="invalid_relation"):
        await call("set_asset_maintenance_request_stage", role="asset_maintenance_editor",
                   request_id=current, stage_id=1)


@pytest.mark.asyncio
async def test_set_stage_corrective_request_has_no_next(odoo):
    request_id = await new_request(maintenance_type="corrective")
    await new_request(name="Other")
    stage = await call("set_asset_maintenance_request_stage", role="asset_maintenance_editor",
                       request_id=request_id, stage_id=101)
    assert stage["next_request_id"] is None
    assert not any(c for c in request_searches() if ["id", ">", request_id] in c[2])


@pytest.mark.asyncio
async def test_set_kanban_state(odoo):
    request_id = await new_request()
    res = await call("set_asset_maintenance_request_kanban_state", role="asset_maintenance_editor",
                     request_id=request_id, kanban_state="blocked")
    assert res == {"request_id": request_id, "kanban_state": "blocked"}
    with pytest.raises(AssetToolError, match="invalid_selection"):
        await call("set_asset_maintenance_request_kanban_state", role="asset_maintenance_editor",
                   request_id=request_id, kanban_state="bogus")


@pytest.mark.asyncio
async def test_archive_hides_and_stops_recurrence_unarchive_shows(odoo):
    request_id = await new_request(maintenance_type="preventive", recurring_maintenance=True)
    res = await call("archive_asset_maintenance_request", role="asset_maintenance_archiver", request_id=request_id)
    assert res == {"request_id": request_id, "archive": True}
    assert writes("maintenance.request")[-1][3] == {"archive": True, "recurring_maintenance": False}
    assert await call("search_asset_maintenance_requests", role="asset_viewer") == []
    back = await call("unarchive_asset_maintenance_request", role="asset_maintenance_archiver", request_id=request_id)
    assert back == {"request_id": request_id, "archive": False}
    assert writes("maintenance.request")[-1][3] == {"archive": False}
    assert len(await call("search_asset_maintenance_requests", role="asset_viewer")) == 1


@pytest.mark.asyncio
async def test_maintenance_roles_guard_tools(odoo):
    with pytest.raises(PermissionError):
        await call("create_asset_maintenance_request", role="asset_viewer",
                   values={"name": "A", "equipment_id": 1})
    with pytest.raises(PermissionError):
        await call("archive_asset_maintenance_request", role="asset_maintenance_editor",
                   request_id=1)
    with pytest.raises(AssetToolError, match="invalid_request"):
        await call("get_asset_maintenance_request", role="asset_viewer", request_id=1)


RECURRING_FIELDS = ("sam_recurring", "sam_license_model", "sam_billing_cycle", "sam_flat_cost",
                    "sam_purchased_seats", "sam_seat_unit_cost", "sam_estimated_usage_qty",
                    "sam_usage_uom", "sam_usage_unit_cost", "sam_notice_period_days")


def test_recurring_cost_fields_are_writable_and_results_read_only():
    assert set(RECURRING_FIELDS) <= set(ASSET_FIELDS)
    assert ASSET_READONLY_FIELDS == ("sam_cycle_cost", "sam_cancellation_deadline", "sam_currency_id")
    assert not set(ASSET_READONLY_FIELDS) & set(ASSET_FIELDS)


@pytest.mark.asyncio
async def test_create_asset_with_recurring_cost(odoo):
    await call("create_information_asset", values={
        "name": "Mail suite", "sam_recurring": True, "sam_license_model": "per_seat",
        "sam_billing_cycle": "monthly", "sam_purchased_seats": 12, "sam_seat_unit_cost": 6.5,
        "sam_notice_period_days": 30, "sam_expiry_date": "2027-03-31",
    })
    assert writes()[0][2] == {
        "name": "Mail suite", "sam_recurring": True, "sam_license_model": "per_seat",
        "sam_billing_cycle": "monthly", "sam_purchased_seats": 12, "sam_seat_unit_cost": 6.5,
        "sam_notice_period_days": 30, "sam_expiry_date": "2027-03-31", "is_software_asset": True,
    }


@pytest.mark.asyncio
async def test_auto_renew_is_writable_and_dropped_where_absent(odoo, monkeypatch):
    assert "sam_auto_renew" in ASSET_FIELDS
    await call("update_information_asset", asset_id=1, values={"sam_auto_renew": False})
    assert writes()[-1][3] == {"sam_auto_renew": False}
    with pytest.raises(AssetToolError) as error:
        await call("update_information_asset", asset_id=1, values={"sam_auto_renew": "no"})
    assert error.value.code == "invalid_value"
    # Databases with an older xopgi_sam lack the field: not read, and writing it is an error.
    monkeypatch.delitem(ASSET_META, "sam_auto_renew")
    result = await call("get_information_asset", role="asset_viewer", asset_id=1)
    assert "sam_auto_renew" not in result
    with pytest.raises(AssetToolError, match="field_unavailable"):
        await call("update_information_asset", asset_id=1, values={"sam_auto_renew": True})


@pytest.mark.asyncio
async def test_update_asset_usage_model_and_monetary_null_clears(odoo):
    await call("update_information_asset", asset_id=1, values={
        "sam_license_model": "usage", "sam_estimated_usage_qty": 250.5, "sam_usage_uom": "GB",
        "sam_usage_unit_cost": 0.02, "sam_flat_cost": None, "sam_seat_unit_cost": 0,
    })
    assert writes()[-1][3] == {
        "sam_license_model": "usage", "sam_estimated_usage_qty": 250.5, "sam_usage_uom": "GB",
        "sam_usage_unit_cost": 0.02, "sam_flat_cost": False, "sam_seat_unit_cost": 0,
    }


@pytest.mark.parametrize("values, code", [
    ({"sam_flat_cost": -1}, "invalid_value"),
    ({"sam_flat_cost": "10"}, "invalid_value"),
    ({"sam_seat_unit_cost": True}, "invalid_value"),
    ({"sam_purchased_seats": 2.5}, "invalid_value"),
    ({"sam_purchased_seats": -1}, "invalid_value"),
    ({"sam_notice_period_days": None}, "invalid_value"),
    ({"sam_estimated_usage_qty": -0.1}, "invalid_value"),
    ({"sam_recurring": "yes"}, "invalid_value"),
    ({"sam_license_model": "Per seat"}, "invalid_selection"),
    ({"sam_billing_cycle": "weekly"}, "invalid_selection"),
    ({"sam_cycle_cost": 100}, "unknown_field"),
    ({"sam_cancellation_deadline": "2027-01-01"}, "unknown_field"),
    ({"sam_currency_id": 1}, "unknown_field"),
])
@pytest.mark.asyncio
async def test_recurring_cost_rejects_invalid_values(odoo, values, code):
    with pytest.raises(AssetToolError) as error:
        await call("update_information_asset", asset_id=1, values=values)
    assert error.value.code == code
    assert writes() == []


@pytest.mark.asyncio
async def test_monetary_none_is_false_not_overwritten(odoo):
    from odoo_mcp.assets import convert_values
    converted, _ = convert_values({"sam_flat_cost": None, "sam_usage_unit_cost": 3},
                                  ASSET_FIELDS, ASSET_META)
    assert converted == {"sam_flat_cost": False, "sam_usage_unit_cost": 3}


@pytest.mark.asyncio
async def test_get_asset_returns_read_only_recurring_results(odoo):
    FakeOdoo.data["maintenance.equipment"][0].update(
        sam_recurring=True, sam_cycle_cost=78.0, sam_cancellation_deadline="2027-03-01",
        sam_currency_id=[1, "EUR"])
    result = await call("get_information_asset", role="asset_viewer", asset_id=1)
    assert result["sam_cycle_cost"] == 78.0
    assert result["sam_cancellation_deadline"] == "2027-03-01"
    assert result["sam_currency_id"] == [1, "EUR"]
    assert result["sam_recurring"] is True


@pytest.mark.asyncio
async def test_recurring_fields_absent_from_database_are_dropped(odoo, monkeypatch):
    for field in (*RECURRING_FIELDS, *ASSET_READONLY_FIELDS):
        monkeypatch.delitem(ASSET_META, field)
    result = await call("get_information_asset", role="asset_viewer", asset_id=1)
    assert not set(result) & {*RECURRING_FIELDS, *ASSET_READONLY_FIELDS}
    options = await call("list_information_asset_options", role="asset_viewer")
    assert "sam_license_model" not in options["asset_fields"]
    with pytest.raises(AssetToolError, match="field_unavailable"):
        await call("update_information_asset", asset_id=1, values={"sam_recurring": True})


@pytest.mark.asyncio
async def test_options_include_license_model_and_billing_cycle(odoo):
    res = await call("list_information_asset_options", role="asset_viewer")
    assert res["asset_fields"]["sam_license_model"] == {
        "label": "License Model", "values": [
            {"value": "flat", "label": "Flat fee"}, {"value": "per_seat", "label": "Per seat"},
            {"value": "usage", "label": "Usage-based"}]}
    assert [v["value"] for v in res["asset_fields"]["sam_billing_cycle"]["values"]] == [
        "monthly", "quarterly", "semiannual", "annual"]
