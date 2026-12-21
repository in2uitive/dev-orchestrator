"""Shared review handoff for the offline suite and the opt-in live evaluations."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import REVIEW_SCRIPTS


class LifecycleTest(unittest.TestCase):
    reviewer = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        self.reviews = []
        self.gates = []

    def cli(self, script, *args):
        proc = subprocess.run(
            [sys.executable, script, *args], cwd=self.repo, text=True, capture_output=True,
            env={**os.environ, "TMPDIR": str(self.repo.parent), "PYTHONDONTWRITEBYTECODE": "1"},
        )
        step = {"script": script.name, "exit_code": proc.returncode}
        self.gates.append(step)
        for option in ("--check-index", "--mark-committed", "--init-state", "--record-approval",
                       "--check-approval", "--export-pr-context"):
            if option in args:
                step["action"] = option
        self.assertEqual(proc.returncode, 0, f"{script.name}: {proc.stdout}{proc.stderr}")
        result = json.loads(proc.stdout) if proc.stdout else None
        if isinstance(result, dict):
            for key in ("committed_slice", "commit_sha", "ready", "events_added", "events_skipped",
                        "all_passed", "repro_verified", "passed"):
                if key in result:
                    step[key] = result[key]
        return result

    def synthesize(self, run, output):
        lenses = run["diff_scope"]["recommended_skills"]
        self.assertTrue(lenses)
        if self.reviewer is None:
            responses = [
                {"schema_version": "1.0", "skill_name": name, "status": "pass", "findings": []}
                for name in lenses
            ]
        else:
            responses = self.reviewer(run)
        Path(run["findings_path"]).write_text(json.dumps(responses), encoding="utf-8")
        report = None
        try:
            self.cli(REVIEW_SCRIPTS / "synthesize.py", "--input", run["manifest_path"],
                     "--findings", run["findings_path"], "--format", "json", "--out", output)
        finally:
            # On exits 2/4 the report still contains the blockers or incomplete responses.
            if output.is_file():
                report = json.loads(output.read_text(encoding="utf-8"))
                self.reviews.append({"slice": output.stem.removeprefix("review-"),
                                     "recommended": lenses, "report": report, "responses": responses})
        self.assertIsNotNone(report, "Synthesis succeeded without writing a report")
        self.assertTrue(report["complete"])
        self.assertCountEqual(report["skills_run"], lenses)
        self.assertEqual(report["counts"]["quarantined"], 0)
        self.assertEqual(report["counts"]["blocking"], 0)
        self.assertEqual(report["snapshot"], run["snapshot"])
