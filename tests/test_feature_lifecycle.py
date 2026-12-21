"""Feature workflow with a fresh CLI process at every handoff."""

import json
import shlex
import subprocess
import sys

from lifecycle_support import LifecycleTest
from test_build_feature import BUILD_SCRIPTS, REVIEW_SCRIPTS, ROOT, _git, _init_repo, _sample_spec


FIXTURES = ROOT / "tests/fixtures"
TEST_CMD = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"]
INVALID_KEY_TEST = """
    def test_rejects_invalid_keys_without_charging(self):
        ledger = CheckoutLedger()
        self.assertEqual(ledger.checkout("valid"), 200)
        for invalid in (None, "", "  ", 0, 42, [], ["key"]):
            with self.subTest(key=invalid):
                self.assertEqual(ledger.checkout(invalid), 400)
                self.assertEqual(ledger.charges, ("valid",))
                self.assertEqual(ledger.checkout("valid"), 200)
                self.assertEqual(ledger.charges, ("valid",))
        self.assertEqual(ledger.checkout("fresh"), 200)
        self.assertEqual(ledger.charges, ("valid", "fresh"))
"""
VALIDATE_KEY = """        if not isinstance(key, str) or not key.strip():
            return HTTPStatus.BAD_REQUEST
"""


class TestFeatureLifecycle(LifecycleTest):
    def test_approved_spec_survives_two_slice_handoff_and_release(self) -> None:
        repo, cli = self.repo, self.cli
        _init_repo(repo)

        def status():
            row = cli(ROOT / "scripts/workflow.py", "status", "--feature", "checkout",
                      "--format", "json")["workflows"][0]
            return row["next_step"], row["slice"], row["committed"]

        folder = repo / ".harness/features/checkout"
        folder.mkdir(parents=True)
        spec, state = folder / "spec.json", folder / "state.json"
        plan = _sample_spec(slug="checkout")
        plan["acceptance_criteria"].pop()
        plan["title"] = "Record each checkout key once in an in-memory ledger"
        plan["scope"].update(
            problem="A retried event must never charge twice in one CheckoutLedger instance.",
            simplest_viable_approach="Serialize recording under one lock. Slice 1 handles validated keys. "
                                     "Slice 2 adds input validation at the public boundary.",
            non_goals=["External payments", "Persistent or multi-process storage"],
            seams=["CheckoutLedger.checkout(key)", "CheckoutLedger.charges"],
        )
        paths = ["src/app.py", "tests/test_ledger.py"]
        statements = [
            "Distinct nonblank string keys each record one charge. Serial and concurrent retries "
            "on one ledger return 200 and never repeat a charge.",
            "Reject non-string, empty or whitespace-only keys with 400 and no changes to prior charges. "
            "Preserve successful checkout and retry behavior for valid keys.",
        ]
        for count, (ac, item, statement) in enumerate(
            zip(plan["acceptance_criteria"], plan["slices"], statements), start=2
        ):
            ac.pop("evidence_prompt", None)
            ac.update(verification_type="command", statement=statement,
                      verify_command=shlex.join(TEST_CMD),
                      expected_stdout_regex=rf"Ran {count} tests in .*\s+OK$")
            item.update(ac_ids=[ac["id"]], allowed_paths=paths, title=statement)
        spec.write_text(json.dumps(plan))
        gate = (BUILD_SCRIPTS / "spec_gate.py", "--spec", spec)
        digest = cli(*gate, "--init-state", state)["spec_sha256"]
        self.assertEqual(status(), ("approve_spec", "SLICE-1", 0))
        cli(*gate, "--record-approval", state, digest)

        release = (BUILD_SCRIPTS / "release_gate.py", "--state", state)
        for i, item in enumerate(plan["slices"]):
            sid = item["id"]
            self.assertEqual(status(), ("build", sid, i))
            self.assertEqual(cli(*gate, "--check-approval", state)["spec_sha256"], digest)
            guard, verification, context, review, notes = (
                folder / f"{name}-{sid}.json"
                for name in ("slice-guard", "verification", "pr-context", "review", "notes")
            )
            app, tests = (repo / path for path in paths)
            if i == 0:
                tests.write_text((FIXTURES / "ledger_tests.py.txt").read_text())
            else:
                tests.write_text(tests.read_text() + INVALID_KEY_TEST)
            red = subprocess.run(TEST_CMD, cwd=repo, text=True, capture_output=True)
            self.assertNotEqual(red.returncode, 0)
            self.assertIn("CheckoutLedger" if i == 0 else "test_rejects_invalid_keys", red.stderr)
            if i == 0:
                imports = "from http import HTTPStatus\nfrom threading import Lock\n\n\n"
                app.write_text(imports + app.read_text() + "\n\n" + (FIXTURES / "ledger.py.txt").read_text())
            else:
                first_lock = "        with self._lock:"
                app.write_text(app.read_text().replace(first_lock, VALIDATE_KEY + first_lock, 1))
            greeting = subprocess.check_output(
                [sys.executable, "-B", "-c", "from src.app import hello; print(hello())"], cwd=repo, text=True,
            )
            self.assertEqual(greeting.strip(), "hi")
            active = ("--spec", spec, "--slice", sid)
            cli(BUILD_SCRIPTS / "slice_guard.py", *active, "--state", state, "--out", guard)
            verified = cli(BUILD_SCRIPTS / "verify_gate.py", *active, "--state", state, "--out", verification)
            self.assertTrue(verified["all_passed"])
            cli(*gate, "--slice", sid, "--export-pr-context", context)
            run = cli(REVIEW_SCRIPTS / "preflight.py", "--new-run", "--scope", "working", "--skip-checks",
                      "--pr-context-file", context, "--slice-guard-report", guard)
            lenses = run["diff_scope"]["recommended_skills"]
            self.assertIn("spec-alignment-review", lenses)
            self.assertIn("test-integrity-review", lenses)
            self.synthesize(run, review)
            self.assertEqual(status(), ("brief", sid, i))
            notes.write_text(json.dumps({"assumptions": "One process per ledger", "mental_model": "Record charges by key",
                                         "key_invariant": "Each new key records one charge"}))
            brief = (BUILD_SCRIPTS / "audit_brief.py", *active, "--slice-guard", guard,
                     "--verification", verification, "--review", review, "--notes", notes, "--format", "json")
            self.assertEqual(cli(*brief)["gates"]["ac_passed"], 1)
            _git(repo, "add", *paths)
            cli(*brief, "--check-index")
            _git(repo, "commit", "-m", item["title"])
            saved = cli(*release, "--mark-committed", sid, "--commit-sha", _git(repo, "rev-parse", "HEAD"))
            self.assertEqual(saved["next_slice_id"], "SLICE-2" if i == 0 else None)

        self.assertEqual(status(), ("release", None, 2))
        self.assertTrue(cli(*release, "--spec", spec)["ready"])
        result = cli(BUILD_SCRIPTS / "retro_log.py", "--action", "ingest-workflow",
                     "--kind", "feature", "--slug", "checkout")
        self.assertEqual(result["events_added"], 4)
        self.assertEqual(_git(repo, "status", "--porcelain"), "")
