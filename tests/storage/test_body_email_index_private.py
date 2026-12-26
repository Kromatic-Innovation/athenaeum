# SPDX-License-Identifier: Apache-2.0
"""The body-address index is a private cache file, never written at the knowledge root.

Issue athenaeum#3477. ``athenaeum registry`` used to write ``registry-body-emails.json`` (an
unsalted sha256 of every address found in a wiki page body) beside ``registry.json``, at the
knowledge root: inside the store, world-readable, and reversible by a dictionary attack. It is
derived from the wiki pages, so it is a private ``body_email_index`` cache kind, rebuilt on each
machine.
"""

from __future__ import annotations

import argparse
import stat
from pathlib import Path

import pytest

from athenaeum._cmd_index import cmd_registry
from athenaeum.registry import (
    BODY_EMAIL_INDEX_NAME,
    body_email_index_state,
    lookup_body_email,
)
from athenaeum.storage import local

ADDRESS = "ada@example.org"


def _kb(tmp_path: Path) -> Path:
    kb = tmp_path / "kb"
    (kb / "wiki").mkdir(parents=True)
    (kb / "wiki" / "ada.md").write_text(
        f"---\nuid: aaaa0001\nname: Ada\ntype: person\n---\n\nAda. Write to {ADDRESS}.\n",
        encoding="utf-8",
    )
    return kb


def _build(kb: Path, out: Path | None = None) -> int:
    return cmd_registry(argparse.Namespace(path=kb, out=out, stdout=False))


def test_body_email_index_is_a_private_cache_kind_and_never_written_at_the_knowledge_root(
    tmp_path: Path, _isolate_cache_dir: Path, open_test_store
) -> None:
    kb = _kb(tmp_path)
    assert _build(kb) == 0
    assert not (kb / BODY_EMAIL_INDEX_NAME).exists()
    assert not list(kb.rglob(BODY_EMAIL_INDEX_NAME))
    cached = body_email_index_state(kb / "wiki").path
    assert cached.parent == _isolate_cache_dir
    assert cached.is_file()
    assert stat.S_IMODE(cached.stat().st_mode) == 0o600
    assert lookup_body_email(open_test_store(kb), ADDRESS) == ["aaaa0001"]
    kind = local.kind("body_email_index")
    assert kind.private and kind.relpath == "registry-body-emails-{key}.json"


def test_body_email_index_is_not_written_beside_a_custom_out_path(
    tmp_path: Path, _isolate_cache_dir: Path
) -> None:
    kb = _kb(tmp_path)
    out = tmp_path / "elsewhere" / "registry.json"
    assert _build(kb, out) == 0
    assert out.is_file()
    assert not (out.parent / BODY_EMAIL_INDEX_NAME).exists()
    assert body_email_index_state(kb / "wiki").path.is_file()


def test_registry_build_removes_a_stale_root_sidecar(
    tmp_path: Path, capsys: object
) -> None:
    kb = _kb(tmp_path)
    stale = kb / BODY_EMAIL_INDEX_NAME
    stale.write_text('{"version":1,"addresses":{}}\n', encoding="utf-8")
    assert _build(kb) == 0
    assert not stale.exists()
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    assert f"Removed {stale}" in out


def test_registry_build_removes_a_stale_sidecar_beside_a_custom_out_path(tmp_path: Path) -> None:
    kb = _kb(tmp_path)
    out = tmp_path / "elsewhere" / "registry.json"
    out.parent.mkdir()
    stale = out.parent / BODY_EMAIL_INDEX_NAME
    stale.write_text("{}", encoding="utf-8")
    assert _build(kb, out) == 0
    assert not stale.exists()


def test_a_lookup_without_a_built_index_finds_nothing(tmp_path: Path, open_test_store) -> None:
    assert lookup_body_email(open_test_store(_kb(tmp_path)), ADDRESS) == []


def test_the_stale_root_sidecar_goes_even_when_the_new_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kb = _kb(tmp_path)
    stale = kb / BODY_EMAIL_INDEX_NAME
    stale.write_text('{"version":1,"addresses":{}}\n', encoding="utf-8")

    def boom(*_a: object, **_k: object) -> object:
        raise OSError("cache not writable")

    monkeypatch.setattr(local, "state", boom)
    with pytest.raises(OSError, match="cache not writable"):
        _build(kb)
    assert not stale.exists()
