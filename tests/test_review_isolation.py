"""Concurrent reviews of one patch must never share review artifacts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "review-changes" / "scripts"
FIXTURES = ROOT / "tests" / "fixtures"


class TestReviewIsolation(unittest.TestCase):
    def test_overlapping_reviews_keep_their_own_manifests_slices_and_findings(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="review runs ")
        self.addCleanup(tmp.cleanup)

        def preflight(title: str) -> dict:
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "preflight.py"), "--new-run", "--skip-checks",
                 "--diff-file", str(FIXTURES / "sample_python_diff.patch"), "--title", title],
                env={**os.environ, "TMPDIR": tmp.name}, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        with ThreadPoolExecutor(max_workers=2) as executor:
            runs = list(executor.map(preflight, ("First", "Second")))
        self.assertNotEqual(Path(runs[0]["manifest_path"]).parent, Path(runs[1]["manifest_path"]).parent)

        # Write both responses before synthesizing either. The two findings cite
        # overlapping lines of the same file but only the first one blocks.
        edge = json.loads((FIXTURES / "findings_sample_python.json").read_text())[0]
        for i, run in enumerate(runs):
            manifest_path = Path(run["manifest_path"])
            directory = manifest_path.parent
            self.assertEqual(directory.parent, Path(tmp.name).resolve())
            if os.name == "posix":
                self.assertEqual(directory.stat().st_mode & 0o077, 0)
            self.assertEqual(json.loads(manifest_path.read_text()), run)
            self.assertEqual(Path(run["findings_path"]).parent, directory)
            paths = [run["full_input_path"]] + [item["path"] for item in run["skill_slices"].values()]
            for path in paths:
                self.assertIn(directory, Path(path).parents)
                self.assertEqual(json.loads(Path(path).read_text())["pr_context"]["title"], ("First", "Second")[i])
            findings = [
                {**edge, "findings": [edge["findings"][i]]} if skill == edge["skill_name"] else
                {"schema_version": "1.0", "skill_name": skill, "status": "pass", "findings": []}
                for skill in run["diff_scope"]["recommended_skills"]
            ]
            Path(run["findings_path"]).write_text(json.dumps(findings))

        for i, run in enumerate(runs):
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "synthesize.py"), "--input", run["manifest_path"],
                 "--findings", run["findings_path"], "--format", "json"],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, (2, 0)[i], proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["pr_title"], ("First", "Second")[i])
            self.assertEqual([f["id"] for f in report["findings"]], [edge["findings"][i]["id"]])

        # An accidental cross-run handoff must not turn the blocking review green.
        mixed = subprocess.run(
            [sys.executable, str(SCRIPTS / "synthesize.py"), "--input", runs[0]["manifest_path"],
             "--findings", runs[1]["findings_path"], "--format", "json"],
            capture_output=True, text=True,
        )
        self.assertEqual(mixed.returncode, 1, mixed.stdout + mixed.stderr)
        self.assertIn("findings_path", mixed.stderr)

    def test_skill_uses_fresh_runs_and_exact_paths(self) -> None:
        skill = (SCRIPTS.parent / "SKILL.md").read_text()
        self.assertIn("--new-run", skill)
        self.assertIn("manifest_path", skill)
        self.assertIn("findings_path", skill)
        self.assertNotIn("/tmp/review-run", skill)
        self.assertNotIn("findings*", skill)
