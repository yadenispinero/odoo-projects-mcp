"""Live integration tests for the website page text tools.

These run against a real Odoo instance (configured via environment variables) on a
*disposable copied page*: the source page is copied to a fresh, unpublished page, the
tools are exercised there, and the copy is deleted afterwards. The source page is never
modified. Skip automatically when ODOO_MCP_LIVE is not set.
"""
import os

import pytest

from odoo_mcp.auth import MCPUser, current_mcp_user
from odoo_mcp.config import OdooInstance
from odoo_mcp.odoo_api import OdooJson2
from odoo_mcp.server import create_server

LIVE = os.getenv("ODOO_MCP_LIVE")
MERCHISE_DB = os.getenv("PAGE_TEXTS_DB", "odoo18-merchise")
MERCHISE_URL = os.getenv("PAGE_TEXTS_URL", "https://www.merchise.org")
MERCHISE_KEY = os.getenv("PAGE_TEXTS_KEY", "")
MERCHISE_USER = os.getenv("PAGE_TEXTS_USER", "claude-code-tasks-website-helpdesk")
COMPANY = os.getenv("PAGE_TEXTS_COMPANY", "Merchise A")
SOURCE_PAGE_ID = int(os.getenv("PAGE_TEXTS_SOURCE_PAGE", "18"))

pytestmark = pytest.mark.skipif(not LIVE, reason="requires ODOO_MCP_LIVE=1 and credentials")


def _instance():
    return OdooInstance(
        name="merchise", base_url=MERCHISE_URL, api_key=MERCHISE_KEY,
        database=MERCHISE_DB, api_type="xmlrpc", username=MERCHISE_USER,
    )


def _server():
    return create_server({"merchise": _instance()})


def _user():
    return MCPUser("tester", "digest", frozenset({"website_editor"}), frozenset({"merchise"}))


def _tools(server):
    return {tool.name: tool.fn for tool in server._tool_manager.list_tools()}


def _rel_id(value):
    if isinstance(value, list):
        return value[0] if value else None
    return value


async def _copy(probe, suffix):
    source = await probe.read("website.page", SOURCE_PAGE_ID, ["website_id"])
    return await probe.call(
        "website.page", "copy",
        {"ids": [SOURCE_PAGE_ID], "default": {
            "website_id": _rel_id(source.get("website_id")),
            "url": f"/page-texts-live-test{suffix}", "is_published": False,
            "name": f"Page Texts Live Test {suffix}",
        }},
    )


@pytest.mark.asyncio
async def test_get_and_update_page_texts_on_copy():
    instance = _instance()
    server = create_server({"merchise": instance})
    tools = _tools(server)
    reset = current_mcp_user.set(_user())
    probe = OdooJson2(instance, company=COMPANY)
    try:
        copy_id = await _copy(probe, "")
        if isinstance(copy_id, list):
            copy_id = copy_id[0]
        assert copy_id and copy_id > SOURCE_PAGE_ID
        try:
            read = await tools["get_page_texts"](
                instance="merchise", page_id=copy_id, ctx=None,
                company=COMPANY, langs="es_419,en_US",
            )
            assert read["source_language"] == "en_US"
            assert set(read["languages"]) >= {"en_US", "es_419"}
            assert read["terms"], "expected at least one translatable term"
            for term in read["terms"]:
                assert set(term) >= {"term_id", "source", "context", "translations"}
                assert set(term["context"]) == {"tag", "heading"}
                values = term["values"]
                assert values.get("en_US") == term["source"]
            sources = {t["source"] for t in read["terms"]}
            assert "Automatic Allocation" in sources

            term_id = next(t["term_id"] for t in read["terms"]
                           if t["source"] == "Automatic Allocation")
            es_value = next(t["values"]["es_419"] for t in read["terms"]
                            if t["source"] == "Automatic Allocation")

            dry = await tools["update_page_texts"](
                instance="merchise", page_id=copy_id,
                changes=[{"term_id": term_id, "lang": "es_419",
                          "old_text": es_value, "new_text": "Asignacion Prueba"}],
                                ctx=None,
                dry_run=True, company=COMPANY,
            )
            assert dry["dry_run"] is True and dry["count"] == 1
            assert dry["proposed"][0]["new_text"] == "Asignacion Prueba"

            applied = await tools["update_page_texts"](
                instance="merchise", page_id=copy_id,
                changes=[{"term_id": term_id, "lang": "es_419",
                          "old_text": es_value, "new_text": "Asignacion Prueba"}],
                                ctx=None,
                dry_run=False, company=COMPANY,
            )
            assert applied["dry_run"] is False and applied["updated"] is True

            after = await tools["get_page_texts"](
                instance="merchise", page_id=copy_id, ctx=None,
                company=COMPANY, langs="es_419,en_US",
            )
            term = next(t for t in after["terms"] if t["source"] == "Automatic Allocation")
            assert term["values"]["es_419"] == "Asignacion Prueba"
            assert term["values"]["en_US"] == "Automatic Allocation"
        finally:
            await probe.call("website.page", "unlink", {"ids": [copy_id]})
    finally:
        current_mcp_user.reset(reset)


@pytest.mark.asyncio
async def test_update_page_texts_rejects_mismatch_and_inactive_language():
    instance = _instance()
    server = create_server({"merchise": instance})
    tools = _tools(server)
    reset = current_mcp_user.set(_user())
    probe = OdooJson2(instance, company=COMPANY)
    try:
        copy_id = await _copy(probe, "2")
        if isinstance(copy_id, list):
            copy_id = copy_id[0]
        try:
            await tools["get_page_texts"](
                instance="merchise", page_id=copy_id, ctx=None,
                company=COMPANY, langs="es_419,en_US",
            )
            with pytest.raises(ValueError, match="no translatable term"):
                await tools["update_page_texts"](
                    instance="merchise", page_id=copy_id,
                    changes=[{"lang": "es_419", "old_text": "this text does not exist",
                              "new_text": "x"}],
                    ctx=None, dry_run=True, company=COMPANY,
                )
            with pytest.raises(ValueError, match="not active"):
                await tools["get_page_texts"](
                    instance="merchise", page_id=copy_id, ctx=None,
                    company=COMPANY, langs="de_DE",
                )
        finally:
            await probe.call("website.page", "unlink", {"ids": [copy_id]})
    finally:
        current_mcp_user.reset(reset)
