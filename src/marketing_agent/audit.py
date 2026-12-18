"""Hash-chained audit log.

Each event stores the SHA-256 of the previous event's hash plus its own canonical payload, so editing or
deleting a row in the middle of the log is detectable with :func:`verify_chain`.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from marketing_agent.db import AuditRow, utcnow

GENESIS = "0" * 64


def _digest(prev_hash: str, ts: datetime, actor: str, action: str, item_id: str | None, details: Any) -> str:
    payload = json.dumps(
        {
            "ts": ts.replace(microsecond=0).isoformat(),
            "actor": actor,
            "action": action,
            "item_id": item_id,
            "details": details,
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256((prev_hash + payload).encode("utf-8")).hexdigest()


def record(
    session: Session,
    actor: str,
    action: str,
    item_id: str | None = None,
    **details: Any,
) -> AuditRow:
    last = session.scalars(select(AuditRow).order_by(AuditRow.id.desc()).limit(1)).first()
    prev_hash = last.hash if last else GENESIS
    ts = utcnow().replace(microsecond=0)
    clean = json.loads(json.dumps(details, default=str))
    row = AuditRow(
        ts=ts,
        actor=actor,
        action=action,
        item_id=item_id,
        details=clean,
        prev_hash=prev_hash,
        hash=_digest(prev_hash, ts, actor, action, item_id, clean),
    )
    session.add(row)
    session.flush()
    return row


def verify_chain(session: Session) -> tuple[bool, int | None]:
    """Return ``(True, None)`` if the chain is intact, else ``(False, id_of_first_bad_row)``."""
    prev = GENESIS
    for row in session.scalars(select(AuditRow).order_by(AuditRow.id)):
        expected = _digest(prev, row.ts, row.actor, row.action, row.item_id, row.details)
        if row.prev_hash != prev or row.hash != expected:
            return False, row.id
        prev = row.hash
    return True, None
