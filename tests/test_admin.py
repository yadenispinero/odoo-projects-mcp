import hashlib

import httpx
import pytest
from starlette.applications import Starlette

from odoo_mcp.admin import ADMIN_PAGE, ROLE_GROUPS, ROLE_LABELS, create_admin_routes
from odoo_mcp.auth import ROLE_TOOLS, MCPUser, UserDirectory
from odoo_mcp.config import InstanceDirectory, OdooInstance
from odoo_mcp.odoo_api import OdooApiError


def test_task_lifecycle_roles_are_exposed_in_admin_ui():
    roles = {role for group in ROLE_GROUPS for role in group["roles"]}
    assert {"task_editor", "task_archiver", "project_manager"} <= roles
    assert ROLE_LABELS["task_archiver"] == "Archive and restore tasks"


def test_every_role_is_listed_with_a_description_in_admin_ui():
    grouped = [role for group in ROLE_GROUPS for role in group["roles"]]
    assert len(grouped) == len(set(grouped))
    assert set(grouped) == set(ROLE_TOOLS)
    assert set(ROLE_LABELS) == set(ROLE_TOOLS)
    assert all(isinstance(text, str) and text.strip() for text in ROLE_LABELS.values())
    # The page reads the descriptions from the roles endpoint instead of keeping its own copy.
    assert "labels = data.labels" in ADMIN_PAGE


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
