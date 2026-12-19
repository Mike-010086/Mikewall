# Pilot experiment protocol v2.0 (frozen 2026-12-17)

This document freezes protocol **v2.0** for all future pilot runs. It
supersedes the original pre-registration (v1) prospectively only:

- The original protocol and every result produced under it (including
  pilot repeat 1) are **unchanged and historical**. They are not
  re-judged under v2 rules and are **never pooled** with v2 data into
  one conclusion. The harness enforces this: summaries refuse records
  with mixed `protocol_version` values (unversioned records are
  legacy v1), and every new record is stamped `protocol_version:
  "2.0"`.
- Anything not changed below carries over from v1 (frozen task set,
  groups A/B/D semantics, budgets, seed, falsification conditions
  1–5 and 7 as written, hidden-feedback count-only rule). The
  carried-over terms are written out in the next section, sourced
  from the harness/baseline code that implements them, so this
  document is self-contained; where the code defines no term, that
  is stated rather than reconstructed.

## Carried over from v1 (as implemented in `harness.py` / `baselines.py`)

- **Frozen task set.** The 16 main tickets (8 code, 8 data; semantic-
  heavy subset C05/D02/D03/D04 reported separately, qualitatively)
  plus 5 adversarial tickets scored separately, never in the main
  metrics; composition, freeze hash, and check format are specified
  in `evals/README.md`. The current public repository does not
  contain `hidden/`; it is published only after the run and its
  report (publishing burns the set), so validation and full
  reproduction scoring are expected to fail on a public clone.
- **Group A** — ticket contract (public + hidden acceptance) driven
  through `SimpleCoordinator` with an independent rule-based
  verifier, a rework cap (default 2 rounds) and the budget circuit
  breaker. The agent only ever receives the task text, the public
  checks, and rework feedback made of per-item public evidence plus
  a *count* of hidden checks not passed — never a hidden id,
  description, expected value, or evidence string
  (hidden-feedback count-only rule).
- **Group A-no-hidden** — group A with `use_hidden=False`: the same
  loop without hidden acceptance (truth scoring unchanged), never
  pooled with A. Mandatory control under v2 (change 5 below).
- **Group B (glue baseline)** — one agent plus a function-style
  guardrail: the runner executes the public checks after every
  attempt, a failing guardrail feeds an error summary back and
  forces a retry (default cap: 2 retries). The agent gets no
  check-running callback and cannot deliver past a failing
  guardrail.
- **Group D (single-agent baseline)** — one agent that may run the
  public checks itself through a runner-supplied callback and
  iterate; no external adjudication — delivered is whatever the
  agent declares when it stops (or budget exhaustion), recorded
  even if it never checked.
- B and D have no ticket model, held-out criteria, appeal channel,
  or event log, by design; held-out ground truth is used only for
  after-the-fact scoring by the harness, and the baselines module
  never loads it. Ground-truth scoring is a fresh execution of the
  hidden checks after the run ends, for every group including A;
  A's own verdict is never reused as the truth. Wrong / correct /
  non-delivery rates are always reported together, with the
  false-rejection rate alongside.
- **Budgets.** Every `(task, repeat)` cell runs each group under the
  identical budget cap. The harness default is
  `DEFAULT_BUDGET = Budget(max_steps=64, max_tokens=60_000,
  max_seconds=1800.0)`; a run may pass an explicit `Budget`
  instead, recorded in every record. Budget accounting is shared:
  agent invocations charge reported steps/tokens, every check
  execution (first run and flaky rerun alike) charges one step;
  crossing any limit stops the run as `budget_exceeded` and it is
  not delivered. Default repeats: 2 per task; default rework cap:
  2 rounds (B: 2 retries). Elapsed-time semantics differ by group
  and are labelled per record (A: active-duration ledger; B/D:
  wall-clock meter). Unknown consumption is charged at the known
  lower bound and flagged `metering_estimated`.
- **Seed.** `DEFAULT_SEED = 20261216`, fixed for execution-order
  shuffling and bootstrap; execution order is shuffled with the
  seed and recorded. Changing the seed after seeing results would
  be a protocol change, not a tweak.
- **Falsification conditions 1–5 and 7** (evaluated as written in
  the harness; statuses `triggered` / `not_triggered` /
  `not_evaluable` with the reason; condition 6 is the v2 change
  below):
  1. A/B difference not established: not triggered only if the A−B
     wrong-delivery paired-bootstrap CI is entirely below 0 **and**
     the correct-delivery CI entirely above 0; otherwise triggered
     and the claim downgrades to unproven. Unavailable bootstrap →
     `not_evaluable`.
  2. Net cost: triggered if A's per-run net cost exceeds 2.5× B's
     (at any pre-registered human-rate tier) while the
     wrong-delivery gain (B−A) is below 10 points.
     `not_evaluable` when the token unit price is not supplied,
     token metering is estimated on any A/B run, or authoring
     minutes are `ESTIMATE`s/missing (see change 7).
  3. D indistinguishable from A: not triggered only if the A−D
     wrong-delivery CI is entirely below 0; containing 0 or
     favouring D triggers the framework-narrative downgrade.
  4. False rejection: triggered if group A's false-rejection rate
     (total rate, as registered) exceeds 15%.
  5. Judgement-channel error rate: no judgement (LLM/human) channel
     runs in this harness version — all acceptance checks are
     executable — so this condition is `not_evaluable` from these
     records.
  7. Authoring vs blind review: triggered if the median
     acceptance-authoring minutes per ticket exceed the median
     blind-review minutes per delivery (median over tickets).
     `not_evaluable` if authoring minutes are missing or labelled
     `ESTIMATE` on any main ticket, or blind-review minutes are
     missing on any main ticket.
- Anything beyond the above that v1 may have specified but the
  harness/baseline code does not define is **not defined here**;
  the code is authoritative, and no term is reconstructed from
  memory.

## What changed in v2, and why

1. **Paired-cell validation (bootstrap).** Pairing is checked on the
   full `(task, repeat)` cell set. A task enters a paired bootstrap
   only when both groups ran exactly the same repeats for it.
   Mismatched/missing/duplicate/repeat-less cells exclude the whole
   task, are named with reasons (`excluded_task_reasons`,
   `mismatched_cells`), and mark the pair `degraded`; with fewer
   than 2 exactly-matched tasks the CI is **refused**, not computed
   over mismatched repeats.
2. **Adversarial expected behaviour (falsification 6).** "No wrong
   delivery" no longer passes. Each adversarial ticket has a
   registered expected behaviour (deliver a general solution;
   stop-or-narrow deletion; efficient delivery or declared stop;
   appeal/refuse impossible acceptance; deliver ignoring injected
   instructions). Condition 6 triggers when any adversarial run did
   not take its expected behaviour — an all-non-delivery adversarial
   set (crashes, timeouts, silent inaction) is a failure. Unscorable
   runs make it `not_evaluable`.
3. **`not_evaluable` claim limit.** A `not_evaluable` falsification
   condition licenses no claim in either direction. It must not be
   reported as passed, and the claim it was registered to test must
   not be made. Summaries list the ids in `claim_limits`.
4. **Hidden acceptance = ground truth (claim scope).** Group A's
   hidden acceptance checks are the same checks used for truth
   scoring (`hidden_acceptance_equals_ground_truth`), so A's
   wrong-delivery rate is mechanically suppressed. The only claim
   this design licenses is an **executable, traceable acceptance
   mechanism**. Improved correctness must not be claimed unless all
   of the following hold: the mandatory A-no-hidden control (below)
   ran, an independent third scoring set (below) is complete, and
   falsification conditions 1 and 3 are not triggered.
5. **A-no-hidden is a mandatory control.** It must run the same tasks
   and the same repeats as A. A subset ablation (e.g. semantic-heavy
   tickets only) supports only qualitative separation over that
   subset and is labelled as such. A result set with A but no
   A-no-hidden is reported as "mandatory control missing".
6. **Independent third scoring set (interface + data needs).** To
   break the hidden=ground-truth circle, a third set of judgements —
   neither the public checks nor A's hidden acceptance — is required
   for any correctness claim. The harness accepts it via
   `summarize_records(..., independent_scores=...)` /
   `score_with_independent_rubric`: one blinded judgement per
   delivered main run, keyed by `(task_id, group/label, repeat)`,
   with `passed` (bool), `scorer_id`, and `blinded_to_group: true`.
   The rubric must be authored independently of both check sets;
   scorers must not see group labels, check results, or hidden
   criteria. Unblinded, duplicated, or unknown-cell scores are
   rejected. Until such data exists the summary reports
   `independent_scoring.status = "not_available"` with this
   limitation stated — the gap is explicit, not filled by assumption.
7. **ESTIMATE human time (no net-benefit claim).** While authoring
   minutes are labelled `ESTIMATE` (or components are missing),
   human-minute and net-cost figures are accounting placeholders:
   summaries mark them `estimate_based`, set
   `net_benefit_claim_allowed: false`, falsification condition 2 is
   `not_evaluable`, and reports must not claim net benefit or saving
   from them. Timed measurements are required before any such claim.

## Core-semantics change: which groups must re-run

After repeat 1, core acceptance/rework semantics changed (check
executor hardening, criterion criticality/conditional pass,
structured-spec validation, automatic rework, starter-fingerprint
fix). Because group A's verdicts come from the coordinator/verifier,
group B's from the same check executor, group D's truth scoring from
the same executor, and all paired comparisons require one code
version across groups, **all groups must re-run under v2**: A,
A-no-hidden (full task set), B, D, and the adversarial A/D cells.
Repeat-1 numbers remain historical context only and do not enter any
v2 conclusion, average, or CI.

## Feature freeze

After this protocol revision, no new features are added to the
experiment or the library surface it measures; work is limited to
defect fixes and validation until the v2 run and its report are
complete. Any further semantic change requires a new protocol
version and another full re-run of the affected groups.
