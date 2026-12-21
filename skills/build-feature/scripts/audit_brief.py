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
from shared.git_diff import is_source_file, regular_worktree_file  # noqa: E402
from shared.risk import detect_risk_surfaces  # noqa: E402
from shared.snapshot import check_index, slice_snapshot  # noqa: E402

SCHEMA_VERSION = "1.0"
SEVERITY_RANK = {"blocking": 3, "suggestion": 2, "nit": 1}
REQUIRED_NOTE_FIELDS = ("assumptions", "mental_model", "key_invariant")


def _clean_cell(text: Any, limit: int = 110) -> str:
    single = " ".join(str(text or "").split()).replace("|", "\\|")
    return single if len(single) <= limit else single[: limit - 1].rstrip() + "…"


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
        return "; ".join(x.strip() for x in val)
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


def _build_proof_rows(spec: dict[str, Any], verification: dict[str, Any]) -> list[dict[str, Any]]:
    ac_kinds = {ac["id"]: ac.get("kind", "") for ac in spec.get("acceptance_criteria", []) if "id" in ac}
    return [
        {
            "ac_id": r.get("ac_id", ""),
            "kind": ac_kinds.get(r.get("ac_id", ""), ""),
            "status": r.get("status", "FAIL"),
            "verification_type": r.get("verification_type", ""),
            "detail": r.get("detail") or r.get("proof") or "",
        }
        for r in verification.get("results", [])
    ]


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
    proof_rows = _build_proof_rows(spec, verification)
    counts, limits = (review or {}).get("counts", {}), slice_guard.get("limits", {})
    return {
        "schema_version": SCHEMA_VERSION, "slug": slug, "tier": str(spec.get("tier") or "standard"),
        "slice_id": slice_id, "slice_title": sl.get("title", ""),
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
        "attention_map": _build_attention_map(
            changed_files, list(slice_guard.get("soft_warnings", [])), list((review or {}).get("findings", [])),
            risk_surfaces, repo=repo, max_attention=max_attention,
        ),
        "notes": notes,
    }


def _render_gate_strip(g: dict[str, Any]) -> str:
    warn = f", {g['soft_warnings']} warn" if g["soft_warnings"] else ""
    rc = g["review_counts"]
    rev = f"{rc['blocking']} blocking, {rc['suggestion']} suggestion, {rc['nit']} nit" if g["review_provided"] else "N/A"
    risk = ", ".join(g["risk_surfaces"]) if g["risk_surfaces"] else "none"
    return (
        f"**Gates:** Guard {'PASS' if g['guard_passed'] else 'FAIL'} "
        f"({g['diff_lines']}/{g['max_diff_lines']} lines, {g['files_changed']}/{g['max_files']} files{warn}) | "
        f"AC {g['ac_passed']}/{g['ac_total']} {'PASS' if g['ac_all_passed'] else 'FAIL'} | "
        f"Review {rev} | Risk: {risk}"
    )


def render_markdown(brief: dict[str, Any]) -> str:
    lines = [
        f"# Audit Brief: `{brief['slug']}` / `{brief['slice_id']}` ({brief['tier']})",
        f"**Slice:** {brief['slice_title']}",
        _render_gate_strip(brief["gates"]),
        "",
        "## Behavioral Proof",
        "| AC | Kind | Status | Type | Proof |",
        "|---|---|---|---|---|",
    ]
    lines.extend(
        f"| `{r['ac_id']}` | `{r['kind']}` | **{r['status']}** | `{r['verification_type']}` | {_clean_cell(r['detail'])} |"
        for r in brief["behavioral_proof"]
    )
    lines.extend(["", "## Attention Map"])
    attn = brief["attention_map"]
    lines.extend(
        [f"{i}. `{it['location']}` (`{it['priority']}`) — {_clean_cell(it['detail'], 140)}" for i, it in enumerate(attn, 1)]
        or ["- No hotspots flagged."]
    )
    if brief.get("notes"):
        notes = brief["notes"]
        lines.extend(["", "## Mental-Model Notes"])
        for label, key in (("Mental Model", "mental_model"), ("Key Invariant", "key_invariant"), ("Assumptions", "assumptions")):
            if notes.get(key):
                lines.append(f"- **{label}:** {_clean_cell(notes[key], 220)}")
    lines.append("")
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
    parser.add_argument("--out", help="Optional path to save rendered brief")
    return parser


def _emit_gate_failure(fmt: str, errors: list[str]) -> None:
    if fmt == "json":
        sys.stdout.write(json.dumps({"passed": False, "errors": errors}, indent=2) + "\n")
    else:
        sys.stderr.write(f"audit_brief gate failed: {'; '.join(errors)}\n")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        spec, slice_guard, verification = _load_json(args.spec), _load_json(args.slice_guard), _load_json(args.verification)
        review = _load_json(args.review)
        raw_notes = _load_json(args.notes, missing_ok=True, expect_dict=False)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"audit_brief error: {exc}", file=sys.stderr)
        return 1

    if not review or review.get("complete") is not True:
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
    if not isinstance(review.get("counts"), dict) or review["counts"].get("blocking") != 0:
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
        print(f"audit_brief error: {exc}", file=sys.stderr)
        return 1

    rendered = json.dumps(brief, indent=2) + "\n" if args.format == "json" else render_markdown(brief)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
