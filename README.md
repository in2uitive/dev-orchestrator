# dev-orchestrator

[![CI](https://github.com/in2uitive/dev-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/in2uitive/dev-orchestrator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

A modular, deterministic, **token-bounded** engineering harness built on the open **`agentskills.io` (`SKILL.md`)** standard, packaged natively as a **Claude Code plugin** (`.claude-plugin/plugin.json`), with language-neutral **JSON Schema contracts** and zero-dependency **Python 3** CLI scripts.

Houses **three composable meta-systems** built from reusable atomic skills:
1. **`build-feature`** — End-to-end solo-developer feature loop: `Scope/AC/Slices → Per-Slice TDD + Atomicity/Complexity Guardrails → Default-FAIL AC Evaluation → Grounded pr-review → Risk-Triggered Release & Guardrail Promotion`.
2. **`pr-review`** — Multi-lens, grounded code review for local changes, local branches, and teammates' GitHub PRs (`--pr <num>`).
3. **`fix-bug`** — Root-cause debug loop: `Mandatory Failing Repro Lock (repro_gate.py) → Tight Blast-Radius Fix (slice_guard.py) → Regression Proof (verify_gate.py) → Grounded pr-review → 1-Screen Audit Brief`.

## How It Works

![dev-orchestrator animated workflow](./assets/dev-orchestrator-flow.svg)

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
scripts/                                       Cross-agent installer (install.py) & zero-token repo bootstrapper (init_repo.py)
evals/                                         Sandbox setup, audit checklist & headless trace grader (run_evals.py)
hooks/pre_pr_gate.py                           Layer 0 deterministic pre-PR hard gate (exit 2)
skills/
  ├── build-feature/                           Meta-System #1: Solo-developer feature loop
  │   ├── SKILL.md
  │   └── scripts/ (spec_gate.py, slice_guard.py, verify_gate.py, audit_brief.py, release_gate.py, retro_log.py)
  ├── pr-review/                               Meta-System #2: Deterministic PR & local review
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

# Bootstrap any target repo (auto-detects checks, generated ignores & .gitignore)
python3 scripts/init_repo.py --repo /path/to/your-target-repo
```

**In Claude Code** (or load directly without installing via `claude --plugin-dir /path/to/dev-orchestrator`):
- Start/resume a solo feature: `/dev-orchestrator:build-feature` (`--resume <slug>` after `/clear`)
- Fix a bug test-first: `/dev-orchestrator:fix-bug`
- Review local changes or a GitHub PR: `/dev-orchestrator:pr-review` (`--scope working`, `--scope branch`, or `--pr 123`)
- Pick up edits without restarting: `/reload-plugins`

**In OpenAI Codex** (discovers skills in `~/.agents/skills/` and resolves scripts via `~/.agents/dev-orchestrator`):
- Start/resume a solo feature: `$build-feature`
- Fix a bug test-first: `$fix-bug`
- Review local changes or a GitHub PR: `$pr-review`

## Feature Artifacts & Git Hygiene
`build-feature` stores per-feature artifacts locally in `.harness/features/<slug>/` (`spec.json`, `state.json`, `verification-*.json`, optional `rollback.md`). Add `.harness/` to your target repo's `.gitignore`—`preflight.py` and `slice_guard.py` also auto-ignore `.harness/` so harness artifacts never pollute diffs or consume review tokens.

## Key Deterministic Guardrails

| Gate Script | Exit Codes | What It Enforces Deterministically |
|---|---|---|
| `spec_gate.py` | `0` / `2` | Valid `spec.json`, non-vague ACs, 100% AC-to-slice coverage, clean git baseline, exports `pr-context` for `pr-review` |
| `slice_guard.py` | `0` / `2` / `4` | Hard-blocks file-boundary leaks (`allowed_paths`), diff-size cap, and test anti-gaming (`.skip`/deleted assertions); soft-warns function length/nesting/complexity (`--strict-complexity` to hard-block); hard-stops with exit `4` after 3 retries |
| `verify_gate.py` | `0` / `2` | Default-FAIL AC verification (`command` exit code + stdout regex, timestamped `runtime_evidence`, explicit `--manual-confirmed`) |
| `audit_brief.py` | `0` / `2` | Renders 1-screen Human Gate #2 audit brief (Gate Strip, Behavioral Proof, top-3 Attention Map); enforces `--notes` (`assumptions`, `mental_model`, `key_invariant`) on `standard` tier |
| `preflight.py` | `0` / `2` / `3` | Repo checks, lockfile/generated-code auto-ignore, `--paths`, `--pr`, signal-aware routing, per-skill slices, hard `--max-lines` budget guard (exit `3`) |
| `synthesize.py` | `0` / `2` | Schema check, diff-hunk citation grounding, overlap dedupe, `self` vs. `teammate` confidence/nit gating |
| `release_gate.py` | `0` / `2` | Verifies all slices committed, advances `state.json`, requires `--rollback-plan` only when high-risk surfaces (migrations, API/schema, auth/billing, env/infra) were touched |
| `repro_gate.py` | `0` / `2` | Enforces test-only baseline diff + failing `--repro-cmd` (non-zero, not `127`, optional regex) or timestamped `--runtime-repro` before production edits; emits a `spec_gate`-valid bug `spec.json` |
| `retro_log.py` | `0` | Logs review outcomes, slice retries, and promoted guardrails into `.harness/telemetry.jsonl`, computing per-skill signal-to-noise and promotion candidates |
| `init_repo.py` | `0` / `2` | Auto-detects Python/Node/Go/Rust checks and generated files to bootstrap `.dev-orchestrator.json` and `.gitignore` (optional `--verify-checks`) |

## Running the Harness Tests & Behavioral Evals

```bash
# Layer 1: Deterministic unit + static SKILL.md audits (0 LLM tokens)
python3 -m unittest discover -s tests -v

# Layer 2: Headless behavioral trace evals against live Claude Code or Codex
python3 evals/run_evals.py --agent claude --scenario all --model sonnet
python3 evals/run_evals.py --agent codex --scenario all
```

## License

MIT — see [LICENSE](./LICENSE).
