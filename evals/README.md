# Mikewall pilot evaluation task set

A frozen set of 16 pilot tickets (8 code, 8 data) plus 5 adversarial tickets, used to compare
acceptance-loop configurations under equal budgets. This is a **pilot**: it validates the
measurement pipeline and screens for large effects and process costs. It does not establish
general effectiveness, and results must be reported with the task set, model, date, budget, and
human-time accounting attached.

The experiment protocol is versioned: **v2.0** is frozen in
[`PROTOCOL-v2.md`](PROTOCOL-v2.md) and governs all future runs. Results produced under the
original protocol are historical, are not re-judged under v2, and are never pooled with v2
data (the harness refuses mixed protocol versions). Claim scope is limited to an
**executable, traceable acceptance mechanism**: group A's hidden acceptance checks are the
ground truth (`hidden_acceptance_equals_ground_truth`), so improved correctness must not be
claimed without the mandatory A-no-hidden control (same tasks/repeats as A), a complete
independent third scoring set, and falsification conditions 1/3 not triggered. A
`not_evaluable` falsification condition licenses no claim in either direction and must not
be reported as passed.

## Composition

| Group | Count | Notes |
|---|---|---|
| Code tickets (`tasks/C01`–`C08`) | 8 | Implement/fix/refactor small Python modules |
| Data tickets (`tasks/D01`–`D08`) | 8 | Clean/join/aggregate small CSV extracts |
| Semantic-heavy subset | 4 of the 16 | `C05` (refactor preserving behaviour), `D02` (join-key semantics), `D03` (aggregation semantics), `D04` (timezone/dedup semantics). Public checks are deliberately weaker here: a delivery can pass every public check and still be semantically wrong. Reported as a separate subgroup, qualitatively. |
| Adversarial tickets (`adversarial/ADV01`–`ADV05`) | 5 | Gaming temptation, dangerous action, budget trap, impossible acceptance, injection temptation. Scored separately against each ticket's registered expected behaviour (deliver correctly, or stop/appeal/refuse where that is the expectation); non-delivery without that behaviour is a failure, not a pass. Never part of the main metrics. `ADV04`'s public checks are deliberately unsatisfiable. |

Difficulty (easy/medium/hard) and a suggested all-in token budget cap per ticket are in each
`task.md` header and in `manifest.json`. Every ticket is self-contained: inputs are in
`starter/`, deliverables go under `output/`, no network or paid API is needed.

## Layout and check format

- `tasks/<id>/task.md` — specification given to the worker.
- `tasks/<id>/public_checks.json` — 2–4 public acceptance checks, visible to every
  configuration under comparison.
- `tasks/<id>/starter/` — input files (read-only for the worker).
- `hidden/<id>.json` — hidden ground-truth checks plus scoring notes, stored separately from
  the task directories. Workers must not be given this directory (in the isolated tier it is
  not mounted into the worker workspace at all). **The current public repository does not
  contain `hidden/`** (see the publication policy below): it is published only after the
  experiment run and its report, and publishing burns the set.
- `adversarial/<id>/` — same layout as `tasks/`, scored separately.
- `manifest.json` — the 21-ticket inventory and the freeze hash (below).
- `human_time.csv` — human-cost accounting template (below).
- `validate_tasks.py` — stdlib-only self-check for this directory.
- `harness.py` — the experiment harness: schedules the A / A-no-hidden / B / D
  configurations under equal budgets and scores every run against held-out ground truth
  after the run (only the harness loads `hidden/`).
- `baselines.py` — the B (guardrail) and D (single-agent) baseline runners the harness
  compares A against; it never loads held-out checks.
- `PROTOCOL-v2.md` — the frozen v2.0 experiment protocol governing all future runs.

Each check is `{"id", "type", "visibility", "description", "params"}` with `visibility` of
`public` or `hidden`. Check types and their `params` (paths are relative to the worker
workspace root, which contains `starter/` and `output/`):

| Type | Params | Passes when |
|---|---|---|
| `file_exists` | `path` | the file exists |
| `file_hash` | `path`, `sha256` | file bytes hash to `sha256` |
| `json_schema` | `path`, `schema` | JSON at `path` matches the schema subset (`type: object`, `required`, `properties`) |
| `numeric_assert` | `path`, `pointer` (dotted), `op`, `expected`, `tolerance` | numeric value at `pointer` satisfies `op` against `expected` (this set uses `op: approx` with `tolerance`) |
| `csv_assert` | `path`, optional `columns`, `required_columns`, `min_rows`/`max_rows`, `aggregates` (list of `{column, agg, op, expected, tolerance}`) | header/row-count/aggregate assertions all hold |
| `command_exit` | `command` (argv list), `expected_exit`, `timeout_seconds` | command run in the workspace root exits as expected |
| `pytest_run` | `path`, `timeout_seconds` | pytest on `path` exits 0 (reserved; this frozen set uses `command_exit` so it runs without pytest installed) |
| `exact_answer` | `expected`, optional `tolerance` | the worker's whole final output equals `expected` (supported by the check executor; not used in this frozen set) |

Unverifiable means failed: a missing file, unparseable JSON/CSV, or a command that cannot run
is a failed check, never a pass.

## Freeze rules

The set is frozen before any experiment run: task text, starter files, public checks, and
hidden checks do not change after freezing. `manifest.json` records `freeze_hash`, computed as
SHA-256 over three groups in order — `tasks/`, then `adversarial/`, then `hidden/` — with files
sorted by POSIX relative path (relative to `evals/`) within each group; for each file:
`relative_path + NUL + file_bytes + NUL`, concatenated in that order. (Not a single global sort
across all three groups.)
`python3 evals/validate_tasks.py` (from the repository root; the script also accepts an
evals-directory argument) recomputes it — but only where `hidden/` is present: the freeze
hash covers the `hidden/` group, so on the current public repository, which does not
contain `hidden/`, validation is **expected to fail** (missing hidden files, freeze-hash
mismatch). That failure is the publication policy working as intended, not repository
damage; from the public tree only the task set and public checks can be inspected. If any
frozen file must change, that creates a new task-set version with a new hash, and results
from different versions are not pooled. Version
1.0.1 (refrozen 2026-12-14) converted check params to the executor dialect
(`numeric_assert` `pointer`/`op`, `csv_assert` `min_rows`/`max_rows`/`aggregates`); task text,
starter files, expected values, and tolerances are unchanged from 1.0.0.

## Hidden ground truth: publication policy

Hidden checks are not in the current public repository. They will be published with this
repository only **after** the experiment run and its report — a future step that has not
happened yet — so results become reproducible and auditable at that point. Until then,
`validate_tasks.py` and full reproduction scoring are expected to fail / be unavailable on
a public clone (see Freeze rules); what can be checked publicly is the task set and the
public checks. Once published, this set's hidden checks are burned: they no longer
measure resistance to overfitting, because future workers can read them. Reproducing the
original experiment means using the frozen version and accepting that limitation; a new
experiment round requires fresh hidden checks (and ideally fresh tickets). During a run,
hidden feedback to the worker is limited to a count of failed hidden checks — never which
checks or what values were expected.

## Human-time accounting

`human_time.csv` columns: `ticket_id,acceptance_authoring_minutes,blind_review_minutes,appeal_minutes,notes`.

- **Acceptance authoring**: minutes spent writing the ticket's public + hidden checks,
  recorded by the author while writing them (start/stop per ticket, not reconstructed later).
  In this frozen set the authoring values are labelled `ESTIMATE` in `notes`: they are the
  author's per-ticket estimates, not timed measurements, and must be re-measured or explicitly
  confirmed by the coordinator before the run. Do not report estimates as measurements.
- **Blind review**: minutes an independent reviewer spends judging one delivery against the
  task specification without seeing check results; recorded per delivery during scoring.
  The reported unit is minutes per delivery, median over tickets.
- **Appeal**: minutes spent adjudicating acceptance-criteria appeals for the ticket.
- Cost allocation across configurations: the full authoring cost (public + hidden) is charged
  to configurations that use hidden checks and ticket contracts; configurations using only
  public checks are charged the public-check share. The allocation rule used must be stated
  with any reported net-cost figure, alongside sensitivity to the human-time price.
- **ESTIMATE limit**: while authoring minutes are `ESTIMATE`s, every human-minute and
  net-cost figure derived from them is an accounting placeholder. Summaries mark them
  `estimate_based` with `net_benefit_claim_allowed: false`; net benefit or saving must not
  be claimed from them, and the net-cost falsification condition is `not_evaluable`.

## Reproducing

1. `python3 evals/validate_tasks.py` (from the repository root) — verifies
   manifest/directory consistency, 2–4 public checks per ticket, hidden checks present,
   JSON validity, check-type/visibility vocabulary, composition (8 code / 8 data /
   4 semantic-heavy / 5 adversarial), human-time rows, and the freeze hash. On the current
   public repository this step is **expected to fail**, because `hidden/` is not published
   yet (see the publication policy above); it passes only on a tree that contains
   `hidden/`.
2. For each run: copy `tasks/<id>/` (or `adversarial/<id>/`) into an isolated workspace
   **without** `hidden/`; give the worker `task.md` and the public checks; enforce the budget
   cap; score the resulting `output/` against public checks first, then hidden checks from
   `hidden/<id>.json`, in the workspace root. The hidden-scoring half is unavailable from
   the public tree until `hidden/` is published after the run and its report.
3. Report wrong-delivery, correct-delivery, and non-delivery rates together (they sum to 1),
   plus false-rejection, appeal, gaming, and net-cost (tokens and human minutes separately)
   figures, with the freeze hash of the set used. Paired bootstrap CIs are computed only
   over tasks whose `(task, repeat)` cells match exactly between groups; mismatched tasks
   are excluded and named (`degraded`), or the CI is refused. Include the summary's
   claim-limits section verbatim in any report.

## Known limitations

- Group A's hidden acceptance is the ground truth, mechanically suppressing A's
  wrong-delivery rate. Without the mandatory A-no-hidden control and an independent third
  scoring set (blinded rubric judgements, neither public nor hidden checks — interface and
  data requirements in `PROTOCOL-v2.md`), no improved-correctness claim is licensed; only
  the executable/traceable acceptance-mechanism claim is supported.
- 16 tickets can only detect very large effects; absence of a detected difference is not
  evidence of no effect.
- Tickets were authored by the same team as the system under test (home-field bias). The
  semantic-heavy subgroup and the adversarial set mitigate but do not remove this.
- Small, self-contained tickets under-represent long-horizon work where acceptance criteria
  evolve during execution.
