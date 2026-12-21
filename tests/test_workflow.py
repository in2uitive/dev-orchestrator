"""The handoff CLI must be read-only by default and explicit about retry recovery."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import ROOT, BUILD_SCRIPTS, _git, _init_repo, _sample_spec

CLI = ROOT / "scripts/workflow.py"


class TestWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "target"
        self.sha = _init_repo(self.repo)
        self.folder = self.repo / ".harness/features/checkout"
        self.folder.mkdir(parents=True)
        self.state = self.folder / "state.json"
        self.spec = self.folder / "spec.json"
        spec = _sample_spec("checkout")
        spec["acceptance_criteria"][0]["verify_command"] = (
            f'"{sys.executable}" -c "open(\'executed\', \'w\').close()"'
        )
        self.spec.write_text(json.dumps(spec))
        self.gate = [sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--repo", self.repo,
                     "--spec", self.spec]
        self.digest = json.loads(subprocess.check_output([*self.gate, "--init-state", self.state]))["spec_sha256"]

    def approve(self):
        subprocess.check_output([*self.gate, "--record-approval", self.state, self.digest])

    def invoke(self, *args, expected=0):
        proc = subprocess.run([sys.executable, CLI, *args, "--repo", self.repo, "--format", "json"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        return json.loads(proc.stdout)

    def status(self):
        before = self.state.read_bytes()
        result = self.invoke("status", "--feature", "checkout")["workflows"][0]
        self.assertEqual(self.state.read_bytes(), before)
        self.assertFalse((self.repo / "executed").exists())
        return result

    def block(self):
        state = json.loads(self.state.read_text())
        state["slices"][0].update(status="blocked", retries=3, last_failure="AC-1 failed")
        self.state.write_text(json.dumps(state))

    def complete(self):
        self.approve()
        state = json.loads(self.state.read_text())
        for row, name in zip(state["slices"], ("src/app.py", "src/ui.py")):
            (self.repo / name).write_text("pass\n")
            _git(self.repo, "add", "--", name)
            _git(self.repo, "commit", "-m", row["id"])
            row.update(status="committed", commit_sha=_git(self.repo, "rev-parse", "HEAD"))
        state["current_slice_id"] = None
        self.state.write_text(json.dumps(state))

    def test_completed_feature_becomes_history_only_in_inventory_after_later_commits(self):
        self.complete()
        before = self.state.read_bytes()
        self.assertEqual(self.invoke("status")["workflows"][0]["next_step"], "release")
        for value in ("a", "b"):
            (self.repo / "src/ui.py").write_text(value + "\n")
            _git(self.repo, "commit", "-am", "New work")
        current = self.folder.parent / "current"
        current.mkdir()
        (current / "spec.json").write_text(json.dumps(_sample_spec("current")))
        rows = self.invoke("status")["workflows"]
        self.assertEqual({row["slug"]: row["next_step"] for row in rows},
                         {"checkout": "history", "current": "initialize"})
        self.assertEqual(rows[0]["committed"], 2)
        self.assertEqual(rows[0]["branch"], "main")
        markdown = subprocess.check_output([sys.executable, CLI, "status", "--repo", self.repo], text=True)
        self.assertIn("history", markdown.lower())
        self.invoke("status", "--feature", "checkout", expected=2)
        self.assertEqual(self.state.read_bytes(), before)

    def test_completed_bug_on_another_branch_is_history_only_in_inventory(self):
        self.complete()
        bug = self.repo / ".harness/bugs/checkout"
        bug.parent.mkdir()
        self.folder.rename(bug)
        (bug / "repro.json").write_text(json.dumps({"repro_verified": True, "baseline_sha": self.sha}))
        _git(self.repo, "switch", "-c", "elsewhere")
        row = self.invoke("status")["workflows"][0]
        self.assertEqual((row["kind"], row["next_step"]), ("bug", "history"))
        self.invoke("status", "--bug", "checkout", expected=2)
        self.invoke("retry", "--bug", "checkout", "--slice", "SLICE-1", "--confirmed", expected=2)

    def test_inventory_still_rejects_active_work_on_another_branch_and_invalid_history(self):
        _git(self.repo, "switch", "-c", "elsewhere")
        self.invoke("status", expected=2)
        _git(self.repo, "switch", "main")
        self.complete()
        _git(self.repo, "switch", "elsewhere")
        state = json.loads(self.state.read_text())
        for change in ({"retries": -1}, {"commit_sha": self.sha}):
            with self.subTest(change=change):
                row = dict(state["slices"][0], **change)
                self.state.write_text(json.dumps({**state, "slices": [row, state["slices"][1]]}))
                result = self.invoke("status", expected=2)["workflows"][0]
                self.assertEqual(result["next_step"], "inspect")
        del state["branch"]
        self.state.write_text(json.dumps(state))
        self.invoke("status", expected=2)

    def test_handoff_and_approval_never_run_commands(self):
        self.assertEqual(self.status()["next_step"], "approve_spec")
        self.approve()
        self.assertEqual(self.status()["next_step"], "build")
        (self.repo / "src/app.py").write_text("changed\n")
        self.assertEqual(self.status()["next_step"], "guard")
        subprocess.check_output([sys.executable, BUILD_SCRIPTS / "slice_guard.py", "--repo", self.repo,
                                 "--spec", self.spec, "--slice", "SLICE-1",
                                 "--out", self.folder / "slice-guard-SLICE-1.json"])
        self.assertEqual(self.status()["next_step"], "verify")
        (self.repo / "src/app.py").write_text("edited again\n")
        status = self.status()
        self.assertEqual(status["reports"]["guard"], "stale")
        self.assertEqual(status["next_step"], "guard")
        self.spec.write_text(self.spec.read_text() + "\n")
        self.assertEqual(self.status()["next_step"], "approve_spec")

    def test_status_lists_bugs_and_features_separately_without_leaking_proof(self):
        bug = self.repo / ".harness/bugs/checkout"
        bug.mkdir(parents=True)
        (bug / "spec.json").write_bytes(self.spec.read_bytes())
        (bug / "state.json").write_bytes(self.state.read_bytes())
        status = self.invoke("status")["workflows"]
        self.assertEqual({w["kind"]: w["next_step"] for w in status},
                         {"feature": "approve_spec", "bug": "reproduce"})
        (bug / "repro.json").write_text(json.dumps(
            {"repro_verified": True, "baseline_sha": self.sha, "proof": "private output"}
        ))
        status = self.invoke("status", "--bug", "checkout")["workflows"]
        self.assertEqual(status[0]["next_step"], "build")
        self.assertNotIn("private output", json.dumps(status))

    def test_invalid_entry_does_not_hide_healthy_work(self):
        bad = self.folder.parent / "broken"
        bad.mkdir()
        (bad / "state.json").write_text("{")
        report = self.invoke("status", expected=2)
        self.assertEqual({w["slug"]: w["next_step"] for w in report["workflows"]},
                         {"broken": "inspect", "checkout": "approve_spec"})

    def test_recovery_requires_authorization_and_preserves_progress(self):
        self.approve()
        self.block()
        self.assertEqual(self.status()["next_step"], "replan")
        original = json.loads(self.state.read_text())
        args = ["retry", "--feature", "checkout", "--slice"]
        self.invoke(*args, "SLICE-1", expected=2)
        self.invoke(*args, "SLICE-2", "--confirmed", expected=2)
        self.assertEqual(json.loads(self.state.read_text()), original)
        self.invoke(*args, "SLICE-1", "--confirmed")
        original["slices"][0].update(status="in_progress", retries=0, previous_failures=3, last_failure=None)
        self.assertEqual(json.loads(self.state.read_text()), original)
        self.invoke(*args, "SLICE-1", "--confirmed", expected=2)
        self.assertEqual(self.status()["failures"], 3)

    def test_wrong_branch_and_unapproved_revision_cannot_be_retried(self):
        self.block()
        args = ["retry", "--feature", "checkout", "--slice", "SLICE-1", "--confirmed"]
        self.invoke(*args, expected=2)
        self.approve()
        _git(self.repo, "switch", "-c", "elsewhere")
        before = self.state.read_bytes()
        self.invoke(*args, expected=2)
        self.invoke("status", "--feature", "checkout", expected=2)
        self.assertEqual(self.state.read_bytes(), before)

    def test_state_lock_prevents_approval_or_retry_from_overwriting_progress(self):
        self.approve()
        self.block()
        before = self.state.read_bytes()
        self.state.with_name("state.json.lock").mkdir()
        self.invoke("retry", "--feature", "checkout", "--slice", "SLICE-1", "--confirmed", expected=2)
        proc = subprocess.run([*self.gate, "--record-approval", self.state, self.digest],
                              text=True, capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("locked", proc.stderr)
        self.assertEqual(self.state.read_bytes(), before)

    def test_missing_required_retry_count_is_reported_safely(self):
        self.approve()
        state = json.loads(self.state.read_text())
        del state["slices"][0]["retries"]
        self.state.write_text(json.dumps(state))
        self.invoke("status", "--feature", "checkout", expected=2)

    def test_traversal_symlink_and_corrupt_state_are_refused(self):
        self.invoke("status", "--feature", "../checkout", expected=2)
        (self.folder.parent / "redirect").symlink_to(self.folder)
        self.invoke("status", "--feature", "redirect", expected=2)
        self.state.write_text('{"slug": "checkout", "slices": []}')
        self.invoke("status", "--feature", "checkout", expected=2)

    def test_status_includes_untracked_changes_even_if_git_hides_them_by_default(self):
        self.approve()
        _git(self.repo, "config", "status.showUntrackedFiles", "no")
        (self.repo / "src/new.py").write_text("pass\n")
        self.assertEqual(self.status()["next_step"], "guard")
