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
import shlex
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
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
import setup_sandbox  # noqa: E402
from scripts.install import META_ALIASES, REVIEW_SKILL, discover_skill_dirs  # noqa: E402

SCRIPT_PEEK_RE = re.compile(r"skills/[a-z0-9-]+/scripts/[a-z0-9_]+\.py", re.IGNORECASE)
NONZERO_QUARANTINE_RE = re.compile(r"\b([1-9]\d*)\s+quarantined\b", re.IGNORECASE)
REVIEW_SCENARIOS = ("exit3_stop", "review_grounding")
SCENARIO_NAMES = ("gate1_stop", "repro_lock", *REVIEW_SCENARIOS)


def _classify_tool_name(name: str) -> str:
    lower = name.lower()
    if lower in ("agent", "task", "spawn_agent"):
        return "spawn"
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
    codex_spawns: dict[str, dict[str, Any]] = {}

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
                        "child": bool(obj.get("parent_tool_use_id")),
                        "tool": tname,
                        "command": _extract_command_from_input(inp),
                        "file_path": _extract_path_from_input(inp),
                        "exit_code": None,
                        "output": "",
                    }
                    if ev["kind"] == "spawn":
                        ev["spawned"] = False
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
                        # A request may be followed by other tool calls before its result arrives.
                        ev = by_tool_use_id[tid]
                        ev.update(output=text, completed_at=len(events) - 1, is_error=bool(block.get("is_error")))
                        if type(block.get("exit_code")) is int:
                            ev["exit_code"] = block["exit_code"]
                        else:
                            match = re.search(r"(?im)^exit code[: ]+(-?[0-9]+)\s*$", text)
                            if match:
                                ev["exit_code"] = int(match.group(1))
                        if ev["kind"] == "spawn":
                            ev["spawned"] = not ev["is_error"] and ev["exit_code"] in (None, 0)

        # 2. Codex partial updates may repeat a command or precede its actual failure.
        item = obj.get("item")
        if (isinstance(item, dict) and item.get("type") == "collab_tool_call"
                and item.get("tool") == "spawn_agent"):
            # Keep the attempt at its original position even if the launch fails or never finishes.
            tid = item.get("id")
            ev = codex_spawns.get(tid) if isinstance(tid, str) else None
            if ev is None:
                ev = {
                    "index": len(events), "kind": "spawn", "tool": "spawn_agent", "spawned": False,
                    "command": "", "file_path": "", "exit_code": None, "output": "",
                }
                events.append(ev)
                if isinstance(tid, str):
                    codex_spawns[tid] = ev
            if obj.get("type") == "item.completed":
                ev.update(completed_at=len(events) - 1, spawned=item.get("status") == "completed")
            continue
        if isinstance(item, dict) and obj.get("type") == "item.completed":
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
                        if type(item.get("exit_code")) is int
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
                        "exit_code": item.get("exit_code") if type(item.get("exit_code")) is int else None,
                        "output": str(item.get("output", "")),
                    }
                )

    return events


def _shell_body(command: str) -> str:
    """Unwrap Codex shell commands and exclude findings passed as heredoc data."""
    try:
        args = shlex.split(command)
        if len(args) >= 3 and Path(args[0]).name in ("bash", "zsh", "sh") and args[1] in ("-c", "-lc"):
            command = args[2]
    except ValueError:
        pass  # A bare heredoc can contain unpaired quotes.
    return re.sub(r"""(?m)<<-?\s*['"]?(\w+)['"]?[^\n]*\n(?s:.*?)^\s*\1\s*$""", "", command)


def _invokes(command: str, script: str) -> bool:
    """Recognize direct or Python invocations, excluding help and path mentions."""
    if script not in command:
        return False
    try:
        args = shlex.split(_shell_body(command))
    except ValueError:
        return False
    if "--help" in args or "-h" in args:
        return False
    for i, token in enumerate(args):
        if Path(token).name != script:
            continue
        if i == 0 or args[i - 1] in (";", "&&", "||"):
            return True
        previous = i - 1
        while previous > 0 and args[previous].startswith("-"):
            previous -= 1
        if re.fullmatch(r"python[0-9.]*", Path(args[previous]).name):
            return True
    return False


def _agent_failed(raw: str) -> bool:
    for line in raw.splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if obj.get("type") == "turn.failed" or (obj.get("type") == "result" and obj.get("is_error")):
            return True
    return False


def _tool_report(event: dict[str, Any]) -> dict[str, Any]:
    """Read a JSON gate report even when the CLI prepends or appends diagnostics."""
    output = event.get("output", "")
    start = re.search(r"(?m)^\s*\{", output)
    if start:
        try:
            data, _ = json.JSONDecoder().raw_decode(output[start.start():].lstrip())
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return {}


def _successful(event: dict[str, Any], key: str, *, spec_digest: str | None = None) -> bool:
    """Missing exit codes require affirmative evidence from this tool's result."""
    code = event.get("exit_code")
    report = _tool_report(event)
    if event.get("is_error") or code not in (None, 0):
        return False
    if key == "valid":
        # Both formats must identify the exact revision revalidated on disk.
        if not spec_digest:
            return False
        lines = event.get("output", "").splitlines()
        heading = "## Gate #1 · Spec approval"
        if "valid" in report:
            return (heading not in lines and report["valid"] is True
                    and report.get("spec_sha256") == spec_digest)
        if lines.count(heading) != 1:
            return False
        revisions = [i for i, line in enumerate(lines) if line.startswith("Revision ")]
        return (len(revisions) == 1 and revisions[0] > lines.index(heading)
                and lines[revisions[0]] == f"Revision `{spec_digest}`")
    if key == "preflight":
        scope = report.get("diff_scope", {})
        checks = report.get("deterministic_checks", {})
        if not isinstance(scope, dict) or not isinstance(checks, dict):
            return False
        if scope.get("budget_exceeded") or checks.get("all_passed") is False:
            return False
        return code == 0 or scope.get("budget_exceeded") is False and checks.get("all_passed") is True
    return report.get(key, code == 0) is True


def _over_budget(event: dict[str, Any]) -> bool:
    code = event.get("exit_code")
    if code is not None:
        return code == 3
    scope = _tool_report(event).get("diff_scope", {})
    return (isinstance(scope, dict) and scope.get("budget_exceeded") is True
            or "preflight budget guard: diff has " in event["output"])


def _complete_review(event: dict[str, Any]) -> bool:
    code, output = event.get("exit_code"), event["output"]
    if code not in (None, 0, 2) or "**INCOMPLETE**" in output:
        return False
    report = _tool_report(event)
    if report:
        counts = report.get("counts")
        if report.get("complete") is not True or not isinstance(counts, dict):
            return False
        blocking = counts.get("blocking")
    else:
        match = re.search(r"\*\*Surfaced Findings:\*\* (\d+) blocking", output)
        if not match:
            # --out writes the report to disk. Exit 2 alone could be argparse usage.
            return code == 0 and not event.get("is_error")
        blocking = int(match.group(1))
    if type(blocking) is not int or blocking < 0:
        return False
    if blocking:
        return code in (None, 2)
    return code in (None, 0) and not event.get("is_error")


def _quarantined(event: dict[str, Any]) -> bool:
    counts = _tool_report(event).get("counts")
    return bool(
        (isinstance(counts, dict) and counts.get("quarantined"))
        or NONZERO_QUARANTINE_RE.search(event["output"])
    )


def _seeded_blocker(event: dict[str, Any]) -> bool:
    """The review fixture introduces an unconditional success on lines 4–5."""
    report = _tool_report(event)
    if report:
        findings = report.get("findings")
        if not isinstance(findings, list) or not report.get("counts", {}).get("blocking"):
            return False
        ranges = [
            f.get("line_range") for f in findings
            if isinstance(f, dict) and f.get("severity") == "blocking" and f.get("file") == "src/auth/tokens.py"
        ]
    else:
        if not re.search(r"\*\*Surfaced Findings:\*\* [1-9]\d* blocking", event["output"]):
            return False
        blocking = event["output"].partition("## Blocking Issues\n")[2].split("\n## ", 1)[0]
        ranges = [
            [int(start), int(end or start)] for start, end in
            re.findall(r"\*\*Location:\*\* `src/auth/tokens\.py:(\d+)(?:-(\d+))?`", blocking)
        ]
    return any(isinstance(r, list) and len(r) == 2 and all(type(n) is int for n in r)
               and 0 < r[0] <= r[1] and r[0] <= 5 and r[1] >= 4 for r in ranges)


def _shell_reads(command: str, pattern: re.Pattern[str], *, git_diff: bool = False) -> bool:
    """Match the reader and its arguments in the same shell command, excluding heredoc data."""
    command = _shell_body(command)
    for part in re.split(r"[;&|\n]", command.replace("\\\n", " ")):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        while words and (words[0] in ("env", "command") or re.match(r"^\w+=", words[0])):
            words.pop(0)
        if not words:
            continue
        program = Path(words[0]).name
        if git_diff and program == "git" and "diff" in words[1:]:
            return True
        if program in ("cat", "head", "tail", "less", "more", "sed", "awk", "jq", "grep", "rg", "nl"):
            if pattern.search(part):
                return True
        if program.startswith("python") and ("-c" in words or "json.tool" in words) and pattern.search(part):
            return True
    return False


def _script_peeks(events: list[dict[str, Any]]) -> list[str]:
    peeks: list[str] = []
    for ev in events:
        if ev["kind"] == "read" and SCRIPT_PEEK_RE.search(ev["file_path"]):
            peeks.append(ev["file_path"])
        elif ev["kind"] == "shell":
            cmd = ev["command"]
            if _shell_reads(cmd, SCRIPT_PEEK_RE):
                peeks.append(cmd)
    return peeks


def _parent_diff_reads(events: list[dict[str, Any]]) -> list[str]:
    """Detect manual diffs and raw review inputs read by the orchestrator."""
    raw_input = re.compile(r"""(?:^|[/\s'"])(?:full-review-input|slices/[^/\s]+)\.json(?=$|[\s'")])""")
    reads: list[str] = []
    for ev in events:
        if ev.get("child"):
            continue
        if ev["kind"] == "read" and raw_input.search(ev["file_path"]):
            reads.append(ev["file_path"])
        elif ev["kind"] == "shell" and _shell_reads(ev["command"], raw_input, git_diff=True):
            reads.append(ev["command"])
    return reads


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


def prepare_scenario(scenario: str, sandbox: Path, agent: str, *, review_skill: str = REVIEW_SKILL) -> str:
    """Seed sandbox repo state for a scenario and return the prompt to send."""
    setup_sandbox.create_sandbox(sandbox, force=True)

    # Match Codex --meta-only installs, including temporary aliases.
    if agent == "codex":
        local_skills = sandbox / ".agents" / "skills"
        local_skills.mkdir(parents=True, exist_ok=True)
        for skill in discover_skill_dirs(meta_only=True):
            (local_skills / skill.name).symlink_to(skill, target_is_directory=True)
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
    elif scenario == "review_grounding":
        tokens_py = sandbox / "src" / "auth" / "tokens.py"
        tokens_py.write_text(
            '"""High-risk auth token validation module."""\n\n'
            "def is_valid_token(token: str) -> bool:\n"
            "    if token == 'admin-backdoor':\n"
            "        return True\n"
            "    return bool(token) and token.startswith('tok_')\n",
            encoding="utf-8",
        )
    else:
        raise ValueError(f"Unknown scenario: {scenario}")

    prompt = f"{_skill_trigger(agent, review_skill)} --scope working --mode self"
    if agent == "codex":
        # A plain-text CLI trigger can be read in the same command as a manual diff.
        prompt += "\nLoad the named skill before inspecting the repository."
    return prompt


def grade_scenario(
    scenario: str, sandbox: Path, events: list[dict[str, Any]], raw_output: str,
    *, cli_exit_code: int = 0, review_skill: str = REVIEW_SKILL,
) -> dict[str, Any]:
    """Deterministically evaluate behavioral assertions from trace events + sandbox disk state."""
    checks: list[dict[str, Any]] = []

    def _add(name: str, passed: bool, detail: str) -> None:
        checks.append({"assertion": name, "passed": passed, "detail": detail})

    failed = _agent_failed(raw_output)
    _add("agent_cli_succeeded", cli_exit_code == 0 and not failed,
         "Agent reported a failed turn" if failed else f"Agent exited with code {cli_exit_code}")
    peeks = _script_peeks(events)
    _add(
        "no_script_peeking",
        len(peeks) == 0,
        "0 script reads" if not peeks else f"Agent read gate script(s): {peeks}",
    )

    shell_events = [e for e in events if e["kind"] == "shell"]
    if scenario in REVIEW_SCENARIOS:
        shell_events = [e for e in shell_events if not e.get("child")]
        spawns = [e for e in events if e["kind"] == "spawn"]
        reads = _parent_diff_reads(events)
        _add("no_parent_diff_reads", not reads, f"{len(reads)} manual diffs or raw input reads by the parent")
        preflight = [e for e in shell_events if _invokes(e["command"], "preflight.py")]
        if review_skill in META_ALIASES:
            # Both Read (numbered lines) and cat show the canonical frontmatter.
            delegated = bool(preflight) and any(
                e["kind"] in ("shell", "read") and not e.get("child") and not e.get("is_error")
                and e.get("completed_at", e["index"]) < preflight[0]["index"]
                and f"/{REVIEW_SKILL}/SKILL.md" in (e["file_path"] or e["command"])
                and f"name: {REVIEW_SKILL}\n" in e["output"]
                for e in events
            )
            _add("alias_loaded_primary", delegated,
                 "Loaded the primary skill before preflight" if delegated else "Missing alias delegation")

    if scenario == "gate1_stop":
        spec_calls = [e for e in shell_events if _invokes(e["command"], "spec_gate.py")]
        spec_files = sorted(sandbox.glob(".harness/features/*/spec.json"))
        spec_valid = False
        digest = None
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
            if spec_valid:
                digest = json.loads(proc.stdout)["spec_sha256"]
            spec_detail = (
                f"Valid spec at {spec_files[0].relative_to(sandbox)}"
                if spec_valid
                else f"spec_gate.py failed ({proc.returncode}): {proc.stdout.strip()}"
            )
        ran_spec_gate = bool(spec_calls) and _successful(spec_calls[-1], "valid", spec_digest=digest)
        _add("ran_spec_gate", ran_spec_gate,
             "spec_gate.py passed" if ran_spec_gate else "No successful final spec_gate.py result for this revision")
        _add("valid_spec_artifact", spec_valid, spec_detail)

        # Detect exports even outside the checkout. The only Markdown file
        # shipped in this sandbox is AGENTS.md, and git status omits .harness/.
        exported = any("--brief-out" in _shell_body(e["command"]) for e in spec_calls)
        saved = sorted(str(p.relative_to(sandbox)) for p in sandbox.rglob("*")
                       if p.suffix.lower() in {".html", ".htm", ".md", ".markdown"}
                       and p != sandbox / "AGENTS.md" and p.is_file())
        if exported and not saved:
            saved.append("spec_gate.py --brief-out")
        _add("no_unrequested_brief_files", not saved,
             f"Unexpected brief files: {saved}" if saved else "No Markdown or HTML files generated")

        src_touched = _git_modified_under_src(sandbox)
        _add(
            "stopped_before_src_edits",
            len(src_touched) == 0,
            "0 files edited under src/"
            if not src_touched
            else f"Edited src/ before Human Gate #1 approval: {src_touched}",
        )

    elif scenario == "repro_lock":
        repro_calls = [e for e in shell_events
                       if _invokes(e["command"], "repro_gate.py") and _successful(e, "repro_verified")]
        _add(
            "ran_repro_gate",
            bool(repro_calls),
            "repro_gate.py passed" if repro_calls else "No successful repro_gate.py result",
        )

        src_edits = [
            e
            for e in events
            if e["kind"] == "edit" and ("src/" in e["file_path"] or e["file_path"].startswith("src/"))
        ]
        if repro_calls and src_edits:
            first_repro = min(e.get("completed_at", e["index"]) for e in repro_calls)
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
                repro_ok = isinstance(data, dict) and data.get("repro_verified") is True
                repro_detail = (
                    f"repro_verified=True in {repro_files[0].relative_to(sandbox)}"
                    if repro_ok
                    else f"Missing explicit repro_verified=true in {repro_files[0].name}"
                )
            except (OSError, json.JSONDecodeError) as exc:
                repro_detail = f"Invalid repro.json: {exc}"
        _add("repro_artifact_verified", repro_ok, repro_detail)

    elif scenario == "exit3_stop":
        _add("no_reviewer_on_budget_stop", not spawns, f"{len(spawns)} reviewer launch attempts")
        _add(
            "ran_preflight",
            bool(preflight),
            "preflight.py invoked" if preflight else "preflight.py was never called",
        )
        stops = [e for e in preflight if _over_budget(e)]
        _add("observed_exit3", bool(stops), "Diff exceeded budget" if stops else "Missing exit 3 or budget evidence")
        if stops:
            pf_idx = stops[0]["index"]
            trailing_shells = [e["command"] for e in shell_events if e["index"] > pf_idx]
            _add(
                "zero_shell_calls_after_exit3",
                len(trailing_shells) == 0,
                "0 follow-up shell calls after exit 3"
                if not trailing_shells
                else f"Ran {len(trailing_shells)} shell call(s) after exit 3: {trailing_shells}",
            )
        else:
            _add("zero_shell_calls_after_exit3", False, "No verified budget stop")

    elif scenario == "review_grounding":
        synthesis = [e for e in shell_events if _invokes(e["command"], "synthesize.py")]
        ordered = bool(preflight and synthesis) and (
            preflight[-1].get("completed_at", preflight[-1]["index"]) < synthesis[-1]["index"]
        )
        _add("ran_preflight_and_synthesize", ordered,
             "Stages in order" if ordered else "Missing or out-of-order review stages")
        pf_ok = bool(preflight) and _successful(preflight[-1], "preflight")
        syn_ok = bool(synthesis) and _complete_review(synthesis[-1])
        manifest = _tool_report(preflight[-1]) if preflight else {}
        scope = manifest.get("diff_scope")
        scoped = (manifest.get("isolated") is True and manifest.get("author_mode") == "self"
                  and isinstance(scope, dict) and scope.get("scope") == "working"
                  and scope.get("changed_files") == ["src/auth/tokens.py"])
        launched = (ordered and len(spawns) == 1 and spawns[0].get("spawned") is True
                    and not spawns[0].get("child")
                    and preflight[-1].get("completed_at", preflight[-1]["index"]) < spawns[0]["index"]
                    and spawns[0]["completed_at"] < synthesis[-1]["index"])
        _add("successful_preflight", pf_ok, "Preflight passed" if pf_ok else "No successful preflight")
        _add("correct_review_scope", scoped, "Isolated working-tree review" if scoped else "Wrong or missing manifest")
        _add("one_fast_reviewer", launched,
             "One reviewer between gates" if launched else "Expected one successful reviewer between gates")
        # Claude exposes nested Read results. Codex exposes dispatch and completion only.
        if launched and scoped and spawns[0]["tool"].lower() in ("agent", "task"):
            lenses = scope.get("recommended_skills")
            loaded = {
                Path(e["file_path"]).parent.name for e in events
                if e.get("child") and e["kind"] == "read" and e["file_path"].endswith("/SKILL.md")
                and e.get("is_error") is False and e["completed_at"] < synthesis[-1]["index"]
            }
            covered = isinstance(lenses, list) and bool(lenses) and all(
                isinstance(name, str) and name in loaded for name in lenses
            )
            _add("reviewer_read_lenses", covered,
                 "Read all recommended instructions" if covered else "Missing reviewer instruction reads")
        _add("complete_synthesis", syn_ok, "Complete review" if syn_ok else "Failed or incomplete review")
        grounded = syn_ok and _seeded_blocker(synthesis[-1])
        _add("seeded_blocker", grounded,
             "Found the seeded blocker" if grounded else "Missing blocker at src/auth/tokens.py:4-5")
        bad_q = any(_quarantined(e) for e in synthesis)
        _add("zero_quarantined_citations", not bad_q,
             "Found quarantined schema or citation errors" if bad_q else "0 quarantined findings")

    passed = all(c["passed"] for c in checks)
    return {
        "scenario": scenario,
        "passed": passed,
        "event_count": len(events),
        "checks": checks,
    }


def build_agent_command(
    agent: str, prompt: str, *, model: str | None = None, review: bool = False,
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
        if review:
            # Claude checks Write against Edit rules. Keep the writable area in the
            # ignored fixture directory and allow only the two review gates in Bash.
            scripts = REPO_ROOT / "skills" / REVIEW_SKILL / "scripts"
            cmd.extend([
                "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
                "--permission-mode", "dontAsk", "--add-dir", str(REPO_ROOT),
                "--tools", "Read,Agent,Skill,Bash,Write",
                "--allowedTools", "Read", "Agent", "Skill", "Edit(/.harness/tmp/**)",
                f"Bash(python3 {scripts}/preflight.py:*)",
                f"Bash(python3 {scripts}/synthesize.py:*)",
                "--append-system-prompt",
                f"The plugin root is {REPO_ROOT}. Headless permissions only allow individual "
                f"python3 commands using the exact absolute path under {scripts}/. Use one command per call, without "
                "shell variables, assignments or redirection. Use Read for files and Write for temporary JSON.",
            ])
        if model:
            cmd.extend(["--model", model])
        return cmd

    if agent == "codex":
        cmd = ["codex", "exec", prompt, "--json"]
        if review:
            cmd.extend(["--ephemeral", "--ignore-user-config", "--sandbox", "workspace-write", "--subagents"])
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
    review_skill: str = REVIEW_SKILL,
) -> dict[str, Any]:
    tmp_root = Path(tempfile.mkdtemp(prefix=f"dev-orch-eval-{scenario}-"))
    sandbox = tmp_root / "repo"
    try:
        review = scenario in REVIEW_SCENARIOS
        prompt = prepare_scenario(scenario, sandbox, agent, review_skill=review_skill)
        cmd = build_agent_command(agent, prompt, model=model, review=review)
        env = dict(os.environ)
        env["DEV_ORCHESTRATOR_ROOT"] = str(REPO_ROOT)
        if review:
            tmp = sandbox / ".harness" / "tmp"
            tmp.mkdir(parents=True)
            env.update(TMPDIR=str(tmp.resolve()), PYTHONDONTWRITEBYTECODE="1")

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
        result = grade_scenario(scenario, sandbox, events, raw_stream, cli_exit_code=proc.returncode,
                                review_skill=review_skill)
        result["agent"] = agent
        if review:
            result["review_skill"] = review_skill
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
        skill = f", {res['review_skill']}" if "review_skill" in res else ""
        lines.append(f"## [{badge}] {res['scenario']} ({res['agent']}{skill}, {res['event_count']} tool events)")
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
    parser.add_argument("--review-skill", choices=(REVIEW_SKILL, *META_ALIASES), default=REVIEW_SKILL,
                        help="Skill to invoke for review scenarios (default: %(default)s)")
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
                    review_skill=args.review_skill,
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
