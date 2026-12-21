#!/usr/bin/env python3
"""Deterministic signal-to-noise telemetry & compounding guardrail ledger.

Zero external dependencies (Python 3.10+ stdlib only).

Appends structured JSONL events into `<repo>/.harness/telemetry.jsonl` and aggregates
actionable metrics:
  - Per-skill review signal-to-noise (surfaced, accepted, dismissed, acceptance rate)
  - Recurring slice_guard violation/warning classes (flagging promotion candidates >= threshold)
  - First-pass clean slice rate, quarantined citation counts, and promoted guardrails

Usage:
  python3 retro_log.py --action ingest-workflow --repo . --kind bug --slug checkout-fix
  python3 retro_log.py --action ingest-review --repo . --review review.json --accepted EDGE-01 --dismissed READ-01
  python3 retro_log.py --action ingest-slice --repo . --slice-guard slice-guard.json --verification verification.json
  python3 retro_log.py --action record-guardrail --repo . --slug my-feat --category ignore --target .dev-orchestrator.json --summary "Ignore generated OpenAPI d.ts"
  python3 retro_log.py --action stats --repo . --format markdown

Exit codes:
  0  Success
  1  CLI usage or unreadable input error
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Iterator

SCHEMA_VERSION = "1.0"
VALID_ACTIONS = ("ingest-workflow", "ingest-review", "ingest-slice", "record-guardrail", "stats")
VALID_CATEGORIES = ("lint", "test", "ignore", "rule", "doc")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _telemetry_path(repo: Path, custom_log: str | None = None) -> Path:
    if custom_log:
        return Path(custom_log)
    return repo / ".harness" / "telemetry.jsonl"


def _read_events(stream: BinaryIO) -> Iterator[dict[str, Any]]:
    for line in stream:
        try:
            obj = json.loads(line)
        except (UnicodeError, json.JSONDecodeError):
            continue  # An interrupted append must not hide later records.
        if isinstance(obj, dict):
            yield obj


def _append_events(log_path: Path, events: list[dict[str, Any]]) -> int:
    """Serialize duplicate checks and appends. Standalone actions still count each run."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a+b") as stream:
        # The lock is released on close, including if the writer crashes.
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)

        if events and "event_id" in events[0]:
            seen = {ev["event_id"] for ev in _read_events(stream) if isinstance(ev.get("event_id"), str)}
            events = [ev for ev in events if ev["event_id"] not in seen]
        if not events:
            return 0

        # Isolate an incomplete final line before retrying a partially written batch.
        if stream.seek(0, os.SEEK_END):
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        for event in events:
            stream.write((json.dumps(event, separators=(",", ":")) + "\n").encode())
        return len(events)


def _parse_id_list(values: list[str]) -> set[str]:
    ids: set[str] = set()
    for val in values:
        for part in val.split(","):
            cleaned = part.strip()
            if cleaned:
                ids.add(cleaned)
    return ids


def ingest_review(
    review_report: dict[str, Any],
    *,
    accepted_ids: set[str],
    dismissed_ids: set[str],
    slug: str | None = None,
    slice_id: str | None = None,
) -> dict[str, Any]:
    outcomes: list[dict[str, Any]] = []
    for f in review_report.get("findings", []):
        if not isinstance(f, dict):
            continue
        fid = str(f.get("id", ""))
        if fid in accepted_ids:
            outcome = "accepted"
        elif fid in dismissed_ids:
            outcome = "dismissed"
        else:
            outcome = "unreviewed"
        skills = [str(s) for s in f.get("skills", [])]
        outcomes.append(
            {
                "id": fid,
                "skills": skills,
                "severity": str(f.get("severity", "suggestion")),
                "outcome": outcome,
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "event_type": "review_run",
        "recorded_at": _now_iso(),
        "slug": slug,
        "slice_id": slice_id,
        "author_mode": review_report.get("author_mode"),
        "skills_run": [str(s) for s in review_report.get("skills_run", [])],
        "counts": dict(review_report.get("counts", {})),
        "finding_outcomes": outcomes,
    }


def ingest_slice(
    slice_guard_report: dict[str, Any],
    verification_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    hard_types = [
        str(v.get("type", "unknown"))
        for v in slice_guard_report.get("hard_violations", [])
        if isinstance(v, dict)
    ]
    soft_types = [
        str(w.get("type", "unknown"))
        for w in slice_guard_report.get("soft_warnings", [])
        if isinstance(w, dict)
    ]

    ac_passed: int | None = None
    ac_total: int | None = None
    if isinstance(verification_report, dict):
        results = verification_report.get("results", [])
        if isinstance(results, list):
            ac_total = len(results)
            ac_passed = sum(
                1 for r in results if isinstance(r, dict) and r.get("status") == "PASS"
            )

    return {
        "schema_version": SCHEMA_VERSION,
        "event_type": "slice_run",
        "recorded_at": _now_iso(),
        "slug": slice_guard_report.get("slug"),
        "slice_id": slice_guard_report.get("slice_id"),
        "passed": bool(slice_guard_report.get("passed", False)),
        "retries": int(slice_guard_report.get("retries", 0)),
        "total_diff_lines": int(slice_guard_report.get("total_diff_lines", 0)),
        "hard_violation_types": hard_types,
        "soft_warning_types": soft_types,
        "ac_passed": ac_passed,
        "ac_total": ac_total,
    }


def _workflow_file(folder: Path, filename: str) -> dict[str, Any]:
    path = folder / filename
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Expected a regular local workflow file: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {filename}")
    return data


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Expected a nonnegative workflow count")
    return value


def _matches(value: Any, pattern: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(pattern, value))


def _slice_events(
    folder: Path, entry: dict[str, Any], accepted: set[str], dismissed: set[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    sid = entry["id"]
    guard = _workflow_file(folder, f"slice-guard-{sid}.json")
    verification = _workflow_file(folder, f"verification-{sid}.json")
    review = _workflow_file(folder, f"review-{sid}.json")

    # A committed slice's snapshot refers to its pre-commit tree, not today's HEAD.
    for report in (guard, verification):
        if report.get("slug") != folder.name or report.get("slice_id") != sid:
            raise ValueError(f"Mismatched workflow report for {sid}")
    snapshot = guard.get("snapshot")
    if not _matches(snapshot, r"[0-9a-f]{64}") or any(
        report.get("snapshot") != snapshot for report in (verification, review)
    ):
        raise ValueError(f"Missing or mismatched report snapshots for {sid}")
    results = verification.get("results")
    if (guard.get("passed") is not True or guard.get("hard_violations")
            or verification.get("all_passed") is not True or not isinstance(results, list)
            or not results or not all(isinstance(r, dict) and r.get("status") == "PASS" for r in results)):
        raise ValueError(f"Expected passing guard and verification for {sid}")
    warnings = guard.get("soft_warnings", [])
    if not isinstance(warnings, list) or not all(
        isinstance(w, dict) and _matches(w.get("type"), r"[a-z_]{1,64}") for w in warnings
    ):
        raise ValueError(f"Invalid warning types for {sid}")
    guard["retries"] = _count(entry.get("previous_failures", 0)) + _count(entry.get("retries"))
    _count(guard.get("total_diff_lines"))

    counts = review.get("counts")
    if (review.get("complete") is not True or not isinstance(counts, dict)
            or counts.get("blocking") != 0 or review.get("author_mode") not in ("self", "teammate")):
        raise ValueError(f"Expected complete review with no blockers for {sid}")
    # Keep only numeric counters, never arbitrary extra fields from the review.
    review["counts"] = {
        key: _count(counts[key]) for key in
        ("blocking", "suggestion", "nit", "quarantined", "deduplicated", "suppressed") if key in counts
    }
    skills, findings = review.get("skills_run"), review.get("findings")
    if (not isinstance(findings, list) or not isinstance(skills, list)
            or not all(_matches(skill, r"[a-z0-9-]{1,80}") for skill in skills)):
        raise ValueError(f"Invalid review metadata for {sid}")
    ids: set[str] = set()
    for finding in findings:
        if (not isinstance(finding, dict) or finding.get("severity") not in ("nit", "suggestion")
                or not _matches(finding.get("id"), r"[A-Za-z0-9_-]{1,80}")
                or not isinstance(finding.get("skills"), list)
                or not all(skill in skills for skill in finding["skills"])):
            raise ValueError(f"Invalid finding metadata for {sid}")
        ids.add(finding["id"])
    if not (accepted | dismissed) <= ids:
        raise ValueError(f"Unknown finding decision for {sid}")
    return ingest_slice(guard, verification), ingest_review(
        review, slug=folder.name, slice_id=sid, accepted_ids=accepted, dismissed_ids=dismissed,
    )


def ingest_workflow(repo: Path, args: argparse.Namespace) -> dict[str, Any]:
    if not args.kind or not _matches(args.slug, r"[a-z0-9][a-z0-9-]*"):
        raise ValueError("ingest-workflow requires --kind feature|bug and a valid --slug")
    folder = repo / ".harness" / f"{args.kind}s" / args.slug
    log_path = _telemetry_path(repo)
    if args.log or log_path.resolve() != log_path or (log_path.exists() and (
        not log_path.is_file() or log_path.stat().st_nlink != 1
    )):
        raise ValueError("ingest-workflow requires the local .harness/telemetry.jsonl file")
    state = _workflow_file(folder, "state.json")
    slices = state.get("slices")
    if (state.get("slug") != args.slug or state.get("current_slice_id") is not None
            or not isinstance(slices, list) or not slices):
        raise ValueError("Expected completed state for the requested workflow")

    accepted, dismissed = _parse_id_list(args.accepted), _parse_id_list(args.dismissed)
    if accepted & dismissed:
        raise ValueError("A finding cannot be both accepted and dismissed")
    # Validate the entire workflow before writing any events.
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in slices:
        sid = entry.get("id") if isinstance(entry, dict) else None
        if (not _matches(sid, r"SLICE-[0-9]+") or sid in seen or entry.get("status") != "committed"
                or not _matches(entry.get("commit_sha"), r"[a-fA-F0-9]{7,64}")):
            raise ValueError("Expected unique committed slices with valid IDs and commit SHAs")
        seen.add(sid)
        pair = _slice_events(
            folder, entry,
            {s.split(":", 1)[1] for s in accepted if s.startswith(f"{sid}:")},
            {s.split(":", 1)[1] for s in dismissed if s.startswith(f"{sid}:")},
        )
        for event in pair:
            identity = [args.kind, args.slug, sid, entry["commit_sha"].lower(), event["event_type"]]
            event["event_id"] = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            event["workflow_kind"] = args.kind
            events.append(event)
    if any(":" not in item or item.partition(":")[0] not in seen for item in accepted | dismissed):
        raise ValueError("Use SLICE-N:FINDING-ID for each workflow decision")
    added = _append_events(log_path, events)
    return {
        "kind": args.kind, "slug": args.slug, "slices": len(seen),
        "events_added": added, "events_skipped": len(events) - added,
    }


def build_guardrail_event(
    *,
    slug: str | None,
    category: str,
    target: str,
    summary: str,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "event_type": "guardrail_promoted",
        "recorded_at": _now_iso(),
        "slug": slug,
        "category": category,
        "target": target,
        "summary": summary,
    }


def compute_stats(
    events: list[dict[str, Any]], *, min_recurrence: int = 2
) -> dict[str, Any]:
    review_runs = 0
    total_quarantined = 0
    total_deduplicated = 0
    skill_stats: dict[str, dict[str, int]] = {}

    slice_runs = 0
    first_pass_clean_slices = 0
    hard_counter: Counter[str] = Counter()
    soft_counter: Counter[str] = Counter()

    guardrails_promoted: list[dict[str, Any]] = []

    for ev in events:
        etype = ev.get("event_type")
        if etype == "review_run":
            review_runs += 1
            counts = ev.get("counts") if isinstance(ev.get("counts"), dict) else {}
            total_quarantined += int(counts.get("quarantined", 0))
            total_deduplicated += int(counts.get("deduplicated", 0))
            for item in ev.get("finding_outcomes", []):
                if not isinstance(item, dict):
                    continue
                outcome = item.get("outcome", "unreviewed")
                for skill in item.get("skills", []):
                    bucket = skill_stats.setdefault(
                        str(skill),
                        {"surfaced": 0, "accepted": 0, "dismissed": 0, "unreviewed": 0},
                    )
                    bucket["surfaced"] += 1
                    if outcome in ("accepted", "dismissed", "unreviewed"):
                        bucket[outcome] += 1

        elif etype == "slice_run":
            slice_runs += 1
            if ev.get("passed") and int(ev.get("retries", 0)) == 0:
                first_pass_clean_slices += 1
            for vtype in ev.get("hard_violation_types", []):
                hard_counter[str(vtype)] += 1
            for wtype in ev.get("soft_warning_types", []):
                soft_counter[str(wtype)] += 1

        elif etype == "guardrail_promoted":
            guardrails_promoted.append(
                {
                    "recorded_at": ev.get("recorded_at"),
                    "slug": ev.get("slug"),
                    "category": ev.get("category"),
                    "target": ev.get("target"),
                    "summary": ev.get("summary"),
                }
            )

    per_skill: list[dict[str, Any]] = []
    for skill_name in sorted(skill_stats):
        b = skill_stats[skill_name]
        decided = b["accepted"] + b["dismissed"]
        rate = round((b["accepted"] / decided) * 100, 1) if decided > 0 else None
        per_skill.append(
            {
                "skill": skill_name,
                "surfaced": b["surfaced"],
                "accepted": b["accepted"],
                "dismissed": b["dismissed"],
                "unreviewed": b["unreviewed"],
                "acceptance_rate_pct": rate,
            }
        )

    promotion_candidates: list[dict[str, Any]] = []
    for vtype, count in hard_counter.most_common():
        if count >= min_recurrence:
            promotion_candidates.append(
                {"kind": "hard_violation", "type": vtype, "count": count}
            )
    for wtype, count in soft_counter.most_common():
        if count >= min_recurrence:
            promotion_candidates.append(
                {"kind": "soft_warning", "type": wtype, "count": count}
            )

    first_pass_rate = (
        round((first_pass_clean_slices / slice_runs) * 100, 1) if slice_runs > 0 else None
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "total_events": len(events),
        "review_runs": review_runs,
        "total_quarantined_citations": total_quarantined,
        "total_deduplicated_findings": total_deduplicated,
        "per_skill_signal": per_skill,
        "slice_runs": slice_runs,
        "first_pass_clean_slices": first_pass_clean_slices,
        "first_pass_clean_rate_pct": first_pass_rate,
        "hard_violations_by_type": dict(hard_counter.most_common()),
        "soft_warnings_by_type": dict(soft_counter.most_common()),
        "promotion_candidates": promotion_candidates,
        "guardrails_promoted_count": len(guardrails_promoted),
        "recent_guardrails": guardrails_promoted[-10:],
    }


def render_stats_markdown(stats: dict[str, Any]) -> str:
    fpr = (
        f"{stats['first_pass_clean_rate_pct']}%"
        if stats["first_pass_clean_rate_pct"] is not None
        else "n/a"
    )
    lines = [
        "# Harness Telemetry & Compounding Stats",
        "",
        f"- **Reviews:** {stats['review_runs']} runs | **Quarantined citations:** {stats['total_quarantined_citations']} | **Merged duplicates:** {stats['total_deduplicated_findings']}",
        f"- **Slices:** {stats['slice_runs']} runs | **First-pass clean rate:** {fpr} ({stats['first_pass_clean_slices']}/{stats['slice_runs']})",
        f"- **Guardrails promoted:** {stats['guardrails_promoted_count']}",
        "",
    ]

    if stats["per_skill_signal"]:
        lines.append("## Per-Skill Review Signal")
        lines.append("")
        lines.append("| Skill | Surfaced | Accepted | Dismissed | Acceptance Rate |")
        lines.append("|---|---|---|---|---|")
        for row in stats["per_skill_signal"]:
            rate_str = (
                f"{row['acceptance_rate_pct']}%"
                if row["acceptance_rate_pct"] is not None
                else "n/a"
            )
            lines.append(
                f"| `{row['skill']}` | {row['surfaced']} | {row['accepted']} | {row['dismissed']} | {rate_str} |"
            )
        lines.append("")

    if stats["promotion_candidates"]:
        lines.append("## Promotion Candidates (Recurring Issues)")
        lines.append("")
        for cand in stats["promotion_candidates"]:
            lines.append(f"- `{cand['type']}` ({cand['kind']}): seen **{cand['count']}x** — consider turning into a permanent check, ignore glob, or repo rule.")
        lines.append("")

    if stats["recent_guardrails"]:
        lines.append("## Recently Promoted Guardrails")
        lines.append("")
        for g in stats["recent_guardrails"]:
            lines.append(f"- `[{g['category']}]` `{g['target']}` — {g['summary']}")
        lines.append("")

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Record and aggregate dev-orchestrator review/slice telemetry and promoted guardrails."
    )
    parser.add_argument(
        "--action",
        choices=VALID_ACTIONS,
        required=True,
        help="Import outcomes, record a guardrail, or show local statistics",
    )
    parser.add_argument("--kind", choices=("feature", "bug"), help="Workflow kind for ingest-workflow or stats")
    parser.add_argument("--repo", default=".", help="Target repository path (default: .)")
    parser.add_argument("--log", help="Optional override path for telemetry.jsonl")
    parser.add_argument("--review", help="Path to synthesize.py --format json report (for ingest-review)")
    parser.add_argument(
        "--accepted",
        action="append",
        default=[],
        help="Accepted finding ID(s), repeatable or comma-separated (use SLICE-N:ID for ingest-workflow)",
    )
    parser.add_argument(
        "--dismissed",
        action="append",
        default=[],
        help="Dismissed finding ID(s), repeatable or comma-separated (use SLICE-N:ID for ingest-workflow)",
    )
    parser.add_argument("--slice-guard", help="Path to slice_guard.py JSON report (for ingest-slice)")
    parser.add_argument("--verification", help="Optional path to verify_gate.py JSON report (for ingest-slice)")
    parser.add_argument("--slug", help="Optional feature/bug slug")
    parser.add_argument("--slice", help="Optional slice ID (e.g., SLICE-1)")
    parser.add_argument(
        "--category",
        choices=VALID_CATEGORIES,
        help="Guardrail category (required for record-guardrail)",
    )
    parser.add_argument("--target", help="Target file changed (required for record-guardrail)")
    parser.add_argument("--summary", help="One-line summary of promoted guardrail (required for record-guardrail)")
    parser.add_argument(
        "--min-recurrence",
        type=int,
        default=2,
        help="Minimum count to flag a recurring violation as a promotion candidate (default: 2)",
    )
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    log_path = _telemetry_path(repo, args.log)

    try:
        if args.action == "ingest-workflow":
            print(json.dumps(ingest_workflow(repo, args), indent=2))
            return 0
        if args.kind and args.action != "stats":
            raise ValueError("--kind is only for ingest-workflow and stats")

        if args.action == "ingest-review":
            if not args.review:
                raise ValueError("--review is required for --action ingest-review")
            review_data = json.loads(Path(args.review).read_text(encoding="utf-8"))
            event = ingest_review(
                review_data,
                accepted_ids=_parse_id_list(args.accepted),
                dismissed_ids=_parse_id_list(args.dismissed),
                slug=args.slug,
                slice_id=args.slice,
            )
            _append_events(log_path, [event])
            sys.stdout.write(json.dumps(event, indent=2) + "\n")
            return 0

        if args.action == "ingest-slice":
            if not args.slice_guard:
                raise ValueError("--slice-guard is required for --action ingest-slice")
            sg_data = json.loads(Path(args.slice_guard).read_text(encoding="utf-8"))
            ver_data = (
                json.loads(Path(args.verification).read_text(encoding="utf-8"))
                if args.verification
                else None
            )
            event = ingest_slice(sg_data, ver_data)
            _append_events(log_path, [event])
            sys.stdout.write(json.dumps(event, indent=2) + "\n")
            return 0

        if args.action == "record-guardrail":
            if not (args.category and args.target and args.summary):
                raise ValueError(
                    "--category, --target, and --summary are required for --action record-guardrail"
                )
            event = build_guardrail_event(
                slug=args.slug,
                category=args.category,
                target=args.target,
                summary=args.summary,
            )
            _append_events(log_path, [event])
            sys.stdout.write(json.dumps(event, indent=2) + "\n")
            return 0

        # stats
        events = []
        if log_path.is_file():
            with log_path.open("rb") as stream:
                events = [ev for ev in _read_events(stream) if not args.kind or ev.get("workflow_kind") == args.kind]
        stats = compute_stats(events, min_recurrence=args.min_recurrence)
        if args.format == "markdown":
            sys.stdout.write(render_stats_markdown(stats))
        else:
            sys.stdout.write(json.dumps(stats, indent=2) + "\n")
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"retro_log error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
