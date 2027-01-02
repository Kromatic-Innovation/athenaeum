# SPDX-License-Identifier: Apache-2.0
"""Memory pages with the text of a file a page rule picks (athenaeum#4524).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import cli, storage
from athenaeum.doctor import check_memory_pages_of_picked_files
from athenaeum.memory_passes import PickedPages, memory_pages_with_picked_files
from athenaeum.storage.loading import load_config
from athenaeum.storage.markers import pointer_text
from tests.privacy_support import Model, compile_store, note, opened, seed
from tests.test_page_rules import LABEL_RULE, TYPE_RULE, config

PICKED = "The zzquince orchard key is under the third blue stone."
PLAIN = "Larkspur Press ships its catalogue on Fridays."
PAGE = "wiki/auto-orchard.md"


def memory(body: str, *, label: str = "", name: str = "orchard_key", session: str = "s1") -> str:
    head = f"name: {name}\ntype: reference\noriginSessionId: {session}\n"
    if label:
        head += f"access: {label}\n"
    return f"---\n{head}---\n\n{body}\n"


def put(root: Path, filename: str, text: str) -> Path:
    path = root / "raw" / "auto-memory" / "scope-a" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def written(
    root: Path,
    members: list[tuple[str, str]],
    *,
    name: str = "auto-orchard.md",
    **meta: Any,
) -> None:
    """A memory page as the compile writes one, with a section for each of *members*."""
    head = {"name": "orchard", "type": "auto-memory", "origin_scopes": ["scope-a"]}
    body = "\n\n".join(f"## From `scope-a/{each}`\n\n{text}" for each, text in members)
    page = f"---\n{yaml.safe_dump({**head, **meta})}---\n{body}\n"
    (root / "wiki" / name).write_text(page, encoding="utf-8")


def found(root: Path) -> PickedPages:
    with opened(root) as store:
        return memory_pages_with_picked_files(store, load_config(root))


def add_rule(root: Path, *rules: dict[str, Any]) -> None:
    text = yaml.safe_dump(config(*(rules or (LABEL_RULE,))))
    (root / "athenaeum.yaml").write_text(text, encoding="utf-8")


@pytest.fixture()
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return path


@pytest.fixture()
def root(tmp_path: Path, cache: Path) -> Path:
    root = seed(tmp_path / "k", config(LABEL_RULE), pages={})
    (root / "raw" / "auto-memory" / "scope-a").mkdir(parents=True)
    return root


# -- a page the compile wrote before the rule ---------------------------------------------


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_page_compiled_before_the_rule_is_listed_after_its_file_is_retired(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", config(), pages={})
    raw = put(root, "reference_orchard_key.md", memory(PICKED, label="personal"))
    note(root, 0, "Larkspur Press opened a second shop.\n")
    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    (page,) = (root / "wiki").glob("auto-*.md")
    assert PICKED in page.read_text(encoding="utf-8") and not raw.exists()
    add_rule(root)
    assert found(root) == PickedPages(listed=[f"wiki/{page.name}"])
    shutil.rmtree(cache / "undo")
    assert found(root) == PickedPages(unknown=[f"wiki/{page.name}"])


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_page_compiled_before_the_rule_is_listed_while_its_file_waits(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    monkeypatch.setattr("athenaeum.librarian.run_retire", lambda *a, **k: None)
    root = seed(tmp_path / "k", config(), pages={})
    raw = put(root, "reference_orchard_key.md", memory(PICKED, label="personal"))
    note(root, 0, "Larkspur Press opened a second shop.\n")
    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    (page,) = (root / "wiki").glob("auto-*.md")
    assert raw.exists()
    add_rule(root)
    assert found(root) == PickedPages(listed=[f"wiki/{page.name}"])


@pytest.mark.parametrize("retire", [True, False], ids=["retired", "waiting"])
def test_a_compiled_page_of_a_file_no_rule_picks_is_not_listed(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, retire: bool
) -> None:
    if not retire:
        monkeypatch.setattr("athenaeum.librarian.run_retire", lambda *a, **k: None)
    root = seed(tmp_path / "k", config(), pages={})
    text = f"{PLAIN}\n\nWrite to orders@example.com or call 555 0100.\n\n## Hours\n\n- Fridays"
    raw = put(root, "reference_catalogue.md", memory(text, name="catalogue"))
    assert compile_store(root, Model({}), monkeypatch) == 0
    assert list((root / "wiki").glob("auto-*.md")) and raw.exists() is not retire
    add_rule(root)
    assert found(root) == PickedPages()


# -- which pages --------------------------------------------------------------------------


def test_a_page_without_a_picked_file_is_not_listed(root: Path) -> None:
    put(root, "reference_orchard_key.md", memory(PICKED, label="personal"))
    put(root, "reference_catalogue.md", memory(PLAIN, name="catalogue", session="s2"))
    written(root, [("reference_orchard_key.md", PICKED)])
    written(root, [("reference_catalogue.md", PLAIN)], name="auto-catalogue.md")
    assert found(root) == PickedPages(listed=[PAGE])


def test_a_picked_file_that_was_edited_is_listed(root: Path) -> None:
    put(root, "reference_orchard_key.md", memory("Now it says this.", label="personal"))
    written(root, [("reference_orchard_key.md", PICKED)])
    assert found(root) == PickedPages(listed=[PAGE])


def test_a_file_changed_since_and_not_picked_now_cannot_be_told(root: Path) -> None:
    put(root, "reference_orchard_key.md", memory("Now it says this."))
    written(root, [("reference_orchard_key.md", PICKED)])
    assert found(root) == PickedPages(unknown=[PAGE])


def test_a_file_that_is_gone_with_no_copy_cannot_be_told(root: Path) -> None:
    written(root, [("reference_orchard_key.md", PICKED)])
    assert found(root) == PickedPages(unknown=[PAGE])


def test_a_gone_file_of_a_picked_kind_is_listed(root: Path) -> None:
    add_rule(root, {**TYPE_RULE, "select": {"page_type": "reference"}})
    written(root, [("reference_orchard_key.md", PICKED)])
    assert found(root) == PickedPages(listed=[PAGE])


def test_a_picked_file_without_a_section_of_its_own_is_listed(root: Path) -> None:
    put(root, "reference_catalogue.md", memory(PLAIN, name="catalogue", session="s2"))
    put(root, "reference_copy.md", memory(PLAIN, label="personal", name="copy"))
    written(root, [("reference_catalogue.md", PLAIN)], aliases=["catalogue", "copy"])
    assert found(root) == PickedPages(listed=[PAGE])


def test_a_name_on_the_page_that_no_file_has_cannot_be_told(root: Path) -> None:
    put(root, "reference_catalogue.md", memory(PLAIN, name="catalogue"))
    written(root, [("reference_catalogue.md", PLAIN)], aliases=["catalogue", "gone one"])
    assert found(root) == PickedPages(unknown=[PAGE])


def test_a_value_the_page_keeps_as_a_pointer_is_not_a_change(root: Path) -> None:
    put(root, "reference_catalogue.md", memory("Call 555 0100 on Fridays.", name="catalogue"))
    said = f"Call {pointer_text('phone', 'a' * 32)} on Fridays."
    written(root, [("reference_catalogue.md", said)])
    assert found(root) == PickedPages()


# -- without a rule -----------------------------------------------------------------------


def test_a_store_without_a_page_rule_reads_no_file(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_rule(root)
    put(root, "reference_orchard_key.md", memory(PICKED, label="personal"))
    written(root, [("reference_orchard_key.md", PICKED)])

    def refused(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"a file was looked for: {args}")

    cfg = config()
    with opened(root, cfg) as store:
        # Every read of the search goes through one of these.
        with monkeypatch.context() as patched:
            patched.setattr(storage, "dir_view", refused)
            patched.setattr(storage, "undo_copies_below", refused)
            assert memory_pages_with_picked_files(store, cfg) == PickedPages()
        # The same reads are refused with a rule, so the refusal would have seen them.
        with monkeypatch.context() as patched:
            patched.setattr(storage, "dir_view", refused)
            with pytest.raises(AssertionError, match="a file was looked for"):
                memory_pages_with_picked_files(store, config(LABEL_RULE))


# -- the two places that show it ----------------------------------------------------------


def test_doctor_counts_and_names_the_pages(root: Path) -> None:
    put(root, "reference_orchard_key.md", memory(PICKED, label="personal"))
    written(root, [("reference_orchard_key.md", PICKED)])
    written(root, [("reference_gone.md", PLAIN)], name="auto-gone.md")
    with opened(root) as store:
        row = check_memory_pages_of_picked_files(store, load_config(root))
    assert row.status == "warn"
    assert "1 memory page(s) have a file that a privacy rule picks" in row.detail
    assert f"their sources: {PAGE};" in row.detail
    assert row.detail.endswith("whether a rule picks it: wiki/auto-gone.md")


def test_doctor_runs_the_check(
    root: Path, capsys: pytest.CaptureFixture[str], cron_host: None
) -> None:
    put(root, "reference_orchard_key.md", memory(PICKED, label="personal"))
    written(root, [("reference_orchard_key.md", PICKED)])
    cli.main(["doctor", "--path", str(root)])
    out = capsys.readouterr().out
    assert "memory_pages_of_picked_files" in out and PAGE in out


def test_the_dry_run_counts_and_names_the_pages(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    put(root, "reference_orchard_key.md", memory(PICKED, label="personal"))
    written(root, [("reference_orchard_key.md", PICKED)])
    assert cli.main(["storage", "move-private", "--path", str(root)]) == 0
    said = capsys.readouterr().out
    assert "1 memory page(s) have a file that a privacy rule picks" in said
    assert f"  {PAGE}\n" in said
    assert cli.main(["storage", "move-private", "--path", str(root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["memory_pages"] == {"listed": [PAGE], "unknown": []}
    assert (root / PAGE).is_file()


def test_the_guide_names_the_command() -> None:
    guide = Path(__file__).parents[1] / "docs" / "guides" / "privacy-rules.md"
    section = guide.read_text(encoding="utf-8").split("### Memory files")[1].split("\n## ")[0]
    assert "athenaeum storage move-private" in section
