"""Human approval gate for dangerous tool calls.

Tools carry a permission tier — read-only, side-effecting, or
dangerous/outward (spending money, sending messages, publishing,
deleting). The first two tiers run freely within a ticket's scope;
the third stops the line: the call is *not* executed until an
injected approver (a human at a CLI, a chat callback, a test stub)
explicitly approves the exact tool and its sanitized parameters.
Autonomy is the default; irreversibility is what gets gated.

Fail-closed rules, no exceptions:

- A tool with no declared tier is treated as **dangerous**. A new
  tool must never silently inherit free execution because its author
  forgot to classify it; the cost of the safe default is one approval
  prompt, the cost of the unsafe default is an ungated irreversible
  action.
- Denial, an approver exception, an approver timeout, an invalid
  approver return value, and an audit-log write failure all mean the
  tool does not run. The worker receives an :class:`ApprovalDenied`
  (a ``ToolError``) as its observation and can self-correct or stop.
- Approval is per call. Approving one dangerous call approves
  nothing else; the next call asks again.

Presentation honesty: the sanitized presentation truncates long
strings, deep nesting, and oversized containers, and redacts
secret-looking keys *and* secret-looking values embedded in ordinary
strings (``Bearer ...``, ``token=...``, long hex/base64 blobs).
Truncation is never silent: the request carries ``truncated=True``
plus ``truncation_notes`` naming each cut location, and
``request.full_arguments`` gives the approver — and only the
approver, during the decision — the complete presentation without
the length/depth/item caps (secrets still redacted, control
characters still escaped; it is never the raw dict). The audit log
and :attr:`ApprovalGate.records` store only the capped sanitized
presentation plus the truncation flag/notes, never
``full_arguments``. An approver that renders only ``arguments``
must surface the truncated flag, or it is deciding blind.

What this gate is *not*: it classifies tools, not arguments. A
side-effecting tool whose arguments can reach outside its scope
(e.g. a file writer taking arbitrary paths) is only as safe as its
tier declaration. Declaring tiers honestly is the operator's job;
the gate enforces the declaration, it cannot audit it.
"""

from __future__ import annotations

import math
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from mikewall.tools.base import Tool, ToolError, ToolRegistry

if TYPE_CHECKING:  # pragma: no cover - typing only
    from mikewall.core.events import EventLog

__all__ = [
    "ApprovalDecision",
    "ApprovalDenied",
    "ApprovalGate",
    "ApprovalRecord",
    "ApprovalRequest",
    "Approver",
    "GatedToolRegistry",
    "PermissionTier",
    "sanitize_arguments",
]


class PermissionTier(StrEnum):
    """How much damage a tool call can do if the model is wrong."""

    READ_ONLY = "read_only"
    SIDE_EFFECTING = "side_effecting"
    DANGEROUS = "dangerous"


class ApprovalDenied(ToolError):
    """A dangerous call was not approved; the tool did not run.

    Subclasses :class:`ToolError` so the worker feeds it back to the
    model as an ``ERROR: ...`` observation instead of crashing.
    """

    def __init__(self, tool_name: str, request_id: str, reason: str) -> None:
        self.tool_name = tool_name
        self.request_id = request_id
        self.reason = reason
        super().__init__(
            f"approval denied for tool {tool_name!r} (request {request_id}): {reason}. "
            "The tool was not executed."
        )


@dataclass(frozen=True)
class ApprovalRequest:
    """One dangerous call awaiting a decision.

    ``arguments`` is the *sanitized presentation* (secrets redacted,
    control characters escaped, long values truncated) — what the
    approver sees by default and what the audit log records. It is
    never the raw argument dict, so neither the approver UI nor the
    log can leak a credential the model put in a parameter.

    When that presentation cut anything (long string, deep nesting,
    oversized container, reference cycle), ``truncated`` is True and
    ``truncation_notes`` names each cut location (e.g.
    ``"$.body: string truncated (5000 chars total)"``), so the
    approver can see that content was not presented.
    ``full_arguments`` is the approver-side full channel: the same
    redacted/escaped presentation without the length/depth/item
    caps, for inspecting exactly what was cut. Boundary: it exists
    only on the request handed to the approver during the decision;
    the audit log never records it and the gate strips it from the
    request stored in ``records``. Approver code must not log it.
    Secret values stay redacted even there — the approver decides
    on the shape of the call, not on credential contents.
    """

    request_id: str
    tool_name: str
    tier: PermissionTier
    arguments: dict[str, Any]
    created_at: datetime
    ticket_id: str | None = None
    truncated: bool = False
    truncation_notes: tuple[str, ...] = ()
    full_arguments: dict[str, Any] | None = field(
        default=None, repr=False, compare=False
    )


@dataclass(frozen=True)
class ApprovalDecision:
    """The approver's verdict. Anything but ``approved=True`` denies."""

    approved: bool
    reason: str = ""

    @classmethod
    def approve(cls, reason: str = "") -> ApprovalDecision:
        return cls(approved=True, reason=reason)

    @classmethod
    def deny(cls, reason: str = "") -> ApprovalDecision:
        return cls(approved=False, reason=reason)


# Synchronous protocol: given the request, return a decision (a bare
# bool is accepted and wrapped). Raising, hanging past the gate's
# timeout, or returning anything else all deny.
Approver = Callable[[ApprovalRequest], "ApprovalDecision | bool"]


@dataclass(frozen=True)
class ApprovalRecord:
    """In-memory audit entry: request, verdict, and how it was reached.

    ``source`` is ``"approver"`` for a real verdict, or
    ``"approver_error"`` / ``"timeout"`` / ``"invalid_decision"`` /
    ``"audit_failure"`` for fail-closed denials the approver never
    actually made — the distinction matters when auditing later.
    """

    request: ApprovalRequest
    decision: ApprovalDecision
    decided_at: datetime
    source: str


# Secret-looking keys: matched per key component (split on
# non-alphanumerics and camelCase humps), so "api_key", "apiKey",
# "x-otp-code" and "client_secret" redact while "keyboard_layout",
# "author" and "monkey" do not. Strong words also match as
# substrings of a component ("mypasswordfield", "accesstoken").
_SECRET_COMPONENTS = frozenset(
    {
        "auth",
        "authorization",
        "bearer",
        "cookie",
        "credential",
        "credentials",
        "key",
        "otp",
        "passwd",
        "password",
        "passphrase",
        "private",
        "pwd",
        "secret",
        "session",
        "signature",
        "token",
    }
)
_SECRET_SUBSTRINGS = (
    "apikey",
    "authorization",
    "bearer",
    "cookie",
    "credential",
    "passwd",
    "password",
    "passphrase",
    "privatekey",
    "secret",
    "signature",
    "token",
)
_MAX_STRING = 200
_MAX_ITEMS = 32
_MAX_DEPTH = 4
# full_arguments drops the caps above but keeps a generous depth
# ceiling so pathological nesting cannot crash the gate; hitting it
# is reported in truncation_notes like any other cut.
_FULL_MAX_DEPTH = 64
_REDACTED = "***redacted***"


def _is_secret_key(key: str) -> bool:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    for component in re.split(r"[^A-Za-z0-9]+", spaced.lower()):
        if not component:
            continue
        if component in _SECRET_COMPONENTS:
            return True
        if any(word in component for word in _SECRET_SUBSTRINGS):
            return True
    return False


# Secret-looking values embedded in ordinary strings. Conservative:
# a long hex/base64 blob or a git SHA may be redacted (acceptable
# false positive), but ordinary prose, paths, URLs with benign
# query parameters, and short identifiers pass through untouched.
_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization schemes: "Bearer <token>", "Basic <base64>".
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE),
     r"\1 " + _REDACTED),
    # Well-known credential prefixes.
    (re.compile(r"\b(?:sk|rk)-[A-Za-z0-9_-]{8,}"), _REDACTED),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}"), _REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"), _REDACTED),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), _REDACTED),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"), _REDACTED),
    # URL userinfo password: scheme://user:pass@host
    (re.compile(r"(://[^/\s:@]+:)[^/\s@]+(@)"), r"\1" + _REDACTED + r"\2"),
    # Query / key=value / "key": "value" forms.
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|token|secret|"
            r"password|passwd|pwd|auth|signature|otp|private[_-]?key|key)"
            r"([\"']?\s*[=:]\s*[\"']?)[^\s&;,\"']+"
        ),
        r"\1\2" + _REDACTED,
    ),
    # Long hex blob (hashes and hex-encoded keys alike).
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), _REDACTED),
)


def _redact_value_patterns(text: str) -> str:
    for pattern, replacement in _VALUE_PATTERNS:
        text = pattern.sub(replacement, text)
    # Long base64/base64url-looking token: >= 40 chars from the
    # base64 alphabet mixing letters and digits. Plain long words
    # (letters only) and long numbers pass; paths and prose are
    # broken up by separators/spaces and never form one token.
    def _maybe_blob(match: re.Match[str]) -> str:
        token = match.group(0)
        if any(c.isdigit() for c in token) and any(c.isalpha() for c in token):
            return _REDACTED
        return token

    return re.sub(r"[A-Za-z0-9+/=_-]{40,}", _maybe_blob, text)


def _escape_controls(text: str) -> str:
    """Render control characters visibly instead of letting them act.

    A parameter containing newlines or terminal escapes could spoof
    extra lines in an approver prompt ("...\nApproved by admin") or
    repaint a terminal. Escaping makes the presentation inert: what
    the approver reads is data, never formatting.
    """
    out: list[str] = []
    for char in text:
        code = ord(char)
        if char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\x{code:02x}")
        else:
            out.append(char)
    return "".join(out)


def _present_string(
    text: str,
    path: str = "$",
    notes: list[str] | None = None,
    *,
    capped: bool = True,
) -> str:
    escaped = _escape_controls(_redact_value_patterns(text))
    if capped and len(escaped) > _MAX_STRING:
        if notes is not None:
            notes.append(f"{path}: string truncated ({len(text)} chars total)")
        return f"{escaped[:_MAX_STRING]}...[truncated, {len(text)} chars total]"
    return escaped


def _safe_key_text(key: Any) -> str:
    # Never call __str__/__repr__ on arbitrary objects: a custom
    # repr can raise or embed secrets. Primitive keys render as-is
    # (still value-pattern redacted by the caller).
    if isinstance(key, (str, int, float, bool)) or key is None:
        return str(key)
    return f"<{type(key).__name__} key>"


def _sanitize(
    value: Any,
    depth: int,
    path: str,
    notes: list[str] | None,
    seen: frozenset[int],
    *,
    capped: bool,
) -> Any:
    max_depth = _MAX_DEPTH if capped else _FULL_MAX_DEPTH
    if depth > max_depth:
        if notes is not None:
            notes.append(f"{path}: nested too deep, content not presented")
        return "...[nested too deep]"
    if isinstance(value, str):
        return _present_string(value, path, notes, capped=capped)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value.bit_length() > 4096:  # presentation DoS guard
            if notes is not None:
                notes.append(f"{path}: oversized integer not presented")
            return "...[oversized integer]"
        return value
    if isinstance(value, float):
        # NaN/Infinity are not JSON; present them as inert strings.
        if not math.isfinite(value):
            return str(value)
        return value
    if isinstance(value, (bytes, bytearray)):
        return f"<{type(value).__name__}, {len(value)} bytes>"
    if isinstance(value, Mapping):
        if id(value) in seen:
            if notes is not None:
                notes.append(f"{path}: reference cycle, content not presented")
            return "...[cycle]"
        items = list(value.items())
        shown = items[:_MAX_ITEMS] if capped else items
        presented: dict[str, Any] = {}
        for key, item in shown:
            raw_key = _safe_key_text(key)
            key_text = _present_string(raw_key, path, notes, capped=capped)
            # Notes/audit paths use the redacted key text: a key
            # that is itself a secret must not leak via a note.
            child_path = f"{path}.{key_text}"
            if _is_secret_key(raw_key):
                presented[key_text] = _REDACTED
            else:
                presented[key_text] = _sanitize(
                    item, depth + 1, child_path, notes, seen | {id(value)},
                    capped=capped,
                )
        if capped and len(items) > _MAX_ITEMS:
            if notes is not None:
                notes.append(
                    f"{path}: {len(items) - _MAX_ITEMS} more keys truncated"
                )
            presented["..."] = f"[{len(items) - _MAX_ITEMS} more keys truncated]"
        return presented
    if isinstance(value, (list, tuple, set, frozenset)):
        if id(value) in seen:
            if notes is not None:
                notes.append(f"{path}: reference cycle, content not presented")
            return "...[cycle]"
        sequence = list(value)
        if isinstance(value, (set, frozenset)):
            sequence.sort(key=lambda item: (type(item).__name__, _safe_key_text(item)))
        shown_seq = sequence[:_MAX_ITEMS] if capped else sequence
        presented_list = [
            _sanitize(
                item, depth + 1, f"{path}[{index}]", notes,
                seen | {id(value)}, capped=capped,
            )
            for index, item in enumerate(shown_seq)
        ]
        if capped and len(sequence) > _MAX_ITEMS:
            if notes is not None:
                notes.append(
                    f"{path}: {len(sequence) - _MAX_ITEMS} more items truncated"
                )
            presented_list.append(
                f"...[{len(sequence) - _MAX_ITEMS} more items truncated]"
            )
        return presented_list
    # Unknown type: name only. Calling repr() could raise or leak
    # whatever the object chooses to embed in its representation.
    return f"<{type(value).__name__} object>"


def sanitize_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Presentation-safe copy of tool arguments.

    Values under secret-looking keys (password/token/api_key/auth/
    key/otp/signature/private/...) are redacted at any nesting
    depth, as are secret-looking values embedded in ordinary
    strings (``Bearer ...``, ``token=...``, long hex/base64
    blobs); strings have control characters escaped and are
    truncated; containers are capped. The result is
    JSON-serializable and safe for prompts and logs. Use
    :class:`ApprovalRequest`'s ``truncated``/``truncation_notes``/
    ``full_arguments`` when the caller must know what was cut.
    """
    sanitized = _sanitize(
        dict(arguments), 0, "$", None, frozenset(), capped=True
    )
    assert isinstance(sanitized, dict)
    return sanitized


def _present_arguments(
    arguments: Mapping[str, Any],
) -> tuple[dict[str, Any], tuple[str, ...], dict[str, Any]]:
    """(capped presentation, truncation notes, full presentation)."""
    notes: list[str] = []
    presented = _sanitize(dict(arguments), 0, "$", notes, frozenset(), capped=True)
    full_notes: list[str] = []
    full = _sanitize(
        dict(arguments), 0, "$", full_notes, frozenset(), capped=False
    )
    # Cuts that even the full channel cannot show (cycles, extreme
    # depth, oversized ints) are still reported to the approver.
    for note in full_notes:
        if note not in notes:
            notes.append(note)
    assert isinstance(presented, dict) and isinstance(full, dict)
    return presented, tuple(notes), full


class ApprovalGate:
    """Stops dangerous calls until an approver decides.

    Args:
        approver: Synchronous callback receiving an
            :class:`ApprovalRequest` and returning an
            :class:`ApprovalDecision` (or a bare bool).
        event_log: Optional ``EventLog``; when given, every request
            and decision is appended as APPROVAL_REQUESTED /
            APPROVAL_DECIDED with sanitized payloads. An audit write
            failure denies the call — an unauditable dangerous action
            must not run.
        ticket_id: Required when ``event_log`` is given (events are
            per-ticket); also stamped on requests.
        timeout_seconds: How long to wait for the approver before
            denying. ``None`` (default) blocks until the approver
            answers — still fail-closed, since the tool cannot run
            meanwhile — which suits a human who may take minutes.
            With a timeout, the approver runs on a daemon thread; on
            expiry the call is denied and the thread is abandoned
            (it cannot be killed safely), so a hung approver leaks
            one daemon thread per timed-out request.
        max_records: Cap on the in-memory ``records`` list; the
            oldest records are dropped past the cap. ``None``
            (default) means **unbounded** — a long-lived gate that
            approves many calls accumulates one record per call, so
            long-running deployments should set a cap (the event
            log, when configured, remains the durable audit trail).
    """

    def __init__(
        self,
        approver: Approver,
        *,
        event_log: EventLog | None = None,
        ticket_id: str | None = None,
        timeout_seconds: float | None = None,
        max_records: int | None = None,
    ) -> None:
        if event_log is not None and not ticket_id:
            raise ValueError("ticket_id is required when event_log is given")
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_records is not None and max_records <= 0:
            raise ValueError("max_records must be positive")
        self._approver = approver
        self._event_log = event_log
        self._ticket_id = ticket_id
        self._timeout = timeout_seconds
        self._max_records = max_records
        self.records: list[ApprovalRecord] = []

    def authorize(
        self, tool_name: str, tier: PermissionTier, arguments: Mapping[str, Any]
    ) -> ApprovalRequest:
        """Ask for approval; return the request if approved.

        Raises:
            ApprovalDenied: denied, approver error/timeout/invalid
                verdict, or audit failure. The caller must not run
                the tool.
        """
        presented, notes, full = _present_arguments(arguments)
        request = ApprovalRequest(
            request_id=uuid.uuid4().hex,
            tool_name=tool_name,
            tier=tier,
            arguments=presented,
            created_at=datetime.now(UTC),
            ticket_id=self._ticket_id,
            truncated=bool(notes),
            truncation_notes=notes,
            full_arguments=full,
        )
        try:
            self._append_event("approval_requested", request, None)
        except Exception as exc:  # audit failure must not open the gate
            decision = ApprovalDecision.deny(f"audit log write failed: {_present_string(str(exc))}")
            self._record(request, decision, "audit_failure")
            raise ApprovalDenied(tool_name, request.request_id, decision.reason) from exc

        decision, source = self._ask(request)
        try:
            self._append_event("approval_decided", request, decision, source=source)
        except Exception as exc:
            # The verdict could not be audited; even an approval is
            # void without its audit trail.
            reason = f"audit log write failed: {_present_string(str(exc))}"
            self._record(request, ApprovalDecision.deny(reason), "audit_failure")
            raise ApprovalDenied(tool_name, request.request_id, reason) from exc
        self._record(request, decision, source)
        if not decision.approved:
            raise ApprovalDenied(
                tool_name, request.request_id, decision.reason or "denied by approver"
            )
        return request

    def _ask(self, request: ApprovalRequest) -> tuple[ApprovalDecision, str]:
        if self._timeout is None:
            return self._call_approver(request)
        outcome: dict[str, tuple[ApprovalDecision, str]] = {}

        def run() -> None:
            outcome["result"] = self._call_approver(request)

        thread = threading.Thread(target=run, daemon=True, name="mikewall-approver")
        thread.start()
        thread.join(self._timeout)
        if thread.is_alive():
            return (
                ApprovalDecision.deny(
                    f"approver did not answer within {self._timeout:g}s (timeout denies)"
                ),
                "timeout",
            )
        return outcome["result"]

    def _call_approver(self, request: ApprovalRequest) -> tuple[ApprovalDecision, str]:
        try:
            verdict = self._approver(request)
        except Exception as exc:
            return (
                ApprovalDecision.deny(
                    f"approver raised {type(exc).__name__}: {_present_string(str(exc))}"
                ),
                "approver_error",
            )
        if isinstance(verdict, ApprovalDecision):
            return verdict, "approver"
        if isinstance(verdict, bool):
            return ApprovalDecision(approved=verdict), "approver"
        return (
            ApprovalDecision.deny(
                f"approver returned invalid verdict {type(verdict).__name__}; "
                "expected ApprovalDecision or bool"
            ),
            "invalid_decision",
        )

    def _record(self, request: ApprovalRequest, decision: ApprovalDecision, source: str) -> None:
        # full_arguments is approver-side only, for the duration of
        # the decision; the stored record keeps the capped sanitized
        # presentation plus the truncation flag/notes.
        stored = replace(request, full_arguments=None)
        self.records.append(
            ApprovalRecord(
                request=stored,
                decision=decision,
                decided_at=datetime.now(UTC),
                source=source,
            )
        )
        if self._max_records is not None:
            overflow = len(self.records) - self._max_records
            if overflow > 0:
                del self.records[:overflow]

    def _append_event(
        self,
        kind: str,
        request: ApprovalRequest,
        decision: ApprovalDecision | None,
        *,
        source: str | None = None,
    ) -> None:
        if self._event_log is None:
            return
        from mikewall.core.events import EventType

        # Audit payload: capped sanitized presentation only, plus
        # the truncation flag/notes so the log itself shows when
        # the approver was shown a cut presentation. full_arguments
        # is never written here.
        payload: dict[str, Any] = {
            "request_id": request.request_id,
            "tool": request.tool_name,
            "tier": request.tier.value,
            "arguments": request.arguments,
            "truncated": request.truncated,
            "truncation_notes": list(request.truncation_notes),
        }
        if decision is not None:
            payload["approved"] = decision.approved
            payload["reason"] = _present_string(decision.reason)
            payload["source"] = source
        self._event_log.append(
            self._ticket_id or "",
            EventType(kind),
            payload,
            at=request.created_at if decision is None else None,
        )


class GatedToolRegistry(ToolRegistry):
    """A :class:`ToolRegistry` that gates dangerous tools.

    Drop-in replacement: same ``schemas``/``execute``/
    ``__contains__``/``__len__`` interface, so a ``Worker`` needs no
    code change. Declare each tool's tier either at registration
    (``register(tool, tier=...)`` / the ``tiers`` mapping) or via a
    ``permission_tier`` attribute on the tool itself; an explicit
    registration tier wins over the attribute. **Undeclared tools
    default to dangerous** — see the module docstring.
    """

    def __init__(
        self,
        tools: list[Tool] | None = None,
        *,
        gate: ApprovalGate,
        tiers: Mapping[str, PermissionTier] | None = None,
    ) -> None:
        self._gate = gate
        self._tiers: dict[str, PermissionTier] = {}
        super().__init__(None)
        declared = dict(tiers or {})
        for tool in tools or []:
            self.register(tool, tier=declared.pop(tool.name, None))
        if declared:
            unknown = ", ".join(sorted(declared))
            raise ValueError(f"tiers declared for unregistered tools: {unknown}")

    @classmethod
    def from_registry(
        cls,
        registry: ToolRegistry,
        *,
        gate: ApprovalGate,
        tiers: Mapping[str, PermissionTier] | None = None,
    ) -> GatedToolRegistry:
        """Wrap an existing registry's tools behind a gate."""
        return cls(list(registry._tools.values()), gate=gate, tiers=tiers)

    @property
    def gate(self) -> ApprovalGate:
        return self._gate

    def register(self, tool: Tool, tier: PermissionTier | None = None) -> None:
        if tier is None:
            attr = getattr(tool, "permission_tier", None)
            if isinstance(attr, PermissionTier):
                tier = attr
            elif attr is not None:
                raise ValueError(
                    f"tool {tool.name!r} declares invalid permission_tier {attr!r}; "
                    "expected a PermissionTier"
                )
        super().register(tool)
        if tier is not None:
            self._tiers[tool.name] = tier

    def tier_of(self, name: str) -> PermissionTier:
        """Declared tier for ``name``; dangerous when undeclared."""
        return self._tiers.get(name, PermissionTier.DANGEROUS)

    def execute(self, name: str, arguments: dict[str, Any]) -> str:
        if name in self and self.tier_of(name) is PermissionTier.DANGEROUS:
            # Raises ApprovalDenied (a ToolError) unless approved;
            # only then does the tool run, exactly once.
            self._gate.authorize(name, PermissionTier.DANGEROUS, arguments)
        return super().execute(name, arguments)
