# SPDX-License-Identifier: Apache-2.0
"""The corrections applier and the trust policy (athenaeum#4177).

The two files under ``tests/fixtures/corrections_trust_policy`` were recorded
from the applier before it could ask a policy. They say what athenaeum's own
rules decide, so they are not regenerated to make a change pass.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from athenaeum.cli import main
from athenaeum.corrections import process_correction_record
from athenaeum.precedence import SOURCE_PRECEDENCE_TIERS
from tests.reader_support import reader_over
from tests.store_support import wiki_index

FIXTURES = Path(__file__).parent / "fixtures" / "corrections_trust_policy"
SOURCE_TYPES = tuple(token for tier in SOURCE_PRECEDENCE_TIERS for token in tier)
PAGE_UPDATED = "2026-06-15"
#: The incoming date against the page's, and whether the page has a date at all.
DATES: dict[str, tuple[str | None, bool]] = {
    "before": ("2026-06-14", True),
    "equal": (PAGE_UPDATED, True),
    "after": ("2026-06-16", True),
    "missing": (None, True),
    "page-undated": (PAGE_UPDATED, False),
}
FIELDS = {"set": "job_title", "remove": "skills"}
VALUES = {"set": "New title", "remove": "old-skill"}
EDGES = [
    {"domain": {"entity_type": "person"}, "over": "script", "under": "user"},
    {"domain": {"field": "job_title"}, "over": "claude", "under": "linkedin"},
    {"over": "wikipedia", "under": "agent-observed"},
    {"over": "agent-observed", "under": "wikipedia"},
    {"domain": {"field": "skills"}, "over": "api:new-ref", "under": "twitter"},
    {"over": "user", "under": "model-prior"},
]


def _config(*, edges: bool) -> dict[str, Any]:
    librarian: dict[str, Any] = {
        "corrections": {
            "fields": {
                "job_title": {"shape": "scalar", "writers": ["feed"]},
                "skills": {"shape": "list", "writers": ["feed"]},
            }
        }
    }
    if edges:
        librarian["source_trust_enabled"] = True
        librarian["source_trust_edges"] = EDGES
    return {"librarian": librarian}


def _page_uid(existing: str, dated: bool) -> str:
    return f"person-{existing}-{'dated' if dated else 'undated'}"


def _write_pages(wiki: Path) -> None:
    wiki.mkdir(parents=True)
    for existing in SOURCE_TYPES:
        for dated in (True, False):
            uid = _page_uid(existing, dated)
            lines = [
                "---",
                f"uid: {uid}",
                "type: person",
                f"name: Pat {existing} {dated}",
                *([f"updated: '{PAGE_UPDATED}'"] if dated else []),
                "job_title: Old title",
                "skills:",
                "  - old-skill",
                "field_sources:",
                f"  job_title: '{existing}:old-ref'",
                "  skills:",
                "    - value: old-skill",
                f"      source: '{existing}:old-ref'",
                "---",
                "",
                "Body.",
                "",
            ]
            (wiki / f"{uid}.md").write_text("\n".join(lines), encoding="utf-8")


def build_table(
    root: Path, open_store: Any, config_extra: dict[str, Any] | None = None, **kwargs: Any
) -> list[str]:
    """One line per case: what the applier decided, and the reason it gave.

    *config_extra* is merged into the configuration, and *kwargs* go to
    :func:`process_correction_record`.
    """
    wiki = root / "wiki"
    _write_pages(wiki)
    store = open_store(root)
    index = wiki_index(wiki, reader=reader_over(root))
    envelope = {"schema_version": 1, "submitter": "feed", "defaults": {}}
    lines: list[str] = []
    for edges in (False, True):
        config = {**_config(edges=edges), **(config_extra or {})}
        for operation, field in FIELDS.items():
            for incoming in SOURCE_TYPES:
                for existing in SOURCE_TYPES:
                    for date_case, (observed_at, dated) in DATES.items():
                        record = {
                            "record": "correction",
                            "target": {"uid": _page_uid(existing, dated)},
                            "op": operation,
                            "field": field,
                            "value": VALUES[operation],
                            "source": f"{incoming}:new-ref",
                        }
                        if observed_at is not None:
                            record["observed_at"] = observed_at
                        result = process_correction_record(
                            record,
                            envelope,
                            index=index,
                            store=store,
                            registry_entities={},
                            config=config,
                            dry_run=True,
                            **kwargs,
                        )
                        case = "|".join(
                            [
                                operation,
                                "edges" if edges else "plain",
                                incoming,
                                existing,
                                date_case,
                            ]
                        )
                        lines.append(f"{case}\t{result.disposition}\t{result.reason}")
    return lines


def _recorded_table() -> list[str]:
    return (FIXTURES / "table.tsv").read_text(encoding="utf-8").splitlines()


def test_the_table_is_what_was_recorded(tmp_path: Path, open_test_store: Any) -> None:
    assert build_table(tmp_path, open_test_store) == _recorded_table()


def _write_dryrun_store(root: Path) -> None:
    """A knowledge root with edges on file (flag off) and one batch."""
    _write_pages(root / "wiki")
    config = _config(edges=True)
    config["librarian"]["source_trust_enabled"] = False
    # JSON is YAML.
    (root / "athenaeum.yaml").write_text(json.dumps(config), encoding="utf-8")
    raw = root / "raw" / "feed"
    raw.mkdir(parents=True)
    envelope = {
        "record": "batch",
        "schema_version": 1,
        "submitter": "feed",
        "batch_id": "20260806T030000Z-1a2b3c4d",
        "created_at": "2026-08-06T03:00:00Z",
    }
    lines = [json.dumps(envelope)]
    for operation, incoming, existing in [
        ("set", "script", "user"),
        ("set", "claude", "linkedin"),
        ("set", "wikipedia", "agent-observed"),
        ("set", "user", "model-prior"),
        ("remove", "script", "user"),
        ("remove", "api", "twitter"),
        ("remove", "wikipedia", "agent-observed"),
    ]:
        record = {
            "record": "correction",
            "target": {"uid": _page_uid(existing, True)},
            "op": operation,
            "field": FIELDS[operation],
            "value": VALUES[operation],
            "source": f"{incoming}:new-ref",
            "observed_at": "2026-06-16",
        }
        lines.append(json.dumps(record))
    (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def dryrun_output(root: Path) -> str:
    """``corrections-trust-dryrun --json``, with the temporary root named ``<ROOT>``."""
    _write_dryrun_store(root)
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["corrections-trust-dryrun", "--path", str(root), "--json"]) == 0
    return out.getvalue().replace(str(root.resolve()), "<ROOT>")


def test_the_dryrun_report_is_what_was_recorded(tmp_path: Path) -> None:
    recorded = (FIXTURES / "trust_dryrun.json").read_text(encoding="utf-8")
    assert dryrun_output(tmp_path) == recorded
