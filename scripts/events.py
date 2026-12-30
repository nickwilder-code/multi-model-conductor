"""Event deduplication and canonical digest primitives for Runtime V3.

All functions operate strictly within the caller's SQLite connection and
transaction: they never open a second connection, never commit, never roll
back, and never persist raw source, prompts, credentials, transcripts, or
evidence bodies.
"""

import hashlib
import json
import re
import sqlite3
from typing import Any

_ID_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
_MAX_CANONICAL_DEPTH = 256

_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS run_events (
  run TEXT NOT NULL,
  event_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  payload_digest TEXT NOT NULL,
  PRIMARY KEY(run, event_id),
  UNIQUE(run, seq)
)
"""


def _validate_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"Invalid {label}")
    return value


def _validate_seq(value: Any, label: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"Invalid {label}: expected positive int")
    return value


def _validate_payload(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Invalid payload: expected dict")
    return payload


def ensure_events(db: sqlite3.Connection) -> None:
    """Create the run_events table if missing, within the caller's transaction."""
    db.execute(_EVENTS_DDL)


def _check_depth(payload: Any, max_depth: int = _MAX_CANONICAL_DEPTH) -> None:
    """Iteratively reject excessively nested or cyclic containers."""
    stack = [(payload, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise ValueError("Payload nesting too deep")
        if isinstance(current, dict):
            for value in current.values():
                stack.append((value, depth + 1))
        elif isinstance(current, (list, tuple)):
            for item in current:
                stack.append((item, depth + 1))


def canonical_digest(payload: Any) -> str:
    """Return the SHA-256 hex digest of the canonical ASCII JSON encoding."""
    _check_depth(payload)
    try:
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
            ensure_ascii=True,
        ).encode("utf-8")
    except (TypeError, RecursionError) as exc:
        raise ValueError(f"Payload is not canonically JSON-serializable: {exc}") from exc
    return hashlib.sha256(encoded).hexdigest()


def check_event(
    db: sqlite3.Connection,
    run: str,
    event_id: str,
    payload: dict,
    expected_seq: int,
    current_seq: int,
) -> dict:
    """Check event deduplication first, then optimistic sequence match."""
    run = _validate_id(run, "run")
    event_id = _validate_id(event_id, "event_id")
    payload = _validate_payload(payload)
    expected_seq = _validate_seq(expected_seq, "expected_seq")
    current_seq = _validate_seq(current_seq, "current_seq")
    digest = canonical_digest(payload)

    row = db.execute(
        "SELECT seq, payload_digest FROM run_events WHERE run = ? AND event_id = ?",
        (run, event_id),
    ).fetchone()
    if row is not None:
        row_seq, row_digest = row
        if row_digest != digest:
            raise ValueError("Event ID reused with different payload")
        return {"duplicate": True, "seq": row_seq, "payload_digest": digest}

    if expected_seq != current_seq:
        raise ValueError(
            f"Stale sequence: expected {expected_seq}, current {current_seq}"
        )
    return {"duplicate": False, "seq": current_seq + 1, "payload_digest": digest}


def record_event(
    db: sqlite3.Connection,
    run: str,
    event_id: str,
    payload: dict,
    seq: int,
) -> str:
    """Insert an event digest row into the caller's active transaction."""
    run = _validate_id(run, "run")
    event_id = _validate_id(event_id, "event_id")
    payload = _validate_payload(payload)
    seq = _validate_seq(seq, "seq")
    digest = canonical_digest(payload)

    db.execute(
        "INSERT INTO run_events (run, event_id, seq, payload_digest) VALUES (?, ?, ?, ?)",
        (run, event_id, seq, digest),
    )
    return digest
