---
name: edge-case-and-invariant-review
description: Audit changed production logic for boundary conditions, failure modes, concurrency/idempotency hazards, and broken system invariants. Use as an atomic pass inside review-changes.
---

# Edge Case & Invariant Review

## Purpose
Counter the biggest failure mode of AI-assisted and rushed code: implementations that pass happy-path tests while silently breaking under boundary inputs, retries, partial failures, or concurrent requests.

## Scope & Boundaries
- **Inspect:** Null/empty/zero/negative boundaries, off-by-one errors, check-then-act race conditions, non-idempotent retries, swallowed or overly broad error handling, resource leaks, timezone/encoding traps, and violated state invariants.
- **Do NOT inspect:** Readability preferences, PR scope alignment, or mechanical lint/type issues already handled in Layer 1.

## Input Contract
Reads a `ReviewInput` JSON payload matching `contracts/review-input.schema.json`. Inspect production source hunks in `diff_scope.unified_diff`.

## Evaluation Rules
1. **Concrete failure scenario required:** Never raise theoretical worries ("what if this scales?"). Every finding's `evidence` must trace an explicit input sequence or interleaving through the exact lines in the diff that breaks an invariant.
2. **Focus on real blast radius:** Prioritize data corruption, double-writes/double-charges, unhandled exceptions, silent wrong outputs, and state desynchronization.
3. **Severity calibration:**
   - `blocking`: Concrete data loss, corruption, race condition, unhandled crash, or invariant violation reachable in normal/failure paths.
   - `suggestion`: Plausible boundary condition or brittle error handling worth hardening.
   - `nit`: Defensive polish with low practical risk.
4. **Strict grounding:** Cite exact changed `file` and `line_range` overlapping `diff_scope.file_line_ranges`.

## Output Contract
Emit **only** valid JSON matching `contracts/review-output.schema.json` with:
- `"schema_version": "1.0"`
- `"skill_name": "edge-case-and-invariant-review"`
- Finding IDs prefixed with `EDGE-` (e.g., `EDGE-01`).
- Both `recommended_action` and `teammate_phrasing` required on every finding.
