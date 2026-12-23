"""Approval snapshots stay optional, inert, and tied to the evidence for this revision."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_build_feature as feature

sys.path.insert(0, str(feature.ROOT))
from shared.briefs import _open_directory, observed_counts, write_brief  # noqa: E402
from shared.snapshot import slice_snapshot  # noqa: E402


class TestSpecBrief(unittest.TestCase):
    def test_validation_only_writes_an_inert_spec_and_preserves_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            feature._init_repo(repo)
            spec = feature._sample_spec()
            spec["title"] += " <img src=x onerror=alert(1)>"
            spec["scope"]["non_goals"].append("</aside><script>bad()</script>")
            path, state, page = (repo / ".harness" / file for file in ("spec.json", "state.json", "spec.html"))
            path.parent.mkdir()
            path.write_text(json.dumps(spec))
            cmd = [sys.executable, feature.BUILD_SCRIPTS / "spec_gate.py", "--spec", path, "--repo", repo]
            report = json.loads(subprocess.check_output([*cmd, "--brief-out", page, "--init-state", state]))
            self.assertTrue(report["valid"])
            self.assertEqual(report["brief_path"], str(page))
            text = page.read_text()
            self.assertIn("Gate #1 · Spec approval", text)
            self.assertIn("default-src 'none'", text)
            self.assertIn("&lt;img", text)
            self.assertNotIn("<script>", text)
            self.assertNotIn("<img", text)
            self.assertIn(report["spec_sha256"][:12], text)
            self.assertIn("src/ui.py", text)
            for ac in spec["acceptance_criteria"]:
                self.assertIn(ac["statement"], text.split("<details>")[0])
            self.assertFalse(json.loads(state.read_text())["approved_spec_sha256"])
            self.assertNotIn("brief_path", json.loads(subprocess.check_output(cmd)))
            spec["title"] = "Revised plan"
            path.write_text(json.dumps(spec))
            collision = subprocess.run([*cmd, "--brief-out", page], capture_output=True, text=True)
            self.assertEqual(collision.returncode, 1, collision.stderr)
            self.assertIn("unused", collision.stderr)
            self.assertEqual(page.read_text(), text)
            revised = page.with_name("spec-2.html")
            subprocess.check_output([*cmd, "--brief-out", revised])
            self.assertIn("Revised plan", revised.read_text())
            stale = subprocess.run([*cmd, "--record-approval", state, report["spec_sha256"]], capture_output=True)
            self.assertEqual(stale.returncode, 2)
            self.assertFalse(json.loads(state.read_text())["approved_spec_sha256"])

    def test_commit_export_cannot_replace_a_spec_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = feature.TestAuditBrief()
            fx = helper._write_brief_fixtures(Path(tmp))
            page = fx["repo"] / ".harness" / "decision.html"
            subprocess.check_output([sys.executable, feature.BUILD_SCRIPTS / "spec_gate.py",
                                     "--repo", fx["repo"], "--spec", fx["spec"], "--brief-out", page])
            original = page.read_bytes()
            self.assertIn(b"Gate #1", original)
            result = helper._run_brief(fx, "--brief-out", str(page))
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("unused", result.stderr)
            self.assertEqual(page.read_bytes(), original)

    def test_competing_writer_keeps_destination_and_no_temp_file_leaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / ".harness" / "decision.html"
            publish = os.link

            def claim_destination(*args, **kwargs):
                # A second writer publishes after path validation but before the link.
                with page.open("x") as stream:
                    stream.write("other report")
                return publish(*args, **kwargs)

            with patch("shared.briefs.os.link", side_effect=claim_destination):
                with self.assertRaisesRegex(ValueError, "unused"):
                    write_brief(str(page), "new report", tmp, reserved=[])
            self.assertEqual(page.read_text(), "other report")
            self.assertEqual(list(page.parent.iterdir()), [page])

    def test_alias_cannot_hide_an_outward_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            outside = Path(tmp) / "elsewhere"
            alias = Path(tmp) / "alias"
            (root / ".harness").mkdir(parents=True)
            alias.symlink_to(root, target_is_directory=True)
            outside.mkdir()
            (root / ".harness/redirect").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symlink"):
                write_brief(str(alias / ".harness/redirect/new.html"), "new", str(root), reserved=[])
            self.assertEqual(list(outside.iterdir()), [])

    def test_linked_harness_cannot_make_a_source_directory_an_export_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            source = repo / "src"
            source.mkdir()
            (repo / ".harness").symlink_to(source, target_is_directory=True)
            for directory in (source, repo / ".harness"):
                with self.assertRaisesRegex(ValueError, "inside .harness"):
                    write_brief(directory / "page.html", "new", tmp, reserved=[])
            self.assertEqual(list(source.iterdir()), [])

    def test_case_alias_does_not_hide_checkout_or_linked_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            alias = repo.with_name("REPO")
            (repo / ".harness").mkdir(parents=True)
            if not alias.exists():
                self.skipTest("Case-sensitive filesystem")
            self.assertTrue(alias.samefile(repo))
            outside = Path(tmp) / "elsewhere"
            outside.mkdir()
            (repo / ".harness/redirect").symlink_to(outside, target_is_directory=True)
            for name in ("test.html", "test.md", "test.json"):
                with self.subTest(name=name):
                    options = {"reserved": [], "html": name.endswith(".html")}
                    with self.assertRaisesRegex(ValueError, "inside .harness"):
                        write_brief(alias / name, "new", str(repo), **options)
                    with self.assertRaisesRegex(ValueError, "symlink"):
                        write_brief(alias / ".harness/redirect" / name, "new", str(repo), **options)
                    write_brief(alias / ".harness" / name, "new", str(repo), **options)
                    self.assertEqual((repo / ".harness" / name).read_text(), "new")
            self.assertEqual(list(outside.iterdir()), [])

    def test_traversal_cannot_disguise_an_outward_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            outside = Path(tmp) / "outside"
            deep = outside / "a/b/c"
            deep.mkdir(parents=True)
            (root / ".harness").mkdir(parents=True)
            link = root / ".harness/redirect"
            link.symlink_to(deep, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symlink"):
                write_brief(str(link / "../../../brief.html"), "new", str(root), reserved=[])
            self.assertFalse((outside / "brief.html").exists())

    def test_parent_swap_before_open_cannot_redirect_temp_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / ".harness" / "reports"
            parent.mkdir(parents=True)
            outside = Path(tmp) / "elsewhere"
            outside.mkdir()

            def redirect_before_open(path):
                parent.rename(parent.with_name("moved"))
                parent.symlink_to(outside, target_is_directory=True)
                return _open_directory(path)

            with patch("shared.briefs._open_directory", side_effect=redirect_before_open):
                with self.assertRaises(OSError):
                    write_brief(str(parent / "new/brief.html"), "snapshot", tmp, reserved=[])
            self.assertTrue(parent.is_symlink())
            self.assertEqual(list(outside.iterdir()), [])

    def test_parent_swap_cannot_redirect_publication_or_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / ".harness" / "reports"
            parent.mkdir(parents=True)
            moved = parent.with_name("moved")
            outside = Path(tmp) / "elsewhere"
            outside.mkdir()
            publish = os.link

            def redirect_parent(*args, **kwargs):
                parent.rename(moved)
                parent.symlink_to(outside, target_is_directory=True)
                return publish(*args, **kwargs)

            with patch("shared.briefs.os.link", side_effect=redirect_parent):
                write_brief(str(parent / "brief.html"), "snapshot", tmp, reserved=[])
            self.assertEqual(list(outside.iterdir()), [])
            self.assertEqual(list(moved.iterdir()), [moved / "brief.html"])
            self.assertEqual((moved / "brief.html").read_text(), "snapshot")

    def test_invalid_spec_cannot_create_a_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, page = Path(tmp) / "spec.json", Path(tmp) / "brief.html"
            path.write_text("{}")
            result = subprocess.run([sys.executable, feature.BUILD_SCRIPTS / "spec_gate.py",
                                     "--spec", path, "--brief-out", page], capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(page.exists())


class TestCommitBrief(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.helper = feature.TestAuditBrief()
        self.fx = self.helper._write_brief_fixtures(Path(tmp.name))
        self.page = self.fx["repo"] / ".harness/commit.html"

    def report(self, name):
        return json.loads(self.fx[name].read_text())

    def render(self, *args, expected=0):
        result = self.helper._run_brief(self.fx, "--brief-out", str(self.page), *args)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout

    def set_command_patterns(self, *patterns, prefixes=None):
        spec = self.report("spec")
        first = spec["acceptance_criteria"][0]
        criteria = [dict(first, id=f"AC-{i}", expected_stdout_regex=pattern)
                    for i, pattern in enumerate(patterns, start=1)]
        if prefixes:
            for ac, prefix in zip(criteria, prefixes):
                ac["verify_command"] = prefix + first["verify_command"]
        spec["acceptance_criteria"] = criteria
        spec["slices"][0]["ac_ids"] = [ac["id"] for ac in criteria]
        self.fx["spec"].write_text(json.dumps(spec))
        snapshot = slice_snapshot(self.fx["repo"], spec, "SLICE-1")
        for name in ("sg", "ver", "rev"):
            report = self.report(name)
            report["snapshot"] = snapshot
            if name == "ver":
                report["results"] = [dict(report["results"][0], ac_id=ac["id"]) for ac in criteria]
            self.fx[name].write_text(json.dumps(report))
        return first["verify_command"]

    def test_group_commands_by_the_exact_input_while_checking_the_executed_command(self):
        command = self.set_command_patterns("OK", "OK", "OK", prefixes=["", "\t", ""])
        markdown = self.render()
        self.assertIn(f"- AC-1, AC-3 · `{command}`", markdown)
        self.assertIn("- AC-2 · `" + repr("\t" + command) + "`", markdown)
        self.assertIn(r"\t" + command.split()[0], self.page.read_text())

    def test_command_checks_group_only_when_output_requirements_match(self):
        command = self.set_command_patterns("^AC1_", "OK$", "^AC1_", "")
        markdown = self.render()
        self.assertEqual(markdown.count(command), 3)
        self.assertIn(f"- AC-1, AC-3 · `{command}` · Output must match `^AC1_`", markdown)
        self.assertIn(f"- AC-2 · `{command}` · Output must match `OK$`", markdown)
        self.assertIn(f"- AC-4 · `{command}`", markdown.splitlines())
        page = self.page.read_text()
        for aid, pattern in (("AC-1", "^AC1_"), ("AC-2", "OK$"), ("AC-3", "^AC1_")):
            evidence = page.split(f"<b>{aid} · Command</b>")[1].split("</section>")[0]
            self.assertIn(f"<code>{pattern}</code>", evidence)

    def test_invalid_output_pattern_blocks_approval(self):
        for pattern in (["OK"], "("):
            with self.subTest(pattern=pattern):
                self.set_command_patterns(pattern)
                result = json.loads(self.render("--format", "json", expected=2))
                self.assertIn("expected_stdout_regex", result["errors"][0])
                self.assertFalse(self.page.exists())

    def test_proof_rows_preserve_literal_patterns_and_omit_empty_ones(self):
        pattern = r"^AC\d_OK$|other "
        self.set_command_patterns(pattern, "", None)
        first, empty, missing = json.loads(self.render("--format", "json"))["behavioral_proof"]
        self.assertEqual(first["expected_stdout_regex"], pattern)
        self.assertNotIn("expected_stdout_regex", empty)
        self.assertNotIn("expected_stdout_regex", missing)

    def test_html_findings_keep_literal_locations_with_their_titles(self):
        review = self.report("rev")
        paths = ("src/a b.py", "src/a\tb.py", "src/a\rb.py")
        review["findings"] = [dict(review["findings"][0], file=path, title=f"Issue <{i}>", id=f"EDGE-{i}")
                              for i, path in enumerate(paths)]
        review["counts"]["suggestion"] = len(paths)
        self.fx["rev"].write_text(json.dumps(review))
        self.render()
        html = self.page.read_text()
        items = [item.split("</li>")[0] for item in html.split("<li>")[1:]]
        for i, literal in enumerate((r"src/a b.py", r"src/a\tb.py", r"src/a\rb.py")):
            self.assertTrue(any(literal in item and f"Issue &lt;{i}&gt;" in item for item in items), literal)

    def test_commit_requires_an_unfiltered_self_review(self):
        review = self.report("rev")
        for changes in ({"author_mode": "teammate"}, {"counts": dict(review["counts"], suppressed=1)},
                        {"suppressed": [{"id": "EDGE-01", "reason": "below_confidence_threshold"}]}):
            with self.subTest(changes=changes):
                self.fx["rev"].write_text(json.dumps(dict(review, **changes)))
                result = json.loads(self.render("--format", "json", expected=2))
                self.assertIn("--mode self", result["errors"][0])
                self.assertFalse(self.page.exists())

    def test_small_bug_brief_explains_the_behavior_without_notes(self):
        spec = self.report("spec")
        spec["title"] = "Return None for division by zero"
        spec["scope"]["problem"] = "A zero divisor raises ZeroDivisionError."
        spec["slices"][0].update(title="Minimal root-cause fix for div-zero", ac_ids=["AC-1", "AC-2"])
        repro = spec["acceptance_criteria"][0]
        repro.update(statement="The reproduction command passes.", verify_command="python3 -m unittest tests.test_repro")
        del repro["expected_stdout_regex"]
        spec["acceptance_criteria"].append(dict(repro, id="AC-2", statement="Regression tests pass.",
                                                verify_command="python3 -m unittest discover -s tests"))
        self.fx["spec"].write_text(json.dumps(spec))
        snapshot = slice_snapshot(self.fx["repo"], spec, "SLICE-1")
        for key in ("sg", "ver", "rev"):
            report = self.report(key)
            report["snapshot"] = snapshot
            if key == "ver":
                report["results"] = [dict(report["results"][0], ac_id=ac["id"], statement=ac["statement"],
                                          command=ac["verify_command"]) for ac in spec["acceptance_criteria"]]
            self.fx[key].write_text(json.dumps(report))
        markdown = self.render("--commit-message", "Handle division by zero")
        for summary in (self.page.read_text().split("<details>")[0], markdown.split("| ID |")[0]):
            self.assertIn(spec["title"], summary)
            self.assertIn(spec["scope"]["problem"], summary)

    def test_commit_proposal_uses_stdout_without_saving_or_refreshing_a_brief(self):
        self.page.parent.mkdir()
        self.page.write_text("Previous export")
        message = "Keep retries independent " + "of " * 180 + "restarts"
        args = ("--commit-message", message)
        result = self.helper._run_brief(self.fx, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Gate #2 · Commit approval", result.stdout)
        self.assertIn(message, result.stdout)
        self.assertEqual(result.stdout.count("Do you approve"), 1)
        self.assertNotIn("Previous export", result.stdout)
        self.assertEqual(self.page.read_text(), "Previous export")
        self.assertEqual(list(self.page.parent.iterdir()), [self.page])
        stale = self.report("ver")
        stale["snapshot"] = "old"
        self.fx["ver"].write_text(json.dumps(stale))
        blocked = self.helper._run_brief(self.fx, *args)
        self.assertEqual(blocked.returncode, 2)
        self.assertNotIn("Do you approve", blocked.stdout + blocked.stderr)
        self.assertEqual(self.page.read_text(), "Previous export")

    def test_actionable_suggestions_and_each_assumption_visible_before_expanding(self):
        notes = self.fx["spec"].parent / "notes.json"
        notes.write_text(json.dumps({"assumptions": ["One process.", "Keys persist in memory."]}))
        self.render("--notes", str(notes), "--max-attention", "0")
        visible = self.page.read_text().split("<details>")[0]
        self.assertIn("Guard empty input", visible)
        self.assertIn("<li>One process.</li><li>Keys persist in memory.</li>", visible)

    def test_command_logs_stay_private_and_excluded_reviews_are_visible(self):
        ver = self.report("ver")
        ver["results"][0]["proof"] = "private command log"
        self.fx["ver"].write_text(json.dumps(ver))
        rev = self.report("rev")
        rev["coverage"] = [{"skill_name": "readability-review", "status": "not_applicable",
                            "summary": "Only <generated> code changed."}]
        rev["skills_run"] = ["readability-review"]
        self.fx["rev"].write_text(json.dumps(rev))
        markdown = self.render("--commit-message", "Fix </p><script>retry()</script>")
        page = self.page.read_text()
        for content in (page, markdown):
            self.assertIn("Gate #2 · Commit approval", content)
            self.assertIn("Only &lt;generated&gt; code changed.", content)
            self.assertIn("No project checks reported", content)
            self.assertIn("Billing UI changes", content)
            self.assertIn("Guard empty input", content)
            self.assertNotIn("<script>", content)
            self.assertNotIn("private command log", content)
        self.assertIn("Complexity warnings", page)
        self.assertNotIn('class="metrics"', page)
        self.assertEqual(feature._git(self.fx["repo"], "diff", "--cached", "--name-only"), "")

    def test_check_index_rejects_brief_out_even_when_staged_files_match(self):
        feature._git(self.fx["repo"], "add", "--", *self.report("sg")["changed_files"])
        checked = self.helper._run_brief(self.fx, "--check-index")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("Staged files match the reviewed changes.", checked.stdout)

        result = self.helper._run_brief(self.fx, "--check-index", "--brief-out", str(self.page))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stderr.splitlines()[-1],
                         "audit_brief.py: error: --brief-out is for the initial approval brief only")
        self.assertFalse(self.page.exists())

    def set_observation(self, observed):
        spec = self.report("spec")
        ac = spec["acceptance_criteria"][0]
        ac.pop("verify_command", None)
        ac.pop("expected_stdout_regex", None)
        ac.update(verification_type="runtime_evidence", evidence_prompt="Replay four simultaneous requests.",
                  expected_runtime_value=observed)
        self.fx["spec"].write_text(json.dumps(spec))
        snapshot = slice_snapshot(self.fx["repo"], spec, "SLICE-1")
        for name in ("sg", "ver", "rev"):
            report = self.report(name)
            report["snapshot"] = snapshot
            if name == "ver":
                report["results"][0].update(verification_type="runtime_evidence", observed_value=observed,
                                            proof="One record in the ledger after four requests.")
            self.fx[name].write_text(json.dumps(report))

    def test_observed_control_characters_do_not_collapse_into_spaces(self):
        self.set_observation("first\nsecond\tend\r<value>\r\n\\n")
        markdown = self.render()
        self.assertIn(r"first\\nsecond\\tend", markdown)
        self.assertNotIn("first second end", markdown)
        self.assertIn(r"first\nsecond\tend\r&lt;value&gt;\r\n\\n", self.page.read_text())

    def test_output_and_brief_require_separate_paths(self):
        for page, name in (("a.html", "a.html"), ("b.html", "B.html"), ("c.html", "c.html/report.json")):
            with self.subTest(name=name):
                output = self.page.parent / name
                brief = self.page.parent / page
                result = self.helper._run_brief(self.fx, "--out", str(output), "--brief-out", str(brief))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.strip(), "audit_brief error: Choose a separate path for --brief-out")
                self.assertFalse(brief.exists())
                self.assertFalse(output.exists())

    def test_optional_output_cannot_overwrite_a_prior_snapshot(self):
        self.render()
        original = self.page.read_bytes()
        fresh = self.page.with_name("second.html")
        for options in ((), ("--brief-out", str(fresh))):
            with self.subTest(options=options):
                result = self.helper._run_brief(self.fx, "--out", str(self.page), *options)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("unused", result.stderr)
                self.assertEqual(self.page.read_bytes(), original)
                self.assertFalse(fresh.exists())
        report = self.page.with_suffix(".json")
        result = self.helper._run_brief(self.fx, "--out", str(report), "--format", "json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report.read_text(), result.stdout)

    def test_counts_come_only_from_matching_observations(self):
        observed = '{"Requests":4,"Successes":4,"Charge records":1}'
        self.set_observation(observed)
        self.assertIn("Requests 4 · Successes 4 · Charge records 1", self.render())
        text = self.page.read_text()
        self.assertEqual(text.count("<dd>4</dd>"), 2)
        self.assertIn("<dt>Charge records</dt><dd>1</dd>", text)
        self.page.unlink()
        ver = self.report("ver")
        ver["results"][0]["observed_value"] = observed.replace(":1", ":2")
        self.fx["ver"].write_text(json.dumps(ver))
        self.render(expected=2)
        self.assertFalse(self.page.exists())

    def test_never_guess_metrics_from_free_text_or_ambiguous_counts(self):
        for value in ("4 requests, 1 charge", '{"x":4,"x":1}', '{"x":4,"y":true}', '{"x":-1,"y":3}',
                      '{"x":1,"y":"2"}', '[["x",4],["y",1]]', '{"x":1}', '{"x":3,"y":{}}',
                      '{"x":1, "y":2}', r'{"\u0078":1,"y":2}', '{"x":-0,"y":2}'):
            with self.subTest(value=value):
                self.assertEqual(observed_counts(value), [])

    def test_count_summary_and_lookalike_literal_have_distinct_evidence(self):
        for observed, kind in (('{"x":1,"y":2}', "Counts"), ("x 1 · y 2", "Value")):
            with self.subTest(observed=observed):
                self.set_observation(observed)
                result = self.helper._run_brief(self.fx)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"Runtime · {kind} · x 1 · y 2", result.stdout)

    def test_count_summary_requires_lossless_compact_json(self):
        self.assertEqual(observed_counts('{"x":1,"y":2}'), [("x", 1), ("y", 2)])
        self.assertEqual(observed_counts('{"x":1,"y":2,"z":3}'), [("x", 1), ("y", 2), ("z", 3)])
        self.assertEqual(observed_counts('{"x 1 · y":2,"z":3}'), [])
        self.set_observation('{"x":1,\n\t"y":2}')
        markdown = self.render()
        html = self.page.read_text()
        self.assertIn(r'{"x":1,\\n\\t"y":2}', markdown)
        self.assertNotIn("x 1 · y 2", markdown)
        self.assertIn(r'{&quot;x&quot;:1,\n\t&quot;y&quot;:2}', html)
        self.assertNotIn('class="metrics"', html)

    def test_unsubstantiated_all_passed_cannot_offer_approval(self):
        ver = self.report("ver")
        row = ver["results"][0]
        for results in ([], [row, row], [dict(row, status="FAIL")], [dict(row, statement="stale")],
                        [dict(row, exit_code=1)], [dict(row, command="true")], [dict(row, proof="")]):
            with self.subTest(results=results):
                self.fx["ver"].write_text(json.dumps(dict(ver, results=results)))
                self.assertFalse(json.loads(self.render("--format", "json", expected=2))["passed"])
                self.assertFalse(self.page.exists())

    def test_incomplete_review_or_failed_checks_cannot_offer_approval(self):
        review = self.report("rev")
        passed = {"skill_name": "test-integrity-review", "status": "pass"}
        for changes in (
            {"review_errors": ["Missing result"]}, {"findings": [{"severity": "blocking"}]},
            {"complete": False}, {"coverage": []}, {"coverage": [dict(passed, status="missing")]},
            {"coverage": [dict(passed, status="not_applicable")]}, {"coverage": [passed, passed]},
            {"coverage": [passed], "skills_run": None}, {"coverage": [passed], "skills_run": ["other"]},
            {"deterministic_checks": {"all_passed": False}},
            {"deterministic_checks": {"all_passed": True, "checks": [{"passed": False}]}},
            {"deterministic_checks": {"all_passed": True, "checks": [{"passed": "false"}]}},
            {"deterministic_checks": {"all_passed": True, "checks": [{"passed": 1}]}},
        ):
            with self.subTest(changes=changes):
                self.fx["rev"].write_text(json.dumps(dict(review, **changes)))
                self.render(expected=2)
                self.assertFalse(self.page.exists())

    def test_rejects_a_symlink_to_a_generated_brief(self):
        self.render("--commit-message", "Original proposal")
        original = self.page.read_bytes()
        link = self.page.parent / "link.html"
        link.symlink_to(self.page)
        result = self.helper._run_brief(self.fx, "--brief-out", str(link), "--commit-message", "New proposal")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr.strip(), "audit_brief error: --brief-out needs a regular .html file")
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.readlink(), self.page)
        self.assertEqual(self.page.read_bytes(), original)

    def test_rejects_a_directory_symlink_leading_outside_the_repo(self):
        outside = self.fx["repo"].parent / "outside"
        outside.mkdir()
        self.page.parent.mkdir()
        link = self.page.parent.resolve() / "redirect"
        link.symlink_to(outside, target_is_directory=True)
        for option, name, fmt in (("--brief-out", "fresh.html", "markdown"),
                                  ("--out", "fresh.md", "markdown"), ("--out", "fresh.json", "json")):
            with self.subTest(name=name):
                result = self.helper._run_brief(self.fx, option, str(link / name), "--format", fmt)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.strip(),
                                 "audit_brief error: The brief path must not leave the repository through a symlink")
        self.assertTrue(link.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])

    def test_preserves_project_files_and_unrelated_reports(self):
        self.page.parent.mkdir()
        self.page.write_text("other report")
        self.render(expected=1)
        for path in (self.page.parent / "link.html", self.fx["repo"] / "src/index.html",
                     self.page.parent / "brief.json"):
            with self.subTest(path=path):
                if path.name == "link.html":
                    path.symlink_to(self.page)
                result = self.helper._run_brief(self.fx, "--brief-out", str(path))
                self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.page.read_text(), "other report")
        self.assertFalse((self.fx["repo"] / "src/index.html").exists())
