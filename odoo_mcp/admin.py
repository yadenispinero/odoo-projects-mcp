from __future__ import annotations

import secrets
import time
from pathlib import Path

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .auth import MCPUser, UserDirectory, bearer_token
from .config import InstanceDirectory
from .odoo_api import OdooApiError, OdooJson2


ROLE_GROUPS = [
    {"module": "Projects", "roles": ["project_manager"]},
    {"module": "Tasks", "roles": ["task_editor", "task_archiver"]},
    {"module": "Support", "roles": ["support_ticket_editor", "helpdesk_config_editor"]},
    {"module": "CRM", "roles": ["crm_editor"]},
    {"module": "Contacts", "roles": ["partner_viewer", "partner_editor"]},
    {"module": "Email templates", "roles": ["mail_template_viewer", "mail_template_editor", "mail_template_translator"]},
    {"module": "Purchasing and billing", "roles": ["purchase_viewer", "purchase_manager", "purchase_approver", "vendor_bill_creator"]},
    {"module": "Website", "roles": ["website_editor", "publisher"]},
    {"module": "Blog", "roles": ["blog_editor", "blog_publisher", "blog_scheduler"]},
    {"module": "Activities", "roles": ["activity_editor"]},
    {"module": "Information assets", "roles": ["asset_viewer", "asset_editor", "asset_archiver", "asset_maintenance_editor", "asset_maintenance_archiver"]},
    {"module": "Editorial Desk", "roles": ["editorial_viewer", "editorial_editor", "editorial_catalog_editor", "editorial_scheduler", "editorial_status_editor", "editorial_publisher"]},
    {"module": "General access", "roles": ["viewer", "administrator"]},
]


# Descriptions shown next to each role in the admin page; every role in ROLE_GROUPS needs one.
ROLE_LABELS = {
    "viewer": "View projects, tasks, tickets, Discuss channels, CRM opportunities, and pages",
    "crm_editor": "Create, edit, change the stage of, archive, and restore CRM opportunities",
    "partner_viewer": "View contacts and companies",
    "partner_editor": "View, create, edit, archive, and restore contacts and companies",
    "mail_template_viewer": "View email templates and Odoo models",
    "mail_template_editor": "View, create, edit, archive, and restore email templates",
    "mail_template_translator": "View and update the translated name, subject, and content of templates",
    "task_editor": "Create and update tasks, change stages and states",
    "task_archiver": "Archive and restore tasks",
    "support_ticket_editor": "Edit subject, description, priority, team, stage, and assignee; remove the assignee",
    "helpdesk_config_editor": "Create and edit Helpdesk stages and teams",
    "purchase_viewer": "View purchase orders, vendors, lines, and amounts",
    "purchase_manager": "Create RFQs, edit draft orders, and manage their lines",
    "purchase_approver": "Confirm RFQs and turn them into purchase orders",
    "vendor_bill_creator": "Create draft vendor bills from the billable lines of an order",
    "website_editor": "Edit page content",
    "publisher": "Publish and unpublish pages",
    "blog_editor": "Search, read, create, and edit blog posts",
    "blog_publisher": "Publish and unpublish blog posts",
    "blog_scheduler": "Schedule blog posts for a future date",
    "project_manager": "View, create, update, archive, and restore projects; view task stages",
    "activity_editor": "Search and read mail activity follow-ups and list activity types; create, reschedule, reassign, or complete follow-ups",
    "asset_viewer": "Search and read information assets, categories, options, users, employees, and software-asset maintenance requests",
    "asset_editor": "Asset viewer tools plus create and update information assets and asset categories",
    "asset_archiver": "Archive and reactivate information assets",
    "asset_maintenance_editor": "Create, update, and set the stage or kanban state of software-asset maintenance requests",
    "asset_maintenance_archiver": "Archive and reactivate software-asset maintenance requests",
    "editorial_viewer": "List Editorial Desk catalogs; search and read publications and variants",
    "editorial_editor": "Editorial viewer tools plus create and update publications and variants, set planned dates, link external references, and archive or restore publications",
    "editorial_catalog_editor": "Editorial viewer tools plus create and update channels and catalog records (subjects, strategies, audiences, formats, brands, publishers, story types, campaigns)",
    "editorial_scheduler": "Editorial viewer tools plus schedule an approved variant that already has a future planned date",
    "editorial_status_editor": "Editorial viewer tools plus move variants to ready, written, waiting, discarded, or draft; never approve",
    "editorial_publisher": "Editorial viewer tools plus mark variants uploaded, published, or errored",
    "administrator": "All permissions available in the MCP",
}


ADMIN_PAGE = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <title>Odoo MCP · Administration</title>
  <style>
    @font-face { font-family: 'Roboto'; font-style: normal; font-display: swap; font-weight: 300; src: url('/admin/static/roboto-latin-300-normal.woff2') format('woff2'); }
    @font-face { font-family: 'Roboto'; font-style: normal; font-display: swap; font-weight: 400; src: url('/admin/static/roboto-latin-400-normal.woff2') format('woff2'); }
    @font-face { font-family: 'Roboto'; font-style: normal; font-display: swap; font-weight: 500; src: url('/admin/static/roboto-latin-500-normal.woff2') format('woff2'); }
    @font-face { font-family: 'Roboto'; font-style: normal; font-display: swap; font-weight: 700; src: url('/admin/static/roboto-latin-700-normal.woff2') format('woff2'); }
  </style>
  <script src="/admin/static/react.production.min.js"></script>
  <script src="/admin/static/react-dom.production.min.js"></script>
  <script src="/admin/static/material-ui.production.min.js"></script>
</head>
<body>
  <div id="root"></div>
  <datalist id="company-suggestions"></datalist>
  <script src="/admin/static/admin.js"></script>
</body>
</html>"""



# Files the admin page loads from the MCP itself; see odoo_mcp/static/admin/README.md.
ADMIN_STATIC_DIR = Path(__file__).parent / "static" / "admin"
ADMIN_ASSETS = {
    "admin.js": "text/javascript",
    "react.production.min.js": "text/javascript",
    "react-dom.production.min.js": "text/javascript",
    "material-ui.production.min.js": "text/javascript",
    "roboto-latin-300-normal.woff2": "font/woff2",
    "roboto-latin-400-normal.woff2": "font/woff2",
    "roboto-latin-500-normal.woff2": "font/woff2",
    "roboto-latin-700-normal.woff2": "font/woff2",
}
# Written for this project, not vendored.
ADMIN_OWN_ASSETS = frozenset({"admin.js"})
# The page only talks to its own origin and runs only scripts served by the MCP; MUI injects style elements.
ADMIN_PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class AdminPortMiddleware:
    """Serve the admin page only on its own listening port and the MCP only on the others."""

    def __init__(self, app, admin_port: int | None):
        self.app = app
        self.admin_port = admin_port

    async def __call__(self, scope, receive, send):
        if self.admin_port is not None and scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            admin_path = path == "/admin" or path.startswith("/admin/")
            server_port = (scope.get("server") or (None, None))[1]
            if admin_path != (server_port == self.admin_port):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = b"Not Found"
                await send({"type": "http.response.start", "status": 404,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                        (b"content-length", str(len(body)).encode("ascii"))]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


# The page trades the owner token for this session once, so no script in the page can read the token.
ADMIN_SESSION_COOKIE = "odoo_mcp_admin_session"
ADMIN_SESSION_SECONDS = 8 * 3600
MAX_ADMIN_SESSIONS = 50
# Requests that use the session cookie must carry this header; cross-site forms cannot set it.
ADMIN_REQUEST_HEADER = "x-odoo-mcp-admin"


class AdminSessions:
    """In-memory admin page sessions; a restart signs every administrator out."""

    def __init__(self, lifetime: int = ADMIN_SESSION_SECONDS, clock=time.monotonic):
        self.lifetime = lifetime
        self.clock = clock
        self._sessions: dict[str, tuple[MCPUser, float]] = {}

    def _prune(self) -> None:
        now = self.clock()
        for sid in [sid for sid, (_, expires) in self._sessions.items() if expires <= now]:
            del self._sessions[sid]

    def create(self, user: MCPUser) -> str:
        self._prune()
        while len(self._sessions) >= MAX_ADMIN_SESSIONS:
            oldest = min(self._sessions, key=lambda sid: self._sessions[sid][1])
            del self._sessions[oldest]
        sid = secrets.token_urlsafe(32)
        self._sessions[sid] = (user, self.clock() + self.lifetime)
        return sid

    def get(self, sid: str) -> MCPUser | None:
        self._prune()
        entry = self._sessions.get(sid)
        return entry[0] if entry else None

    def drop(self, sid: str | None) -> None:
        if sid:
            self._sessions.pop(sid, None)


def _unauthenticated() -> JSONResponse:
    return JSONResponse({"detail": "Authentication required"}, status_code=401,
                        headers={"WWW-Authenticate": "Bearer"})


async def _authorized_admin(request: Request, directory: UserDirectory, sessions: AdminSessions | None = None):
    """Accept the owner token as a Bearer header (scripts) or the page's session cookie."""
    token = bearer_token(request.headers)
    sid = request.cookies.get(ADMIN_SESSION_COOKIE)
    if token:
        user = directory.authenticate(token)
    elif sid and sessions is not None:
        if request.headers.get(ADMIN_REQUEST_HEADER) != "1":
            return None, JSONResponse({"detail": "Missing admin request header"}, status_code=403)
        user = sessions.get(sid)
        # A revoked, rotated, or demoted user loses the session at once.
        user = directory.refresh_user(user) if user else None
        if user is None or "administrator" not in user.roles:
            sessions.drop(sid)
    else:
        user = None
    if user is None:
        return None, _unauthenticated()
    if "administrator" not in user.roles:
        return None, JSONResponse({"detail": "Administrator role required"}, status_code=403)
    return user, None


def _name_list(names: list[str], limit: int = 10) -> str:
    shown = ", ".join(names[:limit])
    return shown + (f", and {len(names) - limit} more" if len(names) > limit else "")


def _company_warning(login: str | None, companies: list[str], restricted: str | None) -> str | None:
    """Warn about a connection whose Odoo user reaches several companies; never blocks it."""
    if len(companies) < 2:
        return None
    user = f"Odoo user {login!r}" if login else "This Odoo user"
    found = f"{user} can access {len(companies)} companies: {_name_list(companies)}."
    if restricted:
        return (f"{found} The MCP restricts this connection to {restricted!r}, but the API key "
                "itself still reaches the others.")
    return (f"{found} This connection is not restricted to one, so every call must name the "
            "company. To restrict it, fill in Company and test again.")


def create_admin_routes(directory: UserDirectory, instance_names=(),
                        instance_directory: InstanceDirectory | None = None, on_instances_changed=None) -> list[Route]:
    configured_instances = sorted(set(instance_names))
    sessions = AdminSessions()

    def refresh_instances() -> None:
        if instance_directory is None:
            return
        active = instance_directory.active_instances()
        directory.instance_names = frozenset(instance_directory.names(active_only=False))
        if on_instances_changed:
            on_instances_changed(active)

    async def page(request: Request) -> Response:
        return HTMLResponse(ADMIN_PAGE, headers=ADMIN_PAGE_HEADERS)

    async def static_asset(request: Request) -> Response:
        name = request.path_params["name"]
        media_type = ADMIN_ASSETS.get(name)
        if media_type is None:
            return Response("Not Found", status_code=404, media_type="text/plain")
        # The page's own script changes with each release, so the browser revalidates it.
        cache = "no-cache" if name in ADMIN_OWN_ASSETS else "public, max-age=86400"
        return FileResponse(ADMIN_STATIC_DIR / name, media_type=media_type, headers={
            "Cache-Control": cache, "X-Content-Type-Options": "nosniff",
        })

    async def create_session(request: Request) -> Response:
        # Only the owner token signs in; an existing session cannot extend itself.
        if not bearer_token(request.headers):
            return _unauthenticated()
        user, error = await _authorized_admin(request, directory)
        if error:
            return error
        response = JSONResponse({"username": user.username, "expires_in": sessions.lifetime})
        response.set_cookie(ADMIN_SESSION_COOKIE, sessions.create(user), max_age=sessions.lifetime,
                            path="/admin", httponly=True, samesite="strict")
        return response

    async def read_session(request: Request) -> Response:
        if bearer_token(request.headers):
            return _unauthenticated()
        user, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        return JSONResponse({"username": user.username})

    async def delete_session(request: Request) -> Response:
        if request.headers.get(ADMIN_REQUEST_HEADER) != "1":
            return JSONResponse({"detail": "Missing admin request header"}, status_code=403)
        sessions.drop(request.cookies.get(ADMIN_SESSION_COOKIE))
        response = Response(status_code=204)
        response.delete_cookie(ADMIN_SESSION_COOKIE, path="/admin", httponly=True, samesite="strict")
        return response

    async def list_roles(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        return JSONResponse({"groups": ROLE_GROUPS, "labels": ROLE_LABELS})

    async def list_users(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        return JSONResponse({"users": directory.list_users()})

    async def list_instances(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        if instance_directory:
            records = instance_directory.public_records()
            active_names = instance_directory.names(active_only=True)
        else:
            records = [{"name": name, "base_url": "", "database": None,
                        "active": True, "api_key_configured": False} for name in configured_instances]
            active_names = configured_instances
        wildcard_users = sum(
            1 for user in directory.list_users()
            if user["active"] and "*" in user.get("instances", [])
        )
        return JSONResponse({"instances": active_names, "records": records, "wildcard_users": wildcard_users})

    async def test_instance(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        if instance_directory is None:
            return JSONResponse({"detail": "Instance management is not enabled"}, status_code=501)
        try:
            body = await request.json()
            clear_api_key = body.get("clear_api_key", False)
            if not isinstance(clear_api_key, bool):
                raise ValueError("clear_api_key must be true or false")
            instance = instance_directory.candidate(
                body.get("name"), body.get("base_url"), body.get("database"), body.get("api_key"),
                clear_api_key, body.get("api_type", "json2"), body.get("username"), body.get("company"),
            )
            access = await verify_credentials(instance)
        except (ValueError, TypeError, OdooApiError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        return JSONResponse({
            "message": "Connection and authenticated read succeeded."
            + (f" Odoo user: {access['username']}." if access["username"] else ""),
            **access,
        })

    async def verify_credentials(instance) -> dict:
        """Test a connection and describe the Odoo user and companies behind it."""
        # A connection test is not tied to one company, so users with several must pass it too.
        api = OdooJson2(instance, enforce_company=False)
        try:
            await api.test_credentials()
            companies = [str(item["name"]) for item in await api.accessible_companies()]
            login = await api.user_login()
        finally:
            await api.close()
        if not companies:
            raise OdooApiError("The Odoo user cannot access any company")
        if instance.company and companies.count(instance.company) != 1:
            raise OdooApiError(
                f"Company {instance.company!r} is not available to this Odoo user. "
                f"Available: {_name_list(companies)}"
            )
        return {"username": login, "companies": companies,
                "warning": _company_warning(login, companies, instance.company)}

    async def instance_access(request: Request) -> Response:
        """Live check of a saved connection and its Odoo user."""
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        if instance_directory is None:
            return JSONResponse({"detail": "Instance management is not enabled"}, status_code=501)
        instance = instance_directory.active_instances().get(request.path_params["name"])
        if instance is None:
            return JSONResponse({"detail": "Instance not found or inactive"}, status_code=404)
        try:
            # Companies are left out: the user's access can change in Odoo at any time.
            return JSONResponse({"username": (await verify_credentials(instance))["username"]})
        except OdooApiError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    async def create_instance(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        if instance_directory is None:
            return JSONResponse({"detail": "Instance management is not enabled"}, status_code=501)
        try:
            body = await request.json()
            instance = instance_directory.candidate(
                body.get("name"), body.get("base_url"), body.get("database"), body.get("api_key"),
                False, body.get("api_type", "json2"), body.get("username"), body.get("company")
            )
            if instance.name in instance_directory.names(active_only=False):
                return JSONResponse({"detail": "That instance name already exists"}, status_code=409)
            await verify_credentials(instance)
            instance_directory.save(instance)
            refresh_instances()
        except (ValueError, TypeError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except OdooApiError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except OSError:
            return JSONResponse({"detail": "Could not securely save the instance configuration"}, status_code=500)
        return JSONResponse({"created": True}, status_code=201)

    async def update_instance(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        if instance_directory is None:
            return JSONResponse({"detail": "Instance management is not enabled"}, status_code=501)
        try:
            body = await request.json()
            clear_api_key = body.get("clear_api_key", False)
            if not isinstance(clear_api_key, bool):
                raise ValueError("clear_api_key must be true or false")
            name = request.path_params["name"]
            if name not in instance_directory.names(active_only=False):
                return JSONResponse({"detail": "Instance not found"}, status_code=404)
            current = next(record for record in instance_directory.public_records() if record["name"] == name)
            if clear_api_key and current["active"]:
                raise ValueError("Deactivate an instance before removing its API key")
            if body.get("name", name) != name:
                raise ValueError("Instance names cannot be changed; add a new name and deactivate the old instance")
            instance = instance_directory.candidate(
                name, body.get("base_url"), body.get("database"), body.get("api_key"),
                clear_api_key, body.get("api_type", current.get("api_type", "json2")),
                body.get("username", current.get("username")), body.get("company"),
            )
            if not clear_api_key:
                await verify_credentials(instance)
            instance_directory.save(instance, clear_api_key=clear_api_key)
            refresh_instances()
        except KeyError:
            return JSONResponse({"detail": "Instance not found"}, status_code=404)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except OdooApiError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except OSError:
            return JSONResponse({"detail": "Could not securely save the instance configuration"}, status_code=500)
        return JSONResponse({"updated": True})

    async def set_instance_status(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        if instance_directory is None:
            return JSONResponse({"detail": "Instance management is not enabled"}, status_code=501)
        try:
            body = await request.json()
            active = body.get("active")
            if not isinstance(active, bool):
                raise ValueError("active must be true or false")
            if active:
                record = next((
                    item for item in instance_directory.public_records()
                    if item["name"] == request.path_params["name"]
                ), None)
                if record is None:
                    raise KeyError(request.path_params["name"])
                if not record["api_key_configured"]:
                    raise ValueError("Configure and test an API key before reactivating this instance")
            instance_directory.set_active(request.path_params["name"], active)
            refresh_instances()
        except KeyError:
            return JSONResponse({"detail": "Instance not found"}, status_code=404)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except OSError:
            return JSONResponse({"detail": "Could not securely save the instance configuration"}, status_code=500)
        return JSONResponse({"updated": True})

    async def create_user(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        try:
            body = await request.json()
            requested_instances = body.get("instances")
            if (instance_directory and isinstance(requested_instances, list)
                    and "*" not in requested_instances):
                inactive = set(requested_instances) - set(instance_directory.names(active_only=True))
                if inactive:
                    raise ValueError("New users can only be assigned to active Odoo instances")
            token = directory.add_user(body.get("username"), body.get("roles"), body.get("instances"))
        except (ValueError, TypeError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except Exception as exc:
            if "UNIQUE constraint failed" in str(exc):
                return JSONResponse({"detail": "That username already exists"}, status_code=409)
            raise
        return JSONResponse({"username": body["username"].strip(), "token": token}, status_code=201)

    async def update_user(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        try:
            body = await request.json()
            directory.update_roles(request.path_params["username"], body.get("roles"))
        except KeyError:
            return JSONResponse({"detail": "User not found"}, status_code=404)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        return JSONResponse({"updated": True})

    async def update_instances(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        try:
            body = await request.json()
            directory.update_instances(request.path_params["username"], body.get("instances"))
        except KeyError:
            return JSONResponse({"detail": "User not found"}, status_code=404)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        return JSONResponse({"updated": True})

    async def revoke_user(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        try:
            directory.revoke_user(request.path_params["username"])
        except KeyError:
            return JSONResponse({"detail": "User not found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        return Response(status_code=204)

    async def rotate_token(request: Request) -> Response:
        _, error = await _authorized_admin(request, directory, sessions)
        if error:
            return error
        try:
            token = directory.rotate_token(request.path_params["username"])
        except KeyError:
            return JSONResponse({"detail": "User not found"}, status_code=404)
        return JSONResponse({"token": token})

    return [
        Route("/admin", page, methods=["GET"]),
        Route("/admin/", page, methods=["GET"]),
        Route("/admin/static/{name:str}", static_asset, methods=["GET"]),
        Route("/admin/api/session", create_session, methods=["POST"]),
        Route("/admin/api/session", read_session, methods=["GET"]),
        Route("/admin/api/session", delete_session, methods=["DELETE"]),
        Route("/admin/api/roles", list_roles, methods=["GET"]),
        Route("/admin/api/instances/test", test_instance, methods=["POST"]),
        Route("/admin/api/instances", list_instances, methods=["GET"]),
        Route("/admin/api/instances", create_instance, methods=["POST"]),
        Route("/admin/api/instances/{name:str}/access", instance_access, methods=["GET"]),
        Route("/admin/api/instances/{name:str}/status", set_instance_status, methods=["PUT"]),
        Route("/admin/api/instances/{name:str}", update_instance, methods=["PUT"]),
        Route("/admin/api/users", list_users, methods=["GET"]),
        Route("/admin/api/users", create_user, methods=["POST"]),
        Route("/admin/api/users/{username:str}/instances", update_instances, methods=["PUT"]),
        Route("/admin/api/users/{username:str}", update_user, methods=["PATCH"]),
        Route("/admin/api/users/{username:str}", revoke_user, methods=["DELETE"]),
        Route("/admin/api/users/{username:str}/rotate-token", rotate_token, methods=["POST"]),
    ]
