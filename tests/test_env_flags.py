# SPDX-License-Identifier: Apache-2.0
"""One rule for reading an on/off value from the environment (athenaeum#3376)."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from athenaeum import claude_code_adapter, env_flags, recall_settings, receipt_settings
from athenaeum.env_flags import env_bool

_SRC = Path(__file__).resolve().parent.parent / "src" / "athenaeum"
_VAR = "ATHENAEUM_TEST_ENV_BOOL"


class TestEnvBool:
    @pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE", "Yes", " On ", "\ttrue\n"])
    def test_on_values(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv(_VAR, value)
        assert env_bool(_VAR, False) is True

    @pytest.mark.parametrize("value", ["0", "false", "no", "off", "FALSE", " Off ", "", "   "])
    def test_off_values(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv(_VAR, value)
        assert env_bool(_VAR, True) is False

    @pytest.mark.parametrize("default", [True, False, None])
    def test_unset_returns_default(self, monkeypatch: pytest.MonkeyPatch, default) -> None:
        monkeypatch.delenv(_VAR, raising=False)
        assert env_bool(_VAR, default) is default

    @pytest.mark.parametrize("default", [True, False, None])
    def test_garbage_warns_once_naming_the_variable_and_returns_default(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, default
    ) -> None:
        monkeypatch.setenv(_VAR, "maybe")
        with caplog.at_level(logging.WARNING, logger="athenaeum.env_flags"):
            assert env_bool(_VAR, default) is default
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert _VAR in message
        assert "maybe" not in message  # the value may be a secret; never logged

    def test_valid_values_do_not_warn(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="athenaeum.env_flags"):
            for value in ("1", "off", ""):
                monkeypatch.setenv(_VAR, value)
                env_bool(_VAR, True)
            monkeypatch.delenv(_VAR)
            env_bool(_VAR, True)
        assert caplog.records == []

    def test_strict_raises_on_garbage_but_accepts_the_vocabulary(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_VAR, "maybe")
        with pytest.raises(ValueError, match=_VAR):
            env_bool(_VAR, False, strict=True)
        monkeypatch.setenv(_VAR, "YES")
        assert env_bool(_VAR, False, strict=True) is True

    def test_config_reexports_the_same_function(self) -> None:
        assert env_flags.env_bool is env_bool


class TestHookEntryPoints:
    @pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE"])
    def test_auto_recall_on_spellings_leave_recall_on(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("AUTO_RECALL", value)
        assert claude_code_adapter._auto_recall_enabled() is True

    @pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
    def test_auto_recall_off_spellings_turn_recall_off(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("AUTO_RECALL", value)
        assert claude_code_adapter._auto_recall_enabled() is False

    def test_auto_recall_unset_is_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AUTO_RECALL", raising=False)
        assert claude_code_adapter._auto_recall_enabled() is True

    @pytest.mark.parametrize("value", ["1", "true", "yes", "on"])
    def test_witness_ledger_arms_hook_and_nightly_alike(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", value)
        assert claude_code_adapter._witness_ledger_enabled() is True
        assert receipt_settings.resolve_witness_ledger_enabled(None) is True

    def test_witness_ledger_unset_is_off_for_both(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", raising=False)
        assert claude_code_adapter._witness_ledger_enabled() is False
        assert receipt_settings.resolve_witness_ledger_enabled(None) is False

    def test_push_metrics_garbage_is_no_longer_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_PUSH_METRICS_ENABLED", "maybe")
        assert recall_settings.resolve_push_metrics_enabled(None) is True  # default, not "maybe"
        monkeypatch.setenv("ATHENAEUM_PUSH_METRICS_ENABLED", "off")
        assert recall_settings.resolve_push_metrics_enabled(None) is False


# --- the scan: no environment value is compared against truthy strings outside env_bool ---

_VOCAB = frozenset({"1", "0", "true", "false", "yes", "no", "on", "off"})

#: Files / functions that compare an environment value against on/off-looking
#: strings and are NOT an on/off read. (path relative to src/athenaeum, function
#: name or "*" for the whole file) -> reason.
_ALLOWED: dict[tuple[str, str], str] = {
    ("env_flags.py", "*"): "the one rule itself",
    (
        "killswitch.py",
        "*",
    ): "ATHENAEUM_DISABLED also takes 'all'/'compile' scopes, not a plain flag",
    (
        "context.py",
        "*",
    ): "kill-switch env value also takes 'all'; same scope vocabulary as killswitch",
    (
        "serve_settings.py",
        "resolve_serve_sensitive_reads",
    ): "closed on/off vocabulary of a PII-egress knob that rejects 1/true; widening is separate",
}


def _vocab_collection(node: ast.AST, named: dict[str, bool]) -> bool:
    """True when *node* is a literal collection (or a module-level name bound to
    one) holding at least two on/off spellings."""
    if isinstance(node, ast.Name):
        return named.get(node.id, False)
    if isinstance(node, ast.Call) and node.args:  # frozenset({...}) / set([...])
        return _vocab_collection(node.args[0], named)
    if isinstance(node, (ast.Tuple, ast.Set, ast.List)):
        hits = {
            e.value.lower()
            for e in node.elts
            if isinstance(e, ast.Constant) and isinstance(e.value, str)
        }
        return len(hits & _VOCAB) >= 2
    return False


def _reads_environment(func: ast.AST) -> bool:
    for node in ast.walk(func):
        if isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv"}:
            return True
        if isinstance(node, ast.Name) and node.id in {"environ", "getenv"}:
            return True
    return False


def scan_source(source: str) -> list[tuple[int, str]]:
    """Return ``(line, function)`` for each comparison against on/off strings made
    inside a function that reads the environment."""
    tree = ast.parse(source)
    named: dict[str, bool] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target = stmt.target
        else:
            continue
        value = stmt.value
        if isinstance(target, ast.Name) and value is not None:
            named[target.id] = _vocab_collection(value, named)
    found: list[tuple[int, str]] = []
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _reads_environment(func):
            continue
        for node in ast.walk(func):
            if not isinstance(node, ast.Compare):
                continue
            if not all(isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)) for op in node.ops):
                continue
            for comp in node.comparators + [node.left]:
                is_literal = (
                    isinstance(comp, ast.Constant)
                    and isinstance(comp.value, str)
                    and comp.value.lower() in _VOCAB
                )
                if is_literal or _vocab_collection(comp, named):
                    found.append((node.lineno, func.name))
                    break
    return sorted(set(found))


class TestScanner:
    def test_flags_an_equality_comparison(self) -> None:
        src = "import os\ndef f():\n    return os.environ.get('X', 'true') == 'true'\n"
        assert scan_source(src) == [(3, "f")]

    def test_flags_a_membership_comparison_on_a_tuple(self) -> None:
        src = (
            "import os\ndef f():\n    v = os.environ.get('X')\n"
            "    return v.strip().lower() in ('1', 'true', 'yes', 'on')\n"
        )
        assert scan_source(src) == [(4, "f")]

    def test_flags_a_module_level_set_by_name(self) -> None:
        src = (
            "import os\n_T = frozenset({'1', 'true', 'yes'})\n"
            "def f():\n    return os.getenv('X') in _T\n"
        )
        assert scan_source(src) == [(4, "f")]

    def test_ignores_a_comparison_in_a_function_that_never_reads_the_environment(self) -> None:
        src = "def f(meta):\n    return meta.lower() in ('true', '1', 'yes')\n"
        assert scan_source(src) == []

    def test_ignores_non_flag_string_comparisons_on_the_environment(self) -> None:
        src = (
            "import os\ndef f():\n    v = os.environ.get('X', '')\n"
            "    return v == 'api' or v in ('constrained', 'off')\n"
        )
        assert scan_source(src) == []

    def test_clean_env_bool_use_is_not_flagged(self) -> None:
        src = "import os\nfrom m import env_bool\ndef f():\n    return env_bool('X', False)\n"
        assert scan_source(src) == []


def test_no_environment_value_is_compared_against_truthy_strings_outside_env_bool() -> None:
    offenders = []
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        for line, func in scan_source(path.read_text(encoding="utf-8")):
            if (rel, "*") in _ALLOWED or (rel, func) in _ALLOWED:
                continue
            offenders.append(f"{rel}:{line} in {func}()")
    assert offenders == [], (
        "read on/off environment values with athenaeum.env_flags.env_bool, "
        "not a direct comparison:\n" + "\n".join(offenders)
    )
