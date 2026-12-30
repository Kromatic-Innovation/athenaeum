"""Every compile-side command honours ``disable --compile`` (athenaeum#3374).

The two model-client builders take a REQUIRED aspect and refuse a disabled one,
and each compile-side command turns that refusal into the no-op exit ``run``
already uses. The model seam is stubbed to fail loudly: a command that reaches
it with compilation disabled is a defect.
"""

from __future__ import annotations

import ast
import inspect
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import decision_provider, provider
from athenaeum.cli import main
from athenaeum.killswitch import DisabledError


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("ATHENAEUM_DISABLED", raising=False)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-real")


@pytest.fixture
def constructed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every model client construction; each one is a failure."""
    built: list[str] = []

    def _fail(prov: str, **_kwargs: Any) -> Any:
        built.append(prov)
        raise AssertionError("a model client was built")

    monkeypatch.setattr(provider, "_construct_client", _fail)
    return built


@pytest.fixture
def root(tmp_path: Path) -> Path:
    knowledge = tmp_path / "knowledge"
    schema = knowledge / "wiki" / "_schema"
    schema.mkdir(parents=True)
    (schema / "types.md").write_text("# Types\n\n| Type |\n|------|\n| person |\n")
    (schema / "tags.md").write_text("# Tags\n\n| Tag |\n|-----|\n| active |\n")
    (schema / "access-levels.md").write_text("# Access\n\n| Level |\n|-------|\n| internal |\n")
    sessions = knowledge / "raw" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "20240410T120000Z-aabbccdd.md").write_text(
        "---\nuid: p-0001\ntype: person\nname: Alice\ntags: [active]\naccess: internal\n"
        "---\n\nNotes about Alice.\n"
    )
    (knowledge / "wiki" / "p-0001-alice.md").write_text(
        "---\nuid: p-0001\ntype: person\nname: Alice\ntags: [active]\naccess: internal\n"
        "---\n\nNotes about Alice.\n"
    )
    _git(knowledge, "init", "-q", "-b", "main")
    _git(knowledge, "config", "user.email", "t@example.com")
    _git(knowledge, "config", "user.name", "Test")
    _git(knowledge, "add", "-A")
    _git(knowledge, "commit", "-q", "-m", "seed")
    return knowledge


def _argv(root: Path) -> dict[str, list[str]]:
    r = str(root)
    return {
        "ingest": ["ingest", "--path", r],
        "ingest --if-triggered": ["ingest", "--if-triggered", "--path", r],
        "drain": ["drain", "--path", r, "--yes", "--max-usd", "5"],
        "dedupe": ["dedupe", "wiki-pages", "--path", r],
        "recompile": ["recompile", "plan", "--path", r, "--uid", "p-0001"],
        "audit": ["audit", "--path", r],
        "description": ["description", "backfill", "--path", r],
        "privacy": ["privacy", "settle", "--all", "--path", r],
        "decisions recompare": ["decisions", "recompare", "--path", r],
    }


_NAMES = [
    "ingest",
    "ingest --if-triggered",
    "drain",
    "dedupe",
    "recompile",
    "audit",
    "description",
    "privacy",
    "decisions recompare",
]

#: What the no-op line names: the full subcommand path, not just the group.
_REPORTED = {
    "ingest --if-triggered": "ingest",
    "dedupe": "dedupe wiki-pages",
    "recompile": "recompile plan",
    "description": "description backfill",
    "privacy": "privacy settle",
}


def _dispatch(argv: list[str], direct: bool) -> int:
    """Run through ``main`` (with its backstop) or straight at the command function."""
    if not direct:
        return main(argv)
    from athenaeum.cli import build_parser

    args = build_parser().parse_args(argv)
    return args.func(args)


@pytest.mark.parametrize("direct", [False, True], ids=["main", "direct"])
@pytest.mark.parametrize("name", _NAMES)
def test_compile_command_exits_without_building_a_client(
    name: str,
    direct: bool,
    root: Path,
    constructed: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``direct`` bypasses ``cli.main``, so only the command's own guard can pass."""
    monkeypatch.setenv("ATHENAEUM_DISABLED", "compile")
    argv = _argv(root)[name]
    if name == "drain":
        monkeypatch.setattr("athenaeum.drain.check_api_key", lambda: None)

    rc = _dispatch(argv, direct)

    captured = capsys.readouterr()
    out = captured.out.strip().splitlines()
    assert constructed == []
    assert rc == 0, captured
    payload = json.loads(out[-1])
    assert payload == {
        "command": _REPORTED.get(name, name),
        "noop": True,
        "reason": "disabled",
        "scope": "compile",
        "source": "env",
    }


def test_up_front_check_beats_a_swallowing_builder_caller(
    root: Path,
    constructed: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A command whose body would swallow DisabledError still exits as a no-op, lock-free."""
    from athenaeum.storage import runlock

    monkeypatch.setenv("ATHENAEUM_DISABLED", "compile")
    acquired: list[int] = []
    monkeypatch.setattr(runlock.RunLock, "acquire", lambda *a, **k: acquired.append(1))
    rc = _dispatch(_argv(root)["ingest"], direct=True)
    assert rc == 0
    assert acquired == []
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["noop"] is True


def test_recall_still_builds_its_client_with_only_compile_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ATHENAEUM_DISABLED", "compile")
    sentinel = object()
    seen: list[str] = []

    def _construct(prov: str, **_kwargs: Any) -> object:
        seen.append(prov)
        return sentinel

    monkeypatch.setattr(provider, "_construct_client", _construct)

    assert provider.build_llm_client(None, aspect="recall") is sentinel
    assert len(seen) == 1
    with pytest.raises(DisabledError):
        provider.build_llm_client(None, aspect="compile")


def test_per_turn_topic_extraction_builds_recall_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``query_topics`` is the per-turn recall caller and passes ``recall``."""
    monkeypatch.setenv("ATHENAEUM_DISABLED", "compile")
    aspects: list[str] = []
    real = provider.build_llm_client

    def _spy(*args: Any, **kwargs: Any) -> Any:
        aspects.append(kwargs["aspect"])
        return real(*args, **kwargs)

    monkeypatch.setattr(provider, "build_llm_client", _spy)
    monkeypatch.setattr(provider, "_construct_client", lambda *a, **k: object())
    from athenaeum import query_topics

    query_topics.extract_topics("what did Alice say")
    assert aspects == ["recall"]


def test_decision_client_refuses_a_disabled_aspect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_DISABLED", "compile")
    cfg = decision_provider.DecisionProviderConfig("jev", False)
    with pytest.raises(DisabledError):
        decision_provider.build_decision_client(cfg, aspect="compile")
    assert decision_provider.build_decision_client(cfg, aspect="recall") is not None


@pytest.mark.parametrize(
    "builder", [provider.build_llm_client, decision_provider.build_decision_client]
)
def test_builders_require_an_aspect(builder: Callable[..., Any]) -> None:
    param = inspect.signature(builder).parameters["aspect"]
    assert param.default is inspect.Parameter.empty
    assert param.kind is inspect.Parameter.KEYWORD_ONLY


def test_no_call_site_omits_the_aspect() -> None:
    """Every ``build_llm_client`` / ``build_decision_client`` / ``get_or_build`` call passes one."""
    src = Path(provider.__file__).parent
    offenders: list[str] = []
    for path in sorted(src.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if name not in {"build_llm_client", "build_decision_client", "get_or_build"}:
                continue
            if not any(kw.arg == "aspect" for kw in node.keywords):
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []


#: Command modules that build a model client, each classified. A new module
#: that builds one must be added here, which forces the author to decide
#: whether it is covered by an entry-point guard (and a parametrized case above)
#: or only by the ``cli.main`` backstop.
_GUARDED = {
    "_cmd_audit",
    "_cmd_curate",
    "_cmd_description",
    "_cmd_privacy",
    "_cmd_drain",  # via librarian.run_drain
    "_cmd_index",  # via librarian.ingest
    "_cmd_merges",
    "_cmd_recompile",
}
_BACKSTOP_ONLY = {
    "_cmd_calibration",
    "_cmd_contact_surface_lint",
    "_cmd_decisions",
    "_cmd_measure",
    "_cmd_memory_class",
    "_cmd_pending",
    "_cmd_subject_population",
}


def test_every_command_module_that_builds_a_client_is_classified() -> None:
    src = Path(provider.__file__).parent
    building = {
        path.stem
        for path in src.glob("_cmd_*.py")
        if "build_llm_client" in path.read_text() or "build_decision_client" in path.read_text()
    }
    # _cmd_drain and _cmd_index reach the builders through the librarian.
    building |= {"_cmd_drain", "_cmd_index"}
    assert building == _GUARDED | _BACKSTOP_ONLY


def test_backstop_turns_a_disabled_refusal_into_the_noop_exit(
    root: Path,
    constructed: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A command with no entry-point guard of its own still exits as a no-op."""
    monkeypatch.setenv("ATHENAEUM_DISABLED", "compile")
    rc = main(["memory-class", "backfill", "--path", str(root), "--classifier"])
    assert rc == 0
    assert constructed == []
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["noop"] is True
