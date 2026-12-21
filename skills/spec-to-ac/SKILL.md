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
   - List each intended test file in `allowed_paths` alongside production paths. Use a directory prefix only when the whole subtree is in scope. Include both sides of renames in the scope and file count.
   - For `runtime_evidence` ACs, set `expected_runtime_value` to a nonempty string for exact comparison with the observed result where possible. Narrative proof requires explicit user confirmation.
   - **Tracer-Bullet `SLICE-1` (No Horizontal Slicing):** Never split horizontally by architectural layer (e.g., `SLICE-1`: models only, `SLICE-2`: services only). `SLICE-1` must cut thinly end-to-end through an observable behavior with at least one `command` or `runtime_evidence` AC (`spec_gate.py` enforces this deterministically).
4. **Validate the spec and keep the returned `spec_sha256` for confirmation.** Use `--init-state` only for a new feature. Omit that flag and its path on revalidation to preserve progress.
   ```bash
   PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
     --spec .harness/features/<slug>/spec.json \
     --repo . \
     --init-state .harness/features/<slug>/state.json
   ```
   - Proceed only on exit `0`. Resolve validation errors before asking for approval.
5. **Explicit AC Confirmation Gate (Hard Stop Before Stage 4):**
   - Display a compact table of **every locked AC** (`AC-ID`, `kind`, `statement`, `verification_type`), the explicit `non_goals`, and each slice's `allowed_paths`. Include verification commands or prompts and any expected runtime values.
   - **Stop and wait for explicit user confirmation of the ACs and slices** before editing any production or test file.
   - Only after explicit confirmation, record the `spec_sha256` from step 4 for the exact revision presented. Never substitute a fresh digest after confirmation.
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
     --spec .harness/features/<slug>/spec.json \
     --record-approval .harness/features/<slug>/state.json <spec_sha256>
   ```
   - On any spec edit, repeat steps 4–5. If slice IDs or order changed, stop and reconcile saved progress with the user. Never reset the state file. Proceed only after successful recording.
