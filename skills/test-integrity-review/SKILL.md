---
name: test-integrity-review
description: Audit tests and test coverage in a diff for anti-gaming patterns, weakened assertions, tautological mocks, and missing regression or failure-path tests. Use as an atomic pass inside review-changes.
---

# Test Integrity Review

## Purpose
Ensure tests genuinely prove behavior rather than rubber-stamping the implementation—specifically catching "agent grading its own homework" anti-patterns.

## Scope & Boundaries
- **Inspect:** Weakened or deleted pre-existing assertions, skipped/disabled tests, mocks that stub out the very logic under test (tautological tests), assertions that only verify call counts/no-crash instead of behavioral outcomes, and newly added production branches lacking failure-path tests.
- **Do NOT inspect:** Production code style/readability or general spec wording unless directly tied to missing/broken test verification.

## Input Contract
Reads a `ReviewInput` JSON payload matching `contracts/review-input.schema.json`. Inspect both test files and changed production branches in `diff_scope.unified_diff`.

## Evaluation Rules
1. **Anti-gaming check first:** Always check deleted lines in test files—did the change loosen an assertion, broaden a wildcard match, or delete an inconvenient test case?
2. **Test behavior at the seam:** Flag tests that assert private implementation details or mock away the critical logic so the test passes even if the implementation is broken.
3. **Missing failure-path coverage:** When production code adds error handling, guards, or branching logic without a corresponding test, cite the untested production lines (grounded in `diff_scope.file_line_ranges`).
4. **Severity calibration:**
   - `blocking`: Weakened/deleted regression assertion without justification, tautological test that cannot fail when broken, or critical new logic completely untested.
   - `suggestion`: Missing boundary/error-path test case or brittle mock that should test a cleaner seam.
   - `nit`: Minor test naming or fixture clarity improvement.
5. **Strict grounding:** Cite exact changed `file` and `line_range` overlapping `diff_scope.file_line_ranges`.

## Output Contract
Emit **only** valid JSON matching `contracts/review-output.schema.json` with:
- `"schema_version": "1.0"`
- `"skill_name": "test-integrity-review"`
- Finding IDs prefixed with `TEST-` (e.g., `TEST-01`).
- Both `recommended_action` and `teammate_phrasing` required on every finding.
