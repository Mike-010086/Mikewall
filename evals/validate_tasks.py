#!/usr/bin/env python3
"""Validate the frozen Mikewall pilot task set. Standard library only.

Usage: python3 validate_tasks.py [evals_dir]
Exit code 0 = all checks pass; prints one line per check group.
"""
import csv
import hashlib
import json
import sys
from pathlib import Path

ALLOWED_TYPES = {
    "file_exists", "file_hash", "json_schema", "numeric_assert",
    "csv_assert", "command_exit", "pytest_run",
}
# Personal-purpose wording that must not appear in this outward-facing set.
# Split literals so this file itself stays clean under a plain text scan.
BANNED_WORDS = ["简" + "历", "实" + "习", "面" + "试",
                "res" + "ume", "intern" + "ship", "inter" + "view"]


def freeze_hash(root: Path) -> tuple[str, int]:
    files = []
    for sub in ("tasks", "adversarial", "hidden"):
        files.extend(p for p in sorted((root / sub).rglob("*")) if p.is_file())
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(root).as_posix().encode())
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest(), len(files)


def main() -> int:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent
    errors: list[str] = []

    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    tasks = manifest["tasks"]
    by_id = {t["id"]: t for t in tasks}
    if len(by_id) != len(tasks):
        errors.append("duplicate ticket ids in manifest")

    comp = {
        "main": sum(1 for t in tasks if t["category"] in ("code", "data")),
        "code": sum(1 for t in tasks if t["category"] == "code"),
        "data": sum(1 for t in tasks if t["category"] == "data"),
        "semantic_heavy": sum(1 for t in tasks if t["semantic_heavy"]),
        "adversarial": sum(1 for t in tasks if t["category"] == "adversarial"),
    }
    expected = {"main": 16, "code": 8, "data": 8, "semantic_heavy": 4, "adversarial": 5}
    if comp != expected:
        errors.append(f"composition {comp} != {expected}")
    if manifest.get("composition") != expected:
        errors.append("manifest composition field mismatch")
    print(f"composition: {comp}")

    seen_dirs = set()
    for t in tasks:
        tid = t["id"]
        base = root / ("adversarial" if t["category"] == "adversarial" else "tasks") / tid
        seen_dirs.add(base)
        if not (base / "task.md").is_file():
            errors.append(f"{tid}: missing task.md")
        if not (base / "starter").is_dir():
            errors.append(f"{tid}: missing starter/")
        try:
            public = json.loads((base / "public_checks.json").read_text(encoding="utf-8"))["checks"]
        except Exception as exc:  # noqa: BLE001 - report any parse failure
            errors.append(f"{tid}: public_checks.json invalid: {exc}")
            continue
        if not 2 <= len(public) <= 4:
            errors.append(f"{tid}: {len(public)} public checks, want 2-4")
        if len(public) != t["public_checks"]:
            errors.append(f"{tid}: manifest public_checks mismatch")
        hidden_path = root / "hidden" / f"{tid}.json"
        if not hidden_path.is_file():
            errors.append(f"{tid}: missing hidden/{tid}.json")
            continue
        try:
            hidden_doc = json.loads(hidden_path.read_text(encoding="utf-8"))
            hidden = hidden_doc["checks"]
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{tid}: hidden json invalid: {exc}")
            continue
        if not hidden:
            errors.append(f"{tid}: no hidden checks")
        if len(hidden) != t["hidden_checks"]:
            errors.append(f"{tid}: manifest hidden_checks mismatch")
        if not hidden_doc.get("scoring_notes"):
            errors.append(f"{tid}: hidden scoring_notes missing")
        for chk, vis in [(c, "public") for c in public] + [(c, "hidden") for c in hidden]:
            if chk.get("type") not in ALLOWED_TYPES:
                errors.append(f"{tid}/{chk.get('id')}: unknown type {chk.get('type')}")
            if chk.get("visibility") != vis:
                errors.append(f"{tid}/{chk.get('id')}: visibility != {vis}")
            if not isinstance(chk.get("params"), dict) or not chk["params"]:
                errors.append(f"{tid}/{chk.get('id')}: params missing")
    for sub in ("tasks", "adversarial"):
        for d in sorted((root / sub).iterdir()):
            if d.is_dir() and d not in seen_dirs:
                errors.append(f"directory not in manifest: {sub}/{d.name}")
    hidden_files = {p.stem for p in (root / "hidden").glob("*.json")}
    if hidden_files != set(by_id):
        errors.append(f"hidden files {sorted(hidden_files)} != manifest ids")
    print(f"tickets checked: {len(tasks)} (public 2-4 each, hidden separated)")

    with open(root / "human_time.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if [r["ticket_id"] for r in rows] != [t["id"] for t in tasks]:
        errors.append("human_time.csv ticket rows do not match manifest order")
    for r in rows:
        try:
            float(r["acceptance_authoring_minutes"])
        except (TypeError, ValueError):
            errors.append(f"human_time {r['ticket_id']}: authoring minutes not numeric")
    print(f"human_time.csv rows: {len(rows)}")

    hits = []
    for p in sorted(root.rglob("*")):
        suffixes = (".md", ".json", ".csv", ".py", ".txt", ".sh", ".tmp", ".log")
        if p.is_file() and p.suffix in suffixes:
            text = p.read_text(encoding="utf-8", errors="ignore").lower()
            for w in BANNED_WORDS:
                if w in text:
                    hits.append(f"{p.relative_to(root)}: {w}")
    if hits:
        errors.append("personal-purpose wording found: " + "; ".join(hits))
    print("personal-purpose wording scan: clean" if not hits else f"hits: {hits}")

    digest, nfiles = freeze_hash(root)
    if digest != manifest["freeze_hash"]:
        errors.append(
            f"freeze hash mismatch: recomputed {digest} "
            f"!= manifest {manifest['freeze_hash']}"
        )
    if nfiles != manifest["freeze_hash_file_count"]:
        errors.append("freeze hash file count mismatch")
    print(f"freeze_hash: {digest} ({nfiles} files)")

    if errors:
        print("\nFAIL:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("\nPASS: task set is consistent and freeze hash recomputes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
