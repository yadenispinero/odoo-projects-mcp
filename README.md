# Odoo Projects MCP

An independently deployable MCP server that gives AI clients and workflow tools a narrow, role-controlled interface to Odoo projects, tasks, Discuss channels, CRM opportunities, contacts and companies, mail templates and follow-up activities, support tickets, purchase orders, vendor bills, the information asset register, Editorial Desk publications, website pages, and blog posts.

> **Portfolio project:** demonstrates integration planning, API discovery, scoped tool design, role-based access, Docker deployment, and security trade-off documentation. It is a prototype and has not been independently audited or certified for regulatory compliance.

## The problem

Business teams want to use AI assistants and automation with the project, customer, support, purchasing, editorial, and website data already held in Odoo. Giving an AI client generic database or model access would be too broad. This service exposes named operations with explicit inputs and field allowlists, while Odoo's own permissions remain in force.

## Architecture

```mermaid
flowchart LR
  AI[AI client] -->|Streamable HTTP + bearer token| MCP[MCP server]
  WF[Workflow client] -->|Streamable HTTP + bearer token| MCP
  MCP -->|Named tools, role and instance checks| ODOO[Selected Odoo instance]
  MCP -->|JSON-2 for Odoo 19+, XML-RPC for Odoo 15/18, over HTTPS| ODOO
  ADMIN[Local admin page on a loopback port] -->|Admin role required| USERS[(SQLite users and token digests)]
  ADMIN -->|Admin role required| CONN[(Private Odoo connection store)]
```

The operator selects a configured Odoo instance on each tool call. The server does not expose arbitrary SQL or a generic model-call tool. Odoo API credentials stay on the server. See [Architecture](docs/ARCHITECTURE.md) for components, trust boundaries, and the tool contract.

Business tools accept an optional exact `company` name. The server lists companies available to the configured Odoo user through `list_companies`, selects the sole available company automatically, and requires an explicit choice when the user can access more than one. It scopes calls through Odoo's `allowed_company_ids` context. Company-independent shared records may still be visible according to Odoo's own rules.

## Current capabilities

- Search and read projects and tasks.
- Search and read Helpdesk tickets; update ticket subject, description, priority, team, stage, and assignee with a dedicated role.
- List, create, and edit Helpdesk teams and stages with a separate configuration role. Stage team assignments can be set explicitly.
- Search Discuss channels and read their messages for a requested date range.
- Search and read CRM opportunities; create, edit, stage, archive, and restore opportunities with the `crm_editor` role. Editable fields include contact details, revenue, probability, priority, tags, owner, team, source, campaign, deadline, and description.
- Search and read contacts and companies; create and edit their contact, address, parent, country, and tag fields; archive or reactivate records with partner roles.
- Search, create, edit, archive, and reactivate Odoo mail templates; read and update template name, subject, and HTML body translations with a dedicated translation role. Base template edits use the Odoo connection user's default language; translation operations require an active Odoo language code. Template writes refuse bodies with scripts, frames, embedded objects, forms, `base`/`meta`/`link` tags, event-handler attributes (including QWeb `t-att-on*`), or `javascript:`/`vbscript:`/`data:text/html` URLs (`unsafe_content`, nothing written), and return `warnings` for a human to review: images or CSS loaded from other hosts (`external_image`, possible open tracking), expressions Odoo evaluates when rendering (`dynamic_expression`, per field), and `t-raw` (`unescaped_output`).
- Search and read mail activity follow-ups for a record or by type and date range; list activity types applicable to a model, and schedule, reschedule, reassign, or complete them with the `activity_editor` role. Each follow-up is created for a specific Odoo model and record and linked to a global or model-specific activity type. Only leads, contacts, projects, tasks, support tickets and purchase orders are reachable. Completing one posts a note to the record's chatter; Odoo 19 then archives the activity, Odoo 17/18 archive it only if its type has "Keep done activities" and delete it otherwise, and Odoo 16 and earlier delete it. The chatter message always stays, and `mark_activity_done` returns `kept` to say whether the activity record is still there.
- Read and search Editorial Desk publications and variants, list their catalogs, create and edit publication content and variants, plan dates, and schedule approved variants using the separate `editorial_viewer`, `editorial_editor`, and `editorial_scheduler` roles. Scheduling only calls Odoo's `action_schedule`: the planned date is set beforehand with `set_editorial_variant_planned_date`. Every editorial tool takes an optional `company`. Requires Odoo 19 JSON-2 and `xopgi_editorial_desk`; approval stays a human step.
- Load an editorial plan in batches: create and update channels (`create_editorial_channel`, `update_editorial_channel`) and catalog records (`create_editorial_catalog_item`, `update_editorial_catalog_item` for subjects, strategies, audiences, formats, brands, publishers, story types, and UTM campaigns) with the `editorial_catalog_editor` role; each has its own field allowlist, URL fields must be absolute http(s), and stages and languages stay read-only. `list_editorial_options` takes `include_archived` to match existing names, archived ones included, before creating. `editorial_editor` can also link external URLs (source, draft, media, other) to a publication or one of its variants with `create_editorial_reference`, and archive or restore publications.
- Read each channel's publishing plan with `get_editorial_planning_config` (every editorial role): `auto_plan`, the slots' time zone `plan_tz`, `min_gap_days`, the weekly `slots` (`weekday` 1 Monday to 7 Sunday, `hour` as local `HH:MM`), and whether each format takes a slot (`takes_slot`). Read-only; the caller chooses the dates. With an Editorial Desk version older than 0.3.0, `supported` is `false` and those values are `null`.
- Move caller-selected variants through non-approval states and record uploaded, published, or error outcomes with `editorial_status_editor` and `editorial_publisher`. Variant searches can filter by publisher, platform, state list, language, planned range, and published URL; they return publishing outcome fields. Odoo validates transitions; batch failures report all supplied IDs because the model method applies atomically.
- Search and read RFQs and purchase orders; create draft RFQs, edit their header and lines, and confirm them with separate roles. Create draft vendor bills from confirmed orders when Odoo reports invoiceable quantities; posting bills remains an Odoo-side action.
- Create and update projects and tasks with validated fields, including task assignees, planned hours (`allocated_hours`), priority (`priority`), parent task (`parent_id`, see [Subtasks](#subtasks-parent-task)), dependencies (`depend_on_ids`) and recurrence (see [Task dependencies and recurrence](#task-dependencies-and-recurrence)); move tasks between project stages and allowed states; archive and restore tasks and projects. `search_tasks` can drop the (often large) description field and return only overdue tasks; `get_task` and `search_tasks` report planned, effective and remaining hours alongside priority.
- Read, create, update, and archive entries of the `xopgi_sam` information asset register and its categories (see below).
- Search and read website pages, update page content, and publish or unpublish with separate tools.
- Read and change page SEO metadata per language with `get_page_seo` and `update_page_seo`, which previews by default. See [Website page SEO](#website-page-seo).
- Read and change the translatable text of a website page with `get_page_texts` and `update_page_texts`, without touching the page's design or structure. `get_page_texts` lists each translatable term with its source text and its value in each active language, plus best-effort context (the element tag and nearest heading) so the exact term can be identified. `update_page_texts` changes one or more terms by matching the current text exactly; inline tags, attributes and order are preserved and the whole edit is a single write. It never edits a published page. See [Website page text](#website-page-text).
- List websites and blogs; search, read, create, and edit blog posts with explicit website targeting. `create_blog_post` and `update_blog_post` write in the Odoo connection user's language, which must be the website's primary language. To translate a post, create it in the primary language, call `get_blog_post_translation_terms`, then send the returned term map as `content_terms` to `set_blog_post_translation`; this updates HTML terms without replacing the primary content. Editors can attach public cover images; schedulers can set a future publication time. Blog creation always starts unpublished, and publish/unpublish use separate tools and roles.
- `create_blog_post` and `update_blog_post` accept `content_format`: `html` (default, content stored as given) or `marked_text`. `set_blog_post_translation` accepts `content_marked_text` as an alternative to `content_terms`. See [Marked text format](#marked-text-format).
- `update_blog` renames a blog or changes its subtitle in one active website language (`lang` is required). Renaming changes the blog's URL slug.
- `get_blog_post` returns `cover_image_url`, the absolute URL of the post's cover image (or `null`), so a client can reuse it as `website_meta_og_img`.
- `create_blog_post` and `update_blog_post` accept an optional `lang` (Odoo code such as `en_US`). It must be the website's primary language, otherwise the call fails without writing; the post is then written in that language whatever the Odoo user's language is. Clients use it to check that their original text is in the language Odoo expects before adding translations.
- Until its scheduled date, Odoo hides a post only from the blog list; its URL, `/feed`, and `/sitemap.xml` already show it.
- Scheduling also sends Odoo's new-post notification to blog followers immediately.
- Authenticate MCP users with bearer tokens and grant permissions through named roles.
- Manage Odoo connections, users, roles, token rotation, and revocation in a local admin page.
- List Odoo companies available to the technical user and apply an explicit company context to business tools.
- Connect to Odoo 19+ through JSON-2 or Odoo 15/18 through XML-RPC over HTTPS.

## Task estimation (hours and priority)

Tasks carry the planning figures from the estimation method: `allocated_hours` (planned hours), `effective_hours` (actual hours), `remaining_hours` (still to do) and `priority`.

- `create_task` and `update_task` accept two optional parameters:
  - `allocated_hours`: a non-negative number of hours (decimals allowed). Only written when supplied; `0` is allowed.
  - `priority`: the selection key the instance offers, as text or an integer (`2` is stored as `"2"`). Odoo 18 and earlier have `"0"` (normal) and `"1"` (starred); Odoo 19 has `"0"` low, `"1"` medium, `"2"` high and `"3"` urgent. The value is checked against the instance's own selection before writing, and anything else is rejected with an error listing the valid keys and their labels, without writing anything.
- `get_task` and `search_tasks` return `priority` plus a `priority_label` with Odoo's label for that priority (Odoo 19: `"0"` → "Low priority", `"1"` → "Medium priority", `"2"` → "High priority", `"3"` → "Urgent"), and the estimation hours that exist on this Odoo instance (`allocated_hours`, and `effective_hours`/`remaining_hours` when the Timesheets app provides them). Requesting a missing hour field would make Odoo error, so the tools include only the ones that are present.
- `search_tasks` has two extra options:
  - `include_description` (default `true`): set it `false` to omit the description from every row. Descriptions are the main reason a large project (a few dozen tasks) can return well over 100K characters, so this keeps big listings inside the response size.
  - `overdue_only` (default `false`): returns only tasks with a `date_deadline` before today whose state is not `1_done` and not `1_canceled`.
- `allocated_hours` comes with the Project app from Odoo 17 on. Odoo 16 and earlier name it `planned_hours`, which these tools do not write: there `create_task`/`update_task` raise a clear error explaining the field is missing instead of failing silently. `effective_hours` and `remaining_hours` need the Timesheets app.

## Subtasks (parent task)

- `create_task` accepts an optional `parent_id` (an existing task ID): the new task is created as its subtask.
- `update_task` accepts `parent_id` to move the task under another task, or `clear_parent=true` to make it a top-level task again. Passing both is an error (`Use either parent_id or clear_parent, not both`), and `parent_id` cannot be the task itself. Either one counts as a field to update.
- `get_task` and `search_tasks` return `parent_id` (`[id, name]` or `false`), plus `child_ids` (subtask IDs) and `subtask_count` when the Odoo instance has those fields.

## Task dependencies and recurrence

- `create_task` and `update_task` accept dependency and recurrence fields. `depend_on_ids` is a list of task IDs that must be completed first; dependencies are set with Odoo's many2many command protocol `[[6, 0, ids]]` (so `update_task` replaces the whole list with the one you pass, adding or removing dependencies to match it, and an empty list clears all of them).
- The recurrence fields schedule repetition: `recurring_task` (boolean), `repeat_interval` (a positive integer, e.g. `1`), `repeat_unit` (`day`/`week`/`month`/`year`), `repeat_type` (`forever`/`until`) and `repeat_until` (a `YYYY-MM-DD` date, required when `repeat_type` is `until`).
- All of these are validated against the instance's own `fields_get` before anything is written: an unknown field, an invalid selection key (e.g. `repeat_unit` not offered by this instance), a non-positive `repeat_interval`, a bad date, or a negative dependency ID is rejected with a clear error and nothing is written.
- `get_task` and `search_tasks` return `depend_on_ids` (dependency IDs) and the recurrence fields when the Odoo instance has them (they come from the Planning/recurrence module); missing fields are simply not returned.

## Information asset register

For Odoo 19 databases with the **Information Assets** module (`xopgi_sam`), the asset tools read and write the register so a caller can load it, for example from a spreadsheet. The caller reads the sheet, translates labels into technical values, and decides whether each row is created or updated; there is no "import sheet" tool and nothing is deleted.

- `search_information_assets` (exact `asset_code` is the key to know whether an asset exists; `query` matches name or code), `get_information_asset`.
- `search_information_asset_categories`: category names are translatable. With `name` it matches exactly (case-insensitive) in `en_US` and in `lang`, and returns `names` per language and `matched_langs`.
- `list_information_asset_options`: technical values and labels of every accepted selection field, plus personal-data categories, technology types, and client platforms.
- `search_information_asset_users`: internal users (`id`, `name`) for owner and technician fields.
- `search_information_asset_employees`: `hr.employee` records (`id`, `name`, `user_id`) used to assign an asset owner through the **Maintenance** module (`hr_maintenance`).
- `create_information_asset` / `update_information_asset` take a `values` object restricted to an allowlist of asset fields; unknown fields are an error. Selections take the technical value, relations take IDs that must exist inside their scope (software categories only, internal users, maintenance teams, employees and departments only), many2many fields take a full list of IDs, and dates use `YYYY-MM-DD`. The allowlist also has the maintenance fields of an asset (`effective_date`, `warranty_date`, `scrap_date`, `assign_date`, `sam_expiry_date`, `cost`, `partner_ref`, `model`, `serial_no`, `maintenance_team_id`, `technology_type_id`, `implementation_type_id`, `sam_ai_risk_category`, `sam_ai_role`), the recurring cost of the contract (`sam_recurring`, `sam_license_model` flat/per_seat/usage, `sam_billing_cycle` monthly/quarterly/semiannual/annual, `sam_flat_cost`, `sam_purchased_seats`, `sam_seat_unit_cost`, `sam_estimated_usage_qty`, `sam_usage_uom`, `sam_usage_unit_cost`, `sam_notice_period_days`; amounts are non-negative numbers in the company currency and `null` clears them) and, only when `hr_maintenance` is installed, the owner fields `equipment_assign_to`, `employee_id` and `department_id`. Without `hr_maintenance` the owner is written in `owner_user_id`. With it, `owner_user_id` is read-only: Odoo derives it from the assigned employee, so set `equipment_assign_to = "employee"` and `employee_id`; writing `owner_user_id` returns `field_unavailable` with that explanation. `get_information_asset` also returns the computed, read-only `sam_cycle_cost`, `sam_cancellation_deadline` (`sam_expiry_date` minus the notice period) and `sam_currency_id`; sending them in `values` is `unknown_field`. On save the module empties the fields of the license models the asset does not use. Odoo forecasts payments only for assets with `sam_recurring`, a billing cycle, `sam_expiry_date` on or after today, a cost per cycle above 0 and a lifecycle state other than `retired`; `sam_expiry_date` sets the billing day. Fields missing from a database are not accepted or returned.
- Software-asset maintenance requests (only when the **Maintenance** module is installed): `search_asset_maintenance_requests`, `get_asset_maintenance_request`, `list_maintenance_stages` (`maintenance.stage`), `list_maintenance_teams`, `create_asset_maintenance_request`, `update_asset_maintenance_request`, `set_asset_maintenance_request_stage`, `set_asset_maintenance_request_kanban_state`, `archive_asset_maintenance_request`, `unarchive_asset_maintenance_request`. They only see requests with `is_software_asset = True`, `create_asset_maintenance_request` sets it and rejects an `equipment_id` that is not a software asset, and every call uses the `default_is_software_asset` context (the module hides requests otherwise). Date-times use `YYYY-MM-DD HH:MM:SS` in UTC; `request_date` and `repeat_until` are dates.
  - Search dates filter by `schedule_date`, or by `request_date` only for requests without `schedule_date`; `date_to` includes the whole day.
  - Requests archive with Odoo's `archive` field (they have no `active`): searches leave them out unless `include_archived`. Archiving also turns off `recurring_maintenance`, as Odoo's own archive button does.
  - `set_asset_maintenance_request_stage` (verified on Odoo 19): a `done` stage sets `close_date` to today and a non-`done` stage clears it; every stage change resets `kanban_state` to `normal`; a preventive request with `recurring_maintenance` reaching a `done` stage makes Odoo create the next occurrence first (`schedule_date` + interval, default stage), returned as `next_request_id`. Corrective or non-recurring requests create none.
- `create_information_asset_category` / `update_information_asset_category` write translatable texts in an explicit `lang`. Writing a Spanish name as `en_US` would rename the category for every language without its own translation.
- `archive_information_asset` / `unarchive_information_asset`.

Tools only see `maintenance.equipment` records with `is_software_asset = True` and categories with `sam_is_software_category = True`, and set those flags on create. A sent `sam_next_review_date` is kept; when omitted, Odoo computes it from `sam_last_review_date` and the category interval. Without `sam_asset_code`, Odoo assigns one from the category sequence. Creating or updating one asset takes two calls: `search_information_assets(asset_code=...)`, then `create_information_asset` or `update_information_asset`. Request tools only see software-asset maintenance requests and require the `default_is_software_asset` context. Errors start with a stable code (`unknown_field`, `field_unavailable`, `invalid_value`, `invalid_selection`, `invalid_date`, `invalid_relation`, `invalid_request`, `out_of_scope`, `empty_values`).

## Website page text

Website pages store their text in the page's own `ir.ui.view` arch (`view_id`), where every translatable term is stored term-by-term (`xml_translate`). `get_page_texts` and `update_page_texts` read and edit those terms through that arch, so inline tags, attributes and order are preserved and nothing else on the page changes.

**How the original text is identified when the primary language is not English.** The arch's source term is always the page's base (primary) language, which is `en_US` on most sites regardless of the site's display language. `get_field_translations` therefore returns each term with its `source` in `en_US` and the translated value under each requested `lang`. Because of this, `get_page_texts` reports the `source_language` (e.g. `en_US`) and lists each term's source text plus its value per language; an operator identifies the term to change by that source text (and the nearest heading when terms repeat). `update_page_texts` matches `old_text` against that source, or against the term's stored value in the requested `lang`.

**Use these tools, not `update_page_content`, for text changes.** `update_page_content` replaces whole fields (such as the page `content`) and is meant for replacing an entire field's value, not for editing a single string inside a page. To change one text while leaving the rest of the page untouched, use `get_page_texts` to find the term, then `update_page_texts` with `{term_id, lang, old_text, new_text}`. The change is validated (an `old_text` that does not match the term is rejected, never silently ignored), and the whole edit is a single atomic write.

**Safety.** `update_page_texts` refuses to edit a published page; unpublish it or apply the change on a disposable copy first. It validates the requested `lang` against the website's active languages and rejects unknown ones.

## Website page SEO

Website pages carry translatable SEO metadata (the `website.seo.metadata` mixin: `website_meta_title`, `website_meta_description`, `website_meta_keywords`, and `website_meta_og_img` when present). In Odoo 17-19 `website_meta_og_img` is not translatable: it holds one value shared by every language. `get_page_seo` reads those values per language without changing anything; `update_page_seo` changes them, field by field and language by language.

**`get_page_seo(instance, page_id, langs?)`.** Returns the title, description and keywords (plus og image when present) for each requested language, or the website's active languages plus the `en_US` source when `langs` is omitted. Each language is read with Odoo's lang context; a language without its own translation shows the `en_US` value. `translatable_fields` lists which fields vary per language. Never writes.

**`update_page_seo(instance, page_id, changes, dry_run=True).`** Each change is `{"lang": <code>, "field": "website_meta_title"|"website_meta_description"|"website_meta_keywords"|"website_meta_og_img", "old_value": <current text>, "new_value": <replacement>}`. `old_value` must match the current value in that language exactly; a mismatch is rejected instead of silently ignored. `lang` must be active on the page's website, and the same field may not be changed twice in one language (nor `website_meta_og_img` twice at all); both are rejected before any write. A non-translatable field (`website_meta_og_img`) is written once, without a lang context, and reported with `"lang": null`. Because fields are written with the lang context, a published page can be edited (metadata does not change the visible content). `dry_run=True` (the default) returns the proposed diff without writing; `dry_run=False` groups the writes by language and applies them. Length advisories (title > 60 chars, description > 160) are reported but never block. The three text fields must exist and be translatable on the target instance; otherwise the tool reports a clear error and writes nothing.

**Use these tools, not `update_page_content`, for SEO metadata.** `update_page_content` replaces whole fields and is meant for entire field values, not for the translatable SEO text. To change SEO metadata, use `get_page_seo` to see the current per-language values, then `update_page_seo` with matching `old_value`s.

Support-ticket tools target the `helpdesk.ticket` model and require a Helpdesk module that provides that model on the Odoo database, plus appropriate Odoo access rights for the technical user. Helpdesk is not part of every Odoo Community installation; availability depends on the installed edition/modules.

Helpdesk team and stage tools detect the models related to `helpdesk.ticket`, supporting both Enterprise (`helpdesk.team`, `helpdesk.stage`) and OCA Helpdesk (`helpdesk.ticket.team`, `helpdesk.ticket.stage`). Team descriptions may be shown on public ticket-submission forms. OCA stages have a separate `closed` flag; `fold` only folds the board column. Enterprise uses `fold` for its closed-stage behavior, so the `closed` input maps to `fold` there. A stage email template sends automatically when a ticket enters that stage.

Purchase tools use Odoo's standard `purchase.order` and `purchase.order.line` models. They are implemented for the configured XML-RPC path (Odoo 15/18) and JSON-2 path (Odoo 19), but still need live verification on each supported deployment. The bill operation calls Odoo's purchase invoicing action and returns the resulting draft supplier bill (`account.move` with `move_type=in_invoice`); it does not post the bill.


## Marked text format

The content generator saves long-form posts to a Google Doc as marked text, which a person reviews before a client publishes it through this server. The conversion to HTML is a fixed rule implemented once, in `odoo_mcp/marked_text.py`:

| Marked text | HTML |
|---|---|
| `H1: Title` (at most one) | Post `name` when `name` is not passed; if `name` is passed, it wins and the H1 line is dropped |
| `H2: ` … `H6: ` | `<h2>` … `<h6>` |
| Lines starting with `• `, `- ` or `* ` | `<ul><li>` (blank lines between items keep one list) |
| Lines starting with `1. `, `2. ` … | `<ol><li>` |
| Other lines | `<p>` per block separated by blank lines; single line breaks become spaces |
| Bare `http://` or `https://` URLs | `<a href="…">…</a>` |

Before converting, trailing spaces, repeated blank lines, and the Google Docs escapes `\_ \# \* \[ \]` are cleaned, and `&`, `<` and `>` are escaped. The output has no classes or styles, and no content is added or removed: hashtags, calls to action, and similar decisions belong to the generator or the reviewer.

For a translation, pass the translated marked text with the same structure as the primary-language text as `content_marked_text`. Its blocks are paired by position with the post's Odoo translation terms. Odoo translates each link separately from the text before and after it (bold and italics stay inside the term), so each block must also keep the same links. A marked-text link's text is its URL, so a source link with descriptive text, such as «the agency's press release», is translated with the URL; use `content_terms` to translate such link texts. If the number or type of blocks or links differs, or the post contains terms outside its text blocks, the call fails without writing anything; use `content_terms` for such posts. A translated H1 line becomes that language's `name` unless `name` is passed.

## Security model and current limits

- MCP roles restrict tool access and each user can be restricted to named Odoo instances; Odoo permissions and record rules provide a second authorization layer.
- A connection can be restricted to one Odoo company (optional **Company** field on the admin page). The MCP then uses that company on every call and rejects any other with `MCP_COMPANY_RESTRICTED`. Without it, the connection reaches every company of its Odoo user, and calls must name one when there are several. Testing a connection warns, without blocking, when the Odoo user can access several companies: the restriction lives in the MCP, so the API key itself still reaches them. For the strongest separation, also allow only that company for the user in Odoo.
- Permission errors name the layer that refused the call. `MCP_PERMISSION_DENIED` means the MCP user lacks a role or instance access: fix it on the admin page. `ODOO_PERMISSION_DENIED` means the MCP role allows the tool but the connection's Odoo user lacks the permission: fix it in Odoo. When Odoo reports them, the message lists the Odoo groups that allow the operation. Odoo record rules can also hide records from searches without any error, so a missing record may be a permission issue too.
- The Odoo instance name is selected explicitly, and the configured URL must use HTTPS.
- The default Compose binding is `127.0.0.1`; this is a local development setup, not a public deployment recipe.
- Existing SQLite users keep all-instance access during schema migration to preserve current behavior. A `*` scope also grants access to instances added later; review and narrow user scopes as needed.
- The admin page can add, edit, test, deactivate, and reactivate Odoo targets. API keys are kept in `mcp-state/odoo-instances.json` outside the source tree with restrictive file permissions; they are not encrypted by the application.
- Tokens are static bearer tokens. There is no OAuth/OIDC flow, rate limiting, or production audit trail yet.
- The same configured Odoo technical account is used for calls to a target, so Odoo does not attribute each MCP action to a distinct human user.
- The admin page is intended for local use. It loads no third-party resources, runs no inline scripts under its content security policy, and trades the owner token once for an `HttpOnly`, `SameSite=Strict` session cookie that lasts eight hours, so no script in the page can read the token. Remote use requires a deliberate identity, HTTPS, session, and deployment security design.
- No GDPR, AI Act, NIS2, or other compliance certification or conclusion is claimed. Applicability and controls depend on the deployment, data, purpose, and parties involved.

See [Architecture](docs/ARCHITECTURE.md), [Threat model](docs/THREAT_MODEL.md), and [Data protection notes](docs/DATA_PROTECTION.md) for assumptions and open work.

## Run locally

Requirements: Docker Compose and an Odoo instance with an enabled external API.

1. Set up Compose configuration and a private connection directory. For the local default:

   ```sh
   cp compose.env.example .env
   mkdir -p local
   cp .env.example local/.env
   cp odoo-instances.example.json local/odoo-instances.json
   cp mcp-users.example.json local/mcp-users.json
   ```

2. Set an Odoo API key and unique random MCP tokens of at least 32 characters in `local/.env`. Set the initial URL and API-key environment variable name in `local/odoo-instances.json`. In `local/mcp-users.json`, grant each user only the configured instance names they need; `*` means all current and future instances.
3. Start the service:

   ```sh
   docker compose up -d --build
   ```

The MCP endpoint is `http://127.0.0.1:8000/mcp`; the local admin page is `http://127.0.0.1:8001/admin`. The admin page has its own port (`MCP_ADMIN_PORT`), which Compose always publishes on `127.0.0.1` only. The service speaks plain HTTP, so it refuses to start when `/mcp` would be published beyond loopback (`MCP_BIND` other than `127.0.0.1`, or `MCP_HOST` outside Docker) unless `MCP_ALLOW_PLAINTEXT_HTTP=1` is set; with that opt-in it logs a warning, because bearer tokens then travel unencrypted. Use it only on a trusted network that is not reachable from the internet; for anything else, see [Remote access with TLS](#remote-access-with-tls). The admin page never starts beyond loopback, with or without the opt-in. The configured `owner` token is used to sign in; the page exchanges it for a session cookie and does not keep it. User tokens are shown once when created or rotated. Add later Odoo targets from the **Odoo connections** tab; a successful authenticated read is required before creating or editing a connection, and the server repeats the check so a direct API request cannot bypass it. Removing a key is allowed only after deactivating that instance; an instance without a key cannot be reactivated. Local config, instance credentials, SQLite state, and `.env` files are outside Git and the Docker build context.

Choose **JSON-2** for Odoo 19+ or **XML-RPC** for Odoo 15/18 connections in the admin page. XML-RPC needs the database name, Odoo username/login, and an API key (used as the API password); JSON-2 uses an API key and an optional database name. External API availability can depend on the Odoo hosting plan. Odoo 19 introduced JSON-2; Odoo 15 and 18 use the XML-RPC integration path here.

### Remote access with TLS

To reach `/mcp` from other machines, keep `MCP_BIND=127.0.0.1` and put a TLS reverse proxy on the same host in front of it. Clients then send their bearer tokens over HTTPS only, and the plain-HTTP port never leaves the host. A minimal [Caddy](https://caddyserver.com/) configuration, with `mcp.example.com` as an invented name that must resolve to this host:

```caddyfile
mcp.example.com {
	# Only the MCP endpoint; the admin page is not served on this port and stays local.
	handle /mcp* {
		reverse_proxy 127.0.0.1:8000
	}
	respond 404
}
```

Caddy obtains and renews the certificate itself when the name is public; for a name used only inside a private network, use `tls internal` and install Caddy's local CA on the clients, or use certificates from your own CA. Any other proxy (nginx, Traefik) works the same way: terminate TLS, forward only `/mcp`, and pass request bodies and responses through unbuffered. Clients use `https://mcp.example.com/mcp`. If the proxy runs as another container, attach it to the Compose network and forward to `odoo-mcp:8000` instead of publishing the port at all.

When upgrading an existing SQLite user database, the schema adds the instance allowlist while preserving existing access as `*`. After starting the upgraded service, use the admin page to replace `*` with explicit instance names for each account before configuring additional Odoo targets.

To keep configuration outside the repository, set `MCP_CONNECTIONS_DIR` in the ignored project-root `.env` to the private configuration directory. Keep the API key and initial user tokens in that private directory's `.env`. On first startup, the service copies the bootstrap instance settings into `mcp-state/odoo-instances.json`; later API key changes are made in the admin page. Restrict access to this directory and back it up securely. The Compose file defaults to `./local` for a fresh clone.

## Roles

| Role | Tools |
| --- | --- |
| `viewer` | Connection check and company list; project, task, support ticket (with messages), CRM opportunity, and page search/read; Discuss channel search and messages; Helpdesk team, Helpdesk stage, and CRM stage lists; read page text and SEO; archived records can be included in searches |
| `task_editor` | Create and update tasks; list project stages and change task stage/state |
| `task_archiver` | Archive and restore tasks |
| `support_ticket_editor` | Update ticket subject, description, priority, team, stage, and assignee; `clear_assignee` removes the assignee |
| `helpdesk_config_editor` | Create and edit Helpdesk teams and stages |
| `crm_editor` | Create and edit CRM opportunities, change stage, archive, and restore them |
| `partner_viewer` | Search and read contacts and companies, including archived records when requested |
| `partner_editor` | Search, read, create, edit, archive, and reactivate contacts and companies |
| `mail_template_viewer` | Search and read mail templates and list applicable Odoo models |
| `mail_template_editor` | Search, read, create, edit, archive, and reactivate mail templates |
| `mail_template_translator` | Read and update translated template name, subject, and HTML body for an active language |
| `activity_editor` | Search and read mail activity follow-ups and list activity types for a model; create, reschedule, reassign, or complete follow-ups |
| `editorial_viewer` | List Editorial Desk catalogs and the channels' publishing plan; search and read publications and variants |
| `editorial_editor` | `editorial_viewer` tools plus creating and updating publications and variants, setting variant planned dates, linking external references to publications or variants, and archiving or restoring publications |
| `editorial_catalog_editor` | `editorial_viewer` tools plus creating and updating channels and catalog records (subjects, strategies, audiences, formats, brands, publishers, story types, campaigns) |
| `editorial_scheduler` | `editorial_viewer` tools plus scheduling an approved variant that already has a future planned date (calls only Odoo's `action_schedule`) |
| `editorial_status_editor` | `editorial_viewer` tools plus setting a caller-selected variant to ready, written, waiting for media or translation, discarded, or draft; approval is unavailable |
| `editorial_publisher` | `editorial_viewer` tools plus marking caller-selected variants uploaded or errored and recording/updating a variant's published URL, platform post ID, and publication time |
| `project_manager` | Search, read, create, update, archive, and restore projects; list task stages |
| `website_editor` | Edit page content, page text, and page SEO metadata |
| `publisher` | Publish and unpublish pages |
| `blog_editor` | List websites and blogs; rename blogs per language; search, read, create, edit, and translate blog posts |
| `blog_publisher` | List websites and blogs; search, read, publish, and unpublish blog posts |
| `blog_scheduler` | Schedule blog posts for a future date |
| `asset_viewer` | Search and read information assets and their categories, options, and internal users; search employees and read software-asset maintenance requests |
| `asset_editor` | `asset_viewer` tools plus create and update information assets and asset categories (with the new maintenance and owner fields where the modules are installed) |
| `asset_maintenance_editor` | Create, update, and set the stage or kanban state of software-asset maintenance requests |
| `asset_maintenance_archiver` | Archive and reactivate software-asset maintenance requests |
| `asset_archiver` | Archive and reactivate information assets |
| `purchase_viewer` | Search and read RFQs, purchase orders, and their lines |
| `purchase_manager` | Create draft RFQs and edit draft/sent RFQ headers and lines |
| `purchase_approver` | Confirm draft/sent RFQs into purchase orders |
| `vendor_bill_creator` | Create draft supplier bills from confirmed orders with invoiceable quantities |
| `administrator` | All currently registered tools and user administration |

Roles can be combined for a user. `viewer` can find Discuss channels and read channel messages for an inclusive date range, and can search/read CRM opportunities, including archived ones when requested. `crm_editor` adds create, field edit, stage-change, archive, and restore operations. `partner_viewer` provides read access to contacts and companies; `partner_editor` adds creation, edits, archiving, and reactivation. Mail template access is separately granted by the three `mail_template_*` roles; translation tools only write the translatable name, subject, and body fields in the explicitly selected active language. Follow-ups are separately granted by `activity_editor`; scheduling, rescheduling, and reassigning write the follow-up, and completing one posts a note to the record's chatter, after which Odoo archives or deletes the activity depending on version and type (see above). Viewer can also search and read support tickets, including their messages, and list Helpdesk teams and stages. Add `helpdesk_config_editor` for team and stage configuration, or `support_ticket_editor` for ticket changes. Instance access is configured separately per user. New users in the admin page must receive explicit active instance names; use `*` only when they need every current and future instance.

Archiving a project also archives all its tasks. Restoring the project restores all its tasks too, including tasks that were already archived individually before the project was archived.

## Development

Run the unit suite in Docker:

```sh
docker build -f Dockerfile.test -t odoo-projects-mcp-test .
docker run --rm odoo-projects-mcp-test
```

Or locally with `pytest`, which runs only `tests/` and needs no Odoo instance.

Two opt-in live checks are skipped by default:

- Setting `ODOO_TEST_BASE_URL` enables a read-only version probe of `/web/version`. It does not validate authenticated reads, writes, or tenant isolation.
- Setting `ODOO_MCP_LIVE=1` runs the information asset tests in `tests/test_assets_live.py` against a disposable database (see the file for its variables). They write records, so never point them at a real database.

## Deployment (important)

The MCP runs in Docker and `compose.yaml` builds the image with `build: .`, which **copies the code into the image at build time** — it does not mount the project folder. Tenant data lives in a volume mounted from the `mcp-state` folder inside `MCP_CONNECTIONS_DIR` (default `./local`), so it is never part of the image.

Because of this, a plain `docker restart odoo-mcp` only starts the existing image and will run **stale code** if the image was not rebuilt. After any change to the MCP code, rebuild and recreate instead of restarting:

```sh
cd /path/to/odoo-projects-mcp && docker compose up -d --build
```

`--build` rebuilds the image with the current code; `up -d` recreates the container. The `mcp-state` volume is untouched, so tenant data is preserved.

## Project status

The prototype has been exercised against Odoo 19 test instances, and the information asset tools against disposable demo databases over JSON-2 and XML-RPC. Most other authenticated Odoo operations, multi-instance isolation, remote identity, audit retention, and production deployment controls still need a repeatable verification plan before production use. See the [case study](docs/CASE_STUDY.md) for what has been verified and the [HTTP clients guide](docs/MCP_HTTP_CLIENTS.md) for n8n and Apps Script examples.

The project scope and decisions are in [CLAUDE.md](CLAUDE.md). The next engineering priorities are repeatable authorization checks, security/audit controls, and automated CI checks.

## License

This project is licensed under LGPL-3.0. The license was chosen to align with Odoo Community's license; this connector is a separate project and does not contain Odoo source code. See [LICENSE](LICENSE).
