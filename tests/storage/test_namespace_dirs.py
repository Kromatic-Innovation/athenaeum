# SPDX-License-Identifier: Apache-2.0
"""A namespace's own directory, directories of a namespace that only has files under
them, and the ``state`` file mode that ``athenaeum init`` needs."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import Caller, acting_as
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import BackendKeyError, ConflictError, Key
from athenaeum.storage.backends.files import FilesBackend
from athenaeum.storage.backends.git import GitBackend
from athenaeum.storage.facade import open_store, place_file
from athenaeum.storage.routing import Ref
from tests.conftest import disable_git_background_work
from tests.storage.facade_support import RecordingAuthorizer, _store_locations  # noqa: F401


@pytest.fixture
def as_cli() -> Any:
    with acting_as(Caller.system("cli")):
        yield


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


# -- state mode ---------------------------------------------------------------------------


def test_namespace_modes_accepts_state_so_the_index_is_0644(tmp_path: Path, as_cli: None) -> None:
    old = os.umask(0o022)
    try:
        root = tmp_path / "kb"
        store = open_store(
            None,
            root,
            create=True,
            create_surfaces=False,
            namespace_modes={"state": 0o666, "pages": 0o666},
        )
        assert store.ref_for_path(root / "wiki" / "_index.md").namespace == "state"
        assert place_file(root / "wiki" / "_index.md", b"x") == "written"
    finally:
        os.umask(old)
    assert _mode(root / "wiki" / "_index.md") == 0o644


def test_a_state_file_stays_0600_without_the_option(tmp_path: Path, as_cli: None) -> None:
    old = os.umask(0o022)
    try:
        root = tmp_path / "kb"
        open_store(None, root, create=True, create_surfaces=False)
        place_file(root / "wiki" / "_index.md", b"x")
    finally:
        os.umask(old)
    assert _mode(root / "wiki" / "_index.md") == 0o600


# -- the namespace's own directory ----------------------------------------------------------


def test_the_files_backend_creates_and_removes_a_namespace_own_directory(tmp_path: Path) -> None:
    backend = FilesBackend(tmp_path)
    assert backend.ensure_dir("raw") is True
    assert (tmp_path / "raw").is_dir()
    assert backend.ensure_dir("raw") is False
    assert backend.remove_empty_dir("raw") is True
    assert not (tmp_path / "raw").exists()
    assert backend.remove_empty_dir("raw") is False
    assert backend.ensure_dir("pages") is True
    assert (tmp_path / "wiki").is_dir()


def test_a_non_empty_namespace_directory_is_not_removed(tmp_path: Path) -> None:
    backend = FilesBackend(tmp_path)
    backend.put(Key("raw", "keep.md"), b"mine")
    with pytest.raises(ConflictError, match="not empty"):
        backend.remove_empty_dir("raw")
    assert (tmp_path / "raw" / "keep.md").read_bytes() == b"mine"


def test_the_location_root_and_a_redirected_mount_are_not_a_namespace_directory(
    tmp_path: Path,
) -> None:
    backend = FilesBackend(tmp_path)
    with pytest.raises(BackendKeyError, match="location root"):
        backend.remove_empty_dir("config")
    assert backend.ensure_dir("config") is False  # the root exists
    kb = tmp_path / "git"
    kb.mkdir()
    git = GitBackend.open(kb, initialize=True)
    with pytest.raises(BackendKeyError, match="outside"):
        git.ensure_dir("journal")
    with pytest.raises(BackendKeyError):
        backend.ensure_dir("nope")


def test_an_empty_name_is_still_refused_by_every_other_operation(
    tmp_path: Path, as_cli: None
) -> None:
    store = open_store(None, tmp_path / "kb", create=True, create_surfaces=False)
    for name in ("", "."):
        ref = Ref("raw", name)
        for call in (
            lambda r=ref: store.read(r),
            lambda r=ref: store.put(r, b"x"),
            lambda r=ref: store.delete(r),
            lambda r=ref: store.stat(r),
        ):
            with pytest.raises(BackendKeyError):
                call()


def test_the_facade_makes_and_removes_namespace_directories(tmp_path: Path, as_cli: None) -> None:
    root = tmp_path / "kb"
    store = open_store(None, root, create=True, create_surfaces=False)
    for ref, path in (
        (Ref("raw", ""), root / "raw"),
        (Ref("raw", "."), root / "raw"),
        (Ref("pages", ""), root / "wiki"),
    ):
        path.rmdir() if path.exists() else None
        assert store.ensure_dir(ref) is True
        assert path.is_dir()
        assert store.ensure_dir(ref) is False
        assert store.remove_empty_dir(ref) is True
        assert not path.exists()


def test_namespace_directory_operations_go_through_the_authorizer(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    allow = RecordingAuthorizer()
    with acting_as(Caller.system("cli")):
        store = open_store(None, root, create=True, create_surfaces=False, authorizer=allow)
        store.ensure_dir(Ref("raw", ""))
        store.remove_empty_dir(Ref("raw", ""))
    assert [(op, loc) for _, op, loc in allow.asked] == [
        ("put", "wiki-markdown-embedded"),
        ("delete", "wiki-markdown-embedded"),
    ]
    with acting_as(Caller.system("cli")):
        denied = open_store(None, root, authorizer=RecordingAuthorizer(deny_all=True))
        with pytest.raises(AccessDenied):
            denied.ensure_dir(Ref("raw", ""))
    assert not (root / "raw").exists()


def test_a_directory_of_a_namespace_with_files_only_under_it_is_addressable(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "kb"
    store = open_store(None, root, create=True, create_surfaces=False)
    for name in ("templates", "rules"):
        ref = store.ref_for_path(root / name / "x.md")
        dir_ref = Ref(ref.namespace, name, None, ref.location)
        assert store.ensure_dir(dir_ref) is True
        assert (root / name).is_dir()
        assert store.remove_empty_dir(dir_ref) is True
        assert not (root / name).exists()


# -- the failed-init rollback, at the storage level -----------------------------------------


def test_a_rollback_leaves_a_pre_existing_raw_with_content_and_removes_the_rest(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "kb"
    (root / "raw").mkdir(parents=True)
    (root / "raw" / "keep.md").write_text("mine")
    (root / "notes.txt").write_text("mine")
    store = open_store(None, root, create=True, create_surfaces=False)
    made_dirs = [Ref("raw", ""), Ref("raw", "sessions"), Ref("pages", "")]
    made_dirs = [r for r in made_dirs if store.ensure_dir(r)]
    assert Ref("raw", "") not in made_dirs  # it was there before
    place_file(root / "wiki" / "_index.md", b"x")
    store.history("wiki-markdown-embedded").discard_created_repository()
    store.delete(store.ref_for_path(root / "wiki" / "_index.md"))
    for ref in reversed(made_dirs):
        store.remove_empty_dir(ref)
    store.discard_created_root()
    # The root existed before, so it stays, with the store's marker the open wrote into it
    # (athenaeum#3646); `athenaeum init`'s own undo takes that file back.
    assert sorted(str(p.relative_to(root)) for p in root.rglob("*")) == [
        "athenaeum.yaml",
        "notes.txt",
        "raw",
        "raw/keep.md",
    ]


# -- directory names are classified like files (review fixes) ---------------------------------


@pytest.fixture(params=["files", "git"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    root = tmp_path / "loc"
    root.mkdir()
    if request.param == "files":
        return FilesBackend(root)
    return GitBackend.open(root, initialize=True)


def _entries(backend: Any) -> list[str]:
    root = Path(backend.root)
    rels = (p.relative_to(root) for p in root.rglob("*"))
    return sorted(str(r) for r in rels if ".git" not in r.parts)


@pytest.mark.parametrize(
    ("namespace", "name"),
    [
        ("config", "_schema"),
        ("config", "_abc"),
        ("config", "_abcd"),
        ("queue", "_verdicts"),
        ("state", "_SCHEMA"),
        ("ledgers", "_attribution"),
        ("state", "_quarantine"),
        ("queue", "_quarantine"),
        ("config", "wiki"),
        ("pages", "_hidden"),
    ],
)
def test_a_directory_in_the_wrong_namespace_is_refused_and_nothing_is_made(
    backend: Any, namespace: str, name: str
) -> None:
    before = _entries(backend)
    with pytest.raises(BackendKeyError):
        backend.ensure_dir(Key(namespace, name))
    with pytest.raises(BackendKeyError):
        backend.remove_empty_dir(Key(namespace, name))
    assert _entries(backend) == before


def test_the_correct_form_of_a_wiki_config_directory_still_works(backend: Any) -> None:
    key = Key("config", "wiki/_schema")
    assert backend.ensure_dir(key) is True
    assert (Path(backend.root) / "wiki" / "_schema").is_dir()
    assert backend.ensure_dir(key) is False
    assert backend.remove_empty_dir(key) is True
    assert (Path(backend.root) / "wiki").is_dir()  # only the named directory goes
    assert not (Path(backend.root) / "wiki" / "_schema").exists()


def test_a_facade_directory_in_the_wrong_namespace_is_refused(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "kb"
    store = open_store(None, root, create=True, create_surfaces=False)
    disable_git_background_work(root)  # the listing includes .git (athenaeum#3934)
    before = sorted(p.name for p in root.rglob("*"))
    for ref in (Ref("config", "_schema"), Ref("config", "_abc"), Ref("queue", "_verdicts")):
        with pytest.raises(BackendKeyError):
            store.ensure_dir(ref)
        with pytest.raises(BackendKeyError):
            store.remove_empty_dir(ref)
    # Nothing changed but the store's marker, written on its first write (athenaeum#3646).
    assert sorted(p.name for p in root.rglob("*") if p.name != "athenaeum.yaml") == before
    assert store.ensure_dir(Ref("config", "wiki/_schema")) is True


def test_remove_empty_dir_on_a_file_is_a_conflict(backend: Any) -> None:
    backend.put(Key("raw", "afile"), b"mine")
    with pytest.raises(ConflictError, match="not a directory"):
        backend.remove_empty_dir(Key("raw", "afile"))
    assert (Path(backend.root) / "raw" / "afile").read_bytes() == b"mine"


def test_a_symlinked_namespace_directory_pointing_outside_is_never_followed(
    backend: Any, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (Path(backend.root) / "wiki").symlink_to(outside)
    with pytest.raises(BackendKeyError, match="outside"):
        backend.ensure_dir("pages")
    with pytest.raises(BackendKeyError, match="outside"):
        backend.remove_empty_dir("pages")
    assert list(outside.iterdir()) == []
    assert outside.is_dir()


def test_a_symlinked_namespace_directory_pointing_inside_is_a_conflict(backend: Any) -> None:
    root = Path(backend.root)
    (root / "real").mkdir()
    (root / "raw").symlink_to(root / "real")
    with pytest.raises(ConflictError, match="symlink"):
        backend.remove_empty_dir("raw")
    with pytest.raises(ConflictError, match="symlink"):
        backend.ensure_dir("raw")
    assert (root / "real").is_dir() and (root / "raw").is_symlink()


# -- the state mode is only for the index ---------------------------------------------------------


def test_only_the_index_gets_the_state_mode(tmp_path: Path, as_cli: None) -> None:
    old = os.umask(0o022)
    try:
        root = tmp_path / "kb"
        store = open_store(
            None, root, create=True, create_surfaces=False, namespace_modes={"state": 0o666}
        )
        for name in ("_index.md", "registry.json", "_fold_evidence.json", "_other.json"):
            ref = store.ref_for_path(root / ("" if name == "registry.json" else "wiki/") / name)
            assert ref.namespace == "state", name
            store.put(ref, b"x")
    finally:
        os.umask(old)
    assert _mode(root / "wiki" / "_index.md") == 0o644
    assert _mode(root / "registry.json") == 0o600
    assert _mode(root / "wiki" / "_fold_evidence.json") == 0o600
    assert _mode(root / "wiki" / "_other.json") == 0o600


def test_namespace_modes_without_state_leaves_the_index_0600(
    tmp_path: Path, as_cli: None
) -> None:
    old = os.umask(0o022)
    try:
        root = tmp_path / "kb"
        modes = {"pages": 0o666}
        open_store(None, root, create=True, create_surfaces=False, namespace_modes=modes)
        # (the index is a state file; naming pages does not reach it)
        store = open_store(None, root, namespace_modes={"pages": 0o666})
        store.put(store.ref_for_path(root / "wiki" / "_index.md"), b"x")
    finally:
        os.umask(old)
    assert _mode(root / "wiki" / "_index.md") == 0o600


# -- an own-directory ref is resolved on its own ----------------------------------


def test_an_own_directory_ref_takes_no_page_type_and_honours_a_pinned_location(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "kb"
    store = open_store(None, root, create=True)
    with pytest.raises(ValueError, match="page type"):
        store.ensure_dir(Ref("pages", "", "person"))
    with pytest.raises(AccessDenied):
        store.ensure_dir(Ref("raw", "", None, "no-such-location"))
    # pinned to the surface: its own directory is the surface root, which is not removed
    with pytest.raises(BackendKeyError):
        store.remove_empty_dir(Ref("pages", "", None, "excluded"))
    assert (root / "excluded").is_dir()


# -- a reserved file name is never a directory -----------------------------------------------------


@pytest.mark.parametrize(
    ("namespace", "name"),
    [
        ("queue", "_index.md"),
        ("ledgers", "_index.md"),
        ("queue", "_retired_names.yaml"),
        ("ledgers", "_pending_questions.md"),
        ("state", "_pending_questions.md"),
        ("state", "_index.md"),
    ],
)
def test_a_reserved_file_name_is_never_made_a_directory(
    backend: Any, namespace: str, name: str
) -> None:
    before = _entries(backend)
    with pytest.raises(BackendKeyError):
        backend.ensure_dir(Key(namespace, name))
    with pytest.raises(BackendKeyError):
        backend.remove_empty_dir(Key(namespace, name))
    assert _entries(backend) == before


def test_a_reserved_file_can_still_be_written_after_a_refused_directory(
    tmp_path: Path, as_cli: None
) -> None:
    root = tmp_path / "kb"
    store = open_store(None, root, create=True, create_surfaces=False)
    with pytest.raises(BackendKeyError):
        store.ensure_dir(Ref("queue", "_index.md", None, "wiki-markdown-embedded"))
    assert place_file(root / "wiki" / "_index.md", b"x") == "written"
    assert (root / "wiki" / "_index.md").is_file()


def test_the_directories_init_needs_are_still_addressable(backend: Any) -> None:
    for key in (
        Key("raw", "sessions"),
        Key("raw", "auto-memory"),
        Key("raw", "claude-session"),
        Key("raw", "remote-session"),
        Key("config", "wiki/_schema"),
        Key("config", "templates"),
        Key("config", "rules"),
    ):
        assert backend.ensure_dir(key) is True, key
    assert backend.ensure_dir("raw") is False and backend.ensure_dir("pages") is False


# -- an unseeded create when git is missing -------------------------------------------------------


def test_a_missing_git_is_history_unavailable_not_a_raw_error_and_leaves_no_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage.backends.git import GIT_MISSING_MESSAGE, HistoryUnavailable

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "no-such-bin"))
    with pytest.raises(HistoryUnavailable) as raised:
        open_store(None, fresh / "a" / "kb", create=True, create_surfaces=False)
    assert raised.value.reason == GIT_MISSING_MESSAGE
    assert sorted(p.name for p in fresh.iterdir()) == []  # root and ancestors taken back


def test_an_unseeded_backend_create_without_git_is_history_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage.backends.git import HistoryUnavailable

    kb = tmp_path / "kb"
    kb.mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "no-such-bin"))
    with pytest.raises(HistoryUnavailable):
        GitBackend.open(kb, initialize=True)
    assert not (kb / ".git").exists()


def test_a_failing_git_init_is_history_unavailable_naming_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from athenaeum.storage.backends.git import HistoryUnavailable

    real = shutil.which("git")
    assert real
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = init ]; then echo "fatal: simulated init failure" >&2; exit 1; fi\n'
        "done\n"
        f'exec "{real}" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    kb = tmp_path / "kb"
    kb.mkdir()
    with pytest.raises(HistoryUnavailable, match="git init -q failed: .*simulated init failure"):
        GitBackend.open(kb, initialize=True)
    assert not (kb / ".git").exists()


# -- decided by the path: a file path another namespace owns is never a directory -----------------


@pytest.mark.parametrize(
    ("namespace", "name"),
    [
        ("queue", "_foo.yaml"),
        ("ledgers", "_foo.yml"),
        ("state", "_foo.yaml"),
        ("config", "wiki/_foo.md"),
        ("config", "wiki/_x.json"),
        ("config", "wiki/_x.jsonl"),
        ("queue", "_x.json"),
        ("ledgers", "_x.md"),
        ("state", "registry.json"),
        ("config", "athenaeum.yaml"),
        ("state", "compiled-exempt.json"),
        ("config", "writer-registry.yaml"),
    ],
)
def test_a_path_another_namespace_keeps_a_file_at_is_never_a_directory(
    backend: Any, namespace: str, name: str
) -> None:
    before = _entries(backend)
    with pytest.raises(BackendKeyError):
        backend.ensure_dir(Key(namespace, name))
    with pytest.raises(BackendKeyError):
        backend.remove_empty_dir(Key(namespace, name))
    assert _entries(backend) == before
