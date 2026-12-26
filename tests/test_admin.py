import hashlib
import re

import httpx
import pytest
from starlette.applications import Starlette

from odoo_mcp.admin import (
    ADMIN_ASSETS, ADMIN_PAGE, ADMIN_REQUEST_HEADER, ADMIN_SESSION_COOKIE, ADMIN_SESSION_SECONDS, ADMIN_STATIC_DIR,
    MAX_ADMIN_SESSIONS, AdminSessions, ROLE_GROUPS, ROLE_LABELS, create_admin_routes,
)
from odoo_mcp.auth import ROLE_TOOLS, MCPUser, UserDirectory
from odoo_mcp.config import InstanceDirectory, OdooInstance
from odoo_mcp.odoo_api import OdooApiError


def test_task_lifecycle_roles_are_exposed_in_admin_ui():
    roles = {role for group in ROLE_GROUPS for role in group["roles"]}
    assert {"task_editor", "task_archiver", "project_manager"} <= roles
    assert ROLE_LABELS["task_archiver"] == "Archive and restore tasks"


ADMIN_SCRIPT = (ADMIN_STATIC_DIR / "admin.js").read_text(encoding="utf-8")


def test_every_role_is_listed_with_a_description_in_admin_ui():
    grouped = [role for group in ROLE_GROUPS for role in group["roles"]]
    assert len(grouped) == len(set(grouped))
    assert set(grouped) == set(ROLE_TOOLS)
    assert set(ROLE_LABELS) == set(ROLE_TOOLS)
    assert all(isinstance(text, str) and text.strip() for text in ROLE_LABELS.values())
    # The page reads the descriptions from the roles endpoint instead of keeping its own copy.
    assert "'/roles'" in ADMIN_SCRIPT
    assert "roles.labels" in ADMIN_SCRIPT


def test_admin_page_never_keeps_the_owner_token():
    # The token is sent once to open a session in an HttpOnly cookie; no script storage holds it.
    assert "sessionStorage.setItem" not in ADMIN_SCRIPT
    assert re.findall(r"localStorage\.setItem\(([A-Z_]+)", ADMIN_SCRIPT) == ["THEME_KEY"]
    assert "document.cookie" not in ADMIN_SCRIPT
    script = ADMIN_SCRIPT[ADMIN_SCRIPT.index("const enter = async"):]
    assert script.index("api('/session', { method: 'POST'") < script.index("await load()")
    assert "'X-Odoo-MCP-Admin': '1'" in ADMIN_SCRIPT
    # The views read shared state from React contexts that App must provide.
    assert "UIContext.Provider" in ADMIN_SCRIPT and "DataContext.Provider" in ADMIN_SCRIPT
    # MUI v5 has no AccordionContent; an undefined component breaks the users view.
    assert "AccordionContent" not in ADMIN_SCRIPT


@pytest.fixture
async def admin_client(tmp_path, monkeypatch):
    token = "owner-test-token-that-is-long-enough"
    owner = MCPUser("owner", hashlib.sha256(token.encode()).hexdigest(), frozenset({"administrator"}))
    directory = UserDirectory([owner], instance_names=["demo"])
    instances = InstanceDirectory(
        str(tmp_path / "odoo-instances.json"),
        {"demo": OdooInstance("demo", "https://demo.odoo.example.test", "demo-key")},
    )
    app = Starlette(routes=create_admin_routes(directory, instance_directory=instances))

    class FakeOdoo:
        def __init__(self, instance, enforce_company=True):
            self.instance = instance
            self.enforce_company = enforce_company

        async def test_credentials(self):
            if self.enforce_company and "multi-company" in self.instance.base_url:
                raise OdooApiError("This Odoo user can access multiple companies; pass company explicitly")
            if self.instance.base_url.startswith("https://invalid"):
                raise OdooApiError("Odoo rejected project.project.search_read (HTTP 401)")

        async def accessible_companies(self):
            names = ["Alpha", "Beta"] if "multi-company" in self.instance.base_url else ["Alpha"]
            return [{"id": number, "name": name} for number, name in enumerate(names, 1)]

        async def user_login(self):
            return "mcp-user"

        async def close(self):
            pass

    monkeypatch.setattr("odoo_mcp.admin.OdooJson2", FakeOdoo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client, instances


async def test_roles_endpoint_returns_a_description_for_every_role(admin_client):
    client, _ = admin_client
    response = await client.get("/admin/api/roles")
    assert response.status_code == 200
    data = response.json()
    roles = {role for group in data["groups"] for role in group["roles"]}
    assert {"asset_viewer", "editorial_publisher", "activity_editor"} <= roles
    assert set(data["labels"]) == roles
    assert data["labels"]["editorial_viewer"] == ROLE_LABELS["editorial_viewer"]


def test_admin_page_follows_the_system_color_scheme_with_a_saved_override():
    assert "useMediaQuery('(prefers-color-scheme: dark)'" in ADMIN_SCRIPT
    assert "localStorage.setItem(THEME_KEY, next)" in ADMIN_SCRIPT
    assert '<meta name="color-scheme" content="light dark">' in ADMIN_PAGE
    # Colors outside the theme definition come from the palette, so both modes stay readable.
    script = ADMIN_SCRIPT[ADMIN_SCRIPT.index("const tokenBoxSx"):]
    assert re.findall(r"#[0-9a-fA-F]{6}", script) == ["#edf7ed"]


def test_admin_page_loads_nothing_from_other_origins():
    assert "https://" not in ADMIN_PAGE.split("<body>")[0]
    assert re.findall(r'src="([^"]+)"', ADMIN_PAGE) == [
        "/admin/static/react.production.min.js",
        "/admin/static/react-dom.production.min.js",
        "/admin/static/material-ui.production.min.js",
        "/admin/static/admin.js",
    ]
    # The only absolute URL in the script is the connection form's example value.
    assert re.findall(r"https?://[^'\"\s]+", ADMIN_SCRIPT) == ["https://odoo.example.com"]
    for name in re.findall(r"/admin/static/([\w.-]+)", ADMIN_PAGE):
        assert name in ADMIN_ASSETS
    for name in ADMIN_ASSETS:
        assert (ADMIN_STATIC_DIR / name).is_file()


async def test_admin_page_is_served_with_a_same_origin_policy(admin_client):
    client, _ = admin_client
    response = await client.get("/admin", headers={"Authorization": ""})
    assert response.status_code == 200
    policy = response.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "script-src 'self'" in policy and "frame-ancestors 'none'" in policy


async def test_admin_page_runs_no_inline_script(admin_client):
    # Every script is a file served by the MCP, so the policy can refuse inline scripts.
    assert re.findall(r"<script(?![^>]*\bsrc=)", ADMIN_PAGE) == []
    assert not re.search(r"\son[a-z]+\s*=", ADMIN_PAGE)
    client, _ = admin_client
    policy = (await client.get("/admin", headers={"Authorization": ""})).headers["content-security-policy"]
    directives = {part.split()[0]: part.split()[1:] for part in policy.split("; ")}
    assert directives["script-src"] == ["'self'"]
    script = await client.get("/admin/static/admin.js", headers={"Authorization": ""})
    assert script.status_code == 200 and script.headers["content-type"].startswith("text/javascript")
    assert script.headers["cache-control"] == "no-cache"


async def test_admin_static_assets_are_served_from_an_allowlist(admin_client):
    client, _ = admin_client
    response = await client.get("/admin/static/react.production.min.js", headers={"Authorization": ""})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    font = await client.get("/admin/static/roboto-latin-400-normal.woff2")
    assert font.status_code == 200 and font.headers["content-type"] == "font/woff2"
    for name in ("README.md", "LICENSE-react.txt", "..%2Fadmin.py", "missing.js"):
        assert (await client.get("/admin/static/" + name)).status_code == 404


async def test_create_instance_requires_successful_authenticated_read(admin_client):
    client, instances = admin_client
    response = await client.post("/admin/api/instances", json={
        "name": "new-target", "base_url": "https://invalid.odoo.example.test", "api_key": "test-key",
    })
    assert response.status_code == 400
    assert instances.names(active_only=False) == ["demo"]

    response = await client.post("/admin/api/instances", json={
        "name": "new-target", "base_url": "https://valid.odoo.example.test", "api_key": "test-key",
    })
    assert response.status_code == 201
    assert instances.names(active_only=False) == ["demo", "new-target"]


async def test_update_instance_is_not_saved_when_credential_check_fails(admin_client):
    client, instances = admin_client
    response = await client.put("/admin/api/instances/demo", json={
        "base_url": "https://invalid.odoo.example.test", "database": "", "api_key": "",
        "clear_api_key": False,
    })
    assert response.status_code == 400
    record = instances.public_records()[0]
    assert record["base_url"] == "https://demo.odoo.example.test"
    assert record["api_key_configured"] is True


async def test_connection_test_accepts_user_with_several_companies(admin_client):
    client, instances = admin_client
    response = await client.put("/admin/api/instances/demo", json={
        "base_url": "https://multi-company.odoo.example.test", "database": "", "api_key": "",
        "clear_api_key": False,
    })
    assert response.status_code == 200
    assert instances.public_records()[0]["base_url"] == "https://multi-company.odoo.example.test"


async def test_api_key_removal_requires_deactivation_and_blocks_reactivation(admin_client):
    client, instances = admin_client
    response = await client.post("/admin/api/instances", json={
        "name": "other", "base_url": "https://other.odoo.example.test", "api_key": "other-key",
    })
    assert response.status_code == 201

    response = await client.put("/admin/api/instances/demo/status", json={"active": False})
    assert response.status_code == 200
    response = await client.put("/admin/api/instances/demo", json={
        "base_url": "https://demo.odoo.example.test", "database": "", "api_key": "",
        "clear_api_key": True,
    })
    assert response.status_code == 200
    assert instances.public_records()[0]["api_key_configured"] is False

    response = await client.put("/admin/api/instances/demo/status", json={"active": True})
    assert response.status_code == 400


MULTI = "https://multi-company.odoo.example.test"


async def _test_connection(client, **values):
    return await client.post("/admin/api/instances/test", json={
        "name": "demo", "base_url": MULTI, "api_key": "key", **values,
    })


async def test_connection_test_warns_about_several_companies_without_blocking(admin_client):
    client, _ = admin_client
    response = await _test_connection(client)
    data = response.json()
    assert response.status_code == 200
    assert data["username"] == "mcp-user" and data["companies"] == ["Alpha", "Beta"]
    assert "can access 2 companies: Alpha, Beta" in data["warning"]
    assert "not restricted" in data["warning"]

    data = (await _test_connection(client, company="Alpha")).json()
    assert "restricts this connection to 'Alpha'" in data["warning"]

    data = (await _test_connection(client, base_url="https://one.odoo.example.test")).json()
    assert data["warning"] is None


async def test_connection_test_rejects_a_company_the_user_cannot_access(admin_client):
    client, _ = admin_client
    response = await _test_connection(client, company="Gamma")
    assert response.status_code == 400
    assert "'Gamma' is not available" in response.json()["detail"]


async def test_connection_company_is_saved_kept_cleared_and_shown(admin_client):
    client, instances = admin_client

    async def save(**values):
        response = await client.put("/admin/api/instances/demo", json={
            "base_url": MULTI, "database": "", "api_key": "", "clear_api_key": False, **values,
        })
        assert response.status_code == 200
        return (await client.get("/admin/api/instances")).json()["records"][0]["company"]

    assert await save(company="Beta") == "Beta"
    assert instances.active_instances()["demo"].company == "Beta"
    reloaded = InstanceDirectory(str(instances.path), {})
    assert reloaded.active_instances()["demo"].company == "Beta"
    assert await save() == "Beta"  # a client that does not send the field keeps it
    access = (await client.get("/admin/api/instances/demo/access")).json()
    assert access == {"username": "mcp-user"}
    assert await save(company="") is None


async def test_connection_access_requires_an_administrator(admin_client):
    client, _ = admin_client
    response = await client.get("/admin/api/instances/demo/access", headers={"Authorization": "Bearer x"})
    assert response.status_code in (401, 403)


OWNER_TOKEN = "owner-session-token-that-is-long-enough"
SECOND_TOKEN = "second-admin-token-that-is-long-enough"
PAGE_HEADER = {ADMIN_REQUEST_HEADER: "1"}


@pytest.fixture
async def session_client(tmp_path):
    users = [MCPUser(name, hashlib.sha256(token.encode()).hexdigest(), frozenset({"administrator"}))
             for name, token in (("owner", OWNER_TOKEN), ("second", SECOND_TOKEN))]
    directory = UserDirectory(users, db_path=str(tmp_path / "users.sqlite3"), instance_names=["demo"])
    app = Starlette(routes=create_admin_routes(directory))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, directory


async def sign_in(client, token=OWNER_TOKEN):
    response = await client.post("/admin/api/session", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    return response


async def test_sign_in_opens_an_httponly_strict_session_cookie(session_client):
    client, _ = session_client
    response = await sign_in(client)
    assert response.json() == {"username": "owner", "expires_in": ADMIN_SESSION_SECONDS}
    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith(ADMIN_SESSION_COOKIE + "=")
    assert OWNER_TOKEN not in response.text and OWNER_TOKEN.lower() not in cookie
    for part in ("httponly", "samesite=strict", "path=/admin", f"max-age={ADMIN_SESSION_SECONDS}"):
        assert part in cookie
    assert (await client.get("/admin/api/session", headers=PAGE_HEADER)).json() == {"username": "owner"}
    assert (await client.get("/admin/api/users", headers=PAGE_HEADER)).status_code == 200


async def test_session_sign_in_needs_the_owner_token(session_client):
    client, _ = session_client
    assert (await client.post("/admin/api/session")).status_code == 401
    assert (await client.post("/admin/api/session", headers={"Authorization": "Bearer wrong"})).status_code == 401
    await sign_in(client)
    # An open session cannot renew itself: only the token signs in.
    assert (await client.post("/admin/api/session", headers=PAGE_HEADER)).status_code == 401


async def test_session_cookie_needs_the_page_header(session_client):
    client, _ = session_client
    await sign_in(client)
    for method, path in (("GET", "/admin/api/users"), ("POST", "/admin/api/users"),
                         ("GET", "/admin/api/session"), ("DELETE", "/admin/api/session")):
        response = await client.request(method, path, json={})
        assert response.status_code == 403
        assert response.json() == {"detail": "Missing admin request header"}
    assert (await client.get("/admin/api/users", headers=PAGE_HEADER)).status_code == 200


async def test_sign_out_ends_the_session(session_client):
    client, _ = session_client
    await sign_in(client)
    cookie = client.cookies.get(ADMIN_SESSION_COOKIE)
    response = await client.delete("/admin/api/session", headers=PAGE_HEADER)
    assert response.status_code == 204
    assert ADMIN_SESSION_COOKIE in response.headers["set-cookie"]
    client.cookies.set(ADMIN_SESSION_COOKIE, cookie, domain="test", path="/admin")
    assert (await client.get("/admin/api/users", headers=PAGE_HEADER)).status_code == 401


@pytest.mark.parametrize("change", ["rotate", "revoke", "demote"])
async def test_session_ends_when_its_user_changes(session_client, change):
    client, directory = session_client
    await sign_in(client)
    if change == "rotate":
        directory.rotate_token("owner")
    elif change == "revoke":
        directory.revoke_user("owner")
    else:
        directory.update_roles("owner", ["viewer"])
    expected = 403 if change == "demote" else 401
    assert (await client.get("/admin/api/users", headers=PAGE_HEADER)).status_code == expected
    # The session was dropped, so restoring the role does not bring it back.
    if change == "demote":
        directory.update_roles("owner", ["administrator"])
        assert (await client.get("/admin/api/users", headers=PAGE_HEADER)).status_code == 401


async def test_bearer_header_still_authenticates_scripts(session_client):
    client, _ = session_client
    response = await client.get("/admin/api/users", headers={"Authorization": f"Bearer {SECOND_TOKEN}"})
    assert response.status_code == 200
    # A bearer header never falls back to the cookie, even a wrong one.
    await sign_in(client)
    response = await client.get("/admin/api/users", headers={"Authorization": "Bearer wrong", **PAGE_HEADER})
    assert response.status_code == 401


def test_admin_sessions_expire_and_are_capped():
    now = [1000.0]
    sessions = AdminSessions(lifetime=60, clock=lambda: now[0])
    user = MCPUser("owner", "digest", frozenset({"administrator"}))
    sid = sessions.create(user)
    assert sessions.get(sid) == user and len(sid) >= 40
    now[0] += 60
    assert sessions.get(sid) is None
    first = sessions.create(user)
    for _ in range(MAX_ADMIN_SESSIONS):
        now[0] += 1
        sessions.create(user)
    assert sessions.get(first) is None
    assert len(sessions._sessions) == MAX_ADMIN_SESSIONS
