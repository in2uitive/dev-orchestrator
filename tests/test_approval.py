"""Feature resume must use explicit approval for the exact spec shown to the user."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import BUILD_SCRIPTS, _init_repo, _sample_spec


class TestFeatureApproval(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        _init_repo(self.repo)
        self.payload = _sample_spec()
        feature = self.repo / ".harness/features" / self.payload["slug"]
        feature.mkdir(parents=True)
        self.spec = feature / "spec.json"
        self.state = feature / "state.json"
        self.spec.write_text(json.dumps(self.payload))
        self.initial = self.gate("--init-state", self.state)
        self.digest = hashlib.sha256(self.spec.read_bytes()).hexdigest()

    def gate(self, *args, expected=0) -> dict:
        proc = subprocess.run(
            [sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--spec", self.spec, *args],
            cwd=self.repo, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        self.assertTrue(proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    def test_interrupted_before_confirmation_cannot_resume(self) -> None:
        self.assertEqual(self.initial["spec_sha256"], self.digest)
        before = self.state.read_bytes()
        report = self.gate("--check-approval", self.state, expected=2)
        self.assertIn("approval", " ".join(report["errors"]))
        self.assertEqual(self.state.read_bytes(), before)

    def test_approval_survives_resume_but_not_a_spec_edit(self) -> None:
        self.gate("--record-approval", self.state, self.digest)
        self.gate("--check-approval", self.state)
        before = self.state.read_bytes()
        self.payload["slices"][0]["allowed_paths"].append("api.py")
        self.spec.write_text(json.dumps(self.payload))
        self.gate("--check-approval", self.state, expected=2)
        self.gate("--record-approval", self.state, self.digest, expected=2)
        self.assertEqual(self.state.read_bytes(), before)
        revised = self.gate()["spec_sha256"]
        self.gate("--record-approval", self.state, revised)
        self.gate("--check-approval", self.state)

    def test_legacy_state_requires_confirmation_and_retains_progress(self) -> None:
        state = json.loads(self.state.read_text())
        state.pop("approved_spec_sha256", None)
        state["slices"][0].update(status="committed", commit_sha=state["baseline_sha"])
        state["slices"][1].update(status="in_progress", retries=2)
        state["current_slice_id"] = "SLICE-2"
        self.state.write_text(json.dumps(state))
        self.gate("--check-approval", self.state, expected=2)
        self.gate("--init-state", self.state, expected=2)
        self.gate("--record-approval", self.state, self.digest)
        self.gate("--check-approval", self.state)
        self.assertEqual(json.loads(self.state.read_text()), {**state, "approved_spec_sha256": self.digest})

    def test_invalid_state_does_not_overwrite_the_spec(self) -> None:
        before = self.spec.read_bytes()
        self.gate("--record-approval", self.spec, self.digest, expected=2)
        self.assertEqual(self.spec.read_bytes(), before)

    def test_mismatched_slice_history_cannot_be_approved(self) -> None:
        before = self.state.read_bytes()
        self.payload["slices"][1]["id"] = "SLICE-3"
        self.spec.write_text(json.dumps(self.payload))
        revised = self.gate()["spec_sha256"]
        self.gate("--record-approval", self.state, revised, expected=2)
        self.assertEqual(self.state.read_bytes(), before)

    def test_malformed_fields_block_approval_without_a_traceback(self):
        original = self.spec.read_bytes()
        before = self.state.read_bytes()
        for section, field, invalid in (
            (None, "tier", []),
            ("acceptance_criteria", "kind", {}),
            ("acceptance_criteria", "verification_type", []),
            ("acceptance_criteria", "verify_command", "python 'bad"),
            ("acceptance_criteria", "expected_stdout_regex", "("),
            ("acceptance_criteria", "expected_stdout_regex", 3),
            ("slices", "ac_ids", [["AC-1"]]),
            ("slices", "ac_ids", ["AC-1", "AC-2", "AC-1"]),
        ):
            with self.subTest(field=field, value=invalid):
                data = json.loads(original)
                target = data[section][0] if section else data
                target[field] = invalid
                self.spec.write_text(json.dumps(data))
                report = self.gate(expected=2)
                self.assertIn(field, " ".join(report["errors"]))
                self.assertEqual(self.state.read_bytes(), before)
