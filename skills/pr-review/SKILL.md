---
name: pr-review
description: Temporary compatibility alias for existing pr-review invocations. Load the instructions alone before running Git. Use review-changes for new requests.
---

# Review changes

Use `PLUGIN_ROOT="${DEV_ORCHESTRATOR_ROOT:-${CLAUDE_PLUGIN_ROOT:-$HOME/.agents/dev-orchestrator}}"`.

First read `$PLUGIN_ROOT/skills/review-changes/SKILL.md` in a separate call. Do not inspect the repository or run Git commands alongside that read. The canonical preflight must be the first repository operation.

Follow those instructions once in the current repository. Pass the original request and all arguments unchanged, including any local scope or `--pr` target. Preserve the same review gates, exit handling and output.
