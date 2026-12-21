#!/usr/bin/env python3
"""Inspect saved workflows without executing checks, or reopen a blocked slice after a replan."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shared.progress import (  # noqa: E402
    ProgressError, check_history, git, replace_state, reproduction_verified, validate_progress,
)
from shared.snapshot import slice_snapshot  # noqa: E402

STEPS = {
    "initialize": "Validate the spec and initialize state.",
    "approve_spec": "Present the current spec for explicit approval.",
    "reproduce": "Check the baseline reproduction before any production edits.",
    "replan": "Stop and agree on a revised plan before retrying.",
    "build": "Implement the current slice test-first.",
    "guard": "Run the slice guard on the current changes.",
    "fix": "Resolve failed checks, then rerun the guard.",
    "verify": "Verify the acceptance criteria for this slice.",
    "review": "Run or complete a working-tree review with the current guard report.",
    "brief": "Render the audit brief and request commit approval.",
    "release": "Run the release gate and check rollback requirements.",
    "history": "This workflow appears in history because its branch or revision differs from the checkout.",
    "inspect": "Reconcile the saved state and checkout before continuing.",
}


def read_record(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ProgressError(f"Expected a regular {path.name} file")
    record = json.loads(path.read_bytes())
    if not isinstance(record, dict):
        raise ProgressError(f"Invalid {path.name} object")
    return record


def report_status(repo: Path, folder: Path, slice_id: str, spec: dict[str, Any]) -> dict[str, str]:
    results = {}
    current = None
    for name, prefix, flag in (
        ("guard", "slice-guard", "passed"),
        ("verification", "verification", "all_passed"),
        ("review", "review", "complete"),
    ):
        path = folder / f"{prefix}-{slice_id}.json"
        if not path.exists():
            results[name] = "missing"
            continue
        # Most new workflows have no reports to compare against a worktree snapshot.
        if current is None:
            current = slice_snapshot(repo, spec, slice_id)
        record = read_record(path)
        passed = record.get(flag) is True
        if name == "review":
            counts = record.get("counts")
            if record.get("snapshot") == current and passed and isinstance(counts, dict) and counts.get("blocking"):
                results[name] = "blocking"
                continue
            passed = passed and isinstance(counts, dict) and counts.get("blocking") == 0
        if record.get("snapshot") != current:
            results[name] = "stale"
        else:
            results[name] = "passed" if passed else "failed"
    return results


def next_step(reports: dict[str, str], changed: bool) -> str:
    if not changed:
        return "build"
    for name, step in (("guard", "guard"), ("verification", "verify"), ("review", "review")):
        if reports[name] == "blocking" or (reports[name] == "failed" and name != "review"):
            return "fix"
        if reports[name] != "passed":
            return step
    return "brief"


def inspect(repo: Path, kind: str, slug: str, args: argparse.Namespace) -> dict[str, Any]:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
        raise ProgressError("Invalid workflow slug")
    folder = repo / ".harness" / (kind + "s") / slug
    if folder.resolve() != folder or not folder.is_dir():
        raise ProgressError("Expected a local workflow directory without symlinks")
    path = folder / "state.json"
    spec_path = folder / "spec.json"
    retry = args.action == "retry"
    if not path.exists() and not retry:
        if spec_path.is_file() and not spec_path.is_symlink():
            return {"next_step": "initialize"}
        if kind == "bug" and (folder / "repro.json").is_file():
            return {"next_step": "reproduce"}
    if any(p.is_symlink() or not p.is_file() for p in (path, spec_path)):
        raise ProgressError("Expected local spec.json and state.json files")
    original, spec_bytes = path.read_bytes(), spec_path.read_bytes()
    state, spec = json.loads(original), json.loads(spec_bytes)
    validate_progress(state, spec)
    if slug != state["slug"]:
        raise ProgressError("Workflow slug does not match its directory")
    active = state["current_slice_id"]
    inventory = not retry and args.feature is None and args.bug is None
    completed_in_inventory = inventory and active is None
    head = check_history(repo, state, historical=completed_in_inventory)
    rows = state["slices"]
    entry = next((row for row in rows if row["id"] == active), None)
    result = {
        "branch": state["branch"],
        "slice": active,
        "committed": sum(row["status"] == "committed" for row in rows),
        "total": len(rows),
        "failures": sum(row.get("previous_failures", 0) + row.get("retries", 0) for row in rows),
    }
    if completed_in_inventory and (
        head != rows[-1]["commit_sha"] or git(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]
    ):
        return {**result, "next_step": "history"}
    if kind == "feature":
        if state.get("approved_spec_sha256") != hashlib.sha256(spec_bytes).hexdigest():
            result["next_step"] = "approve_spec"
    elif not reproduction_verified(folder / "repro.json", state):
        result["next_step"] = "reproduce"
    if retry:
        if not args.confirmed or not entry or args.slice != active or entry["status"] != "blocked":
            raise ProgressError("Retry requires --confirmed and --slice matching the current blocked slice")
        if "next_step" in result:
            raise ProgressError(STEPS[result["next_step"]])
        entry["previous_failures"] = entry.get("previous_failures", 0) + entry["retries"]
        entry.update(status="in_progress", retries=0, last_failure=None)
        replace_state(path, original, state)
        return {**result, "reopened": True, "next_step": "guard"}
    if "next_step" in result:
        return result
    if not entry:
        return {**result, "next_step": "release"}
    result["retries"] = entry["retries"]
    if entry["status"] == "blocked":
        return {**result, "next_step": "replan"}
    reports = report_status(repo, folder, active, spec)
    changed = git(repo, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal",
                  "--ignore-submodules=none", "--", ".", ":(exclude).harness")
    return {**result, "reports": reports, "next_step": next_step(reports, bool(changed))}


def targets(repo: Path, args: argparse.Namespace):
    for kind in ("feature", "bug"):
        if args.feature is not None or args.bug is not None:
            if getattr(args, kind) is not None:
                yield kind, getattr(args, kind)
            continue
        root = repo / ".harness" / (kind + "s")
        if root.resolve() != root or not root.is_dir():
            continue
        for folder in sorted(root.iterdir()):
            if not folder.is_symlink() and any((folder / f).is_file() for f in ("state.json", "spec.json", "repro.json")):
                yield kind, folder.name


def render(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No saved workflows."
    lines = []
    for row in rows:
        lines.append(f"## {row['kind'].title()} `{row['slug']}`")
        if "total" in row:
            lines.append(f"{row['committed']}/{row['total']} committed on `{row['branch']}`"
                         f" · {row['slice'] or 'all slices complete'} · {row['failures']} failures")
        if row.get("reports"):
            lines.append(" · ".join(f"{name} {value}" for name, value in row["reports"].items()))
        lines.append(row.get("error", STEPS[row["next_step"]]))
        lines.append("")
    return "\n".join(lines).strip()


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "retry"), nargs="?", default="status")
    parser.add_argument("--repo", default=".")
    selector = parser.add_mutually_exclusive_group()
    selector.add_argument("--feature", metavar="SLUG")
    selector.add_argument("--bug", metavar="SLUG")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--slice", help="Blocked slice ID to reopen")
    parser.add_argument("--confirmed", action="store_true", help="Only after explicit approval of a revised plan")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.action == "retry" and not (args.feature or args.bug):
        parser.error("retry requires --feature or --bug")
    if args.action == "status" and (args.slice or args.confirmed):
        parser.error("--slice and --confirmed are only for retry")
    repo = Path(args.repo).resolve()
    if not (repo / ".git").exists():
        parser.error("--repo must point to a Git working tree root")
    rows = []
    for kind, slug in targets(repo, args):
        try:
            values = inspect(repo, kind, slug, args)
        except (OSError, ValueError, RuntimeError) as exc:
            values = {"next_step": "inspect", "error": str(exc)}
        rows.append({"kind": kind, "slug": slug, **values})
    if args.format == "json":
        print(json.dumps({"schema_version": "1.0", "workflows": rows}, indent=2))
    else:
        print(render(rows))
    return 2 if any("error" in row for row in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
