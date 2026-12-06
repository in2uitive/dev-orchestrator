---
name: tdd-slice
description: Implement a single bounded vertical slice from spec.json test-first (Red -> Green -> Refactor -> De-Slop) while enforcing deterministic file-boundary, diff-size, test anti-gaming, and complexity guardrails via slice_guard.py with a strict 3-retry escalation cap.
---

# TDD Slice Builder (Build + Deterministic Guardrails)

## Purpose
Build **one** atomic vertical slice (`SLICE-N`) with minimal complexity, zero drive-by refactors, and genuine test-first verification—never spiraling into an unbounded retry loop.

## Hard Rules (Non-Negotiable)
1. **Stay strictly inside `slice.allowed_paths`:** Never touch unrelated files for "while I'm here" refactors. If a needed file was missed in the spec, stop and ask the user to update `spec.json`.
2. **Vertical Test-First Discipline (No Horizontal TDD):**
   - Start at the declared `scope.seams`.
   - **Strict 1-test-at-a-time loop:** Write **one** failing test for a single narrow behavior (verify it fails for the right reason) → write the **simplest, most direct production code** to make *that one test* pass → refactor → only then write the next test.
   - **Never do horizontal TDD:** Do **not** bulk-write all tests first before implementing the first green path (that couples tests to guessed internals and breaks on refactor). Avoid speculative factories, single-use interfaces, or unrequested config flags (Rule of Three / YAGNI).
3. **Mandatory De-Slop / Deletion Pass (Green → Minimal):**
   - Once tests are green, make one explicit simplification pass: inline single-use wrappers, delete dead helpers/branches, flatten unnecessary nesting, and verify tests stay green.
4. **Never game tests:** Never add `.skip` / `xfail` or weaken pre-existing assertions to force a green build.
5. **Bounded Retries (Max 3 Attempts):**
   - Run the repo's fast checks (linters/types/tests) and `slice_guard.py`:
     ```bash
     PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-/Users/heeyoungkwon/.gemini/antigravity/scratch/dev-orchestrator}"
     python3 "$PLUGIN_ROOT/skills/build-feature/scripts/slice_guard.py" \
       --spec .harness/features/<slug>/spec.json \
       --slice <SLICE-N> \
       --repo . \
       --state .harness/features/<slug>/state.json \
       --max-retries 3 \
       --out .harness/features/<slug>/slice-guard-<SLICE-N>.json
     ```
   - **Exit `0`:** Proceed to Stage 5a (`verify-ac`). Note any `soft_warnings` (function length / nesting) to simplify if trivial or hand off to `pr-review`.
   - **Exit `2`:** Fix the cited hard violations (`file_boundary_leak`, `diff_size_cap`, `test_anti_gaming`) and re-run.
   - **Exit `4` (`RETRY_EXHAUSTED`):** **HARD STOP IMMEDIATELY.** Leave the working tree intact (do not revert automatically), show the exact failure snapshot from `slice_guard.py`, and ask the user to choose:
     1. Narrow or split the slice,
     2. Update `spec.json` / `allowed_paths`, or
     3. Revert the slice and rethink the approach.
