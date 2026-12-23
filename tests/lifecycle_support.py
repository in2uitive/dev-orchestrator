"""Shared review handoff for the offline suite and the opt-in live evaluations."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from html import escape
from pathlib import Path

from test_build_feature import REVIEW_SCRIPTS


class LifecycleTest(unittest.TestCase):
    reviewer = None
    brief_dir = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        self.reviews = []
        self.gates = []
        self.briefs = []

    def tearDown(self):
        # These fixtures have no documents. Explicit HTML exports go outside the project.
        self.assertEqual([p for p in self.repo.rglob("*") if p.suffix in {".html", ".md", ".markdown"}], [])

    def check_brief(self, args, revision, *fields, slice_id=None, html_fields=(), counts=None):
        """Read the same inline Markdown offered to the user, optionally exporting HTML."""
        gate = "Gate #2 · Commit approval" if slice_id else "Gate #1 · Spec approval"
        name = f"commit-brief-{slice_id}.html" if slice_id else "spec-brief.html"
        page = self.brief_dir.resolve() / name if self.brief_dir else None
        export = ("--brief-out", page) if page else ()
        markdown = self.cli(*args, "--format", "markdown", *export)
        self.assertIn(gate, markdown)
        if not slice_id:
            self.assertIn(revision, markdown)
        for field in fields:
            self.assertIn(field, markdown)
        for label, value in (counts or {}).items():
            self.assertIn(f"{label} {value}", markdown)

        brief = {"gate": gate, "slice": slice_id, "revision": revision, "formats": ["markdown"],
                 "markdown": markdown, "file": None}
        if page:
            html = page.read_text(encoding="utf-8")
            for token in ("default-src 'none'", "<details>", gate, revision[:12]):
                self.assertIn(token, html)
            for field in (*fields, *html_fields):
                self.assertIn(escape(field), html)
            for label, value in (counts or {}).items():
                self.assertIn(f"<dt>{label}</dt><dd>{value}</dd>", html)
            brief["formats"].append("html")
            brief.update(file=page.name, bytes=page.stat().st_size)
        self.briefs.append(brief)

    def commit_brief(self, args, verified, slice_id, message, counts=None):
        review = self.reviews[-1]["report"]
        self.assertEqual(self.reviews[-1]["slice"], slice_id)
        rows = verified["results"]
        self.check_brief((*args, "--commit-message", message), review["snapshot"], message,
                         "Project checks skipped", *(row["ac_id"] for row in rows),
                         slice_id=slice_id, counts=counts,
                         html_fields=[*review["skills_run"], *(row["statement"] for row in rows)])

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
        if "--format" in args and args[args.index("--format") + 1] == "markdown":
            step.update(format="markdown", html="--brief-out" in args)
            return proc.stdout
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
