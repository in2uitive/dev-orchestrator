---
name: repo-conventions-review
description: Check whether a diff aligns with established repository architecture, local coding standards, error patterns, and shared utilities without inventing parallel abstractions. Use as an atomic pass inside pr-review.
---

# Repo Conventions Review

## Purpose
Prevent architectural drift and duplicated helpers across contributors and coding-agent sessions by checking whether new code follows the repository's documented standards and local patterns.

## Scope & Boundaries
- **Inspect:** Violations of documented repo rules (`AGENTS.md`, `CLAUDE.md`, `CODING_STANDARDS.md`, `CONTRIBUTING.md`), layer/module boundary breaches (e.g., UI importing DB models directly), reinvented utilities that duplicate existing shared helpers, inconsistent error/response shapes, and domain-type mismatches.
- **Do NOT inspect:** Formatting/import order already handled by linters, personal style preferences not backed by repo standards, deep security exploits, or runtime performance unless explicitly mandated by repo standards.

## Input Contract
Reads a `ReviewInput` JSON payload matching `contracts/review-input.schema.json`. Reference `diff_scope.standards_files` (if listed) and changed hunks in `diff_scope.unified_diff`.

## Evaluation Rules
1. **Anchor to documented or clear local precedent:** Never invent rules out of thin air. Cite either a documented repo standard or an explicit pattern visible in the codebase/diff.
2. **High bar on teammates' PRs:** Avoid nitpicking subjective style. Only raise `blocking` or high-confidence `suggestion` findings for clear architectural boundary breaks, inconsistent public contracts, or duplicated shared logic.
3. **Severity calibration:**
   - `blocking`: Violates an explicit architectural invariant, documented repo rule, or public API/error-contract convention.
   - `suggestion`: Duplicates an existing helper or introduces a divergent pattern that will confuse future contributors.
   - `nit`: Minor naming/structure alignment with local conventions.
4. **Strict grounding:** Cite exact changed `file` and `line_range` overlapping `diff_scope.file_line_ranges`.

## Output Contract
Emit **only** valid JSON matching `contracts/review-output.schema.json` with:
- `"schema_version": "1.0"`
- `"skill_name": "repo-conventions-review"`
- Finding IDs prefixed with `CONV-` (e.g., `CONV-01`).
- Both `recommended_action` and `teammate_phrasing` required on every finding.
