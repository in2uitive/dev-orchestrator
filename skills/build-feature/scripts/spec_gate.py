#!/usr/bin/env python3
"""Validate specs, track explicit approval across sessions, and export PR context.

Zero external dependencies (Python 3.10+ stdlib only).

Exit codes:
  0  Spec is valid (and baseline/state check succeeded if requested)
  2  Spec, baseline or approval violation (report printed to stdout)
  1  CLI usage or unreadable input error
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# Import shared high-risk surface detector (single source of truth)
REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from shared.config import validate_ac_command  # noqa: E402
from shared.briefs import markdown_code, markdown_text, render_spec, write_brief  # noqa: E402
from shared.git_diff import is_repo_relative_path, is_test_scope  # noqa: E402
from shared.progress import replace_state  # noqa: E402
from shared.risk import detect_risk_surfaces  # noqa: E402

SCHEMA_VERSION = "1.0"
SMALL_TIER_MAX_ACS = 4
SMALL_TIER_MAX_DIFF_LINES = 500
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
AC_ID_RE = re.compile(r"^AC-[0-9]+$")
SLICE_ID_RE = re.compile(r"^SLICE-[0-9]+$")
VALID_TIERS = {"small", "standard"}
VALID_AC_KINDS = {"happy_path", "edge_case", "invariant"}
VALID_VERIFICATION_TYPES = {"command", "runtime_evidence", "manual"}

VAGUE_PHRASES_RE = re.compile(
    r"^(works?\s+(well|properly|correctly|as\s+expected)|is\s+fast|looks?\s+good|clean\s+code)\.?$",
    re.IGNORECASE,
)

PASSIVE_LAYER_RE = re.compile(
    r"(^|/)(models?|types?|schemas?|migrations?)(/|$)|\.d\.ts$",
    re.IGNORECASE,
)


def _is_non_empty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _has_verifiable_ac(first_ac_ids: list[Any], ac_by_id: dict[str, dict[str, Any]]) -> bool:
    for aid in first_ac_ids:
        if isinstance(aid, str):
            vtype = ac_by_id.get(aid, {}).get("verification_type")
            if vtype in ("command", "runtime_evidence"):
                return True
    return False


def _is_passive_layer_only(paths: Any) -> bool:
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return False
    production = [p for p in paths if not is_test_scope(p)]
    return bool(production) and all(PASSIVE_LAYER_RE.search(p) for p in production)


def _check_tracer_bullet_slice1(
    acs: Any, slices: Any
) -> tuple[list[str], list[str]]:
    """Verify SLICE-1 is a verifiable vertical tracer bullet, not a passive layer-only slice."""
    if not (isinstance(acs, list) and isinstance(slices, list) and slices and isinstance(slices[0], dict)):
        return [], []
    ac_by_id = {
        ac["id"]: ac
        for ac in acs
        if isinstance(ac, dict) and isinstance(ac.get("id"), str)
    }
    first_slice = slices[0]
    slice_label = first_slice.get("id", "SLICE-1")
    first_ac_ids = first_slice.get("ac_ids")
    errors: list[str] = []
    warnings: list[str] = []

    if isinstance(first_ac_ids, list) and first_ac_ids and not _has_verifiable_ac(first_ac_ids, ac_by_id):
        errors.append(
            f"{slice_label} must be a verifiable vertical tracer bullet "
            "with at least one 'command' or 'runtime_evidence' AC"
        )
    if _is_passive_layer_only(first_slice.get("allowed_paths")):
        warnings.append(
            f"{slice_label} allowed_paths only touch passive layers "
            "(models/types/schemas/migrations); prefer a thin end-to-end vertical tracer bullet."
        )
    return errors, warnings


def validate_spec_with_warnings(spec: Any) -> tuple[list[str], list[str]]:
    """Return (hard_errors, soft_warnings) for spec.json."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(spec, dict):
        return ["spec must be a JSON object"], warnings

    if spec.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be '{SCHEMA_VERSION}'")

    slug = spec.get("slug")
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        errors.append("slug must match ^[a-z0-9][a-z0-9-]*$")

    tier = spec.get("tier")
    if not isinstance(tier, str) or tier not in VALID_TIERS:
        errors.append(f"tier must be one of {sorted(VALID_TIERS)}")

    if not _is_non_empty_str(spec.get("title")):
        errors.append("title must be a non-empty string")

    # Validate scope section
    scope = spec.get("scope")
    if not isinstance(scope, dict):
        errors.append("scope must be an object")
    else:
        for field in ("problem", "simplest_viable_approach"):
            if not _is_non_empty_str(scope.get(field)):
                errors.append(f"scope.{field} must be a non-empty string")
        for list_field in ("non_goals", "seams"):
            items = scope.get(list_field)
            if not isinstance(items, list) or not items or not all(_is_non_empty_str(x) for x in items):
                errors.append(f"scope.{list_field} must be a non-empty list of strings")

    # Validate acceptance criteria
    acs = spec.get("acceptance_criteria")
    ac_ids: set[str] = set()
    has_non_happy = False
    if not isinstance(acs, list) or not acs:
        errors.append("acceptance_criteria must be a non-empty list")
    else:
        for idx, ac in enumerate(acs):
            prefix = f"acceptance_criteria[{idx}]"
            if not isinstance(ac, dict):
                errors.append(f"{prefix} must be an object")
                continue
            ac_id = ac.get("id")
            if not isinstance(ac_id, str) or not AC_ID_RE.fullmatch(ac_id):
                errors.append(f"{prefix}.id must match ^AC-[0-9]+$")
            elif ac_id in ac_ids:
                errors.append(f"duplicate acceptance criterion id '{ac_id}'")
            else:
                ac_ids.add(ac_id)

            stmt = ac.get("statement")
            if not _is_non_empty_str(stmt) or len(stmt.strip()) < 12:
                errors.append(f"{prefix}.statement must be a concrete observable statement (>= 12 chars)")
            elif VAGUE_PHRASES_RE.match(stmt.strip()):
                errors.append(f"{prefix}.statement is too vague ('{stmt.strip()}')")

            kind = ac.get("kind")
            if not isinstance(kind, str) or kind not in VALID_AC_KINDS:
                errors.append(f"{prefix}.kind must be one of {sorted(VALID_AC_KINDS)}")
            elif kind in ("edge_case", "invariant"):
                has_non_happy = True

            vtype = ac.get("verification_type")
            if "expected_runtime_value" in ac and (
                vtype != "runtime_evidence" or not _is_non_empty_str(ac["expected_runtime_value"])
            ):
                errors.append(f"{prefix}.expected_runtime_value requires a non-empty string on a runtime_evidence AC")
            if not isinstance(vtype, str) or vtype not in VALID_VERIFICATION_TYPES:
                errors.append(
                    f"{prefix}.verification_type must be one of {sorted(VALID_VERIFICATION_TYPES)}"
                )
            elif vtype == "command":
                try:
                    validate_ac_command(ac)
                except ValueError as exc:
                    errors.append(f"{prefix} ({ac_id}) {exc}")
            else:
                if not _is_non_empty_str(ac.get("evidence_prompt")):
                    errors.append(
                        f"{prefix} ({ac_id}) with verification_type '{vtype}' requires non-empty 'evidence_prompt'"
                    )

        if tier == "standard" and not has_non_happy:
            errors.append(
                "standard tier requires at least one 'edge_case' or 'invariant' acceptance criterion"
            )

    # Validate slices and 100% AC coverage
    slices = spec.get("slices")
    covered_acs: set[str] = set()
    slice_ids: set[str] = set()
    if not isinstance(slices, list) or not slices:
        errors.append("slices must be a non-empty list")
    else:
        if tier == "small" and len(slices) != 1:
            errors.append("small tier must contain exactly 1 slice (use tier 'standard' for multi-slice features)")
        for idx, sl in enumerate(slices):
            prefix = f"slices[{idx}]"
            if not isinstance(sl, dict):
                errors.append(f"{prefix} must be an object")
                continue
            sid = sl.get("id")
            if not isinstance(sid, str) or not SLICE_ID_RE.fullmatch(sid):
                errors.append(f"{prefix}.id must match ^SLICE-[0-9]+$")
            elif sid in slice_ids:
                errors.append(f"duplicate slice id '{sid}'")
            else:
                slice_ids.add(sid)

            if not _is_non_empty_str(sl.get("title")):
                errors.append(f"{prefix}.title must be a non-empty string")

            sl_acs = sl.get("ac_ids")
            if not isinstance(sl_acs, list) or not sl_acs:
                errors.append(f"{prefix}.ac_ids must be a non-empty list")
            else:
                seen = set()
                for ref in sl_acs:
                    if not isinstance(ref, str) or ref not in ac_ids:
                        errors.append(f"{prefix}.ac_ids references unknown AC '{ref}'")
                    elif ref in seen:
                        errors.append(f"{prefix}.ac_ids contains duplicate '{ref}'")
                    else:
                        seen.add(ref)
                        covered_acs.add(ref)

            allowed = sl.get("allowed_paths")
            if not isinstance(allowed, list) or not allowed or not all(is_repo_relative_path(p) for p in allowed):
                errors.append(f"{prefix}.allowed_paths must list repo-relative files or directory prefixes below the root")

            max_lines = sl.get("max_diff_lines", 500)
            if not _is_strict_int(max_lines) or max_lines < 20 or max_lines > 1000:
                errors.append(f"{prefix}.max_diff_lines must be an integer between 20 and 1000")

            max_files = sl.get("max_files", 8)
            if not _is_strict_int(max_files) or max_files < 1 or max_files > 25:
                errors.append(f"{prefix}.max_files must be an integer between 1 and 25")

    uncovered = sorted(ac_ids - covered_acs)
    if uncovered:
        errors.append(f"unmapped acceptance criteria not covered by any slice: {', '.join(uncovered)}")

    # Deterministic anti-shortcut guard: reject 'small' tier when objective signals require 'standard'
    if tier == "small" and isinstance(acs, list) and isinstance(slices, list):
        escalation_reasons: list[str] = []
        if len(acs) > SMALL_TIER_MAX_ACS:
            escalation_reasons.append(f"{len(acs)} ACs (> {SMALL_TIER_MAX_ACS})")
        all_allowed: list[str] = []
        for sl in slices:
            if not isinstance(sl, dict):
                continue
            max_lines = sl.get("max_diff_lines", 500)
            if _is_strict_int(max_lines) and max_lines > SMALL_TIER_MAX_DIFF_LINES:
                escalation_reasons.append(
                    f"slice {sl.get('id')} max_diff_lines={max_lines} (> {SMALL_TIER_MAX_DIFF_LINES})"
                )
            allowed = sl.get("allowed_paths")
            if isinstance(allowed, list):
                all_allowed.extend(str(p) for p in allowed if isinstance(p, str))
        risk_surfaces = detect_risk_surfaces(all_allowed)
        if risk_surfaces:
            escalation_reasons.append(
                f"high-risk paths touched ({', '.join(sorted(risk_surfaces))})"
            )
        if escalation_reasons:
            errors.append(
                "tier 'small' rejected; escalate to tier 'standard' because: "
                + "; ".join(escalation_reasons)
            )

    tb_errors, tb_warnings = _check_tracer_bullet_slice1(acs, slices)
    errors.extend(tb_errors)
    warnings.extend(tb_warnings)

    return errors, warnings


def validate_spec(spec: Any) -> list[str]:
    """Return a list of deterministic validation errors for spec.json."""
    errors, _ = validate_spec_with_warnings(spec)
    return errors


def check_git_baseline(repo: Path, *, allow_dirty: bool = False) -> tuple[dict[str, Any], list[str]]:
    """Inspect current git branch, HEAD SHA, cleanliness, and .harness gitignore status."""
    errors: list[str] = []

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )

    branch_proc = _git("rev-parse", "--abbrev-ref", "HEAD")
    sha_proc = _git("rev-parse", "HEAD")
    if branch_proc.returncode != 0 or sha_proc.returncode != 0:
        return {}, ["target repo must be an initialized git repository with at least one commit"]

    branch = branch_proc.stdout.strip()
    baseline_sha = sha_proc.stdout.strip()

    status_proc = _git("status", "--porcelain")
    dirty_lines = [
        line
        for line in status_proc.stdout.splitlines()
        if line.strip() and not line[3:].strip().startswith(".harness/")
    ]
    is_clean = len(dirty_lines) == 0
    if not is_clean and not allow_dirty:
        errors.append(
            f"working tree is not clean ({len(dirty_lines)} uncommitted change(s)); "
            "commit/stash first or pass --allow-dirty"
        )

    ignore_proc = _git("check-ignore", "-q", ".harness/features")
    harness_gitignored = ignore_proc.returncode == 0

    return (
        {
            "branch": branch,
            "baseline_sha": baseline_sha,
            "working_tree_clean": is_clean,
            "harness_gitignored": harness_gitignored,
        },
        errors,
    )


def export_pr_context(spec: dict[str, Any], slice_id: str | None = None) -> dict[str, Any]:
    """Export {title, description, acceptance_criteria} formatted for preflight.py --pr-context-file."""
    ac_map = {ac["id"]: ac for ac in spec["acceptance_criteria"]}
    if slice_id:
        matching = [sl for sl in spec["slices"] if sl["id"] == slice_id]
        if not matching:
            raise ValueError(f"Unknown slice id '{slice_id}'")
        sl = matching[0]
        title = f"{spec['title']} ({sl['id']}: {sl['title']})"
        ac_list = [f"{aid}: {ac_map[aid]['statement']}" for aid in sl["ac_ids"]]
    else:
        title = spec["title"]
        ac_list = [f"{ac['id']}: {ac['statement']}" for ac in spec["acceptance_criteria"]]

    scope = spec["scope"]
    non_goals = "; ".join(scope["non_goals"])
    description = (
        f"Problem: {scope['problem']}\n"
        f"Approach: {scope['simplest_viable_approach']}\n"
        f"Non-goals: {non_goals}"
    )
    return {
        "title": title,
        "description": description,
        "acceptance_criteria": ac_list,
    }


def build_initial_state(spec: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "slug": spec["slug"],
        "tier": spec["tier"],
        "branch": baseline["branch"],
        "baseline_sha": baseline["baseline_sha"],
        "approved_spec_sha256": None,
        "current_slice_id": spec["slices"][0]["id"],
        "slices": [
            {
                "id": sl["id"],
                "status": "in_progress" if idx == 0 else "pending",
                "retries": 0,
                "commit_sha": None,
                "last_failure": None,
            }
            for idx, sl in enumerate(spec["slices"])
        ],
    }


def approval_errors(
    state: Any, spec: dict[str, Any], digest: str, confirmed_digest: str | None
) -> list[str]:
    """A slice's progress never implies approval, including in legacy state."""
    if not isinstance(state, dict) or state.get("slug") != spec["slug"]:
        return ["state does not match this feature"]
    if state.get("schema_version") != SCHEMA_VERSION or "current_slice_id" not in state:
        return ["invalid or unsupported feature state"]
    slices = state.get("slices")
    if not isinstance(slices, list) or not all(isinstance(sl, dict) for sl in slices):
        return ["invalid state slices"]
    if [sl.get("id") for sl in slices] != [sl["id"] for sl in spec["slices"]]:
        return ["slice IDs or order changed, reconcile saved progress before approval"]
    if confirmed_digest is None:
        if state.get("approved_spec_sha256") != digest:
            return ["explicit user approval required for this spec revision"]
    elif confirmed_digest != digest:
        return ["spec changed since presentation, request fresh user approval"]
    return []


def _planned_check(method: str, check: str, expected: str | None) -> str:
    """Show the proposed check without executing it or implying a result."""
    if method == "command":
        pattern = " · Output must match " + markdown_code(expected) if expected else ""
        return markdown_code(check) + pattern
    prompt = markdown_text(check)
    if expected is not None:
        return prompt + " · Expected " + markdown_code(expected)
    return prompt + " · Requires human confirmation"


def render_spec_markdown(spec: dict[str, Any], digest: str, warnings: list[str]) -> str:
    scope, slices = spec["scope"], spec["slices"]
    lines = [
        "## Gate #1 · Spec approval", "",
        f'**{markdown_text(spec["title"])}**', "",
        "**Problem** · " + markdown_text(scope["problem"]), "",
        "**Proposed approach** · " + markdown_text(scope["simplest_viable_approach"]), "",
        "**Outside scope** · " + " · ".join(map(markdown_text, scope["non_goals"])), "",
    ]
    risks = detect_risk_surfaces([path for sl in slices for path in sl["allowed_paths"]])
    if risks:
        lines += ["**Sensitive paths** · " + ", ".join(name.replace("_", " ") for name in risks), ""]
    for warning in warnings:
        lines += ["**Review first** · " + markdown_text(warning), ""]

    lines += ["| Criterion | Expected behavior | Verification |", "|---|---|---|"]
    methods = {"command": "Command", "runtime_evidence": "Runtime", "manual": "Manual"}
    checks: dict[tuple[str, str, str | None], list[str]] = {}
    for ac in spec["acceptance_criteria"]:
        kind = ac["kind"].replace("_", " ")
        method = methods[ac["verification_type"]]
        lines.append(f'| {ac["id"]} · {kind} | {markdown_text(ac["statement"])} | {method} |')
        if ac["verification_type"] == "command":
            key = ("command", ac["verify_command"], ac.get("expected_stdout_regex"))
        else:
            key = (ac["verification_type"], ac["evidence_prompt"], ac.get("expected_runtime_value"))
        checks.setdefault(key, []).append(ac["id"])

    lines += ["", "**Checks**", ""]
    for check, ids in checks.items():
        lines.append(f'- {", ".join(ids)} · {_planned_check(*check)}')
    lines += ["", "**Implementation scope**", ""]
    for sl in slices:
        paths = ", ".join(map(markdown_code, sl["allowed_paths"]))
        lines.append(f'- **{sl["id"]}** · {markdown_text(sl["title"])} · {", ".join(sl["ac_ids"])} · {paths}')
    lines += ["", f"Revision `{digest}`", "",
              "**Do you approve the criteria and slices in this revision?**", ""]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stage 1-3 deterministic spec validator, baseline checker, and pr-context exporter."
    )
    parser.add_argument("--spec", required=True, help="Path to feature spec.json")
    parser.add_argument("--format", choices=("json", "markdown"), default="json",
                        help="Print the validation report as JSON (default) or an inline Markdown spec brief")
    parser.add_argument("--brief-out", metavar="FILE.html",
                        help="Write an offline Gate #1 summary to a new HTML file during validation")
    parser.add_argument("--repo", default=".", help="Target repository path (default: .)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init-state", help="Create a new state.json after verifying the baseline")
    mode.add_argument("--check-approval", metavar="STATE", help="Require saved approval for the current spec")
    mode.add_argument(
        "--record-approval", nargs=2, metavar=("STATE", "SPEC_SHA256"),
        help="After explicit user confirmation, record the spec_sha256 shown at validation",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow dirty working tree when running --init-state",
    )
    parser.add_argument(
        "--export-pr-context",
        help="Optional path to export pr-context JSON for preflight.py --pr-context-file",
    )
    parser.add_argument(
        "--slice",
        help="Optional slice ID (e.g., SLICE-1) when using --export-pr-context",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.record_approval or args.check_approval or args.export_pr_context:
        if args.brief_out or args.format == "markdown":
            parser.error("--brief-out and --format markdown are for spec validation or initialization only")

    try:
        spec_bytes = Path(args.spec).read_bytes()
        spec = json.loads(spec_bytes)
        digest = hashlib.sha256(spec_bytes).hexdigest()
        if args.record_approval or args.check_approval:
            state_path = Path(args.record_approval[0] if args.record_approval else args.check_approval)
            original = state_path.read_bytes()
            state = json.loads(original)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"spec_gate error: {exc}", file=sys.stderr)
        return 1

    errors, warnings = validate_spec_with_warnings(spec)
    baseline: dict[str, Any] = {}

    if not errors and (args.record_approval or args.check_approval):
        confirmed_digest = args.record_approval[1] if args.record_approval else None
        errors.extend(approval_errors(state, spec, digest, confirmed_digest))

    if not errors and args.init_state:
        if Path(args.init_state).exists():
            errors.append("state already exists, use --check-approval to resume without erasing progress")
        baseline, baseline_errors = check_git_baseline(
            Path(args.repo).resolve(), allow_dirty=args.allow_dirty
        )
        errors.extend(baseline_errors)
        if baseline and not baseline.get("harness_gitignored"):
            warnings.append(
                "'.harness/' is not in .gitignore; consider adding '.harness/' so local feature state stays untracked."
            )

    if errors:
        if args.format == "markdown":
            print("**Spec validation failed.** Resolve these issues before requesting approval.\n")
            for error in errors:
                print(f"- {markdown_text(error)}")
            for warning in warnings:
                print(f"- **Warning** · {markdown_text(warning)}")
            return 2
        report = {
            "schema_version": SCHEMA_VERSION,
            "valid": False,
            "errors": errors,
            "warnings": warnings,
        }
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 2

    if args.brief_out:
        try:
            write_brief(args.brief_out, render_spec(spec, digest, warnings), args.repo,
                        reserved=[args.spec, args.init_state])
        except (OSError, ValueError) as exc:
            print(f"spec_gate error: {exc}", file=sys.stderr)
            return 1

    state_written: str | None = None
    if args.init_state or args.record_approval:
        try:
            if args.init_state:
                state_path = Path(args.init_state)
                state_path.parent.mkdir(parents=True, exist_ok=True)
                state = build_initial_state(spec, baseline)
                with state_path.open("x", encoding="utf-8") as stream:
                    stream.write(json.dumps(state, indent=2) + "\n")
            else:
                state["tier"] = spec["tier"]
                state["approved_spec_sha256"] = digest
                replace_state(state_path, original, state)
            state_written = str(state_path)
        except (OSError, ValueError) as exc:
            print(f"spec_gate error: {exc}", file=sys.stderr)
            return 1

    if args.format == "markdown":
        sys.stdout.write(render_spec_markdown(spec, digest, warnings))
        return 0

    pr_context_written: str | None = None
    if args.export_pr_context:
        try:
            ctx = export_pr_context(spec, slice_id=args.slice)
        except ValueError as exc:
            print(f"spec_gate error: {exc}", file=sys.stderr)
            return 1
        ctx_path = Path(args.export_pr_context)
        ctx_path.parent.mkdir(parents=True, exist_ok=True)
        ctx_path.write_text(json.dumps(ctx, indent=2) + "\n", encoding="utf-8")
        pr_context_written = str(ctx_path)

    report = {
        "schema_version": SCHEMA_VERSION,
        "valid": True,
        "spec_sha256": digest,
        "slug": spec["slug"],
        "tier": spec["tier"],
        "ac_count": len(spec["acceptance_criteria"]),
        "slice_count": len(spec["slices"]),
        "baseline": baseline or None,
        "state_path": state_written,
        "pr_context_path": pr_context_written,
        **({"brief_path": args.brief_out} if args.brief_out else {}),
        "warnings": warnings,
    }
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
