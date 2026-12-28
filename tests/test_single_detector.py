# SPDX-License-Identifier: Apache-2.0
"""One definition of a private value (athenaeum#3525).

What an email address or a phone number looks like is defined once, in the
recogniser registry (:mod:`athenaeum.sensitivity`, built on the patterns in
:mod:`athenaeum.contact_patterns`). Every other module asks the registry instead of
keeping its own pattern, so the same string cannot be a private value to one
module and not to another.

Two guards:

- :func:`test_no_private_contact_pattern_outside_the_registry` scans
  ``src/athenaeum`` for a regular-expression literal shaped like an address
  or a phone number. Only ``sensitivity.py`` and ``contact_patterns.py`` may hold one. The
  scan is a tripwire for the common case, not proof: it cannot recognise
  every way to write such a pattern.
- :func:`test_modules_agree_on_a_shared_fixture_set` runs a committed list of
  strings through every module that detects an address or a number and checks
  they all give the registry's answer.

All fixture values are synthetic.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import identity_resolution, page_description, registry, sensitivity


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


SRC = Path(__file__).resolve().parent.parent / "src" / "athenaeum"

#: The two files allowed to hold an address or number pattern.
ALLOWED = frozenset({"sensitivity.py", "contact_patterns.py"})

#: An email-address pattern: a repeated character class or group directly
#: before ``@``, as in ``[A-Za-z0-9._%+-]+@`` or ``[\w.+-]+@``. A literal
#: address (``noreply@``) has no class before the ``@`` and does not match.
_EMAIL_SHAPE = re.compile(r"[\]\)](?:[+*]|\{\d*,?\d*\})@")

#: A phone-number pattern: a character class holding a digit, whitespace and
#: at least one of the separators ``( ) . -``, repeated at least five times,
#: as in ``[\d\s().-]{7,}``. A class repeated with ``*`` (a numeric-list
#: shape, not a number) does not match.
_PHONE_SHAPE = re.compile(
    r"\[(?=[^\]]*\\d)(?=[^\]]*(?:\\s| ))(?=[^\]]*[().\-])[^\]]*\]\{(?P<min>\d+),"
)


def _is_contact_pattern(literal: str) -> bool:
    """True when *literal* reads as an address or a phone-number pattern."""
    if _EMAIL_SHAPE.search(literal):
        return True
    return any(int(m.group("min")) >= 5 for m in _PHONE_SHAPE.finditer(literal))


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """``id()`` of every string constant that is a bare expression statement.

    Docstrings and bare string statements are prose, not patterns; a
    docstring that quotes a regular expression to explain it is not a second
    definition.
    """
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            ids.add(id(node.value))
    return ids


def _contact_patterns_in(path: Path) -> list[tuple[int, str]]:
    """Every ``(line, literal)`` in *path* that reads as a contact pattern."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    prose = _docstring_nodes(tree)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in prose
            and _is_contact_pattern(node.value)
        ):
            hits.append((node.lineno, node.value))
    return hits


def test_no_private_contact_pattern_outside_the_registry() -> None:
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if path.parent == SRC and path.name in ALLOWED:
            continue
        for line, literal in _contact_patterns_in(path):
            offenders.append(f"{path.relative_to(SRC.parent)}:{line}: {literal!r}")
    assert not offenders, (
        "An address or phone-number pattern lives outside the sensitivity "
        "registry. Call athenaeum.sensitivity (email_matches / phone_matches / "
        "classify) instead of keeping a private pattern:\n" + "\n".join(offenders)
    )


def test_the_registry_itself_holds_the_patterns() -> None:
    """Positive control: the scan finds the definitions where they live."""
    assert _contact_patterns_in(
        SRC / "contact_patterns.py"
    ), "scan no longer sees contact_patterns.py's patterns"


@pytest.mark.parametrize(
    "literal",
    [
        # The three private patterns this guard replaced (athenaeum#3525).
        r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
        r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+",
        r"(?<![\w-])\+?\d[\d\s().-]{7,}\d(?![\w-])",
    ],
)
def test_the_scan_flags_the_patterns_it_replaced(literal: str) -> None:
    assert _is_contact_pattern(literal)


@pytest.mark.parametrize(
    "literal",
    [
        "noreply@",
        r"^[\d\s().-]*\d[-\d\s().]*$",
        r"^\d{4}-\d{2}-\d{2}$",
        "!&*[]{}>|@`\"'%,",
    ],
)
def test_the_scan_ignores_non_contact_patterns(literal: str) -> None:
    assert not _is_contact_pattern(literal)


# --------------------------------------------------------------------------- #
# Agreement on a shared fixture set
# --------------------------------------------------------------------------- #

#: Committed fixture strings. Each runs through every module below.
SHARED_FIXTURES: tuple[str, ...] = (
    "Write to jane@example.com about the pilot",
    "Newsletter goes to jane+news@example.com weekly",
    "Her work address is jane.doe@mail.example.com now",
    "Questions? Ask jane@example.com.",
    "Two contacts: jane@example.com, sam@example.org",
    "Call +31 6 1234 5678 before noon",
    "See run 1234567890 for the failure",
    "Founded 2019-2021 in Utrecht",
    "Order ref 2026-12-10 shipped",
    "No private value in this sentence",
)


def _registry_values(text: str, recognizer: str) -> list[str]:
    return [
        hit.match.value
        for hit in sensitivity.classify(text=text)
        if hit.match.recognizer == recognizer
    ]


def _strip(text: str, values: list[str]) -> str:
    for value in values:
        text = text.replace(value, "")
    return text


def _registry_description(text: str) -> str | None:
    """What a description should read after the registry's values are removed."""
    without_emails = _strip(text, _registry_values(text, "email"))
    stripped = _strip(without_emails, _registry_values(without_emails, "phone"))
    stripped = " ".join(stripped.split()).strip(" -:;,'")
    return stripped or None


def _body_email_index_values(tmp_path: Path, text: str) -> set[str]:
    wiki = tmp_path / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    for old in wiki.glob("*.md"):
        old.unlink()
    meta = yaml.dump({"uid": "p1", "type": "person", "name": "Jane"}, sort_keys=False)
    (wiki / "jane.md").write_text(f"---\n{meta}---\n\n{text}\n", encoding="utf-8")
    index = registry.build_body_email_index(_wiki_store(wiki))
    return set(index["addresses"])


@pytest.mark.parametrize("text", SHARED_FIXTURES)
def test_modules_agree_on_a_shared_fixture_set(text: str, tmp_path: Path) -> None:
    emails = _registry_values(text, "email")

    # identity_resolution: query-shape detection must agree on what an address is.
    assert identity_resolution.carries_email_shape(text) is bool(emails)
    expected_sole = emails[0] if len(emails) == 1 else None
    assert identity_resolution.sole_email_token(text) == expected_sole

    # registry: the body-address index collects exactly the registry's addresses.
    assert _body_email_index_values(tmp_path, text) == {
        registry.body_email_key(e) for e in emails
    }

    # page_description: the description strip removes exactly the registry's values.
    assert page_description.normalize_description(text) == _registry_description(text)


def test_shared_fixtures_cover_the_named_cases() -> None:
    """The committed list keeps the cases the issue names."""
    joined = "\n".join(SHARED_FIXTURES)
    assert "jane@example.com" in joined  # plain
    assert "+news@" in joined  # plus-addressed
    assert "@mail.example." in joined  # sub-domain
    assert "jane@example.com." in joined  # trailing punctuation
    assert "run 1234567890" in joined  # a digit run that is a record id


def test_email_and_phone_helpers_match_classify() -> None:
    text = "Mail jane@example.com or call +31 6 1234 5678; run 1234567890"
    assert [m.value for m in sensitivity.email_matches(text)] == _registry_values(text, "email")
    assert [m.value for m in sensitivity.phone_matches(text)] == _registry_values(text, "phone")
    assert all(m.span is not None for m in sensitivity.email_matches(text))
