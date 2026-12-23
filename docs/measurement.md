# Measurement

Measurement answers two questions: which channels, posts and emails bring results, and how each email did. The
weekly report shows the answers, and the planner uses them when it proposes the next posts and emails.

You decide what counts as a result: sign-ups, orders, bookings, downloads, donations. `signals.conversion_metric`
names it, and onboarding fills it in. Pages and reports use your word; `signups` reads "sign-ups" there, and
`new_customers` "new customers". This page uses sign-ups as its example.

Two kinds of numbers go into it:

1. **Email statistics.** marketing-agent imports these from your email provider itself. You set nothing up.
2. **Sign-ups by UTM tag.** Your product has to export these, because only the product knows who signed up.
   The [contract](#what-the-product-exports) below says what it should export.

Without the second kind, the reports can count posts and emails but cannot say what any of them brought.

## How links are tagged

The writer adds UTM parameters to every link that points at your own domains (`utm.domains`, or else
`checks.allowed_link_domains`):

| Parameter | Value |
| --- | --- |
| `utm_source` | The channel's `utm_source` setting, or else the channel's name, such as `newsletter` or `linkedin`. Outreach uses `outreach`. |
| `utm_medium` | `email` for campaigns, `social` for posts (`utm.medium_email`, `utm.medium_social`), `referral` for outreach. |
| `utm_campaign` | The season plan's `campaign`, as a slug. |
| `utm_content` | The item's reference: the moment id for moments, the trigger id for triggers. Without one, the first 8 characters of the item id. |

In a personal email only links behind words are tagged. An address that is written out stays as it is, because the
recipient reads it. "Copy the text" on the dashboard copies the letter with its links.

For example, a newsletter for the moment `launch` links to
`https://example.org/signup?utm_source=newsletter&utm_medium=email&utm_campaign=my-campaign-2027&utm_content=launch`.

The report works out the same tags again from each published item, using the same code as the writer. That
is how a sign-up's tags lead back to the post or email it came from.

## What the product exports

The product needs to do two things.

**Keep the tags until the person signs up.** Read the `utm_*` parameters from the address of the page where
the visit starts, carry them to the sign-up (for example in a hidden form field or the server-side session),
and store them with it. Ask your data protection officer whether the way you keep them needs consent.

The product decides which visit a sign-up counts for. Storing the tags of the visit that ended in the sign-up is
the simplest choice.

**Export daily counts, not people.** Export one row per day and tag combination, with these columns:

| Column | Content |
| --- | --- |
| `day` | The date, as `YYYY-MM-DD`. |
| `metric` | The name in `signals.conversion_metric`, such as `signups` or `orders`. |
| `value` | The number of sign-ups. |
| `utm_source`, `utm_medium`, `utm_campaign`, `utm_content` | The stored tags. Leave a value empty when the sign-up had no such tag. |

Leave out names, email addresses and ids. marketing-agent needs only the counts.

Any of the three signal sources can read the export. A read-only SQL view or query is the simplest:

```yaml
signals:
  sources:
    platform:
      type: sql
      settings:
        url: "${PLATFORM_DB_URL}"          # a database user that can only read this view
        query: |
          SELECT date(created_at) AS day, 'signups' AS metric, count(*) AS value,
                 utm_source, utm_medium, utm_campaign, utm_content
          FROM accounts WHERE created_at >= :since
          GROUP BY 1, 4, 5, 6, 7
```

The same numbers as JSON over HTTP, for example from `GET /stats/signups?since=2027-02-01` returning
`{"rows": [{"day": "2027-02-24", "count": 5, "utm_source": "newsletter", ...}]}`:

```yaml
    platform:
      type: http_json
      settings:
        url: https://example.org/stats/signups
        bearer_token: "${PLATFORM_STATS_TOKEN}"
        since_param: since
        items_path: rows
        date_field: day
        value_field: count
        metric: signups
        dimension_fields: [utm_source, utm_medium, utm_campaign, utm_content]
```

A CSV file takes `path` and the same column settings (`date_field`, `value_field`, `metric`,
`dimension_fields`). The signals job imports every source each night (`schedule.signals`) for the last
`signals.lookback_days` days. It replaces numbers it already has, so a corrected export simply overwrites them.

Older exports that call the source column `referral_source` or `source` also work. In that case sign-ups
count per channel, but not per post or email.

## How sign-ups are matched

For each sign-up row in the report's period:

- If it has no `utm_source`, it counts as **without a source tag**. It is not credited to any channel.
- If it has a `utm_source`, it counts for that channel.
- If it also has a `utm_content`, it is credited to the published post or email whose own links carry the same
  source and content tags. When the row has a `utm_campaign`, that has to match too. Only posts and emails
  published up to 60 days before the period count.
- What a person took to send themselves counts from the moment they took it.
- Posts and emails that share their tags are counted together. This happens when a trigger fires more than
  once, or when the same moment goes out in two languages on one channel.
- The row counts as **not matched** when no published post or email carries its tags. It also counts as not
  matched when posts from two campaigns carry them and the row has no campaign tag to tell them apart. This
  happens with an older campaign, with tags typed by hand, or with a moment id reused in a later campaign.
  Nothing is guessed.

## Email statistics

Every night, the publisher asks the provider for the totals of each email campaign sent in the last
`signals.stats_days` days (30 by default). The publisher is the only component that holds provider
credentials.

The totals are stored as signals with source `email_stats`:

- **Metrics:** `email_sent`, `email_delivered`, `email_opens`, `email_clicks`, `email_unsubscribes`,
  `email_bounces` and `email_complaints`.
- **Day:** the day the campaign was sent. Each night's import replaces the previous totals.
- **Dimensions:** `item`, `channel`, `audience`, `campaign` and `utm_content`.

Opens and clicks count people, not events.

| Provider | What it reports |
| --- | --- |
| `brevo` | Everything: unique opens and clicks, hard and soft bounces added up. |
| `mailjet` | Everything. "Delivered" is Mailjet's sent count: a message counts as sent once the receiving server accepted it. |
| `mailchimp` | Everything except delivered, which Mailchimp does not report. Clicks are the subscribers who clicked. |
| `sendgrid` | Everything. Bounces come as one number. |
| `smtp` | Only the number sent, from its delivery log. An SMTP server does not report opens, clicks or bounces back. |
| `console` | Nothing. It sends nothing. |

When a provider cannot be reached, the other campaigns and sources are still imported. Then the signals job
fails and names each one that failed, and the dashboard's Team page shows the problem.

Only totals per campaign are imported, never who opened or clicked.

## Where the numbers show up

- **The weekly report** (`schedule.analyst`, or `marketing-agent run analyst`) has three sections:
  - sign-ups by channel, compared with the period before;
  - sign-ups by post or email;
  - a table of the emails sent, with delivered, opened, clicked, unsubscribed, bounced and sign-ups.

  The model writes its summary and recommendations from the same numbers.
- **The planner** sees the results of the last 28 days. It is told to do more of what brought sign-ups, and
  to say so when the numbers are too small to go on.
- **The Results page** of the dashboard shows sign-ups by channel, post and email for 7, 28 or 90 days, compared
  with the days before, how each email did, and every other imported number.

## Settings

```yaml
signals:
  conversion_metric: signups   # the metric that counts sign-ups
  stats_days: 30                     # how long after sending the email statistics are refreshed
  lookback_days: 28                  # how far back signal sources are imported each night
```

The signals job runs when there is a signal source or an enabled email channel.

## Limits

- **Opens are a rough number.** Many mail apps load images on their own, which looks like an open. Clicks
  and sign-ups are more reliable.
- **Tracking at the provider.** If open or click tracking is turned off at the provider, those numbers stay
  empty. Whether to track opens and clicks is a question for your data protection officer
  ([compliance](compliance.md#open-and-click-tracking)).
- **Social networks.** Their own numbers (reach, reactions) are not imported. Sign-ups through the tagged
  links show what each post brought.
- **Untagged sign-ups.** People who type the address or find you through a search engine arrive without tags.
  The report counts them, but does not credit them to any channel.
