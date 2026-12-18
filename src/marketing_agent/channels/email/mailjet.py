"""Mailjet (Sinch). Campaigns go through the ``/v3/REST/campaigndraft`` API against a Mailjet contact list;
test copies go through Send API v3.1."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from marketing_agent.channels.base import EmailChannel
from marketing_agent.channels.email import SenderSettings, test_subject
from marketing_agent.config import AudienceConfig
from marketing_agent.errors import PermanentAdapterError
from marketing_agent.http import make_client, request
from marketing_agent.models import PublishResult
from marketing_agent.rendering import RenderedEmail

LOCALES = {
    "de": "de_DE",
    "en": "en_US",
    "fr": "fr_FR",
    "es": "es_ES",
    "it": "it_IT",
    "nl": "nl_NL",
    "pt": "pt_PT",
}
UNSUB_LANGS = {"de": "DE", "fr": "FR", "es": "ES", "it": "IT", "nl": "NL"}


class MailjetSettings(SenderSettings):
    api_key: str
    api_secret: str
    base_url: str = "https://api.mailjet.com"
    locales: dict[str, str] = Field(default_factory=dict, description="Override language -> Mailjet locale")


class MailjetChannel(EmailChannel):
    Settings = MailjetSettings
    settings: MailjetSettings

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        s = self.settings
        self._client = make_client(timeout=s.timeout_seconds, auth=(s.api_key, s.api_secret))
        self._base = s.base_url.rstrip("/")

    def unsubscribe_placeholder(self, language: str) -> str:
        return f"[[UNSUB_LINK_{UNSUB_LANGS.get(language, 'EN')}]]"

    def _locale(self, language: str) -> str:
        return self.settings.locales.get(language) or LOCALES.get(language, "en_US")

    def send_campaign(
        self, email: RenderedEmail, *, audience_key: str, audience: AudienceConfig, item_id: str
    ) -> PublishResult:
        if not audience.list_id:
            raise PermanentAdapterError(f"mailjet audience {audience_key!r} needs list_id")
        draft: dict[str, Any] = {
            "Locale": self._locale(email.language),
            "Sender": self.settings.sender_name,
            "SenderEmail": self.settings.sender_email,
            "Subject": email.subject,
            "ContactsListID": int(audience.list_id),
            "Title": f"{email.subject[:90]} [{item_id[:8]}]",
        }
        if audience.segment_id:
            draft["SegmentationID"] = int(audience.segment_id)
        if self.settings.reply_to:
            draft["ReplyEmail"] = self.settings.reply_to
        created = request(
            self._client, "POST", f"{self._base}/v3/REST/campaigndraft", json=draft, service="mailjet"
        ).json()
        try:
            draft_id = created["Data"][0]["ID"]
        except (KeyError, IndexError, TypeError) as exc:
            raise PermanentAdapterError(f"mailjet: unexpected campaigndraft response {created!r}") from exc
        request(
            self._client,
            "POST",
            f"{self._base}/v3/REST/campaigndraft/{draft_id}/detailcontent",
            json={"Html-part": email.html, "Text-part": email.text},
            service="mailjet",
        )
        # Sending is not idempotent at Mailjet, so no automatic retry here.
        request(
            self._client,
            "POST",
            f"{self._base}/v3/REST/campaigndraft/{draft_id}/send",
            json={},
            retries=0,
            service="mailjet",
        )
        return PublishResult(external_id=str(draft_id), details={"list_id": audience.list_id})

    def send_test(self, email: RenderedEmail, recipients: list[str]) -> None:
        message = {
            "From": {"Email": self.settings.sender_email, "Name": self.settings.sender_name},
            "To": [{"Email": r} for r in recipients],
            "Subject": test_subject(email.subject),
            "TextPart": email.text,
            "HTMLPart": email.html,
        }
        request(
            self._client, "POST", f"{self._base}/v3.1/send", json={"Messages": [message]}, service="mailjet"
        )

    def check(self) -> list[str]:
        try:
            request(
                self._client,
                "GET",
                f"{self._base}/v3/REST/contactslist",
                params={"Limit": 1},
                service="mailjet",
            )
        except Exception as exc:
            return [str(exc)]
        return []

    def close(self) -> None:
        self._client.close()
