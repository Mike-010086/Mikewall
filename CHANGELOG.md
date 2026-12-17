# Changelog

All notable changes to Mikewall are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
aims to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
once releases are published. Until then, entries accumulate under
Unreleased; nothing below claims a PyPI or GitHub release that has not
happened.

## [Unreleased]

### Added

- Unified exception hierarchy: `MikewallError` is now the base class of
  every framework error, and `LLMError` wraps LLM client failures
  (network, HTTP status, malformed response) with the endpoint, model,
  and status in the message and the original exception chained. Both
  are exported from `mikewall` and `mikewall.core`. Existing error
  classes keep their previous builtin bases (`ValueError` /
  `RuntimeError`), so existing `except` clauses keep working.
- `py.typed` marker (PEP 561), shipped as package data, plus the
  `Typing :: Typed` classifier, so type checkers use the package's
  annotations.
- Two offline examples that run with no API key:
  `examples/approval_gate.py` (dangerous tool denied vs. approved) and
  `examples/budget_limit.py` (within budget vs. budget exceeded).

### Fixed

- `pyproject.toml` Homepage pointed at a non-existent repository; it
  now points at <https://github.com/Mike-010086/Mikewall>.

## [0.1.0] - in-tree, not yet published

Initial version as declared in `pyproject.toml` (`version = "0.1.0"`).
No PyPI package or GitHub release has been published for it yet;
installation is from source (`pip install -e .`).

### Added

- Closed-loop tickets: a ticket cannot be constructed without an
  acceptance checklist; lifecycle state machine with illegal-transition
  errors.
- `SimpleCoordinator` / `Worker` execution loop over an `LLMClient`
  protocol, with `OpenAICompatibleClient` (standard library only, API
  key from the environment) and a scripted `MockLLM` for offline runs.
- Independent verification (`RuleBasedVerifier`) against the checklist,
  fail-closed: unverifiable criteria do not pass.
- Human approval gate for dangerous tools (`ApprovalGate`,
  `GatedToolRegistry`, permission tiers, sanitized approval
  presentations, fail-closed on denial/error/timeout).
- Per-ticket budgets (steps / tokens / seconds) with a circuit
  breaker: over-budget tickets end as `BUDGET_EXCEEDED` and are never
  verified or released as done.
- Appeal channel for disputing acceptance criteria, workspace-copy
  staging with manifest-checked promotion (copy-level isolation only,
  not an OS sandbox), and a hash-chained append-only event log.
- Built-in calculator tool; zero runtime dependencies.
