# Architecture and data flow

## Components

1. **MCP client:** an AI application or workflow runner (for example n8n or Apps Script) sends a named tool request over Streamable HTTP and authenticates with its own bearer token.
2. **MCP service:** a Python FastMCP server in stateless Streamable HTTP mode, returning one JSON response per POST. It validates the token, maps it to roles, checks tool and instance authorization, validates inputs, and selects an explicitly named Odoo target.
3. **Odoo connector:** sends a fixed model/method call to the configured JSON-2 endpoint (Odoo 19+) or XML-RPC endpoint (Odoo 15/18) over HTTPS, using a server-side API key and the company scope described below.
4. **Odoo:** applies its own access rights and record rules. This is the final data authorization layer.
5. **Access administration:** a local web page and its authenticated API manage MCP users, roles, instance scopes, and tokens in SQLite, and Odoo connections in a private JSON store. It is intended for local administration only.

### Code layout

| Module | Responsibility |
| --- | --- |
| `odoo_mcp/server.py` | Server setup, connection and company tools, and the project, task, Discuss, CRM, contact, mail template, Helpdesk, purchasing, website page, and blog tools |
| `odoo_mcp/assets.py` | Information asset register and software-asset maintenance request tools |
| `odoo_mcp/editorial.py` | Editorial Desk publication, variant, reference, channel, and catalog tools |
| `odoo_mcp/activity.py` | Mail activity follow-up tools |
| `odoo_mcp/marked_text.py` | Pure conversion of the content generator's marked text to HTML and translation terms |
| `odoo_mcp/odoo_api.py` | JSON-2 and XML-RPC connector, company scoping, language context, and Odoo error mapping |
| `odoo_mcp/auth.py` | Roles (`ROLE_TOOLS`), user directory, token digests, instance allowlists, and the bearer middleware for `/mcp` |
| `odoo_mcp/config.py` | Bootstrap instance file and the private instance store |
| `odoo_mcp/admin.py` | Admin page, its API, and the port separation middleware |

## Trust boundaries

```mermaid
flowchart LR
  subgraph ClientZone[Client environment]
    CLIENT[MCP client and its AI provider]
  end
  subgraph ServiceZone[Service host]
    ENTRY[Streamable HTTP endpoint /mcp]
    AUTH[Bearer authentication, role and instance checks]
    TOOLS[Allowlisted MCP tools]
    ADMIN[Admin page /admin, loopback port only]
    CONFIG[(Private instance store and secret files)]
    USERS[(SQLite users, roles, token digests)]
  end
  subgraph OdooZone[Customer Odoo environment]
    API[Odoo JSON-2 or XML-RPC API]
    DATA[Business records: projects, tasks, CRM, contacts, Helpdesk, purchasing, assets, editorial, website, blog]
  end
  OPERATOR[Local operator browser] -->|Owner token| ADMIN
  CLIENT -->|TLS required for remote deployment| ENTRY --> AUTH --> TOOLS
  TOOLS -->|HTTPS + technical account + company scope| API --> DATA
  TOOLS --> CONFIG
  AUTH --> USERS
  ADMIN --> USERS
  ADMIN --> CONFIG
  ADMIN -->|Connection tests| API
```

The service receives and returns Odoo business data. If a client forwards tool results to a hosted AI provider, that provider becomes part of the deployment's data flow and must be assessed separately.

## Company scope

Each business tool accepts an optional exact `company` name. Before the operation, the connector resolves it against `res.company` records visible to the configured Odoo user and sends `allowed_company_ids: [selected_id]` in the Odoo context. If exactly one company is available, it is selected automatically; if multiple are available and no name is supplied, the operation fails before accessing its target record. `list_companies` provides the available names. Odoo still controls access through its ACLs and record rules, and records configured as shared across companies may remain available. The Odoo multi-company guidance describes `allowed_company_ids` as the active company set and notes that shared records can be company-independent.

A connection can also be restricted to one company (`company` in the instance store, set on the admin page). The connector then uses that company on every call and rejects any other with `MCP_COMPANY_RESTRICTED`, including company IDs passed to Helpdesk team writes. The restriction lives in the MCP: the API key itself still reaches every company of its Odoo user, so the strongest separation also limits that user in Odoo. Connection tests are not tied to one company; they report the Odoo user and its companies and warn, without blocking, when it can access several.

## Tool contract

The server registers 134 named tools. There is no caller-supplied model/method pair, arbitrary SQL, or arbitrary Odoo domain in the public tool interface. Writable fields are allowlisted, and most tools check them against the instance's `fields_get` before writing. Relation IDs are validated against their scope. Every tool requires an explicit instance name and returns a documented JSON shape; errors carry a stable code. Permission errors name the refusing layer: `MCP_PERMISSION_DENIED` (missing MCP role or instance access) or `ODOO_PERMISSION_DENIED` (the Odoo connection user lacks the right). `check_odoo_connection` reads only Odoo's public version endpoint.

- **Projects and tasks:** search, read, create, update, archive, and restore; move tasks between stages and allowed states. Task reads resolve the estimation hours (`allocated_hours`, `effective_hours`, `remaining_hours`) through `fields_get`, because requesting a missing field fails, and return `priority` with Odoo's label. Writes accept planned hours, priority (checked against the instance's own selection), parent task, dependencies (`depend_on_ids`, replaced as a whole), and recurrence fields, all validated before writing.
- **Discuss and CRM:** `viewer` searches channels and reads date-bounded messages; the channel model is selected for the configured Odoo version. CRM opportunity search/read is available to `viewer`; `crm_editor` creates, edits, stages, archives, and restores opportunities.
- **Contacts and mail templates:** `partner_viewer` reads contacts and companies; `partner_editor` adds creation, edits, archiving, and reactivation. Three `mail_template_*` roles separate reading, editing, and translating templates; translations write only name, subject, and body in an explicit active language. `odoo_mcp/mail_content.py` checks every template write before it reaches Odoo: it refuses active content in the body and returns warnings for external images, dynamic expressions, and unescaped output.
- **Helpdesk:** support-ticket tools use `helpdesk.ticket` and allow search/read, reading the ticket's messages, and updates to subject, description, priority, team, stage, and assignee, including clearing the assignee. `helpdesk_config_editor` separately creates and edits teams and stages. They require an installed module that provides the model.
- **Purchasing:** operations use `purchase.order` and `purchase.order.line`. `purchase_manager` creates draft RFQs and edits only draft/sent RFQs; `purchase_approver` separately confirms them; `vendor_bill_creator` asks Odoo to create a draft supplier bill (`action_create_invoice`) only from a confirmed order with invoiceable quantity. Posting a bill is not exposed. XML-RPC uses the Odoo 15/18 field names while JSON-2 uses the Odoo 19 names; these paths need live verification against each target database, installed modules, and technical-user ACLs.
- **Mail activities:** tools use `mail.activity` and `mail.activity.type` under the separate `activity_editor` role. They search/read follow-ups by record or by type and date range, list activity types applicable to a model, and schedule, reschedule, reassign, or complete them. Each follow-up belongs to a specific record and a global or model-specific activity type; completing one posts a note to the record's chatter, after which Odoo 19 archives the activity, Odoo 17/18 archive it only for types with `keep_done` (deleting it otherwise), and Odoo 16 and earlier delete it. Only the models in `ACTIVITY_MODELS` (leads, contacts, projects, tasks, support tickets, purchase orders) are reachable. Dates use `YYYY-MM-DD`, and the activity type must exist and apply to the model before any write.
- **Information assets:** tools for the `xopgi_sam` register (Odoo 19) are limited to `is_software_asset` assets and software categories, with roles `asset_viewer`, `asset_editor`, `asset_archiver`, `asset_maintenance_editor`, and `asset_maintenance_archiver`. Asset owner fields are available only when `hr_maintenance` is installed. With the `maintenance` module, software-asset maintenance requests can be created, updated, staged, archived, and searched.
- **Editorial Desk:** tools require Odoo 19 JSON-2 and `xopgi_editorial_desk`. Separate roles read, edit content, edit catalogs and channels, schedule (only `action_schedule` on a variant that already has a future planned date), make non-approval state changes, and record publishing outcomes. Variant state is never written directly; Odoo enforces transitions, and approval stays a human action. Odoo user errors on editorial models map to stable codes decided from the states read before the call.
- **Website pages:** search, read, update content, and publish or unpublish with separate tools and roles. `get_page_texts`/`update_page_texts` read and change translatable text term by term without touching structure, and never edit a published page. `get_page_seo`/`update_page_seo` read and change SEO metadata per language; updates default to `dry_run=True`, match the old value exactly, and report length advisories without blocking.
- **Blog:** operations require an explicit website ID and scope reads and mutations to that website. Publication and unpublication are separate tools with separate permissions; creation always starts unpublished. Translations write with an explicit `lang` context, and only languages enabled on that website are accepted. Cover uploads are limited to public PNG, JPEG, or WebP attachments up to 5 MB and preserve existing cover properties. `blog_scheduler` can schedule publication at least ten minutes in the future. Until that date, Odoo hides a post only from the blog list; its URL, `/feed`, and `/sitemap.xml` already show it. Scheduling also sends Odoo's new-post notification to blog followers immediately.

The Odoo connector reads the connection user's context with `res.users.context_get` on the first model call and uses its `lang` as the default context for all calls in both protocols; explicit `context.lang` takes precedence. JSON-2 does not automatically use the user's language when the `context` argument is omitted: its API context is optional and defaults to an empty context, so it needs this same explicit language handling as XML-RPC. See [Odoo's JSON-2 API reference](https://www.odoo.com/documentation/19.0/developer/reference/external_api.html).

HTML blog content uses Odoo's term-level translation methods. Read the primary-language terms with `get_blog_post_translation_terms`, then pass only existing source terms and their translations as `content_terms` to `set_blog_post_translation`; other translatable fields are still written with the explicit language context.

Blog tools also accept the content generator's marked text (`content_format="marked_text"` on create/update, `content_marked_text` on `set_blog_post_translation`). `odoo_mcp/marked_text.py` is a pure conversion module: `H1:` becomes the name unless one is passed, `H2:`–`H6:` headings, `•`/`-`/`*` and numbered lines lists, other blocks paragraphs, and bare URLs links, after cleaning the Google Docs export and escaping `&`, `<` and `>`. It never adds or removes content, so selection and editorial decisions stay in the client. For translations, the module pairs translated blocks with the primary-language terms by position, following Odoo's term rule (each `a` element and the text before and after it are separate terms; inline formatting stays inside a term), and validates block count, block type and links per block before any write; mismatches return an error and nothing is written. An optional `lang` on `create_blog_post` and `update_blog_post` is validated against the website's primary language before any write and is then used as the write context, so the primary content never lands in another language.

## Administration page

- With `MCP_ADMIN_PORT` set, one server listens on two sockets: `/admin` is served only on the admin port and `/mcp` only on the MCP port, so Compose can publish the admin port on loopback alone.
- At startup, `odoo_mcp/network.py` checks where the ports are reachable: the addresses Compose publishes them on (`MCP_PUBLISHED_BIND`, `MCP_PUBLISHED_ADMIN_BIND`) or, outside Docker, the listening addresses. The service refuses to start if the admin page would leave loopback, or if `/mcp` would leave it over plain HTTP without `MCP_ALLOW_PLAINTEXT_HTTP=1`. Remote clients go through a TLS reverse proxy (see the README).
- The page sends the owner token once to `POST /admin/api/session`, which returns an `HttpOnly`, `SameSite=Strict` session cookie scoped to `/admin`; the page script never keeps the token. Sessions live in the service's memory for up to 8 hours (at most 50), end on sign-out or restart, and are dropped as soon as their user is revoked, loses the administrator role, or has the token rotated. Requests that use the cookie must carry the `X-Odoo-MCP-Admin: 1` header, which cross-site forms cannot send. Scripts can still call the API with the owner token as a Bearer header. The API requires the administrator role on every request.
- The page is a React and MUI application. React, ReactDOM, MUI, and the Roboto font are vendored under `odoo_mcp/static/admin` (versions, licenses, and npm integrity hashes in its README) and served from an allowlisted `/admin/static/<file>` route, together with the page's own script, `admin.js`. The page loads nothing from other origins and is sent with a same-origin `Content-Security-Policy` whose `script-src` is `'self'` only (no inline scripts), `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`.
- It manages users and roles (grouped by module), per-user instance scopes, token rotation and revocation, and Odoo connections. It follows the system color scheme, with a saved light/dark override.

## Configuration

- `odoo-instances.json` is the read-only bootstrap file. On first startup, its HTTPS URL, optional database, and resolved API key are copied to `mcp-state/odoo-instances.json` outside the repository. The private store is written with mode `0600`; subsequent changes use the admin page.
- `mcp-users.json` bootstraps the initial MCP identities, tool roles, and allowed instance names. `*` grants all current and future instances.
- Environment variables hold initial tokens and Odoo API keys used during bootstrap. Once the private instance store exists, API key changes must be made through the administration page.
- SQLite holds active/revoked user records and token digests after initial bootstrap.
- The admin page can add, edit, test, deactivate, and reactivate instances, and restrict one to a company. Creating or editing requires a successful minimal authenticated read; the server repeats that check during create/update requests. Removing a key requires deactivation, and keyless instances cannot be reactivated. The API key is never returned to the browser after saving. The page also checks each active connection live and shows its Odoo user.
- Docker Compose defaults to an ignored `./local` directory. Operators may set `MCP_CONNECTIONS_DIR` in their ignored Compose `.env` to keep configuration outside the repository. The image is built from the source at build time, so code changes need a rebuild, not a restart.

## Known design constraints

- Each MCP user has an instance allowlist, enforced on every tool call. The administrator role and admin page are still global to this service; this is a single-operator design, not tenant-separated administration.
- Existing SQLite users migrate with their previous all-instance behavior for compatibility. A wildcard user also receives access to instances added later; the admin page warns about this and operators should narrow scopes as needed.
- Odoo API keys in the persistent instance store are plaintext protected by filesystem permissions, not application-level encryption. Restrict access to the host data directory and include it only in encrypted, access-controlled backups.
- A shared technical Odoo identity means Odoo's audit trail does not identify each MCP user.
- The current web administration and static bearer token design is for local use. Remote access requires a separate identity and session design.
- Audit events, retention, backup, and recovery behavior need to be designed and implemented before production deployment.
