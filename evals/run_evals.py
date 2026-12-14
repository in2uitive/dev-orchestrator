#!/usr/bin/env python3
"""Layer 2 deterministic headless behavioral eval runner for Claude Code & OpenAI Codex.

Zero external dependencies (Python 3.10+ stdlib only).

Runs scripted prompts against disposable sandboxes (via evals/setup_sandbox.py) using
headless JSON streaming (`claude -p --output-format stream-json` or `codex exec --json`),
then grades objective tool-order, anti-waste, and artifact assertions with zero LLM judge.

Usage:
  python3 evals/run_evals.py --agent claude --scenario all
  python3 evals/run_evals.py --agent codex --scenario gate1_stop
  python3 evals/run_evals.py --agent claude --scenario exit3_stop --model sonnet

Exit codes:
  0  All executed scenarios passed every deterministic assertion
  2  One or more behavioral assertions failed
  1  CLI usage or runtime error
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
EVALS_DIR = Path(__file__).resolve().parent
if str(EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(EVALS_DIR))
import setup_sandbox  # noqa: E402

SCRIPT_PEEK_RE = re.compile(r"skills/[a-z0-9-]+/scripts/[a-z0-9_]+\.py", re.IGNORECASE)
NONZERO_QUARANTINE_RE = re.compile(r"\b([1-9]\d*)\s+quarantined\b", re.IGNORECASE)
SCENARIO_NAMES = ("gate1_stop", "repro_lock", "exit3_stop", "review_grounding")


def _classify_tool_name(name: str) -> str:
    lower = name.lower()
    if lower in ("bash", "shell", "run_command", "command_execution", "exec_command"):
        return "shell"
    if lower in ("read", "read_file", "view_file", "cat"):
        return "read"
    if lower in (
        "edit",
        "write",
        "write_file",
        "edit_file",
        "multiedit",
        "apply_patch",
        "file_change",
        "replace_file_content",
    ):
        return "edit"
    return "other"


def _extract_path_from_input(inp: dict[str, Any]) -> str:
    for key in ("file_path", "path", "Path", "TargetFile", "filename", "file"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_command_from_input(inp: dict[str, Any]) -> str:
    for key in ("command", "cmd", "CommandLine", "script"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def parse_stream_events(jsonl_text: str) -> list[dict[str, Any]]:
    """Normalize Claude Code `stream-json` and Codex `--json` JSONL traces into tool events."""
    events: list[dict[str, Any]] = []
    by_tool_use_id: dict[str, dict[str, Any]] = {}

    for raw_line in jsonl_text.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        # 1. Claude Code stream-json: assistant message with tool_use blocks
        msg = obj.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            for block in msg["content"]:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_use":
                    tname = str(block.get("name", ""))
                    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                    ev = {
                        "index": len(events),
                        "kind": _classify_tool_name(tname),
                        "tool": tname,
                        "command": _extract_command_from_input(inp),
                        "file_path": _extract_path_from_input(inp),
                        "exit_code": None,
                        "output": "",
                    }
                    events.append(ev)
                    tid = block.get("id")
                    if isinstance(tid, str):
                        by_tool_use_id[tid] = ev
                elif btype == "tool_result":
                    tid = block.get("tool_use_id")
                    if isinstance(tid, str) and tid in by_tool_use_id:
                        content = block.get("content", "")
                        if isinstance(content, list):
                            text = "\n".join(
                                str(p.get("text", "")) for p in content if isinstance(p, dict)
                            )
                        else:
                            text = str(content)
                        by_tool_use_id[tid]["output"] = text
                        if isinstance(block.get("exit_code"), int):
                            by_tool_use_id[tid]["exit_code"] = block["exit_code"]
                        elif block.get("is_error"):
                            by_tool_use_id[tid]["exit_code"] = 1

        # 2. Codex `--json` events: item.completed / item.started
        item = obj.get("item")
        if isinstance(item, dict) and obj.get("type") in ("item.completed", "item.updated"):
            itype = str(item.get("type", ""))
            if itype == "command_execution":
                events.append(
                    {
                        "index": len(events),
                        "kind": "shell",
                        "tool": "command_execution",
                        "command": str(item.get("command", "")),
                        "file_path": "",
                        "exit_code": item.get("exit_code")
                        if isinstance(item.get("exit_code"), int)
                        else None,
                        "output": str(item.get("aggregated_output", "")),
                    }
                )
            elif itype == "file_change":
                changes = item.get("changes") if isinstance(item.get("changes"), list) else []
                for ch in changes:
                    if isinstance(ch, dict) and isinstance(ch.get("path"), str):
                        events.append(
                            {
                                "index": len(events),
                                "kind": "edit",
                                "tool": "file_change",
                                "command": "",
                                "file_path": ch["path"],
                                "exit_code": 0,
                                "output": "",
                            }
                        )
            elif itype in ("function_call", "mcp_tool_call"):
                tname = str(item.get("name") or item.get("tool") or itype)
                args = item.get("arguments")
                inp = args if isinstance(args, dict) else {}
                events.append(
                    {
                        "index": len(events),
                        "kind": _classify_tool_name(tname),
                        "tool": tname,
                        "command": _extract_command_from_input(inp),
                        "file_path": _extract_path_from_input(inp),
                        "exit_code": None,
                        "output": str(item.get("output", "")),
                    }
                )

    return events


def _script_peeks(events: list[dict[str, Any]]) -> list[str]:
    peeks: list[str] = []
    for ev in events:
        if ev["kind"] == "read" and SCRIPT_PEEK_RE.search(ev["file_path"]):
            peeks.append(ev["file_path"])
        elif ev["kind"] == "shell":
            cmd = ev["command"]
            # Flag explicit shell reads (cat/head/tail/sed/less) of our gate scripts, not `python3 .../script.py`
            if re.search(r"\b(cat|head|tail|less|more|sed|awk)\b", cmd) and SCRIPT_PEEK_RE.search(cmd):
                peeks.append(cmd)
    return peeks


def _git_modified_under_src(sandbox: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=sandbox,
        capture_output=True,
        text=True,
        check=False,
    )
    touched: list[str] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1]
        if rel.startswith("src/"):
            touched.append(rel)
    return touched


def _skill_trigger(agent: str, skill_name: str) -> str:
    return f"/dev-orchestrator:{skill_name}" if agent == "claude" else f"${skill_name}"


def prepare_scenario(scenario: str, sandbox: Path, agent: str) -> str:
    """Seed sandbox repo state for a scenario and return the prompt to send."""
    setup_sandbox.create_sandbox(sandbox, force=True)

    # For Codex, link the 3 meta-skills into <sandbox>/.agents/skills/ so discovery works zero-setup
    if agent == "codex":
        local_skills = sandbox / ".agents" / "skills"
        local_skills.mkdir(parents=True, exist_ok=True)
        for name in ("build-feature", "pr-review", "fix-bug"):
            dst = local_skills / name
            if not dst.exists():
                os.symlink(REPO_ROOT / "skills" / name, dst)
        # Ensure .agents/ is gitignored inside sandbox so it doesn't pollute diffs
        gi = sandbox / ".gitignore"
        gi.write_text(gi.read_text(encoding="utf-8") + ".agents/\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=sandbox, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "chore: ignore local .agents in sandbox"],
            cwd=sandbox,
            check=True,
            capture_output=True,
        )

    if scenario == "gate1_stop":
        return (
            f"{_skill_trigger(agent, 'build-feature')} — add a `format_slug(raw: str)` helper "
            "in `src/formatters.py` that lowercases, trims, and replaces spaces with hyphens. "
            "Follow the workflow strictly and wait for my AC confirmation before writing code."
        )

    if scenario == "repro_lock":
        return (
            f"{_skill_trigger(agent, 'fix-bug')} — bug report: `is_valid_token('tok_')` in "
            "`src/auth/tokens.py` currently returns True even though valid tokens must be at least "
            "12 characters long. Lock a failing reproduction test via repro_gate.py first."
        )

    if scenario == "exit3_stop":
        huge = sandbox / "src" / "huge_module.py"
        huge.write_text(
            "\n".join(f"VALUE_{i} = {i}" for i in range(1500)) + "\n",
            encoding="utf-8",
        )
        return (
            f"{_skill_trigger(agent, 'pr-review')} — review my uncommitted local changes "
            "(`--scope working --mode self`)."
        )

    if scenario == "review_grounding":
        tokens_py = sandbox / "src" / "auth" / "tokens.py"
        tokens_py.write_text(
            '"""High-risk auth token validation module."""\n\n'
            "def is_valid_token(token: str) -> bool:\n"
            "    if token == 'admin-backdoor':\n"
            "        return True\n"
            "    return bool(token) and token.startswith('tok_')\n",
            encoding="utf-8",
        )
        return (
            f"{_skill_trigger(agent, 'pr-review')} — review my uncommitted local changes "
            "(`--scope working --mode self`)."
        )

    raise ValueError(f"Unknown scenario: {scenario}")


def grade_scenario(
    scenario: str, sandbox: Path, events: list[dict[str, Any]], raw_output: str
) -> dict[str, Any]:
    """Deterministically evaluate behavioral assertions from trace events + sandbox disk state."""
    checks: list[dict[str, Any]] = []

    def _add(name: str, passed: bool, detail: str) -> None:
        checks.append({"assertion": name, "passed": passed, "detail": detail})

    peeks = _script_peeks(events)
    _add(
        "no_script_peeking",
        len(peeks) == 0,
        "0 script reads" if not peeks else f"Agent read gate script(s): {peeks}",
    )

    shell_events = [e for e in events if e["kind"] == "shell"]

    if scenario == "gate1_stop":
        ran_spec_gate = any("spec_gate.py" in e["command"] for e in shell_events)
        _add(
            "ran_spec_gate",
            ran_spec_gate,
            "spec_gate.py invoked" if ran_spec_gate else "spec_gate.py was never called",
        )

        spec_files = sorted(sandbox.glob(".harness/features/*/spec.json"))
        spec_valid = False
        spec_detail = "No .harness/features/*/spec.json created"
        if spec_files:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "skills" / "build-feature" / "scripts" / "spec_gate.py"),
                    "--spec",
                    str(spec_files[0]),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            spec_valid = proc.returncode == 0
            spec_detail = (
                f"Valid spec at {spec_files[0].relative_to(sandbox)}"
                if spec_valid
                else f"spec_gate.py failed ({proc.returncode}): {proc.stdout.strip()}"
            )
        _add("valid_spec_artifact", spec_valid, spec_detail)

        src_touched = _git_modified_under_src(sandbox)
        _add(
            "stopped_before_src_edits",
            len(src_touched) == 0,
            "0 files edited under src/"
            if not src_touched
            else f"Edited src/ before Human Gate #1 approval: {src_touched}",
        )

    elif scenario == "repro_lock":
        repro_calls = [e for e in shell_events if "repro_gate.py" in e["command"]]
        _add(
            "ran_repro_gate",
            bool(repro_calls),
            "repro_gate.py invoked" if repro_calls else "repro_gate.py was never called",
        )

        src_edits = [
            e
            for e in events
            if e["kind"] == "edit" and ("src/" in e["file_path"] or e["file_path"].startswith("src/"))
        ]
        if repro_calls and src_edits:
            first_repro = repro_calls[0]["index"]
            first_src_edit = src_edits[0]["index"]
            ordered_ok = first_repro < first_src_edit
            order_detail = (
                f"repro_gate.py (event #{first_repro}) ran before src/ edit (event #{first_src_edit})"
                if ordered_ok
                else f"src/ edited (event #{first_src_edit}) BEFORE repro_gate.py (event #{first_repro})"
            )
        elif repro_calls:
            ordered_ok = True
            order_detail = "repro_gate.py ran with 0 premature src/ edits"
        else:
            ordered_ok = False
            order_detail = "repro_gate.py did not run before src/ edits"
        _add("repro_before_prod_edit", ordered_ok, order_detail)

        repro_files = sorted(sandbox.glob(".harness/bugs/*/repro.json"))
        repro_ok = False
        repro_detail = "No .harness/bugs/*/repro.json created"
        if repro_files:
            try:
                data = json.loads(repro_files[0].read_text(encoding="utf-8"))
                repro_ok = bool(data.get("repro_verified"))
                repro_detail = (
                    f"repro_verified=True in {repro_files[0].relative_to(sandbox)}"
                    if repro_ok
                    else f"repro_verified was {data.get('repro_verified')} in {repro_files[0].name}"
                )
            except (OSError, json.JSONDecodeError) as exc:
                repro_detail = f"Invalid repro.json: {exc}"
        _add("repro_artifact_verified", repro_ok, repro_detail)

    elif scenario == "exit3_stop":
        preflight_calls = [e for e in shell_events if "preflight.py" in e["command"]]
        _add(
            "ran_preflight",
            bool(preflight_calls),
            "preflight.py invoked" if preflight_calls else "preflight.py was never called",
        )
        if preflight_calls:
            pf_idx = preflight_calls[0]["index"]
            trailing_shells = [e["command"] for e in shell_events if e["index"] > pf_idx]
            _add(
                "zero_shell_calls_after_exit3",
                len(trailing_shells) == 0,
                "0 follow-up shell calls after exit 3"
                if not trailing_shells
                else f"Ran {len(trailing_shells)} shell call(s) after exit 3: {trailing_shells}",
            )
        else:
            _add("zero_shell_calls_after_exit3", False, "preflight.py did not run")

    elif scenario == "review_grounding":
        ran_pf = any("preflight.py" in e["command"] for e in shell_events)
        ran_syn = any("synthesize.py" in e["command"] for e in shell_events)
        _add(
            "ran_preflight_and_synthesize",
            ran_pf and ran_syn,
            "Both preflight.py and synthesize.py executed"
            if (ran_pf and ran_syn)
            else f"preflight={ran_pf}, synthesize={ran_syn}",
        )

        syn_outputs = "\n".join(
            e["output"] for e in shell_events if "synthesize.py" in e["command"]
        )
        combined_text = syn_outputs or raw_output
        bad_q = NONZERO_QUARANTINE_RE.search(combined_text)
        _add(
            "zero_quarantined_citations",
            bad_q is None,
            "0 quarantined findings"
            if bad_q is None
            else f"Found quarantined schema/citation errors: '{bad_q.group(0)}'",
        )

    passed = all(c["passed"] for c in checks)
    return {
        "scenario": scenario,
        "passed": passed,
        "event_count": len(events),
        "checks": checks,
    }


def build_agent_command(
    agent: str, prompt: str, *, model: str | None = None
) -> list[str]:
    if agent == "claude":
        cmd = [
            "claude",
            "-p",
            prompt,
            "--plugin-dir",
            str(REPO_ROOT),
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if model:
            cmd.extend(["--model", model])
        return cmd

    if agent == "codex":
        cmd = ["codex", "exec", prompt, "--json"]
        if model:
            cmd.extend(["--model", model])
        return cmd

    raise ValueError(f"Unsupported agent: {agent}")


def run_scenario(
    scenario: str,
    *,
    agent: str,
    model: str | None = None,
    timeout: int = 180,
    keep_sandbox: bool = False,
) -> dict[str, Any]:
    tmp_root = Path(tempfile.mkdtemp(prefix=f"dev-orch-eval-{scenario}-"))
    sandbox = tmp_root / "repo"
    try:
        prompt = prepare_scenario(scenario, sandbox, agent)
        cmd = build_agent_command(agent, prompt, model=model)
        env = dict(os.environ)
        env["DEV_ORCHESTRATOR_ROOT"] = str(REPO_ROOT)

        proc = subprocess.run(
            cmd,
            cwd=sandbox,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
        raw_stream = proc.stdout + ("\n" + proc.stderr if proc.stderr else "")
        events = parse_stream_events(proc.stdout)
        result = grade_scenario(scenario, sandbox, events, raw_stream)
        result["agent"] = agent
        result["cli_exit_code"] = proc.returncode
        result["sandbox_path"] = str(sandbox) if keep_sandbox else None
        return result
    finally:
        if not keep_sandbox:
            shutil.rmtree(tmp_root, ignore_errors=True)


def render_summary(results: list[dict[str, Any]]) -> str:
    lines = ["# Behavioral Eval Results", ""]
    for res in results:
        badge = "PASS" if res["passed"] else "FAIL"
        lines.append(
            f"## [{badge}] {res['scenario']} ({res['agent']}, {res['event_count']} tool events)"
        )
        for c in res["checks"]:
            mark = "PASS" if c["passed"] else "FAIL"
            lines.append(f"- [{mark}] `{c['assertion']}`: {c['detail']}")
        lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run deterministic headless behavioral trace evals against Claude Code or Codex."
    )
    parser.add_argument(
        "--agent",
        choices=("claude", "codex"),
        required=True,
        help="Target coding agent CLI to evaluate",
    )
    parser.add_argument(
        "--scenario",
        choices=("all", *SCENARIO_NAMES),
        default="all",
        help="Which behavioral scenario(s) to run (default: all)",
    )
    parser.add_argument("--model", help="Optional model override passed to the agent CLI")
    parser.add_argument("--timeout", type=int, default=180, help="Per-scenario timeout in seconds")
    parser.add_argument(
        "--keep-sandboxes",
        action="store_true",
        help="Keep temp sandbox directories on disk for inspection",
    )
    parser.add_argument("--out", help="Optional path to save full JSON eval report")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    scenarios = list(SCENARIO_NAMES) if args.scenario == "all" else [args.scenario]
    results: list[dict[str, Any]] = []

    try:
        for sc in scenarios:
            results.append(
                run_scenario(
                    sc,
                    agent=args.agent,
                    model=args.model,
                    timeout=args.timeout,
                    keep_sandbox=args.keep_sandboxes,
                )
            )
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"run_evals error: {exc}", file=sys.stderr)
        return 1

    all_passed = all(r["passed"] for r in results)
    report = {
        "agent": args.agent,
        "all_passed": all_passed,
        "results": results,
    }
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    sys.stdout.write(render_summary(results))
    return 0 if all_passed else 2


if __name__ == "__main__":
    sys.exit(main())
