"""CLI tests for completed feature and bug telemetry."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills/build-feature/scripts/retro_log.py"


class TestWorkflowTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.log = self.repo / ".harness/telemetry.jsonl"

    def workflow(self, kind: str, count: int = 1) -> Path:
        folder = self.repo / ".harness" / f"{kind}s" / "checkout"
        folder.mkdir(parents=True)
        slices = []
        for index in range(1, count + 1):
            sid = f"SLICE-{index}"
            slices.append({
                "id": sid, "status": "committed", "commit_sha": f"{index:040x}",
                "retries": 0, "previous_failures": 3 if index == 2 else 0,
            })
            snapshot = f"{index:064x}"
            common = {"slug": "checkout", "slice_id": sid, "snapshot": snapshot}
            guard = {
                **common, "passed": True, "total_diff_lines": 12, "hard_violations": [],
                "soft_warnings": [{"type": "nesting_depth", "detail": "private-value"}],
            }
            verification = {
                **common, "all_passed": True,
                "results": [{"ac_id": f"AC-{index}", "status": "PASS", "proof": "private-value"}],
            }
            review = {
                "snapshot": snapshot, "complete": True, "author_mode": "self",
                "counts": {"blocking": 0, "suggestion": 1, "extra": "private-value"},
                "skills_run": ["readability-review"],
                "findings": [{"id": "READ-01", "skills": ["readability-review"],
                              "severity": "suggestion", "evidence": "private-value"}],
            }
            for name, data in (("slice-guard", guard), ("verification", verification), ("review", review)):
                (folder / f"{name}-{sid}.json").write_text(json.dumps(data))
        (folder / "state.json").write_text(json.dumps({
            "slug": "checkout", "current_slice_id": None, "slices": slices,
        }))
        return folder

    def cli(self, *args: str, fail: bool = False) -> dict:
        result = subprocess.run(
            [sys.executable, SCRIPT, "--repo", self.repo, *args],
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 1 if fail else 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        if fail:
            return {}
        return json.loads(result.stdout)

    def ingest(self, kind: str, *args: str, fail: bool = False) -> dict:
        return self.cli("--action", "ingest-workflow", "--kind", kind,
                        "--slug", "checkout", *args, fail=fail)

    def test_features_and_bugs_are_distinct_and_retries_do_not_inflate_stats(self) -> None:
        self.workflow("feature", 2)
        self.workflow("bug")
        result = self.ingest("feature", "--accepted", "SLICE-1:READ-01", "--dismissed", "SLICE-2:READ-01")
        self.assertEqual(result["events_added"], 4)
        before = self.log.read_bytes()
        self.assertEqual(self.ingest("feature")["events_skipped"], 4)
        self.assertEqual(self.log.read_bytes(), before)
        self.assertEqual(self.ingest("bug")["events_added"], 2)
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len({ev["event_id"] for ev in events}), 6)
        self.assertNotIn("private-value", self.log.read_text())
        self.assertNotIn(f"{1:040x}", self.log.read_text())
        stats = self.cli("--action", "stats", "--kind", "feature")
        self.assertEqual(stats["slice_runs"], 2)
        self.assertEqual(stats["first_pass_clean_slices"], 1)
        self.assertEqual(stats["per_skill_signal"][0]["acceptance_rate_pct"], 50.0)
        self.assertEqual(self.cli("--action", "stats", "--kind", "bug")["review_runs"], 1)
        self.assertEqual(self.cli("--action", "stats")["total_events"], 6)

    def test_concurrent_retries_and_partially_written_log(self) -> None:
        self.workflow("bug")
        with ThreadPoolExecutor(max_workers=4) as pool:
            reports = list(pool.map(self.ingest, ["bug"] * 4))
        self.assertEqual(sum(r["events_added"] for r in reports), 2)
        first, second = self.log.read_bytes().splitlines()
        self.log.write_bytes(first + b"\n" + second[:20])
        self.assertEqual(self.ingest("bug")["events_added"], 1)
        self.assertEqual(self.cli("--action", "stats")["total_events"], 2)

    def test_invalid_reports_do_not_partially_ingest(self) -> None:
        folder = self.workflow("feature", 2)
        for name, fields in (
            ("slice-guard-SLICE-2", {"slice_id": "SLICE-1"}),
            ("verification-SLICE-2", {"all_passed": False}),
            ("verification-SLICE-2", {"results": []}),
            ("review-SLICE-2", {"snapshot": "f" * 64}),
            ("review-SLICE-2", {"complete": False}),
            ("review-SLICE-2", {"counts": {"blocking": 1}}),
            ("review-SLICE-2", {"findings": [None]}),
            ("state", {"current_slice_id": "SLICE-1"}),
            ("state", {"slices": [{"id": "SLICE-1", "status": "blocked"}]}),
            ("state", {"slices": [{"id": "../SLICE-1", "status": "committed", "commit_sha": "d" * 40}]}),
        ):
            with self.subTest(name=name, fields=fields):
                path = folder / f"{name}.json"
                old = path.read_bytes()
                path.write_text(json.dumps({**json.loads(old), **fields}))
                self.ingest("feature", fail=True)
                self.assertFalse(self.log.exists())
                path.write_bytes(old)
        (folder / "review-SLICE-2.json").unlink()
        self.ingest("feature", fail=True)
        self.assertFalse(self.log.exists())

    def test_unknown_or_conflicting_finding_decisions_do_not_write(self) -> None:
        self.workflow("bug")
        self.ingest("bug", "--accepted", "SLICE-1:READ-99", fail=True)
        self.ingest("bug", "--accepted", "SLICE-1:READ-01", "--dismissed", "SLICE-1:READ-01", fail=True)
        self.assertFalse(self.log.exists())

    def test_rejects_unsafe_paths(self) -> None:
        folder = self.workflow("bug")
        self.cli("--action", "ingest-workflow", "--kind", "bug", "--slug", "../bugs/checkout", fail=True)
        source = folder / "review-SLICE-1.json"
        other = self.repo / "other.json"
        source.rename(other)
        source.symlink_to(other)
        self.ingest("bug", fail=True)
        self.assertFalse(self.log.exists())
        source.unlink()
        other.rename(source)
        self.log.symlink_to(other)
        self.ingest("bug", fail=True)
        self.assertFalse(other.exists())
