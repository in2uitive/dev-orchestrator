"""Deterministic test suite for dev-orchestrator (Layer 1 preflight & Layer 3 synthesize)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "skills" / "review-changes" / "scripts"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

sys.path.insert(0, str(SCRIPTS_DIR))
import preflight  # noqa: E402
import synthesize  # noqa: E402


class TestPreflight(unittest.TestCase):
    def test_parse_python_diff_and_routing(self) -> None:
        diff_text = (FIXTURES_DIR / "sample_python_diff.patch").read_text(encoding="utf-8")
        changed_files, line_ranges = preflight.parse_unified_diff(diff_text)

        self.assertEqual(
            changed_files,
            ["src/billing/webhook.py", "tests/billing/test_webhook.py", "docs/webhooks.md"],
        )
        self.assertEqual(line_ranges["src/billing/webhook.py"], [[18, 33]])
        self.assertEqual(line_ranges["tests/billing/test_webhook.py"], [[10, 21]])
        self.assertEqual(line_ranges["docs/webhooks.md"], [[1, 5]])

        routed = preflight.route_skills(
            changed_files,
            {"title": "Add idempotency", "description": "", "acceptance_criteria": []},
        )
        self.assertEqual(
            routed,
            [
                "spec-alignment-review",
                "readability-review",
                "edge-case-and-invariant-review",
                "test-integrity-review",
            ],
        )

    def test_parse_typescript_diff_and_routing(self) -> None:
        diff_text = (FIXTURES_DIR / "sample_ts_diff.patch").read_text(encoding="utf-8")
        changed_files, line_ranges = preflight.parse_unified_diff(diff_text)

        self.assertEqual(
            changed_files,
            ["src/webhooks/checkout.ts", "tests/webhooks/checkout.test.ts"],
        )
        self.assertEqual(line_ranges["src/webhooks/checkout.ts"], [[42, 57]])
        self.assertEqual(line_ranges["tests/webhooks/checkout.test.ts"], [[20, 29]])

        # No PR context -> spec-alignment-review is skipped deterministically
        routed = preflight.route_skills(
            changed_files,
            {"title": "", "description": "", "acceptance_criteria": []},
        )
        self.assertEqual(
            routed,
            [
                "readability-review",
                "edge-case-and-invariant-review",
                "test-integrity-review",
            ],
        )

    def test_docs_only_diff_skips_code_skills(self) -> None:
        routed = preflight.route_skills(
            ["docs/webhooks.md"],
            {"title": "Update docs", "description": "", "acceptance_criteria": []},
        )
        self.assertEqual(routed, ["spec-alignment-review"])

    def test_preflight_cli_with_passing_and_failing_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            pass_cfg = tmp / "pass.json"
            pass_cfg.write_text(
                json.dumps(
                    {
                        "checks": [
                            {"name": "ok-check", "command": f"{sys.executable} -c 'print(123)'"}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            out_pass = tmp / "input_pass.json"
            proc_pass = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "preflight.py"),
                    "--repo",
                    str(tmp),
                    "--diff-file",
                    str(FIXTURES_DIR / "sample_python_diff.patch"),
                    "--config",
                    str(pass_cfg),
                    "--title",
                    "Idempotency",
                    "--out",
                    str(out_pass),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_pass.returncode, 0, proc_pass.stderr)
            payload_pass = json.loads(out_pass.read_text(encoding="utf-8"))
            self.assertTrue(payload_pass["deterministic_checks"]["all_passed"])

            fail_cfg = tmp / "fail.json"
            fail_cfg.write_text(
                json.dumps(
                    {
                        "checks": [
                            {"name": "bad-check", "command": f"{sys.executable} -c 'import sys; sys.exit(1)'"}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            out_fail = tmp / "input_fail.json"
            proc_fail = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "preflight.py"),
                    "--repo",
                    str(tmp),
                    "--diff-file",
                    str(FIXTURES_DIR / "sample_python_diff.patch"),
                    "--config",
                    str(fail_cfg),
                    "--out",
                    str(out_fail),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            # Exit code 2 signals hard deterministic gate failure while still emitting JSON
            self.assertEqual(proc_fail.returncode, 2)
            payload_fail = json.loads(out_fail.read_text(encoding="utf-8"))
            self.assertFalse(payload_fail["deterministic_checks"]["all_passed"])


class TestSynthesize(unittest.TestCase):
    def _build_review_input(self, mode: str) -> dict:
        diff_text = (FIXTURES_DIR / "sample_python_diff.patch").read_text(encoding="utf-8")
        changed_files, line_ranges = preflight.parse_unified_diff(diff_text)
        return {
            "schema_version": "1.0",
            "author_mode": mode,
            "pr_context": {
                "title": "Add idempotency key validation to checkout webhook",
                "description": "Fixes duplicate charge race condition.",
                "acceptance_criteria": [
                    "Duplicate webhook deliveries within 24h return 200 without re-charging"
                ],
            },
            "deterministic_checks": {"all_passed": True, "skipped": False, "checks": []},
            "diff_scope": {
                "base_ref": "main",
                "head_ref": "HEAD",
                "changed_files": changed_files,
                "file_line_ranges": line_ranges,
                "recommended_skills": [
                    "spec-alignment-review",
                    "readability-review",
                    "edge-case-and-invariant-review",
                    "test-integrity-review",
                ],
                "unified_diff": diff_text,
            },
        }

    def test_self_mode_keeps_distinct_webhook_issues_and_nits(self) -> None:
        review_input = self._build_review_input("self")
        review_input["deterministic_checks"]["checks"] = [{"name": "unit-tests", "passed": True}]
        skill_outputs = json.loads(
            (FIXTURES_DIR / "findings_sample_python.json").read_text(encoding="utf-8")
        )
        report = synthesize.synthesize(review_input, skill_outputs)

        # A race, missing retry signal and missing TTL each need a separate fix.
        self.assertEqual(report["counts"]["blocking"], 1)
        self.assertEqual(report["counts"]["suggestion"], 3)
        self.assertEqual(report["counts"]["nit"], 1)
        self.assertEqual(report["counts"]["quarantined"], 0)
        self.assertEqual(report["counts"]["suppressed"], 0)
        self.assertEqual(report["counts"]["deduplicated"], 0)

        markdown = synthesize.render_markdown(report)
        self.assertIn("Passed (1 check)", markdown)
        self.assertIn("1 blocking, 3 suggestions, 1 nit\n", markdown)
        self.assertIn("1 blocking, 1 suggestion, 0 nits\n", synthesize.render_markdown(
            synthesize.synthesize(review_input, skill_outputs[:1])
        ))
        for output in skill_outputs:
            for finding in output["findings"]:
                self.assertIn(f"[{finding['id']}]", markdown)
                self.assertIn(finding["recommended_action"], markdown)
        self.assertIn("**Action:**", markdown)
        self.assertNotIn("**Suggested Comment:**", markdown)

    def test_teammate_mode_suppresses_nits_and_low_confidence_and_uses_collaborative_phrasing(
        self,
    ) -> None:
        review_input = self._build_review_input("teammate")
        # Separate non-overlapping findings to verify teammate filtering directly
        skill_outputs = [
            {
                "schema_version": "1.0",
                "skill_name": "readability-review",
                "status": "issues_found",
                "findings": [
                    {
                        "id": "READ-01",
                        "severity": "nit",
                        "confidence": 0.95,
                        "file": "src/billing/webhook.py",
                        "line_range": [18, 19],
                        "symbol": "handle_checkout_webhook",
                        "title": "Minor naming nit",
                        "evidence": "Generic variable name `key`.",
                        "recommended_action": "Rename `key` to `idempotency_key`.",
                        "teammate_phrasing": "Optional nit: rename `key`?",
                    }
                ],
            },
            {
                "schema_version": "1.0",
                "skill_name": "edge-case-and-invariant-review",
                "status": "issues_found",
                "findings": [
                    {
                        "id": "EDGE-LOW",
                        "severity": "suggestion",
                        "confidence": 0.65,
                        "file": "src/billing/webhook.py",
                        "line_range": [25, 26],
                        "symbol": "handle_checkout_webhook",
                        "title": "Low-confidence guess",
                        "evidence": "Speculative error mapping suggestion.",
                        "recommended_action": "Wrap error.",
                        "teammate_phrasing": "Maybe wrap error?",
                    }
                ],
            },
            {
                "schema_version": "1.0",
                "skill_name": "test-integrity-review",
                "status": "issues_found",
                "findings": [
                    {
                        "id": "TEST-01",
                        "severity": "suggestion",
                        "confidence": 0.90,
                        "file": "tests/billing/test_webhook.py",
                        "line_range": [13, 17],
                        "symbol": "test_checkout_webhook_duplicate",
                        "title": "Missing assertion on charger call count",
                        "evidence": "Only checks status 200.",
                        "recommended_action": "Assert charger.call_count == 0.",
                        "teammate_phrasing": "Would it be worth asserting charger.call_count == 0 here?",
                    }
                ],
            },
        ]

        report = synthesize.synthesize(review_input, skill_outputs, min_teammate_confidence=0.80)
        self.assertEqual(len(report["findings"]), 1)
        self.assertEqual(report["findings"][0]["id"], "TEST-01")
        self.assertEqual(report["counts"]["suppressed"], 2)

        markdown = synthesize.render_markdown(report)
        self.assertIn("**Suggested Comment:** Would it be worth asserting charger.call_count == 0 here?", markdown)
        self.assertNotIn("READ-01", markdown)
        self.assertNotIn("EDGE-LOW", markdown)

    def test_quarantines_malformed_and_hallucinated_citations(self) -> None:
        review_input = self._build_review_input("self")
        bad_outputs = json.loads(
            (FIXTURES_DIR / "findings_bad_and_ungrounded.json").read_text(encoding="utf-8")
        )
        report = synthesize.synthesize(review_input, bad_outputs)

        self.assertEqual(report["findings"], [])
        self.assertEqual(report["counts"]["quarantined"], 3)
        reasons = {q["reason"] for q in report["quarantined"]}
        self.assertEqual(reasons, {"schema_error", "ungrounded_citation"})

    def test_synthesize_cli_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            input_path = tmp / "input.json"
            input_path.write_text(
                json.dumps(self._build_review_input("self")), encoding="utf-8"
            )

            # Blocking finding -> exit code 2
            proc_block = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "synthesize.py"),
                    "--input",
                    str(input_path),
                    "--findings",
                    str(FIXTURES_DIR / "findings_sample_python.json"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_block.returncode, 2)
            self.assertIn("EDGE-01", proc_block.stdout)

            # Quarantined findings leave the review incomplete despite zero surfaced blockers.
            proc_incomplete = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "synthesize.py"),
                    "--input",
                    str(input_path),
                    "--findings",
                    str(FIXTURES_DIR / "findings_bad_and_ungrounded.json"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_incomplete.returncode, 4)
            self.assertIn("3 quarantined", proc_incomplete.stdout)
            self.assertIn("INCOMPLETE", proc_incomplete.stdout)
            self.assertNotIn("No grounded findings above threshold", proc_incomplete.stdout)


class TestGitScopesAndPluginLayout(unittest.TestCase):
    def _git(self, repo: Path, *args: str) -> None:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"git {' '.join(args)} failed: {proc.stderr}")

    def test_local_scopes_branch_staged_unstaged_and_working_with_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            self._git(repo, "init", "-b", "main")
            self._git(repo, "config", "user.email", "dev@example.com")
            self._git(repo, "config", "user.name", "Dev")

            app_py = repo / "app.py"
            app_py.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "initial")

            # Create feature branch with 1 committed change
            self._git(repo, "checkout", "-b", "feat/local-review")
            app_py.write_text("def greet(name='world'):\n    return f'hi {name}'\n", encoding="utf-8")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "add name param")

            # Add a staged edit on a second file
            staged_py = repo / "staged_helper.py"
            staged_py.write_text("def normalize(x):\n    return x.strip()\n", encoding="utf-8")
            self._git(repo, "add", "staged_helper.py")

            # Add an unstaged edit to app.py
            app_py.write_text(
                "def greet(name='world'):\n    return f'hello {name}'\n", encoding="utf-8"
            )

            # Add a brand-new untracked file
            untracked_py = repo / "new_module.py"
            untracked_py.write_text("def compute(a, b):\n    return a + b\n", encoding="utf-8")

            # 1. branch scope: only committed app.py diff
            branch_diff = preflight.extract_git_diff(repo, "main", "HEAD", scope="branch")
            branch_files, _ = preflight.parse_unified_diff(branch_diff)
            self.assertEqual(branch_files, ["app.py"])

            # 2. staged scope: only staged_helper.py
            staged_diff = preflight.extract_git_diff(repo, "main", "HEAD", scope="staged")
            staged_files, _ = preflight.parse_unified_diff(staged_diff)
            self.assertEqual(staged_files, ["staged_helper.py"])

            # 3. unstaged scope: only unstaged edit in app.py
            unstaged_diff = preflight.extract_git_diff(repo, "main", "HEAD", scope="unstaged")
            unstaged_files, _ = preflight.parse_unified_diff(unstaged_diff)
            self.assertEqual(unstaged_files, ["app.py"])

            # 4. working scope: committed + staged + unstaged + brand-new untracked file
            working_diff = preflight.extract_git_diff(repo, "main", "HEAD", scope="working")
            working_files, working_ranges = preflight.parse_unified_diff(working_diff)
            self.assertEqual(
                set(working_files),
                {"app.py", "staged_helper.py", "new_module.py"},
            )
            self.assertEqual(working_ranges["new_module.py"], [[1, 2]])

    def test_claude_code_plugin_manifest_and_skills_present(self) -> None:
        manifest_path = ROOT / ".claude-plugin" / "plugin.json"
        self.assertTrue(manifest_path.exists())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "dev-orchestrator")

        expected_skills = [
            "review-changes",
            "build-feature",
            "fix-bug",
            "spec-to-ac",
            "tdd-slice",
            "verify-ac",
            "compound-learning",
            "readability-review",
            "spec-alignment-review",
            "edge-case-and-invariant-review",
            "test-integrity-review",
            "security-and-hygiene-review",
            "repo-conventions-review",
            "performance-and-cost-review",
        ]
        for skill in expected_skills:
            self.assertTrue((ROOT / "skills" / skill / "SKILL.md").exists(), f"Missing {skill}")

    def test_out_dir_manifest_slicing_and_synthesize_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / "run"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "preflight.py"),
                    "--diff-file",
                    str(FIXTURES_DIR / "sample_python_diff.patch"),
                    "--title",
                    "Add idempotency",
                    "--skip-checks",
                    "--out-dir",
                    str(out_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            manifest_path = out_dir / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            # stdout also emits the same tiny manifest so parent orchestrators skip a Read turn
            self.assertEqual(json.loads(proc.stdout), manifest)
            # Parent manifest MUST NOT contain raw unified_diff
            self.assertNotIn("unified_diff", manifest["diff_scope"])
            self.assertFalse(manifest["diff_scope"]["budget_exceeded"])

            # edge-case-and-invariant-review slice should ONLY include production source files
            edge_slice_path = Path(manifest["skill_slices"]["edge-case-and-invariant-review"]["path"])
            edge_slice = json.loads(edge_slice_path.read_text(encoding="utf-8"))
            self.assertEqual(edge_slice["diff_scope"]["changed_files"], ["src/billing/webhook.py"])
            self.assertNotIn("docs/webhooks.md", edge_slice["diff_scope"]["unified_diff"])

            # synthesize.py must work directly with manifest.json (no full diff needed)
            # Preflight also routes this webhook patch to the security reviewer.
            security = out_dir / "security.json"
            security.write_text(json.dumps({
                "schema_version": "1.0",
                "skill_name": "security-and-hygiene-review",
                "status": "pass",
                "findings": [],
            }), encoding="utf-8")
            proc_syn = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "synthesize.py"),
                    "--input",
                    str(manifest_path),
                    "--findings",
                    str(FIXTURES_DIR / "findings_sample_python.json"),
                    str(security),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_syn.returncode, 2)
            self.assertIn("EDGE-01", proc_syn.stdout)

    def test_budget_guard_ignore_list_and_paths_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            repo = base / "repo"
            repo.mkdir()
            self._git(repo, "init", "-b", "main")
            self._git(repo, "config", "user.email", "dev@example.com")
            self._git(repo, "config", "user.name", "Dev")

            (repo / "README.md").write_text("# init\n", encoding="utf-8")
            self._git(repo, "add", "README.md")
            self._git(repo, "commit", "-m", "init")

            # Add an untracked lockfile (should be ignored automatically) and two source files
            (repo / "package-lock.json").write_text("{\n" + '  "a": 1,\n' * 500 + '  "z": 2\n}\n', encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "small.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
            (repo / "src" / "large.py").write_text("\n".join(f"line_{i} = {i}" for i in range(60)) + "\n", encoding="utf-8")

            # 1. Budget guard triggers exit code 3 when --max-lines is exceeded
            out_over = base / "out_over"
            proc_over = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "preflight.py"),
                    "--repo",
                    str(repo),
                    "--scope",
                    "working",
                    "--max-lines",
                    "30",
                    "--skip-checks",
                    "--out-dir",
                    str(out_over),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_over.returncode, 3)
            self.assertIn("budget guard", proc_over.stderr)
            manifest_over = json.loads((out_over / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest_over["diff_scope"]["budget_exceeded"])
            # Lockfile was skipped cleanly, NOT included in changed_files
            self.assertNotIn("package-lock.json", manifest_over["diff_scope"]["changed_files"])
            skipped_names = {item["file"] for item in manifest_over["diff_scope"]["skipped_files"]}
            self.assertIn("package-lock.json", skipped_names)

            # 2. Narrowing with --paths src/small.py drops under budget and exits 0
            out_narrow = base / "out_narrow"
            proc_narrow = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "preflight.py"),
                    "--repo",
                    str(repo),
                    "--scope",
                    "working",
                    "--paths",
                    "src/small.py",
                    "--max-lines",
                    "30",
                    "--skip-checks",
                    "--out-dir",
                    str(out_narrow),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_narrow.returncode, 0, proc_narrow.stderr)
            manifest_narrow = json.loads((out_narrow / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest_narrow["diff_scope"]["changed_files"], ["src/small.py"])

    def test_working_scope_defaults_to_head_and_skips_generated_and_config_ignores(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            repo = base / "repo"
            repo.mkdir()
            self._git(repo, "init", "-b", "main")
            self._git(repo, "config", "user.email", "dev@example.com")
            self._git(repo, "config", "user.name", "Dev")

            (repo / "README.md").write_text("# init\n", encoding="utf-8")
            self._git(repo, "add", "README.md")
            self._git(repo, "commit", "-m", "init")

            # Commit a milestone on a feature branch
            self._git(repo, "checkout", "-b", "feat/milestone-2")
            (repo / "milestone1.py").write_text("def old_milestone():\n    return 1\n", encoding="utf-8")
            self._git(repo, "add", "milestone1.py")
            self._git(repo, "commit", "-m", "milestone 1")

            # Configure per-repo ignore pattern for generated d.ts files via .dev-orchestrator.json
            (repo / ".dev-orchestrator.json").write_text(
                json.dumps({"checks": [], "ignore": ["apps/*/src/api/*.d.ts"]}),
                encoding="utf-8",
            )

            # Uncommitted changes: 1 real file + 3 generated files (openapi.json, header-banner, config-ignored)
            (repo / "src").mkdir()
            (repo / "src" / "new_work.py").write_text("def fresh():\n    return 2\n", encoding="utf-8")

            (repo / "apps" / "web" / "src" / "api").mkdir(parents=True)
            (repo / "apps" / "web" / "openapi.json").write_text('{"openapi": "3.1.0"}\n', encoding="utf-8")
            (repo / "apps" / "web" / "src" / "api" / "schema.d.ts").write_text("export type Foo = string;\n", encoding="utf-8")
            (repo / "apps" / "web" / "src" / "client.ts").write_text(
                "// This file was auto-generated by openapi-typescript. Do not edit.\nexport const x = 1;\n",
                encoding="utf-8",
            )

            # 1. --scope working WITHOUT --base defaults to HEAD -> excludes milestone1.py and all 3 generated files
            out_head = base / "out_head"
            proc_head = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "preflight.py"),
                    "--repo",
                    str(repo),
                    "--scope",
                    "working",
                    "--skip-checks",
                    "--out-dir",
                    str(out_head),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_head.returncode, 0, proc_head.stderr)
            manifest = json.loads(proc_head.stdout)
            self.assertEqual(manifest["diff_scope"]["base_ref"], "HEAD")
            self.assertEqual(
                set(manifest["diff_scope"]["changed_files"]),
                {"src/new_work.py", ".dev-orchestrator.json"},
            )
            self.assertNotIn("milestone1.py", manifest["diff_scope"]["changed_files"])
            skipped = {item["file"]: item["reason"] for item in manifest["diff_scope"]["skipped_files"]}
            self.assertIn("apps/web/openapi.json", skipped)
            self.assertIn("apps/web/src/api/schema.d.ts", skipped)
            self.assertEqual(skipped["apps/web/src/client.ts"], "generated_header")

            # 2. Explicit --base main DOES include committed milestone1.py
            out_main = base / "out_main"
            proc_main = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "preflight.py"),
                    "--repo",
                    str(repo),
                    "--scope",
                    "working",
                    "--base",
                    "main",
                    "--skip-checks",
                    "--out-dir",
                    str(out_main),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_main.returncode, 0, proc_main.stderr)
            manifest_main = json.loads(proc_main.stdout)
            self.assertEqual(manifest_main["diff_scope"]["base_ref"], "main")
            self.assertIn("milestone1.py", manifest_main["diff_scope"]["changed_files"])

    def test_signal_routing_and_slicing_for_security_perf_and_conventions(self) -> None:
        # 1. Plain helper file with no security/perf signals and no standards -> skips extra skills
        plain_diff = (
            "diff --git a/src/math_utils.py b/src/math_utils.py\n"
            "--- a/src/math_utils.py\n"
            "+++ b/src/math_utils.py\n"
            "@@ -1,2 +1,3 @@\n"
            " def add(a, b):\n"
            "+    return a + b\n"
        )
        plain_blocks = dict(preflight.split_diff_by_file(plain_diff))
        plain_skills = preflight.route_skills(
            ["src/math_utils.py"],
            {"title": "Add helper", "description": "", "acceptance_criteria": []},
            block_map=plain_blocks,
            standards_files=[],
        )
        self.assertNotIn("security-and-hygiene-review", plain_skills)
        self.assertNotIn("performance-and-cost-review", plain_skills)
        self.assertNotIn("repo-conventions-review", plain_skills)

        # 2. Auth + DB query + standards doc -> triggers all 3 new skills with exact per-skill slices
        rich_diff = (
            "diff --git a/src/auth/login.py b/src/auth/login.py\n"
            "--- a/src/auth/login.py\n"
            "+++ b/src/auth/login.py\n"
            "@@ -1,2 +1,4 @@\n"
            " def verify(token):\n"
            "+    rows = db.execute('SELECT * FROM users WHERE token = ' + token)\n"
            "+    return rows\n"
            "diff --git a/src/formatters/name.py b/src/formatters/name.py\n"
            "--- a/src/formatters/name.py\n"
            "+++ b/src/formatters/name.py\n"
            "@@ -1,2 +1,3 @@\n"
            " def fmt(x):\n"
            "+    return x.strip()\n"
        )
        rich_blocks = dict(preflight.split_diff_by_file(rich_diff))
        changed = ["src/auth/login.py", "src/formatters/name.py"]
        rich_skills = preflight.route_skills(
            changed,
            {"title": "Auth lookup", "description": "", "acceptance_criteria": []},
            block_map=rich_blocks,
            standards_files=["AGENTS.md"],
        )
        self.assertIn("security-and-hygiene-review", rich_skills)
        self.assertIn("performance-and-cost-review", rich_skills)
        self.assertIn("repo-conventions-review", rich_skills)

        # Slices stay tightly scoped: only src/auth/login.py goes to security & perf
        self.assertEqual(
            preflight.select_files_for_skill("security-and-hygiene-review", changed, block_map=rich_blocks),
            ["src/auth/login.py"],
        )
        self.assertEqual(
            preflight.select_files_for_skill("performance-and-cost-review", changed, block_map=rich_blocks),
            ["src/auth/login.py"],
        )

    def test_pr_flag_with_gh_shim_defaults_to_teammate_and_skips_local_checks(self) -> None:
        import os
        import stat

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            repo = base / "repo"
            repo.mkdir()
            (repo / "AGENTS.md").write_text("# Standards\n", encoding="utf-8")
            # Deliberately failing local check to verify --pr skips local checks by default
            (repo / ".review-orchestrator.json").write_text(
                json.dumps(
                    {
                        "checks": [
                            {"name": "should-not-run", "command": f"{sys.executable} -c 'import sys; sys.exit(1)'"}
                        ]
                    }
                ),
                encoding="utf-8",
            )

            bin_dir = base / "bin"
            bin_dir.mkdir()
            patch_path = FIXTURES_DIR / "sample_ts_diff.patch"
            gh_shim = bin_dir / "gh"
            gh_shim.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "if args[:2] == ['pr', 'view']:\n"
                "    print(json.dumps({\n"
                "        'number': 42,\n"
                "        'title': 'Add checkout idempotency',\n"
                "        'body': 'Summary\\n- [x] Duplicate webhooks return 200\\n- [ ] Missing key returns 400',\n"
                "        'baseRefName': 'main',\n"
                "        'headRefName': 'feat/idempotency',\n"
                "        'author': {'login': 'teammate-dev'},\n"
                "        'url': 'https://github.com/org/repo/pull/42'\n"
                "    }))\n"
                "elif args[:2] == ['pr', 'diff']:\n"
                f"    sys.stdout.write(Path({str(patch_path)!r}).read_text(encoding='utf-8'))\n"
                "else:\n"
                "    sys.exit(1)\n",
                encoding="utf-8",
            )
            gh_shim.chmod(gh_shim.stat().st_mode | stat.S_IEXEC)

            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"

            def run_review(scripts):
                proc = subprocess.run(
                    [sys.executable, scripts / "preflight.py", "--repo", repo, "--pr", "42",
                     "--out-dir", base / scripts.parent.name],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return json.loads(proc.stdout)

            manifest = run_review(SCRIPTS_DIR)
            legacy = run_review(ROOT / "skills/pr-review/scripts")
            for key in ("author_mode", "diff_scope", "pr_context", "deterministic_checks"):
                self.assertEqual(legacy[key], manifest[key])
            self.assertEqual(manifest["author_mode"], "teammate")
            self.assertEqual(manifest["diff_scope"]["scope"], "pr")
            self.assertTrue(manifest["deterministic_checks"]["skipped"])
            self.assertEqual(manifest["pr_context"]["pr_number"], 42)
            self.assertEqual(manifest["pr_context"]["author"], "teammate-dev")
            self.assertEqual(
                manifest["pr_context"]["acceptance_criteria"],
                ["Duplicate webhooks return 200", "Missing key returns 400"],
            )
            self.assertEqual(manifest["diff_scope"]["standards_files"], [])
            self.assertNotIn("# Standards", Path(manifest["full_input_path"]).read_text())
            # A single remote source file cannot inherit the local checkout's AGENTS.md.
            self.assertIn("security-and-hygiene-review", manifest["diff_scope"]["recommended_skills"])
            self.assertIn("performance-and-cost-review", manifest["diff_scope"]["recommended_skills"])
            self.assertNotIn("repo-conventions-review", manifest["diff_scope"]["recommended_skills"])


if __name__ == "__main__":
    unittest.main()
