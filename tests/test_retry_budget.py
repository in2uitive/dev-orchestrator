"""Managed slices share one persistent limit across guard and verification failures."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import BUILD_SCRIPTS, _init_repo, _sample_spec


class TestRetryBudget(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        _init_repo(self.repo)
        self.directory = self.repo / ".harness"
        self.directory.mkdir()
        self.spec = self.directory / "spec.json"
        self.state = self.directory / "state.json"
        self.runs = self.directory / "runs"
        self.ready = self.directory / "ready"
        # Both ACs fail until the implementation is ready. One verification costs one attempt.
        spec = _sample_spec()
        for ac in spec["acceptance_criteria"][:2]:
            ac.update(
                verification_type="command",
                verify_command=(
                    f'"{sys.executable}" -c "from pathlib import Path; '
                    "Path('.harness/runs').open('a').write('x'); print('AC1_OK'); "
                    "raise SystemExit(not Path('.harness/ready').exists())\""
                ),
            )
        self.spec.write_text(json.dumps(spec))
        subprocess.run(
            [sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--spec", self.spec,
             "--repo", self.repo, "--init-state", self.state],
            check=True, capture_output=True,
        )

    def gate(self, script: str, expected: int, *args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, BUILD_SCRIPTS / script, "--spec", self.spec, "--repo", self.repo,
             "--slice", "SLICE-1", "--state", self.state, *args],
            text=True, capture_output=True,
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        if expected == 1:
            self.assertNotIn("Traceback", proc.stderr)
            return {}
        return json.loads(proc.stdout)

    def test_managed_verification_commands_use_shared_state(self) -> None:
        for name in ("verify-ac", "fix-bug"):
            skill = (BUILD_SCRIPTS.parents[1] / name / "SKILL.md").read_text()
            commands = [line for line in skill.replace("\\\n", " ").splitlines()
                        if line.strip().startswith("python3 ") and "verify_gate.py" in line]
            self.assertTrue(commands, name)
            for command in commands:
                self.assertIn("--state ", command, name)

    def test_three_verification_failures_exhaust_even_with_green_guards(self) -> None:
        out = self.directory / "verification.json"
        for attempts in range(1, 4):
            self.assertTrue(self.gate("slice_guard.py", 0)["passed"])
            report = self.gate("verify_gate.py", 4 if attempts == 3 else 2, "--out", str(out))
            self.assertEqual(json.loads(out.read_text()), report)
            self.assertEqual(report["retries"], attempts)
            self.assertEqual(report["retry_budget_exhausted"], attempts == 3)
            self.assertEqual([r["status"] for r in report["results"]], ["FAIL", "FAIL"])
        state = json.loads(self.state.read_text())
        self.assertEqual(state["slices"][0]["status"], "blocked")
        self.assertEqual(state["slices"][0]["retries"], 3)
        self.assertIn("AC-1", state["slices"][0]["last_failure"])
        self.assertEqual(state["slices"][1]["retries"], 0)
        # A blocked slice cannot burn extra attempts or run commands on resume.
        self.ready.touch()
        for script in ("slice_guard.py", "verify_gate.py"):
            self.assertTrue(self.gate(script, 4)["retry_budget_exhausted"])
        self.assertEqual(self.runs.read_text(), "xxxxxx")
        self.assertEqual(json.loads(self.state.read_text()), state)

    def test_guard_and_verification_share_one_custom_cap(self) -> None:
        leak = self.repo / "src" / "unrelated.py"
        leak.write_text("x = 1\n")
        self.assertEqual(self.gate("slice_guard.py", 2, "--max-retries", "2")["retries"], 1)
        leak.unlink()
        self.assertEqual(self.gate("slice_guard.py", 0, "--max-retries", "2")["retries"], 1)
        self.assertEqual(self.gate("verify_gate.py", 4, "--max-retries", "2")["retries"], 2)
        # Going back to the default cap must not silently unblock the slice.
        self.gate("slice_guard.py", 4)

    def test_green_checks_and_evidence_setup_preserve_counter(self) -> None:
        self.gate("verify_gate.py", 2)
        self.ready.touch()
        self.gate("verify_gate.py", 0, "--begin-evidence")
        for script in ("slice_guard.py", "verify_gate.py"):
            report = self.gate(script, 0)
            self.assertEqual(report["retries"], 1)
            self.assertFalse(report["retry_budget_exhausted"])
        self.assertEqual(json.loads(self.state.read_text())["slices"][0]["retries"], 1)

    def test_invalid_state_cannot_launch_commands_or_update_progress(self) -> None:
        state = json.loads(self.state.read_text())
        for bad in (
            {**state, "slug": "different"},
            {**state, "current_slice_id": "SLICE-2"},
            {**state, "slices": []},
            {**state, "slices": [{**state["slices"][0], "retries": -1}]},
        ):
            with self.subTest(state=bad):
                self.state.write_text(json.dumps(bad))
                self.gate("slice_guard.py", 1)
                self.gate("verify_gate.py", 1)
                self.assertFalse(self.runs.exists())
                self.assertEqual(json.loads(self.state.read_text()), bad)

    def test_invalid_budget_options_do_not_consume_an_attempt(self) -> None:
        before = self.state.read_bytes()
        for script in ("slice_guard.py", "verify_gate.py"):
            self.gate(script, 1, "--max-retries", "0")
            self.gate(script, 1, "--out", str(self.state))
        self.assertEqual(self.state.read_bytes(), before)
        self.assertFalse(self.runs.exists())

    def test_verification_cannot_overwrite_progress_changed_by_a_check(self) -> None:
        spec = json.loads(self.spec.read_text())
        concurrent_state = json.loads(self.state.read_text())
        concurrent_state["slices"][0].update(retries=1, last_failure="Other check failed")
        self.directory.joinpath("progress.json").write_text(json.dumps(concurrent_state))
        spec["acceptance_criteria"][0]["verify_command"] = (
            f'"{sys.executable}" -c "from pathlib import Path; '
            "Path('.harness/progress.json').replace('.harness/state.json')\""
        )
        self.spec.write_text(json.dumps(spec))
        self.gate("verify_gate.py", 1)
        self.assertEqual(json.loads(self.state.read_text()), concurrent_state)

    def test_wrong_branch_and_advanced_head_cannot_launch_checks_or_charge_state(self):
        before = self.state.read_bytes()
        for cmd in (("switch", "-c", "other"), ("switch", "main",), ("commit", "--allow-empty", "-m", "later")):
            subprocess.check_output(["git", *cmd], cwd=self.repo, stderr=subprocess.PIPE)
            if cmd == ("switch", "main"):
                continue
            for script in ("verify_gate.py", "slice_guard.py"):
                self.gate(script, 1)
                self.assertEqual(self.state.read_bytes(), before)
                self.assertFalse(self.runs.exists())

    def test_reordered_plan_cannot_charge_a_different_slice(self):
        spec = json.loads(self.spec.read_text())
        spec["slices"].reverse()
        self.spec.write_text(json.dumps(spec))
        self.gate("verify_gate.py", 1)
        self.assertFalse(self.runs.exists())

    def test_unapproved_feature_cannot_run_commands_even_if_ids_match(self):
        folder = self.directory / "features" / json.loads(self.spec.read_text())["slug"]
        folder.mkdir(parents=True)
        self.state = self.state.rename(folder / "state.json")
        self.spec = self.spec.rename(folder / "spec.json")
        self.gate("verify_gate.py", 1)
        self.assertFalse(self.runs.exists())
        spec_gate = [sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--spec", self.spec]
        digest = json.loads(subprocess.check_output(spec_gate))["spec_sha256"]
        subprocess.check_output([*spec_gate, "--record-approval", self.state, digest])
        self.ready.touch()
        self.gate("verify_gate.py", 0)
        self.assertEqual(self.runs.read_text(), "xx")
        self.spec.write_text(self.spec.read_text() + "\n")
        self.gate("verify_gate.py", 1)
        self.assertEqual(self.runs.read_text(), "xx")

    def test_lower_limit_persists_block_without_running_again(self):
        self.gate("verify_gate.py", 2, "--max-retries", "5")
        self.gate("verify_gate.py", 4, "--max-retries", "1")
        self.assertEqual(json.loads(self.state.read_text())["slices"][0]["status"], "blocked")
        self.gate("verify_gate.py", 4, "--max-retries", "5")
        self.assertEqual(self.runs.read_text(), "xx")

    def test_verified_slice_can_be_checked_again_after_edits(self):
        state = json.loads(self.state.read_text())
        state["slices"][0]["status"] = "verified"
        self.state.write_text(json.dumps(state))
        self.gate("verify_gate.py", 2)
        self.assertEqual(json.loads(self.state.read_text())["slices"][0]["status"], "in_progress")

    def test_invalid_final_criterion_cannot_launch_the_first_command(self):
        source = json.loads(self.spec.read_text())
        before = self.state.read_bytes()
        for invalid in ({"expected_stdout_regex": "["}, {"expected_stdout_regex": 12},
                        {"verify_command": "prog '"}, {"verification_type": ["manual"]},
                        {"verification_type": "unknown"}, {"id": "AC-1"}):
            with self.subTest(invalid=invalid):
                spec = json.loads(json.dumps(source))
                spec["acceptance_criteria"][1].update(invalid)
                self.spec.write_text(json.dumps(spec))
                self.gate("verify_gate.py", 1, "--manual-confirmed", "AC-2")
                self.assertFalse(self.runs.exists())
                self.assertEqual(self.state.read_bytes(), before)
