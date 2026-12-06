"""Shared repository configuration resolution and loading."""

from __future__ import annotations

import json
from pathlib import Path

CONFIG_FILENAMES = (".dev-orchestrator.json", ".review-orchestrator.json")


def resolve_repo_config_path(repo: Path, explicit_config: str | None = None) -> Path | None:
    """Resolve explicit config, else .dev-orchestrator.json, falling back to legacy .review-orchestrator.json."""
    if explicit_config:
        return Path(explicit_config)
    for name in CONFIG_FILENAMES:
        candidate = repo / name
        if candidate.exists():
            return candidate
    return None


def load_repo_config(config_path: Path) -> tuple[list[dict[str, str]], list[str]]:
    """Load deterministic checks and custom ignore globs from repo config."""
    data = json.loads(config_path.read_text(encoding="utf-8"))
    checks = data.get("checks", [])
    if not isinstance(checks, list):
        raise ValueError("Config 'checks' must be a list of {name, command} objects.")
    validated_checks: list[dict[str, str]] = []
    for item in checks:
        if not isinstance(item, dict) or "name" not in item or "command" not in item:
            raise ValueError("Each check in config must have 'name' and 'command'.")
        validated_checks.append({"name": str(item["name"]), "command": str(item["command"])})

    ignores = data.get("ignore", [])
    if not isinstance(ignores, list):
        raise ValueError("Config 'ignore' must be a list of glob pattern strings.")
    validated_ignores = [str(pat) for pat in ignores if str(pat).strip()]
    return validated_checks, validated_ignores
