---
name: performance-and-cost-review
description: Flag concrete runtime performance bottlenecks and API/DB/LLM cost hazards in hot paths, such as N+1 queries, unbounded loops or payloads, redundant network/LLM calls, and avoidable re-render loops. Use as an atomic pass inside review-changes.
---

# Performance & Cost Review

## Purpose
Catch real, high-impact latency, memory, database, and external API/LLM cost regressions in changed code—without spamming PRs with premature micro-optimizations.

## Scope & Boundaries
- **Inspect:** N+1 database/API queries inside loops, sequential `await`s in loops that should be batched or bounded-concurrent, unbounded fetches (`SELECT *` without limit/pagination), missing timeouts/retries on external calls, redundant or uncached LLM/external API calls on hot paths, O(N^2) work on large collections, and obvious React/UI render-loop traps (e.g., unstable effect dependencies triggering repeated fetches).
- **Do NOT inspect:** Micro-optimizations on tiny bounded arrays (< ~50 items), code readability, spec alignment, or security issues.

## Input Contract
Reads a `ReviewInput` JSON payload matching `contracts/review-input.schema.json`. Inspect hot-path and I/O-touching hunks in `diff_scope.unified_diff`.

## Evaluation Rules
1. **Calibrate to real product impact:** Every finding's `evidence` must explain the concrete scaling or cost mechanism (e.g., "1 DB round-trip per item inside `for item in orders`")—not speculative "could be faster."
2. **Avoid premature optimization:** If a loop operates over a small, statically bounded list (e.g., 5 config keys), do not flag it.
3. **Severity calibration:**
   - `blocking`: Clear N+1 query or unbounded external/LLM call loop on a user-facing or batch hot path, unbounded memory load on large datasets, or infinite re-fetch loop.
   - `suggestion`: Meaningful batching, pagination, caching, or concurrency improvement with clear latency/cost payoff.
   - `nit`: Minor efficiency polish (suppressed in teammate mode).
4. **Strict grounding:** Cite exact changed `file` and `line_range` overlapping `diff_scope.file_line_ranges`.

## Output Contract
Emit **only** valid JSON matching `contracts/review-output.schema.json` with:
- `"schema_version": "1.0"`
- `"skill_name": "performance-and-cost-review"`
- Finding IDs prefixed with `PERF-` (e.g., `PERF-01`).
- Both `recommended_action` and `teammate_phrasing` required on every finding.
