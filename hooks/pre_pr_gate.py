#!/usr/bin/env python3
"""Layer 0: Example deterministic pre-PR / Stop hook wrapper.

Runs `preflight.py` against the current repository before allowing a PR creation
or agent completion step to proceed.

Exit codes follow standard coding-agent hook conventions:
  0  Allow action to proceed
  2  Hard block action and surface stderr directly to the agent for remediation
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    repo_root = Path.cwd()
    preflight_script = (
        Path(__file__).resolve().parent.parent
        / "skills"
        / "review-changes"
        / "scripts"
        / "preflight.py"
    )

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
        out_path = Path(tmp.name)

    try:
        proc = subprocess.run(
            [
                sys.executable,
                str(preflight_script),
                "--repo",
                str(repo_root),
                "--mode",
                "self",
                "--out",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        if proc.returncode == 0:
            return 0

        if proc.returncode == 2 and out_path.exists():
            data = json.loads(out_path.read_text(encoding="utf-8"))
            failed = [
                c
                for c in data.get("deterministic_checks", {}).get("checks", [])
                if not c.get("passed")
            ]
            lines = ["Pre-PR deterministic gate blocked completion. Fix failing checks first:"]
            for check in failed:
                lines.append(
                    f"- {check['name']} (`{check['command']}`) exited {check['exit_code']}:\n"
                    f"  {check['output_summary']}"
                )
            print("\n".join(lines), file=sys.stderr)
            return 2

        print(f"Pre-PR hook error: {proc.stderr.strip()}", file=sys.stderr)
        return 1
    finally:
        out_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
