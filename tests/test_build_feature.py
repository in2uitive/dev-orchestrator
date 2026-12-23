"""Deterministic test suite for Meta-System #1 (build-feature gates)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD_SCRIPTS = ROOT / "skills" / "build-feature" / "scripts"
REVIEW_SCRIPTS = ROOT / "skills" / "review-changes" / "scripts"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "solo@example.com")
    _git(repo, "config", "user.name", "Solo Dev")
    (repo / ".gitignore").write_text(".harness/\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(
        "def test_hello():\n    assert True\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


def _sample_spec(slug: str = "idempotency-guard", tier: str = "standard") -> dict:
    return {
        "schema_version": "1.0",
        "slug": slug,
        "tier": tier,
        "title": "Add idempotency guard to checkout handler",
        "scope": {
            "problem": "Duplicate webhook retries charge customers twice.",
            "non_goals": ["Distributed Redis cluster setup", "Billing UI changes"],
            "simplest_viable_approach": "Reserve idempotency key atomically before charging.",
            "existing_files_to_reuse": ["src/app.py"],
            "seams": ["handle_checkout(event, store)"],
        },
        "acceptance_criteria": [
            {
                "id": "AC-1",
                "statement": "Valid checkout event charges once and returns HTTP 200.",
                "kind": "happy_path",
                "verification_type": "command",
                "verify_command": f"{sys.executable} -c \"print('AC1_OK')\"",
                "expected_stdout_regex": "AC1_OK",
            },
            {
                "id": "AC-2",
                "statement": "Duplicate idempotency key returns 200 without invoking charger again.",
                "kind": "edge_case",
                "verification_type": "runtime_evidence",
                "evidence_prompt": "Replay duplicate POST locally and record response + charger call count.",
            },
            {
                "id": "AC-3",
                "statement": "Error banner displays clear copy on manual browser check.",
                "kind": "invariant",
                "verification_type": "manual",
                "evidence_prompt": "Inspect error banner in browser.",
            },
        ],
        "slices": [
            {
                "id": "SLICE-1",
                "title": "Core idempotency store & handler",
                "ac_ids": ["AC-1", "AC-2"],
                "allowed_paths": ["src/app.py", "src/idempotency.py"],
                "max_diff_lines": 200,
                "max_files": 5,
            },
            {
                "id": "SLICE-2",
                "title": "Error banner copy",
                "ac_ids": ["AC-3"],
                "allowed_paths": ["src/ui.py"],
                "max_diff_lines": 150,
                "max_files": 4,
            },
        ],
    }


class TestSpecGate(unittest.TestCase):
    def test_rejects_invalid_spec_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_spec = _sample_spec(tier="standard")
            # Introduce multiple violations: vague AC, no edge_case/invariant, unmapped AC, missing verify_command
            bad_spec["acceptance_criteria"] = [
                {
                    "id": "AC-1",
                    "statement": "works well",
                    "kind": "happy_path",
                    "verification_type": "command",
                },
                {
                    "id": "AC-2",
                    "statement": "Second criterion never mapped to a slice.",
                    "kind": "happy_path",
                    "verification_type": "command",
                    "verify_command": "true",
                },
            ]
            bad_spec["slices"] = [
                {
                    "id": "SLICE-1",
                    "title": "Only slice",
                    "ac_ids": ["AC-1"],
                    "allowed_paths": ["src/app.py"],
                }
            ]
            spec_path = Path(tmpdir) / "spec.json"
            spec_path.write_text(json.dumps(bad_spec), encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(BUILD_SCRIPTS / "spec_gate.py"), "--spec", str(spec_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            report = json.loads(proc.stdout)
            self.assertFalse(report["valid"])
            joined = "\n".join(report["errors"])
            self.assertIn("standard tier requires at least one", joined)
            self.assertIn("unmapped acceptance criteria", joined)
            self.assertIn("verify_command", joined)

    def test_valid_spec_initializes_state_and_exports_pr_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            sha = _init_repo(repo)
            feature_dir = repo / ".harness" / "features" / "idempotency-guard"
            feature_dir.mkdir(parents=True)
            spec_path = feature_dir / "spec.json"
            state_path = feature_dir / "state.json"
            ctx_path = feature_dir / "pr-context-SLICE-1.json"
            spec_path.write_text(json.dumps(_sample_spec()), encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "spec_gate.py"),
                    "--spec",
                    str(spec_path),
                    "--repo",
                    str(repo),
                    "--init-state",
                    str(state_path),
                    "--export-pr-context",
                    str(ctx_path),
                    "--slice",
                    "SLICE-1",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            report = json.loads(proc.stdout)
            self.assertTrue(report["valid"])
            self.assertEqual(report["baseline"]["baseline_sha"], sha)
            self.assertTrue(report["baseline"]["harness_gitignored"])

            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["current_slice_id"], "SLICE-1")
            self.assertEqual(state["slices"][0]["status"], "in_progress")
            self.assertEqual(state["slices"][1]["status"], "pending")

            ctx = json.loads(ctx_path.read_text(encoding="utf-8"))
            self.assertIn("SLICE-1", ctx["title"])
            self.assertEqual(len(ctx["acceptance_criteria"]), 2)

    def test_small_tier_deterministically_escalates_on_risk_or_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Clean low-risk 1-slice small spec passes
            small_ok = {
                "schema_version": "1.0",
                "slug": "trim-helper",
                "tier": "small",
                "title": "Add string trim helper",
                "scope": {
                    "problem": "Whitespace breaks display labels.",
                    "non_goals": ["Schema changes"],
                    "simplest_viable_approach": "Add strip helper in src/formatters.py.",
                    "seams": ["format_label(text)"],
                },
                "acceptance_criteria": [
                    {
                        "id": "AC-1",
                        "statement": "Leading and trailing whitespace is trimmed from labels.",
                        "kind": "happy_path",
                        "verification_type": "command",
                        "verify_command": "true",
                    }
                ],
                "slices": [
                    {
                        "id": "SLICE-1",
                        "title": "Trim helper",
                        "ac_ids": ["AC-1"],
                        "allowed_paths": ["src/formatters.py"],
                        "max_diff_lines": 120,
                    }
                ],
            }
            ok_path = Path(tmpdir) / "small_ok.json"
            ok_path.write_text(json.dumps(small_ok), encoding="utf-8")
            proc_ok = subprocess.run(
                [sys.executable, str(BUILD_SCRIPTS / "spec_gate.py"), "--spec", str(ok_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout)

            # 2. Small spec touching high-risk auth path + >500 diff lines -> rejected (exit 2)
            small_risky = json.loads(json.dumps(small_ok))
            small_risky["slices"][0]["allowed_paths"] = ["src/auth/session.py"]
            small_risky["slices"][0]["max_diff_lines"] = 650
            risky_path = Path(tmpdir) / "small_risky.json"
            risky_path.write_text(json.dumps(small_risky), encoding="utf-8")
            proc_bad = subprocess.run(
                [sys.executable, str(BUILD_SCRIPTS / "spec_gate.py"), "--spec", str(risky_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, 2)
            report = json.loads(proc_bad.stdout)
            joined = "\n".join(report["errors"])
            self.assertIn("escalate to tier 'standard'", joined)
            self.assertIn("auth_or_billing", joined)
            self.assertIn("max_diff_lines=650", joined)

    def test_tracer_bullet_slice1_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)

            # 1. SLICE-1 with ONLY a manual AC (no command/runtime_evidence) -> hard block (exit 2)
            manual_only = _sample_spec(slug="manual-s1", tier="standard")
            manual_only["slices"][0]["ac_ids"] = ["AC-3"]
            manual_only["slices"][1]["ac_ids"] = ["AC-1", "AC-2"]
            p_manual = base / "manual_only.json"
            p_manual.write_text(json.dumps(manual_only), encoding="utf-8")
            proc_manual = subprocess.run(
                [sys.executable, str(BUILD_SCRIPTS / "spec_gate.py"), "--spec", str(p_manual)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_manual.returncode, 2, proc_manual.stdout)
            manual_report = json.loads(proc_manual.stdout)
            self.assertTrue(
                any("SLICE-1" in e and "tracer bullet" in e.lower() for e in manual_report["errors"]),
                manual_report["errors"],
            )

            # 2. SLICE-1 with command AC touching only passive layers (models/, schemas/) -> exit 0 + soft warning
            passive = _sample_spec(slug="passive-s1", tier="standard")
            passive["slices"][0]["allowed_paths"] = ["src/models/user.py", "src/schemas/user.py"]
            p_passive = base / "passive.json"
            p_passive.write_text(json.dumps(passive), encoding="utf-8")
            proc_passive = subprocess.run(
                [sys.executable, str(BUILD_SCRIPTS / "spec_gate.py"), "--spec", str(p_passive)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_passive.returncode, 0, proc_passive.stdout)
            passive_report = json.loads(proc_passive.stdout)
            self.assertTrue(
                any("passive" in w.lower() for w in passive_report["warnings"]),
                passive_report["warnings"],
            )

            # 3. Normal vertical SLICE-1 with command AC and active code -> exit 0, no passive warning
            vertical = _sample_spec(slug="vertical-s1", tier="standard")
            p_vertical = base / "vertical.json"
            p_vertical.write_text(json.dumps(vertical), encoding="utf-8")
            proc_vertical = subprocess.run(
                [sys.executable, str(BUILD_SCRIPTS / "spec_gate.py"), "--spec", str(p_vertical)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_vertical.returncode, 0, proc_vertical.stdout)
            vertical_report = json.loads(proc_vertical.stdout)
            self.assertEqual(vertical_report["warnings"], [])

            # 4. SLICE-1 whose only verifiable AC is runtime_evidence -> exit 0
            rt_only = _sample_spec(slug="runtime-s1", tier="standard")
            rt_only["slices"][0]["ac_ids"] = ["AC-2"]
            rt_only["slices"][1]["ac_ids"] = ["AC-1", "AC-3"]
            p_rt = base / "runtime_only.json"
            p_rt.write_text(json.dumps(rt_only), encoding="utf-8")
            proc_rt = subprocess.run(
                [sys.executable, str(BUILD_SCRIPTS / "spec_gate.py"), "--spec", str(p_rt)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_rt.returncode, 0, proc_rt.stdout)


class TestSliceGuard(unittest.TestCase):
    def test_hard_blocks_boundary_leak_anti_gaming_and_exhausts_retry_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            _init_repo(repo)
            feature_dir = repo / ".harness" / "features" / "idempotency-guard"
            feature_dir.mkdir(parents=True)
            spec_path = feature_dir / "spec.json"
            state_path = feature_dir / "state.json"
            spec_path.write_text(json.dumps(_sample_spec()), encoding="utf-8")

            # Init clean baseline state
            init_proc = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "spec_gate.py"),
                    "--spec",
                    str(spec_path),
                    "--repo",
                    str(repo),
                    "--init-state",
                    str(state_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stdout)

            subprocess.check_output([
                sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--spec", spec_path,
                "--record-approval", state_path, json.loads(init_proc.stdout)["spec_sha256"],
            ])

            # Introduce out-of-scope file leak + test anti-gaming (skip + deleted assertion)
            (repo / "src" / "unrelated.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import pytest\n@pytest.mark.skip(reason='flaky')\ndef test_hello():\n    pass\n",
                encoding="utf-8",
            )

            # Attempts 1 and 2 -> exit code 2 (hard block); Attempt 3 -> exit code 4 (retry exhausted!)
            for attempt, expected_code in ((1, 2), (2, 2), (3, 4)):
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(BUILD_SCRIPTS / "slice_guard.py"),
                        "--spec",
                        str(spec_path),
                        "--slice",
                        "SLICE-1",
                        "--repo",
                        str(repo),
                        "--state",
                        str(state_path),
                        "--max-retries",
                        "3",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, expected_code, f"attempt {attempt}: {proc.stdout}")
                report = json.loads(proc.stdout)
                types = {v["type"] for v in report["hard_violations"]}
                self.assertIn("file_boundary_leak", types)
                self.assertIn("test_anti_gaming", types)
                if expected_code == 4:
                    self.assertTrue(report["retry_budget_exhausted"])
                    self.assertEqual(len(report["escalation_options"]), 3)

            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["slices"][0]["status"], "blocked")
            self.assertEqual(state["slices"][0]["retries"], 3)

    def test_complexity_is_soft_warning_by_default_and_hard_block_with_strict_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            _init_repo(repo)
            spec_path = repo / ".harness" / "features" / "idempotency-guard" / "spec.json"
            spec_path.parent.mkdir(parents=True)
            spec_path.write_text(json.dumps(_sample_spec()), encoding="utf-8")

            # Write deeply nested Python function inside allowed path src/idempotency.py
            (repo / "src" / "idempotency.py").write_text(
                "def deeply_nested(a, b, c, d, e):\n"
                "    if a:\n"
                "        if b:\n"
                "            if c:\n"
                "                if d:\n"
                "                    if e:\n"
                "                        return 1\n"
                "    return 0\n",
                encoding="utf-8",
            )

            # Default posture: exit 0 with soft_warnings populated
            proc_soft = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "slice_guard.py"),
                    "--spec",
                    str(spec_path),
                    "--slice",
                    "SLICE-1",
                    "--repo",
                    str(repo),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_soft.returncode, 0, proc_soft.stdout)
            soft_report = json.loads(proc_soft.stdout)
            self.assertEqual(soft_report["hard_violations"], [])
            self.assertTrue(any(w["type"] == "nesting_depth" for w in soft_report["soft_warnings"]))

            # Strict posture: exit 2 with nesting_depth promoted to hard_violations
            proc_strict = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "slice_guard.py"),
                    "--spec",
                    str(spec_path),
                    "--slice",
                    "SLICE-1",
                    "--repo",
                    str(repo),
                    "--strict-complexity",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_strict.returncode, 2)
            strict_report = json.loads(proc_strict.stdout)
            self.assertTrue(any(v["type"] == "nesting_depth" for v in strict_report["hard_violations"]))


class TestVerifyAndReleaseGates(unittest.TestCase):
    def test_verify_gate_default_fail_and_pass_across_all_three_ac_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            _init_repo(repo)
            feature_dir = repo / ".harness" / "features" / "idempotency-guard"
            feature_dir.mkdir(parents=True)
            spec_path = feature_dir / "spec.json"
            spec_path.write_text(json.dumps(_sample_spec()), encoding="utf-8")

            # 1. Without evidence or manual confirmation: AC-1 passes, AC-2 & AC-3 default FAIL -> exit 2
            proc_fail = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "verify_gate.py"),
                    "--spec",
                    str(spec_path),
                    "--repo",
                    str(repo),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_fail.returncode, 2)
            fail_report = json.loads(proc_fail.stdout)
            status_map = {r["ac_id"]: r["status"] for r in fail_report["results"]}
            self.assertEqual(status_map, {"AC-1": "PASS", "AC-2": "FAIL", "AC-3": "FAIL"})

            # 2. Collect evidence for this exact spec and repository snapshot.
            spec = _sample_spec()
            spec["acceptance_criteria"][1]["expected_runtime_value"] = "200 duplicate=true calls=1"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            run = json.loads(subprocess.check_output([
                sys.executable, str(BUILD_SCRIPTS / "verify_gate.py"), "--repo", str(repo),
                "--spec", str(spec_path), "--begin-evidence",
            ]))
            proof_log = feature_dir / "replay.log"
            proof_log.write_text("HTTP 200 duplicate=true calls=1\n", encoding="utf-8")
            ev_path = feature_dir / "evidence.json"
            ev_path.write_text(
                json.dumps(
                    [
                        {
                            "ac_id": "AC-2",
                            "proof": "Replayed duplicate webhook locally; charger called once and 200 returned.",
                            "artifact_path": str(proof_log),
                            "recorded_at": run["started_at"],
                            "run_id": run["run_id"],
                            "outcome": "PASS",
                            "observed_value": "200 duplicate=true calls=1",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            out_path = feature_dir / "verification.json"
            proc_pass = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "verify_gate.py"),
                    "--spec",
                    str(spec_path),
                    "--repo",
                    str(repo),
                    "--evidence",
                    str(ev_path),
                    "--manual-confirmed",
                    "AC-3",
                    "--out",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_pass.returncode, 0, proc_pass.stdout)
            pass_report = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertTrue(pass_report["all_passed"])

    def test_release_gate_slice_progression_and_risk_triggered_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "repo"
            _init_repo(repo)
            feature_dir = repo / ".harness" / "features" / "idempotency-guard"
            feature_dir.mkdir(parents=True)
            spec_path = feature_dir / "spec.json"
            state_path = feature_dir / "state.json"
            spec_path.write_text(json.dumps(_sample_spec()), encoding="utf-8")

            subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "spec_gate.py"),
                    "--spec",
                    str(spec_path),
                    "--repo",
                    str(repo),
                    "--init-state",
                    str(state_path),
                ],
                check=True,
                capture_output=True,
            )

            spec_gate = [sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--spec", spec_path]
            digest = json.loads(subprocess.check_output(spec_gate))["spec_sha256"]
            subprocess.check_output([*spec_gate, "--record-approval", state_path, digest])

            # Commit Slice 1 touching a high-risk billing/webhook path
            (repo / "src" / "checkout_webhook.py").write_text("def handle():\n    return 200\n", encoding="utf-8")
            _git(repo, "add", "src/checkout_webhook.py")
            _git(repo, "commit", "-m", "slice 1")
            sha1 = _git(repo, "rev-parse", "HEAD")

            mark1 = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "release_gate.py"),
                    "--state",
                    str(state_path),
                    "--mark-committed",
                    "SLICE-1",
                    "--commit-sha",
                    sha1,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(mark1.returncode, 0, mark1.stderr)
            m1_data = json.loads(mark1.stdout)
            self.assertEqual(m1_data["next_slice_id"], "SLICE-2")
            self.assertIn("/clear", m1_data["recommended_next_step"])

            # Release check BEFORE Slice 2 is committed -> exit 2 (unfinished slices)
            rel_early = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "release_gate.py"),
                    "--spec",
                    str(spec_path),
                    "--state",
                    str(state_path),
                    "--repo",
                    str(repo),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rel_early.returncode, 2)
            self.assertEqual(json.loads(rel_early.stdout)["unfinished_slices"], ["SLICE-2"])

            # Commit Slice 2 and mark committed
            (repo / "src" / "ui.py").write_text("BANNER = 'Please retry'\n", encoding="utf-8")
            _git(repo, "add", "src/ui.py")
            _git(repo, "commit", "-m", "slice 2")
            sha2 = _git(repo, "rev-parse", "HEAD")
            subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "release_gate.py"),
                    "--state",
                    str(state_path),
                    "--mark-committed",
                    "SLICE-2",
                    "--commit-sha",
                    sha2,
                ],
                check=True,
                capture_output=True,
            )

            # High-risk file src/checkout_webhook.py -> requires rollback plan -> exit 2 without one
            rel_no_rb = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "release_gate.py"),
                    "--spec",
                    str(spec_path),
                    "--state",
                    str(state_path),
                    "--repo",
                    str(repo),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rel_no_rb.returncode, 2)
            rb_data = json.loads(rel_no_rb.stdout)
            self.assertTrue(rb_data["rollback_required"])
            self.assertIn("auth_or_billing", rb_data["risk_surfaces"])

            # With concrete rollback plan -> exit 0!
            rb_path = feature_dir / "rollback.md"
            rb_path.write_text(
                "Revert commits via `git revert <sha2> <sha1>`, redeploy API, and verify webhook 200 rate.\n",
                encoding="utf-8",
            )
            rel_ok = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_SCRIPTS / "release_gate.py"),
                    "--spec",
                    str(spec_path),
                    "--state",
                    str(state_path),
                    "--repo",
                    str(repo),
                    "--rollback-plan",
                    str(rb_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rel_ok.returncode, 0, rel_ok.stdout)
            self.assertTrue(json.loads(rel_ok.stdout)["rollback_plan_verified"])


class TestAuditBrief(unittest.TestCase):
    def _write_brief_fixtures(self, base: Path, *, tier: str = "small") -> dict[str, Path]:
        repo = base / "repo"
        _init_repo(repo)
        (repo / "src" / "auth").mkdir(parents=True)
        for rel, count in (
            ("src/findings_target.py", 10),
            ("src/complex_target.py", 15),
            ("src/auth/tokens.py", 12),
            ("src/big_module.py", 80),
            ("src/small_module.py", 5),
        ):
            (repo / rel).write_text("x = 1\n" * count, encoding="utf-8")

        spec = _sample_spec(tier=tier)
        if tier == "small":
            spec["acceptance_criteria"] = spec["acceptance_criteria"][:1]
            spec["slices"] = [{**spec["slices"][0], "ac_ids": ["AC-1"]}]

        files = {k: base / f"{k}.json" for k in ("spec", "sg", "ver", "rev")}
        spec["slices"][0]["allowed_paths"] = ["src"]
        files["spec"].write_text(json.dumps(spec), encoding="utf-8")
        snapshot = json.loads(subprocess.check_output([
            sys.executable, BUILD_SCRIPTS / "slice_guard.py", "--repo", repo,
            "--spec", files["spec"], "--slice", "SLICE-1",
        ]))["snapshot"]
        files["sg"].write_text(json.dumps({
            "snapshot": snapshot,
            "schema_version": "1.0", "slug": spec["slug"], "slice_id": "SLICE-1", "passed": True,
            "changed_files": ["src/small_module.py", "src/big_module.py", "src/auth/tokens.py", "src/complex_target.py", "src/findings_target.py"],
            "total_diff_lines": 122, "limits": {"max_diff_lines": 200, "max_files": 5, "strict_complexity": False},
            "hard_violations": [],
            "soft_warnings": [{"type": "nesting_depth", "file": "src/complex_target.py", "symbol": "deep_fn", "line": 7, "value": 6, "limit": 4, "detail": "Function `deep_fn` reaches nesting depth 6 (limit 4)."}],
        }), encoding="utf-8")
        files["ver"].write_text(json.dumps({
            "snapshot": snapshot,
            "schema_version": "1.0", "slug": spec["slug"], "slice_id": "SLICE-1", "all_passed": True,
            "results": [
                {"ac_id": ac["id"], "statement": ac["statement"], "verification_type": ac["verification_type"],
                 "status": "PASS", "command": ac.get("verify_command"),
                 "exit_code": 0 if ac["verification_type"] == "command" else None,
                 "proof": "AC1_OK" if ac["verification_type"] == "command" else "Retry returned 200 with one charge."}
                for ac in spec["acceptance_criteria"] if ac["id"] in spec["slices"][0]["ac_ids"]
            ],
        }), encoding="utf-8")
        files["rev"].write_text(json.dumps({
            "snapshot": snapshot,
            "schema_version": "1.0", "author_mode": "self", "complete": True, "counts": {"blocking": 0, "suggestion": 1, "nit": 0},
            "findings": [{"id": "EDGE-01", "severity": "suggestion", "confidence": 0.9, "file": "src/findings_target.py", "line_range": [3, 5], "title": "Guard empty input", "skills": ["edge-case-and-invariant-review"]}],
        }), encoding="utf-8")
        return {"repo": repo, **files}

    def _run_brief(self, fx: dict[str, Path], *extra: str) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable, str(BUILD_SCRIPTS / "audit_brief.py"),
            "--spec", str(fx["spec"]), "--slice", "SLICE-1",
            "--slice-guard", str(fx["sg"]), "--verification", str(fx["ver"]),
            "--review", str(fx["rev"]), "--repo", str(fx["repo"]), *extra,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, check=False)

    def test_audit_brief_gate_strip_proof_and_attention_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fx = self._write_brief_fixtures(Path(tmpdir), tier="small")
            md_proc = self._run_brief(fx)
            self.assertEqual(md_proc.returncode, 0, md_proc.stderr)
            md = md_proc.stdout
            self.assertIn("1/1 criteria passed", md)
            self.assertIn("0 blockers", md)
            self.assertIn("1 suggestion", md)
            self.assertIn("1 complexity warning", md)
            self.assertIn("Agreed behavior", md)
            self.assertIn("| `AC-1` |", md)
            self.assertIn("Where to look", md)
            self.assertLess(md.index("src/findings_target.py"), md.index("src/complex_target.py"))
            self.assertLess(md.index("src/complex_target.py"), md.index("src/auth/tokens.py"))
            self.assertNotIn("src/big_module.py", md)

            js_proc = self._run_brief(fx, "--max-attention", "4", "--format", "json")
            self.assertEqual(js_proc.returncode, 0, js_proc.stderr)
            files = [item["file"] for item in json.loads(js_proc.stdout)["attention_map"]]
            self.assertEqual(
                files,
                ["src/findings_target.py", "src/complex_target.py", "src/auth/tokens.py", "src/big_module.py"],
            )

    def test_audit_brief_rejects_incomplete_review_even_with_zero_blockers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fx = self._write_brief_fixtures(Path(tmpdir))
            review = json.loads(fx["rev"].read_text(encoding="utf-8"))
            del review["complete"]
            for report in (review, {**review, "complete": False}):
                with self.subTest(report=report):
                    fx["rev"].write_text(json.dumps(report), encoding="utf-8")
                    proc = self._run_brief(fx)
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertIn("incomplete", proc.stderr)

    def test_audit_brief_notes_required_on_standard_optional_on_small(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            small_proc = self._run_brief(self._write_brief_fixtures(base / "small", tier="small"))
            self.assertEqual(small_proc.returncode, 0, small_proc.stderr)

            std_fx = self._write_brief_fixtures(base / "std", tier="standard")
            self.assertEqual(self._run_brief(std_fx).returncode, 2)

            bad_notes = base / "bad_notes.json"
            bad_notes.write_text(json.dumps({"assumptions": "Single writer", "mental_model": "Linear pipeline", "key_invariant": "   "}), encoding="utf-8")
            self.assertEqual(self._run_brief(std_fx, "--notes", str(bad_notes)).returncode, 2)

            good_notes = base / "good_notes.json"
            good_notes.write_text(json.dumps({
                "assumptions": "All JSON reports come from deterministic gates.",
                "mental_model": "Combine 4 gate outputs into 1 screen.",
                "key_invariant": "Attention Map order is strictly deterministic.",
            }), encoding="utf-8")
            ok = self._run_brief(std_fx, "--notes", str(good_notes))
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("All JSON reports come from deterministic gates.", ok.stdout)
            self.assertIn("Combine 4 gate outputs into 1 screen.", ok.stdout)
            self.assertIn("Attention Map order is strictly deterministic.", ok.stdout)


if __name__ == "__main__":
    unittest.main()
