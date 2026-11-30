import pytest

from odoo_mcp.auth import MCPUser, current_mcp_user
from odoo_mcp.config import OdooInstance
from odoo_mcp.server import create_server


def tools_for(server):
    return {tool.name: tool.fn for tool in server._tool_manager.list_tools()}


def fake_odoo(partner_fields, calls):
    class FakeOdoo:
        def __init__(self, instance, company=None):
            self.instance = instance

        async def fields_get(self, model, attributes=None):
            return {name: {"type": "char"} for name in partner_fields}

        async def search_read(self, model, domain, fields, limit, offset=0, context=None):
            calls.append(("search_read", fields))
            return []

        async def read(self, model, record_id, fields):
            calls.append(("read", fields))
            return {"id": record_id}

        async def create(self, model, values):
            calls.append(("create", values))
            return 7

        async def close(self):
            pass

    return FakeOdoo


BASE = ["id", "name", "is_company", "parent_id", "email", "phone", "website",
        "street", "street2", "city", "zip", "country_id", "category_id", "active"]


async def run(monkeypatch, partner_fields, tool, **kwargs):
    calls = []
    monkeypatch.setattr("odoo_mcp.server.OdooJson2", fake_odoo(partner_fields, calls))
    tools = tools_for(create_server({"demo": OdooInstance("demo", "https://odoo.example.test")}))
    user = MCPUser("admin", "digest", frozenset({"administrator"}), frozenset({"demo"}))
    reset = current_mcp_user.set(user)
    try:
        result = await tools[tool](instance="demo", ctx=None, **kwargs)
    finally:
        current_mcp_user.reset(reset)
    return result, calls


@pytest.mark.asyncio
async def test_search_partners_skips_mobile_on_odoo_19(monkeypatch):
    _result, calls = await run(monkeypatch, BASE, "search_partners", query="Acme")
    assert calls == [("search_read", BASE)]


@pytest.mark.asyncio
async def test_partner_reads_keep_mobile_when_it_exists(monkeypatch):
    fields = BASE + ["mobile"]
    _result, calls = await run(monkeypatch, fields, "get_partner", partner_id=3)
    assert "mobile" in calls[0][1]


@pytest.mark.asyncio
async def test_create_partner_with_mobile_on_odoo_19_is_refused(monkeypatch):
    with pytest.raises(ValueError, match="mobile"):
        await run(monkeypatch, BASE, "create_partner", name="Acme", mobile="+49 1")


@pytest.mark.asyncio
async def test_create_partner_without_mobile_on_odoo_19(monkeypatch):
    result, calls = await run(monkeypatch, BASE, "create_partner", name="Acme", is_company=True)
    assert result == {"partner_id": 7}
    assert calls == [("create", {"name": "Acme", "is_company": True})]
