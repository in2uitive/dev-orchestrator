"""Preflight validates an entire check configuration before running any command."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_build_feature import REVIEW_SCRIPTS

PATCH = Path(__file__).parent / "fixtures/sample_python_diff.patch"


def python_command(code: str) -> str:
    return shlex.join([sys.executable, "-c", code])


class TestPreflightChecks(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.config = self.repo / "checks.json"

    def run_preflight(self, expected: int, *options: str) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [sys.executable, REVIEW_SCRIPTS / "preflight.py", "--repo", self.repo, "--diff-file", PATCH,
             "--config", self.config, *options],
            text=True, capture_output=True, timeout=6,
        )
        self.assertEqual(result.returncode, expected, result.stdout[:200] + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_invalid_configuration_never_runs_an_earlier_valid_command(self):
        first = {"name": "marker", "command": python_command("from pathlib import Path; Path('ran').touch()")}
        for bad in (
            [], None, {"checks": {}}, {"ignore": [False]}, {"ignore": [" "]},
            *({"checks": [first, check]} for check in (
                123, {"command": "ok"}, {"name": "", "command": "ok"},
                {"name": 2, "command": "ok"}, {"name": "bad", "command": []},
                {"name": "bad", "command": "   "}, {"name": "bad", "command": "'' arg"},
                {"name": "bad", "command": "one 'two"}, {"name": "bad", "command": "one\0two"},
                *({**first, "timeout_seconds": value} for value in
                  (None, True, 0, -1, "NaN", 1e300, float("inf"), float("nan"))),
            )),
        ):
            with self.subTest(config=bad):
                self.config.write_text(json.dumps(bad))
                self.assertIn("config error", self.run_preflight(1).stderr)
                self.assertFalse((self.repo / "ran").exists())

    def test_explicit_missing_config_cannot_silently_skip_checks(self):
        self.assertIn(str(self.config), self.run_preflight(1).stderr)

    def test_timeout_and_missing_executable_still_report_later_checks(self):
        self.config.write_text(json.dumps({"checks": [
            {"name": "slow", "command": python_command("import time; time.sleep(1)"), "timeout_seconds": 0.05},
            {"name": "missing", "command": shlex.quote(str(self.repo / "not-installed"))},
            {"name": "last", "command": python_command("import time; time.sleep(.1); print('still ran')")},
        ]}))
        report = json.loads(self.run_preflight(2).stdout)["deterministic_checks"]
        self.assertFalse(report["all_passed"])
        slow, missing, last = report["checks"]
        self.assertEqual([item["exit_code"] for item in report["checks"]], [124, 127, 0])
        self.assertFalse(slow["passed"])
        self.assertIn("timed out", slow["output_summary"].lower())
        self.assertIn("0.05", slow["output_summary"])
        self.assertFalse(missing["passed"])
        self.assertTrue(last["passed"])
        self.assertEqual(last["output_summary"], "still ran")

    def test_skip_checks_and_shell_metacharacters(self):
        command = python_command("import sys; print(' '.join(sys.argv[1:])); sys.stdout.buffer.write(b'\\xff')")
        self.config.write_text(json.dumps({"checks": [
            {"name": "args", "command": command + " ; touch injected", "timeout_seconds": 2},
        ]}))
        self.assertTrue(json.loads(self.run_preflight(0, "--skip-checks").stdout)["deterministic_checks"]["skipped"])
        check, = json.loads(self.run_preflight(0).stdout)["deterministic_checks"]["checks"]
        self.assertIn("; touch injected", check["output_summary"])
        self.assertFalse((self.repo / "injected").exists())

    @unittest.skipUnless(os.name == "posix", "Process groups are a POSIX feature")
    def test_timeout_stops_subprocesses_of_the_check(self):
        child = "from pathlib import Path; import time; time.sleep(.6); Path('orphan').touch()"
        parent = (
            "import subprocess, sys, time; from pathlib import Path; "
            f"subprocess.Popen([sys.executable, '-c', {child!r}]); "
            "Path('started').touch(); time.sleep(2)"
        )
        self.config.write_text(json.dumps({"checks": [
            {"name": "wrapper", "command": python_command(parent), "timeout_seconds": .4},
        ]}))
        self.run_preflight(2)
        self.assertTrue((self.repo / "started").exists())
        time.sleep(.8)
        self.assertFalse((self.repo / "orphan").exists())
