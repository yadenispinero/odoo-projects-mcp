from pathlib import Path

import pytest

from odoo_mcp import server
from odoo_mcp.network import PLAINTEXT_OPT_IN, NetworkExposureError, check_network_exposure, is_loopback

ROOT = Path(__file__).resolve().parents[1]
# The Compose service environment, as compose.yaml sets it with the default .env.
COMPOSE = {"MCP_HOST": "0.0.0.0", "MCP_PORT": "8000", "MCP_ADMIN_PORT": "8001",
           "MCP_PUBLISHED_BIND": "127.0.0.1", "MCP_PUBLISHED_ADMIN_BIND": "127.0.0.1"}


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.5", "localhost", "LOCALHOST", "::1", "[::1]"])
def test_loopback_addresses(host):
    assert is_loopback(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", "192.0.2.10", "[2001:db8::1]", "mcp.example.com"])
def test_other_addresses_are_not_loopback(host):
    assert not is_loopback(host)


def test_loopback_defaults_start_silently():
    assert check_network_exposure({}) is None
    assert check_network_exposure(COMPOSE) is None
    assert check_network_exposure({"MCP_HOST": "127.0.0.1", "MCP_ADMIN_PORT": "8001"}) is None


@pytest.mark.parametrize("env", [
    {**COMPOSE, "MCP_PUBLISHED_BIND": "0.0.0.0"},
    {**COMPOSE, "MCP_PUBLISHED_BIND": "192.0.2.10", PLAINTEXT_OPT_IN: "0"},
    {"MCP_HOST": "0.0.0.0", "MCP_ADMIN_PORT": "8001", "MCP_ADMIN_HOST": "127.0.0.1"},
])
def test_plain_http_beyond_loopback_is_refused_without_the_opt_in(env):
    with pytest.raises(NetworkExposureError, match="plain HTTP") as error:
        check_network_exposure(env)
    assert PLAINTEXT_OPT_IN in str(error.value) and "TLS reverse proxy" in str(error.value)


@pytest.mark.parametrize("value", ["1", "true", "YES", " yes "])
def test_opt_in_starts_with_a_warning(value):
    warning = check_network_exposure({**COMPOSE, "MCP_PUBLISHED_BIND": "0.0.0.0", PLAINTEXT_OPT_IN: value})
    assert warning and "unencrypted" in warning and "'0.0.0.0'" in warning


@pytest.mark.parametrize("env", [
    {"MCP_HOST": "0.0.0.0", "MCP_ADMIN_PORT": "8001", PLAINTEXT_OPT_IN: "1"},
    {**COMPOSE, "MCP_PUBLISHED_ADMIN_BIND": "0.0.0.0", PLAINTEXT_OPT_IN: "1"},
    {"MCP_HOST": "127.0.0.1", "MCP_ADMIN_PORT": "8001", "MCP_ADMIN_HOST": "192.0.2.10"},
])
def test_admin_page_never_leaves_loopback_even_with_the_opt_in(env):
    with pytest.raises(NetworkExposureError, match="admin page"):
        check_network_exposure(env)


def test_mcp_beyond_loopback_needs_a_separate_admin_port():
    # Without MCP_ADMIN_PORT the admin page shares the MCP port and would be published with it.
    with pytest.raises(NetworkExposureError, match="MCP_ADMIN_PORT"):
        check_network_exposure({"MCP_HOST": "0.0.0.0", PLAINTEXT_OPT_IN: "1"})


def test_main_refuses_to_start_before_loading_anything(monkeypatch):
    for name, value in {**COMPOSE, "MCP_PUBLISHED_BIND": "0.0.0.0"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(PLAINTEXT_OPT_IN, raising=False)
    monkeypatch.setattr(server, "load_instances", lambda: pytest.fail("configuration was loaded"))
    with pytest.raises(SystemExit) as error:
        server.main()
    assert str(error.value).startswith("Refusing to start: /mcp would be published on '0.0.0.0'")


def test_compose_passes_the_published_addresses():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "MCP_PUBLISHED_BIND: ${MCP_BIND:-127.0.0.1}" in compose
    assert "MCP_PUBLISHED_ADMIN_BIND: 127.0.0.1" in compose
    assert '"127.0.0.1:${MCP_ADMIN_PORT:-8001}:8001"' in compose
    assert "MCP_ALLOW_PLAINTEXT_HTTP: ${MCP_ALLOW_PLAINTEXT_HTTP:-}" in compose
