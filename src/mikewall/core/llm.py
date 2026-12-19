"""LLM client abstraction.

Every model call in Mikewall goes through the :class:`LLMClient`
protocol. Two implementations ship:

- :class:`OpenAICompatibleClient` — talks to any endpoint speaking the
  OpenAI chat-completions API (OpenAI, DeepSeek, Qwen, a local vLLM /
  Ollama server, ...). Implemented on the standard library so the
  core stays dependency-free. The API key is read from an environment
  variable, never from code.
- :class:`MockLLM` — a scripted stand-in for tests and offline demos.
  Because the worker only depends on the protocol, the whole system
  runs end to end with no network and no API key.

Cost boundary, stated plainly: token usage is only known *after*
a call returns (and some providers do not report it at all — see
:class:`Usage`). A token budget therefore stops the ticket after
the call that crossed it; it is not a cap on what that call, or
the ticket, can cost. Bounding spend requires provider-side
limits (per-key quotas, ``max_tokens`` on the request) in
addition to Mikewall's accounting.
"""

from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from mikewall.errors import LLMError


@dataclass(frozen=True)
class ToolCall:
    """A single tool invocation requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Message:
    """One chat message in the OpenAI-compatible wire format."""

    role: str  # "system" | "user" | "assistant" | "tool"
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None

    def to_wire(self) -> dict[str, Any]:
        """Serialize to the chat-completions JSON shape."""
        payload: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            payload["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in self.tool_calls
            ]
        if self.tool_call_id is not None:
            payload["tool_call_id"] = self.tool_call_id
        if self.name is not None:
            payload["name"] = self.name
        return payload


@dataclass(frozen=True)
class Usage:
    """Token accounting for one completion.

    ``known`` is the honesty flag: ``True`` means the counts are
    measured/reported figures (constructing ``Usage(10, 5)``
    asserts exactly that); ``False`` means the provider did not
    report usage (or reported it partially/invalidly), so the
    counts are a *lower bound* — unknown consumption recorded as
    zero for the unreported part, never as a measured zero.
    Unknown usage propagates: the worker flags the run
    ``metering_estimated``, the coordinator's budget account and
    the acceptance report carry the same flag, and a token budget
    cannot trip on consumption nobody reported. Cost reporting
    must therefore read unknown totals as "at least this much",
    not as the bill.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    known: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.known, bool):
            raise ValueError(f"usage known must be a bool, got {self.known!r}")

    @property
    def unknown(self) -> bool:
        return not self.known

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass(frozen=True)
class LLMResponse:
    """A model reply: either final text, tool calls, or both.

    A response constructed without ``usage=`` reports *unknown*
    usage (``Usage(known=False)``), not a measured zero: a custom
    client that forgets usage must not silently look free.
    Scripted clients that mean "known zero" pass ``Usage()``
    explicitly.
    """

    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = field(default_factory=lambda: Usage(known=False))


@runtime_checkable
class LLMClient(Protocol):
    """Anything that can complete a chat given tool schemas."""

    def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
    ) -> LLMResponse:
        """Return the model's next message."""
        ...


class MockLLM:
    """Scripted LLM for tests: replays queued responses in order.

    Every call is recorded in :attr:`calls` so tests can assert on the
    exact conversation the worker produced.
    """

    def __init__(self, responses: Sequence[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[Message]] = []

    def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
    ) -> LLMResponse:
        self.calls.append(list(messages))
        if not self._responses:
            raise LLMError("MockLLM ran out of scripted responses")
        return self._responses.pop(0)


class OpenAICompatibleClient:
    """Chat-completions client for any OpenAI-compatible endpoint.

    Args:
        model: Model name as the provider expects it.
        base_url: API root, e.g. ``https://api.openai.com/v1`` or a
            local ``http://localhost:11434/v1``.
        api_key_env: Name of the environment variable holding the key.
            The key itself is never accepted as a code literal by
            convention — secrets live in the environment, not the repo.
        timeout: Per-request timeout in seconds.

    Failures raise :class:`~mikewall.errors.LLMError` with the
    endpoint, model, and HTTP status (when any) in the message and
    the original exception chained. No automatic retry.
    """

    def __init__(
        self,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        api_key_env: str = "MIKEWALL_LLM_API_KEY",
        timeout: float = 60.0,
    ) -> None:
        # Validate at construction: a non-finite or non-positive
        # timeout otherwise surfaces mid-request as a bare
        # OverflowError/ValueError or a misleading JSON error,
        # and timeout=inf would hang forever on a stuck endpoint.
        for name, value in (
            ("model", model),
            ("base_url", base_url),
            ("api_key_env", api_key_env),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"LLM client {name} must be a non-empty string")
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError(
                f"LLM client timeout must be a positive finite number, got {timeout!r}"
            )
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key_env = api_key_env
        self.timeout = float(timeout)

    def _build_payload(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        """Build the request body. Pure function, unit-testable offline."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [message.to_wire() for message in messages],
        }
        if tools:
            payload["tools"] = list(tools)
        return payload

    def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[dict[str, Any]] = (),
    ) -> LLMResponse:
        api_key = os.environ.get(self.api_key_env, "")
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(self._build_payload(messages, tools)).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
            },
            method="POST",
        )
        # Every failure mode is wrapped in LLMError (original chained)
        # so callers never see raw urllib/json/KeyError failures.
        # No retry here: retrying would silently spend budget the
        # ticket did not declare; callers may retry explicitly.
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace").strip()[:200]
            except Exception:  # body unreadable; status alone still helps
                detail = ""
            raise LLMError(
                f"LLM request to {self.base_url} (model {self.model!r}) "
                f"failed with HTTP {exc.code}"
                + (f": {detail}" if detail else ""),
                status=exc.code,
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise LLMError(
                f"LLM request to {self.base_url} (model {self.model!r}) "
                f"failed: {exc}"
            ) from exc
        except ValueError as exc:  # JSONDecodeError / UnicodeDecodeError
            raise LLMError(
                f"LLM response from {self.base_url} (model {self.model!r}) "
                f"was not valid JSON: {exc}"
            ) from exc
        try:
            return self._parse_response(body)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
            raise LLMError(
                f"LLM response from {self.base_url} (model {self.model!r}) "
                f"did not match the chat-completions shape: {exc!r}"
            ) from exc

    @staticmethod
    def _parse_response(body: dict[str, Any]) -> LLMResponse:
        choice = body["choices"][0]["message"]
        tool_calls = tuple(
            ToolCall(
                id=call.get("id", ""),
                name=call["function"]["name"],
                arguments=json.loads(call["function"].get("arguments") or "{}"),
            )
            for call in choice.get("tool_calls") or ()
        )
        # Usage honesty: a missing usage object, a missing field,
        # or an invalid count (bool/non-int/negative) means that
        # part of the consumption is unknown. It is recorded as a
        # lower bound with known=False — never as a measured 0
        # that would make the call look free and keep a token
        # budget from ever tripping on it.
        raw_usage = body.get("usage")
        if not isinstance(raw_usage, dict):
            raw_usage = {}
        counts: list[int] = []
        known = True
        for name in ("prompt_tokens", "completion_tokens"):
            value = raw_usage.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                counts.append(value)
            else:
                counts.append(0)
                known = False
        # A reported total that disagrees with the parts means some
        # consumption is unaccounted for (or the report is corrupt):
        # the parts are then a lower bound, not a measured total.
        total = raw_usage.get("total_tokens")
        if total is not None and (
            not isinstance(total, int)
            or isinstance(total, bool)
            or total != counts[0] + counts[1]
        ):
            known = False
        return LLMResponse(
            content=choice.get("content") or "",
            tool_calls=tool_calls,
            usage=Usage(
                prompt_tokens=counts[0],
                completion_tokens=counts[1],
                known=known,
            ),
        )
