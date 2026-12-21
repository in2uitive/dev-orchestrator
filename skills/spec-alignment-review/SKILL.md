---
name: spec-alignment-review
description: Verify that a code diff fulfills stated PR goals and acceptance criteria without unrequested scope creep or silent behavioral drift. Use as an atomic pass inside review-changes.
---

# Spec Alignment Review

## Purpose
Check intent and scope fidelity: does the diff actually implement every stated requirement in `pr_context`, and did it avoid sneaking in unrelated refactors or quiet behavioral assumptions?

## Scope & Boundaries
- **Inspect:** Missing acceptance criteria, partial implementations that only satisfy the happy path of a requirement, contradicted requirements, unrequested scope creep, and undocumented breaking changes to public contracts.
- **Do NOT inspect:** Code readability/naming preferences, deep runtime edge cases unrelated to stated requirements, or linter/typecheck errors.

## Input Contract
Reads a `ReviewInput` JSON payload matching `contracts/review-input.schema.json`, specifically comparing `pr_context` (`title`, `description`, `acceptance_criteria`) against `diff_scope.unified_diff`.

## Evaluation Rules
1. **No context → `not_applicable`:** If `pr_context.title`, `description`, and `acceptance_criteria` are all empty, return `"status": "not_applicable"` with empty `findings` and a `summary` explaining the missing context.
2. **Checklist pass:** Map every item in `acceptance_criteria` to concrete lines in the diff. Flag any criterion that is unimplemented, inverted, or only wired halfway.
3. **Distinguish intent from omission:** When reviewing a teammate's PR, frame ambiguous scope differences as clarifying questions rather than accusations.
4. **Severity calibration:**
   - `blocking`: An explicit acceptance criterion is missing or contradicted, or an unmentioned breaking contract change was introduced.
   - `suggestion`: Ambiguous assumption against the spec or unrelated scope creep that should be split or documented in the PR description.
   - `nit`: Minor PR description/code mismatch with no behavioral impact.
5. **Strict grounding:** Cite exact changed `file` and `line_range` overlapping `diff_scope.file_line_ranges`.

## Output Contract
Emit **only** valid JSON matching `contracts/review-output.schema.json` with:
- `"schema_version": "1.0"`
- `"skill_name": "spec-alignment-review"`
- Finding IDs prefixed with `SPEC-` (e.g., `SPEC-01`).
- Both `recommended_action` and `teammate_phrasing` required on every finding.
