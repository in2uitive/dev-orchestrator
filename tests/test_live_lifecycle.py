"""Exercise the live lifecycle CLI offline. Only the reviewer process is replaced."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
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


class TestLifecycleOutput(unittest.TestCase):
    def assert_rejected_before_review(self, output, *options):
        with patch.object(live, "run_workflow") as run, redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exit_status:
                live.main(["--agent", "codex", "--out", str(output), *options])
        run.assert_not_called()
        self.assertEqual(exit_status.exception.code, 2)
        self.assertIn("--out", err.getvalue())

    def test_report_cannot_claim_a_planned_brief_or_workflow_directory(self):
        for workflow, path in (
            ("feature", "pages/feature/spec-brief.html"),
            ("feature", "pages/feature/commit-brief-SLICE-2.html"),
            ("bug", "pages/bug/commit-brief-SLICE-1.html"),
            ("bug", "pages/BUG/commit-brief-slice-1.HTML"),
            ("all", "alias/pages/feature/../bug/commit-brief-SLICE-1.html"),
            ("all", "pages"),
            ("all", "pages/feature"),
            ("all", "pages/feature/spec-brief.html/report.json"),
        ):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "alias").symlink_to(root, target_is_directory=True)
                self.assert_rejected_before_review(root / path, "--workflow", workflow,
                                                   "--brief-dir", str(root / "pages"))
                self.assertFalse((root / path).exists())

    def test_report_never_overwrites_an_existing_file_or_follows_a_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "previous.html"
            page.write_text("snapshot")
            alias = Path(tmp) / "report.json"
            alias.symlink_to(page)
            self.assert_rejected_before_review(page)
            self.assert_rejected_before_review(alias)
            self.assertEqual(page.read_text(), "snapshot")
            dangling = Path(tmp) / "dangling.json"
            dangling.symlink_to(Path(tmp) / "missing")
            self.assert_rejected_before_review(dangling)
            self.assertFalse(dangling.exists())

    def test_partial_and_final_reports_use_the_same_exclusively_created_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            pages = Path(tmp) / "pages"
            output = pages / "feature" / "report.json"
            moved = pages / "original.json"

            def run(workflow, *args):
                self.assertTrue(output.is_file())
                self.assertFalse((output.parent / "spec-brief.html").exists())
                if workflow == "bug":
                    partial = json.loads(output.read_text())
                    self.assertFalse(partial["all_passed"])
                    self.assertEqual([r["workflow"] for r in partial["results"]], ["feature"])
                    output.rename(moved)
                    output.write_text("other writer")
                return {"workflow": workflow, "passed": True, "seconds": 0,
                        "briefs": [], "reviews": [], "failures": []}

            with patch.object(live, "run_workflow", run), redirect_stdout(io.StringIO()):
                alias = output.parent / "spec-brief.html" / ".." / output.name
                self.assertEqual(live.main(["--agent", "codex", "--brief-dir", str(pages),
                                            "--out", str(alias)]), 0)
            self.assertEqual(output.read_text(), "other writer")
            summary = json.loads(moved.read_text())
            self.assertTrue(summary["all_passed"])
            self.assertEqual([r["workflow"] for r in summary["results"]], ["feature", "bug"])


class TestLiveLifecycle(unittest.TestCase):
    def invoke(self, agent, workflow, respond, expected, *options):
        # Keep the gates, Git commands, and report parsing real in both workflows.
        provider = SimpleNamespace(**vars(subprocess))
        provider.run = Mock(side_effect=respond)
        with tempfile.TemporaryDirectory() as tmp, patch.object(live, "subprocess", provider):
            output = Path(tmp) / "results" / "report.json"
            with redirect_stdout(io.StringIO()) as log:
                code = live.main(["--agent", agent, "--workflow", workflow, "--out", str(output),
                                  "--model", "offline-fixture", "--timeout", "17", *options])
            self.assertEqual(code, expected, log.getvalue())
            summary = json.loads(output.read_text())
            self.assertEqual(summary["all_passed"], expected == 0)
            results = summary["results"]
            for result in results:
                for brief in result["briefs"]:
                    self.assertIn(brief["gate"], brief["markdown"])
                    self.assertIn(brief["markdown"], log.getvalue())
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

    def test_default_is_inline_markdown_for_both_gates_without_brief_files(self):
        results = self.invoke("claude", "all", self.reviewer("clean"), 0)
        briefs = [brief for result in results for brief in result["briefs"]]
        self.assertEqual([b["slice"] for b in briefs], [None, "SLICE-1", "SLICE-2", "SLICE-1"])
        for brief in briefs:
            self.assertEqual(brief["formats"], ["markdown"])
            self.assertIsNone(brief["file"])
        for result in results:
            render_calls = [step for step in result["gates"] if step.get("format") == "markdown"]
            self.assertEqual(len(render_calls), len(result["briefs"]))
            self.assertFalse(any(step["html"] for step in render_calls))

    def test_explicit_export_adds_html_to_the_inline_briefs(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pages = Path(tmp.name) / "pages"
        results = self.invoke("codex", "all", self.reviewer("clean"), 0, "--brief-dir", str(pages))
        self.assertEqual(len(results), 2)
        self.assertEqual({r["workflow"]: r["calls"] for r in results}, {"feature": 2, "bug": 1})
        for result in results:
            self.assertTrue(result["passed"])
            workflow = result["workflow"]
            expected = (["spec-brief.html"] if workflow == "feature" else []) + [
                f"commit-brief-SLICE-{i + 1}.html" for i in range(result["calls"])
            ]
            self.assertEqual([page["file"] for page in result["briefs"]], expected)
            for page in result["briefs"]:
                self.assertEqual(page["formats"], ["markdown", "html"])
                saved = (pages / workflow / page["file"]).read_bytes()
                self.assertEqual(len(saved), page["bytes"])
                self.assertIn(page["gate"], saved.decode())
                self.assertIn(page["revision"][:12], saved.decode())
                if page["slice"]:
                    review = next(r for r in result["reviews"] if r["slice"] == page["slice"])
                    self.assertEqual(page["revision"], review["report"]["snapshot"])
                    self.assertIn("Gate #2", page["gate"])
                else:
                    self.assertIn("Gate #1", page["gate"])
            gates = result["gates"]
            self.assertEqual(sum(g.get("action") == "--check-index" for g in gates), result["calls"])
            self.assertEqual(sum("commit_sha" in g for g in gates), result["calls"])
            self.assertTrue(any(g.get("ready") for g in gates))
            self.assertEqual(sum(g.get("events_added", 0) for g in gates), result["calls"] * 2)
            self.assertEqual([r["slice"] for r in result["reviews"]],
                             [f"SLICE-{n + 1}" for n in range(result["calls"])])
            for review in result["reviews"]:
                self.assertCountEqual(review["report"]["skills_run"], review["recommended"])

    def test_missing_approval_brief_cannot_pass_with_all_reviews(self):
        with patch.object(live.TestBugLifecycle, "check_brief", return_value=None):
            result, = self.invoke("claude", "bug", self.reviewer("clean"), 2)
        self.assertEqual(result["calls"], 1)
        self.assertIn("approval briefs", " ".join(result["failures"]))

    def test_partial_or_blocking_review_stops_before_next_slice_and_retains_diagnostics(self):
        for mode in ("partial", "blocking"):
            with self.subTest(mode=mode):
                result, = self.invoke("claude", "feature", self.reviewer(mode), 2)
                self.assertFalse(result["passed"])
                brief, = result["briefs"]
                self.assertIsNone(brief["file"])
                self.assertEqual(brief["gate"], "Gate #1 · Spec approval")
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
