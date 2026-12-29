---
name: fix-bug
description: Fix or resume a bug with a baseline reproduction, a minimal change, regression verification, grounded review and approval before commit. Inspect saved bug status.
---

# Fix a bug

Run gates as black-box CLIs from the target repo root. Substitute the bug slug.

```bash
PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
DIR=".harness/bugs/<slug>"
```

For a status request or resume, check saved progress first.

```bash
python3 "$PLUGIN_ROOT/scripts/workflow.py" status --repo . --bug "<slug>"
```

Report the blocker or step and next action in one line. Stop for status-only requests. Resolve `inspect` errors. Follow `verify-ac` for `replan`. Resume only with verified reproduction on the saved baseline. Never reinitialize state. Require every gate to pass.

## 1. Reproduce on baseline

Trace read-only. **Before fixing anything, require baseline `repro_gate.py` exit `0` and `repro_verified: true`.** Write only a minimal failing test first. Name it by path, pytest selector or dotted module. For opaque commands add `--repro-test <changed-test-file>` per test. Limit `--allowed-path` to root-cause files.

For a bug in a test or its helper, add `--test-only`. Keep both commands. The changed reproduction is included automatically. List only additional existing test files via `--allowed-path`. Preserve the failing assertion when fixing the test.

```bash
python3 "$PLUGIN_ROOT/skills/fix-bug/scripts/repro_gate.py" \
  --repo . --repro-cmd "<failing-test-command>" \
  --expected-failure-regex "<specific-error-or-assertion>" \
  --out "$DIR/repro.json" --emit-spec "$DIR/spec.json" --slug "<slug>" \
  --title "<short bug title>" --problem "<root cause>" --allowed-path "<file-to-fix>" \
  --regression-cmd "<full-test-suite-command>" --max-diff-lines 200
```

For production bugs without a possible unit test, replace the command and regex with `--runtime-repro "$DIR/runtime-repro.json"` containing concrete `proof` (15+ characters) and ISO `recorded_at`. On exit `2`, correct the repro or premature edits. Preserve user work.

After a successful lock, initialize once with the failing test in place.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
  --spec "$DIR/spec.json" --repo . --allow-dirty --init-state "$DIR/state.json"
```

## 2. Fix and guard

Apply the smallest root-cause fix within `allowed_paths`. Remove incidental changes. Stay within a single slice of 200 diff lines by default.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/slice_guard.py" \
  --spec "$DIR/spec.json" --slice SLICE-1 --repo . --state "$DIR/state.json" \
  --max-retries 3 --out "$DIR/slice-guard-SLICE-1.json"
```

Resolve blockers before proceeding. On exit `4` from the guard or verification, stop. Follow the escalation and recovery steps in `verify-ac` for the shared three-failure limit.

## 3. Verify

Follow `$PLUGIN_ROOT/skills/verify-ac/SKILL.md` for the bug directory. For runtime bugs start with `--begin-evidence`, then include evidence and confirmation flags when verifying.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/verify_gate.py" \
  --spec "$DIR/spec.json" --slice SLICE-1 --repo . --state "$DIR/state.json" \
  --max-retries 3 --out "$DIR/verification-SLICE-1.json"
```

Require exit `0`, `all_passed: true` and passing reproduction and regression checks.

## 4. Review

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/spec_gate.py" \
  --spec "$DIR/spec.json" --slice SLICE-1 --export-pr-context "$DIR/pr-context-SLICE-1.json"
```

Follow `$PLUGIN_ROOT/skills/review-changes/SKILL.md` with `--scope working --mode self --skip-checks --pr-context-file "$DIR/pr-context-SLICE-1.json" --slice-guard-report "$DIR/slice-guard-SLICE-1.json"`. Save JSON via `synthesize.py --format json --out "$DIR/review-SLICE-1.json"`. On exit `4`, correct incomplete reviews and rerun synthesis. Fix blockers and repeat steps 2–4 after edits. Require synthesis exit `0` and `complete: true`.

## 5. Gate #2 · Commit approval and release

On `standard` tier write `$DIR/notes-SLICE-1.json` with `assumptions`, `mental_model` and `key_invariant`. On `small` omit `--notes` if unused. Set `MESSAGE` to the proposed commit message.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/audit_brief.py" \
  --spec "$DIR/spec.json" --slice SLICE-1 --slice-guard "$DIR/slice-guard-SLICE-1.json" \
  --verification "$DIR/verification-SLICE-1.json" --review "$DIR/review-SLICE-1.json" \
  --notes "$DIR/notes-SLICE-1.json" --repo . --max-attention 3 \
  --commit-message "$MESSAGE" --format markdown
```

Present inline Markdown by default. Only on explicit request for HTML add `--brief-out "$DIR/commit-brief-SLICE-1.html"` and link it. If the filename is taken, retry with an unused name. Otherwise save no brief. On failure show the blocker and next action. Require exit `0`. In chat summarize symptom → cause → fix, regression evidence, review, risk and proposed message. Ask once whether to commit this fix. Stop for the answer.

Only after explicit approval, stage just the reviewed changes. Preserve unrelated staged work. Repeat the brief with **`--check-index`** without `--brief-out`. Require exit `0` immediately before committing. For stale reports or changed content, repeat steps 2–4 and renew approval. After commit, record the full HEAD and check release readiness.

```bash
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/release_gate.py" \
  --repo . --state "$DIR/state.json" --mark-committed SLICE-1 --commit-sha "$(git rev-parse HEAD)"
python3 "$PLUGIN_ROOT/skills/build-feature/scripts/release_gate.py" \
  --spec "$DIR/spec.json" --state "$DIR/state.json" --repo .
```

If `rollback_required: true`, draft `$DIR/rollback.md` with revert steps and a verification signal. Rerun with `--rollback-plan`. After exit `0`, follow `$PLUGIN_ROOT/skills/compound-learning/SKILL.md` with `--kind bug`.
