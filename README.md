# dev-orchestrator

[![CI](https://github.com/in2uitive/dev-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/in2uitive/dev-orchestrator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

A modular, deterministic, **token-bounded** engineering harness built on the open **`agentskills.io` (`SKILL.md`)** standard, packaged natively as a **Claude Code plugin** (`.claude-plugin/plugin.json`), with language-neutral **JSON Schema contracts** and zero-dependency **Python 3** CLI scripts.

Houses **three composable meta-systems** built from reusable atomic skills:
1. **`build-feature`** — End-to-end solo-developer feature loop: `Scope/AC/Slices → Per-Slice TDD + Atomicity/Complexity Guardrails → Default-FAIL AC Evaluation → review-changes → Risk-Triggered Release & Guardrail Promotion`.
2. **`review-changes`** — Review working-tree changes, staged or unstaged files, branch diffs, and GitHub pull requests.
3. **`fix-bug`** — Root-cause debug loop: `Mandatory Failing Repro Lock (repro_gate.py) → Tight Blast-Radius Fix (slice_guard.py) → Regression Proof (verify_gate.py) → review-changes → 1-Screen Audit Brief`.

## How It Works

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="./assets/dev-orchestrator-flow.svg">
  <img src="./assets/dev-orchestrator-flow.gif" alt="build-feature and fix-bug share review-changes. A complete review with no blockers leads to commit approval, a staged check, and release readiness.">
</picture>

[Open the scalable workflow diagram](./assets/dev-orchestrator-flow.svg)

## Architecture

```text
.claude-plugin/plugin.json                     Claude Code plugin manifest
contracts/                                     Language-neutral JSON Schemas (single source of truth)
  ├── review-input.schema.json
  ├── review-output.schema.json
  ├── spec.schema.json
  ├── verification-report.schema.json
  ├── feature-state.schema.json
  └── telemetry.schema.json
shared/                                        Shared Python primitives (git_diff.py, config.py, risk.py)
scripts/                                       Installation (install.py), repo setup (init_repo.py) and workflow status and recovery (workflow.py)
evals/                                         Sandbox setup, audit checklist & headless trace grader (run_evals.py)
hooks/pre_pr_gate.py                           Layer 0 deterministic pre-PR hard gate (exit 2)
skills/
  ├── build-feature/                           Meta-System #1: Solo-developer feature loop
  │   ├── SKILL.md
  │   └── scripts/ (spec_gate.py, slice_guard.py, verify_gate.py, audit_brief.py, release_gate.py, retro_log.py)
  ├── review-changes/                          Meta-System #2: Local changes and GitHub PRs
  │   ├── SKILL.md
  │   └── scripts/ (preflight.py, synthesize.py)
  ├── fix-bug/                                 Meta-System #3: Root-cause bug-fix loop
  │   ├── SKILL.md
  │   └── scripts/ (repro_gate.py)
  ├── spec-to-ac/                              Atomic: Scope, ACs, and vertical slice planner
  ├── tdd-slice/                               Atomic: Test-first slice builder + de-slop pass
  ├── verify-ac/                               Atomic: Default-FAIL runtime/command AC evaluator
  ├── compound-learning/                       Atomic: Telemetry stats & recurring miss -> permanent guardrail promotion
  ├── readability-review/                      Atomic: Cognitive load, complexity & over-abstraction
  ├── spec-alignment-review/                   Atomic: Acceptance criteria fidelity & scope creep
  ├── edge-case-and-invariant-review/          Atomic: Boundary conditions, races & invariants
  ├── test-integrity-review/                   Atomic: Test anti-gaming & failure-path coverage
  ├── security-and-hygiene-review/             Atomic (signal-routed): Auth, injection & secret leaks
  ├── repo-conventions-review/                 Atomic (signal-routed): Repo standards & reuse
  └── performance-and-cost-review/             Atomic (signal-routed): N+1, loops & API/LLM cost
```

## Using in Claude Code & OpenAI Codex

### Quick Start (Install Globally for Claude Code & Codex)
```bash
git clone https://github.com/in2uitive/dev-orchestrator.git
cd dev-orchestrator
python3 scripts/install.py --all            # or --claude / --codex --meta-only
python3 scripts/install.py --check --all    # match the options used for installation

# Bootstrap any target repo (auto-detects checks, generated ignores & .gitignore)
python3 scripts/init_repo.py --repo /path/to/your-target-repo
```

Use `--check --codex --json` for a read-only link report on Codex, or `--check --claude` for Claude. A missing, broken or conflicting link returns exit 1. Installation checks all selected destinations before creating links. Uninstall removes only matching links and keeps the shared root while another installation needs it.

**In Claude Code** (or load directly without installing via `claude --plugin-dir /path/to/dev-orchestrator`):
- Start/resume a solo feature: `/dev-orchestrator:build-feature` (`--resume <slug>` after `/clear`)
- Fix a bug test-first: `/dev-orchestrator:fix-bug`
- Review local changes with `/dev-orchestrator:review-changes --scope working`
- Pick up edits without restarting: `/reload-plugins`

**In OpenAI Codex** (discovers skills in `~/.agents/skills/` and resolves scripts via `~/.agents/dev-orchestrator`):
- Start/resume a solo feature: `$build-feature`
- Fix a bug test-first: `$fix-bug`
- Review local changes with `$review-changes --scope working`. If the skill picker shows plugin-qualified names, select `dev-orchestrator:review-changes`. For plain-text CLI prompts, add “Load the named skill before inspecting the repository.” This helps Codex avoid running Git commands while it is still loading the instructions.

### Choose what to review

The [review-changes skill](skills/review-changes/SKILL.md) accepts the same options with `/dev-orchestrator:review-changes` in Claude Code or `$review-changes` in Codex.

| Changes | Options |
|---|---|
| Working tree, including untracked files | `--scope working` |
| Staged changes | `--scope staged` |
| Unstaged changes to tracked files | `--scope unstaged` |
| Commits on the current branch since it diverged from `main` | `--scope branch --base main` |
| GitHub pull request | `--pr 123` |

**Upgrading from `pr-review`.** Existing Codex users should rerun `python3 scripts/install.py` from the plugin root with their original flags, including `--meta-only` if used. This adds the new skill link and keeps the old one. In Claude Code, run `/reload-plugins` after updating the plugin.

The temporary aliases `$pr-review` and `/dev-orchestrator:pr-review` accept the same options. The previous `skills/pr-review/scripts/` paths for `preflight.py` and `synthesize.py` still work. Use `skills/review-changes/scripts/` for new integrations.

## Find and resume work

From the target Git repository root, list local workflows or select one by slug. These status commands inspect Git and saved reports without running the project's checks, changing progress or granting approval.

```bash
PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"
python3 "$PLUGIN_ROOT/scripts/workflow.py" status
python3 "$PLUGIN_ROOT/scripts/workflow.py" status --feature checkout --format json
python3 "$PLUGIN_ROOT/scripts/workflow.py" status --bug div-zero
```

The report shows the branch, committed slices, failures, report freshness and suggested next step. Exit 0 means the report could be produced, including when the next step is to fix a failure. Exit 2 flags an inconsistent checkout or unreadable progress. Restore the recorded branch and HEAD or reconcile the handoff before resuming.

Keep `.harness/` local and ignored by Git. Feature artifacts live under `.harness/features/<slug>/` and bug artifacts under `.harness/bugs/<slug>/`. The guard and local review exclude this directory. See [build-feature](skills/build-feature/SKILL.md) and [fix-bug](skills/fix-bug/SKILL.md) for full commands.

### Plan and verify a slice

- **Scope.** List every intended change, including tests and both sides of renames, in `allowed_paths` as repo-relative file or directory paths. Bug reproduction detects changed tests named by file, pytest selector or dotted module. For an opaque runner pass `--repro-test tests/test_calc.py` for each relevant test along with the source `--allowed-path`.
- **Approval.** After user confirmation, record the exact revision presented with `spec_gate.py --spec SPEC --record-approval STATE SPEC_SHA256`. On resume run `spec_gate.py --spec SPEC --check-approval STATE` before editing. Revalidate changed specs without `--init-state`. The managed guard and verification check the saved branch, HEAD, slice order and feature approval or baseline bug proof first.
- **Runtime evidence.** Start with `verify_gate.py --spec SPEC --slice ID --repo . --state STATE --begin-evidence`. Within one hour, verify against the same spec, slice and worktree with `--evidence FILE`. Every observation needs the run ID, AC ID, timezone-aware timestamp, proof and explicit outcome. A pass requires an exact match against `expected_runtime_value` or human confirmation of narrative evidence. The gate checks the submitted observation but cannot authenticate the person providing it.
- **Retry limit.** Pass the same `--state STATE --slice ID --max-retries 3` to both gates. Each failed invocation counts once. A successful check leaves the count intact. The third failure blocks both gates with exit 4. Standalone checks without state do not track retries.

After the user approves a revised plan for a blocked slice, confirm any changed feature spec again. Reopen only the current slice, preserving its earlier failure total. Use `--bug` for a bug. See [verify-ac](skills/verify-ac/SKILL.md) for recovery and the evidence format.

```bash
python3 "$PLUGIN_ROOT/scripts/workflow.py" retry --feature checkout --slice SLICE-1 --confirmed
```

### Review and commit

1. After edits, rerun the guard, verification and working-tree review with `--slice-guard-report`. Run `preflight.py --new-run` for a private directory. Write the response array to its `findings_path` and pass the matching `manifest_path` to synthesis. Supply one valid response per recommended skill. Missing, duplicate, unexpected, invalid or ungrounded results leave the review incomplete.
2. Run `audit_brief.py` with the guard, verification and review reports. After explicit commit approval, stage just the reviewed files. Repeat the same brief with `--check-index`. This requires a nonempty index change matching the reviewed paths and contents. Partial staging, extra staged files and special index flags on reviewed files block the commit. The brief never stages or commits anything.
3. After committing, pass the full current HEAD to `release_gate.py --state STATE --mark-committed ID --commit-sha "$(git rev-parse HEAD)"`. Each slice must advance Git history. A repeat of the latest successful handoff is safe. The release gate examines changes from baseline to HEAD, including deleted paths. An optional `--diff-file` adds to this risk scan.
4. After release checks pass, import local outcomes once per workflow, slice, commit and event type. A repeated import skips events already recorded. See [compound-learning](skills/compound-learning/SKILL.md) for finding decisions and guardrail proposals.

```bash
RETRO="$PLUGIN_ROOT/skills/build-feature/scripts/retro_log.py"
python3 "$RETRO" --action ingest-workflow --kind bug --slug div-zero
python3 "$RETRO" --action stats --kind bug --format markdown
```

**Upgrading an in-progress workflow.** Keep `state.json`. Regenerate old guard, verification and review reports and restart any open runtime evidence collection. Snapshots now bind file contents independently of staging, including nonignored untracked files. If older specs omitted tests, add them and reconfirm the feature plan.

### Tune local reviews

- Set a positive `timeout_seconds` per check in [.dev-orchestrator.json](.dev-orchestrator.example.json). The default is 120 seconds. Preflight validates config before running checks. A timeout records 124 and a missing executable records 127. Other checks still run, and any failure returns preflight exit 2.
- Local review includes up to 4,096 serialized characters of standards excerpts with file and line references in the combined input and the conventions lens. Use `--no-standards` to omit them. Reviews of GitHub PRs and supplied patches exclude local standards.

## Key Deterministic Guardrails

| Gate Script | Exit Codes | What It Enforces Deterministically |
|---|---|---|
| `install.py --check` | `0` / `1` | Inspect the selected installation links without writing |
| `workflow.py` | `0` / `2` | Report saved progress or reopen a confirmed blocked slice |
| `spec_gate.py` | `0` / `2` | Valid `spec.json`, non-vague ACs, 100% AC-to-slice coverage, clean git baseline, revision-specific approval checks, exports `pr-context` for `review-changes` |
| `slice_guard.py` | `0` / `2` / `4` | Hard-blocks file-boundary leaks (`allowed_paths`), diff-size cap, and test anti-gaming (`.skip`/deleted assertions); soft-warns function length/nesting/complexity (`--strict-complexity` to hard-block); hard-stops with exit `4` after 3 combined failures |
| `verify_gate.py` | `0` / `2` / `4` | Default-FAIL AC verification (`command` exit code + stdout regex, run-bound `runtime_evidence`, explicit `--manual-confirmed`) |
| `audit_brief.py` | `0` / `2` | Renders 1-screen Human Gate #2 audit brief (Gate Strip, Behavioral Proof, top-3 Attention Map); rejects stale, failing or incomplete reports and enforces `--notes` (`assumptions`, `mental_model`, `key_invariant`) on `standard` tier |
| `preflight.py` | `0` / `2` / `3` | Repo checks, lockfile/generated-code auto-ignore, `--paths`, `--pr`, signal-aware routing, per-skill slices, hard `--max-lines` budget guard (exit `3`) |
| `synthesize.py` | `0` / `2` / `4` | Incomplete reviews exit `4`, complete reviews with blockers exit `2`. Schema check, diff-hunk citation grounding, deduplication of overlapping citations with matching titles and actions, `self` vs. `teammate` confidence/nit gating |
| `release_gate.py` | `0` / `2` | Verifies all slices committed, advances `state.json`, requires `--rollback-plan` only when high-risk surfaces (migrations, API/schema, auth/billing, env/infra) were touched |
| `repro_gate.py` | `0` / `2` | Enforces test-only baseline diff + failing `--repro-cmd` (non-zero, not `127`, optional regex) or timestamped `--runtime-repro` before production edits; emits a `spec_gate`-valid bug `spec.json` |
| `retro_log.py` | `0` / `1` | Logs review outcomes, slice retries, and promoted guardrails into `.harness/telemetry.jsonl`, computing per-skill signal-to-noise and promotion candidates |
| `init_repo.py` | `0` / `2` | Auto-detects Python/Node/Go/Rust checks and generated files to bootstrap `.dev-orchestrator.json` and `.gitignore` (optional `--verify-checks`) |

## Running the tests and live evaluations

```bash
# Layer 1: Deterministic unit + static SKILL.md audits (0 LLM tokens)
python3 -m unittest discover -s tests -v

# Live review of a two-slice feature and a reproduced bug
python3 evals/run_lifecycle.py --agent claude --model sonnet --out .harness/claude.json
python3 evals/run_lifecycle.py --agent codex --out .harness/codex.json

# Separate behavioral probes of agent tool use
python3 evals/run_evals.py --agent claude --scenario all --model sonnet
python3 evals/run_evals.py --agent codex --scenario all

# Exercise the temporary alias with a real reviewer and the diff budget stop
python3 evals/run_evals.py --agent claude --scenario review_grounding --review-skill pr-review --model sonnet
python3 evals/run_evals.py --agent codex --scenario exit3_stop --review-skill pr-review
```

### Live review commands

Run either review scenario with `--agent claude` or `--agent codex`. Each run uses the signed-in CLI and consumes model quota. The default skill is `review-changes`. With `--review-skill pr-review`, the grader also verifies that the alias loaded the primary instructions before preflight.

The `review_grounding` scenario expects one reviewer between preflight and synthesis, a working-tree review of the fixture, and a blocking finding on the changed lines. Claude Code also exposes the reviewer's file reads, so the grader checks that it read every recommended skill. The `exit3_stop` scenario expects an oversized diff to stop the review before any reviewer launches or follow-up shell calls. Both scenarios check for direct reads of gate scripts or raw diffs by the parent. Use `--out report.json` for the checks or `--keep-sandboxes` to inspect the temporary review files.

### Live lifecycle reviews

The normal test suite stays offline. The lifecycle commands use the signed-in CLI and consume model quota. Run either or both from the plugin root. Choose `--workflow feature` or `--workflow bug` for a single workflow. A complete run makes three review calls per provider. Each has a 180-second timeout by default, adjustable with `--timeout`.

The test driver creates disposable Git repositories, writes the fixture changes and tests, and exercises approval, verification, staging, commit, release and local telemetry. It sends each synthetic review input, its recommended skill instructions and the output schema to a fresh reviewer with an empty working directory. Claude Code runs without tools. Codex runs in read-only mode. The reviewer supplies all findings. There is no fallback to canned passes.

Exit 0 means every selected workflow completed with all requested reviews. Exit 2 means a workflow failed. Check the report's `gates`, `reviews` and `failures` for the stopping point, original responses, and synthesis results. Synthesis stops on both blockers and incomplete reviews. Review credentials and live model calls are unnecessary for CI.

## License

MIT — see [LICENSE](./LICENSE).
