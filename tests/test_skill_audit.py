"""Layer A deterministic static audit for all SKILL.md files and CLI flag alignment."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = ROOT / "skills"

SCRIPT_PATHS = {
    "workflow.py": ROOT / "scripts" / "workflow.py",
    "preflight.py": SKILLS_DIR / "review-changes" / "scripts" / "preflight.py",
    "synthesize.py": SKILLS_DIR / "review-changes" / "scripts" / "synthesize.py",
    "spec_gate.py": SKILLS_DIR / "build-feature" / "scripts" / "spec_gate.py",
    "slice_guard.py": SKILLS_DIR / "build-feature" / "scripts" / "slice_guard.py",
    "verify_gate.py": SKILLS_DIR / "build-feature" / "scripts" / "verify_gate.py",
    "audit_brief.py": SKILLS_DIR / "build-feature" / "scripts" / "audit_brief.py",
    "release_gate.py": SKILLS_DIR / "build-feature" / "scripts" / "release_gate.py",
    "retro_log.py": SKILLS_DIR / "build-feature" / "scripts" / "retro_log.py",
    "repro_gate.py": SKILLS_DIR / "fix-bug" / "scripts" / "repro_gate.py",
    "init_repo.py": ROOT / "scripts" / "init_repo.py",
    "install.py": ROOT / "scripts" / "install.py",
}

FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
BASH_BLOCK_RE = re.compile(r"```bash\n(.*?)```", re.DOTALL)
FLAG_RE = re.compile(r"(?<!\w)(--[a-z][a-z0-9-]*)")
SKILL_REF_RE = re.compile(r"skills/([a-z0-9-]+)/SKILL\.md")


def _load_parser_flags(script_path: Path) -> set[str]:
    spec = importlib.util.spec_from_file_location(script_path.stem + "_audit", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    parser = mod.build_parser()
    flags: set[str] = set()
    for action in parser._actions:
        flags.update(action.option_strings)
    return flags


class TestSkillStaticAudit(unittest.TestCase):
    def test_approval_examples_default_to_inline_markdown(self) -> None:
        for skill, script in (("spec-to-ac", "spec_gate.py"), ("build-feature", "audit_brief.py"),
                              ("fix-bug", "audit_brief.py")):
            with self.subTest(skill=skill):
                text = (SKILLS_DIR / skill / "SKILL.md").read_text(encoding="utf-8")
                commands = [block for block in BASH_BLOCK_RE.findall(text)
                            if script in block and "--record-approval" not in block]
                self.assertTrue(commands)
                for command in commands:
                    self.assertIn("--format markdown", command)
                    self.assertFalse({"--brief-out", "--out"} & set(FLAG_RE.findall(command)))
                self.assertIn("--brief-out", text)  # Keep the opt-in export discoverable.

    def test_all_skills_have_valid_frontmatter_and_lean_token_budget(self) -> None:
        skill_files = sorted(SKILLS_DIR.glob("*/SKILL.md"))
        self.assertGreaterEqual(len(skill_files), 12)

        for skill_md in skill_files:
            text = skill_md.read_text(encoding="utf-8")
            approx_tokens = (len(text) + 3) // 4
            self.assertLessEqual(
                approx_tokens,
                1500,
                f"{skill_md} is too large (~{approx_tokens} tokens); keep skills lean.",
            )

            match = FRONTMATTER_RE.match(text)
            self.assertIsNotNone(match, f"{skill_md} missing YAML frontmatter")
            fm = match.group(1)
            name_match = re.search(r"^name:\s*(\S+)\s*$", fm, re.MULTILINE)
            desc_match = re.search(r"^description:\s*(.+)$", fm, re.MULTILINE)
            self.assertIsNotNone(name_match, f"{skill_md} missing frontmatter name")
            self.assertIsNotNone(desc_match, f"{skill_md} missing frontmatter description")
            self.assertEqual(
                name_match.group(1),
                skill_md.parent.name,
                f"{skill_md} name must match parent directory",
            )
            self.assertGreaterEqual(len(desc_match.group(1).strip()), 20)

    def test_all_cli_flags_referenced_in_skills_exist_in_scripts(self) -> None:
        known_flags = {name: _load_parser_flags(path) for name, path in SCRIPT_PATHS.items()}

        for skill_md in sorted(SKILLS_DIR.glob("*/SKILL.md")):
            text = skill_md.read_text(encoding="utf-8")
            for block in BASH_BLOCK_RE.findall(text):
                # Join line-continuations so each script command is inspected as one unit
                normalized = block.replace("\\\n", " ")
                for line in normalized.splitlines():
                    for script_name, valid_flags in known_flags.items():
                        if script_name not in line:
                            continue
                        after_script = line.split(script_name, 1)[1]
                        for flag in FLAG_RE.findall(after_script):
                            self.assertIn(
                                flag,
                                valid_flags,
                                f"{skill_md} references unknown flag '{flag}' for {script_name}",
                            )

    def test_referenced_skill_paths_exist(self) -> None:
        for skill_md in sorted(SKILLS_DIR.glob("*/SKILL.md")):
            text = skill_md.read_text(encoding="utf-8")
            for ref in SKILL_REF_RE.findall(text):
                if ref.startswith("<"):
                    continue
                target = SKILLS_DIR / ref / "SKILL.md"
                self.assertTrue(
                    target.exists(),
                    f"{skill_md} references missing sibling skill: skills/{ref}/SKILL.md",
                )

    def test_slice_guard_complexity_warnings_flow_into_readability_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            repo = base / "repo"
            repo.mkdir()
            for cmd in (
                ["git", "init", "-b", "main"],
                ["git", "config", "user.email", "solo@example.com"],
                ["git", "config", "user.name", "Solo"],
            ):
                subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
            (repo / ".gitignore").write_text(".harness/\n", encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # Deeply nested function inside allowed path
            (repo / "src" / "app.py").write_text(
                "def complex_fn(a, b, c, d, e):\n"
                "    if a:\n"
                "        if b:\n"
                "            if c:\n"
                "                if d:\n"
                "                    if e:\n"
                "                        return 1\n"
                "    return 0\n",
                encoding="utf-8",
            )
            spec = {
                "schema_version": "1.0",
                "slug": "complex-handoff",
                "tier": "small",
                "title": "Test complexity handoff",
                "scope": {
                    "problem": "Need nested logic check.",
                    "non_goals": ["Other files"],
                    "simplest_viable_approach": "Edit src/app.py",
                    "seams": ["complex_fn"],
                },
                "acceptance_criteria": [
                    {
                        "id": "AC-1",
                        "statement": "complex_fn returns 1 when all flags are truthy.",
                        "kind": "happy_path",
                        "verification_type": "command",
                        "verify_command": "true",
                    }
                ],
                "slices": [
                    {
                        "id": "SLICE-1",
                        "title": "Edit app.py",
                        "ac_ids": ["AC-1"],
                        "allowed_paths": ["src/app.py"],
                    }
                ],
            }
            spec_path = base / "spec.json"
            sg_out = base / "slice-guard.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")

            sg_proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATHS["slice_guard.py"]),
                    "--spec",
                    str(spec_path),
                    "--slice",
                    "SLICE-1",
                    "--repo",
                    str(repo),
                    "--out",
                    str(sg_out),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sg_proc.returncode, 0, sg_proc.stdout)

            run_dir = base / "review_run"
            pf_proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATHS["preflight.py"]),
                    "--repo",
                    str(repo),
                    "--scope",
                    "working",
                    "--skip-checks",
                    "--slice-guard-report",
                    str(sg_out),
                    "--out-dir",
                    str(run_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(pf_proc.returncode, 0, pf_proc.stderr)
            manifest = json.loads(pf_proc.stdout)
            self.assertTrue(
                any(w["type"] == "nesting_depth" for w in manifest["diff_scope"]["complexity_warnings"])
            )
            read_slice = json.loads(
                Path(manifest["skill_slices"]["readability-review"]["path"]).read_text(encoding="utf-8")
            )
            edge_slice = json.loads(
                Path(manifest["skill_slices"]["edge-case-and-invariant-review"]["path"]).read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(len(read_slice["diff_scope"]["complexity_warnings"]), 1)
            self.assertEqual(edge_slice["diff_scope"]["complexity_warnings"], [])

    def test_sandbox_eval_setup_creates_passing_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sandbox = Path(tmpdir) / "sandbox"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "evals" / "setup_sandbox.py"),
                    "--dir",
                    str(sandbox),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            test_proc = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                cwd=sandbox,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(test_proc.returncode, 0, test_proc.stderr)

    def test_no_hardcoded_local_user_paths(self) -> None:
        pattern = re.compile(r"(/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|C:\\Users\\)")
        targets = [
            ROOT / "README.md",
            *sorted((ROOT / "evals").glob("*")),
            *sorted(SKILLS_DIR.glob("*/SKILL.md")),
        ]
        for path in targets:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(
                pattern.search(text),
                f"{path.relative_to(ROOT)} contains a hardcoded local user path",
            )


if __name__ == "__main__":
    unittest.main()
