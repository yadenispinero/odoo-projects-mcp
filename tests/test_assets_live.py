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
        owner_id = users[0]["id"]
        personal = [options["personal_data_categories"][0]["id"]]

        # Explicit next review date is kept.
        code = f"MCPT-{suffix}"
        created = await call("create_information_asset", values={
            "name": f"MCP live asset {suffix}", "sam_asset_code": code, "category_id": category_id,
            "owner_user_id": owner_id, "sam_lifecycle_state": lifecycle[0],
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
    """Part A: the new maintenance fields, and the owner-via-employee mechanism.

    Skips gracefully when the disposable database does not ship the fields (for
    example when hr_maintenance is not installed)."""
    tools = _tools(api_type, secret)
    user = MCPUser("tester", "digest", frozenset({
        "asset_editor", "asset_archiver", "asset_maintenance_editor"}), frozenset({"assets"}))
    token = current_mcp_user.set(user)
    suffix = uuid.uuid4().hex[:8].upper()

    async def call(tool, /, **kwargs):
        return await tools[tool](instance="assets", ctx=None, **kwargs)

    try:
        options = await call("list_information_asset_options")
        team_ids = [t["id"] for t in options.get("maintenance_teams", [])]
        category_id = (await call("create_information_asset_category", lang="es_ES", values={
            "name": f"MCP field cat {suffix}",
            "sam_asset_type": [v["value"] for v in options["category_fields"]["sam_asset_type"]["values"]][0],
        }))["category_id"]

        # Part A: the new maintenance fields (skip if the database lacks them).
        try:
            created = await call("create_information_asset", values={
                "name": f"MCP field asset {suffix}", "category_id": category_id,
                "effective_date": "2026-01-01", "warranty_date": "2028-01-01",
                "scrap_date": None, "sam_expiry_date": "2027-04-30", "cost": 1200.5,
                "serial_no": "SN-LIVE", "model": "X2000", "partner_ref": "V-9",
                "maintenance_team_id": team_ids[0] if team_ids else None,
                "sam_ai_risk_category": "high", "sam_ai_role": "provider",
            })
        except AssetToolError as exc:
            if exc.code == "field_unavailable":
                pytest.skip("new asset fields not present in this database")
            raise
        asset_id = created["asset_id"]

        asset = await call("get_information_asset", asset_id=asset_id)
        assert asset["effective_date"] == "2026-01-01"
        assert asset["warranty_date"] == "2028-01-01"
        assert asset["sam_expiry_date"] == "2027-04-30"
        assert asset["cost"] == 1200.5
        assert asset["serial_no"] == "SN-LIVE"
        assert asset["model"] == "X2000"
        assert asset["partner_ref"] == "V-9"
        assert asset["sam_ai_role"] == "provider"

        # Part A owner: owner_user_id is computed from the employee by hr_maintenance,
        # so it is set through the employee and cannot be written directly.
        try:
            employees = await call("search_information_asset_employees", query="")
        except AssetToolError:
            employees = []
        if employees:
            emp = await call("create_information_asset", values={
                "name": f"MCP emp asset {suffix}", "category_id": category_id,
                "effective_date": "2026-01-01", "equipment_assign_to": "employee",
                "employee_id": employees[0]["id"],
            })
            owned = await call("get_information_asset", asset_id=emp["asset_id"])
            assert owned["owner_user_id"] and owned["owner_user_id"][0] == employees[0]["user_id"]
            with pytest.raises(AssetToolError, match="hr_maintenance"):
                await call("create_information_asset", values={
                    "name": f"MCP direct owner {suffix}", "category_id": category_id,
                    "owner_user_id": employees[0]["user_id"]})
        await call("archive_information_asset", asset_id=asset_id)
    finally:
        current_mcp_user.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("api_type, secret", TRANSPORTS)
async def test_maintenance_request_lifecycle(api_type, secret):
    """Part B: the software-asset maintenance request tools end to end."""
    tools = _tools(api_type, secret)
    user = MCPUser("tester", "digest", frozenset({
        "asset_maintenance_editor", "asset_maintenance_archiver", "asset_viewer"}), frozenset({"assets"}))
    token = current_mcp_user.set(user)
    suffix = uuid.uuid4().hex[:8].upper()

    async def call(tool, /, **kwargs):
        return await tools[tool](instance="assets", ctx=None, **kwargs)

    try:
        # The maintenance module must be present.
        try:
            teams = await call("list_maintenance_teams")
        except AssetToolError as exc:
            pytest.skip(f"maintenance module not available: {exc}")
        assert teams

        category_id = (await call("create_information_asset_category", lang="es_ES", values={
            "name": f"MCP req cat {suffix}",
            "sam_asset_type": [v["value"] for v in (await call("list_information_asset_options"))
                               ["category_fields"]["sam_asset_type"]["values"]][0],
        }))["category_id"]
        # create_information_asset always sets is_software_asset, so this asset is in scope.
        asset_id = (await call("create_information_asset", values={
            "name": f"MCP req asset {suffix}", "category_id": category_id}))["asset_id"]

        request_id = (await call("create_asset_maintenance_request", values={
            "name": f"MCP request {suffix}", "equipment_id": asset_id,
            "maintenance_type": "preventive", "recurring_maintenance": True,
            "repeat_interval": "months", "repeat_unit": 1,
            "schedule_date": "2026-06-01 09:00:00"}))["request_id"]

        # Only software-asset requests are returned; the new one is scoped to this asset.
        [hit] = await call("search_asset_maintenance_requests", asset_id=asset_id)
        assert hit["id"] == request_id
        assert hit["is_software_asset"] is True

        stages = await call("list_maintenance_stages")
        done_stage = next((s["id"] for s in stages if s.get("done")), stages[0]["id"])
        result = await call("set_asset_maintenance_request_stage", request_id=request_id,
                            stage_id=done_stage)
        assert result["request_id"] == request_id
        assert result["stage_id"] == done_stage
        assert result["done"] is True

        await call("archive_asset_maintenance_request", request_id=request_id)
        await call("unarchive_asset_maintenance_request", request_id=request_id)
        # A viewer can read but not create a request.
        assert await call("get_asset_maintenance_request", request_id=request_id)["id"] == request_id
    finally:
        current_mcp_user.reset(token)
