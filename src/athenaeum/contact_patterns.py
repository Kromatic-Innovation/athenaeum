# SPDX-License-Identifier: Apache-2.0
"""Recognisers for email addresses, phone numbers and bounce codes (athenaeum#3331).

The patterns, the phone false-positive suppression, the hard-bounce and
bounce-verdict recognisers, and the two small predicates that policy modules
need. Moved unchanged out of :mod:`athenaeum.pii`, the contacts surface, so a
module that only needs to recognise a value does not import that surface.

**Layering:** tier 2 (policy). Imports nothing from the package.
"""

from __future__ import annotations

import re
import string
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import islice
from typing import Any

__all__ = [
    "ACCOUNT_RECORD_ID_LABEL_PREFIXES",
    "BARE_PHONE_MIN_DIGITS",
    "BARE_RUN_ID_LABEL_PREFIXES",
    "BounceVerdictFact",
    "EMAIL_PATTERN",
    "EMAIL_RE",
    "HardBounceFact",
    "LABELED_IDENTIFIER_PREFIXES",
    "PHONE_RE",
    "PII_FLAG",
    "UUID_PATTERN",
    "VERIFIED_NON_RFC_BOUNCE_VERDICTS",
    "detect_bounce_verdict_fact",
    "detect_hard_bounce_fact",
    "find_bare_smtp_5xx_code",
    "find_cut_value",
    "find_first_email",
    "find_hard_bounce_code",
    "find_inline_emails",
    "find_verified_bounce_verdict_token",
    "has_account_record_id_label_prefix",
    "has_bare_run_id_label_prefix",
    "has_date_group",
    "has_enough_digits",
    "has_labeled_identifier_prefix",
    "is_decimal_number",
    "is_embedded_bare_digit_run",
    "is_joined_address",
    "is_excluded_phone_shape",
    "is_pii_flagged",
    "is_port_range",
    "iter_email_spans",
    "iter_joined_email_spans",
    "iter_phone_spans",
    "normalize_identifier",
    "normalize_phone_token",
]

#: Frontmatter flag mirroring :data:`athenaeum.authority.POINTER_STUB_FLAG`'s
#: pattern: a real bool or truthy string variant marks a page as carrying
#: PII inline in its narrative on purpose (belt-and-suspenders — the page
#: still stays in the corpus unless ALSO routed to an excluded surface).
PII_FLAG = "pii"


#: The email-shaped pattern string behind :data:`EMAIL_RE` below, exposed
#: PUBLICLY so a sibling module that needs "does this token look like an
#: email" can share this module's definition without importing the
#: compiled pattern by name (issue athenaeum#2444: :mod:`athenaeum.pii_restore`
#: used to carry its own byte-identical duplicate of this regex). Good
#: enough to flag a body/narrative line as "looks like inline contact data"
#: without trying to be a fully RFC 5322-correct validator (a lint, not a
#: hard gate).
#:
#: It says what an address looks like. To look for addresses in a text, use
#: :func:`iter_email_spans` or :func:`find_first_email`: a search with this pattern starts
#: again at every character of a long word and reads to its end (athenaeum#4514).
EMAIL_PATTERN: str = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"

EMAIL_RE = re.compile(EMAIL_PATTERN)

#: The two sides of the ``@`` in :data:`EMAIL_PATTERN`.
_EMAIL_LOCAL_CHARS = string.ascii_letters + string.digits + "._%+-"
_EMAIL_DOMAIN_RE = re.compile(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def iter_email_spans(source: str) -> Iterator[tuple[int, int]]:
    """``(start, end)`` of every email address in *source*, in text order.

    The matches of ``EMAIL_RE.finditer(source)``, in time that grows with the length of the
    text: it goes from one ``@`` to the next, and no character is read for two of them.
    """
    return _email_spans(source, join=False)


def iter_joined_email_spans(source: str) -> Iterator[tuple[int, int]]:
    """:func:`iter_email_spans`, with no address left over.

    Where an address is written straight after another one, the domain of the first takes
    in the second one's local part. The span then runs to the end of the second.
    """
    return _email_spans(source, join=True)


def _email_spans(source: str, *, join: bool) -> Iterator[tuple[int, int]]:
    free = 0  # where the text after the last ``@`` or the last address starts
    held: tuple[int, int] | None = None
    at = source.find("@")
    while at != -1:
        start = free + len(source[free:at].rstrip(_EMAIL_LOCAL_CHARS))
        joined = join and held is not None and start == at == held[1]
        free = at + 1
        if (start < at or joined) and (domain := _EMAIL_DOMAIN_RE.match(source, at + 1)):
            free = domain.end()
            if joined:
                assert held is not None
                held = (held[0], free)
            else:
                if held is not None:
                    yield held
                held = (start, free)
        at = source.find("@", free)
    if held is not None:
        yield held


def is_joined_address(value: str) -> bool:
    """Whether *value* is addresses written together, with nothing between them.

    Where one ends and the next starts cannot be told, so nothing that allows an address
    by its end allows such a value.
    """
    return value.count("@") > 1


def find_first_email(text: str) -> str | None:
    """The first email address in *text*, or ``None``."""
    span = next(iter_joined_email_spans(text), None)
    return None if span is None else text[span[0] : span[1]]


#: What is left of a value where a text was cut: an address, its first part when that has a
#: dot and is no file name, or a number.
_CUT_VALUE_RE = re.compile(
    r"(?:[^\s\[\]@]*@[^\s\[\]…]*?|[+(]?\d[\d ().-]{5,}?|\+\d[\d ().-]*?"
    r"|(?<![^\s(<\"'])[A-Za-z][\w+-]*(?:\.(?!(?:md|jsonl?|ya?ml|txt|pdf|csv|py)\b)[\w+-]+)+)"
    r"\Z"
)


def find_cut_value(text: str, start: int, end: int) -> int | None:
    """Where what is left of an address or a number begins that ends at *end*, a place where
    *text* was cut, not looking before *start*; ``None`` when there is none."""
    found = _CUT_VALUE_RE.search(text, start, end)
    return None if found is None else found.start()


# A conservative phone-shaped token: 7+ digits allowing common separators
# (spaces, dashes, dots, parens) and an optional leading '+' or '('.
# Deliberately permissive about separators (so "+1-555-0100" and
# "(555) 010-0100" both match) but requires enough digits that ordinary
# numbers (years, page counts, issue numbers) don't false-positive.
PHONE_RE = re.compile(r"(?<!\w)([+(]?\d[\d\-.\s()]{6,}\d)(?!\w)")

# The phone regex above is intentionally permissive, which means digit runs
# that are NOT phone numbers slip through: dates (in any ordering), year
# ranges, bare analytics/uid id fragments, and — because the character class
# admits spaces, parens and (via `\s`) newlines — a match that RUNS PAST its
# number into an adjacent one across a separator (issue athenaeum#720: `256-257-280`
# issue-number lists, `02-08-2018` non-ISO dates, `2026-04-27)\n\n1` dates
# bleeding into the next line, `1778 (2026-08-01` version-and-date pairs). The
# classifier below narrows the match by NORMALIZATION + STRUCTURAL
# CLASSIFICATION rather than a growing literal blocklist: it segments the
# capture into digit groups and the separator runs between them and asks
# whether that structure can be a phone at all. A new separator style needs no
# new rule — it is just another separator run. Every genuine fixture phone
# carries a '+', a balanced `(area)`, or a >=10-digit national run, so none is
# mistaken for a list, a date, or a bled capture.

# One date component (1–4 digits) separated by a single `-`, `.` or `/`. Used
# order-agnostically by :func:`_looks_like_date` — which of the three numbers
# is the year is decided by value, not position, so `2015-12-03` (ISO),
# `02-08-2018` (D-M-Y / M-D-Y) and `2018.08.02` (dotted) all classify as dates.
_DATE_RE = re.compile(r"^(\d{1,4})[-./](\d{1,4})[-./](\d{1,4})$")

# A plausible 4-digit calendar year (19xx / 20xx). Single source of truth for
# "is this component a year" shared by the date and year-range classifiers.
_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")

# Year range: two plausible calendar years joined by ANY run of `-`/`.`/space
# separators — `2019-2020`, `2020--2021` (en-dash-style double hyphen), or
# `2019.2020`. Restricting both halves to real-year prefixes keeps a local
# number like `2015-9988` (2nd half not a year) matchable.
_YEAR_RANGE_RE = re.compile(r"^(?:19|20)\d{2}[-.\s]+(?:19|20)\d{2}$")

# A bare digit run (no '+', no separators) is only phone-shaped when its digit
# count falls in the E.164-plausible band: a national number is >= 10 digits
# (NANP) and the international maximum is 15. The corpus's bare-run false
# positives (`00075741` = 8 digits, GA4 property id `387473359` = 9 digits)
# fall below that band, while a genuine bare-typed phone number (>= 10 digits)
# still matches. Runs with a '+' or separators bypass this entirely.
BARE_PHONE_MIN_DIGITS = 10
_BARE_PHONE_MAX_DIGITS = 15


def has_enough_digits(candidate: str, *, minimum: int = 7) -> bool:
    return sum(ch.isdigit() for ch in candidate) >= minimum


def _looks_like_date(candidate: str) -> bool:
    """True when *candidate* is a calendar date (any ordering) or a year range.

    Excludes the date shapes the phone regex matches in the live corpus —
    ISO dates (`2015-12-03`, athenaeum#500), non-ISO orderings (`02-08-2018`, athenaeum#720),
    dotted dates (`2018.08.02`, athenaeum#720) and year ranges (`2019-2020` /
    `2020--2021`) — without excluding phone-shaped tokens that merely resemble
    them. Ordering-agnostic: of the three numeric components exactly one must
    be a 4-digit calendar year (at either end), and the other two a plausible
    month/day pair (each 1–31, at least one 1–12, in either order). A phone
    like `917-231-6130` has no year component; `5551-23-4567` has a would-be
    year (`5551`) outside 19xx/20xx — neither is dropped.
    """
    m = _DATE_RE.match(candidate)
    if m:
        a, b, c = m.groups()
        if _YEAR_RE.match(a) and not _YEAR_RE.match(c):
            d1, d2 = int(b), int(c)
        elif _YEAR_RE.match(c) and not _YEAR_RE.match(a):
            d1, d2 = int(a), int(b)
        else:
            return False  # no single unambiguous year component — not a date
        return 1 <= d1 <= 31 and 1 <= d2 <= 31 and (d1 <= 12 or d2 <= 12)
    return bool(_YEAR_RANGE_RE.match(candidate))


def _is_bare_id_fragment(candidate: str) -> bool:
    """True when *candidate* is a separator-free digit run too short to be a phone.

    Page uid prefixes and analytics/property ids (issue athenaeum#500's `00075741`,
    `387473359`) are bare digit runs below the E.164-plausible length band; a
    genuine bare-typed phone number (>= 10 digits) is kept. Any '+' or
    separator character means it is not a bare run, so real fixtures like
    `+1-555-0100` and `(555) 010-0100` are never treated as id fragments.
    """
    if not candidate.isdigit():
        return False
    return not (BARE_PHONE_MIN_DIGITS <= len(candidate) <= _BARE_PHONE_MAX_DIGITS)


#: Preceding-token labels that TYPE the digit run that follows as a labeled
#: identifier, not a phone (issue athenaeum#732). A value the surrounding prose
#: already names — ``QBO realm 1008563730``, GA4 ``stream 5139685489``,
#: ``ISBN 978…`` — is a self-identifying record id; a preceding-token match
#: retires it with no model call. This is a DATA list: adding a new label is an
#: entry here, never a new code path. Matched case-insensitively against the
#: word immediately before the run, tolerating the quote / backtick / paren /
#: colon punctuation that commonly sits between a label and its value
#: (``stream `5139685489```, ``realm: 1008563730``).
LABELED_IDENTIFIER_PREFIXES: tuple[str, ...] = (
    "qbo realm",
    "realm",
    "stream",
    "isbn",
)

#: Anchored at the END of the text preceding a candidate: an optional run of
#: separator punctuation, then one of the labels above, bounded on its left by a
#: non-alphanumeric (so ``realm`` matches but ``overwhelm`` does not). The gap
#: class includes ``-`` so ``ISBN-13 9798…`` matches (the ``13 `` the phone
#: regex bleeds off ``ISBN-13`` sits between the label and the value).
_LABELED_PREFIX_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:"
    + "|".join(re.escape(label) for label in LABELED_IDENTIFIER_PREFIXES)
    + r")[\s`'\"(:=\-]*$",
    re.IGNORECASE,
)


def has_labeled_identifier_prefix(preceding_text: str) -> bool:
    """True when *preceding_text* ends with a labeled-identifier prefix.

    *preceding_text* is the corpus text immediately before a phone-shaped run.
    Only the tail is relevant, so this bounds the scan to the last 64 chars —
    long enough to hold ``QBO realm `` and its punctuation, short enough to stay
    cheap on a large page (issue athenaeum#732).
    """
    return bool(_LABELED_PREFIX_RE.search(preceding_text[-64:]))


#: Preceding-token labels that type an UNFORMATTED digit-group run — one
#: with no ``+``, parens, or whitespace, so a bare run or a hyphen-grouped
#: run like the North American ``NNN-NNN-NNNN`` shape, but never a
#: plus-prefixed, parenthesized, or space-grouped phone — as a record id
#: (issue athenaeum#2031): a receipt, invoice, approval, or merge-``decision``
#: id, or an ``account`` id (the Google Ads `NNN-NNN-NNNN` shape is
#: identical to a North American phone number, AC(b) — it is excluded only
#: when it follows one of these labels; the SAME unlabeled shape, and the
#: same digits with a ``+``/parens/spaces, still matches as a phone). This
#: is a SEPARATE tuple/regex from :data:`LABELED_IDENTIFIER_PREFIXES` for
#: exactly the reason :data:`BARE_RUN_ID_LABEL_PREFIXES` already is one:
#: folding these words into the general, shape-unaware label list would also
#: suppress ``account +1-555-0100`` or ``invoice (555) 010-0100``, which
#: AC(b) requires to still match.
ACCOUNT_RECORD_ID_LABEL_PREFIXES: tuple[str, ...] = (
    "receipt",
    "invoice",
    "approval",
    "decision",
    "account",
)

#: Same anchor shape as :data:`_LABELED_PREFIX_RE` but for
#: :data:`ACCOUNT_RECORD_ID_LABEL_PREFIXES`.
_ACCOUNT_RECORD_ID_PREFIX_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:"
    + "|".join(re.escape(label) for label in ACCOUNT_RECORD_ID_LABEL_PREFIXES)
    + r")[\s`'\"(:=\-]*$",
    re.IGNORECASE,
)


def has_account_record_id_label_prefix(preceding_text: str) -> bool:
    """True when *preceding_text* ends with an account/record-id label.

    Mirrors :func:`has_labeled_identifier_prefix`'s shape but over
    :data:`ACCOUNT_RECORD_ID_LABEL_PREFIXES`. Callers apply this only to an
    UNFORMATTED token (no ``+``, parens, or whitespace — see that data's
    docstring) so a labeled, formatted phone number is never affected.
    """
    return bool(_ACCOUNT_RECORD_ID_PREFIX_RE.search(preceding_text[-64:]))


#: Preceding-token labels that type a BARE (unformatted) 10-15 digit run as
#: a non-phone record id — a CI run id, a PR/issue comment id, a job id, or a
#: generic ``id`` field (issue athenaeum#2027) — when the label sits directly
#: before the run with NO joiner between them (``run 12345678901``, ``comment
#: id: 1234567890``). This is a SEPARATE tuple/regex from
#: :data:`LABELED_IDENTIFIER_PREFIXES`, restricted to bare runs only
#: (:func:`has_bare_run_id_label_prefix` is only called when the token is a
#: pure digit run) — folding these words into the general label list would
#: also suppress a genuinely labeled, FORMATTED phone number such as
#: ``mobile 917-231-6130`` or ``job +1-555-0100``, which must still match.
#: Extended by issue athenaeum#2031 with ``workflow`` — a GitHub Actions
#: workflow id/run is labeled by either word interchangeably in the wild.
#: This is the ADJACENT-label set (no token gap, only punctuation between
#: the label and the run — unchanged athenaeum#2027 shape); the narrower
#: :data:`_RUN_ID_GAP_LABEL_PREFIXES` below is the subset AC(a) names for
#: the separated-by-other-tokens case, so ``comment``/``id`` (generic
#: enough that a gapped match would eat an unrelated nearby phone, e.g.
#: ``caller id showed 5551234567``) stay adjacent-only.
BARE_RUN_ID_LABEL_PREFIXES: tuple[str, ...] = (
    "run",
    "runs",
    "comment",
    "job",
    "id",
    "workflow",
)

#: The issue athenaeum#2031 AC(a) subset of :data:`BARE_RUN_ID_LABEL_PREFIXES`
#: that also retires a run a FEW TOKENS away, not just directly adjacent:
#: "GitHub Actions run ids written after the word 'run' or 'runs' but
#: separated by other tokens" names only run/runs/job/workflow — deliberately
#: excludes the more generic ``comment``/``id``, which stay adjacent-only
#: (see :data:`BARE_RUN_ID_LABEL_PREFIXES`'s docstring) so a gapped scan
#: cannot eat an unrelated nearby genuine phone.
_RUN_ID_GAP_LABEL_PREFIXES: frozenset[str] = frozenset({"run", "runs", "job", "workflow"})

#: A nearer, more specific phone label that must win over a farther
#: run-id-shaped label in the same gapped window (issue athenaeum#2031):
#: ``mobile for the job: 5551234567`` is still excluded by ``job``'s
#: adjacency match above, but ``tel``/``phone``/``mobile``/``cell`` appearing
#: ANYWHERE in the gap window means the window is already describing a
#: phone, not a run id, so the gapped match must not fire (AC(b): a
#: ``tel``/``phone``/``mobile``-labeled number must still match).
_RUN_ID_GAP_STOP_LABELS: frozenset[str] = frozenset({"tel", "phone", "mobile", "cell"})

#: How many tokens back from the digit run, ON THE SAME LINE, the gapped
#: check will look for a :data:`_RUN_ID_GAP_LABEL_PREFIXES` label (issue
#: athenaeum#2031) — "a few tokens". Bounded to the current line (a
#: paragraph break resets context — a label before a blank line must not
#: reach across it to retire an unrelated number after it).
_BARE_RUN_ID_LABEL_GAP_TOKENS = 6

#: Unchanged athenaeum#2027 anchor shape for the ADJACENT case: an optional
#: run of separator punctuation (with ``#`` added so ``run #12345678901``
#: matches a GitHub Actions run referenced by its ``#`` shorthand), then one
#: of :data:`BARE_RUN_ID_LABEL_PREFIXES`, bounded on its left by a
#: non-alphanumeric.
_BARE_RUN_ID_PREFIX_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:"
    + "|".join(re.escape(label) for label in BARE_RUN_ID_LABEL_PREFIXES)
    + r")[\s`'\"(:=\-#]*$",
    re.IGNORECASE,
)


def has_bare_run_id_label_prefix(preceding_text: str) -> bool:
    """True when a bare-run-id label types the run that follows
    *preceding_text* (issues athenaeum#2027, athenaeum#2031).

    Two independent checks, either sufficient:

    * **Adjacent** (unchanged athenaeum#2027 shape) — one of
      :data:`BARE_RUN_ID_LABEL_PREFIXES` directly against the run, tolerating
      only punctuation between them (``run 12345678901``, ``run
      #12345678901``).
    * **Gapped** (issue athenaeum#2031) — one of the narrower
      :data:`_RUN_ID_GAP_LABEL_PREFIXES` within the last
      :data:`_BARE_RUN_ID_LABEL_GAP_TOKENS` tokens of the SAME LINE, provided
      no :data:`_RUN_ID_GAP_STOP_LABELS` phone label also appears in that
      window (a closer, more specific phone label always wins — AC(b)).

    Callers apply this only to a token that is a pure digit run (no ``+``,
    parens, or internal separators) so a labeled, formatted phone number is
    never affected.
    """
    if _BARE_RUN_ID_PREFIX_RE.search(preceding_text[-64:]):
        return True

    line = preceding_text.rsplit("\n", 1)[-1][-160:]
    tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9]+", line)]
    if not tokens:
        return False
    recent = tokens[-_BARE_RUN_ID_LABEL_GAP_TOKENS:]
    if any(tok in _RUN_ID_GAP_STOP_LABELS for tok in recent):
        return False
    return any(tok in _RUN_ID_GAP_LABEL_PREFIXES for tok in recent)


#: Joiner characters that can glue a bare digit run directly onto an
#: adjacent identifier token with no intervening whitespace — URL path
#: separators, filename/slug joiners, and query-string joiners. Deliberately
#: excludes ``:`` (a labeled number like ``tel:5551234567``/``phone:`` must
#: still match — that path is handled by :func:`has_labeled_identifier_prefix`,
#: not this exclusion) and ``,`` (list separators are already handled by the
#: sibling exclusions in :func:`is_excluded_phone_shape`).
_EMBEDDED_IDENTIFIER_JOINERS = "-_./=#?&"


def is_embedded_bare_digit_run(source: str, start: int, end: int) -> bool:
    """True when the bare digit run ``source[start:end]`` is embedded in a
    larger identifier token rather than standing alone as a phone (issue athenaeum#2006).

    Catches the false-positive class outside the reach of
    :func:`is_excluded_phone_shape`'s length band: GitHub issue/PR comment
    ids and Actions run ids inside URLs, filenames, or backtick code spans,
    and third-party record ids with a dotted alphanumeric prefix —
    ``issuecomment-1234567890``, ``notes-comment-5550001111.md``,
    `` `run 10000000001` ``, ``board1234.1600000000000`` (examples
    synthetic). Only applies to a BARE (separator-free) digit run — a
    formatted number (with ``+``, parens, spaces, or internal dashes) is
    never a bare run in the first place, so a URL-embedded formatted phone
    and a labeled ``tel:``/``phone:`` number are unaffected.

    Two independent structural signals, either sufficient on its own:

    * **Attached via a joiner with a letter on the other side.** The run
      sits directly against one of :data:`_EMBEDDED_IDENTIFIER_JOINERS` (no
      intervening whitespace), and the token on the other side of that
      joiner contains at least one letter. A genuine standalone phone is
      bounded by whitespace or text edges, never glued straight onto an
      identifier word. Requiring a LETTER — not just an alphanumeric
      neighbor — on the other side keeps a joiner-delimited phone list
      (``5551234567/5559876543``) intact: both sides are bare digit runs
      with no letter, so neither trips this.
    * **Inside an inline code span.** An odd number of backtick characters
      precede ``start`` on the same line (a span opened and not yet
      closed) — a bare run inside backticks is call-out/example formatting
      (an id, a command argument), not prose carrying a phone number.
    """
    return _SurroundingText(source).embeds_bare_run(start, end)


class _SurroundingText:
    """Answers :func:`is_embedded_bare_digit_run` for many runs of one text.

    Remembers the last identifier token and the backticks counted so far, so
    asking about every number on a line, left to right, reads the line once and
    not once per number (athenaeum#4500). Any other order gives the same
    answers, only slower.
    """

    def __init__(self, source: str) -> None:
        self._source = source
        # The last token walked, and its first and last letter (-1: none).
        self._token = (0, 0)
        self._letters = (-1, -1)
        # Backticks between the start of the line and `_counted_to`.
        self._counted_to = 0
        self._backticks = 0

    def embeds_bare_run(self, start: int, end: int) -> bool:
        source = self._source
        if not source[start:end].isdigit():
            return False
        # A joiner directly at the run, and a letter on the other side of it.
        if start > 0 and source[start - 1] in _EMBEDDED_IDENTIFIER_JOINERS:
            first, _ = self._letters_around(start)
            if 0 <= first < start:
                return True
        if end < len(source) and source[end] in _EMBEDDED_IDENTIFIER_JOINERS:
            _, last = self._letters_around(start)
            if last >= end:
                return True
        # Inline code span: an odd number of backticks precede `start` on the
        # same line means a span opened earlier on the line and has not closed.
        return self._backticks_before(start) % 2 == 1

    def _letters_around(self, at: int) -> tuple[int, int]:
        """First and last letter of the alphanumeric-or-joiner token around *at*."""
        left, right = self._token
        if not left <= at < right:
            source = self._source

            def in_token(ch: str) -> bool:
                return ch.isalnum() or ch in _EMBEDDED_IDENTIFIER_JOINERS

            left = right = at
            while left > 0 and in_token(source[left - 1]):
                left -= 1
            while right < len(source) and in_token(source[right]):
                right += 1
            self._token = (left, right)
            letters = [i for i in range(left, right) if source[i].isalpha()]
            self._letters = (letters[0], letters[-1]) if letters else (-1, -1)
        return self._letters

    def _backticks_before(self, start: int) -> int:
        if start < self._counted_to:
            self._counted_to = self._backticks = 0
        line_start = self._source.rfind("\n", self._counted_to, start) + 1
        if line_start:
            self._counted_to, self._backticks = line_start, 0
        self._backticks += self._source.count("`", self._counted_to, start)
        self._counted_to = start
        return self._backticks


def _is_isbn13(candidate: str) -> bool:
    """True when *candidate* is a bare ISBN-13 — 13 digits with a 978/979 prefix.

    An ISBN-13's Bookland prefix (``978``/``979``) at exactly 13 digits is a
    structural tell independent of any adjacent ``ISBN`` label (issue
    athenaeum#732), so an unlabeled ISBN is retired without relying on
    surrounding prose. A 13-digit run sits INSIDE the E.164-plausible band, so
    :func:`_is_bare_id_fragment` does not catch it — this rule does. No genuine
    phone is a bare 13-digit run beginning 978/979 (there is no such country
    code), so nothing real is dropped.
    """
    return (
        len(candidate) == 13 and candidate.isdigit() and candidate[:3] in ("978", "979")
    )


#: Epoch-millisecond timestamps in current use fall in this range — roughly
#: 2011-01-01 (1.3e12) through 2033-05-18 (2.0e12). A bare 13-digit run in this
#: band (`1600000000000`, issue athenaeum#2027) sits INSIDE the E.164-plausible
#: band `_is_bare_id_fragment` checks, so that rule does not catch it; this one
#: does, the same way :func:`_is_isbn13` catches a 13-digit Bookland prefix the
#: length band alone misses.
_EPOCH_MILLIS_MIN = 1_300_000_000_000
_EPOCH_MILLIS_MAX = 2_000_000_000_000


def _is_epoch_millis(candidate: str) -> bool:
    """True when *candidate* is a bare 13-digit epoch-millisecond timestamp.

    A dotted alphanumeric prefix (``deploy5164.1600000000000``) never reaches
    this check in the first place: ``PHONE_RE``'s lookbehind requires a
    non-word character immediately before the match, and the letters in
    ``deploy5164`` are themselves word characters with no separator before the
    digits, so the regex can only start matching at the digit run after the
    ``.`` — the captured token is already the bare 13 digits by the time it
    gets here (issue athenaeum#2027).
    """
    return (
        len(candidate) == 13
        and candidate.isdigit()
        and _EPOCH_MILLIS_MIN <= int(candidate) <= _EPOCH_MILLIS_MAX
    )


#: One digit GROUP (not the whole token) that parses as a plausible calendar
#: date in ``YYYYMMDD`` form — an 8-digit run whose first 4 digits are a
#: 19xx/20xx year and whose next 2+2 digits are a valid month/day. Shared by
#: :func:`has_date_group` to retire a hyphen-joined slug/id token
#: (``deploy-alpha-back-709-20250101``, ``20250101-42-ab12cd34``, issue
#: athenaeum#2027) where the DATE sits in one group of a multi-group token
#: rather than spanning the whole token the way :func:`_looks_like_date`
#: checks for.
_YYYYMMDD_RE = re.compile(r"^(19|20)\d{2}(\d{2})(\d{2})$")


def _is_yyyymmdd(group: str) -> bool:
    m = _YYYYMMDD_RE.match(group)
    if not m:
        return False
    month, day = int(m.group(2)), int(m.group(3))
    return 1 <= month <= 12 and 1 <= day <= 31


def _has_epoch_millis_group(candidate: str) -> bool:
    """True when any ``-``/``.``-separated digit group of *candidate* is a
    bare 13-digit epoch-millisecond timestamp (issue athenaeum#2027).

    :func:`_is_epoch_millis` alone only catches a candidate that IS a bare
    13-digit run end to end; a digits-only dotted prefix (``5164.1600000000000``)
    is captured as ONE multi-group token (the ``.`` is a digit-adjacent
    character the phone regex's class allows, and nothing blocks the match
    from starting at the prefix digits when they are themselves preceded by
    whitespace rather than a letter) — same false-positive this issue closes,
    just without the letter that routes ``kromatic5164.1600000000000`` through
    :func:`is_embedded_bare_digit_run` instead. Shares
    :func:`has_date_group`'s gate (no ``+``/parens/whitespace) at the call
    site, so a formatted phone is never affected.
    """
    groups = re.split(r"[-.]", candidate)
    return any(_is_epoch_millis(g) for g in groups)


def has_date_group(candidate: str) -> bool:
    """True when any ``-``/``.``-separated digit group of *candidate* is a
    plausible ``YYYYMMDD`` date (issue athenaeum#2027).

    Catches a slug/id token where the phone regex's permissive character
    class has captured a date GROUP alongside other digit groups —
    ``709-20250101`` (a lane-slug suffix) or ``20250101-42`` (a
    date-issue-hash id, captured up to but not including the hex hash a
    letter breaks the match on) — neither of which is excluded by
    :func:`_looks_like_date`, which only recognizes a date spanning the
    ENTIRE candidate. Only applies to a candidate with no ``+``/parens/
    whitespace (callers gate on that), so a genuine formatted phone
    (``+1-555-0100``) is never affected even if one of its groups happens to
    look like a year.
    """
    groups = re.split(r"[-.]", candidate)
    return any(_is_yyyymmdd(g) for g in groups)


def normalize_phone_token(token: str) -> str:
    """Strip a single leading ``+``/``(`` and a single trailing ``)`` from *token*.

    ``PHONE_RE`` captures its optional leading ``[+(]`` delimiter **inside** the
    capture group, so a parenthesized run like ``(2026-07-29)`` is captured as
    ``(2026-07-29`` (issue athenaeum#683). The date/id-fragment exclusion helpers below
    test the raw token and are defeated by that leading punctuation —
    ``_DATE_RE`` is anchored on ``^\\d`` so the ``(`` never matches, and
    ``_is_bare_id_fragment`` short-circuits because ``'(2026-07-29'.isdigit()``
    is ``False``. Stripping the surrounding
    delimiter for the exclusion *check only* (never the returned value) restores
    the intended date/id-fragment exclusions while leaving genuine phone tokens
    like ``(555) 010-0100`` — whose interior separators mean they are never a bare
    run or a date — matched and returned verbatim.
    """
    normalized = token
    if normalized[:1] in "+(":
        normalized = normalized[1:]
    if normalized[-1:] == ")":
        normalized = normalized[:-1]
    return normalized


def is_decimal_number(candidate: str) -> bool:
    """True when *candidate* is a bare decimal number (issue athenaeum#2031).

    Exactly one ``.`` with an all-digit group on each side and nothing
    else — a floating-point value (``3.14159265358979``), not a phone. The
    existing short-run exclusion (``len(groups) >= 2 and total_digits < 10``
    in :func:`is_excluded_phone_shape`) already catches a SHORT decimal
    (``3.14``); it does not catch a many-decimal-place threshold whose total
    digit count reaches double digits, which is exactly the shape this issue's
    measurement found. No genuine phone fixture uses a bare ``.`` as its only
    grouping separator (real ones use ``+``, parens, spaces, or ``-``), so
    this is unconditional on digit count.
    """
    parts = candidate.split(".")
    return len(parts) == 2 and all(p.isdigit() and p for p in parts)


def _is_plus_decimal(candidate: str) -> bool:
    """Whether the digits after a ``+`` are a decimal number (``+7.07106781``).

    The one-digit country codes, 1 and 7, take ten digits, so ``+1.4155550134`` stays.
    """
    head, _, tail = candidate.partition(".")
    return len(head) == 1 and tail.isdigit() and not (head in ("1", "7") and len(tail) == 10)


def is_port_range(candidate: str) -> bool:
    """True when *candidate* is an ``NNNN-NNNN`` port range (issue athenaeum#2031).

    Exactly two hyphen-separated all-digit groups, each parsing as a port
    number below 65536 — the issue's literal shape. A SHORT port range
    (``8000-8010``, 8 total digits) is already caught by the existing
    ``total_digits < 10`` short-run rule; this exists for the pair of 5-digit
    ports near the top of the range (``60000-65000``, 10 total digits) that
    rule does not reach. Gated at the call site alongside the date/epoch
    group checks (no ``+``/parens/whitespace) so a formatted phone is never
    affected.
    """
    parts = candidate.split("-")
    if len(parts) != 2 or not all(p.isdigit() and p for p in parts):
        return False
    # A number too long to be a port can be too long for ``int`` (athenaeum#4514).
    return all(len(p.lstrip("0")) <= 5 and int(p) < 65536 for p in parts)


def is_excluded_phone_shape(token: str) -> bool:
    """True when *token* is a provably-non-phone shape.

    Shared by :func:`athenaeum.pii.find_inline_phones` (corpus-page lint) and
    :func:`athenaeum.outbound_pii.scan_outbound_text` (egress lint) so the
    "what is provably not a phone" rule has exactly one definition. The
    classification is structural — it segments the capture into digit groups
    and the separator runs between them and asks whether that structure can be
    a phone at all — so a new separator style needs no new rule (issue athenaeum#720):

    * **Line-spanning** (``\\n``/``\\r``/``\\t``) — the permissive character
      class lets a match run across whitespace into the next line's number
      (``2026-04-27)\\n\\n1``). A phone never wraps a line.
    * **Unbalanced parentheses** — ``(555) 010-0100`` is a balanced area code;
      an unmatched ``(`` or ``)`` means the match bled across a paren boundary
      into adjacent text (``1778 (2026-08-01``, ``2026-04-27)``).
    * **Date / year range** in any ordering or separator style
      (:func:`_looks_like_date`) — ``02-08-2018``, ``2020--2021``.
    * **Bare id/analytics fragment** — a separator-free run outside the
      E.164-plausible length band (:func:`_is_bare_id_fragment`, athenaeum#500).
    * **Bare ISBN-13** — 13 digits with a ``978``/``979`` Bookland prefix
      (:func:`_is_isbn13`, athenaeum#732), caught structurally so an unlabeled
      ISBN needs no adjacent ``ISBN`` prose.
    * **Bare epoch-millisecond timestamp** — 13 digits in the current
      epoch-ms range (:func:`_is_epoch_millis`, athenaeum#2027), caught the same
      way as the ISBN-13 case: inside the E.164-plausible band, but a value no
      genuine phone number would be. Gated on no ``+`` so a 13-digit
      international number is never affected.
    * **Hyphen/dot-joined digit group that is itself a calendar date** — a
      slug/id token with a ``YYYYMMDD`` group (:func:`has_date_group`,
      athenaeum#2027) such as ``709-20250101`` or ``20250101-42``. Gated on no
      ``+``/parens/whitespace so a formatted phone is never affected.
    * **Dot-joined digit group that is itself an epoch-millisecond
      timestamp** — a digits-only dotted prefix (``5164.1600000000000``,
      :func:`_has_epoch_millis_group`, athenaeum#2027) captured as one
      multi-group token because nothing blocks the match starting at the
      prefix digits when they sit after whitespace rather than a letter.
      Same gate as the date-group check.
    * **Multi-character separator run** between digit groups (``--``, ``..``) —
      list or range punctuation, never phone grouping (``445--436--435--374``).
    * **Four or more groups without a ``+``** — a phone has at most four digit
      groups (country/area/prefix/line) and a real four-group run carries the
      ``+`` a country code implies; a bare four-group run is an issue list, a
      four-part date, or a datetime that bled past its date across a space
      (athenaeum#732: ``410-414-416-412``, ``2018-05-06-07``, ``2026-04-23 05``).
      A lower bound with no upper limit, so a 5-/6-group list stays closed.
    * **More than four groups** — a list even with a ``+`` (athenaeum#720).
      These two group rules also turn away some real numbers. The exact shapes
      in ``_MANY_GROUPS`` (``1-555-010-0177``, ``+33 1 23 45 67 89``) are
      recognised by :func:`iter_phone_spans`, not here (athenaeum#4500).
    * **Short unprefixed grouped run** — a 2-3 group separator-joined sequence
      with no ``+`` and fewer than a full national number's digits (10) is an
      issue-number / reference list, not a phone (``256-257-280`` = 9 digits).
      ``+1-555-0100`` (``+`` prefix) and ``917-231-6130`` (10 digits) are kept.
    * **Bare decimal number** — a single ``.`` with an all-digit group on
      each side (:func:`is_decimal_number`, athenaeum#2031) — a
      floating-point threshold, never a phone.
    * **Port range** — two hyphen-separated digit groups that both parse as
      a port number below 65536 (:func:`is_port_range`, athenaeum#2031).
      Same gate as the date/epoch-group checks.

    Some genuine numbers are turned away too. :func:`iter_phone_spans` finds the
    exact shapes named above and a number whose parentheses the capture cut
    (``(555-010-0177``). Others, such as ``1 555 010 0177`` and
    ``+45 12 34 56 78``, are still missed.
    """
    if any(ch in token for ch in "\r\n\t"):
        return True
    if token.count("(") != token.count(")"):
        return True

    candidate = normalize_phone_token(token)
    has_plus = token.startswith("+")
    if (
        _looks_like_date(candidate)
        or _is_bare_id_fragment(candidate)
        or _is_isbn13(candidate)
        or (not has_plus and _is_epoch_millis(candidate))
        or (not has_plus and is_decimal_number(candidate))
        or (has_plus and _is_plus_decimal(candidate))
        or (
            not has_plus
            and "(" not in candidate
            and ")" not in candidate
            and " " not in candidate
            and (
                has_date_group(candidate)
                or _has_epoch_millis_group(candidate)
                or is_port_range(candidate)
            )
        )
    ):
        return True

    # Structural segmentation on the paren-free candidate: balanced parens wrap
    # an area code, they are not grouping separators.
    stripped = candidate.replace("(", "").replace(")", "")
    pieces = re.findall(r"\d+|\D+", stripped)
    groups = [p for p in pieces if p.isdigit()]
    internal_seps = [
        p
        for i, p in enumerate(pieces)
        if not p.isdigit()
        and 0 < i < len(pieces) - 1
        and pieces[i - 1].isdigit()
        and pieces[i + 1].isdigit()
    ]

    if any(len(sep) > 1 for sep in internal_seps):
        return True
    total_digits = sum(len(g) for g in groups)
    # A phone has at most four digit groups (country/area/prefix/line), and a
    # genuine four-group run carries the international '+' a country code
    # implies. So a run of four OR MORE groups without a '+' is a list, a
    # four-part date, or a datetime that bled past its date across a space —
    # never a phone (issue athenaeum#732: `410-414-416-412`, `2018-05-06-07`,
    # `2026-04-23 05`). Expressed as a lower bound with NO upper limit, so a 5-
    # or 6-group list cannot reopen the class (athenaeum#732 AC3). `917-231-6130`
    # (3 groups) and `+1-555-234-5678` (has '+') are kept.
    if len(groups) >= 4 and not has_plus:
        return True
    # More than four groups is a list even WITH a '+' (retains athenaeum#720's
    # upper-count guard for the +-prefixed case; for the exceptions see
    # _MANY_GROUPS).
    if len(groups) > 4:
        return True
    # A short separator-joined run with no '+' and fewer than a national
    # number's digits is a 2-3 group issue/reference list (athenaeum#720:
    # `256-257-280` = 9 digits). `917-231-6130` (10 digits) is kept.
    if len(groups) >= 2 and not has_plus and total_digits < 10:
        return True
    return False


# ---------------------------------------------------------------------------
# A phone number beside another number (athenaeum#4498)
# ---------------------------------------------------------------------------
#
# PHONE_RE allows whitespace inside a number, so one capture can hold a phone
# and the digits next to it: `(555) 010-0177 12` from "(555) 010-0177 12
# Harbour Road". is_excluded_phone_shape says what a WHOLE capture cannot be; a
# part of a capture needs the opposite test, a shape that is a complete number.
# Taking any leading part that rule accepts would report `410 414 4160` out of
# a list and cut `+33 1 23 45 67 89` short. The shapes below start and end at
# whitespace, so a hyphen or a dot never splits anything.

#: Whitespace that stays on the line (a phone never wraps one).
_INLINE_SPACE = r"[^\S\r\n\t]"
_PHONE_SEP = rf"(?:[-.]|{_INLINE_SPACE})"

#: Starts at whitespace or at the start of the capture, or just inside a
#: parenthesis that does: ``PHONE_RE`` takes the ``(`` of ``(555-010-0177)`` and
#: often not the ``)``, and neither belongs to the number (athenaeum#4500).
_PART_START = r"(?:(?<!\S)|(?<=\A\()|(?<=\s\())"
#: Ends at whitespace or at the end of the capture; closing punctuation may
#: stand between (``555-010-0177. 12 people``) and is not part of the number.
_PART_END = r"(?=[-.)]*(?!\S))"

#: A complete +1 number in any grouping.
_PLUS_ONE = (
    rf"\+1{_PHONE_SEP}?(?:\(\d{{3}}\)|\d{{3}}){_PHONE_SEP}?\d{{3}}{_PHONE_SEP}?\d{{4}}"
)
#: Another country's number whose end is certain: at least eleven digits written
#: without a space, or a country code and one long run. No country code starts
#: with 0, and those starting with 1 are +1 (a git time zone, ``+0000``, is not).
_PLUS_OTHER = (
    r"\+[2-9](?:[-.]?\d){10,}"
    rf"|\+[2-9]\d{{0,2}}{_INLINE_SPACE}\d{{9,12}}"
)
#: Ten digits with a hyphen, dot or parenthesis to say they belong together.
_NATIONAL = (
    r"\d{3}[-.]\d{3}[-.]\d{4}"
    rf"|\(\d{{3}}\){_PHONE_SEP}?\d{{3}}{_PHONE_SEP}?\d{{4}}"
)

#: Numbers with more groups than :func:`is_excluded_phone_shape` lets through,
#: so that rule is not asked about them (athenaeum#4500). Each is one exact
#: grouping, because nothing else tells it from a list: ``1-555-010-0177`` with
#: one separator throughout, ``1-(555) 010-0177``, and a French number in pairs,
#: ``+33 1 23 45 67 89`` or ``+33 (0)1 23 45 67 89``. The length of a number in
#: other countries varies, so ``+`` and any pairs would cut some short.
_MANY_GROUPS = (
    r"1(?P<sep>[-.])[2-9]\d{2}(?P=sep)\d{3}(?P=sep)\d{4}"
    rf"|1[-.]\([2-9]\d{{2}}\){_PHONE_SEP}?\d{{3}}{_PHONE_SEP}?\d{{4}}"
    rf"|\+33{_PHONE_SEP}?(?:\(0\){_PHONE_SEP}?)?[1-9](?:{_PHONE_SEP}\d{{2}}){{4}}"
)

#: The start of a capture that is a phone shape as a whole, but holds a
#: complete number and then more digits (``5550100177 48``).
_LEADING_PHONE_RE = re.compile(
    rf"(?:{_PLUS_ONE}|{_PLUS_OTHER}|{_NATIONAL}|\d{{{BARE_PHONE_MIN_DIGITS},{_BARE_PHONE_MAX_DIGITS}}})"
    rf"{_PART_END}"
)

#: A complete number anywhere in a capture that is not a phone as a whole.
#: ``plain`` marks the shapes that digits and spaces alone can make up. They are
#: also what ids and table cells look like, so they count only in a short
#: capture (:data:`_PLAIN_PART_MAX_NUMBERS`); a run must start with 2-9, as an
#: area code does, and a spaced number must have its line or a pair of
#: parentheses to itself.
_PHONE_PART_RE = re.compile(
    rf"{_PART_START}(?:(?P<many>{_MANY_GROUPS})|{_PLUS_ONE}|{_PLUS_OTHER}|{_NATIONAL}"
    rf"|(?P<plain>[2-9]\d{{9}}"
    rf"|(?<![^\r\n\t])\d{{3}}{_INLINE_SPACE}\d{{3}}{_INLINE_SPACE}\d{{4}}"
    rf"(?={_INLINE_SPACE}*(?:[\r\n\t]|\Z))"
    rf"|(?<=\()[2-9]\d{{2}}{_PHONE_SEP}\d{{3}}{_PHONE_SEP}\d{{4}}(?=\)|\Z)))"
    rf"{_PART_END}"
)

#: Most numbers a capture may hold beside a plain part. Four or more numbers in
#: a row are a list, as four or more groups are in
#: :func:`is_excluded_phone_shape`.
_PLAIN_PART_MAX_NUMBERS = 2

#: Fewest digits of a number outside +1 that is taken from the front of a
#: longer capture, country code included, and fewest digits of its last group.
#: Both keep a number written in short groups (``+33 1 23 45 67 89``) from
#: being cut in the middle.
_PLUS_PREFIX_MIN_DIGITS = 11
_PLUS_PREFIX_MIN_LAST_GROUP = 4


def _plus_prefix_end(token: str) -> int | None:
    """End of the longest part at the front of *token* that is a ``+`` number.

    For a number outside +1 with spaces between its groups, where the length is
    not known: ``+44 20 7946 0177`` in ``+44 20 7946 0177 48``.
    """
    if re.match(r"\+[2-9]", token) is None:
        return None
    line_end = re.search(r"[\r\n\t]|\Z", token)
    assert line_end is not None
    # Only the first pieces can matter: is_excluded_phone_shape allows four groups.
    pieces = islice(re.compile(r"\S+").finditer(token, 0, line_end.start()), 4)
    for piece in reversed(list(pieces)):
        part = token[: piece.end()]
        # Start only at the first digit of a run, or a long one is read from each digit.
        last_group = re.search(r"(?<!\d)\d+$", piece.group())
        if (
            last_group is not None
            and len(last_group.group()) >= _PLUS_PREFIX_MIN_LAST_GROUP
            and has_enough_digits(part, minimum=_PLUS_PREFIX_MIN_DIGITS)
            and not is_excluded_phone_shape(part)
        ):
            return len(part)
    return None


def _phone_parts(token: str) -> Iterator[tuple[int, int]]:
    """Spans of the complete phone numbers inside *token*, left to right."""
    numbers = sum(any(ch.isdigit() for ch in chunk) for chunk in token.split())
    position = 0
    if _PHONE_PART_RE.match(token) is None:
        end = _plus_prefix_end(token)
        if end is not None:
            yield 0, end
            position = end
    for m in _PHONE_PART_RE.finditer(token, position):
        plain = m.group("plain")
        if plain and numbers - len(plain.split()) > _PLAIN_PART_MAX_NUMBERS:
            continue
        if m.group("many") or not is_excluded_phone_shape(m.group()):
            yield m.span()


def _trimmed_phone_spans(token: str) -> Iterator[tuple[int, int]]:
    """Spans of the phones in *token*, a capture that is a phone shape as a whole.

    The complete number at the front when digits follow it, then the phones in
    the rest, read as if a comma stood between. A capture with no part whose end
    is certain (``+44 7700 900177 48``) is reported whole: a neighbouring number
    too many is better than half a phone number.
    """
    leading = _LEADING_PHONE_RE.match(token)
    if leading is None or is_excluded_phone_shape(leading.group()):
        yield 0, len(token)
        return
    yield leading.span()
    rest = re.compile(r"[+(]?\d").search(token, leading.end())
    if rest is None:
        return
    remainder = token[rest.start() :]
    spans = _phone_parts if is_excluded_phone_shape(remainder) else _trimmed_phone_spans
    for start, end in spans(remainder):
        yield rest.start() + start, rest.start() + end


#: How much text in front of a number the label rules look at. They read at most
#: the last 160 characters; copying all of it for each number is quadratic.
_LABEL_WINDOW = 200
_EXPONENT_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?[eE][+-]?\Z")
#: What can be an exponent: ``Apt 3E+1 415 555 0134`` holds a phone.
_PLAIN_NUMBER_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")
_COUNTRY_CODE_RE = re.compile(r"\+[1-9]")
_PHONE_DOT_RE = re.compile(r"(?<![A-Za-z0-9])(?:tel|phone|mobile|mob|cell|fax)\.\Z", re.IGNORECASE)


def _is_other_identifier(
    source: str, start: int, end: int, surroundings: _SurroundingText
) -> bool:
    """True when the text around ``source[start:end]`` says it is not a phone.

    *surroundings* holds *source*, and what earlier calls read of it.
    """
    token = source[start:end]
    preceding = source[max(0, start - _LABEL_WINDOW) : start].replace(VALUE_CUT, "")
    if _PLAIN_NUMBER_RE.fullmatch(token) and _EXPONENT_RE.search(
        preceding, max(0, len(preceding) - 24)
    ):
        return True  # ``1e+3424967845``
    # A country code, or ``Tel.`` in front, says it is a phone, whatever label stands there.
    if _COUNTRY_CODE_RE.match(token) or _PHONE_DOT_RE.search(preceding[-8:]):
        return False
    # `QBO realm 1008563730`, GA4 `stream 5139685489`, `ISBN 978…` (athenaeum#732).
    if has_labeled_identifier_prefix(preceding):
        return True
    # An UNFORMATTED run (no '+', parens or space) labeled as a receipt, invoice,
    # approval, decision or account id (athenaeum#2031).
    if not any(ch in token for ch in "+() ") and has_account_record_id_label_prefix(preceding):
        return True
    # A bare 10-11 digit run labeled run/comment/job/id/workflow
    # (athenaeum#2027, athenaeum#2031).
    candidate = normalize_phone_token(token)
    if (
        candidate.isdigit()
        and BARE_PHONE_MIN_DIGITS <= len(candidate) <= 11
        and has_bare_run_id_label_prefix(preceding)
    ):
        return True
    # A bare run glued onto a URL, path or filename, or inside backticks
    # (athenaeum#2006). A slug segment with a date in it (athenaeum#2027) never
    # gets here: is_excluded_phone_shape drops it for the date.
    return surroundings.embeds_bare_run(start, end)


#: A UUID, such as the session ids in the footnotes athenaeum writes. A letter or digit
#: beside it makes it something else; a hyphen, a slash or a dot does not.
UUID_PATTERN: str = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_UUID_RE = re.compile(rf"(?<![0-9A-Za-z]){UUID_PATTERN}(?![0-9A-Za-z])", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Values written against each other or against a word, with no gap
# ---------------------------------------------------------------------------
#
# The patterns above ask for a gap, or at least no letter or digit, at both ends
# of a value. Two values written together hide each other. The text is read a
# second time with a mark at each place where a value of a certain shape starts
# or ends, so every rule above applies to it unchanged. The first reading is
# kept: the second can only add.

#: Put between two values for the second reading. No pattern here crosses it.
VALUE_CUT = "\x00"

#: A number whose start and end its own shape shows.
_SHAPED_NUMBER_RE = re.compile(
    rf"(?:{_PLUS_ONE}|\+33{_PHONE_SEP}?(?:\(0\){_PHONE_SEP}?)?[1-9]"
    rf"(?:{_PHONE_SEP}\d{{2}}){{4}}"
    r"|1(?P<one>[-.])[2-9]\d{2}(?P=one)\d{3}(?P=one)\d{4})"
    rf"|(?P<open>\+[2-9](?:(?:[-.]|{_INLINE_SPACE})?\d){{8,13}})"
    rf"|\(\d{{3}}\){_PHONE_SEP}?\d{{3}}{_PHONE_SEP}?\d{{4}}"
    r"|\d{3}(?P<sep>[-.])\d{3}(?P=sep)\d{4}"
)
#: The words a street address ends on, and the start of one: ``12 Maple``.
STREET_TYPES: tuple[str, ...] = (
    "Street", "St",
    "Avenue", "Ave",
    "Boulevard", "Blvd",
    "Drive", "Dr",
    "Lane", "Ln",
    "Road", "Rd",
    "Court", "Ct",
    "Place", "Pl",
    "Way",
    "Terrace", "Ter",
    "Circle", "Cir",
    "Parkway", "Pkwy",
    "Square", "Sq",
    "Trail", "Trl",
    "Highway", "Hwy",
)
#: A number, a name and a street type: enough to tell that a number beside it is another
#: value. The street recogniser of :mod:`athenaeum.sensitivity` decides what is an address.
_STREET_LIKE_RE = re.compile(
    r"(?<!\d)\d{1,6}[^\S\r\n]+(?:[A-Z][A-Za-z'\-]{0,30}[^\S\r\n]+){1,4}"
    rf"(?:{'|'.join(sorted(STREET_TYPES, key=len, reverse=True))})(?:(?![a-z])|(?=x\d))\.?"
)
#: Where an address can end after its street type: a unit, or a state and ZIP code.
_ADDRESS_END_RE = re.compile(
    r"(?<![A-Za-z])(?:(?:Apartment|Apt|Suite|Ste|Unit)\.?[^\S\r\n]{1,3}\d{1,4}[A-Z]?"
    r"|[A-Z]{2}[^\S\r\n]{1,3}\d{5}(?:-\d{4})?)"
)
_BARE_NUMBER_RE = re.compile(
    rf"(?<!\d)\d{{{BARE_PHONE_MIN_DIGITS},{_BARE_PHONE_MAX_DIGITS}}}(?!\d)"
)


#: What may stand between a bare run of digits and another value for the two to count
#: as written together: nothing, punctuation, ``x``, ``or``, ``tel:``.
BETWEEN_VALUES_RE = re.compile(r"(?:x|[^\w\n]{0,2}(?:or|tel)[^\w\n]{0,2}|(?:[^\w\n]|_){0,3})", re.I)
_LONE_ONE_RE = re.compile(r"(?<!\d)1[-.]\Z")  # ``1-(100) 200-3000`` is one code
#: A digit written on with a hyphen or a dot: part of the same longer number.
_JOINED_DIGIT_RE = re.compile(r"[-.]\d")
_DIGIT_JOINED_RE = re.compile(r"\d[-.]\Z")
#: More digits after a gap, which a number of no set length may own.
_MORE_DIGITS_RE = re.compile(rf"{_INLINE_SPACE}?\d")
_DIGIT_GAP_RE = re.compile(rf"\d(?:[-.]|{_INLINE_SPACE})\Z")
#: The text before a number that makes it part of an address or an id of a machine.
_ID_LEAD_RE = re.compile(
    r"(?:://[^\s)\]]*|(?:(?!or|el)[A-Za-z]{2}|[A-Za-z][_=#\-])[0-9_\-]*)\Z"
)
#: A hash or record id: its digits are never a number.
_HEX_ID_RE = re.compile(r"(?<![0-9a-f])(?=[0-9]*[a-f])[0-9a-f]{16,}(?![0-9a-f])")


#: A number between underscores, as markdown writes italics.
_UNDERSCORED_RE = re.compile(
    rf"(?<!\w)(_{{1,3}})([+(]?\d(?:[\d\-.()]|{_INLINE_SPACE}){{5,}}\d)\1(?!\w)"
)
#: The digits an address starts with, where a number before it runs on into them.
_LEADING_DIGITS_RE = re.compile(r"\d{2,}(?=[A-Za-z])")


def _near(before: int, after: int, source: str) -> bool:
    return 0 <= after - before <= 8 and bool(BETWEEN_VALUES_RE.fullmatch(source, before, after))


def _value_cuts(source: str, found: list[tuple[int, int]]) -> list[int]:
    """Where to mark *source* for the second reading, in order.

    *found* is what the first reading reports.
    """
    source = _HEX_ID_RE.sub(lambda m: "x" * len(m[0]), source)
    shaped = list(_SHAPED_NUMBER_RE.finditer(source))
    emails = list(iter_joined_email_spans(source))
    bare = [m.span() for m in _BARE_NUMBER_RE.finditer(source)]
    streets = [
        m.span() for pattern in (_STREET_LIKE_RE, _ADDRESS_END_RE) for m in pattern.finditer(source)
    ]
    # A digit beside a shaped number means a longer number, unless it belongs to
    # a value of its own.
    starts = {m.start() for m in shaped} | {a for a, _b in bare}
    ends = {m.end() for m in shaped} | {b for _a, b in [*bare, *emails, *streets]}
    cuts: set[int] = set()
    for m in shaped:
        start, end = m.span()
        # ``+1`` and ``(415)`` shapes are whole: digits joined to them are another value.
        whole = m[0].startswith(("+1", "("))
        joined = _DIGIT_JOINED_RE.search(source, max(start - 2, 0), start)
        if whole and not _LONE_ONE_RE.search(source, max(start - 3, 0), start):
            joined = None
        freed = start in ends or (joined and start - 1 in ends)
        if source[start] == "+" or freed or not (source[start - 1 : start].isdigit() or joined):
            cuts.add(start)
        goes_on = m.group("open") is not None and _MORE_DIGITS_RE.match(source, end)
        goes_on = goes_on or (not whole and _JOINED_DIGIT_RE.match(source, end))
        freed = end in starts or (goes_on and end + 1 in starts)
        if freed or not (source[end : end + 1].isdigit() or goes_on):
            cuts.add(end)
    glued: set[int] = set()
    for start, end in emails:
        cuts.update((start, end))
        # ``020 7946 0958sam@example.org``: the number goes on into the address.
        digits = _LEADING_DIGITS_RE.match(source, start)
        if digits and _DIGIT_GAP_RE.search(source, max(start - 2, 0), start):
            glued.add(start)
            cuts.add(digits.end())
    for m in _UNDERSCORED_RE.finditer(source):
        cuts.update(m.span(2))
    # A bare run against a word alone stays an id. Beside a value that shows what it is,
    # it is cut free; two bare runs do not speak for each other.
    bare_spans = set(bare)
    marked = [span for span in found if span not in bare_spans and source[span[0]] == "+"]
    values = [*(m.span() for m in shaped), *emails, *streets, *marked]
    before = sorted({end for _start, end in values})
    after = sorted({start for start, _end in values})
    for start, end in bare:
        left = bisect_right(before, start) - 1
        right = bisect_left(after, end)
        lead = before[left] if left >= 0 else 0
        if _ID_LEAD_RE.search(source, max(lead, start - 200), start):
            continue
        if (left >= 0 and _near(before[left], start, source)) or (
            right < len(after) and _near(end, after[right], source)
        ):
            cuts.update((start, end))
    inside = [m.span() for m in shaped]
    begins = [a for a, _b in inside]

    def splits_a_number(cut: int) -> bool:
        index = bisect_left(begins, cut) - 1
        return index >= 0 and cut < inside[index][1]

    # An address that starts inside what looks like a number ends the number there.
    addresses = {m.start() for m in _STREET_LIKE_RE.finditer(source)}
    cuts |= {a for a in addresses if source[a - 1 : a] in ("-", ".")}
    return sorted(
        c
        for c in cuts - glued
        if 0 < c < len(source) and (c in addresses or not splits_a_number(c))
    )


def cut_text(source: str, cuts: list[int]) -> tuple[str, Callable[[int], int]]:
    """*source* with :data:`VALUE_CUT` at each of *cuts*, and the way back.

    The second item turns a position in the new text into one in *source*.
    """
    edges = [0, *cuts, len(source)]
    marked = VALUE_CUT.join(source[a:b] for a, b in zip(edges, edges[1:]))
    places = [cut + index for index, cut in enumerate(cuts)]
    return marked, lambda position: position - bisect_left(places, position)


def join_spans(
    first: list[tuple[int, int]], second: Iterable[tuple[int, int]]
) -> list[tuple[int, int]]:
    """*first*, widened or added to by *second*, so that no two overlap."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted({*first, *second}):
        if merged and start < merged[-1][1]:
            # Two readings of one place: keep all of both.
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


#: What any capture with enough digits holds (:data:`PHONE_RE`, :func:`has_enough_digits`).
_SEVEN_DIGITS_RE = re.compile(r"\d(?:[\s\-.()]*\d){6,}")


def _number_lines(source: str) -> list[tuple[int, int]]:
    """The lines of *source* that can hold a phone number, those that touch joined."""
    lines: list[tuple[int, int]] = []
    for m in _SEVEN_DIGITS_RE.finditer(source):
        if lines and m.end() <= lines[-1][1]:
            continue  # its line is in already; looking for its ends again is quadratic
        start = source.rfind("\n", 0, m.start()) + 1
        end = source.find("\n", m.end())
        end = len(source) if end == -1 else end
        if lines and start <= lines[-1][1] + 1:
            lines[-1] = (lines[-1][0], max(end, lines[-1][1]))
        else:
            lines.append((start, end))
    return lines


def iter_phone_spans(source: str) -> Iterator[tuple[int, int]]:
    """``(start, end)`` of every phone number in *source*, in text order.

    The one phone detector: :func:`athenaeum.pii.find_inline_phones` and the
    ``phone`` recogniser of :mod:`athenaeum.sensitivity` (and through it the
    outgoing-text scan and the privacy-rule detectors) both read it. A span
    covers the phone number only. Digits beside it in the text, such as a house
    number, a year or a second phone, are outside it (athenaeum#4498).

    Applies the shape rules (:func:`is_excluded_phone_shape`) and the ones that
    need the position: a record-id label in front
    (:func:`has_labeled_identifier_prefix`,
    :func:`has_account_record_id_label_prefix`,
    :func:`has_bare_run_id_label_prefix`) and a run inside a longer identifier
    (:func:`is_embedded_bare_digit_run`).
    When the whole capture is a phone shape, the position rules judge the whole
    capture and not the number cut out of it: in ``the job contact is 5550100177
    48 Maple Street`` the word "job" must not hide the phone. Missing a phone is
    worse than reporting an id.

    The digits of a UUID are never a number. A number that stands beside one is found.
    A number written against another value or a word is found where its own shape shows
    where it starts and ends; a bare run of digits against a word stays an id.
    """
    lines = _number_lines(source)
    if not lines:
        return
    found = list(_read_phone_spans(source))
    # What stands on other lines marks nothing on these, so only these are looked at again.
    cuts: list[int] = []
    for start, end in lines:
        line = _UUID_RE.sub(lambda m: "x" * len(m[0]), source[start:end])
        there = [(a - start, b - start) for a, b in found if start <= a and b <= end]
        cuts.extend(start + cut for cut in _value_cuts(line, there))
    if not cuts:
        yield from found
        return
    marked, back = cut_text(source, cuts)
    yield from join_spans(
        found, [(back(start), back(end)) for start, end in _read_phone_spans(marked)]
    )


def _read_phone_spans(source: str) -> Iterator[tuple[int, int]]:
    """One reading of *source*, for :func:`iter_phone_spans`."""
    # Letters of the same length: no digit of a UUID can be a part of a capture, and every
    # position stays what it is in *source*.
    without_uuids = _UUID_RE.sub(lambda m: "x" * len(m.group()), source)
    surroundings = _SurroundingText(source)
    for m in PHONE_RE.finditer(without_uuids):
        token = m.group(1)
        if not has_enough_digits(token):
            continue
        offset = m.start(1)
        if not is_excluded_phone_shape(token):
            if not _is_other_identifier(source, offset, m.end(1), surroundings):
                for start, end in _trimmed_phone_spans(token):
                    yield offset + start, offset + end
            continue
        for start, end in _phone_parts(token):
            if not _is_other_identifier(source, offset + start, offset + end, surroundings):
                yield offset + start, offset + end


def is_pii_flagged(meta: dict[str, Any] | None) -> bool:
    """True when frontmatter carries a truthy ``pii`` flag (belt-and-suspenders).

    Same coercion contract as :func:`athenaeum.authority.is_pointer_stub` /
    :func:`athenaeum.models.parse_deprecated`: a real bool or a truthy string
    variant; missing/falsey => False. Single source of truth consulted by
    every corpus consumer (:mod:`athenaeum.search`, :mod:`athenaeum.wiki_dedupe`)
    so a page an operator has hand-flagged is excluded from embed/recall/merge
    even when it has not been moved to the excluded surface.
    """
    if not meta:
        return False
    value = meta.get(PII_FLAG)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def find_inline_emails(text: str) -> list[str]:
    """Return every email-shaped token found in *text*, in order, deduped."""
    text = text or ""
    return list(dict.fromkeys(text[start:end] for start, end in iter_joined_email_spans(text)))


# ---------------------------------------------------------------------------
# 5. Hard-bounce recognition + mark (issue athenaeum#765)
# ---------------------------------------------------------------------------
#
# Voltaire's ``bounce.ts`` (see ``docs/design/deprecated-email-tracking.md``,
# superseded by this issue) gates a HARD bounce on an RFC 3463 enhanced
# delivery-status code of the PERMANENT-FAILURE class, ``5.x.x``; a ``4.x``
# code is a transient give-up (a "potentially stale" case, e.g. a
# live address behind a temporary Office 365 routing misconfiguration) and is
# deliberately OUT OF SCOPE — marking a ``4.x``-diagnosed address bounced
# would be wrong. :func:`detect_hard_bounce_fact` keys on that same ``5.x.x``
# signal, so a ``4.x`` report (or an ambiguous one naming more than one
# address) simply never matches and falls through to the ordinary
# prose-classification tiers untouched — "nothing is rejected, a
# non-conformant note just climbs a tier," the same posture every other
# raw-intake shape in this pipeline already has.
#
# The mark is a VALID-TIME close (``valid_until``), reusing the EXISTING
# claim-validity mechanism (issue athenaeum#308, :func:`athenaeum.models.valid_until_expired`)
# rather than inventing a ``bounced``/``deprecated`` status enum — "deliverable
# until the observed date" is exactly what that mechanism already expresses.
# No new ledger file: the mark is upserted onto the identifier's own
# contact-record frontmatter on the excluded contacts surface, in place —
# idempotent (re-reporting the identical fact is a no-op), and the identifier
# is never deleted, only ever gains fields.

#: An RFC 3463 enhanced delivery-status code restricted to the ``5.x.x``
#: permanent-failure class. Matches ``550 5.1.1 user unknown`` and bare
#: ``5.1.1`` alike; never matches a ``4.x.x`` transient code.
_HARD_BOUNCE_CODE_RE = re.compile(r"\b5\.\d{1,3}\.\d{1,3}\b")


@dataclass(frozen=True)
class HardBounceFact:
    """A hard-bounce fact recognized in ordinary free-text raw intake.

    ``identifier`` is the single email-shaped token the note names;
    ``diagnostic`` is the verbatim line the ``5.x.x`` status code was found
    on (falling back to the bare matched code if line-splitting somehow
    yields nothing, which cannot happen for the input :func:`detect_hard_bounce_fact`
    itself already required to match).
    """

    identifier: str
    diagnostic: str


def find_hard_bounce_code(text: str) -> str | None:
    """Return the first ``5.x.x`` hard-failure code in *text*, or ``None``.

    The public half of :data:`_HARD_BOUNCE_CODE_RE`, split out (issue athenaeum#854)
    so a caller that needs to report *which* Tier-0 condition a candidate note
    failed — :mod:`athenaeum.bounce_contract` — can ask this question with the
    SAME predicate :func:`detect_hard_bounce_fact` gates on, rather than
    re-deriving the code shape and drifting from it.
    """
    match = _HARD_BOUNCE_CODE_RE.search(text or "")
    return match.group(0) if match is not None else None


def detect_hard_bounce_fact(text: str) -> HardBounceFact | None:
    """Recognize a hard-bounce fact in free text, or ``None`` — never guesses.

    Deliberately conservative: BOTH of these must hold, or this declines so
    the note falls through to ordinary prose classification exactly like any
    other raw intake file (issue athenaeum#765 — "nothing is rejected"):

    - exactly ONE email-shaped token (:func:`find_inline_emails`) — a note
      naming zero or several addresses is ambiguous and left to reasoning,
      not guessed at;
    - a ``5.x.x`` enhanced-status-code diagnostic
      (:data:`_HARD_BOUNCE_CODE_RE`) somewhere in the text — a ``4.x`` (or
      no) diagnostic never matches, which is what keeps the
      transient case out of scope by construction rather than by a separate
      status check.
    """
    emails = find_inline_emails(text or "")
    if len(emails) != 1:
        return None
    code = find_hard_bounce_code(text or "")
    if code is None:
        return None
    diagnostic = next(
        (line.strip() for line in (text or "").splitlines() if code in line),
        code,
    )
    return HardBounceFact(identifier=emails[0], diagnostic=diagnostic)


#: A bare base-class SMTP permanent-failure reply code (RFC 5321 §4.2.3),
#: restricted to the 550-559 range — the shape a non-DSN-compliant MTA's
#: reply takes when it carries no RFC 3463 enhanced ``5.x.x`` subcode at all
#: (``550 user unknown``, ``552 mailbox full``). Deliberately narrower than
#: "any 5xx": 550-559 is the documented permanent-failure band this contract
#: recognizes; a code outside it is left to reasoning rather than guessed at.
#:
#: A BARE word-boundary match on 550-559 is not enough on its own — QA review
#: (issue athenaeum#1341) empirically confirmed it false-positives on ordinary
#: prose with zero SMTP/diagnostic context ("closed a $550 round", "ticket
#: number 552", "booth 550", "invoice number 559"), which — combined with a lone nearby
#: email address — would silently write a bogus ``bounced:`` value onto a
#: real person's wiki page. Unlike the RFC ``5.x.x`` sibling
#: (:data:`_HARD_BOUNCE_CODE_RE`), whose dotted-triple shape essentially never
#: appears by coincidence in prose, a bare 3-digit number needs an explicit
#: diagnostic-context requirement to be safe. voltaire's
#: ``buildBounceIntakeBody`` (`src/tiers/bounce-intake.ts`) always frames the
#: verbatim diagnostic behind a recognizable intro phrase containing the word
#: "diagnostic" — "Delivery diagnostic, verbatim: <code> ..." — or, for a raw
#: RFC 3464 DSN ``Diagnostic-Code`` field copied verbatim, an ``smtp;``
#: prefix. This pattern requires one of those context markers (or "DSN
#: status"/"SMTP reply"/"SMTP response") to appear on the same line, shortly
#: before the code, rather than matching the bare code anywhere in the body.
_BARE_SMTP_5XX_CODE_RE = re.compile(
    r"""
    (?:
        \bsmtp;\s*
        |
        \b(?:diagnostic|dsn\ status|smtp\ reply|smtp\ response)\b[^\n]{0,40}?
    )
    \b(55[0-9])\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

#: Verified-permanent, non-RFC-3463 list-verification verdict tokens this
#: module additionally recognizes as a hard-undeliverable signal with no
#: enhanced status code to carry. Sourced from voltaire's own
#: ``VERIFALIA_VERDICT_TO_RFC3463`` map
#: (``src/tiers/bounce-bio-backfill.ts``) — the verdicts voltaire itself
#: treats as verified, permanent, non-guessed failures and normally maps to a
#: conforming ``5.x.x`` code before submission (which lands on
#: :func:`detect_hard_bounce_fact`'s path instead). This tuple is a backstop
#: for the same verdict reaching raw intake UNnormalized — a different
#: producer, or a note predating that normalization — so it is not left with
#: no structured home at all. Deliberately excludes ``SmtpConnectionTimeout``:
#: voltaire's own comment marks it transient/connectivity, not a verified
#: permanent failure, and it must keep falling through to ordinary reasoning
#: with no bounce mark of any kind.
VERIFIED_NON_RFC_BOUNCE_VERDICTS: tuple[str, ...] = (
    "MailboxDoesNotExist",
    "DomainDoesNotExist",
    "DomainHasNullMx",
)


@dataclass(frozen=True)
class BounceVerdictFact:
    """A verified-undeliverable, non-RFC-3463 bounce verdict recognized in
    ordinary free-text raw intake (reversal of athenaeum#852's read-only
    stance for this narrow class — see ``tier0_marks.tier0_bounce_verdict_mark``).

    ``identifier`` is the single email-shaped token the note names;
    ``verdict`` is the bare SMTP code or verdict token that matched;
    ``diagnostic`` is the verbatim line it was found on (falling back to the
    bare matched verdict if line-splitting yields nothing).
    """

    identifier: str
    verdict: str
    diagnostic: str


def find_bare_smtp_5xx_code(text: str) -> str | None:
    """Return the first bare 550-559 SMTP reply code in *text*, or ``None``.

    Requires actual SMTP-diagnostic context around the code — same line as,
    and shortly after, a recognized diagnostic-intro phrase containing
    "diagnostic", "DSN status", "SMTP reply", or "SMTP response" — or an
    ``smtp;`` prefix (RFC 3464 ``Diagnostic-Code`` shape) — not just a
    word-boundary match anywhere in *text*. See :data:`_BARE_SMTP_5XX_CODE_RE`
    for why: a bare 3-digit number in the 550-559 range appears in ordinary
    prose ("closed a $550 round", "ticket number 552") far too often to trust
    without it.

    Matches independently of whether an RFC 3463 enhanced code is ALSO
    present elsewhere in *text* — callers that need "non-RFC only" combine
    this with a :func:`find_hard_bounce_code` check of their own, exactly as
    :func:`detect_bounce_verdict_fact` does below.
    """
    match = _BARE_SMTP_5XX_CODE_RE.search(text or "")
    return match.group(1) if match is not None else None


def find_verified_bounce_verdict_token(text: str) -> str | None:
    """Return the first :data:`VERIFIED_NON_RFC_BOUNCE_VERDICTS` token found
    in *text* as a whole word, or ``None``.
    """
    body = text or ""
    for token in VERIFIED_NON_RFC_BOUNCE_VERDICTS:
        if re.search(rf"\b{re.escape(token)}\b", body):
            return token
    return None


def detect_bounce_verdict_fact(text: str) -> BounceVerdictFact | None:
    """Recognize a verified-undeliverable, non-RFC bounce verdict in free
    text, or ``None`` — never guesses.

    Deliberately conservative, mirroring :func:`detect_hard_bounce_fact`'s
    shape exactly:

    - exactly ONE email-shaped token — ambiguous otherwise, left to
      reasoning;
    - text carries NO RFC 3463 ``5.x.x`` enhanced code — that shape is
      :func:`detect_hard_bounce_fact`'s territory exclusively (it is checked
      here for standalone correctness, not merely relied on via dispatch
      order — see ``tier0_marks.tier0_bounce_verdict_mark``'s docstring); and
    - a bare 550-559 SMTP reply code (:func:`find_bare_smtp_5xx_code`) OR a
      :data:`VERIFIED_NON_RFC_BOUNCE_VERDICTS` token
      (:func:`find_verified_bounce_verdict_token`) appears somewhere in the
      text.

    A ``4.x`` transient diagnostic, ``SmtpConnectionTimeout``, or any other
    unrecognized diagnostic never matches — it is left for the reasoning
    tiers, exactly like today.
    """
    emails = find_inline_emails(text or "")
    if len(emails) != 1:
        return None
    if find_hard_bounce_code(text or "") is not None:
        # Already RFC 3463-conforming — detect_hard_bounce_fact's territory.
        return None
    verdict = find_bare_smtp_5xx_code(text or "") or find_verified_bounce_verdict_token(
        text or ""
    )
    if verdict is None:
        return None
    diagnostic = next(
        (line.strip() for line in (text or "").splitlines() if verdict in line),
        verdict,
    )
    return BounceVerdictFact(
        identifier=emails[0], verdict=verdict, diagnostic=diagnostic
    )


def normalize_identifier(identifier: str) -> str:
    """Casefold + strip an email identifier for COMPARISON only.

    Never used to rewrite a stored value: an address is recorded exactly as
    it was observed, and matched case-insensitively (the domain half is
    case-insensitive per RFC 5321, and no real-world mail store this module
    talks to treats the local part as case-sensitive either — matching
    case-sensitively would silently mint a duplicate record for
    ``Alex@example.org``, which is the very failure athenaeum#850 is about).
    """
    return (identifier or "").strip().lower()


#: Domains whose addresses are ALWAYS service identifiers, regardless of
#: localpart (issue athenaeum#507). A ``…@group.calendar.google.com`` address is a Google
#: Calendar group id, not a person's contact address — migrating it off the page
#: (redacting the leaf, archiving it as "contact data") would corrupt a calendar
#: reference and lose no real PII. Matched by domain because the localpart is an
#: opaque calendar id.
SERVICE_ADDRESS_DOMAINS: frozenset[str] = frozenset(
    {
        "group.calendar.google.com",
    }
)

#: Exact ``localpart@domain`` pseudo-addresses that are service identifiers, not
#: contact data (issue athenaeum#507). ``git@github.com`` (and its GitLab/Bitbucket
#: siblings) is the SSH pseudo-user in a clone URL — email-*shaped* but a
#: transport identifier. Redacting it out of an entity page would damage a repo
#: reference; it is not a person's address, so nothing archival is lost by
#: leaving it in place.
SERVICE_ADDRESSES: frozenset[str] = frozenset(
    {
        "git@github.com",
        "git@gitlab.com",
        "git@bitbucket.org",
    }
)


def is_service_address(token: str) -> bool:
    """True when an email-shaped *token* is a SERVICE identifier, not contact data.

    The email/phone detectors (:func:`find_inline_emails`) are deliberately
    permissive — they match anything email-*shaped*. Some matches are transport
    or service identifiers rather than a person's address: an SSH clone-URL
    pseudo-user (``git@github.com``) or a Google Calendar group id
    (``…@group.calendar.google.com``). Migrating one would damage the page (a
    broken clone URL / calendar ref) while archiving no real PII. This is the
    EXPLICIT, auditable predicate the athenaeum#507 recursive frontmatter sweep consults
    before treating a detected address as migratable — the excluded set is the
    two named sources above, not a silent heuristic. Matching is
    case-insensitive on the whole address and on the domain.
    """
    normalized = token.strip().lower()
    if normalized in SERVICE_ADDRESSES:
        return True
    if is_joined_address(normalized):
        return False
    domain = normalized.rsplit("@", 1)[-1] if "@" in normalized else ""
    return domain in SERVICE_ADDRESS_DOMAINS
