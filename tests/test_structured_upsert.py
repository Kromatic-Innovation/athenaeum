# SPDX-License-Identifier: Apache-2.0
"""Tier-0 structured upsert for configured entity types (issue athenaeum#2360).

The fixtures are a real recipe-shaped page: a link-only stub that later
information (the full recipe, then a note) must update in place. Nothing in the
code under test names "recipe"; that type exists only in this test's config.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from athenaeum.config import resolve_page_type_field_groups, resolve_structured_upsert
from athenaeum.librarian import process_one, tier0_structured_upsert
from athenaeum.models import RawFile, parse_frontmatter
from athenaeum.structured_upsert import _detect_field_group_misfits
from tests.store_support import scratch_store, wiki_index

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

UID = "recipe-lemon-pistachio-loaf"
TYPES = ["recipe", "company", "concept"]

CONFIG: dict = {
    "librarian": {
        "structured_upsert": {
            "recipe": {
                "sections": ["Ingredients", "Steps", "Notes", "Source"],
                "replace_sections": ["Ingredients", "Steps"],
                "append_sections": ["Notes", "Source"],
                "union_keys": ["tags", "shared_by", "source_messages"],
                "keep_keys": ["shared_at"],
                "set_keys": [
                    "recipe_url",
                    "recipe_author",
                    "recipe_site",
                    "cuisine",
                    "course",
                    "servings",
                    "prep_time",
                    "cook_time",
                    "total_time",
                    "source",
                ],
                "ordered_keys": {"fetch_status": ["video", "attachment-only", "link-only", "full"]},
            }
        }
    }
}

LINK_ONLY_PAGE = """\
---
uid: recipe-lemon-pistachio-loaf
type: recipe
name: Lemon-Pistachio Loaf
access: personal
created: '2026-10-01'
updated: '2026-10-01'
tags:
  - baking
source: email:msg-001
shared_at: '2026-10-01'
shared_by:
  - person-dana-reyes
source_messages:
  - msg-001
fetch_status: link-only
recipe_url: https://bakes.example/lemon-pistachio-loaf
---

# Lemon-Pistachio Loaf

## Notes

- Dana says it freezes well.

## Source

- https://bakes.example/lemon-pistachio-loaf
"""

FULL_RAW = """\
---
uid: recipe-lemon-pistachio-loaf
type: recipe
name: Lemon-Pistachio Loaf
access: public
created: '2026-11-08'
tags:
  - baking
  - citrus
source: email:msg-001
shared_at: '2026-11-08'
shared_by:
  - person-dana-reyes
  - person-lee-park
source_messages:
  - msg-002
fetch_status: full
recipe_author: Pat Baker
recipe_site: bakes.example
servings: '8'
---

# Lemon Pistachio Loaf (imported)

## Ingredients

### For the loaf

- 200 g flour
- 2 lemons, zested

### For the topping

- 80 g pistachios

## Steps

1. Heat the oven to 175 C.
2. Fold everything together.
3. Bake for 45 minutes.

## Notes

- Dana says it freezes well.
- Lee swapped in almonds.

## Source

- https://bakes.example/lemon-pistachio-loaf
- Forwarded by Lee
"""

NOTE_ONLY_RAW = """\
---
uid: recipe-lemon-pistachio-loaf
type: recipe
name: Lemon-Pistachio Loaf
fetch_status: link-only
---

# Lemon-Pistachio Loaf

## Notes

- Emily found it a touch sweet.
"""


@pytest.fixture
def wiki(tmp_path: Path, store: StorageFacade) -> Path:
    w = tmp_path / "wiki"
    w.mkdir()
    (w / f"{UID}.md").write_text(LINK_ONLY_PAGE, encoding="utf-8")
    return w


def _store_of(wiki: Path) -> StorageFacade:
    """The store the ``store`` fixture opened over this wiki's root (athenaeum#3919)."""
    from athenaeum import storage

    return storage.facade_for(wiki.parent)


def _raw(tmp_path: Path, content: str, name: str = "r1.md", *, content_reader) -> RawFile:
    d = tmp_path / "raw" / "recipes"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(content, encoding="utf-8")
    return RawFile(path=p, source="recipes", timestamp="", uuid8="", reader=content_reader)


def _page(wiki: Path) -> tuple[dict, str]:
    return parse_frontmatter((wiki / f"{UID}.md").read_text(encoding="utf-8"))


def _upsert(raw: RawFile, wiki: Path, content_reader, **kw):
    return tier0_structured_upsert(
        raw,
        wiki_index(wiki, reader=content_reader),
        _store_of(wiki),
        TYPES,
        config=CONFIG,
        **kw,
    )


def _headings(body: str) -> list[str]:
    return [ln for ln in body.splitlines() if ln.startswith("#")]


def test_link_only_to_full_inserts_sections_in_canonical_order(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    out = _upsert(
        _raw(tmp_path, FULL_RAW, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "applied" and out.uid == UID
    meta, body = _page(wiki)
    # The page's own H1 survives; the raw's different H1 is not adopted.
    assert _headings(body) == [
        "# Lemon-Pistachio Loaf",
        "## Ingredients",
        "### For the loaf",
        "### For the topping",
        "## Steps",
        "## Notes",
        "## Source",
    ]
    assert "imported" not in body
    assert "200 g flour" in body and "Bake for 45 minutes." in body
    assert meta["fetch_status"] == "full"
    assert meta["tags"] == ["baking", "citrus"]
    assert meta["shared_by"] == ["person-dana-reyes", "person-lee-park"]
    assert meta["source_messages"] == ["msg-001", "msg-002"]
    assert meta["recipe_author"] == "Pat Baker"
    assert meta["servings"] == "8"
    assert meta["shared_at"] == "2026-10-01"  # not a configured key: untouched
    # Notes and Source: existing line kept once, new lines appended.
    assert body.count("Dana says it freezes well.") == 1
    assert "Lee swapped in almonds." in body and "Forwarded by Lee" in body
    # Identity envelope untouched even though the raw disagreed.
    assert (meta["uid"], meta["type"], meta["created"], meta["access"]) == (
        UID,
        "recipe",
        "2026-10-01",
        "personal",
    )
    assert meta["updated"] != "2026-10-01"


def test_reapply_is_a_byte_identical_noop(tmp_path: Path, wiki: Path, content_reader) -> None:
    _upsert(
        _raw(tmp_path, FULL_RAW, content_reader=content_reader), wiki, content_reader=content_reader
    )
    path = wiki / f"{UID}.md"
    after_first = path.read_text(encoding="utf-8")
    mtime = path.stat().st_mtime_ns
    out = _upsert(
        _raw(tmp_path, FULL_RAW, "r2.md", content_reader=content_reader),
        wiki,
        content_reader=content_reader,
    )
    assert out is not None and out.status == "noop"
    assert path.read_text(encoding="utf-8") == after_first
    assert path.stat().st_mtime_ns == mtime  # no write at all


def test_note_only_raw_appends_notes_and_leaves_structure(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    _upsert(
        _raw(tmp_path, FULL_RAW, content_reader=content_reader), wiki, content_reader=content_reader
    )
    _, before = _page(wiki)
    out = _upsert(
        _raw(tmp_path, NOTE_ONLY_RAW, "r2.md", content_reader=content_reader),
        wiki,
        content_reader=content_reader,
    )
    assert out is not None and out.status == "applied"
    meta, body = _page(wiki)
    assert "Emily found it a touch sweet." in body
    # Ingredients and Steps byte-identical: an empty raw section replaces nothing.
    for title in ("## Ingredients", "## Steps"):
        assert body.split(title)[1].split("\n## ")[0] == before.split(title)[1].split("\n## ")[0]
    assert meta["fetch_status"] == "full"  # a link-only raw never downgrades


def test_fetch_status_never_downgrades_and_missing_rank_is_ignored(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    _upsert(
        _raw(tmp_path, FULL_RAW, content_reader=content_reader), wiki, content_reader=content_reader
    )
    odd = NOTE_ONLY_RAW.replace("link-only", "mystery")
    out = _upsert(
        _raw(tmp_path, odd, "r2.md", content_reader=content_reader),
        wiki,
        content_reader=content_reader,
    )
    assert out is not None
    assert _page(wiki)[0]["fetch_status"] == "full"


def test_empty_set_key_never_blanks_existing_value(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    raw = NOTE_ONLY_RAW.replace("fetch_status: link-only", "recipe_url: ''")
    _upsert(_raw(tmp_path, raw, content_reader=content_reader), wiki, content_reader=content_reader)
    assert _page(wiki)[0]["recipe_url"] == "https://bakes.example/lemon-pistachio-loaf"


def test_type_mismatch_is_refused_loudly(
    tmp_path: Path, wiki: Path, caplog: pytest.LogCaptureFixture, content_reader
) -> None:
    (wiki / f"{UID}.md").write_text(
        LINK_ONLY_PAGE.replace("type: recipe", "type: concept"), encoding="utf-8"
    )
    before = (wiki / f"{UID}.md").read_text(encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        out = _upsert(
            _raw(tmp_path, FULL_RAW, content_reader=content_reader),
            wiki,
            content_reader=content_reader,
        )
    assert out is not None and out.status == "refused"
    assert out.skipped_label == "structured-upsert-type-mismatch"
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert (wiki / f"{UID}.md").read_text(encoding="utf-8") == before


def test_unconfigured_type_and_no_config_are_inert(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    raw = _raw(
        tmp_path, FULL_RAW.replace("type: recipe", "type: company"), content_reader=content_reader
    )
    assert _upsert(raw, wiki, content_reader=content_reader) is None
    assert (
        tier0_structured_upsert(
            _raw(tmp_path, FULL_RAW, "r3.md", content_reader=content_reader),
            wiki_index(wiki, reader=content_reader),
            _store_of(wiki),
            TYPES,
            config=None,
        )
        is None
    )
    assert (wiki / f"{UID}.md").read_text(encoding="utf-8") == LINK_ONLY_PAGE


def test_unconfigured_raw_section_is_refused_not_dropped(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    raw = FULL_RAW + "\n## Nutrition\n\n- 300 kcal\n"
    out = _upsert(
        _raw(tmp_path, raw, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "refused"
    assert out.reason == "unappliable"
    assert (wiki / f"{UID}.md").read_text(encoding="utf-8") == LINK_ONLY_PAGE


def test_hash_comment_in_fenced_block_is_not_a_heading(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    raw = FULL_RAW.replace("3. Bake for 45 minutes.", "```\n## not a heading\n```")
    out = _upsert(
        _raw(tmp_path, raw, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "applied"
    assert "## not a heading" in _page(wiki)[1]


def test_dry_run_writes_nothing(tmp_path: Path, wiki: Path, content_reader) -> None:
    out = _upsert(
        _raw(tmp_path, FULL_RAW, content_reader=content_reader),
        wiki,
        dry_run=True,
        content_reader=content_reader,
    )
    assert out is not None and out.status == "applied"
    assert (wiki / f"{UID}.md").read_text(encoding="utf-8") == LINK_ONLY_PAGE


def test_config_strips_identity_keys_and_stray_sections() -> None:
    specs = resolve_structured_upsert(
        {
            "librarian": {
                "structured_upsert": {
                    "recipe": {
                        "sections": ["Steps"],
                        "replace_sections": ["Steps", "Elsewhere"],
                        "set_keys": ["uid", "access", "servings"],
                        "union_keys": ["type", "tags"],
                    },
                    "bad": "not-a-dict",
                }
            }
        }
    )
    assert set(specs) == {"recipe"}
    assert specs["recipe"].set_keys == ("servings",)
    assert specs["recipe"].union_keys == ("tags",)
    assert specs["recipe"].replace_sections == frozenset({"steps"})
    assert resolve_structured_upsert(None) == {}
    assert resolve_structured_upsert({"librarian": []}) == {}


# --- process_one wiring: no LLM, refusal never falls through ------------------


def _no_llm() -> MagicMock:
    client = MagicMock(name="llm")
    client.side_effect = AssertionError("LLM tier reached")
    return client


def _run(raw: RawFile, wiki: Path, client: MagicMock, content_reader):
    return process_one(
        raw,
        wiki_index(wiki, reader=content_reader),
        _store_of(wiki),
        client,
        TYPES,
        ["baking"],
        ["internal", "public"],
        config=CONFIG,
    )


def test_process_one_applies_without_llm(tmp_path: Path, wiki: Path, content_reader) -> None:
    client = _no_llm()
    result = _run(
        _raw(tmp_path, FULL_RAW, content_reader=content_reader),
        wiki,
        client,
        content_reader=content_reader,
    )
    assert result.updated == [UID]
    assert not result.skipped and not result.retain_raw and not result.created
    assert client.mock_calls == []


def test_process_one_refusal_skips_retains_and_never_reaches_llm(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    (wiki / f"{UID}.md").write_text(
        LINK_ONLY_PAGE.replace("type: recipe", "type: concept"), encoding="utf-8"
    )
    client = _no_llm()
    raw = _raw(tmp_path, FULL_RAW, content_reader=content_reader)
    result = _run(raw, wiki, client, content_reader=content_reader)
    assert result.skipped == ["structured-upsert-type-mismatch"]
    assert result.retain_raw is True
    assert not result.updated and not result.created
    assert client.mock_calls == []
    assert raw.path.exists()  # process_one itself never deletes the raw


class _ReachedNextTier(Exception):
    pass


def test_process_one_unconfigured_falls_through_to_the_next_tier_untouched(
    tmp_path: Path, wiki: Path, monkeypatch: pytest.MonkeyPatch, content_reader
) -> None:
    """No structured_upsert config: the raw is not claimed and proceeds, exactly as it
    did before this step existed, to the uid-bind / Tier-3 path (a sentinel stands in
    for the LLM write tier). The page is untouched when it gets there."""

    def reached(*_a: object, **_k: object) -> None:
        raise _ReachedNextTier

    monkeypatch.setattr("athenaeum.librarian.tier3_derive_actions", reached)
    raw = _raw(tmp_path, FULL_RAW, content_reader=content_reader)
    with pytest.raises(_ReachedNextTier):
        process_one(
            raw,
            wiki_index(wiki, reader=content_reader),
            _store_of(wiki),
            MagicMock(),
            TYPES,
            ["baking"],
            ["internal", "public"],
            config={"librarian": {}},
        )
    assert (wiki / f"{UID}.md").read_text(encoding="utf-8") == LINK_ONLY_PAGE
    assert raw.path.read_text(encoding="utf-8") == FULL_RAW


@pytest.mark.parametrize(
    ("raw_text", "label"),
    [
        (
            FULL_RAW.replace(f"uid: {UID}\n", ""),
            "structured-upsert-ineligible",
        ),
    ],
    ids=["ineligible"],
)
def test_process_one_ineligible_refuses(
    tmp_path: Path, wiki: Path, raw_text: str, label: str, content_reader
) -> None:
    client = _no_llm()
    raw = _raw(tmp_path, raw_text, content_reader=content_reader)
    result = _run(raw, wiki, client, content_reader=content_reader)
    assert result.skipped == [label]
    assert result.retain_raw is True
    assert not result.updated and not result.created
    assert client.mock_calls == []
    assert (wiki / f"{UID}.md").read_text(encoding="utf-8") == LINK_ONLY_PAGE


def test_process_one_unresolved_uid_refuses(tmp_path: Path, wiki: Path, content_reader) -> None:
    """The index knows the uid (so passthrough declines) but the page file is gone.

    A uid the index has never seen is a NEW page and is created by passthrough, so
    this stale-index shape is how a configured raw reaches the unresolved refusal."""
    index = wiki_index(wiki, reader=content_reader)
    (wiki / f"{UID}.md").unlink()
    client = _no_llm()
    raw = _raw(tmp_path, FULL_RAW, content_reader=content_reader)
    result = process_one(
        raw,
        index,
        _store_of(wiki),
        client,
        TYPES,
        ["baking"],
        ["internal", "public"],
        config=CONFIG,
    )
    assert result.skipped == ["structured-upsert-unresolved-uid"]
    assert result.retain_raw is True
    assert not result.updated and not result.created
    assert client.mock_calls == []


# --- refusals added after review: preamble, open fence, rank gate --------------

INTRO_RAW = FULL_RAW.replace(
    "# Lemon Pistachio Loaf (imported)\n\n## Ingredients",
    "# Lemon Pistachio Loaf (imported)\n\nA bright, nutty loaf from Pat's blog.\n\n## Ingredients",
)
NO_H2_RAW = NOTE_ONLY_RAW.split("## Notes")[0] + "Emily: halve the sugar next time.\n"
OPEN_FENCE_RAW = FULL_RAW.replace("- 80 g pistachios", "- 80 g pistachios\n```")


@pytest.mark.parametrize(
    "raw_text", [INTRO_RAW, NO_H2_RAW, OPEN_FENCE_RAW], ids=["intro", "no-h2", "open-fence"]
)
def test_unplaceable_raw_body_is_refused_unappliable(
    tmp_path: Path, wiki: Path, raw_text: str, content_reader
) -> None:
    client = _no_llm()
    raw = _raw(tmp_path, raw_text, content_reader=content_reader)
    result = _run(raw, wiki, client, content_reader=content_reader)
    assert result.skipped == ["structured-upsert-unappliable"]
    assert result.retain_raw is True and not result.updated
    assert client.mock_calls == []
    assert (wiki / f"{UID}.md").read_text(encoding="utf-8") == LINK_ONLY_PAGE


@pytest.mark.parametrize("raw_text", [INTRO_RAW, NO_H2_RAW], ids=["intro", "no-h2"])
def test_run_keeps_raw_with_unplaceable_preamble_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_text: str
) -> None:
    root = _seed_root(tmp_path, LINK_ONLY_PAGE)
    raw_path = root / "raw" / "recipes" / "20261108T120000Z-aabbccdd.md"
    raw_path.write_text(raw_text, encoding="utf-8")
    _run_loop(root, monkeypatch)
    assert raw_path.read_text(encoding="utf-8") == raw_text
    assert (root / "wiki" / f"{UID}.md").read_text(encoding="utf-8") == LINK_ONLY_PAGE


def test_lower_ranked_raw_does_not_replace_sections_but_still_appends(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    _upsert(
        _raw(tmp_path, FULL_RAW, content_reader=content_reader), wiki, content_reader=content_reader
    )
    _, full_body = _page(wiki)
    attach = (
        FULL_RAW.replace("fetch_status: full", "fetch_status: attachment-only")
        .replace("- 200 g flour", "- 999 g mystery")
        .replace("- Lee swapped in almonds.", "- Photo attached from Lee.")
        .replace("  - citrus", "  - citrus\n  - holiday")
    )
    out = _upsert(
        _raw(tmp_path, attach, "r2.md", content_reader=content_reader),
        wiki,
        content_reader=content_reader,
    )
    assert out is not None and out.status == "applied"
    meta, body = _page(wiki)
    assert "200 g flour" in body and "999 g mystery" not in body  # Ingredients kept
    assert "Photo attached from Lee." in body  # append sections still apply
    assert "holiday" in meta["tags"]  # union keys still apply
    assert meta["fetch_status"] == "full"
    assert body.split("## Ingredients")[1].split("\n## ")[0] == (
        full_body.split("## Ingredients")[1].split("\n## ")[0]
    )


# --- batch transport ----------------------------------------------------------


def _batch(root: Path, raw: RawFile, wiki: Path, content_reader):
    from athenaeum.batch import process_batch_run
    from athenaeum.models import TokenUsage

    client = MagicMock()
    client.messages.create.side_effect = AssertionError("LLM reached")
    client.messages.batches.create.side_effect = AssertionError("batch client reached")
    result = process_batch_run(
        [raw],
        wiki_index(wiki, reader=content_reader),
        _store_of(wiki),
        client,
        TYPES,
        ["baking"],
        ["internal", "public"],
        usage=TokenUsage(),
        config=CONFIG,
        max_api_calls=100,
        cache_dir=root / "cache",
        sleep=lambda _s: None,
    )
    return result, client


def test_batch_applies_and_deletes_raw(tmp_path: Path, wiki: Path, content_reader) -> None:
    raw = _raw(tmp_path, FULL_RAW, content_reader=content_reader)
    result, client = _batch(tmp_path, raw, wiki, content_reader=content_reader)
    assert result.updated == 1 and result.skipped == 0 and result.created == 0
    assert not raw.path.exists()
    assert _page(wiki)[0]["fetch_status"] == "full"
    assert client.mock_calls == []


def test_batch_refusal_retains_raw(tmp_path: Path, wiki: Path, content_reader) -> None:
    (wiki / f"{UID}.md").write_text(
        LINK_ONLY_PAGE.replace("type: recipe", "type: concept"), encoding="utf-8"
    )
    raw = _raw(tmp_path, FULL_RAW, content_reader=content_reader)
    result, client = _batch(tmp_path, raw, wiki, content_reader=content_reader)
    assert result.skipped == 1 and result.updated == 0
    assert raw.path.read_text(encoding="utf-8") == FULL_RAW
    assert client.mock_calls == []


# --- run() loop: applied raws are consumed, refused raws stay on disk ---------


@contextmanager
def _store_over(root: Path) -> Iterator[StorageFacade]:
    """A files-backed store over *root* (the ``store`` fixture's recipe, for another root)."""
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade({"storage": {"history": "none"}}, root, create=True)
        try:
            yield facade
        finally:
            close = getattr(facade, "close", None)
            if callable(close):
                close()


def _seed_root(tmp_path: Path, page_text: str) -> Path:
    import subprocess

    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    (wiki / "_schema").mkdir(parents=True)
    (wiki / "_schema" / "types.md").write_text(
        "# Types\n\n| Type |\n|------|\n| recipe |\n| concept |\n"
    )
    (wiki / "_schema" / "tags.md").write_text("# Tags\n\n| Tag |\n|-----|\n| baking |\n")
    (wiki / "_schema" / "access-levels.md").write_text(
        "# Access\n\n| Level |\n|-------|\n| internal |\n"
    )
    (wiki / f"{UID}.md").write_text(page_text, encoding="utf-8")
    (root / "athenaeum.yaml").write_text(
        "librarian:\n  structured_upsert:\n    recipe:\n"
        "      sections: [Ingredients, Steps, Notes, Source]\n"
        "      replace_sections: [Ingredients, Steps]\n"
        "      append_sections: [Notes, Source]\n"
        "      union_keys: [tags, shared_by, source_messages]\n"
        "      keep_keys: [shared_at]\n"
        "      set_keys: [source, recipe_author, recipe_site, servings]\n"
        "      ordered_keys:\n        fetch_status: [link-only, full]\n",
        encoding="utf-8",
    )
    (root / "raw" / "recipes").mkdir(parents=True)
    for cmd in (
        ["git", "init", "-q", "-b", "test-branch"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test Runner"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "seed"],
    ):
        subprocess.run(cmd, cwd=root, check=True)
    return root


def _run_loop(root: Path, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    import anthropic as anthropic_mod

    from athenaeum.librarian import run

    client = MagicMock()
    client.messages.create.side_effect = AssertionError("LLM tier reached")
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    with _store_over(root) as st:
        run(raw_store=st, wiki_store=st, store=st)
    return client


def test_run_consumes_applied_raw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _seed_root(tmp_path, LINK_ONLY_PAGE)
    raw_path = root / "raw" / "recipes" / "20261108T120000Z-aabbccdd.md"
    raw_path.write_text(FULL_RAW, encoding="utf-8")
    client = _run_loop(root, monkeypatch)
    assert client.messages.create.call_count == 0
    assert not raw_path.exists()
    meta, body = parse_frontmatter((root / "wiki" / f"{UID}.md").read_text(encoding="utf-8"))
    assert meta["fetch_status"] == "full" and "200 g flour" in body


def test_run_leaves_refused_raw_on_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    page = LINK_ONLY_PAGE.replace("type: recipe", "type: concept")
    root = _seed_root(tmp_path, page)
    raw_path = root / "raw" / "recipes" / "20261108T120000Z-aabbccdd.md"
    raw_path.write_text(FULL_RAW, encoding="utf-8")
    client = _run_loop(root, monkeypatch)
    assert client.messages.create.call_count == 0
    assert raw_path.read_text(encoding="utf-8") == FULL_RAW  # still there, untouched
    assert (root / "wiki" / f"{UID}.md").read_text(encoding="utf-8") == page


# --- final review: preamble hole, unranked raw value, CommonMark fences ---------

_H1_RAW = "# Lemon Pistachio Loaf (imported)\n\n## Ingredients"


@pytest.mark.parametrize(
    "loose",
    ["    # preheat to 180C", "# Serves 8, keeps 3 days", "### Overview", "<!-- imported -->"],
    ids=["indented-code", "second-h1", "h3", "html-comment"],
)
def test_any_non_h1_preamble_text_is_refused(
    tmp_path: Path, wiki: Path, loose: str, content_reader
) -> None:
    head = "# Lemon Pistachio Loaf (imported)"
    raw_text = FULL_RAW.replace(_H1_RAW, f"{head}\n\n{loose}\n\n## Ingredients")
    assert raw_text != FULL_RAW
    out = _upsert(
        _raw(tmp_path, raw_text, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "refused" and out.reason == "unappliable"
    assert (wiki / f"{UID}.md").read_text(encoding="utf-8") == LINK_ONLY_PAGE


def test_whitespace_only_preamble_still_applies(tmp_path: Path, wiki: Path, content_reader) -> None:
    head = "# Lemon Pistachio Loaf (imported)"
    raw_text = FULL_RAW.replace(_H1_RAW, f"{head}\n\n   \n\t\n\n## Ingredients")
    out = _upsert(
        _raw(tmp_path, raw_text, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "applied"


@pytest.mark.parametrize(
    "status_line",
    ["", "fetch_status: partial\n"],
    ids=["missing", "unranked"],
)
def test_missing_or_unranked_raw_rank_does_not_replace_sections(
    tmp_path: Path, wiki: Path, status_line: str, content_reader
) -> None:
    _upsert(
        _raw(tmp_path, FULL_RAW, content_reader=content_reader), wiki, content_reader=content_reader
    )
    weak = (
        FULL_RAW.replace("fetch_status: full\n", status_line)
        .replace("- 200 g flour", "- 999 g mystery")
        .replace("- Lee swapped in almonds.", "- Weak raw note.")
        .replace("  - citrus", "  - citrus\n  - holiday")
    )
    assert "fetch_status: full" not in weak
    out = _upsert(
        _raw(tmp_path, weak, "r2.md", content_reader=content_reader),
        wiki,
        content_reader=content_reader,
    )
    assert out is not None and out.status == "applied"
    meta, body = _page(wiki)
    assert "200 g flour" in body and "999 g mystery" not in body
    assert "Weak raw note." in body and "holiday" in meta["tags"]
    assert meta["fetch_status"] == "full"


def test_unranked_page_value_does_not_gate_replacement(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    """The gate only protects a page that holds a ranked value."""
    (wiki / f"{UID}.md").write_text(
        LINK_ONLY_PAGE.replace("fetch_status: link-only\n", ""), encoding="utf-8"
    )
    out = _upsert(
        _raw(tmp_path, FULL_RAW.replace("fetch_status: full\n", ""), content_reader=content_reader),
        wiki,
        content_reader=content_reader,
    )
    assert out is not None and out.status == "applied"
    assert "200 g flour" in _page(wiki)[1]


@pytest.mark.parametrize(
    ("opener", "inner", "closer"),
    [("````", "```", "````"), ("```", "~~~", "```"), ("~~~~", "~~~", "~~~~")],
    ids=["long-backtick-holds-short", "backtick-holds-tilde", "long-tilde-holds-short"],
)
def test_balanced_fence_holding_other_fence_applies(
    tmp_path: Path, wiki: Path, opener: str, inner: str, closer: str, content_reader
) -> None:
    raw_text = FULL_RAW.replace(
        "3. Bake for 45 minutes.",
        f"{opener}\n{inner}\n## still code\n{closer}\n3. Bake for 45 minutes.",
    )
    out = _upsert(
        _raw(tmp_path, raw_text, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "applied"
    body = _page(wiki)[1]
    assert "## still code" in body and "## Notes" in body


def test_shorter_closer_does_not_close_a_longer_fence(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    raw_text = FULL_RAW.replace("3. Bake for 45 minutes.", "````\n```\n3. Bake for 45 minutes.")
    out = _upsert(
        _raw(tmp_path, raw_text, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "refused" and out.reason == "unappliable"


# --- review: unknown raw keys, keep_keys, refusal back-off -----------------------

_EXTRA = "servings: '8'\nemail_shape: link\nextra_note: x\n"


def test_unknown_raw_frontmatter_key_is_refused_naming_it(
    tmp_path: Path, wiki: Path, caplog: pytest.LogCaptureFixture, content_reader
) -> None:
    raw_text = FULL_RAW.replace("servings: '8'\n", _EXTRA)
    with caplog.at_level(logging.WARNING):
        out = _upsert(
            _raw(tmp_path, raw_text, content_reader=content_reader),
            wiki,
            content_reader=content_reader,
        )
    assert out is not None and out.status == "refused" and out.reason == "unappliable"
    assert "email_shape" in caplog.text and "extra_note" in caplog.text
    assert (wiki / f"{UID}.md").read_text(encoding="utf-8") == LINK_ONLY_PAGE


def test_unknown_raw_key_is_skipped_and_retained_through_process_one(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    client = _no_llm()
    raw = _raw(tmp_path, FULL_RAW.replace("servings: '8'\n", _EXTRA), content_reader=content_reader)
    result = _run(raw, wiki, client, content_reader=content_reader)
    assert result.skipped == ["structured-upsert-unappliable"]
    assert result.retain_raw is True and client.mock_calls == []
    assert raw.path.exists()


def test_keep_keys_page_value_wins_and_raw_still_applies(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    # The raw carries shared_at 2026-11-08; the page's first-share date must stay.
    out = _upsert(
        _raw(tmp_path, FULL_RAW, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "applied"
    meta, body = _page(wiki)
    assert meta["shared_at"] == "2026-10-01"
    assert "200 g flour" in body and meta["fetch_status"] == "full"


def test_differing_raw_name_keeps_the_page_name(tmp_path: Path, wiki: Path, content_reader) -> None:
    raw_text = FULL_RAW.replace("name: Lemon-Pistachio Loaf", "name: Other")
    out = _upsert(
        _raw(tmp_path, raw_text, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "applied"
    assert _page(wiki)[0]["name"] == "Lemon-Pistachio Loaf"


def test_config_keep_keys_strip_identity_keys() -> None:
    specs = resolve_structured_upsert(
        {"librarian": {"structured_upsert": {"recipe": {"keep_keys": ["uid", "shared_at"]}}}}
    )
    assert specs["recipe"].keep_keys == ("shared_at",)


def _refused_root(tmp_path: Path) -> tuple[Path, Path]:
    page = LINK_ONLY_PAGE.replace("type: recipe", "type: concept")
    root = _seed_root(tmp_path, page)
    raw_path = root / "raw" / "recipes" / "20261108T120000Z-aabbccdd.md"
    raw_path.write_text(FULL_RAW, encoding="utf-8")
    return root, raw_path


def _loop_run(root: Path) -> dict:
    from athenaeum.librarian import run

    stats: dict = {}
    with _store_over(root) as st:
        run(
            raw_store=st,
            wiki_store=st,
            store=st,
            max_api_calls=100,
            max_runtime=0,
            out_run_stats=stats,
        )
    return stats


def _no_llm_loop(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    import anthropic as anthropic_mod

    client = MagicMock()
    client.messages.create.side_effect = AssertionError("LLM tier reached")
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_THRESHOLD", "2")
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    return client


def _stuck_ledger(root: Path) -> dict:
    """The stuck-file ledger, read through a store opened after the loop run closed its own."""
    from athenaeum.librarian import _load_stuck_ledger

    with scratch_store(root) as opened:
        return _load_stuck_ledger(opened)


def test_refused_raw_attempts_increment_and_threshold_marks_it_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _no_llm_loop(monkeypatch)
    root, raw_path = _refused_root(tmp_path)

    stats1 = _loop_run(root)
    ledger = _stuck_ledger(root)
    ref = next(iter(ledger))
    assert ledger[ref]["failures"] == 1
    assert ledger[ref]["last_error"] == "structured-upsert-type-mismatch"
    assert stats1["stuck_files"] == []

    stats2 = _loop_run(root)  # a second consecutive refusal crosses the threshold
    assert _stuck_ledger(root)[ref]["failures"] == 2
    assert [s["ref"] for s in stats2["stuck_files"]] == [ref]
    assert stats2["stuck_files"][0]["action"] == "tier0_structured_upsert"

    stats3 = _loop_run(root)  # now skipped without another attempt, still surfaced
    assert _stuck_ledger(root)[ref]["failures"] == 2
    assert [s["ref"] for s in stats3["stuck_files"]] == [ref]
    assert raw_path.read_text(encoding="utf-8") == FULL_RAW  # never deleted
    assert client.messages.create.call_count == 0


def test_editing_a_refused_raw_resets_its_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_llm_loop(monkeypatch)
    root, raw_path = _refused_root(tmp_path)
    _loop_run(root)
    raw_path.write_text(FULL_RAW + "\n- edited\n", encoding="utf-8")
    _loop_run(root)
    ledger = _stuck_ledger(root)
    assert next(iter(ledger.values()))["failures"] == 1


# --- Declared single-valued field-group misfit (issue athenaeum#2197) ------
#
# A made-up ``person`` page type with a made-up ``deal`` field group,
# mirroring the issue's own motivating example: a CRM importer flattens each
# person's deal onto ``crm_deal_*`` frontmatter fields, which can hold only
# ONE deal at a time.

PERSON_TYPES = ["person", "company"]
PERSON_UID = "person-dana-reyes"

FIELD_GROUP_CONFIG: dict = {
    "librarian": {
        "structured_upsert": {
            "person": {
                "sections": [],
                "set_keys": ["crm_deal_name", "crm_deal_amount", "crm_deal_stage"],
            }
        },
        "field_groups": {
            "person": {
                "deal": ["crm_deal_name", "crm_deal_amount", "crm_deal_stage"],
            }
        },
    }
}

PERSON_PAGE = """\
---
uid: person-dana-reyes
type: person
name: Dana Reyes
access: personal
created: '2026-10-01'
updated: '2026-10-01'
crm_deal_name: Acme Renewal
crm_deal_amount: '5000'
crm_deal_stage: Negotiation
---

# Dana Reyes
"""


def _second_deal_raw(name: str = "Beta Pilot", amount: str = "1200") -> str:
    return f"""\
---
uid: person-dana-reyes
type: person
name: Dana Reyes
access: public
created: '2026-11-08'
crm_deal_name: {name}
crm_deal_amount: '{amount}'
---

# Dana Reyes
"""


@pytest.fixture
def person_wiki(tmp_path: Path, store: StorageFacade) -> Path:
    w = tmp_path / "wiki"
    w.mkdir()
    (w / f"{PERSON_UID}.md").write_text(PERSON_PAGE, encoding="utf-8")
    return w


def test_declared_field_group_misfit_is_refused_and_keeps_both_values(
    tmp_path: Path, person_wiki: Path, caplog: pytest.LogCaptureFixture, content_reader
) -> None:
    """AC (a) Misfit detection: a second, different deal record for the same
    person does not overwrite, interleave, or drop either value. This is the
    "different source record" direction of the post-merge review of
    athenaeum#2197 (defect 1): every comparable field (`crm_deal_name` AND
    `crm_deal_amount`) disagrees -- nothing anchors this raw to the record
    already on the page -- so it is still refused exactly as before."""
    raw = _raw(tmp_path, _second_deal_raw(), "deal2.md", content_reader=content_reader)
    with caplog.at_level(logging.WARNING):
        out = tier0_structured_upsert(
            raw,
            wiki_index(person_wiki, reader=content_reader),
            _store_of(person_wiki),
            PERSON_TYPES,
            config=FIELD_GROUP_CONFIG,
        )
    assert out is not None and out.status == "refused"
    assert out.reason == "field-group-misfit"
    assert out.skipped_label == "structured-upsert-field-group-misfit"
    assert {m.field_group for m in out.field_group_misfits} == {"deal"}
    assert any(r.levelno == logging.WARNING for r in caplog.records)

    # The page keeps its EXISTING value -- not overwritten, not interleaved.
    page_meta, _ = parse_frontmatter((person_wiki / f"{PERSON_UID}.md").read_text(encoding="utf-8"))
    assert page_meta["crm_deal_name"] == "Acme Renewal"
    assert page_meta["crm_deal_amount"] == "5000"

    # The incoming record is never lost: refusal keeps the raw on disk.
    assert raw.path.exists()
    assert raw.path.read_text(encoding="utf-8") == _second_deal_raw()


def test_matching_value_is_not_a_misfit(tmp_path: Path, person_wiki: Path, content_reader) -> None:
    """Re-filing the SAME deal (no conflicting value) is the ordinary no-op
    case, not a misfit -- a misfit requires two DIFFERENT values."""
    raw = _raw(
        tmp_path,
        _second_deal_raw(name="Acme Renewal", amount="5000"),
        "deal_same.md",
        content_reader=content_reader,
    )
    out = tier0_structured_upsert(
        raw,
        wiki_index(person_wiki, reader=content_reader),
        _store_of(person_wiki),
        PERSON_TYPES,
        config=FIELD_GROUP_CONFIG,
    )
    assert out is not None and out.status == "noop"
    assert out.field_group_misfits == ()


def _stage_update_raw(stage: str = "Closed Won") -> str:
    """Same deal as `PERSON_PAGE`, resending its unchanged `crm_deal_name`/
    `crm_deal_amount` alongside an advanced `crm_deal_stage` -- the
    "flattens each person's deal onto crm_deal_* fields" shape this
    module's docstring describes, re-sent in full on every update."""
    return f"""\
---
uid: person-dana-reyes
type: person
name: Dana Reyes
access: public
created: '2026-11-08'
crm_deal_name: Acme Renewal
crm_deal_amount: '5000'
crm_deal_stage: {stage}
---

# Dana Reyes
"""


def test_same_record_update_applies_and_raises_no_misfit(
    tmp_path: Path, person_wiki: Path, content_reader
) -> None:
    """Defect 1 (post-merge review of athenaeum#2197): an ordinary update to
    the SAME deal -- its stage moving from one value to another while its
    name/amount stay exactly as already held -- must apply normally, not be
    misread as a second, conflicting record. `crm_deal_name` and
    `crm_deal_amount` agreeing is the anchor that identifies this as the
    record already on the page."""
    raw = _raw(tmp_path, _stage_update_raw(), "stage_update.md", content_reader=content_reader)
    out = tier0_structured_upsert(
        raw,
        wiki_index(person_wiki, reader=content_reader),
        _store_of(person_wiki),
        PERSON_TYPES,
        config=FIELD_GROUP_CONFIG,
    )
    assert out is not None and out.status == "applied"
    assert out.field_group_misfits == ()
    page_meta, _ = parse_frontmatter((person_wiki / f"{PERSON_UID}.md").read_text(encoding="utf-8"))
    assert page_meta["crm_deal_stage"] == "Closed Won"
    assert page_meta["crm_deal_name"] == "Acme Renewal"
    assert page_meta["crm_deal_amount"] == "5000"


def test_no_declared_groups_means_the_misfit_path_never_fires(
    tmp_path: Path, person_wiki: Path, content_reader
) -> None:
    """AC: No implicit groups. With no `field_groups` entry for this page
    type, the misfit path never fires, however related the field names look
    -- today's ordinary last-write-wins overwrite is unchanged."""
    raw = _raw(tmp_path, _second_deal_raw(), "deal2.md", content_reader=content_reader)
    config_without_groups = {
        "librarian": {"structured_upsert": FIELD_GROUP_CONFIG["librarian"]["structured_upsert"]}
    }
    out = tier0_structured_upsert(
        raw,
        wiki_index(person_wiki, reader=content_reader),
        _store_of(person_wiki),
        PERSON_TYPES,
        config=config_without_groups,
    )
    assert out is not None and out.status == "applied"
    assert out.field_group_misfits == ()
    page_text = (person_wiki / f"{PERSON_UID}.md").read_text(encoding="utf-8")
    page_meta, _ = parse_frontmatter(page_text)
    # Ordinary last-write-wins overwrite, unaffected by athenaeum#2197.
    assert page_meta["crm_deal_name"] == "Beta Pilot"


def test_declared_group_for_a_different_page_type_does_not_apply_here(
    tmp_path: Path, person_wiki: Path, content_reader
) -> None:
    """A group declared under a DIFFERENT page type never reaches this one --
    reinforces "declared ONLY", keyed by the raw's own `type`."""
    raw = _raw(tmp_path, _second_deal_raw(), "deal2.md", content_reader=content_reader)
    config_other_type_group = {
        "librarian": {
            "structured_upsert": FIELD_GROUP_CONFIG["librarian"]["structured_upsert"],
            "field_groups": {"company": {"deal": ["crm_deal_name", "crm_deal_amount"]}},
        }
    }
    out = tier0_structured_upsert(
        raw,
        wiki_index(person_wiki, reader=content_reader),
        _store_of(person_wiki),
        PERSON_TYPES,
        config=config_other_type_group,
    )
    assert out is not None and out.status == "applied"
    assert out.field_group_misfits == ()


def test_dry_run_misfit_writes_no_proposal_ledger_entry(
    tmp_path: Path, person_wiki: Path, content_reader
) -> None:
    """Defect 2 (post-merge review of athenaeum#2197): a `dry_run=True`
    `process_one` call that hits a genuine field-group misfit must still
    report the refusal (AC: a dry run observes, it doesn't adopt a
    proposal silently either) but must NOT append to
    `wiki/_schema_amendment_proposals.jsonl` or otherwise create a visible
    pending decision -- a read-only preview must not mutate persistent
    state."""
    ledger_path = person_wiki / "_schema_amendment_proposals.jsonl"
    raw = _raw(tmp_path, _second_deal_raw(), "deal2_dry_run.md", content_reader=content_reader)
    result = process_one(
        raw,
        wiki_index(person_wiki, reader=content_reader),
        _store_of(person_wiki),
        MagicMock(name="llm"),
        PERSON_TYPES,
        [],
        ["personal", "public"],
        dry_run=True,
        config=FIELD_GROUP_CONFIG,
    )
    assert result.skipped == ["structured-upsert-field-group-misfit"]
    assert result.retain_raw is True
    assert not ledger_path.exists()


def test_live_run_misfit_does_write_a_proposal_ledger_entry(
    tmp_path: Path, person_wiki: Path, content_reader
) -> None:
    """Same raw as the dry-run test above, with `dry_run=False` (today's
    default): the proposal ledger entry IS written -- confirms the dry-run
    test above is actually exercising the guard, not a dead code path."""
    ledger_path = person_wiki / "_schema_amendment_proposals.jsonl"
    raw = _raw(tmp_path, _second_deal_raw(), "deal2_live_run.md", content_reader=content_reader)
    result = process_one(
        raw,
        wiki_index(person_wiki, reader=content_reader),
        _store_of(person_wiki),
        MagicMock(name="llm"),
        PERSON_TYPES,
        [],
        ["personal", "public"],
        dry_run=False,
        config=FIELD_GROUP_CONFIG,
    )
    assert result.skipped == ["structured-upsert-field-group-misfit"]
    assert ledger_path.exists()
    assert ledger_path.read_text(encoding="utf-8").strip()


class TestResolvePageTypeFieldGroupsDirect:
    """Direct coverage of ``athenaeum.config.resolve_page_type_field_groups``
    (issue athenaeum#2197), standing in for
    ``tests/test_config_resolver_parity_generic.py``'s generic yaml-key-read
    check, which excludes this resolver as a
    ``_STRUCTURED_CONTAINER_VALUE`` (see that module's docstring): the real
    shape is THREE levels deep (``librarian.field_groups.<page_type>.
    <group_name>`` -> a list of field names), which no sentinel in its
    generic battery can reach. This class proves the yaml key is actually
    read, the same property the generic check guards for every other
    resolver.
    """

    def test_missing_or_non_dict_config_returns_empty(self) -> None:
        assert resolve_page_type_field_groups(None) == {}
        assert resolve_page_type_field_groups({}) == {}
        assert resolve_page_type_field_groups({"librarian": {}}) == {}

    def test_real_declaration_is_read(self) -> None:
        config = {
            "librarian": {
                "field_groups": {
                    "person": {"deal": ["crm_deal_name", "crm_deal_amount"]},
                }
            }
        }
        assert resolve_page_type_field_groups(config) == {
            "person": {"deal": ("crm_deal_name", "crm_deal_amount")}
        }

    def test_malformed_entries_are_dropped_not_half_applied(self) -> None:
        config = {
            "librarian": {
                "field_groups": {
                    # non-dict groups value -- dropped.
                    "company": "not-a-dict",
                    # non-string/empty group name -- dropped.
                    "person": {"": ["crm_deal_name"], 7: ["x"]},
                    # non-list / empty field list -- dropped.
                    "project": {"deal": "crm_deal_name"},
                }
            }
        }
        assert resolve_page_type_field_groups(config) == {}

    def test_multiple_page_types_and_groups_all_read(self) -> None:
        config = {
            "librarian": {
                "field_groups": {
                    "person": {
                        "deal": ["crm_deal_name", "crm_deal_amount"],
                        "role": ["crm_title"],
                    },
                    "company": {"deal": ["crm_deal_name"]},
                }
            }
        }
        result = resolve_page_type_field_groups(config)
        assert result["person"]["deal"] == ("crm_deal_name", "crm_deal_amount")
        assert result["person"]["role"] == ("crm_title",)
        assert result["company"]["deal"] == ("crm_deal_name",)


# --- issue athenaeum#2587: section drop rules + `remember` provenance keys ---
#
# Still config-only: this "recipe" is a second, independent
# `librarian.structured_upsert` config local to this section (never touches
# the module-level `CONFIG` above, which the earlier tests still exercise
# unchanged). The shapes below model the household "cooking" skill's
# conversion from an Ingredients/Steps layout to a Shopping/Check pantry/
# Prep/Cooking/Serve layout, with `recipe_format` as the format marker --
# the issue's worked example -- but nothing under test reads that type name;
# a differently-named config-only type would behave identically.

KITCHEN_UID = "recipe-test-kitchen-v1"

KITCHEN_CONFIG: dict = {
    "librarian": {
        "structured_upsert": {
            "recipe": {
                "sections": [
                    "Shopping",
                    "Check pantry",
                    "Prep",
                    "Cooking",
                    "Serve",
                    "Notes",
                    "Source",
                ],
                "append_sections": ["Notes", "Source"],
                "drop_sections": [
                    {
                        "when_any": [
                            "Shopping",
                            "Check pantry",
                            "Prep",
                            "Cooking",
                            "Serve",
                        ],
                        "drop": ["Ingredients", "Steps"],
                    }
                ],
                "set_keys": ["recipe_format"],
            }
        }
    }
}

KITCHEN_OLD_PAGE = f"""\
---
uid: {KITCHEN_UID}
type: recipe
name: Test Stew
access: personal
created: '2026-10-01'
updated: '2026-10-01'
---

# Test Stew

## Ingredients

- 1 onion
- 2 carrots

## Steps

1. Chop the vegetables.
2. Simmer for an hour.

## Notes

- Freezes well.

## Source

- https://example.test/stew
"""

# Shaped like a real `remember` write with `sources` omitted: `source`,
# `model` and `originSessionId` are exactly the keys
# `mcp_server.remember_write` stamps in that case (the wiki-level
# `_DEFAULT_INFERRED_SOURCE` default plus `_default_inferred_extras`), not a
# guessed set.
KITCHEN_RAW = f"""\
---
uid: {KITCHEN_UID}
type: recipe
name: Test Stew
source: claude:inferred
model: claude-sonnet-5
originSessionId: 9f2b6e2a-aaaa-4444-8888-000000000001
recipe_format: kitchen-v1
---

# Test Stew

## Shopping

- Onion
- Carrots

## Check pantry

- Salt
- Pepper

## Prep

- Dice the onion and carrots.

## Cooking

- Simmer for an hour.

## Serve

- Ladle into bowls.

## Notes

- Kid-friendly.

## Source

- Converted by the cooking skill.
"""


def test_kitchen_format_raw_drops_old_sections_and_accepts_remember_provenance(
    tmp_path: Path,
    content_reader,
) -> None:
    """AC1: a converted-recipe raw shaped exactly like a `remember` write
    (carrying `source`/`model`/`originSessionId`) replaces the page's old
    Ingredients/Steps layout with the new household sections, drops the old
    sections entirely rather than leaving them stale next to the new ones,
    sets the format marker, and still appends to Notes/Source as before --
    using a config-only type, so the engine itself stays type-agnostic."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / f"{KITCHEN_UID}.md").write_text(KITCHEN_OLD_PAGE, encoding="utf-8")
    raw = _raw(tmp_path, KITCHEN_RAW, "kitchen.md", content_reader=content_reader)

    out = tier0_structured_upsert(
        raw,
        wiki_index(wiki, reader=content_reader),
        _store_of(wiki),
        TYPES,
        config=KITCHEN_CONFIG,
    )
    assert out is not None and out.status == "applied"

    meta, body = parse_frontmatter((wiki / f"{KITCHEN_UID}.md").read_text(encoding="utf-8"))
    assert _headings(body) == [
        "# Test Stew",
        "## Shopping",
        "## Check pantry",
        "## Prep",
        "## Cooking",
        "## Serve",
        "## Notes",
        "## Source",
    ]
    # Old sections are gone outright, not merely left stale.
    assert "Ingredients" not in body
    assert "- 1 onion" not in body
    assert "Chop the vegetables." not in body
    # New sections' content is present.
    assert "- Onion" in body and "- Carrots" in body
    assert meta["recipe_format"] == "kitchen-v1"
    # Notes/Source: existing line kept once, new line appended, as before.
    assert body.count("Freezes well.") == 1
    assert "Kid-friendly." in body
    assert "https://example.test/stew" in body and "Converted by the cooking skill." in body
    # The remember-stamped provenance keys were accepted (no refusal above)
    # but never merged onto the structured page -- it keeps its own.
    assert "model" not in meta
    assert "originSessionId" not in meta
    assert "source" not in meta
    # Identity envelope untouched.
    assert (meta["uid"], meta["type"], meta["created"], meta["access"]) == (
        KITCHEN_UID,
        "recipe",
        "2026-10-01",
        "personal",
    )


def test_drop_sections_skipped_when_raw_ranks_below_the_page(
    tmp_path: Path, content_reader
) -> None:
    """A drop rule is gated by *allow_replace* exactly like `replace_sections`:
    a lower-ranked raw must not retire a higher-ranked page's sections."""
    ranked_config: dict = {
        "librarian": {
            "structured_upsert": {
                "recipe": {
                    **KITCHEN_CONFIG["librarian"]["structured_upsert"]["recipe"],
                    "ordered_keys": {"fetch_status": ["draft", "final"]},
                }
            }
        }
    }
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    page = KITCHEN_OLD_PAGE.replace(
        "created: '2026-10-01'\n", "created: '2026-10-01'\nfetch_status: final\n"
    )
    (wiki / f"{KITCHEN_UID}.md").write_text(page, encoding="utf-8")
    raw = KITCHEN_RAW.replace(
        "recipe_format: kitchen-v1\n", "recipe_format: kitchen-v1\nfetch_status: draft\n"
    )

    out = tier0_structured_upsert(
        _raw(tmp_path, raw, "kitchen.md", content_reader=content_reader),
        wiki_index(wiki, reader=content_reader),
        _store_of(wiki),
        TYPES,
        config=ranked_config,
    )
    assert out is not None and out.status == "applied"
    _, body = parse_frontmatter((wiki / f"{KITCHEN_UID}.md").read_text(encoding="utf-8"))
    # Old sections survive a rank-regressed raw; new sections are still
    # inserted (insertion is unconditional, only replace/drop are gated).
    assert "## Ingredients" in body and "## Steps" in body


def test_unknown_raw_key_other_than_remember_provenance_is_still_refused(
    tmp_path: Path, wiki: Path, caplog: pytest.LogCaptureFixture, content_reader
) -> None:
    """Accepting `remember`'s provenance keys does not widen the refusal gate
    for anything else: a genuinely unconfigured key is still refused, naming
    it, exactly as `test_unknown_raw_frontmatter_key_is_refused_naming_it`
    already covers -- this adds `model`/`originSessionId` alongside it to
    confirm they do NOT get credited toward the same refusal."""
    raw_text = FULL_RAW.replace(
        "servings: '8'\n",
        "servings: '8'\nmodel: claude-sonnet-5\noriginSessionId: s-1\nbogus_key: x\n",
    )
    with caplog.at_level(logging.WARNING):
        out = _upsert(
            _raw(tmp_path, raw_text, content_reader=content_reader),
            wiki,
            content_reader=content_reader,
        )
    assert out is not None and out.status == "refused" and out.reason == "unappliable"
    assert "bogus_key" in caplog.text
    assert "model" not in caplog.text
    assert "originSessionId" not in caplog.text


def test_remember_shaped_raw_is_applied_not_refused(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    """The common path this issue is about: a raw carrying exactly the keys
    `remember` stamps when its caller omits `sources` (`source` is already
    declared in the module `CONFIG`'s `set_keys` above; `model` and
    `originSessionId` are not declared anywhere) applies instead of being
    refused."""
    raw_text = FULL_RAW.replace(
        "servings: '8'\n",
        "servings: '8'\nmodel: claude-sonnet-5\noriginSessionId: s-1\n",
    )
    out = _upsert(
        _raw(tmp_path, raw_text, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "applied"
    meta, _ = _page(wiki)
    assert "model" not in meta and "originSessionId" not in meta


class TestResolveStructuredUpsertDropSections:
    """Direct coverage of ``resolve_structured_upsert``'s ``drop_sections``
    parsing (issue athenaeum#2587), matching the standing of
    ``test_config_strips_identity_keys_and_stray_sections`` for the other
    section lists."""

    def test_valid_rule_is_read(self) -> None:
        specs = resolve_structured_upsert(
            {
                "librarian": {
                    "structured_upsert": {
                        "recipe": {
                            "sections": ["Shopping", "Prep"],
                            "drop_sections": [
                                {"when_any": ["Shopping", "Prep"], "drop": ["Ingredients", "Steps"]}
                            ],
                        }
                    }
                }
            }
        )
        assert specs["recipe"].drop_sections == (
            (frozenset({"shopping", "prep"}), frozenset({"ingredients", "steps"})),
        )

    def test_trigger_not_in_sections_is_dropped_from_the_rule(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            specs = resolve_structured_upsert(
                {
                    "librarian": {
                        "structured_upsert": {
                            "recipe": {
                                "sections": ["Shopping"],
                                "drop_sections": [
                                    {"when_any": ["Shopping", "Mystery"], "drop": ["Ingredients"]}
                                ],
                            }
                        }
                    }
                }
            )
        assert specs["recipe"].drop_sections == (
            (frozenset({"shopping"}), frozenset({"ingredients"})),
        )
        assert "Mystery" in caplog.text

    def test_rule_with_no_valid_trigger_is_dropped_entirely(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            specs = resolve_structured_upsert(
                {
                    "librarian": {
                        "structured_upsert": {
                            "recipe": {
                                "sections": ["Shopping"],
                                "drop_sections": [
                                    {"when_any": ["Mystery"], "drop": ["Ingredients"]},
                                    {"when_any": ["Shopping"], "drop": []},
                                    "not-a-dict",
                                ],
                            }
                        }
                    }
                }
            )
        assert specs["recipe"].drop_sections == ()

    def test_non_list_drop_sections_is_ignored(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            specs = resolve_structured_upsert(
                {
                    "librarian": {
                        "structured_upsert": {
                            "recipe": {"sections": ["Shopping"], "drop_sections": "nope"}
                        }
                    }
                }
            )
        assert specs["recipe"].drop_sections == ()


def test_intake_format_is_dropped_not_refused_and_never_lands_on_the_page(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    """athenaeum#3316: the engine's own `intake_format` key is not producer content."""
    declared = FULL_RAW.replace("type: recipe\n", "type: recipe\nintake_format: 1\n", 1)
    out = _upsert(
        _raw(tmp_path, declared, content_reader=content_reader), wiki, content_reader=content_reader
    )
    assert out is not None and out.status == "applied"
    assert "intake_format" not in _page(wiki)[0]
    assert "intake_format" not in (wiki / f"{UID}.md").read_text(encoding="utf-8")


# --- Which record a field-group raw belongs to (athenaeum#4049) -----------------

_DEAL = ["crm_deal_name", "crm_deal_amount", "crm_deal_stage"]
_JOB = ["employer", "job_title", "start_date"]


def _record_page(wiki: Path, **held: str) -> Path:
    lines = "".join(f"{key}: {value}\n" for key, value in held.items())
    path = wiki / f"{UID}.md"
    path.write_text(
        f"---\nuid: {UID}\ntype: person\nname: Dana Reyes\ncreated: '2026-10-01'\n"
        f"updated: '2026-10-01'\n{lines}---\n\n# Dana Reyes\n",
        encoding="utf-8",
    )
    return path


def _record_upsert(
    tmp_path: Path, wiki: Path, content_reader, group: object, raw: dict[str, str],
    *, fields: list[str] = _DEAL, ordered: bool = False,
):
    spec: dict[str, object] = {"set_keys": [k for k in fields]}
    if ordered:
        spec = {
            "set_keys": [k for k in fields if k != "crm_deal_stage"],
            "ordered_keys": {"crm_deal_stage": ["Lead", "Won"]},
        }
    config = {
        "librarian": {
            "structured_upsert": {"person": spec},
            "field_groups": {"person": {"record": group}},
        }
    }
    lines = "".join(f"{key}: {value}\n" for key, value in raw.items())
    source = _raw(
        tmp_path,
        f"---\nuid: {UID}\ntype: person\nname: Dana Reyes\n{lines}---\n",
        content_reader=content_reader,
    )
    outcome = tier0_structured_upsert(
        source,
        wiki_index(wiki, reader=content_reader),
        _store_of(wiki),
        ["person"],
        config=config,
    )
    assert source.path.exists()
    return outcome


_HELD_DEAL = {
    "crm_deal_name": "Acme Renewal",
    "crm_deal_amount": "'5000'",
    "crm_deal_stage": "Negotiation",
}
_BY_NAME = {"fields": _DEAL, "identity": ["crm_deal_name"]}
_BY_NAME_AND_AMOUNT = {"fields": _DEAL, "identity": ["crm_deal_name", "crm_deal_amount"]}


def _refused_and_untouched(outcome, page: Path, before: str) -> set[str]:
    assert outcome.status == "refused"
    assert page.read_text(encoding="utf-8") == before
    return {m.field for m in outcome.field_group_misfits}


@pytest.mark.parametrize("group", [_BY_NAME, _BY_NAME_AND_AMOUNT], ids=["one", "two"])
def test_another_deal_sharing_a_stage_is_a_misfit(
    tmp_path: Path, wiki: Path, content_reader, group: dict
) -> None:
    page = _record_page(wiki, **_HELD_DEAL)
    before = page.read_text(encoding="utf-8")
    outcome = _record_upsert(
        tmp_path, wiki, content_reader, group,
        {**_HELD_DEAL, "crm_deal_name": "Beta Pilot", "crm_deal_amount": "'900'"},
    )
    assert _refused_and_untouched(outcome, page, before) == {
        "crm_deal_name",
        "crm_deal_amount",
    }


@pytest.mark.parametrize("group", [_BY_NAME, _BY_NAME_AND_AMOUNT], ids=["one", "two"])
def test_an_update_with_the_same_identity_applies(
    tmp_path: Path, wiki: Path, content_reader, group: dict
) -> None:
    _record_page(wiki, **_HELD_DEAL)
    outcome = _record_upsert(
        tmp_path, wiki, content_reader, group,
        {"crm_deal_name": "Acme Renewal", "crm_deal_amount": "'5000'", "crm_deal_stage": "Won"},
    )
    assert outcome.status == "applied"
    assert outcome.field_group_misfits == ()
    assert _page(wiki)[0]["crm_deal_stage"] == "Won"


def test_one_of_two_identity_fields_differing_is_a_misfit(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    page = _record_page(wiki, **_HELD_DEAL)
    before = page.read_text(encoding="utf-8")
    outcome = _record_upsert(
        tmp_path, wiki, content_reader, _BY_NAME_AND_AMOUNT,
        {"crm_deal_name": "Acme Renewal", "crm_deal_amount": "'7000'"},
    )
    assert _refused_and_untouched(outcome, page, before) == {"crm_deal_amount"}


def test_a_renamed_deal_is_a_misfit(tmp_path: Path, wiki: Path, content_reader) -> None:
    page = _record_page(wiki, **_HELD_DEAL)
    before = page.read_text(encoding="utf-8")
    outcome = _record_upsert(
        tmp_path, wiki, content_reader, _BY_NAME, {**_HELD_DEAL, "crm_deal_name": "Acme 2027"}
    )
    assert _refused_and_untouched(outcome, page, before) == {"crm_deal_name"}


@pytest.mark.parametrize(
    "identity, held, raw",
    [
        (["crm_deal_name"], _HELD_DEAL, {"crm_deal_stage": "Won"}),
        (["crm_deal_name"], {"crm_deal_stage": "Lead"}, {**_HELD_DEAL}),
        (["crm_deal_id"], _HELD_DEAL, {**_HELD_DEAL, "crm_deal_stage": "Won"}),
        ([], _HELD_DEAL, {**_HELD_DEAL, "crm_deal_stage": "Won"}),
        (7, _HELD_DEAL, {**_HELD_DEAL, "crm_deal_stage": "Won"}),
    ],
    ids=["missing-on-raw", "missing-on-page", "not-in-group", "empty", "not-a-list"],
)
def test_an_unconfirmed_identity_never_overwrites(
    tmp_path: Path, wiki: Path, content_reader, identity: object, held: dict, raw: dict
) -> None:
    page = _record_page(wiki, **held)
    before = page.read_text(encoding="utf-8")
    group = {"fields": _DEAL, "identity": identity}
    outcome = _record_upsert(tmp_path, wiki, content_reader, group, raw)
    assert _refused_and_untouched(outcome, page, before)


def test_an_unconfirmed_raw_does_not_fill_a_held_record(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    page = _record_page(wiki, crm_deal_name="Acme Renewal")
    before = page.read_text(encoding="utf-8")
    outcome = _record_upsert(
        tmp_path, wiki, content_reader, _BY_NAME, {"crm_deal_amount": "'900'"}
    )
    assert _refused_and_untouched(outcome, page, before) == {"crm_deal_amount"}


def test_an_unconfirmed_raw_does_not_advance_a_ranked_field(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    page = _record_page(wiki, crm_deal_name="Acme Renewal", crm_deal_stage="Lead")
    before = page.read_text(encoding="utf-8")
    outcome = _record_upsert(
        tmp_path, wiki, content_reader, _BY_NAME, {"crm_deal_stage": "Won"}, ordered=True
    )
    assert _refused_and_untouched(outcome, page, before) == {"crm_deal_stage"}


def test_a_group_the_page_holds_nothing_of_takes_the_first_record(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    _record_page(wiki)
    outcome = _record_upsert(
        tmp_path, wiki, content_reader, _BY_NAME, {"crm_deal_amount": "'900'"}
    )
    assert outcome.status == "applied"
    assert _page(wiki)[0]["crm_deal_amount"] == "900"


def test_a_second_job_with_the_same_title_is_a_misfit(
    tmp_path: Path, wiki: Path, content_reader
) -> None:
    page = _record_page(wiki, employer="Northwind", job_title="Director", start_date="'2020-01'")
    before = page.read_text(encoding="utf-8")
    outcome = _record_upsert(
        tmp_path, wiki, content_reader, {"fields": _JOB, "identity": ["employer", "job_title"]},
        {"employer": "Contoso", "job_title": "Director", "start_date": "'2024-05'"},
        fields=_JOB,
    )
    assert _refused_and_untouched(outcome, page, before) == {"employer", "start_date"}


def test_a_group_without_identity_keeps_the_old_rule_and_is_named_once(
    tmp_path: Path, wiki: Path, content_reader, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import athenaeum.page_settings

    monkeypatch.setattr(athenaeum.page_settings, "_FIELD_GROUP_WARNED", set())
    _record_page(wiki, **_HELD_DEAL)
    other = {"crm_deal_name": "Beta Pilot", "crm_deal_amount": "'900'",
             "crm_deal_stage": "Negotiation"}
    with caplog.at_level(logging.WARNING):
        first = _record_upsert(tmp_path, wiki, content_reader, _DEAL, other)
        _record_upsert(tmp_path, wiki, content_reader, _DEAL, other)
    assert first.status == "applied"
    # The fault of athenaeum#4049, kept for a group that declares no identity.
    assert _page(wiki)[0]["crm_deal_name"] == "Beta Pilot"
    named = [r.getMessage() for r in caplog.records if "no identity field" in r.getMessage()]
    assert len(named) == 1
    assert "librarian.field_groups.person.record" in named[0]
    assert "identity: [<field>]" in named[0]


# --- Identity mistakes and spellings (athenaeum#4049) ---------------------------


@pytest.fixture
def warnings_again(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    import athenaeum.page_settings

    monkeypatch.setattr(athenaeum.page_settings, "_FIELD_GROUP_WARNED", set())
    caplog.set_level(logging.WARNING)
    return caplog


def _identities(group: object) -> dict:
    from athenaeum.page_settings import _field_group_identities

    return _field_group_identities({"librarian": {"field_groups": {"person": {"deal": group}}}})


@pytest.mark.parametrize("identity", [["crm_deal_name", 7], ["crm_deal_name", True], [""], [], 7])
def test_an_unusable_identity_entry_makes_the_identity_unusable(
    warnings_again, identity: object
) -> None:
    assert _identities({"fields": _DEAL, "identity": identity}) == {"person": {"deal": ()}}
    assert "must be a field name or a list of them" in warnings_again.text


def test_a_bare_string_identity_is_one_field(warnings_again) -> None:
    found = _identities({"fields": _DEAL, "identity": " crm_deal_name "})
    assert found == {"person": {"deal": ("crm_deal_name",)}}
    assert warnings_again.text == ""


@pytest.mark.parametrize("group", [{"feilds": _DEAL}, {"identity": ["crm_deal_name"]}, []])
def test_a_group_with_no_fields_says_it_is_not_protected(warnings_again, group: object) -> None:
    assert _identities(group) == {}
    assert "NOT protected" in warnings_again.text


@pytest.mark.parametrize("second", [None, {"deal": _BY_NAME}])
def test_two_spellings_of_a_page_type_are_read_as_one_entry(second: object) -> None:
    from athenaeum.page_settings import _field_group_identities

    groups = {"person": {"deal": _BY_NAME_AND_AMOUNT}, " person ": second}
    config = {"librarian": {"field_groups": groups}}
    wanted = ("crm_deal_name",) if second else ("crm_deal_name", "crm_deal_amount")
    assert _field_group_identities(config) == {"person": {"deal": wanted}}


def _judged(identity: list[str], held: dict, raw: dict) -> list[str]:
    spec = resolve_structured_upsert(FIELD_GROUP_CONFIG)["person"]
    found = _detect_field_group_misfits(
        {"deal": tuple(_DEAL)}, spec, "person", held, raw, {"deal": tuple(identity)}
    )
    return sorted({m.field for m in found})


@pytest.mark.parametrize(
    ("held", "given", "same"),
    [
        ("Acme", " Acme ", True),
        ("Caf\u00e9", "Cafe\u0301", True),
        ("Acme", "acme", False),
        ("Acme Two", "Acme  Two", False),
        ("7", 7, False),
        ("  ", "  ", False),
        ("\ufb01le", "file", False),
    ],
)
def test_what_counts_as_the_same_identity(held: object, given: object, same: bool) -> None:
    page = {"crm_deal_name": held, "crm_deal_stage": "Open"}
    raw = {"crm_deal_name": given, "crm_deal_stage": "Won"}
    assert ("crm_deal_stage" not in _judged(["crm_deal_name"], page, raw)) is same


def test_an_identity_missing_from_both_sides_confirms_nothing() -> None:
    held = {"crm_deal_stage": "Open"}
    assert _judged(["crm_deal_name"], held, {"crm_deal_stage": "Won"}) == ["crm_deal_stage"]


@pytest.mark.parametrize("side", ["page", "raw"])
def test_an_identity_field_outside_the_group_confirms_nothing(side: str) -> None:
    page = {"crm_deal_stage": "Open"}
    raw = {"crm_deal_stage": "Won"}
    (page if side == "page" else raw)["employer"] = "Acme"
    assert _judged(["employer"], page, raw) == ["crm_deal_stage"]


def test_an_identity_kept_from_the_page_is_named(
    tmp_path: Path, wiki: Path, content_reader, warnings_again
) -> None:
    group = {"fields": _DEAL, "identity": ["crm_deal_name"]}
    config = {
        "librarian": {
            "structured_upsert": {
                "person": {
                    "sections": [],
                    "set_keys": ["crm_deal_amount", "crm_deal_stage"],
                    "keep_keys": ["crm_deal_name"],
                }
            },
            "field_groups": {"person": {"deal": group}},
        }
    }
    (wiki / f"{PERSON_UID}.md").write_text(PERSON_PAGE, encoding="utf-8")
    raw = _raw(tmp_path, _second_deal_raw(), content_reader=content_reader)
    tier0_structured_upsert(
        raw,
        wiki_index(wiki, reader=content_reader),
        _store_of(wiki),
        PERSON_TYPES,
        config=config,
    )
    assert "listed under keep_keys" in warnings_again.text


def test_an_identity_outside_the_group_is_not_confirmed_even_when_both_sides_agree(
    warnings_again,
) -> None:
    held = {"employer": "Acme", "crm_deal_stage": "Open"}
    given = {"employer": "Acme", "crm_deal_stage": "Won"}
    assert _judged(["employer"], held, given) == ["crm_deal_stage"]


def test_an_identity_outside_the_group_is_named(warnings_again) -> None:
    _identities({"fields": _DEAL, "identity": ["employer"]})
    assert "are not in the group's fields" in warnings_again.text


def test_a_field_entry_that_is_not_a_name_is_named(warnings_again) -> None:
    config = {"librarian": {"field_groups": {"person": {"deal": ["crm_deal_name", 7]}}}}
    assert resolve_page_type_field_groups(config) == {"person": {"deal": ("crm_deal_name",)}}
    assert "are not field names" in warnings_again.text.replace("that are not", "are not")
