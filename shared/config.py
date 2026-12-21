"""Shared repository configuration resolution and loading."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any

CONFIG_FILENAMES = (".dev-orchestrator.json", ".review-orchestrator.json")


def resolve_repo_config_path(repo: Path, explicit_config: str | None = None) -> Path | None:
    """Resolve explicit config, else .dev-orchestrator.json, falling back to legacy .review-orchestrator.json."""
    if explicit_config is not None:
        return Path(explicit_config)
    for name in CONFIG_FILENAMES:
        candidate = repo / name
        if candidate.exists():
            return candidate
    return None


# subprocess.communicate may use poll(), whose timeout is signed 32-bit milliseconds.
MAX_CHECK_SECONDS = (2**31 - 1) // 1000


def validate_command(command: Any, field: str) -> None:
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        raise ValueError(f"{field} must be a nonempty string without NUL characters.")
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise ValueError(f"{field}: {exc}") from exc
    if not argv or not argv[0].strip():
        raise ValueError(f"{field} requires an executable.")


def validate_ac_command(ac: dict[str, Any]) -> None:
    """Check the command and its expected output before any criterion can run."""
    validate_command(ac.get("verify_command"), "verify_command")
    pattern = ac.get("expected_stdout_regex")
    if pattern is not None:
        if not isinstance(pattern, str):
            raise ValueError("expected_stdout_regex must be a string or null")
        try:
            re.compile(pattern, re.MULTILINE)
        except (re.error, OverflowError, RecursionError) as exc:
            raise ValueError(f"Invalid expected_stdout_regex: {exc}") from exc


def load_repo_config(config_path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate all checks and ignore rules before any command may run."""
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object for the repository configuration.")
    checks = data.get("checks", [])
    if not isinstance(checks, list):
        raise ValueError("Config 'checks' must be a list of {name, command} objects.")
    validated_checks = []
    for index, item in enumerate(checks):
        key = f"checks[{index}]"
        if not isinstance(item, dict):
            raise ValueError(f"{key} must be an object.")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip() or "\0" in name:
            raise ValueError(f"{key}.name must be a nonempty string without NUL characters.")
        validate_command(item.get("command"), f"{key}.command")
        check = {"name": item["name"], "command": item["command"]}
        if "timeout_seconds" in item:
            timeout = item["timeout_seconds"]
            if type(timeout) not in (int, float) or not 0 < timeout <= MAX_CHECK_SECONDS:
                raise ValueError(f"{key}.timeout_seconds must be a positive number up to {MAX_CHECK_SECONDS}.")
            check["timeout_seconds"] = timeout
        validated_checks.append(check)

    ignores = data.get("ignore", [])
    if not isinstance(ignores, list) or not all(isinstance(pat, str) and pat.strip() for pat in ignores):
        raise ValueError("Config 'ignore' must be a list of nonempty glob pattern strings.")
    return validated_checks, ignores
