#!/usr/bin/env python3
"""Stage 5a deterministic default-FAIL AC verification gate.

Zero external dependencies (Python 3.10+ stdlib only).

Every acceptance criterion starts as FAIL and flips to PASS only with concrete proof:
  - command:          executes verify_command in --repo; requires exit_code == 0 and
                      optional expected_stdout_regex match.
  - runtime_evidence: requires matching entry in --evidence JSON with non-empty proof (>= 15 chars),
                      valid recorded_at ISO timestamp, and existing artifact_path if cited.
  - manual:           remains FAIL unless explicitly confirmed via --manual-confirmed <AC-ID>.

Exit codes:
  0  All targeted ACs passed
  2  One or more ACs are FAIL (blocks moving to Stage 5b pr-review)
  1  CLI usage or unreadable input error
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _valid_iso_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _evaluate_command_ac(
    ac: dict[str, Any], repo: Path, timeout_seconds: int = 120
) -> dict[str, Any]:
    cmd = str(ac.get("verify_command") or "").strip()
    base_result: dict[str, Any] = {
        "ac_id": ac["id"],
        "statement": ac["statement"],
        "verification_type": "command",
        "status": "FAIL",
        "command": cmd or None,
        "exit_code": None,
        "proof": None,
        "artifact_path": None,
        "recorded_at": _now_iso(),
        "detail": "Default FAIL: command not executed",
    }
    if not cmd:
        base_result["detail"] = "Missing verify_command in spec.json"
        return base_result

    try:
        proc = subprocess.run(
            shlex.split(cmd),
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        base_result["exit_code"] = 127
        base_result["detail"] = f"Command failed to execute: {exc}"
        return base_result

    combined = (proc.stdout + "\n" + proc.stderr).strip()
    snippet = "\n".join(combined.splitlines()[-25:]) if combined else ""
    base_result["exit_code"] = proc.returncode
    base_result["proof"] = snippet or "(no output)"

    if proc.returncode != 0:
        base_result["detail"] = f"Command exited with code {proc.returncode}"
        return base_result

    expected_regex = ac.get("expected_stdout_regex")
    if expected_regex:
        if not re.search(str(expected_regex), combined, re.MULTILINE):
            base_result["detail"] = (
                f"Command exited 0, but output did not match expected_stdout_regex /{expected_regex}/"
            )
            return base_result

    base_result["status"] = "PASS"
    base_result["detail"] = "Command exited 0" + (
        f" and matched /{expected_regex}/" if expected_regex else ""
    )
    return base_result


def _evaluate_runtime_evidence_ac(
    ac: dict[str, Any], evidence_map: dict[str, dict[str, Any]], repo: Path
) -> dict[str, Any]:
    base_result: dict[str, Any] = {
        "ac_id": ac["id"],
        "statement": ac["statement"],
        "verification_type": "runtime_evidence",
        "status": "FAIL",
        "command": None,
        "exit_code": None,
        "proof": None,
        "artifact_path": None,
        "recorded_at": None,
        "detail": "Default FAIL: no runtime_evidence record supplied",
    }

    entry = evidence_map.get(ac["id"])
    if not entry:
        return base_result

    proof = entry.get("proof")
    recorded_at = entry.get("recorded_at")
    artifact_path = entry.get("artifact_path")

    base_result["proof"] = str(proof) if proof is not None else None
    base_result["recorded_at"] = str(recorded_at) if recorded_at is not None else None
    base_result["artifact_path"] = str(artifact_path) if artifact_path is not None else None

    if not isinstance(proof, str) or len(proof.strip()) < 15:
        base_result["detail"] = "runtime_evidence 'proof' must be a concrete description/log (>= 15 chars)"
        return base_result

    if not _valid_iso_timestamp(recorded_at):
        base_result["detail"] = "runtime_evidence requires a valid ISO-8601 'recorded_at' timestamp"
        return base_result

    if artifact_path:
        p = Path(str(artifact_path))
        resolved = p if p.is_absolute() else (repo / p)
        if not resolved.exists():
            base_result["detail"] = f"Cited artifact_path does not exist: {artifact_path}"
            return base_result

    base_result["status"] = "PASS"
    base_result["detail"] = "Verified via timestamped runtime evidence"
    return base_result


def _evaluate_manual_ac(
    ac: dict[str, Any],
    confirmed_ids: set[str],
    evidence_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    entry = evidence_map.get(ac["id"], {})
    proof = entry.get("proof")
    confirmed = ac["id"] in confirmed_ids
    return {
        "ac_id": ac["id"],
        "statement": ac["statement"],
        "verification_type": "manual",
        "status": "PASS" if confirmed else "FAIL",
        "command": None,
        "exit_code": None,
        "proof": str(proof) if proof else ("Explicitly confirmed by human" if confirmed else None),
        "artifact_path": entry.get("artifact_path"),
        "recorded_at": _now_iso() if confirmed else None,
        "detail": (
            "Explicitly confirmed via --manual-confirmed"
            if confirmed
            else f"Default FAIL: requires explicit human confirmation (--manual-confirmed {ac['id']})"
        ),
    }


def evaluate_acs(
    spec: dict[str, Any],
    repo: Path,
    *,
    slice_id: str | None = None,
    evidence_records: list[dict[str, Any]] | None = None,
    manual_confirmed: set[str] | None = None,
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    ac_map = {ac["id"]: ac for ac in spec["acceptance_criteria"]}
    if slice_id:
        matching = [sl for sl in spec["slices"] if sl["id"] == slice_id]
        if not matching:
            raise ValueError(f"Unknown slice id '{slice_id}'")
        target_ids = list(matching[0]["ac_ids"])
    else:
        target_ids = [ac["id"] for ac in spec["acceptance_criteria"]]

    evidence_map: dict[str, dict[str, Any]] = {}
    for item in evidence_records or []:
        if isinstance(item, dict) and isinstance(item.get("ac_id"), str):
            evidence_map[item["ac_id"]] = item

    confirmed = manual_confirmed or set()
    results: list[dict[str, Any]] = []

    for ac_id in target_ids:
        ac = ac_map[ac_id]
        vtype = ac["verification_type"]
        if vtype == "command":
            results.append(_evaluate_command_ac(ac, repo, timeout_seconds=timeout_seconds))
        elif vtype == "runtime_evidence":
            results.append(_evaluate_runtime_evidence_ac(ac, evidence_map, repo))
        else:
            results.append(_evaluate_manual_ac(ac, confirmed, evidence_map))

    all_passed = bool(results) and all(r["status"] == "PASS" for r in results)

    return {
        "schema_version": SCHEMA_VERSION,
        "slug": spec["slug"],
        "slice_id": slice_id or "ALL",
        "evaluated_at": _now_iso(),
        "all_passed": all_passed,
        "results": results,
    }


def render_markdown(report: dict[str, Any]) -> str:
    status_word = "PASSED" if report["all_passed"] else "FAILED"
    lines = [
        f"# AC Verification Report ({report['slug']} / {report['slice_id']}): {status_word}",
        "",
        "| AC | Type | Status | Detail |",
        "|---|---|---|---|",
    ]
    for r in report["results"]:
        lines.append(
            f"| `{r['ac_id']}` | `{r['verification_type']}` | **{r['status']}** | {r['detail']} |"
        )
    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stage 5a default-FAIL acceptance criteria evaluation gate."
    )
    parser.add_argument("--spec", required=True, help="Path to feature spec.json")
    parser.add_argument("--slice", help="Active slice ID (e.g., SLICE-1). Omit to check all ACs.")
    parser.add_argument("--repo", default=".", help="Target repository path (default: .)")
    parser.add_argument(
        "--evidence",
        help="Optional JSON file containing runtime/manual evidence records (list or {evidence: [...]})",
    )
    parser.add_argument(
        "--manual-confirmed",
        action="append",
        default=[],
        help="Explicitly confirm a manual AC ID after human verification (repeatable, e.g. --manual-confirmed AC-3)",
    )
    parser.add_argument("--timeout", type=int, default=120, help="Per-command timeout in seconds")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--out", help="Optional path to save verification-report.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        evidence_records: list[dict[str, Any]] = []
        if args.evidence:
            raw_ev = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
            if isinstance(raw_ev, list):
                evidence_records = raw_ev
            elif isinstance(raw_ev, dict) and isinstance(raw_ev.get("evidence"), list):
                evidence_records = raw_ev["evidence"]
            else:
                raise ValueError("--evidence JSON must be a list or {\"evidence\": [...]}")

        report = evaluate_acs(
            spec,
            Path(args.repo).resolve(),
            slice_id=args.slice,
            evidence_records=evidence_records,
            manual_confirmed=set(args.manual_confirmed),
            timeout_seconds=args.timeout,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"verify_gate error: {exc}", file=sys.stderr)
        return 1

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if args.format == "markdown":
        sys.stdout.write(render_markdown(report))
    else:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")

    return 0 if report["all_passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
