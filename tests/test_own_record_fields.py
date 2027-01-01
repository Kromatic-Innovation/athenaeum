# SPDX-License-Identifier: Apache-2.0
"""The fields athenaeum writes on records outside the corpus (athenaeum#4481).

``pii.OWN_RECORD_FIELDS`` is the one list of them, and ``athenaeum doctor`` asks
for no rule for a field on it. Here every writer of such a record runs for real:
a field it writes that is neither on the list nor a contact field fails the test,
and so does a listed field no writer makes. A new writer fails
:func:`test_every_writer_is_run_here` until it is added.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import contact_record_fold, pii, pii_attribution, storage_migrate
from athenaeum.models import parse_frontmatter
from athenaeum.storage import content_reader_for, facade_for
from athenaeum.storage.markers import render_vault_record
from athenaeum.store_decisions import open_store_scope
from athenaeum.vault_declaration import scan_undeclared_fields

UID = "person-alex"
CONTACT_FIELDS = ("emails", "phones", "former_emails", "alt_emails")
CONFIG: dict[str, Any] = {
    "storage": {
        "mapping": {"pii": "excluded"},
        "routes": [
            {"page_type": "person", "fields": list(CONTACT_FIELDS), "to": ["excluded"]},
        ],
    }
}
SEEN = {"source": "script:test", "observed_at": "2026-12-28"}
OBSERVED = pii.USAGE_CLASS_OBSERVED

PAGE = """---
uid: person-alex
type: person
name: Alex Example
emails:
- alex@example.org
phones:
- +1 555 010 0100
---

Notes about Alex.
"""


def _store(root: Path) -> Any:
    return facade_for(root, CONFIG)


def _record(root: Path, text: str, name: str = "alex.md") -> Path:
    path = root / "excluded" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _migrate(root: Path) -> None:
    plan = storage_migrate.plan_pii_migration(
        root / "wiki" / f"{UID}.md", CONFIG, _store(root)
    )
    assert plan.excluded_page_text
    _record(root, plan.excluded_page_text)


def _mint_contact(root: Path) -> None:
    for field, value in (("emails", "alex@example.org"), ("phones", "+1 555 010 0100")):
        pii.record_contact_value(
            root / "excluded", value, uid=UID, name="Alex Example", usage_class=OBSERVED,
            field=field, **SEEN,
        )
    # Listed already, so this one is classified and added to the second field.
    pii.record_contact_value(
        root / "excluded", "alex@example.org", uid=UID, usage_class=OBSERVED,
        field="alt_emails", **SEEN,
    )
    pii.classify_contact_value(
        root / "excluded", "alex@example.org", usage_class=OBSERVED, **SEEN
    )


def _place_alias(root: Path) -> None:
    placed = pii.place_contact_value(
        root / "excluded", "lex@example.org", verdict="alias", target_uid=UID,
        target_name="Alex Example", alias_relation=pii.IDENTIFIER_RELATIONS[0],
        original_source="raw/note.md", observed_at="2026-12-28", apply=True,
    )
    assert placed.outcome == pii.PLACEMENT_FILED


def _bounce(root: Path) -> None:
    """A bounce with no record, then one on a person's record, then the fold of the first."""
    mark = {"diagnostic": "550 5.1.1 user unknown", **SEEN}
    pii.mark_bounced(root / "excluded", "alex@example.org", **mark)
    _record(root, f"---\nuid: {UID}\npii: true\nemails:\n- alex@example.org\n---\n", "person.md")
    assert pii.fold_orphaned_bounce_marks(root / "excluded", dry_run=False).folded


def _retire(root: Path) -> None:
    path = _record(root, f"---\nuid: {UID}\npii: true\nemails:\n- a@example.org\n---\n")
    done = pii.retire_contact_record(
        root / "excluded", path, folded_into="person-bo", reason="test"
    )
    done.retired_as.rename(path)  # back under a name the scan reads


def _fold(root: Path) -> None:
    text = "---\nuid: {}\npii: true\nemails:\n- {}\n---\n"
    absorbed = _record(root, text.format("person-old", "old@example.org"), "person-old.md")
    folded = contact_record_fold.fold_contact_record(
        root / "excluded", absorbed, canonical_uid=UID,
        index=pii.ExcludedRecordIndex(root / "excluded"),
    )
    assert folded.canonical_records_minted == 1
    # Its note for the undo: back under a name the scan reads (athenaeum#4558).
    absorbed.with_name("person-old.md.retired").rename(absorbed)
    keep = _record(root, text.format("person-bo", "bo@example.org"), "person-bo.md")
    copy = _record(root, text.format("person-bo", "bo2@example.org"), "copy.md")
    summary = contact_record_fold.fold_duplicate_record(
        root / "excluded", "person-bo", copy, keep
    )
    assert summary.copies_folded == 1 and not summary.errors


def _section(root: Path) -> None:
    assert pii.write_record_section(
        _store(root), CONFIG, UID, "test_section", "k", {"v": "x"},
        targets=("excluded",), reader=content_reader_for(root),
    )
    assert pii.write_record_section(
        _store(root), CONFIG, UID, "test_section", "k2", {"v": "x"},
        targets=("excluded",), reader=content_reader_for(root),
    )
    assert pii.delete_record_section(
        _store(root), CONFIG, UID, "test_section", "k", targets=("excluded",)
    )


def _suspect(root: Path) -> None:
    context = pii_attribution.build_attribution_context(_store(root), CONFIG)
    verdict = pii_attribution.check_contact_attribution(
        "noreply@example.org", target_uid=UID, target_name="Alex Example",
        target_type="person", source_ref="raw/note.md",
        writer=pii_attribution.WRITER_OBSERVED_CONTACT, context=context,
    )
    path = pii_attribution.park_suspect(
        context, "noreply@example.org", verdict, target_uid=UID, target_name="Alex Example",
        writer=pii_attribution.WRITER_OBSERVED_CONTACT, source_ref="raw/note.md", shadow=True,
    )
    # ``candidates`` is empty on this verdict; a value makes the scan look at it.
    text = path.read_text(encoding="utf-8")
    assert "candidates: []" in text
    path.write_text(text.replace("candidates: []", "candidates: [person-bo]"), encoding="utf-8")
    assert pii_attribution.record_suspect_judgement(
        context, suspect_id=path.stem,
        question_class=pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE,
        judgement=pii_attribution.AttributionJudgement(verdict=pii_attribution.JUDGEMENT_OWN),
        calibrated_p=0.7, threshold=0.99,
    )


def _routed_value(root: Path) -> None:
    text = render_vault_record(
        record_id="0" * 32, sensitivity_class="secret", source_ref="raw/note.md", value="hush"
    )
    _record(root, text, f"sensitivity/secret/{'0' * 32}.md")


def _withheld(root: Path) -> None:
    from athenaeum.storage.withheld import Card, HeldIn

    held_in = HeldIn(UID, "emails", "0" * 64, "excluded", f"{UID}.md")
    card = Card(
        "1" * 32, "contact-details", "emails", "matched", (UID, "page-b"), held_in,
        on=(("page-b", "unsure"),), seems=(("page-b", "a work address"),),
    )
    text = card.render("somebody@example.org")
    _record(root, text, f"sensitivity/contact-details/{'1' * 32}.md")


def _suspect_from_before(root: Path) -> None:
    _suspect(root)
    (path,) = (root / "excluded" / "_attribution" / "suspects").glob("*.md")
    text = path.read_text(encoding="utf-8")
    before = "---\nvalue: x@example.org\nplaced_on: uid-a\nmerged_into: uid-a\n"
    path.write_text(text.replace("---\n", before, 1), encoding="utf-8")


WRITERS: dict[str, Callable[[Path], None]] = {
    "migration": _migrate,
    "contact": _mint_contact,
    "alias": _place_alias,
    "bounce": _bounce,
    "retirement": _retire,
    "fold": _fold,
    "section": _section,
    "suspect": _suspect,
    "suspect-from-before": _suspect_from_before,
    "routed-value": _routed_value,
    "withheld-value": _withheld,
}

#: Each function that renders such a record, and the writer above that runs it.
RENDERERS: dict[str, str] = {
    "pii.classify_contact_value": "contact",
    "pii._ensure_field_lists_identifier": "contact",
    "pii.record_contact_value": "contact",
    "pii._stamp_placement_provenance": "alias",
    "pii.mark_bounced": "bounce",
    "pii.fold_orphaned_bounce_marks": "bounce",
    "pii.retire_contact_record": "retirement",
    "pii.write_surface_record": "section",
    "pii.write_record_section": "section",
    "pii.delete_record_section": "section",
    "pii_attribution.park_suspect": "suspect",
    "pii_attribution.record_suspect_judgement": "suspect",
    "storage_migrate._render_excluded_record": "migration",
    "storage_migrate.plan_pii_migration": "migration",
    "contact_record_fold.fold_duplicate_record": "fold",
    "contact_record_fold.fold_contact_record": "fold",
    "storage.markers.render_vault_record": "routed-value",
}

#: Functions of the same modules that render a page, or only take entries off a record.
NOT_A_RECORD_WRITER = {
    "pii_attribution.settle_suspect",  # a suspect file
    "storage_migrate.plan_name_email_rename",
    "contact_record_repair.apply_contact_record_repair",
    "contact_record_fold.carry_the_rest",  # renders fields as text; the two folds write
}


def _knowledge(root: Path) -> Path:
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / "excluded").mkdir()
    (root / "wiki" / f"{UID}.md").write_text(PAGE, encoding="utf-8")
    return root


def _run(name: str, root: Path) -> list[dict[str, Any]]:
    _knowledge(root)
    with open_store_scope(root, CONFIG):
        WRITERS[name](root)
    records = [
        parse_frontmatter(path.read_text(encoding="utf-8"))[0]
        for path in pii.iter_contact_records(root / "excluded")
    ]
    assert records
    return records


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_a_writer_adds_no_field_that_is_not_listed(name: str, tmp_path: Path) -> None:
    root = tmp_path / "kb"
    for meta in _run(name, root):
        unlisted = set(meta) - pii.own_record_fields(meta) - set(CONTACT_FIELDS)
        assert not unlisted, f"add to pii.OWN_RECORD_FIELDS: {sorted(unlisted)}"
    # The same through the scan doctor uses: the contact fields have a rule here.
    assert scan_undeclared_fields(CONFIG, _store(root)) == ()


def test_every_listed_field_is_written(tmp_path: Path) -> None:
    """No stale entry: a listed field no writer makes would hide an operator's field."""
    listed = set().union(*(fields for _, fields in pii.OWN_RECORD_FIELDS))
    written: set[str] = set()
    for name in WRITERS:
        for meta in _run(name, tmp_path / name):
            written |= set(meta)
    # ``type`` is the class of a page kept whole outside the corpus, not of a record.
    assert listed - written == {"type"}


def test_every_writer_is_run_here() -> None:
    package = Path(pii.__file__).parent
    found: set[str] = set()
    for module in sorted({name.rpartition(".")[0] for name in {*RENDERERS, *NOT_A_RECORD_WRITER}}):
        tree = ast.parse((package / f"{module.replace('.', '/')}.py").read_text(encoding="utf-8"))
        for func in tree.body:
            if not isinstance(func, ast.FunctionDef):
                continue
            calls = {
                node.func.id
                for node in ast.walk(func)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }
            if calls & {"render_frontmatter", "write_surface_record"}:
                found.add(f"{module}.{func.name}")
    assert found == set(RENDERERS) | NOT_A_RECORD_WRITER
    assert set(RENDERERS.values()) | {"suspect-from-before", "withheld-value"} == set(WRITERS)


def test_a_field_counts_only_on_its_own_kind_of_record() -> None:
    own = pii.own_record_fields({"uid": "x", "value": 1, "created": "2026-01-01", "name": "X"})
    assert not own & {"value", "created", "name", "writer", "updated_at"}
