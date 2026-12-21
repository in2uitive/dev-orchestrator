"""Deterministic test suite for Meta-System #3 (fix-bug / repro_gate.py)."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPRO_GATE = ROOT / "skills" / "fix-bug" / "scripts" / "repro_gate.py"
SPEC_GATE = ROOT / "skills" / "build-feature" / "scripts" / "spec_gate.py"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ("init", "-b", "main"),
        ("config", "user.email", "solo@example.com"),
        ("config", "user.name", "Solo Dev"),
    ):
        _git(repo, *cmd)
    (repo / ".gitignore").write_text(".harness/\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text("def divide(a, b):\n    return a / b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import unittest\nfrom src.calc import divide\n"
        "class T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(divide(4, 2), 2)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


def _add_failing_repro(repo: Path) -> str:
    (repo / "tests" / "test_repro.py").write_text(
        "import unittest\nfrom src.calc import divide\n"
        "class Repro(unittest.TestCase):\n"
        "    def test_zero(self):\n        self.assertIsNone(divide(1, 0))\n",
        encoding="utf-8",
    )
    return f"{sys.executable} -m unittest tests.test_repro -v"


class TestReproBaseline(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.sha = _init_repo(self.repo)
        self.spec = self.repo.parent / "spec.json"

    def run_failing_test(self, action: str, pattern: str = "expected failure") -> subprocess.CompletedProcess[str]:
        test = "tests/test_repro.py"
        (self.repo / test).write_text(
            f"from pathlib import Path\nimport subprocess\n{action}\nraise AssertionError('expected failure')\n"
        )
        return subprocess.run(
            [sys.executable, REPRO_GATE, "--repo", self.repo, "--repro-cmd", shlex.join([sys.executable, test]),
             "--expected-failure-regex", pattern, "--emit-spec", self.spec,
             "--slug", "div-zero", "--allowed-path", "src/calc.py"],
            capture_output=True, text=True,
        )

    def test_source_edits_during_failure_block_reproduction_and_spec(self) -> None:
        proc = self.run_failing_test("Path('src/calc.py').write_text('edited')\nPath('src/new.py').touch()")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertFalse(report["repro_verified"])
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["non_test_files"], ["src/calc.py", "src/new.py"])
        self.assertIn("src/calc.py", " ".join(report["errors"]))
        self.assertFalse(self.spec.exists())

    def test_review_ignore_patterns_do_not_hide_tracked_source_changes(self) -> None:
        _git(self.repo, "mv", "src/calc.py", "src/calc.generated.py")
        _git(self.repo, "commit", "-m", "track generated source")
        proc = self.run_failing_test("Path('src/calc.generated.py').write_text('edited')")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["non_test_files"], ["src/calc.generated.py"])

    def test_head_change_blocks_even_with_a_clean_production_diff(self) -> None:
        proc = self.run_failing_test(
            "subprocess.run(['git', 'commit', '--allow-empty', '-m', 'move fixture HEAD'], check=True)"
        )
        self.assertNotEqual(_git(self.repo, "rev-parse", "HEAD"), self.sha)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["baseline_sha"], self.sha)
        self.assertEqual(report["non_test_files"], [])
        self.assertIn("HEAD", " ".join(report["errors"]))
        self.assertFalse(self.spec.exists())

    def test_dirty_production_baseline_skips_command(self) -> None:
        (self.repo / "src/calc.py").write_text("edited")
        proc = self.run_failing_test("Path('tests/ran').touch()")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertFalse((self.repo / "tests/ran").exists())
        report = json.loads(proc.stdout)
        self.assertIsNone(report["exit_code"])
        self.assertEqual(report["non_test_files"], ["src/calc.py"])
        self.assertFalse(self.spec.exists())

    def test_invalid_failure_regex_rejected_before_launch(self) -> None:
        for regex in ("[", "x{999999999999}"):
            with self.subTest(regex=regex):
                proc = self.run_failing_test("Path('tests/ran').touch()", regex)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertFalse((self.repo / "tests/ran").exists())
                self.assertIn("--expected-failure-regex", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertFalse(self.spec.exists())


class TestReproGate(unittest.TestCase):
    def test_repro_gate_passes_on_failing_test_only_repro(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            sha = _init_repo(repo)
            repro_cmd = _add_failing_repro(repo)
            out_path = repo / ".harness" / "bugs" / "div-zero" / "repro.json"
            proc = subprocess.run(
                [
                    sys.executable, str(REPRO_GATE), "--repo", str(repo),
                    "--repro-cmd", repro_cmd, "--expected-failure-regex", "ZeroDivisionError",
                    "--out", str(out_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertTrue(report["repro_verified"])
            self.assertEqual(report["baseline_sha"], sha)
            self.assertEqual(report["mode"], "command")
            self.assertEqual(report["changed_test_files"], ["tests/test_repro.py"])
            self.assertIn("ZeroDivisionError", report["proof"])

    def test_repro_gate_blocks_prod_edits_passing_cmd_127_and_wrong_regex(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            _init_repo(repo)
            repro_cmd = _add_failing_repro(repo)

            def _run(*extra: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, str(REPRO_GATE), "--repo", str(repo), *extra],
                    capture_output=True, text=True, check=False,
                )

            # 1. Passing command (exit 0) -> exit 2
            p_pass = _run("--repro-cmd", f"{sys.executable} -m unittest tests.test_calc -v")
            self.assertEqual(p_pass.returncode, 2)
            self.assertFalse(json.loads(p_pass.stdout)["repro_verified"])

            # 2. Command not found (exit 127) -> exit 2
            p_127 = _run("--repro-cmd", "nonexistent_cmd_xyz_999")
            self.assertEqual(p_127.returncode, 2)
            self.assertEqual(json.loads(p_127.stdout)["exit_code"], 127)

            # 3. Wrong failure regex -> exit 2
            p_re = _run("--repro-cmd", repro_cmd, "--expected-failure-regex", "KeyError")
            self.assertEqual(p_re.returncode, 2)
            self.assertTrue(any("expected-failure-regex" in e for e in json.loads(p_re.stdout)["errors"]))

            # 4. Production file modified before repro lock (still raises ZeroDivisionError) -> exit 2
            (repo / "src" / "calc.py").write_text("# touched\ndef divide(a, b):\n    return a / b\n", encoding="utf-8")
            p_prod = _run("--repro-cmd", repro_cmd, "--expected-failure-regex", "ZeroDivisionError")
            self.assertEqual(p_prod.returncode, 2)
            prod_data = json.loads(p_prod.stdout)
            self.assertEqual(prod_data["non_test_files"], ["src/calc.py"])
            self.assertTrue(all("expected-failure-regex" not in e for e in prod_data["errors"]))

    def test_repro_gate_runtime_repro_fallback_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            repo = base / "repo"
            _init_repo(repo)
            ev_path = base / "runtime-repro.json"

            def _run(extra: list[str]) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, str(REPRO_GATE), "--repo", str(repo), *extra],
                    capture_output=True, text=True, check=False,
                )

            # Missing both or nonexistent --runtime-repro file -> exit 2
            self.assertEqual(_run([]).returncode, 2)
            p_miss = _run(["--runtime-repro", str(base / "nonexistent.json")])
            self.assertEqual(p_miss.returncode, 2)
            self.assertEqual(json.loads(p_miss.stdout)["mode"], "runtime_evidence")

            # Too-short proof -> exit 2
            ev_path.write_text(json.dumps({"proof": "too short", "recorded_at": "2026-12-06T23:00:00Z"}), encoding="utf-8")
            self.assertEqual(_run(["--runtime-repro", str(ev_path)]).returncode, 2)

            # Bad ISO timestamp -> exit 2
            ev_path.write_text(json.dumps({"proof": "POST /checkout returned 500 on duplicate key", "recorded_at": "yesterday"}), encoding="utf-8")
            self.assertEqual(_run(["--runtime-repro", str(ev_path)]).returncode, 2)

            # Missing artifact_path -> exit 2
            ev_path.write_text(json.dumps({
                "proof": "POST /checkout returned 500 on duplicate key",
                "recorded_at": "2026-12-06T23:00:00Z",
                "artifact_path": "missing_trace.log",
            }), encoding="utf-8")
            self.assertEqual(_run(["--runtime-repro", str(ev_path)]).returncode, 2)

            # Valid runtime repro with existing artifact -> exit 0
            trace = base / "trace.log"
            trace.write_text("500 Internal Server Error\n", encoding="utf-8")
            ev_path.write_text(json.dumps({
                "proof": "POST /checkout returned 500 on duplicate key",
                "recorded_at": "2026-12-06T23:00:00Z",
                "artifact_path": str(trace),
            }), encoding="utf-8")
            ok = _run(["--runtime-repro", str(ev_path)])
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            data = json.loads(ok.stdout)
            self.assertTrue(data["repro_verified"])
            self.assertEqual(data["mode"], "runtime_evidence")

    def test_repro_gate_emits_spec_passing_spec_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            repo = base / "repo"
            _init_repo(repo)
            repro_cmd = _add_failing_repro(repo)
            reg_cmd = f"{sys.executable} -m unittest discover -s tests -v"

            # 1. Low-risk path -> small tier, default max_diff_lines=200, passes spec_gate.py
            small_spec = base / "small-spec.json"
            p1 = subprocess.run(
                [
                    sys.executable, str(REPRO_GATE), "--repo", str(repo),
                    "--repro-cmd", repro_cmd, "--expected-failure-regex", "ZeroDivisionError",
                    "--emit-spec", str(small_spec), "--slug", "div-zero",
                    "--allowed-path", "src/calc.py", "--regression-cmd", reg_cmd,
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
            sp1 = json.loads(small_spec.read_text(encoding="utf-8"))
            self.assertEqual(sp1["tier"], "small")
            self.assertEqual(sp1["slices"][0]["max_diff_lines"], 200)
            self.assertEqual(len(sp1["acceptance_criteria"]), 2)
            sg1 = subprocess.run(
                [sys.executable, str(SPEC_GATE), "--spec", str(small_spec)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(sg1.returncode, 0, sg1.stdout + sg1.stderr)

            # 2. High-risk path -> auto-escalates to standard tier and passes spec_gate.py
            std_spec = base / "std-spec.json"
            p2 = subprocess.run(
                [
                    sys.executable, str(REPRO_GATE), "--repo", str(repo),
                    "--repro-cmd", repro_cmd, "--emit-spec", str(std_spec),
                    "--slug", "auth-token-fix", "--allowed-path", "src/auth/tokens.py",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
            sp2 = json.loads(std_spec.read_text(encoding="utf-8"))
            self.assertEqual(sp2["tier"], "standard")
            sg2 = subprocess.run(
                [sys.executable, str(SPEC_GATE), "--spec", str(std_spec)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(sg2.returncode, 0, sg2.stdout + sg2.stderr)

    def test_repro_gate_runtime_emit_spec_and_blocked_no_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            repo = base / "repo"
            _init_repo(repo)

            # 1. Blocked repro (exit 0 baseline cmd) must NOT write --emit-spec file
            blocked_spec = base / "blocked-spec.json"
            p_block = subprocess.run(
                [
                    sys.executable, str(REPRO_GATE), "--repo", str(repo),
                    "--repro-cmd", f"{sys.executable} -m unittest tests.test_calc -v",
                    "--emit-spec", str(blocked_spec), "--slug", "no-bug",
                    "--allowed-path", "src/calc.py",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_block.returncode, 2)
            self.assertFalse(blocked_spec.exists())

            # 2. --runtime-repro + --emit-spec produces a runtime_evidence spec valid under spec_gate.py
            ev_path = base / "runtime-repro.json"
            ev_path.write_text(
                json.dumps({"proof": "Live checkout webhook timed out with 504 on retry", "recorded_at": "2026-12-06T23:00:00Z"}),
                encoding="utf-8",
            )
            rt_spec = base / "rt-spec.json"
            p_rt = subprocess.run(
                [
                    sys.executable, str(REPRO_GATE), "--repo", str(repo),
                    "--runtime-repro", str(ev_path), "--emit-spec", str(rt_spec),
                    "--slug", "webhook-timeout", "--allowed-path", "src/calc.py",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_rt.returncode, 0, p_rt.stdout + p_rt.stderr)
            spec_obj = json.loads(rt_spec.read_text(encoding="utf-8"))
            self.assertEqual(spec_obj["acceptance_criteria"][0]["verification_type"], "runtime_evidence")
            sg = subprocess.run(
                [sys.executable, str(SPEC_GATE), "--spec", str(rt_spec)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(sg.returncode, 0, sg.stdout + sg.stderr)

            # 3. Invalid --slug returns exit 1
            p_bad = subprocess.run(
                [
                    sys.executable, str(REPRO_GATE), "--repo", str(repo),
                    "--runtime-repro", str(ev_path), "--emit-spec", str(base / "bad.json"),
                    "--slug", "Bad_Slug!", "--allowed-path", "src/calc.py",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_bad.returncode, 1)


if __name__ == "__main__":
    unittest.main()
