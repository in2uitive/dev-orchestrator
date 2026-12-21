"""Check that the review CLI requires one valid result per requested lens."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "review-changes" / "scripts"
FIXTURES = ROOT / "tests" / "fixtures"


class TestReviewCompletion(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        subprocess.run(
            [sys.executable, str(SCRIPTS / "preflight.py"), "--skip-checks",
             "--diff-file", str(FIXTURES / "sample_python_diff.patch"), "--out-dir", str(self.dir)],
            capture_output=True, check=True,
        )
        self.manifest = self.dir / "manifest.json"
        skills = json.loads(self.manifest.read_text())["diff_scope"]["recommended_skills"]
        self.assertIn("edge-case-and-invariant-review", skills)
        self.passes = [
            {"schema_version": "1.0", "skill_name": skill, "status": "pass", "findings": []}
            for skill in skills
        ]

    def synthesize(self, outputs: list, expected_exit: int) -> dict:
        path = self.dir / "findings.json"
        path.write_text(json.dumps(outputs))
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "synthesize.py"), "--input", str(self.manifest),
             "--findings", str(path), "--format", "json"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, expected_exit, proc.stderr or proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["complete"], expected_exit != 4)
        self.assertEqual(bool(report["review_errors"]), expected_exit == 4)
        return report

    def test_missing_duplicate_and_unrequested_results_are_incomplete(self) -> None:
        other = dict(self.passes[0], skill_name="other-review")
        for label, outputs in (
            ("empty", []),
            ("partial", self.passes[:-1]),
            ("duplicate", self.passes + self.passes[:1]),
            ("unrequested", self.passes + [other]),
        ):
            with self.subTest(label=label):
                report = self.synthesize(outputs, 4)
                if label in ("empty", "partial"):
                    self.assertIn(self.passes[-1]["skill_name"], " ".join(report["review_errors"]))

    def test_invalid_result_cannot_count_towards_coverage(self) -> None:
        for invalid in (
            {"schema_version": "2.0"}, {"status": []}, {"status": "issues_found"},
            {"status": "not_applicable", "summary": " "}, {"findings": [{}]}, {"unknown": True},
        ):
            with self.subTest(invalid=invalid):
                result = dict(self.passes[0], **invalid)
                report = self.synthesize([result] + self.passes[1:], 4)
                self.assertNotIn(result["skill_name"], report["skills_run"])

    def test_quarantine_blocks_even_when_every_reviewer_responds(self) -> None:
        bad = json.loads((FIXTURES / "findings_bad_and_ungrounded.json").read_text())[0]
        others = [r for r in self.passes if r["skill_name"] != bad["skill_name"]]
        report = self.synthesize(others + [bad], 4)
        self.assertEqual(report["counts"]["quarantined"], 3)
        self.assertEqual(report["counts"]["blocking"], 0)
        self.assertNotIn(bad["skill_name"], report["skills_run"])

    def test_missing_reviewer_list_cannot_make_an_empty_review_pass(self) -> None:
        manifest = json.loads(self.manifest.read_text())
        del manifest["diff_scope"]["recommended_skills"]
        self.manifest.write_text(json.dumps(manifest))
        self.synthesize([], 4)

    def test_partial_review_still_surfaces_valid_blockers(self) -> None:
        edge = json.loads((FIXTURES / "findings_sample_python.json").read_text())[0]
        report = self.synthesize([edge], 4)
        self.assertEqual(report["counts"]["blocking"], 1)

    def test_complete_clean_and_explained_not_applicable(self) -> None:
        self.synthesize(self.passes, 0)
        self.passes[0].update(status="not_applicable", summary="No readable code in scope.")
        self.synthesize(self.passes, 0)

    def finding(self, identifier, start=25):
        sample = json.loads((FIXTURES / "findings_sample_python.json").read_text())
        return dict(sample[0]["findings"][1], id=identifier, line_range=[start, start])

    def test_invalid_finding_ids_are_quarantined_before_release(self) -> None:
        for invalid in ("", "EDGE:1", "EDGE 1", "ÉDGE", "EDGE\n", "x" * 81, 23, []):
            with self.subTest(identifier=invalid):
                self.passes[0].update(status="issues_found", findings=[self.finding(invalid)])
                report = self.synthesize(self.passes, 4)
                self.assertEqual(report["counts"]["quarantined"], 1)
                self.assertFalse(report["findings"])
                self.assertIn("id", report["quarantined"][0]["detail"])

    def test_oversize_skill_name_cannot_reach_telemetry(self) -> None:
        manifest = json.loads(self.manifest.read_text())
        manifest["diff_scope"]["recommended_skills"][0] = self.passes[0]["skill_name"] = "x" * 81
        self.manifest.write_text(json.dumps(manifest))
        self.synthesize(self.passes, 4)

    def test_duplicate_surfaced_ids_are_ambiguous_within_or_across_lenses(self) -> None:
        for same_lens in (True, False):
            with self.subTest(same_lens=same_lens):
                outputs = [dict(result) for result in self.passes]
                a, b = self.finding("EDGE-01", 22), self.finding("EDGE-01", 25)
                outputs[0].update(status="issues_found", findings=[a, b] if same_lens else [a])
                if not same_lens:
                    outputs[1].update(status="issues_found", findings=[b])
                report = self.synthesize(outputs, 4)
                self.assertIn("EDGE-01", " ".join(report["review_errors"]))

    def test_overlapping_citations_can_still_merge_to_one_id(self) -> None:
        for response in self.passes[:2]:
            response.update(status="issues_found", findings=[self.finding("EDGE-01")])
        report = self.synthesize(self.passes, 0)
        self.assertEqual(report["counts"]["deduplicated"], 1)
        self.assertEqual(len(report["findings"]), 1)

    def test_valid_ids_round_trip_through_workflow_decisions(self) -> None:
        short, long = "1", "EDGE_a-Z" + "0" * 72
        self.passes[0].update(status="issues_found",
                              findings=[self.finding(short, 22), self.finding(long, 25)])
        manifest = json.loads(self.manifest.read_text())
        manifest["snapshot"] = "a" * 64
        self.manifest.write_text(json.dumps(manifest))
        review = self.synthesize(self.passes, 0)
        folder = self.dir / ".harness/features/example"
        folder.mkdir(parents=True)
        common = {"slug": "example", "slice_id": "SLICE-1", "snapshot": manifest["snapshot"]}
        records = {
            "state": {"slug": "example", "current_slice_id": None,
                      "slices": [{"id": "SLICE-1", "status": "committed", "retries": 0, "commit_sha": "1" * 40}]},
            "slice-guard-SLICE-1": {**common, "passed": True, "total_diff_lines": 10},
            "verification-SLICE-1": {**common, "all_passed": True, "results": [{"status": "PASS"}]},
            "review-SLICE-1": review,
        }
        for name, record in records.items():
            (folder / f"{name}.json").write_text(json.dumps(record))
        proc = subprocess.run(
            [sys.executable, ROOT / "skills/build-feature/scripts/retro_log.py", "--repo", self.dir,
             "--action", "ingest-workflow", "--kind", "feature", "--slug", "example",
             "--accepted", f"SLICE-1:{short}", "--dismissed", f"SLICE-1:{long}"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = (self.dir / ".harness/telemetry.jsonl").read_text().splitlines()
        outcomes = [item for line in events for item in json.loads(line).get("finding_outcomes", [])]
        self.assertEqual({item["id"]: item["outcome"] for item in outcomes},
                         {short: "accepted", long: "dismissed"})

    def test_same_line_keeps_distinct_titles_and_actions(self) -> None:
        first = dict(self.finding("EDGE-01"), severity="blocking")
        second = dict(first, id="EDGE-02", recommended_action="Record the failed attempt.")
        third = dict(first, id="EDGE-03", title="Missing retry classification")
        self.passes[0].update(status="issues_found", findings=[first, second])
        self.passes[1].update(status="issues_found", findings=[third])
        report = self.synthesize(self.passes, 2)
        self.assertEqual(report["counts"]["blocking"], 3)
        self.assertEqual(report["counts"]["deduplicated"], 0)
        self.assertEqual({f["id"]: f["recommended_action"] for f in report["findings"]},
                         {f["id"]: f["recommended_action"] for f in (first, second, third)})

    def test_true_overlap_preserves_strongest_signal_and_attribution(self) -> None:
        first = dict(self.finding("EDGE-01"), severity="blocking", confidence=0.83,
                     title="Missing retry", recommended_action="Retry safely.", line_range=[22, 25])
        second = dict(first, id="READ-02", severity="suggestion", confidence=0.98,
                      title=" missing   RETRY ", recommended_action=" Retry   safely. ",
                      evidence="No retry loop.", line_range=[25, 26])
        self.passes[0].update(status="issues_found", findings=[first])
        self.passes[1].update(status="issues_found", findings=[second])
        report = self.synthesize(self.passes, 2)
        self.assertEqual(report["counts"]["deduplicated"], 1)
        merged, = report["findings"]
        self.assertEqual((merged["id"], merged["severity"], merged["confidence"]),
                         ("EDGE-01", "blocking", 0.98))
        self.assertEqual(merged["line_range"], [22, 26])
        self.assertCountEqual(merged["skills"], [r["skill_name"] for r in self.passes[:2]])
        for item in (first, second):
            self.assertIn(item["evidence"], merged["evidence"])

    def test_duplicate_ids_cannot_hide_behind_the_same_citation(self) -> None:
        first = self.finding("EDGE-01")
        second = dict(first, title="Different failure path")
        self.passes[0].update(status="issues_found", findings=[first, second])
        report = self.synthesize(self.passes, 4)
        self.assertIn("Duplicate finding ID", " ".join(report["review_errors"]))

    def test_teammate_mode_never_borrows_confidence_from_an_unrelated_finding(self) -> None:
        manifest = json.loads(self.manifest.read_text())
        manifest["author_mode"] = "teammate"
        self.manifest.write_text(json.dumps(manifest))
        speculative = dict(self.finding("EDGE-01"), severity="blocking", confidence=0.3)
        confirmed = dict(self.finding("EDGE-02"), confidence=0.99, title="Missing retry classification")
        self.passes[0].update(status="issues_found", findings=[speculative, confirmed])
        report = self.synthesize(self.passes, 0)
        self.assertEqual([f["id"] for f in report["findings"]], ["EDGE-02"])
        self.assertEqual([f["id"] for f in report["suppressed"]], ["EDGE-01"])

    def test_distinct_code_literals_remain_separate(self) -> None:
        first = dict(self.finding("EDGE-01"), recommended_action="Use `Retry`.")
        second = dict(first, id="EDGE-02", recommended_action="Use `retry`.")
        self.passes[0].update(status="issues_found", findings=[first, second])
        report = self.synthesize(self.passes, 0)
        self.assertEqual(len(report["findings"]), 2)

    def test_bridging_citation_merges_consistently_across_review_order(self) -> None:
        first = dict(self.finding("EDGE-01", 22), confidence=0.99)
        second = dict(self.finding("EDGE-02", 25), confidence=0.91)
        bridge = dict(self.finding("EDGE-03"), line_range=[22, 25], confidence=0.90)
        for findings in ([first, second, bridge], [bridge, second, first]):
            self.passes[0].update(status="issues_found", findings=findings)
            report = self.synthesize(self.passes, 0)
            self.assertEqual(report["counts"]["deduplicated"], 2)
            merged, = report["findings"]
            self.assertEqual((merged["id"], merged["line_range"]), ("EDGE-01", [22, 25]))
