"""Review orchestration trace regressions. No live model calls."""

import json
import shlex
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
import run_evals  # noqa: E402


def parse(*events):
    return run_evals.parse_stream_events("\n".join(map(json.dumps, events)))


def tool(name, key, *, parent=None, **kwargs):
    return {"type": "assistant", "parent_tool_use_id": parent, "message": {"content": [
        {"type": "tool_use", "id": key, "name": name, "input": kwargs}
    ]}}


def result(key, failed=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": key, "is_error": failed, "content": "result"}
    ]}}


def collab(key, phase, status, name="spawn_agent"):
    return {"type": "item." + phase, "item": {
        "type": "collab_tool_call", "tool": name, "status": status, "id": key
    }}


class TestReviewTrace(unittest.TestCase):
    def test_claude_nested_tool_calls_and_attempts(self):
        events = parse(
            tool("Agent", "1", prompt="Read full-review-input.json"), result("1"),
            tool("Read", "2", parent="1", file_path="/tmp/run/full-review-input.json"),
            tool("Task", "3"), result("3", failed=True), tool("Agent", "4"),
        )
        self.assertEqual([e["child"] for e in events], [False, True, False, False])
        self.assertEqual([e["spawned"] for e in events if e["kind"] == "spawn"], [True, False, False])
        self.assertEqual(run_evals._parent_diff_reads(events), [])

    def test_codex_records_each_attempt_once_even_if_incomplete(self):
        events = parse(
            collab("a", "started", "in_progress"), collab("b", "started", "in_progress"),
            collab("a", "updated", "in_progress"), collab("b", "completed", "failed"),
            collab("a", "completed", "completed"), collab("c", "completed", "completed"),
            collab("d", "started", "in_progress"), collab("e", "completed", "completed", "wait"),
        )
        self.assertEqual([e["spawned"] for e in events if e["kind"] == "spawn"], [True, False, True, False])
        self.assertEqual(events[0]["index"], 0)
        self.assertEqual(events[0]["completed_at"], 1)

    def test_parent_raw_input_and_manual_diff(self):
        commands = [
            "/bin/zsh -lc 'cat /plugin/SKILL.md; git diff --cached --stat; ls -a'",
            "GIT_OPTIONAL_LOCKS=0 git -C . diff | head",
            'jq .diff_scope "$run/full-review-input.json"',
            "sed -n '1,20p' /tmp/run/slices/edge-case-and-invariant-review.json",
            'python3 -c \'print(open("full-review-input.json").read())\'',
        ]
        events = parse(
            *(tool("Bash", str(i), command=cmd) for i, cmd in enumerate(commands)),
            tool("Read", "a", file_path="/tmp/run/slices/readability-review.json"),
            tool("Bash", "b", command="cat manifest.json && git status"),
            tool("Read", "c", file_path="/tmp/run/findings.json"),
            tool("Read", "d", file_path="/tmp/run/full-review-input.json.bak"),
            tool("Bash", "e", parent="agent", command="cat full-review-input.json"),
            tool("Bash", "f", command="echo 'git diff'"),
        )
        self.assertEqual(run_evals._parent_diff_reads(events), commands + ["/tmp/run/slices/readability-review.json"])

    def test_shell_reader_must_target_the_gate_in_its_own_command(self):
        gate = '"$PLUGIN_ROOT/skills/review-changes/scripts/synthesize.py"'
        write = (
            'cat > "$d/findings.json" <<\'EOF\'\n'
            '[{"title":"don\'t run git diff"}]\nEOF\n'
            f'python3 {gate} --input "$d/manifest.json" --findings "$d/findings.json"'
        )
        peek = f"cat {gate} && echo ok"
        events = parse(
            tool("Bash", "1", command="/bin/zsh -lc " + shlex.quote(write)),
            tool("Bash", "2", command=f"cat manifest.json && python3 {gate}"),
            tool("Bash", "3", command=peek),
            tool("Read", "4", file_path="skills/pr-review/scripts/preflight.py"),
        )
        self.assertEqual(run_evals._script_peeks(events), [peek, "skills/pr-review/scripts/preflight.py"])
        self.assertEqual(run_evals._parent_diff_reads(events), [])
        self.assertTrue(run_evals._invokes(events[0]["command"], "synthesize.py"))
        self.assertFalse(run_evals._invokes("cat <<EOF\npython3 synthesize.py\nEOF\n", "synthesize.py"))
