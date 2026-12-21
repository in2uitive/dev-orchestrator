#!/usr/bin/env python3
"""Stage 6 deterministic release-readiness gate & slice handoff state updater.

Zero external dependencies (Python 3.10+ stdlib only).

Modes:
  1. Slice progression (`--mark-committed SLICE-1 --commit-sha <sha> --state state.json`):
     Records commit SHA, marks slice committed, advances current_slice_id, and prints handoff status.
  2. Stage 6 release gate (`--spec spec.json --state state.json --repo . [--rollback-plan <file>]`):
     - Verifies all slices in state.json are committed.
     - Scans feature diff (`baseline_sha..HEAD`) for high-risk surfaces:
       db_migration, api_or_schema_contract, auth_or_billing, env_or_infra.
     - Only requires a concrete rollback plan (`--rollback-plan`) when high-risk surfaces were touched.

Exit codes:
  0  Ready to release (or slice state updated cleanly)
  2  Blocked: unfinished slices, or high-risk surface touched without a valid rollback plan
  1  CLI usage or unreadable input error
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from shared.git_diff import parse_unified_diff  # noqa: E402
from shared.progress import ProgressError, check_history, replace_state, validate_managed_state  # noqa: E402
from shared.risk import detect_risk_surfaces  # noqa: E402

SCHEMA_VERSION = "1.0"


def mark_slice_committed(
    repo: Path, state_path: Path, original: bytes, state: dict[str, Any], slice_id: str, commit_sha: str
) -> dict[str, Any]:
    entries = state["slices"]
    entry = next((s for s in entries if s["id"] == slice_id), None)
    if entry is None:
        raise ProgressError(f"Unknown slice {slice_id}")
    # Repeating a successful handoff is safe. Never rewrite a recorded SHA.
    repeated = entry["status"] == "committed" and entry["commit_sha"] == commit_sha
    if not repeated and (slice_id != state["current_slice_id"] or entry["status"] == "blocked"):
        raise ProgressError("Only the current, unblocked slice can be marked committed")
    if check_history(repo, state, advancing=not repeated) != commit_sha:
        raise ProgressError("--commit-sha must be the full current HEAD commit ID")

    if not repeated:
        entry.update(status="committed", commit_sha=commit_sha, last_failure=None)
        following = next((s for s in entries if s["status"] == "pending"), None)
        if following:
            following["status"] = "in_progress"
        state["current_slice_id"] = following["id"] if following else None
        replace_state(state_path, original, state)

    next_slice_id = state["current_slice_id"]
    return {
        "schema_version": SCHEMA_VERSION,
        "slug": state["slug"],
        "committed_slice": slice_id,
        "commit_sha": commit_sha,
        "next_slice_id": next_slice_id,
        "all_slices_committed": next_slice_id is None,
        "recommended_next_step": (
            "All slices committed! Proceed to Stage 6 release_gate.py."
            if next_slice_id is None
            else f"Run /clear for a fresh context, then resume with --resume {state['slug']} ({next_slice_id})."
        ),
    }


def _git_changed_files(repo: Path, baseline_sha: str, head_ref: str = "HEAD") -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--no-renames", f"{baseline_sha}..{head_ref}", "--"],
        cwd=repo,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git diff --name-only failed: {proc.stderr.strip()}")
    return [os.fsdecode(name) for name in proc.stdout.split(b"\0") if name]


def evaluate_release(
    repo: Path,
    spec: dict[str, Any],
    state: dict[str, Any],
    *,
    rollback_plan_path: Path | None = None,
    diff_file: Path | None = None,
) -> dict[str, Any]:
    unfinished = [
        s["id"] for s in state.get("slices", []) if s.get("status") != "committed"
    ]
    errors: list[str] = []
    if unfinished:
        errors.append(f"Unfinished slices remaining: {', '.join(unfinished)}")

    head = check_history(repo, state)
    changed_files = _git_changed_files(repo, state["baseline_sha"], head)
    if diff_file is not None:
        extra, _ = parse_unified_diff(diff_file.read_text(encoding="utf-8"))
        changed_files = sorted(set(changed_files).union(extra))

    risk_surfaces = detect_risk_surfaces(changed_files)
    rollback_required = bool(risk_surfaces)
    rollback_valid = False

    if rollback_required:
        if rollback_plan_path is None or not rollback_plan_path.is_file():
            errors.append(
                f"High-risk surfaces touched ({', '.join(sorted(risk_surfaces))}); "
                "a concrete --rollback-plan file is required before release."
            )
        else:
            text = rollback_plan_path.read_text(encoding="utf-8").strip()
            if len(text) < 40:
                errors.append(
                    "Rollback plan is too brief (< 40 chars); document concrete revert steps and verification signal."
                )
            else:
                rollback_valid = True

    return {
        "schema_version": SCHEMA_VERSION,
        "slug": spec["slug"],
        "ready": len(errors) == 0,
        "unfinished_slices": unfinished,
        "changed_files_count": len(changed_files),
        "risk_surfaces": risk_surfaces,
        "rollback_required": rollback_required,
        "rollback_plan_verified": rollback_valid,
        "errors": errors,
        "guardrail_promotion_prompt": (
            "Review any retries, review findings, or surprises from this feature: "
            "propose concrete diffs to .dev-orchestrator.json, repo tests, or AGENTS.md "
            "and ask the user for approval before applying."
        ),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stage 6 risk-triggered release gate and slice progression tracker."
    )
    parser.add_argument("--state", required=True, help="Path to feature state.json")
    parser.add_argument("--spec", help="Path to spec.json (default: beside state.json)")
    parser.add_argument("--repo", help="Target repository (default: Git checkout containing state, else cwd)")
    parser.add_argument("--mark-committed", help="Slice ID to mark as committed (e.g. SLICE-1)")
    parser.add_argument("--commit-sha", help="Git commit SHA when using --mark-committed")
    parser.add_argument("--rollback-plan", help="Path to rollback plan Markdown/text file")
    parser.add_argument("--diff-file", help="Optional extra patch to include in the release risk scan")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state_path = Path(args.state)

    try:
        spec_path = Path(args.spec) if args.spec else state_path.with_name("spec.json")
        spec_bytes = spec_path.read_bytes()
        spec = json.loads(spec_bytes)
        original = state_path.read_bytes()
        state = json.loads(original)
        validate_managed_state(state_path, state, spec, spec_bytes)
        repo = Path(args.repo).resolve() if args.repo else next(
            (p for p in state_path.resolve().parents if (p / ".git").exists()), Path.cwd()
        )
        if args.mark_committed:
            if not args.commit_sha:
                raise ValueError("--commit-sha is required with --mark-committed")
            result = mark_slice_committed(repo, state_path, original, state, args.mark_committed, args.commit_sha)
            sys.stdout.write(json.dumps(result, indent=2) + "\n")
            return 0

        report = evaluate_release(
            repo,
            spec,
            state,
            rollback_plan_path=Path(args.rollback_plan) if args.rollback_plan else None,
            diff_file=Path(args.diff_file) if args.diff_file else None,
        )
    except ProgressError as exc:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "ready": False, "errors": [str(exc)]}))
        return 2
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"release_gate error: {exc}", file=sys.stderr)
        return 1

    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0 if report["ready"] else 2


if __name__ == "__main__":
    sys.exit(main())
