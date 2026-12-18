"""Hash-chained audit log.

Each event stores the SHA-256 of the previous event's hash plus its own canonical payload, so editing or
deleting a row in the middle of the log is detectable with :func:`verify_chain`.

Appends are serialized: :func:`record` locks the chain until its transaction ends, so two writers (the
scheduler's jobs, web requests, a cron-run CLI) never both extend the same event, which would look like
tampering.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from marketing_agent.db import AuditRow, utcnow
from marketing_agent.errors import ConfigError

GENESIS = "0" * 64
# Key for PostgreSQL's transaction-scoped advisory lock on the chain (any fixed 64-bit number works).
CHAIN_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"marketing-agent/audit-chain").digest()[:8], "big", signed=True
)


def _lock_chain(session: Session) -> None:
    """Hold the chain until this transaction commits or rolls back, before its last event is read."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CHAIN_LOCK_KEY})
    elif dialect == "sqlite":
        # SQLite allows one writer at a time, and any write statement takes that lock for the rest of the
        # transaction, even one that changes no rows.
        session.execute(text("UPDATE audit_events SET id = id WHERE 1 = 0"))
    else:
        raise ConfigError(f"the audit log supports SQLite and PostgreSQL databases, not {dialect}")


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
    _lock_chain(session)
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
