"""Installer CLI behavior in temporary homes. Never use the actual user's skill paths."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "scripts/install.py"


class TestInstallCheck(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "fake-home"
        self.shared = self.home / ".agents/dev-orchestrator"
        self.skills = self.home / ".agents/skills"
        self.claude = self.home / ".claude/skills/dev-orchestrator"

    def cli(self, *args: str, expected: int = 0) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [sys.executable, "-B", INSTALL, "--home", self.home, *args],
            env={**os.environ, "HOME": str(self.home)},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def check(self, *args: str, ok: bool) -> dict:
        proc = self.cli("--check", "--json", *args, expected=0 if ok else 1)
        report = json.loads(proc.stdout)
        self.assertIs(report["ok"], ok)
        return {Path(link["destination"]): link for link in report["links"]}

    def test_check_and_dry_run_leave_missing_home_absent(self):
        links = self.check("--codex", "--meta-only", ok=False)
        self.assertEqual(set(links), {self.shared, self.skills / "build-feature",
                                     self.skills / "fix-bug", self.skills / "review-changes",
                                     self.skills / "pr-review"})
        self.assertTrue(all(link["status"] == "missing" for link in links.values()))
        self.assertIn("missing", self.cli("--check", "--claude", expected=1).stdout)
        self.cli("--dry-run", "--all")
        self.assertFalse(self.home.exists())

    def test_check_reports_selected_agents_and_preserves_correct_relative_links(self):
        self.shared.parent.mkdir(parents=True)
        relative = os.path.relpath(ROOT, self.shared.parent)
        self.shared.symlink_to(relative)
        self.cli("--codex", "--meta-only")
        links = self.check("--codex", "--meta-only", ok=True)
        self.assertEqual(links[self.shared]["expected"], str(ROOT))
        self.assertTrue(all(link["status"] == "ok" for link in links.values()))
        self.assertEqual(os.readlink(self.shared), relative)
        self.assertEqual(self.check("--all", ok=False)[self.claude]["status"], "missing")
        self.cli("--all")
        self.assertEqual(set(self.check("--claude", ok=True)), {self.shared, self.claude})
        self.assertEqual(len(self.check(ok=True)), 2 + len(list((ROOT / "skills").glob("*/SKILL.md"))))

    def test_meta_only_upgrade_keeps_existing_review_alias_and_adds_primary(self):
        self.skills.mkdir(parents=True)
        self.shared.symlink_to(ROOT)
        for name in ("build-feature", "fix-bug", "pr-review"):
            (self.skills / name).symlink_to(os.path.relpath(ROOT / "skills" / name, self.skills))
        alias = self.skills / "pr-review"
        primary = self.skills / "review-changes"
        old_target = os.readlink(alias)
        flags = ("--codex", "--meta-only")
        links = self.check(*flags, ok=False)
        self.assertEqual(links[primary]["status"], "missing")
        self.assertEqual(links[alias]["status"], "ok")
        self.cli(*flags)
        self.check(*flags, ok=True)
        self.assertEqual(os.readlink(alias), old_target)
        self.assertEqual(primary.resolve(), ROOT / "skills/review-changes")
        self.assertIn("No changes made", self.cli(*flags).stdout)
        self.cli("--uninstall", *flags)
        self.assertFalse(alias.is_symlink())
        self.assertFalse(primary.is_symlink())

    def test_meta_only_install_preserves_a_foreign_legacy_review_link(self):
        self.skills.mkdir(parents=True)
        foreign = self.home / "other-plugin"
        foreign.mkdir()
        alias = self.skills / "pr-review"
        alias.symlink_to(foreign)
        self.assertIn(str(alias), self.cli("--codex", "--meta-only", expected=1).stderr)
        self.assertEqual(alias.resolve(), foreign)
        self.assertFalse((self.skills / "review-changes").is_symlink())
        self.assertFalse(self.shared.is_symlink())

    def test_foreign_and_dangling_links_abort_the_entire_plan(self):
        self.skills.mkdir(parents=True)
        other = self.home / "user-project"
        other.mkdir()
        foreign = self.skills / "fix-bug"
        broken = self.skills / "review-changes"
        foreign.symlink_to(other)
        broken.symlink_to("missing-directory")
        for flags in ((), ("--dry-run",)):
            error = self.cli("--all", *flags, expected=1).stderr
            self.assertIn(str(foreign), error)
            self.assertIn(str(broken), error)
            self.assertFalse(self.shared.is_symlink())
            self.assertFalse(self.claude.parent.exists())
            self.assertEqual(set(self.skills.iterdir()), {foreign, broken})
            self.assertEqual(foreign.resolve(), other)
            self.assertEqual(os.readlink(broken), "missing-directory")
        links = self.check("--codex", ok=False)
        self.assertEqual(links[foreign]["status"], "wrong_target")
        self.assertEqual(links[foreign]["actual"], str(other))
        self.assertEqual(links[broken]["status"], "broken")

    def test_occupied_destination_and_invalid_parent_prevent_partial_install(self):
        self.skills.mkdir(parents=True)
        occupied = self.skills / "review-changes"
        occupied.write_text("my file")
        self.cli("--all", expected=1)
        self.assertFalse(self.shared.is_symlink())
        self.assertFalse(self.claude.parent.exists())
        self.assertEqual(occupied.read_text(), "my file")
        self.assertEqual(self.check("--codex", ok=False)[occupied]["status"], "occupied")
        self.claude.parent.parent.mkdir()
        self.claude.parent.write_text("occupied parent")
        self.cli("--claude", expected=1)
        self.assertFalse(self.shared.is_symlink())
        self.assertEqual(self.check("--claude", ok=False)[self.claude]["status"], "parent_conflict")

    def test_uninstall_preserves_aliases_and_unexpected_targets_even_inside_plugin(self):
        self.cli("--all")
        alias = self.skills / "custom-name"
        alias.symlink_to(ROOT / "skills/build-feature")
        mismatched = self.skills / "fix-bug"
        mismatched.unlink()
        mismatched.symlink_to(ROOT / "skills/review-changes")
        self.cli("--uninstall", "--dry-run")
        self.assertTrue(self.claude.is_symlink())
        self.cli("--uninstall")
        self.assertTrue(alias.is_symlink())
        self.assertEqual(mismatched.resolve(), ROOT / "skills/review-changes")
        self.assertFalse(self.shared.is_symlink())
        self.assertFalse(self.claude.is_symlink())

    def test_partial_uninstall_preserves_other_agent_and_shared_fallback(self):
        self.cli("--all")
        self.cli("--uninstall", "--codex", "--meta-only")
        self.assertFalse((self.skills / "fix-bug").is_symlink())
        self.assertTrue((self.skills / "verify-ac").is_symlink())
        self.check("--claude", ok=True)
        self.cli("--uninstall", "--claude")
        self.assertFalse(self.claude.is_symlink())
        self.assertTrue(self.shared.is_symlink())
        self.cli("--uninstall", "--codex")
        self.assertFalse(self.shared.is_symlink())

    def test_invalid_json_or_action_combinations_cannot_write(self):
        self.cli("--json", expected=2)
        self.cli("--check", "--uninstall", expected=2)
        self.assertFalse(self.home.exists())
