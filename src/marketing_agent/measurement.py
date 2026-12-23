"""Measurement: what came of what was published.

Two kinds of numbers meet here:

* **Email statistics** per sent campaign (sent, delivered, opens, clicks, unsubscribes, bounces, complaints).
  The publisher imports them from the provider as signals of source ``email_stats``: lifetime totals of the
  campaign, stored on the day it was sent and refreshed for ``signals.stats_days`` days.
* **Conversions by UTM tag**: what counts as a result for this product (sign-ups, orders, bookings), named by
  ``signals.conversion_metric``. The product exports it through a signal source with the dimensions
  ``utm_source``, ``utm_medium``, ``utm_campaign`` and ``utm_content`` (docs/measurement.md).

Conversions are matched to published items through the UTM tags the writer put on the items' links
(:func:`marketing_agent.utm.item_tags`). Nothing is guessed: a conversion without tags, or with tags that no
published item carries, is counted as such.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from marketing_agent.clock import local_to_utc, to_local
from marketing_agent.config import AppConfig
from marketing_agent.db import ItemRow, SignalRow
from marketing_agent.models import SENT_STATUSES, ActionKind, EmailStats, SignalPoint
from marketing_agent.utm import UTMTags, item_tags, slug

STATS_SOURCE = "email_stats"
ATTRIBUTION_DAYS = 60
_DIM_NAMES = {
    "source": ("utm_source", "source", "referral_source"),
    "campaign": ("utm_campaign", "campaign"),
    "content": ("utm_content", "content"),
}


def metric_name(metric: str) -> str:
    """What people call a counted number: ``new_customers`` reads "new customers"."""
    name = " ".join(metric.replace("_", " ").split())
    return "sign-ups" if name.replace(" ", "") == "signups" else name


def tags_for(cfg: AppConfig, item: ItemRow, fallback_campaign: str) -> UTMTags:
    return item_tags(
        cfg,
        kind=item.kind,
        channel=item.channel,
        campaign=item.campaign or fallback_campaign,
        item_id=item.id,
        ref=(item.brief or {}).get("ref"),
    )


def email_points(
    cfg: AppConfig, tz: ZoneInfo, item: ItemRow, stats: EmailStats, fallback_campaign: str
) -> list[SignalPoint]:
    """The signals for one campaign's totals: one point per reported number, on the local day it was sent."""
    sent_at = item.published_at or item.scheduled_for
    tags = tags_for(cfg, item, fallback_campaign)
    dims = {"item": item.id, "channel": item.channel, "campaign": tags.campaign, "utm_content": tags.content}
    if item.audience:
        dims["audience"] = item.audience
    day = to_local(sent_at, tz).date()
    return [SignalPoint(metric, day, value, dict(dims)) for metric, value in stats.metrics().items()]


def _dim(dims: dict[str, Any], key: str) -> str:
    for name in _DIM_NAMES[key]:
        value = dims.get(name)
        if value not in (None, ""):
            return str(value)
    return ""


def _rate(part: int | None, whole: int | None) -> float | None:
    if part is None or not whole:
        return None
    return round(100 * part / whole, 1)


@dataclass
class LinkResult:
    """Conversions through the links of one set of published items that share their tags."""

    source: str
    campaign: str
    content: str
    items: list[str]
    titles: list[str]
    conversions: float = 0.0


@dataclass
class EmailResult:
    item_id: str
    when: str
    channel: str
    audience: str
    title: str
    stats: dict[str, int]
    open_rate: float | None
    click_rate: float | None
    conversions: float


@dataclass
class Results:
    conversion_metric: str
    total: float = 0.0
    previous_total: float = 0.0
    by_channel: dict[str, float] = field(default_factory=dict)
    links: list[LinkResult] = field(default_factory=list)
    untagged: float = 0.0
    unmatched: float = 0.0
    emails: list[EmailResult] = field(default_factory=list)
    has_conversions: bool = False

    def for_prompt(self) -> dict[str, Any]:
        return {
            "conversion_metric": self.conversion_metric,
            "conversions_this_period": self.total,
            "conversions_previous_period": self.previous_total,
            "conversions_by_channel": self.by_channel,
            "conversions_by_item": [
                {"channel": link.source, "items": link.titles, "conversions": link.conversions}
                for link in self.links
                if link.conversions
            ],
            "conversions_without_tags": self.untagged,
            "conversions_with_tags_of_no_single_item": self.unmatched,
            "email_campaigns": [
                {
                    "sent": e.when,
                    "channel": e.channel,
                    "audience": e.audience,
                    "title": e.title,
                    **e.stats,
                    "open_rate_percent": e.open_rate,
                    "click_rate_percent": e.click_rate,
                    "conversions": e.conversions,
                }
                for e in self.emails
            ],
        }


def results(
    session: Session, cfg: AppConfig, tz: ZoneInfo, campaign: str, *, start: date, end: date
) -> Results:
    """Conversions in ``start..end`` (local days) by channel and by item, and the emails sent then."""
    metric = cfg.signals.conversion_metric
    out = Results(conversion_metric=metric)
    end_utc = local_to_utc(datetime.combine(end + timedelta(days=1), datetime.min.time()), tz)
    start_utc = local_to_utc(datetime.combine(start, datetime.min.time()), tz)
    items = list(
        session.scalars(
            select(ItemRow)
            .where(
                ItemRow.status.in_([s.value for s in SENT_STATUSES]),
                # Retention templates go to people who joined already; they are measured in the product.
                ItemRow.kind != ActionKind.RETENTION_MESSAGE.value,
                ItemRow.published_at >= start_utc - timedelta(days=ATTRIBUTION_DAYS),
                ItemRow.published_at < end_utc,
            )
            .order_by(ItemRow.published_at, ItemRow.id)
        )
    )
    links: dict[tuple[str, str, str], LinkResult] = {}
    item_link: dict[str, LinkResult] = {}
    for item in items:
        tags = tags_for(cfg, item, campaign)
        key = (tags.source, tags.campaign, tags.content)
        link = links.get(key)
        if link is None:
            link = links[key] = LinkResult(tags.source, tags.campaign, tags.content, [], [])
        link.items.append(item.id)
        title = (item.brief or {}).get("intent") or item.id[:8]
        if title not in link.titles:
            link.titles.append(title)
        item_link[item.id] = link

    previous_start = start - timedelta(days=(end - start).days + 1)
    rows = session.scalars(
        select(SignalRow).where(
            SignalRow.metric == metric, SignalRow.day >= previous_start, SignalRow.day <= end
        )
    )
    by_channel: dict[str, float] = defaultdict(float)
    for row in rows:
        if row.day < start:
            out.previous_total += row.value
            continue
        out.has_conversions = True
        out.total += row.value
        source = _dim(row.dims, "source")
        if not source:
            out.untagged += row.value
            continue
        by_channel[source] += row.value
        content = _dim(row.dims, "content")
        if not content:  # the product records the source only: counted for the channel, not for an item
            continue
        row_campaign = _dim(row.dims, "campaign")
        matches = [
            link
            for (link_source, link_campaign, link_content), link in links.items()
            if link_source == source
            and link_content == slug(content, 40)
            and (not row_campaign or slug(row_campaign) == link_campaign)
        ]
        if len(matches) == 1:
            matches[0].conversions += row.value
        else:  # no published item has these tags, or more than one does: not guessed
            out.unmatched += row.value
    out.by_channel = dict(sorted(by_channel.items(), key=lambda kv: (-kv[1], kv[0])))
    out.links = sorted(links.values(), key=lambda link: (-link.conversions, link.source, link.content))

    stats: dict[str, dict[str, int]] = defaultdict(dict)
    stat_rows = session.scalars(
        select(SignalRow).where(
            SignalRow.source == STATS_SOURCE, SignalRow.day >= start, SignalRow.day <= end
        )
    )
    for row in stat_rows:
        item_id = str(row.dims.get("item", ""))
        stats[item_id][row.metric.removeprefix("email_")] = int(row.value)
    for item in items:
        sent_at = item.published_at
        if item.kind != ActionKind.EMAIL_CAMPAIGN.value or sent_at is None or sent_at < start_utc:
            continue
        numbers = stats.get(item.id, {})
        base = numbers.get("delivered") or numbers.get("sent")
        out.emails.append(
            EmailResult(
                item_id=item.id,
                when=f"{to_local(sent_at, tz):%a %d %b %H:%M}",
                channel=item.channel,
                audience=item.audience or "",
                title=(item.content or {}).get("subject") or (item.brief or {}).get("intent", ""),
                stats=numbers,
                open_rate=_rate(numbers.get("opens"), base),
                click_rate=_rate(numbers.get("clicks"), base),
                conversions=item_link[item.id].conversions,
            )
        )
    return out


def markdown(data: Results) -> list[str]:
    """The report's measurement sections, built from the numbers alone."""
    lines: list[str] = []
    name = metric_name(data.conversion_metric)
    title = name[:1].upper() + name[1:]
    if data.has_conversions or data.previous_total:
        lines += [f"## {title} by channel", ""]
        if data.by_channel:
            lines += [f"| Source | {title} |", "| --- | ---: |"]
            lines += [f"| {_cell(source)} | {_n(value)} |" for source, value in data.by_channel.items()]
        if data.untagged:
            lines += ["", f"Without a source tag: {_n(data.untagged)}."]
        lines.append("")
        attributed = [link for link in data.links if link.conversions]
        if attributed:
            lines += [f"## {title} by post or email", ""]
            lines += [f"| Channel | What | {title} |", "| --- | --- | ---: |"]
            for link in attributed:
                lines.append(
                    f"| {_cell(link.source)} | {_cell('; '.join(link.titles))} | {_n(link.conversions)} |"
                )
            lines.append("")
        if data.unmatched:
            lines += [
                "Tagged with an item that is not among ours or not unique (an older campaign, or tags set "
                f"by hand): {_n(data.unmatched)}.",
                "",
            ]
    if data.emails:
        header = "| When | Channel | Subject | Sent | Delivered | Opened | Clicked | Unsubscribed | Bounced |"
        lines += ["## Email campaigns", "", f"{header} {title} |"]
        lines.append("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for e in data.emails:
            s = e.stats
            where = _cell(e.channel + (f" / {e.audience}" if e.audience else ""))
            lines.append(
                f"| {e.when} | {where} | {_cell(e.title)} | {_n(s.get('sent'))} | {_n(s.get('delivered'))} | "
                f"{_with_rate(s.get('opens'), e.open_rate)} | {_with_rate(s.get('clicks'), e.click_rate)} | "
                f"{_n(s.get('unsubscribes'))} | {_n(s.get('bounces'))} | {_n(e.conversions)} |"
            )
        lines += [
            "",
            "Rates are of delivered messages, or of sent ones where the provider does not report deliveries. "
            f"Opens are a rough number: many mail apps load images on their own. Clicks and {name} are more "
            "reliable. An empty cell means the provider did not report it.",
            "",
        ]
    return lines


def _cell(text: str) -> str:
    """Text for a Markdown table cell: a pipe or a line break would end the cell."""
    return " ".join(text.split()).replace("|", "\\|")


def number(value: object) -> str:
    """A count for a report: 57, not 57.0; one decimal for fractions; empty for None."""
    if value is None:
        return ""
    if not isinstance(value, (int, float)):
        return str(value)
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}"


_n = number


def _with_rate(value: int | None, rate: float | None) -> str:
    if value is None:
        return ""
    return f"{value} ({rate}%)" if rate is not None else str(value)
