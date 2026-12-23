# marketing-agent

Self-hosted marketing automation for small teams. AI agents watch your numbers, plan the next days, write
posts and email campaigns from your own knowledge base, and check every draft. People approve anything that
leaves the building, with one click in Slack, Teams, email or the dashboard. Adapters publish to whatever
email provider and social networks you already use.

It was built for the [KI-Adventskalender](https://ki-adventskalender.de), a small research team's free AI
advent calendar for schools, and works for any organisation with the same problem: real marketing work,
no marketing department.

```
 Signals ─┐
 Knowledge base ─┼─▶ Planner ─▶ Writer ─▶ Checker ─▶ Your approval ─▶ Publisher ─▶ Mailjet, SendGrid,
 Scout ───┤        (budget,     (voice,    (facts,     (one tap,        (the only     Brevo, Mailchimp,
 Analyst ─┘         moments,     style      links,      named owner      part with     SMTP, LinkedIn,
                    triggers)    skills)    dates)      per day)         credentials)  Instagram, Bluesky,
        ▲                                                                              Mastodon, Postiz,
        └──────────────────────── results flow back as signals ◀──────────────────────  webhooks
```

## What it does

- **Learns the product** in a guided interview: it reads your description, website, code repository and
  documents, asks about what they do not say, takes your brand kit, and drafts a twelve-month plan in which every
  channel, phase and dated moment has a reason. It then decides how the product keeps the people who use it:
  which few messages would help them, which problems the product should fix instead, and how each program's
  effect is measured. It writes the project files and a checklist of what it still needs from you
  ([docs/onboarding.md](docs/onboarding.md)).
- **Plans** from a season plan (phases, weekly budgets, dated moments) and data-driven triggers, then asks a
  model to fill the remaining budget with proposals that each carry a reason.
- **Writes** in every configured language from a knowledge base people own (facts, voice guide, FAQ,
  approved claims, image library). Style skills such as
  [antialgorithm](https://github.com/mankidev/antialgorithm) keep copy from sounding generic. Emails come out
  ready to send: subject, preheader, headline, text and one button in a responsive HTML layout in your brand's
  logo, colour and font, with a plain-text part and the legal footer.
- **Checks** every draft before a person sees it: links must be in the knowledge base or allowed domains and
  must resolve, dates must match the facts, no placeholders, no personal data in public posts, channel length
  limits, banned phrases, required images, plus a model review for unsupported claims and tone. Failing drafts
  are rewritten automatically, then flagged.
- **Asks for approval** according to per-action autonomy levels. Approvals are bound to the exact content:
  edit one character and the approval is void.
- **Publishes** at the right time within quiet hours, blocked weekdays, blackout dates, per-channel caps and
  audience cooldowns, with retries for transient errors and at-most-once sending.
- **Keeps the people who use it** through retention programs the product runs: it writes each message as a
  template with variables the product fills in for each person, checks it, has a person approve it, and hands
  it to the product, which sends it and leaves out a comparison group. No record about a person ever reaches
  it or a model ([docs/retention.md](docs/retention.md)).
- **Measures** what each channel, post and email brought: every own link gets UTM tags, the product exports
  sign-ups by tag, and the email providers' opens, clicks and unsubscribes come in each night. The weekly
  report shows the results and the planner uses them.
- **Scouts** for listings, associations, newsletters, events and partners where your audience is, for people
  to follow up on.

## Safety model

| Rule | Enforced by |
| --- | --- |
| Email campaigns always need a person's approval | Code ceiling (`MAX_AUTONOMY`), not config |
| Retention message templates always need a person's approval | Code ceiling |
| No email, push or SMS from a retention program to an audience with children under 16 | Refused when `retention.yaml` loads, again by the Checker and the Publisher |
| Outreach to ministries, partners or creators is draft-only; a person sends it | Code ceiling |
| An approval only covers the exact content that was reviewed | SHA-256 of the content, re-checked before sending |
| Nothing is sent twice | Atomic state transitions; interrupted sends are flagged, not retried |
| Approval links cannot be triggered by link scanners | Links open a confirmation page; deciding needs a POST |
| Only the Publisher holds provider credentials | Planner, Writer, Checker and Scout never get adapter instances |
| Web content cannot steer the agents | Search results and onboarding sources are passed as delimited data; the Scout and the onboarding agent have no actions |
| One switch stops everything | `marketing-agent pause` or the dashboard's kill switch |
| Every decision is traceable | Hash-chained audit log, verifiable with `marketing-agent audit-verify` |

## Supported providers

| Kind | Built in |
| --- | --- |
| Email | Mailjet, SendGrid, Brevo, Mailchimp, any SMTP server (own consent-tracked contact list with one-click unsubscribe), console (dry run) |
| Social | Postiz (30+ networks), LinkedIn, Instagram, Bluesky, Mastodon, webhook (Zapier, Make, n8n, ...), console (dry run) |
| Product (retention templates) | Signed webhook, folder, console (dry run) |
| Approvals and notifications | Dashboard, Slack (interactive buttons), Microsoft Teams, email, webhook (Mattermost and others), log |
| Language models | Anthropic, OpenAI, OpenRouter, any OpenAI-compatible endpoint (Azure OpenAI, Ollama, vLLM, ...), offline fake |
| Signals | CSV, JSON over HTTP, SQL; email statistics from Brevo, Mailjet, Mailchimp, SendGrid |
| Web search (Scout) | Brave, Tavily, static list |

Anything else plugs in through the `marketing_agent.adapters` entry point; see [docs/adapters.md](docs/adapters.md).

## Quickstart

Requires Python 3.11+.

```bash
pip install git+https://github.com/rssr25/marketing-agent
marketing-agent demo                 # full offline cycle: plan, write, check, approve, publish to files

marketing-agent onboard my-project   # guided interview in the browser that writes the project for you
# or start from an example instead:
marketing-agent init my-project      # quickstart example; or: --example ki-adventskalender
cd my-project
marketing-agent doctor
marketing-agent db upgrade
marketing-agent serve                # dashboard on http://127.0.0.1:8765 plus the job scheduler
```

The quickstart runs without any accounts: a deterministic offline model and console channels that write to
`./data/outbox`. To go live, set a real model under `llm`, switch channels from `type: console` to their
provider, add credentials to `.env`, and run `marketing-agent doctor --online`.

With Docker: put your project in `./project` and run `docker compose up -d --build`.

## Everyday commands

```bash
marketing-agent run cycle            # signals -> plan -> prepare -> publish, once
marketing-agent run analyst          # weekly report now
marketing-agent items list --status pending_approval
marketing-agent approve 3f2a --as ana@example.org
marketing-agent pause                # kill switch
marketing-agent contacts import list.csv --audience teachers --consent-source "registration form 2027"
marketing-agent hash-password        # for auth.users[].password_hash
```

## Documentation

- [Onboarding](docs/onboarding.md): the guided interview that sets up a project
- [Architecture](docs/architecture.md): components, item lifecycle, data model
- [Configuration](docs/configuration.md): every section of `config.yaml`, knowledge base and season plan
- [Adapters](docs/adapters.md): provider notes and how to write your own
- [Measurement](docs/measurement.md): what the product exports, how sign-ups are matched, email statistics
- [Retention](docs/retention.md): retention programs, message templates, and what the product receives
- [Security](docs/security.md): threat model, credentials, prompt injection, deployment hardening
- [Compliance](docs/compliance.md): consent, unsubscribe, minors, platform rules (written with German/EU law in mind)
- [Operations](docs/operations.md): deployment, scheduling, backups, upgrades, monitoring

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest
ruff check src tests && ruff format --check src tests && mypy
```

## License

No license has been chosen yet. Until one is added, all rights are reserved by the repository owner.
