---
name: compound-learning
description: Turn recurring review findings and retry patterns into guardrails. Import completed feature or bug outcomes after release, or inspect local telemetry independently.
---

# Compound learning

Use `PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"`. Run `retro_log.py` as a CLI.

## 1. Import the completed workflow

After the release gate passes, run **one** command from the target repository. Use `--kind feature` for `.harness/features/<slug>/` or `--kind bug` for `.harness/bugs/<slug>/`.

```bash
PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/retro_log.py" \
  --action ingest-workflow --repo . --kind feature --slug "<slug>"
```

- On first import, include known decisions as `--accepted SLICE-1:EDGE-01` or `--dismissed SLICE-1:READ-02`. Only include IDs present in the final review. Leave uncertain outcomes unreviewed.
- The importer reads `state.json` and the matching `slice-guard-<SLICE-N>.json`, `verification-<SLICE-N>.json` and `review-<SLICE-N>.json` for every committed slice. If those reports are incomplete or inconsistent, report the error. Never invent outcomes.
- The first record for each workflow kind, slug, slice, commit and event type wins. Retrying skips existing events. Check `events_added` and `events_skipped`. Keep the same decision flags when retrying a partial import.
- For standalone analysis, skip to step 2. Use `ingest-slice` or `ingest-review` only for separate observations. Those actions count every invocation.

## 2. Inspect recurring issues

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/retro_log.py" \
  --action stats --repo . --format markdown
```

This reads the local `.harness/telemetry.jsonl`. Add `--kind feature` or `--kind bug` to restrict results to imported workflow events of that kind. The unfiltered view also includes standalone events and promoted guardrails.

## 3. Propose and record improvements

If no pattern warrants action, say so briefly and stop. Otherwise group up to three proposals in one message, most consequential first. For each, show the observed recurrence and its impact, the smallest useful change and its likely cost or limitation. Distinguish unreviewed findings from dismissals. Avoid asking the user to classify old findings.

Prefer a targeted regression test, linter, check, or ignore rule in `.dev-orchestrator.json`. For a recurring convention, suggest one line in `AGENTS.md` or `CLAUDE.md`. For a subtle root cause, consider a short `docs/solutions/<slug>.md` note covering the symptom, cause, fix and invariant.

Obtain user approval before applying proposed guardrails. Once applied, record each change with a concise summary free of secrets, private logs and personal data. Choose the applicable category from `lint`, `test`, `ignore`, `rule` and `doc`.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/retro_log.py" \
  --action record-guardrail --repo . --slug "<slug>" \
  --category "<category>" --target "<file>" --summary "<one-line summary>"
```
