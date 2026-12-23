#!/usr/bin/env python3
"""Layer 3: Deterministic schema validator, diff-line grounder, deduplicator, and renderer.

Zero external dependencies (Python 3.10+ stdlib only).

Responsibilities:
1. Strictly validate every atomic skill ReviewOutput JSON against the output contract.
2. Verify every finding's `file` and `line_range` are grounded in diff_scope (kills hallucinated citations).
3. Merge matching titles and actions with overlapping citations in the same file.
4. Apply deterministic author-mode calibration (self vs. teammate thresholds & phrasing).
5. Render grouped Markdown (no blended fake score) or structured JSON.

Exit codes:
  0  Complete review with no blocking findings surfaced
  2  One or more blocking findings surfaced (suitable for CI / pre-PR gate)
  4  Incomplete review (takes precedence over blocking findings)
  1  CLI usage or unreadable input error
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared import briefs  # noqa: E402

SCHEMA_VERSION = "1.0"
VALID_STATUSES = ("pass", "issues_found", "not_applicable")
VALID_SEVERITIES = ("blocking", "suggestion", "nit")
SEVERITY_RANK = {"blocking": 3, "suggestion": 2, "nit": 1}
# Match retro_log.py workflow decisions before a slice can reach approval.
SKILL_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
FINDING_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")

REQUIRED_FINDING_FIELDS = (
    "id",
    "severity",
    "confidence",
    "file",
    "line_range",
    "title",
    "evidence",
    "recommended_action",
    "teammate_phrasing",
)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_strict_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_finding(finding: Any) -> list[str]:
    """Return a list of schema violation strings (empty means valid)."""
    errors: list[str] = []
    if not isinstance(finding, dict):
        return ["finding must be a JSON object"]

    for field in REQUIRED_FINDING_FIELDS:
        if field not in finding:
            errors.append(f"missing required field '{field}'")
    if finding.keys() - set(REQUIRED_FINDING_FIELDS) - {"symbol"}:
        errors.append("unexpected finding fields")

    if errors:
        return errors

    if not isinstance(finding["id"], str) or not FINDING_ID_RE.fullmatch(finding["id"]):
        errors.append("'id' must contain 1–80 ASCII letters, digits, hyphens or underscores")

    for str_field in ("file", "title", "evidence", "recommended_action", "teammate_phrasing"):
        if not _is_non_empty_str(finding[str_field]):
            errors.append(f"'{str_field}' must be a non-empty string")

    if finding["severity"] not in VALID_SEVERITIES:
        errors.append(f"invalid severity '{finding['severity']}'")

    conf = finding["confidence"]
    if not _is_strict_number(conf) or not (0.0 <= conf <= 1.0):
        errors.append("'confidence' must be a number in [0.0, 1.0]")

    lr = finding["line_range"]
    if (
        not isinstance(lr, list)
        or len(lr) != 2
        or not _is_strict_int(lr[0])
        or not _is_strict_int(lr[1])
        or lr[0] < 1
        or lr[1] < lr[0]
    ):
        errors.append("'line_range' must be [start, end] integers with 1 <= start <= end")

    if "symbol" in finding and finding["symbol"] is not None and not isinstance(finding["symbol"], str):
        errors.append("'symbol' must be a string or null")

    return errors


def validate_skill_output(raw: Any) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate a single ReviewOutput object.

    Returns (skill_name, valid_findings, rejected_records).
    """
    if not isinstance(raw, dict):
        return (
            "unknown",
            [],
            [{"skill": "unknown", "reason": "schema_error", "detail": "skill output must be a JSON object"}],
        )

    skill_name = raw.get("skill_name")
    if not isinstance(skill_name, str) or not SKILL_NAME_RE.fullmatch(skill_name):
        return (
            str(skill_name or "unknown"),
            [],
            [{"skill": str(skill_name or "unknown"), "reason": "schema_error", "detail": "invalid or missing skill_name"}],
        )

    def invalid(detail: str) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        return skill_name, [], [{"skill": skill_name, "reason": "schema_error", "detail": detail}]

    if raw.keys() - {"schema_version", "skill_name", "status", "summary", "findings"}:
        return invalid("unexpected skill output fields")
    if raw.get("schema_version") != SCHEMA_VERSION:
        return invalid(f"expected schema_version '{SCHEMA_VERSION}'")
    status = raw.get("status")
    if status not in VALID_STATUSES:
        return invalid(f"invalid status '{status}'")
    if "summary" in raw and not isinstance(raw["summary"], str):
        return invalid("'summary' must be a string")
    if status == "not_applicable" and not _is_non_empty_str(raw.get("summary")):
        return invalid("not_applicable requires a reason in 'summary'")

    findings = raw.get("findings")
    if not isinstance(findings, list):
        return invalid("'findings' must be a list")
    if (status == "issues_found") != bool(findings):
        return invalid("findings must be nonempty for issues_found and empty otherwise")

    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for idx, item in enumerate(findings):
        errs = validate_finding(item)
        if errs:
            rejected.append(
                {
                    "skill": skill_name,
                    "id": item.get("id", f"index-{idx}") if isinstance(item, dict) else f"index-{idx}",
                    "reason": "schema_error",
                    "detail": "; ".join(errs),
                }
            )
            continue
        enriched = dict(item)
        enriched["confidence"] = float(item["confidence"])
        enriched["skills"] = [skill_name]
        valid.append(enriched)

    return skill_name, valid, rejected


def is_grounded_in_diff(
    finding: dict[str, Any],
    changed_files: set[str],
    file_line_ranges: dict[str, list[list[int]]],
) -> bool:
    file_path = finding["file"]
    if file_path not in changed_files:
        return False
    hunks = file_line_ranges.get(file_path, [])
    if not hunks:
        return False
    start, end = finding["line_range"]
    return any(start <= hunk_end and end >= hunk_start for hunk_start, hunk_end in hunks)


def _normalized_text(text: str) -> str:
    """Ignore prose case and whitespace. Preserve literal code in backticks."""
    return "".join(
        part if part.startswith("`") else " ".join(part.casefold().split())
        for part in re.split(r"(`[^`]*`)", text)
    )


def _merge_duplicates(group: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep the strongest finding's ID and wording, with all supporting evidence."""
    ordered = sorted(group, key=lambda f: (-SEVERITY_RANK[f["severity"]], -f["confidence"], f["id"]))
    return {
        **ordered[0],
        "line_range": [min(f["line_range"][0] for f in ordered), max(f["line_range"][1] for f in ordered)],
        "confidence": max(f["confidence"] for f in ordered),
        "skills": list(dict.fromkeys(skill for f in ordered for skill in f["skills"])),
        "evidence": " | Also noted: ".join(dict.fromkeys(f["evidence"] for f in ordered)),
    }


def deduplicate_findings(findings: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Merge only matching issues with overlapping citations in the same file."""
    by_issue: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for item in findings:
        key = (item["file"], _normalized_text(item["title"]), _normalized_text(item["recommended_action"]))
        by_issue.setdefault(key, []).append(item)

    merged: list[dict[str, Any]] = []
    for issues in by_issue.values():
        # Sweep ranges in line order so a bridging citation works regardless
        # of the order or confidence of the reviewers reporting the issue.
        group: list[dict[str, Any]] = []
        end = 0
        for item in sorted(issues, key=lambda f: f["line_range"]):
            start, stop = item["line_range"]
            if group and start > end:
                merged.append(_merge_duplicates(group))
                group = []
            group.append(item)
            end = max(end, stop)
        merged.append(_merge_duplicates(group))

    return merged, len(findings) - len(merged)


def apply_author_mode_gate(
    findings: list[dict[str, Any]],
    author_mode: str,
    min_teammate_confidence: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter findings deterministically based on self vs. teammate posture."""
    if author_mode == "self":
        return findings, []

    kept: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []

    for item in findings:
        if item["severity"] == "nit":
            suppressed.append(
                {
                    "id": item["id"],
                    "skills": item["skills"],
                    "reason": "teammate_mode_nit_suppressed",
                }
            )
            continue
        if item["confidence"] < min_teammate_confidence:
            suppressed.append(
                {
                    "id": item["id"],
                    "skills": item["skills"],
                    "reason": f"below_confidence_threshold ({item['confidence']:.2f} < {min_teammate_confidence:.2f})",
                }
            )
            continue
        kept.append(item)

    return kept, suppressed


def synthesize(
    review_input: dict[str, Any],
    skill_outputs: list[Any],
    *,
    min_teammate_confidence: float = 0.80,
    strict_grounding: bool = True,
) -> dict[str, Any]:
    """Run the full deterministic Layer 3 synthesis pipeline."""
    author_mode = review_input.get("author_mode", "self")
    diff_scope = review_input.get("diff_scope", {})
    changed_files = set(diff_scope.get("changed_files", []))
    file_line_ranges = diff_scope.get("file_line_ranges", {})

    review_errors: list[str] = []
    expected = diff_scope.get("recommended_skills")
    if (
        not isinstance(expected, list)
        or not all(isinstance(name, str) and SKILL_NAME_RE.fullmatch(name) for name in expected)
        or len(set(expected)) != len(expected)
    ):
        review_errors.append("Missing or invalid diff_scope.recommended_skills")
        expected = []

    responses: dict[str, list[Any]] = {}
    valid_findings: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []

    for raw_output in skill_outputs:
        skill_name, valid, rejected = validate_skill_output(raw_output)
        responses.setdefault(skill_name, []).append(raw_output)
        quarantined.extend(rejected)
        valid_findings.extend(valid)

    for name in expected:
        if name not in responses:
            review_errors.append(f"Missing result for {name}")
    for name, results in responses.items():
        if name not in expected:
            review_errors.append(f"Unexpected result for {name}")
        elif len(results) > 1:
            review_errors.append(f"Duplicate results for {name}")

    grounded: list[dict[str, Any]] = []
    for item in valid_findings:
        if strict_grounding and not is_grounded_in_diff(item, changed_files, file_line_ranges):
            quarantined.append(
                {
                    "id": item["id"],
                    "skill": item["skills"][0],
                    "skills": item["skills"],
                    "file": item["file"],
                    "line_range": item["line_range"],
                    "reason": "ungrounded_citation",
                    "detail": "cited file/line_range does not overlap any hunk in diff_scope",
                }
            )
            continue
        grounded.append(item)

    # Preserve grounded findings for diagnosis, but never certify partial coverage.
    rejected_skills = {q["skill"]: q["detail"] for q in quarantined}
    for name, reason in rejected_skills.items():
        review_errors.append(f"Invalid result for {name} ({reason})")

    # A valid response can explain why a lens did not apply. Never copy a
    # reviewer's claimed status or summary after a schema or citation failure.
    coverage = []
    for name in expected:
        answers = responses.get(name, [])
        summary = ""
        if not answers:
            status = "missing"
        elif len(answers) > 1:
            status = "duplicate"
        elif name in rejected_skills:
            status = "invalid"
        else:
            status = answers[0]["status"]
            summary = answers[0].get("summary", "")
        coverage.append({"skill_name": name, "status": status, "summary": summary})

    deduped, merged_duplicates = deduplicate_findings(grounded)
    surfaced, suppressed = apply_author_mode_gate(
        deduped, author_mode=author_mode, min_teammate_confidence=min_teammate_confidence
    )

    # Decisions identify a single surfaced finding by slice and ID. Preserve
    # blockers for diagnosis, but never approve two ambiguous decisions.
    for identifier, count in Counter(item["id"] for item in surfaced).items():
        if count > 1:
            review_errors.append(f"Duplicate finding ID '{identifier}' in surfaced findings")

    # Stable deterministic ordering: severity desc, file asc, line asc
    surfaced.sort(
        key=lambda f: (-SEVERITY_RANK[f["severity"]], f["file"], f["line_range"][0], f["id"])
    )

    blocking_count = sum(1 for f in surfaced if f["severity"] == "blocking")

    return {
        "schema_version": SCHEMA_VERSION,
        "author_mode": author_mode,
        **({"snapshot": review_input["snapshot"]} if "snapshot" in review_input else {}),
        "pr_title": review_input.get("pr_context", {}).get("title", ""),
        "deterministic_checks": review_input.get("deterministic_checks", {}),
        "complete": not review_errors,
        "review_errors": review_errors,
        "skills_run": [row["skill_name"] for row in coverage if row["status"] in VALID_STATUSES],
        "coverage": coverage,
        "counts": {
            "blocking": blocking_count,
            "suggestion": sum(1 for f in surfaced if f["severity"] == "suggestion"),
            "nit": sum(1 for f in surfaced if f["severity"] == "nit"),
            "deduplicated": merged_duplicates,
            "quarantined": len(quarantined),
            "suppressed": len(suppressed),
        },
        "findings": surfaced,
        "quarantined": quarantined,
        "suppressed": suppressed,
    }


def _inline(value: str) -> str:
    """Keep untrusted reviewer text on one line without rendering markup."""
    return briefs.markdown_text(" ".join(value.split()))


def _project_checks(checks: Any) -> tuple[str, bool]:
    """Describe project checks and flag failures using Gate #2's strict pass condition."""
    if not isinstance(checks, dict) or not isinstance(checks.get("checks", []), list):
        return "FAILED (invalid check summary). Fix the report and rerun preflight.", True

    results = checks.get("checks", [])
    failed = []
    for index, result in enumerate(results, 1):
        if isinstance(result, dict) and result.get("passed") is True:
            continue
        name = result.get("name") if isinstance(result, dict) else None
        failed.append(_inline(name) if _is_non_empty_str(name) else f"check {index}")
    if failed or checks.get("all_passed") is False:
        names = f" ({', '.join(failed)})" if failed else ""
        return f"FAILED{names}. Fix the failures and rerun preflight.", True
    if checks.get("skipped"):
        return "Skipped in this review.", False
    if not results or checks.get("all_passed") is not True:
        return "No checks reported.", False
    return f"Passed ({len(results)} check{'s' if len(results) != 1 else ''})", False


def _review_summary(report: dict[str, Any]) -> list[str]:
    rows = report["coverage"]
    check_status, checks_failed = _project_checks(report.get("deterministic_checks", {}))

    if not report["complete"]:
        received = sum(row["status"] in VALID_STATUSES for row in rows)
        progress = f"{received} of {len(rows)} valid responses. " if rows else ""
        decision = f"**INCOMPLETE** — {progress}Hold approval. Correct the review results and rerun synthesis."
    elif report["counts"]["blocking"]:
        decision = "**Hold approval.** Resolve the blocking findings first."
    elif not rows:
        decision = "**No review requested.** Check the scope if you expected changes."
    elif all(row["status"] == "not_applicable" for row in rows):
        decision = "**No applicable reviews.** Confirm the scope and exclusions."
    elif checks_failed:
        decision = "**Hold approval.** Project checks failed."
    else:
        decision = "**No blockers surfaced in this review.**"

    lines = [decision, ""]
    lines.extend(f"- {_inline(error)}" for error in report["review_errors"])
    lines.append(f"- **Project checks** · {check_status}")
    for status, label in (("pass", "Passed"), ("issues_found", "Reported issues")):
        names = [row["skill_name"] for row in rows if row["status"] == status]
        if names:
            lines.append(f"- **{label}** · {', '.join(names)}")
    for row in rows:
        if row["status"] == "not_applicable":
            lines.append(f"- **Not applicable** · {row['skill_name']} — {_inline(row['summary'])}")
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    mode = report["author_mode"]
    counts = report["counts"]

    lines: list[str] = []
    title_suffix = f": {_inline(report['pr_title'])}" if report.get("pr_title") else ""
    lines.append(f"# Change Review ({_inline(mode)} mode){title_suffix}")
    lines.append("")

    lines.extend(_review_summary(report))
    lines.append(
        f"- **Surfaced Findings:** {counts['blocking']} blocking, "
        f"{counts['suggestion']} suggestion{'s' if counts['suggestion'] != 1 else ''}, "
        f"{counts['nit']} nit{'s' if counts['nit'] != 1 else ''}"
    )
    lines.append("")

    if report["findings"]:
        sections = [
            ("blocking", "Blocking Issues"),
            ("suggestion", "Questions & Suggestions" if mode == "teammate" else "Suggestions"),
            ("nit", "Nits"),
        ]
        for sev_key, heading in sections:
            group = [f for f in report["findings"] if f["severity"] == sev_key]
            if not group:
                continue
            lines.append(f"## {heading}")
            lines.append("")
            for f in group:
                start, end = f["line_range"]
                loc = f"`{f['file']}:{start}`" if start == end else f"`{f['file']}:{start}-{end}`"
                symbol = f" (`{f['symbol']}`)" if f.get("symbol") else ""
                skills_tag = ", ".join(f"`{s}`" for s in f["skills"])
                lines.append(f"### [{f['id']}] {f['title']}")
                lines.append(
                    f"- **Location:** {loc}{symbol} | **Confidence:** {f['confidence']:.2f} | **Source:** {skills_tag}"
                )
                lines.append(f"- **Evidence:** {f['evidence']}")
                if mode == "teammate":
                    lines.append(f"- **Suggested Comment:** {f['teammate_phrasing']}")
                else:
                    lines.append(f"- **Action:** {f['recommended_action']}")
                lines.append("")

    # Transparent audit footer
    if counts["deduplicated"] or counts["quarantined"] or counts["suppressed"]:
        lines.append("---")
        lines.append(
            f"_Audit: {counts['deduplicated']} merged duplicates, "
            f"{counts['quarantined']} quarantined (schema/citation check), "
            f"{counts['suppressed']} suppressed by {mode}-mode threshold._"
        )
        lines.append("")

    return "\n".join(lines)


def load_skill_outputs(paths: list[str]) -> list[Any]:
    outputs: list[Any] = []
    for p in paths:
        data = json.loads(Path(p).read_text(encoding="utf-8"))
        if isinstance(data, list):
            outputs.extend(data)
        else:
            outputs.append(data)
    return outputs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Layer 3 deterministic validator, grounder, deduplicator, and review renderer."
    )
    parser.add_argument("--input", required=True, help="Path to ReviewInput JSON from preflight.py")
    parser.add_argument(
        "--findings",
        nargs="+",
        required=True,
        help="One or more paths to ReviewOutput JSON files (object or list of objects)",
    )
    parser.add_argument(
        "--min-teammate-confidence",
        type=float,
        default=0.80,
        help="Minimum confidence threshold in teammate mode (default: 0.80)",
    )
    parser.add_argument(
        "--no-strict-grounding",
        action="store_true",
        help="Disable diff-hunk citation grounding (not recommended)",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown)",
    )
    parser.add_argument("--out", help="Write rendered report to file (defaults to stdout)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        review_input = json.loads(Path(args.input).read_text(encoding="utf-8"))
        if review_input.get("isolated"):
            # A different run may target the exact same files and reviewers.
            manifest = Path(args.input).resolve()
            findings = manifest.with_name("findings.json")
            if (
                str(manifest) != review_input.get("manifest_path")
                or str(findings) != review_input.get("findings_path")
                or [Path(path).resolve() for path in args.findings] != [findings]
            ):
                raise ValueError("Use the matching manifest_path and findings_path from one --new-run review")
        skill_outputs = load_skill_outputs(args.findings)
    except (OSError, ValueError) as exc:
        print(f"synthesize error: {exc}", file=sys.stderr)
        return 1

    report = synthesize(
        review_input,
        skill_outputs,
        min_teammate_confidence=args.min_teammate_confidence,
        strict_grounding=not args.no_strict_grounding,
    )

    if args.format == "json":
        rendered = json.dumps(report, indent=2) + "\n"
    else:
        rendered = render_markdown(report)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)

    if not report["complete"]:
        return 4
    return 2 if report["counts"]["blocking"] > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
