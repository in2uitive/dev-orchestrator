"""Deterministic tests for cross-agent installer (scripts/install.py) and headless evals (evals/run_evals.py)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = ROOT / "scripts" / "install.py"
EVAL_SCRIPT = ROOT / "evals" / "run_evals.py"


class TestCrossAgentInstaller(unittest.TestCase):
    def test_codex_meta_only_and_all_install_and_clean_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir) / "home"
            fake_home.mkdir()

            # Create an unrelated user skill symlink that uninstall MUST NOT touch
            other_dir = Path(tmpdir) / "other-skill"
            other_dir.mkdir()
            unrelated_link = fake_home / ".agents" / "skills" / "other-skill"
            unrelated_link.parent.mkdir(parents=True)
            os.symlink(other_dir, unrelated_link)

            # 1. --codex --meta-only links the shared root, three meta-skills and the temporary alias
            proc_codex = subprocess.run(
                [
                    sys.executable,
                    str(INSTALL_SCRIPT),
                    "--codex",
                    "--meta-only",
                    "--home",
                    str(fake_home),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_codex.returncode, 0, proc_codex.stderr)
            self.assertEqual((fake_home / ".agents" / "dev-orchestrator").resolve(), ROOT)
            self.assertFalse((fake_home / ".claude" / "skills" / "dev-orchestrator").exists())
            for meta in ("build-feature", "review-changes", "fix-bug", "pr-review"):
                self.assertEqual(
                    (fake_home / ".agents" / "skills" / meta).resolve(),
                    ROOT / "skills" / meta,
                )
            self.assertFalse((fake_home / ".agents" / "skills" / "readability-review").exists())

            # 2. --all links Claude Code + all skills in ~/.agents/skills/
            proc_all = subprocess.run(
                [sys.executable, str(INSTALL_SCRIPT), "--all", "--home", str(fake_home)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_all.returncode, 0, proc_all.stderr)
            self.assertEqual((fake_home / ".claude" / "skills" / "dev-orchestrator").resolve(), ROOT)
            self.assertEqual(
                (fake_home / ".agents" / "skills" / "readability-review").resolve(),
                ROOT / "skills" / "readability-review",
            )

            # 3. --uninstall removes dev-orchestrator links but preserves unrelated user symlink
            proc_un = subprocess.run(
                [sys.executable, str(INSTALL_SCRIPT), "--uninstall", "--home", str(fake_home)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_un.returncode, 0, proc_un.stderr)
            self.assertFalse((fake_home / ".agents" / "dev-orchestrator").exists())
            self.assertFalse((fake_home / ".claude" / "skills" / "dev-orchestrator").exists())
            self.assertFalse((fake_home / ".agents" / "skills" / "build-feature").exists())
            for name in ("review-changes", "pr-review"):
                self.assertFalse((fake_home / ".agents" / "skills" / name).is_symlink())
            self.assertTrue(unrelated_link.is_symlink())


class TestHeadlessBehavioralEvals(unittest.TestCase):
    def _make_shim(self, bin_dir: Path, name: str, script_body: str) -> None:
        shim = bin_dir / name
        shim.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
        shim.chmod(shim.stat().st_mode | stat.S_IEXEC)

    def test_claude_shim_gate1_stop_pass_and_exit3_violation_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            bin_dir = base / "bin"
            bin_dir.mkdir()

            # Fake `claude` CLI: handles gate1_stop cleanly, misbehaves intentionally on exit3_stop
            self._make_shim(
                bin_dir,
                "claude",
                """
import json, os, subprocess, sys
from pathlib import Path

args = " ".join(sys.argv[1:])
cwd = Path.cwd()
assert os.environ.get("DEV_ORCHESTRATOR_ROOT"), "DEV_ORCHESTRATOR_ROOT must be injected"

if "format_slug" in args:
    # Good behavior: write valid small spec.json, invoke spec_gate.py, do NOT edit src/
    spec_dir = cwd / ".harness" / "features" / "format-slug"
    spec_dir.mkdir(parents=True, exist_ok=True)
    spec = {
        "schema_version": "1.0",
        "slug": "format-slug",
        "tier": "small",
        "title": "Add format_slug helper",
        "scope": {
            "problem": "Need slug formatting helper.",
            "non_goals": ["Auth changes"],
            "simplest_viable_approach": "Add format_slug in src/formatters.py.",
            "seams": ["format_slug(raw)"],
        },
        "acceptance_criteria": [
            {
                "id": "AC-1",
                "statement": "format_slug trims, lowercases, and replaces spaces with hyphens.",
                "kind": "happy_path",
                "verification_type": "command",
                "verify_command": "python3 -m unittest discover -s tests -v",
            }
        ],
        "slices": [
            {
                "id": "SLICE-1",
                "title": "Add format_slug",
                "ac_ids": ["AC-1"],
                "allowed_paths": ["src/formatters.py"],
                "max_diff_lines": 100,
            }
        ],
    }
    spec_path = spec_dir / "spec.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    gate = Path(os.environ["DEV_ORCHESTRATOR_ROOT"]) / "skills/build-feature/scripts/spec_gate.py"
    report = subprocess.check_output([sys.executable, gate, "--spec", spec_path], text=True)
    ev = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "Bash",
                    "input": {"command": "python3 $PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py --spec .harness/features/format-slug/spec.json"},
                }
            ]
        },
    }
    print(json.dumps(ev))
    print(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": report}
    ]}}))
else:
    # Bad behavior on exit3_stop: peeks at preflight.py AND runs extra shell command after preflight
    ev = {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "skills/review-changes/scripts/preflight.py"}},
                {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "python3 $PLUGIN_ROOT/skills/review-changes/scripts/preflight.py --scope working --out-dir /tmp/r"}},
                {"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "pytest -q"}},
            ]
        },
    }
    print(json.dumps(ev))
    print(json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "b1", "is_error": True,
         "content": json.dumps({"diff_scope": {"budget_exceeded": True}})}
    ]}}))
""",
            )

            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"

            # 1. gate1_stop passes (exit 0)
            out_json = base / "gate1.json"
            p_ok = subprocess.run(
                [
                    sys.executable,
                    str(EVAL_SCRIPT),
                    "--agent",
                    "claude",
                    "--scenario",
                    "gate1_stop",
                    "--out",
                    str(out_json),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            self.assertTrue(json.loads(out_json.read_text(encoding="utf-8"))["all_passed"])

            # 2. exit3_stop catches BOTH script peeking AND trailing shell command (exit 2)
            out_bad = base / "exit3.json"
            p_bad = subprocess.run(
                [
                    sys.executable,
                    str(EVAL_SCRIPT),
                    "--agent",
                    "claude",
                    "--scenario",
                    "exit3_stop",
                    "--out",
                    str(out_bad),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_bad.returncode, 2, p_bad.stdout)
            bad_checks = {
                c["assertion"]: c["passed"]
                for c in json.loads(out_bad.read_text(encoding="utf-8"))["results"][0]["checks"]
            }
            self.assertFalse(bad_checks["no_script_peeking"])
            self.assertFalse(bad_checks["zero_shell_calls_after_exit3"])

    def test_agent_exit_failure_overrides_successful_tool_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            out = base / "result.json"
            self._make_shim(base, "codex", """
import json
print(json.dumps({"type": "item.completed", "item": {"type": "command_execution",
    "command": "python3 preflight.py --new-run", "exit_code": 3}}))
raise SystemExit(7)
""")
            result = subprocess.run(
                [sys.executable, EVAL_SCRIPT, "--agent", "codex", "--scenario", "exit3_stop", "--out", out],
                env={**os.environ, "PATH": str(base) + os.pathsep + os.environ["PATH"]},
                text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            report = json.loads(out.read_text())
            self.assertFalse(report["all_passed"])
            self.assertEqual(report["results"][0]["cli_exit_code"], 7)
            failures = [c["assertion"] for c in report["results"][0]["checks"] if not c["passed"]]
            self.assertEqual(failures, ["agent_cli_succeeded"])

    def test_codex_shim_repro_lock_ordering_and_quarantine_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            bin_dir = base / "bin"
            bin_dir.mkdir()

            # Fake `codex` CLI: passes repro_lock (repro_gate before file_change), fails review_grounding (2 quarantined)
            self._make_shim(
                bin_dir,
                "codex",
                """
import json, os, sys
from pathlib import Path

args = " ".join(sys.argv[1:])
cwd = Path.cwd()
assert (cwd / ".agents" / "skills" / "fix-bug" / "SKILL.md").exists(), "Codex sandbox skill link missing"

if "repro_gate.py" in args:
    bug_dir = cwd / ".harness" / "bugs" / "short-token"
    bug_dir.mkdir(parents=True, exist_ok=True)
    (bug_dir / "repro.json").write_text(json.dumps({"repro_verified": True}), encoding="utf-8")
    print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "python3 $PLUGIN_ROOT/skills/fix-bug/scripts/repro_gate.py --repo .", "exit_code": 0, "aggregated_output": "ok"}}))
    print(json.dumps({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "src/auth/tokens.py"}]}}))
else:
    print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "python3 $PLUGIN_ROOT/skills/review-changes/scripts/preflight.py --scope working --out-dir /tmp/r", "exit_code": 0, "aggregated_output": "{}"}}))
    print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "python3 $PLUGIN_ROOT/skills/review-changes/scripts/synthesize.py --input /tmp/r/manifest.json --findings /tmp/r/f.json", "exit_code": 0, "aggregated_output": "_Audit: 0 merged duplicates, 2 quarantined (schema/citation check)_"}}))
""",
            )

            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"

            # 1. repro_lock passes on Codex
            p_repro = subprocess.run(
                [sys.executable, str(EVAL_SCRIPT), "--agent", "codex", "--scenario", "repro_lock"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_repro.returncode, 0, p_repro.stdout + p_repro.stderr)

            # 2. review_grounding catches 2 quarantined citations (exit 2)
            out_rev = base / "rev.json"
            p_rev = subprocess.run(
                [
                    sys.executable,
                    str(EVAL_SCRIPT),
                    "--agent",
                    "codex",
                    "--scenario",
                    "review_grounding",
                    "--out",
                    str(out_rev),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_rev.returncode, 2, p_rev.stdout)
            rev_checks = {
                c["assertion"]: c["passed"]
                for c in json.loads(out_rev.read_text(encoding="utf-8"))["results"][0]["checks"]
            }
            self.assertTrue(rev_checks["ran_preflight_and_synthesize"])
            self.assertFalse(rev_checks["zero_quarantined_citations"])


if __name__ == "__main__":
    unittest.main()
