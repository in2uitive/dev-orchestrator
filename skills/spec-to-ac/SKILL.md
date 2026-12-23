---
name: spec-to-ac
description: Turn a feature idea into a validated spec with observable acceptance criteria and bounded vertical slices. Resolve consequential ambiguity and obtain explicit spec approval before coding.
---

# Plan and approve a feature

## Choose the tier from the scope
- **`small` tier:** 1 slice, `<= 4` ACs, `max_diff_lines <= 500`, and **no** high-risk surfaces (DB migrations, API/schema contracts, auth/billing, env/infra).
- **`standard` tier:** Multi-slice, `> 4` ACs, `max_diff_lines > 500`, or touches any high-risk surface. Requires at least one `edge_case` or `invariant` AC.

*(Note: `spec_gate.py` deterministically rejects `"small"` if any threshold above is crossed.)*

## Step-by-Step Procedure
1. **Anchor in the real codebase first (read-only, targeted):**
   - Inspect the directly relevant types, routes, schemas, and helpers so you reuse existing abstractions and **never ask the user questions the codebase already answers**.
   - Record reused paths in `scope.existing_files_to_reuse` and public test boundaries in `scope.seams`.
2. **Resolve choices that affect the user.**
   - On either tier, follow existing conventions for reversible implementation details. Carry relevant assumptions into the spec. If the goal and boundaries are clear, go straight to planning.
   - Ask only when missing information materially changes behavior, risk, scope or how success can be verified. Group related choices into one focused question. Give a recommended default, its consequence and when to choose differently. For example, if a restart clears retry history, ask whether duplicate protection must survive restarts. Never infer approval from a clarification.
3. **Compile `.harness/features/<slug>/spec.json`:**
   - Consult `$PLUGIN_ROOT/contracts/spec.schema.json` for the spec format. Treat scripts as black-box CLIs. Use `schema_version: "1.0"`, `verify_command` for command checks, `evidence_prompt` for manual or runtime checks, and `ac_ids` on each slice.
   - Fill `scope` (`problem`, `non_goals`, `simplest_viable_approach`, `seams`), observable `acceptance_criteria` (`AC-1`, ...), and bounded **vertical** `slices` (`SLICE-1`, ..., `max_diff_lines <= 500`, `max_files <= 8`, tight `allowed_paths`, 100% AC coverage).
   - List each intended test file in `allowed_paths` alongside production paths. Use a directory prefix only when the whole subtree is in scope. Include both sides of renames in the scope and file count.
   - For `runtime_evidence` ACs, set `expected_runtime_value` to a nonempty string for exact comparison with the observed result where possible. Narrative proof requires explicit user confirmation.
   - If the outcome is naturally a few counts, a compact JSON string such as `{"Requests":4,"Successes":4,"Records":1}` can render as a visual comparison. Measure the actual values independently. Never infer counts from logs or copy the expectation into evidence.
   - **Tracer-Bullet `SLICE-1` (No Horizontal Slicing):** Never split horizontally by architectural layer (e.g., `SLICE-1`: models only, `SLICE-2`: services only). `SLICE-1` must cut thinly end-to-end through an observable behavior with at least one `command` or `runtime_evidence` AC (`spec_gate.py` enforces this deterministically).
4. **Validate and prepare the inline Markdown brief.** Use `--init-state` only for new features. Omit it and its path when revalidating.
   ```bash
   PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
   DIR=".harness/features/<slug>"
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
     --spec "$DIR/spec.json" --repo . --init-state "$DIR/state.json" --format markdown
   ```
   - Only if the user explicitly requests HTML for this gate, add `--brief-out "$DIR/spec-brief.html"` and link the resulting file. If the filename is taken, retry with an unused name such as `spec-brief-2.html`. A request for a visual summary alone calls for a Markdown table. Never save an unsolicited brief, including a Markdown file.
   - Require exit `0` before presenting the plan. Retain the full revision digest as `SPEC_SHA256`.
5. **Gate #1 · Spec approval**
   - Present one concise Markdown brief directly in chat. Lead with the change, recommendation and main limitation. Include exclusions, risks, slice boundaries and files. Show each numbered criterion with the expected behavior and how to check it. Group repeated checks. Label proposed outcomes as expectations.
   - Show the revision's first 12 characters. Ask once for explicit approval of the criteria and slices together. **Stop before production or test edits.** Only after confirmation record the exact full digest from step 4. Never substitute a fresh digest.
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
     --spec "$DIR/spec.json" --record-approval "$DIR/state.json" "$SPEC_SHA256"
   ```
   - On any spec edit, repeat steps 4–5. If slice IDs or order changed, stop and reconcile saved progress with the user. Never reset the state file. Proceed only after successful recording.
