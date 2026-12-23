"""The application container: configuration, database, knowledge base, policy, LLMs and adapters, created
once and shared by agents, the scheduler, the CLI and the web dashboard."""

from __future__ import annotations

import logging
import threading
from zoneinfo import ZoneInfo

from marketing_agent.approvals import ApprovalService
from marketing_agent.channels.base import (
    AdapterContext,
    Channel,
    EmailChannel,
    ProductChannel,
    SocialChannel,
    build_channel,
)
from marketing_agent.clock import Clock, to_local
from marketing_agent.config import AppConfig, load_config
from marketing_agent.db import Database, ItemRow
from marketing_agent.errors import ConfigError
from marketing_agent.knowledge import Asset, KnowledgeBase, add_claim, load_knowledge
from marketing_agent.languages import language_name
from marketing_agent.llm import LLMRouter
from marketing_agent.models import ActionKind, ItemStatus
from marketing_agent.notify import ItemSummary, NotificationHub, build_notifiers
from marketing_agent.pictures import add_picture
from marketing_agent.policy import PolicyEngine
from marketing_agent.repository import content_of, is_paused, report_of
from marketing_agent.retention import RetentionPlan, fill_content, load_retention, spec_of
from marketing_agent.season import SeasonPlan, load_season
from marketing_agent.skills import StyleSkill, load_skills
from marketing_agent.web import words

log = logging.getLogger(__name__)


class App:
    def __init__(
        self,
        cfg: AppConfig,
        *,
        clock: Clock | None = None,
        db: Database | None = None,
        llm: LLMRouter | None = None,
        notifications: NotificationHub | None = None,
    ) -> None:
        self.cfg = cfg
        self.clock = clock or Clock()
        self.tz = ZoneInfo(cfg.project.timezone)
        self.db = db or Database(cfg.database_url())
        self._files_lock = threading.Lock()
        self.kb: KnowledgeBase
        self.season: SeasonPlan
        self.retention: RetentionPlan
        self._read_files()
        self.skills: list[StyleSkill] = load_skills([cfg.resolve(p) for p in cfg.style.skills])
        self.policy = PolicyEngine(cfg)
        self.approvals = ApprovalService(cfg, self.policy, self.clock)
        self.llm = llm or LLMRouter(cfg)
        self.adapter_ctx = AdapterContext(cfg=cfg, clock=self.clock, db=self.db)
        self._channels: dict[str, Channel] = {}
        self._notifications = notifications

    @classmethod
    def from_path(cls, path: str, **kwargs: object) -> App:
        return cls(load_config(path), **kwargs)  # type: ignore[arg-type]

    # ------------------------------------------------------------------ the project's files

    def _read_files(self) -> None:
        """Knowledge base, season plan and retention programs. If one is invalid, none is replaced."""
        cfg, stamp = self.cfg, self._files_stamp()
        kb = load_knowledge(cfg.knowledge_dir)
        season = load_season(cfg.season_file, channels=set(cfg.outbound_channels()))
        retention = load_retention(
            cfg.retention_file,
            languages=cfg.project.languages,
            channels={name: conf.kind for name, conf in cfg.enabled_channels().items()},
            links=set(kb.facts.links),
        )
        self.kb, self.season, self.retention, self._stamp = kb, season, retention, stamp

    def _files_stamp(self) -> tuple[tuple[str, int, int], ...]:
        """Changes when someone saves, adds or removes one of the files."""
        places = [self.cfg.knowledge_dir, self.cfg.season_file, self.cfg.retention_file]
        files = [f for p in places if p for f in ([p] if p.is_file() else p.rglob("*")) if f.is_file()]
        return tuple((str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in sorted(files))

    def refresh(self) -> None:
        """Read the files again if someone changed them. Every job starts with this."""
        with self._files_lock:
            if self._files_stamp() != self._stamp:
                self._read_files()
                log.info("read the knowledge base, the season plan and the retention programs again")

    def remember(self, claim: str) -> None:
        """Add a statement a person vouches for to the knowledge base."""
        with self._files_lock:
            add_claim(self.cfg.knowledge_dir, claim)
            self._read_files()

    def add_picture(self, url: str, alt: str, language: str, *, ai_generated: bool = False) -> Asset:
        """Put a picture from the web that a person chose into the library."""
        with self._files_lock:
            asset_id = add_picture(self.cfg.knowledge_dir, url, alt, language, ai_generated=ai_generated)
            self._read_files()
        asset = self.kb.asset(asset_id)
        assert asset is not None
        return asset

    # ------------------------------------------------------------------ adapters

    def channel(self, name: str) -> Channel:
        if name not in self._channels:
            self._channels[name] = build_channel(self.cfg, name, self.adapter_ctx)
        return self._channels[name]

    def email_channel(self, name: str) -> EmailChannel:
        channel = self.channel(name)
        if not isinstance(channel, EmailChannel):
            raise ConfigError(f"channel {name!r} is not an email channel")
        return channel

    def social_channel(self, name: str) -> SocialChannel:
        channel = self.channel(name)
        if not isinstance(channel, SocialChannel):
            raise ConfigError(f"channel {name!r} is not a social channel")
        return channel

    def product_channel(self, name: str) -> ProductChannel:
        channel = self.channel(name)
        if not isinstance(channel, ProductChannel):
            raise ConfigError(f"channel {name!r} is not a product channel")
        return channel

    @property
    def notifications(self) -> NotificationHub:
        if self._notifications is None:
            self._notifications = NotificationHub(build_notifiers(self.cfg, self.adapter_ctx))
        return self._notifications

    # ------------------------------------------------------------------ state

    def paused(self) -> bool:
        with self.db.session() as session:
            return is_paused(session, self.cfg.project.paused)

    def summary(self, item: ItemRow) -> ItemSummary:
        content, report, brief = content_of(item), report_of(item), item.brief or {}
        spec = spec_of(brief) if item.kind == ActionKind.RETENTION_MESSAGE.value else None
        if content and spec:
            content = fill_content(content, spec)  # as one person sees it
        what = words.what(self.cfg, item.kind, item.channel, spec)
        if len(self.cfg.project.languages) > 1:
            what += f" in {language_name(item.language)}"
        when = to_local(item.scheduled_for, self.tz)
        blocking = [i.message for i in report.blocking] if report else []
        approver = self.approvals.approver_for(item.scheduled_for)
        return ItemSummary(
            id=item.id,
            what=what,
            kind=item.kind,
            channel=item.channel,
            audience=item.audience,
            language=item.language,
            when_local=f"{when:%a} {when.day} {when:%b %Y, %H:%M}",
            autonomy=item.autonomy,
            title=(content.subject or "") if content else "",
            preview=content.social_text()[:3000] if content else "",
            why=words.plain(
                spec.hypothesis if spec else brief.get("reason") or brief.get("intent", ""), spec
            ),
            warnings=[i.message for i in report.doubts + report.warnings] if report else [],
            errors=blocking or ([item.error] if item.error else []),
            approver=approver,
            decides=words.actor(self.cfg, approver) if approver else "",
            external_url=item.external_url,
            needs="a picture" if report and report.lacks_a_picture else "help",
        )

    def notify_item(self, event: str, item: ItemRow) -> None:
        # Links never carry an identity: notifications often land in shared channels, so whoever follows a
        # link signs in (or uses Slack buttons, which map to the Slack user who clicked).
        links = self.approvals.links(item, None)
        self.notifications.item_event(event, self.summary(item), links)

    def notify_after_submit(self, item: ItemRow) -> None:
        if item.status == ItemStatus.PENDING_APPROVAL.value:
            self.notify_item("pending_approval", item)
        elif item.status == ItemStatus.SCHEDULED.value and item.approved_by == "policy:auto_with_veto":
            self.notify_item("vetoable", item)

    def close(self) -> None:
        for channel in self._channels.values():
            try:
                channel.close()
            except Exception:  # pragma: no cover - best effort
                log.debug("closing channel %s failed", channel.name, exc_info=True)
        self.db.dispose()
