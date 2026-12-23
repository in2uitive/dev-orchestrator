"""Exercise guard, verification, review and commit brief across review edits."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import BUILD_SCRIPTS, REVIEW_SCRIPTS, _git, _init_repo, _sample_spec


class TestReportFreshness(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        _init_repo(self.repo)
        self.work = self.repo / ".harness" / "features" / "test"
        self.work.mkdir(parents=True)
        self.spec = _sample_spec(slug="test", tier="small")
        self.spec["acceptance_criteria"] = self.spec["acceptance_criteria"][:1]
        self.spec["slices"] = [{**self.spec["slices"][0], "ac_ids": ["AC-1"]}]
        self.spec_path = self.work / "spec.json"
        self.spec_path.write_text(json.dumps(self.spec))
        self.args = ["--repo", self.repo, "--spec", self.spec_path, "--slice", "SLICE-1"]
        self.guard = self.work / "guard.json"
        self.verification = self.work / "verification.json"
        self.review = self.work / "review.json"
        self.app = self.repo / "src/app.py"
        self.app.write_text("def hello():\n    return 'hello'\n")
        self.run_gates()

    def cli(self, script, *args, expected=0):
        proc = subprocess.run([sys.executable, script, *args], capture_output=True, text=True,
                              env={**os.environ, "TMPDIR": str(self.repo.parent)})
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return proc

    def preflight(self, expected=0):
        return self.cli(
            REVIEW_SCRIPTS / "preflight.py", "--repo", self.repo, "--scope", "working", "--skip-checks",
            "--slice-guard-report", self.guard, "--new-run", expected=expected,
        )

    def run_gates(self, changed=("src/app.py",)):
        self.cli(BUILD_SCRIPTS / "slice_guard.py", *self.args, "--out", self.guard)
        self.cli(BUILD_SCRIPTS / "verify_gate.py", *self.args, "--out", self.verification)
        manifest = json.loads(self.preflight().stdout)
        self.assertCountEqual(manifest["diff_scope"]["changed_files"], changed)
        outputs = [
            {"schema_version": "1.0", "skill_name": name, "status": "pass", "findings": []}
            for name in manifest["diff_scope"]["recommended_skills"]
        ]
        findings = Path(manifest["findings_path"])
        findings.write_text(json.dumps(outputs))
        self.cli(REVIEW_SCRIPTS / "synthesize.py", "--input", manifest["manifest_path"],
                 "--findings", findings, "--format", "json", "--out", self.review)

    def brief(self, expected=0, *, check_index=False):
        return self.cli(BUILD_SCRIPTS / "audit_brief.py", *self.args, "--slice-guard", self.guard,
                        "--verification", self.verification, "--review", self.review, *(["--check-index"] if check_index else []), expected=expected)

    def test_stage_new_files_without_invalidating_review(self):
        new = self.repo / "src/idempotency.py"
        new.write_text("VALUE = 1\n")
        self.run_gates(["src/app.py", "src/idempotency.py"])
        self.brief()
        _git(self.repo, "add", "src/app.py")
        self.assertIn("staged", self.brief(expected=2, check_index=True).stderr.lower())
        _git(self.repo, "add", "src/idempotency.py")
        self.brief(check_index=True)
        new.write_text("VALUE = 2\n")
        self.brief(expected=2, check_index=True)

    def test_staged_check_does_not_repeat_the_commit_decision(self):
        args = (BUILD_SCRIPTS / "audit_brief.py", *self.args, "--slice-guard", self.guard,
                "--verification", self.verification, "--review", self.review, "--commit-message", "Update greeting")
        self.assertIn("Do you approve", self.cli(*args).stdout)
        _git(self.repo, "add", "src/app.py")
        status = self.cli(*args, "--check-index").stdout
        self.assertIn("Staged files match", status)
        self.assertNotIn("Do you approve", status)
        self.assertFalse(list(self.repo.rglob("*.html")))
        self.assertFalse(list(self.repo.rglob("*.md")))

    def test_partially_staged_content_may_not_differ_from_review(self):
        approved = self.app.read_bytes()
        self.app.write_text("different = True\n")
        _git(self.repo, "add", "src/app.py")
        self.app.write_bytes(approved)
        self.brief()
        self.assertIn("staged", self.brief(expected=2, check_index=True).stderr.lower())
        _git(self.repo, "add", "src/app.py")
        self.brief(check_index=True)
        _git(self.repo, "add", "-f", ".harness/features/test/spec.json")
        self.brief(expected=2, check_index=True)

    def test_index_flags_cannot_hide_different_staged_content(self):
        approved = self.app.read_bytes()
        self.app.write_text("different = True\n")
        _git(self.repo, "add", "src/app.py")
        self.app.write_bytes(approved)
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                _git(self.repo, "update-index", f"--{flag}", "src/app.py")
                self.assertEqual(_git(self.repo, "diff", "--name-only"), "")
                self.brief()
                self.assertIn("staged", self.brief(expected=2, check_index=True).stderr.lower())
                _git(self.repo, "update-index", f"--no-{flag}", "src/app.py")

    def test_staged_deletion_cannot_commit_instead_of_reviewed_replacement(self):
        approved = self.app.read_bytes()
        self.app.unlink()
        _git(self.repo, "add", "src/app.py")
        self.app.write_bytes(approved)
        # Ordinary git diff ignores this new copy because it has no index entry.
        self.assertEqual(_git(self.repo, "diff", "--name-only"), "")
        self.brief()
        self.assertIn("staged", self.brief(expected=2, check_index=True).stderr.lower())
        (self.repo / ".git/info/exclude").write_text("src/app.py\n")
        self.brief(expected=2, check_index=True)
        _git(self.repo, "add", "-f", "src/app.py")
        self.brief(check_index=True)

    def test_reviewed_deletion_passes_after_staging(self):
        self.app.unlink()
        self.run_gates()
        _git(self.repo, "add", "src/app.py")
        self.brief(check_index=True)

    def test_replacing_a_directory_with_a_link_never_reads_target_children(self):
        outside = self.repo.parent / "outside"
        outside.mkdir()
        external = outside / self.app.name
        external.write_text("private = 1\n" * 71)
        self.app.unlink()
        self.app.parent.rmdir()
        self.app.parent.symlink_to(outside, target_is_directory=True)
        self.spec["slices"][0]["allowed_paths"] = ["src"]
        self.spec_path.write_text(json.dumps(self.spec))
        self.run_gates(["src/app.py", "src"])
        original = self.brief().stdout
        self.assertNotIn("71 lines", original)
        external.write_text("changed = 1\n")
        _git(self.repo, "add", "-A", "src")
        self.assertEqual(original, self.brief().stdout)
        self.assertIn("Staged files match", self.brief(check_index=True).stdout)

    def test_parent_link_loop_does_not_break_deleted_child_snapshot(self):
        self.app.unlink()
        self.app.parent.rmdir()
        self.app.parent.symlink_to("src", target_is_directory=True)
        self.spec["slices"][0]["allowed_paths"] = ["src"]
        self.spec_path.write_text(json.dumps(self.spec))
        self.run_gates(["src/app.py", "src"])
        _git(self.repo, "add", "-A", "src")
        self.brief(check_index=True)

    def test_cannot_drop_review_to_bypass_freshness_check(self):
        proc = self.cli(BUILD_SCRIPTS / "audit_brief.py", *self.args, "--slice-guard", self.guard,
                        "--verification", self.verification, expected=2)
        self.assertIn("--review", proc.stderr)

    def test_review_fix_adds_disallowed_path(self):
        self.brief()
        (self.repo / "src/unrelated.py").write_text("value = 1\n")
        self.assertIn("stale", self.brief(expected=2).stderr.lower())
        self.assertIn("stale", self.preflight(expected=2).stderr.lower())
        guard = self.cli(BUILD_SCRIPTS / "slice_guard.py", *self.args, "--out", self.guard, expected=2)
        self.assertIn("file_boundary_leak", guard.stdout)
        self.brief(expected=2)

    def test_each_report_must_match_after_same_size_edit(self):
        paths = (self.guard, self.verification, self.review)
        original = {path: path.read_bytes() for path in paths}
        self.app.write_text("def hello():\n    return 'world'\n")
        self.brief(expected=2)
        self.run_gates()
        self.brief()
        for path in paths:
            with self.subTest(report=path.name):
                fresh = path.read_bytes()
                path.write_bytes(original[path])
                self.assertIn("stale", self.brief(expected=2).stderr.lower())
                path.write_bytes(fresh)

    def test_spec_edit_and_missing_snapshot_require_fresh_reports(self):
        review = json.loads(self.review.read_text())
        review.pop("snapshot", None)
        self.review.write_text(json.dumps(review))
        self.brief(expected=2)
        self.run_gates()
        self.spec["slices"][0]["max_diff_lines"] = 1
        self.spec_path.write_text(json.dumps(self.spec))
        self.brief(expected=2)

    def test_current_reports_still_require_passing_gates(self):
        for path, field in ((self.guard, "passed"), (self.verification, "all_passed")):
            with self.subTest(report=path.name):
                fresh = path.read_bytes()
                path.write_text(json.dumps({**json.loads(fresh), field: False}))
                self.brief(expected=2)
                path.write_bytes(fresh)
        report = json.loads(self.review.read_text())
        report["counts"]["blocking"] = 1
        self.review.write_text(json.dumps(report))
        self.brief(expected=2)
