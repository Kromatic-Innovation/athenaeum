# SPDX-License-Identifier: Apache-2.0
"""Leakage guard for the eval fixture data under ``tests/evals/data/`` and
``tests/fixtures/recorded/``.

Distinct from ``test_corpus_pii_lint.py``, which gates the *live* knowledge
corpus for inline contact data (athenaeum#495). This module gates the
hand-authored and generated eval fixtures for content borrowed from -- or
colliding with -- a real knowledge tree. Same word, two corpora -- see
``tests/evals/data/corpus/README.md``.

Runs in the DEFAULT suite -- offline, no network, no API key -- so a fixture
that quotes real content fails an ordinary PR rather than waiting for a
metered eval run. athenaeum is a public repository; every fixture here is
public or public-bound.

**Scope (issue athenaeum#1496).** Originally this module scanned only the
synthetic generated corpus under ``tests/evals/data/corpus/``. That left
every OTHER fixture directory (``classify/``, ``detector/``, ``merge/``,
``recall/`` + its ``wiki/`` pages, ``resolver/``, ``write_tier_compare/`` --
all hand-authored, not generated) unguarded, which is exactly how the
"Meridian Advisory" fictional consultancy and several real SaaS vendor names
(Notion, Heroku, WeWork, Airtable, Zendesk, Google Sheets/Docs) sat committed
and unchecked despite this module's own existence: a guard that only
inspects the directory built to satisfy it is not a guard over the
fixtures. ``_corpus_blobs()`` below now walks the whole eval data root
(``tests/evals/harness.EVAL_DATA_ROOT``, which contains ``corpus/`` as one
subdirectory among several) AND ``tests/fixtures/recorded/**/*.json`` (the
recorded live-model responses, which mirror the case text and are exactly
the path by which a leak could re-enter behind this guard even with the
case text itself clean) -- so every committed fixture directory is in
scope, not only the synthetic corpus, and not only the case-authoring side.

The denylist of real proper nouns is read from the local knowledge tree AT
LINT TIME and never written to disk. A committed denylist of real names would
itself be the leak it exists to prevent -- the same "safety artifact living in
the same namespace as the thing it certifies" failure mode this workspace has
been bitten by before.

With no local knowledge tree present the denylist check SKIPS LOUDLY rather
than passing silently, so an outside contributor's suite still runs while a
maintainer's still checks. A silent pass would be worse than no check: it
would report safety it never established.

The three tests that call ``_knowledge_wiki()`` carry
``@pytest.mark.reads_live_knowledge_tree`` -- the declared opt-in
``tests/fixtures/default_root_guard.py`` requires before letting any test
open a path under the real default knowledge root (athenaeum#2183). That
guard forbids ACCIDENTAL contact with the live deployment; these reads are
this module's documented, load-bearing purpose, not an accident.
"""

from __future__ import annotations

import os
import re
import sys
from functools import lru_cache
from pathlib import Path

import pytest
import yaml

from athenaeum.pii import scan_corpus_pii
from athenaeum.storage import close_facade, open_facade
from tests.evals.corpus import CORPUS_ROOT, build_corpus, generate_core_observations
from tests.evals.harness import EVAL_DATA_ROOT, RECORDED_ROOT
from tests.evals.rollout import materialize_native_memory


def _scan_folder(folder: Path, open_test_store):
    """``scan_corpus_pii`` over a materialized folder, through a real store.

    A ``wiki/`` or ``raw/`` folder is a real store's default location. Any other folder
    name (the native-memory store is ``memory/``) is declared as a surface of its own, so
    the scan still reads exactly that folder.
    """
    if folder.name in ("wiki", "raw"):
        res = open_test_store.for_directory(folder)
        return scan_corpus_pii(res.store, location=res.location)
    config = {
        "storage": {
            "history": "none",
            "adapters": {folder.name: {"backing_store": "markdown", "surface_root": folder.name}},
        }
    }
    store = open_facade(config, folder.parent, create=True)
    try:
        return scan_corpus_pii(store, location=folder.name)
    finally:
        close_facade(store)


# What counts as an identity worth guarding.
#
# A real knowledge tree titles pages with ordinary English nouns ("",
# "onboarding", "pricing") as readily as with real names. Those titles are not
# identities, and treating them as leaks makes the check fire constantly on
# nothing -- and a noisy guard is a guard somebody switches off. The first run
# of this test failed on exactly that: the word "retention".
#
# So the rule is about SHAPE, not a growing list of exceptions:
#   * multi-word names are always checked -- a person's full name, an org's
#     two-word name; that is where people and orgs live
#   * single tokens are checked unless they are common English words, since a
#     lowercase single-token identity (a repo or product name) is precisely
#     the case this corpus exists to test
# 4, not 5: several four-character surnames were live in this corpus and each
# collided with a real person page. A five-character floor excluded exactly
# the class of short surname most likely to collide.
_MIN_NAME_LEN = 4

#: A trailing bare number ("gate 1", "phase 2", "step 3") names a generic,
#: numbered label -- not a person or an org -- so it is excluded from the
#: multi-word denylist below even though it passes the length/space shape
#: rule (athenaeum#2256: a real wiki page titled "Gate 1" made the denylist
#: check flag the unrelated phrase "Gate 1" in
#: tests/evals/data/probe_subject_scope_containment.py's own prose as a
#: leaked real name). Scoped narrowly to a TRAILING digit group so a genuine
#: multi-word capitalised name with no number is untouched.
_TRAILING_NUMBER = re.compile(r"\s\d+$")

#: Common English words that appear as real page titles but identify nobody.
#: Not an exception list to append to per failure -- if a new false positive
#: is an ordinary English word it belongs here; if it is not, it is a leak.
_COMMON_WORDS = frozenset(
    """
    about above after agent agenda alias analysis annual answer approach
    archive article assets audience audit backlog backup billing branch budget
    build cache calendar capacity change channel charter checklist claims
    client cohort compare config context contract cutover daily dashboard
    decision default delivery deploy design digest domain draft during effort
    email engine entity every example expense export feature filter finance
    first format forward funnel future growth handbook hiring
    holiday impact income index insight intake invoice issue journey launch
    layout leave ledger legal lifecycle margin market meeting memory metric
    migration mission model month notes object offsite onboarding
    office allowance cadence threshold current former address standup
    output overview owner partner payment payroll pipeline planning playbook
    pricing principle priority process product profile program project
    proposal quality quarter queue rating record refund release
    remote report request research retention retro review router runbook
    salary sample schedule scope search service
    session since skill source sprint staffing standup status storage
    strategy stream summary support survey system taxonomy template
    testing their there these thing third those threshold timeline tooling
    traffic transfer under until update upgrade usage vendor version
    vision weekly where which while whose workflow would
    """.split()
)


def _knowledge_wiki() -> Path | None:
    root = Path(os.environ.get("ATHENAEUM_KNOWLEDGE_ROOT", Path.home() / "knowledge"))
    wiki = root / "wiki"
    return wiki if wiki.is_dir() else None


#: Page types whose `name` identifies somebody or something real. A page
#: titled "", "" or "here" is a topic note, not an
#: identity; including those made the untruncated scan fire on ordinary
#: English and would have got it switched off within a week.
_ENTITY_TYPES = frozenset({"person", "company", "project", "tool"})
_ENTITY_TYPE_LINE = re.compile(
    r"^type:\s*[\"']?(?:" + "|".join(sorted(_ENTITY_TYPES)) + r")[\"']?\s*$",
    re.MULTILINE,
)
_NAME_LINE = re.compile(r"^name:\s*(.+?)\s*$", re.MULTILINE)


@lru_cache(maxsize=4)
def _iter_frontmatter(wiki: Path) -> "tuple[dict, ...]":
    """Every page's frontmatter. The WHOLE tree -- no sampling, no limit.

    An earlier version took ``sorted(...)[:4000]``. Because pages are named by
    hex uid, that slice was not a random sample but "uids beginning 0, 1 or 2"
    -- 15% of the tree, deterministically the same 15% every run. Both leakage
    checks passed on a corpus that did contain a real person's surname and a
    real brand, because those pages sorted past the cutoff. A guarantee
    established by truncation is not a guarantee.

    Measured at 0.9s for 25,487 files, so the limit bought nothing it cost.

    Cached: both checks read the same scan, so the tree is walked once per
    session rather than once per test.
    """
    out: list[dict] = []
    for path in wiki.rglob("*.md"):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not text.startswith("---"):
            continue
        end = text.find("\n---", 3)
        if end == -1:
            continue
        block = text[3:end]
        if not _ENTITY_TYPE_LINE.search(block):
            continue
        # Regex extraction, not yaml.safe_load: parsing 25k frontmatter blocks
        # costs ~60s and dominated the whole offline suite. Only `name` and
        # `aliases` are ever read, and both are simple scalars/lists here, so
        # a parser is not earning its cost.
        name = _NAME_LINE.search(block)
        entry: dict = {"name": name.group(1).strip().strip("\"'") if name else None}
        aliases: list[str] = []
        block_lines = block.splitlines()
        for i, line in enumerate(block_lines):
            if line.rstrip() == "aliases:":
                for follow in block_lines[i + 1 :]:
                    stripped = follow.strip()
                    if not stripped.startswith("- "):
                        break
                    aliases.append(stripped[2:].strip().strip("\"'"))
                break
        entry["aliases"] = aliases
        out.append(entry)
    return tuple(out)


def _real_entity_name_tokens(wiki: Path) -> set[str]:
    """Individual word tokens from the names of real PEOPLE, ORGS and PROJECTS.

    Tokenised, not whole-phrase: a real person's full name must be able to
    collide with a fixture character sharing only their surname, and a real
    two-word company name with a fixture that reuses one of its words.
    Whole-phrase matching made every such collision structurally invisible,
    which is how a real surname ended up as the corpus's central cast name.

    Real examples are deliberately NOT quoted here. This file is public, and
    naming the real person in a comment explaining why we stopped naming them
    would reproduce the leak inside its own fix -- which is exactly what
    happened once in the corpus README before the path lint's glob was widened
    to see .md files.

    Restricted to entity-typed pages so the set stays selective -- these are
    the names that identify somebody, as opposed to every word in the tree.
    """
    tokens: set[str] = set()
    for front in _iter_frontmatter(wiki):
        values = [front.get("name")]
        aliases = front.get("aliases")
        if isinstance(aliases, list):
            values.extend(aliases)
        for value in values:
            if isinstance(value, str):
                tokens.update(w for w in re.findall(r"[a-z][a-z'-]{2,}", value.lower()))
    return tokens


def _real_proper_nouns(wiki: Path) -> set[str]:
    """Collect ``name``/``aliases`` values from real wiki frontmatter.

    Frontmatter only, deliberately -- names are the leak that matters and the
    one extractable precisely. Scanning bodies would return mostly prose and
    drown the signal in false positives.
    """
    names: set[str] = set()
    for front in _iter_frontmatter(wiki):
        candidates = [front.get("name")]
        aliases = front.get("aliases")
        if isinstance(aliases, list):
            candidates.extend(aliases)
        for value in candidates:
            if not isinstance(value, str):
                continue
            cleaned = value.strip().lower()
            if len(cleaned) < _MIN_NAME_LEN or " " not in cleaned:
                # MULTI-WORD ONLY, deliberately. A single-token entity name is
                # indistinguishable from an ordinary English word without a
                # dictionary -- real entity pages here are named "Ford",
                # "Target", "Analytics", "Knowledge" -- so checking them here
                # produced a wall of false positives, and suppressing them with
                # a hand-maintained word list silently hid real companies
                # ("Target" is a real client). Neither is acceptable, so this
                # check takes the half it can do precisely, and single-token
                # identities are covered by the structural check below, which
                # only fires on names the corpus actually leans on.
                continue
            if _TRAILING_NUMBER.search(cleaned):
                # "gate 1", "phase 2" -- a generic numbered label, not a real
                # identity (athenaeum#2256). See _TRAILING_NUMBER's docstring.
                continue
            names.add(cleaned)
    return names


def _corpus_blobs() -> dict[str, str]:
    """Every committed eval fixture, plus a generated sample, keyed by label.

    Walks ``EVAL_DATA_ROOT`` (``tests/evals/data/``) -- NOT just
    ``CORPUS_ROOT`` (``tests/evals/data/corpus/``, one subdirectory of it) --
    so the hand-authored fixture sets (``classify/``, ``detector/``,
    ``merge/``, ``recall/`` + its ``wiki/`` pages, ``resolver/``,
    ``write_tier_compare/``) are in scope alongside the synthetic generated
    corpus (issue athenaeum#1496; see module docstring). Generated tiers are
    checked too: composed names can collide with a real name by chance,
    which is exactly why composition alone is not trusted.
    """
    # Every text file, not just *.yaml. The earlier glob missed README.md and
    # -- more to the point -- any `corpus-shape*.md` report, which is written
    # INTO this directory and embeds the absolute path of the source tree.
    # Only .gitignore stood between that file and the path lint that exists to
    # catch exactly it, and a lint that cannot see the likeliest offender is
    # not covering the case it claims to.
    # .py and .jsonl included (athenaeum#1879): three committed fixtures --
    # probe_subject_scope_containment.py and the two rollout/*.jsonl stream
    # captures -- sat outside the original four-suffix set and were never
    # scanned. Widening the suffix set, rather than enumerating those three
    # paths, means a fourth such fixture is covered on arrival instead of
    # reopening this issue.
    blobs = {
        str(path.relative_to(EVAL_DATA_ROOT)): path.read_text(encoding="utf-8")
        for path in sorted(EVAL_DATA_ROOT.rglob("*"))
        if path.is_file() and path.suffix in {".yaml", ".yml", ".md", ".txt", ".py", ".jsonl"}
    }
    generated = build_corpus(scale="small")
    blobs["<generated:small>"] = "\n".join(
        page.to_markdown() for page in generated.pages if page.tier != "core"
    )
    # Also covers tests/fixtures/recorded/**/*.json (issue athenaeum#1496):
    # those JSON fixtures mirror the case text above -- response_text/
    # content_blocks are a live model's echo of the case's prompt -- so a
    # leak could re-enter through the recorded side even with the case text
    # above clean. This was initially left out because
    # scripts/rederive_recorded_fixture.py's `rederived` provenance block
    # used to carry the literal OLD->NEW rename pairs, which would have
    # tripped this guard on its own audit trail; that block now carries a
    # non-identifying `rename_map_digest` instead (see the RecordedResponse
    # docstring in harness.py), so the whole directory is clean to scan.
    # Labelled relative to RECORDED_ROOT's parent so a hit clearly reads as
    # "tests/fixtures/recorded/...", distinct from the EVAL_DATA_ROOT-relative
    # labels above.
    blobs.update(
        {
            str(path.relative_to(RECORDED_ROOT.parent)): path.read_text(encoding="utf-8")
            for path in sorted(RECORDED_ROOT.rglob("*.json"))
            if path.is_file()
        }
    )
    return blobs


def _scan_blobs_for_leaks(
    blobs: dict[str, str],
    *,
    denylist: "frozenset[str] | set[str]" = frozenset(),
    brands: "frozenset[str] | set[str]" = frozenset(),
) -> list[str]:
    """Pure scan over an arbitrary ``{label: blob}`` mapping -- no filesystem
    or knowledge-tree access of its own.

    Shared by :func:`test_eval_corpus_contains_no_real_proper_nouns` (knowledge-
    tree ``denylist``), :func:`test_eval_corpus_names_no_real_commercial_brands`
    (curated ``brands``), and the negative control
    :func:`test_negative_control_catches_the_pre_fix_fixture_content` below --
    so the control exercises the SAME matching logic the real guard runs,
    rather than a parallel reimplementation that could drift from it.
    """
    hits: list[str] = []
    for label, blob in blobs.items():
        lowered = blob.lower()
        for name in denylist:
            if re.search(rf"\b{re.escape(name)}\b", lowered):
                hits.append(f"{label}: {name!r}")
        if brands:
            tokens = {w.lower() for w in re.findall(r"\b[A-Za-z][A-Za-z'-]{2,}\b", blob)}
            for brand in sorted(tokens & brands):
                hits.append(f"{label}: {brand!r}")
    return hits


@pytest.mark.reads_live_knowledge_tree  # declared: denylist needs real frontmatter (athenaeum#2183)
def test_eval_corpus_contains_no_real_proper_nouns() -> None:
    wiki = _knowledge_wiki()
    if wiki is None:
        pytest.skip(
            "no local knowledge tree -- denylist check cannot run here "
            "(skipping loudly rather than passing silently)"
        )
    denylist = _real_proper_nouns(wiki)
    if not denylist:
        pytest.skip("local knowledge tree yielded no frontmatter names to check")

    hits = _scan_blobs_for_leaks(_corpus_blobs(), denylist=denylist)
    assert not hits, (
        "eval corpus contains proper nouns that also appear in the local "
        "knowledge tree -- rewrite them as invented names (this corpus is "
        "public-bound):\n  " + "\n  ".join(sorted(hits)[:25])
    )


def test_denylist_shape_rule_admits_identities_and_rejects_common_words(
    tmp_path: Path,
) -> None:
    """Pin the division of labour between the two checks.

    This check takes MULTI-WORD names only, because a single-token entity name
    is indistinguishable from an ordinary English word without a dictionary --
    the real tree contains entity pages named "Ford", "Target", "Analytics".
    Checking them here produced a wall of false positives; suppressing them
    with a word list silently hid a real client. Single-token identities are
    the structural check's job, and only when the corpus leans on them.

    If someone later widens this to single tokens, this test fails and points
    at that trade-off rather than letting the noise return unexplained.
    """
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for slug, name in [
        ("a", "Retention"),  # common word -> not an identity
        ("b", "Marisol Quenwick"),  # multi-word -> identity
        ("c", "zenodotus"),  # single lowercase token, not common -> identity
        ("d", "Gate 1"),  # multi-word + trailing number -> generic label, not an identity
    ]:
        # `type: person` matters: only entity-typed pages are read, because a
        # page titled "analytics" or "here" is a topic note, not an identity.
        (wiki / f"{slug}.md").write_text(
            f"---\nuid: {slug}\ntype: person\nname: {name}\n---\n\nbody\n",
            encoding="utf-8",
        )

    found = _real_proper_nouns(wiki)
    assert "marisol quenwick" in found, "multi-word identities must be checked"
    assert "retention" not in found, "single common words must not be"
    assert "zenodotus" not in found, (
        "single tokens are deliberately NOT in this denylist -- they are "
        "covered by test_structurally_central_corpus_names_are_absent_from_"
        "the_real_tree, which fires only on names the corpus leans on"
    )
    assert "gate 1" not in found, (
        "athenaeum#2256: a trailing bare number names a generic numbered "
        "label ('gate 1', 'phase 2'), not a real identity -- the exact "
        "false positive that flagged tests/evals/data/"
        "probe_subject_scope_containment.py's unrelated prose as a leak. "
        "The 'marisol quenwick' assertion above is the counter-example: a "
        "genuine multi-word capitalised name with no trailing number must "
        "still be caught."
    )


@pytest.mark.reads_live_knowledge_tree  # declared: needs real frontmatter (athenaeum#2183)
def test_structurally_central_corpus_names_are_absent_from_the_real_tree() -> None:
    """No name the corpus leans on may exist anywhere in the real tree.

    Scoped to STRUCTURALLY CENTRAL names -- those the corpus uses across three
    or more pages -- and that scoping is the whole design. The real tree holds
    ~17k person pages with ~11k distinct surnames, so *some* collision is
    unavoidable for any plausible invented name; failing on all of them would
    be unsatisfiable and the check would be switched off within a week.

    A name used once is incidental. A name the corpus builds a cast around --
    a person, their eponymous repo, their relatives, an org carrying the
    surname -- is one a reader could connect to a real individual, and that is
    the leak worth failing a build over.
    """
    wiki = _knowledge_wiki()
    if wiki is None:
        pytest.skip("no local knowledge tree -- cannot run (skipping loudly)")

    corpus = build_corpus(scale="core")
    counts: dict[str, int] = {}
    for page in corpus.pages:
        for token in {
            w.lower()
            for field in (page.name, *page.aliases)
            for w in re.findall(r"\b[A-Z][a-zA-Z]{3,}\b", field)
        }:
            counts[token] = counts.get(token, 0) + 1

    central = {t for t, n in counts.items() if n >= 3} - _COMMON_WORDS
    if not central:
        pytest.skip("no structurally central names to check")

    # athenaeum#1879: this check failed on a live host tree with
    # ``['migration']`` -- an ordinary English word, not a real identity, so
    # the failure taught nothing about a leak. Of the two remedies the issue
    # offered, chosen: restrict the check by folding "migration" into
    # ``_COMMON_WORDS`` (the mechanism that already exists for precisely this
    # false-positive class -- see its docstring, and "retention"'s original
    # entry). Rejected: skip the whole check whenever a host tree is present.
    # A populated ``~/knowledge`` is the NORMAL case on a maintainer's
    # machine, not the exception the existing "no host tree" skip above
    # covers -- skipping on it would blind this check every day it could
    # actually catch something, to silence one word.

    # Matched against the NAME TOKENS OF REAL ENTITY PAGES, not every word in
    # the tree. A 25k-page tree contains nearly every English word, so a
    # whole-tree token set flags "office" and teaches the reader to ignore
    # this test. Entity-name tokens are the ones that identify somebody.
    hits = sorted(central & _real_entity_name_tokens(wiki))
    assert not hits, (
        "names the eval corpus builds a cast around also appear in the local "
        f"knowledge tree: {hits}. Pick invented replacements and verify them "
        "against the tree BEFORE using them -- this corpus is public-bound."
    )


#: Well-known real brands that have no business in a public synthetic fixture.
#: A SHORT, curated list with a clear membership rule (a real, widely-known
#: commercial product or company), unlike a general "is this a company name?"
#: check -- the real tree holds 2,666 company/tool name tokens including
#: `about`, `access`, `data` and `first`, so matching against all of them
#: produced 170 hits that were almost entirely ordinary English.
#:
#: KNOWN LIMITATION, stated rather than papered over: a single-use,
#: single-token real brand NOT on this list cannot be caught mechanically.
#: The structural check needs three uses; matching every company name is
#: unusable noise. This list closes the realistic cases; the residue is a
#: review responsibility, not an automated guarantee.
#:
#: ``meridian`` (issue athenaeum#1496): the fixtures' own fictional consultancy
#: used to be named "Meridian Advisory", which collided with a real firm.
#: It has been renamed everywhere under ``tests/evals/data/`` to
#: "Thornhollow Advisory" -- adding the OLD name here is safe (it cannot
#: self-match the current fixtures) and turns this into a standing regression
#: guard: if "Meridian" is ever reintroduced, this test catches it the same
#: way it would catch any other real brand. This is the general rule for
#: adding a name here after a rename fixes a leak, not special-cased to this
#: one word.
_REAL_BRANDS = frozenset(
    """
    wework regus notion slack salesforce hubspot zoom dropbox asana trello jira
    confluence airtable figma miro stripe xero quickbooks netsuite workday
    greenhouse lever gusto zendesk intercom mailchimp shopify squarespace
    wordpress github gitlab bitbucket linkedin facebook twitter instagram
    aws azure heroku datadog snowflake databricks tableau meridian
    """.split()
)


@pytest.mark.reads_live_knowledge_tree  # declared: needs real frontmatter (athenaeum#2183)
def test_every_composable_generated_name_is_invented() -> None:
    """Enumerate the WHOLE composable name space, not a sample.

    The generated tiers draw names from syllable pools, so the reachable set is
    finite and small -- roughly 150 given names x 90 surnames. Sampling one
    scale at one seed (which is all the corpus blob check does) leaves most of
    that space unexercised, and a collision would surface only when some future
    run happened to roll it.

    Enumerating instead makes the guarantee exhaustive and costs a fraction of
    a second, because it never generates a corpus at all.
    """
    wiki = _knowledge_wiki()
    if wiki is None:
        pytest.skip("no local knowledge tree -- cannot run (skipping loudly)")

    pools = yaml.safe_load(
        (CORPUS_ROOT / "templates" / "generated.yaml").read_text(encoding="utf-8")
    )["name_pools"]
    given = {(a + b).lower() for a in pools["given_syllables"] for b in pools["given_endings"]}
    surnames = {
        (a + b).lower() for a in pools["surname_syllables"] for b in pools["surname_endings"]
    }

    real_full = {n for n in _real_proper_nouns(wiki)}
    real_tokens = _real_entity_name_tokens(wiki)

    full_hits = sorted(f"{g} {s}" for g in given for s in surnames if f"{g} {s}" in real_full)
    assert not full_hits, f"composable names match real entities: {full_hits}"

    # Surnames are the identifying half; a composed given name colliding with
    # an ordinary first name is unavoidable and harmless.
    surname_hits = sorted(surnames & real_tokens)
    assert not surname_hits, (
        "composable SURNAMES collide with real entity names: "
        f"{surname_hits} -- adjust the syllable pools"
    )


def test_eval_corpus_names_no_real_commercial_brands() -> None:
    """A public fixture should not name real products or companies.

    Not a privacy leak so much as a truthfulness and neutrality one: the
    corpus README states every entity is invented, and placing an invented
    firm at a named real vendor implies a relationship that does not exist.

    Runs unconditionally -- no local knowledge tree needed -- so it protects
    outside contributors' PRs too.
    """
    hits = _scan_blobs_for_leaks(_corpus_blobs(), brands=_REAL_BRANDS)
    assert not hits, (
        "eval corpus names real commercial brands; replace them with invented "
        "equivalents:\n  " + "\n  ".join(hits)
    )


def test_eval_corpus_has_no_local_paths() -> None:
    """No home directories or absolute local paths in a public-bound fixture.

    Unconditional -- unlike the denylist check this needs no local knowledge
    tree, so it protects outside contributors' PRs too.
    """
    pattern = re.compile(r"(/Users/|/home/|~/[A-Za-z])")
    hits = [label for label, blob in _corpus_blobs().items() if pattern.search(blob)]
    assert not hits, f"absolute or home-relative local paths in eval corpus: {hits}"


class TestNegativeControlWidenedGuardActuallyFires:
    """Proves the widened guard (issue athenaeum#1496) is not a guard that only
    inspects the directory built to satisfy it.

    Feeds :func:`_scan_blobs_for_leaks` -- the SAME pure scan the two real
    tests above call, not a reimplementation -- verbatim excerpts of what
    ``tests/evals/data/detector/cases.yaml`` and
    ``tests/evals/data/resolver/cases.yaml`` actually contained before this
    issue's rename: the real "Meridian" firm name and the real "Heroku"
    brand name, both outside ``tests/evals/data/corpus/`` (the only
    directory the guard covered before this issue). Before the widening --
    when ``_corpus_blobs()`` walked only ``CORPUS_ROOT`` -- this exact
    content sat committed in the repo and passed every existing test, because
    nothing scanned that directory. That is the defect this issue fixes, and
    this test is what proves the fix: it fails on the pre-fix text and passes
    on the post-fix text, using the real (post-rename) ``_REAL_BRANDS`` set.
    """

    #: Verbatim excerpts, pre-athenaeum#1496 (i.e. as the fixtures actually read
    #: before this issue's rename commits -- git blob 5b10946^). Bare
    #: "Meridian" (not the possessive "Meridian's") deliberately: the
    #: brand-token regex (``[A-Za-z'-]{2,}``, shared with the real check)
    #: treats an apostrophe as part of the token, so "Meridian's" tokenizes
    #: as one glued token that will never equal the bare "meridian" entry in
    #: ``_REAL_BRANDS`` -- a real, pre-existing limitation of that regex, not
    #: something this issue introduces. Using the possessive form here would
    #: make the control quietly test nothing.
    _PRE_FIX_DETECTOR_EXCERPT = (
        '      body: "Client invoices at Meridian go out on the 1st of every month."'
    )
    _PRE_FIX_RESOLVER_EXCERPT = '      - "Meridian\'s client portal runs on Heroku."'

    #: The same two passages after this issue's rename (verbatim from the
    #: current committed fixtures).
    _POST_FIX_DETECTOR_EXCERPT = (
        '      body: "Client invoices at Thornhollow go out on the 1st of every month."'
    )
    _POST_FIX_RESOLVER_EXCERPT = '      - "Thornhollow\'s client portal runs on Hostmoor."'

    def test_pre_fix_content_is_caught(self) -> None:
        blobs = {
            "detector/cases.yaml": self._PRE_FIX_DETECTOR_EXCERPT,
            "resolver/cases.yaml": self._PRE_FIX_RESOLVER_EXCERPT,
        }
        hits = _scan_blobs_for_leaks(blobs, brands=_REAL_BRANDS)
        assert hits, (
            "negative control did not fire on pre-fix content containing "
            "'Meridian' and 'Heroku' -- the widened guard would have let "
            "this exact content merge"
        )
        joined = " ".join(hits)
        assert "meridian" in joined, hits
        assert "heroku" in joined, hits

    def test_post_fix_content_is_clean(self) -> None:
        blobs = {
            "detector/cases.yaml": self._POST_FIX_DETECTOR_EXCERPT,
            "resolver/cases.yaml": self._POST_FIX_RESOLVER_EXCERPT,
        }
        hits = _scan_blobs_for_leaks(blobs, brands=_REAL_BRANDS)
        assert not hits, f"renamed fixture text still trips the brand guard: {hits}"

    def test_real_committed_fixtures_no_longer_contain_the_pre_fix_excerpts(self) -> None:
        """Ties the excerpts above to reality: if a future edit reintroduces
        the pre-fix wording verbatim, this fails alongside the guard itself."""
        detector_text = (EVAL_DATA_ROOT / "detector" / "cases.yaml").read_text(encoding="utf-8")
        resolver_text = (EVAL_DATA_ROOT / "resolver" / "cases.yaml").read_text(encoding="utf-8")
        assert self._PRE_FIX_DETECTOR_EXCERPT not in detector_text
        assert self._PRE_FIX_RESOLVER_EXCERPT not in resolver_text
        assert self._POST_FIX_DETECTOR_EXCERPT in detector_text
        assert self._POST_FIX_RESOLVER_EXCERPT in resolver_text


class TestNegativeControlWidenedSuffixSetActuallyFires:
    """Proves this issue's fix (athenaeum#1879): before the suffix set was
    widened, ``_corpus_blobs()`` filtered to
    ``{".yaml", ".yml", ".md", ".txt"}``, so a committed ``.py`` or
    ``.jsonl`` fixture under ``tests/evals/data/`` was invisible to every
    check in this module -- exactly how
    ``probe_subject_scope_containment.py`` and the two ``rollout/*.jsonl``
    stream captures sat unscanned.

    Unlike :class:`TestNegativeControlWidenedGuardActuallyFires` above (which
    hand-builds a ``{label: blob}`` mapping to exercise the shared scan
    logic), this control exercises the REAL ``_corpus_blobs()`` against a
    monkeypatched ``EVAL_DATA_ROOT``/``RECORDED_ROOT`` pointed at a throwaway
    tree holding one ``.py`` and one ``.jsonl`` fixture, each seeded with a
    known real brand name. That is the only way to prove the SUFFIX FILTER
    itself -- not just the matching regex -- now admits these two suffixes:
    asserting the allowed-suffix set contains ``".py"``/``".jsonl"`` would
    pin an implementation detail, not the behaviour the issue asks for, and
    would not fail if the filter admitted the right extensions but something
    else in the walk still dropped them (e.g. a later ``if`` re-excluding
    ``rollout/``). Feeding the real return value through the SAME production
    :func:`_scan_blobs_for_leaks` the two checks above call, then asserting
    the seeded name is caught, closes that gap.
    """

    _SEEDED_BRAND = "Heroku"

    def test_py_and_jsonl_fixtures_are_scanned_and_leaks_are_caught(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        eval_root = tmp_path / "eval_data"
        (eval_root / "rollout").mkdir(parents=True)
        recorded_root = tmp_path / "recorded"
        recorded_root.mkdir()

        py_fixture = eval_root / "probe_subject_scope_containment.py"
        py_fixture.write_text(
            f'"""Seeded probe fixture."""\nCLIENT_NOTE = "Runs on {self._SEEDED_BRAND}."\n',
            encoding="utf-8",
        )
        jsonl_fixture = eval_root / "rollout" / "pull_stream_spike.jsonl"
        jsonl_fixture.write_text(
            f'{{"type": "result", "result": "Runs on {self._SEEDED_BRAND}."}}\n',
            encoding="utf-8",
        )

        this_module = sys.modules[__name__]
        monkeypatch.setattr(this_module, "EVAL_DATA_ROOT", eval_root)
        monkeypatch.setattr(this_module, "RECORDED_ROOT", recorded_root)

        blobs = _corpus_blobs()

        # The suffix filter really admitted them -- not an assertion about
        # the filter's contents, but about what the production function
        # actually returned when pointed at these two fixture paths.
        assert "probe_subject_scope_containment.py" in blobs
        assert "rollout/pull_stream_spike.jsonl" in blobs

        hits = _scan_blobs_for_leaks(blobs, brands=_REAL_BRANDS)
        joined = " ".join(hits)
        assert "probe_subject_scope_containment.py" in joined, hits
        assert "rollout/pull_stream_spike.jsonl" in joined, hits
        assert "heroku" in joined, hits


def test_materialized_eval_corpus_carries_no_contact_data(
    tmp_path: Path, open_test_store
) -> None:
    """Reuse the production scanner rather than re-implementing one.

    ``scan_corpus_pii`` (athenaeum#495) already finds email/phone-shaped tokens
    across a wiki tree. Running the real scanner over the materialized eval
    corpus also keeps the fixtures honest as that scanner gets stricter.
    """
    wiki_root = build_corpus(scale="small").materialize(tmp_path)
    findings = _scan_folder(wiki_root, open_test_store)
    assert not findings, (
        "synthetic eval corpus carries contact-shaped tokens: "
        f"{[str(f.path) for f in findings][:10]}"
    )


def test_materialized_raw_observation_stream_carries_no_contact_data(
    tmp_path: Path, open_test_store
) -> None:
    """Issue athenaeum#1726 AC1: the raw-observation generator
    (:func:`tests.evals.corpus.generate_core_observations`) is a THIRD way
    corpus content lands on disk, alongside ``Corpus.materialize`` and
    ``materialize_native_memory`` above -- every observation body is built
    from the SAME hand-authored core page text those two already scan, just
    re-sliced and re-dated, so it must pass the identical guard: reuse the
    production scanner, never a second one, and write nothing outside its
    given root (:meth:`tests.evals.corpus.ObservationStream.materialize`'s
    own "writes only under root" discipline).
    """
    stream = generate_core_observations()
    root = tmp_path / "sandbox"
    root.mkdir()

    raw_root = stream.materialize(root)

    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert str(path).startswith(str(root)), (
                f"observation materializer wrote outside its root: {path}"
            )

    findings = _scan_folder(raw_root, open_test_store)
    assert not findings, (
        f"raw observation stream carries contact-shaped tokens: "
        f"{[str(f.path) for f in findings][:10]}"
    )


@pytest.mark.parametrize("scale", ["medium", "large", "xlarge"])
def test_materialized_native_memory_store_writes_nothing_outside_tmp_path_and_is_clean(
    scale: str, tmp_path: Path, open_test_store
) -> None:
    """Issue athenaeum#1725's native-memory materializer
    (:func:`tests.evals.rollout.materialize_native_memory`) is a SECOND way
    the corpus lands on disk, alongside ``Corpus.materialize`` -- it must
    pass the same two guarantees this module already holds the wiki
    materializer to: nothing written outside the given root, and no
    contact-shaped content (reusing :func:`scan_corpus_pii`, never a second
    scanner). Checked at ``medium``, ``large``, and ``xlarge`` (``SCALES``,
    ``tests/evals/corpus.py``) -- the design doc's native-memory baseline
    scales past the index cap, plus ``xlarge`` (issue athenaeum#1735), the
    size a real single-operator deployment already runs at.

    ``xlarge`` (25,000 pages) runs UNSAMPLED here -- ``materialize_native_
    memory`` + ``scan_corpus_pii`` together measured ~4s locally (well under
    this suite's per-test budget), so the sampling the issue authorizes was not
    needed. If a future scale point makes this too slow, sample the
    materialized tree (e.g. every Nth page) rather than dropping the scale
    entirely, and update this note.

    **Honesty note on athenaeum#1735 AC2** ("this module's five checks run
    at xlarge"): only THIS check, the native-memory materializer, actually
    builds and scans a generated corpus at a variable scale. The other four
    checks in this module (multi-word name denylist, structural-name check,
    exhaustive name-space check, brand list -- see
    ``tests/evals/data/corpus/README.md``'s table) scan committed,
    hand-authored fixture content and ``build_corpus(scale="small")``/
    ``scale="core"`` -- ballast/distractor pages are templated and their
    LEAKAGE SURFACE does not change with page count, so there is nothing
    scale-specific for them to catch at xlarge that small/core would miss.
    """
    corpus = build_corpus(scale=scale)
    root = tmp_path / "sandbox"
    root.mkdir()

    memory_dir = materialize_native_memory(corpus, root, write_index=True)

    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert str(path).startswith(str(root)), (
                f"native memory materializer wrote outside its root: {path}"
            )

    findings = _scan_folder(memory_dir, open_test_store)
    assert not findings, (
        f"native memory store ({scale}) carries contact-shaped tokens: "
        f"{[str(f.path) for f in findings][:10]}"
    )
