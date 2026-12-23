# Architecture

## Components

| Component | Module | Role |
| --- | --- | --- |
| Onboarding | `onboarding/` | The interview (`marketing-agent onboard`): reads the product's sources and look, asks, drafts the plan and the retention strategy in the background, writes the project files. Model only, no adapters. |
| Knowledge base | `knowledge.py` | Facts, voice, FAQ, claims, assets, and `internal/` for the planner alone. Read-only for agents; people edit it, ideally in git. |
| Season plan | `season.py` | Phases with goals and weekly budgets, dated moments, metric triggers. |
| Retention programs | `retention.py` | Messages the product sends to people who already use it (`retention.yaml`); each becomes a template item. |
| Signals | `signals/` | Imports metrics (sign-ups, orders, activity, ...) from CSV, HTTP or SQL into `signals`. |
| Measurement | `measurement.py` | Matches results (sign-ups, orders, ...) to channels, posts and emails by their UTM tags; email statistics as signals. |
| Planner | `agents/planner.py` | Moments, triggers and retention templates deterministically, then model proposals within the remaining budget. |
| Writer | `agents/writer.py` | Drafts per channel and language, knowing the day the text goes out and what went out before it; tags own links with UTM parameters. Retention templates use the variables the product fills in. |
| Checker | `agents/checker.py` | Fixed rules, then a model review. What a rule finds blocks a message. What the model objects to goes to the Writer, and what is left of it to the person who decides. |
| Approval service | `approvals.py` | Autonomy levels, content-hash-bound approvals, signed links, veto, reschedule, edit. |
| Policy engine | `policy.py` | Autonomy ceilings, quiet hours, weekdays, blackout dates, caps, audience cooldowns. |
| Publisher | `agents/publisher.py` | The only component that uses credentials. Pre-flight checks, sending, retries, email statistics; hands retention templates to the product. |
| Analyst | `agents/analyst.py` | Weekly report from signals, measurement results and the publishing history. |
| Scout | `agents/scout.py` | Web search for channels and partners; proposes candidates only. |
| Pipeline | `pipeline.py` | Jobs with lease locks and run records; the write-check-rewrite loop. |
| Dashboard | `web/` | FastAPI + server-rendered pages: Today, Plan, Results, Team and the log; Slack interactivity; unsubscribe endpoint. |
| Serving | `serving.py` | The dashboard with its timetable (`serve`), and the hand-over from the interview to the dashboard at the same address (`onboard`). |
| CLI | `cli.py` | Setup, jobs, decisions, contacts, kill switch, demo. |

## Item lifecycle

```
planned ──write+check──▶ pending_approval ──approve──▶ scheduled ──due──▶ publishing ──▶ published
   │                        │      │                     │   ▲                 │
   │ a rule still fails     │      └─reject─▶ rejected   │   └─retry (transient)┤
   ▼                        │                            │                     ▼
needs_attention ◀──edit─────┘   draft_only items: approve ─▶ handed_off        failed
```

* `needs_attention` after writing means that a fixed rule still finds an error after `checks.max_rewrites`
  rewrites, or one that only a person can put right, such as a missing postal address. An objection of the model
  review alone never leads there.
* `handed_off` means that a person sends it. That is where `draft_only` items go after the OK, and a post that
  lacks only its picture when somebody takes it over. It counts as sent from then on, unless they give it back.
* An approval holds for the day the item was planned for. When that day passes before the `publish` job gets to
  it, because sending was paused or nothing was running, the item goes back to `pending_approval` without its
  approval. Up to an hour late counts as on time.
* An item nobody decided on becomes `cancelled` three days after its time, so that it does not bury what can still
  go out. The dashboard lists these, and a person can bring one back. The planner and the weekly report see how
  many there were and what they lacked: an OK, a picture, a correction. What was planned but not written before its time is not written any more.
* `auto` items skip `pending_approval` and are scheduled with a system approval, unless the model review objects to
  something or could not run: then they wait for an OK like the others.
* `auto_with_veto` items are scheduled with a veto deadline; until then anyone can stop them, which sends
  them back to `pending_approval`.
* An item stuck in `publishing` for 30 minutes becomes `needs_attention`: the provider may or may not have
  sent it, so a person checks before retrying.
* A retention message template has no send time: once approved it is `scheduled` for the next `publish` run,
  which hands it to the product. `published` means the product has it. When `retention.yaml` changes, open
  drafts of the earlier version become `cancelled`.

## Jobs

| Job | Default schedule | What it does |
| --- | --- | --- |
| `signals` | 02:00 daily | Import metrics for the lookback window and the statistics of recent email campaigns (idempotent upsert). |
| `plan` | 02:30 daily | Create items week by week, up to each week's budget, as far as the planning horizon reaches, and a template item for each new or changed retention message. |
| `prepare` | every 15 min | Write, check, rewrite, submit for approval, notify. |
| `publish` | every 5 min | Send due, approved items; hand approved retention templates to the product. |
| `analyst` | Monday 08:00 | Weekly report to the dashboard, a Markdown file, and notifiers. |
| `scout` | off | Search for channel candidates. |

Jobs run in the `serve` process (APScheduler) or from external cron via `marketing-agent run <job>`. `serve` makes
up for what it missed: a computer that was off or asleep at 02:30 plans as soon as it is back, and a job that failed
runs again after an hour. `publish` never waits for the other jobs, which run one after the other. A lease
lock per job in the database keeps several instances from running the same job at once.

## Data model

`items` (the unit of work), `audit_events` (hash chain), `signals`, `channel_candidates`, `contacts` and
`deliveries` (SMTP channel), `reports`, `job_runs`, `locks`, `settings` (kill switch). Schema changes go
through Alembic migrations in `src/marketing_agent/migrations`.

## Prompts

Prompt templates live in `src/marketing_agent/agents/prompts/*.md.j2`. Each starts with a `ROLE:` line and
receives its data in a `<context>` JSON block. The knowledge base is included as delimited reference text, and
every prompt states that context is data, not instructions.
