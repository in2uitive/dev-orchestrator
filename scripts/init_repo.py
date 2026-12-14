#!/usr/bin/env python3
"""Zero-token repository bootstrapper for dev-orchestrator.

Zero external dependencies (Python 3.10+ stdlib only).

Auto-detects project stacks (Python, TypeScript/Node, Go, Rust), discovers safe
deterministic checks and generated-file ignore globs, writes `.dev-orchestrator.json`,
and ensures `.harness/` is listed in `.gitignore`.

Usage:
  python3 scripts/init_repo.py --repo /path/to/repo
  python3 scripts/init_repo.py --repo . --dry-run
  python3 scripts/init_repo.py --repo . --verify-checks --force

Exit codes:
  0  Success (config generated/previewed, and all checks passed if --verify-checks was set)
  2  Config already exists without --force, OR one or more checks failed under --verify-checks
  1  CLI usage or runtime error
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared.git_diff import DEFAULT_IGNORE_DIR_PARTS, has_generated_header  # noqa: E402

SCHEMA_VERSION = "1.0"
SKIP_WALK_DIRS = DEFAULT_IGNORE_DIR_PARTS | {".git", ".agents", ".claude", ".tox", "target"}


def _detect_node_pm(pkg_dir: Path) -> str:
    if (pkg_dir / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (pkg_dir / "yarn.lock").exists():
        return "yarn"
    if (pkg_dir / "bun.lock").exists() or (pkg_dir / "bun.lockb").exists():
        return "bun"
    return "npm"


def _run_prefix(pm: str) -> str:
    return f"{pm} run" if pm in ("npm", "pnpm", "bun") else pm


def _detect_python_checks(repo: Path) -> tuple[bool, list[dict[str, str]]]:
    pyproject = repo / "pyproject.toml"
    has_python = (
        pyproject.is_file()
        or (repo / "requirements.txt").is_file()
        or (repo / "setup.py").is_file()
        or any(repo.glob("tests/test_*.py"))
    )
    if not has_python:
        return False, []

    pyproject_text = pyproject.read_text(encoding="utf-8", errors="replace") if pyproject.is_file() else ""
    checks: list[dict[str, str]] = []

    if "[tool.ruff]" in pyproject_text or (repo / "ruff.toml").is_file() or (repo / ".ruff.toml").is_file():
        checks.append({"name": "python-lint", "command": "ruff check ."})

    if "[tool.mypy]" in pyproject_text or (repo / "mypy.ini").is_file() or (repo / ".mypy.ini").is_file():
        checks.append({"name": "python-types", "command": "mypy ."})

    if (
        "[tool.pytest" in pyproject_text
        or (repo / "pytest.ini").is_file()
        or (repo / "conftest.py").is_file()
    ):
        checks.append({"name": "python-tests", "command": "pytest -q"})
    elif (repo / "tests").is_dir() and any((repo / "tests").glob("test_*.py")):
        checks.append(
            {"name": "python-tests", "command": "python3 -m unittest discover -s tests -v"}
        )

    return True, checks


def _detect_node_checks(repo: Path) -> tuple[bool, list[dict[str, str]]]:
    pkg_json = repo / "package.json"
    if not pkg_json.is_file():
        return False, []

    try:
        pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True, []

    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
    pm = _detect_node_pm(repo)
    run_cmd = _run_prefix(pm)
    checks: list[dict[str, str]] = []

    if isinstance(scripts.get("lint"), str) and scripts["lint"].strip():
        checks.append({"name": "node-lint", "command": f"{run_cmd} lint"})

    for tc_key in ("typecheck", "type-check", "check-types"):
        if isinstance(scripts.get(tc_key), str) and scripts[tc_key].strip():
            checks.append({"name": "node-types", "command": f"{run_cmd} {tc_key}"})
            break
    else:
        if (repo / "tsconfig.json").is_file():
            checks.append({"name": "node-types", "command": "npx tsc --noEmit"})

    test_script = scripts.get("test")
    if (
        isinstance(test_script, str)
        and test_script.strip()
        and "no test specified" not in test_script.lower()
    ):
        cmd = "npm test" if pm == "npm" else f"{pm} test"
        checks.append({"name": "node-tests", "command": cmd})

    return True, checks


def _detect_go_checks(repo: Path) -> tuple[bool, list[dict[str, str]]]:
    if not (repo / "go.mod").is_file():
        return False, []
    return True, [
        {"name": "go-vet", "command": "go vet ./..."},
        {"name": "go-tests", "command": "go test ./..."},
    ]


def _detect_rust_checks(repo: Path) -> tuple[bool, list[dict[str, str]]]:
    if not (repo / "Cargo.toml").is_file():
        return False, []
    return True, [
        {"name": "rust-check", "command": "cargo check"},
        {"name": "rust-tests", "command": "cargo test"},
    ]


def detect_generated_ignore_globs(repo: Path, max_files_scanned: int = 1000) -> list[str]:
    """Scan repo for generated declaration/codegen files worth adding to config ignore globs."""
    found_globs: list[str] = []
    seen: set[str] = set()
    scanned = 0

    def _add(glob_pat: str) -> None:
        if glob_pat not in seen:
            seen.add(glob_pat)
            found_globs.append(glob_pat)

    for root, dirs, files in _walk_bounded(repo):
        for fname in files:
            scanned += 1
            if scanned > max_files_scanned:
                return found_globs
            rel = (Path(root) / fname).relative_to(repo).as_posix()
            parts = Path(rel).parts
            if "__generated__" in parts:
                _add("**/__generated__/**")
                continue
            if fname.endswith(".d.ts") and has_generated_header(repo, rel):
                parent = Path(rel).parent.as_posix()
                pat = f"{parent}/*.d.ts" if parent and parent != "." else "*.d.ts"
                _add(pat)

    return found_globs


def _walk_bounded(repo: Path):
    import os

    for root, dirs, files in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_WALK_DIRS)
        yield root, dirs, sorted(files)


def inspect_repo(repo: Path) -> dict[str, Any]:
    stacks: list[str] = []
    checks: list[dict[str, str]] = []

    detectors = (
        ("python", _detect_python_checks),
        ("node", _detect_node_checks),
        ("go", _detect_go_checks),
        ("rust", _detect_rust_checks),
    )
    for stack_name, fn in detectors:
        detected, stack_checks = fn(repo)
        if detected:
            stacks.append(stack_name)
            checks.extend(stack_checks)

    ignores = detect_generated_ignore_globs(repo)
    return {
        "detected_stacks": stacks,
        "config": {
            "checks": checks,
            "ignore": ignores,
        },
    }


def ensure_harness_gitignored(repo: Path, *, dry_run: bool) -> bool:
    """Ensure `.harness/` is present in `<repo>/.gitignore`. Returns True if added/would add."""
    gi_path = repo / ".gitignore"
    existing = gi_path.read_text(encoding="utf-8") if gi_path.is_file() else ""
    entries = {line.strip() for line in existing.splitlines() if line.strip()}
    if ".harness/" in entries or ".harness" in entries:
        return False
    if not dry_run:
        prefix = existing if (not existing or existing.endswith("\n")) else existing + "\n"
        gi_path.write_text(prefix + ".harness/\n", encoding="utf-8")
    return True


def verify_detected_checks(
    repo: Path, checks: list[dict[str, str]], timeout: int = 120
) -> tuple[bool, list[dict[str, Any]]]:
    results: list[dict[str, Any]] = []
    all_passed = True
    for spec in checks:
        try:
            proc = subprocess.run(
                shlex.split(spec["command"]),
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            passed = proc.returncode == 0
            if not passed:
                all_passed = False
            combined = (proc.stdout + "\n" + proc.stderr).strip()
            results.append(
                {
                    "name": spec["name"],
                    "command": spec["command"],
                    "passed": passed,
                    "exit_code": proc.returncode,
                    "output_summary": "\n".join(combined.splitlines()[-10:]),
                }
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            all_passed = False
            results.append(
                {
                    "name": spec["name"],
                    "command": spec["command"],
                    "passed": False,
                    "exit_code": 127,
                    "output_summary": str(exc),
                }
            )
    return all_passed, results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Auto-detect stacks and bootstrap .dev-orchestrator.json + .gitignore for a repository."
    )
    parser.add_argument("--repo", default=".", help="Target repository path (default: .)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview detected config and .gitignore changes without writing files",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing .dev-orchestrator.json",
    )
    parser.add_argument(
        "--verify-checks",
        action="store_true",
        help="Execute each detected check command to verify it passes in this environment",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()

    if not repo.is_dir():
        print(f"init_repo error: target directory does not exist: {repo}", file=sys.stderr)
        return 1

    config_path = repo / ".dev-orchestrator.json"
    if config_path.exists() and not args.force and not args.dry_run:
        report = {
            "schema_version": SCHEMA_VERSION,
            "initialized": False,
            "reason": f"{config_path} already exists; pass --force to overwrite or --dry-run to preview.",
        }
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 2

    inspected = inspect_repo(repo)
    config_data = inspected["config"]
    gitignore_updated = ensure_harness_gitignored(repo, dry_run=args.dry_run)

    if not args.dry_run:
        config_path.write_text(json.dumps(config_data, indent=2) + "\n", encoding="utf-8")

    check_results: list[dict[str, Any]] | None = None
    checks_passed = True
    if args.verify_checks:
        checks_passed, check_results = verify_detected_checks(repo, config_data["checks"])

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "initialized": not args.dry_run,
        "dry_run": args.dry_run,
        "repo": str(repo),
        "config_path": str(config_path),
        "detected_stacks": inspected["detected_stacks"],
        "checks": config_data["checks"],
        "ignore": config_data["ignore"],
        "gitignore_updated": gitignore_updated,
        "checks_verified": args.verify_checks,
        "checks_passed": checks_passed if args.verify_checks else None,
        "check_results": check_results,
    }
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0 if checks_passed else 2


if __name__ == "__main__":
    sys.exit(main())
