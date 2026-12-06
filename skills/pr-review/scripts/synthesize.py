#!/usr/bin/env python3
"""Layer 3: Deterministic schema validator, diff-line grounder, deduplicator, and renderer.

Zero external dependencies (Python 3.10+ stdlib only).

Responsibilities:
1. Strictly validate every atomic skill ReviewOutput JSON against the output contract.
2. Verify every finding's `file` and `line_range` are grounded in diff_scope (kills hallucinated citations).
3. Deduplicate findings pointing to the same file & overlapping line ranges.
4. Apply deterministic author-mode calibration (self vs. teammate thresholds & phrasing).
5. Render grouped Markdown (no blended fake score) or structured JSON.

Exit codes:
  0  Clean pass (no blocking findings surfaced)
  2  One or more blocking findings surfaced (suitable for CI / pre-PR gate)
  1  CLI usage or unreadable input error
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
VALID_STATUSES = {"pass", "issues_found", "not_applicable"}
VALID_SEVERITIES = ("blocking", "suggestion", "nit")
SEVERITY_RANK = {"blocking": 3, "suggestion": 2, "nit": 1}
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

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

    if errors:
        return errors

    for str_field in ("id", "file", "title", "evidence", "recommended_action", "teammate_phrasing"):
        if not _is_non_empty_str(finding[str_field]):
            errors.append(f"'{str_field}' must be a non-empty string")

    if finding["severity"] not in VALID_SEVERITIES:
        errors.append(f"invalid severity '{finding['severity']}'")

    conf = finding["confidence"]
    if not _is_strict_number(conf) or not (0.0 <= float(conf) <= 1.0):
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
    if not isinstance(skill_name, str) or not SKILL_NAME_RE.match(skill_name):
        return (
            str(skill_name or "unknown"),
            [],
            [{"skill": str(skill_name or "unknown"), "reason": "schema_error", "detail": "invalid or missing skill_name"}],
        )

    if raw.get("schema_version") != SCHEMA_VERSION:
        return (
            skill_name,
            [],
            [{"skill": skill_name, "reason": "schema_error", "detail": f"expected schema_version '{SCHEMA_VERSION}'"}],
        )

    if raw.get("status") not in VALID_STATUSES:
        return (
            skill_name,
            [],
            [{"skill": skill_name, "reason": "schema_error", "detail": f"invalid status '{raw.get('status')}'"}],
        )

    findings = raw.get("findings")
    if not isinstance(findings, list):
        return (
            skill_name,
            [],
            [{"skill": skill_name, "reason": "schema_error", "detail": "'findings' must be a list"}],
        )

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


def ranges_overlap(a: list[int], b: list[int], tolerance: int = 0) -> bool:
    return a[0] <= b[1] + tolerance and b[0] <= a[1] + tolerance


def deduplicate_findings(findings: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Merge findings on the same file with overlapping line ranges.

    Returns (merged_findings, merged_count).
    """
    # Sort strongest first so primary title/action comes from highest-severity, highest-confidence item
    ordered = sorted(
        findings,
        key=lambda f: (
            -SEVERITY_RANK[f["severity"]],
            -f["confidence"],
            f["file"],
            f["line_range"][0],
        ),
    )

    merged: list[dict[str, Any]] = []
    duplicate_count = 0

    for item in ordered:
        matched_target: dict[str, Any] | None = None
        for existing in merged:
            if existing["file"] == item["file"] and ranges_overlap(
                existing["line_range"], item["line_range"]
            ):
                matched_target = existing
                break

        if matched_target is None:
            merged.append(dict(item))
            continue

        duplicate_count += 1
        # Expand line range to cover both citations
        matched_target["line_range"] = [
            min(matched_target["line_range"][0], item["line_range"][0]),
            max(matched_target["line_range"][1], item["line_range"][1]),
        ]
        if SEVERITY_RANK[item["severity"]] > SEVERITY_RANK[matched_target["severity"]]:
            matched_target["severity"] = item["severity"]
        matched_target["confidence"] = max(matched_target["confidence"], item["confidence"])

        for skill in item["skills"]:
            if skill not in matched_target["skills"]:
                matched_target["skills"].append(skill)

        if item["evidence"] not in matched_target["evidence"]:
            matched_target["evidence"] = f"{matched_target['evidence']} | Also noted: {item['evidence']}"

    return merged, duplicate_count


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

    skills_run: list[str] = []
    valid_findings: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []

    for raw_output in skill_outputs:
        skill_name, valid, rejected = validate_skill_output(raw_output)
        if skill_name != "unknown" and skill_name not in skills_run:
            skills_run.append(skill_name)
        quarantined.extend(rejected)
        valid_findings.extend(valid)

    grounded: list[dict[str, Any]] = []
    for item in valid_findings:
        if strict_grounding and not is_grounded_in_diff(item, changed_files, file_line_ranges):
            quarantined.append(
                {
                    "id": item["id"],
                    "skills": item["skills"],
                    "file": item["file"],
                    "line_range": item["line_range"],
                    "reason": "ungrounded_citation",
                    "detail": "cited file/line_range does not overlap any hunk in diff_scope",
                }
            )
            continue
        grounded.append(item)

    deduped, merged_duplicates = deduplicate_findings(grounded)
    surfaced, suppressed = apply_author_mode_gate(
        deduped, author_mode=author_mode, min_teammate_confidence=min_teammate_confidence
    )

    # Stable deterministic ordering: severity desc, file asc, line asc
    surfaced.sort(
        key=lambda f: (-SEVERITY_RANK[f["severity"]], f["file"], f["line_range"][0], f["id"])
    )

    blocking_count = sum(1 for f in surfaced if f["severity"] == "blocking")

    return {
        "schema_version": SCHEMA_VERSION,
        "author_mode": author_mode,
        "pr_title": review_input.get("pr_context", {}).get("title", ""),
        "deterministic_checks": review_input.get("deterministic_checks", {}),
        "skills_run": skills_run,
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


def render_markdown(report: dict[str, Any]) -> str:
    mode = report["author_mode"]
    counts = report["counts"]
    checks = report.get("deterministic_checks", {})

    lines: list[str] = []
    title_suffix = f": {report['pr_title']}" if report.get("pr_title") else ""
    lines.append(f"# PR Review ({mode} mode){title_suffix}")
    lines.append("")

    # Deterministic check status banner
    if checks.get("skipped"):
        lines.append("- **Deterministic Pre-Flight:** Skipped")
    elif checks.get("all_passed", True):
        lines.append(f"- **Deterministic Pre-Flight:** Passed ({len(checks.get('checks', []))} checks)")
    else:
        failed = [c["name"] for c in checks.get("checks", []) if not c.get("passed")]
        lines.append(f"- **Deterministic Pre-Flight:** FAILED ({', '.join(failed)})")

    lines.append(
        f"- **Skills Run:** {', '.join(report['skills_run']) if report['skills_run'] else 'none'}"
    )
    lines.append(
        f"- **Surfaced Findings:** {counts['blocking']} blocking, "
        f"{counts['suggestion']} suggestions, {counts['nit']} nits"
    )
    lines.append("")

    if not report["findings"]:
        lines.append("No grounded findings above threshold.")
        lines.append("")
    else:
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
        skill_outputs = load_skill_outputs(args.findings)
    except (OSError, json.JSONDecodeError) as exc:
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

    return 2 if report["counts"]["blocking"] > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
