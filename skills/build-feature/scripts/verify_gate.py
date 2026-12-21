#!/usr/bin/env python3
"""Stage 5a deterministic default-FAIL AC verification gate.

Zero external dependencies (Python 3.10+ stdlib only).

Every acceptance criterion starts as FAIL and flips to PASS only with concrete proof:
  - command:          executes verify_command in --repo; requires exit_code == 0 and
                      optional expected_stdout_regex match.
  - runtime_evidence: requires a current run, explicit PASS and either the exact expected
                      value or confirmation by a human for narrative-only evidence.
  - manual:           remains FAIL unless explicitly confirmed via --manual-confirmed <AC-ID>.

Exit codes:
  0  All targeted ACs passed, or --begin-evidence initialized collection only
  2  One or more ACs are FAIL (blocks moving to Stage 5b review-changes)
  4  Shared slice retry budget exhausted (escalate to user)
  1  CLI usage or unreadable input error
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from shared.config import validate_ac_command  # noqa: E402
from shared.retry_budget import RetryBudget, add_retry_flags  # noqa: E402
from shared.snapshot import slice_snapshot  # noqa: E402

SCHEMA_VERSION = "1.0"
RUN_LIFETIME = timedelta(hours=1)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    return None


def _run_path(repo: Path, spec: dict[str, Any], slice_id: str | None) -> Path:
    key = hashlib.sha256(json.dumps([spec["slug"], slice_id]).encode()).hexdigest()
    return repo / ".harness" / "evidence-runs" / f"{key}.json"


def _begin_run(repo: Path, spec: dict[str, Any], slice_id: str | None) -> dict[str, str]:
    if slice_id and not any(sl["id"] == slice_id for sl in spec["slices"]):
        raise ValueError(f"Unknown slice id '{slice_id}'")
    run = {
        "run_id": secrets.token_hex(16),
        "snapshot": slice_snapshot(repo, spec, slice_id),
        "started_at": _now_iso(),
    }
    path = _run_path(repo, spec, slice_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(run) + "\n", encoding="utf-8")
    return run


def _current_run(repo: Path, spec: dict[str, Any], slice_id: str | None) -> dict[str, Any]:
    path = _run_path(repo, spec, slice_id)
    if path.exists():
        run = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(run, dict) and run.get("snapshot") == slice_snapshot(repo, spec, slice_id):
            return run
    return {}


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
    ac: dict[str, Any], entry: dict[str, Any] | None, repo: Path,
    run: dict[str, Any], confirmed: bool,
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

    if not run.get("run_id") or entry.get("run_id") != run["run_id"]:
        base_result["detail"] = "Missing or mismatched run, spec or code. Recollect using --begin-evidence."
        return base_result
    base_result["run_id"] = run["run_id"]
    start = _timestamp(run.get("started_at"))
    recorded = _timestamp(recorded_at)
    now = datetime.now(timezone.utc)
    if not start or not recorded or not start <= recorded <= now <= start + RUN_LIFETIME:
        base_result["detail"] = "Use a timezone-aware timestamp from the current one-hour run"
        return base_result
    if entry.get("outcome") != "PASS":
        base_result["detail"] = "Runtime outcome must explicitly be PASS"
        return base_result

    if "expected_runtime_value" in ac:
        expected = ac["expected_runtime_value"]
        observed = entry.get("observed_value")
        if not isinstance(expected, str) or not expected.strip() or observed != expected:
            base_result["detail"] = "observed_value did not match expected_runtime_value"
            return base_result
        base_result["observed_value"] = observed
    elif not confirmed:
        base_result["detail"] = f"Narrative runtime proof requires --manual-confirmed {ac['id']}"
        return base_result

    if artifact_path:
        p = Path(str(artifact_path))
        resolved = p if p.is_absolute() else (repo / p)
        if not resolved.is_file():
            base_result["detail"] = f"Cited artifact_path does not exist: {artifact_path}"
            return base_result

    base_result["status"] = "PASS"
    base_result["detail"] = (
        "Matched expected_runtime_value" if "expected_runtime_value" in ac
        else "Runtime outcome confirmed by human"
    )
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
    criteria = spec.get("acceptance_criteria") if isinstance(spec, dict) else None
    if not isinstance(criteria, list) or not criteria:
        raise ValueError("Expected acceptance_criteria in the spec")
    ac_map = {}
    for ac in criteria:
        if not isinstance(ac, dict) or not isinstance(ac.get("id"), str) or ac["id"] in ac_map:
            raise ValueError("Expected unique acceptance criterion IDs")
        ac_map[ac["id"]] = ac
    if slice_id:
        matching = [sl for sl in spec.get("slices", []) if isinstance(sl, dict) and sl.get("id") == slice_id]
        if len(matching) != 1:
            raise ValueError(f"Unknown slice id '{slice_id}'")
        target_ids = matching[0].get("ac_ids")
    else:
        target_ids = list(ac_map)
    if (not isinstance(target_ids, list) or not target_ids
            or not all(isinstance(aid, str) and aid in ac_map for aid in target_ids)
            or len(set(target_ids)) != len(target_ids)):
        raise ValueError("Expected unique, known criterion IDs for this slice")
    for aid in target_ids:
        ac = ac_map[aid]
        if not isinstance(ac.get("statement"), str) or ac.get("verification_type") not in (
            "command", "manual", "runtime_evidence"
        ):
            raise ValueError(f"Invalid criterion {aid}")
        if ac["verification_type"] == "command":
            validate_ac_command(ac)

    evidence_map: dict[str, dict[str, Any]] = {}
    duplicates = set()
    for item in evidence_records or []:
        if isinstance(item, dict) and isinstance(item.get("ac_id"), str):
            if item["ac_id"] in evidence_map:
                duplicates.add(item["ac_id"])
            evidence_map[item["ac_id"]] = item

    # Bind the report to the code that verification started on. Commands must
    # not certify edits made during the run. Standalone non-Git checks stay usable.
    snapshot = slice_snapshot(repo, spec, slice_id) if slice_id and (repo / ".git").exists() else None

    # Commands can change the tree. Check the final snapshot, preserving report order.
    command_results = {
        aid: _evaluate_command_ac(ac_map[aid], repo, timeout_seconds=timeout_seconds)
        for aid in target_ids if ac_map[aid]["verification_type"] == "command"
    }
    run = None
    confirmed = manual_confirmed or set()
    results: list[dict[str, Any]] = []

    for ac_id in target_ids:
        ac = ac_map[ac_id]
        vtype = ac["verification_type"]
        if vtype == "command":
            results.append(command_results[ac_id])
        elif vtype == "runtime_evidence":
            if run is None:
                run = _current_run(repo, spec, slice_id) if evidence_records else {}
            result = _evaluate_runtime_evidence_ac(ac, evidence_map.get(ac_id), repo, run, ac_id in confirmed)
            if ac_id in duplicates:
                result.update(status="FAIL", detail="Multiple evidence records for this AC")
            results.append(result)
        else:
            results.append(_evaluate_manual_ac(ac, confirmed, evidence_map))

    all_passed = bool(results) and all(r["status"] == "PASS" for r in results)

    return {
        "schema_version": SCHEMA_VERSION,
        "slug": spec["slug"],
        "slice_id": slice_id or "ALL",
        **({"snapshot": snapshot} if snapshot else {}),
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
    if report.get("retry_budget_exhausted"):
        lines.extend(["", "**RETRY_EXHAUSTED** — stop and ask the user how to proceed."])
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
        "--begin-evidence", action="store_true",
        help="Start a runtime evidence run for this spec and slice, then exit without verifying",
    )
    parser.add_argument(
        "--evidence",
        help="Optional JSON file containing runtime/manual evidence records (list or {evidence: [...]})",
    )
    parser.add_argument(
        "--manual-confirmed",
        action="append",
        default=[],
        help="Explicitly confirm a manual or narrative runtime AC ID after human verification (repeatable, e.g. --manual-confirmed AC-3)",
    )
    add_retry_flags(parser)
    parser.add_argument("--timeout", type=int, default=120, help="Per-command timeout in seconds")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--out", help="Optional path to save verification-report.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        spec_bytes = Path(args.spec).read_bytes()
        spec = json.loads(spec_bytes)
        repo = Path(args.repo).resolve()
        budget = RetryBudget(args, spec, spec_bytes) if args.state else None
        if budget and budget.exhausted:
            print(budget.stop_notice())
            return 4
        if args.begin_evidence:
            if args.evidence or args.out or args.manual_confirmed:
                raise ValueError("--begin-evidence is a separate setup step, not verification")
            print(json.dumps(_begin_run(repo, spec, args.slice)))
            return 0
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
            repo,
            slice_id=args.slice,
            evidence_records=evidence_records,
            manual_confirmed=set(args.manual_confirmed),
            timeout_seconds=args.timeout,
        )
        if budget:
            failures = [r for r in report["results"] if r["status"] == "FAIL"]
            summary = "; ".join(f"{r['ac_id']}: {r['detail']}" for r in failures[:3])
            report.update(budget.record(None if report["all_passed"] else summary))
    except (OSError, ValueError, RuntimeError) as exc:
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

    if report.get("retry_budget_exhausted"):
        return 4
    return 0 if report["all_passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
