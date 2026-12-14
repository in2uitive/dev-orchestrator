#!/usr/bin/env python3
"""Cross-agent installer for dev-orchestrator (Claude Code, OpenAI Codex, and agentskills.io tools).

Zero external dependencies (Python 3.10+ stdlib only).

Usage:
  python3 scripts/install.py --all
  python3 scripts/install.py --codex --meta-only
  python3 scripts/install.py --claude
  python3 scripts/install.py --uninstall
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
META_SKILLS = ("build-feature", "pr-review", "fix-bug")


def _link(src: Path, dst: Path, *, dry_run: bool) -> str:
    if dry_run:
        return f"[dry-run] {dst} -> {src}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        if dst.is_symlink():
            dst.unlink()
        else:
            raise FileExistsError(
                f"Refusing to overwrite non-symlink path: {dst}. Remove it manually if intended."
            )
    os.symlink(src, dst)
    return f"linked {dst} -> {src}"


def _unlink_if_points_here(dst: Path, *, dry_run: bool) -> str | None:
    if not dst.is_symlink():
        return None
    try:
        resolved = dst.resolve()
    except OSError:
        resolved = None
    if resolved is None or (resolved != REPO_ROOT and REPO_ROOT not in resolved.parents):
        return None
    if dry_run:
        return f"[dry-run] unlink {dst}"
    dst.unlink()
    return f"unlinked {dst}"


def discover_skill_dirs(*, meta_only: bool = False) -> list[Path]:
    dirs = sorted(
        d for d in SKILLS_DIR.iterdir() if d.is_dir() and (d / "SKILL.md").is_file()
    )
    if meta_only:
        return [d for d in dirs if d.name in META_SKILLS]
    return dirs


def install(
    *,
    home: Path,
    claude: bool,
    codex: bool,
    meta_only: bool = False,
    dry_run: bool = False,
) -> list[str]:
    actions: list[str] = []
    # Shared agent-neutral root used by $PLUGIN_ROOT fallback across all tools
    shared_root = home / ".agents" / "dev-orchestrator"
    actions.append(_link(REPO_ROOT, shared_root, dry_run=dry_run))

    if claude:
        actions.append(
            _link(REPO_ROOT, home / ".claude" / "skills" / "dev-orchestrator", dry_run=dry_run)
        )

    if codex:
        codex_skills = home / ".agents" / "skills"
        for skill_dir in discover_skill_dirs(meta_only=meta_only):
            actions.append(_link(skill_dir, codex_skills / skill_dir.name, dry_run=dry_run))

    return actions


def uninstall(*, home: Path, dry_run: bool = False) -> list[str]:
    actions: list[str] = []
    candidates = [
        home / ".agents" / "dev-orchestrator",
        home / ".claude" / "skills" / "dev-orchestrator",
    ]
    codex_skills = home / ".agents" / "skills"
    if codex_skills.is_dir():
        candidates.extend(sorted(codex_skills.iterdir()))

    for path in candidates:
        msg = _unlink_if_points_here(path, dry_run=dry_run)
        if msg:
            actions.append(msg)
    return actions


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install or uninstall dev-orchestrator symlinks for Claude Code and OpenAI Codex."
    )
    parser.add_argument("--claude", action="store_true", help="Install for Claude Code (~/.claude/skills/)")
    parser.add_argument("--codex", action="store_true", help="Install for OpenAI Codex (~/.agents/skills/)")
    parser.add_argument("--all", action="store_true", help="Install for both Claude Code and Codex (default)")
    parser.add_argument(
        "--meta-only",
        action="store_true",
        help="For Codex: symlink only the 3 meta-systems (build-feature, pr-review, fix-bug) into ~/.agents/skills/",
    )
    parser.add_argument("--uninstall", action="store_true", help="Remove dev-orchestrator symlinks")
    parser.add_argument("--dry-run", action="store_true", help="Print actions without modifying disk")
    parser.add_argument("--home", help="Override home directory (defaults to current user's $HOME)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    home = Path(args.home).expanduser().resolve() if args.home else Path.home()

    try:
        if args.uninstall:
            actions = uninstall(home=home, dry_run=args.dry_run)
        else:
            use_claude = args.claude or args.all or (not args.claude and not args.codex)
            use_codex = args.codex or args.all or (not args.claude and not args.codex)
            actions = install(
                home=home,
                claude=use_claude,
                codex=use_codex,
                meta_only=args.meta_only,
                dry_run=args.dry_run,
            )
    except (OSError, FileExistsError) as exc:
        print(f"install error: {exc}", file=sys.stderr)
        return 1

    if not actions:
        print("No changes made.")
    else:
        for line in actions:
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
