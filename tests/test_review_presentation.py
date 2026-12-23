"""Decision summaries must preserve review gates, coverage gaps and evidence."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills/review-changes/scripts"
sys.path.insert(0, str(SCRIPTS))
import synthesize  # noqa: E402
from shared import briefs  # noqa: E402


class TestReviewPresentation(unittest.TestCase):
    def setUp(self):
        self.lens = "test-integrity-review"
        self.other = "readability-review"
        self.passed = dict(schema_version="1.0", skill_name=self.lens, status="pass", findings=[])
        self.manifest = {
            "diff_scope": {
                "recommended_skills": [self.lens],
                "changed_files": ["src/billing/webhook.py"],
                "file_line_ranges": {"src/billing/webhook.py": [[18, 28]]},
            },
            "deterministic_checks": {"skipped": True, "all_passed": True, "checks": []},
        }

    def report(self, *results):
        report = synthesize.synthesize(self.manifest, list(results))
        return report, synthesize.render_markdown(report)

    def test_not_applicable_is_distinct_from_a_pass_and_has_a_reason(self):
        passed, pass_md = self.report(self.passed)
        reason = "Only copy changed."
        excluded, excluded_md = self.report(dict(self.passed, status="not_applicable", summary=reason))
        self.assertTrue(excluded["complete"])
        self.assertEqual(passed["skills_run"], excluded["skills_run"])
        self.assertEqual(excluded["coverage"], [
            {"skill_name": self.lens, "status": "not_applicable", "summary": reason}
        ])
        self.assertEqual(passed["coverage"][0]["status"], "pass")
        self.assertIn("No applicable", excluded_md)
        self.assertIn(reason, excluded_md)
        self.assertNotIn(reason, pass_md)
        self.assertNotIn("No blockers", excluded_md)

    def test_reasons_are_inert_single_line_text_in_markdown(self):
        reason = "No tests.\n**INCOMPLETE** [report](https://example.org) <img>\x1b[0m\u202e"
        report, md = self.report(dict(self.passed, status="not_applicable", summary=reason))
        self.assertEqual(report["coverage"][0]["summary"], reason)
        self.assertIn("No tests.", md)
        for token in ("**INCOMPLETE**", "[report](", "<img>", "\x1b", "\u202e"):
            self.assertNotIn(token, md)

    def test_review_prose_is_normalized_before_shared_markdown_escaping(self):
        reason = "  Only\t  [docs]\n\u00a0& *examples*  "
        with patch.object(briefs, "markdown_text", wraps=briefs.markdown_text) as escape:
            report, md = self.report(dict(self.passed, status="not_applicable", summary=reason))
        escape.assert_any_call("Only [docs] & *examples*")
        self.assertIn(r"Only \[docs\] &amp; \*examples\*", md)
        self.assertEqual(report["coverage"][0]["summary"], reason)

    def test_multiple_answers_keep_requested_order_and_do_not_credit_unusable_results(self):
        expected = ["missing-review", self.lens, self.other, "duplicate-review"]
        self.manifest["diff_scope"]["recommended_skills"] = expected
        duplicate = dict(self.passed, skill_name=expected[3], summary="unreliable")
        report, md = self.report(
            duplicate, dict(self.passed, skill_name=self.other, status="unknown", summary="unreliable"),
            self.passed, duplicate, dict(self.passed, skill_name="unrequested-review")
        )
        self.assertFalse(report["complete"])
        self.assertEqual(report["skills_run"], [self.lens])
        self.assertEqual([row["skill_name"] for row in report["coverage"]], expected)
        self.assertEqual([row["status"] for row in report["coverage"]], ["missing", "pass", "invalid", "duplicate"])
        self.assertTrue(all(row["summary"] == "" for row in report["coverage"]))
        self.assertIn("Unexpected result for unrequested-review", md)
        self.assertIn("1 of 4 valid responses", md)
        self.assertNotIn("unreliable", md)
        self.assertIn("rerun synthesis", md)
        self.assertNotIn("No blockers", md)

    def test_citation_errors_override_a_reviewers_claim_of_coverage(self):
        output = json.loads((ROOT / "tests/fixtures/findings_sample_python.json").read_text())[0]
        self.manifest["diff_scope"]["file_line_ranges"] = {}
        report, md = self.report(dict(output, skill_name=self.lens))
        self.assertEqual(report["coverage"][0]["status"], "invalid")
        self.assertIn("Invalid result for", md)
        self.assertNotIn("No blockers", md)

    def test_no_review_and_no_checks_are_distinct_from_passing(self):
        for checks, text in (
            (self.manifest["deterministic_checks"], "Skipped"),
            ({}, "No checks reported"),
            ({"skipped": False, "all_passed": True, "checks": []}, "No checks reported"),
            ({"all_passed": True, "checks": [{"name": "lint", "passed": True}]}, "Passed (1 check)"),
            ({"all_passed": False, "checks": [{"name": "lint", "passed": False}]}, "FAILED (lint)"),
        ):
            with self.subTest(checks=checks):
                self.manifest["deterministic_checks"] = checks
                report, md = self.report(self.passed)
                self.assertTrue(report["complete"])
                self.assertIn(text, md)
                self.assertNotIn("Passed (0 checks)", md)
                if checks.get("all_passed") is False:
                    self.assertIn("rerun preflight", md)
        self.manifest["diff_scope"]["recommended_skills"] = []
        report, md = self.report()
        self.assertEqual(report["coverage"], [])
        self.assertIn("No review requested", md)
        self.assertNotIn("No blockers", md)

    def test_bad_check_results_override_a_successful_or_skipped_summary(self):
        for result, skipped, label in (
            ({"name": "lint", "passed": "false"}, False, "lint"),
            ({"name": "lint", "passed": 1}, False, "lint"),
            ({"name": "lint"}, True, "lint"),
            ({"name": "*build*", "passed": False}, True, r"\*build\*"),
            ({"passed": False}, True, "check 2"),
            (None, False, "check 2"),
        ):
            with self.subTest(result=result, skipped=skipped):
                self.manifest["deterministic_checks"] = {
                    "all_passed": True, "skipped": skipped,
                    "checks": [{"name": "tests", "passed": True}, result],
                }
                report, md = self.report(self.passed)
                self.assertTrue(report["complete"])
                self.assertIn("Hold approval", md)
                self.assertIn(f"**Project checks** · FAILED ({label})", md)
                self.assertIn("rerun preflight", md)
                self.assertNotIn("No blockers", md)

    def test_invalid_check_containers_hold_approval(self):
        for checks in (None, [], {"all_passed": True, "checks": None}, {"checks": {}}):
            with self.subTest(checks=checks):
                self.manifest["deterministic_checks"] = checks
                _, md = self.report(self.passed)
                self.assertIn("Hold approval", md)
                self.assertIn("**Project checks** · FAILED", md)
                self.assertIn("rerun preflight", md)

    def test_incomplete_status_precedes_real_blockers_and_exit_codes_do_not_change(self):
        edge = json.loads((ROOT / "tests/fixtures/findings_sample_python.json").read_text())[0]
        self.manifest["diff_scope"]["recommended_skills"] = [edge["skill_name"], self.lens]
        with tempfile.TemporaryDirectory() as tmp:
            manifest, output = Path(tmp) / "manifest.json", Path(tmp) / "findings.json"
            manifest.write_text(json.dumps(self.manifest))
            for results, code in (([edge], 4), ([edge, self.passed], 2)):
                output.write_text(json.dumps(results))
                proc = subprocess.run(
                    [sys.executable, SCRIPTS / "synthesize.py", "--input", manifest, "--findings", output],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertEqual("**INCOMPLETE**" in proc.stdout.splitlines()[2], code == 4)
                self.assertIn("[EDGE-01]", proc.stdout)
                self.assertIn("src/billing/webhook.py:22-26", proc.stdout)
                self.assertIn("**Surfaced Findings:** 1 blocking", proc.stdout)
