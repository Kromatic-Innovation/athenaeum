# SPDX-License-Identifier: Apache-2.0
"""A two-page store, a scripted model and a librarian run over them (athenaeum#3999).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic as anthropic_mod
import pytest
import yaml

from athenaeum import entity_resolution, storage
from athenaeum.librarian import run
from athenaeum.request_context import RequestContext
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.storage.loading import load_config
from tests.offline_embeddings import embed_one
from tests.test_batch_mode import _clean_env, _FakeClient

PERSON_UID = "aaaa0001"
COMPANY_UID = "aaaa0002"
PERSON_PAGE = f"{PERSON_UID}-ada-quill.md"
COMPANY_PAGE = f"{COMPANY_UID}-larkspur-press.md"
PRIVATE_EMAIL = "ada.quill@home.example.com"
GENERAL_EMAIL = "hello@larkspur.example.com"

VAULT_ADAPTER = {
    "vault": {
        "backing_store": "markdown",
        "surface_root": "vault",
        "sensitive": True,
        "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
    }
}

#: A store that keeps contact details in the location ``vault``.
MAPPED: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": VAULT_ADAPTER,
        "mapping": {"pii": "vault"},
        "routes": [
            {
                "page_type": "person",
                "fields": ["emails", "phones", "former_emails", "alt_emails"],
                "to": ["vault"],
            }
        ],
    }
}
#: A store with no setting for contact details.
UNMAPPED: dict[str, Any] = {"storage": {"history": "none"}}


def once_each(**axes: Any) -> pytest.MarkDecorator:
    """A parametrize mark with every value of every axis at least once, and not their product.

    For axes that meet in no code under test: the shortest list of cases that still has each
    value is as long as the longest axis, and the other axes go round beside it. Axes whose
    lengths have a common factor go round in step, so some of their values never meet. An axis is
    ``name=[values]``, or ``"a,b"=[(a, b), ...]`` (given as ``**{"a,b": ...}``) for arguments
    that go together; a value may be a ``pytest.param`` with an id.
    """
    length = max(len(values) for values in axes.values())
    rows = []
    for at in range(length):
        values: list[Any] = []
        ids: list[str] = []
        for names, given in axes.items():
            each = given[at % len(given)]
            if isinstance(each, type(pytest.param())):
                ids.append(str(each.id))
                each = each.values if "," in names else each.values[0]
            else:
                ids.append("-".join(map(str, each)) if "," in names else str(each))
            values.extend(each if "," in names else [each])
        rows.append(pytest.param(*values, id="-".join(ids)))
    return pytest.mark.parametrize(",".join(axes), rows)


def half_of(*axes: dict[str, Any]) -> list[Any]:
    """Half of the product of *axes* of two values each (``{id: value}``): the cases where an
    even number of second values is chosen. With three axes or more every two values of
    different axes are together in one of them, and with four every three."""
    rows: list[Any] = [((), ())]
    for axis in axes:
        rows = [
            ((*at, i), (*ids, name)) for at, ids in rows for i, name in enumerate(axis)
        ]
    return [
        pytest.param(*(axis[name] for axis, name in zip(axes, ids, strict=True)), id="-".join(ids))
        for at, ids in rows
        if sum(at) % 2 == 0
    ]


#: Live and through the batch API, for :func:`once_each`.
LIVE_AND_BATCH = [pytest.param(False, id="live"), pytest.param(True, id="batch")]


def page(uid: str, page_type: str, name: str, body: str = "Original body line.") -> str:
    return f"---\nuid: {uid}\ntype: {page_type}\nname: {name}\n---\n\n# {name}\n\n{body}\n"


def seed(root: Path, config: dict[str, Any], *, pages: dict[str, str] | None = None) -> Path:
    (root / "wiki").mkdir(parents=True)
    (root / "raw" / "sessions").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    default = {
        PERSON_PAGE: page(PERSON_UID, "person", "Ada Quill"),
        COMPANY_PAGE: page(COMPANY_UID, "company", "Larkspur Press"),
    }
    for name, text in (default if pages is None else pages).items():
        (root / "wiki" / name).write_text(text, encoding="utf-8")
    return root


def note(root: Path, number: int, text: str) -> None:
    folder = root / "raw" / "sessions"
    (folder / f"2024041{number}T120000Z-aabbccd{number}.md").write_text(text, encoding="utf-8")


@contextmanager
def opened(root: Path, config: dict[str, Any] | None = None) -> Iterator[Any]:
    """The store over *root*, opened as a command opens it."""
    cfg = load_config(root) if config is None else config
    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade(cfg, root, create=True)
        try:
            yield facade
        finally:
            storage.close_facade(facade)


class Model:
    """The scripted model: every stage of the compile, and the privacy question.

    ``verdicts`` maps a value to its answer; ``answer`` replaces the whole reply.
    """

    def __init__(self, verdicts: dict[str, str], *, merge: dict[str, str] | None = None) -> None:
        self.verdicts = verdicts
        self.merge = merge or {}
        self.answer: Callable[[list[dict[str, Any]]], str] | None = None
        #: The whole reply of the merge, in place of an edit from ``merge``.
        self.reply: str | None = None
        self.asked: list[list[dict[str, Any]]] = []
        self.requests: list[dict[str, Any]] = []
        self.client = _FakeClient(self.respond)

    def respond(self, params: dict[str, Any]) -> str:
        from athenaeum.privacy_decide import PRIVACY_DECIDE_SYSTEM

        user = params["messages"][0]["content"]
        if params.get("system") == PRIVACY_DECIDE_SYSTEM:
            return with_reasons(self._decide(params, user), user)
        if "## Existing page content" in user:
            if self.reply is not None:
                return self.reply
            source = re.search(r"## New observation \(source: (.+?)\)\n(.*)", user, re.S)
            assert source is not None
            text = next(
                (text for name, text in self.merge.items() if name in user), "Nothing to add."
            )
            return json.dumps({"ops": [{"op": "append_section", "text": text}]})
        if params["model"] == DEFAULT_CLASSIFY_MODEL:
            if "## Person hints" in user and PERSON_UID in user:
                claim = {"candidate_uid": PERSON_UID, "observations": "The note is about her."}
                return json.dumps([claim])
            return "[]"
        raise AssertionError(f"unrecognized request: {user[:120]}")

    def _decide(self, params: dict[str, Any], user: str) -> str:
        items = flagged(user)
        self.asked.append(items)
        self.requests.append(params)
        if self.answer is not None:
            return self.answer(items)
        return json.dumps(
            {
                "decisions": [
                    {
                        "id": i["id"],
                        "rule": i["rule"],
                        "decision": self.verdicts.get(i["value"], "unsure"),
                    }
                    for i in items
                ]
            }
        )


def flagged(user: str) -> list[dict[str, Any]]:
    """The values a privacy question lists."""
    block = re.search(r"<flagged_values>\n(.*?)\n</flagged_values>", user, re.S)
    assert block is not None
    return [json.loads(line) for line in block.group(1).splitlines()]


def with_reasons(answer: Any, user: str) -> Any:
    """*answer*, where each "clear" that gives no words quotes the line its value is in.

    So a test that is about something else need not write any. Not a reply that is no JSON
    object with decisions.
    """

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        if len(dict(pairs)) != len(pairs):
            raise ValueError("a key given twice")
        return dict(pairs)

    try:
        reply = json.loads(answer, object_pairs_hook=once)
        cleared = [d for d in reply["decisions"] if d["decision"] == "clear"]
    except (TypeError, ValueError, KeyError):
        return answer
    values = {i["id"]: i["value"] for i in flagged(user)}
    for entry in cleared:
        value = values.get(entry.get("id"), "")
        own = [line for line in user.splitlines() if value and value in line and '"id"' not in line]
        entry.setdefault("because", own[0][:300] if own else "")
    return json.dumps(reply)


def allow(root: Path, *values: str) -> None:
    """Have the owner list *values* as not private, on every page."""
    entries = [{"value": v, "reason": "a public desk"} for v in values]
    path = root / "wiki" / "_pii-allowlist.yml"
    path.write_text(yaml.safe_dump(entries), encoding="utf-8")


def compile_store(
    root: Path,
    model: Model,
    monkeypatch: pytest.MonkeyPatch,
    *,
    batch: bool = False,
    **options: Any,
) -> int:
    """One ``athenaeum run`` over *root* with *model* answering."""
    _clean_env(monkeypatch)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: model.client)
    monkeypatch.setattr(
        entity_resolution, "embed_texts", lambda texts, **kw: [embed_one(t) for t in texts]
    )
    with opened(root) as facade:
        return run(facade, batch_mode=batch, **options)


def two_page_model(**verdicts: str) -> Model:
    return Model(
        {PRIVATE_EMAIL: "match", GENERAL_EMAIL: "clear", **verdicts},
        merge={
            "# Ada Quill": f"Her personal address is {PRIVATE_EMAIL} (home).",
            "# Larkspur Press": f"General enquiries go to {GENERAL_EMAIL} on weekdays.",
        },
    )


def leave_undecided_in_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the decision step pass over an undecided address or number, as a writer that
    skips it would. The page is then for the check before a write to hold (athenaeum#4002)."""
    from athenaeum import privacy_decide

    left = functools.partial(privacy_decide._divided, withhold=False)
    monkeypatch.setattr(privacy_decide, "_divided", left)


def two_notes(root: Path) -> None:
    note(root, 0, "Ada Quill gave a personal address today.\n")
    note(root, 1, "Larkspur Press published its enquiries address.\n")


def ledger_rows(root: Path) -> list[dict[str, Any]]:
    path = root / "wiki" / "_privacy_clears.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def text_of(root: Path, name: str) -> str:
    return (root / "wiki" / name).read_text(encoding="utf-8")


def suspect_value(root: Path, suspect: Path) -> str | None:
    """The value in the private record the parked suspect at *suspect* names, below *root*."""
    from athenaeum.models import parse_frontmatter
    from athenaeum.storage.markers import pointers_in
    from athenaeum.storage.withheld import card_from

    meta, _ = parse_frontmatter(suspect.read_text(encoding="utf-8"))
    assert "value" not in meta
    ((rule, record_id),) = pointers_in(meta["record"])
    (path,) = root.rglob(f"sensitivity/{rule}/{record_id}.md")
    card = card_from(path.read_text(encoding="utf-8"), rule)
    assert card is not None
    return card.value


def without_ids(text: str) -> str:
    """*text* without the random ids of its pointers (athenaeum#4618).

    An id is 32 hex characters, so it can hold any short run of digits by chance.
    Look for a value of fewer than six digits, or of a few letters, in this.
    """
    return re.sub(r"(\[sensitive:[^:\]\s]+):[0-9a-f]+", r"\1", text)


def files_holding(root: Path, value: str) -> set[str]:
    """Every file under *root* that holds *value*, by path."""
    return {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file()
        and value in path.read_text(encoding="utf-8", errors="replace")
    }


def message(text: str, stop_reason: str | None = None) -> Any:
    return SimpleNamespace(
        content=[SimpleNamespace(text=text)],
        stop_reason=stop_reason,
        usage=SimpleNamespace(
            input_tokens=100,
            output_tokens=20,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        ),
    )
