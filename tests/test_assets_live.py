"""Live test of the information asset tools against a disposable Odoo 19 database.

Run only against a throwaway database with demo data (e.g. the xopgi_sam demo):
never against a register with real data. The test creates a category and assets
with unique names, then archives the assets (nothing is deleted).

    ODOO_MCP_LIVE=1 ASSETS_URL=http://127.0.0.1:8077 ASSETS_DB=sam19load \
    ASSETS_USER=admin ASSETS_PASSWORD=... ASSETS_KEY=... pytest tests/test_assets_live.py

``ASSETS_KEY`` (an Odoo API key) runs the JSON-2 transport and ``ASSETS_PASSWORD``
the XML-RPC one; each is skipped when unset. The URL is used as given, so a local
plain-HTTP test server works here although the admin page only accepts HTTPS.
"""
import os
import uuid

import pytest

from odoo_mcp.assets import AssetToolError
from odoo_mcp.auth import MCPUser, current_mcp_user
from odoo_mcp.config import OdooInstance
from odoo_mcp.server import create_server

LIVE = os.getenv("ODOO_MCP_LIVE")
URL = os.getenv("ASSETS_URL", "http://127.0.0.1:8077")
DB = os.getenv("ASSETS_DB", "sam19load")
USER = os.getenv("ASSETS_USER", "admin")
# A module category and its Spanish name, as shipped by xopgi_sam.
ES_CATEGORY = os.getenv("ASSETS_ES_CATEGORY", "Política o procedimiento")

pytestmark = pytest.mark.skipif(not LIVE, reason="requires ODOO_MCP_LIVE=1 and a disposable database")

TRANSPORTS = [
    pytest.param("json2", os.getenv("ASSETS_KEY"), id="json2"),
    pytest.param("xmlrpc", os.getenv("ASSETS_PASSWORD"), id="xmlrpc"),
]


def _tools(api_type, secret):
    if not secret:
        pytest.skip(f"no credential for {api_type}")
    instance = OdooInstance(name="assets", base_url=URL, api_key=secret, database=DB,
                            api_type=api_type, username=USER)
    server = create_server({"assets": instance})
    return {tool.name: tool.fn for tool in server._tool_manager.list_tools()}


@pytest.mark.asyncio
@pytest.mark.parametrize("api_type, secret", TRANSPORTS)
async def test_asset_register_round_trip(api_type, secret):
    tools = _tools(api_type, secret)
    user = MCPUser("tester", "digest", frozenset({"asset_editor", "asset_archiver"}), frozenset({"assets"}))
    token = current_mcp_user.set(user)
    suffix = uuid.uuid4().hex[:8].upper()

    async def call(tool, /, **kwargs):
        return await tools[tool](instance="assets", ctx=None, **kwargs)

    try:
        options = await call("list_information_asset_options")
        lifecycle = [v["value"] for v in options["asset_fields"]["sam_lifecycle_state"]["values"]]
        asset_types = [v["value"] for v in options["category_fields"]["sam_asset_type"]["values"]]
        assert options["personal_data_categories"]

        # A module category found by its Spanish name matches only in es_ES.
        found = await call("search_information_asset_categories", name=ES_CATEGORY.upper(), lang="es_ES")
        assert len(found) == 1 and found[0]["matched_langs"] == ["es_ES"]
        assert found[0]["names"]["es_ES"] == ES_CATEGORY and found[0]["names"]["en_US"] != ES_CATEGORY

        # Create a category in Spanish, then rename it in Spanish only.
        es_name = f"Prueba MCP {suffix}"
        category_id = (await call("create_information_asset_category", lang="es_ES", values={
            "name": es_name, "sam_asset_type": asset_types[0], "sam_review_interval_months": 6,
        }))["category_id"]
        await call("update_information_asset_category", category_id=category_id, lang="es_ES",
                   values={"name": es_name + " bis"})
        [category] = await call("search_information_asset_categories", name=es_name + " bis", lang="es_ES")
        assert category["id"] == category_id and "es_ES" in category["matched_langs"]

        users = await call("search_information_asset_users", query=USER[:3])
        # With hr_maintenance the owner comes from the assigned employee (see the test below).
        owner = {} if "equipment_assign_to" in options["asset_fields"] else {"owner_user_id": users[0]["id"]}
        personal = [options["personal_data_categories"][0]["id"]]

        # Explicit next review date is kept.
        code = f"MCPT-{suffix}"
        created = await call("create_information_asset", values={
            "name": f"MCP live asset {suffix}", "sam_asset_code": code, "category_id": category_id,
            **owner, "sam_lifecycle_state": lifecycle[0],
            "sam_personal_data_category_ids": personal,
            "sam_last_review_date": "2026-01-15", "sam_next_review_date": "2030-12-31",
            "sam_credentials_location": "Password manager > test entry",
        })
        assert created["sam_asset_code"] == code
        assert created["sam_next_review_date"] == "2030-12-31"
        asset_id = created["asset_id"]

        # Without it, the date is computed from the category interval; a code is generated.
        computed = await call("create_information_asset", values={
            "name": f"MCP live asset {suffix} b", "category_id": category_id,
            "sam_last_review_date": "2026-01-15",
        })
        assert computed["sam_next_review_date"] == "2026-07-15"
        assert computed["sam_asset_code"]

        [hit] = await call("search_information_assets", asset_code=code)
        assert hit["id"] == asset_id

        await call("update_information_asset", asset_id=asset_id, values={
            "url": "https://example.test/tool", "sam_personal_data_category_ids": [],
            "sam_lifecycle_state": lifecycle[-1],
        })
        asset = await call("get_information_asset", asset_id=asset_id)
        assert asset["url"] == "https://example.test/tool"
        assert asset["sam_personal_data_category_ids"] == []
        assert asset["sam_lifecycle_state"] == lifecycle[-1]
        assert asset["category_id"][0] == category_id

        for record_id in (asset_id, computed["asset_id"]):
            assert await call("archive_information_asset", asset_id=record_id) == {
                "asset_id": record_id, "active": False}
        assert await call("search_information_assets", asset_code=code) == []
        [archived] = await call("search_information_assets", asset_code=code, include_archived=True)
        assert archived["active"] is False
        await call("unarchive_information_asset", asset_id=asset_id)
        assert len(await call("search_information_assets", asset_code=code)) == 1
        await call("archive_information_asset", asset_id=asset_id)
    finally:
        current_mcp_user.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("api_type, secret", TRANSPORTS)
async def test_asset_maintenance_fields_and_owner(api_type, secret):
    """The maintenance fields of an asset, and how its owner is set.

    Without hr_maintenance, owner_user_id is written directly. With it (e.g. sam19hr),
    Odoo computes owner_user_id from the assigned employee and refuses a direct write."""
    tools = _tools(api_type, secret)
    user = MCPUser("tester", "digest", frozenset({"asset_editor", "asset_archiver"}), frozenset({"assets"}))
    token = current_mcp_user.set(user)
    suffix = uuid.uuid4().hex[:8].upper()

    async def call(tool, /, **kwargs):
        return await tools[tool](instance="assets", ctx=None, **kwargs)

    try:
        options = await call("list_information_asset_options")
        assert options["maintenance_teams"]
        category_id = (await call("create_information_asset_category", values={
            "name": f"MCP field cat {suffix}",
            "sam_asset_type": options["category_fields"]["sam_asset_type"]["values"][0]["value"],
        }))["category_id"]
        values = {
            "name": f"MCP field asset {suffix}", "category_id": category_id,
            "effective_date": "2026-01-01", "warranty_date": "2028-01-01", "scrap_date": None,
            "sam_expiry_date": "2027-04-30", "cost": 1200.5, "serial_no": f"SN-{suffix}",
            "model": "X2000", "partner_ref": "V-9", "maintenance_team_id": options["maintenance_teams"][0]["id"],
            "technology_type_id": options["technology_types"][0]["id"],
            "implementation_type_id": options["client_platforms"][0]["id"],
            "sam_ai_risk_category": options["asset_fields"]["sam_ai_risk_category"]["values"][0]["value"],
            "sam_ai_role": options["asset_fields"]["sam_ai_role"]["values"][0]["value"],
        }
        asset_id = (await call("create_information_asset", values=values))["asset_id"]
        asset = await call("get_information_asset", asset_id=asset_id)
        for field, value in values.items():
            got = asset[field][0] if isinstance(asset[field], list) and field.endswith("_id") else asset[field]
            assert got == (value if value is not None else False), field
        await call("update_information_asset", asset_id=asset_id, values={"cost": None, "sam_expiry_date": None})
        asset = await call("get_information_asset", asset_id=asset_id)
        assert asset["cost"] == 0 and asset["sam_expiry_date"] is False

        users = await call("search_information_asset_users", query=USER[:3])
        hr_maintenance = "equipment_assign_to" in options["asset_fields"]
        if not hr_maintenance:
            await call("update_information_asset", asset_id=asset_id, values={"owner_user_id": users[0]["id"]})
            assert (await call("get_information_asset", asset_id=asset_id))["owner_user_id"][0] == users[0]["id"]
        else:
            employees = [e for e in await call("search_information_asset_employees") if e["user_id"]]
            assert employees, "the disposable database needs an employee linked to a user"
            employee = employees[0]
            await call("update_information_asset", asset_id=asset_id,
                       values={"equipment_assign_to": "employee", "employee_id": employee["id"]})
            owned = await call("get_information_asset", asset_id=asset_id)
            assert owned["employee_id"][0] == employee["id"]
            assert owned["owner_user_id"][0] == employee["user_id"][0]
            with pytest.raises(AssetToolError, match="hr_maintenance"):
                await call("update_information_asset", asset_id=asset_id,
                           values={"owner_user_id": users[0]["id"]})
        await call("archive_information_asset", asset_id=asset_id)
    finally:
        current_mcp_user.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("api_type, secret", TRANSPORTS)
async def test_maintenance_request_lifecycle(api_type, secret):
    """Maintenance requests of an asset: dates, stages, close_date, recurrence and archive."""
    tools = _tools(api_type, secret)
    user = MCPUser("tester", "digest", frozenset({
        "asset_editor", "asset_archiver", "asset_maintenance_editor", "asset_maintenance_archiver",
    }), frozenset({"assets"}))
    token = current_mcp_user.set(user)
    suffix = uuid.uuid4().hex[:8].upper()

    async def call(tool, /, **kwargs):
        return await tools[tool](instance="assets", ctx=None, **kwargs)

    try:
        options = await call("list_information_asset_options")
        category_id = (await call("create_information_asset_category", values={
            "name": f"MCP req cat {suffix}",
            "sam_asset_type": options["category_fields"]["sam_asset_type"]["values"][0]["value"],
        }))["category_id"]
        asset_id = (await call("create_information_asset", values={
            "name": f"MCP req asset {suffix}", "category_id": category_id}))["asset_id"]

        preventive = (await call("create_asset_maintenance_request", values={
            "name": f"MCP preventive {suffix}", "equipment_id": asset_id,
            "maintenance_type": "preventive", "recurring_maintenance": True,
            "repeat_interval": 1, "repeat_unit": "month", "repeat_type": "forever",
            "schedule_date": "2026-06-01 09:00:00", "request_date": "2027-02-01"}))["request_id"]
        corrective = (await call("create_asset_maintenance_request", values={
            "name": f"MCP corrective {suffix}", "equipment_id": asset_id,
            "maintenance_type": "corrective", "request_date": "2026-03-10"}))["request_id"]

        found = await call("search_asset_maintenance_requests", asset_id=asset_id)
        assert {r["id"] for r in found} == {preventive, corrective}
        assert all(r["archive"] is False for r in found)
        # schedule_date wins over request_date; date_to includes the whole day.
        june = await call("search_asset_maintenance_requests", asset_id=asset_id,
                          date_from="2026-06-01", date_to="2026-06-01")
        assert [r["id"] for r in june] == [preventive]
        assert await call("search_asset_maintenance_requests", asset_id=asset_id,
                          date_from="2027-02-01", date_to="2027-02-01") == []
        march = await call("search_asset_maintenance_requests", asset_id=asset_id,
                           date_from="2026-03-01", date_to="2026-03-31")
        assert [r["id"] for r in march] == [corrective]

        stages = await call("list_maintenance_stages")
        done_stage = next(s["id"] for s in stages if s["done"])
        open_stage = next(s["id"] for s in stages if not s["done"])
        await call("set_asset_maintenance_request_kanban_state", request_id=preventive, kanban_state="blocked")

        closed = await call("set_asset_maintenance_request_stage", request_id=preventive, stage_id=done_stage)
        assert closed["done"] is True and closed["close_date"]
        assert closed["kanban_state"] == "normal"
        next_id = closed["next_request_id"]
        assert next_id and next_id > corrective
        following = await call("get_asset_maintenance_request", request_id=next_id)
        assert following["schedule_date"] == "2026-07-01 09:00:00"
        assert following["done"] is False and following["equipment_id"][0] == asset_id

        reopened = await call("set_asset_maintenance_request_stage", request_id=preventive, stage_id=open_stage)
        assert reopened["done"] is False and reopened["close_date"] is False
        assert reopened["next_request_id"] is None
        fixed = await call("set_asset_maintenance_request_stage", request_id=corrective, stage_id=done_stage)
        assert fixed["done"] is True and fixed["next_request_id"] is None

        assert (await call("archive_asset_maintenance_request", request_id=next_id))["archive"] is True
        archived = await call("get_asset_maintenance_request", request_id=next_id)
        assert archived["archive"] is True and archived["recurring_maintenance"] is False
        visible = {r["id"] for r in await call("search_asset_maintenance_requests", asset_id=asset_id)}
        assert next_id not in visible
        everything = await call("search_asset_maintenance_requests", asset_id=asset_id, include_archived=True)
        assert next_id in {r["id"] for r in everything}
        assert (await call("unarchive_asset_maintenance_request", request_id=next_id))["archive"] is False
        for request_id in (preventive, corrective, next_id):
            await call("archive_asset_maintenance_request", request_id=request_id)
        await call("archive_information_asset", asset_id=asset_id)
    finally:
        current_mcp_user.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("api_type, secret", TRANSPORTS)
async def test_asset_recurring_cost(api_type, secret):
    """Recurring cost fields (xopgi_sam 3.5): Odoo computes sam_cycle_cost and
    sam_cancellation_deadline, and empties the fields of unused license models."""
    tools = _tools(api_type, secret)
    user = MCPUser("tester", "digest", frozenset({"asset_editor", "asset_archiver"}), frozenset({"assets"}))
    token = current_mcp_user.set(user)
    suffix = uuid.uuid4().hex[:8].upper()

    async def call(tool, /, **kwargs):
        return await tools[tool](instance="assets", ctx=None, **kwargs)

    try:
        options = await call("list_information_asset_options")
        if "sam_license_model" not in options["asset_fields"]:
            pytest.skip("xopgi_sam without the recurring cost fields")
        assert [v["value"] for v in options["asset_fields"]["sam_license_model"]["values"]] == [
            "flat", "per_seat", "usage"]
        assert [v["value"] for v in options["asset_fields"]["sam_billing_cycle"]["values"]] == [
            "monthly", "quarterly", "semiannual", "annual"]
        category_id = (await call("create_information_asset_category", values={
            "name": f"MCP cost cat {suffix}",
            "sam_asset_type": options["category_fields"]["sam_asset_type"]["values"][0]["value"],
        }))["category_id"]

        flat_id = (await call("create_information_asset", values={
            "name": f"MCP flat monthly {suffix}", "category_id": category_id,
            "effective_date": "2026-01-01", "sam_expiry_date": "2027-06-30",
            "sam_recurring": True, "sam_license_model": "flat", "sam_billing_cycle": "monthly",
            "sam_flat_cost": 49.9, "sam_notice_period_days": 30,
        }))["asset_id"]
        flat = await call("get_information_asset", asset_id=flat_id)
        assert flat["sam_recurring"] is True and flat["sam_billing_cycle"] == "monthly"
        assert flat["sam_cycle_cost"] == pytest.approx(49.9)
        assert flat["sam_cancellation_deadline"] == "2027-05-31"
        assert flat["sam_currency_id"] and isinstance(flat["sam_currency_id"], list)

        seat_id = (await call("create_information_asset", values={
            "name": f"MCP per seat {suffix}", "category_id": category_id,
            "effective_date": "2026-01-01", "sam_expiry_date": "2027-03-15",
            "sam_recurring": True, "sam_license_model": "per_seat", "sam_billing_cycle": "annual",
            "sam_purchased_seats": 12, "sam_seat_unit_cost": 7.5, "sam_notice_period_days": 45,
            # a flat fee of another model is emptied by the module on save
            "sam_flat_cost": 99.0,
        }))["asset_id"]
        seat = await call("get_information_asset", asset_id=seat_id)
        assert seat["sam_cycle_cost"] == pytest.approx(90.0)
        assert seat["sam_cancellation_deadline"] == "2027-01-29"
        assert seat["sam_flat_cost"] == 0

        # Switching to usage empties the seat fields; null clears a monetary field.
        await call("update_information_asset", asset_id=seat_id, values={
            "sam_license_model": "usage", "sam_estimated_usage_qty": 200.0, "sam_usage_uom": "GB",
            "sam_usage_unit_cost": 0.25, "sam_notice_period_days": 0,
        })
        usage = await call("get_information_asset", asset_id=seat_id)
        assert usage["sam_cycle_cost"] == pytest.approx(50.0)
        assert usage["sam_purchased_seats"] == 0 and usage["sam_seat_unit_cost"] == 0
        assert usage["sam_cancellation_deadline"] == "2027-03-15"
        await call("update_information_asset", asset_id=seat_id, values={"sam_usage_unit_cost": None})
        assert (await call("get_information_asset", asset_id=seat_id))["sam_cycle_cost"] == 0

        # Unticking the recurring cost leaves no cycle cost and no deadline.
        await call("update_information_asset", asset_id=flat_id, values={"sam_recurring": False})
        unticked = await call("get_information_asset", asset_id=flat_id)
        assert unticked["sam_cycle_cost"] == 0 and unticked["sam_cancellation_deadline"] is False

        with pytest.raises(AssetToolError, match="unknown_field"):
            await call("update_information_asset", asset_id=flat_id, values={"sam_cycle_cost": 1})
        with pytest.raises(AssetToolError, match="invalid_value"):
            await call("update_information_asset", asset_id=flat_id, values={"sam_flat_cost": -1})
        for record_id in (flat_id, seat_id):
            await call("archive_information_asset", asset_id=record_id)
    finally:
        current_mcp_user.reset(token)
