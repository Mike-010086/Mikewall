# Changelog

All notable changes to Mikewall are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
aims to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
once releases are published. Until then, entries accumulate under
Unreleased; nothing below claims a PyPI or GitHub release that has not
happened.

## [Unreleased]

Everything below is already in the current source tree
(`version = "0.1.0"`, not yet published); it is not a claim that a
published 0.1.0 package contains or lacks these entries.

### Added

- `exact_answer` structured check (whole output must equal the
  expected number/string after minimal normalization) and the
  `exact_answer:<value>` supervise spec; examples and README use it
  instead of substring `contains`, whose negation/substring false
  passes are now documented.
- Criticality + conditional pass: criteria default `critical=True`;
  a quarantined critical criterion blocks release, while quarantined
  non-critical criteria with everything else passing end in the new
  `conditional_pass` terminal status, reported as not-all-passed.
- Automatic rework in `run_goal`/`supervise` (default on,
  `max_rework_rounds` cap, `auto_rework=False` for single-round):
  retry prompts carry the previous public failure feedback (hidden
  checks as counts only); budget accumulates across rounds.
- Unknown-cost accounting: unreported/partial provider usage is
  `Usage.known=False` and surfaces as `cost_unknown` in budgets and
  reports (token totals are lower bounds, not bills; stopping after
  budget exceedance is not a spend cap).
- Report persistence and regeneration: schema v2 with delivery hash,
  checklist version/freeze hash, per-item evidence and unknown cost;
  `save_acceptance_report` / `load_acceptance_report` and event-log regeneration
  (`build_report_from_events` and
  `acceptance_report_from_events`) after restart. Overall
  verdicts are recomputed from per-item anomalies at every entry
  point; stored `passed` claims are never trusted.
- Pre-dispatch structured-spec validation (`validate_criterion_spec`):
  illegal specs are refused before the worker runs (hidden specs
  counted only). Same-id verdicts with swapped rule content are
  refused as contract errors.
- Workspace snapshot diffs (`workspace_root`): pre-existing files are
  distinguished from files created/modified/deleted during the run,
  with the authorship boundary stated in the report.
- `supervise()` minimal entry point (goal + explicit acceptance
  specs + executor, returning the result and an acceptance report)
  and `examples/demo.py`, the one-command offline demo of it.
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

### Changed

- Experiment protocol v2.0 frozen (`evals/PROTOCOL-v2.md`): paired
  bootstrap validates exact `(task, repeat)` cells (mismatches are
  excluded-and-labelled or the CI is refused), adversarial
  falsification judges expected behaviour (all-non-delivery no
  longer passes), `not_evaluable` licenses no claim, A-no-hidden is
  a mandatory same-tasks/same-repeats control, claim scope is the
  executable/traceable acceptance mechanism only (hidden acceptance
  equals ground truth; independent third scoring interface added),
  and ESTIMATE human minutes license no net-benefit claim. Records
  are stamped `protocol_version: "2.0"`; summaries refuse to pool
  protocol versions. Feature freeze: defect fixes and validation
  only until the v2 run and report complete.

- `LLMResponse` default usage is now unknown rather than known-zero;
  scripted known-zero responses pass `Usage()` explicitly.
- Checklist freeze hash now includes criterion criticality; hashes
  frozen by older versions fail closed and need re-planning.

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
