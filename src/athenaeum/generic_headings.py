# SPDX-License-Identifier: Apache-2.0
"""Generic document-structure headings and plural roles are not entities (issue athenaeum#3538).

A section heading such as ``Open Questions``, ``Summary`` or ``Next Steps`` is
structure, not a thing in the world. When the librarian mints a page named
after one, every later record that carries that heading can match the page by
name and merge into it, and the page becomes an unrelated grab-bag. A plural
role or group (``Acme co-Presidents``, ``the team``) is likewise not a person.

This module is the deterministic, no-LLM predicate both facts need. It owns
three things:

* :data:`DEFAULT_GENERIC_HEADINGS`, the built-in heading list, and
  :func:`resolve_generic_headings`, which applies the operator's tuning
  (``librarian.generic_heading_names`` extends it,
  ``librarian.generic_heading_allowlist`` removes from it -- the escape hatch
  for a real entity that happens to share a heading word).
* :func:`is_generic_heading_name`, the matching rule: an EXACT match of the
  whole normalized name against the resolved list. Normalization is
  case-, punctuation- and whitespace-insensitive and drops a single leading
  article, so ``Open Questions``, ``open-questions`` and ``The Open
  Questions:`` are one name. A name that merely CONTAINS a heading word
  (``Workshop Labs``, ``Notes App``, ``Summary Statistics Inc``) is NOT
  matched, so a real entity is still created.
* :func:`is_plural_role_name`, the person-typing check, with the same
  extend/allowlist tuning (``librarian.plural_role_words`` /
  ``librarian.plural_role_allowlist``).

Layering: tier 2 policy. Imports only the standard library; the create path
(:mod:`athenaeum.tiers`) and the repair scan (:mod:`athenaeum.page_recompile_generic`)
both call down into it.
"""

from __future__ import annotations

import re
from typing import Any

#: Built-in generic document-structure headings, compared after
#: :func:`normalize_heading_name`. Extend or trim per deployment via config.
DEFAULT_GENERIC_HEADINGS: frozenset[str] = frozenset(
    {
        "open questions",
        "open question",
        "summary",
        "executive summary",
        "overview",
        "introduction",
        "conclusion",
        "conclusions",
        "next steps",
        "next step",
        "key takeaways",
        "takeaways",
        "key points",
        "key findings",
        "highlights",
        "notes",
        "note",
        "action items",
        "actions",
        "todo",
        "to do",
        "background",
        "decisions",
        "decisions made",
        "discussion",
        "discussion points",
        "agenda",
        "attendees",
        "participants",
        "objectives",
        "risks",
        "risks and mitigations",
        "blockers",
        "follow ups",
        "follow up",
        "followups",
        "recommendations",
        "appendix",
        "updates",
        "update",
        "observations",
        "findings",
        "rationale",
        "assumptions",
        "constraints",
        "unresolved questions",
        "questions",
        "tbd",
        "misc",
        "miscellaneous",
        "other",
    }
)

#: Built-in plural role / group words. A name whose LAST token is one of
#: these (after :func:`normalize_heading_name`'s token splitting, with a
#: ``co-`` prefix ignored), or that is a bare group noun with an optional
#: leading article, names a group of people, not one person.
DEFAULT_PLURAL_ROLE_WORDS: frozenset[str] = frozenset(
    {
        "presidents",
        "vice presidents",
        "founders",
        "cofounders",
        "directors",
        "partners",
        "managers",
        "executives",
        "officers",
        "owners",
        "leaders",
        "investors",
        "advisors",
        "advisers",
        "engineers",
        "developers",
        "employees",
        "teams",
        "members",
        "attendees",
        "participants",
        "stakeholders",
        "customers",
        "clients",
        "users",
        "ceos",
        "cfos",
        "ctos",
        "coos",
    }
)

#: Collective nouns that name a group only as the WHOLE name (``the team``,
#: ``Leadership``). As a last token they are ordinary surnames (``Jane Board``).
COLLECTIVE_GROUP_NAMES: frozenset[str] = frozenset(
    {"team", "teams", "group", "board", "staff", "leadership", "everyone", "management"}
)

#: Two-word collective phrases recognised as a name suffix (``Acme leadership team``).
COLLECTIVE_GROUP_SUFFIXES: frozenset[str] = frozenset(
    {
        "leadership team",
        "management team",
        "executive team",
        "founding team",
        "core team",
        "board members",
        "senior leadership",
    }
)

_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+")
_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)


def normalize_heading_name(name: str) -> str:
    """Case-, punctuation- and whitespace-insensitive form of *name*, minus one leading article.

    ``"The Open-Questions:"`` -> ``"open questions"``. Underscores and
    hyphens are separators, so a slug and its title normalize alike.
    """
    lowered = name.strip().lower().replace("_", " ")
    squashed = _NON_WORD_RE.sub(" ", lowered).strip()
    return _ARTICLE_RE.sub("", squashed)


def _config_str_list(config: dict[str, Any] | None, key: str) -> list[str]:
    """``librarian.<key>`` as a list of strings; any malformed shape yields ``[]``."""
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            val = cfg.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, str)]
    return []


def resolve_generic_headings(config: dict[str, Any] | None = None) -> frozenset[str]:
    """Built-in headings, plus `generic_heading_names`, minus `generic_heading_allowlist`.

    All entries are normalized, so config may be written as plain headings.
    The allowlist wins, mirroring ``librarian.junk_match_allowlist``.
    """
    effective = set(DEFAULT_GENERIC_HEADINGS)
    effective |= {
        normalize_heading_name(s) for s in _config_str_list(config, "generic_heading_names")
    }
    effective -= {
        normalize_heading_name(s) for s in _config_str_list(config, "generic_heading_allowlist")
    }
    effective.discard("")
    return frozenset(effective)


def is_generic_heading_name(name: str, config: dict[str, Any] | None = None) -> bool:
    """True when the WHOLE normalized *name* is a configured generic heading.

    Exact full-name match only: a name that contains a heading word as part
    of a longer name is a named thing and is not matched.
    """
    normalized = normalize_heading_name(name)
    return bool(normalized) and normalized in resolve_generic_headings(config)


def resolve_plural_role_words(config: dict[str, Any] | None = None) -> frozenset[str]:
    """Built-in plural role words, extended by ``librarian.plural_role_words`` and trimmed by
    ``librarian.plural_role_allowlist`` (the escape hatch for a real surname)."""
    effective = set(DEFAULT_PLURAL_ROLE_WORDS)
    effective |= {normalize_heading_name(s) for s in _config_str_list(config, "plural_role_words")}
    effective -= {
        normalize_heading_name(s) for s in _config_str_list(config, "plural_role_allowlist")
    }
    effective.discard("")
    return frozenset(effective)


def is_plural_role_name(name: str, config: dict[str, Any] | None = None) -> bool:
    """True when *name* denotes a plural role or group rather than one individual.

    Matches when the normalized name is a bare group word (``the team``), ends in a collective
    phrase (``Acme leadership team``), or
    its last token is a plural role word (``Acme co-Presidents``,
    ``Founders``). A ``co`` prefix token (from ``co-Presidents``) is ignored.
    """
    normalized = normalize_heading_name(name)
    if not normalized:
        return False
    words = resolve_plural_role_words(config)
    if normalized in words or normalized in COLLECTIVE_GROUP_NAMES:
        return True
    tokens = normalized.split()
    if " ".join(tokens[-2:]) in COLLECTIVE_GROUP_SUFFIXES:
        return True
    last = tokens[-1]
    if last in words:
        return True
    # ``co-Presidents`` splits to ``co presidents``; ``cofounders`` is listed directly.
    return len(tokens) >= 2 and tokens[-2] == "co" and last in words
