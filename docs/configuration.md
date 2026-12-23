# Configuration

A project is a folder with `config.yaml`, a knowledge folder, an optional `season.yaml`, an optional
`retention.yaml`, and `.env` for secrets. `${VAR}` and `${VAR:-default}` in `config.yaml` are read from the environment (and `.env` next to the
config). Blocks with `enabled: false` are not resolved, so disabled channels need no secrets.

Run `marketing-agent doctor` after every change; `--online` also tests credentials and opens the logo.

## `project`

| Key | Default | Meaning |
| --- | --- | --- |
| `name` | required | Shown in the dashboard and emails. |
| `timezone` | `UTC` | All rules and schedules use this zone. |
| `languages` | `[en]` | Languages content may be written in. |
| `default_language` | first language | Used when a channel or audience sets none. |
| `public_base_url` | `http://localhost:8765` | Base for links in notifications and unsubscribe links. |
| `secret_key` | required | At least 16 characters; signs approval links and sessions. |
| `data_dir` | `./data` | Outbox, reports, SQLite database. |
| `horizon_days` | 14 | How far ahead the planner looks. It plans a week once all of its days are in sight. |
| `paused` | false | Config-level kill switch (the dashboard/CLI switch is separate). |

## `llm`

```yaml
llm:
  default: claude
  providers:
    claude: {type: anthropic, model: claude-opus-5-6, api_key: "${ANTHROPIC_API_KEY}", max_tokens: 16000}
    local: {type: openai_compatible, base_url: "http://localhost:11434/v1", model: llama3.1}
  roles:            # optional per-agent override
    checker: claude
    scout: local
```

Types: `anthropic`, `openai`, `openrouter` (`model` is an OpenRouter model id), `openai_compatible`,
[`claude_code`](#claude-code), `fake`. Common keys: `model`, `api_key`, `base_url`,
`max_tokens`, `temperature`, `timeout_seconds`, `options`. For `openai_compatible`, `options` takes
`token_param`, `auth_header` (`bearer` or `api-key`), `headers`, `query`, `body`.

`max_tokens` (default 4096) caps each reply. Reasoning models count their thinking against the same limit,
so give them more, for example `max_tokens: 16000`, and a longer `timeout_seconds` (default 120), for example
600: a request that times out is sent again and the model starts over. A reply that reaches the limit is cut off; the agent then
stops with an error that says so instead of working with half an answer.

Reasoning also takes time: with a large model, a minute or more per draft. Many servers let you turn it down
through `options.body`. Which switch works depends on the model and the server, so try one on a short
request first:

```yaml
    local:
      type: openai_compatible
      base_url: https://llm.example.org/v1
      model: some-reasoning-model
      max_tokens: 16000
      options:
        body: {reasoning_effort: low}                              # OpenAI-style models, many others
        # body: {chat_template_kwargs: {enable_thinking: false}}   # vLLM with Qwen-style chat templates
```

Every agent asks for a JSON reply. A model that sometimes answers in prose costs a retry each time; servers
that support it can be told to answer in JSON only with `body: {response_format: {type: json_object}}`, next
to any other `body` fields.

### Claude Code

Someone who has a Claude plan (Pro, Max, Team, ...) can let the team think with it, without a key:

```yaml
    claude: {type: claude_code, model: opus, timeout_seconds: 600}
```

[Install Claude Code](https://code.claude.com/docs/en/quickstart), type `claude` in a terminal and sign in there.
Each request then starts the installed program once, and counts towards the limits of the plan, next to
everything else you do with Claude. When a limit is reached, the jobs stop with an error that says so and are
tried again later.

- `model`: `opus`, `sonnet` or `haiku` (each the newest of its kind), or a full model name.
- `options`: `effort` (`low` to `max`) sets how long the model thinks; `env` names more environment variables
  that Claude Code may see, if it is signed in through them, for example `[CLAUDE_CODE_USE_BEDROCK, AWS_PROFILE]`.
- `max_tokens` has no effect; `api_key`, `base_url` and `temperature` are refused. With a key, use `anthropic`.
- It only writes: it gets no tools, no MCP servers, none of your settings, an empty folder to work in, and none
  of the project's keys.
- It is meant for your own use on your own computer. Anthropic wants everyone to use Claude Code with a sign-in of
  their own ([terms](https://code.claude.com/docs/en/legal-and-compliance)), so a team or a server takes a key.

## `channels`

```yaml
channels:
  newsletter:
    kind: email
    type: mailjet
    settings: {api_key: "${MAILJET_API_KEY}", api_secret: "${MAILJET_API_SECRET}",
               sender_name: Team, sender_email: news@example.org}
    test_recipients: [team@example.org]
    audiences:
      customers: {list_id: "12345", language: de, basis: consent,
                  description: people who asked for our news at checkout}
  linkedin:
    kind: social
    type: postiz
    language: de
    settings: {api_key: "${POSTIZ_API_KEY}", integration_id: "abc", provider: linkedin}
```

`basis` records the legal basis for mailing an audience (`consent` or `service`) in the audit log of every
send. Provider settings are listed in [adapters.md](adapters.md).

`kind: product` is the third kind of channel: it hands approved retention message templates to the product,
which sends them ([retention](retention.md)). The season plan and the planner model never use it.

## `approvals`

```yaml
approvals:
  rota: {mon: ana@example.org, tue: ben@example.org}   # the day's approver, shown and notified
  link_ttl_hours: 72
  notifiers:
    slack:
      type: slack
      settings: {bot_token: "${SLACK_BOT_TOKEN}", signing_secret: "${SLACK_SIGNING_SECRET}", channel: "#approvals"}
      events: [pending_approval, needs_attention, failed, report, vetoable]
```

Events: `pending_approval`, `needs_attention`, `published`, `failed`, `report`, `vetoable`.

## `auth`

| Mode | Use |
| --- | --- |
| `password` | Users with scrypt password hashes (`marketing-agent hash-password`). |
| `header` | Behind an SSO proxy (oauth2-proxy, Authelia, Cloudflare Access) that sets `header_name`. Unknown users get the viewer role. |
| `none` | Local only; `serve` refuses to bind to anything but localhost. |

Roles: `admin` (everything, including resume and manual jobs), `approver` (decide, edit, pause), `viewer`.
Link Slack users with `slack_user_id` so their button clicks count as their approval.

## `policy`

```yaml
policy:
  autonomy: {email_campaign: one_tap, social_post: one_tap, outreach: draft_only, report: auto,
             retention_message: one_tap}
  channel_autonomy: {instagram: auto_with_veto}    # per channel, still capped by the code ceilings
  veto_window_minutes: 120
  caps:
    - {channel: instagram, max_items: 1, per_days: 1}
    - {channel: "*", kind: email_campaign, max_items: 2, per_days: 7}
  audience_cooldown_days: 7
  quiet_hours: {start: "20:00", end: "07:00"}
  blocked_weekdays: {email_campaign: [sat, sun]}
  blackout_dates: [2027-12-24]
  max_new_items_per_run: 10
  max_publish_attempts: 3
```

On a network that no [adapter](adapters.md) posts to, set `channel_autonomy: {reddit: draft_only}`: the team
writes the post, and after the OK a person copies it and puts it up. From then on it counts as sent, in the caps, the
planner's view of what went out and the results. "I did not post it" gives it back.

Moments from the season plan follow timing rules but are exempt from caps and cooldowns (people planned them).
They still take up room: the planner is offered a mailing list only on days on which the caps and the cooldown leave
space for one more email, before and after what was sent, what is planned and the moments further ahead.

A cap on a mailing list is the place for the rhythm its readers signed up for, for example `{channel: newsletter,
kind: email_campaign, max_items: 1, per_days: 28}` for a monthly letter.
Code ceilings: `email_campaign` and `retention_message` at most `one_tap`, `outreach` always `draft_only`.
Retention message templates have no send time, so timing rules, caps and cooldowns do not apply to them; the
product applies each program's `limits`.

## `checks`, `utm`, `style`

```yaml
checks:
  allowed_link_domains: [example.org]   # links elsewhere must be listed in facts.links
  verify_links: true                    # open every link and picture while checking
  banned_phrases: ["world-class"]
  builtin_style_rules: true             # built-in list of generic phrases per language
  banned_phrase_severity: warning
  llm_review: true
  max_rewrites: 2
  allow_unknown_dates: false            # dates not in facts.yaml are errors
utm:
  enabled: true
  domains: [example.org]                # defaults to checks.allowed_link_domains
style:
  skills: [./skills/antialgorithm]      # SKILL.md folders or files; only the text is used
```

Two kinds of check read every draft:

- **Fixed rules** find what is wrong for certain. An error keeps the message from going out until it is put right.
- **The model review** (`llm_review`) finds what no rule can see, such as a claim your facts do not hold. A model can
  be mistaken, so its objections block nothing.

Both go to the writer first, who gets `max_rewrites` attempts. What the model still doubts then stands beside the OK
button, and a person decides. A message with such a doubt, or one the model could not read, waits for an OK even where
its autonomy level would send it by itself.

Some rules have no switch, because breaking them is always a mistake:

- a weekday that does not belong to its date ("Sunday, 2 January 2027")
- a placeholder left in the text
- a number that stands only in `knowledge/internal/`
- a web address in a post on Instagram or TikTok, where nobody can tap it; such posts point to the link in the profile
- a text longer than the network takes
- a post without a picture where the network needs one. The writer notes what the picture could show; people see that
  note beside the post, and it is never published. They can give the post a picture there, or take it and post it
  themselves with one of their own
- a picture that does not open, or that its readers would not get to see: a kind of file that many mail programs or the
  network do not show (Instagram takes JPG only), a file that is too large, for Instagram also one that is taller than
  4:5 or wider than 1.91:1

## `brand`

How emails look. Campaigns and retention email templates share one layout: a logo or the product's name at the
top, a white card with a picture (if the writer picked one from your library), the headline, the text, one
button and the closing words, and a footer that says why the person gets it, with the unsubscribe link, legal
notice, privacy notice and the sender's address. It is built from tables with inline styles, so it holds in
Gmail, Apple Mail and Outlook, and it narrows to one column on a phone. Each email also has a plain-text part.

The text of an email is Markdown, and the layout draws some of it as designed blocks. The writer uses them, and
so can you when you change an email:

| Markdown | What it becomes |
| --- | --- |
| `1. **Open the sample.** It has your name already.` | Numbered steps |
| `- **When:** 5 October, 10:00` | A table of details |
| the same with a sentence or two after each label | Highlights with small headings |
| `> Only until Friday.` | A coloured box |
| `> **40%** less waste than last year` | A box with the number in large |
| a command or code between two lines of three backticks | A box in a typewriter font that keeps every space |

```yaml
brand:
  name: Example Invoices            # at the top when there is no logo; defaults to the product's name
  logo_url: https://example.org/logo.png   # https, where mail clients can load it; PNG or JPG, not SVG
  logo_width: 140                   # pixels
  color: "#1d4ed8"                  # buttons, links and the line above the card
  text_color: "#1f2937"
  background: "#f3f4f6"             # around the card
  font: Inter                       # mail clients without it use the system font
  footer:                           # optional: your own words for the footer, per language
    de: {unsubscribe: Abbestellen}
```

The text on the button is white or near-black, whichever reads better on `color`. Links take `color` only
where it reads on white; otherwise they take `text_color`. Onboarding fills this section from the brand kit.

The footer and the page behind its unsubscribe link are built in for English, German, French, Spanish,
Portuguese, Italian, Dutch, Polish, Turkish, Swedish, Danish, Norwegian, Finnish and Czech
([`languages.yaml`](../src/marketing_agent/languages.yaml)). For another language, give all of its words under
`footer`: `unsubscribe`, `imprint`, `privacy`, `why`, `stop`, `stop_text`, `stopped` and `stopped_text`. The
Checker holds back an email in a language that has none.

## `signals`, `scout`, `schedule`

```yaml
signals:
  lookback_days: 28                     # how far back sources are imported each night
  conversion_metric: signups            # what counts as a result: signups, orders, bookings, ...
  stats_days: 30                        # how long after sending email statistics are refreshed
  sources:
    platform:
      type: sql
      settings:
        url: "${PLATFORM_DB_URL}"
        query: |
          SELECT date(created_at) AS day, 'signups' AS metric, count(*) AS value,
                 utm_source, utm_medium, utm_campaign, utm_content
          FROM accounts WHERE created_at >= :since GROUP BY 1, 4, 5, 6, 7
scout:
  enabled: true
  search: {type: brave, settings: {api_key: "${BRAVE_API_KEY}", country: DE}}
  queries: ["freelancer newsletter directory", "tools for small businesses list"]
schedule:          # cron expressions in project.timezone; null disables
  analyst: "0 8 * * mon"
  scout: "0 9 1 * *"
```

Signal sources: `csv` (`path`, `date_field`, `value_field`, `metric` or `metric_field`, `dimension_fields`),
`http_json` (same mapping plus `url`, `headers`, `bearer_token`, `items_path`, `since_param`), `sql`
(`url`, `query` returning `day`, `metric`, `value` and any dimension columns).

The signals job also imports the statistics of recent email campaigns from the providers, so it runs
whenever there is a signal source or an enabled email channel. [Measurement](measurement.md) explains what
the product should export so the reports can tell which channel, post or email brought each result.

## Knowledge base

```
knowledge/
  facts.yaml       organization (name, imprint_url, privacy_url, contact_email, address), product,
                   links (named URLs usable as CTAs), dates (named dates the Checker accepts), facts, hashtags
  voice.md         tone guide; voice.de.md etc. override per language
  faq.md, claims.md, docs/*.md
  assets.yaml      [{id, url, alt (text or per language), tags, channels, ai_generated}]
  internal/*.md    for planning only: goals, numbers of the business, the marketing plan
```

What may be said in public and what may not are kept in two places. Everything outside `internal/` can turn up in a
text. `internal/` is read by the planner alone: it decides what to talk about and when, and the agents that write
and check texts never see these files. The planner's reason for a message is shown to the people who approve it,
not to the writer. Should a number from there turn up in a draft all the same, the draft is held back. So put a
sentence such as "half of our courses are not full" into `internal/`, never into `docs/` or `facts.yaml`.

Pictures are used from their address on the web, so it has to open for anyone. One that somebody gives a post on the
dashboard joins `assets.yaml`, and the team can use it again. After the team has shown a picture on a channel, it lets
that picture rest there for two weeks. You can pick any of them at any time.

Emails need `organization.address` for the mandatory footer, and `organization.imprint_url` where the law asks
for an imprint ([compliance](compliance.md#who-sends-it)).

## Season plan

```yaml
campaign: my-campaign-2027        # utm_campaign
phases:
  - {name: announce, start: 2027-09-01, end: 2027-11-30, goal: "...", why: "...",
     channels: [linkedin, newsletter], weekly_budget: {social_post: 3, email_campaign: 1}}
moments:
  - {id: launch, date: 2027-10-05, time: "09:30", title: "Launch day", brief: "...", why: "...",
     channels: [instagram], languages: [de, en], cta_link: home}
triggers:
  - id: slow-week
    metric: signups
    filter: {country: DE}
    condition: {op: "<", value: 50, window_days: 7, aggregate: sum}
    action: {channel: newsletter, audience: customers, intent: "...", send_time: "09:00"}
    cooldown_days: 7
    phases: [announce]
```

`weekly_budget` is how much of each kind (`social_post`, `email_campaign`, `outreach` for personal emails) a phase
may bring in a calendar week, on all channels together. Everything in that week counts against it: moments,
triggers, what waits for an OK or for help, and what has gone out. A rejected message frees its place. The
planner runs every day, but asks the model only while a week in sight still has room. It fills days from
tomorrow on, because someone has to read each message before it goes out, so set the numbers to what your team
can carry. Days outside every phase, and phases without a budget, get nothing but moments and triggers.

`why` is optional on phases and moments. The planner model sees a phase's `why` next to its goal, and a moment's
`why` becomes the reason shown on the items it creates. `marketing-agent onboard` fills both in.

## Retention programs

```yaml
retention:
  path: ./retention.yaml
```

`retention.yaml` lists the messages the product sends to the people who already use it: their audiences,
channels, triggers, variables and comparison groups. [retention.md](retention.md) explains every field and
what the product does with the approved templates.
