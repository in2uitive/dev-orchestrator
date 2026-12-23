"""Inline Markdown and opt-in offline HTML. Treat all project and report strings as data."""

from __future__ import annotations

import json
import os
import re
import secrets
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from html import escape
from pathlib import Path
from typing import Any

from shared.risk import detect_risk_surfaces


def _one_line(value: Any) -> str:
    return "".join(c for c in str(value).replace("\n", " ").replace("\t", " ") if c.isprintable())


def markdown_text(value: Any) -> str:
    """Keep project and reviewer text on one line in Markdown paragraphs and tables."""
    text = escape(_one_line(value), quote=False)
    return re.sub(r"([\\*\[\]~|`_])", r"\\\1", text)


def literal_text(value: Any) -> str:
    """Quote unusual literals so one-line Markdown preserves their exact contents."""
    text = str(value)
    if text != text.strip(" ") or "  " in text:
        # Renderers can collapse a run of spaces, even inside inline code.
        return repr(text).replace(" ", r"\x20")
    if not text.isprintable() or "\\" in text or text.startswith(("'", '"')):
        return repr(text)
    return text


def markdown_code(value: Any) -> str:
    """Fence inline code even when a command, path or message contains backticks."""
    text = literal_text(value)
    fence = "`" * (1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


@contextmanager
def _open_directory(path: Path) -> Iterator[int]:
    """Pin each component of a resolved path without following newly swapped links."""
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise OSError("HTML export requires directory-relative file operations without symlink following")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current = os.open(path.anchor, flags)
    try:
        for name in path.parts[1:]:
            try:
                child = os.open(name, flags, dir_fd=current)
            except FileNotFoundError:
                try:
                    os.mkdir(name, 0o700, dir_fd=current)
                except FileExistsError:
                    pass  # A concurrent writer created it. Reopen with the same protections.
                child = os.open(name, flags, dir_fd=current)
            os.close(current)
            current = child
        yield current
    finally:
        os.close(current)


def _same_directory(path: Path, directory: Path) -> bool:
    """Existing paths can refer to the same directory with different spellings."""
    try:
        return path.samefile(directory)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _checkout_ancestor(directory: Path, root: Path) -> Path | None:
    """Find the checkout in a directory's ancestry, including the directory itself."""
    if directory.is_relative_to(root):
        return root
    return next((p for p in (directory, *directory.parents) if _same_directory(p, root)), None)


def _file_key(path: Path) -> Path:
    """Reserve names conservatively even before a case-insensitive volume creates them."""
    return Path(unicodedata.normalize("NFC", str(path).casefold()))


def write_brief(filename: str | Path, page: str, repo: str, *,
                reserved: list[str | Path | None], html: bool = True) -> None:
    """Publish a complete, immutable snapshot without replacing any existing file."""
    target, root = Path(filename), Path(repo).resolve()
    if html and (target.suffix.lower() != ".html" or target.is_symlink()):
        raise ValueError("--brief-out needs a regular .html file")
    if not html and target.is_symlink():
        raise ValueError("--out needs a new regular file")
    dest = target.parent.resolve() / target.name
    key = _file_key(dest)
    for name in reserved:
        if name:
            other = _file_key(Path(name).resolve())
            if other.is_relative_to(key) or key.is_relative_to(other):
                raise ValueError("Choose a separate path for " + ("--brief-out" if html else "--out"))
    checkout = _checkout_ancestor(dest.parent, root)
    if checkout is not None:
        parts = dest.relative_to(checkout).parts
        harness = root / ".harness"
        in_harness = parts[0] == ".harness" or _same_directory(checkout / parts[0], harness)
        if len(parts) < 2 or harness.is_symlink() or not in_harness:
            raise ValueError("Save local briefs inside .harness/ or outside the target repo")
    else:
        # An alias for the checkout can precede a second link that points outside it.
        # Resolving links before and after collapsing '..' must give the same directory.
        absolute = Path(os.path.abspath(target))
        if (absolute.parent.resolve() != dest.parent or _checkout_ancestor(absolute.parent, root) is not None
                or any(p.is_symlink() and _checkout_ancestor(p.resolve(), root) is not None for p in absolute.parents)):
            raise ValueError("The brief path must not leave the repository through a symlink")
    with _open_directory(dest.parent) as directory:
        temp = f".brief-{secrets.token_hex(16)}.tmp"
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(page.encode("utf-8"))
            # Publish only the complete file and never replace another writer's output.
            try:
                os.link(temp, dest.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError as exc:
                raise ValueError("Brief destination already exists. Choose an unused filename.") from exc
        finally:
            os.unlink(temp, dir_fd=directory)


_SIGNATURE = '<!doctype html>\n<!-- dev-orchestrator decision brief -->'
_METHOD = {"runtime_evidence": "Runtime observation", "command": "Command", "manual": "Manual check"}


def _text(value: Any) -> str:
    return escape("".join(c for c in str(value) if c.isprintable() or c in "\n\t"))


def _page(gate: str, title: str, context: str, content: str, revision: str) -> str:
    css = Path(__file__).with_name("brief.css").read_text(encoding="utf-8")
    return f'''{_SIGNATURE}
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{_text(gate)} · {_text(title)}</title><style>{css}</style></head>
<body><main>
<header><strong>dev-orchestrator</strong><span>{_text(context)}</span></header>
<article><div class="gate">{_text(gate)}</div><h1>{_text(title)}</h1>
{content}
</article>
<footer>Read-only snapshot · {_text(revision[:12])} · Give approval in your agent session.</footer>
</main></body></html>'''


def _list(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{_text(item)}</li>" for item in items) + "</ul>"


def _notice(title: str, items: list[str]) -> str:
    if not items:
        return ""
    return f'<aside><strong>{_text(title)}</strong>{_list(items)}</aside>'


def _details(label: str, content: str) -> str:
    return f"<details><summary>{_text(label)}</summary>{content}</details>"


def _code(value: Any) -> str:
    return f"<code>{escape(literal_text(value))}</code>"


def _paths(paths: list[str]) -> str:
    return " ".join(map(_code, paths))


def _criterion(ac: dict[str, Any]) -> str:
    method = ac["verification_type"]
    check = ac.get("verify_command") if method == "command" else ac.get("evidence_prompt")
    expected = ac.get("expected_runtime_value") if method == "runtime_evidence" else ac.get("expected_stdout_regex")
    expectation = f'<p>Expected {_code(expected)}</p>' if expected else ""
    kind = ac["kind"].replace("_", " ")
    return (f'<section><b>{_text(ac["id"])}</b> · {_text(kind)} · {_text(_METHOD[method])}'
            f'<p>{_code(check)}</p>{expectation}</section>')


def render_spec(spec: dict[str, Any], digest: str, warnings: list[str]) -> str:
    scope = spec["scope"]
    slices = spec["slices"]
    risks = detect_risk_surfaces([p for sl in slices for p in sl["allowed_paths"]])
    criteria = spec["acceptance_criteria"]
    statements = {ac["id"]: ac["statement"] for ac in criteria}
    sections = [
        f'<p>{_text(scope["problem"])}</p>',
        '<h2>Proposed approach</h2>',
        f'<p>{_text(scope["simplest_viable_approach"])}</p>',
        _notice("Outside this spec", scope["non_goals"]),
        _notice("Review before approval", warnings + [f"Sensitive paths · {k.replace('_', ' ')}" for k in risks]),
        '<h2>What will change</h2>',
    ]
    for item in slices:
        behaviors = "".join(f'<p><b>{_text(aid)}</b> &nbsp;{_text(statements[aid])}</p>' for aid in item["ac_ids"])
        sections.append(f'<section><b>{_text(item["id"])}</b> &nbsp;<strong>{_text(item["title"])}</strong>'
                        f'{behaviors}</section>')
    paths = "".join(f'<p>{_text(item["id"])} · {_paths(item["allowed_paths"])}</p>' for item in slices)
    sections += [
        _details("Verification steps and files in scope", paths + "".join(map(_criterion, criteria))),
        '<p class="next">Approval covers this plan. Each commit needs separate approval.</p>',
    ]
    return _page("Gate #1 · Spec approval", spec["title"], spec["slug"], "".join(sections), digest)


def observed_counts(value: str) -> list[tuple[str, int]]:
    """Display short, exact count observations. Never derive numbers from logs or prose."""
    if len(value) > 512:
        return []
    try:
        pairs = json.loads(value, object_pairs_hook=list)
    except ValueError:
        return []
    if not (value.lstrip().startswith("{") and isinstance(pairs, list) and 2 <= len(pairs) <= 4):
        return []
    if len({k for k, _ in pairs}) != len(pairs) or any(
        not k.strip() or not k.isprintable() or "·" in k or len(k) > 32
        or type(v) is not int or not 0 <= v <= 99999999
        for k, v in pairs
    ):
        return []
    # Verification compares the exact string. Fall back to the literal for
    # noncanonical whitespace, escaped keys or alternate number spellings.
    if json.dumps(dict(pairs), ensure_ascii=False, separators=(",", ":")) != value:
        return []
    return pairs


def _measurements(value: str) -> str:
    pairs = observed_counts(value)
    if not pairs:
        return f'<p>Observed {_code(value)}</p>'
    return '<dl class="metrics">' + "".join(
        f'<div><dt>{escape(literal_text(label))}</dt><dd>{count}</dd></div>' for label, count in pairs
    ) + '</dl>'


def _proof(row: dict[str, Any]) -> str:
    method = _METHOD[row["verification_type"]]
    observed = row.get("observed_value")
    detail = f'<p class="evidence">{_text(row["detail"])}</p>'
    if observed is not None:
        detail = _measurements(observed)
    if row.get("command"):
        detail += f'<p>{_code(row.get("proposed_command", row["command"]))}</p>'
        if row.get("expected_stdout_regex"):
            detail += f'<p>Output matched {_code(row["expected_stdout_regex"])}</p>'
    return (f'<section><b>{_text(row["ac_id"])} · {_text(method)}</b>'
            f'<p>{_text(row["statement"])}</p>{detail}</section>')


def render_commit(brief: dict[str, Any], review: dict[str, Any]) -> str:
    gates = brief["gates"]
    notes = brief.get("notes") or {}
    counts = gates["review_counts"]
    title = brief["slice_title"] if notes.get("mental_model") else brief["spec_title"]
    overview = notes.get("mental_model") or brief["problem"]
    limits = list(brief.get("assumption_items", []))
    if not limits and notes.get("assumptions"):
        limits.append(notes["assumptions"])
    suggestions = [item["title"] for item in review.get("findings", [])
                   if item.get("severity") == "suggestion" and item.get("title")]
    risks = [name.replace("_", " ") for name in gates["risk_surfaces"]]
    if risks:
        limits.append("Sensitive paths · " + ", ".join(risks))
    coverage = review.get("coverage") or []
    limits.extend(f"Review did not apply · {reason}" for reason in brief["review_exclusions"])
    proofs = brief["behavioral_proof"]
    observed = [r for r in proofs if "observed_value" in r]
    feature = observed[0] if len(observed) == 1 else None
    if len(proofs) == 1:
        feature = proofs[0]
    sections = [
        f'<p>{_text(overview)}</p>' if overview != title else "",
        _proof(feature) if feature else "",
        _notice("Review suggestions", suggestions),
        _notice("Scope and limits", limits),
        '<p class="evidence"><strong>Outside scope</strong> · '
        + " · ".join(map(_text, brief["non_goals"])) + "</p>" if brief["non_goals"] else "",
    ]
    summary = "Review complete · " + " · ".join(
        f'{counts[key]} {label}' + ("s" if counts[key] != 1 else "")
        for key, label in (("blocking", "blocker"), ("suggestion", "suggestion"), ("nit", "nit"))
        if key == "blocking" or counts[key]
    )
    sections.append(f'<p>{_text(summary)}</p>')
    command_count = sum(r["verification_type"] == "command" for r in proofs)
    checks = brief["review_checks"]
    if command_count and review.get("deterministic_checks", {}).get("skipped"):
        checks += " Verification ran separately."
    sections.append(f'<p class="evidence">{_text(checks)}</p>')
    locations = "".join(
        f'<li>{_code(entry["location"])} — {_text(entry["detail"])}</li>' for entry in brief["attention_map"]
    )
    files = f'<p>{_paths(brief["changed_files"])}</p>'
    if title != brief["slice_title"]:
        files = f'<p>{_text(brief["slice_title"])}</p>' + files
    rows = [f'{item["skill_name"]} · {item["status"].replace("_", " ")}' for item in coverage]
    if gates["soft_warnings"]:
        sections.append(f'<p>Complexity warnings · {gates["soft_warnings"]}</p>')
    evidence = "".join(_proof(row) for row in proofs if row is not feature)
    passed = "1 criterion passed" if len(proofs) == 1 else f'{gates["ac_passed"]} of {gates["ac_total"]} criteria passed'
    if evidence:
        sections.append(_details(f'{passed} · See evidence', evidence))
    else:
        sections.append(f'<p class="evidence">{passed}</p>')
    file_count = gates["files_changed"]
    sections.append(_details(
        f'{file_count} file{"s" if file_count != 1 else ""} · {gates["diff_lines"]} diff lines · Review details',
        files + _list(rows) + (f"<ul>{locations}</ul>" if locations else "")
        + f'<p>{_text(notes.get("key_invariant", ""))}</p>',
    ))
    if brief.get("commit_message"):
        sections.append(f'<p class="message"><strong>Proposed commit</strong> {_text(brief["commit_message"])}</p>')
    sections.append('<p class="next">After approval, the agent checks that the staged changes still match this review before committing.</p>')
    return _page("Gate #2 · Commit approval", title, f'{brief["slug"]} / {brief["slice_id"]}',
                 "".join(sections), review["snapshot"])
