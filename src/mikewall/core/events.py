"""Append-only event log: the ticket lifecycle's evidence chain.

Every lifecycle fact — ticket created, checklist frozen, status
changed, verdict recorded, budget tripped, appeal filed — is
appended as an immutable event. Events are hash-chained (each
event's hash covers the previous event's hash), so rewriting an
event in place or dropping one from the middle breaks the chain
and is detectable on replay. Two attacks a bare hash chain cannot
detect, stated plainly: truncating the *tail* of the log, and
rewriting the whole chain with recomputed hashes. Both are only
caught against an external anchor — record :attr:`EventLog.head_hash`
somewhere the log writer cannot rewrite (an experiment manifest,
a commit, a message to the operator) and compare on replay.

The log is the audit trail and the experiment data source: a
ticket's state can be reconstructed by replaying its events.

Sealing rule: while a ticket is in flight, events never carry
hidden-criteria content. The freeze event records only the
salted checklist hash (which covers hidden items without
revealing them, and cannot be dictionary-attacked without the
per-ticket salt) and the public count; verdict events record
per-item status and evidence hashes for public checks only, the
*count* of hidden checks not passed, and the count of quarantined
hidden checks — never a list whose length would reveal how many
hidden criteria exist. Appeal events reference a hidden
criterion by id only, with the filer's evidence redacted, and
appeal-resolution events carry no per-item rerun statuses for
hidden criteria. Unsealing the full record after the ticket
reaches a terminal state is the audit report's job
(:func:`mikewall.core.appeal.unseal_audit`); the log records
that an unsealing happened, never the unsealed content.

Storage: in-memory by default; pass a path for SQLite persistence
(standard library only). The SQLite table is append-only in fact,
not just by convention — UPDATE and DELETE triggers abort.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from mikewall.core.ticket import MIN_CHECKLIST_SALT_LENGTH, Ticket, TicketStatus
from mikewall.errors import MikewallError

GENESIS_HASH = "0" * 64


class EventType(StrEnum):
    """Lifecycle event kinds. Approval kinds are reserved now so
    the log format does not change when that channel lands."""

    TICKET_CREATED = "ticket_created"
    CHECKLIST_FROZEN = "checklist_frozen"
    STATUS_CHANGED = "status_changed"
    WORKER_SUBMITTED = "worker_submitted"
    VERDICT_RECORDED = "verdict_recorded"
    BUDGET_EXCEEDED = "budget_exceeded"
    RUN_FAILED = "run_failed"  # worker/verifier/adjudicator crashed; state recovered
    APPEAL_FILED = "appeal_filed"
    APPEAL_RESOLVED = "appeal_resolved"
    CRITERION_QUARANTINED = "criterion_quarantined"
    AUDIT_UNSEALED = "audit_unsealed"
    APPROVAL_REQUESTED = "approval_requested"  # reserved: approval gate
    APPROVAL_DECIDED = "approval_decided"  # reserved: approval gate


class EventLogError(MikewallError, RuntimeError):
    """Raised when the log's hash chain or sequence is broken."""


def _canonical(payload: Any) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _event_hash(prev_hash: str, ticket_id: str, type_: str, at: str, payload: dict) -> str:
    body = _canonical(
        {"ticket_id": ticket_id, "type": type_, "at": at, "payload": payload}
    )
    return hashlib.sha256(f"{prev_hash}|{body}".encode()).hexdigest()


@dataclass(frozen=True)
class TicketEvent:
    """One immutable lifecycle fact."""

    seq: int
    ticket_id: str
    type: EventType
    at: datetime
    payload: dict[str, Any]
    prev_hash: str
    hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ticket_id": self.ticket_id,
            "type": self.type.value,
            "at": self.at.isoformat(),
            "payload": self.payload,
            "prev_hash": self.prev_hash,
            "hash": self.hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TicketEvent:
        return cls(
            seq=int(data["seq"]),
            ticket_id=str(data["ticket_id"]),
            type=EventType(data["type"]),
            at=datetime.fromisoformat(data["at"]),
            payload=dict(data["payload"]),
            prev_hash=str(data["prev_hash"]),
            hash=str(data["hash"]),
        )

    def recompute_hash(self) -> str:
        return _event_hash(
            self.prev_hash, self.ticket_id, self.type.value, self.at.isoformat(), self.payload
        )


def checklist_hash(ticket: Ticket) -> str:
    """Fingerprint the full checklist, hidden items included.

    The hash proves *which* checklist judged the ticket without
    revealing hidden expectations. It is salted with the ticket's
    per-ticket ``checklist_salt``, which is never written to the
    event log or the worker-facing view while the ticket is in
    flight: an unsalted hash of a low-entropy hidden expectation
    (a short substring, a small number) could be dictionary-
    attacked offline from the log alone. The salt is revealed in
    the post-terminal audit report, after which anyone holding
    the checklist can recompute the hash and match the freeze
    event recorded before work started.

    Compatibility: a ``frozen_checklist_hash`` computed before
    salting (or under a different salt) will not match and the
    freeze check fails closed; such tickets must be re-planned
    rather than silently accepted under the old unsalted scheme.
    """
    items = [
        {
            "id": criterion.id,
            "description": criterion.description,
            "contains": criterion.contains,
            "check_type": criterion.check_type,
            "params": dict(criterion.params) if criterion.params is not None else None,
            "visibility": criterion.visibility.value,
        }
        for criterion in ticket.acceptance_criteria
    ]
    salt = getattr(ticket, "checklist_salt", "")
    if not isinstance(salt, str) or len(salt) < MIN_CHECKLIST_SALT_LENGTH:
        # Construction enforces this; a salt shortened afterwards
        # (attribute mutation) must fail closed here too, never
        # fall back to an unsalted/weakly salted hash.
        raise ValueError(
            "ticket checklist_salt is missing or too short; refusing "
            "to compute a weakly salted checklist hash"
        )
    return hashlib.sha256(f"{salt}|{_canonical(items)}".encode()).hexdigest()


class EventLog:
    """Append-only, hash-chained log of ticket lifecycle events.

    One instance is safe to share across threads: appends (and
    reads of the chain) are serialized by a lock, so concurrent
    writers cannot fork the hash chain or duplicate a sequence
    number. Separate instances/processes on one SQLite file keep
    the single-writer guard in :meth:`append` — the loser is
    refused and must reopen, never silently forked.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self._events: list[TicketEvent] = []
        self._closed = False
        # Serializes every access to _events / _connection. The
        # SQLite connection is only ever touched under this lock,
        # which is what makes check_same_thread=False safe here.
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None
        if path is not None:
            self._connection = sqlite3.connect(str(path), check_same_thread=False)
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ticket_id TEXT NOT NULL, type TEXT NOT NULL, at TEXT NOT NULL, "
                "payload TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL)"
            )
            # Append-only in fact: rewriting history aborts.
            self._connection.execute(
                "CREATE TRIGGER IF NOT EXISTS events_no_update "
                "BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END"
            )
            self._connection.execute(
                "CREATE TRIGGER IF NOT EXISTS events_no_delete "
                "BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END"
            )
            self._connection.commit()
            rows = self._connection.execute(
                "SELECT seq, ticket_id, type, at, payload, prev_hash, hash "
                "FROM events ORDER BY seq"
            ).fetchall()
            self._events = [
                TicketEvent(
                    seq=row[0],
                    ticket_id=row[1],
                    type=EventType(row[2]),
                    at=datetime.fromisoformat(row[3]),
                    payload=json.loads(row[4]),
                    prev_hash=row[5],
                    hash=row[6],
                )
                for row in rows
            ]
            self.verify_chain()

    def append(
        self,
        ticket_id: str,
        type_: EventType,
        payload: dict[str, Any] | None = None,
        *,
        at: datetime | None = None,
    ) -> TicketEvent:
        """Append one event and return it. Payload must be JSON data.

        Thread-safe: reading the previous hash, assigning the
        sequence number, and recording the event happen in one
        critical section, so concurrent appends on one instance
        extend a single chain instead of forking it.
        """
        with self._lock:
            return self._append_locked(ticket_id, type_, payload, at=at)

    def _append_locked(
        self,
        ticket_id: str,
        type_: EventType,
        payload: dict[str, Any] | None = None,
        *,
        at: datetime | None = None,
    ) -> TicketEvent:
        if self._closed:
            raise EventLogError("event log is closed; refusing to append to memory only")
        # Deep-copy: later mutation of the caller's dict must not
        # rewrite recorded history.
        payload = copy.deepcopy(dict(payload or {}))
        try:
            _canonical(payload)
        except (TypeError, ValueError) as exc:
            raise TypeError(f"event payload must be JSON-serializable: {exc}") from exc
        moment = at or datetime.now(UTC)
        prev_hash = self._events[-1].hash if self._events else GENESIS_HASH
        digest = _event_hash(prev_hash, ticket_id, type_.value, moment.isoformat(), payload)
        if self._connection is not None:
            # Single-writer guard: if another EventLog instance (or
            # process) appended since we loaded, our prev_hash is
            # stale and appending would fork the chain. Detect and
            # refuse instead of forking silently.
            self._connection.execute("BEGIN IMMEDIATE")
            row = self._connection.execute(
                "SELECT hash FROM events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            stored_head = row[0] if row else GENESIS_HASH
            if stored_head != prev_hash:
                self._connection.execute("ROLLBACK")
                raise EventLogError(
                    "event log was appended by another writer; reopen before appending"
                )
            cursor = self._connection.execute(
                "INSERT INTO events (ticket_id, type, at, payload, prev_hash, hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    ticket_id,
                    type_.value,
                    moment.isoformat(),
                    _canonical(payload),
                    prev_hash,
                    digest,
                ),
            )
            self._connection.commit()
            seq = int(cursor.lastrowid or 0)
        else:
            seq = len(self._events) + 1
        event = TicketEvent(
            seq=seq,
            ticket_id=ticket_id,
            type=type_,
            at=moment,
            payload=payload,
            prev_hash=prev_hash,
            hash=digest,
        )
        self._events.append(event)
        return event

    @property
    def head_hash(self) -> str:
        """Hash of the latest event (genesis hash when empty).

        Anchor this outside the log to make tail truncation and
        whole-chain rewrites detectable.
        """
        with self._lock:
            return self._events[-1].hash if self._events else GENESIS_HASH

    def events(self, ticket_id: str | None = None) -> list[TicketEvent]:
        """All events in order, optionally filtered to one ticket."""
        with self._lock:
            if ticket_id is None:
                return list(self._events)
            return [event for event in self._events if event.ticket_id == ticket_id]

    def verify_chain(self) -> None:
        """Raise :class:`EventLogError` if history was rewritten.

        Checks sequence continuity, prev-hash linkage, and that
        every stored hash recomputes from its contents.
        """
        with self._lock:
            events = list(self._events)
        prev_hash = GENESIS_HASH
        for expected_seq, event in enumerate(events, start=1):
            if event.seq != expected_seq:
                raise EventLogError(f"event sequence gap: expected {expected_seq}, got {event.seq}")
            if event.prev_hash != prev_hash:
                raise EventLogError(f"event {event.seq}: prev_hash does not link to previous event")
            if event.recompute_hash() != event.hash:
                raise EventLogError(f"event {event.seq}: hash does not match contents (tampered?)")
            prev_hash = event.hash

    def dump_jsonl(self, path: str | Path) -> None:
        """Write the log as JSON lines (one event per line)."""
        with self._lock:
            lines = [_canonical(event.to_dict()) for event in self._events]
        Path(path).write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    @classmethod
    def load_jsonl(cls, path: str | Path) -> EventLog:
        """Load a JSON-lines log, verifying the chain before trusting it."""
        log = cls()
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.strip():
                log._events.append(TicketEvent.from_dict(json.loads(line)))
        log.verify_chain()
        return log

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._connection is not None:
                self._connection.close()
                self._connection = None


@dataclass
class ReplayState:
    """Ticket state reconstructed from its events alone."""

    ticket_id: str
    status: TicketStatus | None = None
    version: int | None = None
    checklist_hash: str | None = None
    verdict_passed: bool | None = None
    hidden_not_passed: int | None = None
    budget_exceeded_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    # Appeal channel: how many disputes were filed (refused
    # duplicates counted separately), their outcomes in order,
    # criteria quarantined out of verdicts, and whether the
    # sealed hidden record has been unsealed for audit.
    appeal_count: int = 0
    appeal_refused_count: int = 0
    appeal_outcomes: list[str] = field(default_factory=list)
    quarantined_criterion_ids: list[str] = field(default_factory=list)
    audit_unsealed: bool = False
    event_count: int = 0
    last_seq: int = 0


def replay(events: list[TicketEvent], ticket_id: str) -> ReplayState:
    """Reconstruct one ticket's state by replaying its events.

    ``events`` is the full log in sequence order (the chain is
    verified over all of it, so a tampered log fails replay even
    if the tampering touched another ticket).
    """
    probe = EventLog()
    probe._events = list(events)
    probe.verify_chain()
    state = ReplayState(ticket_id=ticket_id)
    for event in events:
        if event.ticket_id != ticket_id:
            continue
        state.event_count += 1
        state.last_seq = event.seq
        payload = event.payload
        if event.type is EventType.CHECKLIST_FROZEN:
            state.version = payload.get("version")
            state.checklist_hash = payload.get("checklist_hash")
        elif event.type is EventType.STATUS_CHANGED:
            state.status = TicketStatus(payload["to"])
        elif event.type is EventType.VERDICT_RECORDED:
            state.verdict_passed = payload.get("passed")
            state.hidden_not_passed = payload.get("hidden_not_passed")
        elif event.type is EventType.BUDGET_EXCEEDED:
            state.budget_exceeded_reason = payload.get("reason")
            state.usage = dict(payload.get("usage") or {})
        elif event.type is EventType.WORKER_SUBMITTED or event.type is EventType.RUN_FAILED:
            state.usage = dict(payload.get("usage") or state.usage)
        elif event.type is EventType.APPEAL_FILED:
            if payload.get("refused"):
                state.appeal_refused_count += 1
            else:
                state.appeal_count += 1
        elif event.type is EventType.APPEAL_RESOLVED:
            if payload.get("outcome"):
                state.appeal_outcomes.append(str(payload["outcome"]))
            if payload.get("version") is not None:
                state.version = payload["version"]
        elif event.type is EventType.CRITERION_QUARANTINED:
            criterion_id = payload.get("criterion_id")
            if payload.get("lifted"):
                # Standing quarantine re-proved on a rework round
                # and lifted: the criterion is judged normally
                # again, so it leaves the quarantined set.
                if criterion_id in state.quarantined_criterion_ids:
                    state.quarantined_criterion_ids.remove(str(criterion_id))
            elif criterion_id and criterion_id not in state.quarantined_criterion_ids:
                state.quarantined_criterion_ids.append(str(criterion_id))
        elif event.type is EventType.AUDIT_UNSEALED:
            state.audit_unsealed = True
    return state
