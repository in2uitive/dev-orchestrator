"""Git-listed untracked changes retain paths even when contents cannot be reviewed."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import BUILD_SCRIPTS, REVIEW_SCRIPTS, _git, _init_repo


class TestUntrackedPaths(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        _init_repo(self.repo)

    def guard(self, *allowed: str, expected: int = 2) -> dict:
        spec = self.root / "spec.json"
        spec.write_text(json.dumps({
            "slug": "bounds", "slices": [{"id": "SLICE-1", "allowed_paths": list(allowed)}],
        }))
        proc = subprocess.run(
            [sys.executable, BUILD_SCRIPTS / "slice_guard.py", "--repo", self.repo,
             "--spec", spec, "--slice", "SLICE-1", "--strict-complexity", "--max-fn-lines", "2"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def review(self, *extra: str) -> dict:
        output = subprocess.check_output(
            [sys.executable, REVIEW_SCRIPTS / "preflight.py", "--repo", self.repo,
             "--scope", "working", "--skip-checks", *extra], timeout=10,
        )
        return json.loads(output)["diff_scope"]

    def test_binary_metadata_counted_without_payload_or_invented_lines(self) -> None:
        paths = ["src/data.bin", "src/prices.dat"]
        for name, data in zip(paths, (b"\0PRIVATE_PAYLOAD", b"\xffPRIVATE_PAYLOAD")):
            (self.repo / name).write_bytes(data)
        scope = self.review()
        self.assertEqual(set(scope["changed_files"]), set(paths))
        self.assertEqual(scope["file_line_ranges"], {path: [] for path in paths})
        self.assertNotIn("PRIVATE_PAYLOAD", scope["unified_diff"])
        self.assertEqual(scope["unified_diff"].count("Binary files "), 2)
        guard = self.guard("src/app.py")
        self.assertEqual({v["file"] for v in guard["hard_violations"]}, set(paths))
        self.assertEqual(set(guard["changed_files"]), set(paths))
        self.guard(*paths, expected=0)

    def test_same_size_binary_edit_cannot_reuse_review_of_previous_bytes(self) -> None:
        name = "src/data.bin"
        path = self.repo / name
        path.write_bytes(b"\0one")
        guard = self.guard(name, expected=0)
        path.write_bytes(b"\0two")
        self.assertNotEqual(guard["review_digest"], self.guard(name, expected=0)["review_digest"])

    def test_tab_newline_quote_backslash_and_unicode_survive_staging(self) -> None:
        paths = {'src/거래\t"one"\\price\nmore.py', 'src/tab\t1.py', 'src/tab\t2.py'}
        for path in paths:
            (self.repo / path).write_text("value = 12\n")
        _git(self.repo, "config", "core.quotePath", "true")
        for staged in (False, True):
            with self.subTest(staged=staged):
                if staged:
                    _git(self.repo, "add", "src")
                scope = self.review()
                self.assertEqual(scope["file_line_ranges"], {p: [[1, 1]] for p in paths})
                self.assertEqual({v["file"] for v in self.guard("src/tab")["hard_violations"]}, paths)
                self.guard(*paths, expected=0)

    def test_intentional_untracked_skips_are_reported_by_guard_and_review(self) -> None:
        (self.repo / "icon.png").write_bytes(b"\0PRIVATE_PAYLOAD")
        (self.repo / "src/gen.py").write_text("# @generated\nvalue = 1\n")
        for report in (self.guard("src/app.py", expected=0), self.review()):
            skipped = {item["file"]: item["reason"] for item in report["skipped_files"]}
            self.assertIn("ignored_pattern", skipped["icon.png"])
            self.assertEqual(skipped["src/gen.py"], "generated_header")
            self.assertEqual(report["changed_files"], [])
        included = self.review("--include-ignored")
        self.assertEqual(set(included["changed_files"]), {"src/gen.py", "icon.png"})
        self.assertNotIn("PRIVATE_PAYLOAD", included["unified_diff"])

    def test_review_lists_untracked_nested_repository_without_opening_it(self) -> None:
        _git(self.repo, "init", "-b", "main", "nested")
        (self.repo / "nested/inside").write_text("NESTED_PAYLOAD")
        scope = self.review()
        self.assertEqual(scope["changed_files"], ["nested"])
        self.assertEqual(scope["file_line_ranges"], {"nested": []})
        self.assertNotIn("NESTED_PAYLOAD", scope["unified_diff"])
        spec = self.root / "spec.json"
        spec.write_text(json.dumps({
            "slug": "nested", "slices": [{"id": "SLICE-1", "allowed_paths": ["nested"]}],
        }))
        result = subprocess.run(
            [sys.executable, BUILD_SCRIPTS / "slice_guard.py", "--repo", self.repo,
             "--spec", spec, "--slice", "SLICE-1"], capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("nested", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_guard_never_reads_complexity_from_a_symlink_target(self) -> None:
        external = self.root / "private.py"
        external.write_text("def private_function():\n    x = 1\n    y = 2\n    return x + y\n")
        (self.repo / "src/link.py").symlink_to(external)
        report = self.guard("src/link.py", expected=0)
        self.assertEqual(report["changed_files"], ["src/link.py"])
        self.assertEqual(report["soft_warnings"], [])
        self.guard("src/app.py")
