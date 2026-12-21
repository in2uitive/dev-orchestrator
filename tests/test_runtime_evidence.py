"""Exercise runtime verification through the CLI, using real working trees."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from test_build_feature import BUILD_SCRIPTS, _init_repo, _sample_spec


class TestRuntimeEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        _init_repo(self.repo)
        self.spec = _sample_spec()
        self.ac = self.spec["acceptance_criteria"][1]
        self.ac["expected_runtime_value"] = "200 duplicate=true calls=1"
        self.spec["slices"][0]["ac_ids"] = ["AC-2"]
        self.spec["slices"][1]["ac_ids"].append("AC-1")
        self.spec_path = self.repo / ".harness" / "spec.json"
        self.spec_path.parent.mkdir()
        self.evidence = self.spec_path.with_name("evidence.json")
        self.write_spec()

    def write_spec(self):
        self.spec_path.write_text(json.dumps(self.spec), encoding="utf-8")

    def gate(self, *args, expected=0):
        proc = subprocess.run(
            [sys.executable, str(BUILD_SCRIPTS / "verify_gate.py"),
             "--repo", str(self.repo), "--spec", str(self.spec_path), "--slice", "SLICE-1", *args],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def record(self):
        run = self.gate("--begin-evidence")
        return {
            "ac_id": "AC-2", "run_id": run["run_id"], "outcome": "PASS",
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "observed_value": "200 duplicate=true calls=1",
            "proof": "Duplicate checkout returned 200 without a second charge.",
        }

    def verify(self, *records, passed=False, confirm=False):
        self.evidence.write_text(json.dumps(records), encoding="utf-8")
        flags = ["--manual-confirmed", "AC-2"] if confirm else []
        report = self.gate("--evidence", str(self.evidence), *flags, expected=0 if passed else 2)
        self.assertEqual(report["all_passed"], passed)
        self.assertEqual(report["results"][0]["status"], "PASS" if passed else "FAIL")
        return report["results"][0]

    def test_old_failure_from_audit_cannot_pass(self):
        self.verify({"ac_id": "AC-2", "proof": "Checkout still fails with HTTP 500",
                     "recorded_at": "2001-01-01T00:00:00Z"})

    def test_valid_runtime_result_matches_exact_expectation(self):
        record = self.record()
        result = self.verify(record, passed=True)
        self.assertEqual(result["run_id"], record["run_id"])
        self.assertEqual(result["observed_value"], record["observed_value"])

    def test_rejects_stale_future_naive_and_mismatched_records_even_if_confirmed(self):
        record = self.record()
        for field, value in (
            ("recorded_at", "2001-01-01T00:00:00Z"),
            ("recorded_at", (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()),
            ("recorded_at", datetime.now().isoformat()),
            ("run_id", "other"), ("ac_id", "AC-1"), ("outcome", None), ("outcome", "FAIL"),
            ("observed_value", "500"), ("artifact_path", "missing.log"),
        ):
            with self.subTest(field=field, value=value):
                self.verify({**record, field: value}, confirm=True)
        self.verify({**record, "outcome": "FAIL"}, record)

    def test_narrative_evidence_requires_human_confirmation(self):
        del self.ac["expected_runtime_value"]
        self.write_spec()
        record = self.record()
        del record["observed_value"]
        self.assertIn("--manual-confirmed", self.verify(record)["detail"])
        self.verify(record, confirm=True, passed=True)

    def test_new_run_and_spec_edits_invalidate_old_evidence(self):
        first = self.record()
        second = self.record()
        self.verify(first)
        self.ac["statement"] = "Check that the second charge is never scheduled."
        self.write_spec()
        self.verify(second)

    def test_editing_tracked_or_untracked_code_invalidates_evidence(self):
        for name in ("src/app.py", "src/new.py"):
            with self.subTest(name=name):
                path = self.repo / name
                path.write_text("a = 1\n")
                record = self.record()
                path.write_text("a = 2\n")
                self.verify(record)

    def test_later_command_cannot_leave_runtime_pass_for_edited_code(self):
        self.spec["slices"][0]["ac_ids"].append("AC-1")
        self.spec["slices"][1]["ac_ids"].remove("AC-1")
        self.spec["acceptance_criteria"][0]["verify_command"] = (
            f'"{sys.executable}" -c "from pathlib import Path; '
            "Path('src/app.py').write_text('changed'); print('AC1_OK')\""
        )
        self.write_spec()
        self.evidence.write_text(json.dumps([self.record()]))
        result = self.gate("--evidence", str(self.evidence), expected=2)
        self.assertEqual([(r["ac_id"], r["status"]) for r in result["results"]],
                         [("AC-2", "FAIL"), ("AC-1", "PASS")])
        self.assertIn("mismatched", result["results"][0]["detail"])

    def test_expired_run_cannot_accept_a_current_timestamp(self):
        record = self.record()
        run_file, = (self.repo / ".harness/evidence-runs").glob("*.json")
        run = json.loads(run_file.read_text())
        run["started_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        run_file.write_text(json.dumps(run))
        self.assertIn("one-hour", self.verify(record)["detail"])

    def test_spec_gate_rejects_blank_or_nonstring_expectation(self):
        for invalid in (" ", 200):
            self.ac["expected_runtime_value"] = invalid
            self.write_spec()
            proc = subprocess.run([sys.executable, str(BUILD_SCRIPTS / "spec_gate.py"),
                                   "--spec", str(self.spec_path)], text=True, capture_output=True)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("expected_runtime_value", proc.stdout)
