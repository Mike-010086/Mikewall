"""Unified MikewallError hierarchy, LLM error wrapping, packaging.

Compatibility contract: every pre-existing error class keeps its old
builtin base, so ``except ValueError`` / ``except RuntimeError`` code
written before the hierarchy existed keeps working, while new code can
catch the whole family with ``except MikewallError``.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tomllib
import urllib.error
from pathlib import Path

import pytest

import mikewall
from mikewall import LLMError, MikewallError
from mikewall.approval import ApprovalDenied
from mikewall.core.appeal import AppealError, MachineReviewError
from mikewall.core.budget import BudgetExceededError
from mikewall.core.events import EventLogError
from mikewall.core.llm import Message, MockLLM, OpenAICompatibleClient
from mikewall.core.staging import StagingError
from mikewall.core.ticket import InvalidTransitionError
from mikewall.core.verifier import VerificationError
from mikewall.errors import LLMError as LLMErrorImpl
from mikewall.errors import MikewallError as MikewallErrorImpl
from mikewall.tools.base import ToolError

REPO_ROOT = Path(__file__).resolve().parents[1]

# (error class, builtin base it had before the hierarchy existed)
LEGACY_BASES = [
    (InvalidTransitionError, ValueError),
    (AppealError, ValueError),
    (VerificationError, RuntimeError),
    (MachineReviewError, RuntimeError),
    (BudgetExceededError, RuntimeError),
    (EventLogError, RuntimeError),
    (StagingError, RuntimeError),
    (ToolError, Exception),
    (ApprovalDenied, ToolError),
    (LLMError, RuntimeError),
]


@pytest.mark.parametrize(("error_cls", "legacy_base"), LEGACY_BASES)
def test_every_framework_error_is_a_mikewall_error(error_cls, legacy_base) -> None:
    assert issubclass(error_cls, MikewallError)
    assert issubclass(error_cls, legacy_base)


def test_top_level_exports_are_the_real_objects() -> None:
    assert MikewallError is MikewallErrorImpl
    assert LLMError is LLMErrorImpl
    assert "MikewallError" in mikewall.__all__
    assert "LLMError" in mikewall.__all__


def test_except_mikewall_error_catches_legacy_errors() -> None:
    with pytest.raises(MikewallError):
        raise InvalidTransitionError("illegal")
    with pytest.raises(ValueError):  # old-style catch still works
        raise AppealError("nope")


def test_mock_llm_exhaustion_is_llm_error_and_runtime_error() -> None:
    with pytest.raises(LLMError, match="ran out of scripted responses"):
        MockLLM([]).complete([Message(role="user", content="hi")])
    with pytest.raises(RuntimeError):
        MockLLM([]).complete([Message(role="user", content="hi")])


def _client() -> OpenAICompatibleClient:
    return OpenAICompatibleClient(model="demo-model", base_url="https://example.invalid/v1")


def _complete(client: OpenAICompatibleClient):
    return client.complete([Message(role="user", content="hi")])


def test_http_error_wrapped_with_status_and_chain(monkeypatch) -> None:
    monkeypatch.setenv("MIKEWALL_LLM_API_KEY", "sk-test-secret")

    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 401, "Unauthorized", hdrs=None, fp=io.BytesIO(b"bad key")
        )

    monkeypatch.setattr("mikewall.core.llm.urllib.request.urlopen", fake_urlopen)
    with pytest.raises(LLMError) as excinfo:
        _complete(_client())
    err = excinfo.value
    assert err.status == 401
    assert "401" in str(err) and "demo-model" in str(err)
    assert "example.invalid" in str(err)
    assert "sk-test-secret" not in str(err)
    assert isinstance(err.__cause__, urllib.error.HTTPError)


def test_network_error_wrapped_with_chain(monkeypatch) -> None:
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("mikewall.core.llm.urllib.request.urlopen", fake_urlopen)
    with pytest.raises(LLMError, match="connection refused") as excinfo:
        _complete(_client())
    assert excinfo.value.status is None
    assert isinstance(excinfo.value.__cause__, urllib.error.URLError)


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self._payload


@pytest.mark.parametrize(
    "payload",
    [b"not json", b'{"unexpected": true}', b'{"choices": []}'],
)
def test_malformed_response_wrapped(monkeypatch, payload: bytes) -> None:
    monkeypatch.setattr(
        "mikewall.core.llm.urllib.request.urlopen",
        lambda request, timeout=None: _FakeResponse(payload),
    )
    with pytest.raises(LLMError) as excinfo:
        _complete(_client())
    assert excinfo.value.__cause__ is not None


def test_valid_response_still_parses(monkeypatch) -> None:
    payload = (
        b'{"choices": [{"message": {"content": "hello"}}],'
        b' "usage": {"prompt_tokens": 3, "completion_tokens": 1}}'
    )
    monkeypatch.setattr(
        "mikewall.core.llm.urllib.request.urlopen",
        lambda request, timeout=None: _FakeResponse(payload),
    )
    response = _complete(_client())
    assert response.content == "hello"
    assert response.usage.total_tokens == 4


def test_py_typed_marker_and_package_data() -> None:
    package_dir = Path(mikewall.__file__).resolve().parent
    assert (package_dir / "py.typed").is_file()
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        pyproject = tomllib.load(fh)
    assert pyproject["tool"]["setuptools"]["package-data"]["mikewall"] == ["py.typed"]
    assert "Typing :: Typed" in pyproject["project"]["classifiers"]


def test_homepage_points_at_real_repository() -> None:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        pyproject = tomllib.load(fh)
    assert pyproject["project"]["urls"]["Homepage"] == (
        "https://github.com/Mike-010086/Mikewall"
    )


@pytest.mark.parametrize("example", ["approval_gate.py", "budget_limit.py"])
def test_offline_examples_run(example: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "examples" / example)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd=REPO_ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "符合预期" in result.stdout
