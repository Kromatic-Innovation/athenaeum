# SPDX-License-Identifier: Apache-2.0
"""Batch handle lookup: ``athenaeum resolve-handles`` (issue athenaeum#3786).

One test class per acceptance criterion:

- ``TestBatchMatchesSingleLookup`` — each batch result equals what
  ``athenaeum recall`` prints for that handle on its own, including the
  not-found, ambiguous, orphan and not-handle-shaped cases.
- ``TestIndexesLoadOncePerInvocation`` — the contact, registry and entity
  indexes are loaded once for the whole batch, not once per handle.
- ``TestWithheldAndSensitiveFields`` — the single-handle rules hold: values
  only with ``--include-sensitive``, redaction markers otherwise, and an
  audience-restricted caller sees an unauthorized page as not found.
- ``TestCommandLine`` — handles come from stdin or ``--file``, one JSON object
  per line in input order, blank lines skipped.
"""

from __future__ import annotations

import argparse
import io
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from athenaeum import corrections, identity_resolution, pii
from athenaeum._cmd_query import cmd_recall, cmd_resolve_handles
from athenaeum.cli import build_parser

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

EXCLUDED_CONFIG: dict[str, object] = {
    "storage": {
        "mapping": {"pii": "excluded"},
        "routes": [
            {
                "page_type": "person",
                "fields": ["emails", "phones", "former_emails", "alt_emails"],
                "to": ["excluded"],
            }
        ],
    }
}


def _write_page(
    wiki_root: Path, uid: str, *, name: str, entity_type: str = "person", extra: str = ""
) -> None:
    wiki_root.mkdir(parents=True, exist_ok=True)
    (wiki_root / f"{uid}.md").write_text(
        f"---\nuid: {uid}\nname: {name}\ntype: {entity_type}\n{extra}---\n\n"
        f"{name} works on widget calibration.\n",
        encoding="utf-8",
    )


def _write_record(root: Path, filename: str, *, uid: str | None, fields: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    uid_line = f"uid: {uid}\n" if uid is not None else ""
    (root / filename).write_text(
        f"---\n{uid_line}pii: true\n{fields}---\n\nArchival data.\n", encoding="utf-8"
    )


@contextmanager
def _store_over(root: Path) -> Iterator[StorageFacade]:
    """A files-backed store over *root*, opened with the corpus's own routing config.

    The store (the ``store`` fixture's recipe, for another root) is what the callers below
    take; the config is the ``athenaeum.yaml`` the fixture writes, so a CLI run in the
    same test that finds this store still sees the excluded surface (athenaeum#3919).
    """
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade(EXCLUDED_CONFIG, root, create=True)
        try:
            yield facade
        finally:
            close = getattr(facade, "close", None)
            if callable(close):
                close()


@pytest.fixture
def knowledge(tmp_path: Path) -> Path:
    """A corpus with one case of every lookup outcome."""
    import yaml

    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(EXCLUDED_CONFIG), encoding="utf-8")
    with _store_over(root) as st:
        contacts = pii.contacts_surface_root(st, EXCLUDED_CONFIG)
    wiki = root / "wiki"

    # Resolves: a person with one classified address.
    _write_page(wiki, "alex", name="Alex Widget")
    _write_record(
        contacts,
        "alex-contact.md",
        uid="alex",
        fields=(
            "emails:\n"
            "  - alex@example.org\n"
            "contact_classification:\n"
            "  - identifier: alex@example.org\n"
            "    usage_class: observed\n"
            "    source: inbox\n"
            "    observed_at: '2026-06-01'\n"
        ),
    )
    # Ambiguous: two people share an address.
    _write_page(wiki, "sam", name="Sam Widget")
    _write_page(wiki, "pat", name="Pat Widget")
    _write_record(contacts, "sam.md", uid="sam", fields="emails:\n  - shared@example.org\n")
    _write_record(contacts, "pat.md", uid="pat", fields="emails:\n  - shared@example.org\n")
    # Orphan: a record whose uid has no page.
    _write_record(contacts, "ghost.md", uid="ghost", fields="emails:\n  - ghost@example.org\n")
    # Record without a uid.
    _write_record(contacts, "nouid.md", uid=None, fields="emails:\n  - nouid@example.org\n")
    # A registry handle on an org page; open to every audience.
    _write_page(wiki, "kim", name="Kim Widget", entity_type="org", extra="access: open\n")
    (root / "registry.json").write_text(
        json.dumps({"entities": {"kim": {"handles": {"domains": ["kim-widgets.example"]}}}}),
        encoding="utf-8",
    )
    return root


#: One input per lookup outcome, plus inputs that are not handle-shaped.
HANDLES = [
    "alex@example.org",
    "stranger@example.org",
    "shared@example.org",
    "ghost@example.org",
    "nouid@example.org",
    "kim-widgets.example",
    "who owns kim-widgets.example",
    "nowhere.example",
    "Alex@Example.org",
]


def _single(
    knowledge: Path, handle: str, capsys: pytest.CaptureFixture[str], **kwargs: object
) -> dict[str, object] | None:
    """What `athenaeum recall` prints for *handle* alone, or None if it runs a search."""
    args = argparse.Namespace(
        path=knowledge,
        query=handle,
        top_k=5,
        cache_dir=kwargs.get("cache_dir") or knowledge.parent / "cache",
        backend="keyword",
        audience=kwargs.get("audience"),
        as_of=None,
        include_sensitive=kwargs.get("include_sensitive", False),
        usage_class=kwargs.get("usage_class", []),
        type_filter=[],
        json=False,
    )
    assert cmd_recall(args) == 0
    out = capsys.readouterr().out
    if not out.lstrip().startswith("{"):
        return None
    return json.loads(out)


def _batch(
    knowledge: Path,
    handles: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    **kwargs: object,
) -> list[dict[str, object]]:
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(handles) + "\n"))
    args = argparse.Namespace(
        file=None,
        path=knowledge,
        cache_dir=kwargs.get("cache_dir") or knowledge.parent / "cache",
        audience=kwargs.get("audience"),
        include_sensitive=kwargs.get("include_sensitive", False),
        usage_class=kwargs.get("usage_class", []),
    )
    assert cmd_resolve_handles(args) == 0
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


class TestBatchMatchesSingleLookup:
    """Each result equals the single-handle lookup for the same input."""

    @pytest.mark.parametrize("include_sensitive", [False, True])
    def test_every_outcome_matches_recall(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        include_sensitive: bool,
    ) -> None:
        rows = _batch(knowledge, HANDLES, capsys, monkeypatch, include_sensitive=include_sensitive)
        singles = [
            _single(knowledge, handle, capsys, include_sensitive=include_sensitive)
            for handle in HANDLES
        ]

        assert [row["input"] for row in rows] == HANDLES
        assert [row["resolution"] for row in rows] == singles

    def test_the_fixture_covers_every_outcome(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Guards the parity test above against a fixture that resolves nothing."""
        by_input = {
            row["input"]: row["resolution"]
            for row in _batch(knowledge, HANDLES, capsys, monkeypatch)
        }

        assert by_input["alex@example.org"]["resolved"] is True
        assert by_input["alex@example.org"]["uid"] == "alex"
        assert by_input["Alex@Example.org"]["uid"] == "alex"
        assert by_input["stranger@example.org"]["reason"] == "no-match"
        assert by_input["shared@example.org"]["reason"] == "ambiguous"
        assert sorted(by_input["shared@example.org"]["candidate_uids"]) == ["pat", "sam"]
        assert by_input["ghost@example.org"]["reason"] == "orphan-uid"
        assert by_input["nouid@example.org"]["reason"] == "record-without-uid"
        assert by_input["kim-widgets.example"]["uid"] == "kim"
        assert by_input["who owns kim-widgets.example"]["uid"] == "kim"
        assert by_input["nowhere.example"] is None

    def test_library_generator_matches_resolve_handle_query(self, knowledge: Path) -> None:
        with _store_over(knowledge) as st:
            batch = list(
                identity_resolution.resolve_handles(
                    st, st, HANDLES, config=EXCLUDED_CONFIG, with_pii=True
                )
            )
            single = [
                identity_resolution.resolve_handle_query(
                    st, st, handle, config=EXCLUDED_CONFIG, with_pii=True
                )
                for handle in HANDLES
            ]

        assert [handle for handle, _ in batch] == HANDLES
        assert [resolution for _, resolution in batch] == single


class TestIndexesLoadOncePerInvocation:
    """The indexes load once per batch, not once per handle."""

    def _count(self, monkeypatch: pytest.MonkeyPatch, owner: object, name: str) -> list[int]:
        calls = [0]
        real = getattr(owner, name)

        def counted(*args: object, **kwargs: object) -> object:
            calls[0] += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, counted)
        return calls

    def test_cli_loads_each_index_once_for_many_handles(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from athenaeum import contact_index_cache, entity_index_cache

        contacts = self._count(monkeypatch, contact_index_cache, "load_with_stats")
        excluded_scans = self._count(monkeypatch, pii, "ExcludedRecordIndex")
        registry = self._count(monkeypatch, corrections, "load_registry")
        entities = self._count(monkeypatch, entity_index_cache, "load_entity_index")

        rows = _batch(knowledge, HANDLES * 20, capsys, monkeypatch)

        assert len(rows) == len(HANDLES) * 20
        assert contacts[0] == 1
        assert excluded_scans[0] == 0
        assert registry[0] == 1
        assert entities[0] == 1

    def test_single_lookups_load_per_handle(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Positive control: the counters above do see a per-handle load."""
        from athenaeum import contact_index_cache

        contacts = self._count(monkeypatch, contact_index_cache, "load_with_stats")
        for handle in ("alex@example.org", "stranger@example.org", "ghost@example.org"):
            _single(knowledge, handle, capsys)

        assert contacts[0] == 3

    def test_unmatched_emails_load_the_body_address_sidecar_once(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An address with no contact record falls back to the registry and the
        body-address sidecar; a batch of them reads the sidecar once."""
        from athenaeum import registry

        real_local = registry.local
        sidecar_loads = [0]

        class _CountingLocal:
            def __getattr__(self, name: str) -> object:
                return getattr(real_local, name)

            def state(self, kind: str) -> object:
                if kind == "body_email_index":
                    sidecar_loads[0] += 1
                return real_local.state(kind)

        monkeypatch.setattr(registry, "local", _CountingLocal())
        handles = [f"stranger{n}@example.org" for n in range(10)]

        rows = _batch(knowledge, handles, capsys, monkeypatch)

        assert [row["resolution"]["reason"] for row in rows] == ["no-match"] * 10
        assert sidecar_loads[0] == 1

    def test_single_lookups_load_the_sidecar_per_handle(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Positive control for the sidecar counter above."""
        from athenaeum import registry

        real_local = registry.local
        sidecar_loads = [0]

        class _CountingLocal:
            def __getattr__(self, name: str) -> object:
                return getattr(real_local, name)

            def state(self, kind: str) -> object:
                if kind == "body_email_index":
                    sidecar_loads[0] += 1
                return real_local.state(kind)

        monkeypatch.setattr(registry, "local", _CountingLocal())
        for n in range(3):
            _single(knowledge, f"stranger{n}@example.org", capsys)

        assert sidecar_loads[0] == 3

    def test_an_empty_batch_loads_nothing(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from athenaeum import contact_index_cache, entity_index_cache

        contacts = self._count(monkeypatch, contact_index_cache, "load_with_stats")
        entities = self._count(monkeypatch, entity_index_cache, "load_entity_index")

        assert _batch(knowledge, [], capsys, monkeypatch) == []
        assert contacts[0] == 0
        assert entities[0] == 0


class TestWithheldAndSensitiveFields:
    """The single-handle path's rules for withheld and sensitive values."""

    def test_values_are_withheld_by_default(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (row,) = _batch(knowledge, ["alex@example.org"], capsys, monkeypatch)
        resolution = row["resolution"]

        assert resolution["with_pii"] is False
        assert resolution["contact_values"] == []
        assert resolution["redactions"]
        assert "alex@example.org" not in json.dumps(resolution["redactions"])

    def test_include_sensitive_returns_values(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (row,) = _batch(
            knowledge, ["alex@example.org"], capsys, monkeypatch, include_sensitive=True
        )
        resolution = row["resolution"]

        assert resolution["redactions"] == []
        assert resolution["contact_values"][0]["identifier"] == "alex@example.org"
        assert resolution["contact_values"][0]["usage_class"] == "observed"

    def test_usage_class_filter_matches_recall(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        rows = _batch(
            knowledge,
            ["alex@example.org"],
            capsys,
            monkeypatch,
            include_sensitive=True,
            usage_class=["provided"],
        )
        single = _single(
            knowledge, "alex@example.org", capsys, include_sensitive=True, usage_class=["provided"]
        )

        assert rows[0]["resolution"] == single
        assert rows[0]["resolution"]["contact_values"] == []

    def test_restricted_audience_sees_an_unauthorized_page_as_not_found(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        handles = ["alex@example.org", "kim-widgets.example"]
        rows = _batch(
            knowledge, handles, capsys, monkeypatch, audience="secondary", include_sensitive=True
        )
        singles = [
            _single(knowledge, handle, capsys, audience="secondary", include_sensitive=True)
            for handle in handles
        ]

        assert [row["resolution"] for row in rows] == singles
        # alex's page has no `access:` tag, so a restricted caller is refused.
        assert rows[0]["resolution"]["resolved"] is False
        assert rows[0]["resolution"]["reason"] == "no-match"
        assert rows[0]["resolution"]["contact_values"] == []
        # kim's page is `access: open`.
        assert rows[1]["resolution"]["resolved"] is True


class TestCommandLine:
    """Input from stdin or a file; one JSON object per line, in input order."""

    def test_reads_handles_from_a_file_and_skips_blank_lines(
        self, knowledge: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        handles_file = tmp_path / "handles.txt"
        handles_file.write_text(
            "alex@example.org\n\n  stranger@example.org  \n\n", encoding="utf-8"
        )
        args = build_parser().parse_args(
            [
                "resolve-handles",
                "--file",
                str(handles_file),
                "--path",
                str(knowledge),
                "--cache-dir",
                str(knowledge.parent / "cache"),
            ]
        )

        assert args.func(args) == 0
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]

        assert [row["input"] for row in rows] == ["alex@example.org", "stranger@example.org"]
        assert rows[0]["resolution"]["resolved"] is True
        assert rows[1]["resolution"]["resolved"] is False

    def test_reads_handles_from_stdin(
        self,
        knowledge: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO("kim-widgets.example\nalex@example.org\n"))
        args = build_parser().parse_args(
            [
                "resolve-handles",
                "--path",
                str(knowledge),
                "--cache-dir",
                str(knowledge.parent / "cache"),
            ]
        )

        assert args.func(args) == 0
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]

        assert [row["resolution"]["uid"] for row in rows] == ["kim", "alex"]

    def test_unreadable_file_exits_1(
        self, knowledge: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = build_parser().parse_args(
            ["resolve-handles", "--file", str(tmp_path / "missing.txt"), "--path", str(knowledge)]
        )

        assert args.func(args) == 1
        assert "Cannot read handles" in capsys.readouterr().err

    def test_missing_wiki_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO("alex@example.org\n"))
        args = build_parser().parse_args(["resolve-handles", "--path", str(tmp_path)])

        assert args.func(args) == 1
        assert "Wiki directory not found" in capsys.readouterr().err
