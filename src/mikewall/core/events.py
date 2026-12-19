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
hidden criteria exist, and never a total execution count from
which that number could be derived by arithmetic (only public
execution counts are recorded). A quarantined hidden criterion
is recorded by salted id hash only, never by id, so quarantine
events cannot enumerate the sealed checklist either. Appeal
events reference a hidden criterion by id only, with the filer's
evidence redacted, and appeal-resolution events carry no
per-item rerun statuses for hidden criteria. Unsealing the full
record after the ticket reaches a terminal state is the audit
report's job (:func:`mikewall.core.appeal.unseal_audit`); the
log records that an unsealing happened, never the unsealed
content. One residual, stated plainly: cumulative budget-usage
snapshots in the log are exact (cross-restart budget restore
depends on it), so a reader who already knows the worker and
public-check step counts could bound hidden executions from
snapshot differences. The log is an operator-side audit record;
it must not be handed to the worker while a ticket is in flight.

Storage: in-memory by default; pass a path for SQLite persistence
(standard library only). The SQLite table is append-only in fact,
not just by convention — UPDATE and DELETE triggers abort. The
database runs in WAL mode with ``synchronous=NORMAL``: appends
stay durable across process crashes, but an OS crash may lose
the last transaction(s) — the hash chain makes any such loss
detectable against an external head-hash anchor, never silent.
"""

from __future__ import annotations

import bisect
import contextlib
import copy
import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from mikewall.core.ticket import MIN_CHECKLIST_SALT_LENGTH, Ticket, TicketStatus
from mikewall.errors import MikewallError

GENESIS_HASH = "0" * 64

#: Upper bound on one event's canonical JSON payload. Lifecycle
#: payloads are small records; an unbounded payload lets a single
#: append bloat the log (and every replay) without limit.
MAX_PAYLOAD_CHARS = 1_000_000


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
            # Deep copy: the returned dict must not alias the
            # recorded payload, or mutating it rewrites history.
            "payload": copy.deepcopy(self.payload),
            "prev_hash": self.prev_hash,
            "hash": self.hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TicketEvent:
        """Rebuild an event from :meth:`to_dict` output.

        Malformed input raises :class:`EventLogError`, never a
        bare ``KeyError``/``TypeError``/``ValueError``: a corrupt
        or hand-edited log file is a log-integrity failure.
        """
        if not isinstance(data, dict):
            raise EventLogError(f"event record must be an object, got {type(data).__name__}")
        try:
            seq = data["seq"]
            ticket_id = data["ticket_id"]
            type_ = EventType(data["type"])
            at = datetime.fromisoformat(data["at"])
            payload = data["payload"]
            prev_hash = data["prev_hash"]
            digest = data["hash"]
        except KeyError as exc:
            raise EventLogError(f"event record is missing field {exc}") from exc
        except (ValueError, TypeError) as exc:
            raise EventLogError(f"malformed event record: {exc}") from exc
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            raise EventLogError(f"event seq must be a positive int, got {seq!r}")
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            raise EventLogError("event ticket_id must be a non-empty string")
        if not isinstance(payload, dict):
            raise EventLogError("event payload must be an object")
        if not isinstance(prev_hash, str) or not isinstance(digest, str):
            raise EventLogError("event hashes must be strings")
        return cls(
            seq=seq,
            ticket_id=ticket_id,
            type=type_,
            at=at,
            payload=copy.deepcopy(payload),
            prev_hash=prev_hash,
            hash=digest,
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
            # Criticality is part of the frozen contract: flipping
            # it after freeze would change what a quarantine means.
            # (Hashes computed before this field existed will not
            # match and fail closed; re-plan such tickets.)
            "critical": bool(getattr(criterion, "critical", True)),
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
    the single-writer guard in :meth:`append` — an instance whose
    view is stale is refused, never silently forked; call
    :meth:`refresh` to adopt events other writers appended and
    then append again (the coordinator does this on restore).

    Events handed out (:meth:`append`'s return, :meth:`events`)
    are deep copies: mutating a returned payload cannot rewrite
    recorded history or break the chain.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self._events: list[TicketEvent] = []
        # Per-ticket index into _events so events(ticket_id) and
        # incremental restore do not scan the whole log.
        self._by_ticket: dict[str, list[TicketEvent]] = {}
        self._closed = False
        # Serializes every access to _events / _connection. The
        # SQLite connection is only ever touched under this lock,
        # which is what makes check_same_thread=False safe here.
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None
        if path is not None:
            try:
                self._connection = sqlite3.connect(str(path), check_same_thread=False)
                # WAL + NORMAL: appends no longer pay a full fsync
                # each; see the module docstring for the stated
                # durability trade-off.
                self._connection.execute("PRAGMA journal_mode=WAL")
                self._connection.execute("PRAGMA synchronous=NORMAL")
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS events ("
                    "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "ticket_id TEXT NOT NULL, type TEXT NOT NULL, at TEXT NOT NULL, "
                    "payload TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL)"
                )
                self._connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_events_ticket "
                    "ON events(ticket_id, seq)"
                )
                # Append-only in fact: rewriting history aborts.
                self._connection.execute(
                    "CREATE TRIGGER IF NOT EXISTS events_no_update "
                    "BEFORE UPDATE ON events BEGIN "
                    "SELECT RAISE(ABORT, 'event log is append-only'); END"
                )
                self._connection.execute(
                    "CREATE TRIGGER IF NOT EXISTS events_no_delete "
                    "BEFORE DELETE ON events BEGIN "
                    "SELECT RAISE(ABORT, 'event log is append-only'); END"
                )
                self._connection.commit()
                rows = self._connection.execute(
                    "SELECT seq, ticket_id, type, at, payload, prev_hash, hash "
                    "FROM events ORDER BY seq"
                ).fetchall()
            except sqlite3.Error as exc:
                raise EventLogError(f"cannot open event log at {path}: {exc}") from exc
            try:
                loaded = [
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
            except (ValueError, TypeError) as exc:
                raise EventLogError(f"event log at {path} is malformed: {exc}") from exc
            for event in loaded:
                if not isinstance(event.payload, dict):
                    raise EventLogError(
                        f"event log at {path} is malformed: event {event.seq} "
                        "payload is not an object"
                    )
                self._adopt(event)
            self.verify_chain()

    def _adopt(self, event: TicketEvent) -> None:
        """Record an already-verified event in memory and index."""
        self._events.append(event)
        self._by_ticket.setdefault(event.ticket_id, []).append(event)

    @staticmethod
    def _copy(event: TicketEvent) -> TicketEvent:
        return replace(event, payload=copy.deepcopy(event.payload))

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
        extend a single chain instead of forking it. The returned
        event is a deep copy; mutating it does not affect the log.
        """
        with self._lock:
            return self._copy(self._append_locked(ticket_id, type_, payload, at=at))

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
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            raise TypeError("event ticket_id must be a non-empty string")
        try:
            type_ = EventType(type_)
        except (ValueError, TypeError) as exc:
            raise TypeError(f"event type must be an EventType, got {type_!r}") from exc
        if payload is not None and not isinstance(payload, dict):
            raise TypeError("event payload must be a dict or None")
        if at is not None and not isinstance(at, datetime):
            raise TypeError("event at must be a datetime or None")
        # Deep-copy: later mutation of the caller's dict must not
        # rewrite recorded history.
        payload = copy.deepcopy(dict(payload or {}))
        try:
            canonical = _canonical(payload)
        except (TypeError, ValueError) as exc:
            raise TypeError(f"event payload must be JSON-serializable: {exc}") from exc
        if len(canonical) > MAX_PAYLOAD_CHARS:
            raise ValueError(
                f"event payload is {len(canonical)} chars; "
                f"the per-event limit is {MAX_PAYLOAD_CHARS}"
            )
        moment = at or datetime.now(UTC)
        prev_hash = self._events[-1].hash if self._events else GENESIS_HASH
        digest = _event_hash(prev_hash, ticket_id, type_.value, moment.isoformat(), payload)
        if self._connection is not None:
            # Single-writer guard: if another EventLog instance (or
            # process) appended since we loaded, our prev_hash is
            # stale and appending would fork the chain. Detect and
            # refuse instead of forking silently; refresh() adopts
            # the other writer's events so appends can proceed.
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                row = self._connection.execute(
                    "SELECT hash FROM events ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                stored_head = row[0] if row else GENESIS_HASH
                if stored_head != prev_hash:
                    self._connection.execute("ROLLBACK")
                    raise EventLogError(
                        "event log was appended by another writer; "
                        "call refresh() (or reopen) before appending"
                    )
                cursor = self._connection.execute(
                    "INSERT INTO events (ticket_id, type, at, payload, prev_hash, hash) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        ticket_id,
                        type_.value,
                        moment.isoformat(),
                        canonical,
                        prev_hash,
                        digest,
                    ),
                )
                self._connection.commit()
            except sqlite3.Error as exc:
                with contextlib.suppress(sqlite3.Error):
                    self._connection.execute("ROLLBACK")
                raise EventLogError(f"event log append failed: {exc}") from exc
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
        self._adopt(event)
        return event

    def refresh(self) -> int:
        """Adopt events other writers appended to the SQLite file.

        Returns how many events were adopted. New events are
        verified (sequence continuity, prev-hash linkage, hash
        recomputation) before any of them is adopted, so a
        tampered tail fails whole instead of loading partially.
        A no-op returning 0 for in-memory logs. This is the
        self-healing path for the single-writer guard: a stale
        instance refreshes and can append again, no reopen and
        no full reload needed.
        """
        with self._lock:
            if self._closed or self._connection is None:
                # Closed (or in-memory): nothing to adopt. Read
                # paths stay usable on a closed log; appends
                # still refuse.
                return 0
            last_seq = self._events[-1].seq if self._events else 0
            try:
                rows = self._connection.execute(
                    "SELECT seq, ticket_id, type, at, payload, prev_hash, hash "
                    "FROM events WHERE seq > ? ORDER BY seq",
                    (last_seq,),
                ).fetchall()
            except sqlite3.Error as exc:
                raise EventLogError(f"event log refresh failed: {exc}") from exc
            try:
                fresh = [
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
            except (ValueError, TypeError) as exc:
                raise EventLogError(f"event log tail is malformed: {exc}") from exc
            prev_hash = self._events[-1].hash if self._events else GENESIS_HASH
            for expected_seq, event in enumerate(fresh, start=last_seq + 1):
                if not isinstance(event.payload, dict):
                    raise EventLogError(
                        f"event {event.seq}: payload is not an object; refusing refresh"
                    )
                if event.seq != expected_seq:
                    raise EventLogError(
                        f"event sequence gap on refresh: expected {expected_seq}, "
                        f"got {event.seq}"
                    )
                if event.prev_hash != prev_hash:
                    raise EventLogError(
                        f"event {event.seq}: prev_hash does not link to previous event"
                    )
                if event.recompute_hash() != event.hash:
                    raise EventLogError(
                        f"event {event.seq}: hash does not match contents (tampered?)"
                    )
                prev_hash = event.hash
            for event in fresh:
                self._adopt(event)
            return len(fresh)

    @property
    def head_hash(self) -> str:
        """Hash of the latest event (genesis hash when empty).

        Anchor this outside the log to make tail truncation and
        whole-chain rewrites detectable.
        """
        with self._lock:
            return self._events[-1].hash if self._events else GENESIS_HASH

    def events(self, ticket_id: str | None = None) -> list[TicketEvent]:
        """All events in order, optionally filtered to one ticket.

        Returned events are deep copies; mutating them cannot
        rewrite recorded history.
        """
        with self._lock:
            source = self._events if ticket_id is None else self._by_ticket.get(ticket_id, [])
            return [self._copy(event) for event in source]

    def events_since(self, ticket_id: str, after_seq: int) -> list[TicketEvent]:
        """One ticket's events with ``seq > after_seq``, in order.

        The incremental-restore cursor: callers tracking a
        sequence watermark pay only for events they have not seen,
        not a full scan of the ticket's history.
        """
        with self._lock:
            source = self._by_ticket.get(ticket_id, [])
            start = bisect.bisect_right(source, after_seq, key=lambda e: e.seq)
            return [self._copy(event) for event in source[start:]]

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

    def dump_jsonl(self, path: str | Path, *, overwrite: bool = False) -> None:
        """Write the log as JSON lines (one event per line).

        Refuses to overwrite a non-empty existing file unless
        ``overwrite=True``: an append-only audit record must not
        be silently clobbered by an export.
        """
        target = Path(path)
        if not overwrite and target.exists() and target.stat().st_size > 0:
            raise EventLogError(
                f"refusing to overwrite non-empty file {target}; "
                "pass overwrite=True to replace it"
            )
        with self._lock:
            lines = [_canonical(event.to_dict()) for event in self._events]
        target.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    @classmethod
    def load_jsonl(cls, path: str | Path) -> EventLog:
        """Load a JSON-lines log, verifying the chain before trusting it.

        A UTF-8 BOM is tolerated. Any malformed line raises
        :class:`EventLogError` naming the line, never a bare
        ``JSONDecodeError``.
        """
        try:
            text = Path(path).read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise EventLogError(f"cannot read event log {path}: {exc}") from exc
        log = cls()
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except ValueError as exc:
                raise EventLogError(
                    f"event log {path} line {line_number} is not valid JSON: {exc}"
                ) from exc
            try:
                event = TicketEvent.from_dict(data)
            except EventLogError as exc:
                raise EventLogError(f"event log {path} line {line_number}: {exc}") from exc
            log._adopt(event)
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
    # "pass" | "conditional_pass" | "fail" from the latest verdict
    # event (None for logs written before outcomes were recorded).
    verdict_outcome: str | None = None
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


def _replay_usage(payload: dict[str, Any], event: TicketEvent) -> dict[str, Any] | None:
    """The usage dict from a payload, or None when absent.

    A present-but-malformed usage is a semantically corrupt log:
    :class:`EventLogError`, never a bare ``TypeError``.
    """
    usage = payload.get("usage")
    if usage is None:
        return None
    if not isinstance(usage, dict):
        raise EventLogError(f"event {event.seq}: usage must be an object")
    return dict(usage)


def replay(events: list[TicketEvent], ticket_id: str) -> ReplayState:
    """Reconstruct one ticket's state by replaying its events.

    ``events`` is the full log in sequence order (the chain is
    verified over all of it, so a tampered log fails replay even
    if the tampering touched another ticket). A chain-valid but
    semantically malformed log (missing/invalid payload fields)
    raises :class:`EventLogError`, never a bare ``KeyError``.
    """
    probe = EventLog()
    for event in events:
        probe._adopt(event)
    probe.verify_chain()
    state = ReplayState(ticket_id=ticket_id)
    for event in events:
        if event.ticket_id != ticket_id:
            continue
        state.event_count += 1
        state.last_seq = event.seq
        payload = event.payload
        if not isinstance(payload, dict):
            raise EventLogError(f"event {event.seq}: payload must be an object")
        if event.type is EventType.CHECKLIST_FROZEN:
            state.version = payload.get("version")
            state.checklist_hash = payload.get("checklist_hash")
        elif event.type is EventType.STATUS_CHANGED:
            try:
                state.status = TicketStatus(payload["to"])
            except (KeyError, ValueError, TypeError) as exc:
                raise EventLogError(
                    f"event {event.seq}: status_changed payload has no valid 'to'"
                ) from exc
        elif event.type is EventType.VERDICT_RECORDED:
            state.verdict_passed = payload.get("passed")
            outcome = payload.get("outcome")
            state.verdict_outcome = outcome if isinstance(outcome, str) else None
            state.hidden_not_passed = payload.get("hidden_not_passed")
        elif event.type is EventType.BUDGET_EXCEEDED:
            state.budget_exceeded_reason = payload.get("reason")
            state.usage = _replay_usage(payload, event) or {}
        elif event.type is EventType.WORKER_SUBMITTED or event.type is EventType.RUN_FAILED:
            usage = _replay_usage(payload, event)
            if usage is not None:
                state.usage = usage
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
