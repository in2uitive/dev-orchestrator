"""State and Git invariants shared by workflow handoff, recovery and release."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any


class ProgressError(ValueError):
    """Saved progress cannot safely advance."""


def replace_state(path: Path, original: bytes, state: dict[str, Any]) -> None:
    """Replace a saved state atomically, without losing intervening edits."""
    if path.is_symlink():
        raise ProgressError("Refusing to replace a symlinked state file")
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        updated = Path(tmp) / "state.json"
        updated.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        # Serialize writers across all the local gates, including two agents
        # that read the same state before starting their checks.
        lock = path.with_name(path.name + ".lock")
        try:
            lock.mkdir()
        except FileExistsError as exc:
            raise ProgressError(f"State is locked: {lock}. Check for another writer.") from exc
        try:
            if path.read_bytes() != original:
                raise ProgressError("State changed during evaluation. Reload current progress.")
            updated.replace(path)
        finally:
            lock.rmdir()


def validate_progress(state: Any, spec: Any) -> None:
    """Committed slices must be a prefix, followed by one active slice and pending work."""
    if not isinstance(state, dict) or state.get("schema_version") != "1.0":
        raise ProgressError("Missing or unsupported workflow state")
    if not isinstance(spec, dict) or not state.get("slug") or state["slug"] != spec.get("slug"):
        raise ProgressError("State and spec must describe the same workflow")
    if (not isinstance(state.get("branch"), str) or not state["branch"]
            or not isinstance(state.get("baseline_sha"), str)
            or state.get("tier") not in ("small", "standard")):
        raise ProgressError("Missing or invalid branch, baseline or tier")
    entries, plan = state.get("slices"), spec.get("slices")
    if not isinstance(entries, list) or not entries or not isinstance(plan, list):
        raise ProgressError("Missing slice history or plan")
    if not all(isinstance(row, dict) for row in entries + plan):
        raise ProgressError("Invalid slice record")
    ids = [row.get("id") for row in entries]
    if (not all(isinstance(s, str) and re.fullmatch(r"SLICE-[0-9]+", s) for s in ids)
            or len(ids) != len(set(ids)) or ids != [row.get("id") for row in plan]):
        raise ProgressError("Slice IDs or order do not match the plan")
    active = None
    for entry in entries:
        for field in ("retries", "previous_failures"):
            value = entry.get(field, 0 if field == "previous_failures" else None)
            if type(value) is not int or value < 0:
                raise ProgressError(f"Invalid {field} in {entry['id']}")
        status = entry.get("status")
        if active is None and status == "committed":
            if not entry.get("commit_sha"):
                raise ProgressError(f"Missing commit for {entry['id']}")
            continue
        if entry.get("commit_sha"):
            raise ProgressError(f"Unexpected commit for {entry['id']}")
        if active is None and status in ("in_progress", "verified", "blocked"):
            active = entry["id"]
        elif active is None or status != "pending":
            raise ProgressError("Slice statuses are out of order")
    if "current_slice_id" not in state or state["current_slice_id"] != active:
        raise ProgressError("Current slice does not match saved progress")


def reproduction_verified(path: Path, state: dict[str, Any]) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    proof = json.loads(path.read_bytes())
    return (isinstance(proof, dict) and proof.get("repro_verified") is True
            and proof.get("baseline_sha") == state["baseline_sha"])


def validate_managed_state(
    path: Path, state: Any, spec: Any, spec_bytes: bytes
) -> None:
    """Verify the plan and its prerequisite before running checks or advancing it."""
    validate_progress(state, spec)
    if path.is_symlink():
        raise ProgressError("Expected a regular state file")
    folder = path.resolve().parent
    kind = folder.parent.name if folder.parent.parent.name == ".harness" else None
    if kind in ("features", "bugs") and state["slug"] != folder.name:
        raise ProgressError("Workflow slug does not match its directory")
    if kind == "features" or state.get("approved_spec_sha256") is not None:
        if state.get("approved_spec_sha256") != hashlib.sha256(spec_bytes).hexdigest():
            raise ProgressError("Record explicit approval for the current feature spec first")
    if kind == "bugs" and not reproduction_verified(folder / "repro.json", state):
        raise ProgressError("Missing verified bug reproduction for the saved baseline")


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True)
    if proc.returncode:
        raise ProgressError(proc.stderr.strip() or "Recorded commits are not in order in Git history")
    return proc.stdout.strip()


def check_history(
    repo: Path, state: dict[str, Any], *, advancing: bool = False, historical: bool = False
) -> str:
    """Return HEAD only if this checkout and the recorded commits agree."""
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if not historical and branch != state.get("branch"):
        raise ProgressError(f"Current branch {branch} does not match recorded branch {state.get('branch')}")
    head = git(repo, "rev-parse", "HEAD")
    history = [state.get("baseline_sha")]
    history.extend(s["commit_sha"] for s in state["slices"] if s["status"] == "committed")
    if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha)
               for sha in history):
        raise ProgressError("Missing or invalid recorded Git commit ID")
    if advancing:
        history.append(head)
    elif historical:
        git(repo, "cat-file", "-e", history[-1] + "^{commit}")
    elif head != history[-1]:
        raise ProgressError("HEAD differs from saved progress. Reconcile the checkout or record the completed commit.")
    for previous, current in zip(history, history[1:]):
        if previous == current:
            raise ProgressError("Each slice must advance to a new commit")
        git(repo, "merge-base", "--is-ancestor", previous, current)
    if advancing and not git(repo, "diff", "--name-only", "--no-ext-diff", "-z", history[-2], head, "--"):
        raise ProgressError("An empty change cannot complete a slice")
    return head
