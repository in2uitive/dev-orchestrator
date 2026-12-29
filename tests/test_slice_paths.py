"""Test edits must belong to the same explicit slice as production edits."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_build_feature import _sample_spec
from test_fix_bug import REPRO_GATE, SPEC_GATE, _add_failing_repro, _git, _init_repo


class TestSlicePaths(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "example repo"
        _init_repo(self.repo)
        self.spec = root / "spec.json"

    def guard(self, *allowed_paths: str, expected: int = 2) -> dict:
        if allowed_paths:
            self.spec.write_text(json.dumps({
                "slug": "test-scope",
                "slices": [{"id": "SLICE-1", "allowed_paths": allowed_paths}],
            }))
        proc = subprocess.run(
            [sys.executable, SPEC_GATE.with_name("slice_guard.py"), "--repo", self.repo,
             "--spec", self.spec, "--slice", "SLICE-1"], capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def emit(self, command: str, *options: str, expected: int = 0) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            [sys.executable, REPRO_GATE, "--repo", self.repo, "--repro-cmd", command,
             "--emit-spec", self.spec, "--slug", "test-scope", *options], capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        self.assertEqual(self.spec.exists(), expected == 0)
        return proc

    def test_unrelated_staged_test_fails_even_when_repro_is_allowed(self) -> None:
        _add_failing_repro(self.repo)
        path = "tests/test_calc.py"
        with (self.repo / path).open("a") as f:
            f.write("    def test_one(self):\n        self.assertEqual(divide(1, 1), 1)\n")
        _git(self.repo, "add", path)
        result = self.guard("src/calc.py", "./tests/test_repro.py")
        self.assertEqual([(v["type"], v["file"]) for v in result["hard_violations"]],
                         [("file_boundary_leak", path)])
        self.guard("src/calc.py", "./tests/", expected=0)

    def test_declared_tests_still_checked_for_weakened_assertions(self) -> None:
        (self.repo / "tests/test_calc.py").write_text("def test_calc():\n    pass\n")
        report = self.guard("tests/test_calc.py")
        self.assertEqual([v["type"] for v in report["hard_violations"]], ["test_anti_gaming"])

    def test_dot_prefixes_and_custom_ignores_do_not_alias_other_directories(self) -> None:
        (self.repo / ".tests").mkdir()
        (self.repo / ".tests/test_private.py").write_text("def test_private(): pass\n")
        report = self.guard("tests")
        self.assertEqual(report["hard_violations"][0]["file"], ".tests/test_private.py")
        self.guard("./.tests/", expected=0)
        (self.repo / ".dev-orchestrator.json").write_text(json.dumps({"ignore": ["tests/*"]}))
        report = self.guard(".dev-orchestrator.json")
        self.assertEqual(report["hard_violations"][0]["file"], ".tests/test_private.py")

    def test_emitted_spec_includes_only_the_named_reproduction_test(self) -> None:
        command = _add_failing_repro(self.repo)
        unrelated = self.repo / "tests/test_other.py"
        unrelated.write_text("def unrelated(): pass\n")
        self.emit(command, "--allowed-path", "src/calc.py")
        paths = json.loads(self.spec.read_text())["slices"][0]["allowed_paths"]
        self.assertEqual(paths, ["src/calc.py", "tests/test_repro.py"])
        self.assertEqual(self.guard()["hard_violations"][0]["file"], "tests/test_other.py")
        unrelated.unlink()
        (self.repo / "src/calc.py").write_text("def divide(a,b): return a / b if b else None\n")
        self.guard(expected=0)

    def test_selector_accepts_a_quoted_filename_with_spaces_and_arrow(self) -> None:
        rel = "tests/price -> receipt.py"
        (self.repo / rel).write_text("raise AssertionError('reproduction')\n")
        cmd = shlex.join([sys.executable, "./" + rel])
        self.emit(cmd, "--allowed-path", "src/calc.py", "--expected-failure-regex", "AssertionError")
        self.assertIn(rel, json.loads(self.spec.read_text())["slices"][0]["allowed_paths"])
        self.guard(expected=0)

    def test_directory_fix_target_retains_risk_classification(self) -> None:
        cmd = _add_failing_repro(self.repo)
        self.emit(cmd, "--allowed-path", "./src/routes/")
        self.assertEqual(json.loads(self.spec.read_text())["tier"], "standard")

    def test_opaque_runner_requires_a_named_changed_repro_test(self) -> None:
        _add_failing_repro(self.repo)
        command = shlex.join([sys.executable, "-m", "unittest", "discover", "-s", "tests"])
        self.emit(command, "--allowed-path", "src/calc.py", "--repro-test", "tests/test_calc.py", expected=1)
        self.emit(command, "--allowed-path", "src/calc.py", "--repro-test", "tests/test_repro.py")
        self.guard(expected=0)

    def test_spec_gate_requires_repo_relative_paths_before_approval(self) -> None:
        spec = _sample_spec()
        for path in ("../src/app.py", "src/../tests", "./", "/tests", "./.tests/"):
            with self.subTest(path=path):
                spec["slices"][0]["allowed_paths"] = ["src/app.py", path]
                self.spec.write_text(json.dumps(spec))
                proc = subprocess.run([sys.executable, SPEC_GATE, "--spec", self.spec],
                                      capture_output=True, text=True)
                expected = 0 if path == "./.tests/" else 2
                self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
                if expected:
                    self.assertIn("allowed_paths", proc.stdout)

    def test_declared_test_does_not_mask_a_passive_only_first_slice(self) -> None:
        spec = _sample_spec()
        spec["slices"][0]["allowed_paths"] = ["src/models/cart.py", "tests/test_cart.py"]
        self.spec.write_text(json.dumps(spec))
        output = subprocess.check_output([sys.executable, SPEC_GATE, "--spec", self.spec])
        self.assertIn("passive layers", " ".join(json.loads(output)["warnings"]))

    def test_renaming_production_into_tests_still_blocks_baseline(self) -> None:
        _git(self.repo, "mv", "src/calc.py", "tests/test_calc_moved.py")
        cmd = shlex.join([sys.executable, "-m", "unittest", "tests.test_calc"])
        proc = self.emit(cmd, "--allowed-path", "src/calc.py", expected=2)
        report = json.loads(proc.stdout)
        self.assertEqual(report["non_test_files"], ["src/calc.py"])
        self.assertEqual(report["changed_test_files"], ["tests/test_calc_moved.py"])

    def test_test_only_or_invalid_fix_target_cannot_replace_production_scope(self) -> None:
        command = _add_failing_repro(self.repo)
        for path in ("tests", "tests/test_repro.py", "../src", ".", "/tmp/test"):
            with self.subTest(path=path):
                proc = self.emit(command, "--allowed-path", path, expected=1)
                self.assertIn("--allowed-path", proc.stderr)

    def test_test_only_selects_named_test_and_helper_but_rejects_scope_leaks(self) -> None:
        test, helper = "src/Account.test.tsx", "src/test/appState.ts"
        (self.repo / helper).parent.mkdir()
        (self.repo / helper).write_text("export const listeners = [];\n")
        _git(self.repo, "add", helper)
        _git(self.repo, "commit", "-m", "Add test helper")
        (self.repo / test).write_text("expect(removed).not.toHaveBeenCalled();\n")
        # Model an opaque runner that reports the failure without naming a test in argv.
        command = shlex.join([sys.executable, "-c", "raise AssertionError('removed listener')"])
        flags = ("--test-only", "--regression-cmd", "npm test", "--allowed-path", helper)
        self.assertIn("--repro-test", self.emit(command, *flags, expected=1).stderr)
        self.emit(command, *flags, "--repro-test", test, "--expected-failure-regex", "removed listener")
        self.assertEqual(json.loads(self.spec.read_text())["slices"][0]["allowed_paths"], [helper, test])
        self.guard(expected=0)
        (self.repo / "src/calc.py").write_text("def divide(a, b): return 0\n")
        self.assertEqual(self.guard()["hard_violations"][0]["file"], "src/calc.py")
        self.spec.unlink()
        blocked = self.emit(command, *flags, "--repro-test", test, expected=2)
        self.assertFalse(json.loads(blocked.stdout)["repro_verified"])

    def test_test_only_disallows_production_directories_and_symlinks(self) -> None:
        command = _add_failing_repro(self.repo)
        (self.repo / "tests/data").mkdir()
        (self.repo / "tests/alias.py").symlink_to("../src/calc.py")
        (self.repo / "tests/alias").symlink_to("../src", target_is_directory=True)
        for path in ("src/calc.py", "tests", "tests/data", "tests/", "../test.py",
                     "tests/alias.py", "tests/alias/calc.py"):
            with self.subTest(path=path):
                proc = self.emit(command, "--test-only", "--regression-cmd", command,
                                 "--allowed-path", path, expected=1)
                self.assertIn("--allowed-path", proc.stderr)

    def test_test_only_requires_regression_and_a_failing_reproduction(self) -> None:
        command = _add_failing_repro(self.repo)
        self.assertIn("--regression-cmd", self.emit(command, "--test-only", expected=1).stderr)
        runtime = self.emit(command, "--test-only", "--regression-cmd", command,
                            "--runtime-repro", "proof.json", expected=1)
        self.assertIn("--runtime-repro", runtime.stderr)
        passing = shlex.join([sys.executable, "-c", "pass"])
        result = self.emit(passing, "--test-only", "--repro-test", "tests/test_repro.py",
                           "--regression-cmd", command, expected=2)
        self.assertFalse(json.loads(result.stdout)["repro_verified"])
