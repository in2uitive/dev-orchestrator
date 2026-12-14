---
name: build-feature
description: Use when the user wants to build or resume a multi-step feature end-to-end, from spec through commit and release, rather than a one-off edit or a standalone review. Solo-developer feature meta-system. Chains Scope/Grill/ACs/Slices (spec-to-ac + spec_gate.py), per-slice TDD with atomicity/complexity guardrails (tdd-slice + slice_guard.py), default-FAIL AC verification (verify-ac + verify_gate.py), grounded self-review (pr-review), 1-click slice commits with /clear handoffs, and risk-triggered Stage 6 release & guardrail promotion (release_gate.py).
---

# Build Feature (Solo-Developer Meta-System)

## Plugin Root & CLI Rule
Use `PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"`. Treat all gate scripts as **black-box CLIs**—never read their source code.

## Auto-Tier & Resume
- **Auto-tier (`small` vs `standard`):** Selected automatically by `spec-to-ac` and enforced by `spec_gate.py` (`> 1` slice, `> 4` ACs, `max_diff_lines > 500`, or high-risk paths force `standard`).
- **Resume (`--resume <slug>`):** Read `.harness/features/<slug>/state.json` and `spec.json`, then jump directly to Stage 4 for `current_slice_id` (or Stage 6 if all slices are committed).

---

## Stages 1–3: Spec, Grill, ACs & Slices (`spec-to-ac` + `spec_gate.py`)
1. Run `$PLUGIN_ROOT/skills/spec-to-ac/SKILL.md`: inspect relevant codebase seams first, resolve genuine ambiguities one question at a time (`0–2` in `small`, focused grill in `standard` with recommended defaults), and write `.harness/features/<slug>/spec.json`.
2. Run `python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" --spec .harness/features/<slug>/spec.json --repo . --init-state .harness/features/<slug>/state.json`.
3. **Human Gate #1 (Explicit AC Lock):** Show the numbered AC table (`AC-ID`, `kind`, `statement`, `verification_type`), `non_goals`, and slice `allowed_paths`, and **wait for explicit user confirmation** before writing any code.

---

## Inner Per-Slice Loop (1 Slice per Fresh Context Window)

### Stage 4: Build + Guardrails (`tdd-slice` + `slice_guard.py`)
1. Implement ONLY `current_slice_id` via `$PLUGIN_ROOT/skills/tdd-slice/SKILL.md` (Red → Green → Refactor → De-Slop).
2. Run repo checks + `slice_guard.py` using the full command in `tdd-slice` step 5 (it passes `--state`, which `slice_guard.py` needs to count retries and return exit `4`). On exit `4` (`RETRY_EXHAUSTED`), **hard-stop** and ask whether to narrow/split, update spec/`allowed_paths`, or revert.

### Stage 5a: Default-FAIL AC Evaluation (`verify-ac` + `verify_gate.py`)
Run `$PLUGIN_ROOT/skills/verify-ac/SKILL.md` and `$PLUGIN_ROOT/skills/build-feature/scripts/verify_gate.py` for `<SLICE-N>`. **Hard gate:** never enter Stage 5b until `verify_gate.py` exits `0`.

### Stage 5b: Grounded Self-Review (Reuses `pr-review`)
1. Export slice PR context:
   ```bash
   PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
     --spec .harness/features/<slug>/spec.json --slice <SLICE-N> \
     --export-pr-context .harness/features/<slug>/pr-context-<SLICE-N>.json
   ```
2. Run `$PLUGIN_ROOT/skills/pr-review/SKILL.md` with `--scope working --mode self --skip-checks --pr-context-file .harness/features/<slug>/pr-context-<SLICE-N>.json --slice-guard-report .harness/features/<slug>/slice-guard-<SLICE-N>.json` (`--skip-checks` avoids re-running Stage 4–5a checks; `--slice-guard-report` feeds complexity warnings to `readability-review`), and save JSON via `synthesize.py --format json --out .harness/features/<slug>/review-<SLICE-N>.json`.
3. Fix any `blocking` findings, re-verify Stage 5a if code changed, and stop once no blocking findings remain.

### Slice Commit & `/clear` Handoff
1. **Human Gate #2 (1-Screen Audit Brief):** On `standard` tier, write `.harness/features/<slug>/notes-<SLICE-N>.json` (`assumptions`, `mental_model`, `key_invariant`); optional on `small`. Render the 1-screen brief + Attention Map and ask for 1-click commit approval:
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/audit_brief.py" \
     --spec .harness/features/<slug>/spec.json --slice <SLICE-N> \
     --slice-guard .harness/features/<slug>/slice-guard-<SLICE-N>.json \
     --verification .harness/features/<slug>/verification-<SLICE-N>.json \
     --review .harness/features/<slug>/review-<SLICE-N>.json \
     --notes .harness/features/<slug>/notes-<SLICE-N>.json --repo . --max-attention 3
   ```
2. Present the brief and proposed commit message for 1-click user approval. After commit, update `state.json`:
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/release_gate.py" \
     --state .harness/features/<slug>/state.json --mark-committed <SLICE-N> --commit-sha <COMMIT_SHA>
   ```
3. If `next_slice_id` is non-null: **pause** and recommend a fresh session (`/clear` or new thread), then resume with `build-feature --resume <slug>`.

---

## Stage 6: Release & Feedback Loop (`release_gate.py`)
Once all slices are committed:
```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/release_gate.py" \
  --spec .harness/features/<slug>/spec.json --state .harness/features/<slug>/state.json --repo .
```
1. **Risk-triggered rollback:** If `rollback_required: true`, draft `.harness/features/<slug>/rollback.md` (revert steps + verification signal), confirm with the user, and re-run with `--rollback-plan` until exit `0`. Otherwise skip.
2. **Telemetry & Guardrail promotion:** Run `$PLUGIN_ROOT/skills/compound-learning/SKILL.md` (logs slice/review outcomes via `retro_log.py`, inspects `stats`, and proposes **1–3 concrete guardrail diffs** for user approval).
