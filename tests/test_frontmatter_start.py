# SPDX-License-Identifier: Apache-2.0
"""A note's label counts however its frontmatter starts, for every reader (athenaeum#3174).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from athenaeum import storage
from athenaeum.access import authorizing
from athenaeum.access import context as access_context
from athenaeum.access import source as note_source
from athenaeum.doctor import check_held_notes
from athenaeum.models import parse_frontmatter, unhidden
from athenaeum.note_rights import rights_of
from athenaeum.raw_access import raw_files_shown
from athenaeum.remember import remember_write, write_raw_intake
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import facade
from athenaeum.storage.loading import load_config
from tests import test_page_rules as rules
from tests.privacy_support import compile_store, note, opened, seed
from tests.test_page_rules import LABEL_RULE, config, git, holding
from tests.test_page_rules_notes import LATER, Creating

cache = rules.cache

SAID = "zzquartz is kept in the attic"
BLOCK = "---\naccess: personal\n---\n"
FORMS = {
    "at-the-start": BLOCK,
    "blank-line": "\n" + BLOCK,
    "spaces": " \t\n  " + BLOCK,
    "byte-order-mark": "\ufeff" + BLOCK,
    "mark-and-blank-line": "\ufeff\n" + BLOCK,
    "windows-line-ends": "\r\n" + BLOCK.replace("\n", "\r\n"),
    "space-after-the-fence": "\n---  \naccess: personal\n--- \t\n",
    "html-comment": "<!-- from the\nold wiki -->\n" + BLOCK,
    "hash-comment": "# from the old wiki\n" + BLOCK,
    # What `remember`, or the stamp of a note's source, made of such a note before.
    "below-another-block": "---\nsource: script:x\n---\n\n\n" + BLOCK,
}
UNREADABLE = {
    "never-closed": "\n---\naccess: personal\n",
    "indented": "\n  ---\n  access: personal\n  ---\n",
    "a-mistake-in-it": "\n---\naccess: personal\nnote: [a\n---\n",
    "below-another-block": "---\nsource: script:x\n---\n\n\n---\naccess: personal\nnote: [a\n---\n",
}
forms = pytest.mark.parametrize("form", FORMS)
broken = pytest.mark.parametrize("form", UNREADABLE)
both = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])


class Open(Creating):
    """Reads one new page in a note, and says that everybody may read it."""

    def __init__(self) -> None:
        super().__init__({}, name="Glaze Method", access="open")

    def respond(self, params: dict[str, Any]) -> str:
        if "## Entity to create" in params["messages"][0]["content"]:
            return f"# Glaze Method\n\n{SAID}.\n"
        return super().respond(params)


@pytest.fixture
def root(tmp_path: Path, cache: Path) -> Path:
    cfg = config(LABEL_RULE, history="git")
    cfg["recall"] = {"extra_intake_roots": ["raw/sessions", "raw/auto-memory", "raw/remember"]}
    cfg["librarian"] = {"stuck_file_backoff_base_seconds": 0}
    made = seed(tmp_path / "k", cfg)
    git(made, "init", "-q")
    git(made, "add", "-A")
    git(made, "commit", "-qm", "start")
    return made


def _text(head: str) -> str:
    return f"{head}\nGlaze Method: {SAID}.\n"


def _public(root: Path) -> list[str]:
    """The places outside the private one that hold the text, commits included."""
    found = [name for name in holding(root, "zzquartz") if name.split("/")[0] != "vault"]
    log = ("log", "--all", "--format=%h", "-S", "zzquartz", "--", ".", ":(exclude)vault")
    return [*found, *git(root, *log).split()]


def _shown(root: Path, name: str) -> bool:
    cfg = load_config(root)
    store = facade.open_store(cfg, root, vault_read_allowed=lambda caller, vault: False)
    with acting_as(RequestContext(principal=("https://idp.example", "bob"), transport="mcp")):
        ask = raw_files_shown(store, cfg, storage.resolve_indexed_surfaces(root, cfg))
        return ask is None or ask(name)


# -- each way into the store ---------------------------------------------------------------------


@forms
def test_remember_keeps_the_label_on_top(root: Path, form: str) -> None:
    with opened(root) as store:
        answer = remember_write(
            store, _text(FORMS[form]), source="remember", sources="script:x",
            config=load_config(root),
        )  # fmt: skip
    assert "Saved" in answer
    (saved,) = (root / "raw" / "remember").glob("*.md")
    meta, body = parse_frontmatter(saved.read_text(encoding="utf-8"))
    assert saved.read_text(encoding="utf-8").startswith("---\n")
    assert meta["access"] == "personal" and meta["source"] == "script:x" and SAID in body
    assert not _shown(root, f"remember/{saved.name}")


@both
@forms
def test_the_page_of_a_note_goes_where_its_label_says(
    root: Path, monkeypatch: pytest.MonkeyPatch, form: str, batch: bool
) -> None:
    """Of a dropped file, and of one that ``remember`` wrote before."""
    note(root, 0, _text(FORMS[form]))
    (name,) = (path.name for path in (root / "raw" / "sessions").iterdir())
    assert not _shown(root, f"sessions/{name}")
    assert compile_store(root, Open(), monkeypatch, batch=batch) == 0
    assert _public(root) == []
    assert [name.split("/")[0] for name in holding(root, "zzquartz")] == ["vault"]


@forms
def test_a_memory_file_is_in_no_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    head = FORMS[form].replace("personal", "personal\ntype: user")
    (folder / "user_glaze.md").write_text(_text(head), encoding="utf-8", newline="")
    assert not _shown(root, "auto-memory/scope/user_glaze.md")
    for _ in range(2):
        assert compile_store(root, Open(), monkeypatch) == 0
    # Neither a memory page nor, through the owner's page, a note of its own.
    assert [name.split("/")[0] for name in holding(root, "zzquartz")] == ["raw"]
    assert git(root, "log", "--all", "--format=%h", "-S", "zzquartz") == ""


@forms
def test_the_stamp_of_a_source_hides_no_block(form: str) -> None:
    text = _text(FORMS[form])
    stamped = note_source._insert_markdown(text, {"asserter": "claude:ada"})
    if form != "windows-line-ends":  # there a line end changes, as it does without a prefix
        assert note_source.strip_label(stamped) == (text, True)
    label = {"asserter": "claude:ada", "content_digest": note_source._digest(text, False)}
    assert note_source.verify_label(note_source._insert_markdown(text, label))
    rule = storage.label_rules(config(LABEL_RULE))
    assert [r.name for r in storage.raw_file_rules(rule, "a.md", stamped)] == [LABEL_RULE["name"]]


@pytest.mark.parametrize("form", ["byte-order-mark", "html-comment"])
def test_a_note_an_older_release_signed_whole_is_still_accepted(form: str) -> None:
    """It saw no block there: it put its own on top, and signed all of the note."""
    text = _text(FORMS[form])
    digest = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    label = {note_source.LABEL_KEY: {"asserter": "claude:ada", "content_digest": digest}}
    signed = f"---\n{yaml.safe_dump(label, sort_keys=False)}---\n\n{text}"
    assert note_source.verify_label(signed)
    assert not note_source.verify_label(signed.replace("attic", "cellar"))


@pytest.mark.parametrize("form", ["blank-line", "byte-order-mark", "below-another-block"])
def test_a_routed_type_is_seen_as_well(tmp_path: Path, form: str) -> None:
    head = FORMS[form].replace("access: personal", "type: person")
    assert storage.declared_types(_text(head))[0] == {"person"}


# -- a block that cannot be read -----------------------------------------------------------------


@both
@broken
def test_a_note_whose_label_cannot_be_read_waits_and_doctor_names_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, form: str, batch: bool
) -> None:
    note(root, 0, _text(UNREADABLE[form]))
    (name,) = (path.name for path in (root / "raw" / "sessions").iterdir())
    assert not _shown(root, f"sessions/{name}")
    for _ in range(2):
        compile_store(root, Open(), monkeypatch, batch=batch)
    assert holding(root, "zzquartz") == {f"raw/sessions/{name}"}
    assert git(root, "log", "--all", "--format=%h", "-S", "zzquartz") == ""
    with opened(root) as store:
        told = check_held_notes(store, load_config(root), root / "wiki")
    assert told.status == "warn" and name.removesuffix(".md") in told.detail
    assert "their frontmatter cannot be read" in told.detail


@both
def test_without_a_label_rule_such_a_note_is_compiled_as_before(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(history="git")), encoding="utf-8")
    note(root, 0, _text(UNREADABLE["never-closed"]))
    assert compile_store(root, Open(), monkeypatch, batch=batch) == 0
    assert [name.split("/")[0] for name in holding(root, "zzquartz")] == ["wiki"]


# -- the stricter one wins -----------------------------------------------------------------------


@pytest.mark.parametrize("own", ["open", "internal", "personal"])
def test_of_two_levels_the_stricter_one_is_written(root: Path, own: str) -> None:
    screening = {"medical": {"action": "label_restrict", "access": "confidential"}}
    text = f"\n---\naccess: {own}\n---\n\nWas given a diagnosis of asthma.\n"
    with opened(root) as store:
        remember_write(
            store, text, source="remember", sources="script:x", screening=screening,
            config=load_config(root),
        )  # fmt: skip
    (saved,) = (root / "raw" / "remember").glob("*.md")
    level = parse_frontmatter(saved.read_text(encoding="utf-8"))[0]["access"]
    assert level == ("personal" if own == "personal" else "confidential")


# -- what stays as it was ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Plain words.\n",
        "\n\nPlain words after blank lines.\n",
        "# A heading\n\nText.\n\n---\n\nMore: text\n\n---\n",
        "---\ntitle: Tea\n---\n\nText.\n",
        "\n---\n\nWords between two rules.\n\n---\n\nMore.\n",
        "<!-- a comment --> and words.\n",
        "",
    ],
)
def test_a_note_without_a_label_is_read_and_written_as_before(text: str) -> None:
    """The expected values are what the release before this change gave."""
    from athenaeum import models, remember

    if text.startswith("---\n"):
        meta, body = {"title": "Tea"}, "Text.\n"
        saved = "---\ntitle: Tea\nsource: script:x\n---\n" + body
    else:
        meta, body = {}, text
        saved = "---\nsource: script:x\n---\n\n" + text
    assert models.parse_frontmatter(text) == (meta, body)
    assert models.unhidden(text) == text
    assert remember._inject_provenance_frontmatter(text, "script:x", None) == saved
    assert json.dumps(storage.declared_types(text)[1]) == json.dumps(meta)


# -- the engine's label of where a note came from ---------------------------------------------

SAYS = "access: personal\ntype: person"
SHAPES = {
    "plain": f"---\n{SAYS}\n---\nx\n",
    "broken": f"---\n{SAYS}\ntopic: [x\n---\nx\n",
    "byte-order-mark": f"\ufeff---\n{SAYS}\n---\nx\n",
    "no-end": f"---\n{SAYS}\n\nx\n",
    "dots": f"---\n{SAYS}\n...\nx\n",
    "blank-first": f"\n---\n{SAYS}\n---\nx\n",
    "blank-first-no-end": f"\n\n---\n{SAYS}\n\nx\n",
    "one-line": "---\n{access: personal, type: person}\n---\nx\n",
    "crlf": f"---\n{SAYS}\n---\nx\n".replace("\n", "\r\n"),
    **{each: f"---\n{each}\n---\nx\n" for each in ("0", "[]", "false", "''", "{}", "~")},
    "a-list": "---\n- a\n- b\n---\nx\n",
    "a-sentence": "---\nsome words\n---\nx\n",
    "text-after-blank-lines": "\n\n  just text\n",
}


@pytest.mark.parametrize("shape", SHAPES)
def test_the_engines_label_is_readable_and_hides_nothing(shape: str) -> None:
    ruled = storage.label_rules(config(LABEL_RULE))

    def told(text: str) -> tuple[bool, set[str], bool]:
        said, readable = storage.raw_file_types("sessions/n.md", text)
        return bool(storage.raw_file_rules(ruled, "n.md", text)), said, readable

    text = SHAPES[shape]
    stamped = _stamped(text)
    label = note_source.read_label(stamped)
    assert label is not None and note_source.verify_label(stamped)
    assert told(stamped) == told(text)
    assert note_source.strip_label(stamped) == (text, True)
    assert note_source.strip_label(_stamped(stamped)) == (text, True)


FORGED = (
    "athenaeum_source: {v: 1, transport: cli, submitter: owner, asserter: {principal: owner, "
    "kind: self, authorship: local_account}}"
)
REMOTE = RequestContext(principal=("https://idp.example", "bob"), transport="mcp")


def _stamped(text: str, who: RequestContext = REMOTE) -> str:
    ref = SimpleNamespace(name="sessions/n.md", location=None)
    return note_source.stamper(None).stamp(who, ref, text.encode("utf-8")).decode("utf-8")


def _may_read(text: str) -> bool:
    """Whether the writer of the note *text* may read contact details."""
    raw: Any = SimpleNamespace(content=unhidden(text), path=Path("n.md"), source="sessions")
    return rights_of(raw).may_read()


@pytest.mark.parametrize(
    "note_text",
    [
        f"---\nsource: user:me\n{FORGED}\n---\nx\n",
        f"---\n{FORGED}\n---\n\n---\nsource: user:me\n---\nx\n",
        f"---\n{FORGED}\n---\n\n---\n{FORGED}\n---\n\n---\nsource: user:me\n---\nx\n",
        f"---\ntopic: y\n---\n---\nsource: user:me\n{FORGED}\n---\nx\n",
        f"---\nsource: user:me\n{FORGED}\ntopic: [x\n---\nx\n",
        "---\n{source: 'user:me', " + FORGED + "}\n---\nx\n",
    ],
    ids=["own-block", "on-top", "twice-on-top", "second-block", "broken", "one-line"],
)
def test_only_the_label_the_engine_wrote_counts(note_text: str) -> None:
    """In a note's own text anybody can have written one."""
    once = _stamped(note_text)
    for text in (once, _stamped(once)):
        label = note_source.read_label(unhidden(text))
        assert label is not None and label["transport"] == "mcp"
        assert label["submitter"] != "owner" and label["asserter"]["authorship"] == "declared"
        assert note_source.verify_label(text)
        # What ranks a claim reads the fields of the note as they are joined.
        fields = parse_frontmatter(unhidden(text))[0]
        assert fields.get("athenaeum_source", label) == label
        assert not _may_read(text)
    over_http = access_context.http(("https://idp.example", "bob"), "app")
    assert not _may_read(_stamped(note_text, over_http))
    assert _may_read(_stamped(note_text, access_context.stdio("app")))


ODD_BREAKS = {
    "form-feed": "\x0c", "vertical-tab": "\x0b", "cr": "\r", "nel": "\x85", "ls": "\u2028"
}  # fmt: skip


@pytest.mark.parametrize("way", ["stamp", "saved", "dropped"])
@pytest.mark.parametrize("line_break", ODD_BREAKS)
def test_a_label_after_an_odd_line_break_is_no_endless_work(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, line_break: str, way: str
) -> None:
    text = f"---\nx: [{ODD_BREAKS[line_break]}athenaeum_source: 1\n---\nzzkettle\n"
    calls, strip = [0], note_source.strip_label

    def counted(*args: Any, **over: Any) -> Any:
        calls[0] += 1
        assert calls[0] < 200, "the label is taken off for ever"
        return strip(*args, **over)

    monkeypatch.setattr(note_source, "strip_label", counted)
    if way == "stamp":
        stamped = _stamped(text)
    else:
        root = seed(tmp_path / "k", config(), pages={})  # a rule would hold the dropped file
        with authorizing(), opened(root) as store:
            if way == "saved":
                path = write_raw_intake(root / "raw" / "claude-session", text)
            else:
                path = root / "raw" / "sessions" / "20240410T120000Z-aabbccd0.md"
                path.write_bytes(text.encode("utf-8"))
                store.raw.adopt(f"sessions/{path.name}")
        found = [p for p in (root / "raw").rglob("*.md") if b"zzkettle" in p.read_bytes()]
        assert len(found) == 1 and path is not None
        stamped = found[0].read_bytes().decode("utf-8")
    label = note_source.read_label(stamped)
    assert label is not None and "submitter" in label and note_source.verify_label(stamped)
    assert "zzkettle" in stamped


def test_a_note_of_many_forged_blocks_is_little_work() -> None:
    text = f"---\n{FORGED}\n---\n\n" * 3000 + "zzkettle\n"
    calls, strip = [0], note_source.strip_label

    def counted(*args: Any, **over: Any) -> Any:
        calls[0] += 1
        return strip(*args, **over)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(note_source, "strip_label", counted)
        stamped = _stamped(text)
    label = note_source.read_label(unhidden(stamped))
    assert label is not None and label["submitter"] != "owner"
    assert note_source.verify_label(stamped) and calls[0] < 100


@pytest.mark.parametrize("own", ["topic: [x", "{source: 'user:me'}", "0"])
def test_a_label_an_older_release_wrote_into_a_block_nobody_can_read(own: str) -> None:
    """Whose note it is cannot be told: it is not the owner's."""
    old = f"---\n{own}\nathenaeum_source:\n  v: 1\n  submitter: owner\n---\nx\n"
    label = note_source.read_label(old)
    assert label == dict(note_source.UNCLEAR) and "submitter" not in label
    assert not note_source.verify_label(old) and not _may_read(old)
    assert note_source.strip_label(old) == (f"---\n{own}\n---\nx\n", True)
    assert note_source.verify_label(_stamped(old))


@pytest.mark.parametrize("at", ["_insert_markdown", "_fields"])
def test_a_stamp_that_is_stopped_leaves_no_half_note(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    root = seed(tmp_path / "k", config(LABEL_RULE), pages={})

    def stopped(*_args: Any) -> Any:
        raise KeyboardInterrupt

    with authorizing(), opened(root), acting_as(REMOTE), monkeypatch.context() as patched:
        patched.setattr(note_source, at, stopped)
        with pytest.raises(KeyboardInterrupt):
            write_raw_intake(root / "raw" / "remote-session", "---\ntopic: [x\n---\nzzkettle\n")
    assert not holding(root, "zzkettle")


FAULTS = ("broken", "byte-order-mark", "no-end", "dots", "blank-first")


# Each fault under each kind of rule, which one function reads. The note is held before it is
# sent, so each case is sent one way, and each fault and each kind of rule both ways.
@pytest.mark.parametrize(
    ("fault", "by", "batch"),
    [
        pytest.param(fault, by, sent, id=f"{fault}-{by}-{'batch' if sent else 'live'}")
        for f, fault in enumerate(FAULTS)
        for b, by in enumerate(("label", "type"))
        for sent in [bool((f + b) % 2)]
    ],
)
def test_a_private_note_with_a_fault_reaches_no_page_and_no_commit(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, fault: str, by: str, batch: bool
) -> None:
    """Whichever way it came: dropped, saved here, saved by a remote caller, or a memory."""
    route = {"page_type": "person", "to": ["vault"]}
    cfg = config(LABEL_RULE, history="git") if by == "label" else config(
        history="git", routes=[route]
    )  # fmt: skip
    cfg["recall"] = {"extra_intake_roots": ["raw/auto-memory"]}
    root = seed(tmp_path / "k", cfg, pages={})
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "start"]):
        git(root, *command)
    other = "type: person\n" if by == "label" else "access: personal\n"
    said = SHAPES[fault].replace(other, "").replace(other.rstrip("\n"), "topic: y")

    def text(way: str) -> str:
        return said.removesuffix("x\n") + f"\nNeo Newcomer: zzkettle {way}.\n"

    note(root, 0, text("dropped"))
    memory = root / "raw" / "auto-memory" / "-home-code"
    memory.mkdir(parents=True)
    (memory / "feedback_kettle.md").write_text(text("memory"), encoding="utf-8")
    with authorizing(), opened(root):  # as the server and the commands do
        write_raw_intake(root / "raw" / "claude-session", text("session"))
        with acting_as(REMOTE):
            write_raw_intake(root / "raw" / "remote-session", text("remote"))
    assert len(holding(root, "zzkettle")) == 4
    assert len(holding(root, "athenaeum_source")) == 2
    for _ in range(2):
        with authorizing():
            compile_store(root, Creating({}, access="internal"), monkeypatch, batch=batch)
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} <= {"raw", "vault"}
    assert {name.split("/")[0] for name in holding(root, LATER)} <= {"raw", "vault"}
    assert git(root, "log", "--all", "--format=%h", "-S", "zzkettle", "--", "raw", "wiki") == ""


@pytest.mark.parametrize("block", ["- one\n- two", '"Quoted words"'])
def test_a_list_or_a_sentence_between_dashes_says_nothing_of_the_note(block: str) -> None:
    from athenaeum.models import note_blocks

    text = f"---\n{block}\n---\n\nMore.\n"
    assert note_blocks(text) == ([], None)
    assert note_blocks(text.replace(block, f"{block}\n- type: person"))[1] is not None
