#!/usr/bin/env python3
"""Stage 4 deterministic atomicity, structural complexity, anti-gaming, and retry-cap gate.

Zero external dependencies (Python 3.10+ stdlib only).

Hard blocks (exit code 2):
  1. File-boundary lock: changed files must stay within slice.allowed_paths (or test files).
  2. Atomic size cap: diff lines <= slice.max_diff_lines and files <= slice.max_files.
  3. Test anti-gaming: detects newly added test skips/xfails or net deleted assertions in existing tests.

Soft warnings by default (promoted to hard blocks with --strict-complexity):
  1. Python AST checks: function length (> 60 lines), nesting depth (> 4), cyclomatic complexity (> 10).
  2. TS/JS brace-nesting & function-length heuristic checks.

Bounded retry tracking (when --state state.json is passed):
  - Increments slice retries on hard failure and persists last_failure.
  - Exits with code 4 (RETRY_EXHAUSTED) once retries >= --max-retries (default 3) so the agent
    hard-stops and escalates to the human with 3 explicit options.

Exit codes:
  0  All hard guardrails passed (soft warnings may still be listed in JSON output)
  2  One or more hard guardrail violations found
  4  Retry budget exhausted (hard stop -> escalate to user)
  1  CLI usage or unreadable input error
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

# Import shared diff/ignore/config helpers from top-level shared/ library
REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from shared import config as shared_config  # noqa: E402
from shared import git_diff as shared_diff  # noqa: E402

SCHEMA_VERSION = "1.0"

TEST_SKIP_RE = re.compile(
    r"(@pytest\.mark\.skip|@unittest\.skip|pytest\.xfail|\b(?:it|test|describe)\.skip\s*\(|\bx(?:it|test|describe)\s*\()",
    re.IGNORECASE,
)
ASSERTION_RE = re.compile(
    r"(\bassert\b|\bassert[A-Z]\w*\s*\(|\bexpect\s*\()",
)
TS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:function\s+([A-Za-z0-9_$]+)|(?:const|let)\s+([A-Za-z0-9_$]+)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>)"
)


def matches_allowed_paths(file_path: str, allowed_paths: list[str]) -> bool:
    if shared_diff.is_test_file(file_path):
        return True
    return shared_diff.matches_path_filters(file_path, allowed_paths)


def check_test_anti_gaming(file_path: str, diff_block: str) -> list[dict[str, Any]]:
    """Detect newly skipped tests or net-deleted assertions in existing test files."""
    if not shared_diff.is_test_file(file_path):
        return []

    violations: list[dict[str, Any]] = []
    added_asserts = 0
    removed_asserts = 0
    is_new_file = "--- /dev/null" in diff_block

    for line in diff_block.splitlines():
        if line.startswith(("+++ ", "--- ", "diff --git ", "@@ ")):
            continue
        if line.startswith("+"):
            body = line[1:]
            if TEST_SKIP_RE.search(body):
                violations.append(
                    {
                        "type": "test_anti_gaming",
                        "file": file_path,
                        "detail": f"Added test skip/xfail marker: `{body.strip()}`",
                    }
                )
            if ASSERTION_RE.search(body):
                added_asserts += 1
        elif line.startswith("-"):
            body = line[1:]
            if ASSERTION_RE.search(body):
                removed_asserts += 1

    if not is_new_file and removed_asserts > added_asserts:
        violations.append(
            {
                "type": "test_anti_gaming",
                "file": file_path,
                "detail": (
                    f"Modified existing test file removed {removed_asserts} assertion(s) "
                    f"while adding only {added_asserts}; verify no regression checks were weakened."
                ),
            }
        )

    return violations


def _ast_max_nesting(node: ast.AST, depth: int = 0) -> int:
    nesting_nodes = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith)
    if hasattr(ast, "Match"):
        nesting_nodes = (*nesting_nodes, ast.Match)  # type: ignore[attr-defined]
    best = depth
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        next_depth = depth + 1 if isinstance(child, nesting_nodes) else depth
        best = max(best, _ast_max_nesting(child, next_depth))
    return best


def _ast_cyclomatic_complexity(node: ast.AST) -> int:
    branch_nodes = (
        ast.If,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.ExceptHandler,
        ast.IfExp,
        ast.comprehension,
    )
    score = 1
    for child in ast.walk(node):
        if isinstance(child, branch_nodes):
            score += 1
        elif isinstance(child, ast.BoolOp):
            score += max(0, len(child.values) - 1)
    return score


def analyze_python_complexity(
    file_path: str,
    source: str,
    *,
    max_fn_lines: int,
    max_nesting: int,
    max_complexity: int,
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return warnings

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        start = getattr(node, "lineno", 1)
        end = getattr(node, "end_lineno", start)
        length = end - start + 1
        nesting = _ast_max_nesting(node)
        complexity = _ast_cyclomatic_complexity(node)

        if length > max_fn_lines:
            warnings.append(
                {
                    "type": "function_length",
                    "file": file_path,
                    "symbol": node.name,
                    "line": start,
                    "value": length,
                    "limit": max_fn_lines,
                    "detail": f"Function `{node.name}` is {length} lines (limit {max_fn_lines}).",
                }
            )
        if nesting > max_nesting:
            warnings.append(
                {
                    "type": "nesting_depth",
                    "file": file_path,
                    "symbol": node.name,
                    "line": start,
                    "value": nesting,
                    "limit": max_nesting,
                    "detail": f"Function `{node.name}` reaches nesting depth {nesting} (limit {max_nesting}).",
                }
            )
        if complexity > max_complexity:
            warnings.append(
                {
                    "type": "cyclomatic_complexity",
                    "file": file_path,
                    "symbol": node.name,
                    "line": start,
                    "value": complexity,
                    "limit": max_complexity,
                    "detail": f"Function `{node.name}` has cyclomatic complexity {complexity} (limit {max_complexity}).",
                }
            )

    return warnings


def analyze_ts_js_complexity(
    file_path: str,
    source: str,
    *,
    max_fn_lines: int,
    max_nesting: int,
) -> list[dict[str, Any]]:
    """Lightweight brace-depth and function-length heuristic for TS/JS files."""
    warnings: list[dict[str, Any]] = []
    lines = source.splitlines()
    idx = 0
    while idx < len(lines):
        match = TS_FUNC_RE.match(lines[idx])
        if not match:
            idx += 1
            continue
        fn_name = match.group(1) or match.group(2) or "<anonymous>"
        start_line = idx + 1
        brace_depth = 0
        seen_open = False
        max_depth = 0
        j = idx
        while j < len(lines):
            for ch in lines[j]:
                if ch == "{":
                    brace_depth += 1
                    seen_open = True
                    max_depth = max(max_depth, brace_depth)
                elif ch == "}":
                    brace_depth -= 1
            if seen_open and brace_depth <= 0:
                break
            j += 1
        length = (j - idx) + 1
        inner_nesting = max(0, max_depth - 1)
        if length > max_fn_lines:
            warnings.append(
                {
                    "type": "function_length",
                    "file": file_path,
                    "symbol": fn_name,
                    "line": start_line,
                    "value": length,
                    "limit": max_fn_lines,
                    "detail": f"Function `{fn_name}` is {length} lines (limit {max_fn_lines}).",
                }
            )
        if inner_nesting > max_nesting:
            warnings.append(
                {
                    "type": "nesting_depth",
                    "file": file_path,
                    "symbol": fn_name,
                    "line": start_line,
                    "value": inner_nesting,
                    "limit": max_nesting,
                    "detail": f"Function `{fn_name}` reaches brace nesting depth {inner_nesting} (limit {max_nesting}).",
                }
            )
        idx = max(idx + 1, j + 1)
    return warnings


def evaluate_slice(
    repo: Path,
    spec: dict[str, Any],
    slice_id: str,
    *,
    base_ref: str = "HEAD",
    diff_file: Path | None = None,
    strict_complexity: bool = False,
    max_fn_lines: int = 60,
    max_nesting: int = 4,
    max_complexity: int = 10,
) -> dict[str, Any]:
    matching = [sl for sl in spec["slices"] if sl["id"] == slice_id]
    if not matching:
        raise ValueError(f"Unknown slice id '{slice_id}'")
    sl = matching[0]

    config_path = shared_config.resolve_repo_config_path(repo)
    custom_ignores: list[str] = []
    if config_path is not None and config_path.exists():
        _, custom_ignores = shared_config.load_repo_config(config_path)

    if diff_file is not None:
        raw_diff = diff_file.read_text(encoding="utf-8")
    else:
        raw_diff = shared_diff.extract_git_diff(
            repo,
            base_ref,
            "HEAD",
            scope="working",
            custom_ignores=custom_ignores,
        )

    all_blocks = shared_diff.split_diff_by_file(raw_diff)
    kept_blocks, skipped_files = shared_diff.filter_diff_blocks(
        all_blocks,
        custom_ignores=custom_ignores,
        repo=None if diff_file else repo,
    )

    changed_files = [path for path, _ in kept_blocks]
    total_diff_lines = sum(len(block.splitlines()) for _, block in kept_blocks)
    max_diff_lines = int(sl.get("max_diff_lines", 500))
    max_files = int(sl.get("max_files", 8))

    hard_violations: list[dict[str, Any]] = []
    soft_warnings: list[dict[str, Any]] = []

    # 1. File-boundary lock
    for path in changed_files:
        if not matches_allowed_paths(path, sl["allowed_paths"]):
            hard_violations.append(
                {
                    "type": "file_boundary_leak",
                    "file": path,
                    "detail": (
                        f"Modified file '{path}' is outside slice {slice_id} allowed_paths "
                        f"({sl['allowed_paths']}). Keep changes atomic or update the spec."
                    ),
                }
            )

    # 2. Atomic diff size & file-count cap
    if total_diff_lines > max_diff_lines:
        hard_violations.append(
            {
                "type": "diff_size_cap",
                "file": None,
                "detail": f"Slice diff has {total_diff_lines} lines, exceeding slice max_diff_lines ({max_diff_lines}).",
            }
        )
    if len(changed_files) > max_files:
        hard_violations.append(
            {
                "type": "file_count_cap",
                "file": None,
                "detail": f"Slice touches {len(changed_files)} files, exceeding slice max_files ({max_files}).",
            }
        )

    # 3. Test anti-gaming + 4. Structural complexity checks
    for path, block in kept_blocks:
        hard_violations.extend(check_test_anti_gaming(path, block))

        if shared_diff.is_test_file(path) or shared_diff.is_doc_only_file(path):
            continue
        full_path = repo / path
        if not full_path.is_file():
            continue
        try:
            source = full_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        suffix = Path(path).suffix.lower()
        c_warnings: list[dict[str, Any]] = []
        if suffix == ".py":
            c_warnings = analyze_python_complexity(
                path,
                source,
                max_fn_lines=max_fn_lines,
                max_nesting=max_nesting,
                max_complexity=max_complexity,
            )
        elif suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
            c_warnings = analyze_ts_js_complexity(
                path,
                source,
                max_fn_lines=max_fn_lines,
                max_nesting=max_nesting,
            )

        if strict_complexity:
            hard_violations.extend(c_warnings)
        else:
            soft_warnings.extend(c_warnings)

    return {
        "schema_version": SCHEMA_VERSION,
        "slug": spec["slug"],
        "slice_id": slice_id,
        "passed": len(hard_violations) == 0,
        "changed_files": changed_files,
        "skipped_files": skipped_files,
        "total_diff_lines": total_diff_lines,
        "limits": {
            "max_diff_lines": max_diff_lines,
            "max_files": max_files,
            "strict_complexity": strict_complexity,
        },
        "hard_violations": hard_violations,
        "soft_warnings": soft_warnings,
    }


def update_retry_state(
    state_path: Path,
    slice_id: str,
    *,
    passed: bool,
    failure_summary: str,
    max_retries: int,
) -> tuple[int, bool]:
    """Update slice retry counter in state.json. Returns (new_retries, exhausted)."""
    state = json.loads(state_path.read_text(encoding="utf-8"))
    retries = 0
    exhausted = False
    for entry in state.get("slices", []):
        if entry["id"] != slice_id:
            continue
        if passed:
            entry["last_failure"] = None
            retries = int(entry.get("retries", 0))
        else:
            retries = int(entry.get("retries", 0)) + 1
            entry["retries"] = retries
            entry["last_failure"] = failure_summary
            if retries >= max_retries:
                entry["status"] = "blocked"
                exhausted = True
        break
    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return retries, exhausted


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stage 4 deterministic atomicity, complexity, anti-gaming, and retry-cap gate."
    )
    parser.add_argument("--spec", required=True, help="Path to feature spec.json")
    parser.add_argument("--slice", required=True, help="Active slice ID (e.g. SLICE-1)")
    parser.add_argument("--repo", default=".", help="Target repository path (default: .)")
    parser.add_argument("--base", default="HEAD", help="Base ref for working diff (default: HEAD)")
    parser.add_argument("--diff-file", help="Optional patch file for testing instead of git diff")
    parser.add_argument(
        "--strict-complexity",
        action="store_true",
        help="Promote function-length, nesting, and cyclomatic complexity warnings to hard blocks (exit 2)",
    )
    parser.add_argument("--max-fn-lines", type=int, default=60)
    parser.add_argument("--max-nesting", type=int, default=4)
    parser.add_argument("--max-complexity", type=int, default=10)
    parser.add_argument("--state", help="Optional path to state.json to track bounded retries")
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Hard retry cap before exiting with code 4 (default: 3)",
    )
    parser.add_argument(
        "--out",
        help="Optional path to save slice_guard JSON report (e.g., to feed soft_warnings into preflight.py)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        report = evaluate_slice(
            Path(args.repo).resolve(),
            spec,
            args.slice,
            base_ref=args.base,
            diff_file=Path(args.diff_file) if args.diff_file else None,
            strict_complexity=args.strict_complexity,
            max_fn_lines=args.max_fn_lines,
            max_nesting=args.max_nesting,
            max_complexity=args.max_complexity,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"slice_guard error: {exc}", file=sys.stderr)
        return 1

    exhausted = False
    if args.state:
        state_path = Path(args.state)
        summary = "; ".join(v["detail"] for v in report["hard_violations"][:3])
        retries, exhausted = update_retry_state(
            state_path,
            args.slice,
            passed=report["passed"],
            failure_summary=summary,
            max_retries=args.max_retries,
        )
        report["retries"] = retries
        report["max_retries"] = args.max_retries
        report["retry_budget_exhausted"] = exhausted
        if exhausted:
            report["escalation_options"] = [
                "narrow_or_split_slice",
                "update_spec_or_allowed_paths",
                "revert_slice",
            ]

    serialized = json.dumps(report, indent=2) + "\n"
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized, encoding="utf-8")
    sys.stdout.write(serialized)
    if exhausted:
        return 4
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
