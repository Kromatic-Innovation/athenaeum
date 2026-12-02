# SPDX-License-Identifier: Apache-2.0
"""Routing's protection checks decide containment by file identity (athenaeum#3513).

``read_only_surface_of``, ``declared_compile_refusal_of``, ``vault_for_path`` and
``validate_indexed_surfaces`` used to compare strings from ``Path.resolve()``. A case alias of a
read-only, compile-refused or sensitive surface was then judged unprotected on a case-folding
volume, and a path the kernel could not resolve raised instead of being refused. They now ask
:mod:`athenaeum.storage.paths`, and answer "protected" for a path they cannot judge.

The case-alias tests need a case-folding volume and skip elsewhere (the macOS CI job runs them);
the symlink and unresolvable-path tests run on Linux and fail on the string logic.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage import (
    IndexedSurface,
    IndexedSurfaceError,
    gathered_surface_mounts,
    read_only_surface_of,
    resolve_indexed_surfaces,
    routing,
    validate_indexed_surfaces,
)
from tests.env_contract import require


def _surface(root: str, **extra: Any) -> dict[str, Any]:
    return {
        "backing_store": "markdown",
        "surface_root": root,
        "corpus_policy": {"embedded": True},
        **extra,
    }


@pytest.fixture
def kb(tmp_path: Path) -> Path:
    (tmp_path / "wiki").mkdir()
    (tmp_path / "archive").mkdir()
    return tmp_path


def _config(**adapters: dict[str, Any]) -> dict[str, Any]:
    return {"storage": {"adapters": adapters}}


def _loop(parent: Path) -> Path:
    """A path whose resolution is a symlink loop."""
    (parent / "a").symlink_to(parent / "b")
    (parent / "b").symlink_to(parent / "a")
    return parent / "a" / "page.md"


# -- read_only_surface_of ---------------------------------------------------------------


def test_the_canonical_spelling_of_a_read_only_page_is_refused(kb: Path) -> None:
    config = _config(archive=_surface("archive", read_only=True))
    assert read_only_surface_of(kb / "archive" / "p.md", config, kb) == "archive"
    assert read_only_surface_of(kb / "wiki" / "p.md", config, kb) is None


def test_a_case_alias_of_a_read_only_surface_is_the_surface(kb: Path) -> None:
    """Kills: comparing resolved strings; ``ARCHIVE`` is a different string, the same directory."""
    require("case_folding_volume")
    config = _config(archive=_surface("archive", read_only=True))
    assert read_only_surface_of(kb / "ARCHIVE" / "p.md", config, kb) == "archive"


def test_a_symlink_into_a_read_only_surface_is_the_surface(kb: Path, tmp_path: Path) -> None:
    config = _config(archive=_surface("archive", read_only=True))
    (kb / "alias").symlink_to(kb / "archive")
    assert read_only_surface_of(kb / "alias" / "p.md", config, kb) == "archive"
    assert read_only_surface_of(kb / "alias" / "sub" / ".." / "p.md", config, kb) == "archive"


def test_a_read_only_root_that_is_itself_a_symlink_covers_its_target(
    kb: Path, tmp_path: Path
) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    (kb / "archive").rmdir()
    (kb / "archive").symlink_to(real)
    config = _config(archive=_surface("archive", read_only=True))
    assert read_only_surface_of(real / "p.md", config, kb) == "archive"


def test_an_unresolvable_path_is_reported_as_read_only_not_as_free(
    kb: Path, tmp_path: Path
) -> None:
    """Kills: answering ``None`` (or raising, as ``Path.resolve`` does) for a symlink loop."""
    config = _config(archive=_surface("archive", read_only=True))
    assert read_only_surface_of(_loop(tmp_path), config, kb) == "archive"


def test_no_read_only_surface_means_nothing_is_protected_even_when_unresolvable(
    kb: Path, tmp_path: Path
) -> None:
    assert read_only_surface_of(_loop(tmp_path), _config(archive=_surface("archive")), kb) is None


# -- declared_compile_refusal_of ----------------------------------------------------------


@pytest.fixture
def refuse_compile(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``archive`` surface holds the owner as a reader only (no ``compile`` right)."""
    monkeypatch.setattr(
        "athenaeum.store_rights.declared_surface_rights",
        lambda root, asserter: frozenset({"read"}) if Path(root).name == "archive" else None,
    )


def test_a_page_on_a_compile_refused_surface_is_refused(kb: Path, refuse_compile: None) -> None:
    config = _config(shared=_surface("archive"))
    found = routing.declared_compile_refusal_of(kb / "archive" / "p.md", config, kb)
    assert found is not None and found[0] == "shared"
    assert routing.declared_compile_refusal_of(kb / "wiki" / "p.md", config, kb) is None


def test_a_case_alias_of_a_compile_refused_surface_is_refused(
    kb: Path, refuse_compile: None
) -> None:
    require("case_folding_volume")
    config = _config(shared=_surface("archive"))
    found = routing.declared_compile_refusal_of(kb / "ARCHIVE" / "p.md", config, kb)
    assert found is not None and found[0] == "shared"


def test_a_symlink_into_a_compile_refused_surface_is_refused(
    kb: Path, refuse_compile: None
) -> None:
    config = _config(shared=_surface("archive"))
    (kb / "alias").symlink_to(kb / "archive")
    found = routing.declared_compile_refusal_of(kb / "alias" / "p.md", config, kb)
    assert found is not None and found[0] == "shared"


def test_an_unresolvable_path_is_refused_by_a_compile_refusing_surface(
    kb: Path, tmp_path: Path, refuse_compile: None
) -> None:
    config = _config(shared=_surface("archive"))
    found = routing.declared_compile_refusal_of(_loop(tmp_path), config, kb)
    assert found is not None and found[0] == "shared"


# -- vault_for_path -----------------------------------------------------------------------


def _vault_config() -> dict[str, Any]:
    return {
        "storage": {
            "adapters": {"vault": {**_surface("vault", sensitive=True), "corpus_policy": {}}},
            "routes": [{"page_type": "person", "to": ["vault"]}],
        }
    }


def test_a_page_under_a_vault_is_in_the_vault(kb: Path) -> None:
    (kb / "vault").mkdir()
    assert routing.vault_for_path(kb / "vault" / "p.md", _vault_config(), kb) == "vault"
    assert routing.vault_for_path(kb / "wiki" / "p.md", _vault_config(), kb) is None
    assert routing.vault_for_path(kb / "vault", _vault_config(), kb) is None  # the root itself


def test_a_case_alias_of_a_vault_is_the_vault(kb: Path) -> None:
    require("case_folding_volume")
    (kb / "vault").mkdir()
    assert routing.vault_for_path(kb / "VAULT" / "p.md", _vault_config(), kb) == "vault"


def test_a_symlink_into_a_vault_is_the_vault(kb: Path) -> None:
    (kb / "vault").mkdir()
    (kb / "alias").symlink_to(kb / "vault")
    assert routing.vault_for_path(kb / "alias" / "p.md", _vault_config(), kb) == "vault"


def test_an_unresolvable_path_is_not_treated_as_an_ordinary_page(kb: Path, tmp_path: Path) -> None:
    (kb / "vault").mkdir()
    assert routing.vault_for_path(_loop(tmp_path), _vault_config(), kb) == "vault"


# -- validate_indexed_surfaces / resolve_indexed_surfaces --------------------------------


def test_an_indexed_root_reached_through_a_symlink_overlaps_the_excluded_surface(
    kb: Path,
) -> None:
    (kb / "private").mkdir()
    (kb / "alias").symlink_to(kb / "private")
    with pytest.raises(IndexedSurfaceError):
        validate_indexed_surfaces(
            [IndexedSurface(prefix="alias", root=kb / "alias")],
            {"private": kb / "private"},
        )


def test_a_case_alias_of_an_excluded_surface_overlaps_it(kb: Path) -> None:
    require("case_folding_volume")
    (kb / "private").mkdir()
    with pytest.raises(IndexedSurfaceError):
        validate_indexed_surfaces(
            [IndexedSurface(prefix="x", root=kb / "PRIVATE")], {"private": kb / "private"}
        )


def test_an_unrelated_indexed_root_is_accepted(kb: Path) -> None:
    (kb / "private").mkdir()
    (kb / "open").mkdir()
    validate_indexed_surfaces(
        [IndexedSurface(prefix="open", root=kb / "open")], {"private": kb / "private"}
    )


def test_an_unresolvable_indexed_root_is_refused_not_accepted(kb: Path, tmp_path: Path) -> None:
    """Kills: treating a root the kernel cannot resolve as clear of the excluded surface."""
    (kb / "private").mkdir()
    with pytest.raises(IndexedSurfaceError):
        validate_indexed_surfaces(
            [IndexedSurface(prefix="x", root=_loop(tmp_path).parent)],
            {"private": kb / "private"},
        )


def test_a_store_raw_intake_reached_through_a_symlink_is_refused(kb: Path) -> None:
    store_raw = kb / "raw" / routing.STORE_RAW_DIRNAME
    store_raw.mkdir(parents=True)
    (kb / "alias").symlink_to(store_raw)
    with pytest.raises(IndexedSurfaceError):
        validate_indexed_surfaces(
            [IndexedSurface(prefix="alias", root=kb / "alias")], {}, wiki_root=kb / "wiki"
        )


def test_a_surface_reached_through_a_symlink_into_wiki_is_not_listed_twice(kb: Path) -> None:
    (kb / "wiki" / "recipes").mkdir()
    (kb / "recipes").symlink_to(kb / "wiki" / "recipes")
    config = _config(recipes=_surface("recipes"))
    assert resolve_indexed_surfaces(kb, config, indexed_roots=[]) == []
    assert gathered_surface_mounts(kb, config) == {}


def test_a_surface_outside_wiki_is_still_listed(kb: Path) -> None:
    (kb / "notes").mkdir()
    config = _config(notes=_surface("notes"))
    assert [s.prefix for s in resolve_indexed_surfaces(kb, config, indexed_roots=[])] == ["notes"]
    assert list(gathered_surface_mounts(kb, config)) == ["notes"]
