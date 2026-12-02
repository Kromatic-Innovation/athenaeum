# SPDX-License-Identifier: Apache-2.0
"""What screening a directory-view write does, recorded (athenaeum#3522, athenaeum#3225).

TRANSITIONAL: a view bound to a facade that has a classifier runs the treatment the
object's declaration names (athenaeum#3521) *without applying it*, just before the
privacy step applies the same treatment, and appends one row to the machine-local
``view_privacy_audit`` ledger. The recorded outcome and the applied one agree.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local, wiki_dir
from athenaeum.storage.screen import ScreeningError, Span
from tests.storage.facade_support import facade
from tests.storage.test_screening import config as screening_config

#: A value the test classifier calls ``pii`` (routed to a vault by ``screening_config``).
#: Letters only, so no timestamp or counter in a row can contain a piece of it by chance.
PLANTED = "Qorvexfrimbleton"
NOTE = f"---\ntype: person\n---\nMet {PLANTED} on Tuesday.\n".encode()


class PlantedClassifier:
    """Finds :data:`PLANTED`; a test-only :class:`~athenaeum.storage.Classifier`."""

    def __init__(self) -> None:
        self.calls = 0

    def classify(self, text: str, *, page_type: str | None, source: str | None) -> list[Span]:
        self.calls += 1
        at = text.find(PLANTED)
        return [] if at == -1 else [Span("pii", at, at + len(PLANTED))]


def rows(tmp_path: Path) -> list[dict[str, Any]]:
    return local.ledger(wiki_dir.PRIVACY_AUDIT_KIND, cache_dir=tmp_path / "cache").read()


def bound(tmp_path: Path, classifier: Any = None) -> Any:
    store = facade(
        tmp_path,
        screening_config(),
        classifier=PlantedClassifier() if classifier is None else classifier,
    )
    return store


def test_would_rewrite_is_recorded_and_the_rewrite_is_applied(tmp_path: Path) -> None:
    store = bound(tmp_path)
    wiki = tmp_path / "knowledge" / "wiki"
    with acting_as(Caller.system("cli")):
        storage.dir_view(wiki).pages.put("met.md", NOTE)
        storage.dir_view(wiki).pages.put("plain.md", b"nothing private here\n")
    stored = (wiki / "met.md").read_bytes()
    assert stored != NOTE and PLANTED.encode() not in stored  # the outcome recorded is applied
    assert (wiki / "plain.md").read_bytes() == b"nothing private here\n"
    found = {row["artifact"]: row for row in rows(tmp_path)}
    met = found["met.md"]
    assert met["outcome"] == "would_rewrite"
    assert met["namespace"] == "pages"
    assert met["treatment"] == "route"
    assert met["classes"] == ["pii"]
    assert met["caller"] == "system:cli"
    assert met["at"]
    assert found["plain.md"]["outcome"] == "unchanged"
    assert found["plain.md"]["classes"] == []
    del store


def test_would_refuse_is_recorded_for_a_verify_artifact_and_the_write_is_refused(
    tmp_path: Path,
) -> None:
    store = bound(tmp_path)
    wiki = tmp_path / "knowledge" / "wiki"
    row = json.dumps({"id": "r1", "accepted_by": PLANTED}) + "\n"
    with acting_as(Caller.system("cli")):
        view = storage.dir_view(wiki)
        with pytest.raises(ScreeningError):
            view.files.put("_index.md", NOTE)  # state: a machine record, verify
        with pytest.raises(ScreeningError):
            view.files.append("_raise_acceptance.jsonl", row.encode())  # a verify ledger
    assert not (wiki / "_index.md").exists()
    assert not (wiki / "_raise_acceptance.jsonl").exists()
    found = {r["artifact"]: r for r in rows(tmp_path)}
    for name, namespace in (("_index.md", "state"), ("_raise_acceptance.jsonl", "ledgers")):
        assert found[name]["treatment"] == "verify", name
        assert found[name]["namespace"] == namespace, name
        assert found[name]["outcome"] == "would_refuse", name
        assert found[name]["classes"] == ["pii"], name
    del store


def test_audit_row_never_contains_a_value(tmp_path: Path) -> None:
    store = bound(tmp_path)
    wiki = tmp_path / "knowledge" / "wiki"
    with acting_as(Caller.system("cli")):
        view = storage.dir_view(wiki)
        view.pages.put("met.md", NOTE)
        with pytest.raises(ScreeningError):
            view.files.put("_index.md", NOTE)
        view.files.append("_drops.jsonl", (json.dumps({"excerpt": PLANTED}) + "\n").encode())
        with pytest.raises(ScreeningError):
            view.files.append("_raise_acceptance.jsonl", (json.dumps({PLANTED: 1}) + "\n").encode())
    written = rows(tmp_path)
    assert len(written) == 4
    assert {r["outcome"] for r in written} == {"would_rewrite", "would_refuse"}
    text = (tmp_path / "cache" / local.kind(wiki_dir.PRIVACY_AUDIT_KIND).relpath).read_text()
    pieces = {
        PLANTED[i:j].casefold() for i in range(len(PLANTED)) for j in range(i + 4, len(PLANTED) + 1)
    }
    leaked = sorted(piece for piece in pieces if piece in text.casefold())
    assert not leaked, leaked
    del store


def test_audit_failure_does_not_fail_the_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = bound(tmp_path)

    real = wiki_dir.local.ledger

    def refuse(name: str, **kw: Any) -> Any:
        if name != wiki_dir.PRIVACY_AUDIT_KIND:
            return real(name, **kw)  # the facade's own access audit still works
        raise OSError(f"disk full writing {PLANTED}")

    monkeypatch.setattr(wiki_dir.local, "ledger", refuse)
    wiki = tmp_path / "knowledge" / "wiki"
    with acting_as(Caller.system("cli")), caplog.at_level("WARNING"):
        version = storage.dir_view(wiki).pages.put("met.md", NOTE)
        storage.dir_view(wiki).files.append("_drops.jsonl", b'{"excerpt": "x"}\n')
    assert version
    assert PLANTED.encode() not in (wiki / "met.md").read_bytes()  # screened all the same
    assert b'"excerpt"' in (wiki / "_drops.jsonl").read_bytes()
    assert "privacy audit" in caplog.text
    assert PLANTED not in caplog.text  # the log names the failure, never its text
    del store


def test_a_classifier_that_raises_is_recorded_as_a_refusal_and_the_write_is_refused(
    tmp_path: Path,
) -> None:
    """The facade's own write raises out of the same classifier, so the switch would refuse."""

    class Broken(PlantedClassifier):
        def classify(self, text: str, *, page_type: str | None, source: str | None) -> list[Span]:
            raise RuntimeError(f"classifier broke on {text}")

    store = bound(tmp_path, Broken())
    wiki = tmp_path / "knowledge" / "wiki"
    with acting_as(Caller.system("cli")), pytest.raises(RuntimeError):
        storage.dir_view(wiki).pages.put("met.md", NOTE)
    assert not (wiki / "met.md").exists()
    (row,) = rows(tmp_path)
    assert (row["outcome"], row["classes"]) == ("would_refuse", [])
    assert PLANTED not in json.dumps(row)
    del store


def test_unbound_view_and_no_classifier_record_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Any] = []
    real = wiki_dir.local.ledger

    def spy(name: str, **kw: Any) -> Any:
        if name == wiki_dir.PRIVACY_AUDIT_KIND:
            opened.append(kw)
        return real(name, **kw)

    monkeypatch.setattr(wiki_dir.local, "ledger", spy)
    # A view no facade owns (an opaque object: it cannot write store content).
    loose = tmp_path / "loose"
    storage.dir_view(loose).files.put("_witness_anchors/a.ots", NOTE)
    assert (loose / "_witness_anchors" / "a.ots").read_bytes() == NOTE
    # A view bound to a facade with no classifier.
    store = facade(tmp_path, screening_config())
    assert store._classifier is None
    wiki = tmp_path / "knowledge" / "wiki"
    with acting_as(Caller.system("cli")):
        storage.dir_view(wiki).pages.put("met.md", NOTE)
    assert (wiki / "met.md").read_bytes() == NOTE  # no classifier: nothing to screen with
    assert opened == []
    assert rows(tmp_path) == []
    del store


# -- the report -------------------------------------------------------------------------


def test_report_groups_rows_by_artifact_and_outcome(tmp_path: Path) -> None:
    store = bound(tmp_path)
    wiki = tmp_path / "knowledge" / "wiki"
    with acting_as(Caller.system("cli")):
        view = storage.dir_view(wiki)
        view.pages.put("met.md", NOTE)
        view.pages.put("met.md", NOTE)
        view.pages.put("met.md", b"clean\n")
        with pytest.raises(ScreeningError):
            view.files.put("_index.md", NOTE)
    groups = wiki_dir.privacy_audit_report(rows(tmp_path))
    by_key = {(g["namespace"], g["artifact"], g["outcome"]): g for g in groups}
    assert by_key[("pages", "met.md", "would_rewrite")]["count"] == 2
    assert by_key[("pages", "met.md", "would_rewrite")]["classes"] == ["pii"]
    assert by_key[("pages", "met.md", "unchanged")]["count"] == 1
    assert by_key[("state", "_index.md", "would_refuse")]["treatment"] == "verify"
    # Refusals sort first, then rewrites: the groups a resolution is owed for lead.
    assert [g["outcome"] for g in groups][:2] == ["would_refuse", "would_rewrite"]
    text = wiki_dir.render_privacy_audit_report(groups)
    assert "pages:met.md" in text and "would_rewrite" in text
    del store


def test_the_command_prints_the_grouped_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum.cli import main

    store = bound(tmp_path)
    with acting_as(Caller.system("cli")), pytest.raises(ScreeningError):
        storage.dir_view(tmp_path / "knowledge" / "wiki").files.put("_index.md", NOTE)
    cache = str(tmp_path / "cache")
    assert main(["storage", "privacy-audit", "--cache-dir", cache, "--json"]) == 0
    (group,) = json.loads(capsys.readouterr().out)
    assert group == {
        "namespace": "state",
        "artifact": "_index.md",
        "treatment": "verify",
        "outcome": "would_refuse",
        "count": 1,
        "classes": ["pii"],
    }
    assert main(["storage", "privacy-audit", "--cache-dir", cache]) == 0
    out = capsys.readouterr().out
    assert "state:_index.md" in out and "would_refuse=1" in out and PLANTED not in out
    del store
