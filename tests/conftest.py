"""Shared test fixtures for athenaeum test suite."""

from __future__ import annotations

import errno
import ipaddress
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

# Issue athenaeum#1091 — must be set BEFORE chromadb is ever imported by any
# test module (conftest.py is imported first, at collection time, ahead of
# every test module chromadb might reach). chromadb's ``Settings`` is a
# pydantic ``BaseSettings`` that reads ``ANONYMIZED_TELEMETRY`` from the
# environment; leaving it default-True would make posthog telemetry a SECOND
# outbound-network source for the default suite, independent of the ONNX
# model download that ``_offline_embedding_function`` below neutralizes. (In
# the installed chromadb version the default ``Posthog`` telemetry client's
# ``capture()`` is already a no-op, so this is belt-and-suspenders — but the
# no-op-ness is an implementation detail of chromadb's vendored client, not
# a documented contract, so setting the flag explicitly rather than relying
# on it.) ``os.environ.setdefault`` (not ``monkeypatch``, unavailable at
# import time) so a human's real ``ANONYMIZED_TELEMETRY`` env override wins.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")

# Issue athenaeum#554 (L11) — re-export RecordingClient so the record/replay eval
# double is importable from a single, discoverable location alongside the
# canned-response unit double below (``from tests.conftest import
# RecordingClient``). RecordingClient wraps a REAL anthropic client and
# persists live responses to fixtures for tests/evals/harness.py's
# record/replay flow; it is NOT a canned-response fake, so it is a distinct
# tool from FakeLLMClient (which never touches the network). Imported here,
# rather than reimplemented, so there is exactly one implementation.
# (`ci_sharding` is the CI shard partition used by the hooks below.)
from athenaeum import preload
from tests import ci_sharding, ledger_opens
from tests.environ_support import child_environ, hide_spawned_environs
from tests.evals.harness import RecordingClient  # noqa: F401
from tests.storage_wave.seam import facade_io_counts  # noqa: F401  (athenaeum#3602)

# athenaeum#4410: `run`, `ingest` and `serve` load every module of the package once per
# process. In the suite that would import modules while a test has others patched, and
# they would keep the patched names for the rest of the session. Marked as done here;
# tests/test_preload_4410.py runs the real thing in processes of its own.
preload._loaded = True


def pytest_addoption(parser: pytest.Parser) -> None:
    # CI-only: ci.yml's `test` matrix passes `--ci-shard INDEX/TOTAL` so each
    # runner keeps only its slice (tests/ci_sharding.py). Unset = no-op.
    parser.addoption("--ci-shard", default=None, help="Run only shard INDEX/TOTAL (CI).")
    parser.addoption(
        "--ci-shard-report",
        default=None,
        help="Write this shard's collected/selected counts as JSON to this path (CI).",
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # trylast: runs after `-m` / `--deselect` have already narrowed `items`,
    # so the report counts exactly what this run would otherwise execute.
    spec = config.getoption("--ci-shard")
    if not spec:
        return
    index, total = ci_sharding.parse_shard(spec)
    owner = ci_sharding.assign_units((item.nodeid for item in items), total)
    selected = [item for item in items if owner[ci_sharding.unit_key(item.nodeid)] == index]
    deselected = [item for item in items if owner[ci_sharding.unit_key(item.nodeid)] != index]
    report_path = config.getoption("--ci-shard-report")
    # One writer per shard: the xdist worker gw0, or the process itself when
    # running without xdist. Every worker computes the same counts.
    if report_path and os.environ.get("PYTEST_XDIST_WORKER", "gw0") == "gw0":
        import json

        report = {
            "shard": index,
            "total_shards": total,
            "collected": len(items),
            "selected": len(selected),
        }
        Path(report_path).write_text(json.dumps(report), encoding="utf-8")
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected


# CI runs the suite under pytest-xdist with `--dist loadfile`, which keeps a
# module on one worker so its module-scoped fixtures are built once. The
# modules in `ci_sharding.SPLIT_BY_LEADING_PARAM` are the exception: each one
# parametrizes an expensive module-scoped fixture by its FIRST param id, and
# one of them alone outlasted every other worker. `ci_sharding.unit_key`
# splits such a module's work unit by that leading param id, so each instance
# builds on its own worker, still exactly once. The modules in
# `ci_sharding.SPLIT_BY_FUNCTION` have no such fixture and are split by test
# function. The shard filter above uses the same key.
@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config: Any, log: Any) -> Any:
    if config.getoption("dist") != "loadfile":
        return None
    from xdist.scheduler import LoadFileScheduling

    class _SplitHeavyModules(LoadFileScheduling):
        def _split_scope(self, nodeid: str) -> str:
            return ci_sharding.unit_key(nodeid)

        def _assign_work_unit(self, node: Any) -> None:
            # Longest first. xdist's own order is by number of tests, which leaves a long
            # unit of few tests to the end, where one worker runs it while the others wait.
            longest = max(
                self.workqueue,
                key=lambda unit: ci_sharding.unit_seconds(unit, len(self.workqueue[unit])),
            )
            self.workqueue.move_to_end(longest, last=False)
            super()._assign_work_unit(node)

    return _SplitHeavyModules(config, log)


def init_git_repo(root: Path, *, branch: str = "develop") -> None:
    """Initialize *root* as a git repo with an initial commit (issue athenaeum#947).

    Shared by the ``fold-into-existing`` pending-merge test fixtures —
    ``resolve_merge`` now refuses to fold outside a git repo (removal must
    stay recoverable via ``git revert``/``git show``), so every such
    fixture needs this. Centralized here rather than copy-pasted a
    seventh+ time across ``test_merge_fold_write_paths.py`` /
    ``test_pending_merges_resolve.py`` / ``test_retraction_cascade.py`` /
    ``test_merges_propose_fold_cli.py`` / ``test_merge_proposal_gates.py`` /
    ``test_t2_merge_wiring.py`` / ``test_merge_write_kind_validation.py``
    (a pre-existing standalone copy in ``test_corrections.py`` predates this
    issue and is left as-is — not this change's concern).

    Call AFTER writing whatever fixture files (target page, source pages,
    ...) should exist BEFORE the operation under test runs, so they land
    in the seed commit. ``ALLOW_PROTECTED_BRANCH_COMMIT=1`` is set globally
    by ``/tmp/runtests.sh`` for this repo's container, so a ``-b develop``
    (never ``-b main``, per this workspace's git-fixture convention) is not
    strictly required for the commit to succeed — kept anyway to match the
    convention used elsewhere in this suite.
    """

    def run(*args: str) -> None:
        subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, check=True)

    root.mkdir(parents=True, exist_ok=True)
    run("init", "-q", "-b", branch)
    run("config", "user.email", "test@example.com")
    run("config", "user.name", "Athenaeum Test")
    run("add", "-A")
    run("commit", "-q", "-m", "initial: seed fixture")


def disable_git_background_work(repo: Path) -> None:
    """Turn off git's background maintenance and auto-gc in *repo* (athenaeum#3405).

    A commit can start ``git maintenance run --auto`` or ``gc --auto``, which
    briefly holds lock files under ``.git`` (e.g. ``objects/maintenance.lock``)
    and may repack while a test is still reading or copying the tree. A
    temporary test repository has nothing worth maintaining, so every test that
    builds one and then copies it should call this right after ``git init``.
    """
    for key, value in (("maintenance.auto", "false"), ("gc.auto", "0")):
        subprocess.run(
            ["git", "-C", str(repo), "config", key, value],
            capture_output=True,
            text=True,
            check=True,
        )


def _ignore_git_locks(directory: str, names: list[str]) -> set[str]:
    """``shutil.copytree`` ignore callback: skip ``*.lock`` files under ``.git``."""
    if ".git" not in Path(directory).parts:
        return set()
    return {name for name in names if name.endswith(".lock")}


def copy_git_tree(src: Path, dst: Path) -> Path:
    """Copy a git working tree, ignoring transient ``*.lock`` files under ``.git``.

    Use this instead of a bare ``shutil.copytree`` for any tree that holds a
    ``.git``: a lock file git deletes mid-copy otherwise fails the copy with
    ``No such file or directory`` (athenaeum#3405). Lock files are never state
    worth copying. Pair with :func:`disable_git_background_work` on the source.
    """
    shutil.copytree(src, dst, ignore=_ignore_git_locks)
    return dst


def make_llm_response(text: str, usage: Any = None) -> SimpleNamespace:
    """Build an anthropic-shaped ``messages.create`` response.

    Mirrors the ``_mock_response``/``_msg`` helpers duplicated across the
    ad-hoc ``_FakeClient`` doubles: ``resp.content[0].text`` plus an
    optional ``resp.usage`` with the four token counters athenaeum's spend
    ledger reads.
    """
    return SimpleNamespace(content=[SimpleNamespace(text=text)], usage=usage)


def make_llm_usage(
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
) -> SimpleNamespace:
    """Build the four-counter usage object athenaeum's spend ledger reads."""
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        cache_read_input_tokens=cache_read_input_tokens,
    )


class FakeLLMClient:
    """Canonical anthropic-shaped test double (issue athenaeum#554, L11).

    One shared implementation of the ``client.messages.create(**params)``
    slice the athenaeum call sites use, so the ~13 ad-hoc ``_FakeClient``
    copies stop drifting from the SDK shape independently. Construct with a
    response (text or a full response object) OR a callable, and it records
    the kwargs each call received for assertions.

    Construction modes (pick one):
      * ``FakeLLMClient(text="...")`` — every ``create`` call returns a
        canned-text response (``.content[0].text``).
      * ``FakeLLMClient(response=some_namespace)`` — every ``create`` call
        returns the given pre-built response object verbatim (use
        :func:`make_llm_response` to build one with ``usage`` attached).
      * ``FakeLLMClient(responder=callable)`` — ``create`` calls
        ``responder(**kwargs)``; return a response object, or a bare
        string (auto-wrapped via :func:`make_llm_response`).
      * ``FakeLLMClient(raises=SomeException("..."))`` — every ``create``
        call raises the given exception instance instead of returning.

    All modes record: ``self.calls`` (list of kwargs dicts passed to each
    ``create`` invocation, in order) and ``self.client_kwargs`` (the kwargs
    the fake was constructed with, e.g. ``api_key``/``max_retries``/
    ``timeout``, for tests asserting client-construction args like
    ``captured["__client_kwargs__"]["api_key"]`` in the pre-athenaeum#554 doubles).
    """

    def __init__(
        self,
        *,
        text: str | None = None,
        response: Any = None,
        responder: Callable[..., Any] | None = None,
        raises: BaseException | None = None,
        **client_kwargs: Any,
    ) -> None:
        self._text = text
        self._response = response
        self._responder = responder
        self._raises = raises
        self.client_kwargs = client_kwargs
        self.calls: list[dict[str, Any]] = []
        self.messages = self

    # Matches ``anthropic.Anthropic(**kwargs)`` being monkeypatched directly
    # onto an INSTANCE — call sites do
    # ``monkeypatch.setattr(anthropic, "Anthropic", fake_instance)`` and then
    # the code under test constructs via ``anthropic.Anthropic(**kwargs)``.
    # Recording ``client_kwargs`` on ``self`` (rather than returning a fresh
    # instance) means the ONE instance the test holds a reference to
    # accumulates both the construction kwargs and every ``create`` call, so
    # `fake.client_kwargs` / `fake.calls` are visible from the test without
    # threading a second handle through the monkeypatch.
    def __call__(self, **client_kwargs: Any) -> "FakeLLMClient":
        self.client_kwargs = client_kwargs
        return self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._raises is not None:
            raise self._raises
        if self._responder is not None:
            result = self._responder(**kwargs)
            if isinstance(result, str):
                return make_llm_response(result)
            return result
        if self._response is not None:
            return self._response
        return make_llm_response(self._text or "")


@pytest.fixture
def fake_llm_client() -> Callable[..., FakeLLMClient]:
    """Factory fixture returning :class:`FakeLLMClient` for repointing tests."""
    return FakeLLMClient


def strip_git_config_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Copy of *env* (default ``os.environ``) minus env-injected git config.

    Drops ``GIT_CONFIG_COUNT`` and every ``GIT_CONFIG_KEY_<n>`` /
    ``GIT_CONFIG_VALUE_<n>``. Env-based git config outranks a repo's own
    ``.git/config``, so some containerized dev environments use it to force a
    workspace-wide ``core.hooksPath``; left in place it would make fixture
    ``git commit`` calls run (and fail in) a hook that has nothing to do with
    the code under test. Shared by the autouse ``_isolate_git_config`` fixture
    below and by tests that build a subprocess env by hand.
    """
    source = os.environ if env is None else env
    return child_environ({
        k: v
        for k, v in source.items()
        if k != "GIT_CONFIG_COUNT"
        and not k.startswith("GIT_CONFIG_KEY_")
        and not k.startswith("GIT_CONFIG_VALUE_")
    })


@pytest.fixture(scope="session")
def _isolated_git_config_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A global git config whose only setting points ``core.hooksPath`` at an empty dir."""
    root = tmp_path_factory.mktemp("isolated-git-config")
    hooks = root / "no-hooks"
    hooks.mkdir()
    cfg = root / "gitconfig"
    cfg.write_text(f"[core]\n\thooksPath = {hooks}\n")
    return cfg


@pytest.fixture(autouse=True)
def _isolate_home(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """No test reaches the real home directory or the platform's scheduler
    (athenaeum#4163).

    ``HOME`` (what ``Path.home()`` and ``~`` resolve through) is a per-test temp
    directory, the variables that would point elsewhere are unset, and the
    default ``launchctl``/``systemctl``/``crontab`` caller raises. A test that
    means to run the scheduler passes its own fake. Tests marked to use real
    resources (``eval``, ``live``, ``embedding``, ``calibration``,
    ``reads_live_knowledge_tree``) keep their ``HOME``.
    """
    from athenaeum import schedule

    def _refuse(argv: list[str], input_text: str | None = None) -> None:
        raise AssertionError(f"a test reached the real platform scheduler: {argv}")

    monkeypatch.setattr(schedule, "_default_loader", _refuse)
    if not _default_selection(request) or request.node.get_closest_marker(
        "reads_live_knowledge_tree"
    ):
        return
    home = str(tmp_path_factory.mktemp("home"))
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def cron_host(monkeypatch: pytest.MonkeyPatch, _isolate_home: None) -> None:
    """The host schedules with cron and this user has no crontab (athenaeum#4338).

    For a test that runs ``doctor`` and is not about scheduling: the scheduler the real
    host has decides what the schedule check calls, so the platform and its answer are
    both fixed here. Any call but the crontab read is refused, as ``_isolate_home`` does.
    """
    from athenaeum import schedule

    def loader(argv: list[str], input_text: str | None = None) -> schedule.LoaderResult:
        if argv != ["crontab", "-l"]:
            raise AssertionError(f"a test reached the real platform scheduler: {argv}")
        return schedule.LoaderResult(1, "", "no crontab for user\n")

    monkeypatch.setattr(schedule, "detect_platform", lambda: "cron")
    monkeypatch.setattr(schedule, "_default_loader", loader)


@pytest.fixture(autouse=True)
def _reset_unlogged_access_decisions() -> Iterator[None]:
    """Keep the unlogged-decision counts from crossing tests (athenaeum#4160).

    The authorizer warns once per process about an unwritable decision log and
    reports the count at exit. Without a reset, one test silences the next one's
    warning and the count prints after the pytest summary.
    """

    def reset() -> None:
        module = sys.modules.get("athenaeum.access.authorization")
        getattr(module, "_UNLOGGED", {}).clear()
        audit = sys.modules.get("athenaeum.access.audit")
        getattr(sys.modules.get("athenaeum.storage.ledger_bounds"), "_reset", lambda: None)()
        getattr(audit, "_CURSORS", {}).clear()
        getattr(audit, "_UNCHAINED", {}).clear()
        for name in ("_TALLY", "_REPORTED"):
            counts = getattr(audit, name, {})
            counts.update(dict.fromkeys(counts, 0))

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _run_counters_at_zero() -> None:
    """The counters that a run resets when it starts (athenaeum#4618).

    They live for the whole process. A test that asks for a run summary without a run
    would count what an earlier test in the same worker left. Only loaded modules are
    touched, so no test imports more than it did.
    """
    for module, reset, args in (
        ("athenaeum.page_names", "reset_shortened_names", {}),
        ("athenaeum.storage.routing", "reset_discard_counts", {}),
        ("athenaeum.storage.hold_net", "hold_counts", {"reset": True}),
        ("athenaeum.t1_census", "reset_t1_census", {}),
    ):
        loaded = sys.modules.get(module)
        if loaded is not None:
            getattr(loaded, reset)(**args)


@pytest.fixture(autouse=True)
def _reset_preloaded_principals() -> Iterator[None]:
    """A principals registry a server read at start-up belongs to that server's test."""
    yield
    module = sys.modules.get("athenaeum.access.authorization")
    getattr(module, "_PRELOADED", {}).clear()


@pytest.fixture(autouse=True)
def _witness_signing_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Write witness lines unsigned unless a test asks for signing (athenaeum#3307).

    The ``athenaeum-witness`` hook signs by default, creating a device key in
    the user's config directory. Whether that works depends on the host (a
    read-only home cannot hold the key, so its lines come out unsigned), which
    made the same test sign on one machine and not on another. A test that
    wants signing deletes this variable and points ``XDG_CONFIG_HOME`` at a
    temporary directory; one that wants a signed line in a chosen shape uses
    ``tests/witness_helpers.signed_turn``.
    """
    monkeypatch.setenv("ATHENAEUM_WITNESS_KEY_PROVIDER", "none")


@pytest.fixture(autouse=True)
def _isolate_git_config(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _isolated_git_config_file: Path,
) -> None:
    """Keep fixture ``git`` calls independent of the contributor's git config (athenaeum#2729).

    Without this, a global ``core.hooksPath`` (a hook manager), a
    ``GIT_CONFIG_SYSTEM`` file, or ``GIT_CONFIG_COUNT``/``KEY_n``/``VALUE_n``
    in the environment makes fixture commits run foreign hooks and the suite
    fail at scale. This points ``GIT_CONFIG_GLOBAL`` at :func:`_isolated_git_config_file`
    (hooks disabled), sets ``GIT_CONFIG_NOSYSTEM=1``, and strips the
    ``GIT_CONFIG_COUNT`` family.

    It runs before the test body, so a test that deliberately wants its own
    ``GIT_CONFIG_*`` (e.g. an injected failing hook) just ``monkeypatch.setenv``s
    it in the body and wins. A test that wants the ambient config untouched
    carries ``@pytest.mark.real_git_config``.
    """
    if request.node.get_closest_marker("real_git_config"):
        return
    for key in set(os.environ) - set(strip_git_config_env()):
        monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(_isolated_git_config_file))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure git identity is available for tests that run git commit."""
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test Runner")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test Runner")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")


def _default_selection(request: pytest.FixtureRequest) -> bool:
    """True unless the test is marked ``eval``, ``live``, ``embedding`` or
    ``calibration`` (issue athenaeum#1091; ``calibration`` athenaeum#2287 -- the
    live calibration sweep that was split off ``eval`` and still needs the
    real network).

    Both fixtures below only engage for the default (non-eval/live/embedding)
    pytest selection — an ``eval``/``live`` test opted into the real network,
    and an ``embedding``-marked test (e.g.
    ``test_chain_transitive_repartition``) specifically needs the REAL
    MiniLM model's cosine values, not the offline lexical stand-in, and
    needs real network egress to fetch it (see ``evals.yml``'s
    ``embedding-suite`` job) — the offline embedding stand-in / network
    guard would just break both.
    """
    node = request.node
    return not (
        node.get_closest_marker("eval")
        or node.get_closest_marker("live")
        or node.get_closest_marker("embedding")
        or node.get_closest_marker("calibration")
    )


@pytest.fixture(autouse=True)
def _offline_embedding_function(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Route chromadb's default embedding function through a deterministic,
    offline stand-in for the whole default (non-eval/live/embedding) suite
    (athenaeum#1091).

    ``VectorBackend``'s default-model path passes ``embedding_function=None``
    through to chromadb (``src/athenaeum/search.py:_embedding_function``), and
    the read-side calls (``query()``, and ``_get_ef``/``embed_texts`` when
    they construct a real ``DefaultEmbeddingFunction``) don't pass an
    embedding function at all. In every one of those cases chromadb's own
    fall-through (``CollectionCommon._embed``, and ``get_collection``'s
    ``embedding_function: ... = DefaultEmbeddingFunction()`` default
    parameter) resolves to ``chromadb.utils.embedding_functions
    .DefaultEmbeddingFunction``, whose ``__call__`` lazily constructs a real
    ``ONNXMiniLM_L6_V2`` and calls it — that construction+call is the thing
    that downloads the ONNX model over HTTP on first use.

    So the one seam that intercepts EVERY default-model code path — build,
    incremental add, string-query embed — without touching any
    ``src/athenaeum`` production code, is ``ONNXMiniLM_L6_V2`` itself:
    ``DefaultEmbeddingFunction.__call__`` re-imports it (``from
    chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import
    ONNXMiniLM_L6_V2``) fresh on every call, so patching the class attribute
    on its module is picked up immediately. Swapping
    ``VectorBackend._embedding_function`` instead would NOT have worked: that
    method already returns ``None`` for the default model in production, and
    ``query()``/``embed_texts()`` never call it at all.

    Never touches ``SentenceTransformerEmbeddingFunction`` (the non-default
    ``embedding_model`` branch) — no default-selection test exercises a real
    non-default model (``test_embedding_model_swap_forces_full_rebuild``
    stubs ``_embedding_function`` itself), so that branch is left alone.
    """
    if not _default_selection(request):
        return
    try:
        import chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 as onnx_module
    except ImportError:
        return  # chromadb (or its optional [vector] extra) isn't installed here

    from tests.offline_embeddings import OfflineONNXMiniLMStub

    monkeypatch.setattr(onnx_module, "ONNXMiniLM_L6_V2", OfflineONNXMiniLMStub)


@pytest.fixture(autouse=True)
def _fast_retry_backoff_in_default_suite(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neutralize ``athenaeum._retry.with_retry``'s real backoff sleep for
    the default (non-eval/live/embedding) suite (issue athenaeum#1091).

    Fixing ``NetworkBlockedInDefaultSuite``'s exception type (below) makes a
    blocked connection fail as fast, cleanly-classified ``httpx.ConnectError``
    -- but a connection error is STILL a legitimate, intentionally-retried
    condition for both the ``anthropic`` SDK's own internal retry (2 attempts)
    and athenaeum's OWN ``with_retry`` wrapper around it (5 attempts,
    exponential backoff up to a 60s cap) -- retrying is the CORRECT
    production behavior for a transient network blip, so the exception-type
    fix alone does not (and should not try to) eliminate the retries
    themselves. What it should not do is spend real wall-clock time
    sleeping between retries that are guaranteed-futile in an
    intentionally-offline test suite: several tests (e.g.
    tests/test_contradiction_sweep.py, tests/test_live_delta_cadence.py)
    exercise ``librarian.run()``'s full auto-memory phase against a REAL
    (deliberately fake-keyed, per their own ``monkeypatch.setenv
    ("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")``) anthropic client
    that, before this fix existed, relied on a real, unblocked, fast-failing
    (401, not retried) network round-trip -- a call this issue's whole point
    is to stop making by default. Once genuinely blocked, that round-trip
    becomes a real (correctly retried) connection failure, and
    ``with_retry``'s default backoff (real ``time.sleep``, exponential,
    5 attempts) turns a sub-second test into one taking 80-100+ seconds
    (measured on tests/test_contradiction_sweep.py and
    tests/test_live_delta_cadence.py individually) -- multiplied across every
    such test in the default suite, this is a real wall-clock regression.

    ``with_retry``'s ``sleep`` parameter is keyword-only and explicitly
    documented as the test seam for exactly this ("Injectable sleep, patched
    in tests so they don't wait") -- but it is a per-call default bound to
    the REAL ``time.sleep`` function object at ``athenaeum._retry`` import
    time (``sleep: Callable[[float], None] = time.sleep``), so a plain
    ``monkeypatch.setattr(time, "sleep", ...)`` does NOT reach call sites
    that don't pass ``sleep=`` explicitly (none of the production call
    sites do -- that kwarg exists for tests to use). Rewriting the ONE
    dict entry backing that default (``with_retry.__kwdefaults__["sleep"]``,
    a real, mutable dict for keyword-only defaults) reaches every call site
    uniformly, for the whole default suite, without touching any
    ``src/athenaeum`` file. Retry COUNT and classification are unaffected --
    only the sleep DURATION between retries drops to ~0, so a test that
    asserts on retry attempts/log messages (e.g. tests/test_retry.py) is
    unaffected, and any test that already passes its own ``sleep=`` spy
    (the documented, correct way to test backoff timing itself) still gets
    its own explicit value, since an explicit kwarg always overrides a
    default.

    That alone was still not enough: a faulthandler dump on the still-slow
    tests showed the same real wall-clock cost one layer DEEPER than
    athenaeum's own wrapper -- inside the ``anthropic`` SDK's OWN internal
    retry (``DEFAULT_MAX_RETRIES=2``), which sleeps via a direct,
    dynamically-looked-up ``time.sleep(timeout)`` call in
    ``SyncAPIClient._sleep_for_retry`` (``anthropic/_base_client.py``) --
    entirely independent of ``with_retry``'s injectable ``sleep`` above,
    since that call happens INSIDE ``client.messages.create(...)``, below
    where ``with_retry`` can reach. Patched narrowly (the method on the
    class, not a blanket ``time.sleep`` override) so it cannot affect any
    OTHER test's real, legitimate use of ``time.sleep`` for actual timing
    behavior elsewhere in this 6600+-test suite -- only anthropic's own
    retry-backoff wait is skipped, for both the sync and async client
    (batch/async code paths use the latter).
    """
    if not _default_selection(request):
        return
    try:
        from athenaeum._retry import with_retry
    except ImportError:
        pass
    else:
        if with_retry.__kwdefaults__ is not None and "sleep" in with_retry.__kwdefaults__:
            monkeypatch.setitem(with_retry.__kwdefaults__, "sleep", lambda _delay: None)

    try:
        import anthropic._base_client as anthropic_base_client
    except ImportError:
        return  # anthropic not installed here; nothing to patch

    def _no_sleep_for_retry(self: object, **_kwargs: object) -> None:
        return None

    async def _no_async_sleep_for_retry(self: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        anthropic_base_client.SyncAPIClient, "_sleep_for_retry", _no_sleep_for_retry
    )
    monkeypatch.setattr(
        anthropic_base_client.AsyncAPIClient,
        "_sleep_for_retry",
        _no_async_sleep_for_retry,
    )


class NetworkBlockedInDefaultSuite(ConnectionError):
    """Raised when the default (non-eval/live) pytest selection attempts an
    outbound connection to a non-local address (issue athenaeum#1091).

    Subclasses ``ConnectionError`` (an ``OSError`` subclass) DELIBERATELY,
    not ``RuntimeError``: httpcore/httpx only map ``OSError`` subclasses
    raised during ``connect()`` into ``httpx.ConnectError`` (see
    ``httpx._transports.default.map_httpcore_exceptions``). A plain
    ``RuntimeError`` escapes that mapping entirely, so a caller like the
    ``anthropic`` SDK's connection-pool/retry classifier
    (``_should_retry_exception`` in ``anthropic/_base_client.py``) never
    recognizes it as the connection failure it is — it falls through to a
    long default-timeout wait path instead of the fast
    ``ConnectionRefusedError`` failure this guard is standing in for
    (observed: ``tests/test_live_delta_cadence.py`` went from ~7s to a
    240s+ hang under the ``RuntimeError`` version, entirely inside
    ``anthropic/_base_client.py:_sleep_for_retry``). Every default-selection
    test that reaches a real, unstubbed network client (chromadb's ONNX
    download, or a test-fixture fake-keyed ``anthropic`` client — see
    ``tests/test_contradiction_sweep.py``/``tests/test_live_delta_cadence.py``,
    which deliberately exercise a real client against a REAL, normally
    fast-failing 401) needs this exception to be type-indistinguishable
    from the genuine ``ConnectionRefusedError`` this container's blocked
    egress already produces for the chromadb case, so both fail equally
    fast. Naming the destination in the message is still deliberate — this
    is meant to be immediately diagnosable from a CI failure, not just
    "test hung/failed for some reason."
    """


def _is_local_address(address: object) -> bool:
    """True for loopback/AF_UNIX destinations; False for anything routable.

    ``address`` is whatever ``socket.socket.connect``/``connect_ex`` or
    ``socket.create_connection`` received: a ``(host, port)`` tuple for
    AF_INET/AF_INET6, a path string for AF_UNIX, or (rarely) something else.
    Non-tuple addresses (AF_UNIX, or a shape we don't recognize) are treated
    as local — this guard's job is blocking outbound network egress, not
    policing IPC.
    """
    if isinstance(address, str):
        return True  # AF_UNIX path
    try:
        host = address[0]
    except (TypeError, IndexError, KeyError):
        return True
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # a hostname that isn't a loopback literal — treat as remote


@pytest.fixture(autouse=True)
def _block_non_local_network(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin the ``pyproject.toml`` invariant: the default pytest selection
    performs no outbound network request (issue athenaeum#1091).

    Patches ``socket.socket.connect``/``connect_ex`` (covers raw sockets and
    most HTTP client libraries, including httpx's sync transport when it
    connects directly) and ``socket.create_connection`` (httpx/httpcore's
    usual path) to reject any non-local destination with a named,
    immediately-diagnosable error instead of hanging or silently succeeding
    against a real network. AF_UNIX and loopback (``127.0.0.0/8``, ``::1``,
    ``localhost``) are allowed. Disabled for tests marked ``eval``, ``live``,
    ``embedding`` or ``calibration`` — all four opted into the real network
    (see ``_default_selection`` above).

    See ``tests/test_network_guard.py`` for the test that proves this
    fixture actually blocks (and that it allows loopback) — required so the
    pin itself is covered, not just asserted in a docstring.
    """
    if not _default_selection(request):
        return

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_create_connection = socket.create_connection

    def guarded_connect(self: socket.socket, address: Any, *a: Any, **kw: Any) -> Any:
        if not _is_local_address(address):
            raise NetworkBlockedInDefaultSuite(
                f"blocked outbound socket.connect to {address!r}: the default "
                "pytest selection must stay offline (athenaeum#1091) — mark "
                "the test `eval` or `live` if it legitimately needs the network"
            )
        return orig_connect(self, address, *a, **kw)

    def guarded_connect_ex(self: socket.socket, address: Any, *a: Any, **kw: Any) -> Any:
        # connect_ex's documented contract is to RETURN an error code rather
        # than raise (that's the whole point of the "_ex" variant) — a
        # caller doing `if sock.connect_ex(addr): ...` without a try/except
        # would be broken by an unexpected raise here. Return the same
        # errno a real blocked/refused connection would (ECONNREFUSED)
        # instead, so this stays behaviorally consistent with connect_ex
        # everywhere else, not just for the exception TYPE reasoning
        # documented on NetworkBlockedInDefaultSuite above.
        if not _is_local_address(address):
            logging.getLogger(__name__).warning(
                "blocked outbound socket.connect_ex to %r: the default pytest "
                "selection must stay offline (athenaeum#1091) — mark the test "
                "`eval` or `live` if it legitimately needs the network",
                address,
            )
            return errno.ECONNREFUSED
        return orig_connect_ex(self, address, *a, **kw)

    def guarded_create_connection(address: Any, *a: Any, **kw: Any) -> Any:
        if not _is_local_address(address):
            raise NetworkBlockedInDefaultSuite(
                f"blocked outbound socket.create_connection to {address!r}: the "
                "default pytest selection must stay offline (athenaeum#1091) — "
                "mark the test `eval` or `live` if it legitimately needs the network"
            )
        return orig_create_connection(address, *a, **kw)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)


def pytest_configure(config: pytest.Config) -> None:
    """Redirect the cache dir / spend ledger for the WHOLE suite, BEFORE collection
    (athenaeum#791; supersedes the ``_isolate_cache_dir_suite`` fixture from
    athenaeum#776).

    The fixture this replaces was session-scoped and autouse, which sounds like
    the same guarantee as "in force from the first import to the last teardown"
    — but it is not. Fixtures (of any scope) only wrap test *execution*; they
    run during the setup phase of the first test that needs them, which is
    already AFTER collection. A module that resolves the cache dir at
    *collection* time — a module-level statement, or ``pytest.mark.parametrize``
    decorator arguments, which pytest evaluates while IMPORTING the module —
    runs before any fixture has had a chance to fire, session-scoped or not.
    That gap is exactly how ``tests/test_thinking_seam.py`` needed its own
    bespoke module-level ``os.environ[...]`` workaround (deleted in this same
    change) to protect its collection-time ``@pytest.mark.parametrize(...,
    _all_params())`` call.

    ``pytest_configure`` runs once, after conftest.py discovery but BEFORE
    test collection begins — so setting the env vars here closes the gap
    structurally for every test module, instead of requiring each escaping
    module to invent its own workaround (three independent ledgers have
    already needed exactly that fix once: athenaeum#750, athenaeum#776, and
    the ``test_thinking_seam.py`` workaround this change removes).

    ``ATHENAEUM_SPEND_LEDGER`` is set explicitly alongside the cache dir
    rather than left to fall out of it, so a config carrying
    ``spend.ledger_path`` cannot route around the redirect either. Plain
    ``os.environ`` assignment (not ``monkeypatch``, which is a fixture and
    unavailable here) — undone by :func:`pytest_unconfigure` below.
    """
    cache_dir = Path(tempfile.mkdtemp(prefix="athenaeum-suite-cache-"))
    config._athenaeum_suite_cache_dir = cache_dir  # type: ignore[attr-defined]
    # A spawn that raises prints the environment it was given (athenaeum#4587).
    config._athenaeum_popen_init = subprocess.Popen.__init__  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = hide_spawned_environs(  # type: ignore[method-assign]
        subprocess.Popen.__init__
    )
    os.environ["ATHENAEUM_CACHE_DIR"] = str(cache_dir)
    os.environ["ATHENAEUM_SPEND_LEDGER"] = str(cache_dir / "spend.jsonl")


def pytest_unconfigure(config: pytest.Config) -> None:
    """Clean up the whole-suite cache dir :func:`pytest_configure` created."""
    cache_dir = getattr(config, "_athenaeum_suite_cache_dir", None)
    if cache_dir is not None:
        shutil.rmtree(cache_dir, ignore_errors=True)
    popen_init = getattr(config, "_athenaeum_popen_init", None)
    if popen_init is not None:
        subprocess.Popen.__init__ = popen_init  # type: ignore[method-assign]


@pytest.fixture(autouse=True)
def _isolate_cache_dir(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``resolve_cache_dir(cache_dir=None)`` at a per-test tmp dir (athenaeum#750).

    Without this, any test that resolves the cache dir with no explicit
    ``cache_dir`` argument falls through ``resolve_cache_dir``'s
    ``arg > ATHENAEUM_CACHE_DIR env > default`` order to the real
    ``~/.cache/athenaeum``, writing into the operator's production cache dir
    on every test run. ``ATHENAEUM_CACHE_DIR`` here is what
    ``resolve_cache_dir`` consults, so pointing it at ``tmp_path``
    (function-scoped, unique per test — the right granularity since
    ``tmp_path`` itself is function-scoped) redirects every no-arg resolution
    during the test into a throwaway directory.

    Returns the tmp cache dir in case a test wants to assert against it
    directly.

    Narrows the whole-suite ``pytest_configure`` redirect above rather than
    replacing it: that hook is the floor no test (or collection-time import)
    can escape, this one gives each test its own directory on top.
    ``ATHENAEUM_SPEND_LEDGER`` is re-pointed into the same per-test directory
    (athenaeum#776) so the ledger follows the per-test cache dir instead of
    accumulating rows from earlier tests in the suite-wide file.

    Issue athenaeum#2468 removed this fixture's former "belt-and-braces"
    ``ATHENAEUM_SCHEMA_OBSERVATIONS_ENABLED=0`` default along with the
    observation ledger that env switch gated — nothing outside
    ``athenaeum.llm_schemas``'s own tests ever read that ledger, and the
    switch itself is gone.

    The directory is a sibling of ``tmp_path``, never inside it (athenaeum#3266).
    Most tests use ``tmp_path`` (or a directory under it) as a knowledge root,
    and a storage facade opened there registers that root as a store location;
    the local face then refuses every machine-local kind inside it, the
    access-audit ledger included. A cache inside ``tmp_path`` therefore made any
    audited directory-view write fail once a facade over ``tmp_path`` was alive,
    a state no deployment is in (the cache defaults to ``~/.cache/athenaeum``,
    outside every knowledge root).

    A sibling is not far enough either (athenaeum#3790). A test that uses ``tmp_path`` itself
    as the wiki opens a facade whose knowledge root is ``tmp_path``'s parent, the directory
    ``mktemp`` siblings live in. Since every replace or delete of store content files an undo
    copy in the cache's undo area, such a write would be refused. The directory is therefore
    created outside pytest's temporary tree altogether, under the whole-suite cache
    directory, which :func:`pytest_unconfigure` removes. Nothing is removed per test: a test
    may still have ``os`` functions monkeypatched when this fixture is torn down.
    """
    suite = getattr(request.config, "_athenaeum_suite_cache_dir", None)
    cache_dir = Path(tempfile.mkdtemp(prefix="test-", dir=suite))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(cache_dir / "spend.jsonl"))
    return cache_dir


@pytest.fixture(autouse=True)
def _pin_spend_accounting_timezone_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the per-day spend-ceiling accounting timezone to UTC by default
    for the whole suite (issue athenaeum#1136).

    :func:`athenaeum.spend_settings.resolve_spend_accounting_timezone` defaults to
    the HOST's local timezone when neither ``ATHENAEUM_SPEND_ACCOUNTING_TIMEZONE``
    nor a yaml ``spend.accounting_timezone`` key is set — the athenaeum#1136 fix
    for a real production starvation bug (an operator's evening session was
    exhausting the per-day ceiling before the UTC day rolled over, starving
    a nightly run landing hours later in the same UTC day). Left unpinned
    here, every PRE-EXISTING day-window test that hardcodes a fixed ``now=``
    UTC timestamp (``test_spend.py``'s ``TestCeiling`` / ``TestBudgetWindowStatus``,
    ``test_librarian_run_refusal.py``'s marker-line tests) would silently
    start asserting a DIFFERENT day boundary depending on whatever timezone
    happens to be configured on the machine running the suite — exactly the
    environment-dependent flake ``_isolate_cache_dir`` above already guards
    against for the cache dir. Pinning UTC preserves every pre-athenaeum#1136
    test's original UTC-day intent regardless of host timezone.

    The tests that specifically need a NON-UTC zone to prove the
    athenaeum#1136 fix (``tests/test_spend_accounting_timezone.py``)
    override this env var themselves — a later ``monkeypatch.setenv`` call
    in the same test wins over this fixture's earlier one (same
    ``monkeypatch`` stack, LIFO on teardown, last-write-wins while active).
    """
    monkeypatch.setenv("ATHENAEUM_SPEND_ACCOUNTING_TIMEZONE", "UTC")


@pytest.fixture(autouse=True)
def _reset_t1_census() -> Iterator[None]:
    """Reset the process-global T1 screened/unscreened census after every
    test (issue athenaeum#1620).

    ``athenaeum.t1_census`` is a deliberate process-wide mutable counter —
    see its module docstring's "Global mutable state, deliberately" section
    for why — incremented by :mod:`athenaeum.reasoning_screens`,
    :mod:`athenaeum.name_collisions`, and :mod:`athenaeum.name_structure`.
    Left unreset, one test's writes would leak into the next test's
    assertions about the census in the same session — the exact cross-test
    global-state leak :func:`_reset_model_rates` immediately below already
    guards against for the model-rate table. Autouse and function-scoped so
    no test can opt out or forget to clean up.
    """
    yield
    from athenaeum.t1_census import reset_t1_census

    reset_t1_census()


@pytest.fixture(autouse=True)
def _reset_run_scoped_storage_counters() -> Iterator[None]:
    """Zero the run-scoped storage counters before AND after every test
    (athenaeum#3404).

    ``athenaeum.storage`` keeps two process-wide counters that
    ``librarian.run()`` resets only at its own top: the per-vault page counts
    (``_VAULT_PAGE_COUNTS``, athenaeum#3174) and the per-rule discard counts
    (``_DISCARD_COUNTS``, athenaeum#3168). A test that calls a later phase
    directly never passes through that reset, so it inherited whatever an
    earlier test in the same worker had counted -- an order-dependent
    failure. Reset on both sides of the test so the counters are empty at its
    start whatever ran before, and nothing leaks out of it. Next to
    :func:`_reset_t1_census`, which guards the same class of leak.
    """
    from athenaeum.storage import (
        hold_counts,
        local,
        reset_discard_counts,
        reset_vault_page_counts,
    )

    reset_vault_page_counts()
    reset_discard_counts()
    hold_counts(reset=True)
    # The declared store locations are process-wide too, and every content read now
    # opens a store (athenaeum#3486): one a test left declared would refuse a later
    # test's machine-local kind (``zero_yield_state``, the kill switch) if the paths relate.
    local._reset_store_locations()
    _forget_described_stores()
    yield
    from tests.store_support import close_index_stores

    close_index_stores()
    reset_vault_page_counts()
    reset_discard_counts()
    hold_counts(reset=True)
    local._reset_store_locations()
    _forget_described_stores()


@pytest.fixture
def tmp_path(tmp_path: Path) -> Path:
    """pytest's ``tmp_path``, one level down, so its parent is this test's own directory.

    Code that opens its store at the parent of the directory it is given
    (``wiki_root.parent``) writes the store's marker there on its first write
    (athenaeum#3646). A test that passes ``tmp_path`` as a wiki root would otherwise mark
    the base directory every test in the worker shares, and every later test's writes
    under it would be refused as unbound store content.
    """
    nested = tmp_path / "t"
    nested.mkdir()
    return nested


_REAL_STAT = os.stat
_REAL_UNLINK = os.unlink


@pytest.fixture(autouse=True)
def _no_store_marker_in_the_shared_base_temp(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Fail a test that leaves a store marker in the base directory every test shares.

    A store writes ``athenaeum.yaml`` at its root on its first write (athenaeum#3646), and
    an unbound write anywhere under a marked directory is refused. Code that opens its
    store at the parent of the directory it is given (``wiki_root.parent``) would mark the
    shared pytest base directory when a test passes ``tmp_path`` as the wiki root, and
    every later test in the worker would then fail in a way that looks like a writer bug.
    The marker is removed so later tests are unaffected, and this test fails, named.
    """
    marker = os.path.join(tmp_path_factory.getbasetemp(), "athenaeum.yaml")
    yield
    # The real functions, captured at import: a test may still have os.stat or
    # Path.exists patched while this runs (its monkeypatch is undone after it).
    try:
        _REAL_STAT(marker)
    except FileNotFoundError:
        return
    else:
        _REAL_UNLINK(marker)
        pytest.fail(
            "this test left a store marker (athenaeum.yaml) in the shared pytest base "
            "directory: give the code under test a knowledge root inside tmp_path "
            "(for example tmp_path / 'kb' / 'wiki' as the wiki root)",
            pytrace=False,
        )


def _forget_described_stores() -> None:
    """Drop the facade layer's process-wide record of the stores opened so far.

    Every content read opens a store (athenaeum#3486), so one worker opens hundreds.
    Past ``_DESCRIBED_MAX`` the oldest openings become "forgotten", and a later test
    whose temporary directory reuses a forgotten store's inode has every repository
    call refused ("restart the process"). A test starts with no stores on record.

    The live facades are dropped from the registry as well. A store an earlier test
    opened, and that is not yet garbage-collected, would otherwise still claim every
    path under its roots. Some tests pass a placeholder root such as ``/tmp/unused``,
    which opens a store whose location then covers every later test's directory.
    """
    from athenaeum.storage import facade

    with facade._RETAINED_LOCK:
        facade._OPEN_FACADES.clear()
        facade._RETAINED.clear()
        facade._DESCRIBED.clear()
        facade._DESCRIBED_PLACES.clear()
        facade._FORGOTTEN.clear()
        facade._FORGOTTEN_TOKENS.clear()
        facade._FORGOTTEN_DESCRIPTIONS.clear()
        facade._FORGOTTEN_PLACES.clear()
    with facade._MEMORY_ROOTS_LOCK:
        facade._MEMORY_ROOTS.clear()


@pytest.fixture(autouse=True)
def _reset_model_rates() -> Iterator[None]:
    """Reset the ACTIVE per-MTok rate table to the code default after every
    test (issue athenaeum#783).

    ``athenaeum.models.configure_model_rates`` installs a process-wide
    mutable global (``_ACTIVE_MODEL_RATES_USD_PER_MTOK``) so
    ``TokenUsage.estimated_cost_usd`` can pick up an ``athenaeum.yaml``
    ``pricing:`` override without threading config through every call site.
    Left unreset, a test that configures a custom/partial table (e.g. the
    AC1 override test, or a preflight test that installs a table missing
    most prefixes) would leak into the NEXT test in the same session and
    silently change its pricing — the exact cross-test global-state leak the
    whole-suite ``pytest_configure`` redirect above already had to fix once
    for the cache dir (athenaeum#776). Autouse and function-scoped so no test
    can opt out or forget to clean up.
    """
    yield
    from athenaeum.models import configure_model_rates

    configure_model_rates(None)


@pytest.fixture(autouse=True)
def _ambient_test_caller() -> Iterator[None]:
    """Run every test as the install's owner (athenaeum#3237, athenaeum#3486).

    The storage facade takes its caller from ``acting_as``; a test that does not
    care who it is gets the caller the librarian and the CLI run as in production
    (``RequestContext.system("cli")``). Every content read opens a store, and a
    request principal with no vault grant is refused a vault read, so a test that
    runs as one would fail on a read it has no interest in. A test that checks the
    no-caller path clears it with ``acting_as(None)``; a test that checks a
    refusal names a non-owner caller itself, with ``acting_as`` (pinned by
    ``tests/test_ambient_caller_is_owner.py``).
    """
    from athenaeum.request_context import RequestContext, acting_as

    with acting_as(RequestContext.system("cli")):
        yield


@pytest.fixture
def wiki_dir(tmp_path: Path) -> Path:
    """Create a minimal wiki directory with sample entity pages."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()

    # Old-format page (no uid field)
    (wiki / "feedback_keychain_auth.md").write_text(
        textwrap.dedent("""\
        ---
        name: Auth tokens must use system keychain
        description: Never store auth tokens as plaintext env vars.
        type: feedback
        ---

        Always use the system keychain for storing auth tokens.
    """)
    )

    # Entity-template format page
    (wiki / "a1b2c3d4-acme-corp.md").write_text(
        textwrap.dedent("""\
        ---
        uid: a1b2c3d4
        type: company
        name: Acme Corp
        aliases:
          - Acme
          - Acme Corporation
        access: confidential
        tags:
          - client
          - fintech
        created: '2024-03-15'
        updated: '2024-04-06'
        ---

        # Acme Corp

        Fintech startup, Series B.
    """)
    )

    # Another old-format page
    (wiki / "project_knowledge_architecture.md").write_text(
        textwrap.dedent("""\
        ---
        name: Knowledge architecture project
        description: Unified knowledge system.
        type: project
        ---

        The knowledge architecture unifies fragmented memory scopes.
    """)
    )

    # Files that should be skipped by EntityIndex
    (wiki / "_index.md").write_text("# Index\n")
    (wiki / "MEMORY.md").write_text("# Memory Index\n")

    return wiki


# ---------------------------------------------------------------------------
# athenaeum#2183 -- appended block, deliberately kept separate from the rest
# of this file (see tests/fixtures/default_root_guard.py's module docstring
# for why: a sibling lane is concurrently editing the content above for an
# unrelated hermeticity issue). Do not add anything else below this line
# that isn't part of that guard.
# athenaeum#2335 adds a second entry to this same list rather than a block of
# its own above: `pytest_plugins` may be declared only once per conftest, and
# the appended-block note above is about not interleaving unrelated FIXTURES
# with the athenaeum#2183 guard, which a plugin registration does not do.
pytest_plugins = [
    "tests.fixtures.default_root_guard",
    "tests.fixtures.witness_append_only_guard",
]


@pytest.fixture
def content_reader(tmp_path: Path) -> Any:
    """The shared content reader (athenaeum#3486): a facade over ``tmp_path`` plus its reader.

    Every path under ``tmp_path`` is readable through it. See ``tests/reader_support.py``.
    """
    from tests.reader_support import reader_over

    return reader_over(tmp_path)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Any]:
    """A files-backed ``StorageFacade`` over ``tmp_path`` (athenaeum#3898).

    Opened with ``storage.open_facade({"storage": {"history": "none"}}, tmp_path,
    create=True)`` inside ``acting_as(RequestContext.system("cli"))``. The caller is
    ``cli`` because ``system("test")`` is not a known system caller and is denied
    every write.
    """
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade({"storage": {"history": "none"}}, tmp_path, create=True)
        try:
            yield facade
        finally:
            close = getattr(facade, "close", None)
            if callable(close):
                close()


@pytest.fixture
def open_test_store() -> Iterator[Any]:
    """A callable that opens a real files-backed store over any root (athenaeum#4116).

    ``open_test_store(root)`` opens a store over *root* the way the ``store`` fixture
    opens one over ``tmp_path``; ``open_test_store.for_directory(root / "wiki")`` gives
    the store over ``root`` and its default location. Every store it opened is closed at
    teardown. See ``tests/store_support.py``.
    """
    from tests.store_support import StoreOpener

    opener = StoreOpener()
    try:
        yield opener
    finally:
        opener.close()


def as_stored_plain(pending: Path) -> None:
    """Give a queue file the shape of a stored block with a plain source line.

    Escalations now write a quoted ``Members involved:`` line escaped. Blocks
    stored before that hold it plain, and are still read.
    """
    if pending.exists():
        text = pending.read_text(encoding="utf-8")
        text = text.replace("\\Members involved:", "Members involved:")
        pending.write_text(text, encoding="utf-8")


@pytest.fixture(autouse=True)
def _record_access_ledger_opens(request: pytest.FixtureRequest) -> Iterator[None]:
    """Keep who opened an access ledger during this test (:mod:`tests.ledger_opens`)."""
    ledger_opens.begin(request.node.nodeid)
    yield
    ledger_opens.end(request.node.nodeid)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Any:
    """Print the access ledger opens under a "changes nothing" test that failed."""
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and report.failed and "changes_nothing" in item.name:
        report.sections.append(("access ledger opens", ledger_opens.report()))
