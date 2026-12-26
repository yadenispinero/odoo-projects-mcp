# Threat model

This is a working threat model for the prototype, not a security assessment or certification. It should be revisited when the deployment, clients, data, or trust boundaries change.

## Assets

- Odoo API keys, MCP bearer tokens, and the owner token used to sign in to the admin page.
- Business content returned by tools: projects, tasks, Discuss messages, CRM opportunities, contacts and companies, mail templates and follow-up activities, support tickets and their messages, purchase orders and supplier bills, the information asset register, Editorial Desk publications and references, website pages, and blog posts.
- Integrity of those records, including publication, scheduling, approval, and archive state.
- User-to-role assignments, per-user instance allowlists, and connection configuration, including company restrictions.
- Availability and integrity of the service and its SQLite user database.

## Entry points and trust boundaries

- Streamable HTTP MCP endpoint (`/mcp`).
- Local web administration page (`/admin`), its authenticated API, and its static assets, served on a separate port that Compose publishes on loopback only.
- The admin page's browser context, which holds an `HttpOnly` session cookie while signed in; the page script never keeps the owner token.
- Configuration files, environment variables, Docker mounts, and SQLite state.
- Outbound HTTPS calls to each configured Odoo instance.
- Tool output returned to the MCP client and potentially onward to an AI provider.

## Threats and current controls

| Threat | Current control | Remaining work |
| --- | --- | --- |
| Stolen MCP token | Per-user tokens, role checks, token rotation and revocation | Expiry, rate limits, monitoring, and remote identity integration |
| Excessive tool access | Named tools, role-to-tool mapping, and per-user instance allowlists; permission errors name the refusing layer (`MCP_PERMISSION_DENIED` or `ODOO_PERMISSION_DENIED`) | Add automated authorization-matrix checks and verify revocation/role changes under load |
| Arbitrary database access | No generic SQL or model-call tool; model/method/fields are set by code; writable fields are allowlisted and relation IDs checked against their scope | Keep allowlists covered by security tests during future tool additions |
| Unauthorized Odoo access | Server-side API key, HTTPS-only configured URL, Odoo ACLs/record rules, authenticated credential test on instance setup | Per-customer technical identities and credential rotation strategy |
| Accidental page publication or overwrite | Separate editor and publisher roles; publish/unpublish are explicit tools; page text edits match the current text exactly and never touch a published page; SEO updates default to `dry_run` and match the old value per language | Add change preview for content edits, a confirmation workflow, and recovery/versioning guidance |
| Accidental task or project lifecycle change | Task archiving has a separate role; task states are allowlisted; archive tools only write `active`; project lifecycle actions are limited to project managers | Add change preview and audit events for lifecycle changes |
| Unauthorized or accidental support-ticket changes | Ticket writes use a separate role and a fixed field allowlist; Odoo ACLs and record rules still apply | Verify ticket field availability, role boundaries, and team/stage behavior on each supported Odoo deployment |
| Unauthorized or accidental purchasing changes | RFQ creation/edit, order confirmation, and draft vendor-bill generation use separate roles; edits are restricted to draft/sent RFQs and Odoo ACLs still apply | Verify tool roles, purchase module fields, receipt/invoice behavior, and technical-user ACLs on Odoo 15, 18, and 19 |
| Cross-company reads or writes | Company-scoped tool calls resolve an allowed company and set `allowed_company_ids` to that company; multi-company requests without a choice fail closed; a connection can be restricted to one company, and any other company (including company IDs in Helpdesk team writes) is refused with `MCP_COMPANY_RESTRICTED`; connection tests warn when the Odoo user can access several companies | The restriction lives in the MCP, not in the API key: also limit the Odoo user to the intended companies; verify each installed module's record rules and shared-record behavior |
| Accidental blog publication or cross-site editing | Separate blog editor and publisher roles, explicit website ID, post field allowlists, and forced-unpublished creation | Verify site isolation and publish permissions against Odoo 18 and 19 staging instances |
| Overwriting another blog language or uploading unsafe cover data | Translation writes carry a language context; enabled website languages are checked; cover data is signature-checked, size-limited, and attached as public content only to the scoped post | Exercise language isolation against both live Odoo versions; verify anonymous access and sanitization for uploaded media |
| Mail template misuse | Separate viewer, editor, and translator roles; template models must exist; bodies with scripts, frames, embedded objects, forms, `base`/`meta`/`link` tags, event handlers, or `javascript:`-style URLs are refused before any write; writes return warnings for external images (possible tracking), expressions Odoo evaluates when rendering, and unescaped `t-raw` output; Odoo decides who may save dynamic content (`mail.group_mail_template_editor`), renders it in its own sandbox, and applies its ACLs | Dynamic expressions and recipient fields are warned about, not refused: review templates before they send mail, and keep the Odoo technical user out of the template editor group unless it needs dynamic content |
| Unscoped follow-up activities | Activity tools reach only the models in `ACTIVITY_MODELS`; the activity type must exist and apply to the model; a separate `activity_editor` role | Verify record rules for each reachable model on every deployment |
| Unauthorized or accidental asset register changes | Tools are limited to software assets and categories; separate viewer, editor, archiver, and maintenance roles; relation IDs are checked against their scope; credential fields hold a location, never the secret | Verify the module version and `hr_maintenance` behavior on each deployment; callers must not send secrets in text fields |
| Editorial approval bypass or unwanted state changes | Variant state is never written directly; state methods run only for caller-supplied IDs and Odoo enforces transitions; scheduling needs a future planned date already set; approval stays a human action; edits to published or discarded variants are refused | Verify the module's transition table and approver rules after each module upgrade |
| Admin page script injection or third-party script compromise | React, MUI, fonts, and the page's own script are served from an allowlisted route; the page loads nothing from other origins and is sent with a same-origin `Content-Security-Policy` that refuses inline scripts, `nosniff`, and `no-referrer`; the owner token is sent once to open a session and never kept by the page; the session is an `HttpOnly`, `SameSite=Strict` cookie that expires after 8 hours and is dropped when its user is revoked, demoted, or rotated; cookie requests need a custom header that cross-site forms cannot send | The policy still allows inline styles (MUI injects style elements); a script that did run in the page could use the open session until it ends, though it could not read the token; keep the page local and update vendored libraries deliberately |
| Secret exposure in repository or image | Example templates; local files are ignored and excluded from Docker context | Run full-history secret scanning before publication and automate secret scanning in CI |
| Odoo API key exposure from host storage | Instance store is outside Git and written with owner-only file permissions | Application-level encryption and automated secure backup/restore are not implemented; protect the host directory and its backups |
| Sensitive data in logs or errors | Odoo error response bodies are not returned to callers, except the user-facing message of Odoo access errors (with the groups that allow the operation) and of business-rule errors on Editorial Desk models | Define structured audit events and retention; verify logs never contain tokens or page bodies |
| Cross-customer data exposure | Explicit instance name required and checked against the caller's allowlist | Migrated users retain wildcard access for compatibility until an administrator narrows it; admin management is global and allowlist behavior needs automated isolation checks |
| Token interception on the network | Compose binds the MCP port to loopback by default and always publishes the admin port on loopback; the service refuses to start when `/mcp` would be published beyond loopback over plain HTTP unless `MCP_ALLOW_PLAINTEXT_HTTP=1` is set, and then logs a warning; the admin page never starts beyond loopback; the README documents a TLS reverse proxy for remote clients | With the opt-in, tokens travel unencrypted on the local network; the service has no TLS of its own, so remote use depends on a correctly configured proxy |
| Compromised service host | Localhost-only Compose port binding by default | Non-root container, restricted filesystem/capabilities, host hardening, backup and incident procedures |

## Deployment assumptions

- Local Compose binding is not exposed outside the host.
- Remote deployments terminate TLS and authenticate clients before the service is reachable.
- Odoo technical users have only the rights needed for the enabled tools.
- Demo environments use synthetic or approved data.

These assumptions must be revalidated for every deployment. A control in this table is not evidence that a customer's environment is compliant with a law or standard.
