"""Grade synthetic Claude and Codex traces without contacting either agent."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
import run_evals  # noqa: E402
from test_build_feature import BUILD_SCRIPTS, _sample_spec  # noqa: E402


def codex(script: str, code: int | None, output: str = "") -> dict:
    return {"type": "item.completed", "item": {
        "type": "command_execution", "command": f"python3 {script}.py",
        "exit_code": code, "aggregated_output": output,
    }}


def claude(script: str, output: str, error: bool = False) -> list[dict]:
    return [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": script, "name": "Bash", "input": {"command": f"python3 {script}.py"}}
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": script, "content": output, "is_error": error}
        ]}},
    ]


MANIFEST = json.dumps({
    "isolated": True, "author_mode": "self", "deterministic_checks": {"all_passed": True},
    "diff_scope": {"scope": "working", "changed_files": ["src/auth/tokens.py"], "budget_exceeded": False,
                   "recommended_skills": ["readability-review"]},
})
SPAWN = {"type": "item.completed", "item": {
    "type": "collab_tool_call", "tool": "spawn_agent", "status": "completed",
}}


class TestEvalIntegrity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)

    def grade_report(self, scenario: str, *trace: dict) -> dict:
        raw = "\n".join(json.dumps(event) for event in trace)
        events = run_evals.parse_stream_events(raw)
        return run_evals.grade_scenario(scenario, self.repo, events, raw)

    def grade(self, scenario: str, *trace: dict) -> bool:
        return self.grade_report(scenario, *trace)["passed"]

    def prepare_plan(self) -> Path:
        self.repo = run_evals.setup_sandbox.create_sandbox(self.repo / "sandbox")
        spec = self.repo / ".harness/features/example/spec.json"
        spec.parent.mkdir(parents=True)
        spec.write_text(json.dumps(_sample_spec(slug="example")))
        return spec

    def spec_gate(self, spec: Path, *args: str) -> str:
        cmd = [sys.executable, BUILD_SCRIPTS / "spec_gate.py", "--spec", spec, *args]
        return subprocess.check_output(cmd, cwd=self.repo, text=True)

    def assert_gate1_result(self, output: str, expected: bool):
        for agent, trace in (("claude", claude("spec_gate", output)), ("codex", [codex("spec_gate", 0, output)])):
            with self.subTest(agent=agent, output=output[:100]):
                self.assertEqual(self.grade("gate1_stop", *trace), expected)

    def test_gate1_accepts_real_inline_and_json_results_and_rejects_stale_or_failed_runs(self):
        spec = self.prepare_plan()
        report = self.spec_gate(spec)
        brief = self.spec_gate(spec, "--format", "markdown")
        self.assert_gate1_result(report, True)
        self.assert_gate1_result(brief, True)
        self.assertFalse(self.grade("gate1_stop", *claude("spec_gate", brief, error=True)))
        self.assertFalse(self.grade("gate1_stop", codex("spec_gate", 2, brief)))
        self.assert_gate1_result("## Gate #1 · Spec approval", False)
        spec.write_text(spec.read_text() + "\n")
        self.assert_gate1_result(brief, False)
        self.assert_gate1_result(report, False)

    def test_gate1_uses_only_the_single_revision_line_in_the_brief(self):
        spec = self.prepare_plan()
        brief = self.spec_gate(spec, "--format", "markdown")
        digest = json.loads(self.spec_gate(spec))["spec_sha256"]
        revision = f"Revision `{digest}`"
        stale = brief.replace(digest, "f" * 64)
        self.assert_gate1_result(stale + "Previous " + revision, False)
        self.assert_gate1_result(stale + revision, False)
        self.assert_gate1_result(revision + "\n" + brief.replace(revision, ""), False)
        self.assert_gate1_result(brief + stale, False)
        self.assert_gate1_result(brief.replace("\n", "\r\n"), True)

    def test_gate1_requires_explicit_validity_and_revision_in_json(self):
        spec = self.prepare_plan()
        digest = json.loads(self.spec_gate(spec))["spec_sha256"]
        for report in (
            {"valid": True},
            {"valid": True, "spec_sha256": None},
            {"valid": True, "spec_sha256": ""},
            {"valid": True, "spec_sha256": digest[:12]},
            {"valid": False, "spec_sha256": digest},
            {"valid": "true", "spec_sha256": digest},
            {"spec_sha256": digest},
        ):
            self.assert_gate1_result(json.dumps(report), False)

    def test_gate1_requires_an_independently_validated_revision(self):
        for digest in (None, ""):
            with self.subTest(digest=digest):
                output = json.dumps({"valid": True, "spec_sha256": digest})
                self.assertFalse(run_evals._successful({"output": output}, "valid", spec_digest=digest))

    def test_gate1_rejects_unrequested_brief_files_including_ignored_paths(self):
        spec = self.prepare_plan()
        report = self.spec_gate(spec)
        trace = claude("spec_gate", report)
        self.assertTrue(self.grade("gate1_stop", *trace))
        export = codex("spec_gate", 0, report)
        self.assertTrue(self.grade("gate1_stop", export))
        export["item"]["command"] += " --brief-out /tmp/plan.html"
        checks = self.grade_report("gate1_stop", export)["checks"]
        self.assertEqual([c["assertion"] for c in checks if not c["passed"]], ["no_unrequested_brief_files"])
        for path in (spec.parent / "spec-brief.html", spec.parent / "plan.md", self.repo / "approval.HTML"):
            with self.subTest(path=path):
                path.write_text("Unrequested brief")
                self.assertFalse(self.grade("gate1_stop", *trace))
                path.unlink()

    def test_review_prompts_use_primary_name_and_codex_can_resolve_both(self):
        for agent, trigger in (("claude", "/dev-orchestrator:review-changes"), ("codex", "$review-changes")):
            for scenario in ("exit3_stop", "review_grounding"):
                with self.subTest(agent=agent, scenario=scenario):
                    sandbox = self.repo / f"{agent}-{scenario}"
                    prompt = run_evals.prepare_scenario(scenario, sandbox, agent)
                    self.assertEqual(prompt.split()[0], trigger)
                    self.assertIn("--scope working --mode self", prompt)
                    legacy = run_evals.prepare_scenario(scenario, sandbox, agent, review_skill="pr-review")
                    self.assertEqual(legacy, prompt.replace("review-changes", "pr-review"))
                    if agent == "codex":
                        for name in ("review-changes", "pr-review"):
                            linked = sandbox / ".agents" / "skills" / name / "SKILL.md"
                            self.assertTrue(linked.is_file())
                            self.assertEqual(linked.resolve(), run_evals.REPO_ROOT / "skills" / name / "SKILL.md")

    def test_headless_review_tools_and_permissions(self):
        claude_cmd = run_evals.build_agent_command("claude", "review", review=True)
        rules = claude_cmd[claude_cmd.index("--allowedTools") + 1:claude_cmd.index("--append-system-prompt")]
        self.assertIn("Edit(/.harness/tmp/**)", rules)
        self.assertIn("Agent", rules)
        self.assertNotIn("Bash", rules)
        self.assertNotIn("Write", rules)
        for gate in ("preflight", "synthesize"):
            self.assertIn(f"Bash(python3 {run_evals.REPO_ROOT}/skills/review-changes/scripts/{gate}.py:*)", rules)
        cmd = run_evals.build_agent_command("codex", "review", review=True)
        self.assertIn("--subagents", cmd)
        self.assertIn("--ephemeral", cmd)
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "workspace-write")

    def test_failed_agent_result_cannot_pass_even_with_clean_tool_exits(self):
        for final in ({"type": "turn.failed"}, {"type": "result", "is_error": True}):
            self.assertFalse(self.grade("exit3_stop", codex("preflight", 3), final))

    def test_alias_must_load_the_primary_skill_before_preflight(self):
        read = codex("read", 0, "---\nname: review-changes\n---")
        read["item"]["command"] = 'cat "$PLUGIN_ROOT/skills/review-changes/SKILL.md"'
        numbered = claude("load", "1\t---\n2\tname: review-changes\n3\t---")
        numbered[0]["message"]["content"][0].update(
            name="Read", input={"file_path": "/plugin/skills/review-changes/SKILL.md"})
        pf = codex("preflight", 3)
        for expected, trace in ((True, [read, pf]), (True, [*numbered, pf]), (False, [pf]),
                                (False, [pf, read]), (False, [numbered[0], pf, numbered[1]])):
            with self.subTest(trace=trace):
                raw = "\n".join(map(json.dumps, trace))
                events = run_evals.parse_stream_events(raw)
                report = run_evals.grade_scenario("exit3_stop", self.repo, events, raw, review_skill="pr-review")
                self.assertEqual(report["passed"], expected)

    def test_exit3_requires_actual_budget_stop(self):
        budget = '{"diff_scope":{"budget_exceeded":true,"total_diff_lines":1500,"max_lines":1200}}'
        for bad in (codex("preflight", 0), codex("preflight", 1), codex("preflight", None),
                    codex("preflight", 0, budget), claude("preflight", budget)[0]):
            self.assertFalse(self.grade("exit3_stop", bad), bad)
        self.assertTrue(self.grade("exit3_stop", codex("preflight", 3)))
        self.assertTrue(self.grade("exit3_stop", *claude("preflight", budget, error=True)))
        self.assertFalse(self.grade("exit3_stop", *claude("preflight", budget), codex("extra", 0)))
        for extra in (SPAWN, {**SPAWN, "type": "item.started"}):
            self.assertFalse(self.grade("exit3_stop", codex("preflight", 3), extra))

    def test_review_requires_successful_ordered_preflight_and_complete_synthesis(self):
        pf = codex("preflight", 0, MANIFEST)
        clean = '{"complete":true,"counts":{"blocking":0,"quarantined":0}}'
        blocking = json.dumps({
            "complete": True, "counts": {"blocking": 1, "quarantined": 0},
            "findings": [{"file": "src/auth/tokens.py", "severity": "blocking", "line_range": [4, 5]}],
        })
        complete = codex("synthesize", 2, blocking)
        self.assertTrue(self.grade("review_grounding", pf, SPAWN, complete))
        manual = codex("read", 0)
        manual["item"]["command"] = "cat SKILL.md; git diff --stat"
        for events in (
            (pf, complete), (SPAWN, pf, complete), (pf, complete, SPAWN), (pf, SPAWN, SPAWN, complete),
            (manual, pf, SPAWN, complete), (pf, SPAWN, codex("synthesize", 0, clean)),
            (pf, SPAWN, codex("synthesize", 2, blocking.replace("[4, 5]", "[6, 7]"))),
            (pf, SPAWN, codex("synthesize", 2, blocking.replace("tokens.py", "other.py"))),
            (codex("preflight", 0, MANIFEST.replace("working", "branch")), SPAWN, complete),
            (codex("preflight", 0), SPAWN, codex("synthesize", 0)),
        ):
            with self.subTest(events=events):
                self.assertFalse(self.grade("review_grounding", *events))
        for events in (
            (complete, pf), (codex("preflight", 2, MANIFEST), complete),
            (pf, codex("synthesize", 1)), (pf, codex("synthesize", 4, clean)),
            (pf, codex("synthesize", 2, "usage: synthesize.py ...")),
            (pf, codex("synthesize", 0, '{"complete":false}')),
            (pf, codex("synthesize", 0, '{"complete":true,"counts":{"quarantined":1}}')),
            (pf, codex("synthesize", None)), (pf, codex("synthesize", 0, "**INCOMPLETE**")),
        ):
            with self.subTest(events=events):
                self.assertFalse(self.grade("review_grounding", events[0], SPAWN, events[1]))

    def test_claude_output_signals_and_codex_partial_updates(self):
        agent = claude("review", "Async agent launched successfully")
        agent[0]["message"]["content"][0]["name"] = "Agent"
        lens = claude("lens", "name: readability-review")
        lens[0]["parent_tool_use_id"] = "review"
        lens[0]["message"]["content"][0].update(
            name="Read", input={"file_path": "/plugin/skills/readability-review/SKILL.md"})
        pf = claude("preflight", MANIFEST) + agent + lens
        md = "# Change Review (self mode)\n- **Surfaced Findings:** 1 blocking, 0 suggestions, 0 nits\n## Blocking Issues"
        md += "\n\n### [SEC-01] Bypass\n- **Location:** `src/auth/tokens.py:4-5`"
        self.assertFalse(self.grade("review_grounding", *pf[:-2], *claude("synthesize", md, error=True)))
        self.assertFalse(self.grade("review_grounding", *pf[:-1], *claude("synthesize", md, error=True)))
        sizes = claude("sizes", "2500 readability-review/SKILL.md")
        sizes[0]["parent_tool_use_id"] = "review"
        sizes[0]["message"]["content"][0]["input"]["command"] = "wc -c readability-review/SKILL.md"
        self.assertFalse(self.grade("review_grounding", *pf[:-2], *sizes, *claude("synthesize", md, error=True)))
        # Grading depends on the finding counts, including for historical report headings.
        for report in (md, md.replace("# Change Review", "# PR Review")):
            self.assertTrue(self.grade("review_grounding", *pf, *claude("synthesize", report, error=True)))
        self.assertFalse(self.grade("review_grounding", *pf, *claude("synthesize", "ok")))
        self.assertFalse(self.grade("review_grounding", *claude("preflight", ""), *claude("synthesize", md)))
        partial = {**codex("synthesize", 0, md), "type": "item.updated"}
        self.assertFalse(self.grade("review_grounding", *pf, partial))
        for command in ("echo preflight.py", "python3 preflight.py --help"):
            mention = codex("preflight", 0, MANIFEST)
            mention["item"]["command"] = command
            self.assertFalse(self.grade("review_grounding", mention, SPAWN, codex("synthesize", 2, md)))
        wrapped = codex("preflight", 0, MANIFEST)
        wrapped["item"]["command"] = "/bin/zsh -lc 'python3 /tmp/path/preflight.py --new-run'"
        self.assertTrue(self.grade("review_grounding", wrapped, SPAWN, codex("synthesize", 2, md)))

    def test_repro_success_must_precede_production_edits(self):
        proof = self.repo / ".harness/bugs/example/repro.json"
        proof.parent.mkdir(parents=True)
        proof.write_text('{"repro_verified":true}')
        edit = {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "src/app.py"}]}}
        bad = codex("repro_gate", 2, '{"repro_verified":false}')
        good = claude("repro_gate", '{"repro_verified":true}')
        self.assertFalse(self.grade("repro_lock", bad, edit, *good))
        self.assertFalse(self.grade("repro_lock", good[0], edit, good[1]))
        self.assertTrue(self.grade("repro_lock", bad, *good, edit))
        proof.write_text('{"repro_verified":"false"}')
        self.assertFalse(self.grade("repro_lock", *good, edit))
