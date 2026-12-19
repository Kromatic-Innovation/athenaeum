# SPDX-License-Identifier: Apache-2.0
"""Tests for athenaeum.repair (tag-indent + value-quoting passes)."""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import _cli_shared, cli
from athenaeum.repair import (
    LEGACY_SLUG_MAP,
    migrate_legacy_source_slugs,
    repair_tag_indent,
    repair_value_quoting,
)


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


@pytest.fixture(autouse=True)
def _isolate_default_knowledge_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue athenaeum#2452: the three ``--bounce-fold`` tests below that omit
    ``--knowledge-root`` (``test_cli_bounce_fold_dry_run_returns_2_and_does_not_write``,
    ``test_cli_bounce_fold_clean_store_returns_0``,
    ``test_cli_bounce_fold_missing_contacts_root_returns_1``) reach
    ``_cmd_repair._cmd_repair_bounce_fold``'s
    ``knowledge_root = _resolve_knowledge_root(args, attr="knowledge_root")``
    with no override, which falls back to the real default. Issue
    athenaeum#2445 routed ``_cmd_repair.py``'s knowledge-root fallback through
    ``athenaeum._cli_shared._resolve_knowledge_root`` instead of a
    locally-imported ``DEFAULT_KNOWLEDGE_ROOT`` — the module "no longer binds
    the name at all" (see ``tests/fixtures/default_root_guard.py``'s
    ``default_knowledge_root_under_lock`` docstring) — so the fallback's
    actual source of truth is ``_cli_shared``'s own bound
    ``DEFAULT_KNOWLEDGE_ROOT``, not ``athenaeum._cmd_repair``'s. On a machine
    with a real ``~/knowledge`` (carrying a real ``athenaeum.yaml``), the
    resulting ``load_config(knowledge_root)`` call genuinely opens it,
    tripping the athenaeum#2183 default-root-open guard.

    The file's OTHER bounce-fold tests already learned this lesson one test
    at a time (`--knowledge-root` passed explicitly, or the
    `default_knowledge_root_under_lock` fixture for the one that needs the
    default separately locked) — this autouse fixture covers the three that
    didn't, once, the same way `tests/test_spend.py`'s
    `_isolate_default_knowledge_root` covers its own file's omissions.
    Every other mode in this file (`--tag-indent`/`--all`/
    `--legacy-source-slugs`) takes `--wiki-root` directly and never consults
    `DEFAULT_KNOWLEDGE_ROOT`, so this redirect cannot affect them.
    """
    monkeypatch.setattr(
        _cli_shared, "DEFAULT_KNOWLEDGE_ROOT", tmp_path / "unused-default-knowledge-root"
    )


# ---------------------------------------------------------------------------
# Fixture builders


# A wiki where Apollo enricher spliced "  - apollo:enriched" into a 0-space
# tag block — fails yaml.safe_load until tag-indent normalization runs.
TAG_INDENT_BROKEN = """\
---
uid: person:bob
type: person
name: Bob Test
tags:
- person
  - apollo:enriched
- warm
emails:
- bob@example.com
- bob@example.net
---

# Bob Test

Body content.
"""

# Already-clean wiki with 2-space tag indent — must be a no-op.
TAG_INDENT_CLEAN = """\
---
uid: person:alice
type: person
name: Alice Test
tags:
  - person
  - warm
---

Body.
"""

# A wiki where current_title is unquoted and starts with "[" — breaks YAML.
VALUE_QUOTING_BROKEN = """\
---
uid: person:carol
type: person
name: Carol Test
current_title: [Founder] CEO
current_company: Acme
---

Body.
"""

# Already-clean — must be a no-op.
VALUE_QUOTING_CLEAN = """\
---
uid: person:dan
type: person
name: Dan Test
current_title: "VP Engineering"
---

Body.
"""


def _make_wiki(tmp_path: Path, files: dict[str, str]) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for name, content in files.items():
        (wiki / name).write_text(content, encoding="utf-8")
    return wiki


# ---------------------------------------------------------------------------
# repair_tag_indent


def test_tag_indent_dry_run_does_not_write(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"bob.md": TAG_INDENT_BROKEN, "alice.md": TAG_INDENT_CLEAN})
    before = (wiki / "bob.md").read_text()

    report = repair_tag_indent(_wiki_store(wiki), apply=False)

    assert report.files_scanned == 2
    assert report.files_changed == 1
    assert (wiki / "bob.md").read_text() == before  # untouched
    assert any("bob.md" == p.name for p, _ in report.changes)


def test_tag_indent_apply_writes_and_parses(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"bob.md": TAG_INDENT_BROKEN})

    report = repair_tag_indent(_wiki_store(wiki), apply=True)

    assert report.files_changed == 1
    text = (wiki / "bob.md").read_text()
    # Frontmatter parses cleanly now
    assert text.startswith("---\n")
    end = text.find("\n---\n", 4)
    fm = text[4:end]
    meta = yaml.safe_load(fm)
    assert meta["tags"] == ["person", "apollo:enriched", "warm"]
    assert meta["emails"] == ["bob@example.com", "bob@example.net"]


def test_tag_indent_idempotent(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"bob.md": TAG_INDENT_BROKEN})
    repair_tag_indent(_wiki_store(wiki), apply=True)
    after_first = (wiki / "bob.md").read_text()

    report2 = repair_tag_indent(_wiki_store(wiki), apply=True)

    assert report2.files_changed == 0
    assert (wiki / "bob.md").read_text() == after_first


def test_tag_indent_skips_underscore_files(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"_pending_questions.md": TAG_INDENT_BROKEN})
    report = repair_tag_indent(_wiki_store(wiki), apply=False)
    assert report.files_scanned == 0


# ---------------------------------------------------------------------------
# repair_value_quoting


def test_value_quoting_dry_run(tmp_path: Path) -> None:
    wiki = _make_wiki(
        tmp_path,
        {"carol.md": VALUE_QUOTING_BROKEN, "dan.md": VALUE_QUOTING_CLEAN},
    )
    before = (wiki / "carol.md").read_text()

    report = repair_value_quoting(_wiki_store(wiki), apply=False)

    assert report.files_scanned == 2
    assert report.files_changed == 1
    assert (wiki / "carol.md").read_text() == before


def test_value_quoting_apply_writes_and_parses(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"carol.md": VALUE_QUOTING_BROKEN})

    report = repair_value_quoting(_wiki_store(wiki), apply=True)

    assert report.files_changed == 1
    text = (wiki / "carol.md").read_text()
    end = text.find("\n---\n", 4)
    meta = yaml.safe_load(text[4:end])
    assert meta["current_title"] == "[Founder] CEO"
    assert meta["current_company"] == "Acme"


def test_value_quoting_idempotent(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"carol.md": VALUE_QUOTING_BROKEN})
    repair_value_quoting(_wiki_store(wiki), apply=True)
    after_first = (wiki / "carol.md").read_text()

    report2 = repair_value_quoting(_wiki_store(wiki), apply=True)
    assert report2.files_changed == 0
    assert (wiki / "carol.md").read_text() == after_first


# ---------------------------------------------------------------------------
# CLI integration


def test_cli_dry_run_returns_2_when_fixes_pending(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"bob.md": TAG_INDENT_BROKEN})
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--tag-indent",
                "--knowledge-root",
                str(wiki.parent),
                "--wiki-root",
                str(wiki),
            ]
        )
    assert rc == 2
    out = buf.getvalue()
    assert "tag-indent" in out
    assert "DRY RUN" in out
    assert "files_changed: 1" in out
    # File untouched
    assert (wiki / "bob.md").read_text() == TAG_INDENT_BROKEN


def test_cli_apply_returns_0(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"bob.md": TAG_INDENT_BROKEN})
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--tag-indent",
                "--apply",
                "--knowledge-root",
                str(wiki.parent),
                "--wiki-root",
                str(wiki),
            ]
        )
    assert rc == 0
    assert "APPLY" in buf.getvalue()


def test_cli_clean_tree_returns_0(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"alice.md": TAG_INDENT_CLEAN})
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--tag-indent",
                "--knowledge-root",
                str(wiki.parent),
                "--wiki-root",
                str(wiki),
            ]
        )
    assert rc == 0


def test_cli_all_runs_both_passes(tmp_path: Path) -> None:
    wiki = _make_wiki(
        tmp_path,
        {"bob.md": TAG_INDENT_BROKEN, "carol.md": VALUE_QUOTING_BROKEN},
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--all",
                "--apply",
                "--knowledge-root",
                str(wiki.parent),
                "--wiki-root",
                str(wiki),
            ]
        )
    assert rc == 0
    out = buf.getvalue()
    assert "tag-indent" in out
    assert "value-quoting" in out


def test_cli_mutex_flags_rejected(tmp_path: Path, capsys) -> None:
    wiki = _make_wiki(tmp_path, {})
    try:
        cli.main(
            [
                "repair",
                "--tag-indent",
                "--all",
                "--knowledge-root",
                str(wiki.parent),
                "--wiki-root",
                str(wiki),
            ]
        )
    except SystemExit as e:
        assert e.code == 2
    else:
        raise AssertionError("expected SystemExit from mutex flag conflict")


def test_cli_missing_wiki_returns_1(tmp_path: Path) -> None:
    rc = cli.main(
        [
            "repair",
            "--tag-indent",
            "--knowledge-root",
            str((tmp_path / "nope").parent),
            "--wiki-root",
            str(tmp_path / "nope"),
        ]
    )
    assert rc == 1


# ---------------------------------------------------------------------------
# Pass isolation + errors path

# A file whose tag-indent rewrite still fails to parse — used to drive the
# tag-indent "still_broken" error branch. Mixed indent + a stray unquoted
# bracket value that survives the indent normalization and keeps YAML broken.
TAG_INDENT_UNREPAIRABLE = """\
---
uid: person:eve
type: person
name: Eve Test
tags:
- person
  - apollo:enriched
current_title: [Founder] CEO
---

Body.
"""


def test_pass2_runs_after_pass1_errors_on_other_file(tmp_path: Path) -> None:
    """`repair --all` keeps running pass 2 on remaining files when pass 1
    logs an error on a malformed-beyond-repair file."""
    wiki = _make_wiki(
        tmp_path,
        {
            # pass 1 (tag-indent) will log an error on this one — its
            # post-rewrite frontmatter still fails yaml.safe_load because
            # of the unquoted `[Founder] CEO` value.
            "eve.md": TAG_INDENT_UNREPAIRABLE,
            # pass 2 (value-quoting) must still fix this one.
            "carol.md": VALUE_QUOTING_BROKEN,
        },
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--all",
                "--apply",
                "--knowledge-root",
                str(wiki.parent),
                "--wiki-root",
                str(wiki),
            ]
        )

    # Errors present from pass 1 → exit 1
    assert rc == 1
    out = buf.getvalue()
    assert "tag-indent" in out
    assert "value-quoting" in out
    # carol.md got repaired by pass 2 despite pass 1's error
    text = (wiki / "carol.md").read_text()
    end = text.find("\n---\n", 4)
    meta = yaml.safe_load(text[4:end])
    assert meta["current_title"] == "[Founder] CEO"


# Truly unparseable YAML — unterminated double-quote inside frontmatter.
# Neither pass can repair this; both should populate `report.errors` for
# tag-indent's "still_broken" branch (no, actually only if a rewrite is
# attempted). For value-quoting we need a parse failure that the regex
# does not match, so the rewrite is a no-op and the file is just skipped.
# To force the errors-path test, we use a file that pass 1 will rewrite
# (mixed indent) but where the rewrite still fails to parse.
UNPARSEABLE_FRONTMATTER = """\
---
uid: person:frank
type: person
name: Frank Test
tags:
- person
  - apollo:enriched
title: "unterminated quote
---

Body.
"""


def test_unparseable_yaml_populates_errors_and_cli_exits_1(tmp_path: Path) -> None:
    """File with unterminated quote: tag-indent rewrites the indent but the
    result still fails ``yaml.safe_load`` → ``report.errors`` populated and
    CLI returns exit code 1."""
    wiki = _make_wiki(tmp_path, {"frank.md": UNPARSEABLE_FRONTMATTER})

    report = repair_tag_indent(_wiki_store(wiki), apply=False)
    assert len(report.errors) == 1
    path, msg = report.errors[0]
    assert path.name == "frank.md"
    assert "still_broken" in msg

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--tag-indent",
                "--knowledge-root",
                str(wiki.parent),
                "--wiki-root",
                str(wiki),
            ]
        )
    assert rc == 1


def test_atomic_write_no_tmp_left_behind(tmp_path: Path) -> None:
    """Apply pass leaves no ``*.tmp`` debris on disk."""
    wiki = _make_wiki(tmp_path, {"bob.md": TAG_INDENT_BROKEN})
    repair_tag_indent(_wiki_store(wiki), apply=True)
    leftovers = list(wiki.glob("*.tmp")) + list(wiki.glob("*.md.tmp"))
    assert leftovers == []


# ---------------------------------------------------------------------------
# 3. Legacy bare-slug source: migration  (issue athenaeum#97 / design-lock §5)

LEGACY_EXTENDED = """\
---
uid: person:gail
type: person
name: Gail Test
source: extended-tier-build
---

Body referencing extended-tier-build literally in prose.
"""

LEGACY_WARM = """\
---
uid: person:hank
type: person
name: Hank Test
source: warm-network-detect
---

Body.
"""

ALREADY_TYPED = """\
---
uid: person:ivy
type: person
name: Ivy Test
source: api:apollo:2026-04-29
---

Body.
"""

UNKNOWN_SLUG = """\
---
uid: person:jay
type: person
name: Jay Test
source: unknown-slug-xyz
---

Body.
"""


def test_legacy_slugs_dry_run_does_not_write(tmp_path: Path) -> None:
    wiki = _make_wiki(
        tmp_path,
        {
            "gail.md": LEGACY_EXTENDED,
            "hank.md": LEGACY_WARM,
            "ivy.md": ALREADY_TYPED,
        },
    )
    before = {p.name: p.read_text() for p in wiki.glob("*.md")}

    report = migrate_legacy_source_slugs(_wiki_store(wiki), apply=False)

    assert report.files_scanned == 3
    assert report.would_rewrite == 2
    assert report.rewrites_applied == 0
    assert report.unknown_slugs == {}
    assert report.per_slug_counts == {
        "extended-tier-build": 1,
        "warm-network-detect": 1,
    }
    # No file mutated on disk.
    for p in wiki.glob("*.md"):
        assert p.read_text() == before[p.name]


def test_legacy_slugs_apply_rewrites_to_typed_form(tmp_path: Path) -> None:
    wiki = _make_wiki(
        tmp_path,
        {
            "gail.md": LEGACY_EXTENDED,
            "hank.md": LEGACY_WARM,
            "ivy.md": ALREADY_TYPED,
        },
    )

    report = migrate_legacy_source_slugs(_wiki_store(wiki), apply=True)

    assert report.rewrites_applied == 2
    assert report.skipped_validation_fail == 0
    assert "source: script:extended-tier-build" in (wiki / "gail.md").read_text()
    assert "source: script:warm-network-detect" in (wiki / "hank.md").read_text()
    # Already-typed wiki untouched.
    assert (wiki / "ivy.md").read_text() == ALREADY_TYPED


def test_legacy_slugs_idempotent(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"gail.md": LEGACY_EXTENDED})
    migrate_legacy_source_slugs(_wiki_store(wiki), apply=True)
    after_first = (wiki / "gail.md").read_text()

    report2 = migrate_legacy_source_slugs(_wiki_store(wiki), apply=True)

    assert report2.would_rewrite == 0
    assert report2.rewrites_applied == 0
    assert (wiki / "gail.md").read_text() == after_first


def test_legacy_slugs_unknown_slug_aborts(tmp_path: Path) -> None:
    wiki = _make_wiki(
        tmp_path,
        {
            "gail.md": LEGACY_EXTENDED,
            "jay.md": UNKNOWN_SLUG,
        },
    )
    before = {p.name: p.read_text() for p in wiki.glob("*.md")}

    report = migrate_legacy_source_slugs(_wiki_store(wiki), apply=True)

    assert report.unknown_slugs == {"unknown-slug-xyz": 1}
    # Neither legacy nor typed wikis are written.
    assert report.rewrites_applied == 0
    for p in wiki.glob("*.md"):
        assert p.read_text() == before[p.name]


def test_legacy_slugs_byte_for_byte_body_preservation(tmp_path: Path) -> None:
    """Body containing the literal slug string is not touched — only the
    frontmatter ``source:`` line is rewritten."""
    wiki = _make_wiki(tmp_path, {"gail.md": LEGACY_EXTENDED})
    migrate_legacy_source_slugs(_wiki_store(wiki), apply=True)

    new = (wiki / "gail.md").read_text()
    # Body retained verbatim.
    assert "Body referencing extended-tier-build literally in prose." in new
    # Frontmatter source line rewritten to typed form.
    assert "source: script:extended-tier-build\n" in new
    # The bare legacy slug no longer appears as a `source:` value.
    assert "source: extended-tier-build\n" not in new
    # Difference between old and new is ONLY the source line — the rest
    # of the file is byte-identical.
    old_lines = LEGACY_EXTENDED.splitlines()
    new_lines = new.splitlines()
    assert len(old_lines) == len(new_lines)
    diffs = [(i, o, n) for i, (o, n) in enumerate(zip(old_lines, new_lines)) if o != n]
    assert len(diffs) == 1
    assert diffs[0][1].startswith("source: ")
    assert diffs[0][2] == "source: script:extended-tier-build"


def test_legacy_slugs_unrelated_frontmatter_issue_does_not_block(
    tmp_path: Path,
) -> None:
    """Unrelated pre-existing frontmatter issues must NOT block the
    source-line rewrite. The migration's safeguard is scoped to the
    rewritten ``source:`` value only — full-wiki validation is out of
    scope (would over-reach and skip wikis with unrelated issues, as
    happened to 350 integer-uid wikis on the live tree pre-fix).
    """
    # Integer uid is invalid per PersonWiki schema, but it is unrelated
    # to the source-line rewrite. Migration should still proceed.
    integer_uid_wiki = """\
---
uid: 15193201
type: person
name: Greg Test
source: extended-tier-build
---

Body.
"""
    wiki = _make_wiki(
        tmp_path,
        {"greg.md": integer_uid_wiki, "hank.md": LEGACY_WARM},
    )

    report = migrate_legacy_source_slugs(_wiki_store(wiki), apply=True)

    assert report.skipped_validation_fail == 0
    assert report.rewrites_applied == 2
    assert "source: script:extended-tier-build" in (wiki / "greg.md").read_text()
    assert "source: script:warm-network-detect" in (wiki / "hank.md").read_text()


def test_legacy_slugs_invalid_source_skips_file(tmp_path: Path, monkeypatch) -> None:
    """If the new typed source value fails to parse via parse_source,
    that file is skipped (recorded in ``skipped_validation_fail``) and
    the other files still proceed.
    """
    wiki = _make_wiki(
        tmp_path,
        {"gail.md": LEGACY_EXTENDED, "hank.md": LEGACY_WARM},
    )

    from athenaeum import provenance as provenance_mod
    from athenaeum import repair as repair_mod

    real_parse = provenance_mod.parse_source

    def fake_parse(value):
        if value == "script:extended-tier-build":
            raise ValueError("synthetic parse_source failure")
        return real_parse(value)

    # Patch the binding inside repair.py's local import.
    monkeypatch.setattr(
        repair_mod,
        "migrate_legacy_source_slugs",
        repair_mod.migrate_legacy_source_slugs,
    )
    monkeypatch.setattr(provenance_mod, "parse_source", fake_parse)

    report = migrate_legacy_source_slugs(_wiki_store(wiki), apply=True)

    assert report.skipped_validation_fail == 1
    assert report.rewrites_applied == 1
    # gail.md untouched (parse_source failed).
    assert (wiki / "gail.md").read_text() == LEGACY_EXTENDED
    # hank.md migrated.
    assert "source: script:warm-network-detect" in (wiki / "hank.md").read_text()


def test_legacy_slug_map_is_exactly_the_design_locked_two() -> None:
    """Guard against accidental expansion of the mapping in PRs other
    than a deliberate design-doc revision."""
    assert LEGACY_SLUG_MAP == {
        "extended-tier-build": "script:extended-tier-build",
        "warm-network-detect": "script:warm-network-detect",
    }


# ---------------------------------------------------------------------------
# CLI integration for legacy-source-slugs


def test_cli_legacy_slugs_dry_run_returns_2(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"gail.md": LEGACY_EXTENDED})
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--legacy-source-slugs",
                "--knowledge-root",
                str(wiki.parent),
                "--wiki-root",
                str(wiki),
            ]
        )
    assert rc == 2
    out = buf.getvalue()
    assert "legacy-source-slugs" in out
    assert "DRY RUN" in out
    assert "would_rewrite:           1" in out
    # Untouched on dry-run.
    assert (wiki / "gail.md").read_text() == LEGACY_EXTENDED


def test_cli_legacy_slugs_apply_returns_0(tmp_path: Path) -> None:
    wiki = _make_wiki(tmp_path, {"gail.md": LEGACY_EXTENDED})
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--legacy-source-slugs",
                "--apply",
                "--knowledge-root",
                str(wiki.parent),
                "--wiki-root",
                str(wiki),
            ]
        )
    assert rc == 0
    assert "APPLY" in buf.getvalue()
    assert "source: script:extended-tier-build" in (wiki / "gail.md").read_text()


def test_cli_legacy_slugs_unknown_slug_returns_1(tmp_path: Path, capsys) -> None:
    wiki = _make_wiki(tmp_path, {"jay.md": UNKNOWN_SLUG})
    rc = cli.main(
        [
            "repair",
            "--legacy-source-slugs",
            "--apply",
            "--knowledge-root",
            str(wiki.parent),
            "--wiki-root",
            str(wiki),
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "unknown-slug-xyz" in captured.err
    assert "ABORTED" in captured.err


# ---------------------------------------------------------------------------
# repair --bounce-fold (issue athenaeum#1006 / athenaeum#850)

_BOUNCE_FOLD_PERSON_RECORD = (
    "---\n"
    "uid: '19052'\n"
    "name: Alex Example - contact record\n"
    "contact_of: Alex Example\n"
    "pii: true\n"
    "emails:\n"
    "  - alex@example.org\n"
    "---\n\n"
    "Archival contact data migrated off entity page 'Alex Example'.\n"
)


def _write_bounce_fold_store(tmp_path: Path) -> Path:
    """A contacts surface in exactly the shape athenaeum#850 observed: a
    person record plus a slug-keyed record stranded with a bounce mark for
    the same address."""
    contacts_root = tmp_path / "contacts"
    contacts_root.mkdir()
    (contacts_root / "19052-alex-example.md").write_text(
        _BOUNCE_FOLD_PERSON_RECORD, encoding="utf-8"
    )
    (contacts_root / "contact-alex-example-org.md").write_text(
        "---\n"
        "identifier: alex@example.org\n"
        "pii: true\n"
        "bounce_diagnostic: 550 5.1.1 user unknown\n"
        "observed_at: '2026-08-05'\n"
        "valid_until: '2026-08-05'\n"
        "source: script:voltaire-bounce-relay\n"
        "---\n\nContact record.\n",
        encoding="utf-8",
    )
    return contacts_root


def test_cli_bounce_fold_dry_run_returns_2_and_does_not_write(tmp_path: Path) -> None:
    contacts_root = _write_bounce_fold_store(tmp_path)
    orphan = contacts_root / "contact-alex-example-org.md"
    before = orphan.read_text(encoding="utf-8")

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["repair", "--bounce-fold", "--contacts-root", str(contacts_root)])

    assert rc == 2
    out = buf.getvalue()
    assert "bounce-fold" in out
    assert "DRY RUN" in out
    assert "pairs_found: 1" in out
    assert "folded:      0" in out
    assert "residual:    1" in out
    assert orphan.read_text(encoding="utf-8") == before


def test_cli_bounce_fold_apply_returns_0_and_folds(tmp_path: Path) -> None:
    contacts_root = _write_bounce_fold_store(tmp_path)
    # athenaeum#2183: --apply takes the run lock at --knowledge-root (or, if
    # omitted, at DEFAULT_KNOWLEDGE_ROOT -- the operator's live deployment).
    # An explicit tmp --knowledge-root makes this test's lock acquisition
    # independent of the host's live state; see
    # test_cli_bounce_fold_apply_succeeds_while_default_knowledge_root_is_locked
    # below for the regression proof.
    knowledge_root = tmp_path / "knowledge"
    knowledge_root.mkdir()

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--bounce-fold",
                "--apply",
                "--contacts-root",
                str(contacts_root),
                "--knowledge-root",
                str(knowledge_root),
            ]
        )

    assert rc == 0
    out = buf.getvalue()
    assert "APPLY" in out
    assert "pairs_found: 1" in out
    assert "folded:      1" in out
    assert "residual:    0" in out
    person = (contacts_root / "19052-alex-example.md").read_text(encoding="utf-8")
    assert "550 5.1.1 user unknown" in person


def test_cli_bounce_fold_idempotent_re_run_reports_zero(tmp_path: Path) -> None:
    """AC 3: find -> fold -> idempotent re-run reports zero.

    athenaeum#2183: explicit --knowledge-root, same reasoning as
    test_cli_bounce_fold_apply_returns_0_and_folds above.
    """
    contacts_root = _write_bounce_fold_store(tmp_path)
    knowledge_root = tmp_path / "knowledge"
    knowledge_root.mkdir()
    args = [
        "repair",
        "--bounce-fold",
        "--apply",
        "--contacts-root",
        str(contacts_root),
        "--knowledge-root",
        str(knowledge_root),
    ]

    first = cli.main(args)
    assert first == 0

    buf = io.StringIO()
    with redirect_stdout(buf):
        second = cli.main(args)
    assert second == 0
    out = buf.getvalue()
    assert "pairs_found: 0" in out
    assert "folded:      0" in out
    assert "residual:    0" in out


def test_cli_bounce_fold_apply_succeeds_while_default_knowledge_root_is_locked(
    tmp_path: Path,
    default_knowledge_root_under_lock,
) -> None:
    """Regression proof for athenaeum#2183 AC1.

    Reproduces the reported failure mode -- a real run holding the lock at
    the root ``--knowledge-root``'s default would resolve to -- entirely
    against a tmp stand-in: ``default_knowledge_root_under_lock`` redirects
    ``athenaeum._cmd_repair``'s bound ``DEFAULT_KNOWLEDGE_ROOT`` to a fresh
    tmp dir and holds a real :class:`~athenaeum.storage.runlock.RunLock` there for
    the duration of this test. The command below still passes an explicit
    ``--knowledge-root`` elsewhere (the same fix applied to the two tests
    above), so it must succeed regardless -- proving the fix actually
    decouples the command from whatever the default resolves to, lock held
    or not. No test here takes or creates the operator's real run-lock
    file: both the "default" and the command's own root are tmp_path-based.
    """
    contacts_root = _write_bounce_fold_store(tmp_path)
    knowledge_root = tmp_path / "knowledge"
    knowledge_root.mkdir()

    default_knowledge_root_under_lock("athenaeum._cmd_repair")

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(
            [
                "repair",
                "--bounce-fold",
                "--apply",
                "--contacts-root",
                str(contacts_root),
                "--knowledge-root",
                str(knowledge_root),
            ]
        )

    assert rc == 0
    out = buf.getvalue()
    assert "pairs_found: 1" in out
    assert "folded:      1" in out
    assert "residual:    0" in out


def test_cli_bounce_fold_clean_store_returns_0(tmp_path: Path) -> None:
    contacts_root = tmp_path / "contacts"
    contacts_root.mkdir()
    (contacts_root / "19052-alex-example.md").write_text(
        _BOUNCE_FOLD_PERSON_RECORD, encoding="utf-8"
    )

    rc = cli.main(["repair", "--bounce-fold", "--contacts-root", str(contacts_root)])

    assert rc == 0


def test_cli_bounce_fold_missing_contacts_root_returns_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(["repair", "--bounce-fold", "--contacts-root", str(tmp_path / "absent")])

    assert rc == 1
    assert "Contacts root not found" in capsys.readouterr().err


def test_cli_repair_help_mentions_bounce_fold(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["repair", "--help"])
    assert excinfo.value.code == 0
    assert "bounce-fold" in capsys.readouterr().out


def test_legacy_scalar_re_retired_from_provenance() -> None:
    """Quine gate: the legacy bare-slug regex is RETIRED from
    ``provenance.py``. Live tree migrated 2026-05-09 (15,403 wikis to
    `script:<slug>` via ``athenaeum repair --legacy-source-slugs --apply``),
    and the parser branch retired in the follow-up PR. The migration tool
    keeps its own internal slug regex in ``repair.py``."""
    from athenaeum import provenance

    assert not hasattr(provenance, "_LEGACY_SCALAR_RE")
