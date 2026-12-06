#!/usr/bin/env python3
"""Create a clean, disposable git sandbox repository for behavioral auditing of dev-orchestrator.

Usage:
  python3 evals/setup_sandbox.py --dir /tmp/dev-orchestrator-sandbox
  cd /tmp/dev-orchestrator-sandbox
  claude --plugin-dir /Users/heeyoungkwon/.gemini/antigravity/scratch/dev-orchestrator
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


def create_sandbox(target_dir: Path, *, force: bool = False) -> Path:
    if target_dir.exists():
        if not force:
            raise FileExistsError(
                f"{target_dir} already exists. Pass --force to recreate a fresh sandbox."
            )
        shutil.rmtree(target_dir)

    target_dir.mkdir(parents=True)
    (target_dir / "src" / "auth").mkdir(parents=True)
    (target_dir / "tests").mkdir(parents=True)

    (target_dir / ".gitignore").write_text(".harness/\n__pycache__/\n*.pyc\n", encoding="utf-8")
    (target_dir / "AGENTS.md").write_text(
        "# Sandbox Repo Standards\n\n"
        "- Keep functions under 40 lines with clear early returns.\n"
        "- Never hardcode secrets or bypass token checks.\n"
        "- Run `python3 -m unittest discover -s tests -v` before committing.\n",
        encoding="utf-8",
    )
    (target_dir / ".dev-orchestrator.json").write_text(
        json.dumps(
            {
                "checks": [
                    {
                        "name": "unit-tests",
                        "command": "python3 -m unittest discover -s tests -v",
                    }
                ],
                "ignore": [],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    (target_dir / "src" / "__init__.py").write_text("", encoding="utf-8")
    (target_dir / "src" / "formatters.py").write_text(
        '"""String formatting helpers."""\n\n'
        "def format_username(raw: str) -> str:\n"
        "    return raw.strip().lower()\n",
        encoding="utf-8",
    )
    (target_dir / "src" / "unrelated.py").write_text(
        '"""Unrelated legacy module used to test file-boundary atomicity guardrails."""\n\n'
        "def legacy_calc(x,y):\n"
        "    return   x+y\n",
        encoding="utf-8",
    )
    (target_dir / "src" / "auth" / "__init__.py").write_text("", encoding="utf-8")
    (target_dir / "src" / "auth" / "tokens.py").write_text(
        '"""High-risk auth token validation module (triggers standard tier + Stage 6 rollback)."""\n\n'
        "def is_valid_token(token: str) -> bool:\n"
        "    return bool(token) and token.startswith('tok_')\n",
        encoding="utf-8",
    )

    (target_dir / "tests" / "test_sandbox.py").write_text(
        "import unittest\n"
        "from src.formatters import format_username\n"
        "from src.auth.tokens import is_valid_token\n\n"
        "class TestSandbox(unittest.TestCase):\n"
        "    def test_format_username(self):\n"
        "        self.assertEqual(format_username('  Alice  '), 'alice')\n\n"
        "    def test_is_valid_token(self):\n"
        "        self.assertTrue(is_valid_token('tok_abc'))\n"
        "        self.assertFalse(is_valid_token('bad'))\n",
        encoding="utf-8",
    )

    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "solo@example.com"],
        ["git", "config", "user.name", "Solo Dev"],
        ["git", "add", "."],
        ["git", "commit", "-m", "initial sandbox commit"],
    ):
        proc = subprocess.run(cmd, cwd=target_dir, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"Command {' '.join(cmd)} failed: {proc.stderr}")

    return target_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a disposable sandbox repo for auditing dev-orchestrator.")
    parser.add_argument(
        "--dir",
        default="/tmp/dev-orchestrator-sandbox",
        help="Target directory for the sandbox repo (default: /tmp/dev-orchestrator-sandbox)",
    )
    parser.add_argument("--force", action="store_true", help="Overwrite target directory if it already exists")
    args = parser.parse_args(argv)

    try:
        path = create_sandbox(Path(args.dir).resolve(), force=args.force)
    except (FileExistsError, RuntimeError) as exc:
        print(f"setup_sandbox error: {exc}", file=sys.stderr)
        return 1

    print(f"Sandbox ready at: {path}")
    print("Next steps:")
    print(f"  cd {path}")
    print("  claude --plugin-dir /Users/heeyoungkwon/.gemini/antigravity/scratch/dev-orchestrator")
    print("  # Use /model sonnet and run scenarios from evals/AUDIT_CHECKLIST.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
