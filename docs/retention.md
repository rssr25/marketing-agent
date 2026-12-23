# Retention programs

A retention program is a message that the product itself sends to people who already use it: a nudge to
finish setting up, a reminder before something closes, a word of thanks after the last step. marketing-agent
writes and checks each message as a template, a person approves it, and a product channel hands it to the
product. From then on the product decides who qualifies, fills in the template for each of them, leaves out a
comparison group and sends it.

Data about people never reaches marketing-agent or a language model. Where a message needs something about the
person or the moment (a first name, the next lesson, the day a trial ends), the template holds a variable such
as `{{ first_name }}`, and the product fills it in.

## From a program to messages

1. `retention.yaml` lists the programs. The onboarding interview drafts it from the retention strategy
   (`knowledge/internal/retention.md`); you can also write or change it by hand.
2. The `plan` job turns each message of each active program into one item per language, of kind
   `retention_message`, on the product channel named in `hand_off`.
3. The `prepare` job lets the Writer draft the template and the Checker check it, with up to
   `checks.max_rewrites` rewrites.
4. A person approves it on its item page, which shows the template, what each variable holds, the text with the
   examples filled in, and what the program is for. These templates never go out without a person:
   `retention_message` is capped at `one_tap` in code.
5. The `publish` job hands the approved template to the product. Its status becomes `published`, shown as
   "Handed to the product". First it compares the template with `retention.yaml` as it is then: a template
   whose program changed or was switched off after drafting is held back as `needs_attention`.

There is no send time: a template goes to the product with the next `publish` run after its approval. When
and to whom it is sent is up to the product, following the program.

Changing a program in `retention.yaml` (its text, trigger, variables, limits, anything) drafts its templates
again. Drafts of the earlier version that were not handed off yet are cancelled. Once the new version is
approved, it replaces the earlier one in the product. A template a person rejected is not drafted again until
its program or message changes. `active: false` stops new drafts and cancels the open ones. It does not take
back a template the product already has: tell the product team to stop the program as well.

Every job reads `retention.yaml` again when it has changed, so a change counts from the next job on. A file that
is not valid stops the job with an error, and the dashboard keeps the last valid version.

## `retention.yaml`

```yaml
hand_off: product                 # the product channel in config.yaml
limits:                           # optional: the product's own limits, in characters
  push: {title: 40, body: 120}
audiences:
  customers: {name: Customers, minors: false, description: Have an account}
  children: {name: Children, minors: true}
programs:
  - id: first-invoice             # lowercase letters, digits, - and _
    name: First invoice
    active: true
    audience: customers           # a key of audiences
    channel: email                # email, in_app, push or sms
    languages: [en, de]           # optional; the project's default language otherwise
    stage: signed up, no invoice sent yet
    need: To see how quickly the first invoice is written.
    trigger: 3 days after someone signed up, if they have not sent an invoice
    events: [signed up, invoice sent]
    limits: once per person; not on weekends; never after an invoice was sent
    consent: a service message about the account the person opened
    hypothesis: If people see that the first invoice takes two minutes, more of them send one within a week.
    metric: share of new accounts that send an invoice within 7 days
    holdout_percent: 10           # 0 to 50; the share of those who qualify who get nothing
    cta_link: first_invoice       # optional; a key of facts.links (not for push: a tap opens the product)
    variables:
      - {name: first_name, means: the first name the person gave at sign-up, example: Sam}
    messages:
      - {id: day-3, when: 3 days after signing up, says: How to write the first invoice from the sample}
```

| Field | Meaning |
| --- | --- |
| `audiences` | Every audience a program addresses. `minors` is required: true when the audience includes children under 16. |
| `channel` | How the product reaches the person: `email`, `in_app`, `push` or `sms`. |
| `trigger`, `events`, `message.when` | Who qualifies and when, in terms of what the product records. The product implements this. |
| `limits` | How often at most, when not to send, and when to stop. The product enforces it. |
| `consent` | The legal basis the product relies on: a message the service needs, or an opt-in it records. |
| `hypothesis`, `metric`, `holdout_percent` | What the program should change, the one number that shows it, and the comparison group. |
| `variables` | What the product fills in for each person. `example` is an invented value used in previews and length checks; never put a real person's data there. |
| `messages` | Each message in order. `says` is the brief the Writer follows. |

Rules the code enforces, whatever the file says:

- Email, push and SMS never go to an audience with `minors: true`; only `in_app` may. `retention.yaml` does not
  load otherwise, and the Checker and the Publisher check every template again.
- A template may use only the variables its program declares.
- Each channel has a length limit, measured with the examples filled in: push 50 characters of title and 150
  of text, in-app 60 and 300, SMS 160, and email subjects `checks.email_subject_max`. Set `limits` to the
  product's own.

## The template

| Part | Email | In-app | Push | SMS |
| --- | --- | --- | --- | --- |
| `title` | the subject | the title, may be empty | the title, may be empty | none |
| `preheader` | one sentence after the subject | none | none | none |
| `headline` | the one idea, above the text | none | none | none |
| `body` | Markdown | plain text | plain text | plain text, with the link |
| `cta` | the button | a button | none | none |
| `sign_off` | who writes, below the button | none | none | none |
| `footer_note` | why the person gets it | none | none | none |

The button leads to the program's `cta_link`. An email template also goes to the product as a finished email
(`html` and `text`): the layout from [`brand`](configuration.md#brand), with the footer, the sender's
address and a `{{ unsubscribe_url }}` the product fills in with the person's own unsubscribe link. Products
that render their own emails can use the parts instead. SMS templates carry no opt-out text: the product adds
what the law requires. Templates carry no UTM tags, because a retention program is measured against its
comparison group, not by the results its links bring.

## Product channels

```yaml
channels:
  product:
    kind: product
    type: webhook
    settings: {url: "https://app.example.org/hooks/templates", secret: "${PRODUCT_WEBHOOK_SECRET}"}
```

| Type | Settings | What it does |
| --- | --- | --- |
| `webhook` | `url`, `secret`, `headers`, `timeout_seconds` | POSTs each approved template as JSON. |
| `file` | `path` | Writes `<path>/<program>/<message>.<language>.json`, replacing the earlier version, for products that read their templates from a folder or a repository. |
| `console` | none | Writes each template to `./data/outbox` and reaches nothing. Every new project starts with it. |

## What the product receives

```json
{
  "event": "retention_template.approved",
  "schema": 1,
  "template": "first-invoice/day-3/en",
  "version": "8b193ed5…",
  "item_id": "2433f687-…",
  "program": {
    "id": "first-invoice", "name": "First invoice", "audience": "customers",
    "stage": "…", "trigger": "…", "events": ["signed up", "invoice sent"],
    "limits": "…", "consent": "…", "hypothesis": "…", "metric": "…", "holdout_percent": 10
  },
  "message": {"id": "day-3", "when": "3 days after signing up"},
  "channel": "email",
  "language": "en",
  "title": "{{ first_name }}, your first invoice",
  "preheader": "…",
  "headline": "…",
  "body": "Hi {{ first_name }}, …",
  "body_format": "markdown",
  "cta": {"label": "Write the first invoice", "url": "https://example.org/first-invoice"},
  "sign_off": "Mara from Example Invoices",
  "footer_note": "You get this email because you opened an account.",
  "html": "<!DOCTYPE html>…",
  "text": "…",
  "variables": [
    {"name": "first_name", "means": "the first name the person gave at sign-up", "example": "Sam"},
    {"name": "unsubscribe_url", "means": "the person's own link to stop these emails, from the product",
     "example": "https://example.org/unsubscribe/…"}
  ],
  "approved_at": "2027-03-02T09:00:00+00:00"
}
```

- `html` and `text` are set for email only: the finished email and its plain-text part, with the variables
  still in place. `cta` is null when the message has no button.
- `template` names the template: program, message and language. A later payload with the same `template`
  and another `version` replaces the earlier one.
- `version` is the SHA-256 of the approved content. The publisher sent exactly what a person approved.
- The webhook adapter sends `Idempotency-Key: <item_id>:<version>`. With a `secret`, it also sends
  `X-Marketing-Agent-Signature: sha256=<hex>`, the HMAC-SHA256 of the raw body under the secret. Check it
  before storing anything, and compare in constant time.
- Answer with any 2xx. A JSON body with an `id` is recorded as the template's id in the product. 429 and 5xx
  answers are retried (`policy.max_publish_attempts`). Other answers fail the item and notify the team.

## What the product does with it

1. Store the template under `template`, keeping the earlier version until a new one arrives.
2. Find the people who qualify from `program.trigger`, `program.events` and `message.when`, and keep to
   `program.limits` and `program.consent`.
3. Put each person who qualifies, once and at random, in the comparison group with a probability of
   `holdout_percent` / 100. Keep that assignment, send them nothing, and record which group each person is in.
4. Fill in every variable from the product's own records. If a value is missing, send nothing to that person
   rather than a message with a gap.
5. Send the template in the person's language. Where the product has no template in that language, it sends
   none.
6. For email, send `html` and `text` as they are, with `{{ unsubscribe_url }}` filled in, and respect
   unsubscribes. For SMS, add the opt-out text the law requires.
7. For each program and group, keep how many people qualified, how many got a message, and the number named
   in `program.metric`. marketing-agent does not import these numbers yet.
