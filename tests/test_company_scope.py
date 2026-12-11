"""Company scoping in OdooJson2: which company a call runs in and that tools cannot widen it."""

import json

import httpx
import pytest

from odoo_mcp.config import OdooInstance
from odoo_mcp.odoo_api import OdooApiError, OdooJson2

INSTANCE = OdooInstance("test", "https://odoo.example.test", "secret")


def backend(companies, uid=None):
    """JSON-2 mock: ``companies`` are the res.company rows the Odoo user can see."""
    seen = []

    def handler(request):
        payload = json.loads(request.read())
        path = request.url.path
        if path.endswith("/res.users/context_get"):
            return httpx.Response(200, json={"lang": "en_US", **({"uid": uid} if uid else {})})
        if path.endswith("/res.company/search_read"):
            domain = payload.get("domain") or []
            rows = companies
            for field, op, value in domain:
                if field == "user_ids":  # the fake's rows carry the users allowed in each one
                    rows = [row for row in rows if value[0] in row["user_ids"]]
                    continue
                assert (field, op) == ("name", "=")
                rows = [row for row in rows if row["name"] == value]
            return httpx.Response(200, json=rows)
        seen.append((path, payload))
        return httpx.Response(200, json=[])

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


@pytest.mark.asyncio
async def test_single_company_is_selected_and_sent_with_every_call():
    client, seen = backend([{"id": 3, "name": "Only Co"}])
    api = OdooJson2(INSTANCE, client)
    await api.search_read("project.task", [], ["id"], 5)
    await api.search_read("project.project", [], ["id"], 5)
    assert api.company_id == 3
    assert [payload["context"]["allowed_company_ids"] for _, payload in seen] == [[3], [3]]
    await client.aclose()


@pytest.mark.asyncio
async def test_multiple_companies_require_an_explicit_choice():
    client, seen = backend([{"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"}])
    api = OdooJson2(INSTANCE, client)
    with pytest.raises(OdooApiError, match="multiple companies .*Alpha, Beta.*pass company"):
        await api.search_read("project.task", [], ["id"], 5)
    assert seen == []  # nothing reached the business model
    await client.aclose()


@pytest.mark.asyncio
async def test_named_company_is_used():
    client, seen = backend([{"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"}])
    api = OdooJson2(INSTANCE, client, company="  Beta ")
    await api.search_read("project.task", [], ["id"], 5)
    assert seen[0][1]["context"]["allowed_company_ids"] == [2]
    await client.aclose()


@pytest.mark.asyncio
async def test_unknown_company_is_refused():
    client, seen = backend([{"id": 1, "name": "Alpha"}])
    api = OdooJson2(INSTANCE, client, company="Gamma")
    with pytest.raises(OdooApiError, match="'Gamma' is unavailable"):
        await api.search_read("project.task", [], ["id"], 5)
    assert seen == []
    await client.aclose()


@pytest.mark.asyncio
async def test_no_accessible_company_is_refused():
    client, seen = backend([])
    api = OdooJson2(INSTANCE, client)
    with pytest.raises(OdooApiError, match="cannot access any company"):
        await api.search_read("project.task", [], ["id"], 5)
    assert seen == []
    await client.aclose()


@pytest.mark.asyncio
async def test_tool_context_cannot_widen_company_scope():
    client, seen = backend([{"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"}])
    api = OdooJson2(INSTANCE, client, company="Alpha")
    await api.search_read("project.task", [], ["id"], 5,
                          context={"allowed_company_ids": [1, 2], "active_test": False})
    context = seen[0][1]["context"]
    assert context["allowed_company_ids"] == [1]
    assert context["active_test"] is False
    await client.aclose()


@pytest.mark.asyncio
async def test_company_is_resolved_once_per_client():
    lookups = []
    client, seen = backend([{"id": 3, "name": "Only Co"}])
    original = client._transport.handle_async_request

    async def counting(request):
        if request.url.path.endswith("/res.company/search_read"):
            lookups.append(request.url.path)
        return await original(request)

    client._transport.handle_async_request = counting
    api = OdooJson2(INSTANCE, client)
    for _ in range(3):
        await api.search_read("project.task", [], ["id"], 5)
    assert len(lookups) == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_scoping_can_be_disabled_for_admin_checks():
    client, seen = backend([{"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"}])
    api = OdooJson2(INSTANCE, client, enforce_company=False)
    await api.search_read("project.task", [], ["id"], 5)
    assert "allowed_company_ids" not in seen[0][1].get("context", {})
    await client.aclose()


RESTRICTED = OdooInstance("test", "https://odoo.example.test", "secret", company="Beta")


@pytest.mark.asyncio
@pytest.mark.parametrize("company", [None, "Beta"])
async def test_restricted_connection_uses_its_company(company):
    client, seen = backend([{"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"}])
    api = OdooJson2(RESTRICTED, client, company=company)
    await api.search_read("project.task", [], ["id"], 5)
    assert seen[0][1]["context"]["allowed_company_ids"] == [2]
    await client.aclose()


def test_restricted_connection_refuses_another_company():
    with pytest.raises(OdooApiError, match="MCP_COMPANY_RESTRICTED.*restricted to company 'Beta'.*'Alpha'"):
        OdooJson2(RESTRICTED, company="Alpha")


@pytest.mark.asyncio
async def test_administrator_is_scoped_to_the_companies_it_may_work_in():
    # Odoo administrators can read companies that are not among their allowed ones.
    client, seen = backend([{"id": 1, "name": "Alpha", "user_ids": [7]},
                            {"id": 2, "name": "Beta", "user_ids": [8]}], uid=7)
    api = OdooJson2(INSTANCE, client)
    await api.search_read("project.task", [], ["id"], 5)
    assert seen[0][1]["context"]["allowed_company_ids"] == [1]
    await client.aclose()
