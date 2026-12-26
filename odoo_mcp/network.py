"""Startup check of where the service is reachable, since it speaks plain HTTP.

Inside Docker the server always listens on 0.0.0.0, so Compose passes the host addresses it
publishes the ports on (``MCP_PUBLISHED_BIND``, ``MCP_PUBLISHED_ADMIN_BIND``). Outside Docker the
listening addresses (``MCP_HOST``, ``MCP_ADMIN_HOST``) are the ones that count.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping

PLAINTEXT_OPT_IN = "MCP_ALLOW_PLAINTEXT_HTTP"
TRUE_VALUES = frozenset({"1", "true", "yes"})


class NetworkExposureError(RuntimeError):
    """The configuration would expose tokens or the admin page beyond this host."""


def is_loopback(host: str) -> bool:
    """True only for addresses that stay on this host; an empty host means every interface."""
    name = host.strip().strip("[]")
    if name.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def check_network_exposure(env: Mapping[str, str]) -> str | None:
    """Refuse plain-HTTP exposure beyond loopback unless explicitly accepted.

    Returns a warning to log when ``/mcp`` is published beyond loopback with the opt-in, None when
    everything stays on loopback. Raises NetworkExposureError otherwise. The admin page is never
    allowed beyond loopback.
    """
    host = env.get("MCP_HOST") or "127.0.0.1"
    mcp_bind = env.get("MCP_PUBLISHED_BIND") or host
    admin_port = env.get("MCP_ADMIN_PORT")
    if admin_port:
        admin_bind = env.get("MCP_PUBLISHED_ADMIN_BIND") or env.get("MCP_ADMIN_HOST") or host
        if not is_loopback(admin_bind):
            raise NetworkExposureError(
                f"The admin page would be reachable on {admin_bind!r}. It must stay on loopback: "
                "set MCP_ADMIN_HOST=127.0.0.1 (Compose always publishes it on 127.0.0.1)."
            )
    if is_loopback(mcp_bind):
        return None
    if not admin_port:
        raise NetworkExposureError(
            f"/mcp would be published on {mcp_bind!r} and, without MCP_ADMIN_PORT, the admin page "
            "with it. Set MCP_ADMIN_PORT so the admin page gets its own loopback-only port."
        )
    if env.get(PLAINTEXT_OPT_IN, "").strip().lower() not in TRUE_VALUES:
        raise NetworkExposureError(
            f"/mcp would be published on {mcp_bind!r} over plain HTTP, so bearer tokens would travel "
            "unencrypted. Publish it on 127.0.0.1 and put a TLS reverse proxy in front (see "
            f"'Remote access with TLS' in README.md), or set {PLAINTEXT_OPT_IN}=1 to accept plain "
            "HTTP on a trusted network."
        )
    return (
        f"/mcp is published on {mcp_bind!r} over plain HTTP ({PLAINTEXT_OPT_IN} is set): bearer "
        "tokens travel unencrypted. Use this only on a trusted network, or put a TLS reverse "
        "proxy in front."
    )
