#!/usr/bin/env python3
"""Human Gate #2 deterministic 1-screen audit brief and Attention Map renderer.

Zero external dependencies (Python 3.10+ stdlib only).
Exit codes: 0 ok, 2 stale or failed gates or missing notes, 1 CLI/IO error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from shared.briefs import (  # noqa: E402
    literal_text, markdown_code, markdown_text, observed_counts, render_commit, write_brief,
)
from shared.config import validate_ac_command  # noqa: E402
from shared.git_diff import is_source_file, regular_worktree_file  # noqa: E402
from shared.risk import detect_risk_surfaces  # noqa: E402
from shared.snapshot import check_index, slice_snapshot  # noqa: E402

SCHEMA_VERSION = "1.0"
SEVERITY_RANK = {"blocking": 3, "suggestion": 2, "nit": 1}
REQUIRED_NOTE_FIELDS = ("assumptions", "mental_model", "key_invariant")


def _format_loc(file_path: str, line_range: Any) -> str:
    if isinstance(line_range, list) and len(line_range) == 2:
        start, end = line_range
        return f"{file_path}:{start}" if start == end else f"{file_path}:{start}-{end}"
    return file_path


def _load_json(path: str | None, *, missing_ok: bool = False, expect_dict: bool = True) -> Any:
    if not path:
        return None
    p = Path(path)
    if missing_ok and not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    if expect_dict and not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def _file_line_count(repo: Path | None, rel_path: str) -> int:
    if repo is None or not regular_worktree_file(repo, rel_path):
        return 0
    try:
        return len((repo / rel_path).read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return 0


def _normalize_note(val: Any) -> str | None:
    if isinstance(val, str) and val.strip():
        return val.strip()
    if isinstance(val, list) and val and all(isinstance(x, str) and x.strip() for x in val):
        return " · ".join(x.strip() for x in val)
    return None


def validate_notes(notes: Any, tier: str) -> tuple[dict[str, str] | None, list[str]]:
    """Validate --notes payload: required & complete on standard tier; optional on small."""
    if notes is None:
        if tier == "standard":
            return None, [
                "standard-tier slice requires --notes JSON with non-empty "
                "assumptions, mental_model, and key_invariant"
            ]
        return None, []
    if not isinstance(notes, dict):
        return None, ["--notes JSON must be an object"]

    normalized = {k: v for k in REQUIRED_NOTE_FIELDS if (v := _normalize_note(notes.get(k)))}
    missing = [k for k in REQUIRED_NOTE_FIELDS if k not in normalized]
    if tier == "standard" and missing:
        return None, [f"standard-tier --notes missing or empty field(s): {', '.join(missing)}"]
    return (normalized or None), []


def _finding_items(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        findings,
        key=lambda f: (
            -SEVERITY_RANK.get(str(f.get("severity", "")), 0),
            -float(f.get("confidence", 0.0)),
            str(f.get("file", "")),
            int((f.get("line_range") or [0])[0]),
            str(f.get("id", "")),
        ),
    )
    return [
        {
            "priority": "finding", "file": str(f.get("file", "")),
            "location": _format_loc(str(f.get("file", "")), f.get("line_range")),
            "detail": f"[{f.get('severity', 'finding')}] {f.get('title', '')}".strip(),
        }
        for f in ordered
    ]


def _warning_items(soft_warnings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        soft_warnings,
        key=lambda w: (
            -(int(w.get("value", 0)) - int(w.get("limit", 0))),
            str(w.get("file", "")),
            int(w.get("line", 0)),
            str(w.get("type", "")),
        ),
    )
    return [
        {
            "priority": "complexity", "file": str(w.get("file", "")),
            "location": f"{w.get('file', '')}:{w['line']}" if w.get("line") else str(w.get("file", "")),
            "detail": str(w.get("detail") or w.get("type", "complexity warning")),
        }
        for w in ordered
    ]


def _risk_and_largest_items(
    changed_files: list[str], risk_surfaces: dict[str, list[str]], covered_files: set[str], repo: Path | None
) -> list[dict[str, Any]]:
    file_risks: dict[str, list[str]] = {}
    for category in sorted(risk_surfaces):
        for fp in sorted(risk_surfaces[category]):
            if fp not in covered_files:
                file_risks.setdefault(fp, []).append(category)

    items = [
        {"priority": "risk_surface", "file": fp, "location": fp, "detail": f"High-risk surface ({', '.join(file_risks[fp])})"}
        for fp in sorted(file_risks, key=lambda p: (file_risks[p][0], p))
    ]
    seen = covered_files | set(file_risks)
    uncovered = [p for p in changed_files if is_source_file(p) and p not in seen]
    if uncovered:
        counts = {p: _file_line_count(repo, p) for p in uncovered}
        top = sorted(uncovered, key=lambda p: (-counts[p], p))[0]
        items.append({
            "priority": "largest_source_file", "file": top, "location": top,
            "detail": f"Largest changed source file ({counts[top]} lines)" if counts[top] else "Largest changed source file",
        })
    return items


def _build_attention_map(
    changed_files: list[str], soft_warnings: list[dict[str, Any]], findings: list[dict[str, Any]],
    risk_surfaces: dict[str, list[str]], *, repo: Path | None, max_attention: int,
) -> list[dict[str, Any]]:
    cap = max(0, max_attention)
    if cap == 0:
        return []
    items = _finding_items(findings) + _warning_items(soft_warnings)
    covered = {item["file"] for item in items}
    items.extend(_risk_and_largest_items(changed_files, risk_surfaces, covered, repo))
    return items[:cap]


def _build_proof_rows(
    spec: dict[str, Any], verification: dict[str, Any], ac_ids: list[str],
) -> list[dict[str, Any]]:
    """Pair each promise with the matching result. Do not infer observations from logs."""
    criteria = {ac["id"]: ac for ac in spec["acceptance_criteria"]}
    results = verification.get("results")
    if not isinstance(results, list) or not all(
        isinstance(row, dict) and isinstance(row.get("ac_id"), str) for row in results
    ):
        raise ValueError("Missing verification results. Rerun verification.")
    by_id = {row["ac_id"]: row for row in results}
    if not ac_ids or len(by_id) != len(results) or len(ac_ids) != len(results) or set(ac_ids) != set(by_id):
        raise ValueError("Verification must cover each slice criterion exactly once.")
    rows = []
    for aid in ac_ids:
        ac, result = criteria.get(aid), by_id[aid]
        if (not ac or result.get("status") != "PASS" or result.get("statement") != ac["statement"]
                or result.get("verification_type") != ac["verification_type"]
                or not isinstance(result.get("proof"), str) or not result["proof"].strip()):
            raise ValueError(f"Verification does not confirm the current {aid}. Rerun verification.")
        row = {
            "ac_id": aid, "kind": ac["kind"], "statement": ac["statement"],
            "status": result["status"], "verification_type": ac["verification_type"],
            "detail": result["proof"],
        }
        if ac["verification_type"] == "command":
            validate_ac_command(ac)
            command = ac["verify_command"].strip()
            if (type(result.get("exit_code")) is not int or result["exit_code"] != 0
                    or result.get("command") != command):
                raise ValueError(f"Inconsistent command result for {aid}. Rerun verification.")
            row["command"] = command
            if ac["verify_command"] != command:
                row["proposed_command"] = ac["verify_command"]
            row["detail"] = "Exit 0"
            if pattern := ac.get("expected_stdout_regex"):
                row["expected_stdout_regex"] = pattern
                row["detail"] += " and output matched"
        elif "expected_runtime_value" in ac:
            if result.get("observed_value") != ac["expected_runtime_value"]:
                raise ValueError(f"Missing or mismatched observation for {aid}. Rerun verification.")
            row["observed_value"] = result["observed_value"]
            row["detail"] = "Observed value matched the spec."
        rows.append(row)
    return rows


def _review_context(review: dict[str, Any]) -> tuple[str, list[str]]:
    """Keep skipped checks and exclusions distinct from successful checks, including legacy reports."""
    if (review.get("author_mode", "self") != "self" or review.get("suppressed")
            or review.get("counts", {}).get("suppressed", 0) != 0):
        raise ValueError("Commit approval requires an unfiltered review. Rerun with --mode self.")
    checks = review.get("deterministic_checks", {})
    if not isinstance(checks, dict) or not isinstance(checks.get("checks", []), list):
        raise ValueError("Invalid check summary. Rerun the review.")
    results = checks.get("checks", [])
    if checks.get("all_passed") is False or any(
        not isinstance(c, dict) or c.get("passed") is not True for c in results
    ):
        raise ValueError("Project checks failed. Fix them and rerun the review.")
    status = "No project checks reported during review."
    if checks.get("skipped"):
        status = "Project checks skipped during review."
    elif results and checks.get("all_passed") is True:
        status = f"Project checks passed during review ({len(results)})."
    if "coverage" not in review:
        return status, []
    coverage = review["coverage"]
    if not isinstance(coverage, list) or not coverage:
        raise ValueError("Missing review coverage. Check the scope and rerun the review.")
    seen, excluded = set(), []
    for row in coverage:
        if not isinstance(row, dict) or row.get("status") not in ("pass", "issues_found", "not_applicable"):
            raise ValueError("Review coverage incomplete. Rerun synthesis.")
        name = row.get("skill_name")
        if not isinstance(name, str) or not name or name in seen:
            raise ValueError("Invalid or duplicate review coverage. Rerun synthesis.")
        seen.add(name)
        if row["status"] == "not_applicable":
            if not isinstance(row.get("summary"), str) or not row["summary"].strip():
                raise ValueError("Missing reason for an excluded review. Rerun synthesis.")
            excluded.append(f'{name} — {row["summary"]}')
    run = review.get("skills_run")
    if "skills_run" in review and (not isinstance(run, list) or not all(isinstance(s, str) for s in run)
                                   or sorted(seen) != sorted(run)):
        raise ValueError("Review coverage does not match the requested reviews. Rerun synthesis.")
    return status, excluded


def _check_matching_report(name: str, report: dict[str, Any], slug: str, slice_id: str) -> None:
    if report.get("slug") and report["slug"] != slug:
        raise ValueError(f"{name} slug '{report['slug']}' does not match spec slug '{slug}'")
    if report.get("slice_id") and report["slice_id"] != slice_id:
        raise ValueError(f"{name} slice_id '{report['slice_id']}' does not match '{slice_id}'")


def build_audit_brief(
    spec: dict[str, Any], slice_id: str, slice_guard: dict[str, Any], verification: dict[str, Any],
    review: dict[str, Any] | None = None, *, notes: dict[str, str] | None = None,
    repo: Path | None = None, max_attention: int = 3,
) -> dict[str, Any]:
    """Assemble the structured Human Gate #2 audit brief."""
    slices = [sl for sl in spec.get("slices", []) if sl.get("id") == slice_id]
    if not slices:
        raise ValueError(f"Unknown slice id '{slice_id}'")
    sl, slug = slices[0], str(spec.get("slug", ""))
    _check_matching_report("slice_guard", slice_guard, slug, slice_id)
    _check_matching_report("verification", verification, slug, slice_id)
    changed_files = list(slice_guard.get("changed_files", []))
    risk_surfaces = detect_risk_surfaces(changed_files)
    proof_rows = _build_proof_rows(spec, verification, sl["ac_ids"])
    review_checks, exclusions = _review_context(review or {})
    counts, limits = (review or {}).get("counts", {}), slice_guard.get("limits", {})
    return {
        "schema_version": SCHEMA_VERSION, "slug": slug, "tier": str(spec.get("tier") or "standard"),
        "slice_id": slice_id, "slice_title": sl.get("title", ""),
        "spec_title": spec["title"], "problem": spec["scope"]["problem"],
        "gates": {
            "guard_passed": bool(slice_guard.get("passed", False)),
            "diff_lines": int(slice_guard.get("total_diff_lines", 0)),
            "max_diff_lines": int(limits.get("max_diff_lines", sl.get("max_diff_lines", 500))),
            "files_changed": len(changed_files),
            "max_files": int(limits.get("max_files", sl.get("max_files", 8))),
            "soft_warnings": len(slice_guard.get("soft_warnings", [])),
            "ac_passed": sum(1 for r in proof_rows if r["status"] == "PASS"),
            "ac_total": len(proof_rows),
            "ac_all_passed": bool(verification.get("all_passed", False)),
            "review_provided": review is not None,
            "review_counts": {k: int(counts.get(k, 0)) for k in ("blocking", "suggestion", "nit")},
            "risk_surfaces": sorted(risk_surfaces),
        },
        "behavioral_proof": proof_rows,
        "changed_files": changed_files,
        "non_goals": spec["scope"]["non_goals"],
        "review_exclusions": exclusions,
        "review_checks": review_checks,
        "attention_map": _build_attention_map(
            changed_files, list(slice_guard.get("soft_warnings", [])), list((review or {}).get("findings", [])),
            risk_surfaces, repo=repo, max_attention=max_attention,
        ),
        "notes": notes,
    }


def _render_gate_strip(g: dict[str, Any]) -> str:
    counts = g["review_counts"]
    facts = [
        f"{g['ac_passed']}/{g['ac_total']} criteria passed",
        f"{counts['blocking']} blockers",
        f"{g['files_changed']} file" + ("s" if g['files_changed'] != 1 else ""),
        f"{g['diff_lines']} diff lines",
    ]
    for number, label in ((counts["suggestion"], "suggestion"), (counts["nit"], "nit"),
                          (g["soft_warnings"], "complexity warning")):
        if number:
            facts.append(f"{number} {label}" + ("s" if number != 1 else ""))
    return "**Checks** · " + " · ".join(facts)


def render_markdown(brief: dict[str, Any]) -> str:
    """Summarize the evidence already validated for this one slice."""
    notes = brief.get("notes") or {}
    title = brief["slice_title"] if notes.get("mental_model") else brief["spec_title"]
    gates = brief["gates"]
    lines = [
        "## Gate #2 · Commit approval", "",
        f"**{markdown_text(title)}** · {markdown_code(brief['slice_id'])}", "",
        markdown_text(notes.get("mental_model") or brief["problem"]), "",
        "| ID | Agreed behavior | Evidence |", "|---|---|---|",
    ]
    commands: dict[tuple[str, str | None], list[str]] = {}
    for row in brief["behavioral_proof"]:
        value = row.get("observed_value", row["detail"])
        if counts := observed_counts(row.get("observed_value", "")):
            value = "Counts · " + " · ".join(f"{literal_text(label)} {number}" for label, number in counts)
        elif "observed_value" in row:
            value = "Value · " + literal_text(value)
        if row.get("command"):
            key = (row.get("proposed_command", row["command"]), row.get("expected_stdout_regex"))
            commands.setdefault(key, []).append(row["ac_id"])
        method = {"runtime_evidence": "Runtime", "command": "Command", "manual": "Manual"}[row["verification_type"]]
        lines.append(f"| {markdown_code(row['ac_id'])} | {markdown_text(row['statement'])} | "
                     f"{method} · {markdown_text(value)} |")
    lines.append("")
    for (command, pattern), ids in commands.items():
        requirement = " · Output must match " + markdown_code(pattern) if pattern else ""
        lines.append(f"- {', '.join(ids)} · {markdown_code(command)}{requirement}")
    if commands:
        lines.append("")
    lines += [_render_gate_strip(gates), "", brief["review_checks"], ""]
    if notes.get("key_invariant"):
        lines += ["**Invariant** · " + markdown_text(notes["key_invariant"]), ""]
    if notes.get("assumptions"):
        lines += ["**Limits** · " + markdown_text(notes["assumptions"]), ""]
    if brief["non_goals"]:
        lines += ["**Outside scope** · " + " · ".join(map(markdown_text, brief["non_goals"])), ""]
    if gates["risk_surfaces"]:
        lines += ["**Sensitive paths** · " + ", ".join(k.replace("_", " ") for k in gates["risk_surfaces"]), ""]
    for reason in brief["review_exclusions"]:
        lines += ["**Review did not apply** · " + markdown_text(reason), ""]
    if brief["attention_map"]:
        lines += ["**Where to look**", ""]
        for item in brief["attention_map"]:
            lines.append(f"- {markdown_code(item['location'])} · {markdown_text(item['detail'])}")
        lines.append("")
    if brief.get("commit_message"):
        lines += ["**Proposed commit** · " + markdown_text(brief["commit_message"]), "",
                  "**Do you approve committing this slice with that message?**", ""]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Render a 1-screen Human Gate #2 audit brief and Attention Map.")
    parser.add_argument("--spec", required=True, help="Path to feature spec.json")
    parser.add_argument("--slice", required=True, help="Active slice ID (e.g. SLICE-2)")
    parser.add_argument("--slice-guard", required=True, help="Path to slice_guard.py JSON report")
    parser.add_argument("--verification", required=True, help="Path to verify_gate.py JSON report")
    parser.add_argument("--review", required=True, help="Path to the complete synthesize.py JSON report")
    parser.add_argument("--check-index", action="store_true",
                        help="Before committing, also verify the staged paths and contents")
    parser.add_argument("--notes", help="Path to JSON with assumptions, mental_model, key_invariant")
    parser.add_argument("--repo", default=".", help="Target repository path (default: .)")
    parser.add_argument("--max-attention", type=int, default=3, help="Max Attention Map items (default: 3)")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--brief-out", metavar="FILE.html", help="Write a local commit brief to a new HTML file")
    parser.add_argument("--commit-message", help="Include the proposed commit message without committing")
    parser.add_argument("--out", type=Path, help="Optional new file for the rendered Markdown or JSON brief")
    return parser


def _emit_gate_failure(fmt: str, errors: list[str]) -> None:
    if fmt == "json":
        sys.stdout.write(json.dumps({"passed": False, "errors": errors}, indent=2) + "\n")
    else:
        sys.stderr.write(f"audit_brief gate failed: {'; '.join(errors)}\n")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.check_index and args.brief_out:
        parser.error("--brief-out is for the initial approval brief only")
    try:
        spec, slice_guard, verification = _load_json(args.spec), _load_json(args.slice_guard), _load_json(args.verification)
        review = _load_json(args.review)
        raw_notes = _load_json(args.notes, missing_ok=True, expect_dict=False)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"audit_brief error: {exc}", file=sys.stderr)
        return 1

    if not review or review.get("complete") is not True or review.get("review_errors"):
        _emit_gate_failure(args.format, ["Review incomplete or missing completion status. Re-run synthesis."])
        return 2

    reports = {"guard": slice_guard, "verification": verification, "review": review}
    try:
        current = slice_snapshot(Path(args.repo).resolve(), spec, args.slice)
    except (OSError, ValueError) as exc:
        print(f"audit_brief error: {exc}", file=sys.stderr)
        return 1
    stale = [name for name, report in reports.items() if report.get("snapshot") != current]
    if stale:
        _emit_gate_failure(args.format, [
            f"Missing or stale snapshot in {', '.join(stale)}. Rerun guard, verification and review."
        ])
        return 2
    if slice_guard.get("passed") is not True or verification.get("all_passed") is not True:
        _emit_gate_failure(args.format, ["Guard and verification must both pass before approval."])
        return 2
    findings = review.get("findings", [])
    if (not isinstance(review.get("counts"), dict) or review["counts"].get("blocking") != 0
            or not isinstance(findings, list)
            or any(not isinstance(f, dict) or f.get("severity") == "blocking" for f in findings)):
        _emit_gate_failure(args.format, ["Review must report zero blockers before approval."])
        return 2

    if args.check_index:
        try:
            problems = check_index(Path(args.repo).resolve(), slice_guard.get("changed_files", []))
        except (ValueError, OSError) as exc:
            print(f"audit_brief error: {exc}", file=sys.stderr)
            return 1
        if problems:
            _emit_gate_failure(args.format, problems)
            return 2

    notes, note_errors = validate_notes(raw_notes, str(spec.get("tier") or "standard"))
    if note_errors:
        _emit_gate_failure(args.format, note_errors)
        return 2

    try:
        brief = build_audit_brief(
            spec, args.slice, slice_guard, verification, review,
            notes=notes, repo=Path(args.repo).resolve(), max_attention=args.max_attention,
        )
    except ValueError as exc:
        _emit_gate_failure(args.format, [str(exc)])
        return 2

    if args.commit_message:
        brief["commit_message"] = args.commit_message
    if raw_notes and isinstance(raw_notes.get("assumptions"), list) and (notes or {}).get("assumptions"):
        brief["assumption_items"] = [item.strip() for item in raw_notes["assumptions"]]
    if args.out and (args.out.exists() or args.out.is_symlink()):
        print("audit_brief error: Choose an unused filename for --out", file=sys.stderr)
        return 1
    inputs = [args.spec, args.slice_guard, args.verification, args.review, args.notes]
    if args.brief_out:
        try:
            write_brief(args.brief_out, render_commit(brief, review), args.repo,
                        reserved=[*inputs, args.out])
        except (OSError, ValueError) as exc:
            print(f"audit_brief error: {exc}", file=sys.stderr)
            return 1

    if args.format == "json":
        rendered = json.dumps(brief, indent=2) + "\n"
    elif args.check_index:
        rendered = "Staged files match the reviewed changes.\n"
    else:
        rendered = render_markdown(brief)
    if args.out:
        try:
            write_brief(args.out, rendered, args.repo, reserved=[*inputs, args.brief_out], html=False)
        except (OSError, ValueError) as exc:
            print(f"audit_brief error: {exc}", file=sys.stderr)
            return 1
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
