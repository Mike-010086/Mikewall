"""Workspace-copy staging: hidden material stays out, promote is checked.

Isolation claim under test is copy-level only: hidden files are not
in the worker's tree, so relative reads cannot find them. A
same-user process probing by absolute path is explicitly NOT
stopped (see test_absolute_path_probe_is_not_blocked) — that needs
OS-level isolation this module does not claim.
"""

from __future__ import annotations

import os
import stat

import pytest

from mikewall.core.staging import (
    MARKER_FILENAME,
    StagingError,
    build_manifest,
    discard,
    manifest_from_dict,
    manifest_to_dict,
    promote,
    stage_workspace,
    verify_manifest,
)


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "workspace"
    (src / "src").mkdir(parents=True)
    (src / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (src / "README.md").write_text("# demo\n", encoding="utf-8")
    (src / "evals" / "hidden").mkdir(parents=True)
    (src / "evals" / "hidden" / "truth.json").write_text('{"answer": 42}', encoding="utf-8")
    (src / "evals" / "public.json").write_text("{}", encoding="utf-8")
    (src / ".git").mkdir()
    (src / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (src / "src" / "__pycache__").mkdir()
    (src / "src" / "__pycache__" / "app.pyc").write_bytes(b"\x00\x01")
    return src


def stage(source, tmp_path, **kwargs):
    return stage_workspace(source, tmp_path / "staging-root", **kwargs)


# --- staging / isolation ---------------------------------------------------


def test_hidden_and_vcs_material_never_enters_copy(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    assert (staged.path / "src" / "app.py").is_file()
    assert (staged.path / "evals" / "public.json").is_file()
    assert not (staged.path / "evals" / "hidden").exists()
    assert not (staged.path / ".git").exists()
    assert not (staged.path / "src" / "__pycache__").exists()
    assert "evals/hidden" in staged.excluded
    assert ".git" in staged.excluded
    # Relative-path read from inside the copy cannot reach the truth.
    with pytest.raises(FileNotFoundError):
        (staged.path / "evals" / "hidden" / "truth.json").read_text(encoding="utf-8")
    # Nothing anywhere in the copy carries the hidden content.
    for path in staged.path.rglob("*"):
        if path.is_file() and path.name != MARKER_FILENAME:
            assert "answer" not in path.read_text(encoding="utf-8", errors="ignore")


def test_absolute_path_probe_is_not_blocked_documented_boundary(source, tmp_path) -> None:
    # Honest boundary: same-user absolute-path probing still works.
    # The copy removes hidden material from the tree; it is not a
    # sandbox. If this ever starts failing, the claim got stronger
    # and the docs should say so.
    staged = stage(source, tmp_path)
    assert staged.path != source
    assert (source / "evals" / "hidden" / "truth.json").is_file()


def test_source_tree_is_not_modified(source, tmp_path) -> None:
    before = build_manifest(source)
    staged = stage(source, tmp_path)
    (staged.path / "src" / "app.py").write_text("changed\n", encoding="utf-8")
    assert build_manifest(source) == before


def test_exclude_patterns_are_parameterized(source, tmp_path) -> None:
    staged = stage(source, tmp_path, exclude=("README.md",))
    assert not (staged.path / "README.md").exists()
    # Replacing the defaults is the caller's explicit choice.
    assert (staged.path / "evals" / "hidden" / "truth.json").is_file()


def test_symlinks_never_copied_or_followed(source, tmp_path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret", encoding="utf-8")
    os.symlink(outside, source / "link-out.txt")
    os.symlink(source / "README.md", source / "link-in.md")
    os.symlink(tmp_path, source / "link-dir")
    staged = stage(source, tmp_path)
    assert not (staged.path / "link-out.txt").exists()
    assert not (staged.path / "link-in.md").exists()
    assert not (staged.path / "link-dir").exists()
    assert set(staged.skipped_symlinks) == {"link-out.txt", "link-in.md", "link-dir"}


def test_overlapping_source_and_staging_root_refused(source, tmp_path) -> None:
    with pytest.raises(StagingError, match="overlap"):
        stage_workspace(source, source / "inside")
    with pytest.raises(StagingError, match="overlap"):
        stage_workspace(source, tmp_path)  # source lives under tmp_path
    with pytest.raises(StagingError, match="not a real directory"):
        stage_workspace(tmp_path / "missing", tmp_path / "root")


def test_mode_bits_preserved_in_copy(source, tmp_path) -> None:
    script = source / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    staged = stage(source, tmp_path)
    assert stat.S_IMODE((staged.path / "run.sh").lstat().st_mode) == 0o755


# --- manifest ----------------------------------------------------------------


def test_manifest_round_trip_and_verify(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    manifest = staged.manifest()
    assert set(manifest) == {"README.md", "evals/public.json", "src/app.py"}
    assert MARKER_FILENAME not in manifest
    assert manifest_from_dict(manifest_to_dict(manifest)) == manifest
    assert verify_manifest(staged.path, manifest) == []
    (staged.path / "src" / "app.py").write_text("tampered\n", encoding="utf-8")
    (staged.path / "extra.txt").write_text("new", encoding="utf-8")
    problems = verify_manifest(staged.path, manifest)
    assert "changed: src/app.py" in problems
    assert "unexpected: extra.txt" in problems


def test_manifest_rejects_symlink_planted_after_staging(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    os.symlink("/etc/passwd", staged.path / "planted")
    with pytest.raises(StagingError, match="symlinks present"):
        build_manifest(staged.path)


def test_manifest_from_dict_rejects_escaping_paths() -> None:
    entry = {"sha256": "0" * 64, "size": 0, "mode": 0o644}
    for bad in ("../escape.txt", "/abs.txt", MARKER_FILENAME):
        with pytest.raises(StagingError, match="unsafe path"):
            manifest_from_dict({bad: entry})


# --- promote -----------------------------------------------------------------


def test_promote_happy_path_writes_verified_files(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    (staged.path / "src" / "app.py").write_text("print('v2')\n", encoding="utf-8")
    (staged.path / "new.txt").write_text("new\n", encoding="utf-8")
    manifest = staged.manifest()  # captured at verification time
    target = tmp_path / "target"
    result = promote(staged, target, confirm=True, expected_manifest=manifest)
    assert set(result.files_written) == {"README.md", "evals/public.json", "new.txt", "src/app.py"}
    assert (target / "src" / "app.py").read_text(encoding="utf-8") == "print('v2')\n"
    assert not (target / MARKER_FILENAME).exists()
    assert not (target / "evals" / "hidden").exists()


def test_promote_requires_explicit_confirm(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    with pytest.raises(StagingError, match="confirm=True"):
        promote(staged, tmp_path / "target", expected_manifest=staged.manifest())


def test_promote_refuses_tampering_after_verification(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    manifest = staged.manifest()
    (staged.path / "src" / "app.py").write_text("sneaky\n", encoding="utf-8")
    target = tmp_path / "target"
    with pytest.raises(StagingError, match="does not match the verified manifest"):
        promote(staged, target, confirm=True, expected_manifest=manifest)
    assert not target.exists()  # nothing written


def test_promote_refuses_symlink_escape(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    manifest = staged.manifest()
    os.symlink(tmp_path, staged.path / "escape")
    with pytest.raises(StagingError, match="does not match"):
        promote(staged, tmp_path / "target", confirm=True, expected_manifest=manifest)


def test_promote_conflict_refused_by_default_and_overwrite_opt_in(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    target = tmp_path / "target"
    (target / "src").mkdir(parents=True)
    (target / "src" / "app.py").write_text("someone else's work\n", encoding="utf-8")
    (target / "evals" / "hidden").mkdir(parents=True)
    (target / "evals" / "hidden" / "truth.json").write_text("{}", encoding="utf-8")
    manifest = staged.manifest()
    with pytest.raises(StagingError, match="on_conflict='refuse'"):
        promote(staged, target, confirm=True, expected_manifest=manifest)
    # Refusal is all-or-nothing: no other file landed either.
    assert not (target / "README.md").exists()

    result = promote(
        staged, target, confirm=True, expected_manifest=manifest, on_conflict="overwrite"
    )
    assert "src/app.py" in result.files_written
    assert (target / "src" / "app.py").read_text(encoding="utf-8") == "print('hi')\n"
    # Hidden material in the target is never touched by promote.
    assert (target / "evals" / "hidden" / "truth.json").is_file()


def test_promote_identical_files_are_not_conflicts(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    target = tmp_path / "target"
    promote(staged, target, confirm=True, expected_manifest=staged.manifest())
    again = promote(staged, target, confirm=True, expected_manifest=staged.manifest())
    assert again.files_written == ()


def test_promote_refuses_symlinked_destination_parent(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    os.symlink(tmp_path / "elsewhere", target / "src")
    with pytest.raises(StagingError, match="is a symlink"):
        promote(staged, target, confirm=True, expected_manifest=staged.manifest())


def test_promote_refuses_non_staging_and_overlap(source, tmp_path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.txt").write_text("a", encoding="utf-8")
    with pytest.raises(StagingError, match="no staging marker"):
        promote(plain, tmp_path / "target", confirm=True, expected_manifest=build_manifest(plain))
    staged = stage(source, tmp_path)
    with pytest.raises(StagingError, match="overlap"):
        promote(
            staged, staged.path / "inside", confirm=True, expected_manifest=staged.manifest()
        )


def test_promote_back_to_source_keeps_hidden(source, tmp_path) -> None:
    # The real flow: worker edits the copy, verified output lands
    # back in the original workspace, hidden truth untouched.
    staged = stage(source, tmp_path)
    (staged.path / "src" / "app.py").write_text("print('v2')\n", encoding="utf-8")
    promote(
        staged,
        source,
        confirm=True,
        expected_manifest=staged.manifest(),
        on_conflict="overwrite",
    )
    assert (source / "src" / "app.py").read_text(encoding="utf-8") == "print('v2')\n"
    assert (source / "evals" / "hidden" / "truth.json").is_file()


def test_promote_write_failure_rolls_back(source, tmp_path, monkeypatch) -> None:
    import mikewall.core.staging as staging_module

    staged = stage(source, tmp_path)
    (staged.path / "src" / "app.py").write_text("print('v2')\n", encoding="utf-8")
    target = tmp_path / "target"
    (target / "src").mkdir(parents=True)
    (target / "src" / "app.py").write_text("original\n", encoding="utf-8")

    real_copy = staging_module._atomic_copy
    calls = {"n": 0}

    def flaky_copy(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full (simulated)")
        return real_copy(src, dst)

    monkeypatch.setattr(staging_module, "_atomic_copy", flaky_copy)
    with pytest.raises(OSError, match="disk full"):
        promote(
            staged,
            target,
            confirm=True,
            expected_manifest=staged.manifest(),
            on_conflict="overwrite",
        )
    # Overwritten file restored, created file removed: no half-state.
    assert (target / "src" / "app.py").read_text(encoding="utf-8") == "original\n"
    assert not (target / "README.md").exists()


# --- discard -----------------------------------------------------------------


def test_discard_only_deletes_own_staging(source, tmp_path) -> None:
    staged = stage(source, tmp_path)
    discard(staged)
    assert not staged.path.exists()

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "keep.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(StagingError, match="no staging marker"):
        discard(plain)
    assert (plain / "keep.txt").is_file()
    with pytest.raises(StagingError):
        discard(source)
    assert source.is_dir()


# --- T4: secret-file defaults, symlink empty dirs, marker honesty --------


def test_default_excludes_secret_files_and_hidden_variants(source, tmp_path) -> None:
    secret_files = [
        ".env", ".env.local", "cert.pem", "server.key", "id_rsa",
        "id_ed25519.pub", "id_custom", "credentials.json", "cert.p12",
        "sub/.env.production", "sub/deploy.pem",
    ]
    (source / "sub").mkdir()
    for rel in secret_files:
        (source / rel).write_text("secret-material", encoding="utf-8")
    for rel in ("Hidden/truth.json", "HIDDEN/truth.json",
                ".hidden/secret.txt", "sub/.hidden/deep.txt",
                "sub/Hidden/deep.txt"):
        path = source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("hidden-material", encoding="utf-8")
    # Component-level matching: substring lookalikes are kept.
    for rel in ("keyboard.py", "monkey.txt", "hidden_test.py"):
        (source / rel).write_text("normal", encoding="utf-8")

    staged = stage(source, tmp_path)
    for rel in secret_files:
        assert not (staged.path / rel).exists(), rel
    for rel in ("Hidden", "HIDDEN", ".hidden", "sub/.hidden", "sub/Hidden"):
        assert not (staged.path / rel).exists(), rel
    for rel in ("keyboard.py", "monkey.txt", "hidden_test.py"):
        assert (staged.path / rel).is_file(), rel
    for path in staged.path.rglob("*"):
        if path.is_file() and path.name != MARKER_FILENAME:
            content = path.read_text(encoding="utf-8", errors="ignore")
            assert "secret-material" not in content
            assert "hidden-material" not in content


def test_promote_empty_dir_under_symlinked_parent_refused_zero_writes(
    source, tmp_path
) -> None:
    staged = stage(source, tmp_path)
    # Empty directory: no manifest entry, so only the directory
    # preflight can catch a symlinked destination parent.
    (staged.path / "a" / "b").mkdir(parents=True)
    manifest = staged.manifest()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    os.symlink(outside, target / "a")
    with pytest.raises(StagingError, match="is a symlink"):
        promote(staged, target, confirm=True, expected_manifest=manifest)
    # Zero writes: nothing created through the symlink, and no
    # manifest file landed in the target either.
    assert not (outside / "b").exists()
    assert list(outside.iterdir()) == []
    assert not (target / "README.md").exists()


def test_discard_refuses_incomplete_marker(source, tmp_path) -> None:
    import json

    for index, marker in enumerate((
        {"kind": "mikewall-staging"},
        {"kind": "mikewall-staging", "version": 1, "staging_id": "",
         "source": "/x", "created_at": "t"},
        {"kind": "mikewall-staging", "version": 99, "staging_id": "abc",
         "source": "/x", "created_at": "t"},
        {"kind": "other", "version": 1, "staging_id": "abc",
         "source": "/x", "created_at": "t"},
    )):
        plain = tmp_path / f"plain-{index}"
        plain.mkdir()
        (plain / "keep.txt").write_text("keep", encoding="utf-8")
        (plain / MARKER_FILENAME).write_text(json.dumps(marker), encoding="utf-8")
        with pytest.raises(StagingError):
            discard(plain)
        assert (plain / "keep.txt").is_file()


def test_discard_forged_complete_marker_is_not_ownership_proof(tmp_path) -> None:
    # Documented boundary: the marker guards against accidents, not
    # against a same-user process forging a complete marker. If
    # this starts failing, the claim got stronger — update docs.
    import json

    forged = tmp_path / "forged"
    forged.mkdir()
    (forged / "data.txt").write_text("data", encoding="utf-8")
    (forged / MARKER_FILENAME).write_text(
        json.dumps({
            "kind": "mikewall-staging", "version": 1,
            "staging_id": "forged-id", "source": "/somewhere",
            "created_at": "2026-01-01T00:00:00+00:00",
        }),
        encoding="utf-8",
    )
    discard(forged)
    assert not forged.exists()


def test_discard_staged_workspace_id_mismatch_refused(source, tmp_path) -> None:
    import json

    staged = stage(source, tmp_path)
    marker_path = staged.path / MARKER_FILENAME
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    marker["staging_id"] = "someone-elses-id"
    marker_path.write_text(json.dumps(marker), encoding="utf-8")
    with pytest.raises(StagingError, match="does not match"):
        discard(staged)
    assert staged.path.exists()


def test_hardlinked_file_skipped_at_stage_and_refused_in_manifest(
    source, tmp_path
) -> None:
    # A harmless name hardlinked to hidden content must not enter
    # the copy; that is the leak the nlink check exists to stop.
    os.link(source / "evals" / "hidden" / "truth.json", source / "notes.txt")
    staged = stage(source, tmp_path)
    assert not (staged.path / "notes.txt").exists()
    assert staged.skipped_hardlinks == ("notes.txt",)
    for path in staged.path.rglob("*"):
        if path.is_file() and path.name != MARKER_FILENAME:
            assert "answer" not in path.read_text(encoding="utf-8", errors="ignore")

    # A hardlink planted in the staged tree after staging refuses
    # manifest/promote instead of landing outside content.
    os.link(source / "README.md", staged.path / "planted.txt")
    with pytest.raises(StagingError, match="hardlinked"):
        build_manifest(staged.path)


def test_manifest_from_dict_malformed_shapes_raise_staging_error() -> None:
    good = {"sha256": "0" * 64, "size": 0, "mode": 0o644}
    bad_payloads = [
        "not-a-dict",
        {"a.txt": "not-a-dict"},
        {"a.txt": {"size": 0, "mode": 0o644}},  # missing sha256
        {"a.txt": {**good, "sha256": "xyz"}},
        {"a.txt": {**good, "sha256": "0" * 63}},
        {"a.txt": {**good, "size": "0"}},
        {"a.txt": {**good, "size": -1}},
        {"a.txt": {**good, "mode": True}},
        {"a.txt": {**good, "mode": 0o10000}},
        {123: good},
        {"a//b.txt": good},
        {"a\\b.txt": good},
        {"./a.txt": good},
    ]
    for payload in bad_payloads:
        with pytest.raises(StagingError):
            manifest_from_dict(payload)
    assert manifest_from_dict({"a.txt": good})["a.txt"].size == 0
