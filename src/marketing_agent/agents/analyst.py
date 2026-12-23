"""The Analyst writes a weekly report from the signals and the publishing history: which channels and
campaigns brought results (via referral source and UTM dimensions), and what to change next."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import select

from marketing_agent import audit
from marketing_agent.agents.base import context_block, render_prompt
from marketing_agent.app import App
from marketing_agent.clock import local_to_utc, to_local
from marketing_agent.db import ItemRow, ReportRow
from marketing_agent.llm import complete_json
from marketing_agent.measurement import (
    STATS_SOURCE,
    Results,
    markdown,
    metric_name,
    number,
    results,
    tags_for,
)
from marketing_agent.models import SENT_STATUSES, TIMELESS_KINDS, TROUBLE_STATUSES, ItemStatus
from marketing_agent.signals import summarize


class AnalystOutput(BaseModel):
    summary: str
    highlights: list[str] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)


class Analyst:
    def __init__(self, app: App) -> None:
        self.app = app

    def run(self, end: date | None = None, days: int = 7) -> ReportRow:
        today = to_local(self.app.clock.now(), self.app.tz).date()
        end = end or (today - timedelta(days=1))
        start = end - timedelta(days=days - 1)
        start_utc = local_to_utc(datetime.combine(start, datetime.min.time()), self.app.tz)
        end_utc = local_to_utc(datetime.combine(end + timedelta(days=1), datetime.min.time()), self.app.tz)
        with self.app.db.session() as session:
            signals = summarize(session, end=end, days=days, exclude_sources=[STATS_SOURCE])
            measured = results(
                session, self.app.cfg, self.app.tz, self.app.season.campaign, start=start, end=end
            )
            published = list(
                session.scalars(
                    select(ItemRow).where(
                        ItemRow.status.in_([s.value for s in SENT_STATUSES]),
                        ItemRow.published_at >= start_utc,
                        ItemRow.published_at < end_utc,
                    )
                )
            )
            upcoming = list(
                session.scalars(
                    select(ItemRow)
                    .where(
                        ItemRow.status.in_([ItemStatus.SCHEDULED.value, ItemStatus.PENDING_APPROVAL.value]),
                        ItemRow.scheduled_for >= end_utc,
                        ItemRow.scheduled_for < end_utc + timedelta(days=7),
                    )
                    .order_by(ItemRow.scheduled_for)
                )
            )
            let_go = Counter(
                session.scalars(
                    select(ItemRow.error).where(
                        ItemRow.status == ItemStatus.CANCELLED.value,
                        ItemRow.kind.not_in([kind.value for kind in TIMELESS_KINDS]),
                        ItemRow.scheduled_for >= start_utc,
                        ItemRow.scheduled_for < end_utc,
                    )
                )
            )
            failed = session.scalars(
                select(ItemRow.id).where(ItemRow.status.in_([s.value for s in TROUBLE_STATUSES]))
            ).all()
        by_channel = Counter(i.channel for i in published)
        published_list = [
            {
                "when": f"{to_local(i.published_at or i.scheduled_for, self.app.tz):%a %d %b %H:%M}",
                "channel": i.channel,
                "audience": i.audience,
                "kind": i.kind,
                "intent": (i.brief or {}).get("intent", ""),
                "utm_source": (tags := tags_for(self.app.cfg, i, self.app.season.campaign)).source,
                "utm_content": tags.content,
            }
            for i in published
        ]
        context = {
            "period": {"start": start.isoformat(), "end": end.isoformat(), "days": days},
            "signals": signals,
            "results": measured.for_prompt(),
            "published": dict(by_channel),
            "published_items": published_list,
            "let_go": let_go,
            "open_problems": len(failed),
            "upcoming": len(upcoming),
            "campaign": self.app.season.campaign,
            "phase": (p.name if (p := self.app.season.phase_at(today)) else None),
        }
        system = render_prompt(
            "analyst",
            product=self.app.kb.facts.product.name,
            result=metric_name(self.app.cfg.signals.conversion_metric),
        )
        output = complete_json(
            self.app.llm.for_role("analyst"), system=system, user=context_block(context), schema=AnalystOutput
        )
        title = f"Marketing report {start:%d %b} to {end:%d %b %Y}"
        body = self._markdown(title, output, signals, measured, published_list, let_go, upcoming, len(failed))
        with self.app.db.session() as session:
            report = ReportRow(
                period_start=start,
                period_end=end,
                title=title,
                body_markdown=body,
                data={"context": context, "analysis": output.model_dump()},
            )
            session.add(report)
            session.flush()
            audit.record(session, "agent:analyst", "report.created", None, report_id=report.id)
            report_id = report.id
        out_dir = self.app.cfg.data_dir / "reports"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"report-{end.isoformat()}.md").write_text(body, encoding="utf-8")
        summary = output.summary
        if output.recommendations:
            summary += "\n\n" + "\n".join(f"• {r}" for r in output.recommendations[:3])
        self.app.notifications.message(
            "report", title, summary, url=f"{self.app.cfg.project.public_base_url}/reports/{report_id}"
        )
        return report

    def _markdown(
        self,
        title: str,
        output: AnalystOutput,
        signals: dict[str, dict[str, object]],
        measured: Results,
        published: list[dict[str, object]],
        let_go: Counter[str | None],
        upcoming: list[ItemRow],
        problems: int,
    ) -> str:
        lines = [f"# {title}", "", output.summary, ""]
        if output.highlights:
            lines += ["## Highlights", ""] + [f"- {h}" for h in output.highlights] + [""]
        if signals:
            lines += ["## Numbers", "", "| Metric | This period | Previous period |", "| --- | ---: | ---: |"]
            for metric, values in signals.items():
                lines.append(
                    f"| {metric_name(metric)} | {number(values['this_period'])} | "
                    f"{number(values['previous_period'])} |"
                )
            lines.append("")
            for metric, values in signals.items():
                if metric == measured.conversion_metric and measured.has_conversions:
                    continue  # broken down by channel and item below
                breakdown = values.get("by_dimension") or {}
                if isinstance(breakdown, dict) and len(breakdown) > 1:
                    lines += [f"**{metric_name(metric)} by dimension**", ""]
                    lines += [f"- {k}: {v}" for k, v in breakdown.items()]
                    lines.append("")
        lines += markdown(measured)
        lines += ["## Published", ""]
        lines += [f"- {p['when']} · {p['channel']} · {p['intent']}" for p in published] or [
            "- nothing published"
        ]
        if let_go:
            lines += ["", "Let go, because their day had passed:", ""]
            lines += [f"- {n}: {why}" for why, n in let_go.most_common()]
        lines.append("")
        if output.recommendations:
            lines += (
                ["## Recommendations", ""]
                + [f"{i}. {r}" for i, r in enumerate(output.recommendations, 1)]
                + [""]
            )
        lines += [f"Coming up in the next 7 days: {len(upcoming)} item(s). Open problems: {problems}.", ""]
        return "\n".join(lines)
