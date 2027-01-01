# SPDX-License-Identifier: Apache-2.0
"""The engine-written source label of a raw item (access epic athenaeum#3282, athenaeum#3293).

Every raw intake item the engine writes or adopts carries ``athenaeum_source``,
written here and nowhere else. :class:`AccessStamper` is the storage facade's
``SourceStamper`` (the facade calls it once for each raw item it creates or adopts,
athenaeum#3239); :func:`stamper` builds one and :func:`athenaeum.access.authorizing`
installs it for every store an entry point opens.

The label has up to three parts; this module writes the first two.

**Core** (immutable once written): ``v``, ``request_id``, ``signed_at``,
``store_id`` (``intake:<directory>`` for a drop), ``transport``; for a caller over HTTP
``channel`` and ``may_read`` (:mod:`athenaeum.note_rights`); ``submitter``,
``on_behalf_of``, ``asserter{principal, kind, authorship}`` and ``originator``;
``host``, ``model``, ``device``; ``content_digest``. A field with no value is left
out. ``writer_seq`` is part of the signed block, not of this core. What a caller used
to pass as ``_asserter``, ``_on_behalf_of`` or ``_model`` is copied from the item's own
frontmatter into ``declared`` (:func:`athenaeum.provenance.declared_claims`): it is what
the caller said.

**Signed block** (``signed``): only on an item of a separately held store (a store whose
block in the local policy has ``held: true``). It carries the signed core of the record,
the installation's public key and the signature (:func:`athenaeum.access.signing.sign_record`,
athenaeum#3300); the core repeats ``store_id``, ``signed_at``, ``content_digest`` and
``request_id`` of this label and adds the installation fingerprint and ``writer_seq``.
A revoked key leaves the block out. :meth:`AccessStamper.carry` keeps it with the core.

**Envelope** (``filed``, ``arrival``): written by receivers and routing, never here.

Rules:

* A label in the bytes a caller supplies is never kept: it is dropped and logged, and
  the item gets a fresh one. The only label that survives a rewrite is the one the
  engine already stored for the item (:meth:`AccessStamper.carry`, given the stored
  bytes by the facade): its core is written into the new bytes as it was. The
  ``content_digest`` is unkeyed, so it detects a changed body but cannot show who wrote
  a label; a rewrite that changes the body leaves the digest describing the first write.
* Authorship is ``declared`` for an agent's claim, ``local-account`` for a command
  line, hook, hand edit or scheduled routine, and ``unknown`` otherwise. The
  reserved values (``key-signed``, ``confirmed``, ``witnessed``) are never produced.
* A drop (a file an outside program put in the raw tree, adopted by the engine) is
  attributed to the install's owner on a single-principal install. On a
  multi-principal install it is attributed to whoever ``access: drops:`` names for its
  intake folder; one the policy does not name is held by
  :meth:`AccessStamper.holds_drop`: the storage facade leaves it unadopted where it is.
  A dropped file that already carries a label naming somebody else is given to nobody,
  so a note written through a server cannot become the owner's by being adopted again.

Which items are stamped: ``.md`` notes (the label is a frontmatter key, inserted as
the last key without touching another byte) and ``.jsonl`` files (the label is a key
of the first line when that is a JSON object, else a first line of its own). A name
starting with ``_`` is engine state (a ledger), and any other file is not an intake
item: neither is stamped.

Layering: L3 (access). Imports the data model, provenance, the access vocabularies
and policy, and the storage seam.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

import yaml

from athenaeum.access.policy import Policy, PolicyError, load_policy
from athenaeum.access.signing import sign_record
from athenaeum.access.vocab import AsserterKind, Authorship
from athenaeum.models import (
    asserter_identity_key,
    has_unreadable_frontmatter,
    match_frontmatter,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.provenance import declared_claims
from athenaeum.request_context import RequestContext
from athenaeum.storage import DEFAULT_ADAPTER_NAME

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "LABEL_KEY",
    "LABEL_VERSION",
    "AccessStamper",
    "read_label",
    "stamper",
    "strip_label",
    "verify_label",
    "with_label",
]

#: The frontmatter key (or first-line JSON key) of the label.
LABEL_KEY = "athenaeum_source"
#: The label's own format version, its ``v`` field.
LABEL_VERSION = 1

#: The system callers that are the install's operator at the command line.
_OPERATOR = frozenset({"cli", "hook", "hand-edit"})
_LIBRARIAN_ID = "service:librarian"
_OWNER_ID = "owner"
#: The authorship values this epic produces. Never a member of ``Authorship.RESERVED``.
_PRODUCED = (Authorship.UNKNOWN, Authorship.DECLARED, Authorship.LOCAL_ACCOUNT)

#: The label of a note whose own one cannot be read: from somebody else, who may read nothing
#: private and whose word is not the owner's.
UNCLEAR: Mapping[str, Any] = MappingProxyType(
    {
        "v": LABEL_VERSION,
        "transport": "unknown",
        "channel": "http",
        "asserter": {
            "kind": AsserterKind.SELF.value,
            "authorship": Authorship.DECLARED.value,
        },
    }
)

#: How many blocks with a label are taken off a note before it gets its own.
_MOST_FORGED = 20

_LABEL_KEY_LINE = re.compile(
    r"""\A(?:athenaeum_source|"athenaeum_source"|'athenaeum_source')\s*:"""
)
_CLOSING_LINE = re.compile(r"\r?\n---[^\S\r\n]*(?:\r?\n|\Z)")
_TOKEN = re.compile(r"[^\x21-\x7e]+")


# -- reading and removing a label ---------------------------------------------------


def _is_jsonl(name: str) -> bool:
    return name.endswith(".jsonl")


def _first_line(text: str) -> tuple[str, str]:
    """``(first line, the rest)``: the rest starts after the first newline."""
    head, _, rest = text.partition("\n")
    return head, rest


def _json_object(line: str) -> dict[str, Any] | None:
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def read_label(text: str, *, jsonl: bool = False) -> dict[str, Any] | None:
    """The label carried by *text*, or ``None``. *jsonl* says it is a JSON Lines file."""
    if jsonl:
        obj = _json_object(_first_line(text)[0])
        found = obj.get(LABEL_KEY) if obj is not None else None
    else:
        found = _fields(text).get(LABEL_KEY)
        if found is None and _broken_with_label(text) is not None:
            return dict(UNCLEAR)
    return found if isinstance(found, dict) else None


def _broken_with_label(text: str) -> "re.Match[str] | None":
    """The first block of *text* when it cannot be read and has lines of a label: an older
    release wrote into such blocks. Whose note it is cannot be told any more."""
    match = match_frontmatter(text)
    if match is None or not has_unreadable_frontmatter(text):
        return None
    lines = match.group(1).split("\n")  # as _drop_key_lines cuts them
    return match if any(_LABEL_KEY_LINE.match(line) for line in lines) else None


def _drop_key_lines(fm: str) -> str:
    """*fm* (a frontmatter block's text) without the lines of its top-level label key."""
    out: list[str] = []
    skipping = False
    for line in fm.split("\n"):
        bare = line.rstrip("\r")
        if _LABEL_KEY_LINE.match(bare):
            skipping = True
            continue
        if skipping:
            if not bare or bare[0] in " \t#" or bare.startswith("- ") or bare == "-":
                continue
            skipping = False
        out.append(line)
    return "\n".join(out)


def _strip_markdown(text: str) -> tuple[str, bool]:
    match = _broken_with_label(text)
    if match is not None:
        start, end = match.span(1)
        return f"{text[:start]}{_drop_key_lines(match.group(1))}{text[end:]}", True
    match = match_frontmatter(text)
    if match is None or LABEL_KEY not in _fields(text):
        return text, False
    remaining = _drop_key_lines(match.group(1))
    if not remaining.strip():
        # Nothing else in the block: the stamper made it. Take the fence and its separator.
        # Only these: the note below may begin with blank lines of its own.
        closing = _CLOSING_LINE.match(text, match.end(1))
        rest = text[closing.end() if closing else match.end() :]
        return (rest[1:] if rest.startswith("\n") else rest), True
    if text.startswith("\r\n", match.end(1)):
        remaining = remaining.removesuffix("\r")  # of the line break before the label
    start, end = match.span(1)
    candidate = f"{text[:start]}{remaining}{text[end:]}"
    if LABEL_KEY in _fields(candidate):
        # An unusual spelling of the key: take it out by parsing instead.
        meta, body = parse_frontmatter(text)
        meta.pop(LABEL_KEY, None)
        return render_frontmatter(meta) + body, True
    return candidate, True


def _strip_jsonl(text: str) -> tuple[str, bool]:
    head, rest = _first_line(text)
    obj = _json_object(head)
    if obj is None or LABEL_KEY not in obj:
        return text, False
    del obj[LABEL_KEY]
    if not obj:
        return rest, True  # a line of its own, written by the stamper
    line = json.dumps(obj, ensure_ascii=False)
    return (f"{line}\n{rest}" if "\n" in text else line), True


def with_label(record: dict[str, Any], label: Any) -> dict[str, Any]:
    """A copy of *record* carrying *label* under the label key.

    The one way code outside the access package puts a label it already read onto
    a mapping that :func:`athenaeum.access.effective_source` ranks (athenaeum#3294).
    It writes nothing to disk; only the stamper writes a label to a note.
    """
    return {**record, LABEL_KEY: label}


def strip_label(text: str, *, jsonl: bool = False) -> tuple[str, bool]:
    """``(text without its label, whether it had one)``.

    What a label was written over: the bytes before it was inserted, up to the
    first line of a ``.jsonl`` file (which is re-serialised).
    """
    return _strip_jsonl(text) if jsonl else _strip_markdown(text)


def _body(text: str, jsonl: bool) -> str:
    """The part of a label-free item its ``content_digest`` covers: everything after the header."""
    if jsonl:
        return _first_line(text)[1]
    match = match_frontmatter(text)
    return text[match.end() :] if match else text


def _digest(text: str, jsonl: bool) -> str:
    return "sha256:" + hashlib.sha256(_body(text, jsonl).encode("utf-8")).hexdigest()


def verify_label(text: str, *, jsonl: bool = False) -> bool:
    """Whether *text* carries a label whose ``content_digest`` matches its body."""
    label = read_label(text, jsonl=jsonl)
    if label is None:
        return False
    clean, _ = strip_label(text, jsonl=jsonl)
    found = label.get("content_digest")
    if not isinstance(found, str):
        return False  # made by hand, or not to be read any more
    if found == _digest(clean, jsonl):
        return True
    return not jsonl and found == _whole_note_digest(clean)


def _whole_note_digest(clean: str) -> str | None:
    """The digest an older release signed for a note ending at its closing ``---``.

    It did not see that block, so it put the label in a block of its own on top and
    digested the whole note (athenaeum#4151). Read only; nothing writes that shape.
    ``None`` for a note with a body, unless something stands before its block.
    """
    match = match_frontmatter(clean)
    hidden = match is not None and match.start() > 0  # nor a block after blank lines
    if match is None or (match.end() != len(clean) and not hidden):
        return None
    note = clean if hidden else clean.rstrip("\r\n")
    return "sha256:" + hashlib.sha256(note.encode("utf-8")).hexdigest()


# -- writing a label ----------------------------------------------------------------


def _fields(text: str) -> dict[str, Any]:
    found = parse_frontmatter(text)[0]
    return found if isinstance(found, dict) else {}


def _insert_markdown(text: str, label: dict[str, Any]) -> str:
    block = yaml.safe_dump(
        {LABEL_KEY: label}, default_flow_style=False, sort_keys=False, allow_unicode=True
    ).rstrip("\n")
    on_top = f"---\n{block}\n---\n\n{text}"
    match = match_frontmatter(text)
    if match is None or LABEL_KEY in _fields(text):
        return on_top
    newline = "\r\n" if "\r\n" in text[: match.end()] else "\n"
    end = match.end(1)
    # An older reader needs a line break after the closing delimiter to see the label.
    tail = "" if match.end() < len(text) or text.endswith("\n") else newline
    inside = f"{text[:end]}{newline}{block.replace(chr(10), newline)}{text[end:]}{tail}"
    # Read back: a block that is broken, in braces or no set of fields takes no line. The label
    # then goes above it. A note is never left without: it would count as the owner's.
    return inside if _fields(inside) == {**_fields(text), LABEL_KEY: label} else on_top


def _insert_jsonl(text: str, label: dict[str, Any]) -> str:
    head, rest = _first_line(text)
    obj = _json_object(head)
    if obj is None:
        return json.dumps({LABEL_KEY: label}, ensure_ascii=False) + "\n" + text
    obj[LABEL_KEY] = label
    line = json.dumps(obj, ensure_ascii=False)
    return f"{line}\n{rest}" if "\n" in text else line


def _token(value: object) -> str | None:
    if value is None:
        return None
    text = _TOKEN.sub("_", str(value)).strip("_")
    return text[:256] or None


def _joined(key: object) -> str | None:
    if isinstance(key, (tuple, list)):
        return _token("/".join(str(p) for p in key if p is not None)) if key else None
    return _token(key)


class AccessStamper:
    """The access module's storage ``SourceStamper``. Build it with :func:`stamper`."""

    def __init__(self, config: dict[str, Any] | None) -> None:
        try:
            self._policy: Policy | PolicyError = load_policy(config)
        except PolicyError as exc:
            self._policy = exc

    @property
    def _single_owner(self) -> bool:
        return isinstance(self._policy, Policy) and self._policy.is_single_owner

    def _operator(self) -> str:
        policy = self._policy
        return policy.operator if isinstance(policy, Policy) and policy.operator else _OWNER_ID

    def _store_id(self, location: str) -> str:
        policy = self._policy
        if isinstance(policy, Policy):
            for name, block in policy.stores.items():
                if block.get("location") == location:
                    return name
        return location

    def holds_drop(self, context: RequestContext, ref: Any) -> bool:
        """Whether the dropped file *ref* is held in quarantine instead of adopted.

        On a multi-principal install a dropped intake item whose folder
        ``access: drops:`` does not name is held: it stays unadopted where it is. A
        single-principal install attributes every drop to its owner and holds none.
        """
        name = str(getattr(ref, "name", ""))
        base = name.rpartition("/")[2]
        item = not base.startswith("_") and base.endswith((".md", ".jsonl"))
        if not item or context.transport != "file-drop" or self._single_owner:
            return False
        policy = self._policy
        return not isinstance(policy, Policy) or policy.drop_principal(name) is None

    def labels_drop_apart(self, name: str) -> bool:
        """Whether the drop *name* belongs to someone other than the owner."""
        policy = self._policy
        if not isinstance(policy, Policy) or policy.is_single_owner:
            return False
        return policy.drop_principal(name) not in (None, "owner")

    def carry(self, context: RequestContext, ref: Any, data: bytes, stored: bytes) -> bytes:
        """*data* as a rewrite of the item whose stored bytes are *stored*.

        The label the engine already stored is the only one that survives: its core is
        written into *data* as it was, whatever label *data* has or lacks (a different
        one is dropped and logged). A stored item with no label is a legacy item and
        stays without one; the label of *data* is dropped all the same.
        """
        name = str(getattr(ref, "name", ""))
        base = name.rpartition("/")[2]
        jsonl = _is_jsonl(base)
        if base.startswith("_") or not (jsonl or base.endswith(".md")):
            return data
        try:
            text, old = data.decode("utf-8"), stored.decode("utf-8")
        except UnicodeDecodeError:
            return data
        kept = read_label(old, jsonl=jsonl)
        clean, had = strip_label(text, jsonl=jsonl)
        if had and read_label(text, jsonl=jsonl) != kept:
            _LOGGER.warning(
                "dropped a caller-supplied %s from raw item %s: the engine writes it",
                LABEL_KEY,
                name,
            )
        if kept is None:
            return clean.encode("utf-8") if had else data
        out = _insert_jsonl(clean, kept) if jsonl else _insert_markdown(clean, kept)
        return out.encode("utf-8")

    def stamp(self, context: RequestContext, ref: Any, data: bytes) -> bytes:
        name = str(getattr(ref, "name", ""))
        base = name.rpartition("/")[2]
        jsonl = _is_jsonl(base)
        if base.startswith("_") or not (jsonl or base.endswith(".md")):
            return data
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            _LOGGER.warning("raw item %s is not UTF-8 text; it carries no source label", name)
            return data
        clean, had = strip_label(text, jsonl=jsonl)
        if had:
            _LOGGER.warning(
                "dropped a caller-supplied %s from raw item %s: the engine writes it",
                LABEL_KEY,
                name,
            )
        earlier = read_label(text, jsonl=jsonl) if had else None
        for _ in range(_MOST_FORGED if had else 0):
            # A block below the one that was taken off, made to look like it. Any that is
            # still there does not count: only the first block's label does.
            before = clean
            clean, again = strip_label(before, jsonl=jsonl)
            if not again or clean == before:
                break
        label = self._label(context, ref, clean, jsonl, earlier)
        out = _insert_jsonl(clean, label) if jsonl else _insert_markdown(clean, label)
        return out.encode("utf-8")

    def _label(
        self,
        context: RequestContext,
        ref: Any,
        clean: str,
        jsonl: bool,
        earlier: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        location = getattr(ref, "location", None) or DEFAULT_ADAPTER_NAME
        who = self._who(context, location, str(getattr(ref, "name", "")), earlier)
        declared = {} if jsonl else declared_claims(parse_frontmatter(clean)[0])
        originator = None
        if declared.get("asserter"):
            originator = _joined(asserter_identity_key(declared["asserter"]))
        authorship = who["authorship"]
        if authorship in Authorship.RESERVED or authorship not in _PRODUCED:
            raise AssertionError(f"authorship {authorship!r} is not produced")
        label: dict[str, Any] = {
            "v": LABEL_VERSION,
            "request_id": _token(context.request_id) or "req_" + uuid.uuid4().hex[:20],
            "signed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "store_id": who["store_id"],
            "transport": who["transport"],
            **self._over_http(context),
            "submitter": who["submitter"],
            "on_behalf_of": who["on_behalf_of"],
            "asserter": {
                "principal": who["asserter_principal"],
                "kind": who["asserter_kind"].value,
                "authorship": authorship.value,
            },
            "originator": originator,
            "host": _token(context.host or context.host_application),
            "model": _token(context.model),
            "device": _token(context.device),
            "declared": declared or None,
            "content_digest": _digest(clean, jsonl),
        }
        label = {k: v for k, v in label.items() if v is not None}
        if self._held(label["store_id"]):
            signed = sign_record(label)
            if signed is not None:
                label["signed"] = signed
        return label

    @staticmethod
    def _over_http(context: RequestContext) -> dict[str, Any]:
        """What tells a note that came over HTTP, with or without a known principal, from one
        of the owner's local server, and which private values its caller could read.
        """
        if context.channel != "http":
            return {}
        return {"channel": "http", "may_read": sorted(context.may_read or ())}

    def _held(self, store_id: str) -> bool:
        """Whether *store_id* is a store of the local policy with ``held: true``."""
        policy = self._policy
        return isinstance(policy, Policy) and policy.stores.get(store_id, {}).get("held") is True

    def _drop_who(
        self, name: str, earlier: dict[str, Any] | None, out: dict[str, Any]
    ) -> dict[str, Any]:
        """*out* filled in for a dropped file, from ``drops:`` and never from the file.

        *earlier* is the label the file's bytes carried. It is only ever a reason to
        give the file to nobody: a claim in it is not believed.
        """
        directory = name.partition("/")[0] if "/" in name else DEFAULT_ADAPTER_NAME
        out["store_id"] = f"intake:{_token(directory) or 'unknown'}"
        owner = self._operator()
        if self._single_owner:
            out.update(submitter=owner, asserter_principal=owner)
            return out
        policy = self._policy
        target = policy.drop_principal(name) if isinstance(policy, Policy) else None
        # A label with no submitter is what "given to nobody" writes: believing it
        # were the owner's would hand the file over at its next adoption.
        ours = (owner, _LIBRARIAN_ID, target)
        theirs = earlier is not None and earlier.get("submitter") not in ours
        if target == "owner" and not theirs:
            out.update(submitter=owner, asserter_principal=owner)
            return out
        # Not the owner's: what it calls a user's claim ranks as an agent's.
        out["authorship"] = Authorship.DECLARED
        if target is not None and target != "owner" and not theirs:
            out.update(submitter=target, asserter_principal=target)
        return out

    def _who(
        self,
        context: RequestContext,
        location: str,
        name: str,
        earlier: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Who submitted the item and how well that is known, from its caller."""
        system = context.system_name if context.transport == "system" else None
        out: dict[str, Any] = {
            "store_id": self._store_id(location),
            "transport": context.transport or "unknown",
            "submitter": None,
            "on_behalf_of": None,
            "asserter_principal": None,
            "asserter_kind": AsserterKind.UNKNOWN,
            "authorship": Authorship.UNKNOWN,
        }
        if context.transport == "file-drop":
            return self._drop_who(name, earlier, out)
        if system is not None:
            out["transport"] = context.channel or system
            if system in _OPERATOR:
                owner = self._operator()
                out.update(
                    submitter=owner,
                    asserter_principal=owner,
                    asserter_kind=AsserterKind.SELF,
                    authorship=Authorship.LOCAL_ACCOUNT,
                )
            elif system in ("scheduled", "librarian"):
                out.update(
                    submitter=_LIBRARIAN_ID,
                    asserter_principal=_LIBRARIAN_ID,
                    authorship=Authorship.LOCAL_ACCOUNT,
                )
            return out
        key = context.identity_key or (
            context.principal if isinstance(context.principal, tuple) else None
        )
        submitter = _joined(key) or (
            _token(context.principal) if isinstance(context.principal, str) else None
        )
        behalf = _token(context.on_behalf_of)
        out["submitter"] = submitter
        out["on_behalf_of"] = behalf
        if submitter is not None:
            out["asserter_principal"] = behalf or submitter
            out["asserter_kind"] = AsserterKind.AGENT_INFERENCE
            out["authorship"] = Authorship.DECLARED
        return out


def stamper(config: dict[str, Any] | None, store: Any = None) -> AccessStamper:
    """The stamper to pass to ``open_store(stamper=...)`` for *config*."""
    del store  # the label is decided by the caller and the policy, not the root
    return AccessStamper(config)
