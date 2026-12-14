---
name: pr-review
description: Orchestrate a deterministic, token-bounded code review across local uncommitted changes, local branches, or teammates' PRs. Runs preflight.py (checks + diff slicing + budget guard), executes atomic lenses (fast 1-pass or deep isolated), and runs synthesize.py (schema/citation grounding + dedupe + self/teammate gating).
---

# PR & Local Change Review Orchestrator

## Plugin Root
Use `PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"`.

## Hard Rules (Non-Negotiable)
1. **Black-box CLIs:** NEVER read `preflight.py` or `synthesize.py` source code, build scratch git repos, or improvise manual `git diff` workarounds.
2. **Zero raw diff in parent context:** Run `preflight.py --out-dir /tmp/review-run` (it prints tiny `manifest.json` directly to `stdout`). NEVER read `full-review-input.json` or `slices/*.json` in the parent context.
3. **Hard stop on exit code `3` (`DIFF_TOO_LARGE`):** STOP immediately with **zero** follow-up shell calls (no subagents, no CI/test probes). Report `total_diff_lines`, `approx_tokens`, `skipped_files`, and `largest_files`, suggest `--paths <dir>`, and wait for the user.
4. **Never skip Layer 1 or Layer 3 scripts:** Routing, grounding, deduplication, and `self`/`teammate` gating MUST run through `preflight.py` and `synthesize.py`.
5. **Single-turn subagent discipline:** Every subagent analyzes **only** its provided JSON diff (at most 1 targeted read if strictly needed for a blocking bug) and returns raw JSON directly without writing extra files.
6. **Never auto-post to GitHub:** Present the grounded Markdown report to the user first.

---

## Procedure (Target: 3 Parent Turns in Fast Mode)

### Step 1: Layer 1 Pre-Flight & Diff Slicing (1 Tool Call)
Run against local work (`--scope working` defaults to `--base HEAD`; use `--scope branch --base main` for a full branch, `--paths <dir>` / `--ignore <glob>` to narrow, `--skip-checks` when checks already ran) **or** a GitHub PR (`--pr <num>`, defaults to `--mode teammate` and skips local checks):

```bash
PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"

# Local uncommitted / branch review:
python3 "$PLUGIN_ROOT/skills/pr-review/scripts/preflight.py" \
  --repo . --scope working --mode self --max-lines 1200 \
  --title "<title>" --description "<desc>" --ac "<criterion>" \
  --out-dir /tmp/review-run

# Or GitHub PR review (teammate mode by default via gh CLI):
python3 "$PLUGIN_ROOT/skills/pr-review/scripts/preflight.py" \
  --repo . --pr <PR_NUMBER_OR_URL> --max-lines 1200 --out-dir /tmp/review-run
```

- **Exit `3`:** Stop immediately (Rule 3).
- **Exit `2`:** In `self` mode, report failing checks from `manifest.json` and stop unless the user asks to continue.
- **Exit `0`:** Continue to Step 2.

### Step 2: Run Atomic Review Lenses (1 Tool Call)
Read `diff_scope.recommended_skills` from Step 1 `stdout`. If empty, report no reviewable changes and stop.

Pass this compact output shape inline to avoid an extra schema-read turn:
```json
{"schema_version":"1.0","skill_name":"<skill>","status":"pass|issues_found|not_applicable","findings":[{"id":"PREFIX-01","severity":"blocking|suggestion|nit","confidence":0.9,"file":"<changed_file>","line_range":[10,15],"symbol":"fn_or_null","title":"...","evidence":"...","recommended_action":"...","teammate_phrasing":"..."}]}
```

- **Fast mode (default for `working`/`staged`/`unstaged` unless `--deep`):** Spawn **1** fresh read-only fast-tier subagent (e.g., Sonnet / mini) on `full_input_path` applying all `recommended_skills` lenses (`$PLUGIN_ROOT/skills/<lens>/SKILL.md`), returning a JSON array `[ReviewOutput, ...]`.
- **Deep isolated mode (default for `branch`/`pr`/`teammate` or `--deep`):** Spawn 1 fresh read-only subagent per `skill` in parallel using **only** `skill_slices[skill].path` and `$PLUGIN_ROOT/skills/<skill>/SKILL.md` (fast-tier for `readability-review` and `spec-alignment-review`).

### Step 3: Layer 3 Synthesis & Report (1 Tool Call)
Save returned JSON to `/tmp/review-run/findings.json` and print grounded Markdown directly to `stdout`:

```bash
python3 "$PLUGIN_ROOT/skills/pr-review/scripts/synthesize.py" \
  --input /tmp/review-run/manifest.json \
  --findings /tmp/review-run/findings*.json \
  --format markdown
```

Present the Markdown directly (plus a 1-line note of `skipped_files`). Exit `2` = blocking findings remain; exit `0` = clean. Never invent a blended score or chase infinite nit loops.
