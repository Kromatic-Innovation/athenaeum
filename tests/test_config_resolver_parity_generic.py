# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#555 (M27) — a GENERIC parity test over every ``config.resolve_*``.

``tests/test_config_parity.py`` mirrors the resolver surface BY HAND: it
hand-picks a handful of knobs and asserts their precedence. That means a new
or CHANGED resolver that silently stops reading its documented yaml key (or
env var) slips through unless someone remembers to add a matching hand test.
This is not hypothetical — commit 4324f04 (athenaeum#512/#513) fixed exactly this:
the contradiction-resolver model's ``_get_model`` (in ``resolutions.py``) had
its own hand-rolled env/yaml chain that never consulted ``models.resolve``,
and the hand-written parity suite did not catch it because nobody had
written a case for it.

This module instead ENUMERATES every ``resolve_*`` function on
``athenaeum.config`` and the settings modules via ``inspect.getmembers`` — no
hand-maintained list —
and, for each one, uses the resolver's OWN SOURCE CODE to discover which
yaml key(s) and env var(s) it references, then verifies BY CONSTRUCTION that
setting those values actually changes the resolver's return value. A
resolver added tomorrow is automatically pulled into this test with zero
edits here.

Strategy (see ``_literal_probe`` / ``_env_and_yaml_literals``):

1. Enumerate ``resolve_*`` functions defined in each module via
   ``inspect.getmembers(module, inspect.isfunction)``.
2. For each resolver, use ``inspect.getsource`` + ``ast`` to collect every
   string-literal argument passed to any function call in its body (this
   covers both a direct ``some_dict.get("key")`` call AND a resolver that
   delegates to a shared private helper like ``_resolve_positive_int_knob(
   config, "page_warn_bytes", "ATHENAEUM_PAGE_WARN_BYTES", 8192)`` — the key
   and env var show up as call-site literal arguments either way). Literals
   matching ``ATHENAEUM_[A-Z0-9_]+`` are candidate env vars; other
   lowercase-identifier-shaped literals are candidate yaml keys.
3. Because resolvers nest yaml keys to different depths (``librarian.max_
   merge_sources`` vs. the two-deep ``librarian.delta.enabled`` vs. the
   three-deep ``owner.asserter`` under ``owner``), and the literal-discovery
   order doesn't reliably reflect nesting order (a delegated helper's own
   literals are appended after the call site's), we don't guess ONE nesting
   and hand-assert it. Instead we try EVERY plausible nesting (every
   contiguous suffix of the discovered key list, forward and reversed) as a
   candidate config dict with a unique sentinel at the leaf, call the
   resolver, and require that AT LEAST ONE candidate changes the resolver's
   output relative to the ``config=None`` baseline. This sidesteps the
   ordering ambiguity while still proving the resolver actually reads
   *something* it claims to read — a resolver that silently stopped reading
   its key would make EVERY candidate a no-op, exactly the athenaeum#512 failure
   shape.
4. Independently, for each discovered ``ATHENAEUM_*`` literal, set that env
   var to a sentinel string (via ``monkeypatch``) and require the resolver's
   output differs from the no-env baseline (again trying config=None and a
   couple of representative configs, since some resolvers only consult the
   env var and ignore config entirely).

Exclusions (kept minimal, each justified, and asserted-closed so a new
resolver cannot silently join the exclusion set without this file changing):

- ``resolve_cache_dir``: takes NO ``config`` parameter at all (signature is
  ``resolve_cache_dir(cache_dir: Path | None = None)``); it resolves the
  cache directory from an explicit ``cache_dir`` arg, then
  ``ATHENAEUM_CACHE_DIR``, then a code default. It has an env var (verified
  below) but genuinely no yaml key — excluded from the yaml-key check only.
- ``resolve_model``: a generic parameterized helper
  (``resolve_model(knob, env_var, default, config)``) — the yaml key and env
  var are CALLER-supplied arguments, not literals baked into this function's
  body, so the source-introspection strategy cannot discover them from
  ``resolve_model`` itself. It is instead exercised directly with explicit
  arguments (still generically, not hand-listing its callers).
- ``resolve_model_rates`` (issue athenaeum#783): its yaml key (``pricing``) IS a
  static literal — ``_env_and_yaml_literals`` finds it fine — but the VALUE
  under that key is a MAPPING of operator-chosen model-id-prefix strings to
  ``[input, output]`` lists, not a scalar/bool/list/dict-of-scalars leaf like
  every other resolver in this module. ``_candidate_nestings``' sentinel
  battery (``_SENTINEL_VALUES``) has no candidate shaped
  ``{"<any-key>": [<num>, <num>]}`` — a dict-of-2-element-numeric-lists — so
  every candidate this generic prober can construct is rejected by
  ``resolve_model_rates``'s own malformed-entry validation and correctly
  returns the empty-dict baseline, which looks identical to "never read the
  key". This is a real shape gap in the prober, not evidence the resolver is
  broken: ``tests/test_pricing_config.py::TestResolveModelRates`` hand-covers
  the yaml-key-is-read property directly (valid entries change the result;
  malformed ones warn and are dropped) — the same "excluded from generic,
  covered by a direct test" treatment ``resolve_model`` gets above.

- ``resolve_standing_state_claim_kinds`` (issue athenaeum#715): returns a
  ``frozenset`` filtered against a CLOSED vocabulary (``models.CLAIM_KINDS``),
  and falls through to its default when the filtered result is empty. That is
  deliberate and load-bearing — a typo in ``standing_state_claim_kinds`` must
  not silently widen the set of claims auto-supersession may retire — but it
  means EVERY sentinel this prober can construct is, by design, dropped as
  out-of-vocabulary and returns the default, which looks identical to "never
  read the key". Same shape gap as ``resolve_model_rates`` above, same
  treatment: excluded from the generic probe, covered directly by
  ``TestClosedVocabularyResolversDirect`` at the bottom of this file, which
  sets REAL in-vocabulary values and asserts both the yaml key and the env var
  are read.

- ``resolve_recall_relevance_floor`` (issue athenaeum#1492): its first two
  parameters are ``(config, backend_name)`` — a REQUIRED, caller-supplied
  ``backend_name`` positional after ``config``, plus a keyword-only
  ``unprompted`` flag that selects between two independently-resolved knob
  families (the explicit-call floor vs. the push-path floor, AC3). Neither
  shape fits this module's two generic calling conventions (bare
  ``fn(config)`` or ``fn(knowledge_root, config)``), so — same "excluded
  from generic, covered by a direct test" treatment as ``resolve_model`` —
  it is exercised directly in ``TestResolveRecallRelevanceFloorDirect``,
  which calls it with real ``backend_name``/``unprompted`` combinations for
  both the yaml-key and the env-var channel.

- ``resolve_decay_horizon_days`` (issue athenaeum#1840): its first parameter is
  a REQUIRED ``bucket`` SELECTOR (``daily`` / ``weekly`` / anything else),
  which picks WHICH of two independent knob families to resolve.
  The generic prober only ever calls ``fn(config)``, which would pass the
  candidate config dict as the bucket and land on the no-horizon ``0``
  branch for every candidate, reading identically to "never read the key".
  Exercised directly, with real bucket names, in
  ``TestDecayHorizonResolverDirect``.

- ``resolve_page_type_field_groups`` (issue athenaeum#2197): only two literal
  keys are discoverable from its source (``librarian``, ``field_groups`` —
  the ``page_type``/``group_name`` levels below them are operator-chosen,
  not literals), so ``_candidate_nestings`` can only ever construct a
  TWO-deep path. The real shape is THREE levels deep with a list-of-strings
  leaf (``librarian.field_groups.<page_type>.<group_name>`` -> field names),
  which no sentinel in ``_SENTINEL_VALUES`` can reach — every candidate the
  prober can build is rejected by the resolver's own defensive validation
  (a non-dict ``page_type``/group entry, or a non-list leaf) and returns the
  empty-dict baseline, reading identically to "never read the key". Same
  shape gap as ``resolve_witness_keys`` above, same treatment: covered
  directly in ``tests/test_structured_upsert.py::TestResolvePageTypeFieldGroupsDirect``.

Every other resolver goes through the full generic check.
"""

from __future__ import annotations

import ast
import inspect
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from athenaeum import (
    audit_settings,
    config_core,
    merge_settings,
    page_settings,
    recall_settings,
    serve_settings,
    spend_settings,
)
from athenaeum import config as config_mod
from tests._settings_modules import settings_modules

# ---------------------------------------------------------------------------
# Enumeration (NOT a hand-maintained list): every `resolve_*` function that
# is actually DEFINED in athenaeum.config, ``config_core`` or a ``*_settings.py``
# next to them, found by glob (athenaeum#3335), so a resolver moved into a
# settings module stays covered.
#
# Two modules are left out, as they were while this enumeration went through
# ``athenaeum.config`` (which never offered their names): their resolvers read
# the yaml section through a module-local helper, and ``_env_and_yaml_literals``
# follows only ``_resolve*`` helpers, so it cannot rebuild the nesting.
# ``test_triage_researcher.py``, ``test_triage_auto_settle.py`` and
# ``test_trust_policy.py`` cover those keys directly.
# ---------------------------------------------------------------------------

_READ_THROUGH_A_SECTION_HELPER = frozenset(
    {"athenaeum.triage_settings", "athenaeum.trust_policy_settings"}
)

_ALL_RESOLVERS: list[tuple[str, Any]] = [
    (name, fn)
    for module in settings_modules()
    if module.__name__ not in _READ_THROUGH_A_SECTION_HELPER
    for name, fn in inspect.getmembers(module, inspect.isfunction)
    if name.startswith("resolve_") and fn.__module__ == module.__name__
]

_RESOLVER_NAMES = sorted(name for name, _ in _ALL_RESOLVERS)

# The small, justified exclusion set (see module docstring). Membership is
# asserted below so a new resolver cannot land in it silently.
#
# ``resolve_reasoning_tier_any_screen_enabled`` (issue athenaeum#1200): a pure
# OR-composition of two other public resolvers
# (``resolve_reasoning_tier_auditing_enabled`` /
# ``resolve_reasoning_tier_t2_auto_apply_enabled``), each independently
# covered by this exact generic test under its own name. It contains no
# yaml-key literal of its own by design — delegating avoids a second,
# potentially-drifting copy of either key/env-var pair — and this test's
# AST walk only follows PRIVATE ``_resolve*`` helpers, not calls to other
# public ``resolve_*`` functions, so it cannot see through the delegation.
#
# ``resolve_hook_budget_seconds`` (issue athenaeum#2204): env-only by design
# -- the value must be readable from a bare shell hook with no guaranteed
# python/yaml-parse path (``session-start-recall.sh`` falls back to a
# yaml-less bash parser when the python config read itself fails), so there
# is deliberately no yaml key for this knob at all, same reasoning as
# ``resolve_reasoning_tier_any_screen_enabled`` above.
_NO_YAML_KEY = frozenset(
    {
        "resolve_cache_dir",
        "resolve_reasoning_tier_any_screen_enabled",
        "resolve_hook_budget_seconds",
    }
)
_GENERIC_HELPER_SIGNATURE = frozenset(
    {
        "resolve_model",
        # Issue athenaeum#1492: resolved per (backend_name, unprompted); the
        # generic prober only ever calls fn(config), so it cannot supply
        # either. Exercised directly in TestResolveRecallRelevanceFloorDirect.
        "resolve_recall_relevance_floor",
        # Issue athenaeum#1840: bucket-selected horizon families. `bucket` is a
        # required FIRST positional the generic prober cannot supply, and
        # every value it could supply falls to the no-horizon `0` branch.
        # Exercised directly in TestDecayHorizonResolverDirect below.
        "resolve_decay_horizon_days",
    }
)
# Issue athenaeum#2075: the two list/mapping-valued quarantine knobs are covered
# directly in tests/test_quarantine_retry_2075.py.
#
# Issue athenaeum#2333: `librarian.witness.keys` maps key_id -> {public_key,
# strength} -- a dict whose VALUES are themselves structured objects with
# named fields the resolver requires literally ("public_key"/"strength").
# No sentinel in `_SENTINEL_VALUES` ever spells those exact field names, so
# every candidate this generic prober can construct is rejected by the
# resolver's own defensive validation and reads identically to "never read
# the key" -- same shape gap as `resolve_model_rates` above, same
# treatment. Covered directly by tests/test_witness_keys_config.py.
_STRUCTURED_CONTAINER_VALUE = frozenset(
    {
        "resolve_model_rates",
        "resolve_quarantine_retry_delays_days",
        "resolve_raw_file_max_api_calls_by_source",
        "resolve_witness_keys",
        # Issue athenaeum#2197: double-nested (page_type -> group_name ->
        # field list), covered directly instead — see module docstring.
        "resolve_page_type_field_groups",
        # Issue athenaeum#2529: a type -> cap mapping; a sentinel scalar is
        # ignored. Covered directly in tests/test_decision_digest.py.
        "resolve_decisions_surface_caps",
    }
)
# Issue athenaeum#715: returns a frozenset filtered against a CLOSED vocabulary,
# so every out-of-vocabulary sentinel correctly returns the default. Covered
# directly by TestClosedVocabularyResolversDirect (see module docstring).
_CLOSED_VOCABULARY_VALUE = frozenset(
    {
        "resolve_standing_state_claim_kinds",
        # Issue athenaeum#1667: only "constrained"/"off" are valid; every generic
        # sentinel is out-of-vocabulary and correctly returns the default,
        # reading identically to "never read the key". Covered directly by
        # TestClosedVocabularyResolversDirect below.
        "resolve_audit_date_fill",
        # Issue athenaeum#2382: only "stdio"/"http" are valid, so every
        # generic sentinel -- of any type -- is out-of-vocabulary and
        # correctly returns the default, reading identically to "never read
        # the key". Unlike the port knob alongside it, no sentinel can fix
        # this generically: the vocabulary is two specific words. Covered
        # directly by TestClosedVocabularyResolversDirect below.
        "resolve_serve_transport",
        # athenaeum#4171: only "archive"/"drop" are valid and "archive" is the
        # default, so no generic sentinel can change it. Covered directly by
        # TestClosedVocabularyResolversDirect below.
        "resolve_access_at_limit",
        # athenaeum#4171: only "rows"/"counts" are valid and "counts" is the
        # default, so no generic sentinel can change it. Covered directly by
        # TestClosedVocabularyResolversDirect below.
        "resolve_access_own_reads",
        # Issue athenaeum#2547: only "off"/"shadow"/"queue"/"auto" are valid
        # page-recompile modes, and only "none"/"structure-only" are valid
        # auto-apply classes, so every generic sentinel -- of any type -- is
        # out-of-vocabulary and correctly returns the default, reading
        # identically to "never read the key". Same shape as
        # ``resolve_serve_transport`` above and the same treatment: covered
        # directly by TestClosedVocabularyResolversDirect below, on BOTH
        # channels (each of these reads an env var too, so each is skipped
        # by the env-var check as well as the yaml one).
        "resolve_page_recompile_mode",
        "resolve_page_recompile_auto_apply_class",
        # Issue athenaeum#3304: `access.contact_details` is `readable` or
        # `{protect: <location>}`; any other value raises rather than
        # returning a default, so no generic sentinel is accepted. Covered
        # directly by tests/test_access_startup.py
        # (TestProtectRoutesContactDetails::test_the_choice_resolves).
        "resolve_contact_details",
    }
)

_ENV_VAR_RE = re.compile(r"^ATHENAEUM_[A-Z0-9_]+$")
_YAML_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _call_site_string_literals(source: str) -> list[str]:
    """Every string-literal positional/keyword arg passed to any Call in
    *source*, in AST visit order. Covers ``d.get("key")``,
    ``os.environ.get("ATHENAEUM_X")``, and delegation to a private helper
    like ``_resolve_positive_int_knob(config, "key", "ATHENAEUM_X", default)``
    uniformly, since in every case the key/env-var shows up as a literal
    call argument somewhere in the function body.
    """
    tree = ast.parse(source)
    literals: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def visit_Call(self, node: ast.Call) -> None:
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    literals.append(arg.value)
            for kw in node.keywords:
                if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    literals.append(kw.value.value)
            self.generic_visit(node)

    _Visitor().visit(tree)
    return literals


def _called_private_helpers(source: str) -> list[str]:
    """Names of any ``_resolve*``-prefixed helper functions invoked in *source*."""
    tree = ast.parse(source)
    names: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Name) and node.func.id.startswith("_resolve"):
                if node.func.id not in names:
                    names.append(node.func.id)
            self.generic_visit(node)

    _Visitor().visit(tree)
    return names


def _env_and_yaml_literals(fn: Any) -> tuple[list[str], list[str]]:
    """Return (env_var_candidates, yaml_key_candidates) for resolver *fn*.

    Follows one level of delegation into any private ``_resolve*`` helper
    the resolver calls (e.g. ``_resolve_positive_int_knob``,
    ``_resolve_glob_list``, ``_resolve_sample_rate``,
    ``_resolve_optional_positive_number``) so a key/env-var that only
    appears in the shared helper's OWN body (like ``_resolve_glob_list``'s
    ``config.get("recall")``) is still discovered.
    """
    source = inspect.getsource(fn)
    literals = list(_call_site_string_literals(source))
    for helper_name in _called_private_helpers(source):
        helper = getattr(sys.modules[fn.__module__], helper_name, None) or getattr(
            config_core, helper_name, None
        )
        if helper is not None:
            literals += _call_site_string_literals(inspect.getsource(helper))

    env_vars = list(dict.fromkeys(s for s in literals if _ENV_VAR_RE.match(s)))
    yaml_keys = list(
        dict.fromkeys(s for s in literals if _YAML_KEY_RE.match(s) and s not in env_vars)
    )
    return env_vars, yaml_keys


# Resolvers coerce their yaml value to their own knob type (float/int/bool/
# str/list) and silently fall back to default on a type mismatch (by policy
# -- see config.py's malformed-value docstring) rather than raising. A
# single string sentinel therefore looks IDENTICAL to "not set" for a
# numeric/bool/list-typed knob. Rather than hand-map each resolver to its
# return type, try a small battery of differently-typed sentinel VALUES —
# whichever type the real knob is, at least one candidate will be well-typed
# and therefore observable if the resolver actually reads it.
_SENTINEL_VALUES: tuple[Any, ...] = (
    "__parity_sentinel_str__",
    0.987654321,
    123456789,
    True,
    False,
    ["__parity_sentinel_item__"],
    {"__parity_sentinel_key__": "__parity_sentinel_value__"},
    {"__parity_sentinel_key__": {"__parity_sentinel_nested__": "x"}},
    # A dict whose values are LISTS (issue athenaeum#883). The battery already had
    # dict-of-str and dict-of-dict, but a resolver keyed
    # ``<name> -> [<item>, ...]`` (the former ``resolve_excluded_fields_config``)
    # rejects both as malformed and
    # returns its empty baseline, which reads identically to "never read the
    # key". That is a shape gap in this prober, not a broken resolver (the
    # same class of gap the module docstring records for
    # ``resolve_model_rates``). Closed here rather than answered with another
    # exclusion entry: a sentinel only ADDS candidates, so it can never make a
    # resolver that does read its key start failing.
    {"__parity_sentinel_key__": ["__parity_sentinel_item__"]},
    # A dict whose values are NUMBERS (issue athenaeum#2212). The battery had
    # dict-of-str, dict-of-dict and dict-of-list, but a resolver keyed
    # ``<name> -> <number>`` — ``resolve_attribution_thresholds``'s
    # ``librarian.attribution.thresholds`` is the first — validates its
    # values as numeric and drops all three as malformed, returning its
    # empty baseline, which reads identically to "never read the key". Same
    # shape gap, and closed the same way as the dict-of-list entry directly
    # above rather than with another exclusion entry: a sentinel only ADDS
    # candidates, so it can never make a resolver that does read its key
    # start failing. The value is in ``[0, 1]`` so a probability-typed knob
    # accepts it.
    {"__parity_sentinel_key__": 0.987654321},
    # A small positive int inside the usable TCP port range (issue
    # athenaeum#2382). The battery's existing int sentinel (123456789) is
    # out of range for a port-typed knob -- ``resolve_serve_port``'s
    # ``serve.port`` is the first -- so the resolver's own range check drops
    # it and the result reads identically to "never read the key". Same shape
    # gap as the dict-of-list and dict-of-number entries above, and closed the
    # same way rather than with an exclusion entry: a sentinel only ADDS
    # candidates, so it can never make a resolver that does read its key start
    # failing. 8080 is deliberately not any resolver's default.
    8080,
)


def _candidate_nestings(yaml_keys: list[str], sentinel_tag: str) -> list[dict]:
    """Every plausible nested-dict shape built from *yaml_keys*, crossed with
    a battery of differently-typed sentinel leaf values.

    We don't know the true nesting order a priori (a delegated helper's
    literals are appended after the call site's, so e.g. ``resolve_index_
    globs`` discovers ``["include_globs", "recall"]`` — key before section).
    So we try every contiguous suffix of the discovered key list, in both
    the discovered order and reversed, nesting each as
    ``{k0: {k1: {...: sentinel}}}`` for EACH candidate sentinel value/type
    (see ``_SENTINEL_VALUES``). We additionally try a SIBLING shape for
    resolvers with >= 3 discovered keys (e.g. ``resolve_screening`` reads
    ``screening.medical.action`` AND the sibling ``screening.medical.access``
    -- ``action``/``access`` are two independent leaves under one shared
    parent, not a linear chain): every prefix length is tried with the
    remaining keys as SIBLING leaves under that prefix, all set to the same
    sentinel simultaneously. Only one combination needs to actually match the
    resolver's real structure AND type for the parity check to pass; if the
    resolver stopped reading ALL of its documented keys, every candidate is a
    no-op and the test correctly fails.
    """
    candidates: list[dict] = []
    seen: set[tuple[str, ...]] = set()
    n = len(yaml_keys)

    def _nest(path: list[str], leaf: Any) -> dict:
        built = leaf
        for seg in reversed(path):
            built = {seg: built}
        return built

    for k in range(1, n + 1):
        for path in (yaml_keys[-k:], list(reversed(yaml_keys[-k:]))):
            key = tuple(path)
            if key in seen:
                continue
            seen.add(key)
            for sentinel in _SENTINEL_VALUES:
                candidates.append(_nest(path, sentinel))

    # Sibling shape: split the (forward-order) key list into a prefix and a
    # set of sibling leaves under that prefix.
    for prefix_len in range(0, n - 1):
        prefix = yaml_keys[:prefix_len]
        siblings = yaml_keys[prefix_len:]
        if len(siblings) < 2:
            continue
        for sentinel in _SENTINEL_VALUES:
            leaf = {s: sentinel for s in siblings}
            key = ("SIBLING", tuple(prefix), tuple(siblings), repr(sentinel))
            if key in seen:
                continue
            seen.add(key)
            candidates.append(_nest(prefix, leaf))

    return candidates


# Resolvers whose first parameter is NOT `config` need a bit of generic
# calling-convention help (not an expectations list — just how to invoke
# them positionally). Discovered generically from the signature itself.
def _invoke(fn: Any, config: Any, knowledge_root: Path) -> Any:
    params = list(inspect.signature(fn).parameters.keys())
    if params and params[0] == "knowledge_dir":
        return fn(knowledge_root, config)
    # default: config-first (possibly with trailing optional args, which we
    # omit — every resolver in this shape accepts a lone `config` call).
    return fn(config)


# ---------------------------------------------------------------------------
# The enumeration itself must be non-trivial and non-hand-maintained: guard
# that we actually found the expected order of magnitude of resolvers, and
# that the exclusion sets are both subsets of what was actually enumerated
# (so a typo'd exclusion doesn't silently exclude nothing / everything).
# ---------------------------------------------------------------------------


def test_enumeration_found_the_resolver_surface() -> None:
    """Sanity floor: config.py is documented as ~50 resolvers; if enumeration
    finds far fewer, `inspect.getmembers` is broken or the module shrank
    drastically — either way this generic test would be silently checking
    nothing."""
    assert len(_ALL_RESOLVERS) >= 40, (
        f"only found {len(_ALL_RESOLVERS)} resolve_* functions in "
        "the settings modules — expected ~50; enumeration may be broken"
    )


def test_exclusion_sets_are_subsets_of_enumerated_resolvers() -> None:
    all_names = set(_RESOLVER_NAMES)
    assert _NO_YAML_KEY <= all_names
    assert _GENERIC_HELPER_SIGNATURE <= all_names
    assert _STRUCTURED_CONTAINER_VALUE <= all_names
    assert _CLOSED_VOCABULARY_VALUE <= all_names


# ---------------------------------------------------------------------------
# The parity check itself, parametrized over the FULL enumeration.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", _RESOLVER_NAMES)
class TestGenericResolverParity:
    def test_yaml_key_is_actually_read(
        self, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The resolver's return value must CHANGE when its documented yaml
        key(s) are set, relative to an empty/None config. This is the exact
        shape of the athenaeum#512 bug: a resolver whose yaml key is dead reads the
        same value regardless of what's in athenaeum.yaml.
        """
        if name in _GENERIC_HELPER_SIGNATURE:
            pytest.skip(
                f"{name}: generic parameterized helper, exercised directly "
                "in TestResolveModelDirect below"
            )
        if name in _NO_YAML_KEY:
            pytest.skip(f"{name}: documented to have no yaml key (see module docstring)")
        if name in _STRUCTURED_CONTAINER_VALUE:
            pytest.skip(
                f"{name}: yaml value is a structured multi-entry mapping the "
                "sentinel battery cannot express; covered directly in "
                "tests/test_pricing_config.py::TestResolveModelRates (see "
                "module docstring)"
            )
        if name in _CLOSED_VOCABULARY_VALUE:
            pytest.skip(
                f"{name}: value is filtered against a closed vocabulary, so "
                "every out-of-vocabulary sentinel correctly returns the "
                "default; covered directly by "
                "TestClosedVocabularyResolversDirect (see module docstring)"
            )

        # Clear every ATHENAEUM_* env var so a stray operator/CI env value
        # cannot mask the yaml-read check.
        for key in list(__import__("os").environ):
            if key.startswith("ATHENAEUM_"):
                monkeypatch.delenv(key, raising=False)

        fn = dict(_ALL_RESOLVERS)[name]
        _env_vars, yaml_keys = _env_and_yaml_literals(fn)
        assert yaml_keys, (
            f"{name}: no yaml key literal discovered in its source (or its "
            "delegated helper). If this resolver genuinely reads no yaml "
            f"key, add it to _NO_YAML_KEY with a one-line justification — "
            "do NOT silently let it pass with nothing checked."
        )

        baseline = _invoke(fn, None, tmp_path)
        candidates = _candidate_nestings(yaml_keys, name)

        changed = False
        errors: list[str] = []
        for candidate_cfg in candidates:
            try:
                result = _invoke(fn, candidate_cfg, tmp_path)
            except Exception as exc:  # noqa: BLE001 — any raise proves the key was read; see comment
                # A resolver that raises on our synthetic sentinel (e.g.
                # resolve_screening validating `action`) is still PROVING it
                # read the key -- just via a loud rejection rather than a
                # changed return value. That counts as "read".
                errors.append(f"{candidate_cfg!r} -> raised {exc!r}")
                changed = True
                break
            if result != baseline:
                changed = True
                break

        assert changed, (
            f"{name}: setting yaml key(s) {yaml_keys!r} (tried "
            f"{len(candidates)} nesting/type combinations) never changed the "
            f"result away from the baseline {baseline!r} — this resolver may "
            "have silently stopped reading its documented yaml key (the "
            f"athenaeum#512 failure class). Attempts: {errors}"
        )

    def test_env_var_is_actually_read(
        self, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If the resolver references an ATHENAEUM_* env var literal, setting
        it must change the resolver's output (it is documented as
        authoritative over yaml per the module's env > yaml > default
        contract). Resolvers with no env var (by design) are trivially
        skipped -- this is a real, generically-discovered subset, not a
        hand list.
        """
        fn = dict(_ALL_RESOLVERS)[name]

        if name in _GENERIC_HELPER_SIGNATURE:
            pytest.skip(
                f"{name}: generic parameterized helper, exercised directly "
                "in TestResolveModelDirect below"
            )

        env_vars, _yaml_keys = _env_and_yaml_literals(fn)
        if not env_vars:
            pytest.skip(f"{name}: no env var literal discovered (by design)")
        if name in _CLOSED_VOCABULARY_VALUE:
            pytest.skip(
                f"{name}: value is filtered against a closed vocabulary, so "
                "every out-of-vocabulary sentinel correctly returns the "
                "default; covered directly by "
                "TestClosedVocabularyResolversDirect (see module docstring)"
            )

        for key in list(__import__("os").environ):
            if key.startswith("ATHENAEUM_"):
                monkeypatch.delenv(key, raising=False)

        baseline = _invoke(fn, None, tmp_path)

        # Env vars are always raw strings (os.environ values), but the knob
        # they feed may be numeric/bool/str-typed underneath, and a value
        # that doesn't parse as that type is (by the module's documented
        # malformed-value policy) WARNed and silently dropped back to the
        # yaml/default -- indistinguishable from "not read" using only one
        # sentinel shape. Try a battery of differently-shaped strings so at
        # least one is well-typed for whatever this knob turns out to be.
        env_sentinel_strings = (
            "__parity_env_sentinel__",
            "123456789",
            "0.987654321",
            "true",
            "false",
            # In-range for a port-typed knob; see the matching entry in
            # `_SENTINEL_VALUES` for why a merely-numeric string is not
            # enough (issue athenaeum#2382).
            "8080",
        )

        for env_var in env_vars:
            changed = False
            last_result = baseline
            for env_value in env_sentinel_strings:
                monkeypatch.setenv(env_var, env_value)
                try:
                    result = _invoke(fn, None, tmp_path)
                except Exception:  # noqa: BLE001 — any raise proves the env var was read; see comment
                    # A malformed/rejected sentinel causing a validation
                    # error also proves the env var was READ (see rationale
                    # in test_yaml_key_is_actually_read) -- just via a loud
                    # rejection rather than a changed return value.
                    changed = True
                    break
                last_result = result
                if result != baseline:
                    changed = True
                    break
            monkeypatch.delenv(env_var, raising=False)

            assert changed, (
                f"{name}: setting {env_var} to any of "
                f"{env_sentinel_strings!r} never changed the result away "
                f"from baseline {baseline!r} (last tried: {last_result!r}) "
                "— this resolver may have silently stopped reading its "
                "documented env var."
            )


# ---------------------------------------------------------------------------
# resolve_model: exercised directly (generic helper; args are caller-
# supplied, so source-introspection of resolve_model itself can't discover
# a knob/env-var/default — that's the CALLER's business). This is still not
# a per-resolver hand list: it is the ONE parameterized resolver, tested
# with synthetic knob/env names, not real callers' literals.
# ---------------------------------------------------------------------------


class TestResolveModelDirect:
    def test_yaml_knob_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_PARITY_PROBE_MODEL", raising=False)
        result = spend_settings.resolve_model(
            "parity_probe",
            "ATHENAEUM_PARITY_PROBE_MODEL",
            "code-default",
            {"models": {"parity_probe": "yaml-sentinel"}},
        )
        assert result == "yaml-sentinel"

    def test_env_var_is_read_and_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_PARITY_PROBE_MODEL", "env-sentinel")
        result = spend_settings.resolve_model(
            "parity_probe",
            "ATHENAEUM_PARITY_PROBE_MODEL",
            "code-default",
            {"models": {"parity_probe": "yaml-sentinel"}},
        )
        assert result == "env-sentinel"

    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_PARITY_PROBE_MODEL", raising=False)
        result = spend_settings.resolve_model(
            "parity_probe", "ATHENAEUM_PARITY_PROBE_MODEL", "code-default", None
        )
        assert result == "code-default"


class TestResolveRecallRelevanceFloorDirect:
    """Direct coverage for the ``(config, backend_name, *, unprompted)`` shape
    the generic prober can't call (issue athenaeum#1492; see module docstring).
    """

    def test_yaml_knob_is_read_per_backend(self) -> None:
        config = {"recall": {"relevance_floor": {"fts5": -6.0, "keyword": 12.0}}}
        assert recall_settings.resolve_recall_relevance_floor(config, "fts5") == -6.0
        assert recall_settings.resolve_recall_relevance_floor(config, "keyword") == 12.0

    def test_push_yaml_knob_is_read_independently(self) -> None:
        config = {"recall": {"relevance_floor": {"fts5": -2.0, "push": {"fts5": -9.0}}}}
        assert (
            recall_settings.resolve_recall_relevance_floor(config, "fts5", unprompted=False) == -2.0
        )
        assert (
            recall_settings.resolve_recall_relevance_floor(config, "fts5", unprompted=True) == -9.0
        )

    def test_env_var_is_read_and_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_RECALL_MIN_SCORE_KEYWORD", raising=False)
        monkeypatch.setenv("ATHENAEUM_RECALL_MIN_SCORE_KEYWORD", "42")
        config = {"recall": {"relevance_floor": {"keyword": 5.0}}}
        assert recall_settings.resolve_recall_relevance_floor(config, "keyword") == 42.0

    def test_push_env_var_is_independent_of_explicit_call_env_var(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_RECALL_MIN_SCORE_FTS5", raising=False)
        monkeypatch.delenv("ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5", raising=False)
        monkeypatch.setenv("ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5", "-11")
        assert (
            recall_settings.resolve_recall_relevance_floor(None, "fts5", unprompted=False) is None
        )
        assert (
            recall_settings.resolve_recall_relevance_floor(None, "fts5", unprompted=True) == -11.0
        )

    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in list(__import__("os").environ):
            if key.startswith("ATHENAEUM_RECALL"):
                monkeypatch.delenv(key, raising=False)
        assert recall_settings.resolve_recall_relevance_floor(None, "fts5") is None
        assert (
            recall_settings.resolve_recall_relevance_floor(None, "keyword", unprompted=True) is None
        )


# ---------------------------------------------------------------------------
# The bucket-selected decay horizons (issue athenaeum#1840), covered directly:
# `bucket` is a required first positional the generic prober cannot supply.
# Both channels (env + yaml) are asserted for BOTH bucket families, plus the
# no-horizon branch that keeps `durable` from ever acquiring an expiry.
# ---------------------------------------------------------------------------


class TestDecayHorizonResolverDirect:
    def test_daily_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_DECAY_DAILY_HORIZON_DAYS", raising=False)
        assert audit_settings.resolve_decay_horizon_days("daily", None) == 1

    def test_weekly_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS", raising=False)
        assert audit_settings.resolve_decay_horizon_days("weekly", None) == 7

    def test_daily_reads_its_yaml_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_DECAY_DAILY_HORIZON_DAYS", raising=False)
        cfg = {"decay": {"daily_horizon_days": 3}}
        assert audit_settings.resolve_decay_horizon_days("daily", cfg) == 3

    def test_weekly_reads_its_yaml_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS", raising=False)
        cfg = {"decay": {"weekly_horizon_days": 14}}
        assert audit_settings.resolve_decay_horizon_days("weekly", cfg) == 14

    def test_daily_env_beats_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_DECAY_DAILY_HORIZON_DAYS", "5")
        cfg = {"decay": {"daily_horizon_days": 3}}
        assert audit_settings.resolve_decay_horizon_days("daily", cfg) == 5

    def test_weekly_env_beats_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS", "21")
        cfg = {"decay": {"weekly_horizon_days": 14}}
        assert audit_settings.resolve_decay_horizon_days("weekly", cfg) == 21

    def test_the_two_families_are_independent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_DECAY_DAILY_HORIZON_DAYS", raising=False)
        monkeypatch.delenv("ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS", raising=False)
        cfg = {"decay": {"daily_horizon_days": 3}}
        assert audit_settings.resolve_decay_horizon_days("daily", cfg) == 3
        assert audit_settings.resolve_decay_horizon_days("weekly", cfg) == 7

    @pytest.mark.parametrize("bad", [0, -1, "x", True, None])
    def test_malformed_yaml_falls_back_to_default(
        self, bad: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_DECAY_DAILY_HORIZON_DAYS", raising=False)
        cfg = {"decay": {"daily_horizon_days": bad}}
        assert audit_settings.resolve_decay_horizon_days("daily", cfg) == 1

    @pytest.mark.parametrize("bad", ["0", "-1", "not-a-number"])
    def test_malformed_env_falls_back_to_default(
        self, bad: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_DECAY_DAILY_HORIZON_DAYS", bad)
        assert audit_settings.resolve_decay_horizon_days("daily", None) == 1

    @pytest.mark.parametrize("bucket", ["durable", "", "monthly"])
    def test_no_horizon_for_every_other_bucket(
        self, bucket: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`durable` must have no operator-settable horizon at all: no yaml
        leaf and no env var can give it one."""
        monkeypatch.setenv("ATHENAEUM_DECAY_DAILY_HORIZON_DAYS", "99")
        monkeypatch.setenv("ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS", "99")
        cfg = {"decay": {"daily_horizon_days": 99, "weekly_horizon_days": 99}}
        assert audit_settings.resolve_decay_horizon_days(bucket, cfg) == 0

    def test_config_argument_is_optional(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_DECAY_DAILY_HORIZON_DAYS", raising=False)
        assert audit_settings.resolve_decay_horizon_days("daily") == 1


# ---------------------------------------------------------------------------
# The closed-vocabulary resolvers (issue athenaeum#715), covered directly: the
# generic prober cannot express an in-vocabulary sentinel, so these set REAL
# values and assert both channels are read — the same "excluded from generic,
# covered by a direct test" treatment resolve_model_rates gets.
# ---------------------------------------------------------------------------


class TestClosedVocabularyResolversDirect:
    def test_access_at_limit_reads_its_yaml_key(self) -> None:
        read = config_mod.resolve_access_at_limit
        assert read({"access_ledgers": {"at_limit": "drop"}}) == "drop"
        assert read({"access_ledgers": {"at_limit": "delete"}}) == "archive"

    def test_access_own_reads_reads_its_yaml_key(self) -> None:
        read = config_mod.resolve_access_own_reads
        assert read({"access_ledgers": {"own_reads": "rows"}}) == "rows"
        assert read({"access_ledgers": {"own_reads": "each"}}) == "counts"

    def test_standing_state_claim_kinds_reads_its_yaml_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_STANDING_STATE_CLAIM_KINDS", raising=False)
        resolved = merge_settings.resolve_standing_state_claim_kinds(
            {"librarian": {"standing_state_claim_kinds": ["fact"]}}
        )
        assert resolved == frozenset({"fact"})

    def test_standing_state_claim_kinds_reads_its_env_var(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_STANDING_STATE_CLAIM_KINDS", "observation,fact")
        assert merge_settings.resolve_standing_state_claim_kinds(None) == frozenset(
            {"observation", "fact"}
        )

    def test_standing_state_claim_kinds_env_beats_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_STANDING_STATE_CLAIM_KINDS", "policy")
        resolved = merge_settings.resolve_standing_state_claim_kinds(
            {"librarian": {"standing_state_claim_kinds": ["fact"]}}
        )
        assert resolved == frozenset({"policy"})

    def test_standing_state_claim_kinds_drops_out_of_vocabulary_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The load-bearing behaviour the generic prober trips over: a typo
        # must NOT widen the set of claims auto-supersession may retire.
        monkeypatch.setenv("ATHENAEUM_STANDING_STATE_CLAIM_KINDS", "factt,polcy")
        assert merge_settings.resolve_standing_state_claim_kinds(None) == frozenset(
            {"fact", "decision", "policy"}
        )

    def test_audit_date_fill_reads_its_yaml_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_AUDIT_DATE_FILL", raising=False)
        assert audit_settings.resolve_audit_date_fill({"audit": {"date_fill": "off"}}) == "off"

    def test_audit_date_fill_reads_its_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_AUDIT_DATE_FILL", "off")
        assert audit_settings.resolve_audit_date_fill(None) == "off"

    def test_audit_date_fill_env_beats_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_AUDIT_DATE_FILL", "constrained")
        resolved = audit_settings.resolve_audit_date_fill({"audit": {"date_fill": "off"}})
        assert resolved == "constrained"

    def test_audit_date_fill_drops_out_of_vocabulary_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_AUDIT_DATE_FILL", "bogus")
        assert audit_settings.resolve_audit_date_fill(None) == "constrained"

    def test_serve_transport_reads_its_yaml_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_SERVE_TRANSPORT", raising=False)
        assert serve_settings.resolve_serve_transport({"serve": {"transport": "http"}}) == "http"

    def test_serve_transport_reads_its_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_SERVE_TRANSPORT", "http")
        assert serve_settings.resolve_serve_transport(None) == "http"

    def test_serve_transport_env_beats_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_SERVE_TRANSPORT", "http")
        resolved = serve_settings.resolve_serve_transport({"serve": {"transport": "stdio"}})
        assert resolved == "http"

    def test_serve_transport_cli_beats_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_SERVE_TRANSPORT", "http")
        assert serve_settings.resolve_serve_transport(None, "stdio") == "stdio"

    def test_serve_transport_drops_out_of_vocabulary_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The load-bearing direction: a typo must never start a listener, so
        # every unrecognised value lands on the transport that binds nothing.
        monkeypatch.setenv("ATHENAEUM_SERVE_TRANSPORT", "htttp")
        assert serve_settings.resolve_serve_transport(None) == "stdio"

    def test_page_recompile_mode_reads_its_yaml_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_PAGE_RECOMPILE_MODE", raising=False)
        resolved = page_settings.resolve_page_recompile_mode(
            {"librarian": {"page_recompile": {"mode": "shadow"}}}
        )
        assert resolved == "shadow"

    def test_page_recompile_mode_reads_its_env_var(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_PAGE_RECOMPILE_MODE", "off")
        assert page_settings.resolve_page_recompile_mode(None) == "off"

    def test_page_recompile_mode_env_beats_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_PAGE_RECOMPILE_MODE", "off")
        resolved = page_settings.resolve_page_recompile_mode(
            {"librarian": {"page_recompile": {"mode": "queue"}}}
        )
        assert resolved == "off"

    def test_page_recompile_mode_drops_out_of_vocabulary_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The load-bearing direction: a typo must fall back to the DEFAULT
        # mode, not some other one chosen ad hoc. As of athenaeum#2549 the
        # default is "auto" -- the operator ruling on athenaeum#2525 made
        # unattended structure-only recompiles the safe-by-construction
        # install default, not a special case a typo should dodge.
        monkeypatch.setenv("ATHENAEUM_PAGE_RECOMPILE_MODE", "auto-apply-everything")
        assert page_settings.resolve_page_recompile_mode(None) == "auto"

    def test_page_recompile_auto_apply_class_reads_its_yaml_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_PAGE_RECOMPILE_AUTO_APPLY_CLASS", raising=False)
        resolved = page_settings.resolve_page_recompile_auto_apply_class(
            {"librarian": {"page_recompile": {"auto_apply_class": "structure-only"}}}
        )
        assert resolved == "structure-only"

    def test_page_recompile_auto_apply_class_reads_its_env_var(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_PAGE_RECOMPILE_AUTO_APPLY_CLASS", "structure-only")
        resolved = page_settings.resolve_page_recompile_auto_apply_class(None)
        assert resolved == "structure-only"

    def test_page_recompile_auto_apply_class_env_beats_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_PAGE_RECOMPILE_AUTO_APPLY_CLASS", "none")
        resolved = page_settings.resolve_page_recompile_auto_apply_class(
            {"librarian": {"page_recompile": {"auto_apply_class": "structure-only"}}}
        )
        assert resolved == "none"

    def test_page_recompile_auto_apply_class_drops_out_of_vocabulary_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The load-bearing direction: a typo must fall back to the DEFAULT
        # class, not some other one chosen ad hoc. As of athenaeum#2549 the
        # default is "structure-only" -- the class the write-side approval
        # interlock (athenaeum#2548) already lets apply with no verdict at
        # all, so a typo here authorises nothing beyond what the applier
        # itself already treats as safe.
        monkeypatch.setenv("ATHENAEUM_PAGE_RECOMPILE_AUTO_APPLY_CLASS", "anything")
        assert page_settings.resolve_page_recompile_auto_apply_class(None) == "structure-only"
