---
name: spec-to-ac
description: Anchor a feature idea in the existing codebase, resolve ambiguity via a tier-calibrated grill interview, and lock a validated spec.json covering Scope & Feasibility, observable Acceptance Criteria (including edge cases), and bounded vertical slices (<= 500 diff lines each) with explicit user AC sign-off before coding.
---

# Spec-to-AC (Scope, Interactive Grill, ACs & Slice Planner)

## Purpose
Prevent silent assumptions, duplicate abstractions, and mega-diffs by resolving genuine ambiguity *before* writing code and locking **one** machine-validated `.harness/features/<slug>/spec.json`.

## Auto-Tier Selection (Hands-Free + Deterministically Enforced)
The user does **not** need to specify a tier manually:
- **`small` tier:** 1 slice, `<= 4` ACs, `max_diff_lines <= 500`, and **no** high-risk surfaces (DB migrations, API/schema contracts, auth/billing, env/infra).
- **`standard` tier:** Multi-slice, `> 4` ACs, `max_diff_lines > 500`, or touches any high-risk surface. Requires at least one `edge_case` or `invariant` AC.

*(Note: `spec_gate.py` deterministically rejects `"small"` if any threshold above is crossed.)*

## Step-by-Step Procedure
1. **Anchor in the real codebase first (read-only, targeted):**
   - Inspect the directly relevant types, routes, schemas, and helpers so you reuse existing abstractions and **never ask the user questions the codebase already answers**.
   - Record reused paths in `scope.existing_files_to_reuse` and public test boundaries in `scope.seams`.
2. **Tier-Calibrated Interactive Grill (No Silent Assumptions):**
   - **`small` tier:** Ask **0–2 targeted questions** *only* if a requirement or edge case is genuinely ambiguous; always include your recommended default.
   - **`standard` tier:** Walk through each genuine design/edge-case ambiguity **one question at a time** with a recommended default—covering failure behavior, non-goals, data/API contracts, and how each AC should be verified (`command`, `runtime_evidence`, or `manual`). Stop asking as soon as all real branches are resolved (typically 2–5 questions).
3. **Compile `.harness/features/<slug>/spec.json`:**
   - Fill `scope` (`problem`, `non_goals`, `simplest_viable_approach`, `seams`), observable `acceptance_criteria` (`AC-1`, ...), and bounded **vertical** `slices` (`SLICE-1`, ..., `max_diff_lines <= 500`, `max_files <= 8`, tight `allowed_paths`, 100% AC coverage).
   - **Tracer-Bullet `SLICE-1` (No Horizontal Slicing):** Never split horizontally by architectural layer (e.g., `SLICE-1`: models only, `SLICE-2`: services only). `SLICE-1` must cut thinly end-to-end through an observable behavior with at least one `command` or `runtime_evidence` AC (`spec_gate.py` enforces this deterministically).
4. **Run Deterministic Gate (`spec_gate.py`):**
   ```bash
   PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-/Users/heeyoungkwon/.gemini/antigravity/scratch/dev-orchestrator}"
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
     --spec .harness/features/<slug>/spec.json \
     --repo . \
     --init-state .harness/features/<slug>/state.json
   ```
   - Fix any exit-code-`2` validation error immediately before asking for approval.
5. **Explicit AC Confirmation Gate (Hard Stop Before Stage 4):**
   - Display a compact table of **every locked AC** (`AC-ID`, `kind`, `statement`, `verification_type`), the explicit `non_goals`, and each slice's `allowed_paths`.
   - **Stop and wait for explicit user confirmation of the ACs and slices** before editing any production or test file.
