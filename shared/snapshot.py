"""Bind slice reports to the spec, Git worktree and reviewed patch."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any


def review_digest(blocks: list[tuple[str, str]]) -> str:
    """Match both the selected paths and their exact patch text, including renames."""
    digest = hashlib.sha256()
    for path, block in blocks:
        digest.update(path.encode() + b"\0")
        digest.update(hashlib.sha256(block.encode()).digest())
    return digest.hexdigest()


def _git(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(["git", "--no-optional-locks", *args], cwd=repo, capture_output=True)
    if proc.returncode:
        raise ValueError(f"Cannot inspect working tree: {os.fsdecode(proc.stderr).strip()}")
    return proc.stdout


def _paths(repo: Path, *args: str) -> set[bytes]:
    return set(_git(repo, *args).split(b"\0")) - {b""}


def _worktree_mode(repo: Path, name: bytes) -> int | None:
    """Inspect a Git path without following any replacement links below the root."""
    relative = Path(os.fsdecode(name))
    parent = repo
    try:
        for part in relative.parts[:-1]:
            parent /= part
            if not stat.S_ISDIR(parent.lstat().st_mode):
                return None  # A file or link replaced the old directory.
        return (repo / relative).lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None


def slice_snapshot(repo: Path, spec: dict[str, Any], slice_id: str | None) -> str:
    """Hash actual files relative to HEAD, independent of whether they are staged."""
    digest = hashlib.sha256(json.dumps([spec, slice_id], sort_keys=True).encode())
    digest.update(_git(repo, "rev-parse", "HEAD"))
    paths = ("--", ".", ":(exclude).harness")
    tracked = _paths(repo, "diff", "--name-only", "-z", "--no-renames", "HEAD", *paths)
    untracked = _paths(repo, "ls-files", "--others", "--exclude-standard", "-z", *paths)
    for name in sorted(tracked | untracked):
        path = repo / os.fsdecode(name)
        digest.update(name + b"\0")
        mode = _worktree_mode(repo, name)
        if mode is None:
            if name in untracked:
                raise ValueError(f"Untracked file changed during snapshot: {path}")
            digest.update(b"deleted\0")
            continue
        if stat.S_ISDIR(mode) and name in tracked:
            # A tracked file may have been replaced by a directory. Its new
            # children are accounted for independently by ls-files.
            if (path / ".git").exists():
                raise ValueError(f"Cannot certify changes inside a nested Git checkout: {path}")
            digest.update(b"deleted\0")
            continue
        content = hashlib.sha256()
        if stat.S_ISLNK(mode):
            content.update(os.fsencode(os.readlink(path)))
        elif stat.S_ISREG(mode):
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(65536), b""):
                    content.update(chunk)
        else:
            raise ValueError(f"Cannot snapshot special file or nested repository: {path}")
        digest.update(f"{mode}:".encode() + content.digest())
    return digest.hexdigest()


def check_index(repo: Path, reviewed_files: list[str]) -> list[str]:
    """Before commit, require exactly the reviewed files with their reviewed contents."""
    if not isinstance(reviewed_files, list) or not all(isinstance(name, str) for name in reviewed_files):
        return ["Cannot check staged changes without a valid reviewed file list."]
    opts = ("--name-only", "-z", "--no-renames", "--ignore-submodules=none")
    staged = _paths(repo, "diff", "--cached", *opts, "HEAD", "--")
    expected = {os.fsencode(name) for name in reviewed_files}
    if not staged or staged != expected:
        return ["The staged paths must match the reviewed file list exactly and cannot be empty."]
    if staged & _paths(repo, "diff", *opts, "--"):
        return ["The staged contents differ from the working tree. Recheck the reviewed files."]
    # git diff skips assume-unchanged and skip-worktree entries. Only H marks
    # an ordinary cached file in ls-files -v. Limit the query to reviewed paths.
    entries = _paths(repo, "--literal-pathspecs", "ls-files", "-v", "-z", "--", *reviewed_files)
    indexed = {entry[2:]: entry[:1] for entry in entries}
    for name in staged:
        if name in indexed:
            if indexed[name] != b"H":
                return ["Cannot verify staged files with special index flags. Clear the flags and recheck."]
            continue
        # A staged deletion can leave a new, even ignored, file at the same
        # path. git diff will not show it. Directories may replace a file.
        mode = _worktree_mode(repo, name)
        if mode is not None and not stat.S_ISDIR(mode):
            return ["A staged deletion has a replacement in the working tree. Stage the reviewed file and recheck."]
    return []
