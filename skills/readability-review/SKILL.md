---
name: readability-review
description: Evaluate code complexity, cognitive load, and clarity for engineers reading the diff with low prior context. Use as an atomic pass inside review-changes or standalone on a ReviewInput JSON payload.
---

# Readability Review

## Purpose
Evaluate whether an engineer who did **not** write this code—and has minimal surrounding context—can quickly understand *what* the changed code does, *why* it is structured that way, and how to safely modify it later.

## Scope & Boundaries
- **Inspect:** Control-flow nesting, cognitive complexity, misleading or opaque naming, hidden side effects, overloaded functions doing multiple unrelated jobs, **unnecessary abstractions or speculative generality** (single-use wrappers/interfaces, premature factory layers, unused config flags), magic numbers/constants, and missing "why" comments on non-obvious invariants.
- **Do NOT inspect:** Formatting, import order, syntax, or mechanical style already covered by linters/formatters; security vulnerabilities; spec compliance; or test integrity (other atomic skills own those lenses).

## Input Contract
Reads a `ReviewInput` JSON payload matching `contracts/review-input.schema.json`. Focus strictly on `diff_scope.unified_diff`, `diff_scope.file_line_ranges`, and any deterministic `diff_scope.complexity_warnings` forwarded from `slice_guard.py`.

## Evaluation Rules
1. **Low-context reader test:** Ask *"If I landed on this function during an incident at 2am with no PR context, where would I stall or misread intent?"*
2. **Concrete simplification only:** Every finding must propose a simpler structure (early return, named helper, clearer type/variable name, invariant comment)—never vague advice like "make this cleaner."
3. **Severity calibration:**
   - `blocking`: Actively deceptive control flow, shadowed state, or severe complexity likely to cause future bugs during maintenance.
   - `suggestion`: Meaningful cognitive-load reduction (e.g., flattening deep nesting, splitting mixed responsibilities, clarifying misleading names).
   - `nit`: Minor naming or comment polish.
4. **Strict grounding:** Only cite `file` values present in `diff_scope.changed_files` and `line_range` values overlapping `diff_scope.file_line_ranges`.

## Output Contract
Emit **only** valid JSON matching `contracts/review-output.schema.json` with:
- `"schema_version": "1.0"`
- `"skill_name": "readability-review"`
- `"status"`: `"pass"` | `"issues_found"` | `"not_applicable"`
- Finding IDs prefixed with `READ-` (e.g., `READ-01`).
- Every finding must include both `recommended_action` (direct fix for self-PR) and `teammate_phrasing` (collaborative, low-ego question for peer PRs).
