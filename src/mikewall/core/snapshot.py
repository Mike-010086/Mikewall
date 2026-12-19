"""Workspace snapshots: what pre-existed vs. what a run produced.

A verifier check passing on a file does not prove the worker
produced that file — it may have been sitting in the workspace
before dispatch. Snapshotting the workspace before execution
and diffing afterwards separates the two: files created,
modified, or deleted during the execution window versus
pre-existing files left unchanged. The acceptance report carries
that diff so a reader can see which deliverables this run
actually touched.

Proof boundary, stated plainly: a diff proves *change during
the window*, not authorship. A concurrent process writing the
same workspace during the run is indistinguishable from the
worker. Unchanged pre-existing files are not proven to be the
worker's product (nor proven not to be — the worker may have
rewritten identical content). Empty directories are not
recorded, symlinks are recorded by target and never followed,
cache/VCS directories are excluded, and snapshots are capped:
past the caps the diff is marked truncated and must not be read
as complete.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "WorkspaceDiff",
    "WorkspaceSnapshot",
    "diff_snapshots",
    "snapshot_workspace",
]

_EXCLUDED_DIRS = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)
_MAX_FILES = 10_000
_MAX_FILE_BYTES = 100_000_000
_CHUNK = 1_000_000
_LIST_CAP = 200


@dataclass(frozen=True)
class WorkspaceSnapshot:
    """Content fingerprints of a workspace at one moment."""

    root: str
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    truncated: bool = False
    excluded_count: int = 0

    @property
    def file_count(self) -> int:
        return len(self.files)


@dataclass(frozen=True)
class WorkspaceDiff:
    """Created/modified/deleted/unchanged between two snapshots."""

    root: str
    created: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    unchanged: tuple[str, ...] = ()
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable summary (lists capped, counts exact)."""

        def capped(items: tuple[str, ...]) -> list[str]:
            return list(items[:_LIST_CAP])

        return {
            "present": True,
            "root": self.root,
            "created": capped(self.created),
            "modified": capped(self.modified),
            "deleted": capped(self.deleted),
            "unchanged_preexisting": capped(self.unchanged),
            "counts": {
                "created": len(self.created),
                "modified": len(self.modified),
                "deleted": len(self.deleted),
                "unchanged_preexisting": len(self.unchanged),
            },
            "lists_truncated": any(
                len(items) > _LIST_CAP
                for items in (self.created, self.modified, self.deleted, self.unchanged)
            ),
            "snapshot_truncated": self.truncated,
            "boundary": (
                "diff proves change during the execution window, not "
                "authorship; unchanged files pre-existed and are not "
                "proven to be this run's product"
            ),
        }


def _fingerprint(path: Path) -> dict[str, Any]:
    try:
        if path.is_symlink():
            target = os.readlink(path)
            return {
                "kind": "symlink",
                "sha256": hashlib.sha256(target.encode("utf-8")).hexdigest(),
                "size": len(target),
            }
        if not path.is_file():
            return {"kind": "other", "sha256": None, "size": None}
        size = path.stat().st_size
        if size > _MAX_FILE_BYTES:
            return {"kind": "file", "sha256": None, "size": size, "oversized": True}
        hasher = hashlib.sha256()
        total = 0
        with path.open("rb") as handle:
            while chunk := handle.read(_CHUNK):
                total += len(chunk)
                if total > _MAX_FILE_BYTES:
                    return {
                        "kind": "file",
                        "sha256": None,
                        "size": total,
                        "oversized": True,
                    }
                hasher.update(chunk)
        return {"kind": "file", "sha256": hasher.hexdigest(), "size": total}
    except OSError:
        return {"kind": "unreadable", "sha256": None, "size": None}


def snapshot_workspace(root: str | Path) -> WorkspaceSnapshot:
    """Fingerprint every file under ``root`` (bounded, no symlink follow).

    A missing root snapshots as empty (a worker creating it is
    then visible as created files). Cache/VCS directories are
    excluded and counted; past ``_MAX_FILES`` files the snapshot
    is marked truncated.
    """
    root_path = Path(root)
    files: dict[str, dict[str, Any]] = {}
    excluded = 0
    truncated = False
    if root_path.is_dir():
        for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
            kept = []
            for name in dirnames:
                if name in _EXCLUDED_DIRS:
                    excluded += 1
                else:
                    kept.append(name)
            dirnames[:] = sorted(kept)
            for name in sorted(filenames):
                path = Path(dirpath) / name
                relative = path.relative_to(root_path).as_posix()
                if len(files) >= _MAX_FILES:
                    truncated = True
                    continue
                files[relative] = _fingerprint(path)
            # Symlinked directories appear in dirnames but are not
            # walked (followlinks=False still lists them); record
            # them as symlink entries instead of descending.
            for name in list(dirnames):
                path = Path(dirpath) / name
                if path.is_symlink():
                    dirnames.remove(name)
                    relative = path.relative_to(root_path).as_posix()
                    if len(files) < _MAX_FILES:
                        files[relative] = _fingerprint(path)
                    else:
                        truncated = True
    return WorkspaceSnapshot(
        root=str(root_path),
        files=files,
        truncated=truncated,
        excluded_count=excluded,
    )


def diff_snapshots(
    before: WorkspaceSnapshot, after: WorkspaceSnapshot
) -> WorkspaceDiff:
    """Diff two snapshots of (presumably) the same workspace."""
    created = tuple(sorted(set(after.files) - set(before.files)))
    deleted = tuple(sorted(set(before.files) - set(after.files)))
    modified = tuple(
        sorted(
            name
            for name in set(before.files) & set(after.files)
            if before.files[name] != after.files[name]
        )
    )
    unchanged = tuple(
        sorted(
            name
            for name in set(before.files) & set(after.files)
            if before.files[name] == after.files[name]
        )
    )
    return WorkspaceDiff(
        root=after.root,
        created=created,
        modified=modified,
        deleted=deleted,
        unchanged=unchanged,
        truncated=before.truncated or after.truncated,
    )
