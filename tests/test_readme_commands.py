"""README fenced ``athenaeum ...`` commands must exist in the real parser."""

from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path

from athenaeum.cli import build_parser

README = Path(__file__).resolve().parent.parent / "README.md"
_FENCE = re.compile(r"^```[a-z]*\n(.*?)^```", re.S | re.M)


def extract_commands(text: str) -> list[list[str]]:
    """Return argv (without the leading ``athenaeum``) for each fenced command."""
    commands: list[list[str]] = []
    for block in _FENCE.findall(text):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("athenaeum "):
                tokens = shlex.split(line, comments=True)
                commands.append(tokens[1:])
    return commands


def check_command(parser: argparse.ArgumentParser, argv: list[str]) -> list[str]:
    """Return a list of problems with ``argv`` against ``parser`` (empty = ok)."""
    problems: list[str] = []
    flags = {o for a in parser._actions for o in a.option_strings}
    current = parser
    rest = list(argv)
    while True:
        sub = next(
            (a for a in current._actions if isinstance(a, argparse._SubParsersAction)),
            None,
        )
        if sub is None:
            break
        nxt = next((i for i, t in enumerate(rest) if not t.startswith("-")), None)
        if nxt is None or rest[nxt] not in sub.choices:
            # A group (e.g. ``decisions``) with no subcommand is a usage error
            # at runtime even though argparse does not mark it required.
            if nxt is not None or current is not parser:
                problems.append(f"missing or unknown subcommand in {argv!r}")
            break
        # Flags before the subcommand belong to the parent parser.
        for tok in rest[:nxt]:
            if tok.startswith("-") and tok.split("=")[0] not in flags:
                problems.append(f"unknown flag {tok!r} in {argv!r}")
        current = sub.choices[rest[nxt]]
        flags |= {o for a in current._actions for o in a.option_strings}
        rest = rest[nxt + 1 :]
    for tok in rest:
        if tok.startswith("-") and tok.split("=")[0] not in flags:
            problems.append(f"unknown flag {tok!r} in {argv!r}")
    return problems


def test_readme_has_commands() -> None:
    assert len(extract_commands(README.read_text())) >= 5


def test_readme_commands_exist_in_parser() -> None:
    parser = build_parser()
    problems = [
        p for argv in extract_commands(README.read_text()) for p in check_command(parser, argv)
    ]
    assert not problems, problems


def test_planted_nonexistent_flag_fails() -> None:
    parser = build_parser()
    text = README.read_text() + "\n```bash\nathenaeum run --no-such-flag\n```\n"
    problems = [p for argv in extract_commands(text) for p in check_command(parser, argv)]
    assert any("--no-such-flag" in p for p in problems)


def test_unknown_decisions_subcommand_fails() -> None:
    assert check_command(build_parser(), ["decisions", "no-such-verb"])
