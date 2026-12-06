---
name: verify-ac
description: Run default-FAIL pre-review evaluation for every acceptance criterion in the active slice using verify_gate.py, combining automated command checks, timestamped runtime/browser evidence, and explicit human manual confirmation before code review starts.
---

# Verify AC (Stage 5a Default-FAIL Pre-Review Evaluation)

## Purpose
Prove empirically that the active slice actually satisfies **every** acceptance criterion *before* spending tokens on `pr-review`. Every AC starts as `FAIL` and can only flip to `PASS` with concrete evidence.

## Step-by-Step Procedure
1. **Collect evidence for `runtime_evidence` ACs (if any in this slice):**
   - Exercise the real running behavior (CLI command, live API request, DB state query, or browser check).
   - Write concrete, timestamped records to `.harness/features/<slug>/evidence-<SLICE-N>.json`:
     ```json
     [
       {
         "ac_id": "AC-2",
         "proof": "POST /api/checkout twice with key=k1 returned 200 (charge_id=ch_1) then 200 (duplicate=true); DB count=1",
         "artifact_path": null,
         "recorded_at": "2026-12-05T01:25:00Z"
       }
     ]
     ```
2. **Handle `manual` ACs (if any in this slice):**
   - Never self-confirm a `manual` AC. Ask the user to verify the behavior described in `evidence_prompt` and wait for explicit confirmation before passing `--manual-confirmed <AC-ID>`.
3. **Run Deterministic Default-FAIL Gate (`verify_gate.py`):**
   ```bash
   PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-/Users/heeyoungkwon/.gemini/antigravity/scratch/dev-orchestrator}"
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/verify_gate.py" \
     --spec .harness/features/<slug>/spec.json \
     --slice <SLICE-N> \
     --repo . \
     --evidence .harness/features/<slug>/evidence-<SLICE-N>.json \
     --out .harness/features/<slug>/verification-<SLICE-N>.json \
     --format markdown
   ```
   *(Omit `--evidence` if the slice has only `command` ACs; pass `--manual-confirmed AC-X` only after explicit human confirmation.)*
4. **Act on Exit Code:**
   - **Exit `0`:** All slice ACs passed with grounded proof. Proceed to Stage 5b (`pr-review`).
   - **Exit `2`:** One or more ACs are still `FAIL`. Do **NOT** proceed to `pr-review`—return to Stage 4 to fix the failing AC (respecting the 3-retry cap) or request missing human confirmation for a `manual` AC.
