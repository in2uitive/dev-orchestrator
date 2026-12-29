# dev-orchestrator

[![CI](https://github.com/in2uitive/dev-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/in2uitive/dev-orchestrator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

**Spend less time supervising your coding agent.**

dev-orchestrator is a plugin for **Claude Code** and **Codex**. You approve the feature plan before coding starts. For each change, the agent shows what passed, what an independent reviewer found and what could still go wrong. It asks for your approval before staging and committing.

[See both approval gates](#what-you-decide) · [Quick start](#quick-start) · [Workflow diagram](#how-it-works) · [Reference](#reference)

## Why use dev-orchestrator?

You can ask either agent to plan, test and review a change in one prompt. The plugin checks that the results still apply to the code you’re about to commit, so you can make that decision without piecing together a long chat.

| A direct prompt in Claude Code or Codex | What dev-orchestrator adds |
|---|---|
| “Follow the plan I approved.” | Records the exact plan you approved and asks again if it changes. |
| “Keep the change in scope.” | Checks edited files against the paths in your plan. |
| “Make sure it works.” | Checks each acceptance criterion against a test result, runtime observation or manual confirmation. |
| “Get a second opinion.” | Blocks commit approval if a required review is missing, even when completed reviews found no issues. |
| “Commit only what I reviewed.” | Compares the staged files and their contents with the reviewed version. |
| “Pick up where we left off.” | Checks the plan revision, branch and latest commit against saved progress before resuming. |

### What if the code changes after review?

You approve a checkout fix after a test shows that four simultaneous requests with the same retry key create **one charge record**. Then someone edits `src/ledger.py` and moves the duplicate check outside the lock. Two requests could now record the same charge.

**The workflow stops before committing.** The final check detects that the code changed after review. The agent must recheck the scope, verify the behavior and get a fresh review before asking you to approve the revised code.

### When is it worth using?

- **A feature with costly edge cases** · Use `build-feature` to agree on the behavior and how to test it.
- **A recurring bug** · Use `fix-bug` to reproduce the failure and verify the fix.
- **An existing diff** · After [installation](#quick-start), run `review-changes` on its own. You can skip project setup.

For a typo or another change you can verify at a glance, a direct prompt is usually enough.

## What you decide

Suppose you ask `build-feature` to prevent duplicate charges in a test checkout.

> When several requests arrive with the same retry key, return success to every caller and record just one charge.

These examples summarize a Codex test run. By default, each brief appears as **Markdown in chat** and asks for one decision.

### Gate #1 · Spec approval

**I recommend tracking retry keys in memory and locking each ledger during updates.** This prevents duplicate records while the ledger is running. Protection across restarts would require persistent storage.

| Criterion | Expected behavior | How we’ll check |
|---|---|---|
| AC-1 | Every valid request returns `200`. Keys `B, A, B, C, A` leave records `B, A, C` in that order. | Unit test |
| AC-2 | Two ledgers can each record the same key once. | Unit test |
| AC-3 | Four simultaneous requests with one key produce four successes and one record. | Run `python3 -B probe.py` |

**Scope** · One independently testable change (a *slice*) covers all three criteria in `src/ledger.py` and `tests/test_ledger.py`. Key validation, persistent storage and real payments are out of scope.

**Do you approve these criteria and this slice for spec revision `8932083b301a`?**

---

*After you approve the plan, the agent writes tests, implements the change, verifies the results and requests an independent review. An incomplete review blocks Gate #2 until the agent collects the missing evidence.*

### Gate #2 · Commit approval

**I recommend committing this slice.** Four simultaneous retries now create one charge record, and every caller still gets a successful response.

| Measured result | Before | After |
|---|---:|---:|
| Concurrent requests | 4 | 4 |
| Successful responses | 4 | 4 |
| Charge records | 4 | **1** |

**Verification** · Only the two planned files changed. Unit tests passed for AC-1 and AC-2. A separate runtime probe measured the results above for AC-3.

**Review** · An independent reviewer found no issues with spec alignment, readability, edge cases or test integrity. The review skipped project checks.

**Remaining risk** · A retry after a restart or on a different ledger can create another record. Each ledger keeps its own history in memory.

**Proposed commit** · `fix(checkout): deduplicate concurrent retries per ledger`

**Do you approve committing this slice with that message?**

---

Gate #1 covers that version of the plan. If the spec changes, you’ll see it again for approval. **Each slice needs its own Gate #2 approval.** After you approve, the agent stages only the reviewed changes and checks that the staged content still matches the review before committing.

No separate brief file is created by default. To share a snapshot, ask “Export the spec brief as HTML” or “Give me HTML for both gates.”

## Quick start

You’ll need Git, Python 3.10+ and Claude Code or Codex. Keep the clone in place because the installer links to it.

### 1. Install and check the links

```bash
git clone https://github.com/in2uitive/dev-orchestrator.git
cd dev-orchestrator
python3 scripts/install.py --all
python3 scripts/install.py --check --all
```

For just one agent, replace `--all` in both commands with `--claude` or `--codex`.

**For a standalone review**, [skip to step 3](#3-choose-a-workflow). If no project checks are configured, the review marks them as skipped.

### 2. Set up your project

From the plugin directory, replace the path below with the Git repository you want to work on.

```bash
python3 scripts/init_repo.py --repo /path/to/your-project
```

This detects project checks, creates `.dev-orchestrator.json` and adds `.harness/` to `.gitignore` if needed. Review the setup changes and commit them before starting a feature. Feature planning expects at least one commit and a clean working tree.

### 3. Choose a workflow

From the **target project**, start Codex or run `claude --plugin-dir "$HOME/.agents/dev-orchestrator"` to load the Claude Code commands below. For a feature or bug, follow the command with a short description of the behavior you want.

| Goal | Claude Code | Codex |
|---|---|---|
| Plan and build a feature | `/dev-orchestrator:build-feature` | `$build-feature` |
| Review local changes, including new files | `/dev-orchestrator:review-changes --scope working` | `$review-changes --scope working` |
| Reproduce and fix a bug | `/dev-orchestrator:fix-bug` | `$fix-bug` |

`fix-bug` starts with a verified reproduction and uses Gate #2 before committing. A standalone `review-changes` reports findings without granting approval or posting to GitHub.

## How It Works

![dev-orchestrator animated workflow for build-feature, review-changes, and fix-bug](./assets/dev-orchestrator-flow.svg)

[View the GIF](./assets/dev-orchestrator-flow.gif)

## Reference

<details>
<summary><strong>Installation options and upgrades</strong></summary>

Run installation commands from the plugin directory. The shared link is `~/.agents/dev-orchestrator`. Codex discovers the skills under `~/.agents/skills/`.

| Task | Command |
|---|---|
| Preview setup in a project | `python3 scripts/init_repo.py --repo /path/to/your-project --dry-run` |
| Check Codex links as JSON | `python3 scripts/install.py --check --codex --json` |
| Check Claude Code links | `python3 scripts/install.py --check --claude` |
| Install just the three workflows and the temporary alias for Codex | `python3 scripts/install.py --codex --meta-only` |
| Remove matching links for both agents | `python3 scripts/install.py --uninstall --all` |

The installer checks every selected destination before linking. A missing, broken or conflicting link makes `--check` exit with code 1. Use the same selection flags when installing and checking. Uninstalling one agent keeps the shared root while the other needs it.

If your project already has `.dev-orchestrator.json`, inspect it before rerunning setup. The initializer preserves an existing configuration unless you pass `--force`.

**Claude Code** · To load a checkout without running the installer, start `claude --plugin-dir /path/to/dev-orchestrator` from your project. Use `/reload-plugins` to pick up plugin changes.

**Codex** · If the skill picker shows qualified names, select `dev-orchestrator:review-changes`. For plain-text CLI prompts, add “Load the named skill before inspecting the repository.”

**Upgrading from `pr-review`** · Rerun `python3 scripts/install.py` with your original flags, including `--meta-only` if used. Claude Code users can reload the updated plugin. The temporary aliases `$pr-review` and `/dev-orchestrator:pr-review` accept the same options as `review-changes`. The old `skills/pr-review/scripts/` paths for `preflight.py` and `synthesize.py` still work. Use `skills/review-changes/scripts/` for new integrations.

</details>

<details>
<summary><strong>Review scope and project checks</strong></summary>

The [review-changes skill](skills/review-changes/SKILL.md) accepts the same options with `/dev-orchestrator:review-changes` in Claude Code or `$review-changes` in Codex.

| Changes | Options |
|---|---|
| Working tree, including untracked files | `--scope working` |
| Staged changes | `--scope staged` |
| Unstaged changes to tracked files | `--scope unstaged` |
| Commits on the current branch since it diverged from `main` | `--scope branch --base main` |
| GitHub pull request | `--pr 123` |

GitHub pull request reviews use `gh` and skip local project checks by default.

- Set a positive `timeout_seconds` per check in [.dev-orchestrator.json](.dev-orchestrator.example.json). The default is 120 seconds. Preflight validates config before running checks. A timeout records 124 and a missing executable records 127. Other checks still run, and any failure returns preflight exit 2.
- Local review includes up to 4,096 serialized characters of standards excerpts with file and line references in the combined input and the conventions lens. Use `--no-standards` to omit them. Reviews of GitHub PRs and supplied patches exclude local standards.

</details>

<details>
<summary><strong>Approval briefs and optional HTML exports</strong></summary>

The workflow saves the spec, state and evidence needed to verify your changes. The agent shows a Markdown table when you ask for a visual comparison. Only an explicit HTML request creates a page, and only for the requested gate. Approvals happen in the agent session.

| Brief | Default workflow output | Add for an HTML snapshot |
|---|---|---|
| [Gate #1 · Spec approval](skills/build-feature/scripts/spec_gate.py) | `--format markdown` at validation | `--brief-out "$DIR/spec-brief.html"` |
| [Gate #2 · Commit approval](skills/build-feature/scripts/audit_brief.py) | `--format markdown` with the proposed commit message | `--brief-out "$DIR/commit-brief-$SLICE.html"` |

Here `DIR` is the feature or bug directory and `SLICE` is the current slice ID. Direct calls to `spec_gate.py` default to JSON for automation. Omit `--brief-out` on the final `--check-index` run.

- Choose an unused filename for each snapshot, including the optional Markdown or JSON copy from `audit_brief.py --out`. If two writers choose the same name, only the first succeeds.
- Keep exports under the ignored `.harness/` directory or outside the repository. Check for private paths, commands and evidence before sharing.
- File exports require hard links and directory-relative operations with symlink protection. If those are unavailable, use the inline brief.

</details>

<details>
<summary><strong>Find and resume work</strong></summary>

Resume a feature with `$build-feature --resume checkout` in Codex or `/dev-orchestrator:build-feature --resume checkout` in Claude Code. Replace `checkout` with your feature’s slug. After a slice is committed, you can start a fresh session or run `/clear` in Claude Code before resuming.

From the target Git repository root, list local workflows or select one by slug. These status commands inspect Git and saved reports without running the project's checks, changing progress or granting approval.

```bash
PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
python3 "$PLUGIN_ROOT/scripts/workflow.py" status
python3 "$PLUGIN_ROOT/scripts/workflow.py" status --feature checkout --format json
python3 "$PLUGIN_ROOT/scripts/workflow.py" status --bug div-zero
```

The report shows the branch, committed slices, failures, report freshness and suggested next step. Exit 0 means the report could be produced, including when the next step is to fix a failure. Exit 2 flags an inconsistent checkout or unreadable progress. Restore the recorded branch and HEAD or reconcile the handoff before resuming.

Keep `.harness/` local and ignored by Git. Feature artifacts live under `.harness/features/<slug>/` and bug artifacts under `.harness/bugs/<slug>/`. The guard and local review exclude this directory. See [build-feature](skills/build-feature/SKILL.md) and [fix-bug](skills/fix-bug/SKILL.md) for full commands.

**Upgrading an in-progress workflow** · Keep `state.json`. Regenerate old guard, verification and review reports and restart any open runtime evidence collection. Snapshots track file contents independently of staging, including untracked files that Git doesn’t ignore. If older specs omitted tests, add them and reconfirm the feature plan.

</details>

<details>
<summary><strong>Plan, verify and retry a slice</strong></summary>

The agent follows [spec-to-ac](skills/spec-to-ac/SKILL.md) for planning, [tdd-slice](skills/tdd-slice/SKILL.md) for implementation and [verify-ac](skills/verify-ac/SKILL.md) for verification. A slice is a change you can test, review and commit on its own.

- **Scope.** List every intended change, including tests and both sides of renames, in `allowed_paths` as repo-relative file or directory paths. Bug reproduction detects changed tests named by file, pytest selector or dotted module. For an opaque runner, pass `--repro-test tests/test_calc.py` for each relevant test along with the source `--allowed-path`.
- **Test-only fixes.** If the bug is in a test or its helper, add `--test-only` to the `repro_gate.py --emit-spec` command. Name the changed failing test in `--repro-cmd` or via `--repro-test`, and supply `--regression-cmd`. The spec includes the reproduction automatically. Use `--allowed-path` only for additional existing test files, such as `src/test/fake-clock.ts`. Production files, directories, symlinks and runtime-only evidence are excluded. The normal guard, review and approval steps still apply.
- **Approval.** After user confirmation, record the exact revision presented with `spec_gate.py --spec SPEC --record-approval STATE SPEC_SHA256`. On resume run `spec_gate.py --spec SPEC --check-approval STATE` before editing. Revalidate changed specs without `--init-state`. The managed guard and verification check the saved branch, HEAD, slice order and feature approval or baseline bug proof first.
- **Runtime evidence.** Start with `verify_gate.py --spec SPEC --slice ID --repo . --state STATE --begin-evidence`. Within one hour, verify against the same spec, slice and worktree with `--evidence FILE`. Every observation needs the run ID, AC ID, timezone-aware timestamp, proof and explicit outcome. A pass requires an exact match against `expected_runtime_value` or human confirmation of narrative evidence. The gate checks the submitted observation but cannot authenticate the person providing it.
- **Retry limit.** Pass the same `--state STATE --slice ID --max-retries 3` to `slice_guard.py` and `verify_gate.py`. Each failed invocation counts once. A successful check leaves the count intact. The third failure blocks both gates with exit 4. Standalone checks without state do not track retries.

After the user approves a revised plan for a blocked slice, confirm any changed feature spec again. Reopen only the current slice, preserving its earlier failure total. Use `--bug` for a bug fix. See [verify-ac](skills/verify-ac/SKILL.md) for recovery and the evidence format.

```bash
PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
python3 "$PLUGIN_ROOT/scripts/workflow.py" retry --feature checkout --slice SLICE-1 --confirmed
```

</details>

<details>
<summary><strong>Review, commit and release a slice</strong></summary>

1. After edits, rerun the guard, verification and working-tree review with `--slice-guard-report`. Run `preflight.py --new-run` for a private directory. Write the response array to its `findings_path` and pass the matching `manifest_path` to synthesis. Supply one valid response per recommended skill. Missing, duplicate, unexpected, invalid or ungrounded results leave the review incomplete.
2. Run `audit_brief.py` with the guard, verification and review reports. After explicit commit approval, stage just the reviewed files. Repeat the check with `--check-index` and omit `--brief-out`. This requires a nonempty index change matching the reviewed paths and contents. Partial staging, extra staged files and special index flags on reviewed files block the commit. The brief never stages or commits anything.
3. After committing, pass the full current HEAD to `release_gate.py --state STATE --mark-committed ID --commit-sha "$(git rev-parse HEAD)"`. Each slice must advance Git history. A repeat of the latest successful handoff is safe. The release gate examines changes from baseline to HEAD, including deleted paths. An optional `--diff-file` adds to this risk scan.
4. After release checks pass, import local outcomes once per workflow, slice, commit and event type. A repeated import skips events already recorded. See [compound-learning](skills/compound-learning/SKILL.md) for finding decisions and guardrail proposals.

```bash
PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
RETRO="$PLUGIN_ROOT/skills/build-feature/scripts/retro_log.py"
python3 "$RETRO" --action ingest-workflow --kind bug --slug div-zero
python3 "$RETRO" --action stats --kind bug --format markdown
```

</details>

<details>
<summary><strong>Architecture and skills</strong></summary>

The [Claude Code manifest](.claude-plugin/plugin.json) identifies the plugin. Each workflow uses `SKILL.md` instructions, [JSON Schema contracts](contracts/) and Python scripts that run with the standard library.

| Component | Responsibility |
|---|---|
| [build-feature](skills/build-feature/SKILL.md) | Coordinate planning, implementation, review, per-slice commits and release. |
| [fix-bug](skills/fix-bug/SKILL.md) | Verify a reproduction on the baseline, then check the fix and its regression test. |
| [review-changes](skills/review-changes/SKILL.md) | Select review skills, check findings against changed lines and combine the results. |
| [compound-learning](skills/compound-learning/SKILL.md) | Use local workflow history to identify recurring problems and propose guardrails. |
| [shared](shared/) | Handle Git changes, configuration, risk detection, snapshots and brief rendering. |
| [scripts](scripts/) | Install skills, initialize projects and manage saved progress. |
| [evals](evals/) | Provide disposable projects, live evaluations and a [manual audit checklist](evals/AUDIT_CHECKLIST.md). |
| [pre-PR hook](hooks/pre_pr_gate.py) | Check readiness before opening a pull request. |

Reviews check [readability](skills/readability-review/SKILL.md), [spec alignment](skills/spec-alignment-review/SKILL.md), [edge cases and invariants](skills/edge-case-and-invariant-review/SKILL.md) and [test integrity](skills/test-integrity-review/SKILL.md). Depending on the diff, they may also check [security and hygiene](skills/security-and-hygiene-review/SKILL.md), [repository conventions](skills/repo-conventions-review/SKILL.md) and [performance and cost](skills/performance-and-cost-review/SKILL.md).

</details>

<details>
<summary><strong>Gate scripts and exit codes</strong></summary>

Exit 0 means the requested operation succeeded. The codes below describe the main workflow outcomes. Invalid arguments and file errors can also stop a command.

| Script | When it stops |
|---|---|
| `install.py --check` | Exit 1 for missing, broken or conflicting installation links. |
| `init_repo.py` | Exit 2 for an existing configuration or failed checks with `--verify-checks`. Detects Python, Node.js, Go and Rust projects. |
| `workflow.py` | Exit 2 for inconsistent progress or a rejected retry. |
| `spec_gate.py` | Exit 2 for an invalid spec, missing criteria coverage, baseline problems or an approval that doesn’t match the revision. |
| `slice_guard.py` | Exit 2 for scope, size or test integrity violations. Complexity warnings block with `--strict-complexity`. Exit 4 at the shared retry limit. |
| `verify_gate.py` | Exit 2 for unmet command, runtime or manual checks. Use `--manual-confirmed AC-ID` only after a person verifies that criterion. Exit 4 at the shared retry limit. |
| `preflight.py` | Exit 2 for failed project checks or a mismatched guard report. Exit 3 when the diff exceeds `--max-lines`. Narrow the review with `--paths`. |
| `synthesize.py` | Exit 2 for a complete review with blockers. Exit 4 for incomplete reviews. It checks citations, merges overlapping findings with matching titles and actions, and applies the selected review mode. |
| `audit_brief.py` | Exit 2 for stale, failed or incomplete reports, a staged mismatch, or missing `--notes` on the `standard` tier. |
| `release_gate.py` | Exit 2 for unfinished slices or an inadequate or missing rollback plan on high-risk changes. Use `--rollback-plan FILE` for changes such as migrations, API contracts, authentication, billing and infrastructure. |
| `repro_gate.py` | Exit 2 when baseline proof is missing or production files changed too early. Supply a failing test with `--repro-cmd` or timestamped evidence with `--runtime-repro`. |
| `retro_log.py` | Exit 1 on errors recording or summarizing outcomes in `.harness/telemetry.jsonl`. |

</details>

<details>
<summary><strong>Tests and live evaluations</strong></summary>

Run these commands from the plugin directory. The unit tests and static audits run offline. Live evaluations use your signed-in CLI and consume model quota.

```bash
# Offline unit tests and static skill audits
python3 -m unittest discover -s tests -v

# Live review of a two-slice feature and a reproduced bug
python3 evals/run_lifecycle.py --agent claude --model sonnet
python3 evals/run_lifecycle.py --agent codex

# Separate behavioral probes of agent tool use
python3 evals/run_evals.py --agent claude --scenario all --model sonnet
python3 evals/run_evals.py --agent codex --scenario all

# Exercise the temporary alias with a real reviewer and the diff budget stop
python3 evals/run_evals.py --agent claude --scenario review_grounding --review-skill pr-review --model sonnet
python3 evals/run_evals.py --agent codex --scenario exit3_stop --review-skill pr-review
```

**Live review commands**

Run either review scenario with `--agent claude` or `--agent codex`. The default skill is `review-changes`. With `--review-skill pr-review`, the grader also verifies that the alias loaded the primary instructions before preflight.

The `review_grounding` scenario expects one reviewer between preflight and synthesis, a working-tree review of the fixture, and a blocking finding on the changed lines. Claude Code also exposes the reviewer's file reads, so the grader checks that it read every recommended skill. The `exit3_stop` scenario expects an oversized diff to stop the review before any reviewer launches or follow-up shell calls. Both scenarios check for direct reads of gate scripts or raw diffs by the parent. Use `--out report.json` for the checks or `--keep-sandboxes` to inspect the temporary review files.

**Live lifecycle reviews**

Choose `--workflow feature` or `--workflow bug` for a single workflow. A complete run makes three review calls per provider. It checks the inline spec brief, two feature commit briefs and a bug fix brief, including a measured concurrency check. Each has a 180-second timeout by default, adjustable with `--timeout`.

The test driver creates disposable Git repositories, writes the fixture changes and tests, and exercises approval, verification, staging, commit, release and local telemetry. It sends each synthetic review input, its recommended skill instructions and the output schema to a fresh reviewer with an empty working directory. Claude Code runs without tools. Codex runs in read-only mode. The reviewer supplies all findings. There is no fallback to canned passes.

Use `--out PATH` with an unused filename to keep the lifecycle JSON results. Only `--brief-dir NEW_DIRECTORY` requests HTML exports. The JSON report may share that directory with the HTML briefs if it has a distinct filename.

Exit 0 means every selected workflow completed with all requested reviews. Exit 2 means a workflow failed. Check the report's `gates`, `reviews` and `failures` for the stopping point, original responses, and synthesis results. Synthesis stops on both blockers and incomplete reviews. Review credentials and live model calls are unnecessary for CI.

</details>

## License

[MIT](./LICENSE)
