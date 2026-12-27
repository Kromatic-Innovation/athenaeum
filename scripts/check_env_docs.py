#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Fail if any ``ATHENAEUM_*`` env var is undocumented, or documented but unread
(issues athenaeum#688, athenaeum#1376).

~19 per-stage LLM tuning env vars were read by the code and documented nowhere,
because prose ("document new env vars") does not enforce itself. This check
runs the diff in **both directions**:

1. **src -> docs**: every ``ATHENAEUM_*`` name that appears in ``src/`` must be
   documented in ``docs/reference/configuration.md`` (the original athenaeum#688 gate).
2. **docs -> code**: every ``ATHENAEUM_*`` name documented in
   ``docs/reference/configuration.md`` must actually be read by something — ``src/``,
   the shipped hooks/scripts, or a known runtime-constructed family (athenaeum#1376).
   Direction 1 alone lets an operator set a documented variable that nothing
   reads and get no error and no effect.

Failure classes this is built to avoid — all are the "empty/blind side reads
as a pass" trap the issue calls out:

* **Digit-blind scan.** The var names include digits (``ATHENAEUM_REASONING_T1_
  MAX_TOKENS``). A ``[A-Z_]+`` regex truncates those to a fragment and undercounts,
  which is how the original 66/56 measurement missed four reasoning-tier vars.
  The scan here is ``ATHENAEUM_[A-Z0-9_]+``.
* **Empty any side.** If the ``src/`` scan, the docs scan, the scripts/hooks
  scan, or the derived-knob-set extraction (see below) comes back empty (a
  moved file, a broken glob, a renamed registry), the diff would be trivially
  empty and pass green. This check FAILS LOUDLY when any of them is empty.
* **Narrow scan surface (athenaeum#1376 class a).** ``ATHENAEUM_CLI`` and its
  siblings are read only by ``examples/claude-code/*.sh`` and ``scripts/``,
  outside the original ``src/``-only scan. Both directions now also scan those
  two surfaces — direction 1 still keys off ``src/`` alone (unchanged, see
  :func:`undocumented`), direction 2 treats the union as "read".
* **Runtime-constructed names (athenaeum#1376 class b).**
  ``athenaeum.provider.resolve_provider`` builds
  ``f"ATHENAEUM_{knob.upper()}_LLM_PROVIDER"`` at runtime — no literal token
  for e.g. ``ATHENAEUM_WRITE_LLM_PROVIDER`` exists anywhere in ``src/``, so a
  literal regex scan is structurally blind to it. This check expands the
  ``ATHENAEUM_<KNOB>_LLM_PROVIDER`` and ``ATHENAEUM_<KNOB>_THINKING``
  families from a knob set read live from
  :data:`athenaeum.prompt_registry.KNOBS` (see :func:`derive_knobs`) — not a
  hardcoded list — and counts those as read.

Both directions report a denominator even on success, so a green result is
evidence a sweep actually ran. Deliberately-internal / deliberately-unread
vars are listed in :data:`ALLOWLIST` / :data:`DOCS_TO_CODE_ALLOWLIST` with a
one-line reason each — never silently excluded from a scan. A
:data:`DOCS_TO_CODE_ALLOWLIST` entry that stops being necessary (the name
became read, or stopped being documented) is reported as stale rather than
silently kept (see :func:`stale_docs_to_code_allowlist`).

A third direction covers names the ``ATHENAEUM_*`` scan cannot see
(issue athenaeum#3375): every environment variable **name** read under
``src/athenaeum``, whatever its prefix (``JEV_BASE_URL``,
``KNOWLEDGE_REBUILD_TIMEOUT``, ...), must be documented in
``docs/reference/environment.md`` or ``docs/reference/configuration.md``, or
sit in :data:`HOST_ENV_ALLOWLIST` with a reason (names the host or the
operating system owns). The names are found by parsing the source for
``os.environ`` / ``os.getenv`` reads, not by grepping, so a name in a comment
does not count and a read does.

Run standalone (``python scripts/check_env_docs.py``) or via
``tests/test_env_docs.py`` (which is how CI gates it).

Exit codes:

* ``0`` — every direction clean.
* ``1`` — src -> docs: a var read by ``src/`` is undocumented (athenaeum#688,
  unchanged by athenaeum#1376).
* ``2`` — a scan side (``src/``, docs, ``scripts/``, the hooks directory, or
  the derived knob set) came back empty — loud misconfiguration, not a real
  zero.
* ``3`` — docs -> code: a documented var is read by no scanned surface, no
  family expansion, and no allowlist entry, OR a
  :data:`DOCS_TO_CODE_ALLOWLIST` entry is stale (athenaeum#1376).
* ``4`` — any-prefix: a name read under ``src/athenaeum`` is documented
  nowhere and not in :data:`HOST_ENV_ALLOWLIST`, or a
  :data:`HOST_ENV_ALLOWLIST` entry is stale (athenaeum#3375).
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
CONFIG_DOC = REPO_ROOT / "docs" / "reference" / "configuration.md"
ENVIRONMENT_DOC = REPO_ROOT / "docs" / "reference" / "environment.md"
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "examples" / "claude-code"

#: This file itself, excluded when scanning SCRIPTS_DIR (athenaeum#1376). Its
#: own docstring above wraps ``ATHENAEUM_REASONING_T1_MAX_TOKENS`` across a
#: line break, which a literal scan would harvest as the junk token
#: ``ATHENAEUM_REASONING_T1_``. Harmless either way — the widened surfaces
#: only ever EXCUSE a documented name, so a junk token can never suppress a
#: real report — but excluding this file keeps the "read" set to names
#: something genuinely reads, not names this checker's prose merely mentions.
_SELF = Path(__file__).resolve()

#: Digit-aware — the reasoning-tier vars carry a numeric tier (`T1`/`T2`), which a
#: `[A-Z_]+` scan silently truncates (issue athenaeum#688).
_ENV_RE = re.compile(r"ATHENAEUM_[A-Z0-9_]+")

#: Deliberately-internal / not-operator-facing vars that are intentionally NOT in
#: docs/reference/configuration.md. Each MUST carry a one-line reason — never a silent
#: exclusion (issue athenaeum#688). Empty today: every ATHENAEUM_* read by src/ is
#: operator-facing and documented.
ALLOWLIST: dict[str, str] = {}

#: Environment variable names read (or defaulted) under ``src/athenaeum`` that
#: the host or the operating system owns, so athenaeum documents no meaning for
#: them (issue athenaeum#3375). Each entry MUST carry a one-line reason — never
#: a silent exclusion. Anything athenaeum itself defines the meaning of does
#: not belong here; document it in ``docs/reference/environment.md``.
HOST_ENV_ALLOWLIST: dict[str, str] = {
    "TMPDIR": "POSIX temp-directory variable; used only as a neutral working directory",
    "XDG_CONFIG_HOME": "XDG Base Directory spec variable owned by the OS/desktop",
    "XDG_DATA_HOME": "XDG Base Directory spec variable owned by the OS/desktop",
    "CLAUDE_CONFIG_DIR": "set by Claude Code to relocate its own config directory",
    "CLAUDE_CODE_PLUGIN_CACHE_DIR": "read by Claude Code to relocate its plugin directory",
    "CLAUDE_CODE_SESSION_ID": "set by Claude Code for the running session",
    "CLAUDE_PROJECT_DIR": "set by Claude Code for hooks it launches",
    "ANTHROPIC_MODEL": "Anthropic/Claude Code model selector, read to label the active model",
    "CURSOR_VERSION": "set by the Cursor host; read only to detect that host",
    "GROK_HOOK_EVENT": "set by the Grok host; read only to detect that host",
    "HF_HUB_OFFLINE": "Hugging Face library switch; athenaeum only defaults it on",
    "TRANSFORMERS_OFFLINE": "Hugging Face library switch; athenaeum only defaults it on",
    "ORT_DISABLE_TELEMETRY": "ONNX Runtime switch; athenaeum only defaults it on",
}

#: Documented vars that are intentionally read by nothing this check can see,
#: and are not covered by a family expansion — the docs->code mirror of
#: :data:`ALLOWLIST` (issue athenaeum#1376). Each entry MUST carry a one-line
#: reason. Empty today: the widened scan surfaces plus the family expansion
#: in :func:`expand_families` cover every documented ATHENAEUM_* name,
#: including ``ATHENAEUM_WRITE_THINKING`` (covered because ``write`` is a
#: real member of the derived knob set — see :func:`derive_knobs`).
DOCS_TO_CODE_ALLOWLIST: dict[str, str] = {}

#: Runtime-constructed env-var name templates (issue athenaeum#1376). Each is
#: built by an f-string at the call site (see
#: ``athenaeum.provider.resolve_provider`` / ``resolve_thinking``'s
#: per-knob convention), so no literal token for the expanded name ever
#: appears in src/ — expanded per knob in :func:`expand_families`.
_ENV_VAR_FAMILY_TEMPLATES: tuple[str, ...] = (
    "ATHENAEUM_{knob}_LLM_PROVIDER",
    "ATHENAEUM_{knob}_THINKING",
)


def _scan(text: str) -> set[str]:
    return set(_ENV_RE.findall(text))


#: Module-level assignments in ``config.py`` / ``config_core.py`` that only NAME
#: retired settings so a stale config gets a notice. An ``ATHENAEUM_*`` literal inside one is not a
#: live variable and must not be listed as one. Mirrored in
#: ``scripts/gen_config_reference.py`` (the two scripts share no code).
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


def scan_tree(root: Path) -> set[str]:
    """Every ``ATHENAEUM_*`` name that appears in any ``*.py`` under *root*."""
    found: set[str] = set()
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        # ``config_core.py`` holds the removed-settings tables since athenaeum#3335.
        if path.name in ("config.py", "config_core.py"):
            text = _without_removed_settings_tables(text)
        found |= _scan(text)
    return found


def scan_docs(path: Path) -> set[str]:
    """Every ``ATHENAEUM_*`` name documented in *path*."""
    return _scan(path.read_text(encoding="utf-8"))


def scan_scripts(root: Path) -> set[str]:
    """Every ``ATHENAEUM_*`` name in ``root/**/*.py`` and ``root/**/*.sh``,
    excluding this checker's own file (see :data:`_SELF`)."""
    found: set[str] = set()
    paths = list(root.rglob("*.py")) + list(root.rglob("*.sh"))
    for path in paths:
        if path.resolve() == _SELF:
            continue
        found |= _scan(path.read_text(encoding="utf-8"))
    return found


def scan_hooks(root: Path) -> set[str]:
    """Every ``ATHENAEUM_*`` name in ``root/*.sh`` (the shipped Claude Code hooks)."""
    found: set[str] = set()
    for path in sorted(root.glob("*.sh")):
        found |= _scan(path.read_text(encoding="utf-8"))
    return found


def _is_environ(node: ast.expr) -> bool:
    """``os.environ`` or a bare ``environ`` (``from os import environ``)."""
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ"
    )


def _module_string_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "literal"`` assignments, for resolving a read whose
    argument is a constant defined in the same module (``os.environ.get(ENV_VAR)``)."""
    consts: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            consts[node.targets[0].id] = node.value.value
    return consts


def scan_env_reads(root: Path) -> set[str]:
    """Every environment variable name read under *root*, whatever its prefix
    (issue athenaeum#3375).

    Parses each ``*.py`` and collects the first argument of ``os.environ.get``
    / ``.pop`` / ``.setdefault`` and ``os.getenv``, ``os.environ[...]``, and
    ``"NAME" in os.environ``, when it is a string literal or a module-level
    string constant of the same file. A name built at run time (an f-string, a
    loop variable) is invisible here by construction; the ``ATHENAEUM_*``
    families those produce are covered by :func:`expand_families`.
    """
    found: set[str] = set()
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        consts = _module_string_constants(tree)

        def _name(arg: ast.expr) -> str | None:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                return arg.value
            if isinstance(arg, ast.Name):
                return consts.get(arg.id)
            return None

        for node in ast.walk(tree):
            arg: ast.expr | None = None
            if isinstance(node, ast.Call) and node.args:
                func = node.func
                if isinstance(func, ast.Attribute) and (
                    (func.attr in ("get", "pop", "setdefault") and _is_environ(func.value))
                    or func.attr == "getenv"
                ):
                    arg = node.args[0]
                elif isinstance(func, ast.Name) and func.id == "getenv":
                    arg = node.args[0]
            elif isinstance(node, ast.Subscript) and _is_environ(node.value):
                arg = node.slice
            elif (
                isinstance(node, ast.Compare)
                and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
                and any(_is_environ(c) for c in node.comparators)
            ):
                arg = node.left
            name = _name(arg) if arg is not None else None
            if name:
                found.add(name)
    return found


def scan_dynamic_env_reads(root: Path) -> list[str]:
    """Env reads under *root* whose name :func:`scan_env_reads` cannot see
    (issue athenaeum#3478): an f-string or other computed name, a name passed
    in as a parameter, an aliased ``os.environ`` (``env = os.environ``), and a
    whole-environment copy (``dict(os.environ)``, ``os.environ.copy()``).
    Returned as sorted ``path:line`` strings for review; ``main`` lists them
    and does not fail on them, since the names they produce cannot be read
    statically (the ``ATHENAEUM_*`` families are covered by
    :func:`expand_families`).
    """
    out: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        consts = _module_string_constants(tree)
        aliases = {
            t.id
            for n in ast.walk(tree)
            if isinstance(n, ast.Assign) and _is_environ(n.value)
            for t in n.targets
            if isinstance(t, ast.Name)
        }

        def _env(node: ast.expr) -> bool:
            return _is_environ(node) or (isinstance(node, ast.Name) and node.id in aliases)

        def _const(arg: ast.expr) -> bool:
            return (isinstance(arg, ast.Constant) and isinstance(arg.value, str)) or (
                isinstance(arg, ast.Name) and arg.id in consts
            )

        for node in ast.walk(tree):
            arg: ast.expr | None = None
            whole = False
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and _env(func.value):
                    if func.attr in ("get", "pop", "setdefault") and node.args:
                        arg = node.args[0]
                    elif func.attr in ("copy", "items", "keys", "values"):
                        whole = True
                elif (
                    isinstance(func, ast.Attribute)
                    and func.attr == "getenv"
                    or isinstance(func, ast.Name)
                    and func.id == "getenv"
                ) and node.args:
                    arg = node.args[0]
                elif (
                    isinstance(func, ast.Name)
                    and func.id in ("dict", "list", "sorted")
                    and node.args
                    and _env(node.args[0])
                ):
                    whole = True
            elif isinstance(node, ast.Subscript) and _env(node.value):
                arg = node.slice
            elif (
                isinstance(node, ast.Compare)
                and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
                and any(_env(c) for c in node.comparators)
            ):
                arg = node.left
            if whole or (arg is not None and not _const(arg)):
                rel = path.relative_to(root).as_posix()
                out.append(f"{rel}:L{node.lineno}")
    return sorted(set(out))


_DOC_TOKEN_RE = re.compile(r"[A-Z][A-Z0-9_]*[A-Z0-9]")


def scan_doc_tokens(*paths: Path) -> set[str]:
    """Every ALL-CAPS token in the given docs — a superset of the variable
    names they document, which is the safe direction for an is-it-mentioned
    check."""
    found: set[str] = set()
    for path in paths:
        found |= set(_DOC_TOKEN_RE.findall(path.read_text(encoding="utf-8")))
    return found


def undocumented_env_reads(read_names: set[str], doc_tokens: set[str]) -> set[str]:
    """Names read under ``src/athenaeum`` that no doc mentions and no
    :data:`HOST_ENV_ALLOWLIST` entry excuses (issue athenaeum#3375)."""
    return read_names - doc_tokens - set(HOST_ENV_ALLOWLIST)


def stale_host_env_allowlist(read_names: set[str]) -> set[str]:
    """:data:`HOST_ENV_ALLOWLIST` entries nothing reads any more — reported, so
    the list cannot rot into a standing excuse."""
    return set(HOST_ENV_ALLOWLIST) - read_names


def derive_knobs() -> set[str]:
    """The canonical per-knob model-routing namespace, read live from
    :data:`athenaeum.prompt_registry.KNOBS` (issue athenaeum#1376) — the same
    single source of truth the spend-ledger per-knob attribution and
    ``athenaeum.librarian._LIBRARIAN_ROUTED_KNOBS`` key off (see that
    constant's docstring in ``librarian.py``, and
    ``TestLibrarianRoutedKnobsDerivation`` in ``tests/test_pricing_config.py``,
    which pins the librarian-routed split against it). Deliberately NOT
    re-derived by grepping ``resolve_provider(...)`` / ``resolve_thinking(...)``
    call sites here: ``prompt_registry.KNOBS`` already IS "the knob set src/
    actually uses" and is the one place a ninth knob can't be added without
    something failing loudly too.
    """
    from athenaeum import prompt_registry

    return set(prompt_registry.KNOBS)


def expand_families(knobs: set[str]) -> set[str]:
    """Every concrete name in each :data:`_ENV_VAR_FAMILY_TEMPLATES` family for
    each *knob* (issue athenaeum#1376) — treated as read even though no
    literal token for it exists anywhere in ``src/``."""
    return {
        template.format(knob=knob.upper())
        for knob in knobs
        for template in _ENV_VAR_FAMILY_TEMPLATES
    }


def undocumented(src_vars: set[str], doc_vars: set[str]) -> set[str]:
    """Names read by src/ that are neither documented nor allowlisted.

    src -> docs direction (issue athenaeum#688). Unchanged by athenaeum#1376:
    keys off ``src_vars``/``doc_vars`` only, exactly as before — the widened
    scripts/hooks surfaces and the family expansion feed the docs -> code
    direction (:func:`unread`) only.
    """
    return src_vars - doc_vars - set(ALLOWLIST)


def unread(doc_vars: set[str], read_vars: set[str]) -> set[str]:
    """Names documented in docs/reference/configuration.md that no scanned surface or
    family expansion reads, and that are not docs->code-allowlisted (issue
    athenaeum#1376). *read_vars* is the union of every surface this check
    treats as "read" — see :func:`main`.
    """
    return doc_vars - read_vars - set(DOCS_TO_CODE_ALLOWLIST)


def stale_docs_to_code_allowlist(doc_vars: set[str], read_vars: set[str]) -> set[str]:
    """:data:`DOCS_TO_CODE_ALLOWLIST` entries that no longer need to exist
    (issue athenaeum#1376): either the name is no longer documented, or some
    surface/family now reads it. A stale entry would otherwise sit forever
    excusing a name nothing needs excusing — this makes that rot visible
    instead of "not visible = presumed fine".
    """
    stale: set[str] = set()
    for name in DOCS_TO_CODE_ALLOWLIST:
        if name not in doc_vars or name in read_vars:
            stale.add(name)
    return stale


def main(argv: list[str] | None = None) -> int:
    src_vars = scan_tree(SRC_DIR)
    doc_vars = scan_docs(CONFIG_DOC)
    scripts_vars = scan_scripts(SCRIPTS_DIR)
    hooks_vars = scan_hooks(HOOKS_DIR)

    # Fail loud if any side is empty — a comparison that passes because a scan
    # matched nothing is the exact silent-pass class this check exists to
    # prevent.
    if not src_vars:
        print(
            f"env-docs: ERROR no ATHENAEUM_* vars found under {SRC_DIR} — the scan "
            "is broken (moved src/? bad glob?); refusing to report a false pass.",
            file=sys.stderr,
        )
        return 2
    if not doc_vars:
        print(
            f"env-docs: ERROR no ATHENAEUM_* vars found in {CONFIG_DOC} — the docs "
            "scan is broken; refusing to report a false pass.",
            file=sys.stderr,
        )
        return 2
    if not scripts_vars:
        print(
            f"env-docs: ERROR no ATHENAEUM_* vars found under {SCRIPTS_DIR} — the "
            "scripts scan is broken (moved scripts/? bad glob?); refusing to "
            "report a false pass.",
            file=sys.stderr,
        )
        return 2
    if not hooks_vars:
        print(
            f"env-docs: ERROR no ATHENAEUM_* vars found under {HOOKS_DIR} — the "
            "hooks scan is broken (moved examples/claude-code/? bad glob?); "
            "refusing to report a false pass.",
            file=sys.stderr,
        )
        return 2

    knobs = derive_knobs()
    if not knobs:
        print(
            "env-docs: ERROR athenaeum.prompt_registry.KNOBS came back empty — the "
            "knob derivation is broken (renamed registry? empty _META_ROWS?); "
            "refusing to report a false pass.",
            file=sys.stderr,
        )
        return 2

    # --- direction 1: src -> docs (issue athenaeum#688, unchanged) ---
    missing = undocumented(src_vars, doc_vars)
    documented_count = len(src_vars & doc_vars) + len(set(ALLOWLIST) & src_vars)
    denom = (
        f"{documented_count} documented of {len(src_vars)} ATHENAEUM_* vars read by "
        f"src/ ({len(ALLOWLIST)} allowlisted)"
    )

    if missing:
        print(f"env-docs: FAIL — {denom}", file=sys.stderr)
        print(
            "env-docs: the following ATHENAEUM_* vars are read by src/ but are NOT "
            "documented in docs/reference/configuration.md (add them there with a default and "
            "what they control, or allowlist with a reason in check_env_docs.py):",
            file=sys.stderr,
        )
        for name in sorted(missing):
            print(f"  - {name}", file=sys.stderr)
        return 1

    print(f"env-docs: OK — {denom}")

    # --- direction 2: docs -> code (issue athenaeum#1376) ---
    families = expand_families(knobs)
    read_vars = src_vars | scripts_vars | hooks_vars | families
    unread_names = unread(doc_vars, read_vars)
    stale_allowlist = stale_docs_to_code_allowlist(doc_vars, read_vars)

    read_count = len(doc_vars & read_vars) + len(set(DOCS_TO_CODE_ALLOWLIST) & doc_vars)
    denom_reverse = (
        f"{read_count} read of {len(doc_vars)} ATHENAEUM_* vars documented in "
        f"{CONFIG_DOC} ({len(DOCS_TO_CODE_ALLOWLIST)} allowlisted)"
    )

    if unread_names or stale_allowlist:
        print(f"env-docs: FAIL (docs->code) — {denom_reverse}", file=sys.stderr)
        if unread_names:
            print(
                "env-docs: the following ATHENAEUM_* vars are documented in "
                "docs/reference/configuration.md but are read by no scanned surface (src/, "
                "scripts/, examples/claude-code/) and covered by no known runtime "
                "family (add a reader, remove the doc entry, or allowlist with a "
                "reason in check_env_docs.py's DOCS_TO_CODE_ALLOWLIST):",
                file=sys.stderr,
            )
            for name in sorted(unread_names):
                print(f"  - {name}", file=sys.stderr)
        if stale_allowlist:
            print(
                "env-docs: the following DOCS_TO_CODE_ALLOWLIST entries are stale "
                "(no longer documented, or now read by a scanned surface/family) — "
                "remove them:",
                file=sys.stderr,
            )
            for name in sorted(stale_allowlist):
                print(f"  - {name}", file=sys.stderr)
        return 3

    print(f"env-docs: OK (docs->code) — {denom_reverse}")

    # --- direction 3: any-prefix names read under src/athenaeum (athenaeum#3375) ---
    read_names = scan_env_reads(SRC_DIR / "athenaeum")
    if not read_names:
        print(
            f"env-docs: ERROR no environment reads found under {SRC_DIR / 'athenaeum'} — the "
            "AST scan is broken; refusing to report a false pass.",
            file=sys.stderr,
        )
        return 2
    doc_tokens = scan_doc_tokens(ENVIRONMENT_DOC, CONFIG_DOC)
    missing_any = undocumented_env_reads(read_names, doc_tokens)
    stale_host = stale_host_env_allowlist(read_names)
    denom_any = (
        f"{len(read_names) - len(missing_any)} documented or allowlisted of "
        f"{len(read_names)} environment variable names read under src/ "
        f"({len(HOST_ENV_ALLOWLIST)} host-owned allowlisted)"
    )
    if missing_any or stale_host:
        print(f"env-docs: FAIL (any-prefix) — {denom_any}", file=sys.stderr)
        if missing_any:
            print(
                "env-docs: the following environment variables are read under "
                "src/athenaeum but are documented in neither "
                "docs/reference/environment.md nor docs/reference/configuration.md "
                "(document them, or — only for names the host or OS owns — add "
                "them to HOST_ENV_ALLOWLIST with a reason):",
                file=sys.stderr,
            )
            for name in sorted(missing_any):
                print(f"  - {name}", file=sys.stderr)
        if stale_host:
            print(
                "env-docs: the following HOST_ENV_ALLOWLIST entries are read by "
                "nothing under src/athenaeum — remove them:",
                file=sys.stderr,
            )
            for name in sorted(stale_host):
                print(f"  - {name}", file=sys.stderr)
        return 4

    print(f"env-docs: OK (any-prefix) — {denom_any}")

    # --- review list: reads whose name is not a constant (athenaeum#3478) ---
    dynamic = scan_dynamic_env_reads(SRC_DIR / "athenaeum")
    if dynamic:
        print(
            f"env-docs: REVIEW — {len(dynamic)} environment reads under src/athenaeum "
            "have a name the scan cannot read statically (f-string, parameter, aliased "
            "os.environ, whole-environment copy); confirm each is documented by hand "
            "or covered by a known family:"
        )
        for site in dynamic:
            print(f"  - {site}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
