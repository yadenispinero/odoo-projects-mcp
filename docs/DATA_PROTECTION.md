# Data protection notes

This document describes design questions for deployment owners. It is not legal advice, a GDPR assessment, a DPIA, or a compliance declaration.

## Data flow

The MCP service can read and modify project names, task descriptions, assignments, deadlines, Discuss channel messages, CRM opportunity contact and pipeline data, contacts and company addresses, email template recipients and content (including dynamic expressions), support ticket subjects, descriptions, and messages, mail activity summaries and notes, purchase order and supplier bill data, customer references, website page content, texts, and SEO metadata, and blog posts. Editorial Desk tools read and write publications, their channel variants, and external references (source, draft, and media URLs with notes), which can quote or link to third parties. These fields may contain personal or commercially sensitive data depending on how the Odoo instance is used. The information asset tools also read and write the asset register, which records the kinds of personal data an asset holds, its legal basis, data location, retention, owners, processors, and where its credentials are kept (a location such as a password-manager entry, never the credentials themselves; callers must not send secrets in that field). Tool results leave Odoo and are returned to the configured MCP client; the client may send them to an AI provider or retain them in workflow history.

## Questions to answer for each deployment

- Who determines the purpose and means of processing, and what are the controller/processor roles?
- What personal or commercially sensitive data can appear in project, task, Discuss, CRM, contact, mail template, support ticket, purchase, supplier, customer, asset register, editorial, page, blog, and mail activity (follow-up summary and note) fields?
- Which lawful basis and notices apply to each purpose?
- Which client and AI provider receive tool results, where are they hosted, and what are their retention and training settings?
- What data is necessary for each tool, and can fields or outputs be reduced further?
- How long are service, proxy, workflow, and AI-provider logs retained?
- How are access requests, correction, deletion, incidents, and data subject rights handled across Odoo and downstream clients?
- Are international transfers, subprocessors, or a DPIA relevant for the specific deployment?

## Existing design choices

- Tools return selected fields rather than arbitrary model records.
- Mail activity tools reach only an allowlist of business models (leads, contacts, projects, tasks, support tickets, purchase orders); activities on HR, applicant or other models are refused even when the Odoo user could read them.
- MCP callers receive only the tools allowed by their assigned roles, and only for the instances in their allowlist.
- A connection can be restricted to one Odoo company, so its tools cannot reach the others through the MCP.
- Odoo permissions and record rules remain active.
- Tokens and Odoo API keys are intended to remain server-side. API keys are never returned to the browser after saving.
- The local admin page loads no third-party resources (scripts and fonts are served by the MCP itself), so opening it sends no visitor data to external providers. The page sends the owner token once to open a session and does not keep it: the session is an `HttpOnly`, `SameSite=Strict` cookie scoped to `/admin`, held only in the service's memory and ended after 8 hours, on sign-out, or on restart. Only the light/dark preference is kept in local storage.
- Connection tests show the administrator the Odoo user and the names of the companies it can access; the page does not keep them.
- The prototype does not define a general-purpose audit retention policy or AI-provider policy.

The GDPR requires appropriate safeguards and demonstrable accountability; the actual obligations depend on the processing and deployment. The AI Act's relevance depends on the system's intended purpose and use case. Neither applicability nor compliance is established by this connector alone. See the [European Commission's GDPR principles](https://commission.europa.eu/law/law-topic/data-protection/information-business-and-organisations/principles-gdpr_en) and [AI Act FAQ](https://digital-strategy.ec.europa.eu/en/faqs/navigating-ai-act).
