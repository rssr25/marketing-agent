# Adapters

## Email

| Type | Settings | Notes |
| --- | --- | --- |
| `mailjet` | `api_key`, `api_secret`, `sender_name`, `sender_email`, `reply_to`, `locales` | Campaign drafts on a contact list (`list_id`, optional `segment_id`). Unsubscribe: `[[UNSUB_LINK_xx]]`. |
| `sendgrid` | `api_key`, `sender_id`, `suppression_group_id` or `custom_unsubscribe_url`, `sender_name`, `sender_email` | Marketing Single Sends to `list_id` or `segment_id`. Test copies via Mail Send. |
| `brevo` | `api_key`, `sender_name`, `sender_email` | Email campaigns to `list_id` or `segment_id`; `{{ unsubscribe }}`. |
| `mailchimp` | `api_key` (data center taken from the key), `server_prefix`, `sender_name`, `sender_email` | Audience id as `list_id`, saved segment as `segment_id`; `*\|UNSUB\|*`. |
| `smtp` | `host`, `port`, `username`, `password`, `security` (`starttls`, `ssl`, `none`), `max_per_minute`, `sender_*` | Mails the consenting contacts of an audience from the `contacts` table, with RFC 8058 one-click unsubscribe served by the dashboard. Resumes without duplicates after a failure. |
| `console` | `outbox` | Writes `.eml` files instead of sending. |

Brevo, Mailjet, Mailchimp and SendGrid report each campaign's totals (sent, delivered, opens, clicks,
unsubscribes, bounces, complaints) for the reports; SMTP reports the number sent. See
[measurement](measurement.md#email-statistics) for what each one covers.

Every campaign is rendered with a footer containing the unsubscribe link, imprint, privacy link and postal
address. Provider sends are not retried automatically once the "send" call was made, because they are not
idempotent on the provider side.

## Social

| Type | Settings | Limits and notes |
| --- | --- | --- |
| `postiz` | `api_key`, `integration_id`, `provider` (Postiz `__type`, e.g. `linkedin`, `instagram`, `x`), `base_url` (cloud `https://api.postiz.com/public/v1`, self-hosted `https://<domain>/api/public/v1`), `provider_settings` | One channel per connected Postiz integration. Media is uploaded to Postiz first. |
| `linkedin` | `access_token`, `author_urn` (`urn:li:organization:<id>`), `version` (YYYYMM) | Posts API; images via the Images API; text converted to LinkedIn "little text". Keep `version` current. 3000 characters. |
| `instagram` | `access_token`, `ig_user_id`, `graph_version`, `media_type` (`FEED` or `STORIES`) | Needs public image URLs (asset library). Stories only for Business accounts. AI images get Meta's label. 2200 characters. |
| `bluesky` | `identifier`, `app_password`, `service` | Link and hashtag facets; up to 4 images. 300 characters. |
| `mastodon` | `base_url`, `access_token`, `visibility` | Up to 4 images; idempotency key per item. 500 characters by default. |
| `webhook` | `url`, `secret`, `headers`, `network` | POSTs JSON signed with HMAC-SHA256 (`X-Marketing-Agent-Signature`). Use for Zapier, Make, n8n, Buffer bridges. |
| `console` | `network`, `max_length` | Writes JSON files instead of posting. |

Checks and limits follow the network a channel posts to, whichever adapter carries it: the direct
adapters' own network, Postiz's `provider`, and `network` for the console and webhook adapters. An Instagram
channel through Postiz, for example, gets Instagram's 2200-character limit and the rule that every post needs
an image. Set `max_length` in any social channel's settings to override the limit.

## Product

Product channels (`kind: product`) hand approved retention message templates to the product, which sends them
to the people who qualify. [retention.md](retention.md) describes the payload and what the product does with
it.

| Type | Settings | Notes |
| --- | --- | --- |
| `webhook` | `url`, `secret`, `headers`, `timeout_seconds` | POSTs each template as JSON, signed with HMAC-SHA256 (`X-Marketing-Agent-Signature`), with `Idempotency-Key: <item>:<version>`. 429 and 5xx answers are retried. |
| `file` | `path` | Writes `<path>/<program>/<message>.<language>.json`, replacing the earlier version in one step. |
| `console` | none | Writes JSON files to `./data/outbox`. |

## Writing your own adapter

1. Subclass `EmailChannel`, `SocialChannel`, `ProductChannel`, `Notifier`, `SignalSource`, `SearchProvider` or
   `LLMProvider`. A product channel implements `hand_off(payload, *, item_id)`.
2. Define a nested pydantic `Settings` model; it validates the `settings:` block.
3. Raise `TransientAdapterError` for retryable failures and `PermanentAdapterError` for the rest.
   An email channel can also override `campaign_stats(external_id, *, item_id, sent_at)` to return an
   `EmailStats` with the campaign's totals. The default returns `None`: no statistics.
4. Register it in your package:

```toml
[project.entry-points."marketing_agent.adapters"]
"email.postmark" = "my_package.postmark:PostmarkChannel"
"social.threads" = "my_package.threads:ThreadsChannel"
```

Then use `type: postmark` or `type: threads` in `config.yaml`.

```python
from pydantic import BaseModel
from marketing_agent.channels.base import SocialChannel
from marketing_agent.http import make_client, request
from marketing_agent.models import PublishResult


class ThreadsSettings(BaseModel):
    access_token: str
    max_length: int | None = None


class ThreadsChannel(SocialChannel):
    Settings = ThreadsSettings
    default_max_length = 500

    def publish(self, post, *, item_id):
        with make_client() as client:
            data = request(client, "POST", "https://example/api/posts",
                           json={"text": post.text}, service="threads").json()
        return PublishResult(external_id=data["id"])
```

Use `marketing_agent.http.request` for retries and error classification; it never logs request headers.
