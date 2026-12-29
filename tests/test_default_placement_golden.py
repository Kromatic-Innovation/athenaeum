# SPDX-License-Identifier: Apache-2.0
"""A store using only the defaults places everything as before privacy rules (athenaeum#3998).

The golden file was written by this module from the code as it was BEFORE privacy
rules existed. It records, for each of six configurations (contact class mapped or
unmapped; ``access.contact_details`` unset, ``readable`` and ``protect``), the
compiled placement table, the answer for every page type and field, the text an
intake note is screened to, and the bytes of every file a set of page writes leaves
on disk. Regenerate only for a deliberate change of placement:
``ATHENAEUM_UPDATE_PLACEMENT_GOLDEN=1 pytest tests/test_default_placement_golden.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage import compile_placement, facade_for, placement_for, route_for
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
        "Plain notes with no contact values.\n"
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


def _written(root: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    (root / "wiki").mkdir(parents=True)
    store = facade_for(root, cfg)
    for page_type, text in PAGES.items():
        store.pages.put(f"{page_type}.md", text.encode("utf-8"), page_type=page_type)
    files = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for top in ("wiki", "vault", "excluded")
        for path in sorted((root / top).rglob("*"))
        if path.is_file() and not path.name.startswith(".")
    }
    intake = screen_note_for_intake(PAGES["person"], config=cfg, knowledge_root=root)
    return {"files": files, "intake": intake}


def _snapshot(name: str, root: Path) -> dict[str, Any]:
    cfg = SCENARIOS[name]
    return {"placements": _placements(cfg), **_written(root, cfg)}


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
