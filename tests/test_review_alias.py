"""Both review skill names must reach the same gates and exchange review artifacts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import ROOT, _git, _init_repo

CURRENT = ROOT / "skills/review-changes"
LEGACY = ROOT / "skills/pr-review"


class TestReviewAlias(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="review alias ")
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        _init_repo(self.repo)
        self.env = {**os.environ, "TMPDIR": temp.name}

    def invoke(self, script, *args, expected=0):
        proc = subprocess.run([sys.executable, script, *args], cwd=self.repo, env=self.env,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return proc

    def test_old_skill_forwards_to_the_only_review_procedure(self):
        alias = (LEGACY / "SKILL.md").read_text()
        self.assertIn("name: pr-review\n", alias)
        self.assertIn("$PLUGIN_ROOT/skills/review-changes/SKILL.md", alias)
        self.assertIn("first repository operation", alias)
        self.assertNotIn("preflight.py", alias)
        current = (CURRENT / "SKILL.md").read_text()
        self.assertIn("name: review-changes\n", current)
        for name in ("preflight.py", "synthesize.py"):
            self.assertIn(f"$PLUGIN_ROOT/skills/review-changes/scripts/{name}", current)
        for entry in (ROOT / "skills").glob("*/SKILL.md"):
            if entry.parent != LEGACY:
                self.assertNotIn("pr-review", entry.read_text(), str(entry))
        for parent in ("build-feature", "fix-bug"):
            self.assertIn("skills/review-changes/SKILL.md", (ROOT / "skills" / parent / "SKILL.md").read_text())

    def test_old_and_new_scripts_can_finish_each_others_staged_reviews(self):
        (self.repo / "src/app.py").write_text("def hello():\n    return 'changed'\n")
        _git(self.repo, "add", "src/app.py")
        (self.repo / "unstaged.py").write_text("value = 1\n")
        for start, finish in ((CURRENT, LEGACY), (LEGACY, CURRENT)):
            with self.subTest(start=start.name):
                run = json.loads(self.invoke(start / "scripts/preflight.py", "--new-run", "--scope",
                                             "staged", "--skip-checks", "--title", "Local edit").stdout)
                self.assertEqual(run["diff_scope"]["changed_files"], ["src/app.py"])
                self.assertEqual(run["author_mode"], "self")
                args = ("--input", run["manifest_path"], "--findings", run["findings_path"])
                path = Path(run["findings_path"])
                path.write_text("[]")
                failure = self.invoke(finish / "scripts/synthesize.py", *args, "--format", "json", expected=4)
                self.assertFalse(json.loads(failure.stdout)["complete"])
                path.write_text(json.dumps([
                    {"schema_version": "1.0", "skill_name": skill, "status": "pass", "findings": []}
                    for skill in run["diff_scope"]["recommended_skills"]
                ]))
                report = self.invoke(finish / "scripts/synthesize.py", *args, "--format", "markdown")
                self.assertTrue(report.stdout.startswith("# Change Review (self mode): Local edit"))

    def test_both_preflight_paths_enforce_budget_on_working_changes(self):
        (self.repo / "src/new.py").write_text("x = 1\ny = 2\n")
        for skill in (CURRENT, LEGACY):
            with self.subTest(skill=skill.name):
                result = self.invoke(skill / "scripts/preflight.py", "--scope", "working",
                                     "--skip-checks", "--max-lines", "1", expected=3)
                diff = json.loads(result.stdout)["diff_scope"]
                self.assertTrue(diff["budget_exceeded"])
                self.assertEqual(diff["changed_files"], ["src/new.py"])

    def test_hook_resolves_the_primary_skill_and_surfaces_failing_checks(self):
        config = {"checks": [{"name": "example", "command": f'"{sys.executable}" -c "import sys; sys.exit(7)"'}]}
        (self.repo / ".dev-orchestrator.json").write_text(json.dumps(config))
        result = self.invoke(ROOT / "hooks/pre_pr_gate.py", expected=2)
        self.assertIn("example", result.stderr)
        self.assertIn("exited 7", result.stderr)
