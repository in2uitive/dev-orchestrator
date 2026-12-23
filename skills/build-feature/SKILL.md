---
name: build-feature
description: Build, check status or resume a multi-step feature from spec through release. Coordinate AC approval, per-slice TDD, verification, review, approved commits and handoffs.
---

# Build a feature

Work from the target repository root. Run the gate scripts as black-box CLIs. Substitute the feature slug and use the current slice ID for `SLICE`.

```bash
PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
DIR=".harness/features/<slug>"
```

## Stages 1–3 and resume

For a new feature, follow `$PLUGIN_ROOT/skills/spec-to-ac/SKILL.md` to scope, validate and initialize once. Present **Gate #1 · Spec approval** in inline Markdown. Require explicit approval of criteria and slices before `--record-approval`. Both gates use chat by default. Only export HTML for gates the user explicitly names for HTML.

For a status request or `--resume <slug>`, inspect saved progress. Omit the selector to list all workflows.

```bash
python3 "$PLUGIN_ROOT/scripts/workflow.py" status --repo . --feature "<slug>"
```

Report the active slice, any blocker and the next action in one line. Stop for status-only requests. On `inspect`, resolve the mismatch before continuing. For `replan`, follow the recovery steps in `verify-ac`. Status is advisory. On **every** resume, before Stage 4 and after any spec edit, require exit `0` from the approval check.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
  --spec "$DIR/spec.json" --check-approval "$DIR/state.json"
```

If approval is missing or stale, repeat steps 4–5 of `spec-to-ac` without reinitializing. Stop on any other error. Set `SLICE` to `current_slice_id` or enter Stage 6 if all slices are committed.

## Stage 4. Build and guard one slice

Implement only the current slice via `$PLUGIN_ROOT/skills/tdd-slice/SKILL.md`. Include tests in `allowed_paths`. Run repo checks and the full `slice_guard.py` command in that skill with `--state`. Resolve blockers before proceeding.

## Stage 5a. Verify acceptance criteria

Follow `$PLUGIN_ROOT/skills/verify-ac/SKILL.md`. Both gates share one failure counter. Pass the same `--state` and `--max-retries 3` to both. On exit `4` from either, stop and follow the escalation steps in `verify-ac`. Require verification exit `0` with `all_passed: true`. The `--begin-evidence` step only starts collection.

## Stage 5b. Review

Export the slice context.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
  --spec "$DIR/spec.json" --slice "$SLICE" --export-pr-context "$DIR/pr-context-$SLICE.json"
```

Follow `$PLUGIN_ROOT/skills/review-changes/SKILL.md` with `--scope working --mode self --skip-checks --pr-context-file "$DIR/pr-context-$SLICE.json" --slice-guard-report "$DIR/slice-guard-$SLICE.json"`. Save results via `synthesize.py --format json --out "$DIR/review-$SLICE.json"`. On exit `4`, collect corrected responses and rerun synthesis. Fix blockers and repeat Stages 4–5b after edits. Require synthesis exit `0` with `complete: true`.

## Gate #2 · Commit approval

On `standard` tier write `$DIR/notes-$SLICE.json` with `assumptions`, `mental_model` and `key_invariant`. On `small` omit `--notes` if unused. Set `MESSAGE` to the proposed commit message.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/audit_brief.py" \
  --spec "$DIR/spec.json" --slice "$SLICE" --slice-guard "$DIR/slice-guard-$SLICE.json" \
  --verification "$DIR/verification-$SLICE.json" --review "$DIR/review-$SLICE.json" \
  --notes "$DIR/notes-$SLICE.json" --repo . --max-attention 3 \
  --commit-message "$MESSAGE" --format markdown
```

Only for an explicit HTML request covering this gate, add `--brief-out "$DIR/commit-brief-$SLICE.html"` and link the result. If the filename is taken, retry with an unused name. Never save a brief by default, even for complex evidence. If blocked, explain the failure, impact and next action. Require exit `0` before asking for approval.

Present one concise Markdown brief in chat. Lead with your recommendation and observed behavior. Use a small table for comparisons with measured baselines. Summarize verification, scope, review findings, skipped checks and risks. Include the proposed message. Ask once whether to commit this reviewed slice. Stop for the answer.

Only after explicit commit approval, stage just the reviewed changes and repeat the same command with **`--check-index`**, omitting `--brief-out`. Stop on a mismatch. Preserve unrelated staged work. For changed content or stale reports, repeat Stages 4–5b and renew approval. Commit only after the staged check passes. Record the full commit ID.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/release_gate.py" \
  --repo . --state "$DIR/state.json" --mark-committed "$SLICE" --commit-sha "$(git rev-parse HEAD)"
```

If `next_slice_id` is non-null, pause and recommend a fresh context (`/clear` or new thread) with `build-feature --resume <slug>`.

## Stage 6. Release and learn

Once all slices are committed, check release readiness.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/release_gate.py" \
  --spec "$DIR/spec.json" --state "$DIR/state.json" --repo .
```

If `rollback_required: true`, draft `$DIR/rollback.md` with revert steps and a verification signal. Confirm with the user and rerun with `--rollback-plan`. After exit `0`, follow `$PLUGIN_ROOT/skills/compound-learning/SKILL.md` with `--kind feature` to import outcomes and propose guardrails.
