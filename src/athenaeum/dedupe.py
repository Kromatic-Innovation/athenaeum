# SPDX-License-Identifier: Apache-2.0
"""Person-wiki dedupe — find HIGH-confidence duplicate pairs and merge them.

Ported from the cwc-side scripts ``find_duplicate_persons.py`` and
``merge_duplicate_persons.py``. Behavior preserved for the HIGH-confidence
tier (configured strong identifier / linkedin_url / Google contact id /
exact normalized name), except that two pages sharing an id are only HIGH when
their names agree (athenaeum#4427, :func:`compare_person_names`); MEDIUM-tier
fuzzy-name matching is intentionally dropped from the public API surface
because it requires human triage and the CSV worksheet round-trip — that
workflow stays in the cwc scripts.

Per-claim provenance preservation (issue athenaeum#90):

- Scalar fields: canonical wins; canonical's ``field_sources.<field>``
  is preserved verbatim.
- List fields (emails, tags, aliases, …): the union of values is taken
  with canonical-first ordering. When the absorbed wiki carried a
  ``field_sources.<list_field>`` for a list whose values came from it,
  that attribution survives in the merged ``field_sources`` map: the
  canonical's entry wins on the key (matches the canonical-first list
  ordering) but if canonical had no entry, the absorbed entry is kept.
- Wiki-level ``source``: canonical wins. The absorbed wiki's
  ``source`` is recorded in a merge audit trail under
  ``merged_from_sources: {<absorbed_uid>: <absorbed_source>}`` so
  attribution is recoverable without resurrecting the absorbed file.

Idempotence: ``merge_duplicate_persons(..., apply=True)`` is a no-op on
already-merged pairs (absorbed file missing → ``already_merged`` count).

Layering: L4 domain/pipeline module. May import L3 services (``storage``,
``models``) freely. Factoring rule: only the HIGH-confidence
shared-id/exact-name person-dedupe path lives here; MEDIUM-tier
fuzzy matching (human-triage CSV workflow) is deliberately NOT ported —
that stays a cwc-side script, per the module's own note above.
"""

from __future__ import annotations

import contextlib
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from itertools import permutations
from pathlib import Path
from typing import Any, Iterable

import yaml

from athenaeum import storage
from athenaeum.footnote_markers import parse_footnote_definitions
from athenaeum.merge_drop_guard import (
    AUDIT_BOOKKEEPING_KEYS,
    CANONICAL_ONLY_KEYS,
    FOLD_WIDENED_KEYS,
    NEVER_ADOPTED_KEYS,
    PAGE_TIMESTAMP_KEYS,
    VISIBILITY_KEYS,
    is_empty,
    listed,
    value_key,
)
from athenaeum.models import (
    ACCESS_LEVELS,
    EntityIndex,
    is_tombstone,
    parse_access,
    parse_audience,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    ConflictError,
    dir_view,
    local,
    refuse_read_only_write,
)
from athenaeum.store_boundary import assert_same_surface, locator_for, same_surface
from athenaeum.store_links import admit_page_write, link_index_for
from athenaeum.stricter_note import label_rule, labels_differ
from athenaeum.triage_settled import follow_fold

#: How many times a read-modify-write re-plans against a fresh read when a concurrent
#: writer changes the page between the read and the write.
_REWRITE_ATTEMPTS = 5


def _decode(raw: bytes) -> str:
    """*raw* as ``Path.read_text(encoding="utf-8")`` returned it: universal newlines."""
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _read_page_raw(path: Path) -> tuple[str, bytes]:
    """``(version, bytes)`` of the page at *path*; the version is taken before the bytes.

    A write that names the version refuses when the page changed after this read.
    :class:`FileNotFoundError` when there is no such page, as ``read_text`` raised.
    """
    pages = dir_view(path.parent).pages
    found = pages.meta(path.name)
    raw = pages.read(path.name)
    if found is None or raw is None:
        raise FileNotFoundError(f"[Errno 2] No such file or directory: {str(path)!r}")
    return found.version, raw


def _read_page(path: Path) -> tuple[str, str]:
    """``(version, text)`` of the page at *path* (see :func:`_read_page_raw`)."""
    version, raw = _read_page_raw(path)
    return version, _decode(raw)


# Honorifics + suffixes to drop before name matching.
_HONORIFICS = {
    "dr",
    "dr.",
    "mr",
    "mr.",
    "mrs",
    "mrs.",
    "ms",
    "ms.",
    "prof",
    "prof.",
    "professor",
    "sir",
    "hon",
    "hon.",
}
_SUFFIXES = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "phd", "md", "esq"}

# Frontmatter keys merged with MAX semantics.
_MAX_KEYS_NUMERIC = {"warm_score", "meeting_count_24mo", "sent_count_24mo"}
_MAX_KEYS_DATE = {"last_touch", "updated", "apollo_enriched_on"}

# Person-dedupe strong-identifier + coalesced-namespace fields (issue
# athenaeum#2472). Which enrichment vendor a deployment uses is deployment
# policy, not engine behaviour -- these are supplied via config
# (``dedupe.strong_identifier_keys``, see
# :func:`athenaeum.merge_settings.resolve_strong_identifier_keys`), with the current
# Apollo fields shipped as the DEFAULT so an unconfigured install reproduces
# today's behaviour exactly. This tuple is the ONLY place a vendor-specific
# frontmatter field name may appear in this module.
#
# The FIRST entry is the strong-IDENTIFIER field: two person pages sharing a
# non-empty value there are a HIGH-confidence duplicate pair (mirrors the old
# hardcoded ``apollo_id`` lookup in :func:`find_duplicate_persons`). EVERY
# entry (including the first) is coalesced onto the canonical page on merge
# (mirrors the old ``_APOLLO_KEYS`` namespace-coalesce set). An explicit
# empty list (``dedupe.strong_identifier_keys: []``) disables both roles --
# no identifier match, nothing coalesced -- with no error.
_DEFAULT_STRONG_IDENTIFIER_KEYS: tuple[str, ...] = (
    "apollo_id",
    "apollo_headline",
    "apollo_location",
    "apollo_employment_history",
    "current_title",
    "current_company",
)
_LINKEDIN_KEYS = {
    "linkedin_url",
    "linkedin_position_at_connect",
    "linkedin_company_at_connect",
    "linkedin_connected_on",
}
# Base Google-contact dedup join/merge key. Always active and generic.
# Operator-specific namespace VARIANTS (extra field names that also carry a
# Google contact id) are NOT hardcoded here -- they are supplied via config
# (``dedupe.google_contact_keys``, see
# :func:`athenaeum.merge_settings.resolve_google_contact_keys`) and threaded into the
# merge, so no personal contact-namespace literal ships in the wheel
# (issue athenaeum#269). Default (no config) = base key only.
_GOOGLE_CONTACT_KEY = "google_contact"
_SOCIAL_KEYS = {
    "twitter_url",
    "github_url",
}

# Fields where "list union with canonical-first order" is the merge rule.
_LIST_UNION_KEYS = {"emails", "alt_emails", "former_emails", "phones", "tags", "aliases"}

# Frontmatter fields that carry an owner's *process-context* authorship
# (issue athenaeum#263): a person fragment minted from a commit author. Who
# confirmed or ruled on a page (``confirmed_by``, ``ruling_by``) says nothing about
# whom it is about, so neither counts (athenaeum#4427). When one of these resolves to a configured
# owner alias, the fragment auto-binds to the canonical owner instead of
# persisting standalone. A fragment whose author is NOT an owner alias is
# left untouched (false-positive guard).
_OWNER_PROCESS_FIELDS = (
    "git_author",
    "git_author_email",
    "commit_author",
    "authored_by",
)


#: Values of :attr:`DuplicatePair.confidence` (athenaeum#4427). HIGH pairs are merged
#: by an apply; REVIEW pairs only when the report says ``approved: true``; WRONG_ID
#: pairs never.
CONFIDENCE_HIGH = "HIGH"
CONFIDENCE_REVIEW = "REVIEW"
CONFIDENCE_WRONG_ID = "WRONG_ID"
_CONFIDENCE_ORDER = {CONFIDENCE_HIGH: 0, CONFIDENCE_REVIEW: 1, CONFIDENCE_WRONG_ID: 2}


# --- Public types ---


@dataclass
class DuplicatePair:
    """A candidate duplicate-person pair.

    Attributes:
        canonical_uid: uid of the wiki that wins the merge.
        absorbed_uid: uid of the wiki to be absorbed (deleted on apply).
        match_signal: the configured strong-identifier field name
            (``"apollo_id"`` by default; issue athenaeum#2472), or one of
            ``"linkedin_url"``, ``"google_contact"`` or a configured
            ``dedupe.google_contact_keys`` field, ``"name_exact"``, or
            an owner auto-bind signal (``"owner_uid"`` /
            ``"owner_google_contact"`` / ``"owner_name"`` /
            ``"owner_alias"`` / ``"owner_process"``).
        confidence: ``"HIGH"`` (an apply merges it), ``"REVIEW"`` (the pages
            share an id but the names only partly agree: a person decides) or
            ``"WRONG_ID"`` (they share an id and no word of their names, so one
            page probably carries somebody else's id: an apply never merges it).
        canonical_path: absolute path to the canonical wiki file.
        absorbed_path: absolute path to the absorbed wiki file.
        canonical_name: the canonical page's name, for whoever reads the report.
        absorbed_name: the absorbed page's name, likewise.
        approved: a person's yes to a REVIEW pair. No effect on a WRONG_ID one.
    """

    canonical_uid: str
    absorbed_uid: str
    match_signal: str
    confidence: str = "HIGH"
    canonical_path: str = ""
    absorbed_path: str = ""
    canonical_name: str = ""
    absorbed_name: str = ""
    approved: bool = False


@dataclass
class MergeReport:
    """Outcome of a merge run."""

    merged: int = 0
    already_merged: int = 0
    missing_canonical: int = 0
    missing_absorbed: int = 0
    skipped_parse: int = 0
    references_rewritten: int = 0
    #: Owner addresses the merge refused to write onto a non-owner page,
    #: counted per frontmatter key (issue athenaeum#1739). Reports the KEY and
    #: the COUNT only — never the address value, which is the operator's own
    #: mailbox and has no business in a log line or a CLI summary.
    owner_addresses_dropped: dict[str, int] = field(default_factory=dict)
    #: Absorbed uids' contact records folded onto the canonical record, and
    #: the values that added (issue athenaeum#2184). Zero unless the caller
    #: passed ``contacts_root``.
    contact_records_folded: int = 0
    contact_values_added: int = 0
    #: ``"<absorbed_uid> -> <canonical_uid>"`` of pairs left alone because the names
    #: only partly agree and nobody approved them, and of pairs whose names share
    #: no word (athenaeum#4427).
    needs_review: list[str] = field(default_factory=list)
    #: Pairs whose pages changed since the report: another uid in the file, or the id
    #: or name that paired them is no longer shared.
    stale: list[str] = field(default_factory=list)
    #: How often each field differed and was left in the absorbed page's history.
    fields_not_kept: dict[str, int] = field(default_factory=dict)
    possible_wrong_ids: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False


# --- Name / URL normalization ---


def _is_mark(c: str) -> bool:
    """A combining mark that is part of a word, not an emoji variation selector."""
    return unicodedata.category(c)[0] == "M" and not "\ufe00" <= c <= "\ufe0f"


def _normalize_name(name: str) -> str:
    s = unicodedata.normalize("NFC", name).lower().strip()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\b(dr|mr|mrs|ms|prof|hon|sir)\.(\S)", r"\1. \2", s)
    # The vowel signs of many scripts are marks, not letters; a name differs by them.
    s = "".join(c if c in ".-'" or c.isalnum() or c in "_" or _is_mark(c) else " " for c in s)
    tokens = [
        t.strip(".")
        for t in s.split()
        if t.strip(".")
        and t not in _HONORIFICS
        and t.strip(".") not in _HONORIFICS
        and t not in _SUFFIXES
        and t.strip(".") not in _SUFFIXES
    ]
    return " ".join(tokens)


#: Letters NFKD leaves whole, mapped to what people type instead (athenaeum#4427).
_UNSPLIT_LETTERS = str.maketrans(
    {
        "ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ð": "d", "Ð": "D",
        "ħ": "h", "Ħ": "H", "ŧ": "t", "Ŧ": "T", "ı": "i", "ß": "ss", "ẞ": "SS",
        "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "þ": "th", "Þ": "Th",
    }
)  # fmt: skip
_COMPARE_TITLES = {t.strip(".") for t in _HONORIFICS | _SUFFIXES} | {
    "miss", "mx", "madam", "rev", "phd", "dphil", "mba", "emba", "msc", "bsc",
    "mph", "mfa", "cpa", "cfa", "pmp", "dds",
}  # fmt: skip
#: Degrees that are also names or nicknames ("Jack Ma"): dropped only in capitals, at
#: the end of a name that still has two words without them.
_AMBIGUOUS_TITLES = {"ma", "ba", "bs", "jd", "pe", "do", "rn"}
#: Joining words of a surname. Two unrelated people can share "de la", so these are
#: not one of the two words that make names agree.
_NAME_PARTICLES = {
    "al", "ap", "bin", "bint", "da", "das", "de", "del", "della", "den", "der", "di",
    "dos", "du", "el", "ibn", "la", "las", "le", "los", "ten", "ter", "van", "von",
    "y", "zu",
}  # fmt: skip
_GENERATIONS = {"jr", "sr", "ii", "iii", "iv"}
#: Titles that follow a name. In front, or spelled "J.R.", they are initials.
_AFTER_NAME = {s.strip(".") for s in _SUFFIXES} | {
    "phd", "dphil", "mba", "emba", "msc", "bsc", "mph", "mfa", "cpa", "cfa", "pmp", "dds",
}  # fmt: skip
#: Words that make a name an organisation's, or one of its mailboxes'.
_ORG_WORDS = {
    "academy", "admin", "agency", "association", "associates", "bank", "billing",
    "capital", "center", "centre", "church", "club", "co", "college", "company",
    "consulting", "corp", "corporation", "council", "department", "enterprises",
    "foundation", "fund", "gmbh", "group", "holdings", "hospital", "inc", "info",
    "institute", "international", "labs", "limited", "llc", "llp", "ltd", "ministry",
    "museum", "network", "office", "org", "organisation", "organization", "partners",
    "press", "sales", "school", "service", "services", "society", "solutions", "studio",
    "studios", "support", "systems", "team", "technologies", "trust", "university",
    "ventures",
}  # fmt: skip
#: Further credentials, known as such only after a "/" or a ",".
_CREDENTIALS = {"csm", "cspo", "psm", "llm", "llb", "edd", "dvm", "cissp", "shrm", "frcs"}
#: Between two names on one page. "y", "e" and "et" in lower case only: "John E Smith"
#: has an initial.
_JOINER = re.compile(r"([&+/,]|\s(?:y|e|et|(?i:and|und))(?=\s))")
_KEYCAP = re.compile(r"[0-9#*]\ufe0f?\u20e3")
#: "Mueller" for "Müller". Not before a final "l": "Manuel", "Michael", "Joel".
_SPELLED_UMLAUT = re.compile(r"(?<=[aou])e(?!l$|la$)")
_PH_D = re.compile(r"\bph\.?\s+d\b\.?", re.IGNORECASE)
_APOSTROPHES = re.compile(r"['’‘ʼ`´]")


def _name_words(name: str) -> list[str]:
    """The words of *name* for :func:`compare_person_names`, without titles or accents."""
    text = _KEYCAP.sub(" ", re.sub(r"\([^)]*\)", " ", name))
    text = unicodedata.normalize("NFKD", _APOSTROPHES.sub("", text))
    text = "".join(c for c in text if not "\u0300" <= c <= "\u036f")
    text = unicodedata.normalize("NFC", text).translate(_UNSPLIT_LETTERS)
    text = _PH_D.sub(" ", text)
    kept: list[str] = []
    for c in text:
        if c.isalnum() or c == "." or _is_mark(c):
            kept.append(c)
        elif unicodedata.category(c) != "Cf":
            kept.append(" ")
    words: list[str] = []
    for token in "".join(kept).split():
        title = token.replace(".", "").casefold()
        initials = "." in token and all(len(part) < 2 for part in token.split("."))
        if title in _COMPARE_TITLES and (
            title not in _AFTER_NAME or len(words) >= (2 if initials else 1)
        ):
            continue
        words.extend(w for w in token.split(".") if any(c.isalpha() for c in w))
    while (
        len(words) > 2
        and words[-1].isupper()
        and words[-1].casefold() in _AMBIGUOUS_TITLES
        and not all(w.isupper() for w in words)
    ):
        words.pop()
    return [w.casefold() for w in words]


def _is_initial(word: str) -> bool:
    """A single letter of a cased script; one Chinese character is a whole word."""
    return len(word) == 1 and word.upper() != word.lower()


def _match_initials(initials: list[str], words: list[str]) -> int:
    """Pair each initial with a word it starts, removing both; return how many."""
    matched = 0
    for initial in [w for w in initials if _is_initial(w)]:
        word = next((w for w in words if not _is_initial(w) and w[0] == initial), None)
        if word is not None:
            initials.remove(initial)
            words.remove(word)
            matched += 1
    return matched


def _generations(name: str) -> set[str]:
    tokens = [t.strip(".,").casefold() for t in re.split(r"[\s,]+", name.strip())]
    return set(tokens[1:]) & _GENERATIONS


def _numbers(name: str) -> set[str]:
    return set(re.findall(r"(?<!\w)\d+(?!\w)", _KEYCAP.sub(" ", name)))


def _segment_words(segment: str) -> list[str]:
    """The words of the text after a joiner, without titles and credentials."""
    kept = []
    for token in _PH_D.sub(" ", segment).split():
        plain = re.sub(r"\W", "", token)
        if plain.casefold() in _COMPARE_TITLES | _CREDENTIALS or (
            plain.isupper() and plain.casefold() in _AMBIGUOUS_TITLES
        ):
            continue
        kept.append(token)
    return _name_words(" ".join(kept))


def _without_notes(name: str) -> str:
    """*name* without the parts after a joiner that name nobody.

    An organisation word ("& Associates") goes, and after "/" or "," so does a title or
    credential ("CFA/MBA"). Anything else may be a second person and stays.
    """
    if not _JOINER.search(re.sub(r"\([^)]*\)", " ", name)):
        return name
    notes = re.findall(r"\([^)]*\)", name)
    first, *rest = _JOINER.split(re.sub(r"\([^)]*\)", " ", name))
    kept = first
    for joiner, segment in zip(rest[::2], rest[1::2], strict=True):
        words = _segment_words(segment)
        if words and len(_name_words(first)) > 1 and set(words) <= _ORG_WORDS:
            continue
        if joiner in "/," and not words and not _generations(f"x {segment}"):
            continue
        kept += f"{joiner} {segment}"
    return " ".join([kept, *notes])


def _joins_names(name: str) -> bool:
    """Whether *name* has a joiner other than a comma; "(she/her)" has none."""
    bare = re.sub(r"\([^)]*\)", " ", name)
    notes = " ".join(re.findall(r"\(([^)]*)\)", name)).replace("/", " ")
    return any(m[1] != "," for text in (bare, f" {notes} ") for m in _JOINER.finditer(text))


def _lists_another(name: str, other_words: list[str]) -> bool:
    """Whether a part of *name* between commas has no word of the other name.

    "John, Jane Smith" beside "Jane Smith", but not "Stone, Ada" beside "Ada Stone".
    """
    parts = name.split(",") if "," in name else []
    return any(
        words
        and not any(
            w in other_words or w[0] in other_words or _match_initials([w], [*other_words])
            for w in words
        )
        for words in map(_segment_words, parts)
    )


def _conflicting_extras(a: str, b: str) -> bool:
    """Whether something beside the names themselves tells the two apart.

    Jr against Sr or against nothing, another number or bracketed note, one name against
    two, or a word such as "Support" on one side only.
    """
    bare = [re.sub(r"\([^)]*\)", " ", n) for n in (a, b)]
    notes = [" ".join(re.findall(r"\(([^)]*)\)", n)).casefold().split() for n in (a, b)]
    words = [_name_words(n) for n in bare]
    if (
        _generations(bare[0]) != _generations(bare[1])
        or _numbers(bare[0]) != _numbers(bare[1])
        or (all(notes) and notes[0] != notes[1])
        or _joins_names(a) != _joins_names(b)
        or (set(words[0]) ^ set(words[1])) & _ORG_WORDS
    ):
        return True
    if _same_letters_joined(*words):
        return False
    return _lists_another(bare[0], words[1]) or _lists_another(bare[1], words[0])


def _same_letters_joined(a: list[str], b: list[str]) -> bool:
    """Whether *a* and *b* are the same letters with the spaces put elsewhere."""
    few, many = sorted((a, b), key=len)
    target = "".join(few)
    if len(target) != sum(map(len, many)):
        return False
    orders = permutations(many) if len(many) <= 5 else [tuple(many)]
    return any("".join(order) == target for order in orders)


def compare_person_names(a: str, b: str) -> str:
    """Whether two pages that share an id are named like one person (athenaeum#4427).

    Returns the confidence such a pair gets:

    - ``"HIGH"``: every word of one name is accounted for by the other, by an equal
      word or by an initial and a word not otherwise used, and that is two full words,
      or one and an initial. Or they are the same letters joined differently. Titles,
      accents, punctuation, emoji and word order do not count. The joining words of a
      surname ("de la") must match too, but are not one of the two.
    - ``"WRONG_ID"``: they have no word in common.
    - ``"REVIEW"``: anything between. That is a word left over on both sides ("Maria
      Garcia Lopez", "Juan Garcia Lopez"), initials that conflict, something else that
      tells the names apart (:func:`_conflicting_extras`), and a name that cannot be
      compared: an email address, one with no letters, or one made of initials that all
      fit the other.
    """
    a, b = _without_notes(a), _without_notes(b)
    conflict = _conflicting_extras(a, b)
    words_a, words_b = _name_words(a), _name_words(b)
    if not words_a or not words_b or "@" in a or "@" in b:
        same = _normalize_name(a) == _normalize_name(b) != ""
        return CONFIDENCE_HIGH if same and not conflict else CONFIDENCE_REVIEW
    ratings = [_compare_words(words_a, words_b, conflict)]
    spelled = [
        [_SPELLED_UMLAUT.sub("", w) if len(w) > 4 else w for w in words]
        for words in (words_a, words_b)
    ]
    if spelled != [words_a, words_b]:
        ratings.append(_compare_words(spelled[0], spelled[1], conflict))
    return min(ratings, key=_CONFIDENCE_ORDER.__getitem__)


def _compare_words(words_a: list[str], words_b: list[str], conflict: bool) -> str:
    shared = Counter(words_a) & Counter(words_b)
    rest_a = list((Counter(words_a) - shared).elements())
    rest_b = list((Counter(words_b) - shared).elements())
    if _same_letters_joined(rest_a, rest_b) or _same_letters_joined(words_a, words_b):
        return CONFIDENCE_REVIEW if conflict else CONFIDENCE_HIGH
    shared_words = [w for w in shared.elements() if not _is_initial(w)]
    telling = [w for w in shared_words if w not in _NAME_PARTICLES]
    from_a, from_b = _match_initials(rest_a, rest_b), _match_initials(rest_b, rest_a)
    # An initial may shorten a word of the other name. It says too little when its own
    # name also has a word nothing accounts for: "Mary J. Smith" is not "John Smith".
    accounted = (not rest_a and not from_b) or (not rest_b and not from_a)
    initial_count = from_a + from_b + sum(shared.values()) - len(shared_words)
    if not conflict and (accounted or not (rest_a or rest_b)):
        if len(telling) >= 2 or (telling and initial_count):
            return CONFIDENCE_HIGH
    if shared_words:
        return CONFIDENCE_REVIEW
    for initials, words in ((words_a, words_b), (words_b, words_a)):
        starts = Counter(w[0] for w in words)
        if all(map(_is_initial, initials)) and not Counter(initials) - starts:
            return CONFIDENCE_REVIEW
    return CONFIDENCE_WRONG_ID


def _canonical_linkedin(url: str) -> str:
    if not url:
        return ""
    u = url.strip().lower()
    u = re.sub(r"^https?://(www\.)?", "", u)
    u = u.rstrip("/")
    u = u.split("?")[0]
    return u


# --- Owner identity (issue athenaeum#263) ---


def _owner_alias_sets(owner: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Project owner aliases into (normalized-name set, raw-handle set).

    Aliases are matched two ways because they mix display names ("Ada
    Lovelace") with handles/emails ("ada@example.com", "user_ada"): the
    normalized-name set catches name matches, the raw lowercase set catches
    handle/email matches.

    The normalized-name set holds only FULL names (>=2 tokens). A
    single-token alias (e.g. ``"Ada"``) is deliberately excluded from
    name matching so it cannot auto-bind every stranger who happens to share
    that one name to the owner (misconfiguration hardening, athenaeum#263). Such an
    alias still lives in the raw-handle set, where it only matches an
    explicit handle/process-author field — never a person's display name.
    """
    aliases = owner.get("aliases") or []
    norm: set[str] = set()
    raw: set[str] = set()
    for alias in aliases:
        s = str(alias).strip()
        if not s:
            continue
        raw.add(s.lower())
        n = _normalize_name(s)
        if n and len(n.split()) >= 2:
            norm.add(n)
    return norm, raw


# The owner-mailbox-address helper used to live here, re-scanning
# ``owner["emails"]`` plus any ``@``-bearing alias. Issue athenaeum#2210 lifted
# it to :func:`athenaeum.owner_settings.owner_addresses` so the L3 attribution seam
# (:mod:`athenaeum.pii_attribution`) can share the SAME definition without
# this L4 module's merge-guard caller importing anything new — ``config`` is
# L2, strictly below this module already. Behavior is unchanged; only the
# address lives one layer down now.


def owner_signal(meta: dict[str, Any], owner: dict[str, Any] | None) -> str | None:
    """Return the confident owner-identity signal for *meta*, else ``None``.

    Conservative by design (issue athenaeum#263): a fragment binds to the owner only on
    a CONFIDENT signal — a configured uid / google_contact match, a name or
    handle that matches a configured alias (the ``user_*`` namespace always
    counts as an owner alias), or an owner-authored process-context field
    (commit authorship) whose author resolves
    to an owner alias. A random new person matches none of these and returns
    ``None``, so it is never absorbed into the owner. Inert (``None``) when no
    owner is configured.

    Signals (most-specific first): ``owner_uid``, ``owner_google_contact``,
    ``owner_name``, ``owner_alias``, ``owner_process``.
    """
    if not owner:
        return None

    uid = str(meta.get("uid") or "").strip()
    if owner.get("uid") and uid == owner["uid"]:
        return "owner_uid"

    google_contact = str(meta.get("google_contact") or "").strip()
    if owner.get("google_contact") and google_contact == owner["google_contact"]:
        return "owner_google_contact"

    alias_norm, alias_raw = _owner_alias_sets(owner)

    def _is_owner_handle(candidate: str) -> bool:
        c = candidate.strip().lower()
        return bool(c) and (c in alias_raw or c.startswith("user_"))

    name_norm = _normalize_name(str(meta.get("name") or ""))
    if name_norm and name_norm in alias_norm:
        return "owner_name"

    # A person's display name is matched ONLY via the full-name path above —
    # never against the raw-handle set — so a single-token alias cannot
    # absorb a same-named stranger. The one exception is the ``user_*``
    # namespace, which is always an owner handle by design (single-owner KB).
    if str(meta.get("name") or "").strip().lower().startswith("user_"):
        return "owner_alias"
    page_aliases = meta.get("aliases")
    if isinstance(page_aliases, list):
        for a in page_aliases:
            if _is_owner_handle(str(a)):
                return "owner_alias"

    for fld in _OWNER_PROCESS_FIELDS:
        val = meta.get(fld)
        if val is None:
            continue
        sval = str(val)
        sval_norm = _normalize_name(sval)
        if _is_owner_handle(sval) or (sval_norm and sval_norm in alias_norm):
            return "owner_process"

    return None


# --- Wiki loading ---


def _load_persons(
    store: storage.StorageFacade,
    identifier_key: str | None,
    google_keys: Iterable[str] = (_GOOGLE_CONTACT_KEY,),
    *,
    location: str | None = None,
) -> list[dict[str, Any]]:
    """Load person pages under the store's wiki.

    ``identifier_key`` is the configured strong-identifier frontmatter field
    (the first entry of ``dedupe.strong_identifier_keys``, or ``None`` when
    the configured list is empty -- see
    :data:`_DEFAULT_STRONG_IDENTIFIER_KEYS`). Its value lands on
    ``"strong_id"`` for :func:`find_duplicate_persons` to group on;
    ``"google_ids"`` maps each field of ``google_keys`` the page fills to its id.
    A folded or retired page is not a person to merge with and is left out.
    """
    google_keys = tuple(google_keys)
    wiki_root = store.directory("wiki", location=location)
    persons: list[dict[str, Any]] = []
    view = dir_view(wiki_root)
    names = sorted(
        found.key.name for found in view.files.list(recursive=False, pattern="*.md")
    )
    for name in names:
        path = wiki_root / name
        if name.startswith("_"):
            continue
        try:
            raw = view.pages.read(name)
            if raw is None:
                continue
            text = _decode(raw)
        except (local.LocalRefusal, AccessDenied, BackendKeyError):
            # The persons found decide a merge: a refusal is not "skip this page".
            raise
        except (OSError, UnicodeDecodeError):
            continue
        meta, _body = parse_frontmatter(text)
        if not meta or meta.get("type") != "person" or is_tombstone(meta):
            continue
        name = str(meta.get("name") or "")
        uid = str(meta.get("uid") or "")
        if not name or not uid:
            continue
        emails = meta.get("emails") or []
        if not isinstance(emails, list):
            emails = []
        persons.append(
            {
                "path": path,
                "uid": uid,
                "name": name,
                "normalized": _normalize_name(name),
                "emails": [str(e).lower() for e in emails],
                "linkedin": _canonical_linkedin(str(meta.get("linkedin_url") or "")),
                "strong_id": str(meta.get(identifier_key) or "") if identifier_key else "",
                "google_ids": {
                    k: str(meta[k]).strip() for k in google_keys if str(meta.get(k) or "").strip()
                },
                "warm_score": meta.get("warm_score"),
                "updated": str(meta.get("updated") or ""),
                "meta": meta,
            }
        )
    return persons


# --- Discovery ---


def _pair_key(uid_a: str, uid_b: str) -> tuple[str, str]:
    return (uid_a, uid_b) if uid_a < uid_b else (uid_b, uid_a)


def _pick_canonical(
    a: dict[str, Any], b: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Carries the configured strong identifier > warm_score > emails > updated."""

    def score(p: dict[str, Any]) -> tuple[int, float, int, str]:
        try:
            ws = float(p["warm_score"] or 0)
        except (ValueError, TypeError):
            ws = 0.0
        return (1 if p["strong_id"] else 0, ws, len(p["emails"]), p["updated"])

    return (a, b) if score(a) >= score(b) else (b, a)


def find_duplicate_persons(
    store: storage.StorageFacade,
    owner: dict[str, Any] | None = None,
    strong_identifier_keys: Iterable[str] = _DEFAULT_STRONG_IDENTIFIER_KEYS,
    google_contact_keys: Iterable[str] = (),
    unlisted_google_keys: dict[str, int] | None = None,
    *,
    location: str | None = None,
) -> list[DuplicatePair]:
    """Surface duplicate-person pairs, the HIGH-confidence ones first.

    HIGH-confidence signals (preserved from the cwc-side script):

    - shared configured strong identifier (the FIRST entry of
      *strong_identifier_keys* -- ``apollo_id`` by default; issue
      athenaeum#2472)
    - shared canonicalized ``linkedin_url``
    - shared ``google_contact`` (issue athenaeum#263), or a shared value of
      one of *google_contact_keys* (athenaeum#4427). A field is compared with
      the same field only: an id is issued by one Google account, and the
      generic field does not say which.
    - exact-match normalized ``name`` (group size 2 or 3 — name buckets
      with 4+ wikis are dropped here as common-name false-positives,
      matching the script's MEDIUM downgrade)

    A shared id is evidence, not proof: an enrichment can put one person's id
    on another's page. So a pair found by an id gets the confidence
    :func:`compare_person_names` gives its two names. When one page's name fits
    two others that do not fit each other ("Ada S" beside "Ada Stone" and "Ada
    Swift"), merging both would make one person of two, so both pairs are
    REVIEW; the names an earlier merge left as aliases count too. Pages paired by name
    alone are REVIEW when the name is one word, or when their ids, employers or
    addresses contradict it.

    ``google_contact_keys``: resolve it via
    :func:`athenaeum.merge_settings.resolve_google_contact_keys`.
    ``unlisted_google_keys`` is an optional accumulator: each
    ``google_contact_*`` field seen on a person page that is not in
    ``google_contact_keys`` is counted into it.

    ``strong_identifier_keys`` (resolve it via
    :func:`athenaeum.merge_settings.resolve_strong_identifier_keys`) lists the
    frontmatter fields treated as strong identifiers for person dedupe; the
    default reproduces today's shipped behaviour exactly via the current
    Apollo fields (see :data:`_DEFAULT_STRONG_IDENTIFIER_KEYS`). Only the
    FIRST entry drives matching here -- the full list additionally drives
    merge-time coalescing in :func:`merge_duplicate_persons`. An empty list
    disables the strong-identifier signal entirely (no error): pairs still
    surface via ``linkedin_url`` / ``google_contact`` / name.

    When *owner* is supplied (see :func:`athenaeum.owner_settings.resolve_owner`)
    and the canonical owner page (``uid == owner["uid"]``) is present, any
    page that yields an :func:`owner_signal` auto-binds to that canonical
    owner — the owner stays a singleton instead of fragmenting across
    process-context fragments and ``user_*`` aliases (issue athenaeum#263). The owner
    pass runs first and forces the configured owner as canonical, so a
    coincidental strong-identifier/name signal cannot make a fragment win
    the merge. When *owner* is ``None`` this is fully inert.

    The MEDIUM tier (fuzzy-name token Jaccard ≥ 0.8) is intentionally
    not surfaced through this API — that path requires human triage via
    the CSV worksheet workflow which lives in the cwc scripts.
    """
    keys = tuple(strong_identifier_keys)
    identifier_key = keys[0] if keys else None
    google_keys = tuple(dict.fromkeys((_GOOGLE_CONTACT_KEY, *google_contact_keys)))
    persons = _load_persons(store, identifier_key, google_keys, location=location)
    if unlisted_google_keys is not None:
        for p in persons:
            for k, v in p["meta"].items():
                if (
                    str(k).startswith(f"{_GOOGLE_CONTACT_KEY}_")
                    and k not in google_keys
                    and not is_empty(v)
                ):
                    unlisted_google_keys[k] = unlisted_google_keys.get(k, 0) + 1
    owner_uid = str((owner or {}).get("uid") or "")
    locator = locator_for(store, location=location)
    seen: dict[tuple[str, str], DuplicatePair] = {}

    def record(
        a: dict[str, Any],
        b: dict[str, Any],
        signal: str,
        forced_canonical: dict[str, Any] | None = None,
    ) -> None:
        if a["uid"] == b["uid"]:
            return
        # athenaeum#2619: a merge never crosses a surface.
        if locator.surfaces and not same_surface(locator, a["path"], b["path"]):
            return
        key = _pair_key(a["uid"], b["uid"])
        if key in seen:
            return  # first signal wins (owner > strong-id > linkedin > gc > name)
        if forced_canonical is None and owner_uid:
            forced_canonical = next((p for p in (a, b) if p["uid"] == owner_uid), None)
        if forced_canonical is not None:
            canonical = forced_canonical
            absorbed = b if a["uid"] == forced_canonical["uid"] else a
        else:
            canonical, absorbed = _pick_canonical(a, b)
        seen[key] = DuplicatePair(
            canonical_uid=canonical["uid"],
            absorbed_uid=absorbed["uid"],
            match_signal=signal,
            confidence=_rate_pair(
                signal, canonical["meta"], absorbed["meta"], owner, identifier_key
            ),
            canonical_path=str(canonical["path"]),
            absorbed_path=str(absorbed["path"]),
            canonical_name=canonical["name"],
            absorbed_name=absorbed["name"],
        )

    # Owner auto-bind (issue athenaeum#263) — runs FIRST so the configured owner is
    # forced as canonical before any apollo/name signal can claim the pair.
    if owner and owner.get("uid"):
        canonical_owner = next((p for p in persons if p["uid"] == owner["uid"]), None)
        if canonical_owner is not None:
            for p in persons:
                if p["uid"] == canonical_owner["uid"]:
                    continue
                signal = owner_signal(p["meta"], owner)
                if signal == "owner_google_contact":
                    # An id can be on the wrong page; a name or authorship that also
                    # says "owner" settles it (athenaeum#4427).
                    signal = owner_signal({**p["meta"], "google_contact": ""}, owner) or signal
                if signal:
                    record(canonical_owner, p, signal, forced_canonical=canonical_owner)

    by_strong_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in persons:
        if p["strong_id"]:
            by_strong_id[p["strong_id"]].append(p)
    for group in by_strong_id.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                record(group[i], group[j], identifier_key or "")

    by_linkedin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in persons:
        if p["linkedin"]:
            by_linkedin[p["linkedin"]].append(p)
    for group in by_linkedin.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                record(group[i], group[j], "linkedin_url")

    for google_key in google_keys:
        by_google: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in persons:
            if google_key in p["google_ids"]:
                by_google[p["google_ids"][google_key]].append(p)
        for group in by_google.values():
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    record(group[i], group[j], google_key)

    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in persons:
        if p["normalized"]:
            by_name[p["normalized"]].append(p)
    for group in by_name.values():
        # 2-3 wikis with the same normalized name = HIGH; 4+ = ambiguous
        # common name (the cwc script flags those MEDIUM and routes to
        # the CSV; here we drop them since this API is HIGH-only).
        if len(group) < 2 or len(group) > 3:
            continue
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                record(group[i], group[j], "name_exact")

    _review_bridging_pairs(
        list(seen.values()), {p["uid"]: _known_names(p["meta"]) for p in persons}
    )
    # Stable: within one confidence the order is the order found.
    return sorted(seen.values(), key=lambda pair: _CONFIDENCE_ORDER[pair.confidence])


def _is_owner_binding(signal: str) -> bool:
    return signal.startswith("owner_")


def _known_names(meta: dict[str, Any]) -> list[str]:
    """The page's name, and the aliases that are other forms of it.

    A merge keeps the absorbed name as an alias, so "Ada S" that took in "Ada Stone"
    still says so. An alias that does not agree with the name (a handle, a former
    surname) is no form of it and is left out.
    """
    name = str(meta.get("name") or "")
    aliases = [str(a) for a in listed(meta.get("aliases"))]
    return [name, *(a for a in aliases if compare_person_names(name, a) == CONFIDENCE_HIGH)]


def _all_agree(names_a: Iterable[str], names_b: Iterable[str]) -> bool:
    others = list(names_b)
    return all(compare_person_names(a, b) == CONFIDENCE_HIGH for a in names_a for b in others)


def _contradicted(
    a: dict[str, Any],
    b: dict[str, Any],
    identifier_key: str | None,
    owner: dict[str, Any] | None,
) -> bool:
    """Whether the pages disagree on something a name alone cannot outweigh.

    The same identifier with different values (any ``google_contact*`` field, listed in
    the configuration or not), different employers, or addresses with none in common. The
    owner's address does not count: imports leave it on other people's pages.
    """
    from athenaeum.owner_settings import owner_addresses

    links = [_canonical_linkedin(str(m.get("linkedin_url") or "")) for m in (a, b)]
    if all(links) and links[0] != links[1]:
        return True
    keys = {k for k in a if str(k).startswith(_GOOGLE_CONTACT_KEY)}
    for key in keys | ({identifier_key} if identifier_key else set()):
        ids = [str(m.get(key) or "").strip() for m in (a, b)]
        if all(ids) and ids[0] != ids[1]:
            return True
    jobs = [str(m.get("current_company") or "").strip() for m in (a, b)]
    if all(jobs) and not _same_text(*jobs):
        return True
    addresses = [
        {str(v).strip().lower() for k in ("email", *_ADDRESS_KEYS) for v in listed(m.get(k))}
        - owner_addresses(owner)
        for m in (a, b)
    ]
    return all(addresses) and not addresses[0] & addresses[1]


def _rate_pair(
    signal: str,
    canonical: dict[str, Any],
    absorbed: dict[str, Any],
    owner: dict[str, Any] | None,
    identifier_key: str | None,
) -> str:
    """The confidence of a pair found by *signal*, from the two pages' frontmatter."""
    names = [str(m.get("name") or "") for m in (canonical, absorbed)]
    rating = compare_person_names(*names)
    if _is_owner_binding(signal):
        if owner and owner_signal({"name": names[1]}, owner):
            return CONFIDENCE_HIGH  # named as the owner
        if signal != "owner_google_contact" and rating == CONFIDENCE_WRONG_ID:
            # A page an owner's commit made need not be named like the owner; that
            # is no wrong id, and no proof either.
            return CONFIDENCE_REVIEW
        return rating
    if rating == CONFIDENCE_HIGH and (
        not _all_agree(_known_names(canonical), _known_names(absorbed))
        or (
            signal == "name_exact"
            and (
                any(len(_name_words(n)) < 2 for n in names)
                or _contradicted(canonical, absorbed, identifier_key, owner)
            )
        )
    ):
        return CONFIDENCE_REVIEW
    return rating


def _review_bridging_pairs(pairs: list[DuplicatePair], known: dict[str, list[str]]) -> None:
    """Lower to REVIEW the HIGH pairs that would join two names that do not agree.

    *known* maps a uid to :func:`_known_names`; a page that is gone counts by the name
    the report recorded.
    """
    neighbours: dict[str, list[tuple[list[str], DuplicatePair]]] = defaultdict(list)
    for pair in pairs:
        if pair.confidence == CONFIDENCE_HIGH and not _is_owner_binding(pair.match_signal):
            for uid, other, name in (
                (pair.canonical_uid, pair.absorbed_uid, pair.absorbed_name),
                (pair.absorbed_uid, pair.canonical_uid, pair.canonical_name),
            ):
                names = known.get(other) or ([name] if name else [])
                neighbours[uid].append((names, pair))
    bridging: list[DuplicatePair] = []
    for group in neighbours.values():
        for i, (names_a, pair_a) in enumerate(group):
            for names_b, pair_b in group[i + 1 :]:
                if not _all_agree(names_a, names_b):
                    bridging += [pair_a, pair_b]
    for pair in bridging:
        pair.confidence = CONFIDENCE_REVIEW


# --- Merge primitives (provenance-aware) ---

#: ``{absorbed_uid: {page: <file name>, fields: [...]}}``: the absorbed page's fields whose
#: values the merged page does not hold (athenaeum#4427). Names only. A field is kept
#: private by its NAME (the read gate, ``storage.routes``), which a copy under another key
#: would escape; the values stay in the absorbed page's own history.
_DIFFERING_KEY = "merged_from_differing"
_MERGE_MAP_KEYS = ("merged_from_sources", _DIFFERING_KEY)
#: Job fields that belong together: one page's title is not a title at the other's company.
_JOB_PAIRS = (
    ("current_title", "current_company"),
    ("linkedin_position_at_connect", "linkedin_company_at_connect"),
)
_ADDRESS_KEYS = {"emails", "alt_emails", "former_emails"}


class MergeRefused(ValueError):
    """The two pages cannot be merged without deciding something for a person."""


def _merge_visibility(
    out: dict[str, Any], canonical: dict[str, Any], absorbed: dict[str, Any]
) -> None:
    """Keep the narrower of the two pages' ``access``, ``audience`` and ``embedded``.

    A page with no ``access`` ranks between ``open`` and the labelled levels: readers
    treat it as the owner's only, so it never becomes ``open`` by a merge.
    """
    levels = [parse_access(canonical), parse_access(absorbed)]
    order = [ACCESS_LEVELS[0], "", *ACCESS_LEVELS[1:]]
    if canonical.get("access") != absorbed.get("access"):
        for meta, level in zip((canonical, absorbed), levels, strict=True):
            if level not in order or (not level and not is_empty(meta.get("access"))):
                raise MergeRefused("the pages' access levels cannot be compared")
    if levels[0] != levels[1]:
        level = max(levels, key=order.index)
        out.pop("access", None)
        if level:
            out["access"] = level
    roles = [parse_audience(canonical), parse_audience(absorbed)]
    public = [level == ACCESS_LEVELS[0] for level in levels]
    if not all(public) and set(roles[0]) != set(roles[1]):
        if public[0]:
            kept = roles[1]
        elif public[1]:
            kept = roles[0]
        else:
            kept = [r for r in roles[0] if r in roles[1]]
        out.pop("audience", None)
        if kept:
            out["audience"] = kept
    if absorbed.get("embedded") is False:
        out["embedded"] = False


def _opted_out(record: dict[str, Any] | None, page: dict[str, Any] | None = None) -> bool:
    from athenaeum import pii

    return pii.do_not_email_state(record, page).marked


def _record_opted_out(contact_index: Any, uid: str) -> bool:
    """Whether a contact record of *uid* carries a do-not-email mark.

    The contact-record fold carries the mark too, but it runs after the merge and may fail:
    on the surviving page every reader sees it at once.
    """
    if contact_index is None:
        return False
    for path in contact_index.records_of(uid):
        if local.probe(path).exists and _opted_out(parse_frontmatter(_read_page(path)[1])[0]):
            return True
    return False


def _same_text(a: Any, b: Any) -> bool:
    return " ".join(str(a).casefold().split()) == " ".join(str(b).casefold().split())


def _as_map(value: Any) -> dict[str, Any]:
    """*value* as a mapping; a hand-edited one of another shape is kept under a key."""
    if isinstance(value, dict):
        return dict(value)
    return {} if is_empty(value) else {"unreadable": value}


def _without_addresses(value: Any, addresses: Iterable[str]) -> tuple[Any, int]:
    """*value* without *addresses*, and how many times one was removed.

    An entry that is the address goes; in prose the address alone is replaced, so the
    rest of the sentence stays. Whole addresses only: ``an@example.com`` is
    not in ``jan@example.com``.
    """
    if isinstance(value, list | dict):
        entries = list(value.items() if isinstance(value, dict) else enumerate(value))
        kept, gone = [], 0
        for key, item in entries:
            clean, n = _without_addresses(item, addresses)
            gone += n
            if not n or not is_empty(clean):
                kept.append((key, clean))
        return (dict(kept) if isinstance(value, dict) else [v for _, v in kept]), gone
    if not isinstance(value, str):
        return value, 0
    any_of = "|".join(re.escape(a) for a in sorted(addresses, key=len, reverse=True))
    whole = rf"(?<![\w.+%-])(?:{any_of})(?![\w-]|\.\w)"
    if not any_of or not re.search(whole, value, re.IGNORECASE):
        return value, 0
    if re.fullmatch(rf"\s*(?:mailto:)?{whole}\s*", value, re.IGNORECASE):
        return None, 1
    return re.subn(whole, "[address removed]", value, flags=re.IGNORECASE)


def _carry_remaining_fields(
    out: dict[str, Any],
    canonical: dict[str, Any],
    absorbed: dict[str, Any],
    absorbed_uid: str,
    not_adopted: set[str],
    *,
    absorbed_page: str = "",
    owner_addresses: Iterable[str] = (),
    dropped: dict[str, int] | None = None,
) -> None:
    """Carry the absorbed fields the rules above have not settled (athenaeum#4427).

    A field only the absorbed page fills moves to the merged page, and two lists are
    joined. A differing value, and a field in *not_adopted* or one that speaks for the
    absorbed page only, is named under :data:`_DIFFERING_KEY`. *owner_addresses* are
    never carried; what goes is counted into *dropped* and its field named too.
    """
    settled = (
        {"uid", "name", "type", "source", "field_sources", "merged_from", *_MERGE_MAP_KEYS}
        | AUDIT_BOOKKEEPING_KEYS
        | PAGE_TIMESTAMP_KEYS
        | set(VISIBILITY_KEYS)
        | _LIST_UNION_KEYS
        | _MAX_KEYS_NUMERIC
        | _MAX_KEYS_DATE
    )
    not_adopted = not_adopted | CANONICAL_ONLY_KEYS | NEVER_ADOPTED_KEYS | FOLD_WIDENED_KEYS
    differing: set[str] = set()
    for k, v in absorbed.items():
        held = out.get(k)
        if k in settled or is_empty(v) or value_key(held) == value_key(v):
            continue
        if owner_addresses:
            v, gone = _without_addresses(v, owner_addresses)
            if gone:
                _add_counts(dropped, {k: gone})
                differing.add(str(k))
            if is_empty(v):
                continue
        # An unlisted Google field is not carried: nothing here knows whose account it is.
        if not str(k).startswith(_GOOGLE_CONTACT_KEY) and k not in not_adopted:
            if is_empty(held):
                out[k] = v
                continue
            if isinstance(held, list) and isinstance(v, list):
                out[k] = _union_list(held, v)
                continue
        differing.add(str(k))
    if isinstance(out.get("related"), list):
        # A relation between the two pages would now point at the page itself.
        both = {str(canonical.get("uid") or ""), absorbed_uid}
        out["related"] = [
            e
            for e in out["related"]
            if str(e.get("uid") if isinstance(e, dict) else e) not in both
        ]
    if differing:
        entry: dict[str, Any] = {"page": absorbed_page} if absorbed_page else {}
        entry["fields"] = sorted(differing)
        out[_DIFFERING_KEY] = {**_as_map(out.get(_DIFFERING_KEY)), absorbed_uid: entry}


def _other_job(merged: dict[str, Any], absorbed: dict[str, Any]) -> str:
    """The absorbed page's current job as a sentence, or ``""`` when *merged* has it."""
    parts = _JOB_PAIRS[0]
    if all(
        not absorbed.get(k) or _same_text(absorbed[k], merged.get(k) or "") for k in parts
    ):
        return ""
    title, company = (str(absorbed.get(k) or "").strip() for k in parts)
    job = f"{title} at {company}" if title and company else title or company
    return f"The merged page gave another current job: {job}."


def _union_list(a: Any, b: Any) -> list:
    out: list = []
    seen_keys: set = set()
    for item in listed(a) + listed(b):
        key = repr(item) if isinstance(item, (dict, list)) else item
        if key not in seen_keys:
            seen_keys.add(key)
            out.append(item)
    return out


def _coalesce(a: Any, b: Any) -> Any:
    return a if a else b


def _max_numeric(a: Any, b: Any) -> Any:
    def f(x: Any) -> float:
        try:
            return float(x)
        except (TypeError, ValueError):
            return float("-inf")

    if a is None:
        return b
    if b is None:
        return a
    return a if f(a) >= f(b) else b


def _max_date(a: Any, b: Any) -> Any:
    if not a:
        return b
    if not b:
        return a
    return a if str(a) >= str(b) else b


def _value_to_source_map(
    side_fs_entry: Any,
    side_field_value: Any,
) -> dict[str, Any]:
    """Project one side's ``field_sources.<k>`` entry to ``{repr(value): source}``.

    - Per-value list shape → walk records, key by ``repr(record["value"])``.
    - Legacy str/dict shape → applies to every value in that side's
      underlying field list (``side_field_value`` if list, else single
      value); each gets the same source.
    - Anything else → empty map.
    """
    out: dict[str, Any] = {}
    if isinstance(side_fs_entry, list):
        for entry in side_fs_entry:
            if isinstance(entry, dict) and "value" in entry and "source" in entry:
                out[repr(entry["value"])] = entry["source"]
        return out
    if side_fs_entry is None:
        return out
    # Legacy: one source for the whole field. Broadcast across the side's
    # actual list values (if any) so per-value union can absorb them.
    if isinstance(side_field_value, list):
        for v in side_field_value:
            out[repr(v)] = side_fs_entry
    elif side_field_value is not None:
        out[repr(side_field_value)] = side_fs_entry
    return out


def _build_per_value_field_sources(
    merged_list: list,
    canonical_fs_entry: Any,
    canonical_field_value: Any,
    absorbed_fs_entry: Any,
    absorbed_field_value: Any,
) -> list[dict[str, Any]]:
    """Build the per-value list shape for one list-typed field.

    Canonical-wins-per-value: for each value in the merged list (post-
    union), use canonical's source if known, else absorbed's. Values
    with no attribution on either side are omitted (no dangling stale
    entries — the field's value is still present, just unattributed).
    """
    canon_map = _value_to_source_map(canonical_fs_entry, canonical_field_value)
    absorb_map = _value_to_source_map(absorbed_fs_entry, absorbed_field_value)
    out: list[dict[str, Any]] = []
    for v in merged_list:
        key = repr(v)
        if key in canon_map:
            out.append({"value": v, "source": canon_map[key]})
        elif key in absorb_map:
            out.append({"value": v, "source": absorb_map[key]})
    return out


def _merge_field_sources(
    canonical_meta: dict[str, Any],
    absorbed_meta: dict[str, Any],
    merged_meta: dict[str, Any],
) -> dict[str, Any] | None:
    """Build the merged ``field_sources`` map.

    Rules (per athenaeum#90 + athenaeum#102):

    - For SCALAR fields: the source of the page whose value was kept;
      canonical's when both say the same. A source whose page has no such
      value carries forward.
    - For LIST fields: emit the per-value list-of-records shape (issue
      athenaeum#102 design lock §2). Canonical wins per value; absorbed-only
      values bring their own attribution. Legacy single-source entries
      on either side broadcast across that side's underlying values
      before merging.
    - Keys whose merged value is absent from the merged frontmatter are
      pruned (don't keep dangling attributions).
    """
    cfs = canonical_meta.get("field_sources") or {}
    afs = absorbed_meta.get("field_sources") or {}
    if not isinstance(cfs, dict):
        cfs = {}
    if not isinstance(afs, dict):
        afs = {}
    if not cfs and not afs:
        return None
    merged: dict[str, Any] = {}
    all_keys: set[str] = set(cfs) | set(afs)
    for k in all_keys:
        if k not in merged_meta:
            continue  # prune dangling
        merged_val = merged_meta[k]
        if isinstance(merged_val, list):
            # Per-value shape for list fields (athenaeum#102).
            per_value = _build_per_value_field_sources(
                merged_val,
                cfs.get(k),
                canonical_meta.get(k),
                afs.get(k),
                absorbed_meta.get(k),
            )
            if per_value:
                merged[k] = per_value
        else:
            # Scalar field: the source follows the value. A page that says something
            # else than the merged page is not where the merged value came from.
            for meta, sources in ((canonical_meta, cfs), (absorbed_meta, afs)):
                says = meta.get(k)
                if k in sources and (
                    is_empty(says) or value_key(says) == value_key(merged_val)
                ):
                    merged[k] = sources[k]
                    break
    return merged or None


def _merge_meta(
    canonical: dict[str, Any],
    absorbed: dict[str, Any],
    absorbed_uid: str,
    google_contact_keys: Iterable[str] = (),
    strong_identifier_keys: Iterable[str] = _DEFAULT_STRONG_IDENTIFIER_KEYS,
    owner: dict[str, Any] | None = None,
    dropped: dict[str, int] | None = None,
    record_do_not_email: bool = False,
    absorbed_page: str = "",
) -> dict[str, Any]:
    """Merge *absorbed*'s frontmatter into *canonical*'s.

    ``strong_identifier_keys`` (resolve it via
    :func:`athenaeum.merge_settings.resolve_strong_identifier_keys`; issue
    athenaeum#2472) lists the frontmatter fields coalesced as the configured
    vendor-enrichment namespace (canonical wins, absorbed-only carries
    forward) -- the current Apollo fields by default (see
    :data:`_DEFAULT_STRONG_IDENTIFIER_KEYS`), reproducing today's shipped
    behaviour exactly. An empty list coalesces none of them.

    ``owner`` (see :func:`athenaeum.owner_settings.resolve_owner`) arms the
    owner-address guard (issue athenaeum#1739): when an owner is configured and
    the canonical page is NOT the owner's, no ``emails`` entry matching an
    owner address is written. Import fragments carrying the operator's own
    mailbox otherwise propagate it onto whichever unrelated contact they
    merge with — a contamination that passes every downstream check because
    the record also carries a correct address.

    The guard filters the VALUE WRITTEN, not just absorbed's contribution, so
    a canonical page that was already contaminated does not keep the address
    merely by having held it first. Merging into the owner's own page is
    untouched: the owner keeps the owner's addresses.

    ``dropped`` is an optional accumulator; when supplied, dropped entries are
    counted into it per key (never the address value itself).

    A field the absorbed page alone fills is carried, and one whose value differs is
    named in the merged page (athenaeum#4427): see :func:`_merge_visibility` and
    :func:`_carry_remaining_fields`. Bookkeeping and timestamps are neither. The owner
    guard covers every field carried here except ``aliases`` and ``tags``.
    ``record_do_not_email`` says the absorbed person's contact record carries a
    do-not-email mark; a mark on either side marks the merged page. Raises
    :class:`MergeRefused` for ``access`` values it cannot compare.
    """
    out = dict(canonical)
    _merge_visibility(out, canonical, absorbed)
    if not _opted_out(None, canonical):
        if _opted_out(None, absorbed):
            for k in ("do_not_email", "do_not_email_reason", "do_not_email_date"):
                out.pop(k, None)
                if k in absorbed:
                    out[k] = absorbed[k]
        elif record_do_not_email:
            out["do_not_email"] = True

    # Owner-address guard (issue athenaeum#1739). Inert when no owner is
    # configured, and inert when the canonical page IS the owner — the
    # owner-signal test is the same one the athenaeum#263 auto-bind path uses, so
    # "is this the owner" has exactly one definition in this module.
    owner_addresses: set[str] = set()
    # By uid and name only: who wrote a page, or a handle in its aliases, does not make
    # it the owner's (athenaeum#4427).
    identity = {k: canonical.get(k) for k in ("uid", "name")}
    if owner and owner_signal(identity, owner) is None:
        from athenaeum.owner_settings import owner_addresses as _resolve_owner_addresses

        owner_addresses = _resolve_owner_addresses(owner)

    # List unions
    for k in _LIST_UNION_KEYS:
        merged = _union_list(canonical.get(k), absorbed.get(k))
        if k in _ADDRESS_KEYS and owner_addresses:
            kept = [
                e for e in merged if str(e).strip().lower() not in owner_addresses
            ]
            n_dropped = len(merged) - len(kept)
            if n_dropped:
                if dropped is not None:
                    dropped[k] = dropped.get(k, 0) + n_dropped
                merged = kept
                # An all-owner-address list collapses to empty; write the
                # empty list rather than leaving canonical's stale value in
                # ``out``, which would resurrect what we just refused.
                out[k] = merged
        if merged:
            out[k] = merged
    if absorbed.get("name") and absorbed["name"] != canonical.get("name"):
        out["aliases"] = _union_list(out.get("aliases"), [absorbed["name"]])

    # Google fields -- the generic ``google_contact`` join key plus any
    # operator-configured namespace variants (issue athenaeum#269). Variant field
    # names come from config, never hardcoded, so no personal contact
    # namespace literal ships in source. Default (empty extras) coalesces
    # only the base key.
    extra_google_keys = tuple(google_contact_keys)
    for k in (_GOOGLE_CONTACT_KEY, *extra_google_keys):
        merged_v = _coalesce(canonical.get(k), absorbed.get(k))
        if merged_v:
            out[k] = merged_v
    if (
        canonical.get(_GOOGLE_CONTACT_KEY)
        and absorbed.get(_GOOGLE_CONTACT_KEY)
        and canonical[_GOOGLE_CONTACT_KEY] != absorbed[_GOOGLE_CONTACT_KEY]
    ):
        for kspec in extra_google_keys:
            if absorbed.get(kspec) and not canonical.get(kspec):
                out[kspec] = absorbed[kspec]

    # Configured strong-identifier namespace (Apollo fields by default;
    # issue athenaeum#2472) + LinkedIn + social URL coalesce
    for k in set(strong_identifier_keys) | _LINKEDIN_KEYS | _SOCIAL_KEYS:
        merged_v = _coalesce(canonical.get(k), absorbed.get(k))
        if merged_v is not None:
            out[k] = merged_v
    for job in _JOB_PAIRS:
        for held, other in (job, job[::-1]):
            if (
                canonical.get(held)
                and not canonical.get(other)
                and not _same_text(canonical[held], absorbed.get(held) or "")
            ):
                out.pop(other, None)
                if other in canonical:
                    out[other] = canonical[other]

    # MAX-merge numeric/date fields
    for k in _MAX_KEYS_NUMERIC:
        merged_v = _max_numeric(canonical.get(k), absorbed.get(k))
        if merged_v is not None and merged_v != float("-inf"):
            out[k] = merged_v
    for k in _MAX_KEYS_DATE:
        merged_v = _max_date(canonical.get(k), absorbed.get(k))
        if merged_v:
            out[k] = merged_v

    # Stamp updated + audit trail
    out["updated"] = date.today().isoformat()
    # The absorbed page's own trail comes along: a repair follows it from an earlier
    # absorbed uid to the page that has it now.
    out["merged_from"] = _union_list(
        _union_list(out.get("merged_from"), absorbed.get("merged_from")), [absorbed_uid]
    )
    for k in _MERGE_MAP_KEYS:
        if not is_empty(absorbed.get(k)):
            out[k] = {**_as_map(absorbed[k]), **_as_map(out.get(k))}

    # Wiki-level source: canonical wins; absorbed source archived.
    absorbed_source = absorbed.get("source")
    if absorbed_source is not None:
        mfs = _as_map(out.get("merged_from_sources"))
        mfs[absorbed_uid] = absorbed_source
        out["merged_from_sources"] = mfs

    not_adopted = {k for job in _JOB_PAIRS for k in job}
    not_adopted |= set(_DEFAULT_STRONG_IDENTIFIER_KEYS) - set(strong_identifier_keys)
    _carry_remaining_fields(
        out,
        canonical,
        absorbed,
        absorbed_uid,
        not_adopted,
        absorbed_page=absorbed_page,
        owner_addresses=owner_addresses,
        dropped=dropped,
    )

    # Per-claim field_sources merge
    new_fs = _merge_field_sources(canonical, absorbed, out)
    if new_fs is not None:
        out["field_sources"] = new_fs
    elif "field_sources" in out:
        del out["field_sources"]

    return out


#: Fenced blocks, where ``[^1]`` is text. Only a closed one: anything less sure is prose.
_FENCE = re.compile(
    r"^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[`~]*[ \t]*$", re.MULTILINE | re.DOTALL
)
#: What may be inline code, or text between two stray backticks.
_BACKTICKS = re.compile(r"`+[^`\n]+`+")
_FOOTNOTE_LABEL = re.compile(r"\[\^([^\]\s]+)\]")


def _own_footnotes(body: str, uid: str, taken: Iterable[str] = ()) -> str:
    """*body* with its footnote labels made its own by *uid* (``[^1]`` -> ``[^<uid>-1]``).

    Two pages both use ``[^1]``, and on one page the first definition wins, so every
    claim of the second page would cite the first page's source. The new labels follow
    from *uid* alone: merging the same body again gives the same text.

    Where *body* defines one label more than once, as a page merged earlier does, each
    reference belongs to the next definition below it, else to the last. A label with no
    definition is renamed too, or it could find a wrong one.

    Between backticks a label is renamed when *body* defines it or it is in *taken*, the
    labels the other page defines: it may be a reference beside a stray backtick, and in
    code a renamed label misleads nobody. Any other, such as ``[^a-z]``, is code.
    """
    fences = [m.span() for m in _FENCE.finditer(body)]
    ticks = [m.span() for m in _BACKTICKS.finditer(body)]
    real = {*parse_footnote_definitions(body), *taken}
    found = [
        m
        for m in _FOOTNOTE_LABEL.finditer(body)
        if not any(start <= m.start() < end for start, end in fences)
        and (m[1] in real or not any(start <= m.start() < end for start, end in ticks))
    ]
    defined: dict[str, list[int]] = defaultdict(list)
    for m in found:
        # As footnote_markers.FOOTNOTE_DEF_RE: a definition starts its line.
        if body[: m.start()].endswith("\n") or m.start() == 0:
            if body.startswith(":", m.end()):
                defined[m[1]].append(m.start())
    out: list[str] = []
    last = 0
    for m in found:
        label = m[1]
        places = defined.get(label, [])
        number = next(
            (n for n, place in enumerate(places) if place >= m.start()), len(places) - 1
        )
        suffix = f"-{number + 1}" if number > 0 else ""
        out += [body[last : m.start(1)], f"{uid}-{label}{suffix}"]
        last = m.end(1)
    return "".join(out) + body[last:]


def _merge_body(canonical_body: str, absorbed_body: str, absorbed_uid: str) -> str:
    absorbed_stripped = (absorbed_body or "").strip()
    if not absorbed_stripped:
        return canonical_body
    canonical_stripped = (canonical_body or "").strip()
    if not canonical_stripped:
        return absorbed_body
    if absorbed_stripped in canonical_stripped:
        return canonical_body
    taken = parse_footnote_definitions(canonical_stripped)
    absorbed_stripped = _own_footnotes(absorbed_stripped, absorbed_uid, taken)
    if absorbed_stripped in canonical_stripped:
        return canonical_body  # an interrupted run already appended it
    return (
        canonical_body.rstrip()
        + "\n\n"
        + f"## Merged from {absorbed_uid}\n\n"
        + absorbed_stripped
        + "\n"
    )


def _relink(text: str, old: tuple[str, str], new: tuple[str, str]) -> str:
    """*text* with links to the page *old*, a ``(uid, file stem)``, pointing at *new*."""
    for was, now in zip(old, new, strict=True):
        if was:
            pattern = rf"(\[\[){re.escape(was)}(?=[\]|#])"
            text = re.sub(pattern, r"\g<1>" + now.replace("\\", r"\\"), text)
    if old[1]:
        pattern = rf"(\]\(){re.escape(old[1])}(?=\.md[)#])"
        text = re.sub(pattern, r"\g<1>" + new[1].replace("\\", r"\\"), text)
    return text


def _recheck_pairs(
    pairs: list[DuplicatePair],
    wiki_path: Path | None,
    owner: dict[str, Any] | None,
    identifier_key: str | None,
) -> list[DuplicatePair]:
    """Copies of *pairs* as the finder would rate them on the pages as they are.

    A report can predate the name check, or name one page in two pairs whose other
    names do not agree (:func:`_review_bridging_pairs`). The rating is only lowered.
    """
    checked: list[DuplicatePair] = []
    known: dict[str, list[str]] = {}
    for pair in pairs:
        metas: list[dict[str, Any]] = []
        for uid, recorded in (
            (pair.canonical_uid, pair.canonical_path),
            (pair.absorbed_uid, pair.absorbed_path),
        ):
            path = Path(recorded)
            if not path.is_absolute() and wiki_path is not None:
                path = wiki_path / path
            try:
                if local.probe(path).exists:
                    meta = parse_frontmatter(_read_page(path)[1])[0] or {}
                    metas.append(meta)
                    known[uid] = _known_names(meta)
            except (local.LocalRefusal, AccessDenied, BackendKeyError):
                raise
            except (OSError, UnicodeDecodeError):
                pass  # the merge itself reports this pair
        pair = replace(pair)
        if len(metas) == 2 and pair.confidence.strip().upper() == CONFIDENCE_HIGH:
            pair.confidence = _rate_pair(
                pair.match_signal, metas[0], metas[1], owner, identifier_key
            )
        checked.append(pair)
    _review_bridging_pairs(checked, known)
    return checked


def _still_a_pair(
    pair: DuplicatePair,
    canonical: dict[str, Any],
    absorbed: dict[str, Any],
    owner: dict[str, Any] | None,
) -> bool:
    """Whether the two pages are still the ones reported, and still share what paired them."""
    uids = (str(canonical.get("uid") or ""), str(absorbed.get("uid") or ""))
    if uids != (pair.canonical_uid, pair.absorbed_uid) or uids[0] == uids[1]:
        return False
    signal = pair.match_signal
    if _is_owner_binding(signal):
        return not owner or (
            uids[0] == str(owner.get("uid") or "") and owner_signal(absorbed, owner) is not None
        )
    if signal == "name_exact":
        shared = [_normalize_name(str(m.get("name") or "")) for m in (canonical, absorbed)]
    elif signal == "linkedin_url":
        shared = [_canonical_linkedin(str(m.get(signal) or "")) for m in (canonical, absorbed)]
    else:
        shared = [str(m.get(signal) or "").strip() for m in (canonical, absorbed)]
    return bool(shared[0]) and shared[0] == shared[1]


def _held_back(
    pair: DuplicatePair,
    canonical: dict[str, Any],
    absorbed: dict[str, Any],
    owner: dict[str, Any] | None,
    identifier_key: str | None,
) -> str | None:
    """Why an apply must leave *pair* alone (a ``SKIP_*`` outcome), or ``None``.

    The report's confidence and the pages as they are must both allow the merge.
    """
    if is_tombstone(canonical) or is_tombstone(absorbed):
        return "SKIP_TOMBSTONE"
    if not _still_a_pair(pair, canonical, absorbed, owner):
        return "SKIP_STALE"
    reported = pair.confidence.strip().upper()
    present = _rate_pair(pair.match_signal, canonical, absorbed, owner, identifier_key)
    if CONFIDENCE_WRONG_ID in (reported, present):
        return "SKIP_WRONG_ID"
    if (reported != CONFIDENCE_HIGH or present != CONFIDENCE_HIGH) and pair.approved is not True:
        return "SKIP_REVIEW"
    return None


def _add_counts(into: dict[str, int] | None, counts: dict[str, int]) -> None:
    if into is not None:
        for key, count in counts.items():
            into[key] = into.get(key, 0) + count


def _name_origins(
    meta: dict[str, Any], absorbed_uid: str, carried: dict[str, tuple[str, str]]
) -> None:
    """Name each differing field beside the page that had it before the run.

    In a chain the absorbed page can hold a value an earlier merge of the same run gave
    it, which its committed file does not have.
    """
    entries = _as_map(meta.get(_DIFFERING_KEY))
    fields = (entries.get(absorbed_uid) or {}).get("fields") or []
    moved = [k for k in fields if k in carried]
    if not moved:
        return
    own = [k for k in fields if k not in carried]
    if own:
        entries[absorbed_uid] = {**entries[absorbed_uid], "fields": own}
    else:
        del entries[absorbed_uid]
    for k in moved:
        uid, page = carried[k]
        had = _as_map(entries.get(uid)).get("fields") or []
        entries[uid] = {"page": page, "fields": sorted({*had, k})}
    meta[_DIFFERING_KEY] = entries


def _perform_merge(
    canonical_path: Path,
    absorbed_path: Path,
    dry_run: bool,
    google_contact_keys: Iterable[str] = (),
    strong_identifier_keys: Iterable[str] = _DEFAULT_STRONG_IDENTIFIER_KEYS,
    owner: dict[str, Any] | None = None,
    dropped: dict[str, int] | None = None,
    store: storage.StorageFacade | None = None,
    *,
    location: str | None = None,
    pair: DuplicatePair | None = None,
    not_kept: dict[str, int] | None = None,
    record_do_not_email: bool = False,
    origins: dict[str, dict[str, tuple[str, str]]] | None = None,
    run: _MergeRun | None = None,
    link_index: EntityIndex | None = None,
) -> str:
    """Merge one pair; the outcome is a string naming what happened.

    *origins* is shared by the merges of one run: ``{uid: {field: (uid, page)}}``, the page
    whose file on disk before the run had a value a merge has since carried to *uid*.
    *run* is shared likewise; without it the pair is a run of its own. *link_index* is
    what :func:`~athenaeum.store_links.link_index_for` built for the run.
    """
    run = run or _MergeRun(dry_run=dry_run)
    wiki_path = None if store is None else store.directory("wiki", location=location)
    canonical_pages = dir_view(canonical_path.parent).pages
    absorbed_pages = dir_view(absorbed_path.parent).pages
    # The canonical as it stood before this call wrote anything, and the version of what
    # this call last wrote to it (``None`` until a write landed).
    canonical_version, canonical_raw = run.read_raw(canonical_path)
    written: str | None = None
    merged_outcome = ""

    def record_origins() -> None:
        if origins is not None:
            here = (absorbed_uid, absorbed_path.name)
            origins.setdefault(canonical_uid, {}).update(
                {k: carried.get(k, here) for k in ameta if is_empty(cmeta.get(k)) and k in new_meta}
            )

    def take_back() -> None:
        # Nothing of this merge may stay behind when the absorbed page is not removed.
        if written is not None:
            # Held (athenaeum#4002): it then keeps the text of both pages, so none is lost.
            with contextlib.suppress(ConflictError, storage.HeldPublicWrite):
                canonical_pages.put(canonical_path.name, canonical_raw, expect=written)

    for _attempt in range(_REWRITE_ATTEMPTS):
        try:
            absorbed_version, absorbed_text = run.read(absorbed_path)
        except FileNotFoundError:
            if written is not None:
                return merged_outcome  # another writer removed it: the merge is complete
            raise
        canonical_text = _decode(canonical_raw)
        cmeta, cbody = parse_frontmatter(canonical_text)
        ameta, abody = parse_frontmatter(absorbed_text)
        if not cmeta or not ameta:
            return f"SKIP_PARSE:{canonical_path.name}|{absorbed_path.name}"
        canonical_uid = str(cmeta.get("uid") or "")
        absorbed_uid = str(ameta.get("uid") or "")
        if not canonical_uid or not absorbed_uid:
            return f"SKIP_NO_UID:{absorbed_path.name}"
        if pair is not None:
            # Checked on the pages as they are now, so a report written before
            # athenaeum#4427, or edited since, cannot merge two unrelated people.
            held_back = _held_back(
                pair, cmeta, ameta, owner, next(iter(strong_identifier_keys), None)
            )
            if held_back is not None:
                take_back()
                return f"{held_back}:{absorbed_uid}->{canonical_uid}"

        # Counts of this plan only: a plan that is re-made after a conflict adds none.
        plan_dropped: dict[str, int] = {}
        try:
            new_meta = _merge_meta(
                cmeta,
                ameta,
                absorbed_uid,
                google_contact_keys=google_contact_keys,
                strong_identifier_keys=strong_identifier_keys,
                owner=owner,
                dropped=plan_dropped,
                record_do_not_email=record_do_not_email,
                absorbed_page=absorbed_path.name,
            )
        except MergeRefused:
            take_back()
            raise
        # The survivor's own links to the absorbed page would name no page.
        old, new = (absorbed_uid, absorbed_path.stem), (canonical_uid, canonical_path.stem)
        new_body = _merge_body(_relink(cbody, old, new), _relink(abody, old, new), absorbed_uid)
        other_job = _other_job(new_meta, ameta)
        if other_job and other_job not in new_body.split(f"## Merged from {absorbed_uid}")[-1]:
            heading = f"## Merged from {absorbed_uid}"
            if heading not in new_body:
                new_body = f"{new_body.rstrip()}\n\n{heading}"
            new_body = f"{new_body.rstrip()}\n\n{other_job}\n"
        differing = (new_meta.get(_DIFFERING_KEY) or {}).get(absorbed_uid) or {}
        plan_not_kept = dict.fromkeys(differing.get("fields") or [], 1)
        carried = {} if origins is None else origins.get(absorbed_uid, {})
        _name_origins(new_meta, absorbed_uid, carried)
        new_text = render_frontmatter(new_meta) + "\n" + new_body

        if dry_run:
            _add_counts(dropped, plan_dropped)
            _add_counts(not_kept, plan_not_kept)
            record_origins()
            run.plan(canonical_path, new_text)
            run.plan(absorbed_path, None)
            return f"WOULD_MERGE:{absorbed_uid}->{canonical_uid}"

        if store is not None:
            # Both pages are about one person, so what was cleared on one stays cleared.
            # Before the check below, which asks what is cleared.
            storage.carry_clears(store, [absorbed_uid], canonical_uid, location=location)
        if (
            store is not None
            and wiki_path is not None
            and not admit_page_write(
                store,
                canonical_path,
                new_text,
                index=link_index,
                source="dedupe-merge",
                location=location,
                text_from=[render_frontmatter(ameta) + "\n" + abody],
            )
        ):
            _add_counts(dropped, plan_dropped)
            return f"REFUSED_STORE_LINK:{absorbed_uid}->{canonical_uid}"
        merged_outcome = f"MERGED:{absorbed_uid}->{canonical_uid}"
        try:
            written = canonical_pages.put(
                canonical_path.name,
                new_text.encode("utf-8"),
                expect=canonical_version if written is None else written,
            )
        except ConflictError:
            # The canonical changed under the merge: plan again from what is there now.
            canonical_version, canonical_raw = _read_page_raw(canonical_path)
            written = None
            continue
        try:
            absorbed_pages.delete(absorbed_path.name, expect=absorbed_version)
        except ConflictError:
            # The absorbed page changed after it was read: plan again from the canonical
            # as it stood BEFORE this call wrote (never from the merged text, which would
            # carry the old absorbed body a second time) and the absorbed page as it is.
            continue
        if store is not None:
            storage.carry_put_back(store, [absorbed_uid], canonical_uid, new_text)
        _add_counts(dropped, plan_dropped)
        _add_counts(not_kept, plan_not_kept)
        record_origins()
        return merged_outcome
    take_back()
    raise ConflictError(
        f"{canonical_path.name} or {absorbed_path.name} kept changing under the merge"
    )


@dataclass(frozen=True)
class _Repoint:
    """The links to one absorbed page, to be pointed at the page that took it in."""

    folder: Path
    absorbed_uid: str
    absorbed_stem: str
    canonical_uid: str
    canonical_stem: str
    #: Resolved, like :attr:`folder`. This page keeps the uid: it is its audit trail.
    canonical_path: Path

    def apply(self, text: str) -> str:
        """*text* with the absorbed page's links, file name and uid replaced."""
        uid, stem = self.absorbed_uid, self.absorbed_stem
        if uid not in text and not (stem and stem in text):
            return text
        text = _relink(text, (uid, stem), (self.canonical_uid, self.canonical_stem))
        if stem.startswith(f"{uid}-"):
            pattern = re.escape(stem) + r"(?![\w-])"
            text = re.sub(pattern, lambda _: self.canonical_stem, text)
        return text.replace(uid, self.canonical_uid)


class _MergeRun:
    """The pages of one merge run, and the links it still has to repoint.

    Sweeping the wiki after every merge reads every page once per pair. The run records
    each merge instead and :meth:`sweep` gives a page all of them in one read, in merge
    order: in a chain (B into A, A into C) a link to B goes to A and from there to C.
    A page that is itself merged is brought up to date just before (:meth:`settle`): the
    audit trail the merge gives it names absorbed uids and must stay as it is.

    A dry run writes nothing. It remembers the pages it would have written or deleted, so
    its later pairs and its links come out as in the real run.
    """

    def __init__(self, *, dry_run: bool) -> None:
        self.dry_run = dry_run
        self._repoints: list[_Repoint] = []
        # How many of the repoints a page already has, by resolved path.
        self._settled: dict[Path, int] = {}
        # What a dry run would have left at a resolved path; ``None`` for a deleted page.
        self._planned: dict[Path, str | None] = {}

    def plan(self, path: Path, text: str | None) -> None:
        self._planned[local.probe(path).resolved] = text

    def has_page(self, path: Path) -> bool:
        found = local.probe(path)
        return found.exists and self._planned.get(found.resolved, "") is not None

    def read_raw(self, path: Path) -> tuple[str, bytes]:
        """As :func:`_read_page_raw`, seeing what a dry run would have written."""
        if self._planned:
            key = local.probe(path).resolved
            if key in self._planned:
                text = self._planned[key]
                if text is None:
                    raise FileNotFoundError(f"{path.name} was merged into another page")
                return "", text.encode("utf-8")
        return _read_page_raw(path)

    def read(self, path: Path) -> tuple[str, str]:
        version, raw = self.read_raw(path)
        return version, _decode(raw)

    def merged(
        self,
        absorbed_uid: str,
        absorbed_stem: str,
        canonical_uid: str,
        canonical_path: Path,
        folder: Path,
    ) -> None:
        """Record that the links in *folder* to the absorbed page have a new target."""
        self._repoints.append(
            _Repoint(
                folder=local.probe(folder).resolved,
                absorbed_uid=absorbed_uid,
                absorbed_stem=absorbed_stem,
                canonical_uid=canonical_uid,
                canonical_stem=canonical_path.stem,
                canonical_path=local.probe(canonical_path).resolved,
            )
        )

    def settle(self, path: Path) -> int:
        """Repoint the links of the page at *path* now, before it is merged."""
        if path.name.startswith("_") or path.suffix != ".md":
            return 0  # the sweep leaves it alone too
        changed = self._repoint(path, local.probe(path.parent).resolved)
        self._settled[local.probe(path).resolved] = len(self._repoints)
        return changed

    def sweep(self, view: storage.DirView, errors: list[str] | None = None) -> int:
        """Repoint the links of every page of *view*; the number of rewrites.

        A page that cannot be rewritten is named in *errors* and the sweep goes on;
        without *errors* it raises.
        """
        count = 0
        folder = local.probe(view.root).resolved
        for found in view.files.list(recursive=False, pattern="*.md"):
            name = found.key.name
            if name.startswith("_"):
                continue
            try:
                count += self._repoint(view.root / name, folder)
            except (local.LocalRefusal, AccessDenied, BackendKeyError):
                raise
            except (OSError, ConflictError) as exc:
                if errors is None:
                    raise
                errors.append(f"links in {name} not rewritten: {exc}")
        return count

    def sweep_all(self, errors: list[str]) -> int:
        """:meth:`sweep` once over each folder a merge of this run was in."""
        folders = dict.fromkeys(step.folder for step in self._repoints)
        return sum(self.sweep(dir_view(folder), errors) for folder in folders)

    def _repoint(self, path: Path, folder: Path) -> int:
        """Give the page at *path* the repoints it has not had; how many changed it."""
        here = local.probe(path).resolved
        due = [
            step
            for step in self._repoints[self._settled.get(here, 0) :]
            if step.folder == folder and step.canonical_path != here
        ]
        if not due:
            return 0
        try:
            version, text = self.read(path)
        except (local.LocalRefusal, AccessDenied, BackendKeyError):
            # The sweep rewrites what it reads: a refusal is not "skip this page".
            raise
        except (OSError, UnicodeDecodeError):
            return 0
        for _attempt in range(_REWRITE_ATTEMPTS):
            new_text, changed = text, 0
            for step in due:
                after = step.apply(new_text)
                changed += after != new_text
                new_text = after
            if new_text == text:
                return 0
            if self.dry_run:
                self.plan(path, new_text)
                return changed
            try:
                dir_view(path.parent).pages.put(
                    path.name, new_text.encode("utf-8"), expect=version
                )
            except ConflictError:
                # Changed under the sweep: re-apply the substitution to what is there now.
                try:
                    version, text = self.read(path)
                except FileNotFoundError:
                    return 0
                continue
            return changed
        raise ConflictError(f"{path.name} kept changing under the reference rewrite")


def rewrite_references(
    absorbed_uid: str,
    canonical_uid: str,
    canonical_path: Path,
    wiki_view: storage.DirView,
    *,
    dry_run: bool = False,
    absorbed_stem: str = "",
) -> int:
    """Repoint cross-references to ``absorbed_uid`` at ``canonical_uid``.

    Walks every ``*.md`` in the directory *wiki_view* is over and substitutes any occurrence of
    ``absorbed_uid`` with ``canonical_uid`` (flat string replace — catches
    ``[[uid]]`` body links, frontmatter list entries, and prose mentions
    alike). *absorbed_stem*, the absorbed page's file name without ``.md``, is replaced
    by the canonical page's first: a link by file name (``[[<uid>-<slug>]]``) would
    otherwise keep the old slug and name no page. A stem without the uid is replaced as
    a link target only (``[[<slug>]]``, ``(<slug>.md)``), never in prose. Idempotent:
    when no sibling still points at the absorbed page, returns 0.

    Skips:

    - The canonical wiki itself (preserves the ``merged_from`` audit
      trail and any ``## Merged from <absorbed_uid>`` body header).
    - Files whose name starts with ``_`` (archives, indexes).

    Ports the cwc-side ``merge_duplicate_persons.py::rewrite_references``
    behavior (issue athenaeum#103). Returns the count of files rewritten; with
    ``dry_run=True``, returns the count that *would* be rewritten.

    This reads the whole directory for one absorbed page. :func:`merge_duplicate_persons`
    does the same rewrite for all its pairs in one pass (athenaeum#4441).

    Each rewrite is conditional on the version read; a file another writer changes is
    read again and the substitution re-applied, up to five times, then
    :class:`~athenaeum.storage.ConflictError`.
    """
    run = _MergeRun(dry_run=dry_run)
    run.merged(absorbed_uid, absorbed_stem, canonical_uid, canonical_path, wiki_view.root)
    return run.sweep(wiki_view)


def _merged_uids(path: Path, run: _MergeRun) -> tuple[str, set[str]] | None:
    """``(uid, uids merged into it)`` of the page at *path*; ``None`` when unreadable."""
    try:
        meta = parse_frontmatter(run.read(path)[1])[0] or {}
    except (local.LocalRefusal, AccessDenied, BackendKeyError):
        raise
    except (OSError, UnicodeDecodeError):
        return None
    return str(meta.get("uid") or ""), {str(u) for u in listed(meta.get("merged_from"))}


def _survivors(wiki_view: storage.DirView, run: _MergeRun) -> dict[str, tuple[str, Path]]:
    """Every merged uid of the wiki, with the uid and path of the page that holds it now."""
    out: dict[str, tuple[str, Path]] = {}
    if not local.probe(wiki_view.root).is_dir:
        return out
    for found in wiki_view.files.list(recursive=False, pattern="*.md"):
        path = wiki_view.root / found.key.name
        holder = None if path.name.startswith("_") else _merged_uids(path, run)
        if holder is not None and holder[0]:
            for uid in holder[1]:
                out.setdefault(uid, (holder[0], path))
    return out


def merge_duplicate_persons(
    pairs: Iterable[DuplicatePair],
    apply: bool = False,
    store: storage.StorageFacade | None = None,
    google_contact_keys: Iterable[str] = (),
    strong_identifier_keys: Iterable[str] = _DEFAULT_STRONG_IDENTIFIER_KEYS,
    owner: dict[str, Any] | None = None,
    contacts_root: Path | None = None,
    *,
    location: str | None = None,
) -> MergeReport:
    """Merge a list of duplicate pairs.

    Idempotent: pairs whose absorbed file is already gone are counted
    under ``already_merged``; when the canonical page records the merge, the contact
    record and the links to the absorbed page are finished if an earlier run was
    stopped before them. Defaults to dry-run; pass ``apply=True`` to write changes.

    The links are repointed in one pass over the wiki after the last merge
    (athenaeum#4441), so a stopped run can leave links to pages it already merged; apply
    the same report again to finish them. A dry run counts pairs and links as if the
    merges before them had been written.

    A pair whose pages keep changing under the merge (``ConflictError`` after five
    re-plans) lands in ``report.errors`` and the run goes on; so does a page whose links
    cannot be rewritten. A storage refusal propagates.

    A pair is merged only when both files still hold the reported pages and still share
    what paired them (else ``report.stale``), and when its report confidence and its
    rating on the pages as they are, are both HIGH, or a person set ``approved`` on a pair to review
    (athenaeum#4427). The others are listed in ``report.needs_review`` and
    ``report.possible_wrong_ids``; a possible wrong id is never merged, approved or not.

    *store*'s wiki is used only to resolve relative paths recorded on
    :class:`DuplicatePair` — absolute paths bypass it.

    ``google_contact_keys`` lists extra operator-configured Google-contact
    namespace field-names to coalesce alongside the generic ``google_contact``
    key (issue athenaeum#269); resolve it via
    :func:`athenaeum.merge_settings.resolve_google_contact_keys`. Empty (the default)
    merges on the generic key only.

    ``strong_identifier_keys`` (issue athenaeum#2472; resolve it via
    :func:`athenaeum.merge_settings.resolve_strong_identifier_keys`) lists the
    person-dedupe vendor-enrichment namespace fields coalesced on merge --
    the current Apollo fields by default (see
    :data:`_DEFAULT_STRONG_IDENTIFIER_KEYS`), reproducing today's shipped
    behaviour exactly. An empty list coalesces none of them, with no error.

    ``owner`` (resolve it via :func:`athenaeum.owner_settings.resolve_owner`) arms the
    owner-address guard (issue athenaeum#1739): an ``emails`` entry matching one of
    the owner's own addresses is never written onto a page that is not the
    owner's. Counts land on ``MergeReport.owner_addresses_dropped``, keyed by
    frontmatter key. ``None`` (the default) leaves merge behaviour exactly as
    it was.

    ``contacts_root`` (issue athenaeum#2184; resolve it via
    :func:`athenaeum.pii.contacts_surface_root`) folds each absorbed uid's
    excluded contact record onto the canonical uid's record and retires it,
    in the same run — see :mod:`athenaeum.contact_record_fold`. ``None`` (the
    default) leaves the contacts surface untouched. An applied fold needs *store*: the
    attribution seam the fold runs reads through it, and a store-less apply with
    ``contacts_root`` raises :class:`TypeError` before any write (athenaeum#3919).
    """
    if apply and store is None and contacts_root is not None:
        # athenaeum#3919: the contact-record fold runs the attribution seam, which reads
        # through a store; a merge with no store has none to give it. Refused before
        # any write.
        raise TypeError(
            "merge_duplicate_persons(apply=True, contacts_root=...) needs store=: "
            "the contact-record fold reads through the store the merge runs on"
        )
    wiki_path = None if store is None else store.directory("wiki", location=location)
    gc_keys = tuple(google_contact_keys)
    si_keys = tuple(strong_identifier_keys)
    report = MergeReport(dry_run=not apply)
    contact_index = None
    if contacts_root is not None and local.probe(Path(contacts_root)).is_dir:
        from athenaeum.pii import TolerantRecordIndex

        contact_index = TolerantRecordIndex(Path(contacts_root))

    # Issue athenaeum#2210 (Seer PR review): this is the real entry point
    # `dedupe persons --apply` uses to fold contact records, and it was
    # calling `fold_absorbed_contact_records` directly rather than through
    # `contact_record_fold.fold_contact_records_after_merge`, so the
    # attribution seam never ran here at all. Built once, reusing the
    # `contact_index` already constructed above and this function's own
    # pre-resolved `owner` — neither of which `build_attribution_context`'s
    # usual `config`-driven path would know to reuse (this function carries
    # no `config` dict to re-derive them from). Never built when NOT
    # applying: calling the seam at all appends a log row as its own side
    # effect, and a dry run must write nothing.
    attribution_context = None
    if apply and contact_index is not None and contacts_root is not None:
        from athenaeum import pii_attribution
        from athenaeum.storage import content_reader_for, load_entity_index

        entity_index = (
            load_entity_index(
                store,
                reader=content_reader_for(wiki_path.parent),
                location=location,
            )
            if wiki_path is not None
            else None
        )
        # athenaeum#3919: the attribution context reads through the store the merge
        # runs on; a store-less merge has no store to hand it (refused above).
        assert store is not None
        attribution_context = pii_attribution.build_attribution_context(
            store,
            None,
            excluded_index=contact_index,
            entity_index=entity_index,
            contacts_root=Path(contacts_root),
            owner=owner,
        )

    pair_list = list(pairs)
    link_index = None
    if wiki_path is not None and store is not None:
        # athenaeum#2619: refuse BEFORE any write if any pair spans two surfaces.
        guard_locator = locator_for(store, location=location)
        if guard_locator.surfaces:
            for pair in pair_list:
                assert_same_surface(
                    guard_locator,
                    [
                        p if p.is_absolute() else wiki_path / p
                        for p in (Path(pair.canonical_path), Path(pair.absorbed_path))
                    ],
                )
            if apply:
                # Once for the run: the guard would read the whole wiki for every pair.
                survivors_at = [wiki_path / pair.canonical_path for pair in pair_list]
                link_index = link_index_for(
                    store, guard_locator, survivors_at, location=location
                )

    pair_list = _recheck_pairs(pair_list, wiki_path, owner, next(iter(si_keys), None))

    run = _MergeRun(dry_run=not apply)

    def finish(pair: DuplicatePair, cpath: Path, apath: Path) -> None:
        """What follows the page merge: the contact record, then links to the old page."""
        if contact_index is not None and contacts_root is not None:
            from athenaeum.contact_record_fold import fold_absorbed_contact_records

            fold = fold_absorbed_contact_records(
                Path(contacts_root),
                [(pair.absorbed_uid, pair.canonical_uid)],
                index=contact_index,
                dry_run=not apply,
                attribution_context=attribution_context,
            )
            report.contact_records_folded += fold.records_folded
            report.contact_values_added += fold.values_added_total
            report.errors.extend(f"{pair.absorbed_uid}: {e}" for e in fold.errors)
        # The directory the canonical lives in is the wiki dir to sweep (matches the
        # existing absolute-path-first contract on DuplicatePair).
        sweep_dir = cpath.parent if local.probe(cpath.parent).exists else wiki_path
        if sweep_dir is not None:
            run.merged(pair.absorbed_uid, apath.stem, pair.canonical_uid, cpath, sweep_dir)

    def recorded(pair: DuplicatePair, cpath: Path) -> bool:
        """Whether the canonical page says it took in the absorbed one."""
        holder = _merged_uids(cpath, run) if run.has_page(cpath) else None
        return (
            holder is not None
            and holder[0] == pair.canonical_uid
            and pair.absorbed_uid in holder[1]
        )

    gone: list[tuple[DuplicatePair, Path]] = []
    survivors: dict[str, tuple[str, Path]] | None = None
    origins: dict[str, dict[str, tuple[str, str]]] = {}
    try:
        for pair in pair_list:
            cpath = Path(pair.canonical_path)
            apath = Path(pair.absorbed_path)
            if not cpath.is_absolute() and wiki_path is not None:
                cpath = wiki_path / cpath
            if not apath.is_absolute() and wiki_path is not None:
                apath = wiki_path / apath
            if not run.has_page(apath):
                # A run can stop between the page merge and what follows it. Both steps find
                # nothing to do when they were done. In the report's order, because a later
                # pair can merge the page that took this one in, and the links follow it.
                if recorded(pair, cpath):
                    report.already_merged += 1
                    finish(pair, cpath, apath)
                    continue
                # The page that took it in was itself merged, in this report or since.
                if survivors is None:
                    wiki_dir = cpath.parent if wiki_path is None else wiki_path
                    survivors = _survivors(dir_view(wiki_dir), run)
                if pair.absorbed_uid in survivors:
                    uid, path = survivors[pair.absorbed_uid]
                    report.already_merged += 1
                    finish(replace(pair, canonical_uid=uid), path, apath)
                else:
                    gone.append((pair, cpath))
                continue
            if not run.has_page(cpath):
                report.missing_canonical += 1
                continue
            pair_dropped: dict[str, int] = {}
            pair_not_kept: dict[str, int] = {}
            # Issue athenaeum#2621: never merge into or out of a page on a read-only mount.
            _ro_root = wiki_path.parent if wiki_path is not None else cpath.parent.parent
            _ro_refusal = refuse_read_only_write(
                cpath, _ro_root, op="person merge"
            ) or refuse_read_only_write(apath, _ro_root, op="person merge")
            if _ro_refusal is not None:
                report.errors.append(f"{pair.absorbed_uid}: {_ro_refusal}")
                continue
            if contact_index is not None:
                from athenaeum.contact_record_fold import records_no_fold_can_read

                if unread := records_no_fold_can_read(contact_index, [pair.absorbed_uid]):
                    report.errors.append(
                        f"{pair.absorbed_uid}: not merged, {len(unread)} contact record(s) that "
                        "may be theirs cannot be read (the log names them)"
                    )
                    continue
            try:
                for path in (cpath, apath):
                    report.references_rewritten += run.settle(path)
                rule = (
                    label_rule(None, cpath.parent.parent)
                    if store is None
                    else label_rule(storage.root_config(store))
                )
                if labels_differ([cpath, apath], rule):  # athenaeum#4490
                    report.errors.append(
                        f"{pair.absorbed_uid}: the two pages have different labels "
                        "(privacy.labels), so they are not merged"
                    )
                    continue
                if apply and store is not None and (why := follow_fold(store, [apath], cpath)):
                    report.errors.append(f"{pair.absorbed_uid}: {why}")  # athenaeum#4361
                    continue
                shown = [(p.name, _read_page_raw(p)[1]) for p in (cpath, apath)]
                with storage.shown_openly(*shown):
                    outcome = _perform_merge(
                        cpath,
                        apath,
                        dry_run=not apply,
                        google_contact_keys=gc_keys,
                        strong_identifier_keys=si_keys,
                        owner=owner,
                        dropped=pair_dropped,
                        store=store,
                        location=location,
                        pair=pair,
                        not_kept=pair_not_kept,
                        origins=origins,
                        run=run,
                        link_index=link_index,
                        record_do_not_email=_record_opted_out(contact_index, pair.absorbed_uid),
                    )
            except (local.LocalRefusal, AccessDenied, BackendKeyError):
                raise
            except (
                OSError,
                UnicodeDecodeError,
                ConflictError,
                MergeRefused,
                storage.HeldPublicWrite,
            ) as exc:
                # A pair whose pages keep changing is reported and left for the next run.
                report.errors.append(f"{pair.absorbed_uid}: {exc}")
                continue
            if outcome.startswith("REFUSED_STORE_LINK"):
                report.errors.append(
                    f"{pair.absorbed_uid}: refused, the merged page would link to a more private "
                    "store or has a value nobody cleared (the log says which)"
                )
            elif outcome.startswith("SKIP_TOMBSTONE"):
                report.errors.append(f"{pair.absorbed_uid}: one of the pages is folded or retired")
            elif outcome.startswith("SKIP_STALE"):
                report.stale.append(f"{pair.absorbed_uid} -> {pair.canonical_uid}")
            elif outcome.startswith("SKIP_WRONG_ID"):
                report.possible_wrong_ids.append(f"{pair.absorbed_uid} -> {pair.canonical_uid}")
            elif outcome.startswith("SKIP_REVIEW"):
                report.needs_review.append(f"{pair.absorbed_uid} -> {pair.canonical_uid}")
            elif outcome.startswith("SKIP_PARSE"):
                report.skipped_parse += 1
            elif outcome.startswith("MERGED") or outcome.startswith("WOULD_MERGE"):
                report.merged += 1
                _add_counts(report.fields_not_kept, pair_not_kept)
                for key, count in pair_dropped.items():
                    report.owner_addresses_dropped[key] = (
                        report.owner_addresses_dropped.get(key, 0) + count
                    )
                finish(pair, cpath, apath)
                if survivors is not None:
                    holds = (pair.canonical_uid, cpath)
                    moved = [u for u, (uid, _) in survivors.items() if uid == pair.absorbed_uid]
                    survivors.update(dict.fromkeys([*moved, pair.absorbed_uid], holds))
        for pair, cpath in gone:
            if not run.has_page(cpath):
                report.missing_canonical += 1
            report.stale.append(f"{pair.absorbed_uid} -> {pair.canonical_uid}")
    except Exception:
        # A refusal ends the run, and would end the next one at the same pair: what was
        # merged so far still gets its links.
        with contextlib.suppress(local.LocalRefusal, AccessDenied, BackendKeyError):
            run.sweep_all(report.errors)
        raise
    report.references_rewritten += run.sweep_all(report.errors)
    return report


# --- Report I/O for CLI plumbing ---


_REPORT_HEADER = """\
# HIGH: `dedupe persons --apply` merges the pair.
# REVIEW: the pages share an id but the names only partly agree, or share only a name,
#   and it is one word or the pages contradict it. To merge the pair, change its
#   `approved: false` to `approved: true`.
# WRONG_ID: the pages share an id and no word of their names. One of them probably
#   carries another person's id. --apply never merges it; remove the wrong id.
"""


def pairs_to_yaml(pairs: list[DuplicatePair]) -> str:
    """Serialize pairs as a YAML document (list of dicts).

    ``approved`` is written for the pairs it applies to only. When some pair is not
    HIGH, comment lines at the top say what each confidence means.
    """
    items = []
    for p in pairs:
        item = asdict(p)
        if p.confidence != CONFIDENCE_REVIEW and not p.approved:
            del item["approved"]
        items.append(item)
    text = yaml.safe_dump(
        items,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    )
    return text if all(p.confidence == CONFIDENCE_HIGH for p in pairs) else _REPORT_HEADER + text


def pairs_from_yaml(text: str) -> list[DuplicatePair]:
    """Parse pairs back from YAML produced by :func:`pairs_to_yaml`.

    A report from before ``approved`` and the names were added still loads.
    """
    raw = yaml.safe_load(text) or []
    if not isinstance(raw, list):
        raise ValueError("dedupe report must be a YAML list")
    out: list[DuplicatePair] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(f"dedupe entry must be a dict, got {type(item).__name__}")
        approved = item.get("approved", False)
        if not isinstance(approved, bool):
            raise ValueError(f"dedupe entry: approved must be true or false, got {approved!r}")
        out.append(
            DuplicatePair(
                canonical_uid=str(item["canonical_uid"]),
                absorbed_uid=str(item["absorbed_uid"]),
                match_signal=str(item["match_signal"]),
                confidence=str(item.get("confidence", "HIGH")),
                canonical_path=str(item.get("canonical_path", "")),
                absorbed_path=str(item.get("absorbed_path", "")),
                canonical_name=str(item.get("canonical_name", "")),
                absorbed_name=str(item.get("absorbed_name", "")),
                approved=approved,
            )
        )
    return out


__all__ = [
    "DuplicatePair",
    "MergeRefused",
    "MergeReport",
    "compare_person_names",
    "find_duplicate_persons",
    "owner_signal",
    "merge_duplicate_persons",
    "pairs_to_yaml",
    "pairs_from_yaml",
    "rewrite_references",
]
