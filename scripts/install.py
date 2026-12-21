#!/usr/bin/env python3
"""Cross-agent installer for dev-orchestrator (Claude Code, OpenAI Codex, and agentskills.io tools).

Zero external dependencies (Python 3.10+ stdlib only).

Usage:
  python3 scripts/install.py --check --codex --json
  python3 scripts/install.py --all
  python3 scripts/install.py --codex --meta-only
  python3 scripts/install.py --claude
  python3 scripts/install.py --uninstall
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
REVIEW_SKILL = "review-changes"
META_SKILLS = ("build-feature", REVIEW_SKILL, "fix-bug")
# Keep the old entry point available during the review-changes migration.
META_ALIASES = ("pr-review",)


def discover_skill_dirs(*, meta_only: bool = False) -> list[Path]:
    dirs = sorted(
        d for d in SKILLS_DIR.iterdir() if d.is_dir() and (d / "SKILL.md").is_file()
    )
    if meta_only:
        return [d for d in dirs if d.name in META_SKILLS or d.name in META_ALIASES]
    return dirs


def expected_links(home: Path, *, claude: bool, codex: bool, meta_only: bool = False) -> dict[Path, Path]:
    """Use one destination-to-source map for checks, installs and scoped removals."""
    links = {home / ".agents/dev-orchestrator": REPO_ROOT}
    if claude:
        links[home / ".claude/skills/dev-orchestrator"] = REPO_ROOT
    if codex:
        for skill in discover_skill_dirs(meta_only=meta_only):
            links[home / ".agents/skills" / skill.name] = skill
    return links


def inspect_link(dst: Path, src: Path) -> dict:
    info = {"destination": str(dst), "expected": str(src), "actual": None}
    try:
        for parent in dst.parents:
            if parent.is_dir():
                break
            if parent.is_symlink() or parent.exists():
                return {**info, "status": "parent_conflict", "detail": f"Not a directory: {parent}"}
        if not dst.is_symlink():
            return {**info, "status": "occupied" if dst.exists() else "missing"}
        info["actual"] = os.readlink(dst)
        status = "ok" if dst.resolve(strict=True) == src else "wrong_target"
        return {**info, "status": status}
    except (OSError, RuntimeError) as exc:
        return {**info, "status": "broken", "detail": str(exc)}


def describe(link: dict) -> str:
    message = f"[{link['status']}] {link['destination']} -> {link['expected']}"
    if link["actual"] and link["status"] != "ok":
        message += f" (currently {link['actual']})"
    if link.get("detail"):
        message += f" ({link['detail']})"
    return message


def install(
    *,
    home: Path,
    claude: bool,
    codex: bool,
    meta_only: bool = False,
    dry_run: bool = False,
) -> list[str]:
    targets = expected_links(home, claude=claude, codex=codex, meta_only=meta_only)
    plan = [inspect_link(dst, src) for dst, src in targets.items()]
    conflicts = [describe(link) for link in plan if link["status"] not in ("missing", "ok")]
    if conflicts:
        raise FileExistsError(
            "No changes made. Resolve these conflicts or select a different --home before retrying:\n"
            + "\n".join(conflicts)
        )

    actions = []
    for link in plan:
        if link["status"] == "ok":
            continue
        dst, src = Path(link["destination"]), Path(link["expected"])
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            # Symlink creation fails safely if a destination appeared after inspection.
            dst.symlink_to(src, target_is_directory=True)
        actions.append(f"{'[dry-run]' if dry_run else 'linked'} {dst} -> {src}")
    return actions


def uninstall(
    *, home: Path, claude: bool = True, codex: bool = True, meta_only: bool = False, dry_run: bool = False
) -> list[str]:
    selected = expected_links(home, claude=claude, codex=codex, meta_only=meta_only)
    all_links = expected_links(home, claude=True, codex=True)
    # Remaining skills still need the shared fallback after a partial uninstall.
    if any(inspect_link(dst, all_links[dst])["status"] == "ok" for dst in all_links.keys() - selected.keys()):
        del selected[home / ".agents/dev-orchestrator"]

    actions = []
    for dst, src in reversed(selected.items()):
        if inspect_link(dst, src)["status"] != "ok":
            continue
        if not dry_run:
            dst.unlink()
        actions.append(f"{'[dry-run] unlink' if dry_run else 'unlinked'} {dst}")
    return actions


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check, install or uninstall dev-orchestrator symlinks for Claude Code and OpenAI Codex."
    )
    parser.add_argument("--claude", action="store_true", help="Install for Claude Code (~/.claude/skills/)")
    parser.add_argument("--codex", action="store_true", help="Install for OpenAI Codex (~/.agents/skills/)")
    parser.add_argument("--all", action="store_true", help="Install for both Claude Code and Codex (default)")
    parser.add_argument(
        "--meta-only",
        action="store_true",
        help=f"Link only {', '.join(META_SKILLS)} and the temporary {', '.join(META_ALIASES)} alias for Codex.",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Inspect links without writing. Exit 1 on mismatches.")
    action.add_argument("--uninstall", action="store_true", help="Remove only matching dev-orchestrator links")
    parser.add_argument("--json", action="store_true", help="Print a structured --check report")
    parser.add_argument("--dry-run", action="store_true", help="Print actions without modifying disk")
    parser.add_argument("--home", help="Override home directory (defaults to current user's $HOME)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.json and not args.check:
        parser.error("--json requires --check")

    try:
        home = Path(args.home).expanduser().resolve() if args.home is not None else Path.home()
        options = {
            "home": home,
            "claude": args.claude or args.all or not args.codex,
            "codex": args.codex or args.all or not args.claude,
            "meta_only": args.meta_only,
        }
        if args.check:
            links = [inspect_link(dst, src) for dst, src in expected_links(**options).items()]
            ok = all(link["status"] == "ok" for link in links)
            if args.json:
                print(json.dumps({"schema_version": "1.0", "ok": ok, "links": links}, indent=2))
            else:
                for link in links:
                    print(describe(link))
            return 0 if ok else 1
        operation = uninstall if args.uninstall else install
        actions = operation(**options, dry_run=args.dry_run)
    except (OSError, RuntimeError) as exc:
        print(f"install error: {exc}", file=sys.stderr)
        return 1

    print("\n".join(actions) if actions else "No changes made.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
