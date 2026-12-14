---
name: compound-learning
description: Turn recurring review catches, slice-guard retries, and solved bugs into durable deterministic guardrails, telemetry records, or concise engineering memory so future agent runs start smarter. Use in Stage 6 of build-feature, after fix-bug, or standalone.
---

# Compound Learning (Feedback → Permanent Guardrails)

## Purpose
Ensure every unit of engineering work makes future agent runs *easier and safer*, not harder—preferring deterministic code/config guardrails over prose whenever possible.

## Plugin Root & CLI Rule
Use `PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"`. Never read `retro_log.py` source code.

## Step-by-Step Procedure
1. **Log slice & review outcomes into `.harness/telemetry.jsonl`:**
   ```bash
   PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/retro_log.py" \
     --action ingest-slice --repo . \
     --slice-guard .harness/features/<slug>/slice-guard-<SLICE-N>.json \
     --verification .harness/features/<slug>/verification-<SLICE-N>.json

   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/retro_log.py" \
     --action ingest-review --repo . --slug <slug> --slice <SLICE-N> \
     --review .harness/features/<slug>/review-<SLICE-N>.json \
     --accepted "<ID1,ID2>" --dismissed "<ID3>"
   ```
2. **Inspect recurring failure classes & skill signal-to-noise:**
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/retro_log.py" \
     --action stats --repo . --format markdown
   ```
3. **Promote at most 1–3 high-signal lessons (strict determinism preference order):**
   - **1st choice (deterministic):** Add a linter/check or ignore glob in `.dev-orchestrator.json`, or a targeted regression test.
   - **2nd choice (thin rule):** Add **1 concise line** to `AGENTS.md` / `CLAUDE.md` (never dump giant paragraphs).
   - **3rd choice (solution note):** For subtle non-obvious root causes only, write a brief generalized note in `docs/solutions/<slug>.md` (symptom, root cause, fix, invariant).
4. **Ask for user approval before editing repo files.** Once approved and applied, record each promoted guardrail:
   ```bash
   python3 "$PLUGIN_ROOT/skills/build-feature/scripts/retro_log.py" \
     --action record-guardrail --repo . --slug <slug> \
     --category <lint|test|ignore|rule|doc> --target <file> --summary "<one-line summary>"
   ```
