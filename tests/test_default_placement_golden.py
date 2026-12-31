# SPDX-License-Identifier: Apache-2.0
"""A store using only the defaults places everything as before privacy rules (athenaeum#3998).

The golden file was written by this module from the code as it was BEFORE privacy
rules existed. It records, for each of six configurations (contact class mapped or
unmapped; ``access.contact_details`` unset, ``readable`` and ``protect``), the
compiled placement table, the answer for every page type and field, the text an
intake note is screened to, what the engine's contact writer and compiled-body
scrubber do for each page type, and the bytes of every file those writes and a set of
page writes leave on disk. Each configuration is read from an ``athenaeum.yaml``.
Regenerate only for a deliberate change of placement:
``ATHENAEUM_UPDATE_PLACEMENT_GOLDEN=1 pytest tests/test_default_placement_golden.py``.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import pii
from athenaeum.pii_attribution import build_attribution_context, scrub_compiled_contact_tokens
from athenaeum.storage import (
    compile_placement,
    facade_for,
    field_destination,
    load_config,
    placement_for,
    route_for,
)
from athenaeum.storage.facade import StorageFacade
from athenaeum.storage.screen import ScreeningError
from athenaeum.storage.value_routing import screen_note_for_intake

GOLDEN = Path(__file__).parent / "fixtures" / "privacy" / "default_placement_golden.json"

#: ``reference`` is the page type with no contact fields.
PAGE_TYPES = ("person", "company", "project", "reference")
FIELDS = ("emails", "phones", "former_emails", "alt_emails", "nickname", "addresses")

PROSE = (
    "Reach ada@example.com or +1 (555) 010-2030.\n"
    "The office is at 123 Maple Street, Springfield, IL 62704.\n"
)
PAGES = {
    "person": (
        "---\nuid: aaaa0001\ntype: person\nname: Ada Example\n"
        "emails:\n- ada@example.com\nphones:\n- +1 (555) 010-2030\n"
        "nickname: countess\n---\n\n" + PROSE
    ),
    "company": (
        "---\nuid: aaaa0002\ntype: company\nname: Acme Example\n"
        "emails:\n- hello@example.com\n---\n\n" + PROSE
    ),
    "project": (
        "---\nuid: aaaa0003\ntype: project\nname: Bridge Example\n"
        "phones:\n- +1 (555) 010-4050\n---\n\n" + PROSE
    ),
    "reference": (
        "---\nuid: aaaa0004\ntype: reference\nname: Style Guide\n---\n\n"
        "Plain notes. Questions go to style@example.com or +1 (555) 010-6070.\n"
    ),
}


def _config(mapped: bool, contact: str) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "storage": {
            "history": "none",
            "adapters": {
                "vault": {
                    "backing_store": "markdown",
                    "surface_root": "vault",
                    "sensitive": True,
                    "corpus_policy": {
                        "embedded": False,
                        "recallable": False,
                        "merge_eligible": False,
                    },
                }
            },
        }
    }
    if mapped:
        cfg["storage"]["mapping"] = {"pii": "vault"}
    if contact != "unset":
        value: Any = "readable" if contact == "readable" else {"protect": "vault"}
        cfg["access"] = {"version": 2, "contact_details": value}
    return cfg


SCENARIOS = {
    f"{'mapped' if mapped else 'unmapped'}-{contact}": _config(mapped, contact)
    for mapped in (True, False)
    for contact in ("unset", "readable", "protect")
}


def _placements(cfg: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "entries": [
            [e.kind, list(e.key), e.location, e.setting, e.scope]
            for e in compile_placement(cfg).entries
        ],
        "value_class": [placement_for(cfg, value_class="pii").location],
    }
    for page_type in (*PAGE_TYPES, None):
        for field in (*FIELDS, None):
            written = placement_for(cfg, page_type=page_type, field=field)
            answer: list[Any] = [written.location, written.rule, written.origin]
            on_page = placement_for(cfg, page_type=page_type, field=field, on_page=True)
            answer += [on_page.location, on_page.rule]
            if page_type is not None:
                decision = route_for(page_type, field, config=cfg)
                answer += [list(decision.targets), decision.rule, decision.discarded]
            out[f"{page_type}.{field}"] = answer
    return out


def _is_attribution(path: Path, root: Path) -> bool:
    return path.is_file() and any(
        p.startswith("_attribution") for p in path.relative_to(root).parts
    )


def _engine_writes(store: Any, cfg: dict[str, Any]) -> dict[str, Any]:
    """The contact writer and the compiled-body scrubber, once per page type."""
    out: dict[str, Any] = {}
    context = build_attribution_context(store, cfg)
    for index, (page_type, text) in enumerate(PAGES.items(), start=1):
        uid = f"aaaa000{index}"
        dest = field_destination(
            store,
            cfg,
            uid=uid,
            field="emails",
            page_type=page_type,
            entity_page_type=pii.entity_page_type,
        )
        written = None
        if dest is not None:
            written = pii.record_contact_value(
                dest,
                f"new-{page_type}@example.com",
                uid=uid,
                usage_class="observed",
                source="golden",
                observed_at="2026-01-01",
            ).outcome
        try:
            scrubbed, removed = scrub_compiled_contact_tokens(
                text.split("---\n\n", 1)[1],
                subject_uid=uid,
                source_ref="golden",
                context=context,
                target_name=page_type,
                target_type=page_type,
            )
        except ScreeningError:
            # What the code did here before privacy rules existed.
            scrubbed, removed = "ScreeningError", []
        out[page_type] = {"writer": written, "scrubbed": scrubbed, "removed": sorted(removed)}
    return out


def _undated(text: str) -> str:
    """*text* with the day a vault record was written replaced, so any day matches."""
    return re.sub(r"(?m)^created: '\d{4}-\d{2}-\d{2}'$", "created: '<today>'", text)


#: The private record of a value; its id is drawn when it is made.
_RECORD = re.compile(r"/sensitivity/contact-details/([0-9a-f]{32})\.md$")


def _without_ids(files: dict[str, str]) -> dict[str, str]:
    """*files* with the private records numbered in the order of their text, and their index
    without the ids and hashes, so any store matches."""
    out, records = {}, []
    for path, text in files.items():
        if found := _RECORD.search(path):
            records.append((path[: found.start(1)], text.replace(found[1], "<id>")))
        elif path.endswith("/sensitivity/contact-details/_index.jsonl"):
            out[path] = re.sub(r"\b(?:[0-9a-f]{64}|[0-9a-f]{32})\b", "<drawn>", text)
        else:
            out[path] = text
    for number, (folder, text) in enumerate(sorted(records), start=1):
        out[f"{folder}<record {number}>.md"] = text
    return out


def _written(root: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    (root / "wiki").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    cfg = load_config(root)
    store = facade_for(root, cfg)
    with pytest.MonkeyPatch.context() as patch:
        # Where values are placed, not whether the page may have them (athenaeum#4002).
        patch.setattr(StorageFacade, "_hold_uncleared", lambda *_args, **_kwargs: None)
        for page_type, text in PAGES.items():
            store.pages.put(f"{page_type}.md", text.encode("utf-8"), page_type=page_type)
    engine = _engine_writes(store, cfg)
    files = {
        path.relative_to(root).as_posix(): _undated(path.read_text(encoding="utf-8"))
        for top in ("wiki", "vault", "excluded")
        for path in sorted((root / top).rglob("*"))
        if path.is_file()
        # these stores declare a private location, so they hold the record of having
        # settings (athenaeum#4552), which is no placement
        and path.name != "settings-seen"
        and not path.name.startswith(".")
        and not any(part.startswith("_attribution") for part in path.parts)
    }
    # Attribution records are named with a key drawn per store: record only where they are.
    attribution = sorted(
        {p.parent.relative_to(root).as_posix() for p in root.rglob("*") if _is_attribution(p, root)}
    )
    intake = screen_note_for_intake(PAGES["person"], config=cfg, knowledge_root=root)
    return {
        "placements": _placements(cfg),
        "files": _without_ids(files),
        "attribution_folders": attribution,
        "intake": intake,
        "engine": engine,
    }


def _snapshot(name: str, root: Path) -> dict[str, Any]:
    return _written(root, SCENARIOS[name])


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_default_store_places_everything_as_before(name: str, tmp_path: Path) -> None:
    snapshot = json.loads(json.dumps(_snapshot(name, tmp_path / "knowledge")))
    golden: dict[str, Any] = {}
    if GOLDEN.is_file():
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    if os.environ.get("ATHENAEUM_UPDATE_PLACEMENT_GOLDEN"):
        golden[name] = snapshot
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(golden, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    assert snapshot == golden[name]


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_a_parked_value_is_in_one_private_file(name: str, tmp_path: Path) -> None:
    """The suspect names the private record and has no value itself (athenaeum#4517)."""
    root = tmp_path / "knowledge"
    snapshot = _snapshot(name, root)
    parked = {value for page in snapshot["engine"].values() for value in page["removed"]}
    assert parked == {
        "ada@example.com",
        "style@example.com",
        "+1 (555) 010-2030",
        "+1 (555) 010-6070",
    }
    private = [p for top in ("vault", "excluded") for p in (root / top).rglob("*") if p.is_file()]
    suspects = [p for p in private if p.parent.name == "suspects"]
    assert len(suspects) == 8
    # What writing the four pages stored is no parked value: the pages themselves, and with
    # ``protect`` one record for each value taken off a page.
    pages = {f"{page_type}.md" for page_type in PAGES}
    parking = [p for p in private if p.name not in pages and p.parent.name != "pii"]
    assert set(suspects) < set(parking)
    texts = [p.read_text(encoding="utf-8") for p in parking]
    assert {value: sum(value in text for text in texts) for value in parked} == dict.fromkeys(
        parked, 1
    )
