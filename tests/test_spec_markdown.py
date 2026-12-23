"""Gate #1 presents the validated plan without creating an approval document."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from html import escape
from pathlib import Path

from test_build_feature import BUILD_SCRIPTS, _init_repo, _sample_spec


class TestSpecMarkdown(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        _init_repo(self.repo)
        self.folder = self.repo / ".harness"
        self.folder.mkdir()
        self.spec = self.folder / "spec.json"
        self.state = self.folder / "state.json"
        self.plan = _sample_spec()
        self.spec.write_text(json.dumps(self.plan))

    def gate(self, *args, expected=0):
        proc = subprocess.run(
            [sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--spec", self.spec, *args],
            cwd=self.repo, text=True, capture_output=True,
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return proc.stdout

    def test_inline_plan_preserves_full_revision_without_granting_approval(self):
        digest = hashlib.sha256(self.spec.read_bytes()).hexdigest()
        text = self.gate("--format", "markdown", "--init-state", self.state)
        self.assertIn("Gate #1 · Spec approval", text)
        self.assertIn(digest, text)
        self.assertEqual(text.count("?"), 1)
        self.assertIsNone(json.loads(self.state.read_text())["approved_spec_sha256"])
        self.assertCountEqual(self.folder.iterdir(), [self.spec, self.state])
        self.assertEqual(json.loads(self.gate())["spec_sha256"], digest)
        self.assertEqual(json.loads(self.gate("--format", "json")), json.loads(self.gate()))
        self.plan["title"] += " with changed scope"
        self.spec.write_text(json.dumps(self.plan))
        self.gate("--record-approval", self.state, digest, expected=2)
        self.assertIsNone(json.loads(self.state.read_text())["approved_spec_sha256"])

    def test_all_terms_visible_and_shared_checks_listed_once(self):
        criteria = self.plan["acceptance_criteria"]
        first, runtime, manual = criteria
        first["expected_stdout_regex"] = "OK|PASS"
        expected = '{"Requests":4,"Records":1}'
        runtime["expected_runtime_value"] = expected
        criteria.append(dict(first, id="AC-4", statement="Every retry receives an HTTP response."))
        self.plan["slices"][0]["ac_ids"].append("AC-4")
        self.plan["scope"]["non_goals"].append("No storage. " * 35 + "No cross-process deduplication.")
        self.spec.write_text(json.dumps(self.plan))
        text = self.gate("--format", "markdown")
        scope = self.plan["scope"]
        for term in (self.plan["title"], scope["problem"], scope["simplest_viable_approach"],
                     *scope["non_goals"], first["expected_stdout_regex"], expected,
                     runtime["evidence_prompt"], manual["evidence_prompt"]):
            self.assertIn(term, text)
        self.assertEqual(text.count(first["verify_command"]), 1)
        self.assertIn("AC-1, AC-4", text)
        for ac in criteria:
            self.assertIn(ac["statement"], text)
        for sl in self.plan["slices"]:
            self.assertIn(sl["id"], text)
            for path in sl["allowed_paths"]:
                self.assertIn(path, text)
        self.assertEqual(list(self.folder.iterdir()), [self.spec])

    def test_literal_paths_and_expected_values_remain_distinguishable(self):
        sl = self.plan["slices"][0]
        sl["allowed_paths"] = ["src/a <b>.py", "src/a\t<b>.py", r"src/a\t<b>.py"]
        criteria = self.plan["acceptance_criteria"]
        runtime = criteria[1]
        runtime["expected_runtime_value"] = "x <y>"
        for index, value in enumerate(("x\n<y>", r"x\n<y>", "x\r<y>", "x\r\n<y>"), start=4):
            ac_id = f"AC-{index}"
            criteria.append(dict(runtime, id=ac_id, expected_runtime_value=value))
            sl["ac_ids"].append(ac_id)
        self.spec.write_text(json.dumps(self.plan))
        page = self.folder / "spec.html"
        text = self.gate("--format", "markdown", "--brief-out", page)
        html = page.read_text()
        for path in ("src/a <b>.py", r"src/a\t<b>.py", r"src/a\\t<b>.py"):
            self.assertIn(path, text)
            self.assertIn(escape(path), html)
        for ac_id, value in (("AC-2", "x <y>"), ("AC-4", r"x\n<y>"), ("AC-5", r"x\\n<y>"),
                             ("AC-6", r"x\r<y>"), ("AC-7", r"x\r\n<y>")):
            line = next(line for line in text.splitlines() if line.startswith(f"- {ac_id} ·"))
            self.assertIn(value, line)
            self.assertIn(escape(value), html)

    def test_state_and_brief_require_separate_paths(self):
        for page, state in (("spec.html", "spec.html"), ("plan.html", "PLAN.html"),
                            ("a.html", "a.html/state.json"), ("b.json/brief.html", "b.json"),
                            ("c.html", "C.html/state.json"), ("café.html", "cafe\u0301.html")):
            with self.subTest(page=page, state=state):
                result = subprocess.run(
                    [sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--spec", self.spec,
                     "--init-state", self.folder / state, "--brief-out", self.folder / page],
                    cwd=self.repo, text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.strip(), "spec_gate error: Choose a separate path for --brief-out")
                self.assertFalse((self.folder / page).exists())
                self.assertFalse((self.folder / state).exists())

    def test_group_checks_by_method_even_if_prompt_text_matches(self):
        runtime, manual = self.plan["acceptance_criteria"][1:]
        manual["evidence_prompt"] = runtime["evidence_prompt"]
        self.plan["acceptance_criteria"].extend([
            dict(runtime, id="AC-4", evidence_prompt=runtime["evidence_prompt"].replace(" ", "\t", 1)),
            dict(runtime, id="AC-5"),
        ])
        self.plan["slices"][0]["ac_ids"].extend(["AC-4", "AC-5"])
        self.spec.write_text(json.dumps(self.plan))
        text = self.gate("--format", "markdown")
        self.assertIn("- AC-2, AC-5 · " + runtime["evidence_prompt"], text)
        self.assertIn("- AC-3 · " + manual["evidence_prompt"], text)
        self.assertIn("- AC-4 · ", text)

    def test_html_is_explicit_and_cannot_trigger_approval(self):
        page = self.folder / "spec.html"
        text = self.gate("--format", "markdown", "--brief-out", page)
        digest = hashlib.sha256(self.spec.read_bytes()).hexdigest()
        self.assertIn(digest, text)
        self.assertIn(digest[:12], page.read_text())
        self.assertNotIn("<html", text)
        self.assertFalse(self.state.exists())
        self.plan["title"] = "New proposal"
        self.spec.write_text(json.dumps(self.plan))
        updated = self.gate("--format", "markdown")
        self.assertIn("New proposal", updated)
        self.assertNotIn(page.name, updated)
        self.assertNotIn("New proposal", page.read_text())
        page.write_text("Unrelated file")
        self.assertEqual(self.gate("--format", "markdown", "--brief-out", page, expected=1), "")
        self.assertEqual(page.read_text(), "Unrelated file")

    def test_warnings_and_sensitive_paths_survive_markdown_escaping(self):
        self.plan["slices"][0]["allowed_paths"] = ["db/migrations/foo.sql"]
        self.plan["title"] = "<img src=x> [fake](https://example.org)"
        self.plan["acceptance_criteria"][0]["statement"] = "Keep | pipes and\n## no extra heading"
        self.spec.write_text(json.dumps(self.plan))
        text = self.gate("--format", "markdown")
        self.assertIn("db migration", text)
        self.assertIn("passive layers", text)
        self.assertIn("Requires human confirmation", text)
        self.assertIn(r"Keep \| pipes", text)
        for token in ("<img", "[fake](", "\n## no extra heading"):
            self.assertNotIn(token, text)

    def test_failed_or_nonplanning_operations_do_not_ask_for_approval(self):
        args = ("--format", "markdown")
        page = self.folder / "spec.html"
        context = self.folder / "review.json"
        digest = hashlib.sha256(self.spec.read_bytes()).hexdigest()
        for mode in (("--export-pr-context", context), ("--record-approval", self.state, digest),
                     ("--check-approval", self.state)):
            self.assertEqual(self.gate(*args, *mode, expected=2), "")
        self.spec.write_text("{}")
        failed = self.gate(*args, "--init-state", self.state, "--brief-out", page, expected=2)
        self.assertIn("Spec validation failed", failed)
        self.assertNotIn("Do you approve", failed)
        self.assertEqual(list(self.folder.iterdir()), [self.spec])
