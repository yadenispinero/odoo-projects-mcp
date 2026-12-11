"""A denied call says whether the MCP role or the Odoo user's permissions are the cause."""

import xmlrpc.client

import httpx
import pytest

from odoo_mcp.activity import _validate_user
from odoo_mcp.auth import MCPUser, current_mcp_user, require_tool_access
from odoo_mcp.config import OdooInstance
from odoo_mcp.odoo_api import OdooAccessError, OdooApiError, OdooJson2

GROUPS_MESSAGE = (
    "You are not allowed to modify 'Task' (project.task) records.\n\n"
    "This operation is allowed for the following groups:\n"
    "\t- Project/Administrator\n\t- Project/User\n\nContact your administrator."
)
RULE_MESSAGE = (
    "Sorry, Jane Demo (id=7) doesn't have 'write' access to:\n"
    "- Analytic Account, Secret record (account.analytic.account: 5)\n"
    "- Analytic Account (account.analytic.account)"
)


def json2_api(status, body):
    def handler(request):
        if request.url.path.endswith("/context_get"):
            return httpx.Response(200, json={"lang": "en_US"})
        return httpx.Response(status, json=body)

    return OdooJson2(
        OdooInstance("demo", "https://odoo.example.test", "key"),
        httpx.AsyncClient(transport=httpx.MockTransport(handler)), enforce_company=False,
    )


def xmlrpc_api(code, message):
    def handler(request):
        params, method = xmlrpc.client.loads(request.read())
        if method == "authenticate":
            body = xmlrpc.client.dumps((7,), methodresponse=True)
        elif params[4] == "context_get":
            body = xmlrpc.client.dumps(({"lang": "en_US"},), methodresponse=True)
        else:
            body = xmlrpc.client.dumps(xmlrpc.client.Fault(code, message))
        return httpx.Response(200, content=body.encode())

    return OdooJson2(
        OdooInstance("demo", "https://odoo.example.test", "key", database="db",
                     api_type="xmlrpc", username="user"),
        httpx.AsyncClient(transport=httpx.MockTransport(handler)), enforce_company=False,
    )


def json2_denied(message):
    return json2_api(403, {"name": "odoo.exceptions.AccessError", "message": message})


@pytest.mark.parametrize("make", [json2_denied, lambda message: xmlrpc_api(4, message)])
async def test_odoo_denial_names_the_cause_and_the_groups(make):
    with pytest.raises(OdooAccessError) as error:
        await make(GROUPS_MESSAGE).write("project.task", 1, {"name": "x"})
    text = str(error.value)
    assert text.startswith("ODOO_PERMISSION_DENIED: Odoo refused project.task.write on instance 'demo'")
    assert "Odoo user of this connection does not have" in text
    assert "Project/Administrator; Project/User" in text
    assert "Changing MCP roles will not fix it" in text


@pytest.mark.parametrize("make", [json2_denied, lambda message: xmlrpc_api(4, message)])
async def test_odoo_denial_names_the_other_model_but_no_user_or_record(make):
    with pytest.raises(OdooAccessError) as error:
        await make(RULE_MESSAGE).write("project.task", 1, {"name": "x"})
    text = str(error.value)
    assert "project.task.write on account.analytic.account on instance" in text
    assert "record rules" in text
    assert "Jane" not in text and "Secret" not in text


async def test_other_odoo_errors_are_not_reported_as_permissions():
    for api in (json2_api(422, {"name": "odoo.exceptions.ValidationError", "message": "x"}),
                json2_api(403, "blocked by a proxy"), xmlrpc_api(2, "Some user error")):
        with pytest.raises(OdooApiError) as error:
            await api.write("project.task", 1, {"name": "x"})
        assert not isinstance(error.value, OdooAccessError)


async def test_wrong_credentials_are_not_reported_as_permissions():
    with pytest.raises(OdooApiError, match="rejected the login or API key") as error:
        await xmlrpc_api(3, "Access Denied").write("project.task", 1, {"name": "x"})
    assert not isinstance(error.value, OdooAccessError)


async def test_denied_read_is_not_reported_as_a_missing_record():
    with pytest.raises(OdooAccessError):
        await _validate_user(json2_denied(GROUPS_MESSAGE), 5)


def test_mcp_role_denial_says_it_is_not_odoo():
    reset = current_mcp_user.set(MCPUser("demo", "digest", frozenset({"viewer"}), frozenset({"*"})))
    try:
        with pytest.raises(PermissionError, match="MCP_PERMISSION_DENIED.*not an Odoo permission"):
            require_tool_access("update_task", "demo")
    finally:
        current_mcp_user.reset(reset)
