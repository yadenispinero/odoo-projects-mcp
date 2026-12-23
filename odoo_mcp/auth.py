from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from contextvars import ContextVar
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path


ROLE_TOOLS: dict[str, frozenset[str]] = {
    "viewer": frozenset(
        {
            "check_odoo_connection",
            "search_projects",
            "get_project",
            "search_tasks",
            "get_task",
            "search_support_tickets",
            "get_support_ticket",
            "get_support_ticket_messages",
            "list_helpdesk_teams",
            "list_helpdesk_stages",
            "search_discuss_channels",
            "get_discuss_channel_messages",
            "search_crm_opportunities",
            "get_crm_opportunity",
            "list_crm_stages",
            "search_pages",
            "get_page",
            "get_page_texts",
            "get_page_seo",
        }
    ),
    "task_editor": frozenset({
        "create_task", "update_task", "list_task_stages", "set_task_stage", "set_task_state",
    }),
    "task_archiver": frozenset({"archive_task", "unarchive_task"}),
    "support_ticket_editor": frozenset({"update_support_ticket"}),
    "helpdesk_config_editor": frozenset({
        "create_helpdesk_team", "update_helpdesk_team",
        "create_helpdesk_stage", "update_helpdesk_stage",
    }),
    "partner_viewer": frozenset({"search_partners", "get_partner"}),
    "partner_editor": frozenset({
        "search_partners", "get_partner", "create_partner", "update_partner",
        "archive_partner", "unarchive_partner",
    }),
    "mail_template_viewer": frozenset({"search_mail_templates", "get_mail_template", "list_mail_template_models",
                                        "get_mail_template_translation"}),
    "mail_template_editor": frozenset({"search_mail_templates", "get_mail_template", "list_mail_template_models",
                                        "create_mail_template", "update_mail_template",
                                        "archive_mail_template", "unarchive_mail_template"}),
    "mail_template_translator": frozenset({"get_mail_template_translation", "update_mail_template_translation"}),
    "crm_editor": frozenset({"create_crm_opportunity", "update_crm_opportunity", "set_crm_opportunity_stage",
                             "archive_crm_opportunity", "unarchive_crm_opportunity"}),
    "website_editor": frozenset({
        "update_page_content",
        "get_page_texts",
        "update_page_texts",
        "get_page_seo",
        "update_page_seo",
    }),
    "publisher": frozenset({"publish_page", "unpublish_page"}),
    "blog_editor": frozenset({
        "list_websites", "search_blogs", "update_blog", "search_blog_posts", "get_blog_post",
        "create_blog_post", "update_blog_post",
        "get_blog_post_translation_terms", "set_blog_post_translation", "set_blog_post_cover",
    }),
    "blog_publisher": frozenset({
        "list_websites", "search_blogs", "search_blog_posts", "get_blog_post",
        "publish_blog_post", "unpublish_blog_post",
    }),
    "blog_scheduler": frozenset({"schedule_blog_post"}),
    "asset_viewer": frozenset({
        "search_information_assets", "get_information_asset", "search_information_asset_categories",
        "list_information_asset_options", "search_information_asset_users",
        "search_information_asset_employees",
        "search_asset_maintenance_requests", "get_asset_maintenance_request",
        "list_maintenance_stages", "list_maintenance_teams",
    }),
    "asset_editor": frozenset({
        "search_information_assets", "get_information_asset", "search_information_asset_categories",
        "list_information_asset_options", "search_information_asset_users",
        "search_information_asset_employees",
        "create_information_asset", "update_information_asset",
        "create_information_asset_category", "update_information_asset_category",
    }),
    "asset_maintenance_editor": frozenset({
        "search_asset_maintenance_requests", "get_asset_maintenance_request",
        "list_maintenance_stages", "list_maintenance_teams",
        "create_asset_maintenance_request", "update_asset_maintenance_request",
        "set_asset_maintenance_request_stage", "set_asset_maintenance_request_kanban_state",
    }),
    "asset_maintenance_archiver": frozenset({
        "archive_asset_maintenance_request", "unarchive_asset_maintenance_request",
    }),
    "asset_archiver": frozenset({"archive_information_asset", "unarchive_information_asset"}),
    "activity_editor": frozenset({
        "list_activity_types", "search_activities", "create_activity",
        "update_activity", "mark_activity_done",
    }),
    "editorial_viewer": frozenset({"list_editorial_options", "get_editorial_planning_config", "search_editorial_publications",
        "get_editorial_publication", "search_editorial_variants", "get_editorial_variant"}),
    "editorial_editor": frozenset({"create_editorial_publication", "update_editorial_publication",
        "create_editorial_variant", "update_editorial_variant", "set_editorial_variant_planned_date",
        "create_editorial_reference", "archive_editorial_publication", "unarchive_editorial_publication",
        "list_editorial_options", "get_editorial_planning_config", "search_editorial_publications", "get_editorial_publication",
        "search_editorial_variants", "get_editorial_variant"}),
    "editorial_catalog_editor": frozenset({"create_editorial_channel", "update_editorial_channel",
        "create_editorial_catalog_item", "update_editorial_catalog_item", "list_editorial_options", "get_editorial_planning_config",
        "search_editorial_publications", "get_editorial_publication", "search_editorial_variants",
        "get_editorial_variant"}),
    "editorial_scheduler": frozenset({"schedule_editorial_variant", "list_editorial_options", "get_editorial_planning_config",
        "search_editorial_publications", "get_editorial_publication", "search_editorial_variants",
        "get_editorial_variant"}),
    "editorial_status_editor": frozenset({"set_editorial_variant_state", "list_editorial_options", "get_editorial_planning_config",
        "search_editorial_publications", "get_editorial_publication", "search_editorial_variants",
        "get_editorial_variant"}),
    "editorial_publisher": frozenset({"mark_editorial_variant_uploaded", "mark_editorial_variant_published",
        "mark_editorial_variant_error", "list_editorial_options", "get_editorial_planning_config", "search_editorial_publications",
        "get_editorial_publication", "search_editorial_variants", "get_editorial_variant"}),
    "purchase_viewer": frozenset({"search_purchase_orders", "get_purchase_order", "search_purchase_representatives"}),
    "purchase_manager": frozenset({
        "search_purchase_orders", "get_purchase_order", "search_purchase_representatives", "create_purchase_order",
        "update_purchase_order", "add_purchase_order_line", "update_purchase_order_line",
        "remove_purchase_order_line",
    }),
    "purchase_approver": frozenset({
        "search_purchase_orders", "get_purchase_order", "search_purchase_representatives", "confirm_purchase_order",
    }),
    "vendor_bill_creator": frozenset({
        "search_purchase_orders", "get_purchase_order", "search_purchase_representatives", "create_vendor_bill_from_purchase_order",
    }),
}
# Company discovery is read-only and needed so callers can select an allowed
# company before invoking any company-scoped tool.
for _role_name, _role_tools in tuple(ROLE_TOOLS.items()):
    ROLE_TOOLS[_role_name] = _role_tools | frozenset({"list_companies"})
ROLE_TOOLS["project_manager"] = frozenset(
    {"search_projects", "get_project", "create_project", "update_project", "archive_project",
     "unarchive_project", "list_task_stages", "list_companies"}
)
ROLE_TOOLS["administrator"] = frozenset().union(*ROLE_TOOLS.values())

# Bound by the HTTP auth middleware for the lifetime of each MCP request.
current_mcp_user: ContextVar["MCPUser | None"] = ContextVar("current_mcp_user", default=None)
current_user_directory: ContextVar["UserDirectory | None"] = ContextVar(
    "current_user_directory", default=None
)


@dataclass(frozen=True)
class MCPUser:
    username: str
    token_digest: str
    roles: frozenset[str]
    instances: frozenset[str] = frozenset({"*"})

    def can_use(self, tool_name: str) -> bool:
        return any(tool_name in ROLE_TOOLS[role] for role in self.roles)

    def can_access_instance(self, instance: str) -> bool:
        return "*" in self.instances or instance in self.instances


class UserDirectory:
    """SQLite-backed MCP identities, initially bootstrapped from a local config file."""

    def __init__(self, users: Iterable[MCPUser] = (), db_path: str | None = None,
                 instance_names: Iterable[str] | None = None):
        self.users = tuple(users)
        self.db_path = db_path
        self.instance_names = frozenset(instance_names) if instance_names is not None else None
        if self.db_path:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS mcp_users ("
                    "username TEXT PRIMARY KEY, token_digest TEXT NOT NULL UNIQUE, "
                    "roles_json TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, "
                    "instances_json TEXT NOT NULL DEFAULT '[\"*\"]')"
                )
                columns = {row[1] for row in db.execute("PRAGMA table_info(mcp_users)")}
                if "instances_json" not in columns:
                    db.execute(
                        "ALTER TABLE mcp_users ADD COLUMN instances_json TEXT NOT NULL DEFAULT '[\"*\"]'"
                    )
                count = db.execute("SELECT COUNT(*) FROM mcp_users").fetchone()[0]
                if count == 0:
                    db.executemany(
                        "INSERT INTO mcp_users(username, token_digest, roles_json, active, instances_json) "
                        "VALUES (?, ?, ?, 1, ?)",
                        [(u.username, u.token_digest, json.dumps(sorted(u.roles)),
                          json.dumps(sorted(u.instances))) for u in self.users],
                    )

    @classmethod
    def load(cls, path: str | None = None, *, required: bool = False,
             instance_names: Iterable[str] | None = None) -> UserDirectory:
        db_path = os.getenv("MCP_USER_DB")
        config_path = Path(path or os.getenv("MCP_USERS_FILE", "mcp-users.json"))

        # If the persistent store is already initialized, it is the source of truth.
        if db_path and Path(db_path).exists():
            with sqlite3.connect(db_path) as db:
                initialized = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_users'"
                ).fetchone()
                if initialized and db.execute("SELECT COUNT(*) FROM mcp_users").fetchone()[0] > 0:
                    return cls(db_path=db_path, instance_names=instance_names)

        if not config_path.exists():
            if required:
                raise ValueError(
                    f"MCP user configuration {str(config_path)!r} is missing; configure at least one user"
                )
            return cls((), db_path=db_path)

        raw = json.loads(config_path.read_text(encoding="utf-8"))
        entries = raw.get("users") if isinstance(raw, dict) else None
        if not isinstance(entries, dict) or not entries:
            raise ValueError("MCP user configuration must contain a non-empty 'users' object")

        users: list[MCPUser] = []
        seen_digests: set[str] = set()
        for username, entry in entries.items():
            if not isinstance(username, str) or not username.strip() or not isinstance(entry, dict):
                raise ValueError("Each MCP user must have a username and object configuration")
            token_env = entry.get("token_env")
            roles = entry.get("roles")
            instances = entry.get("instances", ["*"])
            if not isinstance(token_env, str) or not token_env:
                raise ValueError(f"MCP user {username!r} must specify token_env")
            validated_roles = validate_roles(roles)
            validated_instances = validate_instances(instances, instance_names)
            token = os.getenv(token_env, "")
            if len(token) < 32:
                raise ValueError(f"Environment variable {token_env} must contain a token of at least 32 characters")
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
            if digest in seen_digests:
                raise ValueError("Each MCP user must have a unique bearer token")
            seen_digests.add(digest)
            users.append(MCPUser(username, digest, validated_roles, validated_instances))

        return cls(users, db_path=db_path, instance_names=instance_names)

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path:
            raise RuntimeError("MCP user database is not configured")
        return sqlite3.connect(self.db_path, timeout=5)

    def _records(self) -> list[MCPUser]:
        if not self.db_path:
            return list(self.users)
        with self._connect() as db:
            rows = db.execute(
                "SELECT username, token_digest, roles_json, instances_json "
                "FROM mcp_users WHERE active=1 ORDER BY username"
            ).fetchall()
        return [MCPUser(name, digest, frozenset(json.loads(roles)), frozenset(json.loads(instances)))
                for name, digest, roles, instances in rows]

    def authenticate(self, token: str) -> MCPUser | None:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        for user in self._records():
            if hmac.compare_digest(user.token_digest, digest):
                return user
        return None

    def refresh_user(self, user: MCPUser) -> MCPUser | None:
        """Read the current active identity and permissions for an authenticated request."""
        for current in self._records():
            if (current.username == user.username
                    and hmac.compare_digest(current.token_digest, user.token_digest)):
                return current
        return None

    def list_users(self) -> list[dict[str, object]]:
        if not self.db_path:
            return [{"username": u.username, "roles": sorted(u.roles), "active": True,
                     "instances": sorted(u.instances)} for u in self._records()]
        with self._connect() as db:
            rows = db.execute(
                "SELECT username, roles_json, active, instances_json FROM mcp_users ORDER BY username"
            ).fetchall()
        return [
            {"username": name, "roles": json.loads(roles), "active": bool(active),
             "instances": json.loads(instances)}
            for name, roles, active, instances in rows
        ]

    def add_user(self, username: str, roles: object, instances: object) -> str:
        normalized_name = validate_username(username)
        validated_roles = validate_roles(roles)
        validated_instances = validate_instances(instances, self.instance_names)
        token = secrets.token_hex(32)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connect() as db:
            db.execute(
                "INSERT INTO mcp_users(username, token_digest, roles_json, active, instances_json) "
                "VALUES (?, ?, ?, 1, ?)",
                (normalized_name, digest, json.dumps(sorted(validated_roles)),
                 json.dumps(sorted(validated_instances))),
            )
        return token

    def update_instances(self, username: str, instances: object) -> None:
        validated_instances = validate_instances(instances, self.instance_names)
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE mcp_users SET instances_json=? WHERE username=? AND active=1",
                (json.dumps(sorted(validated_instances)), username),
            )
            if cursor.rowcount == 0:
                raise KeyError("User not found")

    def update_roles(self, username: str, roles: object) -> None:
        validated_roles = validate_roles(roles)
        with self._connect() as db:
            row = db.execute("SELECT roles_json FROM mcp_users WHERE username=? AND active=1", (username,)).fetchone()
            if row is None:
                raise KeyError("User not found")
            was_admin = "administrator" in json.loads(row[0])
            will_be_admin = "administrator" in validated_roles
            if was_admin and not will_be_admin:
                self._ensure_another_admin(db, username)
            db.execute(
                "UPDATE mcp_users SET roles_json=? WHERE username=?",
                (json.dumps(sorted(validated_roles)), username),
            )

    def rotate_token(self, username: str) -> str:
        token = secrets.token_hex(32)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE mcp_users SET token_digest=? WHERE username=? AND active=1",
                (digest, username),
            )
            if cursor.rowcount == 0:
                raise KeyError("User not found")
        return token

    def revoke_user(self, username: str) -> None:
        with self._connect() as db:
            row = db.execute("SELECT roles_json FROM mcp_users WHERE username=? AND active=1", (username,)).fetchone()
            if row is None:
                raise KeyError("User not found")
            if "administrator" in json.loads(row[0]):
                self._ensure_another_admin(db, username)
            db.execute("UPDATE mcp_users SET active=0 WHERE username=?", (username,))

    @staticmethod
    def _ensure_another_admin(db: sqlite3.Connection, username: str) -> None:
        rows = db.execute("SELECT username, roles_json FROM mcp_users WHERE active=1 AND username<>?", (username,)).fetchall()
        if not any("administrator" in json.loads(roles) for _, roles in rows):
            raise ValueError("Cannot remove or demote the last active administrator")


def validate_username(username: object) -> str:
    if not isinstance(username, str):
        raise ValueError("username must be a string")
    normalized = username.strip()
    if not normalized or len(normalized) > 64 or any(ord(char) < 33 for char in normalized):
        raise ValueError("username must be 1 to 64 visible characters")
    return normalized


def validate_roles(roles: object) -> frozenset[str]:
    if not isinstance(roles, list) or not roles or any(not isinstance(role, str) for role in roles):
        raise ValueError("roles must be a non-empty list")
    unknown_roles = set(roles) - ROLE_TOOLS.keys()
    if unknown_roles:
        raise ValueError(f"Unknown roles: {', '.join(sorted(unknown_roles))}")
    return frozenset(roles)


def validate_instances(instances: object, available: Iterable[str] | None = None) -> frozenset[str]:
    if not isinstance(instances, list) or not instances or any(not isinstance(name, str) for name in instances):
        raise ValueError("instances must be a non-empty list of configured instance names")
    values = {name.strip() for name in instances}
    if "" in values:
        raise ValueError("instance names must not be empty")
    if "*" in values and values != {"*"}:
        raise ValueError("'*' must be selected alone to allow all configured instances")
    if available is not None and "*" not in values:
        unknown_instances = values - set(available)
        if unknown_instances:
            raise ValueError(f"Unknown Odoo instances: {', '.join(sorted(unknown_instances))}")
    return frozenset(values)


def bearer_token(headers: Mapping[str, str] | None) -> str | None:
    if not headers:
        return None
    value = next((v for k, v in headers.items() if k.lower() == "authorization"), None)
    if not value:
        return None
    scheme, separator, token = value.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def require_tool_access(tool_name: str, instance: str | None = None) -> MCPUser:
    user = current_mcp_user.get()
    if user is None:
        raise PermissionError("Authentication required")
    directory = current_user_directory.get()
    if directory is not None:
        user = directory.refresh_user(user)
        if user is None:
            raise PermissionError("Authentication required")
    if not user.can_use(tool_name):
        raise PermissionError(
            f"MCP_PERMISSION_DENIED: User {user.username!r} is not allowed to use tool {tool_name!r}. "
            "None of this MCP user's roles include it; an MCP administrator can add one on the "
            "admin page. This is not an Odoo permission."
        )
    if instance is not None and not user.can_access_instance(instance):
        raise PermissionError(
            f"MCP_PERMISSION_DENIED: User {user.username!r} is not allowed to access Odoo instance "
            f"{instance!r}. An MCP administrator can allow it on the admin page."
        )
    return user


class BearerAuthMiddleware:
    """Require a configured bearer token on every HTTP request to the MCP route."""

    def __init__(self, app, directory: UserDirectory, mcp_path: str):
        self.app = app
        self.directory = directory
        self.mcp_path = mcp_path

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == self.mcp_path:
            headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope.get("headers", [])}
            token = bearer_token(headers)
            user = self.directory.authenticate(token) if token else None
            if user is None:
                body = b"Unauthorized"
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                    (b"www-authenticate", b"Bearer"),
                                    (b"content-length", str(len(body)).encode("ascii"))],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            user_context = current_mcp_user.set(user)
            directory_context = current_user_directory.set(self.directory)
            try:
                await self.app(scope, receive, send)
            finally:
                current_user_directory.reset(directory_context)
                current_mcp_user.reset(user_context)
            return
        await self.app(scope, receive, send)
