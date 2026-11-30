# SPDX-License-Identifier: Apache-2.0
"""Declared external intake roots (athenaeum#3506).

``raw/auto-memory/<scope>`` may be a symlink to a folder outside the knowledge
directory. The store reads through it only when ``storage.intake_roots`` lists the
folder (device and inode decide, not the path text), and never writes through it.
The first run records the links it finds, once; after that an unlisted link is
refused and reported.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import _cmd_run, doctor
from athenaeum.config import (
    StorageConfigError,
    resolve_extra_intake_roots,
    resolve_storage_intake_roots,
    write_storage_intake_roots,
)
from athenaeum.storage import intake_roots, local
from athenaeum.storage.backend import BackendKeyError, Key
from athenaeum.storage.backends.files import KNOWLEDGE_ROOT_LAYOUT, FilesBackend
from athenaeum.storage.facade import StorageFacade, open_store
from athenaeum.storage.intake_roots import IntakeRoot
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME, Ref
from tests.storage.facade_support import (  # noqa: F401
    RecordingAuthorizer,
    _store_locations,
    as_owner,
)

NOTE = Key("raw", "auto-memory/proj/note.md")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    (root / "raw" / "auto-memory").mkdir(parents=True)
    (root / "wiki").mkdir()
    return root


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A folder outside the knowledge directory, linked as the scope ``proj``."""
    outside = tmp_path / "outside" / "memory"
    outside.mkdir(parents=True)
    (outside / "note.md").write_bytes(b"remembered")
    return outside


@pytest.fixture
def linked(root: Path, outside: Path) -> Path:
    (root / "raw" / "auto-memory" / "proj").symlink_to(outside, target_is_directory=True)
    return outside


def _backend(root: Path, *declared: Path) -> FilesBackend:
    return FilesBackend(root, KNOWLEDGE_ROOT_LAYOUT, read_only_roots=[str(p) for p in declared])


def _config(*pairs: tuple[str, Path]) -> dict[str, Any]:
    return {
        "recall": {"extra_intake_roots": ["raw/auto-memory"]},
        "storage": {
            "history": "none",
            "intake_roots": [{"link": link, "target": str(target)} for link, target in pairs],
        },
    }


#: A configuration whose first run has not recorded anything yet.
NEVER_RECORDED: dict[str, Any] = {
    "recall": {"extra_intake_roots": ["raw/auto-memory"]},
    "storage": {"history": "none"},
}


def _store(tmp_path: Path, root: Path, config: dict[str, Any], **kw: Any) -> StorageFacade:
    return open_store(config, root, cache_dir=tmp_path / "cache", **kw)


# -- the files backend: a declared root is read ---------------------------------------------


def test_a_key_under_a_declared_linked_scope_reads_stats_and_lists(
    root: Path, linked: Path
) -> None:
    backend = _backend(root, linked)
    assert backend.read(NOTE) == b"remembered"
    assert b"".join(backend.read_stream(NOTE)) == b"remembered"
    meta = backend.stat(NOTE)
    assert meta is not None and meta.size == len(b"remembered")
    page = backend.list("raw")
    assert [m.key for m in page.items] == [NOTE]
    assert page.skipped == ()


def test_an_undeclared_link_is_refused_and_the_same_tree_reads_once_declared(
    root: Path, linked: Path
) -> None:
    """The refusal names the key and says what is missing; declaring the target fixes it."""
    undeclared = _backend(root)
    for call in (undeclared.read, undeclared.stat, lambda k: b"".join(undeclared.read_stream(k))):
        with pytest.raises(BackendKeyError) as refused:
            call(NOTE)
        assert "raw:auto-memory/proj/note.md" in str(refused.value)
        assert "not a declared intake root" in str(refused.value)
    page = undeclared.list("raw")
    assert page.items == ()
    assert page.skipped == ("auto-memory/proj",)
    # the counter-example: the very same tree, with the target declared
    assert _backend(root, linked).read(NOTE) == b"remembered"


def test_declaring_another_folder_does_not_open_this_link(
    root: Path, linked: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    backend = _backend(root, other)
    with pytest.raises(BackendKeyError, match="not a declared intake root"):
        backend.read(NOTE)
    assert backend.list("raw").skipped == ("auto-memory/proj",)


def test_a_link_is_judged_by_where_it_leads_now_not_by_its_place(
    root: Path, linked: Path, tmp_path: Path
) -> None:
    """Retargeting a declared link to another folder closes it: identity, not position."""
    backend = _backend(root, linked)
    assert backend.read(NOTE) == b"remembered"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "note.md").write_bytes(b"secret")
    link = root / "raw" / "auto-memory" / "proj"
    link.unlink()
    link.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(BackendKeyError, match="not a declared intake root"):
        backend.read(NOTE)


def test_a_symlink_inside_a_declared_root_to_a_third_folder_is_refused(
    root: Path, linked: Path, tmp_path: Path
) -> None:
    third = tmp_path / "third"
    third.mkdir()
    (third / "deep.md").write_bytes(b"third")
    (linked / "more").symlink_to(third, target_is_directory=True)
    deep = Key("raw", "auto-memory/proj/more/deep.md")
    backend = _backend(root, linked)
    with pytest.raises(BackendKeyError, match="not a declared intake root"):
        backend.read(deep)
    page = backend.list("raw")
    assert [m.key for m in page.items] == [NOTE]
    assert page.skipped == ("auto-memory/proj/more",)
    # counter-example: the third folder is declared too
    assert _backend(root, linked, third).read(deep) == b"third"


def test_a_symlinked_file_is_never_followed_into_a_declared_root(root: Path, linked: Path) -> None:
    (root / "raw" / "auto-memory" / "direct.md").symlink_to(linked / "note.md")
    backend = _backend(root, linked)
    with pytest.raises(BackendKeyError, match="outside the location"):
        backend.read(Key("raw", "auto-memory/direct.md"))
    assert "auto-memory/direct.md" in backend.list("raw").skipped


def test_the_intake_root_itself_may_be_the_declared_link(root: Path, tmp_path: Path) -> None:
    """``raw/auto-memory`` is a symlink: its scopes are read through it."""
    (root / "raw" / "auto-memory").rmdir()
    memory = tmp_path / "all-memory"
    (memory / "proj").mkdir(parents=True)
    (memory / "proj" / "note.md").write_bytes(b"remembered")
    (root / "raw" / "auto-memory").symlink_to(memory, target_is_directory=True)
    assert _backend(root, memory).read(NOTE) == b"remembered"
    with pytest.raises(BackendKeyError, match="not a declared intake root"):
        _backend(root).read(NOTE)


# -- the files backend: a declared root is never written ------------------------------------


def test_every_write_addressed_under_a_declared_root_is_refused(root: Path, linked: Path) -> None:
    backend = _backend(root, linked)
    inside = Key("raw", "auto-memory/_unscoped/local.md")
    backend.put(inside, b"local")
    new = Key("raw", "auto-memory/proj/new.md")
    writes = {
        "put": lambda: backend.put(new, b"x"),
        "put over": lambda: backend.put(NOTE, b"x"),
        "append": lambda: backend.append(NOTE, b"x"),
        "append new": lambda: backend.append(new, b"x"),
        "delete": lambda: backend.delete(NOTE),
        "move out": lambda: backend.move(NOTE, Key("raw", "auto-memory/_unscoped/stolen.md")),
        "move in": lambda: backend.move(inside, new),
        "ensure_dir": lambda: backend.ensure_dir(Key("raw", "auto-memory/proj/sub")),
        "remove_empty_dir": lambda: backend.remove_empty_dir(Key("raw", "auto-memory/proj/sub")),
    }
    (linked / "sub").mkdir()
    before = sorted(p.name for p in linked.iterdir())
    for name, write in writes.items():
        with pytest.raises(BackendKeyError, match="read-only intake root") as refused:
            write()
        assert "raw:auto-memory/proj" in str(refused.value), name
    assert sorted(p.name for p in linked.iterdir()) == before
    assert (linked / "note.md").read_bytes() == b"remembered"
    assert backend.read(inside) == b"local"
    assert backend.read(NOTE) == b"remembered"  # still read


def test_a_write_under_an_undeclared_link_is_refused_as_undeclared(
    root: Path, linked: Path
) -> None:
    with pytest.raises(BackendKeyError, match="not a declared intake root"):
        _backend(root).put(NOTE, b"x")
    assert (linked / "note.md").read_bytes() == b"remembered"


# -- the facade -----------------------------------------------------------------------------


@pytest.mark.usefixtures("as_owner")
def test_the_facade_reads_a_declared_scope_with_the_usual_authorization(
    tmp_path: Path, root: Path, linked: Path
) -> None:
    authorizer = RecordingAuthorizer()
    store = _store(tmp_path, root, _config(("raw/auto-memory/proj", linked)), authorizer=authorizer)
    assert store.raw.read("auto-memory/proj/note.md") == b"remembered"
    assert [(op, location) for _caller, op, location in authorizer.asked] == [
        ("read", DEFAULT_ADAPTER_NAME)
    ]
    assert [item.meta.key for item in store.list("raw")] == [NOTE]
    with pytest.raises(BackendKeyError, match="read-only intake root"):
        store.raw.put("auto-memory/proj/new.md", b"x")
    assert not (linked / "new.md").exists()


@pytest.mark.usefixtures("as_owner")
def test_a_denied_caller_does_not_read_a_declared_scope(
    tmp_path: Path, root: Path, linked: Path
) -> None:
    store = _store(
        tmp_path,
        root,
        _config(("raw/auto-memory/proj", linked)),
        authorizer=RecordingAuthorizer(deny_all=True),
    )
    with pytest.raises(PermissionError):
        store.raw.read("auto-memory/proj/note.md")


@pytest.mark.usefixtures("as_owner")
@pytest.mark.parametrize(
    "config",
    [None, NEVER_RECORDED, _config()],
    ids=["no config", "never recorded", "recorded, empty"],
)
def test_the_facade_trusts_nothing_that_is_not_listed(
    tmp_path: Path, root: Path, linked: Path, config: dict[str, Any] | None
) -> None:
    store = _store(tmp_path, root, config)
    with pytest.raises(BackendKeyError, match="not a declared intake root"):
        store.raw.read("auto-memory/proj/note.md")
    assert store.list("raw") == []


@pytest.mark.usefixtures("as_owner")
def test_a_path_under_a_declared_root_maps_to_its_raw_name(
    tmp_path: Path, root: Path, linked: Path
) -> None:
    store = _store(tmp_path, root, _config(("raw/auto-memory/proj", linked)))
    want = Ref("raw", "auto-memory/proj/note.md", None, DEFAULT_ADAPTER_NAME)
    assert store.ref_for_path(root / "raw" / "auto-memory" / "proj" / "note.md") == want
    assert store.ref_for_path(linked / "note.md") == want
    assert store.read(want) == b"remembered"
    with pytest.raises(ValueError, match="under no registered location root"):
        store.ref_for_path(linked.parent / "sibling" / "note.md")
    with pytest.raises(ValueError):
        store.ref_for_path(linked)


@pytest.mark.usefixtures("as_owner")
def test_an_undeclared_outside_path_maps_to_nothing(
    tmp_path: Path, root: Path, linked: Path
) -> None:
    store = _store(tmp_path, root, _config())
    with pytest.raises(ValueError, match="under no registered location root"):
        store.ref_for_path(linked / "note.md")


@pytest.mark.usefixtures("as_owner")
def test_the_paths_of_a_symlinked_intake_root_are_classified_and_readable(
    tmp_path: Path, root: Path
) -> None:
    """``resolve_extra_intake_roots`` resolves the link: its paths name the outside folder."""
    (root / "raw" / "auto-memory").rmdir()
    memory = tmp_path / "all-memory"
    (memory / "proj").mkdir(parents=True)
    (memory / "proj" / "note.md").write_bytes(b"remembered")
    (root / "raw" / "auto-memory").symlink_to(memory, target_is_directory=True)
    config = _config(("raw/auto-memory", memory))
    store = _store(tmp_path, root, config)
    (intake_root,) = resolve_extra_intake_roots(root, config)
    assert not str(intake_root).startswith(str(root))  # it is the resolved, outside path
    files = sorted(intake_root.glob("*/*.md"))
    assert [p.name for p in files] == ["note.md"]
    ref = store.ref_for_path(files[0])
    assert ref == Ref("raw", "auto-memory/proj/note.md", None, DEFAULT_ADAPTER_NAME)
    assert store.read(ref) == b"remembered"


@pytest.mark.usefixtures("as_owner")
def test_a_git_backed_knowledge_directory_reads_a_declared_scope_too(
    tmp_path: Path, root: Path, linked: Path
) -> None:
    config = _config(("raw/auto-memory/proj", linked))
    config["storage"]["history"] = "git"
    store = _store(tmp_path, root, config, create=True)
    assert store.has_history(DEFAULT_ADAPTER_NAME)
    assert store.raw.read("auto-memory/proj/note.md") == b"remembered"
    with pytest.raises(BackendKeyError, match="read-only intake root"):
        store.raw.append("auto-memory/proj/note.md", b"x")
    assert (linked / "note.md").read_bytes() == b"remembered"


@pytest.mark.usefixtures("as_owner")
@pytest.mark.parametrize("where", ["inside the wiki", "the knowledge directory", "above it"])
def test_a_declared_target_that_is_or_holds_store_content_is_not_used(
    tmp_path: Path, root: Path, where: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A link under raw/ must not become a second door to pages or to the whole store."""
    (root / "wiki" / "people").mkdir()
    (root / "wiki" / "people" / "ada.md").write_bytes(b"page")
    target = {
        "inside the wiki": root / "wiki" / "people",
        "the knowledge directory": root,
        "above it": tmp_path,
    }[where]
    (root / "raw" / "auto-memory" / "proj").symlink_to(target, target_is_directory=True)
    config = _config(("raw/auto-memory/proj", target))
    intake_roots._WARNED.clear()
    with caplog.at_level(logging.WARNING):
        store = _store(tmp_path, root, config)
    assert "is not used" in caplog.text
    assert intake_roots.usable(config, root) == []
    with pytest.raises(BackendKeyError, match="not a declared intake root"):
        store.raw.read("auto-memory/proj/ada.md")
    assert store.list("raw") == []


def test_the_home_directory_the_filesystem_root_and_the_cache_are_never_used(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    cache = tmp_path / "cache"
    (cache / "sub").mkdir(parents=True)
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    for target in (home, Path("/"), cache, cache / "sub"):
        assert intake_roots.usable(_config(("raw/auto-memory/proj", target)), root) == []
    (home / "memory").mkdir()
    assert intake_roots.usable(_config(("raw/auto-memory/proj", home / "memory")), root) == [
        IntakeRoot("raw/auto-memory/proj", str(home / "memory"))
    ]


# -- configuration --------------------------------------------------------------------------


def test_the_setting_is_absent_until_recorded_and_an_empty_list_is_a_list() -> None:
    assert resolve_storage_intake_roots(None) is None
    assert resolve_storage_intake_roots({"storage": {"history": "git"}}) is None
    assert resolve_storage_intake_roots({"storage": {"intake_roots": []}}) == []
    assert resolve_storage_intake_roots({"storage": {"intake_roots": None}}) == []
    assert resolve_storage_intake_roots(
        {"storage": {"intake_roots": [{"link": "raw/auto-memory/p", "target": "/m/./p"}]}}
    ) == [("raw/auto-memory/p", "/m/p")]


@pytest.mark.parametrize(
    "value",
    [
        "raw/auto-memory/p",
        ["/outside"],
        [{"link": "raw/auto-memory/p"}],
        [{"link": "wiki/p", "target": "/m"}],
        [{"link": "raw", "target": "/m"}],
        [{"link": "raw/../wiki", "target": "/m"}],
        [{"link": "/abs/raw/p", "target": "/m"}],
        [{"link": "raw/auto-memory/p", "target": "relative/m"}],
    ],
)
def test_a_malformed_setting_is_an_error_not_a_guess(value: Any) -> None:
    with pytest.raises(StorageConfigError):
        resolve_storage_intake_roots({"storage": {"intake_roots": value}})


def test_recording_into_a_missing_configuration_creates_only_the_storage_block(
    root: Path,
) -> None:
    assert write_storage_intake_roots(root, [("raw/auto-memory/p", "/m/p")]) is True
    loaded = yaml.safe_load((root / "athenaeum.yaml").read_text())
    assert loaded == {
        "storage": {"intake_roots": [{"link": "raw/auto-memory/p", "target": "/m/p"}]}
    }


@pytest.mark.parametrize("indent", ["  ", "    "])
def test_recording_inserts_under_storage_and_leaves_every_other_line_alone(
    root: Path, indent: str
) -> None:
    original = (
        "# my configuration\n"
        "owner:\n"
        "  uid: abc\n"
        "\n"
        "storage:  # how it is stored\n"
        f"{indent}# keep history\n"
        f"{indent}history: none\n"
        "\n"
        "# trailing comment\n"
        "recall:\n"
        "  extra_intake_roots:\n"
        "    - raw/auto-memory\n"
    )
    (root / "athenaeum.yaml").write_text(original)
    assert write_storage_intake_roots(root, [("raw/auto-memory/p", "/m/p")]) is True
    text = (root / "athenaeum.yaml").read_text()
    kept = [line for line in text.splitlines() if line in original.splitlines()]
    assert kept == original.splitlines()
    assert resolve_storage_intake_roots(yaml.safe_load(text)) == [("raw/auto-memory/p", "/m/p")]
    assert yaml.safe_load(text)["storage"]["history"] == "none"
    # a second recording never rewrites the list
    assert write_storage_intake_roots(root, [("raw/auto-memory/q", "/m/q")]) is False
    assert (root / "athenaeum.yaml").read_text() == text


def test_an_empty_recording_is_written_so_that_it_never_happens_twice(root: Path) -> None:
    (root / "athenaeum.yaml").write_text("storage:\n  history: none\n")
    assert write_storage_intake_roots(root, []) is True
    text = (root / "athenaeum.yaml").read_text()
    assert resolve_storage_intake_roots(yaml.safe_load(text)) == []
    assert write_storage_intake_roots(root, [("raw/auto-memory/p", "/m/p")]) is False


@pytest.mark.parametrize("text", ["storage: {history: none}\n", "- a\n- list\n"])
def test_a_configuration_that_cannot_be_edited_in_place_is_left_untouched(
    root: Path, text: str
) -> None:
    (root / "athenaeum.yaml").write_text(text)
    with pytest.raises(StorageConfigError):
        write_storage_intake_roots(root, [("raw/auto-memory/p", "/m/p")])
    assert (root / "athenaeum.yaml").read_text() == text


# -- recorded once, then declared -----------------------------------------------------------


@pytest.mark.usefixtures("as_owner")
def test_the_first_run_records_the_linked_scopes_and_later_links_stay_refused(
    tmp_path: Path, root: Path, linked: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (root / "athenaeum.yaml").write_text("storage:\n  history: none\n")
    (root / "raw" / "auto-memory" / "plain").mkdir()  # an ordinary scope is not a link
    with caplog.at_level(logging.WARNING):
        result = intake_roots.record_intake_roots(root)
    want = IntakeRoot("raw/auto-memory/proj", str(linked))
    assert result is not None and result.recorded == (want,) and result.skipped == ()
    assert "raw/auto-memory/proj" in caplog.text  # reported
    config = local_config(root)
    assert resolve_storage_intake_roots(config) == [(want.link, want.target)]
    assert _store(tmp_path, root, config).raw.read("auto-memory/proj/note.md") == b"remembered"

    # A folder linked after the recording is never added by the program.
    later = tmp_path / "later"
    later.mkdir()
    (later / "note.md").write_bytes(b"later")
    (root / "raw" / "auto-memory" / "later").symlink_to(later, target_is_directory=True)
    before = (root / "athenaeum.yaml").read_text()
    assert intake_roots.record_intake_roots(root) is None
    assert (root / "athenaeum.yaml").read_text() == before
    store = _store(tmp_path, root, local_config(root))
    with pytest.raises(BackendKeyError, match="not a declared intake root"):
        store.raw.read("auto-memory/later/note.md")
    found = intake_roots.intake_roots_status(local_config(root), root)
    assert found.recorded and found.usable == (want,)
    assert found.undeclared == (IntakeRoot("raw/auto-memory/later", str(later)),)


def local_config(root: Path) -> dict[str, Any]:
    from athenaeum.storage import load_config

    return load_config(root)


def test_a_first_run_with_no_links_records_an_empty_list(root: Path, outside: Path) -> None:
    result = intake_roots.record_intake_roots(root)
    assert result is not None and result.recorded == ()
    assert resolve_storage_intake_roots(local_config(root)) == []
    # so a link made afterwards is not picked up by a later run
    (root / "raw" / "auto-memory" / "proj").symlink_to(outside, target_is_directory=True)
    assert intake_roots.record_intake_roots(root) is None
    assert resolve_storage_intake_roots(local_config(root)) == []


def test_the_first_run_records_a_linked_intake_root_and_the_links_inside_it(
    root: Path, tmp_path: Path
) -> None:
    (root / "raw" / "auto-memory").rmdir()
    memory = tmp_path / "all-memory"
    third = tmp_path / "third"
    memory.mkdir()
    third.mkdir()
    (memory / "proj").symlink_to(third, target_is_directory=True)
    (root / "raw" / "auto-memory").symlink_to(memory, target_is_directory=True)
    result = intake_roots.record_intake_roots(root)
    assert result is not None
    assert result.recorded == (
        IntakeRoot("raw/auto-memory", str(memory)),
        IntakeRoot("raw/auto-memory/proj", str(third)),
    )


def test_the_first_run_does_not_record_a_link_into_store_content(root: Path) -> None:
    (root / "wiki" / "people").mkdir()
    (root / "raw" / "auto-memory" / "pages").symlink_to(
        root / "wiki" / "people", target_is_directory=True
    )
    result = intake_roots.record_intake_roots(root)
    assert result is not None and result.recorded == ()
    assert [item.link for item, _why in result.skipped] == ["raw/auto-memory/pages"]
    assert resolve_storage_intake_roots(local_config(root)) == []


def test_a_link_to_a_file_or_to_nothing_is_not_a_linked_folder(root: Path, tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x")
    (root / "raw" / "auto-memory" / "a-file").symlink_to(tmp_path / "file")
    (root / "raw" / "auto-memory" / "dangling").symlink_to(tmp_path / "nowhere")
    assert intake_roots.linked_folders(None, root) == []
    assert (
        intake_roots.linked_folders({"recall": {"extra_intake_roots": ["raw/auto-memory"]}}, root)
        == []
    )


def test_an_undeclared_linked_intake_root_is_not_looked_into_after_recording(
    root: Path, tmp_path: Path
) -> None:
    """Once recorded, the entries of a folder nobody listed are not even enumerated."""
    (root / "raw" / "auto-memory").rmdir()
    memory = tmp_path / "all-memory"
    third = tmp_path / "third"
    memory.mkdir()
    third.mkdir()
    (memory / "proj").symlink_to(third, target_is_directory=True)
    (root / "raw" / "auto-memory").symlink_to(memory, target_is_directory=True)
    config = _config()
    assert intake_roots.intake_roots_status(config, root).undeclared == (
        IntakeRoot("raw/auto-memory", str(memory)),
    )


# -- the run command and doctor --------------------------------------------------------------


def test_the_run_command_records_once_and_survives_a_configuration_it_cannot_edit(
    root: Path, linked: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (root / "athenaeum.yaml").write_text("storage: {history: none}\n")
    with caplog.at_level(logging.ERROR):
        _cmd_run._record_intake_roots(root)  # does not raise
    assert "were not recorded" in caplog.text
    assert (root / "athenaeum.yaml").read_text() == "storage: {history: none}\n"
    (root / "athenaeum.yaml").write_text("storage:\n  history: none\n")
    _cmd_run._record_intake_roots(root)
    assert resolve_storage_intake_roots(local_config(root)) == [
        ("raw/auto-memory/proj", str(linked))
    ]


def test_doctor_names_the_linked_folders_the_store_will_not_read(
    root: Path, linked: Path, tmp_path: Path
) -> None:
    never = doctor.check_intake_roots(NEVER_RECORDED, root)
    assert never.status == "warn" and "raw/auto-memory/proj" in never.detail
    assert "athenaeum run" in never.fix

    unlisted = doctor.check_intake_roots(_config(), root)
    assert unlisted.status == "warn" and "refused" in unlisted.detail
    assert "raw/auto-memory/proj" in unlisted.detail and "storage.intake_roots" in unlisted.fix
    # the fix carries the entry itself, as YAML that can be pasted
    pasted = yaml.safe_load(unlisted.fix.split("storage.intake_roots: ", 1)[1])
    assert resolve_storage_intake_roots({"storage": {"intake_roots": pasted}}) == [
        ("raw/auto-memory/proj", str(linked))
    ]

    listed = doctor.check_intake_roots(_config(("raw/auto-memory/proj", linked)), root)
    assert listed.status == "ok" and listed.detail.startswith("1 declared")

    gone = doctor.check_intake_roots(_config(("raw/auto-memory/x", tmp_path / "gone")), root)
    assert gone.status == "warn" and "not used" in gone.detail

    broken = doctor.check_intake_roots({"storage": {"intake_roots": "nope"}}, root)
    assert broken.status == "fail" and broken.fix


def test_doctor_is_quiet_when_nothing_is_linked(root: Path) -> None:
    assert doctor.check_intake_roots(NEVER_RECORDED, root).status == "ok"
    assert doctor.check_intake_roots(_config(), root).status == "ok"
    assert local.read_config(root) is None  # doctor writes nothing
