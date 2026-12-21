---
name: verify-ac
description: Verify every acceptance criterion in the current slice before review. Run commands, collect runtime evidence tied to the working tree, and request confirmation for manual checks.
---

# Verify acceptance criteria

Use the target repository root. Set `DIR=.harness/features/<slug>` for a feature or `DIR=.harness/bugs/<slug>` for a bug. Set `SLICE` to the active ID, such as `SLICE-1`.

```bash
PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
```

## 1. Collect runtime evidence

Skip this step when the slice has no `runtime_evidence` criteria. Otherwise start a run **before** exercising the behavior.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/verify_gate.py" \
  --spec "$DIR/spec.json" --slice "$SLICE" --repo . --state "$DIR/state.json" --max-retries 3 --begin-evidence
```

This only starts collection. It does not verify any criterion. Keep the returned `run_id`. Starting another run for this slug and slice invalidates prior records. After a spec or code change, or after an hour, start over and repeat the observations.

Exercise the running system and write one record per runtime AC in `$DIR/evidence-$SLICE.json`. Use the actual observation time with timezone, and keep any supporting files under `.harness/`. Record `FAIL` for a failed observation. Never relabel old evidence or copy an expected value as the observation.

```json
[
  {
    "ac_id": "AC-2",
    "run_id": "<returned run_id>",
    "outcome": "PASS",
    "observed_value": "200 duplicate=true calls=1",
    "proof": "Two POSTs with key k1 returned HTTP 200 and produced one charge in the ledger.",
    "artifact_path": null,
    "recorded_at": "<actual ISO-8601 timestamp with timezone>"
  }
]
```

For an AC with `expected_runtime_value`, the observed string must match exactly. Otherwise omit `observed_value` and show the user the narrative proof for confirmation. Require concrete proof of at least 15 characters in both cases.

## 2. Confirm manual and narrative results

For each `manual` AC or runtime AC without an expected value, ask the user to verify the behavior in `evidence_prompt`. Only after explicit confirmation add `--manual-confirmed AC-ID` for that criterion. Never self-confirm or use confirmation to override a failed check.

## 3. Verify the slice

Omit `--evidence` when there are no runtime ACs. Include the confirmation flags from step 2.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/verify_gate.py" \
  --spec "$DIR/spec.json" --slice "$SLICE" --repo . --state "$DIR/state.json" --max-retries 3 \
  --evidence "$DIR/evidence-$SLICE.json" \
  --out "$DIR/verification-$SLICE.json" --format markdown
```

The guard and verification share a limit of three failed invocations per slice. Each failed verification counts once, even if multiple ACs fail. Successful checks and evidence setup leave the count unchanged.

- Exit `0` with `all_passed: true` from step 3 allows review.
- On exit `2`, inspect the failing ACs. If you edit code, restart at the slice guard. For missing proof, gather the evidence before retrying.
- On exit `4` from either gate, stop. Preserve the working tree and show the failure to the user. Ask whether to narrow the slice, move extra work to a separate plan, revise the spec, or revert. Keep existing slice IDs and order for this recovery path. Resume only after the user chooses a new plan. Reconfirm any changed feature spec.
- Resolve input and execution errors before proceeding.

## 4. Reopen a blocked slice

Only after the user approves a revised plan to continue, reopen the current blocked slice. For bugs replace `--feature` with `--bug`.

```bash
python3 "$PLUGIN_ROOT/scripts/workflow.py" retry --repo . --feature "<slug>" --slice "$SLICE" --confirmed
```

This preserves earlier failure totals and other slices. On error inspect the checkout and saved plan. Never reset state by hand or reinitialize to bypass the limit. Apply the approved changes and restart at the guard.
