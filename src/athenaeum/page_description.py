# SPDX-License-Identifier: Apache-2.0
"""One-line ``description:`` frontmatter for wiki pages (issue athenaeum#1324).

The per-turn recall hook injects up to three wiki page NAMES into every
prompt. A bare name does not tell the model whether the page is relevant, so
it has to ``recall`` each candidate to find out — the exact round-trip the
injection exists to avoid. The FTS5 index (:mod:`athenaeum.search`) already
carries a ``description`` column read from page frontmatter; what was
missing is the pages carrying one. Measured 2026-09-02 on the live corpus:
43 of 24,614 indexed pages had a non-empty ``description``.

This module owns the field end to end:

* :func:`split_description_line` — the Tier-3 create prompt now asks the
  writer for a leading ``Description: <one sentence>`` line ahead of the page
  body, in the SAME call that writes the body (no extra request per page).
  This parses it off; :func:`athenaeum.tiers.tier3_entity_from_text` is the
  caller.
* :func:`derive_description_from_body` — a deterministic, zero-LLM fallback:
  the page's opening paragraph, sentence-truncated. Used when the writer
  omits the line, and as the ``--mechanical`` backfill mode.
* :func:`build_description_report` / :func:`apply_description_backfill` —
  the resumable backfill over an existing tree, mirroring
  :mod:`athenaeum.memory_class_backfill` (athenaeum#996): dry-run by default,
  never overwrites a non-empty value, never fabricates frontmatter, textual
  single-line insertion so a second run is a byte-level no-op, batched LLM
  calls routed through the ``classify`` knob (Haiku-class by default) with
  ceiling enforcement and one spend-ledger row per batch.

**Shape invariant.** A description is ONE line, at most
:data:`DESCRIPTION_MAX_CHARS` characters, with no newlines, double quotes,
or backslashes — :func:`normalize_description` enforces it everywhere a value
enters. Two consumers depend on it: the hook's shell scanner reads the
frontmatter line-by-line, and the backfill writes the value as a YAML
double-quoted scalar without a YAML emitter.

Layering: L2 (domain logic over page text and the wiki tree). Imports
:mod:`athenaeum.models` for :func:`parse_frontmatter`; takes function-level
imports of the provider seam and the spend ledger, the convention
:mod:`athenaeum.memory_class_backfill` set. Imported by :mod:`athenaeum.tiers`
(L4) and ``_cmd_description`` (L5). Holds no argparse and prints nothing.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.ledger_records import count_by_reason
from athenaeum.models import has_unreadable_frontmatter, match_frontmatter, parse_frontmatter
from athenaeum.storage import BackendKeyError, ConflictError, dir_view, local

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

#: Hard cap on a description's length. The hook injects up to three of these
#: per prompt, so the field is a summary line, not an abstract.
DESCRIPTION_MAX_CHARS = 200

#: Pages per backfill LLM call. Batching amortizes the system prompt; the
#: per-page excerpt (below) keeps a batch of 20 well inside a small model's
#: comfortable input.
DEFAULT_BATCH_SIZE = 20

#: Body characters handed to the describer per page. The opening of a page
#: is what a one-line summary is made from; whole pages would multiply cost
#: for no better sentence.
_BODY_EXCERPT_CHARS = 1200

_DESCRIBE_MAX_TOKENS = 4096


#: The leading line the Tier-3 create prompt asks for. Tolerates markdown
#: bold around the label and either case, since writers vary.
_DESCRIPTION_LINE_RE = re.compile(
    r"^\s*(?:\*\*)?description(?:\*\*)?\s*:\s*(?P<value>.+?)\s*$", re.IGNORECASE
)

_HEADING_RE = re.compile(r"^\s*#{1,6}\s")
_FOOTNOTE_DEF_RE = re.compile(r"^\s*\[\^[^\]]+\]:")
_FOOTNOTE_REF_RE = re.compile(r"\[\^[^\]]+\]")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")
_EMPHASIS_RE = re.compile(r"[*_`]+")

_DESCRIBE_SYSTEM = """\
You write one-line summaries of knowledge-base pages for a search index.

For each page, write ONE sentence (at most 200 characters) saying what the
entity is and why it matters — the sentence a reader needs to decide whether
the page is relevant to their question without opening it.

Rules:
- Plain text only: no markdown, no quotes, no line breaks.
- Prefer the concrete over the generic ("Dutch fintech running a 2026 pilot
with Kromatic" beats "A company").
- Never include email addresses, phone numbers, or street addresses.
- Use only what the page says. Do not guess.
- Return an entry for EVERY page. When a page holds little more than a name,
a title, or a single fact, say exactly that — "Person page with only a
birthday on record; no role or affiliation known." is a correct answer, and
it lets a reader skip the page without opening it.

Return ONLY a JSON array, one object per input page, each
{"i": <the page's integer index>, "description": "<the sentence>"}.\
"""

_DESCRIBE_USER_TEMPLATE = """\
Summarize each page below. Return the JSON array described in the system \
prompt and nothing else.

{pages}\
"""


# --------------------------------------------------------------------------- #
# Value shape
# --------------------------------------------------------------------------- #


def _strip_contact_data(text: str) -> str:
    """*text* with every email address, then every phone number, cut out.

    Contact data must never land in an indexed summary field, whatever the
    source page carries. Page bodies are not screened before a description is
    made from them (a person page keeps its addresses in the body), and the LLM
    path's output is only instructed, not guaranteed, so the strip stays on
    both paths. What counts as an address or a number is the sensitivity
    registry's definition (:mod:`athenaeum.sensitivity`, athenaeum#3525), so
    this strip and the write seam cannot disagree on a value.
    """
    from athenaeum.sensitivity import email_matches, phone_matches, remove_matches

    text = remove_matches(text, email_matches(text))
    return remove_matches(text, phone_matches(text))


def normalize_description(value: object) -> str | None:
    """Coerce *value* to the one-line shape, or ``None`` if nothing usable.

    Collapses whitespace (including newlines) to single spaces, drops
    double quotes and backslashes (so the value can be written as a YAML
    double-quoted scalar without an emitter, and read back by a line-based
    scanner), scrubs contact data, and truncates on a word boundary to
    :data:`DESCRIPTION_MAX_CHARS`.
    """
    if not isinstance(value, str):
        return None
    text = value.replace('"', "'").replace("\\", "")
    text = "".join(ch for ch in text if ch >= " " or ch in "\t\n\r")
    text = " ".join(text.split())
    text = _strip_contact_data(text)
    text = " ".join(text.split()).strip(" -:;,'")
    if not text:
        return None
    if len(text) > DESCRIPTION_MAX_CHARS:
        from athenaeum.queue_privacy import cut_text

        # Not inside a street address, which could not be recognised after that.
        cut = cut_text(text, DESCRIPTION_MAX_CHARS - 1)
        if " " in cut:
            cut = cut[: cut.rfind(" ")]
        text = cut.rstrip(" ,;:-") + "…"
    return text


def split_description_line(text: str) -> tuple[str | None, str]:
    """Split a leading ``Description: …`` line off a Tier-3 create response.

    Returns ``(description, remainder)``. Only the FIRST non-blank line is
    considered, so a ``Description:`` that appears inside the body is left
    alone. The remainder has the line (and any blank lines after it)
    removed; when no such line leads the text, the description is ``None``
    and the remainder is *text* unchanged.
    """
    lines = text.split("\n")
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index >= len(lines):
        return None, text
    match = _DESCRIPTION_LINE_RE.match(lines[index])
    if match is None:
        return None, text
    description = normalize_description(match.group("value"))
    rest = index + 1
    while rest < len(lines) and not lines[rest].strip():
        rest += 1
    return description, "\n".join(lines[rest:])


def derive_description_from_body(body: str) -> str | None:
    """Deterministic fallback: the opening paragraph, sentence-truncated.

    Skips headings, footnote definitions, list markers and blank lines to
    find the first prose paragraph; strips markdown decoration and footnote
    references; keeps whole sentences while they fit the cap. Returns
    ``None`` when the body has no prose paragraph at all (a page that is
    only a heading and a table, say) — the caller must not synthesize one.
    """
    paragraph: list[str] = []
    for raw in body.split("\n"):
        line = raw.strip()
        if not line:
            if paragraph:
                break
            continue
        if _HEADING_RE.match(line) or _FOOTNOTE_DEF_RE.match(line):
            if paragraph:
                break
            continue
        if line.startswith(("|", "```", "<", "---")):
            if paragraph:
                break
            continue
        line = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", line)
        line = re.sub(r"^\[\s*[xX ]?\]\s*", "", line)
        paragraph.append(line)
    if not paragraph:
        return None
    text = " ".join(paragraph)
    text = _FOOTNOTE_REF_RE.sub("", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _WIKILINK_RE.sub(r"\1", text)
    text = _EMPHASIS_RE.sub("", text)
    text = " ".join(text.split())
    if not text:
        return None
    # Keep whole sentences while they fit; normalize_description handles the
    # word-boundary cut if even the first sentence is too long.
    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept = ""
    for sentence in sentences:
        candidate = f"{kept} {sentence}".strip()
        if kept and len(candidate) > DESCRIPTION_MAX_CHARS:
            break
        kept = candidate
    return normalize_description(kept)


# --------------------------------------------------------------------------- #
# Backfill over an existing tree
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PageOutcome:
    """What the backfill decided for one file, and why.

    ``description`` is the value that WOULD be (or was) written; ``None``
    for every skip. ``reason`` is a closed vocabulary the report groups by:
    ``mechanical`` / ``llm`` (assignments) and ``already-described`` /
    ``no-frontmatter`` / ``empty-frontmatter`` / ``unparseable-frontmatter`` /
    ``retired`` / ``thin-body`` / ``undecided`` (skips). The stale pass assigns
    ``stale`` and skips ``needs-a-person`` / ``restored-by-a-person`` /
    ``written-by-a-person`` / ``unsafe-edit``, and with a list ``not-listed`` /
    ``text-differs``.
    """

    path: Path
    description: str | None
    reason: str
    #: The value being replaced (:func:`build_stale_description_report` only).
    previous: str | None = None
    #: Why the stale pass left a page, and the history's held entries.
    why: str = ""
    held: str = ""
    source: str = ""
    #: The page's path below the wiki, as the stale pass and its list name it.
    page: str = ""

    @property
    def assigned(self) -> bool:
        return self.description is not None


@dataclass
class DescriptionReport:
    """Counts + per-page outcomes for one backfill pass.

    Holds every outcome, not just totals: a pass over ~25k pages is only
    reviewable if an operator can see WHICH pages a count refers to, and
    ``--dry-run`` is the review surface.
    """

    scanned: int = 0
    outcomes: list[PageOutcome] = field(default_factory=list)
    llm_calls: int = 0
    llm_available: bool = True

    def record(self, outcome: PageOutcome) -> None:
        self.outcomes.append(outcome)

    @property
    def assignments(self) -> list[PageOutcome]:
        return [o for o in self.outcomes if o.assigned]

    def counts_by_reason(self) -> dict[str, int]:
        return count_by_reason(self.outcomes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "assigned": len(self.assignments),
            "counts_by_reason": self.counts_by_reason(),
            "llm_calls": self.llm_calls,
            "llm_available": self.llm_available,
        }


def discover_wiki_pages(
    store: StorageFacade, names: dict[Path, str] | None = None
) -> list[Path]:
    """Every ``.md`` page under the store's wiki, sorted, infra ledgers excluded.

    With *names*, it is filled with each page's name below the wiki.
    """
    wiki_path = store.directory("wiki")
    found = {
        wiki_path / meta.key.name: meta.key.name
        for meta in dir_view(wiki_path).pages.list(hidden=True)
    }
    if names is not None:
        names.update(found)
    return sorted(found)


def _read(path: Path) -> str | None:
    try:
        data = dir_view(path.parent).pages.read(path.name)
        if data is None:
            raise FileNotFoundError(f"no such page: {path}")
        # Text-mode read, as ``Path.read_text`` did: universal newlines.
        return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (  # pragma: no cover - defensive
        OSError,
        UnicodeDecodeError,
        local.LocalRefusal,
        BackendKeyError,
    ) as exc:
        log.warning("description backfill: unreadable page %s: %s", path, exc)
        return None


def _triage_page(
    path: Path, text: str, *, include_retired: bool
) -> tuple[PageOutcome | None, dict[str, Any] | None, str]:
    """Decide whether *path* needs a description at all.

    Returns ``(outcome, meta, body)``. A non-``None`` outcome is a skip and
    the final word for this page; ``None`` means "candidate" and the caller
    decides the value.
    """
    match = match_frontmatter(text)
    if match is None:
        return PageOutcome(path, None, "no-frontmatter"), None, ""

    meta, body = parse_frontmatter(text)
    if not meta:
        reason = "empty-frontmatter" if not match.group(1).strip() else "unparseable-frontmatter"
        return PageOutcome(path, None, reason), None, ""

    existing = meta.get("description")
    if isinstance(existing, str) and existing.strip():
        return PageOutcome(path, None, "already-described"), None, ""

    if not include_retired and bool(meta.get("retired")):
        return PageOutcome(path, None, "retired"), None, ""

    if derive_description_from_body(body) is None:
        # No prose paragraph at all (a heading plus a source footnote is the
        # common shape: CRM-export person stubs). There is nothing for either
        # mode to summarize, and the model correctly declines such pages —
        # but re-asking them on every pass would burn tokens and, under
        # ``limit``, clog the window with stubs ahead of pages that CAN be
        # described. Skipped and counted instead. Live corpus 2026-09-03: 539
        # of the first 1,500 candidates were this shape.
        return PageOutcome(path, None, "thin-body"), None, ""

    return None, meta, body.strip()


def _render_batch(items: list[tuple[int, Path, dict[str, Any], str]]) -> str:
    blocks = []
    for index, path, meta, body in items:
        name = meta.get("name") or path.stem
        page_type = meta.get("type") or "(none)"
        excerpt = body[:_BODY_EXCERPT_CHARS] or "(empty)"
        blocks.append(f"[{index}] name: {name}\n    type: {page_type}\n    body: {excerpt}")
    return "\n\n".join(blocks)


def describe_pages(
    candidates: list[tuple[Path, dict[str, Any], str]],
    *,
    client: Any,
    config: dict[str, Any] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    store: StorageFacade | None = None,
) -> tuple[dict[Path, str], int]:
    """Describe *candidates* in batched LLM calls. Returns ``(decisions, calls)``.

    Pages the model omits or answers unusably are absent from ``decisions``;
    the caller reports them ``undecided``. A batch left unprocessed because
    the spend ceiling tripped lands in the same bucket. Routed through the
    ``classify`` knob — a Haiku-class summarization sibling of the Tier-2
    classifier — so an operator can pin this pass to a backend without a new
    config key (the precedent :mod:`athenaeum.memory_class_backfill` set).
    One spend-ledger row per batch; the ceiling is checked BEFORE each batch
    against this call's cumulative usage.
    """
    from athenaeum import push_metrics, spend
    from athenaeum.json_utils import extract_json_array
    from athenaeum.models import TokenUsage
    from athenaeum.provider import (
        resolve_max_tokens,
        resolve_provider,
        resolve_thinking,
        response_text,
    )
    from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL, resolve_model

    decisions: dict[Path, str] = {}
    calls = 0
    if not candidates:
        return decisions, calls

    model = resolve_model("classify", "ATHENAEUM_CLASSIFY_MODEL", DEFAULT_CLASSIFY_MODEL, config)
    max_tokens = resolve_max_tokens(
        "classify", "ATHENAEUM_CLASSIFY_MAX_TOKENS", _DESCRIBE_MAX_TOKENS, config
    )
    thinking = resolve_thinking("classify", "ATHENAEUM_CLASSIFY_THINKING", "disabled", config)
    provider = resolve_provider(config, knob="classify")
    session_id = push_metrics.resolve_session_id() or None
    run_usage = TokenUsage()

    step = max(1, batch_size)
    for start in range(0, len(candidates), step):
        chunk = candidates[start : start + step]
        items = [(offset, path, meta, body) for offset, (path, meta, body) in enumerate(chunk)]

        _ceiling = spend.ceiling_tripped(run_usage, provider=provider, config=config)
        if _ceiling is not None:
            log.warning(
                "description backfill: spend ceiling reached (%s) — stopping early "
                "at offset %d; %d page(s) left undecided",
                _ceiling,
                start,
                len(candidates) - start,
            )
            break

        try:
            response = client.messages.create(
                model=model,
                max_tokens=max_tokens,
                thinking=thinking,
                system=_DESCRIBE_SYSTEM,
                messages=[
                    {
                        "role": "user",
                        "content": _DESCRIBE_USER_TEMPLATE.format(pages=_render_batch(items)),
                    }
                ],
            )
        except Exception as exc:  # noqa: BLE001 — one batch must not kill the pass
            log.warning(
                "description backfill: batch at offset %d failed (%s): %s",
                start,
                exc.__class__.__name__,
                exc,
            )
            continue
        calls += 1

        _usage = getattr(response, "usage", None)
        if _usage is not None:
            _counts = (
                int(getattr(_usage, "input_tokens", 0) or 0),
                int(getattr(_usage, "output_tokens", 0) or 0),
                int(getattr(_usage, "cache_creation_input_tokens", 0) or 0),
                int(getattr(_usage, "cache_read_input_tokens", 0) or 0),
            )
            run_usage.add(*_counts, model=model, knob="classify")
            batch_usage = TokenUsage()
            batch_usage.add(*_counts, model=model, knob="classify")
            spend.record_spend(
                batch_usage,
                run_type=spend.RUN_TYPE_DESCRIPTION_BACKFILL,
                provider=provider,
                session_id=session_id,
                config=config,
                store=store,
            )

        parsed = extract_json_array(response_text(response)) or []
        for record in parsed:
            if not isinstance(record, dict):
                continue
            raw_index = record.get("i")
            if not isinstance(raw_index, int) or not 0 <= raw_index < len(chunk):
                continue
            value = normalize_description(record.get("description"))
            if value is None:
                continue
            decisions[chunk[raw_index][0]] = value

    return decisions, calls


def build_description_report(
    store: StorageFacade,
    *,
    mechanical: bool = False,
    client: Any = None,
    config: dict[str, Any] | None = None,
    include_retired: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    limit: int | None = None,
) -> DescriptionReport:
    """Scan the store's wiki and decide a description for every eligible page.

    *mechanical* derives every value with :func:`derive_description_from_body`
    and makes zero LLM calls. Otherwise candidates go to :func:`describe_pages`
    through *client*. *limit* caps the number of candidates decided in this
    pass (pages beyond it are reported ``undecided``), which together with
    the already-described skip makes repeated runs a resumable drain.
    Nothing is written here; :func:`apply_description_backfill` is the only
    writer, so ``--dry-run`` is this function called alone.
    """
    report = DescriptionReport()
    candidates: list[tuple[Path, dict[str, Any], str]] = []
    overflow: list[Path] = []

    for path in discover_wiki_pages(store):
        text = _read(path)
        if text is None:
            continue
        report.scanned += 1
        outcome, meta, body = _triage_page(path, text, include_retired=include_retired)
        if outcome is not None:
            report.record(outcome)
            continue
        assert meta is not None
        if limit is not None and len(candidates) >= limit:
            overflow.append(path)
            continue
        candidates.append((path, meta, body))

    for path in overflow:
        report.record(PageOutcome(path, None, "undecided"))

    if not candidates:
        return report

    if mechanical:
        for path, _meta, body in candidates:
            value = derive_description_from_body(body)
            report.record(PageOutcome(path, value, "mechanical" if value else "undecided"))
        return report

    if client is None:
        report.llm_available = False
        for path, _meta, _body in candidates:
            report.record(PageOutcome(path, None, "undecided"))
        return report

    decisions, calls = describe_pages(
        candidates, client=client, config=config, batch_size=batch_size, store=store
    )
    report.llm_calls = calls
    for path, _meta, _body in candidates:
        value = decisions.get(path)
        report.record(PageOutcome(path, value, "llm" if value else "undecided"))
    return report


def insert_description(text: str, description: str) -> str | None:
    """Return *text* with a ``description:`` line appended to its frontmatter.

    ``None`` when *text* has no frontmatter block — the caller skips, never
    synthesizes one. Textual insertion touching no other byte, so a second
    run is a no-op at the byte level. The value is normalized first and
    written as a YAML double-quoted scalar; normalization guarantees it
    contains no double quote, backslash, or newline, so no emitter is needed
    and the index's line scanner reads it back verbatim.
    """
    match = match_frontmatter(text)
    if match is None or has_unreadable_frontmatter(text):
        return None
    value = normalize_description(description)
    if value is None:
        return None
    end = match.end(1)
    newline = "\r\n" if "\r\n" in text[: match.end()] else "\n"
    return f'{text[:end]}{newline}description: "{value}"{text[end:]}'


# --------------------------------------------------------------------------- #
# A description that opens with a job the page's history says has ended
# (athenaeum#4290)
# --------------------------------------------------------------------------- #

#: Where the first replaced description is kept, so it can be restored.
PREVIOUS_FIELD = "description_previous"

#: The ``field_sources.description`` value this pass stamps.
STALE_SOURCE = "script:description-backfill-stale"

#: How many held jobs a new description names.
_MAX_JOBS = 2

_LEGAL_SUFFIX = (
    r"(?:inc|llc|ltd|limited|incorporated|gmbh|corp|corporation|co|plc|ag|sa|bv)"
)
#: What separates the everyday part of a history name from the rest of it.
_NAME_BREAK_RE = re.compile(rf" - |,| \|| \(|,? {_LEGAL_SUFFIX}\.?$", re.IGNORECASE)
#: All that may follow the organisation of a description that is replaced: a
#: legal suffix, then an end mark, or an importer's count of meetings.
_REST_RE = re.compile(
    rf"(?:,? {_LEGAL_SUFFIX}\b\.?)?"
    r"(?:[.!]?|(?P<meetings> with \d+ meetings?(?: and \d+ emails? exchanged)?"
    r" in \d+ months?(?: prior to [a-z]+ \d{4})?)\.?)",
    re.IGNORECASE,
)
#: ``field_sources`` / ``source`` types that name a script or a model.
_MACHINE_SOURCES = frozenset({"script", "claude", "agent-observed", "api", "apollo"})
#: A title that is a role beside a job rather than a job.
_SIDE_ROLE_RE = re.compile(
    r"\b(?:board|trustee|advisor|adviser|advisory|member|volunteer)\b", re.IGNORECASE
)


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _names(text: str, organisation: str) -> bool:
    """Whether *text* names *organisation*, as whole words, in any case."""
    pattern = rf"(?<![\w-]){re.escape(organisation.casefold())}(?![\w-])"
    return re.search(pattern, text.casefold()) is not None


def _short_names(organisation: str) -> list[str]:
    """*organisation* and each shorter form of it that ends at a separator or
    before a legal suffix, longest first."""
    found = [organisation]
    found += [organisation[: m.start()].strip() for m in _NAME_BREAK_RE.finditer(organisation)]
    return sorted({f for f in found if f}, key=len, reverse=True)


def _history(meta: dict[str, Any]) -> list[dict[str, Any]]:
    history = meta.get("apollo_employment_history")
    return [e for e in history if isinstance(e, dict)] if isinstance(history, list) else []


def _organisations(meta: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """``(ended, held)`` organisations of the history, keyed by casefold name.

    Ended means every entry for the name says ``current: false``; held means one
    says ``current: true``. A name that says neither is in neither.
    """
    states: dict[str, list[object]] = {}
    written: dict[str, str] = {}
    for entry in _history(meta):
        organisation = _text(entry.get("organization_name"))
        if organisation:
            written.setdefault(organisation.casefold(), organisation)
            states.setdefault(organisation.casefold(), []).append(entry.get("current"))
    ended = {k: written[k] for k, v in states.items() if all(s is False for s in v)}
    held = {k: written[k] for k, v in states.items() if any(s is True for s in v)}
    return ended, held


def _ended_opening(description: str, meta: dict[str, Any]) -> bool:
    """Whether *description* is no more than a job at an ended organisation.

    Known shapes only: ``[<page name> is [a|an|the]] <title> at <organisation>``
    with a title the history gives for that organisation, or any title followed
    by an importer's count of meetings.
    """
    text = " ".join(description.split())
    ended, held = _organisations(meta)
    held_forms = {s.casefold() for name in held.values() for s in _short_names(name)}
    name = _text(meta.get("name"))
    for at in re.finditer(r" at ", text):
        title, after = text[: at.start()], text[at.end() :]
        said = {title.casefold()}
        lead = f"{name} is ".casefold()
        if name and title.casefold().startswith(lead):
            rest_of_title = title[len(lead) :].casefold()
            said = {rest_of_title, re.sub(r"^(?:a|an|the) ", "", rest_of_title)}
        for key, organisation in ended.items():
            titles = {
                _text(e.get("title")).casefold()
                for e in _history(meta)
                if _text(e.get("organization_name")).casefold() == key
            } - {""}
            for form in _short_names(organisation):
                if form.casefold() in held_forms or not after.casefold().startswith(
                    form.casefold()
                ):
                    continue
                rest = _REST_RE.fullmatch(after[len(form) :])
                if title and rest and (rest.group("meetings") or said & titles):
                    return True
    return False


def names_ended_employer(meta: dict[str, Any]) -> bool:
    """Whether the description names, anywhere, an organisation that has ended."""
    description = meta.get("description")
    if not isinstance(description, str):
        return False
    ended, held = _organisations(meta)
    held_forms = {s.casefold() for name in held.values() for s in _short_names(name)}
    return any(
        _names(" ".join(description.split()), form)
        for name in ended.values()
        for form in _short_names(name)
        if form.casefold() not in held_forms
    )


def _held_entries(meta: dict[str, Any]) -> list[dict[str, Any]]:
    """The history entries that say a job is held now, newest start first.

    One with an ``end_date``, or a start still to come, is not held.
    """
    today = date.today().isoformat()
    held = [
        e
        for e in _history(meta)
        if e.get("current") is True
        and not str(e.get("end_date") or "").strip()
        and str(e.get("start_date") or "")[:10] <= today
    ]
    return sorted(held, key=lambda e: str(e.get("start_date") or ""), reverse=True)


def _same_organisation(one: str, other: str) -> bool:
    return bool(
        {s.casefold() for s in _short_names(one)} & {s.casefold() for s in _short_names(other)}
    )


def _judge(meta: dict[str, Any]) -> tuple[str | None, str]:
    """``(replacement, "")``, or ``(None, why it is left to a person)``."""
    description = meta.get("description")
    if not isinstance(description, str) or not _ended_opening(description, meta):
        return None, "not a known shape"
    jobs: dict[tuple[str, str], str] = {}
    organisations: list[str] = []
    titles: list[str] = []
    employer: tuple[str, str] | None = None
    company = _text(meta.get("current_company"))
    for entry in _held_entries(meta):
        title = _text(entry.get("title"))
        organisation = _text(entry.get("organization_name"))
        if title and organisation:
            organisations.append(organisation)
            key = (title.casefold(), _short_names(organisation)[-1].casefold())
            titles.append(title)
            jobs.setdefault(key, f"{title} at {organisation}")
            if employer is None and company and _same_organisation(company, organisation):
                employer = key
    if not jobs:
        return None, "no held job to name"
    if company and employer is None:
        return None, "current company is not among the held jobs"
    if not company and all(_SIDE_ROLE_RE.search(t) for t in titles):
        return None, "only board, advisory, member or volunteer roles are held"
    ordered = list(jobs.values())
    if employer is not None:
        # The job at the current company leads, however new the side roles are.
        ordered.remove(jobs[employer])
        ordered.insert(0, jobs[employer])
    value = "; ".join(ordered[:_MAX_JOBS]).rstrip(".") + "."
    if normalize_description(value) != value or _ended_opening(value, meta):
        return None, "the new text would be cut or altered"
    return value, ""


def current_role_description(meta: dict[str, Any]) -> str | None:
    """The description that should replace *meta*'s stale one, or ``None``.

    Only a known shape is replaced (:func:`_ended_opening`), with the jobs the
    history says are held. No model is asked.
    """
    return _judge(meta)[0]


def _description_source(meta: dict[str, Any]) -> object:
    """``field_sources.description``, else the page's ``source:``."""
    fields = meta.get("field_sources")
    if isinstance(fields, dict) and "description" in fields:
        return fields["description"]
    return meta.get("source")


def _left_alone(meta: dict[str, Any]) -> str | None:
    """Why a stale description is nevertheless not this pass's to change."""
    previous = meta.get(PREVIOUS_FIELD)
    if previous and meta.get("description") == previous:
        return "restored-by-a-person"
    fields = meta.get("field_sources")
    if fields is not None and not isinstance(fields, dict):
        return "written-by-a-person"
    source = _description_source(meta)
    if source is None or source == "":
        return None
    if isinstance(source, str):
        kind, colon, _ref = source.partition(":")
        if colon and kind in _MACHINE_SOURCES:
            return None
    return "written-by-a-person"


def _with_source(lines: list[str], newline: str) -> list[str] | None:
    """Frontmatter *lines* (endings kept) with ``field_sources.description`` set."""
    stamp = f'description: "{STALE_SOURCE}"'
    for index, line in enumerate(lines):
        if not line.startswith("field_sources:"):
            continue
        if line.rstrip() != "field_sources:":
            return None  # written inline; a textual edit would not be safe
        end = index + 1
        while end < len(lines) and (not lines[end].strip() or lines[end][:1] in (" ", "\t")):
            end += 1
        children = lines[index + 1 : end]
        indent = next((c[: len(c) - len(c.lstrip())] for c in children if c.strip()), "  ")
        kept: list[str] = []
        skipping = False
        for child in children:
            if skipping and child[: len(indent) + 1] in (f"{indent} ", f"{indent}\t"):
                continue
            skipping = child.startswith(f"{indent}description:")
            if not skipping:
                kept.append(child)
        return [*lines[: index + 1], f"{indent}{stamp}{newline}", *kept, *lines[end:]]
    return [*lines, f"field_sources:{newline}", f"  {stamp}{newline}"]


def replace_description(text: str, new: str) -> str | None:
    """Return *text* with its description replaced by *new*.

    The first replaced value is kept in :data:`PREVIOUS_FIELD` and the field's
    source is recorded. Line endings and every byte of the body are kept.
    ``None`` unless the result reads back with only those three changed.
    """
    match = match_frontmatter(text)
    if match is None:
        return None
    before, _ = parse_frontmatter(text)
    old = before.get("description") if before else None
    fields = before.get("field_sources", {}) if before else None
    if not isinstance(old, str) or not isinstance(fields, dict):
        return None
    newline = "\r\n" if "\r\n" in text[: match.end()] else "\n"
    block = match.group(1).rstrip("\r")
    lines = [line.rstrip("\r\n") + newline for line in block.split("\n")]
    kept: list[str] = []
    at: int | None = None
    skipping = False
    for line in lines:
        if skipping and (not line.strip() or line[:1] in (" ", "\t")):
            continue  # the rest of a folded or block value
        is_description = line.startswith("description:")
        # An empty previous value is rewritten as though it were not there.
        skipping = is_description or (
            not before.get(PREVIOUS_FIELD) and line.startswith(f"{PREVIOUS_FIELD}:")
        )
        if is_description:
            at = len(kept)
        elif not skipping:
            kept.append(line)
    if at is None:
        return None
    replacement = [f'description: "{new}"{newline}']
    if not before.get(PREVIOUS_FIELD):
        replacement.append(f"{PREVIOUS_FIELD}: {json.dumps(old, ensure_ascii=False)}{newline}")
    kept[at:at] = replacement
    stamped = _with_source(kept, newline)
    if stamped is None:
        return None
    end = match.start(1) + len(block)
    updated = text[: match.start(1)] + "".join(stamped).removesuffix(newline) + text[end:]
    expected = {
        **before,
        "description": new,
        PREVIOUS_FIELD: before.get(PREVIOUS_FIELD) or old,
        "field_sources": {**fields, "description": STALE_SOURCE},
    }
    after, body = parse_frontmatter(updated)
    if after != expected or body != parse_frontmatter(text)[1]:
        return None
    return updated


def _read_exact(path: Path) -> str | None:
    """*path*'s text with its line endings as they are on disk."""
    try:
        data = dir_view(path.parent).pages.read(path.name)
        return None if data is None else data.decode("utf-8")
    except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError) as exc:
        log.warning("description backfill: unreadable page %s: %s", path, exc)
        return None


def _skipped(meta: dict[str, Any], include_retired: bool) -> bool:
    if include_retired:
        return False
    return bool(meta.get("retired")) or meta.get("status") == "folded"


def build_stale_description_report(
    store: StorageFacade,
    *,
    include_retired: bool = False,
    limit: int | None = None,
    only: dict[str, str | None] | None = None,
) -> DescriptionReport:
    """Scan the wiki for descriptions that name an ended employer.

    ``stale`` pages are the ones :func:`current_role_description` replaces;
    every other page that names one is recorded ``needs-a-person``. With *only*
    (path below the wiki to the approved new text, or ``None`` for any), a page not
    in it, or that would now get another text, is not ``stale``. Writes nothing.
    """
    report = DescriptionReport()
    names: dict[Path, str] = {}
    for path in discover_wiki_pages(store, names):
        page = names[path]
        text = _read_exact(path)
        if text is None:
            continue
        report.scanned += 1
        meta, _body = parse_frontmatter(text)
        if not meta or _skipped(meta, include_retired) or not names_ended_employer(meta):
            continue
        previous = str(meta["description"])
        value, why = _judge(meta)
        if value is None:
            reason = "needs-a-person"
        elif (left := _left_alone(meta)) is not None:
            reason, value = left, None
            why = (
                "restored by a person"
                if left == "restored-by-a-person"
                else "written by a person or an unknown source"
            )
        elif only is not None and page not in only:
            reason, value, why = "not-listed", None, "not in the list"
        elif only is not None and only[page] not in (None, value):
            reason, value, why = (
                "text-differs",
                None,
                f"would now get {value!r}, not the listed text",
            )
        elif replace_description(text, value) is None:
            reason, value, why = "unsafe-edit", None, "cannot be edited safely"
        elif limit is not None and len(report.assignments) >= limit:
            reason, value, why = "undecided", None, "past --limit"
        else:
            reason = "stale"
        held = "; ".join(
            f"{_text(e.get('title'))} at {_text(e.get('organization_name'))}"
            for e in _history(meta)
            if e.get("current") is True
        )
        source = _description_source(meta)
        report.record(
            PageOutcome(
                path,
                value,
                reason,
                previous=previous,
                why=why,
                held=held or "none",
                source="none" if source in (None, "") else " ".join(str(source).split()),
                page=page,
            )
        )
    return report


def apply_stale_descriptions(report: DescriptionReport) -> tuple[int, list[str]]:
    """Write every replacement in *report*: ``(files changed, failures)``.

    Each page is checked again as it is now, so one that changed since the scan
    and no longer gets the reported text stays as it is. It, and a page that
    cannot be written, is named in the failures and the rest are still done.
    """
    changed = 0
    failed: list[str] = []
    for outcome in report.assignments:
        text = _read_exact(outcome.path)
        if text is None:
            failed.append(f"{outcome.page}: cannot be read")
            continue
        meta, _body = parse_frontmatter(text)
        value = current_role_description(meta) if meta and not _left_alone(meta) else None
        # Only the text that was reported is written.
        updated = (
            replace_description(text, value) if value and value == outcome.description else None
        )
        if updated is None:
            failed.append(f"{outcome.page}: changed since it was checked")
            continue
        try:
            dir_view(outcome.path.parent).pages.put(outcome.path.name, updated.encode("utf-8"))
        except (OSError, local.LocalRefusal, BackendKeyError, ConflictError) as exc:
            failed.append(f"{outcome.page}: {exc}")
            continue
        changed += 1
    return changed, failed


def apply_description_backfill(report: DescriptionReport) -> int:
    """Write every assignment in *report*. Returns the number of files changed.

    Re-checks each file's frontmatter at write time rather than trusting the
    scan: a page that gained a description between scan and write must not
    be overwritten.
    """
    changed = 0
    for outcome in report.assignments:
        text = _read(outcome.path)
        if text is None:
            continue
        meta, _body = parse_frontmatter(text)
        existing = meta.get("description")
        if isinstance(existing, str) and existing.strip():
            continue
        updated = insert_description(text, outcome.description or "")
        if updated is None or updated == text:
            continue
        dir_view(outcome.path.parent).pages.put(outcome.path.name, updated.encode("utf-8"))
        changed += 1
    return changed


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DESCRIPTION_MAX_CHARS",
    "DescriptionReport",
    "PageOutcome",
    "PREVIOUS_FIELD",
    "STALE_SOURCE",
    "apply_description_backfill",
    "apply_stale_descriptions",
    "build_stale_description_report",
    "current_role_description",
    "names_ended_employer",
    "replace_description",
    "build_description_report",
    "derive_description_from_body",
    "describe_pages",
    "discover_wiki_pages",
    "insert_description",
    "normalize_description",
    "split_description_line",
]
