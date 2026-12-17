"""Workspace-copy staging: work in a copy, promote after verification.

The isolated tier of Mikewall's threat model, at workspace-copy
level: the worker runs in a staged copy of the workspace from which
hidden material (``evals/hidden/`` and anything else matching the
exclude patterns) never enters, and its output reaches the real
workspace only through an explicit, manifest-checked
:func:`promote` after verification passes.

Claim boundary, stated plainly: this is **copy-level isolation
only**. It keeps hidden files out of the worker's working tree, so
relative-path reads and directory listings cannot find them. It
does **not** stop a same-user process that probes by absolute path,
does not use containers or a separate OS user, and does not defend
against a worker that rewrites the staging marker or manifest —
promote's manifest check compares against the manifest the
*verifier* captured, which must be kept outside the staged tree.
Anything stronger needs OS-level isolation this module does not
pretend to provide.

Fail-closed rules:

- Symlinks are never copied and never followed — in-tree or
  pointing out, they are skipped at stage time (and recorded), and
  a symlink found in the staged tree at promote time refuses the
  promote, since staging never creates one.
- Promote requires explicit ``confirm=True`` *and* the expected
  manifest captured at verification time; any mismatch (changed,
  added, or removed file) refuses before anything is written.
- Existing target files that differ are conflicts and refuse the
  whole promote by default; overwriting needs ``on_conflict=
  "overwrite"``.
- Discard deletes only directories carrying a structurally
  complete staging marker; anything else is refused. The marker is
  a guard against pointing discard at the wrong directory by
  mistake, **not** proof of ownership: any same-user process can
  forge one (see :func:`discard`).
- Hardlinked files (``st_nlink > 1``) never enter the copy and are
  refused in a manifest: their content may be a hidden file linked
  under a harmless name, which is exactly what the copy must not
  contain.
- The marker inside the copy carries only kind/version/id/time —
  never the source path, the exclude patterns, or what was left
  out, so it does not tell the worker where hidden material lives
  (that record stays on the operator-side ``StagedWorkspace``).
- Setuid/setgid/sticky bits never land: staging and promote strip
  them, and a manifest records permission bits only (``0o777``).
- Timing precondition: stage/promote guarantees ("what was
  verified is what lands") hold only while the worker is stopped
  and no concurrent writer mutates the source, staged, or target
  tree. Against a live writer there is an unavoidable
  time-of-check/time-of-use gap this module does not close.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import stat
import tempfile
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mikewall.errors import MikewallError

__all__ = [
    "DEFAULT_EXCLUDE_PATTERNS",
    "MARKER_FILENAME",
    "ManifestEntry",
    "PromoteResult",
    "StagedWorkspace",
    "StagingError",
    "build_manifest",
    "discard",
    "manifest_from_dict",
    "manifest_to_dict",
    "promote",
    "stage_workspace",
    "verify_manifest",
]

MARKER_FILENAME = ".mikewall-staging.json"
_MARKER_KIND = "mikewall-staging"

# Matched case-insensitively against every path component name
# and against the relative POSIX path — component-level matching,
# so "hidden" excludes any file or directory with exactly that
# name at any depth (likewise ".hidden", "Hidden", "HIDDEN"),
# while "hidden_test.py", "keyboard.py" and "monkey.txt" are kept.
# The secret-file patterns (.env*, *.env, *.pem, *.key, id_*,
# *secret*, *credential*, *token*, *password*, *passwd*, *.p12)
# are deliberately aggressive substring matches: "secrets.yaml",
# "my-credentials.json" and "api_token.py" are exactly the common
# namings a prefix-only list leaks. A credential file has no
# business in a worker's copy, and a false positive (a
# "tokenizer.py", a "secret_handling.py" module, an "id_*.py"
# helper) costs one excluded file, recorded in
# StagedWorkspace.excluded. Pass exclude=... to stage_workspace to
# replace this list. Naming is still not a content guarantee:
# "env.txt" or "hidden2/answers.txt" match nothing here ("*env*"
# would exclude every environment module, "*hidden*" every
# hidden_test.py) — rename such material or pass exclude=.
DEFAULT_EXCLUDE_PATTERNS: tuple[str, ...] = (
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "node_modules",
    ".DS_Store",
    "hidden",
    ".hidden",
    "*.pyc",
    ".env*",
    "*.env",
    "*.pem",
    "*.key",
    "id_*",
    "*secret*",
    "*credential*",
    "*token*",
    "*password*",
    "*passwd*",
    "*.p12",
)


class StagingError(MikewallError, RuntimeError):
    """Staging/promote/discard refused; nothing was changed."""


@dataclass(frozen=True)
class ManifestEntry:
    """One file's fingerprint: content hash, size, permission bits."""

    sha256: str
    size: int
    mode: int  # permission bits only (stat.S_IMODE & 0o777; no setuid/setgid/sticky)

    def to_dict(self) -> dict[str, Any]:
        return {"sha256": self.sha256, "size": self.size, "mode": self.mode}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ManifestEntry:
        # Every malformed shape raises StagingError, never a bare
        # KeyError/TypeError/ValueError leaking to the caller.
        if not isinstance(data, Mapping):
            raise StagingError(f"manifest entry is not an object: {data!r}")
        missing = [key for key in ("sha256", "size", "mode") if key not in data]
        if missing:
            raise StagingError(f"manifest entry missing keys: {', '.join(missing)}")
        sha256, size, mode = data["sha256"], data["size"], data["mode"]
        if (
            not isinstance(sha256, str)
            or len(sha256) != 64
            or any(c not in "0123456789abcdef" for c in sha256)
        ):
            raise StagingError(f"manifest entry has invalid sha256: {sha256!r}")
        for name, value in (("size", size), ("mode", mode)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise StagingError(f"manifest entry {name} is not an integer: {value!r}")
        if size < 0:
            raise StagingError(f"manifest entry size is negative: {size}")
        if not 0 <= mode <= 0o777:
            # Special bits (setuid/setgid/sticky) are never recorded
            # or landed; a manifest carrying them is refused rather
            # than silently normalized.
            raise StagingError(
                f"manifest entry mode out of range or carries special bits: {mode!r}"
            )
        return cls(sha256=sha256, size=size, mode=mode)


# Relative POSIX path -> entry. Directories are not entries; empty
# directories are recreated on promote but carry no content claim.
Manifest = dict[str, ManifestEntry]


@dataclass(frozen=True)
class StagedWorkspace:
    """A staged copy created by :func:`stage_workspace`."""

    path: Path
    source: Path
    staging_id: str
    excluded: tuple[str, ...]  # relative paths left out of the copy
    skipped_symlinks: tuple[str, ...]
    skipped_special: tuple[str, ...]  # fifos, sockets, devices
    skipped_hardlinks: tuple[str, ...] = ()  # st_nlink > 1, never copied

    def manifest(self) -> Manifest:
        """Fingerprint the copy now (e.g. right after verification)."""
        return build_manifest(self.path)


@dataclass(frozen=True)
class PromoteResult:
    target: Path
    files_written: tuple[str, ...]
    manifest: Manifest


def _is_excluded(rel_posix: str, patterns: Iterable[str]) -> bool:
    # Case-insensitive on every platform: "Hidden", "HIDDEN" and
    # ".Hidden" are the same hidden material as "hidden", and a
    # case-sensitive check would leak them on a case-insensitive
    # filesystem (or a case-variant rename).
    lowered = rel_posix.lower()
    parts = lowered.split("/")
    for pattern in patterns:
        lowered_pattern = pattern.lower()
        if fnmatch.fnmatchcase(lowered, lowered_pattern):
            return True
        if any(fnmatch.fnmatchcase(part, lowered_pattern) for part in parts):
            return True
    return False


def _resolved(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def stage_workspace(
    source: str | Path,
    staging_root: str | Path,
    *,
    exclude: Iterable[str] | None = None,
) -> StagedWorkspace:
    """Copy ``source`` into a fresh directory under ``staging_root``.

    Excluded paths (default :data:`DEFAULT_EXCLUDE_PATTERNS`) and
    symlinks/special files never enter the copy; what was left out
    is recorded on the returned object only — the marker inside
    the copy carries no source path, patterns, or excluded names,
    so it does not point the worker at the hidden material.
    Hardlinked files (``st_nlink > 1``) are likewise skipped and
    recorded in ``skipped_hardlinks``: their content may be a
    hidden file linked under a harmless name, and copying it would
    smuggle hidden material into the worker's tree. The source
    tree is only read. Refuses when source and staging root
    overlap, since copying a tree into itself (or staging from
    inside the staging area) cannot produce a clean copy.

    Precondition: no concurrent writer mutates the source tree
    while staging runs. A file changed mid-copy can land in the
    copy in a state no single source snapshot ever had; this
    module does not snapshot or lock the source.
    """
    source_path = Path(source)
    root_path = Path(staging_root)
    if not source_path.is_dir() or source_path.is_symlink():
        raise StagingError(f"source is not a real directory: {source_path}")
    source_real = _resolved(source_path)
    root_real = _resolved(root_path)
    if _within(root_real, source_real) or _within(source_real, root_real):
        raise StagingError(
            f"source {source_real} and staging root {root_real} overlap; refusing to stage"
        )
    patterns = tuple(DEFAULT_EXCLUDE_PATTERNS if exclude is None else exclude)

    root_path.mkdir(parents=True, exist_ok=True)
    staging_id = uuid.uuid4().hex
    staged_path = root_path / f"staging-{staging_id[:12]}"
    if staged_path.exists() or staged_path.is_symlink():
        raise StagingError(f"staging path already exists: {staged_path}")
    staged_path.mkdir(parents=True)

    excluded: list[str] = []
    skipped_symlinks: list[str] = []
    skipped_special: list[str] = []
    skipped_hardlinks: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(source_path, followlinks=False):
            current = Path(dirpath)
            rel_dir = current.relative_to(source_path)
            kept_dirs: list[str] = []
            for name in sorted(dirnames):
                rel = (rel_dir / name).as_posix()
                entry = current / name
                if _is_excluded(rel, patterns):
                    excluded.append(rel)
                elif entry.is_symlink():
                    skipped_symlinks.append(rel)
                else:
                    kept_dirs.append(name)
                    (staged_path / rel).mkdir(parents=True, exist_ok=True)
            dirnames[:] = kept_dirs
            for name in sorted(filenames):
                rel = (rel_dir / name).as_posix()
                entry = current / name
                if _is_excluded(rel, patterns):
                    excluded.append(rel)
                elif entry.is_symlink():
                    skipped_symlinks.append(rel)
                elif not entry.is_file():
                    skipped_special.append(rel)
                elif entry.lstat().st_nlink > 1:
                    skipped_hardlinks.append(rel)
                else:
                    destination = staged_path / rel
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(entry, destination)
                    # Permission bits only: setuid/setgid/sticky
                    # never enter the worker's copy.
                    os.chmod(
                        destination,
                        stat.S_IMODE(entry.lstat().st_mode) & 0o777,
                    )
        # Minimal marker: identity only. The source path, exclude
        # patterns and skipped/excluded names stay on the
        # operator-side StagedWorkspace — inside the copy they
        # would leak where hidden material lives and give an
        # absolute-path probe its target.
        marker = {
            "kind": _MARKER_KIND,
            "version": 1,
            "staging_id": staging_id,
            "created_at": datetime.now(UTC).isoformat(),
        }
        (staged_path / MARKER_FILENAME).write_text(
            json.dumps(marker, indent=2, sort_keys=True), encoding="utf-8"
        )
    except BaseException:
        shutil.rmtree(staged_path, ignore_errors=True)
        raise
    return StagedWorkspace(
        path=staged_path,
        source=source_real,
        staging_id=staging_id,
        excluded=tuple(excluded),
        skipped_symlinks=tuple(skipped_symlinks),
        skipped_special=tuple(skipped_special),
        skipped_hardlinks=tuple(skipped_hardlinks),
    )


def _read_marker(path: Path) -> dict[str, Any]:
    """Marker contents, or StagingError if ``path`` is not ours."""
    if path.is_symlink() or not path.is_dir():
        raise StagingError(f"not a staging directory: {path}")
    marker_path = path / MARKER_FILENAME
    if marker_path.is_symlink() or not marker_path.is_file():
        raise StagingError(f"no staging marker in {path}; refusing to treat it as staging")
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StagingError(f"unreadable staging marker in {path}: {exc}") from exc
    if not isinstance(marker, dict) or marker.get("kind") != _MARKER_KIND:
        raise StagingError(f"staging marker in {path} is not a Mikewall staging marker")
    # Structural completeness: a marker missing its identity fields
    # is not treated as ours. This stops accidents and half-written
    # markers; it does not stop a same-user process forging a
    # complete marker (see discard's docstring).
    staging_id = marker.get("staging_id")
    if not isinstance(staging_id, str) or not staging_id:
        raise StagingError(f"staging marker in {path} has no staging_id; refusing")
    if marker.get("version") != 1:
        raise StagingError(f"staging marker in {path} has unsupported version; refusing")
    if not isinstance(marker.get("created_at"), str) or not marker["created_at"]:
        raise StagingError(f"staging marker in {path} has no created_at; refusing")
    # No source/excluded fields are required or read: current
    # markers do not carry them (they would leak the hidden tree's
    # location to the worker); older markers that still have them
    # are accepted and the extra fields ignored.
    return marker


def _walk_files(root: Path) -> tuple[list[str], list[str]]:
    """(relative file paths, relative symlink paths) under ``root``.

    The marker file is excluded. Symlinks are reported, never
    followed, so a symlink planted in the tree cannot smuggle
    outside content into a manifest or a promote.
    """
    files: list[str] = []
    symlinks: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames):
            rel = (current / name).relative_to(root).as_posix()
            if (current / name).is_symlink():
                symlinks.append(rel)
            else:
                kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            rel = (current / name).relative_to(root).as_posix()
            if rel == MARKER_FILENAME:
                continue
            if (current / name).is_symlink():
                symlinks.append(rel)
            else:
                files.append(rel)
    return files, symlinks


def build_manifest(root: str | Path) -> Manifest:
    """Fingerprint every regular file under ``root`` (marker excluded).

    Raises :class:`StagingError` if the tree contains symlinks,
    special files, or hardlinked files (``st_nlink > 1`` — content
    possibly linked in from outside the tree under a harmless
    name): a manifest must describe exactly what promote would
    write, and none of those are ever promoted.
    """
    root_path = Path(root)
    if not root_path.is_dir():
        raise StagingError(f"not a directory: {root_path}")
    files, symlinks = _walk_files(root_path)
    if symlinks:
        raise StagingError(
            f"symlinks present under {root_path} ({', '.join(symlinks)}); "
            "refusing to manifest a tree staging never creates"
        )
    manifest: Manifest = {}
    for rel in files:
        entry_path = root_path / rel
        info = entry_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise StagingError(f"special file under {root_path}: {rel}")
        if info.st_nlink > 1:
            raise StagingError(
                f"hardlinked file under {root_path}: {rel} "
                f"(st_nlink={info.st_nlink}); refusing to manifest "
                "content that may be linked in from outside the tree"
            )
        digest = hashlib.sha256()
        with entry_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        manifest[rel] = ManifestEntry(
            sha256=digest.hexdigest(),
            size=info.st_size,
            # Permission bits only: special bits are stripped on
            # promote, so the manifest must not claim them either.
            mode=stat.S_IMODE(info.st_mode) & 0o777,
        )
    return manifest


def verify_manifest(root: str | Path, expected: Manifest) -> list[str]:
    """Problems between ``root`` and ``expected``; empty means match."""
    try:
        actual = build_manifest(root)
    except StagingError as exc:
        return [str(exc)]
    problems: list[str] = []
    for rel in sorted(set(expected) | set(actual)):
        if rel not in actual:
            problems.append(f"missing: {rel}")
        elif rel not in expected:
            problems.append(f"unexpected: {rel}")
        elif actual[rel] != expected[rel]:
            problems.append(f"changed: {rel}")
    return problems


def manifest_to_dict(manifest: Manifest) -> dict[str, Any]:
    return {rel: entry.to_dict() for rel, entry in sorted(manifest.items())}


def manifest_from_dict(data: Mapping[str, Any]) -> Manifest:
    """Parse a manifest dict; any malformed shape is a StagingError."""
    if not isinstance(data, Mapping):
        raise StagingError(f"manifest is not an object: {data!r}")
    manifest: Manifest = {}
    for rel, entry in data.items():
        if not isinstance(rel, str):
            raise StagingError(f"unsafe path in manifest: {rel!r}")
        _validate_rel_path(rel)
        manifest[rel] = ManifestEntry.from_dict(entry)
    return manifest


def _validate_rel_path(rel: str) -> None:
    # Check raw components: Path() normalizes "./a" and "a//b"
    # away, which would hide exactly the shapes being refused.
    components = rel.split("/")
    if (
        not rel
        or Path(rel).is_absolute()
        or any(component in ("", ".", "..") for component in components)
        or "\\" in rel
        or rel == MARKER_FILENAME
    ):
        raise StagingError(f"unsafe path in manifest: {rel!r}")


def promote(
    staged: StagedWorkspace | str | Path,
    target: str | Path,
    *,
    confirm: bool = False,
    expected_manifest: Manifest,
    on_conflict: str = "refuse",
) -> PromoteResult:
    """Apply a verified staged copy onto ``target``.

    Call this only after verification of the staged tree passes.
    ``confirm=True`` and ``expected_manifest`` (captured from the
    staged tree at verification time, kept outside it) are both
    required: promote re-fingerprints the tree and refuses on any
    mismatch, so what was verified is exactly what lands.

    Semantics and boundaries:

    - Files are written per-file atomically (temp file in the
      destination directory + ``os.replace``), preserving
      permission bits; setuid/setgid/sticky bits are stripped and
      never land in the target.
    - A target file that already exists with different content is a
      conflict: ``on_conflict="refuse"`` (default) aborts the whole
      promote before writing anything; ``"overwrite"`` replaces it.
      Identical files are left alone either way.
    - Deletions are not propagated: removing a file in staging does
      not remove it from the target. Excluded/hidden material in
      the target is never touched.
    - All validation (manifest, conflicts, path escapes, symlinked
      destination parents — including parents of recreated empty
      directories, which carry no manifest entries) happens before
      the first write. If a write still fails mid-promote,
      overwritten files are restored from backups and created files
      removed (best-effort rollback; a process crash mid-promote
      can leave a partial result — no journal is kept; empty
      directories created before a failure may remain).
    - Precondition: the worker has stopped and no concurrent writer
      mutates the staged or target tree during promote. The
      manifest check and the writes are not atomic against a live
      writer (time-of-check/time-of-use): "what was verified is
      what lands" is guaranteed only under that precondition.
    """
    if confirm is not True:
        raise StagingError("promote requires explicit confirm=True after verification")
    if on_conflict not in ("refuse", "overwrite"):
        raise StagingError(f"unknown on_conflict policy: {on_conflict!r}")
    staged_path = staged.path if isinstance(staged, StagedWorkspace) else Path(staged)
    _read_marker(staged_path)
    target_path = Path(target)
    staged_real = _resolved(staged_path)
    target_real = _resolved(target_path)
    if _within(target_real, staged_real) or _within(staged_real, target_real):
        raise StagingError(
            f"target {target_real} and staging {staged_real} overlap; refusing to promote"
        )
    for rel in expected_manifest:
        _validate_rel_path(rel)
    problems = verify_manifest(staged_path, expected_manifest)
    if problems:
        raise StagingError(
            "staged tree does not match the verified manifest "
            f"({'; '.join(problems)}); refusing to promote unverified content"
        )

    # Preflight: classify every destination before writing anything.
    writes: list[str] = []
    for rel, entry in sorted(expected_manifest.items()):
        destination = target_path / rel
        _check_destination_parents(target_path, destination)
        if destination.is_symlink():
            raise StagingError(f"destination is a symlink: {destination}; refusing")
        if destination.is_dir():
            raise StagingError(f"destination is a directory: {destination}; refusing")
        if destination.exists():
            current = _fingerprint(destination)
            if current == entry:
                continue
            if on_conflict == "refuse":
                raise StagingError(
                    f"target file differs and on_conflict='refuse': {rel}; "
                    "nothing was written"
                )
        writes.append(rel)

    # Preflight recreated directories too, before any write: an
    # empty staged directory has no manifest entry, so the file
    # preflight above never checks its destination — without this,
    # a symlinked parent inside target would redirect the mkdir
    # (and only the mkdir) outside the target.
    staged_dirs: list[Path] = []
    for dirpath, dirnames, _ in os.walk(staged_path, followlinks=False):
        for name in sorted(dirnames):
            rel = (Path(dirpath) / name).relative_to(staged_path)
            if (Path(dirpath) / name).is_symlink():
                raise StagingError(f"symlink in staged tree: {rel}; refusing")
            _check_destination_dir(target_path, rel)
            staged_dirs.append(rel)

    target_path.mkdir(parents=True, exist_ok=True)
    # Recreate (possibly empty) directories from the staged tree.
    for rel in staged_dirs:
        (target_path / rel).mkdir(parents=True, exist_ok=True)

    backups: dict[str, Path] = {}
    created: list[Path] = []
    backup_dir = Path(tempfile.mkdtemp(prefix="mikewall-promote-backup-"))
    try:
        for rel in writes:
            destination = target_path / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                backup = backup_dir / rel
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(destination, backup)
                os.chmod(backup, stat.S_IMODE(destination.lstat().st_mode) & 0o777)
                backups[rel] = backup
            else:
                created.append(destination)
            _atomic_copy(staged_path / rel, destination)
    except BaseException:
        for rel, backup in backups.items():
            _atomic_copy(backup, target_path / rel)
        for path in created:
            path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(backup_dir, ignore_errors=True)
    return PromoteResult(
        target=target_path, files_written=tuple(writes), manifest=dict(expected_manifest)
    )


def _fingerprint(path: Path) -> ManifestEntry:
    # Deliberately unmasked: an existing target file carrying
    # special bits must compare unequal to the (masked) manifest
    # entry, so promote treats it as a conflict / overwrites it
    # stripped instead of leaving setuid in place as "identical".
    info = path.lstat()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return ManifestEntry(sha256=digest, size=info.st_size, mode=stat.S_IMODE(info.st_mode))


def _check_destination_components(target: Path, parts: tuple[str, ...]) -> None:
    current = target
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise StagingError(
                f"destination parent {current} is a symlink; refusing to write through it"
            )
        if current.exists() and not current.is_dir():
            raise StagingError(f"destination parent {current} is not a directory; refusing")


def _check_destination_parents(target: Path, destination: Path) -> None:
    """No symlinked parent may redirect a write outside ``target``.

    Only components between ``target`` and the destination are
    checked; ``target`` itself may legitimately be reached through
    a symlink (e.g. /tmp on some systems), but a symlinked
    subdirectory inside it could point a write anywhere.
    """
    _check_destination_components(target, destination.parent.relative_to(target).parts)


def _check_destination_dir(target: Path, rel_dir: Path) -> None:
    """Same check for a directory being recreated, itself included."""
    _check_destination_components(target, rel_dir.parts)


def _atomic_copy(source: Path, destination: Path) -> None:
    fd, temp_name = tempfile.mkstemp(
        dir=destination.parent, prefix=".mikewall-promote-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as handle:
            shutil.copyfileobj(handle, out)
        # Permission bits only: a staged setuid/setgid/sticky file
        # lands as a plain file, never with special bits.
        os.chmod(temp_name, stat.S_IMODE(source.lstat().st_mode) & 0o777)
        os.replace(temp_name, destination)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def discard(staged: StagedWorkspace | str | Path) -> None:
    """Delete a staged copy.

    Honest claim: the marker check is a guard against discarding
    the wrong directory by mistake, **not** proof of ownership. A
    directory without a structurally complete marker (matching
    ``kind``, supported ``version``, non-empty ``staging_id`` and
    ``created_at``) — or a symlink, or a file — is
    refused, so an accidental path cannot be deleted. But any
    same-user process can forge a complete marker, so this does
    not defend against a malicious same-user actor; that needs
    OS-level isolation. The :class:`StagedWorkspace` form
    additionally requires the marker's ``staging_id`` to match the
    object; the bare-path form has no expected id to compare, so
    structural completeness is all it can check.
    """
    staged_path = staged.path if isinstance(staged, StagedWorkspace) else Path(staged)
    marker = _read_marker(staged_path)
    if isinstance(staged, StagedWorkspace) and marker.get("staging_id") != staged.staging_id:
        raise StagingError(f"marker id does not match staged workspace: {staged_path}")
    if _resolved(staged_path) == Path(_resolved(staged_path).anchor):
        raise StagingError("refusing to discard a filesystem root")
    shutil.rmtree(staged_path)
