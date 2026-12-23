"""The Writer turns a brief into a draft for one channel and language, using the knowledge base, the voice
guide and any style skills (for example antialgorithm). Your own links get UTM tags afterwards."""

from __future__ import annotations

from datetime import timedelta

from pydantic import BaseModel, Field
from sqlalchemy import select

from marketing_agent.agents.base import context_block, public_brief, render_prompt, timing
from marketing_agent.agents.checker import MAX_HASHTAGS
from marketing_agent.app import App
from marketing_agent.channels.base import (
    NETWORKS,
    channel_max_length,
    channel_network,
    channel_takes_links,
)
from marketing_agent.clock import to_local
from marketing_agent.db import ItemRow
from marketing_agent.errors import ConfigError
from marketing_agent.languages import language_name
from marketing_agent.llm import complete_json
from marketing_agent.models import ActionKind, Content, Issue, ItemStatus, MediaRef
from marketing_agent.pictures import offered
from marketing_agent.repository import content_of
from marketing_agent.retention import BUTTON_CHANNELS, spec_of
from marketing_agent.skills import skills_prompt
from marketing_agent.utm import item_tags, tag_links

KIND_LABELS = {
    ActionKind.EMAIL_CAMPAIGN: "an email campaign",
    ActionKind.SOCIAL_POST: "a social media post",
    ActionKind.OUTREACH: "a personal outreach message",
    ActionKind.RETENTION_MESSAGE: "a message template that the product sends to people who already use it",
}
CHANNEL_LABELS = {
    "email": "an email",
    "in_app": "an in-app message",
    "push": "a push notification",
    "sms": "an SMS",
}
# How long a good post usually is. Where it is not listed, the length limit says enough.
USUAL_WORDS = {"instagram": "50 to 110", "facebook": "40 to 90", "linkedin": "80 to 180"}
# The writer sees what went out on a channel before, so that no two messages sound the same.
EARLIER_DAYS, EARLIER_ITEMS, EARLIER_CHARS = 45, 6, 500


class EmailDraft(BaseModel):
    subject: str
    preheader: str = ""
    headline: str = Field(default="", description="the one idea in a few words, above the text")
    body_markdown: str
    cta_label: str = Field(default="", description="what the button says; empty when there is no cta_url")
    sign_off: str = Field(
        default="", description="below the button: who writes, after a closing line at most"
    )
    footer_note: str = Field(default="", description="why the person gets this email, in one sentence")
    asset_ids: list[str] = Field(default_factory=list, description="at most one picture for the top")


class SocialDraft(BaseModel):
    text: str
    hashtags: list[str] = Field(default_factory=list)
    asset_ids: list[str] = Field(default_factory=list)
    picture_idea: str = Field(
        default="",
        description="what a photo or short video for this post should show, in one sentence, for the "
        "colleague who takes it",
    )


class OutreachDraft(BaseModel):
    recipient: str
    subject: str
    body_markdown: str


class TemplateDraft(BaseModel):
    title: str = Field(
        default="", description="the email's subject, or the push or in-app title; empty for an SMS"
    )
    preheader: str = Field(default="", description="emails only: one sentence that adds to the subject")
    headline: str = Field(default="", description="emails only: the one idea in a few words, above the text")
    body: str = Field(description="Markdown for an email; plain text otherwise")
    cta_label: str = Field(default="", description="what the button says, when there is a cta_url")
    sign_off: str = Field(default="", description="emails only: who writes, after a closing line at most")
    footer_note: str = Field(default="", description="emails only: why the person gets this email")


class Writer:
    def __init__(self, app: App) -> None:
        self.app = app

    def draft(
        self, item: ItemRow, *, previous: Content | None = None, issues: list[Issue] | None = None
    ) -> Content:
        kind = ActionKind(item.kind)
        kb = self.app.kb
        conf = self.app.cfg.channels.get(item.channel)
        max_length = channel_max_length(self.app.cfg, item.channel) if conf else None
        brief = item.brief or {}
        cta_url = kb.link(brief.get("cta_link"))
        network = channel_network(self.app.cfg, item.channel) if conf else None
        links = conf is None or channel_takes_links(self.app.cfg, item.channel)
        goes_out = to_local(item.scheduled_for, self.app.tz)
        audience_desc = ""
        if conf and item.audience and item.audience in conf.audiences:
            audience_desc = conf.audiences[item.audience].description
        spec = spec_of(brief) if kind == ActionKind.RETENTION_MESSAGE else None
        if kind == ActionKind.RETENTION_MESSAGE and spec is None:
            raise ConfigError(f"item {item.id} is a retention message without its program")
        email = kind == ActionKind.EMAIL_CAMPAIGN or (spec is not None and spec.channel == "email")
        button = bool(cta_url) and (
            kind == ActionKind.EMAIL_CAMPAIGN or (spec is not None and spec.channel in BUTTON_CHANNELS)
        )

        system = render_prompt(
            "writer",
            kind=kind.value,
            kind_label=KIND_LABELS.get(kind, kind.value),
            place=NETWORKS.get(network or "", "this channel"),
            links=links,
            usual_words=USUAL_WORDS.get(network or ""),
            product=kb.facts.product.name,
            org=kb.facts.organization.name,
            language=item.language,
            language_name=language_name(item.language),
            subject_max=self.app.cfg.checks.email_subject_max,
            max_length=max_length or 3000,
            max_hashtags=MAX_HASHTAGS,
            template_channel=spec.channel if spec else "",
            template_channel_label=CHANNEL_LABELS.get(spec.channel, spec.channel) if spec else "",
            max_title=spec.max_title if spec else None,
            max_body=spec.max_body if spec else None,
            email=email,
            button=button,
            voice=kb.voice_for(item.language),
            skills=skills_prompt(self.app.skills),
            knowledge=kb.prompt_context(),
        )
        context: dict[str, object] = {
            "product": kb.facts.product.name,
            "item": {
                "kind": kind.value,
                "channel": item.channel,
                "network": (network or conf.type) if conf else None,
                "audience": item.audience,
                "audience_description": audience_desc,
                "language": item.language,
                "brief": public_brief(brief),
                "cta_url": cta_url if links else None,
                "max_length": max_length,
                **timing(kb, goes_out),
            },
            "hashtags": kb.facts.hashtags,
        }
        if spec is not None:
            item_context = context["item"]
            assert isinstance(item_context, dict)
            item_context["audience_description"] = spec.audience_name
            item_context["channel"] = spec.channel  # how the product reaches the person, not the hand-off
            # The product decides when, for each person.
            for key in ("network", "goes_out", "days_seen_from_then", "max_length"):
                item_context.pop(key)
            context["template"] = spec.model_dump(
                mode="json", exclude={"version", "consent", "hypothesis", "metric", "holdout_percent"}
            )
        if kind in (ActionKind.SOCIAL_POST, ActionKind.EMAIL_CAMPAIGN):
            kept = [kb.asset(m.asset_id) for m in previous.media if m.asset_id] if previous else []
            library = {a.id: a for a in [*kept, *offered(self.app, item)] if a}
            context["available_assets"] = [
                {"id": a.id, "alt": a.alt_for(item.language), "tags": a.tags} for a in library.values()
            ]
            context["earlier_messages"] = self._earlier(item)
        if previous is not None:
            context["previous_draft"] = previous.model_dump(mode="json")
        if issues:
            context["fix_these_issues"] = [f"[{i.severity}] {i.code}: {i.message}" for i in issues]
        user = context_block(context) + "\nWrite the draft now, as the JSON object described above."
        llm = self.app.llm.for_role("writer")

        if kind == ActionKind.EMAIL_CAMPAIGN:
            e = complete_json(llm, system=system, user=user, schema=EmailDraft)
            content = Content(
                subject=e.subject.strip(),
                preheader=e.preheader.strip() or None,
                headline=e.headline.strip() or None,
                body=e.body_markdown.strip(),
                cta_label=(e.cta_label.strip() or None) if button else None,
                cta_url=cta_url if button else None,
                sign_off=e.sign_off.strip() or None,
                footer_note=e.footer_note.strip() or None,
                media=self._pictures(e.asset_ids[:1], item.language),
            )
        elif kind == ActionKind.RETENTION_MESSAGE:
            assert spec is not None
            t = complete_json(llm, system=system, user=user, schema=TemplateDraft)
            return Content(
                subject=t.title.strip() or None,
                preheader=(t.preheader.strip() or None) if email else None,
                headline=(t.headline.strip() or None) if email else None,
                body=t.body.strip(),
                cta_label=(t.cta_label.strip() or None) if button else None,
                cta_url=cta_url if button else None,
                sign_off=(t.sign_off.strip() or None) if email else None,
                footer_note=(t.footer_note.strip() or None) if email else None,
            )  # no UTM tags: retention is measured against the comparison group, not by conversions
        elif kind == ActionKind.OUTREACH:
            o = complete_json(llm, system=system, user=user, schema=OutreachDraft)
            content = Content(
                subject=o.subject.strip(), body=o.body_markdown.strip(), recipient=o.recipient.strip()
            )
        else:
            s = complete_json(llm, system=system, user=user, schema=SocialDraft)
            tags = list(dict.fromkeys(t.strip().lstrip("#") for t in s.hashtags if t.strip()))
            content = Content(
                body=s.text.strip(),
                hashtags=tags,
                media=self._pictures(s.asset_ids, item.language),
                picture_idea=s.picture_idea.strip() or None,
            )
        return self.tag(item, content)

    def _earlier(self, item: ItemRow) -> list[dict[str, str]]:
        """What people on the same channel got, or will have got, before this message; the newest first."""
        with self.app.db.session() as session:
            rows = session.scalars(
                select(ItemRow)
                .where(
                    ItemRow.channel == item.channel,
                    ItemRow.language == item.language,
                    ItemRow.id != item.id,
                    ItemRow.scheduled_for <= item.scheduled_for,
                    ItemRow.scheduled_for > item.scheduled_for - timedelta(days=EARLIER_DAYS),
                    ItemRow.status.not_in([ItemStatus.REJECTED.value, ItemStatus.CANCELLED.value]),
                    ItemRow.content.is_not(None),
                )
                .order_by(ItemRow.scheduled_for.desc())
                .limit(EARLIER_ITEMS)
            ).all()
            earlier = [(row.scheduled_for, content_of(row)) for row in rows]
        return [
            {
                "when": f"{to_local(when, self.app.tz):%A %d %B}",
                **({"subject": content.subject} if content.subject else {}),
                "text": content.body[:EARLIER_CHARS],
            }
            for when, content in earlier
            if content
        ]

    def _pictures(self, asset_ids: list[str], language: str) -> list[MediaRef]:
        assets = (self.app.kb.asset(asset_id) for asset_id in asset_ids)
        return [asset.media(language) for asset in assets if asset is not None]

    def tag(self, item: ItemRow, content: Content) -> Content:
        """Add UTM parameters to links that point at your own domains. In a personal email nobody should have
        to read them, so there only links behind words get them."""
        cfg = self.app.cfg
        if not cfg.utm.enabled or item.kind == ActionKind.RETENTION_MESSAGE.value:
            return content
        tags = item_tags(
            cfg,
            kind=item.kind,
            channel=item.channel,
            campaign=item.campaign or self.app.season.campaign,
            item_id=item.id,
            ref=(item.brief or {}).get("ref"),
        )

        def tagged(text: str) -> str:
            return tag_links(
                text,
                domains=cfg.link_domains(),
                source=tags.source,
                medium=tags.medium,
                campaign=tags.campaign,
                content=tags.content,
                behind_words=item.kind == ActionKind.OUTREACH.value,
            )

        parts = {"body": content.body, "sign_off": content.sign_off, "cta_url": content.cta_url}
        return content.model_copy(update={key: tagged(text) for key, text in parts.items() if text})
