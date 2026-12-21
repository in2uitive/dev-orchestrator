"""Persistent failure count shared by the slice guard and verification gate."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from shared.progress import check_history, replace_state, validate_managed_state


def add_retry_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state", help="Track guard and verification failures together in state.json")
    parser.add_argument("--max-retries", type=int, default=3, help="Failures per slice before exit 4 (default 3)")


class RetryBudget:
    """Validate the active slice before executing checks. Charge once per failed invocation."""

    def __init__(self, args: argparse.Namespace, spec: dict[str, Any], spec_bytes: bytes):
        if not args.slice or args.max_retries < 1:
            raise ValueError("--state requires --slice and a positive --max-retries")
        self.path = Path(args.state)
        if args.out and self.path.resolve() == Path(args.out).resolve():
            raise ValueError("--out cannot overwrite --state")
        self.limit = args.max_retries
        self.original = self.path.read_bytes()
        self.state = json.loads(self.original)
        validate_managed_state(self.path, self.state, spec, spec_bytes)
        check_history(Path(args.repo).resolve(), self.state)
        if self.state["current_slice_id"] != args.slice:
            raise ValueError("--slice must identify the active slice in --state")
        self.entry = next(s for s in self.state["slices"] if s["id"] == args.slice)

    @property
    def exhausted(self) -> bool:
        return self.entry["status"] == "blocked" or self.entry["retries"] >= self.limit

    def fields(self) -> dict[str, Any]:
        fields = {
            "retries": self.entry["retries"],
            "max_retries": self.limit,
            "retry_budget_exhausted": self.exhausted,
        }
        if self.exhausted:
            fields["escalation_options"] = [
                "narrow_or_split_slice", "update_spec_or_allowed_paths", "revert_slice",
            ]
        return fields

    def stop_notice(self) -> str:
        """Leave the original failure report intact on subsequent blocked calls."""
        # The user may have reduced the cap since the previous failure.
        if self.entry["status"] != "blocked":
            self.entry["status"] = "blocked"
            replace_state(self.path, self.original, self.state)
        return json.dumps({
            "slug": self.state["slug"], "slice_id": self.entry["id"],
            "last_failure": self.entry.get("last_failure"), **self.fields(),
        }, indent=2)

    def record(self, failure: str | None) -> dict[str, Any]:
        if self.original != self.path.read_bytes():
            raise ValueError("Slice state changed during evaluation, rerun with the current state")
        if failure is not None:
            self.entry["retries"] += 1
            self.entry["last_failure"] = failure
            self.entry["status"] = "blocked" if self.exhausted else "in_progress"
            replace_state(self.path, self.original, self.state)
        return self.fields()
