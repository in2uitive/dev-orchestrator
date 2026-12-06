#!/usr/bin/env python3
"""Layer 1: Deterministic pre-flight gate, diff hygiene, budget guard, and ReviewInput builder.

Zero external dependencies (Python 3.10+ stdlib only).

Exit codes:
  0  Success (all checks passed or skipped, and diff within budget)
  2  Deterministic pre-flight check(s) failed (manifest/JSON still emitted)
  3  Diff exceeded `--max-lines` budget (manifest emitted; caller MUST narrow scope before running LLMs)
  1  CLI usage or runtime error
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared.config import load_repo_config, resolve_repo_config_path  # noqa: E402
from shared.git_diff import (  # noqa: E402
    DEFAULT_IGNORE_BASENAMES,
    DEFAULT_IGNORE_DIR_PARTS,
    DEFAULT_IGNORE_GLOBS,
    extract_git_diff,
    filter_diff_blocks,
    has_generated_header,
    ignore_reason,
    is_doc_only_file,
    is_source_file,
    is_test_file,
    matches_path_filters,
    parse_unified_diff,
    split_diff_by_file,
)
from shared.risk import SECURITY_CODE_RE, is_security_relevant_path  # noqa: E402

SCHEMA_VERSION = "1.0"
DEFAULT_MAX_LINES = 1200

STANDARDS_CANDIDATES = (
    "AGENTS.md",
    "CLAUDE.md",
    "CODING_STANDARDS.md",
    "CONTRIBUTING.md",
    "ARCHITECTURE.md",
)

PERF_CODE_RE = re.compile(
    r"(SELECT\s+|fetchall|findMany|\.query\s*\(|\.execute\s*\(|"
    r"\bawait\s+|\bfetch\s*\(|axios\.|requests\.|httpx\.|"
    r"\bopenai\b|\banthropic\b|\bgenai\b|\bgemini\b|"
    r"\buseEffect\b|\buseMemo\b|\bredis\b|\bcache\b|\bbatch\b)",
    re.IGNORECASE,
)

CHECKBOX_AC_RE = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s+(.+)$")


def _added_lines(diff_block: str) -> str:
    return "\n".join(
        line[1:]
        for line in diff_block.splitlines()
        if line.startswith("+") and not line.startswith("+++ ")
    )


def is_security_relevant(file_path: str, diff_block: str) -> bool:
    if is_test_file(file_path) or is_doc_only_file(file_path):
        return False
    if is_security_relevant_path(file_path):
        return True
    return bool(SECURITY_CODE_RE.search(_added_lines(diff_block)))


def is_perf_relevant(file_path: str, diff_block: str) -> bool:
    if not is_source_file(file_path):
        return False
    return bool(PERF_CODE_RE.search(_added_lines(diff_block)))


def discover_standards_files(repo: Path | None) -> list[str]:
    if repo is None or not repo.exists():
        return []
    return [name for name in STANDARDS_CANDIDATES if (repo / name).is_file()]


def extract_acceptance_criteria_from_body(body: str) -> list[str]:
    criteria: list[str] = []
    for line in body.splitlines():
        match = CHECKBOX_AC_RE.match(line)
        if match:
            text = match.group(1).strip()
            if text:
                criteria.append(text)
    return criteria


def fetch_github_pr(
    pr_ref: str,
    *,
    repo: Path,
    gh_repo: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Fetch PR metadata and unified diff via the GitHub CLI (`gh`)."""
    repo_flags = ["--repo", gh_repo] if gh_repo else []

    view_cmd = [
        "gh",
        "pr",
        "view",
        pr_ref,
        *repo_flags,
        "--json",
        "number,title,body,baseRefName,headRefName,author,url",
    ]
    view_proc = subprocess.run(
        view_cmd,
        cwd=repo if repo.exists() else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if view_proc.returncode != 0:
        raise RuntimeError(f"gh pr view failed: {view_proc.stderr.strip()}")

    meta = json.loads(view_proc.stdout)

    diff_cmd = ["gh", "pr", "diff", pr_ref, *repo_flags]
    diff_proc = subprocess.run(
        diff_cmd,
        cwd=repo if repo.exists() else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_proc.returncode != 0:
        raise RuntimeError(f"gh pr diff failed: {diff_proc.stderr.strip()}")

    return meta, diff_proc.stdout


def route_skills(
    changed_files: list[str],
    pr_context: dict[str, Any],
    *,
    block_map: dict[str, str] | None = None,
    standards_files: list[str] | None = None,
) -> list[str]:
    """Deterministically decide which atomic review skills apply to this diff."""
    if not changed_files:
        return []

    skills: list[str] = []
    source_files = [f for f in changed_files if is_source_file(f)]
    has_source = bool(source_files)
    has_tests = any(is_test_file(f) for f in changed_files)
    all_docs = all(is_doc_only_file(f) for f in changed_files)

    has_spec_context = bool(
        pr_context.get("title")
        or pr_context.get("description")
        or pr_context.get("acceptance_criteria")
    )

    if has_spec_context:
        skills.append("spec-alignment-review")

    if not all_docs:
        skills.append("readability-review")

    if has_source:
        skills.append("edge-case-and-invariant-review")

    if has_tests or has_source:
        skills.append("test-integrity-review")

    if block_map is not None:
        if any(is_security_relevant(f, block_map.get(f, "")) for f in changed_files):
            skills.append("security-and-hygiene-review")

        if any(is_perf_relevant(f, block_map.get(f, "")) for f in changed_files):
            skills.append("performance-and-cost-review")

        if has_source and (bool(standards_files) or len(source_files) >= 2):
            skills.append("repo-conventions-review")

    return skills


def select_files_for_skill(
    skill_name: str,
    changed_files: list[str],
    *,
    block_map: dict[str, str] | None = None,
) -> list[str]:
    """Return only the files relevant to a specific atomic review skill."""
    if skill_name == "edge-case-and-invariant-review":
        return [f for f in changed_files if is_source_file(f)]
    if skill_name == "readability-review":
        source_files = [f for f in changed_files if is_source_file(f)]
        if source_files:
            return source_files
        return [f for f in changed_files if not is_doc_only_file(f)]
    if skill_name == "test-integrity-review":
        return [f for f in changed_files if is_test_file(f) or is_source_file(f)]
    if skill_name == "security-and-hygiene-review":
        if block_map is not None:
            return [f for f in changed_files if is_security_relevant(f, block_map.get(f, ""))]
        return [f for f in changed_files if not is_test_file(f) and not is_doc_only_file(f)]
    if skill_name == "performance-and-cost-review":
        if block_map is not None:
            return [f for f in changed_files if is_perf_relevant(f, block_map.get(f, ""))]
        return [f for f in changed_files if is_source_file(f)]
    if skill_name == "repo-conventions-review":
        return [f for f in changed_files if is_source_file(f)]
    return list(changed_files)


def estimate_tokens(text: str) -> int:
    return (len(text) + 3) // 4


def load_checks_from_config(config_path: Path) -> list[dict[str, str]]:
    checks, _ = load_repo_config(config_path)
    return checks


def run_deterministic_checks(
    repo: Path, checks_spec: list[dict[str, str]], timeout_seconds: int = 120
) -> dict[str, Any]:
    """Execute configured checks and return a deterministic summary."""
    results: list[dict[str, Any]] = []
    all_passed = True

    for spec in checks_spec:
        cmd_str = spec["command"]
        try:
            proc = subprocess.run(
                shlex.split(cmd_str),
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            combined = (proc.stdout + "\n" + proc.stderr).strip()
            summary = "\n".join(combined.splitlines()[-30:]) if combined else ""
            passed = proc.returncode == 0
            if not passed:
                all_passed = False
            results.append(
                {
                    "name": spec["name"],
                    "command": cmd_str,
                    "passed": passed,
                    "exit_code": proc.returncode,
                    "output_summary": summary,
                }
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            all_passed = False
            results.append(
                {
                    "name": spec["name"],
                    "command": cmd_str,
                    "passed": False,
                    "exit_code": 127,
                    "output_summary": str(exc),
                }
            )

    return {
        "all_passed": all_passed,
        "skipped": False,
        "checks": results,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Layer 1 deterministic pre-flight gate, diff slicer, and token budget guard."
    )
    parser.add_argument("--repo", default=".", help="Target repository path (default: .)")
    parser.add_argument(
        "--base",
        default=None,
        help="Base git ref (default: HEAD for --scope working, main for --scope branch)",
    )
    parser.add_argument("--head", default="HEAD", help="Head git ref (default: HEAD)")
    parser.add_argument(
        "--scope",
        choices=("branch", "working", "staged", "unstaged"),
        default="branch",
        help=(
            "Diff scope: branch (base...head committed diff), working (base [default HEAD] vs "
            "working tree + untracked files), staged (git diff --cached), or unstaged (git diff)"
        ),
    )
    parser.add_argument(
        "--paths",
        action="append",
        default=[],
        help="Optional repo-relative path prefix(es) to include (repeatable, e.g. --paths src/billing)",
    )
    parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        help="Additional glob pattern(s) to ignore (repeatable, e.g. --ignore 'apps/*/src/api/*.d.ts')",
    )
    parser.add_argument(
        "--max-lines",
        type=int,
        default=DEFAULT_MAX_LINES,
        help=f"Hard diff line budget before stopping with exit code 3 (default: {DEFAULT_MAX_LINES}; 0 disables)",
    )
    parser.add_argument(
        "--include-ignored",
        action="store_true",
        help="Include lockfiles, snapshots, and generated assets normally skipped by default",
    )
    parser.add_argument(
        "--pr",
        help="GitHub PR number or URL to fetch via `gh` CLI (defaults --mode to teammate)",
    )
    parser.add_argument(
        "--gh-repo",
        help="Optional GitHub repo in OWNER/REPO format when using --pr",
    )
    parser.add_argument(
        "--mode",
        choices=("self", "teammate"),
        default=None,
        help="Author posture: self (default for local scopes) or teammate (default for --pr)",
    )
    parser.add_argument(
        "--run-checks",
        action="store_true",
        help="Run local repo checks even when using --pr (skipped by default for remote PRs)",
    )
    parser.add_argument("--title", default="", help="PR or task title")
    parser.add_argument("--description", default="", help="PR or task description")
    parser.add_argument(
        "--ac",
        action="append",
        default=[],
        help="Acceptance criterion (repeatable)",
    )
    parser.add_argument(
        "--pr-context-file",
        help="Optional JSON file containing {title, description, acceptance_criteria}",
    )
    parser.add_argument(
        "--slice-guard-report",
        help="Optional JSON report from slice_guard.py so its complexity soft_warnings flow into readability-review",
    )
    parser.add_argument(
        "--diff-file",
        help="Read unified diff from a patch file instead of invoking git diff",
    )
    parser.add_argument(
        "--config",
        help='Optional JSON file defining deterministic checks: {"checks": [{"name": ..., "command": ...}]}',
    )
    parser.add_argument(
        "--skip-checks",
        action="store_true",
        help="Skip executing repo checks (extract diff and routing only)",
    )
    parser.add_argument(
        "--out-dir",
        help="Recommended: write tiny manifest.json (no inline diff) + per-skill slices/<skill>.json files",
    )
    parser.add_argument(
        "--out",
        help="Legacy single-file mode: write full ReviewInput JSON to file (defaults to stdout if --out-dir not set)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()

    pr_context: dict[str, Any] = {
        "title": args.title,
        "description": args.description,
        "acceptance_criteria": list(args.ac),
    }
    if args.pr_context_file:
        ctx_data = json.loads(Path(args.pr_context_file).read_text(encoding="utf-8"))
        pr_context["title"] = str(ctx_data.get("title", pr_context["title"]))
        pr_context["description"] = str(
            ctx_data.get("description", pr_context["description"])
        )
        if "acceptance_criteria" in ctx_data:
            pr_context["acceptance_criteria"] = [
                str(x) for x in ctx_data["acceptance_criteria"]
            ]

    complexity_warnings: list[dict[str, Any]] = []
    if args.slice_guard_report:
        try:
            sg_data = json.loads(Path(args.slice_guard_report).read_text(encoding="utf-8"))
            if isinstance(sg_data, dict) and isinstance(sg_data.get("soft_warnings"), list):
                complexity_warnings = sg_data["soft_warnings"]
        except (OSError, json.JSONDecodeError) as exc:
            print(f"preflight slice-guard-report error: {exc}", file=sys.stderr)
            return 1

    effective_mode = args.mode if args.mode is not None else ("teammate" if args.pr else "self")
    effective_base = (
        args.base if args.base is not None else ("HEAD" if args.scope == "working" else "main")
    )
    effective_head = args.head

    config_path = resolve_repo_config_path(repo, args.config)
    checks_spec: list[dict[str, str]] = []
    config_ignores: list[str] = []
    if config_path is not None and config_path.exists():
        try:
            checks_spec, config_ignores = load_repo_config(config_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"preflight config error: {exc}", file=sys.stderr)
            return 1
    custom_ignores = config_ignores + list(args.ignore)

    untracked_skipped: list[dict[str, str]] = []
    try:
        if args.pr:
            pr_meta, raw_diff = fetch_github_pr(args.pr, repo=repo, gh_repo=args.gh_repo)
            effective_scope = "pr"
            if not pr_context["title"] and pr_meta.get("title"):
                pr_context["title"] = str(pr_meta["title"])
            if not pr_context["description"] and pr_meta.get("body"):
                pr_context["description"] = str(pr_meta["body"])
            if not pr_context["acceptance_criteria"] and pr_meta.get("body"):
                pr_context["acceptance_criteria"] = extract_acceptance_criteria_from_body(
                    str(pr_meta["body"])
                )
            if pr_meta.get("url"):
                pr_context["pr_url"] = str(pr_meta["url"])
            if pr_meta.get("number") is not None:
                pr_context["pr_number"] = int(pr_meta["number"])
            if isinstance(pr_meta.get("author"), dict) and pr_meta["author"].get("login"):
                pr_context["author"] = str(pr_meta["author"]["login"])
            if args.base is None and pr_meta.get("baseRefName"):
                effective_base = str(pr_meta["baseRefName"])
            if pr_meta.get("headRefName"):
                effective_head = str(pr_meta["headRefName"])
        elif args.diff_file:
            raw_diff = Path(args.diff_file).read_text(encoding="utf-8")
            effective_scope = "patch"
        else:
            raw_diff = extract_git_diff(
                repo,
                effective_base,
                effective_head,
                scope=args.scope,
                path_filters=args.paths,
                include_ignored=args.include_ignored,
                custom_ignores=custom_ignores,
                untracked_skipped_out=untracked_skipped,
            )
            effective_scope = args.scope
    except (OSError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"preflight error: {exc}", file=sys.stderr)
        return 1

    all_blocks = split_diff_by_file(raw_diff)
    kept_blocks, skipped_files = filter_diff_blocks(
        all_blocks,
        path_filters=args.paths,
        include_ignored=args.include_ignored,
        custom_ignores=custom_ignores,
        repo=None if (args.diff_file or args.pr) else repo,
    )
    skipped_files = untracked_skipped + skipped_files
    filtered_diff = "".join(block for _, block in kept_blocks)
    changed_files, file_line_ranges = parse_unified_diff(filtered_diff)
    block_map = dict(kept_blocks)
    standards_files = discover_standards_files(None if args.diff_file else repo)
    recommended_skills = route_skills(
        changed_files,
        pr_context,
        block_map=block_map,
        standards_files=standards_files,
    )

    file_stats = [
        {
            "file": path,
            "diff_lines": len(block.splitlines()),
            "approx_tokens": estimate_tokens(block),
        }
        for path, block in kept_blocks
    ]
    file_stats.sort(key=lambda item: (-item["diff_lines"], item["file"]))

    total_diff_lines = sum(item["diff_lines"] for item in file_stats)
    approx_tokens = estimate_tokens(filtered_diff)
    budget_exceeded = args.max_lines > 0 and total_diff_lines > args.max_lines

    skip_local_checks = args.skip_checks or not checks_spec or (bool(args.pr) and not args.run_checks)
    if skip_local_checks:
        checks_report = {"all_passed": True, "skipped": True, "checks": []}
    else:
        checks_report = run_deterministic_checks(repo, checks_spec)

    if args.out_dir:
        out_dir = Path(args.out_dir)
        slices_dir = out_dir / "slices"
        slices_dir.mkdir(parents=True, exist_ok=True)

        full_diff_path = out_dir / "full-review-input.json"
        full_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "author_mode": effective_mode,
            "pr_context": pr_context,
            "deterministic_checks": checks_report,
            "diff_scope": {
                "scope": effective_scope,
                "base_ref": effective_base,
                "head_ref": effective_head,
                "changed_files": changed_files,
                "file_line_ranges": file_line_ranges,
                "recommended_skills": recommended_skills,
                "standards_files": standards_files,
                "complexity_warnings": complexity_warnings,
                "skipped_files": skipped_files,
                "total_diff_lines": total_diff_lines,
                "approx_tokens": approx_tokens,
                "budget_exceeded": budget_exceeded,
                "unified_diff": filtered_diff,
            },
        }
        full_diff_path.write_text(json.dumps(full_payload, indent=2) + "\n", encoding="utf-8")

        skill_slices: dict[str, dict[str, Any]] = {}
        for skill in recommended_skills:
            skill_files = select_files_for_skill(skill, changed_files, block_map=block_map)
            skill_diff = "".join(block_map[f] for f in skill_files if f in block_map)
            skill_ranges = {f: file_line_ranges[f] for f in skill_files if f in file_line_ranges}
            slice_path = slices_dir / f"{skill}.json"
            slice_payload = {
                "schema_version": SCHEMA_VERSION,
                "author_mode": effective_mode,
                "pr_context": pr_context,
                "deterministic_checks": checks_report,
                "diff_scope": {
                    "scope": effective_scope,
                    "base_ref": effective_base,
                    "head_ref": effective_head,
                    "changed_files": skill_files,
                    "file_line_ranges": skill_ranges,
                    "recommended_skills": [skill],
                    "standards_files": standards_files if skill == "repo-conventions-review" else [],
                    "complexity_warnings": complexity_warnings if skill == "readability-review" else [],
                    "unified_diff": skill_diff,
                },
            }
            slice_path.write_text(json.dumps(slice_payload, indent=2) + "\n", encoding="utf-8")
            skill_slices[skill] = {
                "path": str(slice_path),
                "files": len(skill_files),
                "diff_lines": len(skill_diff.splitlines()),
                "approx_tokens": estimate_tokens(skill_diff),
            }

        manifest = {
            "schema_version": SCHEMA_VERSION,
            "author_mode": effective_mode,
            "pr_context": pr_context,
            "deterministic_checks": checks_report,
            "diff_scope": {
                "scope": effective_scope,
                "base_ref": effective_base,
                "head_ref": effective_head,
                "changed_files": changed_files,
                "file_line_ranges": file_line_ranges,
                "recommended_skills": recommended_skills,
                "standards_files": standards_files,
                "complexity_warnings": complexity_warnings,
                "skipped_files": skipped_files,
                "total_diff_lines": total_diff_lines,
                "approx_tokens": approx_tokens,
                "max_lines": args.max_lines,
                "budget_exceeded": budget_exceeded,
                "largest_files": file_stats[:10],
            },
            "full_input_path": str(full_diff_path),
            "skill_slices": skill_slices,
        }
        manifest_path = out_dir / "manifest.json"
        manifest_text = json.dumps(manifest, indent=2) + "\n"
        manifest_path.write_text(manifest_text, encoding="utf-8")
        sys.stdout.write(manifest_text)
    else:
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "author_mode": effective_mode,
            "pr_context": pr_context,
            "deterministic_checks": checks_report,
            "diff_scope": {
                "scope": effective_scope,
                "base_ref": effective_base,
                "head_ref": effective_head,
                "changed_files": changed_files,
                "file_line_ranges": file_line_ranges,
                "recommended_skills": recommended_skills,
                "standards_files": standards_files,
                "complexity_warnings": complexity_warnings,
                "skipped_files": skipped_files,
                "total_diff_lines": total_diff_lines,
                "approx_tokens": approx_tokens,
                "budget_exceeded": budget_exceeded,
                "unified_diff": filtered_diff,
            },
        }
        serialized = json.dumps(payload, indent=2) + "\n"
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(serialized, encoding="utf-8")
        else:
            sys.stdout.write(serialized)

    if budget_exceeded:
        top = ", ".join(
            f"{item['file']} ({item['diff_lines']} lines)" for item in file_stats[:5]
        )
        print(
            f"preflight budget guard: diff has {total_diff_lines} lines (~{approx_tokens} tokens), "
            f"exceeding --max-lines {args.max_lines}. Largest files: {top}. "
            f"Narrow with --paths <dir>, use --scope staged, or override with --max-lines.",
            file=sys.stderr,
        )
        return 3

    return 0 if checks_report["all_passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
