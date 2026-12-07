---
name: fix-bug
description: Root-cause bug-fix meta-system. Enforces a mandatory failing reproduction test or timestamped runtime proof before production edits (repro_gate.py), then reuses tight blast-radius slice_guard.py, default-FAIL verify_gate.py, grounded pr-review, and 1-screen audit_brief.py before human-approved commit.
---

# Fix Bug (Root-Cause Debug Meta-System)

## Plugin Root & CLI Rule
Use `PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-$HOME/.claude/skills/dev-orchestrator}"`. Treat all gate scripts as **black-box CLIs**—never read their source code.

## Hard Rules (Non-Negotiable)
1. **No production edits before Repro Lock:** NEVER edit a non-test source file until `repro_gate.py` exits `0` (`repro_verified: true`) on baseline.
2. **Tight blast radius:** Emit a single-slice bug spec (`max_diff_lines: 200` by default) scoped strictly to the files causing the bug—zero drive-by refactors.
3. **Reuse existing deterministic gates:** Never skip `slice_guard.py`, `verify_gate.py`, `pr-review`, or `audit_brief.py`. Never run `git commit` without explicit user approval.

---

## Stage 1: Reproduce & Lock Root Cause (`repro_gate.py`)
1. Inspect the reported symptom and trace the root cause (read-only).
2. Write **one** minimal failing reproduction test (or, if unit testing is impossible, record a concrete timestamped failure in `.harness/bugs/<slug>/runtime-repro.json` with `proof` ≥ 15 chars and ISO `recorded_at`).
3. Run `repro_gate.py` to prove the bug fails on baseline and emit a validated single-slice `spec.json`:
   ```bash
   PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-$HOME/.claude/skills/dev-orchestrator}"
   python3 "$PLUGIN_ROOT/skills/fix-bug/scripts/repro_gate.py" \
     --repo . \
     --repro-cmd "<failing-test-command>" \
     --expected-failure-regex "<expected-error-or-assertion>" \
     --out .harness/bugs/<slug>/repro.json \
     --emit-spec .harness/bugs/<slug>/spec.json \
     --slug <slug> \
     --title "<short bug title>" \
     --problem "<root cause summary>" \
     --allowed-path <file-to-fix> \
     --regression-cmd "<full-test-suite-command>" \
     --max-diff-lines 200
   ```
   *(For non-unit-testable bugs, pass `--runtime-repro .harness/bugs/<slug>/runtime-repro.json` instead of `--repro-cmd`.)*
   - **Exit `2` from `repro_gate.py`:** Fix the repro command/test or revert premature production edits before continuing.
4. Initialize `.harness/bugs/<slug>/state.json` via `spec_gate.py` (with `--allow-dirty` since the failing repro test is already in the working tree):
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
     --spec .harness/bugs/<slug>/spec.json --repo . --allow-dirty \
     --init-state .harness/bugs/<slug>/state.json
   ```

---

## Stage 2: Minimal Fix + Guardrails (`slice_guard.py`)
1. Apply the smallest root-cause fix strictly inside `allowed_paths`, then run a quick De-Slop pass.
2. Run `slice_guard.py` (`--max-retries 3`):
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/slice_guard.py" \
     --spec .harness/bugs/<slug>/spec.json --slice SLICE-1 --repo . \
     --state .harness/bugs/<slug>/state.json --max-retries 3 \
     --out .harness/bugs/<slug>/slice-guard-SLICE-1.json
   ```
   - **Exit `4` (`RETRY_EXHAUSTED`):** Hard-stop and ask the user whether to widen `allowed_paths`, split the fix, or revert.

---

## Stage 3: Verify Fix + Regression Check (`verify_gate.py`)
Run `$PLUGIN_ROOT/skills/verify-ac/SKILL.md` and `verify_gate.py` to confirm the original repro flipped from FAIL → PASS and the regression suite stays green:
```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/verify_gate.py" \
  --spec .harness/bugs/<slug>/spec.json --slice SLICE-1 --repo . \
  --out .harness/bugs/<slug>/verification-SLICE-1.json
```
*(For `--runtime-repro` bugs, pass `--evidence .harness/bugs/<slug>/evidence-SLICE-1.json` with post-fix proof.)*
**Hard gate:** Never proceed to Stage 4 until `verify_gate.py` exits `0`.

---

## Stage 4: Grounded Self-Review (`pr-review`)
1. Export bug PR context:
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
     --spec .harness/bugs/<slug>/spec.json --slice SLICE-1 \
     --export-pr-context .harness/bugs/<slug>/pr-context-SLICE-1.json
   ```
2. Run `$PLUGIN_ROOT/skills/pr-review/SKILL.md` with `--scope working --mode self --skip-checks --pr-context-file .harness/bugs/<slug>/pr-context-SLICE-1.json --slice-guard-report .harness/bugs/<slug>/slice-guard-SLICE-1.json`, saving JSON via `synthesize.py --format json --out .harness/bugs/<slug>/review-SLICE-1.json`.
3. Fix any `blocking` findings and re-run Stage 3 if code changed.

---

## Stage 5: Human Gate #2 (1-Screen Audit Brief & Commit)
1. On `standard` tier (e.g., high-risk auth/billing/migration fix), write `.harness/bugs/<slug>/notes-SLICE-1.json` (`assumptions`, `mental_model`, `key_invariant`); optional on `small`. Render the 1-screen brief:
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/audit_brief.py" \
     --spec .harness/bugs/<slug>/spec.json --slice SLICE-1 \
     --slice-guard .harness/bugs/<slug>/slice-guard-SLICE-1.json \
     --verification .harness/bugs/<slug>/verification-SLICE-1.json \
     --review .harness/bugs/<slug>/review-SLICE-1.json \
     --notes .harness/bugs/<slug>/notes-SLICE-1.json --repo . --max-attention 3
   ```
2. Present the brief, root-cause summary, and proposed commit message for 1-click user approval. After commit, mark committed and run `release_gate.py` (drafting `.harness/bugs/<slug>/rollback.md` and passing `--rollback-plan` if `rollback_required: true`):
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/release_gate.py" \
     --state .harness/bugs/<slug>/state.json --mark-committed SLICE-1 --commit-sha <COMMIT_SHA>
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/release_gate.py" \
     --spec .harness/bugs/<slug>/spec.json --state .harness/bugs/<slug>/state.json --repo .
   ```
