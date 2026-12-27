#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Generate ``docs/reference/configuration.md`` from ``athenaeum.config``'s
``resolve_*`` functions (issue athenaeum#1424).

Why generate rather than hand-maintain: at the time this script was written,
``docs/reference/configuration.md`` was 3,320 hand-written lines against 128
``resolve_*`` functions in ``src/athenaeum/config.py``, with nothing noticing
when a new resolver landed undocumented (see the issue for the two measured
consequences — ``librarian.corrections.fields`` getting one mention in 3,320
lines, and ``preserved_log_adapter`` getting zero). This script makes the doc
a deterministic function of the code so a drift can be CI-gated
(``tests/test_generated_docs_parity.py``) exactly as
``tests/test_exit_codes_doc_parity.py`` / ``tests/test_env_docs.py`` /
``tests/test_measurement_docs.py`` already gate narrower surfaces.

Design (see :func:`generate` for the pipeline):

1. **Enumerate** every ``resolve_*`` function actually DEFINED in
   ``athenaeum.config`` (not re-exported), via ``inspect.getmembers`` — the
   same non-hand-maintained enumeration
   ``tests/test_config_resolver_parity_generic.py`` uses.
2. **YAML path** — the backticked ``dotted.key`` in the resolver's own
   docstring whose leaf best matches ``resolve_<leaf>`` (see
   :func:`_select_exact_key`; issue athenaeum#2104). A key that does not
   match, or two keys that tie, is an error, never a guess by citation order.
   A resolver that cites no key must be declared in
   :data:`_YAML_PATH_DECLARED` (``None`` = genuinely no yaml key), and one
   whose key legitimately does not mirror its name goes in
   :data:`_YAML_KEY_OVERRIDES`. Prose and call-site literals are no longer
   consulted: both mis-sectioned entries in the past.

3. **Env var** — a ``ATHENAEUM_[A-Z0-9_]+`` literal found in the resolver's
   own source, falling back one level into a called private ``_resolve*``
   helper's source if the resolver's own body has none.
4. **Default** — actually INVOKED at generation time (config=None or an
   empty dict, every ``ATHENAEUM_*`` env var cleared first) for every
   resolver whose signature and return type make that safe and
   deterministic; :data:`_CURATED` hand-supplies the default/precedence text
   for the handful that don't (a generic per-knob/per-family helper with no
   single "the" default, or a ``Path`` return that would otherwise bake this
   MACHINE's home directory into a committed file). See :data:`_CURATED`'s
   own comments for why each entry is there.
5. **Precedence chain** — derived mechanically from which of (env var, yaml
   path) resolution actually found, e.g. "environment variable >
   `athenaeum.yaml` > code default" vs. "`athenaeum.yaml` > code default".

Determinism (issue athenaeum#1424's staleness-gate requirement): no
timestamps, no absolute paths, no environment-dependent values, and every
container type that has no stable native ordering (set/frozenset, dict) is
sorted before formatting. Every ``ATHENAEUM_*`` env var is cleared for the
duration of :func:`generate` so an operator's ambient environment cannot
change the generated defaults.

Reader-facing hygiene (issue athenaeum#1424 AC6): this doc is added to
``tests/test_docs_structure.py``'s ``READER_FACING`` tuple, which bans issue
references ENTIRELY — :func:`_strip_issue_refs` removes every
``athenaeum#<N>`` token (and the shorthand ``#<N>`` continuation some
docstrings use, e.g. ``athenaeum#519/#528``) from docstring prose pulled
into the output.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import os
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
CONFIG_PY = SRC_DIR / "athenaeum" / "config.py"
CONFIG_CORE_PY = SRC_DIR / "athenaeum" / "config_core.py"
#: Defines ``resolve_dimensions``, which builds a policy object (athenaeum#3343).
DIMENSIONS_PY = SRC_DIR / "athenaeum" / "dimensions.py"


def settings_sources() -> list[Path]:
    """Every file that defines resolvers: ``config.py``, ``config_core.py``,
    ``dimensions.py`` and each ``*_settings.py`` next to them (athenaeum#3335).

    Found by glob, not a hand-kept list, so a new settings module is documented
    the moment it lands. :mod:`athenaeum.config` re-exports the names of most of
    these, so a live-object lookup tries ``athenaeum.config`` first and falls
    back to the defining module (:func:`_live_resolver`).
    """
    found = [CONFIG_PY, CONFIG_CORE_PY, DIMENSIONS_PY]
    found.extend(sorted(CONFIG_PY.parent.glob("*_settings.py")))
    return [p for p in found if p.exists()]


#: Files whose text is the "config layer": an env var read there is reported as
#: referenced in ``config.py``, the address the settings modules are offered under.
_CONFIG_LAYER_NAMES = frozenset(p.name for p in (CONFIG_PY, CONFIG_CORE_PY))
OUTPUT = REPO_ROOT / "docs" / "reference" / "configuration.md"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_ENV_VAR_RE = re.compile(r"ATHENAEUM_[A-Z0-9_]+")
_YAML_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_DOTTED_RE = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_EXACT_BACKTICK_DOTTED = re.compile(r"``([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)``")

# Sphinx cross-reference roles -> plain markdown code spans.
_SPHINX_ROLE_RE = re.compile(r":(?:func|class|data|meth|mod|attr):`~?([^`]+)`")

# Issue-reference stripping (reader-facing hygiene, AC6). Order matters: strip
# the longest/most-specific shapes first so a shorthand continuation like
# ``athenaeum#519/#528`` doesn't leave a dangling ``/#528``.
_ISSUE_PAREN_RE = re.compile(
    r"\(\s*(?:see\s+)?(?:issues?\s+)?athenaeum#\d+(?:\s*[-,/]\s*#?\d+)*\s*\)", re.IGNORECASE
)
_ISSUE_INLINE_RE = re.compile(
    r"\bissues?\s+athenaeum#\d+(?:\s*[-,/]\s*#?\d+)*\b", re.IGNORECASE
)
_ISSUE_BARE_RE = re.compile(r"athenaeum#\d+(?:\s*[-,/]\s*(?:athenaeum)?#\d+)*")
_ISSUE_SHORTHAND_RE = re.compile(r"(?<![A-Za-z0-9_])#\d+")
# A "; see <refs> for X" / ", see <refs> for X" clause where <refs> has
# already been removed by the bare-ref pattern above, leaving "see" directly
# adjacent to "for" or the closing paren — e.g. "(issue athenaeum#1022; see
# athenaeum#1023-athenaeum#1025 for the slices that do)" -> "(for the slices
# that do)".
_DANGLING_SEE_RE = re.compile(r"[;,]?\s*\bsee\s+(?=for\b|\))", re.IGNORECASE)
# A cross-repo citation idiom this codebase uses, e.g. "see `<other-repo>#<n>`"
# — not caught by `_ISSUE_BARE_RE` (different repo name) or `_ISSUE_SHORTHAND_RE`
# (the `#` is preceded by an alnum char, by design, to avoid eating unrelated
# `word#N` tokens). Strip the whole "; see `<ref>`" / ", see `<ref>`" clause so
# no dangling "see" / stray punctuation is left behind.
_SEE_REF_CLAUSE_RE = re.compile(r"[;,]\s*see\s+`[^`]*#\d+[^`]*`", re.IGNORECASE)
# Two common inline idioms ("Authority in athenaeum#715 is..." / "so athenaeum#1140
# provides...") where the bare token removal below would otherwise leave a
# dangling preposition ("in is...", "so provides..."). Handled BEFORE the
# generic strip so the replacement reads as a real word, not a collapsed gap.
_IN_ISSUE_RE = re.compile(r"\bin\s+athenaeum#\d+\b")
_SO_ISSUE_RE = re.compile(r"\bso\s+athenaeum#\d+\b")
_EMPTY_PARENS_RE = re.compile(r"\(\s*\)")
# After an inline "issue athenaeum#NNN" is removed, a parenthetical can be
# left with leading punctuation/whitespace it never had on its own, e.g.
# "(issue athenaeum#231: no seed ...)" -> "(: no seed ...)", or
# "(issue athenaeum#315 seam)" -> "( seam)". Trim both.
_PAREN_LEADING_PUNCT_RE = re.compile(r"\(\s*[:,]\s*")
_PAREN_TRAILING_PUNCT_RE = re.compile(r"[,;]\s*\)")
_PAREN_INNER_OPEN_RE = re.compile(r"\(\s+")
_PAREN_INNER_CLOSE_RE = re.compile(r"\s+\)")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"[ \t]+([.,;:)])")

# A placeholder knowledge_root used only to invoke a `(knowledge_root, config)`
# resolver deterministically. Never expanded/resolved, never written anywhere
# in generated output (those resolvers are curated below, precisely because
# their return value embeds this path). Deliberately NOT a real absolute
# filesystem path under an operator's home directory, so this script cannot
# leak a host-specific value.
_PLACEHOLDER_KNOWLEDGE_ROOT = Path("<knowledge_root>")


def _strip_issue_refs_prose(text: str) -> str:
    """Remove every issue reference from a PROSE chunk (never a fenced code
    block — see :func:`_strip_issue_refs`). Operates on the whole chunk, with
    ``\\s`` in the reference patterns matching a newline too, because the
    source wraps prose at arbitrary column widths and a citation like
    "...fired on any of them; see\\n`athenaeum#151`)." can have its "see" and its
    backtick ref split across a line break — a per-line regex would never
    see the two halves together, and removing the match's own newline is
    exactly right here (it re-joins the sentence instead of leaving a
    dangling half-line).
    """
    text = _SEE_REF_CLAUSE_RE.sub("", text)
    text = _IN_ISSUE_RE.sub("here", text)
    text = _SO_ISSUE_RE.sub("so this", text)
    text = _ISSUE_PAREN_RE.sub("", text)
    text = _ISSUE_INLINE_RE.sub("", text)
    text = _ISSUE_BARE_RE.sub("", text)
    text = _ISSUE_SHORTHAND_RE.sub("", text)
    text = _DANGLING_SEE_RE.sub("", text)
    text = _PAREN_LEADING_PUNCT_RE.sub("(", text)
    text = _PAREN_TRAILING_PUNCT_RE.sub(")", text)
    text = _PAREN_INNER_OPEN_RE.sub("(", text)
    text = _PAREN_INNER_CLOSE_RE.sub(")", text)
    text = _EMPTY_PARENS_RE.sub("", text)
    # Collapse horizontal whitespace WITHIN each line only (never across the
    # newline itself, which would merge two originally-separate lines).
    text = "\n".join(_MULTI_SPACE_RE.sub(" ", line) for line in text.split("\n"))
    text = "\n".join(_SPACE_BEFORE_PUNCT_RE.sub(r"\1", line) for line in text.split("\n"))
    # A line that degenerated to nothing but stray punctuation after
    # stripping (a paragraph that was ONLY an issue citation) is dropped.
    # This can turn two real paragraph breaks into three blank lines in a
    # row; collapsing 2+ blank lines to exactly one normalizes that away
    # without needing to track which blank lines were "original".
    lines = [
        line.rstrip()
        for line in text.split("\n")
        if line.strip() not in ("()", ".", ",")
    ]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


_FENCE_SPLIT_RE = re.compile(r"(```[^\n]*\n.*?\n```)", re.DOTALL)


def _strip_issue_refs(text: str) -> str:
    """Remove every issue reference from *text* (AC6 reader-facing hygiene),
    leaving any fenced code block byte-for-byte untouched (a YAML example's
    leading indentation is meaningful and must not go through the prose
    whitespace-collapsing cleanup, and could coincidentally contain a `#`
    that isn't an issue reference at all)."""
    parts = _FENCE_SPLIT_RE.split(text)
    out: list[str] = []
    for part in parts:
        if part.startswith("```"):
            out.append(part)
        else:
            out.append(_strip_issue_refs_prose(part))
    return "".join(out)


def _sphinx_to_markdown(text: str) -> str:
    text = _SPHINX_ROLE_RE.sub(lambda m: f"`{m.group(1)}`", text)
    return text


def _render_literal_blocks(doc: str) -> str:
    """Convert RST-ish literal blocks (``.. code-block:: yaml`` or a line
    ending in ``::``) into fenced markdown code blocks.

    ``ast.get_docstring`` already dedents the docstring as a whole (via
    ``inspect.cleandoc``), so an example block nested inside the prose still
    carries MORE leading whitespace than the surrounding paragraph text —
    that relative indent is what this uses to find the block's extent.
    """
    lines = doc.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        is_codeblock_directive = stripped.startswith(".. code-block::")
        is_literal_marker = stripped.endswith("::") and stripped not in ("::",)
        is_bare_literal_marker = stripped == "::"
        if is_codeblock_directive or is_literal_marker or is_bare_literal_marker:
            lang = ""
            if is_codeblock_directive:
                lang = stripped.split("::", 1)[1].strip()
            elif is_literal_marker:
                out.append(line[: len(line) - len(stripped)] + stripped[:-1])
            else:
                pass  # bare `::` line: drop it, the block follows
            # Collect the indented block that follows (skipping one blank line).
            j = i + 1
            while j < len(lines) and lines[j].strip() == "":
                j += 1
            block_lines: list[str] = []
            while j < len(lines) and (
                lines[j].strip() == "" or lines[j].startswith((" ", "\t"))
            ):
                next_is_dedented = j + 1 < len(lines) and not lines[j + 1].startswith(
                    (" ", "\t")
                )
                if lines[j].strip() == "" and next_is_dedented:
                    break
                block_lines.append(lines[j])
                j += 1
            if block_lines:
                # Dedent by the minimum indent among non-blank lines.
                indents = [len(bl) - len(bl.lstrip()) for bl in block_lines if bl.strip()]
                min_indent = min(indents) if indents else 0
                dedented = [bl[min_indent:] if bl.strip() else "" for bl in block_lines]
                out.append(f"```{lang}".rstrip())
                out.extend(dedented)
                out.append("```")
                i = j
                continue
            else:
                # No block actually followed (false trigger) — keep line as-is.
                if not is_bare_literal_marker and not is_literal_marker:
                    out[-1] = line if not out else out[-1]
                i += 1
                continue
        out.append(line)
        i += 1
    return "\n".join(out)


#: A line that was originally "Issue athenaeum#232. Mirrors ..." (a standalone
#: bare-issue sentence immediately followed by the next sentence, no space
#: after the removed reference's own trailing period) degrades to ". Mirrors
#: ..." once "Issue athenaeum#232" is stripped — the trailing period belonged
#: to the removed sentence, not to what follows. Strip that leftover leading
#: ". " at the start of a line (never mid-sentence, where a real ". " is
#: just normal prose).
_LEADING_STRAY_PERIOD_RE = re.compile(r"^\.\s+", re.MULTILINE)


def _clean_docstring(doc: str) -> str:
    doc = _sphinx_to_markdown(doc)
    doc = _render_literal_blocks(doc)
    doc = _strip_issue_refs(doc)
    doc = _LEADING_STRAY_PERIOD_RE.sub("", doc)
    return doc.strip()


def _format_value(value: Any) -> str:
    """Render a resolved default deterministically — sorted, never a raw
    ``repr()`` of a hash-ordered container (set/frozenset/dict iteration
    order depends on ``PYTHONHASHSEED`` for str members)."""
    if isinstance(value, (set, frozenset)):
        return "`" + repr(sorted(value)) + "`" if value else "`" + repr(type(value)()) + "`"
    if isinstance(value, dict):
        if not value:
            return "`{}`"
        items = ", ".join(f"{k!r}: {value[k]!r}" for k in sorted(value.keys(), key=str))
        return "`{" + items + "}`"
    if isinstance(value, Path):
        return "`" + str(value) + "`"
    if isinstance(value, str):
        return "`" + repr(value) + "`"
    return "`" + repr(value) + "`"


# ---------------------------------------------------------------------------
# Curated entries: resolvers whose signature/return shape makes generic
# runtime invocation unsafe (bakes in a host path) or meaningless (a
# generic per-knob/per-family helper with no single "the" default). Each
# entry documents WHY it can't go through the generic path. Membership here
# is intentionally small and is exercised by
# ``tests/test_generated_docs_parity.py::test_curated_set_is_the_documented_exceptions_only``
# so a resolver cannot silently join it without that test changing too.
# ---------------------------------------------------------------------------
_CURATED: dict[str, dict[str, str]] = {
    "resolve_cache_dir": {
        "yaml_path": "—",
        "env_var": "`ATHENAEUM_CACHE_DIR`",
        "cli_flag": "`--cache-dir` (several subcommands)",
        "default": "`~/.cache/athenaeum`",
        "precedence": "explicit argument (CLI `--cache-dir`) > environment variable > code default",
        # Runtime invocation would call `.expanduser()` on the code default and
        # bake THIS machine's home directory into a committed file.
    },
    "resolve_model": {
        "yaml_path": "`models.<knob>`",
        "env_var": "caller-supplied (one per knob, e.g. `ATHENAEUM_WRITE_MODEL`)",
        "cli_flag": "—",
        "default": "caller-supplied",
        "precedence": "environment variable > `athenaeum.yaml` > caller-supplied default",
    },
    "resolve_decay_horizon_days": {
        "yaml_path": "`decay.daily_horizon_days` / `decay.weekly_horizon_days` "
        "(one leaf per bucket; see docstring)",
        "env_var": "per-bucket (`ATHENAEUM_DECAY_DAILY_HORIZON_DAYS` / "
        "`ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS`)",
        "cli_flag": "—",
        "default": "`1` day for `daily`, `7` days for `weekly`, `0` (no horizon, so no "
        "derived `valid_until`) for `durable` and for an unset/unknown bucket",
        "precedence": "environment variable > `athenaeum.yaml` > code default",
        # Generic invocation is `fn(None)`, which passes None as the BUCKET
        # (the required first positional) and so reports the no-horizon
        # sentinel `0` as "the" default — meaningless for a resolver whose
        # default is per-bucket, the same shape problem `resolve_model` has.
    },
    "resolve_recall_relevance_floor": {
        "yaml_path": "`recall.relevance_floor.<backend>` (see docstring — the `unprompted` "
        "call path resolves a sibling, push-specific key)",
        "env_var": "per-backend (see docstring)",
        "cli_flag": "—",
        "default": "`None` (no floor — today's behavior, unchanged, until an operator opts in)",
        "precedence": "environment variable > `athenaeum.yaml` > `None`",
    },
    "resolve_extra_intake_roots": {
        "yaml_path": "`recall.extra_intake_roots`",
        "env_var": "—",
        "cli_flag": "—",
        "default": "`[]` (yaml default is `[\"raw/auto-memory\", "
        "\"raw/claude-session\", \"raw/remote-session\"]`; "
        "relative entries resolve against `knowledge_root` and relative entries that aren't real "
        "directories are dropped with a warning; an absolute entry that isn't a directory "
        "fails the config load)",
        "precedence": "`athenaeum.yaml` > code default",
    },
    "resolve_authority_manifest_path": {
        "yaml_path": "`librarian.authority_manifest_path`",
        "env_var": "`ATHENAEUM_AUTHORITY_MANIFEST`",
        "cli_flag": "—",
        "default": "`<knowledge_root>/authority-manifest.yaml`",
        "precedence": (
            "environment variable > `athenaeum.yaml` (relative to `knowledge_root`) "
            "> code default"
        ),
    },
    "resolve_person_registry_root": {
        "yaml_path": "`person_registry.root`",
        "env_var": "—",
        "cli_flag": "—",
        "default": "`<knowledge_root>/wiki`",
        "precedence": "`athenaeum.yaml` (relative to `knowledge_root`) > code default",
    },
    "resolve_spend_accounting_timezone": {
        "yaml_path": "`spend.accounting_timezone`",
        "env_var": "`ATHENAEUM_SPEND_ACCOUNTING_TIMEZONE`",
        "cli_flag": "—",
        "default": "the host's system-local timezone (see `_system_local_timezone`)",
        "precedence": "environment variable > `athenaeum.yaml` > code default",
        # Generic invocation would call `_system_local_timezone()` and bake
        # THIS generator's own machine's zone into a committed file (athenaeum#1527)
        # -- exactly the `resolve_cache_dir` class of problem above, just for a
        # tzinfo instead of a path. The default genuinely IS "the system
        # timezone"; that sentence is true on every machine, so it's what gets
        # rendered instead of any one resolved value. Rendering `Etc/UTC` would
        # not be a neutral placeholder either -- it would document one
        # specific zone that merely happens to be CI's.
    },
    "resolve_index_globs": {
        # Bundles two independent leaf keys under one function; documented
        # as two rows rather than shoehorned into one.
        "multi": "1",
    },
    "resolve_strong_identifier_keys": {
        "yaml_path": "`dedupe.strong_identifier_keys`",
        "env_var": "—",
        "cli_flag": "—",
        "default": "the shipped Apollo fields -- `apollo_id`, `apollo_headline`, "
        "`apollo_location`, `apollo_employment_history`, `current_title`, "
        "`current_company` (see `athenaeum.dedupe._DEFAULT_STRONG_IDENTIFIER_KEYS`); "
        "an explicit empty list (`[]`) disables vendor strong-identifier matching "
        "and merge-time coalescing entirely",
        "precedence": "`athenaeum.yaml` > code default",
        # Generic invocation is `fn(None)`, which this resolver reports as
        # `None` (unset -- the caller applies its own default; see the
        # resolver's own docstring for why that differs from
        # `resolve_google_contact_keys`'s always-empty default). `None`
        # would read as "the default is nothing", which misdescribes the
        # shipped behaviour -- curated instead.
    },
}

# The two synthetic rows resolve_index_globs expands to.
_INDEX_GLOBS_ROWS = [
    ("recall.include_globs", "—"),
    ("recall.exclude_globs", "—"),
]


def _own_call_site_literals(node: ast.FunctionDef) -> list[str]:
    literals: list[str] = []

    class _V(ast.NodeVisitor):
        def visit_Call(self, call: ast.Call) -> None:
            for arg in call.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    literals.append(arg.value)
            for kw in call.keywords:
                if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    literals.append(kw.value.value)
            self.generic_visit(call)

    for stmt in node.body:
        _V().visit(stmt)
    return literals


def _called_private_helpers(node: ast.FunctionDef) -> list[str]:
    names: list[str] = []

    class _V(ast.NodeVisitor):
        def visit_Call(self, call: ast.Call) -> None:
            if isinstance(call.func, ast.Name) and call.func.id.startswith("_resolve"):
                if call.func.id not in names:
                    names.append(call.func.id)
            self.generic_visit(call)

    for stmt in node.body:
        _V().visit(stmt)
    return names


class _ResolverInfo:
    def __init__(self, name: str, node: ast.FunctionDef, module: str, docstring: str) -> None:
        self.name = name
        self.node = node
        self.module = module
        self.docstring = docstring
        self.yaml_path: str | None = None
        self.env_var: str | None = None


def _collect_resolvers() -> tuple[list[_ResolverInfo], dict[str, ast.FunctionDef]]:
    all_funcs: dict[str, ast.FunctionDef] = {}
    resolvers: list[_ResolverInfo] = []
    for source_path in settings_sources():
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        for n in tree.body:
            if not isinstance(n, ast.FunctionDef):
                continue
            all_funcs[n.name] = n
            if n.name.startswith("resolve_"):
                resolvers.append(
                    _ResolverInfo(n.name, n, source_path.stem, ast.get_docstring(n) or "")
                )
    return resolvers, all_funcs


def _find_env_var(info: _ResolverInfo, all_funcs: dict[str, ast.FunctionDef]) -> str | None:
    own_src = ast.unparse(info.node)
    found = _ENV_VAR_RE.findall(own_src)
    if found:
        return found[0]
    for helper_name in _called_private_helpers(info.node):
        helper_node = all_funcs.get(helper_name)
        if helper_node is None:
            continue
        helper_src = ast.unparse(helper_node)
        found = _ENV_VAR_RE.findall(helper_src)
        if found:
            return found[0]
    return None


def _all_env_vars(info: _ResolverInfo, all_funcs: dict[str, ast.FunctionDef]) -> list[str]:
    """Every distinct ``ATHENAEUM_*`` literal a resolver (and its ``_resolve*``
    helpers) mentions, in first-seen order. A resolver's section names only
    the first (:func:`_find_env_var`); this is the full set."""
    names: list[str] = []
    nodes = [info.node] + [
        all_funcs[h] for h in _called_private_helpers(info.node) if h in all_funcs
    ]
    for node in nodes:
        for name in _ENV_VAR_RE.findall(ast.unparse(node)):
            if name not in names:
                names.append(name)
    return names


class AmbiguousYamlKeyError(ValueError):
    """A resolver docstring cites backticked dotted keys but none is the
    resolver's own (issue athenaeum#2104)."""


#: Resolvers whose yaml key legitimately does NOT mirror the resolver name
#: (a renamed knob, a nested sub-key). Each value must still be cited in the
#: docstring; :func:`_select_exact_key` raises otherwise. Keep this tiny --
#: a new entry is a decision to document a name/key divergence, not a way to
#: silence the leaf-match check.
_YAML_KEY_OVERRIDES: dict[str, str] = {
    "resolve_push_token_budget": "push_budget.tokens_per_turn",
    "resolve_screening": "screening.medical.action",
}


def _singular(token: str) -> str:
    return token[:-1] if len(token) > 3 and token.endswith("s") else token


def _leaf_match_len(leaf_tokens: list[str], key: str) -> int:
    """How strongly *key* matches the resolver leaf, or 0 for no match.

    ``resolve_<leaf>`` is named for its key's last segment, but the resolver
    name often spells more of the path (``resolve_spend_max_tokens_per_run``
    -> ``spend.max_tokens_per_run``; ``resolve_off_corpus_adapter_name`` ->
    ``off_corpus.adapter``) or carries a suffix
    (``resolve_delta_max_affected_clusters`` ->
    ``librarian.delta.max_affected_clusters``). The key's last segment must appear as a contiguous
    run of ``_``-separated tokens in the leaf; each further trailing segment
    that still extends the contiguous run adds its tokens, so the key that
    explains MORE of the resolver name outranks one that shares only the final
    word. An exact last-segment match earns a bonus. Equal scores are the
    caller's problem to reject, never to break by citation order.
    """
    leaf = [_singular(t) for t in leaf_tokens]
    segments = [[_singular(t) for t in seg.split("_")] for seg in key.split(".")]

    def contains(run: list[str]) -> bool:
        n = len(run)
        return any(leaf[i : i + n] == run for i in range(len(leaf) - n + 1))

    best = 0
    run: list[str] = []
    for seg in reversed(segments):
        run = seg + run
        if not contains(run):
            break
        best = len(run)
    if best and segments[-1] == leaf:
        best += 100
    return best


def _select_exact_key(name: str, docstring: str) -> str | None:
    """Pick the backticked dotted key in *docstring* that belongs to resolver *name*.

    A resolver ``resolve_<leaf>`` owns the key that best explains ``<leaf>``
    (see :func:`_leaf_match_len`). Picking the FIRST backticked key instead
    mis-sectioned any knob whose docstring cites a precedent key before its
    own (issue athenaeum#2104).

    Returns ``None`` when the docstring cites no candidate key at all
    (``athenaeum.*`` is the config file or a module path, not a key); the
    caller then requires an explicit declaration. Raises
    :class:`AmbiguousYamlKeyError` -- naming the resolver and the keys seen --
    when keys are cited but none matches, or when two DISTINCT keys tie for
    best: the citation order of a precedent mention must never decide.
    """
    keys = list(
        dict.fromkeys(
            k
            for k in _EXACT_BACKTICK_DOTTED.findall(docstring)
            if k.split(".")[0] != "athenaeum"
        )
    )
    override = _YAML_KEY_OVERRIDES.get(name)
    if override is not None:
        if override not in keys:
            raise AmbiguousYamlKeyError(
                f"{name}: _YAML_KEY_OVERRIDES names {override!r} but the "
                f"docstring cites only {keys!r}."
            )
        return override
    if not keys:
        return None
    leaf_tokens = name.removeprefix("resolve_").split("_")
    scores = {k: _leaf_match_len(leaf_tokens, k) for k in keys}
    top = max(scores.values())
    if top == 0:
        raise AmbiguousYamlKeyError(
            f"{name}: no backticked dotted key in its docstring matches the "
            f"resolver's leaf {'_'.join(leaf_tokens)!r}; keys seen: {keys!r}. "
            "Cite the resolver's own key in the docstring, or add the "
            "resolver to _YAML_KEY_OVERRIDES."
        )
    tied = [k for k in keys if scores[k] == top]
    if len(tied) > 1:
        raise AmbiguousYamlKeyError(
            f"{name}: keys {tied!r} tie as the best match for leaf "
            f"{'_'.join(leaf_tokens)!r}; reword the docstring so only the "
            "resolver's own key is backticked, or add the resolver to "
            "_YAML_KEY_OVERRIDES."
        )
    return tied[0]


#: Resolvers whose docstring cites NO backticked dotted key of their own. The
#: generator will not guess a path from prose or call-site literals: each must
#: be declared here (value ``None`` = genuinely no yaml key), or cite its key
#: in backticks. Paths below are the keys the resolver bodies actually read.
_YAML_PATH_DECLARED: dict[str, str | None] = {
    # reads owner.uid / owner.google_contact / owner.aliases / owner.emails
    "resolve_owner": "owner",
    "resolve_google_contact_keys": "dedupe.google_contact_keys",
    "resolve_push_after_run": "librarian.push_after_run",
    "resolve_pull_before_run": "librarian.pull_before_run",
    "resolve_min_cluster_cohesion_scopes": "librarian.min_cluster_cohesion_scopes",
    "resolve_reasoning_tier_any_screen_enabled": None,  # env-only
    "resolve_hook_budget_seconds": None,  # env-only (issue athenaeum#2204)
    "resolve_search_backend": "search_backend",
    "resolve_auto_recall": "auto_recall",
    "resolve_model_rates": "pricing",
    "resolve_dimensions": "dimensions",
    "resolve_embedding_model": "vector.embedding_model",
    "resolve_retention_pack_overrides": "erasure.retention_packs",
    "resolve_access_declared": "access",
}


#: Resolvers whose key is read from a file other than ``athenaeum.yaml``. The
#: generic precedence text would name ``athenaeum.yaml``, which for these keys
#: is the place the value is refused, so the text is stated here instead.
_PRECEDENCE_OVERRIDES: dict[str, str] = {
    "resolve_decisions_notify": (
        "per-user `notify.yaml` > code default (never read from `athenaeum.yaml`)"
    ),
}


def _find_yaml_path(info: _ResolverInfo) -> str | None:
    exact = _select_exact_key(info.name, info.docstring)
    if exact:
        return exact
    if info.name in _YAML_PATH_DECLARED:
        return _YAML_PATH_DECLARED[info.name]
    raise AmbiguousYamlKeyError(
        f"{info.name}: docstring cites no backticked dotted yaml key and the "
        "resolver is not in _YAML_PATH_DECLARED. Cite the key in backticks "
        "(e.g. ``section.leaf``) or declare it."
    )


def _live_resolver(info: _ResolverInfo, config_mod: Any) -> Any:
    """The live function: from ``athenaeum.config`` when it offers the name, else
    from the settings module that defines it (``trust_policy_settings`` is not
    re-exported)."""
    fn = getattr(config_mod, info.name, None)
    if fn is None:
        fn = getattr(importlib.import_module(f"athenaeum.{info.module}"), info.name)
    return fn


def _invoke_default(info: _ResolverInfo, config_mod: Any) -> Any:
    fn = _live_resolver(info, config_mod)
    params = list(inspect.signature(fn).parameters.keys())
    if params and params[0] == "knowledge_dir":
        return fn(_PLACEHOLDER_KNOWLEDGE_ROOT, {})
    return fn(None)


def _group_key(yaml_path: str | None) -> str:
    if not yaml_path or yaml_path == "—":
        return "zzz-other"
    return yaml_path.split(".")[0]


#: Module-level assignments in ``config.py`` that only NAME retired settings so a
#: stale config gets a notice. An ``ATHENAEUM_*`` literal inside one is not a
#: live variable and must not be listed as one. Mirrored in
#: ``scripts/check_env_docs.py`` (the two scripts share no code).
_REMOVED_SETTINGS_TABLES = frozenset(
    {"_REMOVED_CONFIG_KEYS", "_REMOVED_ENV_VARS", "_REMOVED_CONFIG_VALUES"}
)


def _without_removed_settings_tables(text: str) -> str:
    """*text* of ``config.py`` with the removed-settings table assignments blanked.

    Uses the ast line span of each such assignment (not a text heuristic); line
    numbers are preserved. A name also used elsewhere in the file keeps its
    other occurrences.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return text
    lines = text.splitlines(keepends=True)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
        else:
            continue
        if any(t.id in _REMOVED_SETTINGS_TABLES for t in targets):
            for i in range(node.lineno - 1, (node.end_lineno or node.lineno)):
                lines[i] = "\n"
    return "".join(lines)


def _scan_env_vars_in_tree(root: Path) -> dict[str, list[str]]:
    """Every ``ATHENAEUM_*`` literal under *root*, mapped to the sorted
    relative paths of the ``*.py`` files that mention it.

    This is deliberately the SAME shape of scan
    ``scripts/check_env_docs.py``'s ``scan_tree`` runs (issue athenaeum#688/#1376)
    — that script gates "every `ATHENAEUM_*` read by `src/` must be documented
    in `docs/reference/configuration.md`" over the WHOLE tree, not just
    `config.py`. AC1 only asks this generator to document every `resolve_*`
    in `config.py`, which is a real subset: plenty of operator-facing env
    vars are read by a resolver in a DIFFERENT module (`fingerprint.py`,
    `clusters.py`, `batch_state.py`, ...), by the per-knob model-routing
    table, or directly by the CLI layer with no resolver at all. Rather than
    let generating this page regress the existing env-docs gate, every such
    var gets an entry in the "Other environment variables" appendix (see
    :func:`_render`) — naming the file(s) that reference it, which is exactly
    as much as a mechanical scan can honestly claim.
    """
    found: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        is_settings = path.name in _CONFIG_LAYER_NAMES or path.name.endswith("_settings.py")
        if is_settings:
            text = _without_removed_settings_tables(text)
        names = set(_ENV_VAR_RE.findall(text))
        if not names:
            continue
        # A settings module is part of the config layer: report it under
        # ``config.py`` so moving a resolver does not change the page.
        rel = str((path.with_name("config.py") if is_settings else path).relative_to(REPO_ROOT))
        for name in names:
            refs = found.setdefault(name, [])
            if rel not in refs:
                refs.append(rel)
    return found


#: The model-choosing knobs `resolve_model` is called for, each with its own
#: `DEFAULT_*_MODEL` constant in the calling module (issue athenaeum#1278's
#: `tests/test_configuration_doc_model_defaults.py` pins this exact set and
#: reads these same live constants — this table is generated to match that
#: pre-existing gate rather than duplicate a hand-typed copy of it). Every
#: value below is read from the live module, never a literal string, so a
#: model bump can't silently drift the doc from the code.
#: (label, knob, module_attr_path, used_by)
_MODEL_KNOBS: tuple[tuple[str, str, str, str], ...] = (
    ("Classifier", "classify", "athenaeum.config:DEFAULT_CLASSIFY_MODEL",
     "Tier-2 classifier and the C4 contradiction detector — one knob by design."),
    ("Writer", "write", "athenaeum.tiers:DEFAULT_WRITE_MODEL", "Tier-3 wiki writer."),
    ("Topic extractor", "topic", "athenaeum.query_topics:DEFAULT_TOPIC_MODEL",
     "`athenaeum query-topics` recall query rewriting."),
    ("Resolver", "resolve", "athenaeum.resolutions:DEFAULT_RESOLVE_MODEL",
     "Contradiction resolver (proposes a winner once the detector flags a conflict)."),
    ("Reasoning tier 1", "reasoning_t1", "athenaeum.reasoning_tiers:DEFAULT_T1_MODEL",
     "First-pass model for the reasoning-tier chain."),
    ("Reasoning tier 2", "reasoning_t2", "athenaeum.reasoning_tiers:DEFAULT_T2_MODEL",
     "Escalation model for the reasoning-tier chain."),
    ("Rule proposals", "rule_proposals", "athenaeum.rule_proposals:DEFAULT_RULE_PROPOSALS_MODEL",
     "Rule-proposal drafting call."),
    ("Triage page reader", "triage", "athenaeum.triage_researcher:DEFAULT_TRIAGE_MODEL",
     "`athenaeum triage run` with `triage.researcher: page-reader`."),
)


def _models_table_lines() -> list[str]:
    lines = ["## Models", ""]
    lines.append(
        "All model values are free-form model-id strings passed to the Anthropic SDK. "
        "One row per model-choosing knob passed to `config.resolve_model` — see "
        "`resolve_model` above for the shared resolution mechanism. Each Default value "
        "below is read live from the knob's own module, never a hand-typed copy."
    )
    lines.append("")
    lines.append("| Knob | Env var | YAML key | Default | Used by |")
    lines.append("|---|---|---|---|---|")
    for label, knob, attr_path, used_by in _MODEL_KNOBS:
        module_name, attr_name = attr_path.split(":")
        module = importlib.import_module(module_name)
        default = getattr(module, attr_name)
        env_var = f"ATHENAEUM_{knob.upper()}_MODEL"
        lines.append(
            f"| {label} | `{env_var}` | `models.{knob}` | `{default}` | {used_by} |"
        )
    lines.append("")
    return lines


def generate() -> str:
    """Return the full generated ``docs/reference/configuration.md`` text."""
    # Clear ATHENAEUM_* env vars for the duration of default-invocation so an
    # operator's ambient environment cannot change the generated file.
    saved_env = {k: v for k, v in os.environ.items() if k.startswith("ATHENAEUM_")}
    for k in saved_env:
        del os.environ[k]
    try:
        import athenaeum.config as config_mod

        resolvers, all_funcs = _collect_resolvers()
        rows: list[dict[str, str]] = []
        for r in resolvers:
            curated = _CURATED.get(r.name)
            if curated and curated.get("multi"):
                # resolve_index_globs: two synthetic rows, real docstring shared.
                effect = _clean_docstring(r.docstring)
                for yaml_path, env_var in _INDEX_GLOBS_ROWS:
                    leaf = yaml_path.rsplit(".", 1)[-1]
                    rows.append(
                        {
                            "name": f"{r.name} ({leaf})",
                            "yaml_path": f"`{yaml_path}`",
                            "env_var": env_var,
                            "cli_flag": "—",
                            "default": "`None` (unset — index everything)",
                            "precedence": "`athenaeum.yaml` > code default",
                            "effect": effect,
                        }
                    )
                continue
            if curated:
                rows.append(
                    {
                        "name": r.name,
                        "yaml_path": curated["yaml_path"],
                        "env_var": curated["env_var"],
                        "cli_flag": curated["cli_flag"],
                        "default": curated["default"],
                        "precedence": curated["precedence"],
                        "effect": _clean_docstring(r.docstring),
                    }
                )
                continue

            yaml_path = _find_yaml_path(r)
            env_var = _find_env_var(r, all_funcs)
            default_value = _invoke_default(r, config_mod)

            has_env = env_var is not None
            has_yaml = yaml_path is not None
            if has_env and has_yaml:
                precedence = "environment variable > `athenaeum.yaml` > code default"
            elif has_yaml:
                precedence = "`athenaeum.yaml` > code default"
            elif has_env:
                precedence = "environment variable > code default"
            else:
                precedence = "code default only (no yaml key or env var of its own)"
            precedence = _PRECEDENCE_OVERRIDES.get(r.name, precedence)

            rows.append(
                {
                    "name": r.name,
                    "yaml_path": f"`{yaml_path}`" if yaml_path else "—",
                    "env_var": f"`{env_var}`" if env_var else "—",
                    "cli_flag": "—",
                    "default": _format_value(default_value),
                    "precedence": precedence,
                    "effect": _clean_docstring(r.docstring),
                }
            )

        # Group and sort deterministically: by yaml-path top-level section,
        # then by yaml path (or name, for the no-yaml-key group) within it.
        def sort_key(row: dict[str, str]) -> tuple[str, str]:
            yp = row["yaml_path"].strip("`")
            return (yp if yp != "—" else "~" + row["name"], row["name"])

        groups: dict[str, list[dict[str, str]]] = {}
        for row in rows:
            yp = row["yaml_path"].strip("`") if row["yaml_path"] != "—" else None
            key = _group_key(yp)
            groups.setdefault(key, []).append(row)
        for key in groups:
            groups[key].sort(key=sort_key)

        covered_env_vars = {
            row["env_var"].strip("`") for row in rows if row["env_var"] != "—"
        }
        # A resolver that reads several variables (e.g. a renamed knob plus
        # its deprecated alias) gets a section naming only the first, so the
        # appendix would list the sibling(s) but not the one the section
        # names. List every variable of such a resolver in the appendix.
        multi_var_resolvers = {
            name
            for r in resolvers
            if len(names := _all_env_vars(r, all_funcs)) > 1
            for name in names
        }
        env_by_file = _scan_env_vars_in_tree(SRC_DIR)
        other_env_vars = {
            name: files
            for name, files in env_by_file.items()
            if name not in covered_env_vars or name in multi_var_resolvers
        }

        return _render(groups, other_env_vars)
    finally:
        for k in list(os.environ):
            if k.startswith("ATHENAEUM_"):
                del os.environ[k]
        os.environ.update(saved_env)


def _render(
    groups: dict[str, list[dict[str, str]]], other_env_vars: dict[str, list[str]]
) -> str:
    lines: list[str] = []
    lines.append("# Configuration Reference")
    lines.append("")
    lines.append(
        "This page is GENERATED from `src/athenaeum/config.py` by "
        "`scripts/gen_config_reference.py` — do not hand-edit it. CI "
        "(`tests/test_generated_docs_parity.py`) regenerates it and fails the "
        "build on any diff. To change an entry, change the resolver's own "
        "docstring (or its default/precedence, if that's what actually "
        "changed) and regenerate:"
    )
    lines.append("")
    lines.append("```")
    lines.append("python scripts/gen_config_reference.py")
    lines.append("```")
    lines.append("")
    lines.append(
        "Every `resolve_*` function in `athenaeum.config` and the settings modules "
        "beside it appears below, grouped by "
        "the top-level `athenaeum.yaml` section it reads (or under **Other** when it "
        "reads no yaml key of its own). `athenaeum.yaml` lives at the knowledge root "
        "(`<knowledge_root>/athenaeum.yaml`, default `~/knowledge/athenaeum.yaml`). An "
        "em dash (—) means that layer does not exist for a given knob."
    )
    lines.append("")
    lines.append(
        "Defaults were captured by actually invoking each resolver with no config and "
        "no `ATHENAEUM_*` environment variables set, except for a small, explicit set "
        "of resolvers whose signature takes a required non-config argument (a model "
        "knob, a decay bucket, a recall backend) or whose return value is a "
        "filesystem path relative to a knowledge root — those are hand-annotated "
        "because invoking them generically would either be meaningless (no single "
        "\"the\" default) or bake this generator's own machine into a committed file."
    )
    lines.append("")

    lines.extend(_models_table_lines())

    for key in sorted(groups.keys()):
        rows = groups[key]
        heading = "Other (no yaml key of its own)" if key == "zzz-other" else f"`{key}`"
        lines.append(f"## {heading}")
        lines.append("")
        for row in rows:
            lines.append(f"### `{row['name']}`")
            lines.append("")
            lines.append(f"- **YAML path:** {row['yaml_path']}")
            lines.append(f"- **Environment variable:** {row['env_var']}")
            lines.append(f"- **CLI flag:** {row['cli_flag']}")
            lines.append(f"- **Default:** {row['default']}")
            lines.append(f"- **Precedence:** {row['precedence']}")
            lines.append("")
            if row["effect"]:
                lines.append(row["effect"])
                lines.append("")

    if other_env_vars:
        lines.append("## Other environment variables")
        lines.append("")
        lines.append(
            "`ATHENAEUM_*` variables read somewhere in `src/` that are NOT sourced "
            "from a `config.py` `resolve_*` function — either a resolver in a "
            "different module (e.g. `fingerprint.py`, `clusters.py`, "
            "`batch_state.py`), a per-knob model-routing variable, or a variable "
            "read directly outside the resolver layer. A resolver that reads more "
            "than one variable (a knob and its deprecated alias) lists all of "
            "them here, since its section names only one. Listed here (rather than "
            "omitted) so this page stays the complete answer to \"what "
            "`ATHENAEUM_*` variables exist\" — the same guarantee "
            "`scripts/check_env_docs.py` enforces in both directions."
        )
        lines.append("")
        lines.append("| Env var | Referenced in |")
        lines.append("|---|---|")
        for name in sorted(other_env_vars.keys()):
            files = ", ".join(f"`{f}`" for f in sorted(other_env_vars[name]))
            lines.append(f"| `{name}` | {files} |")
        lines.append("")

    text = "\n".join(lines)
    # Collapse any accidental run of 3+ blank lines produced by the literal-
    # block renderer, and guarantee a single trailing newline.
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.rstrip("\n") + "\n"


def main(argv: list[str] | None = None) -> int:
    OUTPUT.write_text(generate(), encoding="utf-8")
    print(f"gen_config_reference: wrote {OUTPUT.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
