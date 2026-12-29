"""Bug workflow from a failing regression test through release and telemetry."""

import sys

from lifecycle_support import LifecycleTest
from test_build_feature import BUILD_SCRIPTS, REVIEW_SCRIPTS
from test_fix_bug import REPRO_GATE, _add_failing_repro, _git, _init_repo


class TestBugLifecycle(LifecycleTest):
    def test_reproduction_to_release_and_repeatable_learning(self) -> None:
        repo, cli = self.repo, self.cli
        _init_repo(repo)

        bug = repo / ".harness/bugs/div-zero"
        spec, state = bug / "spec.json", bug / "state.json"
        command = _add_failing_repro(repo)
        with (repo / "tests/test_repro.py").open("a") as test_file:
            test_file.write(
                "        self.assertIsNone(divide(0, -0.0))\n\n"
                "    def test_nonzero_divisor(self):\n"
                "        self.assertEqual(divide(0, 3), 0)\n"
                "        self.assertEqual(divide(5, -2), -2.5)\n"
            )
        repro = cli(REPRO_GATE, "--repro-cmd", command,
                    "--title", "Return None for division by zero",
                    "--problem", "For real numeric inputs a zero divisor must return None. "
                                 "All other divisors must preserve ordinary division.",
                    "--expected-failure-regex", "ZeroDivisionError", "--allowed-path", "src/calc.py",
                    "--regression-cmd", f'"{sys.executable}" -m unittest discover -s tests',
                    "--out", bug / "repro.json", "--emit-spec", spec, "--slug", "div-zero")
        self.assertTrue(repro["repro_verified"])
        self.assertIn("ZeroDivisionError", repro["proof"])
        cli(BUILD_SCRIPTS / "spec_gate.py", "--spec", spec, "--allow-dirty", "--init-state", state)

        (repo / "src/calc.py").write_text(
            'def divide(a, b):\n    """Divide real numbers, returning None for a zero divisor."""\n'
            '    return None if b == 0 else a / b\n'
        )

        self.finish_bug(bug, ["src/calc.py", "tests/test_repro.py"], "Handle division by zero")

    def test_test_only_fix_preserves_the_reproduction_and_release_checks(self) -> None:
        repo, cli = self.repo, self.cli
        _init_repo(repo)
        test = "tests/test_calc.py"
        helper = "def display(value):\n    return int(value)\n"
        with (repo / test).open("a") as f:
            f.write("\n" + helper)
        _git(repo, "commit", "-am", "Add display helper")
        with (repo / test).open("a") as f:
            f.write("\nclass Display(unittest.TestCase):\n"
                    "    def test_fraction(self):\n        self.assertEqual(display(divide(3, 2)), 1.5)\n")
        bug = repo / ".harness/bugs/fraction"
        spec, state = bug / "spec.json", bug / "state.json"
        command = f'"{sys.executable}" -m unittest tests.test_calc.Display.test_fraction'
        result = cli(REPRO_GATE, "--test-only", "--repro-cmd", command, "--expected-failure-regex", "1 != 1.5",
                     "--regression-cmd", f'"{sys.executable}" -m unittest discover -s tests',
                     "--out", bug / "repro.json", "--emit-spec", spec, "--slug", "fraction")
        self.assertTrue(result["repro_verified"])
        cli(BUILD_SCRIPTS / "spec_gate.py", "--spec", spec, "--allow-dirty", "--init-state", state)
        (repo / test).write_text((repo / test).read_text().replace("return int(value)", "return value"))
        self.finish_bug(bug, [test], "Keep fractions in test display helper")

    def finish_bug(self, bug, paths, message):
        repo, cli = self.repo, self.cli
        spec, state = bug / "spec.json", bug / "state.json"
        guard, verification, review = (bug / f"{name}-SLICE-1.json"
                                       for name in ("slice-guard", "verification", "review"))

        def next_step():
            script = BUILD_SCRIPTS.parents[2] / "scripts/workflow.py"
            return cli(script, "status", "--bug", bug.name, "--format", "json")["workflows"][0]["next_step"]

        self.assertEqual(next_step(), "guard")
        active = ("--spec", spec, "--slice", "SLICE-1")
        guarded = cli(BUILD_SCRIPTS / "slice_guard.py", *active, "--state", state, "--out", guard)
        self.assertCountEqual(guarded["changed_files"], paths)
        self.assertEqual(next_step(), "verify")
        verified = cli(BUILD_SCRIPTS / "verify_gate.py", *active, "--state", state, "--out", verification)
        self.assertEqual([r["exit_code"] for r in verified["results"]], [0, 0])

        self.assertEqual(next_step(), "review")
        context = bug / "pr-context-SLICE-1.json"
        cli(BUILD_SCRIPTS / "spec_gate.py", *active, "--export-pr-context", context)
        run = cli(REVIEW_SCRIPTS / "preflight.py", "--new-run", "--scope", "working", "--skip-checks",
                  "--pr-context-file", context, "--slice-guard-report", guard)
        lenses = run["diff_scope"]["recommended_skills"]
        self.assertIn("test-integrity-review", lenses)
        self.assertIn("spec-alignment-review", lenses)
        self.synthesize(run, review)
        self.assertEqual(next_step(), "brief")
        brief_args = (BUILD_SCRIPTS / "audit_brief.py", *active, "--slice-guard", guard,
                      "--verification", verification, "--review", review)
        self.commit_brief(brief_args, verified, "SLICE-1", message)

        _git(repo, "add", *paths)
        self.assertEqual(next_step(), "brief")
        brief = cli(*brief_args, "--check-index", "--format", "json")
        self.assertEqual(brief["gates"]["ac_passed"], 2)
        _git(repo, "commit", "-m", message)
        release = BUILD_SCRIPTS / "release_gate.py"
        cli(release, "--state", state, "--mark-committed", "SLICE-1", "--commit-sha", _git(repo, "rev-parse", "HEAD"))
        self.assertTrue(cli(release, "--state", state, "--spec", spec)["ready"])
        ingest = (BUILD_SCRIPTS / "retro_log.py", "--action", "ingest-workflow", "--kind", "bug", "--slug", bug.name)
        self.assertEqual(next_step(), "release")
        self.assertEqual(cli(*ingest)["events_added"], 2)
        self.assertEqual(cli(*ingest)["events_skipped"], 2)
        self.assertEqual(_git(repo, "status", "--porcelain"), "")
