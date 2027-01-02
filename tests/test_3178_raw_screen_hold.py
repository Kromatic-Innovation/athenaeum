# SPDX-License-Identifier: Apache-2.0
"""Screen raw intake first in a run; hold unscreened raw files out of commits (athenaeum#3178).

All values are synthetic markers.
"""

from __future__ import annotations

import argparse
import gc
import logging
import os
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import (
    raw_screening,
    run_bookkeeping,
    sensitivity,
    sensitivity_routing,
    storage,
)
from athenaeum.config_core import StorageConfigError
from athenaeum.init import init_knowledge_dir
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    Resolved,
    load_config,
    open_store,
    raw_hold,
)
from athenaeum.storage_settings import resolve_hold_unscreened_raw
from tests.conftest import copy_git_tree, disable_git_background_work
from tests.store_support import unopened_store
from tests.test_batch_mode import (
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _store_over,
)

ROUTED = "zz-routed-3178@example.invalid"
DISCARDED = "zz-discarded-3178-token"
FIELD_ROUTED = "zz-field-routed-3178"
RAW_REL = "raw/src/20260101T000000-aaaaaaaa.md"
_NOT_CORPUS = {"embedded": False, "recallable": False, "merge_eligible": False}


class _Crash(BaseException):
    """Stands in for a process killed at an exact point (not an Exception)."""


class _TokenRecognizer:
    name = "tokenish-3178"

    def detect(self, *, text: str, frontmatter: Any) -> list[Any]:
        start = text.find(DISCARDED)
        if start == -1:
            return []
        span = (start, start + len(DISCARDED))
        return [sensitivity.SensitivityMatch(recognizer=self.name, value=DISCARDED, span=span)]


def _cfg(vault: Path, *, hold: bool | None = None, extra_routes: list[dict] | None = None) -> dict:
    cfg: dict[str, Any] = {
        "sensitivity": {
            "routing": {"enabled": True},
            "classes": {
                "tokenish": {
                    "recognizers": ["tokenish-3178"],
                    "read_policy": {"access": "confidential"},
                },
            },
        },
        "storage": {
            "adapters": {
                "vault": {
                    "backing_store": "markdown",
                    "surface_root": str(vault),
                    "corpus_policy": _NOT_CORPUS,
                    "sensitive": True,
                }
            },
            "routes": [
                {"sensitivity_class": "pii", "to": ["vault"]},
                {"sensitivity_class": "tokenish", "to": []},
                *(extra_routes or []),
            ],
        },
    }
    if hold is not None:
        cfg["librarian"] = {"hold_unscreened_raw": hold}
    return cfg


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sensitivity, "_REGISTERED_RECOGNIZERS", dict(sensitivity._REGISTERED_RECOGNIZERS)
    )
    sensitivity.register_recognizer(_TokenRecognizer(), replace=True)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # No model is called: the provider is a stub binary that always fails, so the
    # same thing happens on a host with and without the claude CLI installed.
    stub = tmp_path / "bin" / "claude-stub"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("ATHENAEUM_LLM_PROVIDER", "claude-cli")
    monkeypatch.setenv("ATHENAEUM_CLAUDE_CLI_BIN", str(stub))
    monkeypatch.setattr(raw_screening, "_EMITTED", set())
    monkeypatch.setattr(raw_hold, "EXTRA_RAW_ROOTS", {})
    # The hold is registered per knowledge root, process-wide: drop what a test leaves.
    from athenaeum.storage.backends import git as git_backend

    monkeypatch.setattr(git_backend, "_RAW_HOLDS", {})


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def _kb(tmp_path: Path, cfg: dict | None) -> Path:
    kb = init_knowledge_dir(tmp_path / "kb")
    disable_git_background_work(kb)
    path = kb / "athenaeum.yaml"
    merged = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for key, value in (cfg or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    path.write_text(yaml.safe_dump(merged), encoding="utf-8")
    _git(kb, "add", "-A")
    _git(kb, "commit", "-qm", "config")
    return kb


def _put_raw(kb: Path, text: str, name: str = "20260101T000000-aaaaaaaa.md") -> Path:
    path = kb / "raw" / "src" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _committed(kb: Path, rel: str) -> bool:
    return subprocess.run(
        ["git", "-C", str(kb), "cat-file", "-e", f"HEAD:{rel}"], capture_output=True
    ).returncode == 0


def _all_history(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "log", "--all", "-p", "--format=%H"],
        capture_output=True,
        text=True,
    ).stdout


def _vault_records(vault: Path) -> list[Path]:
    return sorted(vault.rglob("*.md")) if vault.exists() else []


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------


def test_setting_defaults_on_and_is_a_boolean() -> None:
    assert resolve_hold_unscreened_raw(None) is True
    assert resolve_hold_unscreened_raw({}) is True
    assert resolve_hold_unscreened_raw({"librarian": {"hold_unscreened_raw": False}}) is False
    assert resolve_hold_unscreened_raw({"librarian": {"hold_unscreened_raw": True}}) is True
    for bad in ("false", "yes", 0, 1, None, []):
        with pytest.raises(StorageConfigError):
            resolve_hold_unscreened_raw({"librarian": {"hold_unscreened_raw": bad}})


def test_a_non_boolean_setting_fails_the_run(tmp_path: Path) -> None:
    from athenaeum.librarian import run

    cfg = _cfg(tmp_path / "vault")
    cfg["librarian"] = {"hold_unscreened_raw": "no"}
    kb = _kb(tmp_path, cfg)
    assert (
        run(
            _store_over(kb),
            merge_only=True,
        )
        == 1
    )


def test_hold_takes_effect_only_with_a_rule() -> None:
    assert storage.hold_active({}) is False
    assert storage.hold_active({"librarian": {"hold_unscreened_raw": True}}) is False
    assert storage.hold_active({"sensitivity": {"routing": {"enabled": True}}}) is True
    only_route = {"storage": {"routes": []}}
    assert storage.rules_configured(only_route) is False
    assert storage.hold_active(_cfg(Path("v"))) is True
    assert storage.hold_active(_cfg(Path("v"), hold=False)) is False


# ---------------------------------------------------------------------------
# The screening phase
# ---------------------------------------------------------------------------


def test_screening_replaces_the_value_and_writes_the_vault_first(
    open_test_store,
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    cfg = _cfg(vault)
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, f"Mail {ROUTED} and keep {DISCARDED} secret.\n")
    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert report.active and report.screened == 1 and len(report.rewritten) == 1
    text = raw.read_text(encoding="utf-8")
    assert ROUTED not in text and DISCARDED not in text
    assert "[sensitive:pii:" in text and "value not stored" in text
    records = _vault_records(vault)
    assert len(records) == 1 and ROUTED in records[0].read_text(encoding="utf-8")


def test_declared_fields_are_screened(open_test_store, tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    cfg = _cfg(
        vault,
        extra_routes=[{"page_type": "reference", "fields": ["routed_field"], "to": ["vault"]}],
    )
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(
        kb, f"---\ntype: reference\nname: Ref\nrouted_field: {FIELD_ROUTED}\n---\n\nBody.\n"
    )
    raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert FIELD_ROUTED not in raw.read_text(encoding="utf-8")
    assert [FIELD_ROUTED in p.read_text(encoding="utf-8") for p in _vault_records(vault)] == [True]


def _snapshot_bytes(a: Path, b: Path, vault: Path) -> tuple[bytes, bytes, list[bytes]]:
    return (a.read_bytes(), b.read_bytes(), [p.read_bytes() for p in _vault_records(vault)])


def test_screening_is_idempotent_two_runs_identical_bytes(open_test_store, tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    cfg = _cfg(
        vault,
        extra_routes=[{"page_type": "reference", "fields": ["routed_field"], "to": ["vault"]}],
    )
    kb = _kb(tmp_path, cfg)
    a = _put_raw(kb, f"Mail {ROUTED}.\n", "20260101T000000-aaaaaaaa.md")
    b = _put_raw(
        kb,
        f"---\ntype: reference\nname: R\nrouted_field: {FIELD_ROUTED}\n---\n\nMail {ROUTED}.\n",
        "20260101T000001-bbbbbbbb.md",
    )
    raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    first = _snapshot_bytes(a, b, vault)
    second_report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert second_report.rewritten == [] and second_report.already == 2
    assert _snapshot_bytes(a, b, vault) == first
    # With the ledger gone the screen itself is still a no-op on screened text.
    shutil.rmtree(tmp_path / "cache")
    third_report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert third_report.rewritten == [] and third_report.screened == 2
    assert _snapshot_bytes(a, b, vault) == first


def test_no_rule_the_phase_does_nothing(open_test_store, tmp_path: Path) -> None:
    kb = _kb(tmp_path, None)
    raw = _put_raw(kb, f"Mail {ROUTED}.\n")
    before = raw.read_bytes()
    report = raw_screening.screen_raw_intake(open_test_store(kb), {})
    assert report.active is False and report.scanned == 0
    assert raw.read_bytes() == before
    assert not (tmp_path / "cache" / raw_screening.LEDGER_DIRNAME).exists()


# ---------------------------------------------------------------------------
# The hold
# ---------------------------------------------------------------------------


def test_snapshot_leaves_an_unscreened_raw_file_out_and_commits_the_rest(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    (kb / "wiki" / "note.md").write_text("plain page\n", encoding="utf-8")
    sha = open_store(cfg, kb).snapshot("snap")
    assert sha is not None
    assert _committed(kb, "wiki/note.md") and not _committed(kb, RAW_REL)
    assert ROUTED not in _all_history(kb)
    assert RAW_REL in _git(kb, "status", "--porcelain", "-uall")


def test_a_snapshot_with_only_held_changes_makes_no_commit(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    head = _git(kb, "rev-parse", "HEAD")
    assert open_store(cfg, kb).snapshot("snap") is None
    assert _git(kb, "rev-parse", "HEAD") == head


def test_after_screening_the_snapshot_commits_the_screened_text(
    open_test_store,
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, f"Mail {ROUTED}.\n")
    raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert open_store(cfg, kb).snapshot("snap") is not None
    assert _git(kb, "show", f"HEAD:{RAW_REL}") == raw.read_text(encoding="utf-8")
    assert ROUTED not in _all_history(kb)


def test_a_file_rewritten_by_another_program_after_screening_is_held_again(
    open_test_store,
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, "nothing sensitive\n")
    raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    open_store(cfg, kb).snapshot("snap")
    raw.write_text(f"now with {ROUTED}\n", encoding="utf-8")
    assert open_store(cfg, kb).snapshot("snap again") is None
    assert ROUTED not in _all_history(kb)


def test_a_file_staged_by_something_else_is_taken_back_out(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    (kb / "wiki" / "note.md").write_text("plain\n", encoding="utf-8")
    _git(kb, "add", "-A")
    assert open_store(cfg, kb).snapshot("snap") is not None
    assert not _committed(kb, RAW_REL) and ROUTED not in _all_history(kb)


def test_a_path_with_glob_characters_is_matched_literally(open_test_store, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n", "a[1]*.md")
    _put_raw(kb, "plain\n", "b.md")
    raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n", "a[2]*.md")
    open_store(cfg, kb).snapshot("snap")
    assert _committed(kb, "raw/src/a[1]*.md") and _committed(kb, "raw/src/b.md")
    assert not _committed(kb, "raw/src/a[2]*.md")


def test_the_retirement_snapshot_commits_screened_text_and_skips_unscreened(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum.retire import _commit_paths_if_staged

    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    screened = _put_raw(kb, f"Mail {ROUTED}.\n", "20260101T000000-aaaaaaaa.md")
    raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    unscreened = _put_raw(kb, f"Mail {ROUTED}.\n", "20260101T000001-bbbbbbbb.md")
    open_store(cfg, kb)  # registers the hold
    rels = [str(p.relative_to(kb)) for p in (screened, unscreened)]
    assert _commit_paths_if_staged(open_test_store(kb), rels, "provenance") is True
    assert _committed(kb, rels[0]) and not _committed(kb, rels[1])
    assert ROUTED not in _all_history(kb)
    assert _commit_paths_if_staged(open_test_store(kb), [rels[1]], "provenance") is False


def test_hold_off_stages_raw_files_as_today_and_names_them(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    assert open_store(cfg, kb).snapshot("snap") is not None
    assert _committed(kb, RAW_REL)


def test_unscreenable_files_are_named_with_the_hold_off_and_counted_with_it_on(
    open_test_store,
    tmp_path: Path,
) -> None:
    for hold in (False, True):
        sub = tmp_path / f"h{hold}"
        sub.mkdir()
        cfg = _cfg(
            sub / "vault",
            hold=hold,
            extra_routes=[{"page_type": "secret_page", "to": ["vault"]}],
        )
        kb = _kb(sub, cfg)
        _put_raw(kb, "no declared type here\n")
        report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
        assert report.needs_processing == [RAW_REL]
        fields = report.profile_fields()
        if hold:
            assert fields["held"] == 1
            assert open_store(cfg, kb).snapshot("snap") is None
            assert not _committed(kb, RAW_REL)
        else:
            assert RAW_REL in str(fields["unscreened_staged"])
            assert open_store(cfg, kb).snapshot("snap") is not None
            assert _committed(kb, RAW_REL)


def test_processing_releases_a_file_that_could_not_be_screened(
    open_test_store,
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path / "vault", extra_routes=[{"page_type": "secret_page", "to": ["vault"]}])
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, "no declared type here\n")
    raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert open_store(cfg, kb).snapshot("snap") is None
    assert raw_screening.mark_processed(open_test_store(kb), cfg, raw) is True
    assert open_store(cfg, kb).snapshot("snap") is not None
    assert _committed(kb, RAW_REL)


def test_a_failed_screen_is_not_released_by_processing(open_test_store, tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.write_text("a file where the vault must go", encoding="utf-8")
    cfg = _cfg(vault, extra_routes=[{"page_type": "secret_page", "to": ["vault"]}])
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, f"---\ntype: note\n---\nMail {ROUTED}.\n")
    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert report.failed == [RAW_REL]
    assert raw_screening.mark_processed(open_test_store(kb), cfg, raw) is False
    assert open_store(cfg, kb).snapshot("snap") is None


def test_shared_store_intake_answers_and_operational_sources_are_not_held(
    open_test_store,
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path / "vault")
    cfg["librarian"] = {"non_intake_sources": ["toollogs"]}
    kb = _kb(tmp_path, cfg)
    for rel in ("raw/_stores/team/m.md", "raw/answers/a.md", "raw/toollogs/l.md"):
        p = kb / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"Mail {ROUTED}.\n", encoding="utf-8")
    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert report.scanned == 0
    assert open_store(cfg, kb).snapshot("snap") is not None
    for rel in ("raw/_stores/team/m.md", "raw/answers/a.md", "raw/toollogs/l.md"):
        assert _committed(kb, rel)


def test_a_symlinked_raw_path_is_neither_screened_nor_held(open_test_store, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "x.md").write_text(f"Mail {ROUTED}.\n", encoding="utf-8")
    (kb / "raw" / "linked").symlink_to(target, target_is_directory=True)
    assert raw_screening.screen_raw_intake(open_test_store(kb), cfg).scanned == 0
    assert open_store(cfg, kb).snapshot("snap") is not None
    assert _committed(kb, "raw/linked")


def _raw(path: Path) -> Any:
    """The raw intake of the store over *path*, as a run hands it to the screen."""
    return Resolved(unopened_store(path), DEFAULT_ADAPTER_NAME)


def test_a_raw_root_elsewhere_in_the_repository_is_screened_and_held(
    open_test_store,
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    custom = kb / "intake" / "raw" / "src"
    custom.mkdir(parents=True)
    path = custom / "n.md"
    path.write_text(f"Mail {ROUTED}.\n", encoding="utf-8")
    raw_screening.register_raw_root(open_test_store(kb), _raw(kb / "intake"))
    open_store(cfg, kb)
    assert open_store(cfg, kb).snapshot("snap") is None  # held before it is screened
    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg, raw=_raw(kb / "intake"))
    assert len(report.rewritten) == 1 and ROUTED not in path.read_text(encoding="utf-8")
    assert open_store(cfg, kb).snapshot("snap") is not None
    assert _committed(kb, "intake/raw/src/n.md") and ROUTED not in _all_history(kb)
    assert raw_screening._prefixes(open_test_store(kb)) == ["raw", "intake/raw"]
    # Outside the repository: ignored.
    raw_screening.register_raw_root(open_test_store(kb), _raw(tmp_path))
    assert raw_screening._prefixes(open_test_store(kb)) == ["raw", "intake/raw"]


def test_history_none_still_rewrites_raw_files(open_test_store, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault")
    cfg["storage"]["history"] = "none"
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, f"Mail {ROUTED}.\n")
    raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert ROUTED not in raw.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# No rule: nothing changes
# ---------------------------------------------------------------------------


def test_no_rule_every_commit_is_byte_identical_to_a_plain_add_all(tmp_path: Path) -> None:
    kb_a = _kb(tmp_path / "a", None) if (tmp_path / "a").mkdir() is None else None
    assert kb_a is not None
    _put_raw(kb_a, f"Mail {ROUTED}.\n")
    (kb_a / "wiki" / "note.md").write_text("plain\n", encoding="utf-8")
    kb_b = tmp_path / "b" / "kb"
    kb_b.parent.mkdir()
    copy_git_tree(kb_a, kb_b)
    open_store({}, kb_a).snapshot("snap")
    _git(kb_b, "add", "-A")
    _git(kb_b, "commit", "-qm", "snap")
    assert _git(kb_a, "rev-parse", "HEAD^{tree}") == _git(kb_b, "rev-parse", "HEAD^{tree}")
    assert _committed(kb_a, RAW_REL)


def test_the_hold_outlives_the_store_it_was_registered_for(tmp_path: Path) -> None:
    """athenaeum#3919: the hold keeps no store, so it holds a file back once none is open."""
    from athenaeum.storage import has_raw_hold
    from athenaeum.storage.backends import git as git_backend

    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    store = unopened_store(kb)
    raw_screening.install_raw_hold(cfg, store)
    del store
    assert has_raw_hold(kb)
    hold = git_backend._raw_hold_for(kb)
    assert hold is not None and hold(kb, [RAW_REL]) == [RAW_REL]
    raw_screening.install_raw_hold(None, unopened_store(kb))
    assert has_raw_hold(kb)  # a caller with no configuration undoes nothing
    raw_screening.install_raw_hold({}, unopened_store(kb))
    assert not has_raw_hold(kb)


def test_hold_registered_only_with_a_rule(tmp_path: Path) -> None:
    from athenaeum.storage.backends import git as git_backend

    kb = _kb(tmp_path, None)
    open_store({}, kb)
    assert git_backend._RAW_HOLDS == {}
    open_store(_cfg(tmp_path / "vault"), kb)
    assert kb.resolve() in git_backend._RAW_HOLDS
    open_store({}, kb)  # a config with no rule withdraws it
    assert git_backend._RAW_HOLDS == {}


# ---------------------------------------------------------------------------
# Crash tests (hold on)
# ---------------------------------------------------------------------------


def test_crash_after_the_vault_write_before_the_raw_rewrite_converges(
    open_test_store,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    cfg = _cfg(vault)
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, f"Mail {ROUTED}.\n")
    original = raw.read_bytes()

    def _boom(*_a: Any, **_k: Any) -> None:
        raise _Crash

    with monkeypatch.context() as m:
        m.setattr(raw_screening, "atomic_write_text", _boom)
        with pytest.raises(_Crash):
            raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert raw.read_bytes() == original and len(_vault_records(vault)) == 1
    assert open_store(cfg, kb).snapshot("snap") is None  # still held
    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert report.screened == 1
    assert len(_vault_records(vault)) == 1  # converged on the same record
    assert ROUTED not in raw.read_text(encoding="utf-8")
    open_store(cfg, kb).snapshot("snap")
    assert ROUTED not in _all_history(kb) and _committed(kb, RAW_REL)


def test_crash_after_the_rewrite_before_any_commit_loses_nothing_commits_nothing_unscreened(
    open_test_store,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    cfg = _cfg(vault)
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, f"Mail {ROUTED}.\n")

    def _boom(*_a: Any, **_k: Any) -> None:
        raise _Crash

    with monkeypatch.context() as m:
        m.setattr(raw_screening, "_save_ledger", _boom)
        with pytest.raises(_Crash):
            raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert ROUTED not in raw.read_text(encoding="utf-8")  # the rewrite landed
    assert [ROUTED in p.read_text(encoding="utf-8") for p in _vault_records(vault)] == [True]
    # Not marked, so not trusted: nothing is committed from it.
    assert open_store(cfg, kb).snapshot("snap") is None
    assert not _committed(kb, RAW_REL) and ROUTED not in _all_history(kb)
    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert report.rewritten == [] and report.screened == 1
    assert len(_vault_records(vault)) == 1
    open_store(cfg, kb).snapshot("snap")
    assert _committed(kb, RAW_REL) and ROUTED not in _all_history(kb)


def test_a_failed_vault_write_leaves_the_file_untouched_unscreened_uncommitted_and_reported(
    open_test_store,
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.write_text("a file where the vault directory must go", encoding="utf-8")
    cfg = _cfg(vault)
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, f"Mail {ROUTED}.\n")
    original = raw.read_bytes()
    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert report.failed == [RAW_REL] and report.rewritten == []
    assert report.profile_fields()["failed"] == 1
    assert raw.read_bytes() == original
    assert open_store(cfg, kb).snapshot("snap") is None
    assert not _committed(kb, RAW_REL) and ROUTED not in _all_history(kb)


# ---------------------------------------------------------------------------
# The stuck-file ledger across the rewrite
# ---------------------------------------------------------------------------


def test_the_stuck_ledger_counts_a_rewritten_file_as_the_same_file(
    open_test_store,
    tmp_path: Path, content_reader
) -> None:
    from athenaeum.models import RawFile

    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    raw_path = _put_raw(kb, f"Mail {ROUTED}.\n")

    def _raw() -> RawFile:
        return RawFile(path=raw_path, source="src", timestamp="", uuid8="", reader=content_reader)

    ledger = run_bookkeeping.load_stuck_ledger(open_test_store(kb))
    run_bookkeeping.record_stuck_failure(ledger, _raw(), error="E", action="a", threshold=5)
    run_bookkeeping.write_stuck_ledger(open_test_store(kb), ledger)
    quarantine = {"src/" + raw_path.name: {
        "hash": run_bookkeeping.quarantine_content_hash(_raw(), bound="llm_calls"),
        "violations": 1,
    }}
    run_bookkeeping.write_quarantine_candidates(open_test_store(kb), quarantine)

    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert len(report.rewritten) == 1
    run_bookkeeping.rekey_content_records(open_test_store(kb), report.rewritten)

    ledger = run_bookkeeping.load_stuck_ledger(open_test_store(kb))
    entry = run_bookkeeping.record_stuck_failure(ledger, _raw(), error="E", action="a", threshold=2)
    assert ledger["src/" + raw_path.name]["failures"] == 2
    assert entry is not None  # crossed the threshold: it was counted as the same file
    q = run_bookkeeping.load_quarantine_candidates(open_test_store(kb))["src/" + raw_path.name]
    assert q["hash"] == run_bookkeeping.quarantine_content_hash(_raw(), bound="llm_calls")


# ---------------------------------------------------------------------------
# A full run
# ---------------------------------------------------------------------------


def _bare_remote(tmp_path: Path, kb: Path) -> Path:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    _git(kb, "remote", "add", "origin", str(bare))
    _git(kb, "push", "-q", "-u", "origin", "HEAD")
    return bare


def _summary_segment(caplog: pytest.LogCaptureFixture) -> str:
    for rec in caplog.records:
        msg = rec.getMessage()
        if "librarian-run-summary" in msg and "raw-screen" in msg:
            return msg
    return ""


def test_sentinel_with_the_hold_on_reaches_no_commit_of_either_repository(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.librarian import run

    vault = tmp_path / "vault"
    cfg = _cfg(vault)
    kb = _kb(tmp_path, cfg)
    bare = _bare_remote(tmp_path, kb)
    _put_raw(kb, f"Mail {ROUTED} and {DISCARDED}.\n")  # written straight into raw intake
    caplog.set_level(logging.INFO)
    run(
        _store_over(kb),
        push_after_run=True,
    )
    assert ROUTED not in _all_history(kb) and DISCARDED not in _all_history(kb)
    assert ROUTED not in _all_history(bare) and DISCARDED not in _all_history(bare)
    assert _git(kb, "rev-parse", "HEAD") == _git(bare, "rev-parse", "HEAD")  # the push happened
    assert [ROUTED in p.read_text(encoding="utf-8") for p in _vault_records(vault)] == [True]
    assert _committed(kb, RAW_REL)  # the screened text was committed


def test_sentinel_with_the_hold_off_and_a_failing_vault_commits_the_file_and_names_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.librarian import run

    vault = tmp_path / "vault"
    vault.write_text("a file where the vault directory must go", encoding="utf-8")
    cfg = _cfg(vault, hold=False)
    kb = _kb(tmp_path, cfg)
    _bare_remote(tmp_path, kb)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    caplog.set_level(logging.INFO)
    run(
        _store_over(kb),
        push_after_run=True,
    )
    assert ROUTED in _git(kb, "show", f"HEAD:{RAW_REL}")
    assert f"unscreened_staged={RAW_REL}" in _summary_segment(caplog)


def test_run_summary_counts_held_files(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from athenaeum.librarian import run

    cfg = _cfg(tmp_path / "vault", extra_routes=[{"page_type": "secret_page", "to": ["vault"]}])
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, "no declared type here\n")
    caplog.set_level(logging.INFO)
    run(_store_over(kb))
    segment = _summary_segment(caplog)
    assert "raw-screen" in segment and "held=1" in segment


def test_a_run_with_no_rule_commits_raw_files_untouched_and_reports_no_phase(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.librarian import run

    kb = _kb(tmp_path, None)
    raw = _put_raw(kb, f"Mail {ROUTED}.\n")
    original = raw.read_bytes()
    caplog.set_level(logging.INFO)
    run(_store_over(kb))
    assert raw.read_bytes() == original
    assert _git(kb, "show", f"HEAD:{RAW_REL}") == original.decode("utf-8")
    assert _summary_segment(caplog) == ""
    assert not (tmp_path / "cache" / raw_screening.LEDGER_DIRNAME).exists()


def test_screening_runs_before_the_first_snapshot_of_a_run(tmp_path: Path) -> None:
    from athenaeum.librarian import run

    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    head = _git(kb, "rev-parse", "HEAD").strip()
    run(
        _store_over(kb),
        merge_only=True,
    )
    assert ROUTED not in _all_history(kb)
    log = _git(kb, "log", "--format=%s", f"{head}..HEAD")
    assert "pre-processing snapshot" in log or log == ""


# ---------------------------------------------------------------------------
# The notice, the warnings, status, doctor
# ---------------------------------------------------------------------------


def _git_tree(tmp_path: Path, cfg: dict) -> Path:
    return _kb(tmp_path, cfg)


def test_notice_with_the_hold_on(open_test_store, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _git_tree(tmp_path, cfg)
    messages = raw_screening.hold_messages(cfg, open_test_store(kb))
    assert [m.kind for m in messages] == ["notice", "warning"]
    assert messages[0].text == raw_screening.NOTICE_TEXT
    assert "not snapshotted before they are processed" in messages[0].text
    assert "kept only in their vault, or nowhere for a discard" in messages[0].text
    assert messages[1].text == raw_screening.REACH_TEXT  # raw sits inside a git working tree


def test_warning_with_the_hold_off_and_raw_in_a_git_tree(open_test_store, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _git_tree(tmp_path, cfg)
    texts = [m.text for m in raw_screening.hold_messages(cfg, open_test_store(kb))]
    assert texts == [raw_screening.HOLD_OFF_WARNING_TEXT, raw_screening.REACH_TEXT]
    assert "can leak into that history" in texts[0]


def test_no_hold_off_warning_when_raw_has_no_history_and_the_reach_line_still_applies(
    open_test_store,
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = tmp_path / "plain"
    (kb / "raw").mkdir(parents=True)
    texts = [m.text for m in raw_screening.hold_messages(cfg, open_test_store(kb))]
    assert texts == [raw_screening.REACH_TEXT]  # not a git repository


def test_no_messages_without_a_rule(open_test_store, tmp_path: Path) -> None:
    kb = _kb(tmp_path, None)
    assert raw_screening.hold_messages({}, open_test_store(kb)) == []


def test_the_rule_load_path_prints_once_per_process(
    open_test_store,
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    caplog.set_level(logging.WARNING)
    raw_screening.emit_hold_messages(cfg, open_test_store(kb))
    raw_screening.emit_hold_messages(cfg, open_test_store(kb))
    texts = [r.getMessage() for r in caplog.records]
    assert texts.count(raw_screening.NOTICE_TEXT) == 1


def test_a_run_prints_the_notice_when_the_rule_is_loaded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.librarian import run

    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    caplog.set_level(logging.WARNING)
    run(
        _store_over(kb),
        merge_only=True,
    )
    assert raw_screening.NOTICE_TEXT in [r.getMessage() for r in caplog.records]


def test_storage_status_prints_the_same_text(
    open_test_store,
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum._cmd_storage import cmd_storage

    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    assert cmd_storage(argparse.Namespace(storage_target="status", path=kb, json=False)) == 0
    captured = capsys.readouterr()
    messages = raw_screening.hold_messages(load_config(kb), open_test_store(kb))
    for message in messages:
        stream = captured.out if message.kind == "notice" else captured.err
        assert message.text in stream


def test_status_changes_nothing(tmp_path: Path) -> None:
    from athenaeum._cmd_storage import cmd_storage

    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    before = _git(kb, "status", "--porcelain")
    cmd_storage(argparse.Namespace(storage_target="status", path=kb, json=False))
    assert _git(kb, "status", "--porcelain") == before


def test_doctor_lists_committed_raw_files_by_path_and_class_only(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED} and {DISCARDED}.\n")
    open_store(cfg, kb).snapshot("snap")  # hold off: committed as is
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn"
    assert RAW_REL in result.detail and "pii" in result.detail and "tokenish" in result.detail
    assert ROUTED not in result.detail and DISCARDED not in result.detail
    assert ROUTED not in result.fix


def test_doctor_is_ok_when_no_committed_raw_file_holds_a_value(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault")
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    open_store(cfg, kb).snapshot("snap")
    assert doctor.check_raw_values_in_history(cfg, open_test_store(kb)).status == "ok"
    assert doctor.check_raw_values_in_history({}, open_test_store(kb)).status == "ok"


# ---------------------------------------------------------------------------
# The doctor row reads history in bulk (athenaeum#4504)
# ---------------------------------------------------------------------------


@pytest.fixture
def git_starts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The git command lines this process starts, without the runner's ``-c`` options."""
    started: list[str] = []

    class Recording(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            argv = [str(a) for a in args] if isinstance(args, (list, tuple)) else [str(args)]
            if Path(argv[0]).name == "git":
                while argv[1:2] == ["-c"]:
                    del argv[1:3]
                started.append(" ".join(argv))
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    return started


@contextmanager
def _counting(git_starts: list[str]) -> Iterator[None]:
    """Count from here, with every dropped store already collected and none collected here.

    The first access check after the collector takes a dropped store opens it again, once,
    and that starts git: when the collector runs must not decide what is counted.
    """
    was_on = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        git_starts.clear()
        yield
    finally:
        if was_on:
            gc.enable()


def _one_file_at_a_time(cfg: dict, store: storage.StorageFacade) -> list[tuple[str, list[str]]]:
    """What ``committed_raw_with_values`` did before athenaeum#4504: one read per file."""
    root = Path(store.directory())
    prefixes = raw_hold.prefixes_at(root)
    excluded = raw_hold.out_of_scope_sources(cfg)
    repo = storage.repository(root)
    assert repo is not None
    found: list[tuple[str, list[str]]] = []
    modules: set[str] = set()
    files = [p for prefix in prefixes for p in repo.committed_files(prefix, modules=modules)]
    for rel in sorted([*files, *modules]):
        if not raw_hold.in_scope(rel, excluded, prefixes):
            continue
        if rel in modules:
            found.append((rel, [raw_screening.MODULE_CLASS]))
            continue
        try:
            raw = repo.read_path_at(rel, "HEAD")
        except storage.HistoryError:
            found.append((rel, [raw_screening.UNREAD_CLASS]))
            continue
        except PermissionError:
            found.append((rel, [raw_screening.REFUSED_CLASS]))
            continue
        text = "" if raw is None else raw.decode("utf-8", errors="replace")
        classes = sensitivity_routing.routed_classes_in(text, config=cfg) if text else []
        if classes:
            found.append((rel, classes))
    return found


def _mixed_history(kb: Path) -> None:
    """Commit raw files of every kind the row has to tell apart, most holding a value."""
    held = f"Mail {ROUTED}.\n"
    folder = _put_raw(kb, held, "a-plain.md").parent
    _put_raw(kb, "nothing to see\n", "b-clean.md")
    _put_raw(kb, "", "c-empty.md")
    (folder / "d-not-utf8.md").write_bytes(b"\xff\xfe " + DISCARDED.encode() + b"\x00\r\n")
    _put_raw(kb, held, "e-new\nline.md")
    _put_raw(kb, held, "f-return.md\r")
    _put_raw(kb, held, "g spaces 'and' \"quotes\" [x]*.md")
    _put_raw(kb, f"{'0' * 40} blob 3\nabc\n{'0' * 40} missing\n{held.rstrip()}", "h-header.md")
    _put_raw(kb, held, "i-deleted.md")
    (folder / "j-link.md").symlink_to(DISCARDED)
    _put_raw(kb, held, "k-broken.fail")
    _put_raw(kb, "the filter adds the value\n", "l-grows.up")
    _put_raw(kb, held + "x" * 5000, "m-shrinks.down")
    _put_raw(kb, held, "z-last.md")
    # The link matches a filter too: git filters what it checks out as a file, never a link.
    (kb / ".gitattributes").write_text(
        "*.up filter=up\n*.down filter=down\n*.fail filter=broken\nj-link.md filter=down\n",
        encoding="utf-8",
    )
    _git(kb, "config", "filter.up.smudge", f"cat; echo {DISCARDED}")
    _git(kb, "config", "filter.down.smudge", "cat >/dev/null; echo gone")
    _git(kb, "add", "-f", "-A", "--", "raw", ".gitattributes")
    blob = _git(kb, "rev-parse", ":raw/src/a-plain.md").strip()
    commit = _git(kb, "rev-parse", "HEAD").strip()
    entries = f"160000 {commit}\traw/src/n-module\x00100644 {blob}\traw/src/o-".encode()
    subprocess.run(
        ["git", "-C", str(kb), "update-index", "-z", "--index-info"],
        input=entries + b"\xe9.md\0",  # a name that is not UTF-8
        check=True,
    )
    _git(kb, "commit", "-qm", "raw")
    (folder / "i-deleted.md").unlink()
    _put_raw(kb, held, "p-staged-only.md")
    _git(kb, "add", "-f", "--", "raw/src/p-staged-only.md")
    # Last: with it set, git cannot add anything while it re-checks that file.
    _git(kb, "config", "filter.broken.smudge", "false")
    _git(kb, "config", "filter.broken.required", "true")


def test_the_row_starts_the_same_git_processes_for_few_and_many_raw_files(
    open_test_store,
    tmp_path: Path,
    git_starts: list[str],
) -> None:
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    store = open_test_store(kb)

    def starts_with(total: int) -> list[str]:
        for number in range(total):
            _put_raw(kb, f"Mail {ROUTED}.\n", f"{number:04}.md")
        _git(kb, "add", "-A")
        _git(kb, "commit", "-qm", f"{total} files")
        with _counting(git_starts):
            assert len(raw_screening.committed_raw_with_values(cfg, store)) == total
        return [" ".join(line.split()[:3]) for line in git_starts]

    starts_with(2)  # a store the setup dropped is opened again here, once
    few = starts_with(3)
    many = starts_with(60)
    assert few == many, "the number of git processes must not follow the number of raw files"
    assert len(many) <= 6, many


def test_the_row_reports_what_reading_one_file_at_a_time_reported(
    open_test_store,
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _mixed_history(kb)
    store = open_test_store(kb)
    found = raw_screening.committed_raw_with_values(cfg, store)
    assert found == _one_file_at_a_time(cfg, store)
    assert {path.removeprefix("raw/src/") for path, _ in found} == {
        "a-plain.md",
        "d-not-utf8.md",
        "e-new\nline.md",
        "f-return.md\r",
        "g spaces 'and' \"quotes\" [x]*.md",
        "h-header.md",
        "i-deleted.md",
        "j-link.md",
        "k-broken.fail",  # its filter fails: not read, and said so (athenaeum#4508)
        "l-grows.up",
        "n-module",  # a submodule: its files are not in this history (athenaeum#4600)
        "o-\udce9.md",  # a name that is not UTF-8 is read too
        "z-last.md",
    }


def test_the_row_reports_a_refused_file_and_still_reads_the_others(
    open_test_store,
    tmp_path: Path,
) -> None:
    """A file gone from the working tree cannot be placed in a location, so the whole
    repository is asked about, and a caller who may not read all of it is refused."""
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _mixed_history(kb)
    store = open_test_store(kb)
    with acting_as(Caller.system("serve")):
        found = raw_screening.committed_raw_with_values(cfg, store)
        assert found == _one_file_at_a_time(cfg, store)
    classes = dict(found)
    assert classes["raw/src/i-deleted.md"] == [raw_screening.REFUSED_CLASS]
    assert classes["raw/src/a-plain.md"] == classes["raw/src/z-last.md"] == ["pii"]


def test_the_row_is_empty_in_a_repository_with_no_commit(open_test_store, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    shutil.rmtree(kb / ".git")
    _git(kb, "init", "-q")
    _put_raw(kb, f"Mail {ROUTED}.\n")
    _git(kb, "add", "-f", "-A")
    assert raw_screening.committed_raw_with_values(cfg, open_test_store(kb)) == []


def test_no_doctor_row_starts_git_once_per_file(
    open_test_store,
    tmp_path: Path,
    git_starts: list[str],
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    (tmp_path / "claude").mkdir()

    def starts_with(total: int) -> list[str]:
        for number in range(total):
            _put_raw(kb, f"Mail {ROUTED}.\n", f"{number:04}.md")
            page = kb / "wiki" / f"page-{number:04}.md"
            page.write_text(f"---\nname: Page {number}\n---\nText.\n", encoding="utf-8")
        _git(kb, "add", "-A")
        _git(kb, "commit", "-qm", f"{total} files")
        with _counting(git_starts):
            results = doctor.run_checks(
                open_test_store(kb),
                cache_dir=tmp_path / "cache",
                claude_config_dir=tmp_path / "claude",
                fetch=lambda url, timeout: b"{}",
                home=tmp_path,
            )
        row = next(r for r in results if r.name == "raw_values_in_history")
        assert row.status == "warn" and row.detail.startswith(f"{total} committed raw file(s)")
        return [" ".join(line.split()[:3]) for line in git_starts]

    starts_with(3)  # what a process looks up once is looked up here
    assert starts_with(4) == starts_with(40)


def test_config_reference_documents_the_setting() -> None:
    raw = (Path(__file__).resolve().parent.parent / "docs/reference/configuration.md").read_text(
        encoding="utf-8"
    )
    text = " ".join(raw.split())
    assert "librarian.hold_unscreened_raw" in text
    for message in (
        raw_screening.NOTICE_TEXT,
        raw_screening.HOLD_OFF_WARNING_TEXT,
        raw_screening.REACH_TEXT,
    ):
        assert message in text
    for fact in ("raw/_stores/", "raw/answers/", "storage.history: none", "sync client"):
        assert fact in text


def test_a_held_correction_batch_is_removed_with_an_undo_copy_and_never_committed(
    open_test_store,
    tmp_path: Path,
) -> None:
    """athenaeum#3618: a batch the hold keeps out of history that screening cannot adopt
    is copied to the undo area and removed, not left on disk; it is never committed."""
    import os

    from athenaeum.corrections import retire_batch
    from athenaeum.storage import facade_for, restore_undo

    cfg = _cfg(tmp_path / "vault", extra_routes=[{"page_type": "secret_page", "to": ["vault"]}])
    kb = _kb(tmp_path, cfg)
    batch = _put_raw(kb, "no declared type here\n")
    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert report.needs_processing == [RAW_REL]
    assert open_store(cfg, kb).snapshot("snap") is None  # held: not committable
    head = _git(kb, "rev-parse", "HEAD")

    assert retire_batch(facade_for(kb), batch) is True

    assert not batch.exists()
    assert not _committed(kb, RAW_REL) and "no declared type here" not in _all_history(kb)
    assert _git(kb, "rev-parse", "HEAD") == head
    entries = sorted((Path(os.environ["ATHENAEUM_CACHE_DIR"]) / "undo").glob("*.undo"))
    assert len(entries) == 1
    restore_undo(facade_for(kb, cfg), entries[0].stem, cache_dir=entries[0].parent.parent)
    assert batch.read_bytes() == b"no declared type here\n"


# ---------------------------------------------------------------------------
# A route that names several destinations fails closed (athenaeum#3526)
# ---------------------------------------------------------------------------

_TWO = {"page_type": "person", "fields": ["emails"], "to": ["vault", "vault_b"]}
_PERSON_NOTE = "---\ntype: person\nname: Alex\nemails: [alex@example.org]\n---\nbody\n"


def _multi_cfg(tmp_path: Path) -> dict:
    cfg = _cfg(tmp_path / "vault", extra_routes=[_TWO])
    cfg["storage"]["adapters"]["vault_b"] = {
        "backing_store": "markdown",
        "surface_root": str(tmp_path / "vault_b"),
        "corpus_policy": _NOT_CORPUS,
        "sensitive": True,
    }
    return cfg


def test_a_multi_destination_config_leaves_the_raw_file_held_and_unchanged(
    open_test_store,
    tmp_path: Path,
) -> None:
    cfg = _multi_cfg(tmp_path)
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, _PERSON_NOTE)
    original = raw.read_bytes()
    report = raw_screening.screen_raw_intake(open_test_store(kb), cfg)
    assert report.rewritten == [] and report.screened == 0
    assert report.unscreened == [RAW_REL]
    assert raw.read_bytes() == original
    assert not (tmp_path / "vault").exists() and not (tmp_path / "vault_b").exists()


def test_whole_page_type_hold_does_not_lapse_on_a_multi_destination_config(
    tmp_path: Path,
) -> None:
    cfg = _multi_cfg(tmp_path)
    cfg["storage"]["routes"].append({"page_type": "diary", "to": ["vault", "vault_b"]})
    whole = raw_screening.whole_page_types(cfg)
    for said in ("type: diary", "type: note", "topic: x"):
        assert raw_screening._needs_processing(f"---\n{said}\n---\n", "s/n.md", whole)
    from athenaeum.storage import screen

    note = "---\ntype: note\n---\n"
    assert screen.needs_processing(note, "s/n.md", screen.whole_page_types(cfg))


# ---------------------------------------------------------------------------
# A row that could not look never says ok (athenaeum#4508)
# ---------------------------------------------------------------------------


def _committed_value(tmp_path: Path) -> tuple[dict, Path]:
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    _git(kb, "add", "-f", "-A", "--", "raw")
    _git(kb, "commit", "-qm", "raw")
    return cfg, kb


def _object(kb: Path, rev: str) -> Path:
    oid = _git(kb, "rev-parse", rev).strip()
    return kb / ".git" / "objects" / oid[:2] / oid[2:]


def _lose_object(rev: str) -> Any:
    def damage(kb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _object(kb, rev).unlink()

    return damage


def _close_object(kb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _object(kb, f"HEAD:{RAW_REL}")
    path.chmod(0)
    if os.access(path, os.R_OK):
        pytest.skip("this user can read a file with no read permission")


def _write_ref(text: str) -> Any:
    def damage(kb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        name = _git(kb, "symbolic-ref", "HEAD").strip()
        (kb / ".git" / name).write_text(text, encoding="utf-8")

    return damage


def _remove_branch_file(kb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (kb / ".git" / _git(kb, "symbolic-ref", "HEAD").strip()).unlink()


def _no_git(kb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(kb / "no-such-folder"))


def _time_out(kb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum.storage.backends import gitexec

    monkeypatch.setattr(gitexec, "DEFAULT_TIMEOUT", 0.000001)


@pytest.mark.parametrize(
    ("damage", "named"),
    [
        (_lose_object(f"HEAD:{RAW_REL}"), f"1 committed raw file(s) could not be read: {RAW_REL}"),
        (_close_object, f"1 committed raw file(s) could not be read: {RAW_REL}"),
        (_lose_object("HEAD:raw/src"), "could not list what is committed under: raw"),
        (_lose_object("HEAD"), "could not list what is committed under: raw"),
        (_write_ref(""), "could not list what is committed under: raw"),
        (_write_ref("nonsense\n"), "could not list what is committed under: raw"),
        (_no_git, "could not list what is committed under: raw"),
        (_remove_branch_file, "could not list what is committed under: raw"),
        (_time_out, "could not list what is committed under: raw"),
    ],
    ids=[
        "missing-file-object",
        "file-object-not-readable",
        "missing-folder-object",
        "missing-commit",
        "empty-branch-file",
        "garbage-branch-file",
        "no-git",
        "removed-branch-file",
        "timeout",
    ],
)
def test_doctor_is_not_ok_when_git_cannot_read_what_is_committed(
    open_test_store,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: Any,
    named: str,
) -> None:
    from athenaeum import doctor

    cfg, kb = _committed_value(tmp_path)
    store = open_test_store(kb)
    damage(kb, monkeypatch)
    result = doctor.check_raw_values_in_history(cfg, store)
    assert result.status == "warn"
    assert named in result.detail
    assert "hold a routed or discarded value" not in result.detail
    assert ROUTED not in result.detail + result.fix


def test_doctor_names_an_unread_file_beside_one_that_holds_a_value(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum import doctor

    cfg, kb = _committed_value(tmp_path)
    _put_raw(kb, "nothing to see\n", "b.md")
    _git(kb, "add", "-f", "-A", "--", "raw")
    _git(kb, "commit", "-qm", "another")
    store = open_test_store(kb)
    _object(kb, "HEAD:raw/src/b.md").unlink()
    result = doctor.check_raw_values_in_history(cfg, store)
    assert f"1 committed raw file(s) hold a routed or discarded value: {RAW_REL}" in result.detail
    assert "1 committed raw file(s) could not be read: raw/src/b.md" in result.detail


def test_doctor_reads_a_file_whose_removal_is_only_staged(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum import doctor

    cfg, kb = _committed_value(tmp_path)
    _git(kb, "rm", "-q", "--cached", "--", RAW_REL)
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn" and RAW_REL in result.detail


def test_doctor_is_ok_where_there_is_nothing_committed_to_read(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, "", "empty.md")
    _git(kb, "add", "-f", "-A", "--", "raw")
    _git(kb, "commit", "-qm", "empty")
    _put_raw(kb, f"Mail {ROUTED}.\n", "staged.md")
    _git(kb, "add", "-f", "-A", "--", "raw")
    assert doctor.check_raw_values_in_history(cfg, open_test_store(kb)).status == "ok"
    shutil.rmtree(kb / ".git")
    _git(kb, "init", "-q")
    _git(kb, "add", "-f", "-A", "--", "raw")
    assert doctor.check_raw_values_in_history(cfg, open_test_store(kb)).status == "ok"


def test_doctor_reads_the_other_files_beside_a_link_that_leads_out(
    open_test_store,
    tmp_path: Path,
) -> None:
    """A path that cannot be placed in the repository is unread, not the end of the row."""
    from athenaeum import doctor

    cfg, kb = _committed_value(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    (kb / "raw" / "src" / "linked").symlink_to(tmp_path / "elsewhere")
    _git(kb, "add", "-f", "-A", "--", "raw")
    _git(kb, "commit", "-qm", "link")
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn"
    assert f"hold a routed or discarded value: {RAW_REL}" in result.detail
    assert "1 committed raw file(s) could not be read: raw/src/linked" in result.detail
    assert "git rm --cached" in result.fix and ".gitignore" in result.fix


def test_doctor_reads_a_healthy_shallow_clone(open_test_store, tmp_path: Path) -> None:
    from athenaeum import doctor

    cfg, kb = _committed_value(tmp_path)
    _put_raw(kb, "nothing to see\n")
    _git(kb, "add", "-f", "-A", "--", "raw")
    _git(kb, "commit", "-qm", "screened")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth", "1", kb.as_uri(), str(clone))
    assert doctor.check_raw_values_in_history(cfg, open_test_store(clone)).status == "ok"


def test_doctor_reads_a_store_opened_through_a_case_alias(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum import doctor

    cfg, kb = _committed_value(tmp_path)
    alias = kb.with_name(kb.name.upper())
    if not alias.exists():
        pytest.skip("this volume does not fold case")
    result = doctor.check_raw_values_in_history(cfg, open_test_store(alias))
    assert f"hold a routed or discarded value: {RAW_REL}" in result.detail
    assert "could not list" not in result.detail


def _inside_a_parent_repository(tmp_path: Path) -> tuple[dict, Path]:
    """A knowledge folder with no ``.git``, inside a repository that commits it."""
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    shutil.rmtree(kb / ".git")
    _git(tmp_path, "init", "-q")
    disable_git_background_work(tmp_path)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    _git(tmp_path, "add", "-f", "-A", "--", "kb")
    _git(tmp_path, "commit", "-qm", "all")
    return cfg, kb


def test_doctor_reads_a_knowledge_folder_inside_a_parent_repository(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum import doctor

    cfg, kb = _inside_a_parent_repository(tmp_path)
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn"
    assert f"hold a routed or discarded value: {RAW_REL} (" in result.detail
    assert ROUTED not in result.detail


def test_doctor_is_not_ok_when_git_cannot_use_the_parent_repository(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum import doctor

    cfg, kb = _inside_a_parent_repository(tmp_path)
    store = open_test_store(kb)
    (tmp_path / ".git" / "HEAD").write_text("nonsense\n", encoding="utf-8")
    result = doctor.check_raw_values_in_history(cfg, store)
    assert result.status == "warn"
    assert f"{tmp_path.resolve()} is a parent folder with a .git" in result.detail
    assert "git fsck" not in result.fix


def test_doctor_reads_a_parent_repository_from_a_path_in_another_case(
    open_test_store,
    tmp_path: Path,
) -> None:
    from athenaeum import doctor

    cfg, kb = _inside_a_parent_repository(tmp_path)
    other = kb.parent / kb.name.upper()
    if not other.exists():
        pytest.skip("this file system tells the two spellings apart")
    result = doctor.check_raw_values_in_history(cfg, open_test_store(other))
    assert result.status == "warn"
    assert RAW_REL in result.detail


def test_doctor_runs_no_git_where_no_folder_holds_a_repository(
    open_test_store,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    shutil.rmtree(kb / ".git")
    store = open_test_store(kb)
    _no_git(kb, monkeypatch)
    assert doctor.check_raw_values_in_history(cfg, store).status == "ok"


def _ref_lost_with_no_reflog(kb: Path, tmp_path: Path) -> Path:
    _git(kb, "config", "core.logAllRefUpdates", "false")
    shutil.rmtree(kb / ".git" / "logs", ignore_errors=True)
    (kb / ".git" / _git(kb, "symbolic-ref", "HEAD").strip()).unlink()
    return kb


def _ref_lost_in_a_worktree_of_a_bare_clone(kb: Path, tmp_path: Path) -> Path:
    bare, tree = tmp_path / "bare.git", tmp_path / "tree"
    _git(tmp_path, "clone", "-q", "--bare", str(kb), str(bare))
    _git(bare, "worktree", "add", "-q", str(tree), "-b", "w")
    (bare / "refs" / "heads" / "w").unlink()
    return tree


@pytest.mark.parametrize(
    "lose", [_ref_lost_with_no_reflog, _ref_lost_in_a_worktree_of_a_bare_clone]
)
def test_doctor_is_not_ok_over_a_lost_ref_that_left_no_log(
    open_test_store, tmp_path: Path, lose
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    _git(kb, "add", "-f", "-A")
    _git(kb, "commit", "-qm", "raw")
    root = lose(kb, tmp_path)
    result = doctor.check_raw_values_in_history(cfg, open_test_store(root))
    assert result.status == "warn" and "could not list" in result.detail


@pytest.mark.parametrize("parent", [False, True], ids=["own", "parent"])
def test_doctor_reads_a_raw_folder_committed_in_another_case(
    open_test_store, tmp_path: Path, parent: bool
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    if not (kb / "RAW").exists():
        pytest.skip("this file system tells the two spellings apart")
    (kb / "raw").rename(kb / "t")
    (kb / "t").rename(kb / "Raw")
    top = tmp_path if parent else kb
    shutil.rmtree(kb / ".git")
    _git(top, "init", "-q")
    disable_git_background_work(top)
    _git(top, "add", "-f", "-A", "--", "kb" if parent else ".")
    _git(top, "commit", "-qm", "all")
    (kb / "Raw").rename(kb / "t")
    (kb / "t").rename(kb / "raw")
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn"
    assert f"hold a routed or discarded value: {RAW_REL} (" in result.detail


@pytest.mark.parametrize("holder", ["bare", "empty-file-pointer"])
def test_doctor_names_a_parent_git_it_cannot_use(
    open_test_store, tmp_path: Path, holder: str
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    shutil.rmtree(kb / ".git")
    if holder == "bare":
        _git(tmp_path, "init", "-q", "--bare", str(tmp_path / ".git"))
    else:
        (tmp_path / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn"
    assert "is a parent folder with a .git" in result.detail and "git fsck" not in result.fix


def test_the_advice_for_a_raw_link_that_leads_out_ends_the_warning(
    open_test_store, tmp_path: Path
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    elsewhere = tmp_path / "elsewhere"
    (kb / "raw").rename(elsewhere)
    (kb / "raw").symlink_to(elsewhere, target_is_directory=True)
    _git(kb, "rm", "-rq", "--cached", "--ignore-unmatch", "raw")
    _git(kb, "add", "-f", "raw")
    _git(kb, "commit", "-qm", "link")
    store = open_test_store(kb)
    result = doctor.check_raw_values_in_history(cfg, store)
    assert result.status == "warn" and "git rm --cached" in result.fix
    assert "git fsck" not in result.fix
    _git(kb, "rm", "-q", "--cached", "raw")
    (kb / ".gitignore").write_text("/raw\n", encoding="utf-8")
    _git(kb, "add", "-f", ".gitignore")
    _git(kb, "commit", "-qm", "out")
    assert doctor.check_raw_values_in_history(cfg, store).status == "ok"


def test_doctor_does_not_run_the_filters_of_a_parent_repository(
    open_test_store, tmp_path: Path
) -> None:
    from athenaeum import doctor

    cfg, kb = _inside_a_parent_repository(tmp_path)
    mark = tmp_path / "ran"
    (tmp_path / ".gitattributes").write_text("*.md filter=x\n", encoding="utf-8")
    _git(tmp_path, "config", "filter.x.smudge", f"touch '{mark}'; cat")
    _git(tmp_path, "config", "core.fsmonitor", f"touch '{mark}'; false")
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn"
    assert "doctor does not run its filters" in result.detail and RAW_REL in result.detail
    assert not mark.exists()


def test_doctor_fetches_nothing_into_a_partial_clone(tmp_path: Path) -> None:
    """A missing object is not read; the whole doctor writes no pack."""
    from athenaeum import doctor
    from athenaeum.storage import facade_for

    cfg = _cfg(tmp_path / "vault", hold=False)
    origin = _kb(tmp_path, cfg)
    _put_raw(origin, f"Mail {ROUTED}.\n")
    _git(origin, "add", "-f", "-A")
    _git(origin, "commit", "-qm", "raw")
    _git(origin, "config", "uploadpack.allowFilter", "true")
    _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    clone = tmp_path / "clone"
    partial = ["--no-checkout", "--filter=blob:none", f"file://{origin}"]
    _git(tmp_path, "clone", "-q", *partial, str(clone))
    _git(clone, "read-tree", "HEAD")
    (clone / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    before = _git(clone, "count-objects", "-v")
    results = doctor.run_checks(
        facade_for(clone, cfg),
        cache_dir=tmp_path / "cache",
        claude_config_dir=tmp_path / "claude",
        home=tmp_path / "home",
        fetch=lambda url, timeout: b"{}",
    )
    row = next(r for r in results if r.name == "raw_values_in_history")
    assert row.status == "warn" and "could not" in row.detail
    assert _git(clone, "count-objects", "-v") == before


def test_doctor_reads_both_spellings_head_holds_of_one_folder(
    open_test_store, tmp_path: Path
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, "clean\n")
    if not (kb / "RAW").exists():
        pytest.skip("this file system tells the two spellings apart")
    _git(kb, "add", "-f", "-A")
    (tmp_path / "held.md").write_text(f"Mail {ROUTED}.\n", encoding="utf-8")
    blob = _git(kb, "hash-object", "-w", str(tmp_path / "held.md")).strip()
    other = "Raw" + RAW_REL[len("raw") :]
    _git(kb, "update-index", "--add", "--cacheinfo", f"100644,{blob},{other}")
    _git(kb, "commit", "-qm", "two spellings")
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn"
    assert f"hold a routed or discarded value: {RAW_REL} (" in result.detail


def test_doctor_warns_over_a_raw_link_when_head_cannot_be_read(
    open_test_store, tmp_path: Path
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    elsewhere = tmp_path / "elsewhere"
    (kb / "raw").rename(elsewhere)
    (kb / "raw").symlink_to(elsewhere, target_is_directory=True)
    _git(kb, "rm", "-rq", "--cached", "--ignore-unmatch", "raw")
    _git(kb, "add", "-f", "raw")
    _git(kb, "commit", "-qm", "link")
    store = open_test_store(kb)
    head = _git(kb, "rev-parse", "HEAD").strip()
    (kb / ".git" / "objects" / head[:2] / head[2:]).unlink()
    result = doctor.check_raw_values_in_history(cfg, store)
    assert result.status == "warn" and "could not list" in result.detail


def test_doctor_reads_a_raw_root_linked_within_the_repository(
    open_test_store, tmp_path: Path
) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, f"Mail {ROUTED}.\n")
    (kb / "raw").rename(kb / "intake")
    (kb / "raw").symlink_to("intake", target_is_directory=True)
    _git(kb, "rm", "-rq", "--cached", "--ignore-unmatch", "raw")
    _git(kb, "add", "-f", "intake", "raw")
    _git(kb, "commit", "-qm", "link")
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn" and RAW_REL in result.detail


def _linked_history(tmp_path: Path, links: dict[str, str]) -> tuple[dict, Path]:
    """A history with a value in ``intake/src/a.md``, no ``raw`` but by *links*."""
    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    (kb / "raw").rename(kb / "intake")
    (kb / "intake" / "src").mkdir(parents=True, exist_ok=True)
    (kb / "intake" / "src" / "a.md").write_text(f"Mail {ROUTED}.\n", encoding="utf-8")
    (kb / "intake" / "below").mkdir()
    (kb / "intake" / "below" / "b.md").write_text("nothing\n", encoding="utf-8")
    for name, target in links.items():
        (kb / name).parent.mkdir(parents=True, exist_ok=True)
        (kb / name).symlink_to(target)
    _git(kb, "rm", "-rq", "--cached", "--ignore-unmatch", "raw")
    _git(kb, "add", "-f", "-A")
    _git(kb, "commit", "-qm", "link")
    return cfg, kb


@pytest.mark.parametrize("disk", ["nothing", "folder", "other-link", "link-out"])
def test_doctor_follows_the_raw_link_that_is_committed(
    open_test_store, tmp_path: Path, disk: str
) -> None:
    from athenaeum import doctor

    cfg, kb = _linked_history(tmp_path, {"raw": "intake"})
    (kb / "raw").unlink()
    if disk == "folder":
        (kb / "raw").mkdir()
    elif disk != "nothing":
        other = (kb if disk == "other-link" else tmp_path) / "other"
        other.mkdir()
        (kb / "raw").symlink_to(other)
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert "hold a routed or discarded value: raw/src/a.md (" in result.detail
    assert ROUTED not in result.detail


@pytest.mark.parametrize(
    "links",
    [
        {"raw/src": "../intake/src"},
        {"raw/src": "../middle/src", "middle": "intake"},
        {"raw/src/a.md": "../../intake/src/a.md"},
        {"raw": "middle", "middle": "intake"},
        {"raw/src": "../wiki/deep/../src", "wiki/deep": "../intake/below"},
        {"raw/src": "../../kb/intake/src"},
    ],
    ids=["folder", "through-another-link", "file", "chain", "up-from-a-link", "out-and-back"],
)
def test_doctor_follows_a_committed_link_to_the_value(
    open_test_store, tmp_path: Path, links: dict[str, str]
) -> None:
    from athenaeum import doctor

    cfg, kb = _linked_history(tmp_path, links)
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert "hold a routed or discarded value: raw/src/a.md (" in result.detail


@pytest.mark.parametrize("target", ["../../kb/mid/../src", "{kb}/mid/../src"], ids=["out", "full"])
def test_doctor_goes_up_from_where_a_link_leads_after_it_came_back(
    open_test_store, tmp_path: Path, target: str
) -> None:
    """athenaeum#4600: ``mid/..`` was shortened as text, to a folder that does not exist."""
    from athenaeum import doctor

    links = {"raw/src": target.format(kb=tmp_path / "kb"), "mid": "intake/below"}
    cfg, kb = _linked_history(tmp_path, links)
    assert (kb / "raw" / "src" / "a.md").is_file()
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert "hold a routed or discarded value: raw/src/a.md (" in result.detail


def test_doctor_follows_a_link_through_a_folder_that_is_not_committed(
    open_test_store, tmp_path: Path
) -> None:
    from athenaeum import doctor

    (tmp_path / "way").symlink_to("kb")
    cfg, kb = _linked_history(tmp_path, {"raw/src": "../../way/intake/src"})
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert "hold a routed or discarded value: raw/src/a.md (" in result.detail


def _module_history(tmp_path: Path, at: str, links: dict[str, str]) -> tuple[dict, Path]:
    """A history with a submodule *at*, which has a value in ``inbox/a.md``, and *links*."""
    origin = tmp_path / "notes"
    (origin / "inbox").mkdir(parents=True)
    (origin / "inbox" / "a.md").write_text(f"Mail {ROUTED}.\n", encoding="utf-8")
    (origin / "elsewhere").symlink_to("../intake")
    _git(origin, "init", "-q")
    _git(origin, "config", "user.email", "t@example.invalid")
    _git(origin, "config", "user.name", "t")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "notes")
    cfg, kb = _linked_history(tmp_path, {})
    (kb / "intake" / "src" / "a.md").write_text("nothing\n", encoding="utf-8")
    add = ("-c", "protocol.file.allow=always", "submodule", "add", "-q", "--force")
    _git(kb, *add, str(origin), at)
    for name, target in links.items():
        (kb / name).parent.mkdir(parents=True, exist_ok=True)
        (kb / name).symlink_to(target)
    _git(kb, "add", "-f", "-A")
    _git(kb, "commit", "-qm", "module")
    return cfg, kb


@pytest.mark.parametrize(
    ("at", "links", "named"),
    [
        ("raw/notes", {}, "raw/notes"),
        ("raw", {}, "raw"),
        ("module", {"raw/src": "../module"}, "raw/src"),
        ("module", {"raw/src": "../module/inbox"}, "raw/src"),
        ("module", {"raw/src": "../module/inbox/a.md"}, "raw/src"),
        ("module", {"raw": "module/inbox"}, "raw"),
        ("module", {"raw/src": "../middle/inbox", "middle": "module"}, "raw/src"),
        ("module", {"raw/src": "../module/elsewhere/../src"}, "raw/src"),
        ("intake/notes", {"raw/src": "../intake"}, "raw/src/notes"),
    ],
)
def test_doctor_names_a_submodule_as_not_read(
    open_test_store, tmp_path: Path, at: str, links: dict[str, str], named: str
) -> None:
    """athenaeum#4600: nothing was found behind it, and the row said ``ok``."""
    from athenaeum import doctor

    cfg, kb = _module_history(tmp_path, at, links)
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn"
    assert result.detail == (
        "1 raw folder(s) or link(s) are a submodule or lead into one, and what it holds was not "
        f"read: {named}"
    )
    assert "submodule" in result.fix and "leads out of the repository" not in result.fix


def test_doctor_names_a_raw_folder_inside_a_submodule(
    open_test_store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import doctor
    from athenaeum.storage import raw_hold

    cfg, kb = _module_history(tmp_path, "module", {})
    monkeypatch.setattr(raw_hold, "EXTRA_RAW_ROOTS", {kb.resolve(): {"module/inbox"}})
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn" and result.detail.endswith("not read: module/inbox")


@pytest.mark.parametrize(
    "links", [{}, {"raw/src": "../intake/src"}, {"raw/src": "../module/../intake/src"}]
)
def test_a_submodule_that_no_raw_folder_leads_into_is_not_named(
    open_test_store, tmp_path: Path, links: dict[str, str]
) -> None:
    from athenaeum import doctor

    cfg, kb = _module_history(tmp_path, "module", links)
    assert doctor.check_raw_values_in_history(cfg, open_test_store(kb)).status == "ok"


@pytest.mark.parametrize(
    ("links", "processes"), [({}, 3), ({"raw/src": "../intake/src"}, 10)], ids=["none", "link"]
)
def test_a_store_without_submodules_starts_no_more_git(
    open_test_store,
    tmp_path: Path,
    links: dict[str, str],
    processes: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The numbers are those from before athenaeum#4600."""
    from athenaeum import doctor

    cfg, kb = _linked_history(tmp_path, links)
    store = open_test_store(kb)
    ran: list[object] = []
    real = subprocess.Popen.__init__

    def counted(self, args, *rest, **options):
        ran.append(args)
        return real(self, args, *rest, **options)

    monkeypatch.setattr(subprocess.Popen, "__init__", counted)
    doctor.check_raw_values_in_history(cfg, store)
    assert len(ran) <= processes, ran


@pytest.mark.parametrize("which", ["target", "link"])
def test_doctor_follows_a_link_spelled_otherwise_than_committed(
    open_test_store, tmp_path: Path, which: str
) -> None:
    from athenaeum import doctor

    links = {"raw": "INTAKE"} if which == "target" else {"Raw": "intake"}
    cfg, kb = _linked_history(tmp_path, links)
    if not (kb / "INTAKE").exists():
        pytest.skip("this file system tells the two spellings apart")
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert "hold a routed or discarded value: raw/src/a.md (" in result.detail


@pytest.mark.parametrize(
    "links", [{"raw": "round", "round": "raw"}, {"raw/src/round": "round"}], ids=["raw", "inside"]
)
def test_doctor_calls_a_loop_a_loop(
    open_test_store, tmp_path: Path, links: dict[str, str]
) -> None:
    from athenaeum import doctor

    cfg, kb = _linked_history(tmp_path, links)
    result = doctor.check_raw_values_in_history(cfg, open_test_store(kb))
    assert result.status == "warn"
    assert f"1 committed link(s) lead back to themselves: {next(iter(links))}" in result.detail
    assert "out of the repository" not in result.fix


def test_a_link_to_what_is_read_or_not_committed_changes_nothing(
    open_test_store, tmp_path: Path
) -> None:
    from athenaeum import doctor

    links = {"raw/src/up": "..", "raw/src/gone": "nowhere"}
    cfg, kb = _linked_history(tmp_path, links)
    _put_raw(kb, "nothing to see\n")
    _git(kb, "add", "-f", "-A")
    _git(kb, "commit", "-qm", "clean")
    assert doctor.check_raw_values_in_history(cfg, open_test_store(kb)).status == "ok"


def test_doctor_runs_no_signature_program(open_test_store, tmp_path: Path) -> None:
    from athenaeum import doctor

    cfg = _cfg(tmp_path / "vault", hold=False)
    kb = _kb(tmp_path, cfg)
    _put_raw(kb, "clean\n")
    _git(kb, "add", "-f", "-A")
    _git(kb, "commit", "-qm", "raw")
    ran = tmp_path / "ran"
    program = tmp_path / "gpg"
    program.write_text(f"#!/bin/sh\ntouch {ran}\nexit 1\n", encoding="utf-8")
    program.chmod(0o755)
    body = _git(kb, "cat-file", "commit", "HEAD")
    head, _, message = body.partition("\n\n")
    signed = tmp_path / "commit"
    signed.write_text(
        f"{head}\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n fake\n"
        f" -----END PGP SIGNATURE-----\n\n{message}",
        encoding="utf-8",
    )
    new = _git(kb, "hash-object", "-t", "commit", "-w", str(signed)).strip()
    _git(kb, "update-ref", "HEAD", new)
    _git(kb, "config", "log.showSignature", "true")
    _git(kb, "config", "gpg.program", str(program))
    store = open_test_store(kb)
    tree = _git(kb, "rev-parse", "HEAD:raw").strip()
    (kb / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    ran.unlink(missing_ok=True)
    doctor.check_raw_values_in_history(cfg, store)
    doctor.check_storage_history(cfg, store)
    doctor.check_attribution_files(cfg, store)
    assert not ran.exists()
