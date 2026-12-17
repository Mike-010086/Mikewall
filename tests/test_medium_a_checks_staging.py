"""Medium-severity regressions A: checks + staging (2026-12-17 reports).

Covers M1 (hardlink escape in checks), M2 (staging default
excludes + marker leakage), M3 (promote setuid), M8 (vacuous
initial-checklist forms), M12 (pattern ReDoS / deep nesting /
contains type) and B-14 (command timeout judged retrospectively,
output cap on fast flood). Items already fixed before this ticket
(M8 contains/file_exists/json_schema/csv forms, M12, B-14 flood)
are pinned here so they cannot regress silently.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from mikewall.core.checks import CheckStatus, run_check
from mikewall.core.staging import (
    MARKER_FILENAME,
    StagingError,
    build_manifest,
    discard,
    manifest_from_dict,
    promote,
    stage_workspace,
)
from mikewall.core.ticket import AcceptanceCriterion


def criterion(check_type: str, params: dict) -> AcceptanceCriterion:
    return AcceptanceCriterion(f"{check_type} check", check_type=check_type, params=params)


def status(crit: AcceptanceCriterion, root: Path, output: str = "") -> CheckStatus:
    return run_check(crit, root, output).status


# --- M1: hardlinked files are refused by every file check ------------------


def test_m1_hardlink_to_outside_refused_by_all_file_checks(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("topsecret", encoding="utf-8")
    os.link(outside / "secret.txt", workspace / "hard.txt")
    (outside / "data.json").write_text('{"v": 42}', encoding="utf-8")
    os.link(outside / "data.json", workspace / "hard.json")
    (outside / "d.csv").write_text("a\n1\n", encoding="utf-8")
    os.link(outside / "d.csv", workspace / "hard.csv")
    digest = hashlib.sha256(b"topsecret").hexdigest()

    cases = [
        criterion("file_exists", {"path": "hard.txt"}),
        criterion("file_hash", {"path": "hard.txt", "sha256": digest}),
        criterion("json_schema", {"path": "hard.json", "schema": {"type": "object"}}),
        criterion(
            "numeric_assert",
            {"path": "hard.json", "pointer": "v", "op": "eq", "expected": 42},
        ),
        criterion("csv_assert", {"path": "hard.csv", "min_rows": 1}),
        criterion("pytest_run", {"path": "hard.txt"}),
    ]
    for crit in cases:
        result = run_check(crit, workspace, "")
        assert result.status is CheckStatus.UNVERIFIABLE, crit.check_type
        assert "hardlink" in result.evidence


def test_m1_plain_file_and_directory_still_pass(tmp_path: Path) -> None:
    (tmp_path / "plain.txt").write_text("hi", encoding="utf-8")
    (tmp_path / "subdir").mkdir()
    (tmp_path / "subdir" / "nested.txt").write_text("hi", encoding="utf-8")
    assert status(criterion("file_exists", {"path": "plain.txt"}), tmp_path) is CheckStatus.PASS
    # Directories normally have st_nlink > 1; they are not refused.
    assert (
        status(criterion("file_exists", {"path": "subdir", "kind": "dir"}), tmp_path)
        is CheckStatus.PASS
    )


# --- M2: default excludes + minimal marker ----------------------------------


def test_m2_default_excludes_secret_credential_token_names(tmp_path: Path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    excluded = [
        "secrets.yaml",
        "config/secrets.yml",
        "my-credentials.json",
        "token.txt",
        "api_token.py",
        "passwords.txt",
        "prod.env",
        "evals/hidden/answers.py",
    ]
    for rel in excluded:
        path = source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("material", encoding="utf-8")
    for rel in ("keep.py", "keyboard.py", "hidden_test.py"):
        (source / rel).write_text("normal", encoding="utf-8")

    staged = stage_workspace(source, tmp_path / "staging-root")
    for rel in excluded:
        assert not (staged.path / rel).exists(), rel
    for rel in ("keep.py", "keyboard.py", "hidden_test.py"):
        assert (staged.path / rel).is_file(), rel
    # The operator-side record still names what was left out.
    assert "secrets.yaml" in staged.excluded


def test_m2_marker_leaks_neither_source_nor_excluded(tmp_path: Path) -> None:
    source = tmp_path / "src"
    (source / "evals" / "hidden").mkdir(parents=True)
    (source / "evals" / "hidden" / "answers.py").write_text("ans", encoding="utf-8")
    (source / "secrets.yaml").write_text("s", encoding="utf-8")
    (source / "keep.py").write_text("x", encoding="utf-8")

    staged = stage_workspace(source, tmp_path / "staging-root")
    marker_text = (staged.path / MARKER_FILENAME).read_text(encoding="utf-8")
    marker = json.loads(marker_text)
    assert set(marker) == {"kind", "version", "staging_id", "created_at"}
    assert str(source) not in marker_text
    assert "hidden" not in marker_text
    assert "secrets.yaml" not in marker_text

    # Promote and discard still work off the minimal marker.
    manifest = staged.manifest()
    result = promote(staged, tmp_path / "target", confirm=True, expected_manifest=manifest)
    assert result.files_written == ("keep.py",)
    discard(staged)
    assert not staged.path.exists()


def test_m2_legacy_marker_with_source_still_accepted(tmp_path: Path) -> None:
    # Markers written before minimization carried source/excluded;
    # discard/promote must keep accepting them (extra fields ignored).
    forged = tmp_path / "legacy"
    forged.mkdir()
    (forged / "data.txt").write_text("data", encoding="utf-8")
    (forged / MARKER_FILENAME).write_text(
        json.dumps(
            {
                "kind": "mikewall-staging",
                "version": 1,
                "staging_id": "legacy-id",
                "source": "/somewhere",
                "created_at": "2026-01-01T00:00:00+00:00",
                "excluded": ["evals/hidden"],
            }
        ),
        encoding="utf-8",
    )
    discard(forged)
    assert not forged.exists()


# --- M3: special permission bits never land ---------------------------------


@pytest.mark.parametrize("mode", [0o4755, 0o2755, 0o1755, 0o7777])
def test_m3_stage_manifest_promote_strip_special_bits(tmp_path: Path, mode: int) -> None:
    source = tmp_path / "src"
    source.mkdir()
    script = source / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(script, mode)

    staged = stage_workspace(source, tmp_path / "staging-root")
    assert stat.S_IMODE((staged.path / "run.sh").lstat().st_mode) == mode & 0o777

    # Even if special bits are planted in the staged tree afterwards,
    # the manifest records permission bits only and promote strips.
    os.chmod(staged.path / "run.sh", mode)
    manifest = build_manifest(staged.path)
    assert manifest["run.sh"].mode == mode & 0o777
    promote(staged, tmp_path / "target", confirm=True, expected_manifest=manifest)
    assert stat.S_IMODE((tmp_path / "target" / "run.sh").lstat().st_mode) == mode & 0o777


def test_m3_manifest_from_dict_rejects_special_bits() -> None:
    entry = {"sha256": "0" * 64, "size": 0, "mode": 0o4755}
    with pytest.raises(StagingError, match="special bits"):
        manifest_from_dict({"a.txt": entry})


def test_m3_existing_setuid_target_is_conflict_not_identical(tmp_path: Path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    (source / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(source / "run.sh", 0o755)
    staged = stage_workspace(source, tmp_path / "staging-root")
    manifest = staged.manifest()

    target = tmp_path / "target"
    target.mkdir()
    (target / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(target / "run.sh", 0o4755)
    # Same content but setuid: not "identical" — refuse by default,
    # and overwrite lands stripped.
    with pytest.raises(StagingError, match="differs"):
        promote(staged, target, confirm=True, expected_manifest=manifest)
    promote(
        staged, target, confirm=True, expected_manifest=manifest, on_conflict="overwrite"
    )
    assert stat.S_IMODE((target / "run.sh").lstat().st_mode) == 0o755


# --- M8: vacuous forms fail closed ------------------------------------------


def test_m8_vacuous_forms_are_unverifiable(tmp_path: Path) -> None:
    (tmp_path / "x.json").write_text('{"a": 1}', encoding="utf-8")
    (tmp_path / "x.csv").write_text("a\n", encoding="utf-8")
    cases = [
        criterion("file_exists", {"path": "."}),
        criterion("json_schema", {"path": "x.json", "schema": {}}),
        criterion("csv_assert", {"path": "x.csv", "min_rows": 0}),
        criterion("command_exit", {"command": ["true"]}),
        criterion("command_exit", {"command": ["/bin/true", "anything"]}),
        criterion("command_exit", {"command": ["false"], "expected_exit": 1}),
    ]
    for crit in cases:
        assert status(crit, tmp_path) is CheckStatus.UNVERIFIABLE, crit.params


def test_m8_empty_or_nonstring_contains_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="non-empty"):
        AcceptanceCriterion("d", contains="")
    with pytest.raises(ValueError, match="non-empty"):
        AcceptanceCriterion("d", contains=123)  # type: ignore[arg-type]
    # Even bypassing construction, run_check fails closed.
    crit = AcceptanceCriterion("d", contains="x")
    object.__setattr__(crit, "contains", "")
    assert status(crit, tmp_path, "anything") is CheckStatus.UNVERIFIABLE


def test_m8_noop_command_with_mismatched_expectation_honestly_fails(
    tmp_path: Path,
) -> None:
    crit = criterion("command_exit", {"command": ["true"], "expected_exit": 1})
    assert status(crit, tmp_path) is CheckStatus.FAIL


def test_m8_numeric_literal_is_operator_attestation_not_worker_evidence(
    tmp_path: Path,
) -> None:
    # Documented exception (see checks module docstring): a literal
    # value compares an operator-supplied constant, and the appeal
    # wrong-oracle flow relies on it. Pinned so the semantics change
    # is a deliberate decision, not an accident.
    crit = criterion("numeric_assert", {"value": 7, "op": "between", "expected": [5, 9]})
    assert status(crit, tmp_path) is CheckStatus.PASS


# --- M12: ReDoS / deep nesting / type confusion -----------------------------


def test_m12_pattern_redos_is_bounded_unverifiable(tmp_path: Path) -> None:
    (tmp_path / "s.json").write_text(json.dumps("a" * 40 + "!"), encoding="utf-8")
    crit = criterion(
        "json_schema",
        {"path": "s.json", "schema": {"type": "string", "pattern": "^(a+)+$"}},
    )
    started = time.monotonic()
    result = run_check(crit, tmp_path, "")
    assert result.status is CheckStatus.UNVERIFIABLE
    assert time.monotonic() - started < 10


def test_m12_overlong_pattern_and_deep_schema_unverifiable(tmp_path: Path) -> None:
    (tmp_path / "x.json").write_text('{"a": 1}', encoding="utf-8")
    long_pattern = criterion(
        "json_schema", {"path": "x.json", "schema": {"pattern": "a" * 2000}}
    )
    assert status(long_pattern, tmp_path) is CheckStatus.UNVERIFIABLE

    deep: dict = {}
    cursor = deep
    for _ in range(3000):
        cursor["properties"] = {"a": {}}
        cursor = cursor["properties"]["a"]
    # Construction rejects it; bypassing construction, run_check
    # still returns UNVERIFIABLE instead of raising RecursionError.
    with pytest.raises(ValueError, match="too deeply"):
        criterion("json_schema", {"path": "x.json", "schema": deep})
    crit = criterion("json_schema", {"path": "x.json", "schema": {"type": "object"}})
    object.__setattr__(crit, "params", {"path": "x.json", "schema": deep})
    assert status(crit, tmp_path) is CheckStatus.UNVERIFIABLE


# --- B-14: timeout retrospective + fast-flood cap ---------------------------


def test_b14_timeout_judged_retrospectively_after_exit(tmp_path: Path) -> None:
    # Finishes inside one 50ms poll interval but past the deadline:
    # still a timeout, not a pass.
    crit = criterion(
        "command_exit",
        {"command": ["sh", "-c", "sleep 0.03"], "timeout_seconds": 0.001},
    )
    assert status(crit, tmp_path) is CheckStatus.UNVERIFIABLE
    # The same command inside a generous timeout passes.
    crit = criterion(
        "command_exit",
        {"command": ["sh", "-c", "sleep 0.03"], "timeout_seconds": 5},
    )
    assert status(crit, tmp_path) is CheckStatus.PASS


def test_b14_fast_output_flood_over_cap_unverifiable(tmp_path: Path) -> None:
    crit = criterion(
        "command_exit",
        {"command": [sys.executable, "-c", "import sys; sys.stdout.write('x' * 6_000_000)"]},
    )
    assert status(crit, tmp_path) is CheckStatus.UNVERIFIABLE
