"""Standards evidence stays local, bounded, and confined to its intended reviewers."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import REVIEW_SCRIPTS, _init_repo, _git


class TestReviewStandards(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        _init_repo(self.repo)
        self.guide = self.repo / "AGENTS.md"
        self.guide.write_text("# Guidelines\nUse the existing dispatch helper.\n")
        _git(self.repo, "add", "AGENTS.md")
        _git(self.repo, "commit", "-m", "standards")
        (self.repo / "src/app.py").write_text("value = 7\n")

    def review(self, *args: str, exit_code: int = 0) -> dict:
        result = subprocess.run(
            [sys.executable, REVIEW_SCRIPTS / "preflight.py", "--repo", self.repo,
             "--scope", "working", "--skip-checks", *args],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, exit_code, result.stderr)
        return json.loads(result.stdout)

    def test_excerpt_goes_to_full_and_conventions_inputs_only(self):
        manifest = self.review("--out-dir", str(self.root / "out"))
        self.assertNotIn("standards_excerpts", json.dumps(manifest))
        self.assertNotIn("existing dispatch helper", json.dumps(manifest))
        scope = json.loads(Path(manifest["full_input_path"]).read_text())["diff_scope"]
        expected = [{"file": "AGENTS.md", "line_range": [1, 2],
                     "text": self.guide.read_text().rstrip("\n"), "truncated": False}]
        self.assertEqual(scope["standards_excerpts"], expected)
        self.assertEqual(manifest["diff_scope"]["approx_tokens"], scope["approx_tokens"])
        self.assertIn("repo-conventions-review", manifest["skill_slices"])
        for name, ref in manifest["skill_slices"].items():
            data = Path(ref["path"]).read_text()
            if name == "repo-conventions-review":
                self.assertEqual(json.loads(data)["diff_scope"]["standards_excerpts"], expected)
                self.assertEqual(ref["approx_tokens"], scope["approx_tokens"])
            else:
                self.assertNotIn("standards_excerpts", data)
                self.assertNotIn("existing dispatch helper", data)

    def test_long_guides_prioritize_matching_paths_and_keep_original_line_numbers(self):
        self.guide.write_text("Introduction.\n" * 500 + "In src/app.py use typed returns.\n" + "Appendix.\n" * 500)
        for name in ("CLAUDE.md", "CODING_STANDARDS.md", "CONTRIBUTING.md", "ARCHITECTURE.md"):
            (self.repo / name).write_text("한글 기준.\n" * 20000)
        scope = self.review("--paths", "src")["diff_scope"]
        excerpts = scope["standards_excerpts"]
        self.assertEqual(len(excerpts), 5)
        self.assertLessEqual(len(json.dumps(excerpts, indent=2)), 4096)
        for entry in excerpts:
            self.assertTrue(entry["truncated"])
            start, end = entry["line_range"]
            lines = (self.repo / entry["file"]).read_text().splitlines()
            self.assertEqual(entry["text"], "\n".join(lines[start - 1:end]))
        self.assertIn("In src/app.py use typed returns.", excerpts[0]["text"])
        plain = self.review("--paths", "src", "--no-standards")["diff_scope"]
        self.assertEqual(plain["standards_files"], [])
        self.assertNotIn("standards_excerpts", plain)
        self.assertGreater(scope["approx_tokens"], plain["approx_tokens"])
        self.assertLessEqual(scope["approx_tokens"] - plain["approx_tokens"], 1024)

    def test_untracked_symlink_does_not_read_target_even_as_diff(self):
        external = self.root / "external"
        external.write_text("Outside data never belongs in review.\n")
        (self.repo / "CLAUDE.md").symlink_to(external)
        scope = self.review()["diff_scope"]
        self.assertNotIn("Outside data", json.dumps(scope))
        self.assertIn("new file mode 120000", scope["unified_diff"])
        self.assertIn("CLAUDE.md", scope["changed_files"])
        self.assertEqual(scope["standards_files"], ["AGENTS.md"])

    def test_patch_and_over_budget_inputs_never_receive_local_excerpts(self):
        patch = self.root / "patch.diff"
        patch.write_text(_git(self.repo, "diff", "HEAD") + "\n")
        foreign = self.review("--diff-file", str(patch))["diff_scope"]
        self.assertEqual(foreign["standards_files"], [])
        too_big = self.review("--max-lines", "1", exit_code=3)["diff_scope"]
        for scope in (foreign, too_big):
            self.assertNotIn("standards_excerpts", scope)
            self.assertNotIn("existing dispatch helper", json.dumps(scope))

    def test_invalid_or_partial_lines_never_become_citations(self):
        (self.repo / "CLAUDE.md").write_bytes(b"invalid utf-8 \xff")
        (self.repo / "ARCHITECTURE.md").write_bytes(b"binary\0data")
        (self.repo / "CONTRIBUTING.md").write_text("x" * 80000)
        self.guide.write_text("A complete line.\n" + "y" * 80000)
        scope = self.review("--paths", "src")["diff_scope"]
        self.assertEqual(scope["standards_excerpts"], [{
            "file": "AGENTS.md", "line_range": [1, 1], "text": "A complete line.", "truncated": True,
        }])

    def test_non_code_changes_do_not_trigger_standard_excerpts(self):
        (self.repo / "other.md").write_text("Documentation only.\n")
        scope = self.review("--paths", "other.md")["diff_scope"]
        self.assertNotIn("repo-conventions-review", scope["recommended_skills"])
        self.assertNotIn("standards_excerpts", scope)
