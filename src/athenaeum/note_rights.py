# SPDX-License-Identifier: Apache-2.0
"""Which kinds of private value the writer of a raw note may read.

A note from a caller who may not read contact details waits for the owner's answer where a
step would look a contact detail up. Such a step asks :func:`rights_of` first.

The server puts what a caller over HTTP may read into the note's ``athenaeum_source`` label
when it writes the note (:mod:`athenaeum.access.source`), as names of privacy rules. A rule
that is not named, or a label that is missing or cannot be read, is "may not read". So is a
label of an earlier version that does not say the owner's own server or tools wrote the note.
Every other note is the owner's or comes from the owner's own tools, and nothing changes for it.

Layering: tier 4 (records).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum.access.context import OWNER
from athenaeum.access.source import read_label, strip_label
from athenaeum.models import RawFileTooLargeError, parse_frontmatter
from athenaeum.privacy_rules import DEFAULT_RULE_NAME

if TYPE_CHECKING:
    from athenaeum.models import RawFile

__all__ = [
    "ALL_RIGHTS",
    "ANSWER_FOLLOWS",
    "ANSWERED_NOTES",
    "HTTP_NOTES",
    "KEPT_WHERE",
    "NOT_LOOKED_UP",
    "OF_ANOTHER",
    "OPT_OUT",
    "OTHER_TEXT",
    "SEEN_AFTERWARDS",
    "SEVERAL",
    "NoteRights",
    "answered_by_name",
    "is_about_an_address",
    "question_answered_by",
    "note_body",
    "note_text",
    "rights_of",
    "where_the_rest_is",
]

#: The folder of the raw tree a server over HTTP writes notes to; the caller cannot name it.
HTTP_NOTES = "remote-session"
#: What a question about an address says when its writer may not read contact details. The
#: listing on the owner's computer finds these questions by it, and says whose the address is.
NOT_LOOKED_UP = "may not read contact details, so the address was not looked up"
#: What such a question says when keeping the statement files it.
KEPT_WHERE = "it goes to the page of the person who has the address"
#: What the owner should know before the answer.
SEEN_AFTERWARDS = "Whoever wrote the note can then see it there, and so whose the address is. "
#: How such a question starts when the note says that somebody is not to be emailed.
OPT_OUT = "Somebody asks not to be emailed. "
#: What ends the lead of an answer in the note it is put back with; the answer follows.
ANSWER_FOLLOWS = "whether a page should be created or updated for it:"
#: What such a question says, after their number, when the note names several addresses.
SEVERAL = "email addresses, and the request may not be about all of them"
#: What such a question says when the one address in the note may not be that of the person
#: the request is about (athenaeum#4589).
OF_ANOTHER = "an email address that may be of somebody else than the person not to be emailed"
#: What such a question says when the note has more in it than the request.
OTHER_TEXT = "The note has other text too, and no answer here takes that up"
#: The folder of what an answered question put back into intake.
ANSWERED_NOTES = "question-answers"
_REMOTE_SOURCE = re.compile(r"remote:")


def answered_by_name(question: str) -> bool:
    """Whether *question*, about a request not to be emailed, is answered with the names of the
    pages to mark, because its addresses do not say whose they are."""
    return SEVERAL in question or OF_ANOTHER in question


@dataclass(frozen=True)
class NoteRights:
    """What the writer of one note may read."""

    #: The names of the privacy rules whose values the writer may read; ``None``: all.
    rules: frozenset[str] | None = None

    def may_read(self, rule: str = DEFAULT_RULE_NAME) -> bool:
        return self.rules is None or rule in self.rules


ALL_RIGHTS = NoteRights()
_NONE = NoteRights(frozenset())


def rights_of(raw: RawFile | None) -> NoteRights:
    """What the writer of *raw* may read, from the note alone."""
    if raw is None:
        return ALL_RIGHTS
    try:
        text = raw.content
    except RawFileTooLargeError:
        return _NONE  # nobody has read whose it is, and no page takes it
    meta, _ = parse_frontmatter(text)
    label = read_label(text, jsonl=raw.path.suffix.lower() == ".jsonl") or {}
    if raw.source == ANSWERED_NOTES:
        # A person's answer decides what the statement in it may do. An agent's does not.
        origin = str(meta.get("original_source") or "")
        by_agent = str(meta.get("answered_by") or "").startswith("agent:")
        return _NONE if by_agent and origin.startswith(f"raw/{HTTP_NOTES}/") else ALL_RIGHTS
    if label.get("channel") == "http":
        named = label.get("may_read")
        return NoteRights(frozenset(map(str, named))) if isinstance(named, list) else _NONE
    if raw.source == HTTP_NOTES or _is_remote(meta.get("source")) or _is_unclear(label):
        return _NONE
    return ALL_RIGHTS


def is_about_an_address(conflict_type: str, question: str) -> bool:
    """Whether a question of the queue is about an address nobody looked up, or about a
    request not to be emailed, whoever wrote the note."""
    return conflict_type == "classification_failed" and (
        NOT_LOOKED_UP in question or question.startswith(OPT_OUT)
    )


def note_text(observation: str) -> str:
    """The note a question keeps, frontmatter included, without the server's own label.

    The label differs from note to note, so two notes say the same when this is equal.
    """
    return strip_label(observation)[0].strip()


def note_body(text: str) -> str:
    """The note *text* of a question without its frontmatter."""
    return parse_frontmatter(text)[1].strip()


def where_the_rest_is(archive: Path, question_ids: Iterable[str]) -> str:
    """For the owner: where the other text of the answered questions *question_ids* is kept,
    and how to file it."""
    ids = ", ".join(question_ids)
    return (
        "other text of the note was not taken up. Once `ingest-answers` has run, the note is "
        f"in {archive} (question {ids}). To file the rest, save it as a new note of your own, "
        "without the request not to be emailed"
    )


def question_answered_by(raw: RawFile) -> str:
    """The id of the question a person's answer put the statement of *raw* back for."""
    if raw.source != ANSWERED_NOTES or not rights_of(raw).may_read():
        return ""
    return str(parse_frontmatter(raw.content)[0].get("pending_question_id") or "")


def _is_unclear(label: Mapping[str, object]) -> bool:
    """Whether *label*, which names no channel, leaves open that somebody else wrote the note.

    A server wrote the same ``transport`` for a call over HTTP and for one on this machine
    before it wrote the channel. Only the second one acts for ``owner``. A dropped file with
    no submitter was given to nobody."""
    submitter = str(label.get("submitter") or "")
    if label.get("transport") == "mcp":
        return label.get("on_behalf_of") != OWNER or not submitter.startswith(f"{OWNER}/")
    return label.get("transport") == "file-drop" and not submitter


def _is_remote(source: object) -> bool:
    if isinstance(source, dict):
        return source.get("type") == "remote"
    return isinstance(source, str) and _REMOTE_SOURCE.match(source.strip()) is not None
