"""Prove that release handoffs refer to real commits in the intended order."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import BUILD_SCRIPTS, _git, _init_repo, _sample_spec


class TestReleaseHistory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.baseline = _init_repo(self.repo)
        self.artifacts = self.repo / ".harness/features/work"
        self.artifacts.mkdir(parents=True)
        self.spec = self.artifacts / "spec.json"
        self.state = self.artifacts / "state.json"
        self.spec.write_text(json.dumps(_sample_spec("work")))
        command = [sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--spec", self.spec,
                   "--repo", self.repo]
        init = json.loads(subprocess.check_output([*command, "--init-state", self.state]))
        subprocess.check_output([*command, "--record-approval", self.state, init["spec_sha256"]])

    def release(self, *args, expected=0):
        before = self.state.read_bytes()
        proc = subprocess.run(
            [sys.executable, BUILD_SCRIPTS / "release_gate.py", "--repo", self.repo,
             "--state", self.state, "--spec", self.spec, *args], text=True, capture_output=True,
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        if expected:
            self.assertEqual(self.state.read_bytes(), before)
        return json.loads(proc.stdout)

    def commit(self, name="src/app.py"):
        (self.repo / name).write_text("pass\n")
        _git(self.repo, "add", "--", name)
        _git(self.repo, "commit", "-m", "implement")
        return _git(self.repo, "rev-parse", "HEAD")

    def mark(self, sha, slice_id="SLICE-1", expected=0):
        return self.release("--mark-committed", slice_id, "--commit-sha", sha, expected=expected)

    def test_rejects_fabricated_baseline_out_of_order_and_blocked_commits(self):
        self.mark(self.baseline, expected=2)
        sha = self.commit()
        for invalid in ("f" * 40, "HEAD", self.baseline):
            with self.subTest(sha=invalid):
                self.mark(invalid, expected=2)
        self.mark(sha, "SLICE-2", expected=2)
        data = json.loads(self.state.read_text())
        data["slices"][0].update(status="blocked", retries=3)
        self.state.write_text(json.dumps(data))
        self.mark(sha, expected=2)

    def test_no_overwriting_or_reusing_a_recorded_commit(self):
        first = self.commit()
        self.mark(first)
        saved = self.state.read_bytes()
        self.assertEqual(self.mark(first)["next_slice_id"], "SLICE-2")
        self.assertEqual(self.state.read_bytes(), saved)
        self.mark(first, "SLICE-2", expected=2)
        second = self.commit("src/ui.py")
        self.mark(second, expected=2)
        self.mark(second, "SLICE-2")
        self.assertTrue(self.release()["ready"])
        self.commit("src/unreviewed.py")
        self.assertFalse(self.release(expected=2)["ready"])

    def test_wrong_branch_and_stale_spec_do_not_advance(self):
        sha = self.commit()
        _git(self.repo, "switch", "-c", "wrong-branch")
        self.mark(sha, expected=2)
        _git(self.repo, "switch", "main")
        spec = json.loads(self.spec.read_text())
        spec["slices"].reverse()
        self.spec.write_text(json.dumps(spec))
        self.mark(sha, expected=2)

    def test_corrupted_state_never_reports_release_ready(self):
        data = json.loads(self.state.read_text())
        for change in ({"slices": []}, {"slug": "unrelated"}, {"current_slice_id": None},
                       {"baseline_sha": "no-such-commit"}, {"branch": None}, {"tier": "unknown"}):
            with self.subTest(change=change):
                self.state.write_text(json.dumps({**data, **change}))
                report = self.release(expected=2)
                self.assertFalse(report["ready"])
                self.assertTrue(report["errors"])

    def test_deleted_sensitive_rename_source_still_needs_rollback(self):
        # Move an existing auth file out of its sensitive directory.
        auth = self.repo / "src/auth"
        auth.mkdir()
        (auth / "login.py").write_text("a = 1\n" * 20)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "seed existing login")
        data = json.loads(self.state.read_text())
        data["baseline_sha"] = _git(self.repo, "rev-parse", "HEAD")
        self.state.write_text(json.dumps(data))
        _git(self.repo, "mv", "src/auth/login.py", "src/util.py")
        _git(self.repo, "commit", "-m", "move")
        self.mark(_git(self.repo, "rev-parse", "HEAD"))
        self.mark(self.commit("src/ui.py"), "SLICE-2")
        report = self.release(expected=2)
        self.assertIn("src/auth/login.py", report["risk_surfaces"]["auth_or_billing"])
        empty = self.artifacts / "empty.patch"
        empty.write_text("")
        self.assertFalse(self.release("--diff-file", empty, expected=2)["ready"])

    def test_empty_commit_does_not_complete_a_slice(self):
        _git(self.repo, "commit", "--allow-empty", "-m", "empty")
        self.mark(_git(self.repo, "rev-parse", "HEAD"), expected=2)

    def test_bug_handoff_requires_a_matching_reproduction(self):
        bug = self.repo / ".harness/bugs/work"
        bug.parent.mkdir()
        self.artifacts.rename(bug)
        self.state = bug / "state.json"
        self.spec = bug / "spec.json"
        state = json.loads(self.state.read_text())
        state["approved_spec_sha256"] = None
        self.state.write_text(json.dumps(state))
        first = self.commit()
        self.mark(first, expected=2)
        for baseline, verified in ((first, True), (self.baseline, False), (self.baseline, True)):
            (bug / "repro.json").write_text(json.dumps({"baseline_sha": baseline, "repro_verified": verified}))
            self.mark(first, expected=0 if verified and baseline == self.baseline else 2)
