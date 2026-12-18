"""Data-access helpers. State changes go through :func:`transition`, a compare-and-set update, so two workers
can never move the same item at once (for example, publish it twice)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from fnmatch import fnmatch
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from marketing_agent.db import ItemRow, SettingRow, utcnow
from marketing_agent.errors import NotFoundError
from marketing_agent.models import CheckReport, Content, ItemStatus

PAUSE_KEY = "paused"


def get_item(session: Session, item_id: str) -> ItemRow:
    row = session.get(ItemRow, item_id)
    if row is None:
        raise NotFoundError(f"item {item_id} not found")
    return row


def find_item(session: Session, prefix: str) -> ItemRow:
    """Look up by full id or a unique prefix (convenient on the command line)."""
    row = session.get(ItemRow, prefix)
    if row is not None:
        return row
    matches = list(session.scalars(select(ItemRow).where(ItemRow.id.like(f"{prefix}%")).limit(2)))
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise NotFoundError(f"no item matches {prefix!r}")
    raise NotFoundError(f"{prefix!r} is ambiguous, use more characters")


def content_of(row: ItemRow) -> Content | None:
    return Content.model_validate(row.content) if row.content else None


def report_of(row: ItemRow) -> CheckReport | None:
    return CheckReport.model_validate(row.check_report) if row.check_report else None


def content_values(content: Content) -> dict[str, Any]:
    """The columns that store ``content``, including the hash that approvals are bound to."""
    return {"content": content.model_dump(mode="json"), "content_hash": content.canonical_hash()}


def set_content(row: ItemRow, content: Content) -> None:
    """Fill in a new item's content. To change an existing item's content, pass :func:`content_values` to
    :func:`transition`, so the change only lands if nobody moved the item meanwhile."""
    for column, value in content_values(content).items():
        setattr(row, column, value)


def transition(
    session: Session,
    item_id: str,
    from_statuses: Iterable[ItemStatus],
    to_status: ItemStatus,
    **values: Any,
) -> bool:
    """Atomically move an item from one of ``from_statuses`` to ``to_status``. Returns False if it was not in
    an allowed state (someone else got there first)."""
    allowed = [s.value for s in from_statuses]
    result = session.execute(
        update(ItemRow)
        .where(ItemRow.id == item_id, ItemRow.status.in_(allowed))
        .values(status=to_status.value, updated_at=utcnow(), **values)
        .execution_options(synchronize_session="fetch")
    )
    session.flush()
    changed = bool(getattr(result, "rowcount", 0) == 1)
    if changed:
        row = session.get(ItemRow, item_id)
        if row is not None:
            session.refresh(row)
    return changed


def list_items(
    session: Session,
    *,
    statuses: Sequence[ItemStatus] | None = None,
    channel: str | None = None,
    limit: int = 200,
    newest_first: bool = False,
) -> list[ItemRow]:
    stmt = select(ItemRow)
    if statuses:
        stmt = stmt.where(ItemRow.status.in_([s.value for s in statuses]))
    if channel:
        stmt = stmt.where(ItemRow.channel == channel)
    order = ItemRow.updated_at.desc() if newest_first else ItemRow.scheduled_for.asc()
    return list(session.scalars(stmt.order_by(order).limit(limit)))


def count_items(
    session: Session,
    *,
    channel_pattern: str = "*",
    kind: str | None = None,
    audience: str | None = None,
    channel: str | None = None,
    start: datetime,
    end: datetime,
    statuses: Iterable[ItemStatus],
    exclude_id: str | None = None,
) -> int:
    stmt = select(ItemRow.channel).where(
        ItemRow.status.in_([s.value for s in statuses]),
        ItemRow.scheduled_for >= start,
        ItemRow.scheduled_for < end,
    )
    if kind:
        stmt = stmt.where(ItemRow.kind == kind)
    if channel:
        stmt = stmt.where(ItemRow.channel == channel)
    if audience:
        stmt = stmt.where(ItemRow.audience == audience)
    if exclude_id:
        stmt = stmt.where(ItemRow.id != exclude_id)
    channels = session.scalars(stmt).all()
    return sum(1 for ch in channels if fnmatch(ch, channel_pattern))


def due_items(session: Session, now: datetime, *, limit: int = 50) -> list[ItemRow]:
    stmt = (
        select(ItemRow)
        .where(
            ItemRow.status == ItemStatus.SCHEDULED.value,
            ItemRow.scheduled_for <= now,
            or_(ItemRow.veto_deadline.is_(None), ItemRow.veto_deadline <= now),
            or_(ItemRow.next_attempt_at.is_(None), ItemRow.next_attempt_at <= now),
        )
        .order_by(ItemRow.scheduled_for)
        .limit(limit)
    )
    return list(session.scalars(stmt))


def status_counts(session: Session) -> dict[str, int]:
    rows = session.execute(select(ItemRow.status, func.count()).group_by(ItemRow.status)).all()
    return {status: int(count) for status, count in rows}


def get_setting(session: Session, key: str, default: Any = None) -> Any:
    row = session.get(SettingRow, key)
    return row.value.get("value", default) if row else default


def set_setting(session: Session, key: str, value: Any, *, actor: str) -> None:
    row = session.get(SettingRow, key)
    if row is None:
        session.add(SettingRow(key=key, value={"value": value}, updated_by=actor))
    else:
        row.value = {"value": value}
        row.updated_by = actor
    session.flush()


def is_paused(session: Session, config_paused: bool) -> bool:
    return bool(config_paused or get_setting(session, PAUSE_KEY, False))
