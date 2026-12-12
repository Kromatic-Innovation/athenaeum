# SPDX-License-Identifier: Apache-2.0
"""Screening, adoption of dropped raw files and vault locations in the facade (athenaeum#3239).

The property under test: a private value with no vault reaches no backend and no
history. Every backend of the facade (and the journal's) is spied on, and a real
git repository with a bare remote is searched object by object.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum import raw_screening, sensitivity_routing
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local
from athenaeum.storage import screen as screen_mod
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import ANY, ConflictError, Key
from athenaeum.storage.facade import StorageFacade, open_store
from athenaeum.storage.screen import ScreeningError, Span
from tests.conftest import disable_git_background_work
from tests.storage.facade_support import (  # noqa: F401
    RecordingAuthorizer,
    _store_locations,
    facade,
)

PRIVATE = "zz-private-3239-token"  # a class whose rule is ``to: []``: no vault
ROUTED = "zz-routed-3239@example.invalid"  # a class whose rule names a vault
NOTE = f"- met on Tuesday\n- token {PRIVATE}\n- mail {ROUTED}\n"

VAULT_ADAPTER: dict[str, Any] = {
    "backend": "memory",
    "surface_root": "vault",
    "sensitive": True,
    "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
}


def config(*, history: str = "none", extra_routes: list[dict[str, Any]] | None = None) -> Any:
    return {
        "storage": {
            "history": history,
            "adapters": {"vault": VAULT_ADAPTER},
            "routes": [
                {"sensitivity_class": "pii", "to": ["vault"]},
                {"sensitivity_class": "tokenish", "to": []},
                *(extra_routes or []),
            ],
        }
    }


class SentinelClassifier:
    """Finds the two sentinels; a test-only :class:`~athenaeum.storage.Classifier`."""

    def __init__(self, extra: tuple[str, ...] = ()) -> None:
        self.extra = extra
        self.calls: list[tuple[str | None, str | None]] = []

    def classify(self, text: str, *, page_type: str | None, source: str | None) -> list[Span]:
        self.calls.append((page_type, source))
        out: list[Span] = []
        for cls, value in (("tokenish", PRIVATE), ("pii", ROUTED)):
            at = text.find(value)
            if at != -1:
                out.append(Span(cls, at, at + len(value)))
        for cls in self.extra:
            out.append(Span(cls, 0, 3))
        return out


class RecordingStamper:
    def __init__(self, log: list[tuple[str, str]] | None = None) -> None:
        self.seen: list[tuple[Any, Any, bytes]] = []
        self.log = log

    def stamp(self, context: Any, ref: Any, data: bytes) -> bytes:
        self.seen.append((context, ref, data))
        if self.log is not None:
            self.log.append(("stamp", ref.name))
        return data


def spy(store: StorageFacade, log: list[tuple[str, str]]) -> dict[str, list[bytes]]:
    """Record every write of every backend of *store* (and its journal) in one ordered log."""
    written: dict[str, list[bytes]] = {}
    backends = {name: loc.backend for name, loc in store._locations.items()}
    # ``_journal_backend()`` builds a fresh backend per call: pin one, so the spy sees
    # every journal and lease write the facade makes.
    journal = store._journal_backend()
    store._journal_backend = lambda: journal  # type: ignore[method-assign]
    backends["<journal>"] = journal
    for name, backend in backends.items():
        written[name] = []
        for method in ("put", "append", "delete", "move"):
            original = getattr(backend, method, None)
            if original is None:
                continue

            def wrapper(
                *args: Any, _o: Any = original, _n: str = name, _m: str = method, **kw: Any
            ):
                data = next((a for a in args if isinstance(a, bytes)), b"")
                written[_n].append(data)
                log.append((_n, _m))
                return _o(*args, **kw)

            setattr(backend, method, wrapper)
    return written


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout


def all_git_objects(repo: Path) -> bytes:
    out = subprocess.run(
        ["git", "cat-file", "--batch-all-objects", "--batch"],
        cwd=str(repo),
        capture_output=True,
        check=True,
    ).stdout
    return out


def tree_bytes(*roots: Path) -> bytes:
    return b"".join(p.read_bytes() for r in roots for p in r.rglob("*") if p.is_file())


@pytest.fixture(autouse=True)
def _identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for var, value in (
        ("GIT_AUTHOR_NAME", "T"),
        ("GIT_AUTHOR_EMAIL", "t@example.com"),
        ("GIT_COMMITTER_NAME", "T"),
        ("GIT_COMMITTER_EMAIL", "t@example.com"),
        ("GIT_CONFIG_GLOBAL", "/dev/null"),
        ("GIT_CONFIG_SYSTEM", "/dev/null"),
    ):
        monkeypatch.setenv(var, value)


@pytest.fixture
def owner() -> Any:
    with acting_as(Caller.system("cli")):
        yield


# -- a value with no vault reaches nothing ------------------------------------------


def test_a_private_value_with_no_vault_reaches_no_backend(tmp_path: Path, owner: Any) -> None:
    stamper = RecordingStamper()
    store = facade(tmp_path, config(), classifier=SentinelClassifier(), stamper=stamper)
    log: list[tuple[str, str]] = []
    written = spy(store, log)
    cache = tmp_path / "cache"

    store.raw.put("sessions/note.md", NOTE.encode())

    everything = b"".join(b"".join(chunks) for chunks in written.values())
    assert PRIVATE.encode() not in everything
    assert PRIVATE.encode() not in tree_bytes(tmp_path / "knowledge", cache)
    stored = store.raw.read("sessions/note.md").decode()
    assert "value not stored (discarded)" in stored
    assert ROUTED not in stored and "value withheld" in stored
    # the routed value is in its vault, and only there
    assert any(ROUTED.encode() in chunk for chunk in written["vault"])
    assert not any(
        ROUTED.encode() in chunk for name, c in written.items() if name != "vault" for chunk in c
    )
    # nothing at all went to the journal
    assert written["<journal>"] == []
    # the stamper saw the screened bytes, once, with the ambient caller
    assert len(stamper.seen) == 1
    context, ref, seen = stamper.seen[0]
    assert context.system_name == "cli" and ref.name == "sessions/note.md"
    assert PRIVATE.encode() not in seen and ROUTED.encode() not in seen
    assert seen.decode() == stored


def test_vault_records_are_written_before_the_screened_text(tmp_path: Path, owner: Any) -> None:
    log: list[tuple[str, str]] = []
    stamper = RecordingStamper(log)
    store = facade(tmp_path, config(), classifier=SentinelClassifier(), stamper=stamper)
    spy(store, log)
    store.raw.put("sessions/note.md", NOTE.encode())
    order = [entry for entry in log if entry[1] != "delete"]
    assert order[0] == ("vault", "put")
    assert order[1] == ("stamp", "sessions/note.md")
    home = store._locations[screen_mod.__name__ and "wiki-markdown-embedded"]
    assert order[2][1] == "put" and order[2][0] == "wiki-markdown-embedded" and home


def test_a_class_with_no_rule_is_refused_and_nothing_is_written(tmp_path: Path, owner: Any) -> None:
    stamper = RecordingStamper()
    store = facade(
        tmp_path, config(), classifier=SentinelClassifier(extra=("mystery",)), stamper=stamper
    )
    log: list[tuple[str, str]] = []
    spy(store, log)
    with pytest.raises(ScreeningError, match="no storage.routes rule"):
        store.raw.put("sessions/note.md", NOTE.encode())
    assert log == [] and stamper.seen == []
    assert store.raw.stat("sessions/note.md") is None


def test_a_failing_vault_write_leaves_the_raw_unwritten(tmp_path: Path, owner: Any) -> None:
    stamper = RecordingStamper()
    store = facade(tmp_path, config(), classifier=SentinelClassifier(), stamper=stamper)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise OSError("disk full")

    store._locations["vault"].backend.put = boom  # type: ignore[method-assign]
    with pytest.raises(ScreeningError) as raised:
        store.raw.put("sessions/note.md", NOTE.encode())
    assert ROUTED not in str(raised.value) and PRIVATE not in str(raised.value)
    assert stamper.seen == [] and store.raw.stat("sessions/note.md") is None


def test_a_vault_the_caller_may_not_write_stops_the_call_before_any_write(
    tmp_path: Path, owner: Any
) -> None:
    stamper = RecordingStamper()
    authorizer = RecordingAuthorizer(deny={("put", "vault")})
    store = facade(
        tmp_path, config(), classifier=SentinelClassifier(), stamper=stamper, authorizer=authorizer
    )
    log: list[tuple[str, str]] = []
    spy(store, log)
    with pytest.raises(AccessDenied):
        store.raw.put("sessions/note.md", NOTE.encode())
    assert log == [] and stamper.seen == []


def test_a_class_routed_into_the_corpus_is_refused(tmp_path: Path, owner: Any) -> None:
    cfg = config(extra_routes=[{"sensitivity_class": "oops", "to": ["wiki-markdown-embedded"]}])
    store = facade(tmp_path, cfg, classifier=SentinelClassifier(extra=("oops",)))
    log: list[tuple[str, str]] = []
    spy(store, log)
    with pytest.raises(ScreeningError, match="participates in the corpus"):
        store.raw.put("sessions/note.md", NOTE.encode())
    assert log == []


def test_no_rule_and_no_classifier_leave_the_bytes_exactly_as_written(
    tmp_path: Path, owner: Any
) -> None:
    store = facade(tmp_path)
    store.raw.put("sessions/note.md", NOTE.encode())
    assert store.raw.read("sessions/note.md") == NOTE.encode()
    assert [x.meta.key.name for x in store.raw.list()] == ["sessions/note.md"]


def test_the_default_classifier_is_built_from_config_when_routing_is_on(
    tmp_path: Path, owner: Any
) -> None:
    cfg = config()
    cfg["sensitivity"] = {"routing": {"enabled": True}}
    store = facade(tmp_path, cfg)
    assert isinstance(store._classifier, sensitivity_routing.SensitivityClassifier)
    store.raw.put("sessions/note.md", b"mail zz-default@example.invalid please\n")
    text = store.raw.read("sessions/note.md").decode()
    assert "zz-default@example.invalid" not in text and "[sensitive:pii:" in text


# -- history, snapshot and push ----------------------------------------------------------


def git_store(tmp_path: Path, **kw: Any) -> tuple[StorageFacade, Path, Path]:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    root = tmp_path / "knowledge"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    disable_git_background_work(root)  # tree_bytes reads .git (athenaeum#3934)
    git(root, "remote", "add", "origin", str(remote))
    store = open_store(
        config(history="git"),
        root,
        create=True,
        cache_dir=tmp_path / "cache",
        **kw,
    )
    return store, root, remote


def test_a_private_value_with_no_vault_is_in_no_history_snapshot_or_push(
    tmp_path: Path, owner: Any
) -> None:
    store, root, remote = git_store(tmp_path, classifier=SentinelClassifier())
    key = Key("raw", "sessions/note.md")
    store.raw.put("sessions/note.md", NOTE.encode())
    home = store.history("wiki-markdown-embedded")

    home.commit([key], "commit the note")
    store.raw.put("sessions/two.md", NOTE.encode())
    home.snapshot("snapshot")
    pushed = store.sync("wiki-markdown-embedded").push()
    assert pushed.ok, pushed

    for repo in (root, remote):
        assert PRIVATE.encode() not in all_git_objects(repo)
        assert ROUTED.encode() not in all_git_objects(repo)
    assert PRIVATE.encode() not in tree_bytes(root, tmp_path / "cache")
    # the routed value is in the vault location only
    assert ROUTED.encode() not in tree_bytes(root, tmp_path / "cache")


def test_a_dropped_raw_file_is_invisible_unsnapshotted_unpushed_until_adopted(
    tmp_path: Path, owner: Any
) -> None:
    stamper = RecordingStamper()
    store, root, remote = git_store(tmp_path, classifier=SentinelClassifier(), stamper=stamper)
    (root / "raw" / "dropped").mkdir(parents=True)
    (root / "raw" / "dropped" / "x.md").write_text(NOTE)
    store.raw.put("sessions/ok.md", b"- a screened note\n")
    home = store.history("wiki-markdown-embedded")
    stamps_before = len(stamper.seen)

    assert [x.meta.key.name for x in store.raw.list()] == ["sessions/ok.md"]
    assert store.raw.unadopted() == ["dropped/x.md"]

    # a scoped commit that names the held file leaves it out
    head = home.commit([Key("raw", "dropped/x.md"), Key("raw", "sessions/ok.md")], "scoped")
    assert head
    assert "raw/dropped/x.md" not in git(root, "ls-tree", "-r", "--name-only", "HEAD")
    home.snapshot("snap")
    assert "raw/dropped/x.md" not in git(root, "ls-tree", "-r", "--name-only", "HEAD")
    store.sync("wiki-markdown-embedded").push()
    assert "raw/dropped/x.md" not in git(remote, "ls-tree", "-r", "--name-only", "main")
    for repo in (root, remote):
        assert PRIVATE.encode() not in all_git_objects(repo)

    report = store.raw.adopt()
    assert report.adopted == ["dropped/x.md"] and report.unadopted == []
    assert len(stamper.seen) == stamps_before + 1  # once per adoption
    assert store.raw.unadopted() == []
    assert sorted(x.meta.key.name for x in store.raw.list()) == ["dropped/x.md", "sessions/ok.md"]
    adopted = store.raw.read("dropped/x.md").decode()
    assert PRIVATE not in adopted and ROUTED not in adopted

    home.snapshot("after adoption")
    assert "raw/dropped/x.md" in git(root, "ls-tree", "-r", "--name-only", "HEAD")
    store.sync("wiki-markdown-embedded").push()
    assert "raw/dropped/x.md" in git(remote, "ls-tree", "-r", "--name-only", "main")
    for repo in (root, remote):
        assert PRIVATE.encode() not in all_git_objects(repo)
        assert ROUTED.encode() not in all_git_objects(repo)


def test_a_push_refuses_commits_that_already_hold_an_unadopted_path(
    tmp_path: Path, owner: Any
) -> None:
    store, root, _remote = git_store(tmp_path, classifier=SentinelClassifier())
    (root / "raw" / "dropped").mkdir(parents=True)
    (root / "raw" / "dropped" / "x.md").write_text(NOTE)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "an outside program committed it")
    result = store.sync("wiki-markdown-embedded").push()
    assert not result.ok and "held paths" in (result.detail or "")


def test_adoption_is_a_compare_and_swap(tmp_path: Path, owner: Any) -> None:
    class Racing(RecordingStamper):
        def stamp(self, context: Any, ref: Any, data: bytes) -> bytes:
            (tmp_path / "knowledge" / "raw" / ref.name).write_text(NOTE + "more\n")
            return data + b"stamped\n"

    stamper = Racing()
    store = facade(tmp_path, config(), classifier=SentinelClassifier(), stamper=stamper)
    path = tmp_path / "knowledge" / "raw" / "d.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(NOTE)
    report = store.raw.adopt()
    assert report.failed == ["d.md"] and report.adopted == []
    assert store.raw.unadopted() == ["d.md"]
    assert store.raw.list() == []


def test_a_file_that_cannot_be_screened_without_processing_stays_unadopted(
    tmp_path: Path, owner: Any
) -> None:
    cfg = config(extra_routes=[{"page_type": "contact", "to": ["vault"]}])
    store = facade(tmp_path, cfg, classifier=SentinelClassifier())
    path = tmp_path / "knowledge" / "raw" / "c.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\ntype: contact\n---\nbody\n")
    report = store.raw.adopt()
    assert report.needs_processing == ["c.md"] and store.raw.unadopted() == ["c.md"]


def test_out_of_scope_sources_and_a_hold_that_is_off_are_never_unadopted(
    tmp_path: Path, owner: Any
) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    for rel in ("answers/a.md", "_stores/s.md"):
        path = tmp_path / "knowledge" / "raw" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")
    assert store.raw.unadopted() == []
    off = config()
    off["librarian"] = {"hold_unscreened_raw": False}
    other = facade(tmp_path / "other", off, classifier=SentinelClassifier())
    drop = tmp_path / "other" / "knowledge" / "raw" / "d.md"
    drop.parent.mkdir(parents=True, exist_ok=True)
    drop.write_text(NOTE)
    assert other.raw.unadopted() == [] and len(other.raw.list()) == 1


def test_the_facade_registers_the_hold_for_whole_directory_commits(
    tmp_path: Path, owner: Any
) -> None:
    from athenaeum.storage.backends.git import GitBackend

    store, root, _ = git_store(tmp_path, classifier=SentinelClassifier())
    (root / "raw").mkdir(exist_ok=True)
    (root / "raw" / "d.md").write_text(NOTE)
    (root / "README.txt").write_text("other\n")
    # a backend-level snapshot, not through the facade's wrapper
    backend = store._locations["wiki-markdown-embedded"].backend
    assert isinstance(backend, GitBackend)
    backend.history.snapshot("direct")
    assert "raw/d.md" not in git(root, "ls-tree", "-r", "--name-only", "HEAD")


# -- layout: nothing moves ----------------------------------------------------------------


def test_the_screened_ledger_keeps_its_path_and_format(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    store.raw.put("sessions/note.md", b"- fine\n")
    cache = tmp_path / "cache"
    legacy = raw_screening.raw_screen_ledger_path(tmp_path / "knowledge", cache)
    assert legacy.is_file()
    assert local._locate(local.kind("raw_screened"), cache) == legacy.parent
    import json

    assert json.loads(legacy.read_text()) == {
        "version": 1,
        "files": {
            "raw/sessions/note.md": {
                "sha": screen_mod.RawScreening.sha(b"- fine\n"),
                "state": "screened",
            }
        },
    }
    # the legacy reader agrees the file is screened
    assert (
        raw_screening.unscreened_raw_files(tmp_path / "knowledge", config(), cache_dir=cache) == []
    )


def test_vault_records_and_off_corpus_paths_are_where_they_have_always_been(
    tmp_path: Path, owner: Any
) -> None:
    off = tmp_path / "off"
    cfg = {
        "storage": {
            "history": "git",
            "adapters": {
                "vault": {
                    "backing_store": "markdown",
                    "surface_root": str(tmp_path / "vault"),
                    "sensitive": True,
                    "corpus_policy": {
                        "embedded": False,
                        "recallable": False,
                        "merge_eligible": False,
                    },
                },
                "archive": {
                    "backing_store": "markdown",
                    "surface_root": str(off),
                    "corpus_policy": {
                        "embedded": False,
                        "recallable": False,
                        "merge_eligible": False,
                    },
                },
            },
            "routes": [{"sensitivity_class": "pii", "to": ["vault"]}],
        }
    }
    store = facade(tmp_path, cfg, classifier=SentinelClassifier())
    store.raw.put("sessions/note.md", f"mail {ROUTED}\n".encode())
    pointer = re.search(
        r"\[sensitive:pii:([0-9a-f]{32}) ", store.raw.read("sessions/note.md").decode()
    )
    assert pointer is not None
    record = tmp_path / "vault" / "sensitivity" / "pii" / f"{pointer.group(1)}.md"
    assert record.is_file() and ROUTED in record.read_text()
    assert screen_mod.vault_record_key("pii", pointer.group(1)) == Key(
        "pages", f"sensitivity/pii/{pointer.group(1)}.md"
    )
    # off-corpus: content at <root>/<rel>, the verdict shard at <root>/_verdicts/<month>.jsonl
    store.pages.put("notes/a.md", b"x\n", location="archive")
    store.pages.append(
        screen_mod.off_corpus_ledger_key("2026-01").name, b"{}\n", location="archive"
    )
    assert (off / "notes" / "a.md").is_file()
    assert (off / "_verdicts" / "2026-01.jsonl").read_bytes() == b"{}\n"
    # an erasure surface never gets a repository of its own, whatever the global history is
    assert not (off / ".git").exists() and not (tmp_path / "vault" / ".git").exists()


def test_the_screen_writes_what_sensitivity_routing_has_always_written() -> None:
    rid = "0123456789abcdef0123456789abcdef"
    assert screen_mod.pointer_text("pii", rid) == sensitivity_routing._pointer_text("pii", rid)
    assert screen_mod.discard_marker("pii") == sensitivity_routing._discard_marker("pii")
    assert screen_mod._record_id_for(
        "raw:raw/a.md", "pii", 3, 9
    ) == sensitivity_routing._record_id_for("raw:raw/a.md", "pii", 3, 9)
    assert screen_mod.render_vault_record(
        record_id=rid, sensitivity_class="pii", source_ref="raw:raw/a.md", value="v\nw"
    ) == sensitivity_routing._render_vault_record(
        record_id=rid, sensitivity_class="pii", source_ref="raw:raw/a.md", value="v\nw"
    )
    body = "prose\n\nv\nw\n"
    assert screen_mod.value_from_vault_body(body) == sensitivity_routing._value_from_vault_body(
        body
    )
    assert screen_mod._POINTER_RE.pattern == sensitivity_routing._POINTER_RE.pattern
    assert screen_mod.SENSITIVITY_ROUTED_FLAG == sensitivity_routing.SENSITIVITY_ROUTED_FLAG


# -- the vault read join -----------------------------------------------------------------


def test_the_vault_read_join_is_gated_and_audited_by_the_facade(tmp_path: Path) -> None:
    cfg = config()
    # An ``open`` class, so it is the vault location's own gate that refuses below
    # (the class policy is covered in test_screening_followups).
    cfg["sensitivity"] = {
        "classes": {"pii": {"recognizers": [], "read_policy": {"access": "open"}}}
    }
    store = facade(tmp_path, cfg, classifier=SentinelClassifier())
    with acting_as(Caller.system("cli")):
        store.raw.put("sessions/note.md", NOTE.encode())
        text = store.raw.read("sessions/note.md").decode()
        assert store.vault.resolve(text).count(ROUTED) == 1
        assert PRIVATE not in store.vault.resolve(text)  # the discarded one has no record
        assert store.vault.locations("pii") == ("vault",)
    audit = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    reads = [r for r in audit if r["location"] == "vault" and r["op"] == "read"]
    assert reads and all(r["outcome"] == "granted" for r in reads)

    with acting_as(Caller.system("unattributed")):
        assert store.vault.resolve(text) == text  # refused, indistinguishable from "gone"
    audit = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert [r["outcome"] for r in audit if r["op"] == "read"][-1] == "denied"

    with acting_as(Caller.system("cli")):
        rid = re.search(r"sensitive:pii:([0-9a-f]{32})", text).group(1)  # type: ignore[union-attr]
        assert store.vault.read("pii", rid, authorized=lambda _cls: False) is None
        assert store.vault.read("tokenish", rid) is None
        assert store.vault.read("../pii", rid) is None
        assert store.vault.read("pii", "x" * 32) is None


def test_every_vault_write_is_audited(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path, config(), classifier=SentinelClassifier())
    store.raw.put("sessions/note.md", NOTE.encode())
    audit = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert any(r["location"] == "vault" and r["op"] == "put" for r in audit)
    assert PRIVATE not in str(audit) and ROUTED not in str(audit)


def test_stamper_runs_once_per_raw_write_even_without_a_rule(tmp_path: Path, owner: Any) -> None:
    stamper = RecordingStamper()
    store = facade(tmp_path, stamper=stamper)
    store.raw.put("a.md", b"x\n")
    store.raw.put("b.md", b"y\n")
    store.pages.put("p.md", b"z\n")
    assert [r.name for _, r, _ in stamper.seen] == ["a.md", "b.md"]
    assert ANY and ConflictError  # imported for the CAS test above


def test_off_corpus_through_the_facade_writes_the_paths_the_legacy_store_does(
    tmp_path: Path, owner: Any
) -> None:
    from athenaeum import off_corpus

    def cfg(root: Path) -> dict[str, Any]:
        return {
            "off_corpus": {"enabled": True, "adapter": "archive"},
            "storage": {
                "history": "git",
                "adapters": {
                    "archive": {
                        "backing_store": "markdown",
                        "surface_root": str(root),
                        "corpus_policy": {
                            "embedded": False,
                            "recallable": False,
                            "merge_eligible": False,
                        },
                    }
                },
            },
        }

    entry = {"verdict": "same", "at": "2026-02-03"}
    seen: dict[str, dict[str, bytes]] = {}
    for mode in ("legacy", "facade"):
        base = tmp_path / mode
        archive = base / "archive"
        kb = base / "knowledge"
        c = cfg(archive)
        store = None
        if mode == "facade":
            store = open_store(c, kb, create=True, cache_dir=base / "cache")
        if store is not None:
            store.pages.put("notes/a.md", b"x\n", location="archive")
        else:
            (archive / "notes").mkdir(parents=True)
            (archive / "notes" / "a.md").write_bytes(b"x\n")
            kb.mkdir()
        off_corpus.append_verdict_off_corpus(c, kb, entry, at="2026-02-03", store=store)
        assert off_corpus.erase_off_corpus_record(
            c, kb, base / "cache", "notes/a.md", store=store
        )
        seen[mode] = {
            str(p.relative_to(archive)): p.read_bytes() for p in archive.rglob("*") if p.is_file()
        }
    assert seen["legacy"] == seen["facade"]
    assert list(seen["facade"]) == ["_verdicts/2026-02.jsonl"]


@pytest.mark.parametrize(
    "cfg",
    [
        None,
        {},
        {"sensitivity": {"routing": {"enabled": True}}},
        {"storage": {"routes": [{"sensitivity_class": "pii", "to": []}]}},
        {"sensitivity": {"routing": {"enabled": "nope"}}},
        {"storage": {"routes": [{"page_type": "contact", "to": []}]}},
        {
            "storage": {"routes": [{"sensitivity_class": "pii", "to": []}]},
            "librarian": {"hold_unscreened_raw": False},
        },
    ],
)
def test_the_screen_and_the_legacy_hold_agree_on_what_is_configured(cfg: Any) -> None:
    assert screen_mod.rules_configured(cfg) == raw_screening.rules_configured(cfg)
    assert screen_mod.hold_requested(cfg) == raw_screening.hold_requested(cfg)
    assert screen_mod.hold_active(cfg) == raw_screening.hold_active(cfg)
    assert screen_mod.whole_page_types(cfg) == raw_screening.whole_page_types(cfg)
    assert screen_mod.out_of_scope_sources(cfg) == raw_screening._out_of_scope_sources(cfg)
    meta = {"type": "contact"}
    whole = screen_mod.whole_page_types(cfg)
    assert screen_mod.needs_processing(meta, whole) == raw_screening._needs_processing(meta, whole)


def test_an_appended_chunk_is_screened_like_a_put(tmp_path: Path, owner: Any) -> None:
    stamper = RecordingStamper()
    store = facade(tmp_path, config(), classifier=SentinelClassifier(), stamper=stamper)
    log: list[tuple[str, str]] = []
    written = spy(store, log)
    store.raw.append("sessions/log.md", NOTE.encode())
    everything = b"".join(b"".join(chunks) for chunks in written.values())
    assert PRIVATE.encode() not in everything and ROUTED.encode() in b"".join(written["vault"])
    assert len(stamper.seen) == 1 and PRIVATE.encode() not in stamper.seen[0][2]


def test_the_journal_spy_sees_journal_writes(tmp_path: Path, owner: Any) -> None:
    store = facade(tmp_path)
    written = spy(store, [])
    with store.transaction() as txn:
        txn.put("wiki-markdown-embedded", Key("pages", "a.md"), b"plain\n", expect=None)
    assert any(b"plain" in chunk or chunk for chunk in written["<journal>"])
    assert any(b"cGxhaW4K" in chunk for chunk in written["<journal>"])  # base64 of the step


def test_a_transaction_screens_staged_steps_before_anything_is_journalled(
    tmp_path: Path, owner: Any
) -> None:
    import base64

    stamper = RecordingStamper()
    store, root, remote = git_store(tmp_path, classifier=SentinelClassifier(), stamper=stamper)
    log: list[tuple[str, str]] = []
    written = spy(store, log)
    home = "wiki-markdown-embedded"
    with store.transaction() as txn:
        txn.put(home, Key("pages", "people/n.md"), NOTE.encode(), expect=None)
        txn.put(home, Key("raw", "sessions/n.md"), NOTE.encode(), expect=None)
        txn.put(home, Key("quarantine", "_rejected/q.md"), NOTE.encode(), expect=None)
    assert written["<journal>"], "the spy must see the journal"
    private_b64 = base64.b64encode(PRIVATE.encode())[:20]
    for name, chunks in written.items():
        blob = b"".join(chunks)
        assert PRIVATE.encode() not in blob, name
        assert private_b64 not in blob, name
    # vault records came first, the sentinel never reached the home location
    assert log[0] == ("vault", "put")
    assert len(stamper.seen) == 1 and PRIVATE.encode() not in stamper.seen[0][2]
    # a transaction's raw put is as adopted as a facade put
    assert store.raw.unadopted() == []
    assert [x.meta.key.name for x in store.raw.list()] == ["sessions/n.md"]
    store.history(home).snapshot("after the transaction")
    store.sync(home).push()
    for repo in (root, remote):
        assert PRIVATE.encode() not in all_git_objects(repo)
        assert ROUTED.encode() not in all_git_objects(repo)
    assert PRIVATE.encode() not in tree_bytes(root, tmp_path / "cache")


def test_a_move_cannot_carry_an_unadopted_raw_file_into_pages(tmp_path: Path, owner: Any) -> None:
    store, root, remote = git_store(tmp_path, classifier=SentinelClassifier())
    (root / "raw").mkdir(exist_ok=True)
    (root / "raw" / "d.md").write_text(NOTE)
    (root / "README.txt").write_text("other\n")
    with pytest.raises(ScreeningError):
        store.move(store.raw.ref("d.md"), store.pages.ref("d.md"))
    with pytest.raises(ScreeningError):
        store.move(store.raw.ref("d.md"), store.ledgers.ref("d.jsonl"))
    home = store.history("wiki-markdown-embedded")
    home.snapshot("probe")
    store.sync("wiki-markdown-embedded").push()
    for repo in (root, remote):
        assert PRIVATE.encode() not in all_git_objects(repo)
    assert (root / "raw" / "d.md").exists()
    # inside raw, an unadopted file stays unadopted under its new name
    store.move(store.raw.ref("d.md"), store.raw.ref("e.md"))
    assert store.raw.unadopted() == ["e.md"]
    # an adopted one stays adopted
    store.raw.adopt()
    store.move(store.raw.ref("e.md"), store.raw.ref("f.md"))
    assert store.raw.unadopted() == [] and [x.meta.key.name for x in store.raw.list()] == ["f.md"]


@pytest.mark.parametrize("space,name", [("pages", "notes/a.md"), ("queue", "_q.md")])
def test_a_value_split_across_appends_is_screened_whole(
    tmp_path: Path, owner: Any, space: str, name: str
) -> None:
    store, root, remote = git_store(tmp_path, classifier=SentinelClassifier())
    helper = getattr(store, space)
    half = len(PRIVATE) // 2
    helper.append(name, f"- start {PRIVATE[:half]}".encode())
    helper.append(name, f"{PRIVATE[half:]} end\n".encode())
    stored = helper.read(name).decode()
    assert PRIVATE not in stored and "value not stored (discarded)" in stored
    store.history("wiki-markdown-embedded").snapshot("after the appends")
    store.sync("wiki-markdown-embedded").push()
    for repo in (root, remote):
        assert PRIVATE.encode() not in all_git_objects(repo)
    # a later append does not disturb what is already screened
    helper.append(name, b"- more\n")
    assert helper.read(name).decode().endswith("- more\n")
