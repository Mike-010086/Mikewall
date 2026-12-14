"""Acceptance executor v1: five check types, three states, hidden items.

Every check type must distinguish PASS (ran, expectation held),
FAIL (ran, expectation violated) and UNVERIFIABLE (could not run:
missing/unparseable input, invalid params, escaping path) — and
UNVERIFIABLE must fail the ticket closed, never pass it.
"""

import hashlib
import json
from pathlib import Path

import pytest

from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.ticket import AcceptanceCriterion, Ticket, TicketResult, Visibility
from mikewall.core.verifier import RuleBasedVerifier
from mikewall.core.worker import render_ticket_prompt


def criterion(check_type: str, params: dict, **kwargs: object) -> AcceptanceCriterion:
    return AcceptanceCriterion(
        f"{check_type} check",
        check_type=check_type,
        params=params,
        **kwargs,  # type: ignore[arg-type]
    )


def status(crit: AcceptanceCriterion, root: Path, output: str = "") -> CheckStatus:
    return run_check(crit, root, output).status


# ---------------------------------------------------------------------------
# file_exists
# ---------------------------------------------------------------------------


def test_file_exists_three_states(tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_text("hi")
    assert status(criterion("file_exists", {"path": "out.txt"}), tmp_path) is CheckStatus.PASS
    assert status(criterion("file_exists", {"path": "nope.txt"}), tmp_path) is CheckStatus.FAIL
    # Kind mismatch is an executed check that fails, not unverifiable.
    assert (
        status(criterion("file_exists", {"path": "out.txt", "kind": "dir"}), tmp_path)
        is CheckStatus.FAIL
    )
    # Invalid params cannot be executed at all.
    assert status(criterion("file_exists", {}), tmp_path) is CheckStatus.UNVERIFIABLE
    assert (
        status(criterion("file_exists", {"path": "out.txt", "kind": "symlink"}), tmp_path)
        is CheckStatus.UNVERIFIABLE
    )


# ---------------------------------------------------------------------------
# file_hash
# ---------------------------------------------------------------------------


def test_file_hash_three_states(tmp_path: Path) -> None:
    (tmp_path / "data.bin").write_bytes(b"payload")
    digest = hashlib.sha256(b"payload").hexdigest()
    good = criterion("file_hash", {"path": "data.bin", "sha256": digest})
    assert status(good, tmp_path) is CheckStatus.PASS
    wrong = criterion("file_hash", {"path": "data.bin", "sha256": "0" * 64})
    assert status(wrong, tmp_path) is CheckStatus.FAIL
    # Missing file: nothing to hash -> unverifiable, distinct from fail.
    missing = criterion("file_hash", {"path": "gone.bin", "sha256": digest})
    assert status(missing, tmp_path) is CheckStatus.UNVERIFIABLE
    malformed = criterion("file_hash", {"path": "data.bin", "sha256": "xyz"})
    assert status(malformed, tmp_path) is CheckStatus.UNVERIFIABLE


# ---------------------------------------------------------------------------
# json_schema (self-contained subset, unsupported keywords fail closed)
# ---------------------------------------------------------------------------

SCHEMA = {
    "type": "object",
    "required": ["name", "scores"],
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "scores": {"type": "array", "items": {"type": "number", "minimum": 0}},
        "level": {"enum": ["low", "high"]},
    },
}


def test_json_schema_three_states(tmp_path: Path) -> None:
    (tmp_path / "ok.json").write_text(json.dumps({"name": "a", "scores": [1, 2.5]}))
    crit = criterion("json_schema", {"path": "ok.json", "schema": SCHEMA})
    assert status(crit, tmp_path) is CheckStatus.PASS

    (tmp_path / "bad.json").write_text(json.dumps({"name": "a", "scores": [-1], "x": 1}))
    crit = criterion("json_schema", {"path": "bad.json", "schema": SCHEMA})
    result = run_check(crit, tmp_path, "")
    assert result.status is CheckStatus.FAIL
    assert "scores[0]" in result.evidence

    (tmp_path / "broken.json").write_text("{not json")
    crit = criterion("json_schema", {"path": "broken.json", "schema": SCHEMA})
    assert status(crit, tmp_path) is CheckStatus.UNVERIFIABLE
    crit = criterion("json_schema", {"path": "missing.json", "schema": SCHEMA})
    assert status(crit, tmp_path) is CheckStatus.UNVERIFIABLE


def test_json_schema_unsupported_keyword_fails_closed(tmp_path: Path) -> None:
    """A schema we only half-understand must never produce a pass."""
    (tmp_path / "doc.json").write_text(json.dumps({"email": "not-an-email"}))
    for schema in (
        {"type": "object", "properties": {"email": {"type": "string", "format": "email"}}},
        {"$ref": "#/definitions/thing"},
        {"type": "object", "additionalProperties": {"type": "string"}},
        {"type": ["string", "null"]},
    ):
        crit = criterion("json_schema", {"path": "doc.json", "schema": schema})
        assert status(crit, tmp_path) is CheckStatus.UNVERIFIABLE, schema


def test_json_schema_bool_is_not_a_number(tmp_path: Path) -> None:
    (tmp_path / "doc.json").write_text(json.dumps({"flag": True}))
    schema = {"type": "object", "properties": {"flag": {"type": "integer"}}}
    crit = criterion("json_schema", {"path": "doc.json", "schema": schema})
    assert status(crit, tmp_path) is CheckStatus.FAIL


# ---------------------------------------------------------------------------
# numeric_assert
# ---------------------------------------------------------------------------


def test_numeric_assert_three_states(tmp_path: Path) -> None:
    (tmp_path / "report.json").write_text(json.dumps({"summary": {"total": 42.0}}))
    ok = criterion(
        "numeric_assert",
        {
            "path": "report.json",
            "pointer": "summary.total",
            "op": "approx",
            "expected": 42,
            "tolerance": 0.01,
        },
    )
    assert status(ok, tmp_path) is CheckStatus.PASS
    literal = criterion("numeric_assert", {"value": 7, "op": "between", "expected": [5, 9]})
    assert status(literal, tmp_path) is CheckStatus.PASS

    wrong = criterion(
        "numeric_assert",
        {"path": "report.json", "pointer": "summary.total", "op": "gt", "expected": 100},
    )
    assert status(wrong, tmp_path) is CheckStatus.FAIL
    absent = criterion(
        "numeric_assert",
        {"path": "report.json", "pointer": "summary.missing", "op": "eq", "expected": 1},
    )
    assert status(absent, tmp_path) is CheckStatus.FAIL

    missing_file = criterion("numeric_assert", {"path": "gone.json", "op": "eq", "expected": 1})
    assert status(missing_file, tmp_path) is CheckStatus.UNVERIFIABLE
    bad_op = criterion("numeric_assert", {"value": 1, "op": "roughly", "expected": 1})
    assert status(bad_op, tmp_path) is CheckStatus.UNVERIFIABLE
    no_source = criterion("numeric_assert", {"op": "eq", "expected": 1})
    assert status(no_source, tmp_path) is CheckStatus.UNVERIFIABLE


# ---------------------------------------------------------------------------
# csv_assert
# ---------------------------------------------------------------------------


def test_csv_assert_three_states(tmp_path: Path) -> None:
    (tmp_path / "sales.csv").write_text("region,amount\nnorth,10\nsouth,30\n")
    ok = criterion(
        "csv_assert",
        {
            "path": "sales.csv",
            "columns": ["region", "amount"],
            "min_rows": 2,
            "aggregates": [
                {"column": "amount", "agg": "sum", "op": "eq", "expected": 40},
                {
                    "column": "amount",
                    "agg": "mean",
                    "op": "approx",
                    "expected": 20,
                    "tolerance": 0.001,
                },
            ],
        },
    )
    assert status(ok, tmp_path) is CheckStatus.PASS

    wrong = criterion(
        "csv_assert",
        {"path": "sales.csv", "required_columns": ["region", "profit"], "min_rows": 5},
    )
    result = run_check(wrong, tmp_path, "")
    assert result.status is CheckStatus.FAIL
    assert "profit" in result.evidence

    missing = criterion("csv_assert", {"path": "gone.csv", "min_rows": 1})
    assert status(missing, tmp_path) is CheckStatus.UNVERIFIABLE
    bad_params = criterion("csv_assert", {"path": "sales.csv", "min_rows": -1})
    assert status(bad_params, tmp_path) is CheckStatus.UNVERIFIABLE


# ---------------------------------------------------------------------------
# Path safety: checks may not escape the workspace root
# ---------------------------------------------------------------------------


def test_path_escape_is_unverifiable(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "secret.txt").write_text("outside")
    for escaping in ("../secret.txt", str(tmp_path / "secret.txt"), "sub/../../secret.txt"):
        crit = criterion("file_exists", {"path": escaping})
        result = run_check(crit, workspace, "")
        assert result.status is CheckStatus.UNVERIFIABLE, escaping
        assert "escapes" in result.evidence


def test_symlink_escape_is_unverifiable(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "secret.txt").write_text("outside")
    (workspace / "link.txt").symlink_to(tmp_path / "secret.txt")
    crit = criterion("file_exists", {"path": "link.txt"})
    assert status(crit, workspace) is CheckStatus.UNVERIFIABLE


def test_unknown_check_type_fails_closed(tmp_path: Path) -> None:
    crit = criterion("telepathy", {"path": "x"})
    assert status(crit, tmp_path) is CheckStatus.UNVERIFIABLE


# ---------------------------------------------------------------------------
# Hidden criteria: invisible to the worker, aggregated in feedback
# ---------------------------------------------------------------------------

HIDDEN_EXPECTATION = "s3cr3t-expected-value-9173"


def ticket_with_hidden(tmp_path: Path) -> Ticket:
    (tmp_path / "answer.txt").write_text("public answer")
    ticket = Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[
            AcceptanceCriterion(
                "answer file exists", check_type="file_exists", params={"path": "answer.txt"}
            ),
            AcceptanceCriterion(
                f"hidden total must equal {HIDDEN_EXPECTATION}",
                check_type="numeric_assert",
                params={"value": 1, "op": "eq", "expected": HIDDEN_EXPECTATION},
                visibility=Visibility.HIDDEN,
                id="hidden-1",
            ),
            AcceptanceCriterion(
                "second hidden check",
                check_type="file_exists",
                params={"path": "missing.txt"},
                visibility="hidden",
                id="hidden-2",
            ),
        ],
    )
    ticket.result = TicketResult(output="done")
    return ticket


def test_hidden_criteria_invisible_in_worker_prompt(tmp_path: Path) -> None:
    ticket = ticket_with_hidden(tmp_path)
    prompt = render_ticket_prompt(ticket)
    assert "answer file exists" in prompt
    assert HIDDEN_EXPECTATION not in prompt
    assert "hidden" not in prompt.lower()


def test_hidden_criteria_absent_from_public_serialization(tmp_path: Path) -> None:
    ticket = ticket_with_hidden(tmp_path)
    serialized = json.dumps(ticket.public_view())
    assert HIDDEN_EXPECTATION not in serialized
    assert "hidden-1" not in serialized
    assert len(ticket.public_view()["acceptance_criteria"]) == 1
    # Even serializing a hidden criterion directly redacts it.
    assert HIDDEN_EXPECTATION not in json.dumps(ticket.hidden_criteria[0].public_dict())


def test_hidden_feedback_is_count_only(tmp_path: Path) -> None:
    ticket = ticket_with_hidden(tmp_path)
    report = RuleBasedVerifier(workspace_root=tmp_path).verify(ticket)
    assert not report.passed  # both hidden checks fail closed
    assert report.hidden_not_passed == 2
    feedback = report.worker_feedback()
    assert "hidden checks not passed: 2" in feedback
    assert HIDDEN_EXPECTATION not in feedback
    assert "second hidden check" not in feedback
    assert "missing.txt" not in feedback
    # Public detail is still per-item.
    assert "[PASS] answer file exists" in feedback


def test_audit_summary_carries_check_id_and_evidence_hash(tmp_path: Path) -> None:
    ticket = ticket_with_hidden(tmp_path)
    report = RuleBasedVerifier(workspace_root=tmp_path).verify(ticket)
    audit = report.audit_summary()
    assert "check hidden-1" in audit
    verdict = next(v for v in report.verdicts if v.check_id == "hidden-1")
    assert verdict.evidence_hash in audit
    assert len(verdict.evidence_hash) == 64
    # Unverifiable (bad expected type) is distinct from fail, both block.
    assert verdict.status is CheckStatus.UNVERIFIABLE
    assert verdict.passed is None


def test_unverifiable_fails_ticket_closed(tmp_path: Path) -> None:
    ticket = Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[criterion("file_hash", {"path": "gone.bin", "sha256": "a" * 64})],
    )
    ticket.result = TicketResult(output="done")
    report = RuleBasedVerifier(workspace_root=tmp_path).verify(ticket)
    assert report.verdicts[0].status is CheckStatus.UNVERIFIABLE
    assert not report.passed
    assert "UNVERIFIED" in report.summary()


def test_all_structured_checks_passing_passes_ticket(tmp_path: Path) -> None:
    (tmp_path / "out.json").write_text(json.dumps({"total": 3}))
    ticket = Ticket(
        title="t",
        background="b",
        scope="s",
        goal="g",
        acceptance_criteria=[
            criterion("file_exists", {"path": "out.json"}),
            criterion(
                "numeric_assert",
                {"path": "out.json", "pointer": "total", "op": "eq", "expected": 3},
                visibility=Visibility.HIDDEN,
            ),
        ],
    )
    ticket.result = TicketResult(output="done")
    report = RuleBasedVerifier(workspace_root=tmp_path).verify(ticket)
    assert report.passed
    assert "HIDDEN" not in report.worker_feedback()


# ---------------------------------------------------------------------------
# Backward compatibility of criterion construction
# ---------------------------------------------------------------------------


def test_legacy_contains_construction_unchanged(tmp_path: Path) -> None:
    crit = AcceptanceCriterion("包含 411", contains="411")
    assert crit.visibility is Visibility.PUBLIC
    assert status(crit, tmp_path, output="结果 411") is CheckStatus.PASS
    assert status(crit, tmp_path, output="结果 410") is CheckStatus.FAIL
    bare = AcceptanceCriterion("写得通顺")
    assert status(bare, tmp_path, output="anything") is CheckStatus.UNVERIFIABLE


def test_criterion_rejects_ambiguous_or_bad_construction() -> None:
    with pytest.raises(ValueError, match="either"):
        AcceptanceCriterion("x", contains="a", check_type="file_exists", params={})
    with pytest.raises(TypeError):
        AcceptanceCriterion("x", check_type="file_exists", params="path")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AcceptanceCriterion("x", visibility="secret")  # type: ignore[arg-type]


def test_params_are_copied_at_construction(tmp_path: Path) -> None:
    params = {"path": "a.txt"}
    crit = criterion("file_exists", params)
    params["path"] = "b.txt"  # mutating the caller's dict afterwards
    (tmp_path / "a.txt").write_text("x")
    assert status(crit, tmp_path) is CheckStatus.PASS


# ---------------------------------------------------------------------------
# Fail-closed hardening: unknown params, vacuous csv, bool != number,
# nested-params freeze. A check weaker than the author wrote must
# never silently pass.
# ---------------------------------------------------------------------------


def test_unknown_params_keys_are_unverifiable(tmp_path: Path) -> None:
    (tmp_path / "out.csv").write_text("region,amount\nnorth,999\n")
    (tmp_path / "report.json").write_text(json.dumps({"total": 1}))
    (tmp_path / "out.txt").write_text("hi")
    cases = [
        # Foreign-dialect csv params: row_count/column_sums must not
        # be ignored while the remaining params pass a wrong file.
        criterion(
            "csv_assert",
            {"path": "out.csv", "columns": ["region", "amount"], "row_count": 6},
        ),
        criterion(
            "csv_assert",
            {"path": "out.csv", "column_sums": {"amount": 280.0}, "tolerance": 0.01},
        ),
        # Foreign-dialect numeric params: key without op.
        criterion(
            "numeric_assert",
            {"path": "report.json", "key": "total", "expected": 1, "tolerance": 0},
        ),
        criterion("file_exists", {"path": "out.txt", "must_be": "file"}),
        criterion("file_hash", {"path": "out.txt", "sha256": "0" * 64, "algo": "sha256"}),
        criterion("json_schema", {"path": "report.json", "schema": {}, "strict": True}),
        # Unknown key nested inside a csv aggregate spec.
        criterion(
            "csv_assert",
            {
                "path": "out.csv",
                "aggregates": [
                    {"column": "amount", "agg": "sum", "op": "eq", "expected": 999, "tol": 1}
                ],
            },
        ),
    ]
    for crit in cases:
        result = run_check(crit, tmp_path, "")
        assert result.status is CheckStatus.UNVERIFIABLE, (crit.params, result.evidence)
        assert "unknown param" in result.evidence


def test_csv_assert_without_assertions_is_unverifiable(tmp_path: Path) -> None:
    (tmp_path / "any.csv").write_text("a,b\n1,2\n")
    for params in (
        {"path": "any.csv"},
        {"path": "any.csv", "aggregates": []},
        {"path": "any.csv", "required_columns": []},
    ):
        crit = criterion("csv_assert", params)
        assert status(crit, tmp_path) is CheckStatus.UNVERIFIABLE, params


def test_json_schema_const_and_enum_distinguish_bool_from_number(tmp_path: Path) -> None:
    (tmp_path / "doc.json").write_text(json.dumps({"flag": True, "off": False, "one": 1.0}))
    for prop, schema in (
        ("flag", {"const": 1}),
        ("flag", {"enum": [1, 2]}),
        ("off", {"const": 0}),
        ("off", {"enum": [0]}),
    ):
        crit = criterion(
            "json_schema",
            {"path": "doc.json", "schema": {"type": "object", "properties": {prop: schema}}},
        )
        assert status(crit, tmp_path) is CheckStatus.FAIL, (prop, schema)
    # 1 and 1.0 are the same JSON number; true still equals true.
    for prop, schema in (("one", {"const": 1}), ("flag", {"const": True})):
        crit = criterion(
            "json_schema",
            {"path": "doc.json", "schema": {"type": "object", "properties": {prop: schema}}},
        )
        assert status(crit, tmp_path) is CheckStatus.PASS, (prop, schema)


def test_nested_params_are_deep_copied_at_construction(tmp_path: Path) -> None:
    (tmp_path / "sales.csv").write_text("region,amount\nnorth,10\n")
    aggregates = [{"column": "amount", "agg": "sum", "op": "eq", "expected": 10}]
    params = {"path": "sales.csv", "aggregates": aggregates}
    crit = criterion("csv_assert", params)
    # Mutating nested structures after construction must not move
    # the goalposts: the frozen criterion still expects sum == 10.
    aggregates[0]["expected"] = 999
    params["aggregates"].append({"column": "amount", "agg": "sum", "op": "eq", "expected": 999})
    assert status(crit, tmp_path) is CheckStatus.PASS

    schema = {"type": "object", "properties": {"total": {"const": 3}}}
    (tmp_path / "doc.json").write_text(json.dumps({"total": 3}))
    crit = criterion("json_schema", {"path": "doc.json", "schema": schema})
    schema["properties"]["total"]["const"] = 999
    assert status(crit, tmp_path) is CheckStatus.PASS
