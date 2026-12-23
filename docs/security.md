# Security

## What can go wrong, and what stops it

| Risk | Control |
| --- | --- |
| A model writes something false, off-brand or harmful | Facts-only prompts, fixed rules (links, dates, placeholders, personal data, numbers only the team may know), a model review whose doubts stand beside the OK button, human approval |
| Content changes after approval (bug, agent, person) | Approval bound to the content SHA-256; the Publisher re-checks it |
| Mass email sent without a person | Email autonomy is capped at one-tap in code; config cannot raise it |
| A retention message reaching people without a person's approval | Retention message templates are capped at one-tap in code; the product receives only approved versions, each with its content hash |
| A forged template reaching the product | The product webhook signs every body with HMAC-SHA256 (`X-Marketing-Agent-Signature`); the product checks it before storing anything |
| Records about people reaching a model | Retention templates hold variables that the product fills in; agents see only what each variable means and an invented example |
| Duplicate sends after a crash or retry | Atomic `scheduled -> publishing` claim; interrupted items are flagged, not resent; SMTP keeps a per-recipient delivery log |
| Prompt injection through web pages, emails or comments | The Scout only sees search snippets as delimited data and can only propose candidates; onboarding sources (websites, repositories, documents) reach a model that can only draft files a person reviews; no agent that reads untrusted text holds credentials; Claude Code, when it is the model, runs without tools, in an empty folder and without the project's keys |
| Another web page driving a dashboard without sign-in, or the onboarding interview | They listen on localhost only and answer only requests addressed to a localhost name, so DNS rebinding cannot reach them |
| Leaked approval links | HMAC-signed, expiring, bound to the content hash; opening a link changes nothing until a POST; `Referrer-Policy: no-referrer` |
| Stolen dashboard session | `SameSite=Lax`, `Secure` when served over https, CSRF tokens on every form, configurable session length |
| Credential exposure | Secrets only in environment variables or `.env`; HTTP errors include response snippets but never request headers |
| Tampering with history | Hash-chained audit log (`marketing-agent audit-verify`) |
| A bad day | Kill switch in the dashboard and CLI stops all publishing immediately |

## Deployment checklist

- Serve the dashboard behind a TLS reverse proxy; set `project.public_base_url` to the https URL.
- Use `auth.mode: header` behind your SSO, or `password` with individual accounts. Never `none` on a network.
- Generate `MA_SECRET_KEY` with at least 32 random characters; rotating it invalidates open approval links
  and sessions.
- Give provider API keys the narrowest scope available (send-only keys where the provider supports them).
- Use a read-only database user for SQL signal sources.
- Pin style skills to a reviewed commit; they are third-party text inside your prompts.
- Back up the database; it holds the audit log and consent records.

## Reporting

Report security problems privately to the repository owner rather than in a public issue.
