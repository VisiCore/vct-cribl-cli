#!/usr/bin/env python3
"""Regenerate the parts of the docs that are derived from the code.

    python scripts/update_docs.py           # rewrite what is out of date
    python scripts/update_docs.py --check   # exit 1 if anything is out of date

Command lists and counts drift as soon as a command is added, so they are not
written by hand:

- ``docs/commands.md``: the tables of factory-generated commands (between the
  ``<!-- generated:factory-commands -->`` markers), from ``commands/registry.py``
- ``README.md`` and ``CLAUDE.md``: the lists of hand-written and generated
  commands and their counts

``tests/unit/test_docs.py`` fails while any of them is out of date.
"""
from __future__ import annotations

import re
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import click  # noqa: E402

from cribl_cli.cli import cli  # noqa: E402
from cribl_cli.commands.registry import ALL_OPS, REGISTRY  # noqa: E402

BEGIN = "<!-- generated:factory-commands (scripts/update_docs.py) -->"
END = "<!-- /generated:factory-commands -->"

# (scope, heading) in the order the sections appear.
SECTIONS = [
    ("group", "Group-scoped (use `-g, --group`)"),
    ("global", "Global-scoped (no group needed)"),
    ("search", "Search-scoped (default group: `default_search`)"),
    ("searchgroup", "Alerting (in the search group, outside `/search/`; default group: `default_search`)"),
    ("lake", "Lake-scoped (use `--lake`; defaults to `default`, the single lake in a Cribl Cloud workspace)"),
]
ROOTS = {
    "group": "/api/v1/m/{group}/",
    "global": "/api/v1/",
    "search": "/api/v1/m/{group}/search/",
    "searchgroup": "/api/v1/m/{group}/",
    "lake": "/api/v1/products/lake/lakes/{lake}/",
}
NOTES = {
    "encryption-keys": "field-encryption keys are per group",
    "collectors": "the saved collectors the UI lists",
    "collector-types": "the catalog of collector types, not the saved collectors",
    "credentials": "workspace-wide",
}


def generated_names() -> list[str]:
    return sorted(reg.name for reg in REGISTRY)


def hand_written_names() -> list[str]:
    generated = set(generated_names())
    return sorted(name for name, cmd in cli.commands.items() if name not in generated and not cmd.hidden)


def factory_tables() -> str:
    """The per-scope tables of generated commands."""
    out = []
    for scope, heading in SECTIONS:
        rows = [reg for reg in REGISTRY if reg.endpoint.scope == scope]
        if not rows:
            continue
        out += [f"### {heading}", "", f"API path is relative to `{ROOTS[scope]}`.", "",
                "| Command | Operations | API path |", "|---|---|---|"]
        for reg in rows:
            ops = "all" if list(reg.operations) == list(ALL_OPS) else ", ".join(reg.operations)
            notes = [NOTES[reg.name]] if reg.name in NOTES else []
            if getattr(reg.endpoint, "singleton", False):
                notes.append("a single object: `get` takes no id")
            if scope == "group" and not reg.transfer:
                notes.append("not part of `groups export`")
            note = f" ({'; '.join(notes)})" if notes else ""
            out.append(f"| `{reg.name}` | {ops} | `{reg.endpoint.path}`{note} |")
        out.append("")
    return "\n".join(out).rstrip("\n")


def _code_list(names: list[str], width: int = 100) -> str:
    """`a`, `b`, `c` wrapped to *width* without breaking a name."""
    return textwrap.fill(", ".join(f"`{n}`" for n in names), width=width,
                         break_on_hyphens=False, break_long_words=False)


def _sub(pattern: str, replacement, text: str, what: str, flags: int = 0) -> str:
    new, count = re.subn(pattern, replacement, text, count=1, flags=flags)
    if count != 1:
        raise SystemExit(f"update_docs: could not find {what}")
    return new


def render_commands_md(text: str) -> str:
    block = f"{BEGIN}\n\n{factory_tables()}\n\n{END}"
    return _sub(re.escape(BEGIN) + r".*?" + re.escape(END), lambda _m: block, text,
                "the generated:factory-commands block in docs/commands.md", flags=re.S)


def render_readme(text: str) -> str:
    hand, generated = hand_written_names(), generated_names()
    text = _sub(r"### Hand-written commands \(\d+\)", f"### Hand-written commands ({len(hand)})", text,
                "the hand-written heading in README.md")

    # The table keeps its hand-written descriptions; rows are added or dropped to match the CLI.
    table = re.search(r"(\| Command \| Description \|\n\|---\|---\|\n)((?:\|.*\|\n)+)", text)
    if not table:
        raise SystemExit("update_docs: could not find the hand-written command table in README.md")
    described = {}
    for row in table.group(2).splitlines():
        name = re.match(r"\| `([^`]+)` \|", row)
        if name:
            described[name.group(1)] = row
    kept = [n for n in described if n in hand]  # existing order first, then new ones
    rows = [described[n] for n in kept] + [
        f"| `{n}` | {_first_sentence(cli.commands[n])} |" for n in hand if n not in described
    ]
    text = text[:table.start(2)] + "\n".join(rows) + "\n" + text[table.end(2):]

    text = _sub(r"<strong>Factory-generated commands \(\d+\)</strong>",
                f"<strong>Factory-generated commands ({len(generated)})</strong>", text,
                "the factory-generated summary in README.md")
    return _sub(r"(</summary>\n\n).*?(\n\n</details>)",
                lambda m: m.group(1) + _code_list(generated) + m.group(2), text,
                "the factory-generated list in README.md", flags=re.S)


def _first_sentence(cmd: click.Command) -> str:
    text = " ".join((cmd.help or "").split("\n\n", 1)[0].split())
    return text.rstrip(".")


def render_claude_md(text: str) -> str:
    hand, generated = hand_written_names(), generated_names()
    text = _sub(r"\*\*Hand-written \(\d+\):\*\*", f"**Hand-written ({len(hand)}):**", text,
                "the hand-written count in CLAUDE.md")
    text = _sub(r"\*\*Factory-generated \(\d+\):\*\*", f"**Factory-generated ({len(generated)}):**", text,
                "the factory-generated count in CLAUDE.md")
    text = _sub(r"(\*\*Hand-written commands:\*\* )[^\n]*(?:\n[^\n]+)*",
                lambda m: _plain_list_after(m.group(1), hand), text, "the hand-written list in CLAUDE.md")
    return _sub(r"(\*\*Factory-generated commands \(standard CRUD\):\*\* )[^\n]*(?:\n[^\n]+)*",
                lambda m: _plain_list_after(m.group(1), generated), text, "the factory-generated list in CLAUDE.md")


def _plain_list_after(label: str, names: list[str]) -> str:
    return textwrap.fill(label + ", ".join(names), width=80, break_on_hyphens=False, break_long_words=False)


FILES = {
    "docs/commands.md": render_commands_md,
    "README.md": render_readme,
    "CLAUDE.md": render_claude_md,
}


def render() -> dict[str, tuple[str, str]]:
    """``{file: (current text, up-to-date text)}``."""
    return {name: ((ROOT / name).read_text(), fn((ROOT / name).read_text())) for name, fn in FILES.items()}


def main(argv: list[str]) -> int:
    check = "--check" in argv
    stale = [name for name, (current, wanted) in render().items() if current != wanted]
    if check:
        for name in stale:
            print(f"out of date: {name} (run: python scripts/update_docs.py)")
        return 1 if stale else 0
    for name in stale:
        (ROOT / name).write_text(render()[name][1])
        print(f"updated {name}")
    if not stale:
        print("docs are up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
