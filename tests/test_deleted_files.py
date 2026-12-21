"""Whole-file removals must reach both the slice guard and the review lenses."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILLS = Path(__file__).resolve().parents[1] / "skills"
PREFLIGHT = SKILLS / "review-changes" / "scripts" / "preflight.py"
GUARD = SKILLS / "build-feature" / "scripts" / "slice_guard.py"


class TestDeletedFiles(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "core.quotePath", "true")
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_checkout.py").write_text(
            "def test_checkout():\n    assert checkout() == 42\n", encoding="utf-8"
        )
        (self.repo / "src").mkdir()
        (self.repo / "src/old name.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "src/__init__.py").touch()
        (self.repo / "src/가격.py").write_text("price = 10\n", encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "baseline")

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], check=True, cwd=self.repo, capture_output=True)

    def preflight(self, *args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, str(PREFLIGHT), "--repo", str(self.repo), "--scope", "working",
             "--skip-checks", "--out-dir", str(self.root / "run"), *args],
            check=True, capture_output=True, text=True,
        )
        return json.loads(proc.stdout)

    def blocked(self) -> dict:
        spec = {"slug": "test", "slices": [{"id": "SLICE-1", "allowed_paths": ["src/new.py"]}]}
        path = self.root / "spec.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(GUARD), "--repo", str(self.repo), "--spec", str(path), "--slice", "SLICE-1"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr or proc.stdout)
        return json.loads(proc.stdout)

    def test_deleted_test_reaches_lens_with_original_line_numbers(self) -> None:
        path = "tests/test_checkout.py"
        (self.repo / path).unlink()
        manifest = self.preflight()
        self.assertEqual(manifest["diff_scope"]["file_line_ranges"], {path: [[1, 2]]})
        review_path = Path(manifest["skill_slices"]["test-integrity-review"]["path"])
        scope = json.loads(review_path.read_text(encoding="utf-8"))["diff_scope"]
        self.assertEqual(scope["file_line_ranges"], {path: [[1, 2]]})
        self.assertIn("-    assert checkout() == 42", scope["unified_diff"])
        violations = self.blocked()["hard_violations"]
        self.assertEqual({v["type"] for v in violations}, {"file_boundary_leak", "test_anti_gaming"})

    def test_out_of_scope_deletions_include_empty_files(self) -> None:
        paths = {"src/old name.py", "src/__init__.py", "src/가격.py"}
        for path in paths:
            (self.repo / path).unlink()
        report = self.blocked()
        leaks = {v["file"] for v in report["hard_violations"] if v["type"] == "file_boundary_leak"}
        self.assertEqual(leaks, paths)
        self.assertEqual(set(self.preflight()["diff_scope"]["changed_files"]), paths)

    def test_pure_rename_checks_both_paths_and_counts_the_patch_once(self) -> None:
        old, new = "src/old name.py", "src/new.py"
        self.git("mv", old, new)
        self.git("config", "diff.renames", "true")
        report = self.blocked()
        self.assertEqual(report["hard_violations"][0]["file"], old)
        scope = self.preflight()["diff_scope"]
        self.assertEqual(set(scope["changed_files"]), {old, new})
        self.assertEqual(scope["total_diff_lines"], 4)
        self.assertEqual(report["total_diff_lines"], 4)
        self.assertEqual(self.preflight("--paths", old)["diff_scope"]["changed_files"], [old])

    def test_edited_rename_uses_old_and_new_hunk_coordinates(self) -> None:
        patch = self.root / "move.patch"
        patch.write_text(
            "diff --git a/src/old.py b/src/new.py\n"
            "similarity index 90%\nrename from src/old.py\nrename to src/new.py\n"
            "--- a/src/old.py\n+++ b/src/new.py\n"
            "@@ -8,2 +8 @@\n-x = 1\n-y = 2\n+result = 3\n",
            encoding="utf-8",
        )
        scope = self.preflight("--diff-file", str(patch))["diff_scope"]
        self.assertEqual(scope["file_line_ranges"], {"src/old.py": [[8, 9]], "src/new.py": [[8, 8]]})
