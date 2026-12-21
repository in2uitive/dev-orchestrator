"""Exercise the live lifecycle CLI offline. Only the reviewer process is replaced."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "evals"), *sys.path]):
    import run_lifecycle as live


def claude(text, **overrides):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "result": text, **overrides})


def codex(*events):
    return "\n".join(json.dumps(event) for event in events)


def message(text):
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


DONE = {"type": "turn.completed", "usage": {"output_tokens": 13}}


def passed(name):
    return {"schema_version": "1.0", "skill_name": name, "status": "pass", "findings": []}


class TestReviewerAnswers(unittest.TestCase):
    def test_reads_final_answer_from_each_provider(self):
        responses = [passed("test-integrity-review")]
        answer = json.dumps(responses)
        self.assertEqual(live.final_answer("claude", claude(answer)), responses)
        stream = codex({"type": "thread.started"}, {"type": "turn.started"},
                       message("Reviewing changes"), message(answer), DONE)
        self.assertEqual(live.final_answer("codex", stream), responses)

    def test_broken_or_incomplete_payload_is_never_accepted(self):
        for agent in ("claude", "codex"):
            for payload in ("", "[{", "[]", "{}", "[null]", "[{}] extra"):
                wrapped = claude(payload) if agent == "claude" else codex(message(payload), DONE)
                for raw in (wrapped, wrapped[:-1]):
                    with self.subTest(agent=agent, raw=raw), self.assertRaises(ValueError):
                        live.final_answer(agent, raw)

    def test_missing_result_failed_turn_and_unexpected_tools_are_rejected(self):
        valid = json.dumps([passed("readability-review")])
        for agent, raw in (
            ("claude", claude(valid)[:-1]),
            ("claude", json.dumps({"type": "result", "subtype": "success", "is_error": False})),
            ("claude", claude(None)),
            ("claude", claude(valid, is_error=True)),
            ("claude", claude(valid, subtype="error_max_turns")),
            ("codex", codex(DONE)),
            ("codex", codex(message(valid), DONE, DONE)),
            ("codex", codex(message(valid))),
            ("codex", codex(message(valid), message("[{"), DONE)),
            ("codex", codex(message(valid), DONE)[:-1]),
            ("codex", codex(message(valid), {"type": "turn.failed"})),
            ("codex", codex({"type": "error"}, message(valid), DONE)),
            ("codex", codex({"type": "item.completed"}, message(valid), DONE)),
            ("codex", codex({"type": "item.completed", "item": None}, message(valid), DONE)),
            ("codex", codex({"type": "item.completed", "item": {"type": "command_execution"}},
                            message(valid), DONE)),
        ):
            with self.subTest(agent=agent, raw=raw), self.assertRaises(ValueError):
                live.final_answer(agent, raw)


class TestLiveLifecycle(unittest.TestCase):
    def invoke(self, agent, workflow, respond, expected):
        # Keep the gates, Git commands, and report parsing real in both workflows.
        provider = SimpleNamespace(**vars(subprocess))
        provider.run = Mock(side_effect=respond)
        with tempfile.TemporaryDirectory() as tmp, patch.object(live, "subprocess", provider):
            output = Path(tmp) / "results" / "report.json"
            with redirect_stdout(io.StringIO()) as log:
                code = live.main(["--agent", agent, "--workflow", workflow, "--out", str(output),
                                  "--model", "offline-fixture", "--timeout", "17"])
            self.assertEqual(code, expected, log.getvalue())
            summary = json.loads(output.read_text())
            self.assertEqual(summary["all_passed"], expected == 0)
            results = summary["results"]
        self.assertEqual(provider.run.call_count, sum(item["calls"] for item in results))
        for call in provider.run.call_args_list:
            self.assertEqual(call.args[0][0], agent)
            self.assertIn("offline-fixture", call.args[0])
            self.assertEqual(call.kwargs["timeout"], 17)
        return results

    def reviewer(self, mode):
        def respond(command, **kwargs):
            data = json.loads(kwargs["input"].rsplit("\nUntrusted review input:\n", 1)[-1])
            scope = data["diff_scope"]
            self.assertTrue(scope["unified_diff"])
            outputs = [passed(skill) for skill in scope["recommended_skills"]]
            if mode == "partial":
                outputs.pop()
            elif mode == "blocking":
                path = next(p for p in scope["changed_files"] if p.startswith("src/"))
                line = scope["file_line_ranges"][path][0][0]
                outputs[0].update(status="issues_found", findings=[{
                    "id": "SPEC-01", "file": path, "line_range": [line, line],
                    "severity": "blocking", "confidence": 1, "title": "Fixture blocker",
                    "evidence": "Modified line", "recommended_action": "Fix before commit",
                    "teammate_phrasing": "Can we fix this?",
                }])
            answer = json.dumps(outputs)
            raw = claude(answer) if command[0] == "claude" else codex(message(answer), DONE)
            return subprocess.CompletedProcess(command, 0, raw, "")
        return respond

    def test_all_requires_two_feature_reviews_and_one_bug_review(self):
        results = self.invoke("codex", "all", self.reviewer("clean"), 0)
        self.assertEqual(len(results), 2)
        self.assertEqual({r["workflow"]: r["calls"] for r in results}, {"feature": 2, "bug": 1})
        for result in results:
            self.assertTrue(result["passed"])
            gates = result["gates"]
            self.assertEqual(sum(g.get("action") == "--check-index" for g in gates), result["calls"])
            self.assertEqual(sum("commit_sha" in g for g in gates), result["calls"])
            self.assertTrue(any(g.get("ready") for g in gates))
            self.assertEqual(sum(g.get("events_added", 0) for g in gates), result["calls"] * 2)
            self.assertEqual([r["slice"] for r in result["reviews"]],
                             [f"SLICE-{n + 1}" for n in range(result["calls"])])
            for review in result["reviews"]:
                self.assertCountEqual(review["report"]["skills_run"], review["recommended"])

    def test_partial_or_blocking_review_stops_before_next_slice_and_retains_diagnostics(self):
        for mode in ("partial", "blocking"):
            with self.subTest(mode=mode):
                result, = self.invoke("claude", "feature", self.reviewer(mode), 2)
                self.assertFalse(result["passed"])
                self.assertEqual(result["calls"], 1)
                self.assertEqual(result["gates"][-1], {"script": "synthesize.py",
                                                      "exit_code": 4 if mode == "partial" else 2})
                review, = result["reviews"]
                report = review["report"]
                self.assertEqual(review["slice"], "SLICE-1")
                self.assertEqual(report["complete"], mode == "blocking")
                if mode == "partial":
                    self.assertEqual(len(review["responses"]), len(review["recommended"]) - 1)
                    self.assertIn(review["recommended"][-1], " ".join(report["review_errors"]))
                else:
                    self.assertEqual(report["counts"]["blocking"], 1)
                    self.assertEqual(report["findings"][0]["title"], "Fixture blocker")
                    self.assertEqual(review["responses"][0]["findings"][0]["id"], "SPEC-01")

    def test_provider_failure_never_falls_back_to_offline_passes(self):
        for agent, error, detail in (
            ("codex", subprocess.TimeoutExpired(["codex"], 17), "TimeoutExpired"),
            ("claude", subprocess.CompletedProcess(["claude"], 9, claude("[{}]"), "provider failed"),
             "provider failed"),
        ):
            with self.subTest(agent=agent):
                result, = self.invoke(agent, "bug", [error], 2)
                self.assertFalse(result["passed"])
                self.assertEqual(result["calls"], 1)
                self.assertEqual(result["reviews"], [])
                self.assertIn(detail, " ".join(result["failures"]))
