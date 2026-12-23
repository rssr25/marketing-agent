# marketing-agent

A marketing team for products that do not have one. AI agents learn your product, plan the year, write posts
and emails from your own facts, and check every draft. A person says OK to whatever goes out, with one click in
the dashboard, Slack, Teams or an email. Adapters publish through the email provider and social networks you
already use. You host it yourself.

It is not made for one kind of product: an interview in your browser learns yours. The project began with the
[KI-Adventskalender](https://ki-adventskalender.de), a small research team's free AI advent calendar for schools,
which is included as an example.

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

- **Learns the product** in an interview: it reads your description, website, documents and code, asks about
  what they do not say, picks up your look, and drafts a twelve-month plan in which every channel, phase and
  dated moment has a reason. It then decides how the product keeps the people who use it: which few messages
  would help them, which problems the product should fix instead, and how each program's effect is measured. You
  change both plans in your own words until they are right ([docs/onboarding.md](docs/onboarding.md)).
- **Plans** from a season plan (phases, weekly budgets, dated moments) and data-driven triggers, then asks a
  model to fill the remaining budget with proposals that each carry a reason.
- **Writes** in every configured language from a knowledge base people own (facts, voice guide, FAQ,
  approved claims, image library). Style skills such as
  [antialgorithm](https://github.com/mankidev/antialgorithm) keep copy from sounding generic. Each text differs
  from what went out before it. Emails come out ready to send: subject, preheader, headline, text and one button in
  a responsive HTML layout in your brand's logo, colour and font, with a plain-text part and the legal footer. What
  only the team may know, such as goals and numbers of the business, stays with the planner and reaches no text.
- **Checks** every draft before a person sees it. Fixed rules hold back what is wrong for certain: a link that is
  not in the knowledge base or does not open, a date that is not in the facts or falls on another weekday, a
  placeholder, personal data in a public post, a number only the team may know, a text longer than the network
  takes, a missing picture. Then a second model reads it for claims, offers and tone that the facts do not cover.
  The writer puts right what they find. What the model still doubts stands beside the OK button: a person decides.
- **Asks for approval** according to per-action autonomy levels. Approvals are bound to the exact content:
  edit one character and the approval is void.
- **Publishes** at the right time within quiet hours, blocked weekdays, blackout dates, per-channel caps and
  audience cooldowns, with retries for transient errors and at-most-once sending.
- **Keeps the people who use it** through retention programs the product runs: it writes each message as a
  template with variables the product fills in for each person, checks it, has a person approve it, and hands
  it to the product, which sends it and leaves out a comparison group. No record about a person ever reaches
  it or a model ([docs/retention.md](docs/retention.md)).
- **Measures** what each channel, post and email brought, in what counts for you: sign-ups, orders, bookings.
  Every own link gets UTM tags, the product exports the daily counts by tag, and the email providers' opens,
  clicks and unsubscribes come in each night. The weekly report shows the results and the planner uses them.
- **Scouts** for listings, associations, newsletters, events and partners where your audience is, for people
  to follow up on.

## The dashboard

Four pages, each with one question:

- **Today:** what needs you now? You see each message as its reader will, with the decision beside it: say OK,
  change it, ask for a change, move it, or keep it from going out. An OK can be taken back until the message is
  sent. Below is what goes out in the next two weeks.
- **Plan:** what happens this year, and why?
- **Results:** what did it bring, and which post or email brought it?
- **Team:** who is working on what, what is it connected to, and what does it still need from you?

## Safety model

| Rule | Enforced by |
| --- | --- |
| Email campaigns always need a person's approval | Code ceiling (`MAX_AUTONOMY`), not config |
| Retention message templates always need a person's approval | Code ceiling |
| No email, push or SMS from a retention program to an audience with children under 16 | Refused when `retention.yaml` loads, again by the Checker and the Publisher |
| Outreach to partners, media or creators is draft-only; a person sends it | Code ceiling |
| An approval only covers the exact content that was reviewed | SHA-256 of the content, re-checked before sending |
| Nothing the reviewing model doubts goes out without a person | Such a message waits for an OK, whatever its autonomy level |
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
| Language models | Anthropic, OpenAI, OpenRouter, any OpenAI-compatible endpoint (Azure OpenAI, Ollama, vLLM, ...), the Claude Code on your computer with your own Claude plan, offline fake |
| Signals | CSV, JSON over HTTP, SQL; email statistics from Brevo, Mailjet, Mailchimp, SendGrid |
| Web search (Scout) | Brave, Tavily, static list |

Anything else plugs in through the `marketing_agent.adapters` entry point; see [docs/adapters.md](docs/adapters.md).

## Quickstart

Requires Python 3.11+.

```bash
pip install git+https://github.com/rssr25/marketing-agent
marketing-agent onboard my-product
```

That opens the interview at http://127.0.0.1:8765. At its end the team starts to work, and its dashboard takes the
interview's place. Later, `marketing-agent -c my-product/config.yaml serve` starts the dashboard and the timetable.

You need no accounts to begin: posts and emails are written to files in `my-product/data/outbox`. To go live,
switch channels from `type: console` to their provider in `config.yaml`, add credentials to `.env`, and run
`marketing-agent doctor --online`.

To look around first, without a language model:

```bash
marketing-agent demo                 # one full cycle on this computer: plan, write, check, approve, publish to files
marketing-agent init my-example      # a finished example project; or: --example ki-adventskalender
marketing-agent -c my-example/config.yaml serve
```

With Docker: put your project in `./project` and run `docker compose up -d --build`.

## Everyday commands

```bash
marketing-agent run cycle            # signals -> plan -> prepare -> publish, once
marketing-agent run analyst          # weekly report now
marketing-agent items list --status pending_approval
marketing-agent approve 3f2a --as ana@example.org
marketing-agent pause                # kill switch
marketing-agent contacts import list.csv --audience customers --consent-source "newsletter form 2027"
marketing-agent hash-password        # for auth.users[].password_hash
```

## Documentation

- [Onboarding](docs/onboarding.md): the interview that sets up a project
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
