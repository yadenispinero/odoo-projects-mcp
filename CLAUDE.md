# Odoo Projects MCP: project guide

## Purpose

Maintain a standalone MCP service that gives AI clients and workflow automation a constrained interface to Odoo project, task, website-page, and blog operations. The service must select a configured Odoo target explicitly and must not expose generic model access or arbitrary SQL.

This file tracks engineering scope and decisions. It is not a compliance statement.

## Repository rules

This repository is **public**. These rules apply to every AI agent and contributor, on every change, and to everything sent to any Git server (GitHub, GitLab, mirrors, or any other remote), whether the project there is public or private.

### Language

- Write everything that goes into the repository or a Git server in English: code, comments, docstrings, tool descriptions, error messages, user interface text, documentation, tests, branch names, commit messages, tags, releases, pull or merge requests, issues, comments, and wikis.
- This applies even when the conversation with the user is in another language. Reply to the user in their language.
- Exception: test data may use another language when the test checks translations or non-ASCII text.

### No company or personal data

- Never put real company or personal data anywhere that gets published: files, tests, examples, screenshots, branch names, commit messages, tags, releases, pull or merge requests, issues, comments, wikis, or CI files and logs.
- This covers the user, their clients, companies, and internal workspaces: company, customer, and person names; email addresses and phone numbers; real domains, URLs, hostnames, and IP addresses; database, instance, and user names; local paths that contain a user name; internal project names and task numbers; record contents; and passwords, API keys, or tokens.
- Use invented values instead: `example.com`, `Demo Company`, instance `demo`, `/path/to/odoo-projects-mcp`.
- Allowed: public technical names the code needs, such as Odoo modules, models, and fields, the repository's own GitHub URL, and Git authorship and license notices.
- If existing content breaks this rule, tell the user. Removing it from the current files does not remove it from the Git history; never rewrite history without the user's explicit approval. If it is a password, key, or token, tell the user to revoke it at once.

### Public and private tests

- `tests/` is published. Tests here use only invented data and must run without access to any real Odoo instance; live tests here must target a throwaway demo database and be skipped by default.
- `tests_private/` is never published: it is excluded by `.gitignore` and `.dockerignore`. Tests that need a real site, database, user, or company go here. Never use `git add -f` on it.
- If a test can work with invented data, put it in `tests/`. When in doubt, use `tests_private/`.
- Keep credentials out of both folders; read them from environment variables.
- `pytest` runs only `tests/`. Private tests may touch a real Odoo instance: run `pytest tests_private` only when the user asks.
- Private tests have no copy on any Git server. Do not delete or overwrite them without asking.

### Private documentation

- `docs_private/` is never published: it is excluded by `.gitignore` and `.dockerignore`. Real deployment notes, local paths, and examples with real instance names go here. Never use `git add -f` on it.
- Read `docs_private/deployment.md`, if present, before rebuilding or deploying the service.
- Published documentation keeps a generic version with invented values. These files have no copy on any Git server: do not delete or overwrite them without asking.

### Before every commit and push

1. Review `git diff --cached`, the branch name, and the commit message against these rules. If anything breaks them or is doubtful, stop and fix it or ask the user.
2. Commit or push only when the user asks.
3. Check the destination with `git remote -v`. Never add a remote, mirror, or fork, or push to a new one, without the user's approval. Before a first push to a new remote, warn the user that it publishes the whole history too.

## Product scope

- Read and search Odoo projects, tasks, website pages, and blog posts.
- Read, create, update, and archive the information asset register of a third-party Odoo 19 module so a caller can load it from a spreadsheet; loading logic stays in the caller.
- Manage software-asset maintenance requests (create, update, stage, kanban, archive) scoped to `is_software_asset` assets, and assign asset owners through `hr_maintenance`.
- Create and update projects and tasks through named tools and field allowlists. Task reads resolve the estimation hours (`allocated_hours`, `effective_hours`, `remaining_hours`) dynamically via `fields_get`, since requesting a missing field returns HTTP 500, and also return `priority` plus a `priority_label` with Odoo's label for it; `create_task`/`update_task` add optional `allocated_hours` (non-negative) and `priority` (accepted as text or an integer, checked against the instance's own selection before writing: Odoo 18 and earlier `"0"`/`"1"` star, Odoo 19 `"0"` low to `"3"` urgent) and raise a clear error when `allocated_hours` is absent (Odoo 16 and earlier name it `planned_hours`). `allocated_hours` comes with the Project app on Odoo 17+; only `effective_hours`/`remaining_hours` need Timesheets. `search_tasks` gains `include_description` (drop the large description field) and `overdue_only` filters. Subtasks: `create_task` takes an optional `parent_id`; `update_task` takes `parent_id` or `clear_parent` (not both, and `parent_id` must not be the task itself), following `update_partner`'s pattern; task reads return `parent_id` always and `child_ids`/`subtask_count` when `fields_get` reports them. Task dependencies and recurrence: `create_task`/`update_task` accept `depend_on_ids` (task IDs that must be completed first, set with Odoo's many2many command `[[6, 0, ids]]`, so `update_task` replaces the whole list with the one passed) and the recurrence fields `recurring_task`, `repeat_interval` (positive integer), `repeat_unit` (day/week/month/year), `repeat_type` (forever/until) and `repeat_until` (YYYY-MM-DD); all are validated against the instance's `fields_get` before writing and `get_task`/`search_tasks` return them when the instance has them.
- Manage Editorial Desk publication, variant, reference, channel, and catalog records through named tools. Workflow decisions such as selecting variants and sequencing state changes stay in the caller; approval remains a human-only action.
- Edit page content separately from explicit publish and unpublish actions.
- Authenticate individual MCP users and assign tool roles.
- Run independently in Docker using Streamable HTTP.

## Current implementation

- Python MCP server using JSON-2 for Odoo 19+ and XML-RPC for Odoo 18 over HTTPS.
- Configurable named Odoo instances; a client names the target on each call.
- Project, task, website-page, and blog tools with input and field validation.
- Blog translations use active website languages. HTML content uses Odoo's term-level translation APIs so target-language changes preserve the primary content; public image covers are restricted to PNG, JPEG, or WebP up to 5 MB.
- Website page SEO metadata (the `website.seo.metadata` mixin: `website_meta_title`, `website_meta_description`, `website_meta_keywords`, and `website_meta_og_img` when present) is read per language with `get_page_seo` and changed field-by-field/language-by-language with `update_page_seo` (`dry_run=True` by default). `website_meta_og_img` is not translatable in Odoo 17-19 (one value for all languages; written without lang context, reported with `lang: null`). `update_page_seo` matches `old_value` exactly per language, rejects inactive languages and repeated (lang, field) changes, groups writes by language, reports title>60/description>160 length advisories without blocking, and validates the three text fields exist and are translatable via `fields_get` before writing. `get_page_seo` is a `viewer` read; `update_page_seo` is a `website_editor` write.
- Blog create/update and translation accept the content generator's marked text; `odoo_mcp/marked_text.py` converts it to plain HTML with a fixed rule and pairs translated blocks with Odoo terms by position.
- `schedule_blog_post` is available to `blog_scheduler`; it writes an explicit future `published_date` and sets `is_published=True`. Odoo sends its new-post notification to blog followers immediately when scheduling.
- Information asset tools live in `odoo_mcp/assets.py` (roles `asset_viewer`, `asset_editor`, `asset_maintenance_editor`, `asset_maintenance_archiver`, `asset_archiver`). They are limited to `is_software_asset` assets and `sam_is_software_category` categories, validate `values` against a field allowlist and `fields_get`, and check every relation ID against its scope. The register's asset allowlist carries the task's fields plus the module's maintenance fields (`effective_date`, `warranty_date`, `scrap_date`, `assign_date`, `sam_expiry_date`, `cost`, `partner_ref`, `model`, `serial_no`, `maintenance_team_id`, `technology_type_id`, `implementation_type_id`, `sam_ai_risk_category`, `sam_ai_role`), the recurring-cost fields of the module's function 3.5 (`sam_recurring`, `sam_license_model`, `sam_billing_cycle`, `sam_flat_cost`, `sam_purchased_seats`, `sam_seat_unit_cost`, `sam_estimated_usage_qty`, `sam_usage_uom`, `sam_usage_unit_cost`, `sam_notice_period_days`; `monetary` amounts are validated like `float`: non-negative, `null` clears), and, only when `hr_maintenance` is installed, the owner fields `equipment_assign_to`, `employee_id`, `department_id`. `owner_user_id` is read-only there and is set through `employee_id` + `equipment_assign_to` (hr_maintenance derives the owner); `search_information_asset_employees` supplies the employees. When the `maintenance` module is installed, software-asset maintenance request tools (`create_asset_maintenance_request`, `update_asset_maintenance_request`, `set_asset_maintenance_request_stage`, `set_asset_maintenance_request_kanban_state`, `archive_asset_maintenance_request`, `unarchive_asset_maintenance_request`, plus read/search/list tools) are scoped to `is_software_asset` requests and require the `default_is_software_asset` context. All asset and category fields from the task exist and are writable in the module's 19.0 branch. A sent `sam_next_review_date` is kept at creation (verified live; `create_information_asset` re-writes it if a recompute ever replaces it). The module's category `write()` calls `with_context(ASSET_CTX)` with a positional dict, which drops `lang`, so `update_information_asset_category` writes translatable texts through `update_field_translations` instead. Maintenance requests use `maintenance.stage` and archive with `archive` (no `active` field); archiving also stops the recurrence, and searches filter dates by `schedule_date`, or `request_date` only without one. `get_information_asset` also returns the read-only `ASSET_READONLY_FIELDS` (`sam_cycle_cost`, `sam_cancellation_deadline`, `sam_currency_id`) when the database has them; writing them is `unknown_field`. On save the module empties the fields of unused license models; the 24-month forecast needs `sam_recurring`, a billing cycle, `sam_expiry_date` >= today, cycle cost > 0 and a non-retired lifecycle state, and `sam_expiry_date` anchors the billing day. Recurring cost verified live over XML-RPC after upgrading the module to 19.0.1.4.3 (flat monthly and per-seat assets, license-model switch, cycle cost and cancellation deadline). Verified live over JSON-2 and XML-RPC on disposable demo databases, with and without `hr_maintenance`: `tests/test_assets_live.py`.
- Mail activity follow-up tools live in `odoo_mcp/activity.py` (role `activity_editor`). They search/read follow-ups by record or by type and date range, list activity types applicable to a model, and schedule, reschedule, reassign, or complete them. Each follow-up is created for a specific Odoo model and record, linked to a global or model-specific activity type (`res_model` filter), and completing one posts a note to the record's chatter; Odoo 19 then archives the activity, Odoo 17/18 archive it only when the type has `keep_done` (deleting it otherwise), and Odoo 16 and earlier delete it (`mark_activity_done` returns `kept`). Only the models in `ACTIVITY_MODELS` (crm.lead, res.partner, project.project, project.task, helpdesk.ticket, purchase.order) are reachable. Relations are validated against their scope, dates use `YYYY-MM-DD`, and the activity type must exist and apply to the model before any write. `activity_editor` is a separate role; `viewer` does not inherit it.
- Editorial Desk tools live in `odoo_mcp/editorial.py` and require Odoo 19 JSON-2 plus `xopgi_editorial_desk`. `editorial_viewer` reads/searches publications and variants and lists catalogs; every editorial role includes the `editorial_viewer` read tools and every editorial tool takes an optional `company`; `editorial_editor` creates and updates publications and variants, sets a planned date (which keeps an existing approval), links external http(s) references (`create_editorial_reference`, role source/draft/media/other; a variant must belong to the publication, `invalid_relation` otherwise) and archives/unarchives publications (`active`); `editorial_catalog_editor` creates and updates channels and catalog records (`create/update_editorial_channel`, `create/update_editorial_catalog_item` for subjects, strategies, audiences, formats, brands, publishers, story_types, and campaigns as `utm.campaign` name only; stages and languages stay read-only, an unknown catalog is `invalid_value`), with one allowlist per model, `name` (and a channel's `platform`) required and never clearable, URL fields checked as absolute http(s), and integers non-negative; the module itself adds a channel's main language and default format to its lists and fills missing UTM source/medium; `list_editorial_options` takes `include_archived` (`active_test=False` only for models with `active`, rows then carry `active`; languages stay active only); `editorial_scheduler` invokes only `action_schedule` and needs a future planned date already set (`missing_planned_date`/`past_datetime` otherwise); `editorial_status_editor` makes caller-selected non-approval state changes through named model methods; and `editorial_publisher` records uploaded (with an optional `external_post_id` for a single variant, written after the state change), published, or error outcomes. `get_editorial_variant` takes `lang` to read translated fields (the source text when there is no translation). The variant search includes publisher, platform, date, language, multi-state and published-URL filters, plus publishing outcome fields. `list_editorial_options` takes `details` to add each catalog's editable fields (channel style, format lengths, hashtags and writing guidelines), `get_editorial_publication` returns up to 100 `references` (with `references_truncated`), and `create_editorial_reference` accepts plain-text `notes`. The publication search also filters by the exact URL of a reference (`source_url`, so callers can skip sources they already recorded) and can include archived publications (`include_archived`). Writable values are allowlisted and checked against `fields_get`; relation IDs and active translation languages are checked before writes. Variant state is never written directly. Content edits in approved or scheduled states are reported as needing review when Odoo returns the variant to written; edits to published or discarded variants return `variant_locked`. State methods are called only for explicit caller-supplied IDs, Odoo enforces transitions, and successful calls return resulting states; approval stays human-only. On calls to `editorial.*` models, Odoo `UserError` text (and its `ValidationError`, `MissingError`, `RedirectWarning`, `LockError` subclasses; `AccessError` stays `ODOO_PERMISSION_DENIED`) is retained with a stable tool error code decided from the variant states read before the call, never from Odoo's translated wording: `MissingError` returns `not_found`; a failed state method returns `not_approved` only when the module's transition table allows the move and a variant needing approval has no approver (Odoo checks the transition first), otherwise `invalid_transition`; a failed write returns `variant_locked` only for a user error on a published/discarded variant touching the module's locked fields, otherwise `odoo_user_error`; permission, company, network, and HTTP errors are re-raised unchanged (an unconfirmed state-method result is `odoo_error`). `module_not_installed` is used only when `ir.model` confirms the model is missing. Read field lists, catalog lists included, are filtered against `fields_get`. Repeating `mark_editorial_variant_published` without a time passes the recorded `published_datetime` back, because the module's `mark_published` otherwise resets it to now. Publication reads include up to 100 variant summaries from one query, with `variants_truncated` when there are more.
- Bearer-token users, role-to-tool access control, token rotation/revocation, and a local admin page.
- Add, edit, credential-test, deactivate, and reactivate Odoo connections from the local admin page; create/update re-test credentials server-side before persisting, and keys persist outside the source tree.
- A connection may be restricted to one Odoo company (`OdooInstance.company`, exact name). Testing warns when its Odoo user can access several; it never blocks. The admin page checks each active connection live and shows its Odoo user and either the restricted company or "all enabled for the Odoo user"; it does not list those, because they can change in Odoo at any time.
- Per-user allowlists for configured Odoo instances, editable in the local admin page.
- Existing SQLite users retain wildcard instance access during migration to preserve current behavior; wildcard access includes instances added later, so administrators should review scopes as targets are added.
- SQLite persistence for user/token-digest records.
- Docker Compose local deployment, bound to loopback by default.
- Unit tests for configuration, Odoo API behavior, and server input constraints.

## Confirmed design decisions

- Tools remain narrow and domain-specific; no generic SQL/model/method execution.
- Odoo access rights and record rules remain in force as a second authorization layer.
- Project content editing and website publication use separate permissions and operations.
- Local secrets and SQLite state live outside the Git repository in the developer's private configuration directory.
- The public repository uses generic templates and a portable `./local` default; developers may override it with `MCP_CONNECTIONS_DIR`.
- Code is licensed under LGPL-3.0 by project choice, aligning with Odoo 19 Community's license. The connector does not include Odoo source code.

## MCP design principles for current and future tools

- MCP tools expose access operations on a named system: read, create, write, publish, upload, or another explicit action. Workflow decisions belong to the caller (Claude, n8n, Apps Script, or another client): which records to process, when, in what order, and which sequence of states to apply.
- Keep per-operation protections in the MCP: role checks, instance and website scope, record relationship checks, and input validation. A rule such as requiring a future schedule date is validation; choosing which records to schedule is caller logic.
- Make every call self-contained. Require explicit IDs and other needed inputs, return a documented stable JSON shape, give errors a stable code and clear message, and do not rely on conversation context or state carried between calls.
- Before changing existing tools, review and report any behavior that appears to select records or orchestrate a process. Do not change such tools without the user's approval.
- For HTTP clients such as n8n MCP Client and Apps Script `UrlFetchApp`, use stateless Streamable HTTP with one JSON response per POST. Verify a single authenticated `tools/call` and keep working `curl` and `UrlFetchApp` examples in `docs/`.

## Known limitations

- This is a prototype, not a production-ready service: see "Security model and current limits" in [README.md](README.md).
- Do not claim GDPR, AI Act, NIS2, or certification compliance based only on this code.

## Pending work

Pending work, open decisions, ideas, next steps, and installation references are kept in `docs_private/estado-y-proximos-pasos.md`: a local note, ignored by Git, that must never be pushed to any Git server. Read it, if present, before planning new work.

Concrete tasks live in Odoo; create or update them only when the user asks. Do not keep to-do lists or task references in this file: it only describes how the code behaves, the decisions made, and the contracts it must preserve.
