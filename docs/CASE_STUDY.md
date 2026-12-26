# Case study: a controlled AI integration for Odoo

## Context

Projects, customers, support, purchasing, editorial planning, and website content already live in Odoo. AI assistants and workflow automation can help teams find and update that information, but an integration needs to limit what each client can see and change.

## Objective

Build a standalone service that exposes a small set of useful Odoo operations to MCP clients, keeps Odoo credentials server-side, and allows an operator to assign different permissions to different people.

## Scope and constraints

- Odoo 19 through JSON-2 and Odoo 15/18 through XML-RPC, with the modules each tool needs (for example Project, Website, Helpdesk, Purchase, or the third-party asset register and Editorial Desk modules).
- Purchasing tools for Odoo 15, 18, and 19, subject to live verification on each deployment.
- Separate MCP service, deployable with Docker Compose.
- Streamable HTTP for remote-capable MCP clients, stateless so plain HTTP clients such as n8n and Apps Script can call it; local deployment remains bound to loopback by default.
- Named Odoo targets, HTTPS calls, explicit tool parameters, and no generic database interface.
- Task/project changes and website publication need distinct permissions.
- Configuration and credentials live outside the tracked source tree.

## Solution decisions

| Decision | Reason | Trade-off / follow-up |
| --- | --- | --- |
| Use Odoo JSON-2 (19+) and XML-RPC (15/18) through a separate service | Keeps integration independent of Odoo add-ons and supports explicit model operations on several Odoo versions | Confirm API availability, field names, and permissions for each Odoo deployment |
| Define narrow MCP tools and allowlisted fields | Makes the client-facing contract understandable and constrains the operations available to an AI | New capabilities require deliberate tool and permission changes |
| Expose access operations; leave workflow decisions to the caller | Tools read, write, publish, or change state for explicit IDs; the client decides which records to process, when, and in what order, and approvals stay human | Callers must orchestrate multi-step processes themselves |
| Use MCP roles, per-user instance allowlists, and retain Odoo ACLs | Separates tool permissions from the Odoo targets a client may access while leaving Odoo authorization active | Validate isolation with automated tests; admin management remains global to this service |
| Split page editing from publish/unpublish | Makes publication a distinct capability that can be assigned separately | Add preview, confirmation, and recovery workflows before production use |
| Keep configuration outside Git and persist user digests in SQLite | Separates local credentials and user state from the application source | Production secret storage, backups, and retention still need deployment design |
| Add a local web access-management page | Lets an operator assign roles, instance scopes, and connections and rotate/revoke users without editing JSON after bootstrap | The page is local-only and does not replace an enterprise identity provider |
| Serve the admin page's libraries from the service itself | The page works offline, loads nothing from third parties, and can enforce a same-origin content security policy | Vendored libraries must be updated deliberately |
| Allow restricting a connection to one Odoo company | Gives a connection a fixed company scope without relying on each caller | The restriction lives in the MCP; the Odoo user should also be limited in Odoo |

## Delivery so far

- Implemented project and task tools, including planned hours, priority, subtasks, dependencies, and recurrence, and website-page tools for content, translatable texts, SEO metadata, and separate publication.
- Added Helpdesk ticket search/read tools and role-restricted updates for subject, description, priority, team, stage, and assignee; compatibility is routed through XML-RPC for Odoo 15/18 and JSON-2 for Odoo 19 when the `helpdesk.ticket` model is installed.
- Added role-separated purchase-order tools to create draft RFQs, edit draft/sent RFQs and lines, confirm orders, and create draft supplier bills from invoiceable confirmed orders. The implementation is documented but has not yet been live-verified across Odoo 15/18/19.
- Added Discuss channel and message reads, CRM opportunity, contact and company, mail template (with translations), and mail activity follow-up tools, each behind its own roles.
- Added blog tools with website scoping, term-level translations, cover images, scheduling, and conversion of a content generator's marked text.
- Added tools for a third-party information asset register and its software-asset maintenance requests; they were verified over JSON-2 and XML-RPC on disposable demo databases, with and without `hr_maintenance`.
- Added Editorial Desk tools for publications, channel variants, references, channels, and catalogs, with state changes left to Odoo's transition rules and approval kept as a human action.
- Added explicit company selection to business tools: single-company access is inferred, multiple-company access requires an exact company name, and the chosen company is applied through Odoo context. This behavior still needs live verification for each installed module and its record rules.
- Added role-based MCP users and a local administration page for user roles and Odoo connections, with credential tests before saving, a live check of each connection, and optional restriction of a connection to one company. The page runs on its own loopback port, serves its libraries itself, and supports light and dark modes.
- Added per-user allowlists for configured Odoo instances, including management through the local admin page.
- Added Docker Compose packaging and separated the developer's private connection files from the project directory.
- Documented architecture, threat assumptions, data-protection questions, and remaining work.
- Connected to an Odoo 19 Community test environment and verified the version endpoint.
- Verified the local admin page and permission behavior: a viewer could read the assigned instance, while access to an unassigned instance and task creation were denied. The temporary test user was revoked after the check.
- In the local test setup, restricted the task-management user to the configured test instance while retaining its viewer, task-editor, and project-manager roles.
- Ran the automated suite, which needs no live Odoo: 444 passed, 9 skipped. The skipped checks run only against a separately configured live Odoo test instance or a disposable database.

## Security and privacy posture

The service uses HTTPS to reach Odoo, keeps Odoo API keys on the service side, limits the tool surface, and checks both MCP roles and Odoo permissions. These are design controls, not proof of regulatory compliance. Deployment owners still need to assess personal-data categories, lawful basis, AI-provider data flows, logging, retention, hosting, subprocessors, and applicable requirements.

## Acceptance criteria for the next release

- Per-user instance isolation passes a repeatable authorization matrix, including denied cross-instance reads and writes.
- Read, create, update, page edit, publish, and unpublish flows pass a repeatable staging checklist.
- Authorization failures and successful mutations produce privacy-safe audit events with an agreed retention policy.
- CI runs automated checks, and secret/dependency scanning is part of the repository workflow.
- The remote deployment has HTTPS, a selected identity model, documented secret rotation, and a recovery procedure.
- A demo uses synthetic records and demonstrates least-privilege roles, including a user who cannot publish pages.

## Current status

This is a working prototype, not a production deployment or a claim of regulatory compliance. The project documents the implemented controls and observed checks separately from the acceptance criteria that remain open. Personal role, stakeholder decisions, delivery timeline, and business outcomes are omitted until they can be supported with project evidence.
