#!/usr/bin/env python3
"""Stage 1 deterministic bug-reproduction lock & spec emitter for Meta-System #3 (fix-bug).

Zero external dependencies (Python 3.10+ stdlib only).
Exit codes: 0 repro verified, 2 repro gate blocked, 1 CLI/IO error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from shared import git_diff as shared_diff  # noqa: E402
from shared.risk import detect_risk_surfaces  # noqa: E402

SCHEMA_VERSION = "1.0"
SMALL_TIER_MAX_DIFF_LINES = 500
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _valid_iso_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _head_sha(repo: Path) -> str:
    proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise ValueError("target repo must be an initialized git repository with at least one commit")
    return proc.stdout.strip()


def _working_changes(repo: Path) -> tuple[list[str], list[str]]:
    """Return (test_files, non_test_files) modified or untracked in the working tree."""
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=none"],
        cwd=repo, capture_output=True, check=False,
    )
    if proc.returncode != 0:
        raise ValueError(f"git status failed: {os.fsdecode(proc.stderr).strip()}")
    tests, non_tests = set(), set()
    # NUL-delimited porcelain preserves quoted names and emits both paths of a rename.
    entries = iter(os.fsdecode(proc.stdout).split("\0"))
    for entry in entries:
        if not entry:
            continue
        paths = [entry[3:]]
        if any(code in entry[:2] for code in "RC"):
            paths.append(next(entries))
        for path in paths:
            # Exclude untracked build output and caches, never tracked edits.
            if entry[:2] != "??" or not shared_diff.ignore_reason(path):
                (tests if shared_diff.is_test_file(path) else non_tests).add(path)
    return sorted(tests), sorted(non_tests)


def _repro_tests(repo: Path, report: dict[str, Any], explicit: list[str]) -> list[str]:
    """Select named reproduction files without widening scope to all dirty tests."""
    command = report["command"]
    if explicit and not command:
        raise ValueError("--repro-test requires --repro-cmd")
    if not command:
        return []

    candidates = {
        path for path in report["changed_test_files"]
        if (repo / path).is_file() and not (repo / path).is_symlink()
    }
    if explicit:
        selected = {Path(p).as_posix() for p in explicit}
        if not selected <= candidates:
            raise ValueError("--repro-test must name a changed test file relative to --repo")
        return sorted(selected)

    # Match direct paths (including pytest node IDs) and Python dotted test selectors.
    args = shlex.split(command)
    named = {repo / arg.split("::", 1)[0] for arg in args}
    selected = set()
    for path in candidates:
        if repo / path in named:
            selected.add(path)
        elif path.endswith(".py"):
            module = path[:-3].replace("/", ".")
            if any(arg == module or arg.startswith(module + ".") for arg in args):
                selected.add(path)
    return sorted(selected)


def _run_repro_command(
    repo: Path, cmd: str, expected_failure_regex: str | None, timeout_seconds: int
) -> tuple[int, str, list[str]]:
    try:
        pattern = re.compile(expected_failure_regex, re.MULTILINE) if expected_failure_regex else None
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(f"invalid --expected-failure-regex: {exc}") from exc
    try:
        proc = subprocess.run(
            shlex.split(cmd), cwd=repo, capture_output=True, text=True, timeout=timeout_seconds, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc), [f"repro command failed to execute: {exc}"]

    combined = (proc.stdout + "\n" + proc.stderr).strip()
    snippet = "\n".join(combined.splitlines()[-25:]) if combined else "(no output)"
    errors: list[str] = []
    if proc.returncode == 0:
        errors.append("repro command exited 0 on baseline; bug must fail before editing production code")
    elif proc.returncode == 127:
        errors.append("repro command exited 127 (command not found); verify the test command is executable")
    elif pattern and not pattern.search(combined):
        errors.append(f"repro failure output did not match --expected-failure-regex /{expected_failure_regex}/")
    return proc.returncode, snippet, errors


def _validate_runtime_repro(record: Any, repo: Path) -> tuple[str, str | None, list[str]]:
    if not isinstance(record, dict):
        return "", None, ["runtime_repro JSON must be an object with proof and recorded_at"]
    proof, recorded_at, artifact_path = record.get("proof"), record.get("recorded_at"), record.get("artifact_path")
    errors: list[str] = []
    if not isinstance(proof, str) or len(proof.strip()) < 15:
        errors.append("runtime_repro 'proof' must be a concrete failure description/log (>= 15 chars)")
    if not _valid_iso_timestamp(recorded_at):
        errors.append("runtime_repro requires a valid ISO-8601 'recorded_at' timestamp")
    if artifact_path:
        p = Path(str(artifact_path))
        if not (p if p.is_absolute() else (repo / p)).exists():
            errors.append(f"cited artifact_path does not exist: {artifact_path}")
    return (proof.strip() if isinstance(proof, str) else ""), (str(artifact_path) if artifact_path else None), errors


def evaluate_repro(
    repo: Path,
    *,
    repro_cmd: str | None = None,
    expected_failure_regex: str | None = None,
    runtime_repro: Any = None,
    runtime_repro_missing: bool = False,
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Verify baseline test-only diff and failing reproduction before unlocking production edits."""
    sha = _head_sha(repo)
    test_files, non_test_files = _working_changes(repo)
    errors = (
        [f"production/non-test files already modified before repro lock: {', '.join(non_test_files)}"]
        if non_test_files
        else []
    )
    mode, exit_code, proof, artifact_path = "command", None, "", None
    if repro_cmd and repro_cmd.strip():
        if not non_test_files:
            exit_code, proof, cmd_errors = _run_repro_command(
                repo, repro_cmd.strip(), expected_failure_regex, timeout_seconds
            )
            errors.extend(cmd_errors)
            _, non_test_files = _working_changes(repo)
            if non_test_files:
                errors.append(f"production/non-test files changed during repro: {', '.join(non_test_files)}")
            if _head_sha(repo) != sha:
                errors.append("HEAD changed during repro. Rerun on the original baseline.")
    elif runtime_repro_missing:
        mode = "runtime_evidence"
        errors.append("cited --runtime-repro file does not exist")
    elif runtime_repro is not None:
        mode = "runtime_evidence"
        proof, artifact_path, rt_errors = _validate_runtime_repro(runtime_repro, repo)
        errors.extend(rt_errors)
    else:
        errors.append("supply --repro-cmd or --runtime-repro to prove the bug reproduces")

    return {
        "schema_version": SCHEMA_VERSION, "repro_verified": len(errors) == 0, "mode": mode,
        "baseline_sha": sha, "recorded_at": _now_iso(), "changed_test_files": test_files,
        "non_test_files": non_test_files, "command": repro_cmd.strip() if repro_cmd else None,
        "exit_code": exit_code, "artifact_path": artifact_path, "proof": proof, "errors": errors,
    }


def _build_bug_acs(slug: str, tier: str, repro_cmd: str, regression_cmd: str) -> list[dict[str, Any]]:
    # spec_gate.py requires at least one edge_case/invariant AC on standard tier
    ac1_kind = "edge_case" if (tier == "standard" and not regression_cmd) else "happy_path"
    if repro_cmd:
        ac1: dict[str, Any] = {
            "id": "AC-1", "kind": ac1_kind, "verification_type": "command",
            "statement": f"Bug reproduction command passes (exit 0) for '{slug}' without raising the baseline failure.",
            "verify_command": repro_cmd,
        }
    else:
        ac1 = {
            "id": "AC-1", "kind": ac1_kind, "verification_type": "runtime_evidence",
            "statement": f"Runtime reproduction scenario for '{slug}' succeeds with timestamped post-fix evidence.",
            "evidence_prompt": "Re-run the original runtime reproduction steps and record the passing output.",
        }
    acs = [ac1]
    if regression_cmd:
        acs.append({
            "id": "AC-2", "kind": "invariant", "verification_type": "command",
            "statement": "Existing repository regression test suite continues to pass with zero regressions.",
            "verify_command": regression_cmd,
        })
    return acs


def _validate_spec_inputs(
    slug: str, allowed_paths: list[str], max_diff_lines: int, max_files: int, *, repo: Path, test_only: bool,
) -> list[str]:
    if not slug or not SLUG_RE.match(slug):
        raise ValueError("invalid --slug: must match ^[a-z0-9][a-z0-9-]*$")
    if not all(shared_diff.is_repo_relative_path(p) for p in allowed_paths):
        raise ValueError("--allowed-path must name a file or directory relative to --repo")
    # Preserve a trailing slash for directory-based risk rules (e.g. routes/).
    clean_paths = list(dict.fromkeys(
        Path(p).as_posix() + ("/" if p.endswith("/") else "") for p in allowed_paths
    ))
    if test_only:
        # Directory prefixes and symlink aliases could extend a fix beyond the named tests.
        for path in clean_paths:
            target = repo / path
            if (path.endswith("/") or not shared_diff.is_test_file(path)
                    or not target.is_file() or target.resolve() != target):
                raise ValueError(f"--test-only requires individual test files for --allowed-path: {path}")
    elif all(shared_diff.is_test_scope(p) for p in clean_paths):
        raise ValueError("--emit-spec requires a non-test --allowed-path unless using --test-only")
    if not (20 <= max_diff_lines <= 1000):
        raise ValueError("--max-diff-lines must be between 20 and 1000")
    if not (1 <= max_files <= 25):
        raise ValueError("--max-files must be between 1 and 25")
    return clean_paths


def build_bug_spec(
    *, slug: str, allowed_paths: list[str], title: str | None = None, problem: str | None = None,
    repro_cmd: str | None = None, regression_cmd: str | None = None,
    max_diff_lines: int = 200, max_files: int = 6, test_only: bool = False, repo: Path = Path("."),
) -> dict[str, Any]:
    """Build a spec_gate-valid single-slice spec.json for downstream fix-bug gates."""
    clean_paths = _validate_spec_inputs(slug, allowed_paths, max_diff_lines, max_files,
                                        repo=repo.resolve(), test_only=test_only)
    clean_repro, clean_reg = (repro_cmd or "").strip(), (regression_cmd or "").strip()
    tier = "standard" if (detect_risk_surfaces(clean_paths) or max_diff_lines > SMALL_TIER_MAX_DIFF_LINES) else "small"
    acs = _build_bug_acs(slug, tier, clean_repro, clean_reg)
    return {
        "schema_version": SCHEMA_VERSION, "slug": slug, "tier": tier,
        "title": (title or "").strip() or f"Fix bug: {slug}",
        "scope": {
            "problem": (problem or "").strip() or f"Verified bug reproduction for '{slug}' fails on baseline.",
            "non_goals": ["Unrelated refactors outside the bug's minimal blast radius"],
            "simplest_viable_approach": f"Apply the smallest targeted fix inside {', '.join(clean_paths)}.",
            "existing_files_to_reuse": clean_paths,
            "seams": [clean_repro] if clean_repro else clean_paths,
        },
        "acceptance_criteria": acs,
        "slices": [{
            "id": "SLICE-1", "title": f"Minimal root-cause fix for {slug}",
            "ac_ids": [a["id"] for a in acs], "allowed_paths": clean_paths,
            "max_diff_lines": max_diff_lines, "max_files": max_files,
        }],
    }


def _load_runtime_repro(path_str: str | None) -> tuple[Any, bool]:
    if not path_str:
        return None, False
    p = Path(path_str)
    return (None, True) if not p.exists() else (json.loads(p.read_text(encoding="utf-8")), False)


def _write_json(path_str: str | None, payload: dict[str, Any]) -> None:
    if not path_str:
        return
    p = Path(path_str)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Stage 1 deterministic bug-reproduction lock & spec emitter.")
    parser.add_argument("--repo", default=".", help="Target repository path (default: .)")
    parser.add_argument("--repro-cmd", help="Reproduction command expected to fail on baseline")
    parser.add_argument("--expected-failure-regex", help="Optional regex failure output must match")
    parser.add_argument("--runtime-repro", help="Optional JSON file with timestamped runtime failure proof")
    parser.add_argument("--timeout", type=int, default=120, help="Command timeout in seconds")
    parser.add_argument("--out", help="Optional path to save repro.json")
    parser.add_argument("--emit-spec", help="Optional path to emit a spec_gate-valid single-slice spec.json")
    parser.add_argument("--slug", help="Bug slug (kebab-case) used with --emit-spec")
    parser.add_argument("--title", help="Optional bug title used with --emit-spec")
    parser.add_argument("--problem", help="Optional root-cause/symptom summary used with --emit-spec")
    parser.add_argument("--allowed-path", action="append", default=[], help="Allowed fix path (repeatable)")
    parser.add_argument("--test-only", action="store_true",
                        help="Limit the emitted spec to named tests and helpers. Requires --repro-cmd and --regression-cmd.")
    parser.add_argument(
        "--repro-test", action="append", default=[],
        help="Changed test path relative to --repo for an opaque command (repeatable)",
    )
    parser.add_argument("--regression-cmd", help="Optional regression test command for AC-2 in emitted spec")
    parser.add_argument("--max-diff-lines", type=int, default=200, help="Max diff lines for emitted bug slice")
    parser.add_argument("--max-files", type=int, default=6, help="Max files for emitted bug slice")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.test_only and (
            not args.emit_spec or args.runtime_repro
            or not (args.repro_cmd or "").strip() or not (args.regression_cmd or "").strip()
        ):
            raise ValueError("--test-only requires --emit-spec, --repro-cmd and --regression-cmd without --runtime-repro")
        runtime_repro, missing_rt = _load_runtime_repro(args.runtime_repro)
        repo = Path(args.repo).resolve()
        report = evaluate_repro(
            repo, repro_cmd=args.repro_cmd,
            expected_failure_regex=args.expected_failure_regex, runtime_repro=runtime_repro,
            runtime_repro_missing=missing_rt, timeout_seconds=args.timeout,
        )
        if args.emit_spec and report["repro_verified"]:
            tests = _repro_tests(repo, report, args.repro_test)
            if args.test_only and not tests:
                raise ValueError("--test-only requires a changed test named in --repro-cmd or by --repro-test")
            spec = build_bug_spec(
                slug=args.slug or "", allowed_paths=args.allowed_path + tests, title=args.title,
                problem=args.problem, repro_cmd=args.repro_cmd, regression_cmd=args.regression_cmd,
                max_diff_lines=args.max_diff_lines, max_files=args.max_files, test_only=args.test_only, repo=repo,
            )
            _write_json(args.emit_spec, spec)
            report["emitted_spec_path"] = args.emit_spec
    except (OSError, ValueError, json.JSONDecodeError, re.error) as exc:
        print(f"repro_gate error: {exc}", file=sys.stderr)
        return 1

    _write_json(args.out, report)
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0 if report["repro_verified"] else 2


if __name__ == "__main__":
    sys.exit(main())
