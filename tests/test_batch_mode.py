# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#236 — opt-in Batch API mode for the librarian's tier-2/tier-3 calls.

Covers:
- Flag resolution: ``--batch-mode`` CLI > ``ATHENAEUM_BATCH_MODE`` env >
  yaml ``librarian.batch_mode`` > default off (athenaeum#232 resolver pattern).
- Equivalence: a batch-mode run produces wiki output identical to the
  synchronous path on the same intake with the same (fake, deterministic)
  responses.
- Budget semantics: ``ATHENAEUM_MAX_API_CALLS`` enforced at batch-assembly
  time; remainder deferred via the athenaeum#220 manifest.
- Per-result failures (``errored`` results) map onto the existing per-file
  failure path: raw file stays on disk, run returns 1.
- Same-page tier-3 merges stay synchronous and serialized in file order.
- Usage accounting: batch results feed ``TokenUsage`` (incl. cache
  counters) and bill at the 50% batch discount in ``estimated_cost_usd``.
- Polling: bounded by module constants, injectable sleep; timeout cancels.

All Anthropic traffic is faked; no live API, no network.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import re
import subprocess
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import anthropic as anthropic_mod
import httpx
import pytest

import athenaeum.models as models_mod
from athenaeum import batch_state, spend, storage
from athenaeum.answers import parse_pending_questions
from athenaeum.batch import (
    BATCH_RETENTION_DAYS,
    BatchRunResult,
    collect_pending_batches,
    process_batch_run,
)
from athenaeum.batch_transport import (
    BATCH_MAX_REQUESTS,
    BATCH_POLL_INTERVAL_SECONDS,
    BatchExecutionError,
    BatchRequest,
    execute_batch,
)
from athenaeum.cli import main
from athenaeum.config_core import resolve_cache_dir
from athenaeum.intake import discover_raw_files
from athenaeum.librarian import EXIT_LIBRARIAN_REFUSAL, FALLBACK_ACCESS, FALLBACK_TAGS, run
from athenaeum.models import EntityIndex, TokenUsage, parse_frontmatter
from athenaeum.page_settings import DEFAULT_PAGE_SIZE_THRESHOLD_CHARS
from athenaeum.person_registry import PersonRegistry
from athenaeum.request_context import RequestContext
from athenaeum.run_settings import librarian_batch_mode
from athenaeum.schemas import KNOWN_TYPES
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.tiers import tier1_programmatic_match
from tests.store_support import wiki_index

# Issue athenaeum#964: ``librarian.FALLBACK_TYPES`` was consolidated into the
# one ``schemas.KNOWN_TYPES`` definition (drift fix -- see librarian.py's
# ``_run_entity_tier_phase`` call site for the same substitution). Sorted for
# a deterministic ``list[str]``, matching what ``process_batch_run`` expects.
FALLBACK_TYPES = sorted(KNOWN_TYPES)

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _msg(
    text: str,
    *,
    input_tokens: int = 100,
    output_tokens: int = 50,
    cache_creation: int = 0,
    cache_read: int = 0,
    stop_reason: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        content=[SimpleNamespace(text=text)],
        stop_reason=stop_reason,
        usage=SimpleNamespace(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_input_tokens=cache_creation,
            cache_read_input_tokens=cache_read,
        ),
    )


class _FakeBatches:
    """Stand-in for ``client.messages.batches`` (create/retrieve/results/cancel)."""

    def __init__(
        self,
        responder: Callable[[dict[str, Any]], str],
        *,
        polls_until_end: int = 1,
        never_end: bool = False,
        fail_marker: str | None = None,
        expire_marker: str | None = None,
        create_error: Exception | None = None,
        truncate_marker: str | None = None,
        thinking_only_merge: bool = False,
        thinking_only_create: bool = False,
    ) -> None:
        self._responder = responder
        # Issue athenaeum#2110: a merge request (``## Existing page content``)
        # comes back as a succeeded thinking-only ``max_tokens`` message.
        self._thinking_only_merge = thinking_only_merge
        # Issue athenaeum#2112: the same shape for a tier-3 CREATE request
        # (``## Entity to create``) — the finalize loop's create branch.
        self._thinking_only_create = thinking_only_create
        self._polls_until_end = polls_until_end
        self._never_end = never_end
        self._fail_marker = fail_marker
        # athenaeum#1146: a request whose content carries this marker comes back
        # ``expired`` — the per-request terminal that is NOT billed and must
        # take the ordinary per-file failure path, never the keep-the-handle
        # path a batch-level "still in flight" takes.
        self._expire_marker = expire_marker
        self._create_error = create_error
        # Issue athenaeum#476: a request whose content contains this marker is returned
        # from the batch TRUNCATED (unterminated array + stop_reason
        # max_tokens), so a run-level test can exercise the batch-path
        # bigger-budget retry (the sync ``messages.create`` recovers it).
        self._truncate_marker = truncate_marker
        self.submitted: list[list[dict[str, Any]]] = []
        self.cancelled: list[str] = []
        self._retrieve_counts: dict[str, int] = {}

    def create(self, *, requests: list[dict[str, Any]]) -> SimpleNamespace:
        if self._create_error is not None:
            raise self._create_error
        requests = list(requests)
        self.submitted.append(requests)
        batch_id = f"msgbatch_{len(self.submitted)}"
        self._retrieve_counts[batch_id] = 0
        # A batch that completes within the first poll cycle is reported as
        # already ``ended`` at create time, so ``execute_batch``'s poll loop
        # is skipped and no real ``time.sleep(BATCH_POLL_INTERVAL_SECONDS)``
        # runs. The run()-level batch tests reach ``execute_batch`` through
        # ``process_batch_run`` and cannot inject a no-op ``sleep``; without
        # this they each block ~30s per batch on wall-clock poll intervals.
        # Tests that specifically exercise the polling loop opt in via
        # ``polls_until_end`` (>1) or ``never_end`` and inject their own sleep.
        ends_immediately = not self._never_end and self._polls_until_end <= 1
        return SimpleNamespace(
            id=batch_id,
            processing_status="ended" if ends_immediately else "in_progress",
        )

    def retrieve(self, batch_id: str) -> SimpleNamespace:
        self._retrieve_counts[batch_id] += 1
        ended = (
            not self._never_end
            and self._retrieve_counts[batch_id] >= self._polls_until_end
        )
        return SimpleNamespace(
            id=batch_id,
            processing_status="ended" if ended else "in_progress",
        )

    def results(self, batch_id: str):
        idx = int(batch_id.split("_")[1]) - 1
        for req in self.submitted[idx]:
            user_msg = req["params"]["messages"][0]["content"]
            if self._fail_marker and self._fail_marker in user_msg:
                yield SimpleNamespace(
                    custom_id=req["custom_id"],
                    result=SimpleNamespace(
                        type="errored",
                        error=SimpleNamespace(type="invalid_request"),
                    ),
                )
            elif self._expire_marker and self._expire_marker in user_msg:
                yield SimpleNamespace(
                    custom_id=req["custom_id"],
                    result=SimpleNamespace(type="expired"),
                )
            elif self._truncate_marker and self._truncate_marker in user_msg:
                # athenaeum#476: an unterminated array cut off at the output budget.
                yield SimpleNamespace(
                    custom_id=req["custom_id"],
                    result=SimpleNamespace(
                        type="succeeded",
                        message=_msg(
                            '[{"name": "WidgetTrunc", "entity_type": "concept"',
                            stop_reason="max_tokens",
                        ),
                    ),
                )
            elif self._thinking_only_merge and "## Existing page content" in user_msg:
                thinking = _msg("", stop_reason="max_tokens")
                thinking.content = [SimpleNamespace(type="thinking")]
                yield SimpleNamespace(
                    custom_id=req["custom_id"],
                    result=SimpleNamespace(type="succeeded", message=thinking),
                )
            elif self._thinking_only_create and "## Entity to create" in user_msg:
                thinking = _msg("", stop_reason="max_tokens")
                thinking.content = [SimpleNamespace(type="thinking")]
                yield SimpleNamespace(
                    custom_id=req["custom_id"],
                    result=SimpleNamespace(type="succeeded", message=thinking),
                )
            else:
                yield SimpleNamespace(
                    custom_id=req["custom_id"],
                    result=SimpleNamespace(
                        type="succeeded",
                        message=_msg(self._responder(req["params"])),
                    ),
                )

    def cancel(self, batch_id: str) -> None:
        self.cancelled.append(batch_id)


class _FakeClient:
    """Fake Anthropic client exposing sync ``messages.create`` AND batches.

    Issue athenaeum#554 (L11): left ad-hoc rather than repointed at
    ``tests.conftest.FakeLLMClient`` — it also models the
    ``client.messages.batches`` API surface (create/retrieve/results/cancel
    for batch mode), which the shared canned-response double doesn't cover.
    """

    def __init__(
        self,
        responder: Callable[[dict[str, Any]], str],
        *,
        allow_sync: bool = True,
        **batch_kwargs: Any,
    ) -> None:
        self.sync_calls: list[dict[str, Any]] = []
        self.batches = _FakeBatches(responder, **batch_kwargs)

        def create(**params: Any) -> SimpleNamespace:
            if not allow_sync:
                raise AssertionError(
                    "unexpected synchronous messages.create in batch mode"
                )
            self.sync_calls.append(params)
            return _msg(responder(params))

        self.messages = SimpleNamespace(create=create, batches=self.batches)


def _scripted_responder(params: dict[str, Any]) -> str:
    """Deterministic responses keyed only on request content.

    Drives BOTH the sync and batch paths so the equivalence test compares
    identical model behavior across the two transports.
    """
    user_msg = params["messages"][0]["content"]
    if params["model"] == DEFAULT_CLASSIFY_MODEL:
        m = re.search(r"Widget(\w+)", user_msg)
        if m:
            name = f"Widget{m.group(1)}"
            extra = " FAILCREATE" if "Bad" in name else ""
            return json.dumps(
                [
                    {
                        "name": name,
                        "entity_type": "concept",
                        "tags": [],
                        "access": "internal",
                        "observations": f"Facts about {name}.{extra}",
                    }
                ]
            )
        return "[]"
    if "## Entity to create" in user_msg:
        name = re.search(r"^Name: (.+)$", user_msg, re.MULTILINE).group(1)
        return f"# {name}\n\nFacts about {name}.\n\n[^1]: src"
    if "## Existing page content" in user_msg:
        # Issue athenaeum#469: the merge contract is now anchored edit operations, not
        # a full-page echo. An append_section op yields the same merged page
        # ("...\n\nMerged note from {src}.") the full-echo responder produced,
        # so every downstream content assertion is unchanged.
        src = re.search(r"## New observation \(source: (.+)\)", user_msg).group(1)
        return json.dumps(
            {"ops": [{"op": "append_section", "text": f"Merged note from {src}."}]}
        )
    raise AssertionError(f"unrecognized request: {user_msg[:120]}")


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Stores over the seeded roots (athenaeum#3919)
# ---------------------------------------------------------------------------

_STORE_CONFIG: dict[str, Any] = {"storage": {"history": "none"}}


@pytest.fixture(autouse=True)
def _open_stores() -> Any:
    """Closes the stores a test opened with :func:`_store_over` and leaves its caller."""
    with contextlib.ExitStack() as stack:
        opened: dict[str, Any] = {}
        _STACKS.append((stack, opened))
        try:
            yield
        finally:
            _STACKS.pop()
            errors: list[BaseException] = []
            for key in list(opened):
                try:
                    _release_store_over(key, opened)
                except Exception as exc:  # noqa: BLE001 - one store's close() must not skip the rest; re-raised below
                    errors.append(exc)
            if errors:
                raise errors[0]


_STACKS: list[tuple[contextlib.ExitStack, dict[str, Any]]] = []


def _store_over(root: Path) -> Any:
    """The one files-backed store a test opens over a seeded *root* (``wiki/``, ``raw/``).

    Opened inside ``acting_as(RequestContext.system("cli"))``, the caller the ``store``
    fixture uses; both end with the test.
    """
    stack, opened = _STACKS[-1]
    key = str(Path(root).resolve())
    if key not in opened:
        if not opened:
            stack.enter_context(storage.acting_as(RequestContext.system("cli")))
        opened[key] = storage.open_facade(_STORE_CONFIG, root, create=True)
    return opened[key]


def _release_store_over(root: Any, opened: dict[str, Any] | None = None) -> None:
    """Close the store :func:`_store_over` opened over *root* and forget it.

    A test whose subject is "set-up leaves no live store" calls this after set-up. The
    store is held only by the registry here, so closing and dropping it frees it.
    """
    if opened is None:
        opened = _STACKS[-1][1]
    facade = opened.pop(str(Path(root).resolve()), None)
    close = getattr(facade, "close", None)
    if callable(close):
        close()


def _seed_root(
    tmp_path: Path,
    name: str,
    raw_contents: list[str],
    *,
    with_acme: bool = False,
) -> Path:
    root = tmp_path / name
    root.mkdir()
    wiki = root / "wiki"
    wiki.mkdir()
    if with_acme:
        (wiki / "acme1234-acme-corp.md").write_text(
            textwrap.dedent(
                """\
                ---
                uid: acme1234
                type: company
                name: Acme Corp
                access: internal
                created: '2024-01-01'
                updated: '2024-01-01'
                ---

                # Acme Corp

                Original body line.
            """
            ),
            encoding="utf-8",
        )
    sessions = root / "raw" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / ".gitkeep").write_text("")
    subprocess.run(["git", "init", "-q", "-b", "test-branch"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=root, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test Runner"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)
    for i, content in enumerate(raw_contents):
        (sessions / f"2024041{i}T120000Z-aabbccd{i}.md").write_text(
            content, encoding="utf-8"
        )
    return root


def _patch_uids(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic uid sequence so sync and batch runs name pages alike."""
    counter = itertools.count(1)
    monkeypatch.setattr(
        "athenaeum.tiers.generate_uid", lambda: f"uid{next(counter):05d}"
    )


def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    for var in (
        "ATHENAEUM_BATCH_MODE",
        "ATHENAEUM_MAX_API_CALLS",
        "ATHENAEUM_MAX_FILES",
        "ATHENAEUM_CLASSIFY_MODEL",
        "ATHENAEUM_WRITE_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)


def _freeze_recorded_at(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue athenaeum#1064: pin ``WikiEntity.__post_init__``'s ``recorded_at``
    stamp to one fixed instant for the duration of the test.

    The batch/sync equivalence tests run TWO full ``run()`` passes and
    assert their wiki output is byte-identical. Each pass stamps every new
    entity's ``recorded_at`` from the real wall clock independently, so a
    test whose two passes straddle a wall-clock second boundary fails on
    nothing but that one-second skew even though the equivalence the test
    exists to prove holds. Freezing the shared clock (rather than excluding
    ``recorded_at`` from ``_wiki_snapshot``) keeps the comparison a strict
    equality — see the issue for why the exclusion was rejected as a real
    weakening of what the test proves.
    """
    fixed = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(models_mod, "_recorded_time_now", lambda: fixed)


def _wiki_snapshot(root: Path) -> dict[str, str]:
    return {
        p.name: p.read_text(encoding="utf-8")
        for p in sorted((root / "wiki").glob("*.md"))
    }


_AUDIT_STAMP_LINE_RE = re.compile(r"^(?:last_audited|audit_version): .*\n?", re.MULTILINE)


def _wiki_snapshot_ignoring_audit_stamps(root: Path) -> dict[str, str]:
    """Like :func:`_wiki_snapshot`, with `last_audited:`/`audit_version:`
    frontmatter lines stripped (issue athenaeum#1627).

    Audit-on-touch (:meth:`athenaeum.librarian.RunContext.
    resolve_audit_on_touch_client`) deliberately never resolves a client
    while ``ctx.batch_mode`` is true -- :func:`athenaeum.audit.audit_page`
    always makes a SYNCHRONOUS call, and a batch run routes LLM traffic
    through the async Batch API instead; audit-on-touch has no
    batch-transport path yet. So the SYNC pass of a sync/batch equivalence
    test below DOES stamp a merged page's `last_audited`/`audit_version`
    (it has a real, if fake, classify client) while the BATCH pass never
    does -- a real, permanent, by-design asymmetry between the two
    transports, not the wall-clock NONdeterminism `_freeze_recorded_at`
    exists for (issue athenaeum#1064) -- freezing `now=` cannot make an
    ABSENT stamp equal to a PRESENT one. Stripped here rather than folded
    into `_wiki_snapshot` itself so every OTHER caller (most of which never
    merge into an existing page at all) keeps comparing byte-for-byte.
    """
    return {
        name: _AUDIT_STAMP_LINE_RE.sub("", text)
        for name, text in _wiki_snapshot(root).items()
    }


def _all_batch_messages(client: _FakeClient) -> list[str]:
    return [
        req["params"]["messages"][0]["content"]
        for batch in client.batches.submitted
        for req in batch
    ]


# ---------------------------------------------------------------------------
# Flag resolution: env > yaml > default
# ---------------------------------------------------------------------------


class TestBatchModeResolution:
    def test_default_is_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_BATCH_MODE", raising=False)
        assert librarian_batch_mode(None) is False
        assert librarian_batch_mode({}) is False

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
    def test_env_truthy(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv("ATHENAEUM_BATCH_MODE", value)
        assert librarian_batch_mode(None) is True

    @pytest.mark.parametrize("value", ["0", "false", "no", "off", "OFF"])
    def test_env_falsy_wins_over_yaml(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_BATCH_MODE", value)
        assert librarian_batch_mode({"librarian": {"batch_mode": True}}) is False

    def test_yaml_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_BATCH_MODE", raising=False)
        assert librarian_batch_mode({"librarian": {"batch_mode": True}}) is True
        assert librarian_batch_mode({"librarian": {"batch_mode": False}}) is False

    def test_invalid_env_falls_through_to_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "banana")
        assert librarian_batch_mode({"librarian": {"batch_mode": True}}) is True

    def test_non_bool_yaml_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_BATCH_MODE", raising=False)
        # bool is an int subclass elsewhere; here a string must not enable.
        assert librarian_batch_mode({"librarian": {"batch_mode": "yes"}}) is False


class TestBatchModeCLI:
    def _capture_run(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        import athenaeum.librarian as librarian_mod

        captured: dict[str, Any] = {}

        def fake_run(*args: object, **kwargs: Any) -> int:
            captured.update(kwargs)
            return 0

        monkeypatch.setattr(librarian_mod, "run", fake_run)
        return captured

    def test_flag_passes_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = self._capture_run(monkeypatch)
        rc = main(
            ["run", "--knowledge-root", str(tmp_path), "--dry-run", "--batch-mode"]
        )
        assert rc == 0
        assert captured["batch_mode"] is True

    def test_absent_passes_none_so_resolver_decides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = self._capture_run(monkeypatch)
        rc = main(["run", "--knowledge-root", str(tmp_path), "--dry-run"])
        assert rc == 0
        assert captured["batch_mode"] is None

    def test_no_flag_passes_false_overriding_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The off-switch: --no-batch-mode pins False even when the env
        # default is on (explicit CLI > env > yaml precedence).
        monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
        captured = self._capture_run(monkeypatch)
        rc = main(
            ["run", "--knowledge-root", str(tmp_path), "--dry-run", "--no-batch-mode"]
        )
        assert rc == 0
        assert captured["batch_mode"] is False

    def test_explicit_false_overrides_env_on_at_run_level(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contents = ["Standalone fact about WidgetEnv gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
        client = _FakeClient(_scripted_responder)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        rc = run(
            _store_over(root),
            batch_mode=False,
        )
        assert rc == 0
        # Synchronous path used despite env=on: no Batch API traffic.
        assert client.batches.submitted == []
        assert client.sync_calls


# ---------------------------------------------------------------------------
# process_batch_run — per-knob client routing (issue athenaeum#841)
#
# ``process_batch_run`` threads TWO clients: ``client`` (the tier-2 classify
# batch) and ``write_client`` (the tier-3 write batch + its same-page-merge/
# truncation-retry synchronous fallbacks). A direct unit call (not through
# ``run()``) lets the test hold two GENUINELY DISTINCT fake clients — the
# batch-mode startup guard forces both knobs onto the SAME provider in a
# real run (claude-cli is rejected for batch mode on either knob), so
# ``run()`` can never actually exercise two distinct client OBJECTS here;
# this proves the wiring itself, independent of that production constraint.
# ---------------------------------------------------------------------------


class TestProcessBatchRunPerKnobClientRouting:
    def test_tier2_batch_uses_client_tier3_batch_uses_write_client(
        self, tmp_path: Path, content_reader
    ) -> None:
        contents = [
            "Standalone fact about WidgetRoute gadget.\n",
        ]
        root = _seed_root(tmp_path, "k", contents)
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        index = wiki_index(root / "wiki", reader=content_reader)

        classify_client = _FakeClient(_scripted_responder, allow_sync=False)
        write_client = _FakeClient(_scripted_responder, allow_sync=False)

        result = process_batch_run(
            raw_files,
            index,
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            write_client=write_client,
        )
        assert result.created == 1

        # Tier-2 (classify) requests landed on classify_client's batch
        # transport ONLY.
        assert len(classify_client.batches.submitted) == 1
        assert all(
            req["params"]["model"] == DEFAULT_CLASSIFY_MODEL
            for batch in classify_client.batches.submitted
            for req in batch
        )
        # Tier-3 (write) requests landed on write_client's batch transport
        # ONLY — never classify_client's.
        assert len(write_client.batches.submitted) == 1
        assert all(
            req["params"]["model"] != DEFAULT_CLASSIFY_MODEL
            for batch in write_client.batches.submitted
            for req in batch
        )
        assert classify_client is not write_client

    def test_no_write_client_falls_back_to_client_ac6(self, tmp_path: Path, content_reader) -> None:
        """AC6: every pre-athenaeum#841 caller only ever passed the one
        positional ``client`` — omitting ``write_client`` must still serve
        BOTH batches off that ONE client, byte-identical to before."""
        contents = ["Standalone fact about WidgetSame gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        index = wiki_index(root / "wiki", reader=content_reader)

        client = _FakeClient(_scripted_responder, allow_sync=False)

        result = process_batch_run(
            raw_files,
            index,
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
        )
        assert result.created == 1
        # Both the tier-2 and tier-3 batches submitted through the SAME
        # (only) client.
        assert len(client.batches.submitted) == 2


# ---------------------------------------------------------------------------
# Equivalence: batch output == sync output for the same intake + responses
# ---------------------------------------------------------------------------


class TestBatchSyncEquivalence:
    def test_wiki_output_identical(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        contents = [
            "Standalone fact about WidgetAlpha gadget.\n",
            "Notes about WidgetBeta device.\n",
            "Acme Corp shipped a new product.\n",
        ]
        root_sync = _seed_root(tmp_path, "sync", contents, with_acme=True)
        root_batch = _seed_root(tmp_path, "batch", contents, with_acme=True)
        _clean_env(monkeypatch)
        _freeze_recorded_at(monkeypatch)
        caplog.set_level(logging.INFO, logger="athenaeum")

        # Issue athenaeum#1627: audit-on-touch stamps `last_audited` from the
        # real wall clock on any tier-3 merge (the "Acme Corp" update
        # below). Freeze `now=` identically on both passes — same idiom
        # `_freeze_recorded_at` established for `recorded_at` (issue
        # athenaeum#1064) — so a straddled wall-clock instant can't fail
        # this byte-identical comparison on nothing but that stamp.
        frozen_now = datetime(2026, 1, 1, tzinfo=timezone.utc)

        sync_client = _FakeClient(_scripted_responder)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: sync_client)
        _patch_uids(monkeypatch)
        assert (
            run(
                _store_over(root_sync),
                now=frozen_now,
            )
            == 0
        )
        # Flag off → the Batch API surface is never touched.
        assert sync_client.batches.submitted == []
        assert sync_client.sync_calls, "sync path made no API calls"
        sync_done = [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("Done:")
        ]
        caplog.clear()

        batch_client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: batch_client)
        _patch_uids(monkeypatch)
        assert (
            run(
                _store_over(root_batch),
                batch_mode=True,
                now=frozen_now,
            )
            == 0
        )
        batch_done = [
            r.getMessage() for r in caplog.records if r.getMessage().startswith("Done:")
        ]

        assert _wiki_snapshot_ignoring_audit_stamps(
            root_batch
        ) == _wiki_snapshot_ignoring_audit_stamps(root_sync)
        # Summary accounting (created/updated/escalated/skipped/failed)
        # identical between the two transports.
        assert sync_done and sync_done == batch_done
        # Intake fully consumed on both paths.
        assert not list((root_sync / "raw" / "sessions").glob("*.md"))
        assert not list((root_batch / "raw" / "sessions").glob("*.md"))
        # Phased fan-out: one tier-2 batch, one tier-3 batch.
        assert len(batch_client.batches.submitted) == 2
        # The unique-target merge was batched, not synchronous.
        assert any(
            "## Existing page content" in m for m in _all_batch_messages(batch_client)
        )

    def test_routing_guard_prevents_a_misroute_on_the_batch_transport(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#1949: the guard is live on the BATCH write boundary.

        ``batch.py``'s own standing comment is that a write-boundary
        behaviour "belongs on both or on neither", because the two transports
        must produce byte-identical wiki output. The routing guard can PREVENT
        a merge write, so it is exactly such a behaviour. The SYNCHRONOUS side
        is covered end to end in ``tests/test_compile_routing_1949.py``; this
        test is the batch side, which has its own independent Tier-3 write
        loop and would otherwise be the half that silently kept the defect.

        The fixture is the observed misroute: a one-correspondent summary
        naming Dana (whose page resolves uniquely through her contact record)
        whose BODY mentions Robin, so tier-1 index-key matching proposes a
        merge into Robin's page and nothing is proposed for Dana's.

        Deliberately NOT written as a sync/batch byte-identity assertion.
        This particular fixture — a note whose classify pass returns no
        entities, leaving only a tier-1 match — lands on a PRE-EXISTING
        asymmetry between the transports (the synchronous path produces no
        Tier-3 action for it at all, the batch path produces the merge), which
        has nothing to do with this guard and would make the comparison fail
        for an unrelated reason. ``test_wiki_output_identical`` above remains
        the byte-identity contract.
        """
        note = (
            "---\n"
            'observed_at: "2026-09-30T11:04:00Z"\n'
            'correspondent_email: "dana.quill@example.org"\n'
            "---\n\n"
            "Robin Vance replied about tiered pricing.\n"
        )
        root = _seed_root(tmp_path, "batch", [note])
        wiki = root / "wiki"
        for uid, person in (("uid-dana", "Dana Quill"), ("uid-robin", "Robin Vance")):
            (wiki / f"{uid}.md").write_text(
                textwrap.dedent(
                    f"""\
                    ---
                    uid: {uid}
                    type: person
                    name: {person}
                    access: internal
                    created: '2024-01-01'
                    updated: '2024-01-01'
                    ---

                    # {person}

                    Original body line.
                """
                ),
                encoding="utf-8",
            )
        (root / "excluded").mkdir(exist_ok=True)
        (root / "excluded" / "dana-contact.md").write_text(
            "---\nuid: uid-dana\npii: true\nemails:\n"
            "  - dana.quill@example.org\n---\n\nContact record.\n",
            encoding="utf-8",
        )
        (root / "athenaeum.yaml").write_text(
            "storage:\n  mapping:\n    pii: excluded\n"
            "  routes:\n"
            "    - page_type: person\n"
            "      fields: [emails, phones, former_emails, alt_emails]\n"
            "      to: [excluded]\n",
            encoding="utf-8",
        )

        _clean_env(monkeypatch)
        _freeze_recorded_at(monkeypatch)
        before = (wiki / "uid-robin.md").read_text(encoding="utf-8")

        # Issue athenaeum#2653: the batch transport now offers a literal person
        # match to the classifier as a hint (as the synchronous transport
        # always has) instead of proposing an unconditional tier-1 merge. The
        # classifier here affirms a claim for Robin, so a merge into Robin's
        # page is still proposed and the routing guard is still what refuses it.
        def _hinting_responder(params: dict[str, Any]) -> str:
            user_msg = params["messages"][0]["content"]
            if params["model"] == DEFAULT_CLASSIFY_MODEL and "uid-robin" in user_msg:
                return json.dumps(
                    [{"candidate_uid": "uid-robin", "observations": "Replied about pricing."}]
                )
            return _scripted_responder(params)

        batch_client = _FakeClient(_hinting_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: batch_client)
        _patch_uids(monkeypatch)
        assert (
            run(
                _store_over(root),
                batch_mode=True,
                now=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
            == 0
        )

        # The unrelated person's page is byte-for-byte untouched...
        assert (wiki / "uid-robin.md").read_text(encoding="utf-8") == before
        # ...and the refusal escalated rather than passing silently.
        pending = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        assert "uid-dana" in pending
        assert "received no write" in pending
        # Issue athenaeum#2468 removed the durable compile-route ledger that
        # used to carry this row (nothing outside its own tests read it);
        # the misroute guard above is unaffected and still prevents the
        # write + escalates, but no ledger file is created for it anymore.
        assert not (resolve_cache_dir() / "_compile_route_records.jsonl").exists()

    def test_multi_action_file_create_plus_merge_identical(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # One intake file producing BOTH a tier-3 create (WidgetMulti) and
        # a tier-3 merge (tier-1 match on Acme Corp) through each path.
        contents = ["WidgetMulti gadget built by Acme Corp.\n"]
        root_sync = _seed_root(tmp_path, "sync", contents, with_acme=True)
        root_batch = _seed_root(tmp_path, "batch", contents, with_acme=True)
        _clean_env(monkeypatch)
        _freeze_recorded_at(monkeypatch)
        # Issue athenaeum#1627: see the matching comment in
        # test_wiki_output_identical — the tier-3 merge here stamps
        # `last_audited` from the wall clock too.
        frozen_now = datetime(2026, 1, 1, tzinfo=timezone.utc)

        sync_client = _FakeClient(_scripted_responder)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: sync_client)
        _patch_uids(monkeypatch)
        assert (
            run(
                _store_over(root_sync),
                now=frozen_now,
            )
            == 0
        )

        batch_client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: batch_client)
        _patch_uids(monkeypatch)
        assert (
            run(
                _store_over(root_batch),
                batch_mode=True,
                now=frozen_now,
            )
            == 0
        )

        assert _wiki_snapshot_ignoring_audit_stamps(
            root_batch
        ) == _wiki_snapshot_ignoring_audit_stamps(root_sync)
        # Both actions of the one file went through the Batch API.
        msgs = _all_batch_messages(batch_client)
        assert any("## Entity to create" in m for m in msgs)
        assert any("## Existing page content" in m for m in msgs)

    def test_preamble_only_sibling_create_is_skipped_not_file_aborted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#1171 gate-review must-fix.

        One raw file's tier-2 classify yields TWO new-entity creates.
        WidgetPreambleOnly's tier-3 create response is ENTIRELY planning
        preamble (see ``strip_planning_preamble``); WidgetGood's is a normal
        page. The rejection must be scoped to WidgetPreambleOnly alone: the
        raw file is still fully processed (rc == 0, the file is consumed,
        NOT retried/stuck), and WidgetGood still lands as a wiki page — the
        sync and batch transports must agree on this.
        """

        def responder(params: dict[str, Any]) -> str:
            user_msg = params["messages"][0]["content"]
            if params["model"] == DEFAULT_CLASSIFY_MODEL:
                return json.dumps(
                    [
                        {
                            "name": "WidgetGood",
                            "entity_type": "concept",
                            "tags": [],
                            "access": "internal",
                            "observations": "Facts about WidgetGood.",
                        },
                        {
                            "name": "WidgetPreambleOnly",
                            "entity_type": "concept",
                            "tags": [],
                            "access": "internal",
                            "observations": "Facts about WidgetPreambleOnly.",
                        },
                    ]
                )
            if "## Entity to create" in user_msg:
                name = re.search(r"^Name: (.+)$", user_msg, re.MULTILINE).group(1)
                if name == "WidgetPreambleOnly":
                    return (
                        "Looking at the new observation, I need to think "
                        "about how best to phrase this."
                    )
                return f"# {name}\n\nFacts about {name}.\n\n[^1]: src"
            raise AssertionError(f"unrecognized request: {user_msg[:120]}")

        contents = ["One session mentions both WidgetGood and WidgetPreambleOnly.\n"]
        root_sync = _seed_root(tmp_path, "sync", contents)
        root_batch = _seed_root(tmp_path, "batch", contents)
        _clean_env(monkeypatch)
        _freeze_recorded_at(monkeypatch)

        sync_client = _FakeClient(responder)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: sync_client)
        _patch_uids(monkeypatch)
        rc_sync = run(
            _store_over(root_sync),
        )

        batch_client = _FakeClient(responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: batch_client)
        _patch_uids(monkeypatch)
        rc_batch = run(
            _store_over(root_batch),
            batch_mode=True,
        )

        # Both transports agree: clean run, not a failure.
        assert rc_sync == 0
        assert rc_batch == 0

        for root in (root_sync, root_batch):
            names = " ".join(_wiki_snapshot(root))
            assert "widgetgood" in names
            assert "widgetpreambleonly" not in names
            # The raw file was fully consumed -- NOT preserved for retry
            # (the old, wrong behavior aborted the whole file and left it
            # on disk).
            assert not list((root / "raw" / "sessions").glob("*.md"))

        assert _wiki_snapshot(root_batch) == _wiki_snapshot(root_sync)

    def test_escalate_protocol_through_batch_transport(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An ESCALATE: merge response through the batch transport must land
        # in the tier-4 escalation path exactly like the sync transport.
        def responder(params: dict[str, Any]) -> str:
            user_msg = params["messages"][0]["content"]
            if "## Existing page content" in user_msg:
                return "ESCALATE: principled conflict about Acme facts"
            return _scripted_responder(params)

        contents = ["Acme Corp conflicting update.\n"]
        root_sync = _seed_root(tmp_path, "sync", contents, with_acme=True)
        root_batch = _seed_root(tmp_path, "batch", contents, with_acme=True)
        _clean_env(monkeypatch)

        sync_client = _FakeClient(responder)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: sync_client)
        _patch_uids(monkeypatch)
        assert (
            run(
                _store_over(root_sync),
            )
            == 0
        )

        batch_client = _FakeClient(responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: batch_client)
        _patch_uids(monkeypatch)
        assert (
            run(
                _store_over(root_batch),
                batch_mode=True,
            )
            == 0
        )

        for root in (root_sync, root_batch):
            pending = root / "wiki" / "_pending_questions.md"
            assert pending.exists(), f"no escalation written under {root.name}"
            text = pending.read_text(encoding="utf-8")
            assert "acme corp" in text.lower()
            assert "principled conflict about Acme facts" in text
            # ESCALATE without a merged body leaves the page untouched and
            # consumes the raw file on both transports.
            page = (root / "wiki" / "acme1234-acme-corp.md").read_text(encoding="utf-8")
            assert "Original body line." in page
            assert "Merged note" not in page
            assert not list((root / "raw" / "sessions").glob("*.md"))

    def test_escalate_through_batch_api_merge_ids_stores_writeback_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#2519: the contradiction's durable write-back copy
        (compiled page + conflicting claims) must be stamped on the
        escalation that comes back through the BATCH API's own
        ``st.merge_ids``/``t3_results`` collection loop in
        ``process_batch_run`` -- a distinct call site from
        ``st.sync_merges`` (covered by
        ``test_escalate_protocol_through_batch_transport`` and by
        ``tests/test_contradiction_writeback_2519.py``). A single merge
        action against one page, with the default ``batch_write=True``, is
        exactly the case ``process_batch_run`` routes to ``st.merge_ids``
        (see that function's own triage: ``not batch_write or
        merge_uid_counts.get(...) > 1`` is what sends an action to
        ``st.sync_merges`` instead) -- this fixture deliberately stays in
        that default shape so it cannot silently exercise the other loop.
        """

        def responder(params: dict[str, Any]) -> str:
            user_msg = params["messages"][0]["content"]
            if "## Existing page content" in user_msg:
                return "ESCALATE: principled conflict about Acme facts"
            return _scripted_responder(params)

        contents = ["Acme Corp conflicting update.\n"]
        root_batch = _seed_root(tmp_path, "batch-writeback", contents, with_acme=True)
        _clean_env(monkeypatch)

        batch_client = _FakeClient(responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: batch_client)
        _patch_uids(monkeypatch)
        assert (
            run(
                _store_over(root_batch),
                batch_mode=True,
            )
            == 0
        )

        pending = root_batch / "wiki" / "_pending_questions.md"
        assert pending.exists(), "no escalation written for the batch-API merge"
        text = pending.read_text(encoding="utf-8")
        assert "principled conflict about Acme facts" in text

        # The fix: the durable write-back copy landed in the rendered
        # block, not just the escalation description.
        assert "**Compiled page**: acme1234-acme-corp.md" in text
        assert "**Conflicting claims**:" in text
        assert "Acme Corp conflicting update." in text
        assert "Original body line." in text

        # And it round-trips back through the canonical parser.
        pqs = parse_pending_questions(pending)
        assert len(pqs) == 1
        assert pqs[0].compiled_page == "acme1234-acme-corp.md"
        assert "Acme Corp conflicting update." in pqs[0].conflicting_claims
        assert "Original body line." in pqs[0].conflicting_claims

        # The raw file was still consumed on the normal schedule (AC3,
        # unaffected by this fix) and the page itself is untouched by the
        # ESCALATE (no merge body to apply).
        page = (root_batch / "wiki" / "acme1234-acme-corp.md").read_text(
            encoding="utf-8"
        )
        assert "Original body line." in page
        assert not list((root_batch / "raw" / "sessions").glob("*.md"))


# ---------------------------------------------------------------------------
# Prose-compile scrub (athenaeum#2216) — end-to-end on the batch transport
# ---------------------------------------------------------------------------


def _address_leaking_create_responder(params: dict[str, Any]) -> str:
    """Like ``_scripted_responder``, but the create response leaks a
    third-party address — the fixture for proving ``process_batch_run``'s
    OWN wiring (not just the shared helpers it calls) scrubs it before the
    page lands on disk.
    """
    user_msg = params["messages"][0]["content"]
    if params["model"] == DEFAULT_CLASSIFY_MODEL:
        return json.dumps(
            [
                {
                    "name": "WidgetLeaky",
                    "entity_type": "concept",
                    "tags": [],
                    "access": "internal",
                    "observations": "Facts about WidgetLeaky.",
                }
            ]
        )
    if "## Entity to create" in user_msg:
        return (
            "# WidgetLeaky\n\nFacts about WidgetLeaky. Reach Dana at "
            "dana.quill@example.org for details.\n\n[^1]: src"
        )
    raise AssertionError(f"unrecognized request: {user_msg[:120]}")


class TestBatchResultPathScrub:
    """Issue athenaeum#2216: the scrub fires through ``process_batch_run``'s
    own wiring, not merely when the shared helpers are called directly.
    """

    def test_create_scrubs_third_party_address_from_batch_result(
        self, tmp_path: Path, content_reader
    ) -> None:
        contents = ["Standalone fact about WidgetLeaky gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        index = wiki_index(root / "wiki", reader=content_reader)
        client = _FakeClient(_address_leaking_create_responder, allow_sync=False)

        result = process_batch_run(
            raw_files,
            index,
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
        )
        assert result.created == 1
        pages = _wiki_snapshot(root)
        assert pages, "expected the new WidgetLeaky page to be written"
        for text in pages.values():
            assert "dana.quill@example.org" not in text


# ---------------------------------------------------------------------------
# Budget semantics (athenaeum#220) at batch-assembly time
# ---------------------------------------------------------------------------


class TestBatchSelfResolvingGuard:
    """Issue athenaeum#300 follow-up (athenaeum#304): the deterministic self-resolving-claim
    guard must fire on the batch transport too, not just the sync path —
    an opus-model Quine review of the initial athenaeum#304 PR found batch mode
    bypassed the guard entirely, the same bypass-class athenaeum#296 needed a
    post-filter to close.
    """

    def test_self_resolving_claim_flagged_before_batch_submission(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contents = ["WidgetFoo is primary. Human-confirmed (Tristan, 2026-07-02).\n"]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        run(
            _store_over(root),
            batch_mode=True,
        )

        tier2_prompts = [
            req["params"]["messages"][0]["content"]
            for batch in client.batches.submitted
            for req in batch
            if "Human-confirmed" in req["params"]["messages"][0]["content"]
        ]
        assert tier2_prompts, "expected the claim to reach a submitted tier2 request"
        assert "UNVERIFIED SELF-CLAIM" in tier2_prompts[0]
        assert tier2_prompts[0].index("UNVERIFIED SELF-CLAIM") < tier2_prompts[0].index(
            "Human-confirmed"
        )


class TestBatchBudget:
    def test_assembly_truncates_and_defers_via_manifest(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        contents = [f"Standalone fact about Widget{i} gadget.\n" for i in range(3)]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)
        caplog.set_level(logging.INFO, logger="athenaeum")

        rc = run(
            _store_over(root),
            max_api_calls=1,
            batch_mode=True,
        )
        assert rc == 0

        # File 0 admitted at assembly (1 tier-2 call); like the sync loop, an
        # admitted file completes its tier-3 work even past the cap. Files
        # 1-2 deferred at assembly — never submitted.
        assert [len(reqs) for reqs in client.batches.submitted] == [1, 1]
        manifest = root / "wiki" / "_deferred_work.md"
        assert manifest.exists()
        text = manifest.read_text(encoding="utf-8")
        assert "deferred_count: 2" in text
        assert "20240411T120000Z-aabbccd1.md" in text
        assert "20240412T120000Z-aabbccd2.md" in text
        assert "20240410T120000Z-aabbccd0.md" not in text
        # Deferred raw files stay on disk; the processed one is consumed.
        remaining = sorted(p.name for p in (root / "raw" / "sessions").glob("*.md"))
        assert remaining == [
            "20240411T120000Z-aabbccd1.md",
            "20240412T120000Z-aabbccd2.md",
        ]
        messages = [r.getMessage() for r in caplog.records]
        assert any("Done (DEGRADED — budget exhausted)" in m for m in messages)

    def test_zero_budget_defers_everything_without_submitting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contents = ["Standalone fact about WidgetSolo gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)

        rc = run(
            _store_over(root),
            max_api_calls=0,
            batch_mode=True,
        )
        # Issue athenaeum#1135: a zero-budget run that submits and processes
        # nothing is EXACTLY the zero-progress DEGRADED REFUSAL (early-stop
        # reason + zero files committed) -- exits EXIT_LIBRARIAN_REFUSAL (3),
        # not the pre-athenaeum#1135 0.
        assert rc == EXIT_LIBRARIAN_REFUSAL
        assert client.batches.submitted == []
        manifest = root / "wiki" / "_deferred_work.md"
        assert manifest.exists()
        assert "deferred_count: 1" in manifest.read_text(encoding="utf-8")
        assert list((root / "raw" / "sessions").glob("*.md"))


# ---------------------------------------------------------------------------
# Budget re-check at phase-2 assembly + finalize sync merges (QA blocker 1)
# ---------------------------------------------------------------------------


class TestPhase2BudgetGate:
    def _run(self, root: Path, cap: int) -> int:
        return run(
            _store_over(root),
            max_api_calls=cap,
            batch_mode=True,
        )

    def test_phase2_assembly_recheck_defers_over_cap_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 3 files fit phase 1 (3 tier-2 calls <= cap 4) but their tier-3
        # creates would push to 6. The phase-2 re-check must defer files
        # once the cap is hit instead of bumping past it unbounded.
        contents = [f"Standalone fact about Widget{i} gadget.\n" for i in range(3)]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        assert self._run(root, cap=4) == 0
        # Phase 1: 3 tier-2 requests (calls 1-3). Phase 2: file 0's create
        # lands at call 4; files 1-2 are over-cap at assembly → deferred.
        assert [len(reqs) for reqs in client.batches.submitted] == [3, 1]
        names = " ".join(_wiki_snapshot(root))
        assert "widget0" in names
        assert "widget1" not in names and "widget2" not in names
        text = (root / "wiki" / "_deferred_work.md").read_text(encoding="utf-8")
        assert "deferred_count: 2" in text
        assert "aabbccd1" in text and "aabbccd2" in text
        remaining = sorted(p.name for p in (root / "raw" / "sessions").glob("*.md"))
        assert remaining == [
            "20240411T120000Z-aabbccd1.md",
            "20240412T120000Z-aabbccd2.md",
        ]

    def test_phase2_overshoot_bounded_to_one_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Cap exactly consumed by phase 1: the first phase-2 file still
        # proceeds (sync-path one-file overshoot semantics — an admitted
        # file completes), everything after it defers.
        contents = [f"Standalone fact about Widget{i} gadget.\n" for i in range(3)]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        assert self._run(root, cap=3) == 0
        # api_calls ends at 4 = cap + exactly one file's tier-3 spend.
        assert [len(reqs) for reqs in client.batches.submitted] == [3, 1]
        names = " ".join(_wiki_snapshot(root))
        assert "widget0" in names
        assert "widget1" not in names and "widget2" not in names
        text = (root / "wiki" / "_deferred_work.md").read_text(encoding="utf-8")
        assert "deferred_count: 2" in text

    def test_finalize_sync_merges_gated_by_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Two files merging into the SAME page go down the synchronous
        # serialized path at finalize; each is a live API call, so the cap
        # must gate them per file too.
        contents = ["Acme Corp update one.\n", "Acme Corp update two.\n"]
        root = _seed_root(tmp_path, "k", contents, with_acme=True)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder)  # sync allowed for merges
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        # Phase 1 uses 2 calls; the first sync merge lands at call 3 (cap),
        # so the second file must defer instead of running a 4th call.
        assert self._run(root, cap=3) == 0
        merge_calls = [
            c
            for c in client.sync_calls
            if "## Existing page content" in c["messages"][0]["content"]
        ]
        assert len(merge_calls) == 1
        page = (root / "wiki" / "acme1234-acme-corp.md").read_text(encoding="utf-8")
        assert "Merged note from sessions/20240410T120000Z-aabbccd0.md" in page
        assert "20240411T120000Z-aabbccd1.md" not in page
        text = (root / "wiki" / "_deferred_work.md").read_text(encoding="utf-8")
        assert "deferred_count: 1" in text
        assert "aabbccd1" in text
        remaining = [p.name for p in (root / "raw" / "sessions").glob("*.md")]
        assert remaining == ["20240411T120000Z-aabbccd1.md"]


# ---------------------------------------------------------------------------
# Spend ceiling enforced at batch phase boundaries (issue athenaeum#483)
# ---------------------------------------------------------------------------


class TestBatchSpendCeiling:
    """The athenaeum#378 spend ceiling must halt a batch-mode run at a phase boundary.

    Before athenaeum#483 ``spend.ceiling_tripped`` was called only from the synchronous
    per-file loop, so a ``--batch-mode`` run — the exact path athenaeum#470's ``drain``
    forces — ran both tier batches to completion with ZERO dollar check.
    """

    def test_ceiling_blocks_tier3_submit_after_tier2_spend(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # A tiny per-run USD ceiling is NOT breached before tier-2 (no spend
        # yet), so tier-2 submits; the tier-2 batch's own cost then breaches
        # it, so the next phase (tier-3) must NOT submit and every file with a
        # pending create/merge defers instead of being half-written.
        contents = [f"Standalone fact about Widget{i} gadget.\n" for i in range(2)]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        monkeypatch.setenv("ATHENAEUM_SPEND_MAX_USD_PER_RUN", "0.000001")
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)
        caplog.set_level(logging.ERROR, logger="athenaeum")

        rc = run(
            _store_over(root),
            max_api_calls=100,
            batch_mode=True,
        )
        # Issue athenaeum#1135: zero files committed + an early-stop reason ==
        # the zero-progress DEGRADED REFUSAL, regardless of whether the trip
        # happened in the synchronous entity loop or (as here) batch.py's
        # own tier-2/tier-3 spend-ceiling checks.
        assert rc == EXIT_LIBRARIAN_REFUSAL
        # Exactly ONE batch submitted (tier-2 classify); tier-3 was gated.
        assert len(client.batches.submitted) == 1
        # No entity page created — every tier-3 create was deferred, not written
        # (the only wiki/ file is the athenaeum#220 deferred-work manifest).
        assert "widget" not in " ".join(_wiki_snapshot(root)).lower()
        # Both files deferred; their raws stay on disk for the next run.
        text = (root / "wiki" / "_deferred_work.md").read_text(encoding="utf-8")
        assert "deferred_count: 2" in text
        remaining = sorted(p.name for p in (root / "raw" / "sessions").glob("*.md"))
        assert remaining == [
            "20240410T120000Z-aabbccd0.md",
            "20240411T120000Z-aabbccd1.md",
        ]
        assert any(
            "Spend ceiling reached" in r.getMessage() and "tier-3" in r.getMessage()
            for r in caplog.records
        )

    def test_ceiling_before_tier2_submits_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Spend already over the ceiling BEFORE tier-2 (e.g. the synchronous
        # auto-memory merge phase, which runs first, already breached it):
        # not even the tier-2 batch may be submitted. Forcing ``ceiling_tripped``
        # to read breached at the first boundary keeps this independent of the
        # exact token pricing exercised by the tier-3 test above.
        contents = ["Standalone fact about WidgetSolo gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)
        monkeypatch.setattr(
            "athenaeum.spend.ceiling_tripped",
            lambda *a, **k: "per-run API dollar ceiling reached (forced)",
        )

        rc = run(
            _store_over(root),
            max_api_calls=100,
            batch_mode=True,
        )
        # Issue athenaeum#1135: same zero-progress DEGRADED REFUSAL as above.
        assert rc == EXIT_LIBRARIAN_REFUSAL
        # Ceiling already breached → NO batch submitted at all.
        assert client.batches.submitted == []
        assert "widget" not in " ".join(_wiki_snapshot(root)).lower()
        text = (root / "wiki" / "_deferred_work.md").read_text(encoding="utf-8")
        assert "deferred_count: 1" in text
        assert list((root / "raw" / "sessions").glob("*.md"))


# ---------------------------------------------------------------------------
# Non-transient batch errors → BatchExecutionError → per-file failure path
# (QA blocker 2)
# ---------------------------------------------------------------------------


class TestNonTransientBatchErrors:
    def test_execute_batch_wraps_non_transient_submit_error(self) -> None:
        client = _FakeClient(
            lambda params: "ok",
            allow_sync=False,
            create_error=RuntimeError("400 invalid_request: bad params"),
        )
        with pytest.raises(BatchExecutionError):
            execute_batch(
                client, _one_request(), description="test", sleep=lambda s: None
            )

    def test_whole_batch_400_maps_to_per_file_failure_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # batches.create raising a 400-style (non-transient) error must not
        # crash the run with a traceback: every admitted file lands in the
        # failure accounting, the summary renders, and the run exits 1.
        contents = [
            "Standalone fact about WidgetZero gadget.\n",
            "Standalone fact about WidgetOne gadget.\n",
        ]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(
            _scripted_responder,
            allow_sync=False,
            create_error=RuntimeError("400 invalid_request: bad params"),
        )
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        caplog.set_level(logging.INFO, logger="athenaeum")

        rc = run(
            _store_over(root),
            batch_mode=True,
        )
        assert rc == 1
        # Raw files stay on disk for next-run pickup; nothing was written.
        remaining = sorted(p.name for p in (root / "raw" / "sessions").glob("*.md"))
        assert remaining == [
            "20240410T120000Z-aabbccd0.md",
            "20240411T120000Z-aabbccd1.md",
        ]
        assert _wiki_snapshot(root) == {}
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "Failed files (will retry next run)" in m
            and "aabbccd0" in m
            and "aabbccd1" in m
            for m in messages
        )
        assert any(m.startswith("Done: 0 created") for m in messages)


# ---------------------------------------------------------------------------
# Per-result failure handling → existing per-file failure path
# ---------------------------------------------------------------------------


class TestBatchFailures:
    def test_errored_tier2_result_marks_file_failed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        contents = [
            "Standalone fact about WidgetZero gadget.\n",
            "BROKENMARKER fact about WidgetOne gadget.\n",
            "Standalone fact about WidgetTwo gadget.\n",
        ]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(
            _scripted_responder, allow_sync=False, fail_marker="BROKENMARKER"
        )
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)
        caplog.set_level(logging.INFO, logger="athenaeum")

        rc = run(
            _store_over(root),
            batch_mode=True,
        )
        # Failure accounting matches the sync path: failed files → exit 1.
        assert rc == 1

        # The failed file stays on disk for next-run pickup; others consumed.
        remaining = [p.name for p in (root / "raw" / "sessions").glob("*.md")]
        assert remaining == ["20240411T120000Z-aabbccd1.md"]
        names = " ".join(_wiki_snapshot(root))
        assert "widgetzero" in names
        assert "widgettwo" in names
        assert "widgetone" not in names
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "Failed files (will retry next run)" in m
            and "20240411T120000Z-aabbccd1.md" in m
            for m in messages
        )

    def test_errored_tier3_result_fails_file_without_partial_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The responder plants FAILCREATE in WidgetBad's tier-2 observations,
        # so only its tier-3 create request carries the failure marker.
        contents = [
            "Standalone fact about WidgetGood gadget.\n",
            "Standalone fact about WidgetBad gadget.\n",
        ]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(
            _scripted_responder, allow_sync=False, fail_marker="FAILCREATE"
        )
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        rc = run(
            _store_over(root),
            batch_mode=True,
        )
        assert rc == 1
        names = " ".join(_wiki_snapshot(root))
        assert "widgetgood" in names
        assert "widgetbad" not in names
        remaining = [p.name for p in (root / "raw" / "sessions").glob("*.md")]
        assert remaining == ["20240411T120000Z-aabbccd1.md"]


# ---------------------------------------------------------------------------
# Same-page merge grouping: serialized synchronous fallback
# ---------------------------------------------------------------------------


class TestSamePageMerges:
    def test_same_target_merges_stay_synchronous_and_serialized(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contents = [
            "Acme Corp update one.\n",
            "Acme Corp update two.\n",
        ]
        root = _seed_root(tmp_path, "k", contents, with_acme=True)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder)  # sync allowed for merges
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        rc = run(
            _store_over(root),
            batch_mode=True,
        )
        assert rc == 0

        # No merge prompt went through the Batch API.
        assert not any(
            "## Existing page content" in m for m in _all_batch_messages(client)
        )
        # Both merges ran synchronously.
        merge_calls = [
            c
            for c in client.sync_calls
            if "## Existing page content" in c["messages"][0]["content"]
        ]
        assert len(merge_calls) == 2
        # Serialized: the second merge saw the first merge's output.
        page = (root / "wiki" / "acme1234-acme-corp.md").read_text(encoding="utf-8")
        ref0 = "Merged note from sessions/20240410T120000Z-aabbccd0.md"
        ref1 = "Merged note from sessions/20240411T120000Z-aabbccd1.md"
        assert ref0 in page and ref1 in page
        assert page.index(ref0) < page.index(ref1)

    def test_same_target_merges_tag_same_page_multi_merge_surface(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Issue athenaeum#1289: a page targeted by more than one merge this
        run (the scenario above) is the declared SURFACE_SAME_PAGE_MULTI_MERGE
        surface -- driven directly through process_batch_run (default
        batch_write=True) so the real TokenUsage accumulator can be
        inspected."""
        from athenaeum.models import SURFACE_SAME_PAGE_MULTI_MERGE

        contents = [
            "Acme Corp update one.\n",
            "Acme Corp update two.\n",
        ]
        root = _seed_root(tmp_path, "k", contents, with_acme=True)
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        index = wiki_index(root / "wiki", reader=content_reader)
        client = _FakeClient(_scripted_responder)  # sync allowed for merges

        usage = TokenUsage()
        result = process_batch_run(
            raw_files,
            index,
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
        )
        assert result.updated == 2  # both merges landed on the same page

        assert usage.per_surface[SURFACE_SAME_PAGE_MULTI_MERGE]["input_tokens"] == 200
        # Conservation: everything else this run spent (tier-2 classify, both
        # files, catching nothing) is either zero (Acme Corp matches at tier
        # 1, no LLM call) or lands in the caller-visible total either way.
        assert usage.input_tokens >= 200

    def test_batch_write_false_does_not_tag_same_page_multi_merge_surface(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Issue athenaeum#1289: when the write knob is not batched AT ALL
        this run (``batch_write=False``), EVERY merge routes through
        ``sync_merges`` -- not just same-page groups -- so tagging them all
        as the same-page surface would overcount it. A single, NON-grouped
        merge in this mode must stay unattributed."""
        contents = ["Acme Corp update one.\n"]
        root = _seed_root(tmp_path, "k", contents, with_acme=True)
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        index = wiki_index(root / "wiki", reader=content_reader)
        client = _FakeClient(_scripted_responder)  # sync allowed for merges

        usage = TokenUsage()
        result = process_batch_run(
            raw_files,
            index,
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            batch_write=False,
        )
        assert result.updated == 1
        assert usage.per_surface == {}
        # 100 tier-2 classify (batched, untagged either way) + 100 the
        # sync merge itself spent -- untagged because batch_write=False.
        assert usage.per_knob["write"]["input_tokens"] == 100
        assert usage.input_tokens == 200


# ---------------------------------------------------------------------------
# Documented dedup divergence: tier 0/1 runs up front for the whole window
# ---------------------------------------------------------------------------


class TestBatchDedupDivergence:
    def test_same_new_entity_in_two_files_creates_duplicate_pages(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Documented divergence from the sync loop (batch.py module
        # docstring): tier 0/1 runs for the whole intake window BEFORE any
        # creation, so an entity created from file A this run is not
        # tier-1-matchable by file B — batch mode creates duplicate pages
        # with distinct uids where the sync loop would merge. Pinned here
        # so a future change to this contract is deliberate.
        contents = [
            "Standalone fact about WidgetTwin gadget.\n",
            "More notes about WidgetTwin gadget.\n",
        ]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        rc = run(
            _store_over(root),
            batch_mode=True,
        )
        assert rc == 0
        twin_pages = sorted(n for n in _wiki_snapshot(root) if "widgettwin" in n)
        assert twin_pages == [
            "uid00001-widgettwin.md",
            "uid00002-widgettwin.md",
        ]


# ---------------------------------------------------------------------------
# Mid-assembly failure: drop the file's already-appended requests
# ---------------------------------------------------------------------------


class TestMidAssemblyFailure:
    def test_failed_file_requests_dropped_before_submit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # File 1 assembles its tier-3 create, then blows up assembling its
        # merge. Its already-appended create request must be dropped before
        # submit — the file can never be written, so submitting its
        # requests would be pure wasted spend.
        contents = [
            "Standalone fact about WidgetFine gadget.\n",
            "WidgetOops gadget built by Acme Corp.\n",
        ]
        root = _seed_root(tmp_path, "k", contents, with_acme=True)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        import athenaeum.batch as batch_mod

        real_merge_params = batch_mod.tier3_merge_params

        def boom(action: Any, existing_body: str, source_ref: str, **kw: Any) -> Any:
            if "aabbccd1" in source_ref:
                raise RuntimeError("merge params exploded")
            return real_merge_params(action, existing_body, source_ref, **kw)

        monkeypatch.setattr(batch_mod, "tier3_merge_params", boom)

        rc = run(
            _store_over(root),
            batch_mode=True,
        )
        assert rc == 1
        # Tier-3 batch carries only WidgetFine's create; WidgetOops's
        # appended-then-dropped create never reached the API.
        t3_msgs = [
            req["params"]["messages"][0]["content"]
            for req in client.batches.submitted[1]
        ]
        assert len(t3_msgs) == 1
        assert "WidgetFine" in t3_msgs[0]
        names = " ".join(_wiki_snapshot(root))
        assert "widgetfine" in names
        assert "widgetoops" not in names
        remaining = [p.name for p in (root / "raw" / "sessions").glob("*.md")]
        assert remaining == ["20240411T120000Z-aabbccd1.md"]


class TestSectionScopedMergeBothTransports:
    """Issue athenaeum#1181, priority #2: ``batch.py`` calls
    ``tier3_merge_params`` DIRECTLY to build a batched patch-mode request —
    it never goes through ``tier3_merge``. A change made only in the
    synchronous path silently would not apply to batch mode; that exact
    divergence was a real defect in a sibling issue that landed the same
    day as this one. Proves the batch-assembled request is section-scoped
    identically to the synchronous transport, AND that batch assembly now
    records ``merge_echoed_chars`` (issue athenaeum#1184) — it never called
    ``record_merge_echo`` for its own patch-mode request before this issue.
    """

    def test_batch_assembled_merge_is_section_scoped_and_echo_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = _seed_root(
            tmp_path,
            "bt1",
            ["Acme Corp support line moved to a toll-free number.\n"],
            with_acme=True,
        )
        # Overwrite the seeded single-heading Acme page with a realistic
        # multi-section one -- nothing to scope by otherwise.
        (root / "wiki" / "acme1234-acme-corp.md").write_text(
            textwrap.dedent(
                """\
                ---
                uid: acme1234
                type: company
                name: Acme Corp
                access: internal
                created: '2024-01-01'
                updated: '2024-01-01'
                ---

                # Acme Corp

                ## Engineering

                - Uses Kubernetes for deployment.[^1]
                - Ships weekly.[^1]

                ## Contacts

                - Reach support at help@acme.example.[^1]
                - Front desk: 555-0100.[^1]
                """
            ),
            encoding="utf-8",
        )
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder)  # sync allowed; merge batches here
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        import athenaeum.batch as batch_mod

        real_merge_params = batch_mod.tier3_merge_params
        captured: list[dict[str, Any]] = []

        def spy(action: Any, existing_body: str, source_ref: str, **kw: Any) -> Any:
            params = real_merge_params(action, existing_body, source_ref, **kw)
            captured.append({"kwargs": kw, "params": params})
            return params

        monkeypatch.setattr(batch_mod, "tier3_merge_params", spy)

        rc = run(
            _store_over(root),
            batch_mode=True,
        )
        assert rc == 0
        assert len(captured) == 1, "expected exactly one batched merge request"

        sent = captured[0]["params"]["messages"][0]["content"]
        # Section-scoped: Contacts' own content is present, Engineering's
        # is not -- the SAME scoping tier3_merge_params gives the
        # synchronous transport also reaches batch assembly.
        assert "Front desk: 555-0100" in sent
        assert "Uses Kubernetes" not in sent

        # Issue athenaeum#1184: batch assembly must now thread usage through
        # and record the echo, matching the synchronous transport.
        usage_obj = captured[0]["kwargs"].get("usage")
        assert usage_obj is not None
        assert usage_obj.merge_calls >= 1
        assert usage_obj.merge_echoed_chars > 0


# ---------------------------------------------------------------------------
# Usage accounting + 50% batch discount
# ---------------------------------------------------------------------------


class TestBatchUsageAccounting:
    def test_add_batch_tokens_folds_counters_without_api_call(self) -> None:
        usage = TokenUsage()
        usage.add_batch_tokens(1000, 500, 200, 300)
        assert usage.input_tokens == 1000
        assert usage.output_tokens == 500
        assert usage.cache_creation_input_tokens == 200
        assert usage.cache_read_input_tokens == 300
        assert usage.api_calls == 0
        assert usage.batch_input_tokens == 1000
        assert usage.batch_output_tokens == 500

    def test_batch_tokens_bill_at_half_the_sync_rate(self) -> None:
        sync_usage = TokenUsage()
        sync_usage.add_tokens(1000, 500, 200, 300)
        batch_usage = TokenUsage()
        batch_usage.add_batch_tokens(1000, 500, 200, 300)
        assert batch_usage.estimated_cost_usd == pytest.approx(
            sync_usage.estimated_cost_usd * 0.5
        )

    def test_mixed_sync_and_batch_costs_compose(self) -> None:
        mixed = TokenUsage()
        mixed.add(1000, 500)  # sync call
        mixed.add_batch_tokens(1000, 500)  # batch result
        sync_only = TokenUsage()
        sync_only.add(1000, 500)
        assert mixed.estimated_cost_usd == pytest.approx(
            sync_only.estimated_cost_usd * 1.5
        )
        assert mixed.api_calls == 1
        assert mixed.total_tokens == 3000

    def test_execute_batch_records_usage_per_succeeded_result(self) -> None:
        client = _FakeClient(lambda params: "ok", allow_sync=False)
        usage = TokenUsage()
        out = execute_batch(
            client,
            [
                BatchRequest(
                    custom_id="a",
                    params={
                        "model": "m",
                        "max_tokens": 16,
                        "messages": [{"role": "user", "content": "x"}],
                    },
                )
            ],
            description="test",
            usage=usage,
            sleep=lambda s: None,
        )
        assert out.results["a"].content[0].text == "ok"
        assert usage.input_tokens == 100
        assert usage.output_tokens == 50
        assert usage.batch_input_tokens == 100
        assert usage.batch_output_tokens == 50
        # Attempts are counted at assembly time by the caller, not here.
        assert usage.api_calls == 0

    def test_execute_batch_threads_knob_to_every_result(self) -> None:
        """athenaeum#781: execute_batch's ``knob=`` kwarg tags the WHOLE batch (every
        request in one submit shares the same knob -- tier2_classify and
        tier3_derive_actions batches are each submitted in their own
        execute_batch call, see process_batch_run)."""
        client = _FakeClient(lambda params: "ok", allow_sync=False)
        usage = TokenUsage()
        execute_batch(
            client,
            [
                BatchRequest(
                    custom_id="a",
                    params={
                        "model": "m",
                        "max_tokens": 16,
                        "messages": [{"role": "user", "content": "x"}],
                    },
                )
            ],
            description="test",
            usage=usage,
            knob="classify",
            sleep=lambda s: None,
        )
        assert usage.per_knob["classify"]["input_tokens"] == 100
        assert usage.per_knob["classify"]["batch_input_tokens"] == 100


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------


def _one_request() -> list[BatchRequest]:
    return [
        BatchRequest(
            custom_id="a",
            params={
                "model": "m",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "x"}],
            },
        )
    ]


class TestBatchPolling:
    def test_polls_until_ended_with_module_interval(self) -> None:
        client = _FakeClient(lambda params: "ok", allow_sync=False, polls_until_end=3)
        sleeps: list[float] = []
        out = execute_batch(
            client, _one_request(), description="test", sleep=sleeps.append
        )
        assert sleeps == [BATCH_POLL_INTERVAL_SECONDS] * 3
        assert out.results["a"].content[0].text == "ok"
        # athenaeum#1144: a batch that ENDED is not in flight, and the outcome
        # carries the batch id either way.
        assert out.in_flight is False
        assert out.batch_id == "msgbatch_1"

    def test_timeout_cancels_and_raises(self) -> None:
        client = _FakeClient(lambda params: "ok", allow_sync=False, never_end=True)
        with pytest.raises(BatchExecutionError):
            execute_batch(
                client,
                _one_request(),
                description="test",
                sleep=lambda s: None,
                timeout=BATCH_POLL_INTERVAL_SECONDS * 2.5,
            )
        assert client.batches.cancelled == ["msgbatch_1"]

    def test_empty_request_list_submits_nothing(self) -> None:
        client = _FakeClient(lambda params: "ok", allow_sync=False)
        empty = execute_batch(client, [], description="test")
        assert empty.results == {}
        assert empty.in_flight is False
        assert empty.batch_id == ""
        assert client.batches.submitted == []


# ---------------------------------------------------------------------------
# Dry-run guard
# ---------------------------------------------------------------------------


class TestBatchDryRun:
    def test_dry_run_makes_no_batch_calls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contents = ["Standalone fact about WidgetDry gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)

        rc = run(
            _store_over(root),
            dry_run=True,
            batch_mode=True,
        )
        assert rc == 0
        assert client.batches.submitted == []
        assert client.sync_calls == []


# ---------------------------------------------------------------------------
# Issue athenaeum#476 — a Tier-2 batch result truncated at max_tokens is retried
# SYNCHRONOUSLY with a larger budget at finalize (closing athenaeum#472's sync-only
# gap), so an entity-dense file recovers instead of silently degrading.
# ---------------------------------------------------------------------------


class TestBatchTruncationRetry:
    def test_truncated_batch_result_retried_with_larger_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The raw content carries TRUNCATEME → the fake batch returns the tier2
        # classification TRUNCATED (stop_reason=max_tokens). The finalize path
        # must retry that one file synchronously with a bigger budget, which
        # the scripted responder answers cleanly with the WidgetTrunc entity.
        contents = ["Standalone fact about WidgetTrunc gadget. TRUNCATEME\n"]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        # sync allowed: the truncation retry is a live messages.create call.
        client = _FakeClient(_scripted_responder, truncate_marker="TRUNCATEME")
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        rc = run(
            _store_over(root),
            batch_mode=True,
        )
        assert rc == 0
        # Tier-2 went through the Batch API (first, truncated, attempt).
        assert client.batches.submitted
        # A synchronous classify retry fired with a LARGER budget than the
        # batch attempt used — the athenaeum#476 fix, on the batch path.
        batch_t2_budget = client.batches.submitted[0][0]["params"]["max_tokens"]
        classify_retries = [
            c
            for c in client.sync_calls
            if c["model"] == DEFAULT_CLASSIFY_MODEL
            and c["max_tokens"] > batch_t2_budget
        ]
        assert classify_retries, "expected a bigger-budget classify retry"
        # And the file RECOVERED: the WidgetTrunc page was written, not dropped.
        pages = list((root / "wiki").glob("*.md"))
        assert any("WidgetTrunc" in p.read_text(encoding="utf-8") for p in pages)


# ---------------------------------------------------------------------------
# Issue athenaeum#1144 — the run deadline threaded into the batch poll: a BOUNDED
# WAIT that spills to a handle instead of cancelling.
#
# The failure this closes: ``execute_batch`` polled against the module's 24h
# ``BATCH_POLL_TIMEOUT_SECONDS`` inside a bounded nightly window, and on
# timeout it CANCELLED the batch -- destroying work that is already paid for
# server-side. With a deadline the poll stops at the earlier of batch-end or
# the remaining run budget; if the deadline wins, the batch is left running,
# an athenaeum#1143 handle is recorded over its raw files, and those refs come back
# as ``in_flight`` -- neither ``failed`` (which would re-bill them) nor
# ``deferred`` (which would claim nothing was submitted).
#
# AC6: every test here drives the poll through the injectable ``sleep``. None
# waits on real time.
# ---------------------------------------------------------------------------


class TestBatchDeadlineSpill:
    def test_deadline_spill_leaves_batch_running_and_reports_in_flight(self) -> None:
        """AC2 + AC3: the poll stops at the deadline; no cancel, no raise."""
        client = _FakeClient(_scripted_responder, allow_sync=False, never_end=True)
        sleeps: list[float] = []

        out = execute_batch(
            client,
            _one_request(),
            description="test",
            sleep=sleeps.append,
            # Budget of ~70s against a 30s poll cadence: waited walks
            # 0 -> 30 -> 60 -> 90 and spills on the 90 pass. Driven entirely
            # by the injected sleep -- no real time passes.
            deadline=time.monotonic() + 70.0,
        )

        assert out.in_flight is True
        assert out.batch_id == "msgbatch_1"
        assert out.results == {}
        # AC3, the whole point: the batch is committed server-side and is the
        # artifact the handle exists to preserve.
        assert client.batches.cancelled == []
        assert sleeps == [BATCH_POLL_INTERVAL_SECONDS] * 3

    def test_already_expired_deadline_spills_without_polling(self) -> None:
        """A deadline already in the past spills on the first pass."""
        client = _FakeClient(_scripted_responder, allow_sync=False, never_end=True)
        sleeps: list[float] = []

        out = execute_batch(
            client,
            _one_request(),
            description="test",
            sleep=sleeps.append,
            deadline=time.monotonic() - 5.0,
        )

        assert out.in_flight is True
        assert sleeps == []
        assert client.batches.cancelled == []

    def test_batch_ending_inside_the_window_is_collected_unchanged(self) -> None:
        """AC2: a batch that ends in time continues synchronously, as today."""
        client = _FakeClient(lambda params: "ok", allow_sync=False, polls_until_end=3)
        sleeps: list[float] = []

        out = execute_batch(
            client,
            _one_request(),
            description="test",
            sleep=sleeps.append,
            deadline=time.monotonic() + 10_000.0,
        )

        assert out.in_flight is False
        assert out.results["a"].content[0].text == "ok"
        assert sleeps == [BATCH_POLL_INTERVAL_SECONDS] * 3

    def test_no_deadline_preserves_the_timeout_cancel_path(self) -> None:
        """AC2: ``timeout`` semantics are untouched when no deadline is given.

        The complement of the spill: with no deadline, a batch that never ends
        still hits the module timeout, is cancelled best-effort, and raises --
        exactly the pre-athenaeum#1144 behaviour.
        """
        client = _FakeClient(lambda params: "ok", allow_sync=False, never_end=True)

        with pytest.raises(BatchExecutionError):
            execute_batch(
                client,
                _one_request(),
                description="test",
                sleep=lambda s: None,
                timeout=BATCH_POLL_INTERVAL_SECONDS * 2.5,
                deadline=None,
            )

        assert client.batches.cancelled == ["msgbatch_1"]

    def test_deadline_beats_a_later_timeout(self) -> None:
        """Both bounds armed: the EARLIER one wins, and it is the deadline."""
        client = _FakeClient(lambda params: "ok", allow_sync=False, never_end=True)

        out = execute_batch(
            client,
            _one_request(),
            description="test",
            sleep=lambda s: None,
            timeout=10_000.0,
            deadline=time.monotonic() + 40.0,
        )

        assert out.in_flight is True
        assert client.batches.cancelled == []


class TestBatchAssemblyLimits:
    """AC7: a batch past the documented API limits is refused locally."""

    def test_request_count_over_the_limit_is_refused_before_submit(self) -> None:
        client = _FakeClient(lambda params: "ok", allow_sync=False)
        requests = [
            BatchRequest(
                custom_id=f"c{i}",
                params={
                    "model": "m",
                    "max_tokens": 1,
                    "messages": [{"role": "user", "content": "x"}],
                },
            )
            for i in range(BATCH_MAX_REQUESTS + 1)
        ]

        with pytest.raises(BatchExecutionError) as exc:
            execute_batch(client, requests, description="huge", sleep=lambda s: None)

        assert str(BATCH_MAX_REQUESTS) in str(exc.value)
        # Refused at ASSEMBLY: nothing reached the API, so there is no 400 to
        # interpret and no server-side cost.
        assert client.batches.submitted == []

    def test_payload_bytes_over_the_limit_are_refused_before_submit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Shrink the byte cap rather than building a 256 MB payload in a unit
        # test -- the predicate under test is the comparison, not the constant.
        monkeypatch.setattr("athenaeum.batch_transport.BATCH_MAX_PAYLOAD_BYTES", 512)
        client = _FakeClient(lambda params: "ok", allow_sync=False)
        requests = [
            BatchRequest(
                custom_id="big",
                params={
                    "model": "m",
                    "max_tokens": 1,
                    "messages": [{"role": "user", "content": "x" * 2048}],
                },
            )
        ]

        with pytest.raises(BatchExecutionError) as exc:
            execute_batch(client, requests, description="fat", sleep=lambda s: None)

        assert "exceeding the Batch API limit" in str(exc.value)
        assert client.batches.submitted == []

    def test_a_batch_inside_the_limits_submits_normally(self) -> None:
        client = _FakeClient(lambda params: "ok", allow_sync=False)
        out = execute_batch(client, _one_request(), description="fine", sleep=lambda s: None)
        assert out.in_flight is False
        assert len(client.batches.submitted) == 1


class TestProcessBatchRunDeadlineSpill:
    """AC4 + AC5: the spill persists a handle and books in-flight refs."""

    def test_tier2_spill_records_a_classify_handle_and_keeps_raw_on_disk(
        self, tmp_path: Path, content_reader
    ) -> None:
        contents = ["Standalone fact about WidgetSpill gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        index = wiki_index(root / "wiki", reader=content_reader)
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        client = _FakeClient(_scripted_responder, allow_sync=False, never_end=True)

        result = process_batch_run(
            raw_files,
            index,
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            deadline=time.monotonic() - 1.0,
            cache_dir=cache_dir,
        )

        ref = raw_files[0].ref
        # AC5: in-flight is its OWN bucket. Not failed (that would re-bill the
        # same classify call next run), not deferred (that would claim nothing
        # was submitted).
        assert result.in_flight_refs == [ref]
        assert result.failed_refs == []
        assert result.deferred_refs == []
        assert result.created == 0
        assert result.in_flight_batch_ids == ["msgbatch_1"]

        # AC4: the athenaeum#1143 handle is on disk with the batch id, the knob, and
        # the ref map -- everything a later run needs to collect it.
        handles = batch_state.load(cache_dir)
        assert list(handles) == ["msgbatch_1"]
        handle = handles["msgbatch_1"]
        assert handle.knob == "classify"
        assert [rec.ref for rec in handle.refs.values()] == [ref]

        # Nothing was written and the raw file is untouched -- it is what the
        # later collect applies the result TO.
        assert raw_files[0].path.exists()
        assert not list((root / "wiki").glob("*widget*"))
        # And the second phase never ran: only the tier-2 batch was submitted.
        assert len(client.batches.submitted) == 1

    def test_tier3_spill_records_a_write_handle(self, tmp_path: Path, content_reader) -> None:
        """The tier-3 batch spills on its own: classify landed, write did not."""
        contents = ["Standalone fact about WidgetWrite gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        index = wiki_index(root / "wiki", reader=content_reader)
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        # Two clients so the phases can end differently: classify ends at
        # create, write never does.
        classify_client = _FakeClient(_scripted_responder, allow_sync=False)
        write_client = _FakeClient(_scripted_responder, allow_sync=False, never_end=True)

        result = process_batch_run(
            raw_files,
            index,
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            write_client=write_client,
            sleep=lambda s: None,
            deadline=time.monotonic() - 1.0,
            cache_dir=cache_dir,
        )

        assert result.in_flight_refs == [raw_files[0].ref]
        assert result.created == 0
        assert raw_files[0].path.exists()

        handles = batch_state.load(cache_dir)
        assert [h.knob for h in handles.values()] == ["write"]
        # The tier-2 batch DID complete and was collected -- only the write
        # batch spilled.
        assert len(classify_client.batches.submitted) == 1
        assert len(write_client.batches.submitted) == 1

    def test_no_deadline_preserves_todays_behaviour_exactly(
        self, tmp_path: Path, content_reader
    ) -> None:
        """AC1: ``deadline=None`` records no handle and books no in-flight refs."""
        contents = ["Standalone fact about WidgetPlain gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        index = wiki_index(root / "wiki", reader=content_reader)
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        client = _FakeClient(_scripted_responder, allow_sync=False)

        result = process_batch_run(
            raw_files,
            index,
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            cache_dir=cache_dir,
        )

        assert result.created == 1
        assert result.in_flight_refs == []
        assert result.in_flight_batch_ids == []
        assert batch_state.load(cache_dir) == {}
        assert not raw_files[0].path.exists()


class TestLibrarianDeadlineThreading:
    """AC1, AC5, AC8 at the ``run()`` seam."""

    def _spilling_run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[dict[str, Any], dict[str, Any], Path, int]:
        contents = ["Standalone fact about WidgetThread gadget.\n"]
        root = _seed_root(tmp_path, "k", contents)
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=False)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
        _patch_uids(monkeypatch)

        captured: dict[str, Any] = {}
        raw_path = next((root / "raw" / "sessions").glob("*.md"))

        def fake_process_batch_run(*args: Any, **kwargs: Any) -> BatchRunResult:
            captured.update(kwargs)
            captured["raw_files"] = list(args[0])
            return BatchRunResult(in_flight_refs=[args[0][0].ref])

        monkeypatch.setattr("athenaeum.batch.process_batch_run", fake_process_batch_run)

        stats: dict[str, Any] = {}
        rc = run(
            _store_over(root),
            batch_mode=True,
            out_run_stats=stats,
        )
        return captured, stats, raw_path, rc

    def test_batch_branch_passes_a_deadline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC1: the librarian's batch branch threads its wall-clock deadline."""
        captured, _stats, _raw, _rc = self._spilling_run(tmp_path, monkeypatch)

        assert "deadline" in captured
        # A real run always arms an internal deadline (athenaeum#396's default), so
        # the batch poll is bounded rather than falling through to the 24h
        # module constant.
        assert isinstance(captured["deadline"], float)
        assert captured["deadline"] > time.monotonic()

    def test_in_flight_refs_are_reported_and_the_raw_file_survives(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC5: in-flight refs reach the run stats; AC8: nothing is consumed."""
        _captured, stats, raw_path, _rc = self._spilling_run(tmp_path, monkeypatch)

        assert stats["in_flight_refs"], "expected the spilled refs on the run stats"
        assert stats["deferred_refs"] == []
        assert stats["failed_files"] == []
        assert raw_path.exists()

    def test_spilled_run_reports_a_distinguishable_reason(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC8: a spill is not a healthy zero-compile run, and says so.

        A run that compiled nothing because its batch is still in flight
        renders ``reason=batch-in-flight`` with an ``in_flight=`` count --
        distinct from the ``reason=completed`` a genuinely idle run renders,
        and distinct from the ``budget``/``deadline`` early-stop vocabulary
        the athenaeum#1135 zero-progress refusal keys on.
        """
        caplog.set_level(logging.INFO, logger="athenaeum")
        _captured, _stats, _raw, rc = self._spilling_run(tmp_path, monkeypatch)

        summary = [
            rec.getMessage()
            for rec in caplog.records
            if rec.getMessage().startswith("librarian-run-summary")
        ]
        assert summary, "expected a run-summary line"
        assert "reason=batch-in-flight" in summary[-1]
        assert "in_flight=1" in summary[-1]
        # Deliberately OUTSIDE the early-stop vocabulary: work in flight is
        # progress, so the zero-progress refusal must not fire.
        assert rc != EXIT_LIBRARIAN_REFUSAL

    def test_zero_yield_alarm_does_not_fire_on_a_spilled_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC8: spent calls whose results are still coming are not wasted."""
        _captured, stats, _raw, _rc = self._spilling_run(tmp_path, monkeypatch)

        assert stats.get("zero_yield") is not True


# ---------------------------------------------------------------------------
# Issue athenaeum#1145 — the collect-only adoption path.
#
# A run whose only work is collecting a PRIOR run's batch is a valid and
# useful run. Every test here seeds the handle store the way production does:
# by actually spilling a batch through athenaeum#1144's deadline path, then
# flipping the fake batch to `ended` and collecting it. That round trip is the
# point — a handle written by the submit side has to be readable by the
# collect side, and a test that hand-writes the store would not prove it.
# ---------------------------------------------------------------------------


def _index_names(index: EntityIndex) -> list[str]:
    """Every name/alias key the index currently holds."""
    return [key for key, _value in index.items()]


def _write_extra_raw(root: Path, content: str) -> Path:
    """Drop one more raw intake file into an already-seeded root."""
    sessions = root / "raw" / "sessions"
    existing = sorted(sessions.glob("*.md"))
    n = len(existing)
    path = sessions / f"2026-01-0{n + 2}T00-00-00Z-extra{n:03d}.md"
    path.write_text(content, encoding="utf-8")
    return path


def _spill_a_classify_batch(
    tmp_path: Path,
    name: str,
    contents: list[str],
    *,
    with_acme: bool = False,
    content_reader,
) -> tuple[Path, Path, _FakeClient, TokenUsage, list[Any]]:
    """Submit a tier-2 batch and spill it at the deadline. Returns the pieces."""
    root = _seed_root(tmp_path, name, contents, with_acme=with_acme)
    cache_dir = tmp_path / f"{name}-cache"
    cache_dir.mkdir()
    client = _FakeClient(_scripted_responder, allow_sync=False, never_end=True)
    raw_files = discover_raw_files(_store_over(root), reader=content_reader)
    usage = TokenUsage()

    spilled = process_batch_run(
        raw_files,
        wiki_index(root / "wiki", reader=content_reader),
        _store_over(root),
        client,
        FALLBACK_TYPES,
        FALLBACK_TAGS,
        FALLBACK_ACCESS,
        usage=usage,
        config=None,
        max_api_calls=100,
        sleep=lambda s: None,
        deadline=time.monotonic() - 1.0,
        cache_dir=cache_dir,
    )
    assert spilled.in_flight_refs, "expected the submit to spill to a handle"
    # The batch is "still running" as far as the store is concerned; flip the
    # fake so the next retrieve reports it ended.
    client.batches._never_end = False
    return root, cache_dir, client, usage, raw_files


def _collect(
    root: Path,
    cache_dir: Path,
    client: _FakeClient,
    usage: TokenUsage,
    *,
    write_client: _FakeClient | None = None,
    now: datetime | None = None,
    content_reader,
) -> Any:
    """Run one collect pass over *cache_dir*'s handles against *root*."""
    return collect_pending_batches(
        wiki_index(root / "wiki", reader=content_reader),
        _store_over(root),
        client,
        FALLBACK_TYPES,
        FALLBACK_TAGS,
        FALLBACK_ACCESS,
        usage=usage,
        config=None,
        max_api_calls=100,
        write_client=write_client,
        sleep=lambda s: None,
        cache_dir=cache_dir,
        now=now,
    )


class TestCollectPendingBatches:
    def test_collect_applies_a_classify_handle_end_to_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC2 + AC3 + AC7: results land through finalize; handle retires."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "c1",
            ["Standalone fact about WidgetCollect gadget.\n"],
            content_reader=content_reader,
        )
        index = wiki_index(root / "wiki", reader=content_reader)

        out = collect_pending_batches(
            index,
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        # AC7: the collected tier-2 handle pipelined straight into a NEW tier-3
        # batch in this same run, and that batch was collected too.
        assert out.created == 1
        assert out.collected_refs == [raw_files[0].ref]
        assert out.failed_refs == []
        # AC2: applied through the normal finalize path — the page exists and
        # the raw file was consumed, exactly as a within-run batch would.
        assert list((root / "wiki").glob("*widgetcollect*"))
        assert not raw_files[0].path.exists()
        # AC3: the handle is retired and its lease with it, in one store write.
        assert batch_state.load(cache_dir) == {}
        assert out.retired_handles and out.kept_handles == []

    def test_collect_forwards_the_person_registry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """athenaeum#2653: a collected batch parses with the same person hints.

        Seer review on PR athenaeum#2682: without the registry a resumed batch
        rebuilds its hint set with no literal person candidates, so a valid
        hint claim from the submitting run would be refused at parse time.
        """
        from athenaeum.person_registry import PersonRegistry

        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, _raws = _spill_a_classify_batch(
            tmp_path,
            "c-reg",
            ["Standalone fact about WidgetRegistry gadget.\n"],
            content_reader=content_reader,
        )
        registry = PersonRegistry(root / "wiki")
        seen: dict[str, Any] = {}
        real = process_batch_run

        def _spy(*args: Any, **kwargs: Any) -> BatchRunResult:
            seen["person_registry"] = kwargs.get("person_registry")
            return real(*args, **kwargs)

        monkeypatch.setattr("athenaeum.batch.process_batch_run", _spy)
        collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            cache_dir=cache_dir,
            person_registry=registry,
        )
        assert seen["person_registry"] is registry

    def test_hint_flag_survives_a_spilled_work_document(self) -> None:
        """athenaeum#2653 (Seer review on PR athenaeum#2682): ``from_person_hint``
        round-trips, so tier-3 verify guards still apply after a spill."""
        from athenaeum.batch import _action_from_json, _action_to_json
        from athenaeum.models import EntityAction

        action = EntityAction(
            kind="update",
            name="Robin Example",
            entity_type="",
            tags=[],
            access="",
            existing_uid="u1",
            observations="Robin prefers tea.",
            from_person_hint=True,
        )
        back = _action_from_json(_action_to_json(action))
        assert back is not None and back.from_person_hint is True
        legacy = _action_to_json(action)
        del legacy["from_person_hint"]  # a work document written before the fix
        old = _action_from_json(legacy)
        assert old is not None and old.from_person_hint is False

    def test_collect_books_usage_with_the_handles_knob_and_model(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC5: token usage lands via add_batch_tokens, per knob AND per model.

        The submitting run's request payloads are gone by collect time, so the
        athenaeum#247 per-model attribution can only come from the handle — which
        is why athenaeum#1145 records each request's model on its ref record.
        """
        _patch_uids(monkeypatch)
        root, cache_dir, client, _submit_usage, _raws = _spill_a_classify_batch(
            tmp_path,
            "c2",
            ["Standalone fact about WidgetUsage gadget.\n"],
            content_reader=content_reader,
        )
        handle = next(iter(batch_state.load(cache_dir).values()))
        assert handle.knob == "classify"
        assert [r.model for r in handle.refs.values()] == [DEFAULT_CLASSIFY_MODEL]

        usage = TokenUsage()
        collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        # Booked at the batch (50%-discounted) counters, not the sync ones.
        assert usage.batch_input_tokens > 0
        assert usage.per_knob["classify"]["batch_input_tokens"] > 0
        assert usage.per_model[DEFAULT_CLASSIFY_MODEL]["batch_input_tokens"] > 0

    def test_collect_applies_a_write_handle_from_its_stored_context(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """A tier-3 spill collects too — its application context rides the handle.

        The per-request context for a tier-3 batch (which entity to create,
        which page to merge into, the body the merge ops were anchored
        against) exists nowhere but the handle once the submitting run exits.
        """
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "c3", ["Standalone fact about WidgetWriteCollect gadget.\n"]
        )
        cache_dir = tmp_path / "c3-cache"
        cache_dir.mkdir()
        classify_client = _FakeClient(_scripted_responder, allow_sync=False)
        write_client = _FakeClient(
            _scripted_responder, allow_sync=False, never_end=True
        )
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        usage = TokenUsage()

        spilled = process_batch_run(
            raw_files,
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            write_client=write_client,
            sleep=lambda s: None,
            deadline=time.monotonic() - 1.0,
            cache_dir=cache_dir,
        )
        assert spilled.in_flight_refs == [raw_files[0].ref]
        handle = next(iter(batch_state.load(cache_dir).values()))
        assert handle.knob == "write"
        assert handle.work is not None and handle.work["files"]

        write_client.batches._never_end = False
        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            write_client=write_client,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        assert out.created == 1
        assert out.collected_refs == [raw_files[0].ref]
        assert list((root / "wiki").glob("*widgetwritecollect*"))
        assert not raw_files[0].path.exists()
        assert batch_state.load(cache_dir) == {}

    def test_collected_merge_updates_the_existing_page(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """A spilled tier-3 MERGE applies its anchored ops on collect."""
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path,
            "c4",
            ["Acme Corp shipped a thing.\n"],
            with_acme=True,
        )
        cache_dir = tmp_path / "c4-cache"
        cache_dir.mkdir()
        classify_client = _FakeClient(_scripted_responder, allow_sync=False)
        write_client = _FakeClient(
            _scripted_responder, allow_sync=False, never_end=True
        )
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        usage = TokenUsage()
        page = root / "wiki" / "acme1234-acme-corp.md"

        process_batch_run(
            raw_files,
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            write_client=write_client,
            sleep=lambda s: None,
            deadline=time.monotonic() - 1.0,
            cache_dir=cache_dir,
        )
        handle = next(iter(batch_state.load(cache_dir).values()))
        merges = next(iter(handle.work["files"].values()))["merges"]
        assert merges, "expected a batched merge in the spilled handle"
        assert "Original body line." in next(iter(merges.values()))["existing_body"]

        write_client.batches._never_end = False
        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            write_client=write_client,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        assert out.updated == 1
        body = page.read_text(encoding="utf-8")
        assert "Original body line." in body
        assert "Merged note from" in body
        assert batch_state.load(cache_dir) == {}

    def test_collected_merge_citation_only_skips_body_rewrite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Issue athenaeum#1463: the batch transport makes the SAME
        citation-only decision as the synchronous transport on a response
        that reports ``adds_new_claim: false`` — the collected merge must
        leave the body untouched apart from the appended source citation,
        never apply ``ops``, and count on the shared ``usage`` instance
        (``parse_merge_ops_response`` is the ONE function both transports
        call for a batched patch-mode merge response, so this is really
        proving that choke point is actually reached from here).
        """
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path,
            "c4b",
            ["Acme Corp shipped a thing.\n"],
            with_acme=True,
        )
        cache_dir = tmp_path / "c4b-cache"
        cache_dir.mkdir()

        def _citation_only_responder(params: dict[str, Any]) -> str:
            user_msg = params["messages"][0]["content"]
            if "## Existing page content" in user_msg:
                src = re.search(
                    r"## New observation \(source: (.+)\)", user_msg
                ).group(1)
                return json.dumps(
                    {
                        "ops": [
                            {"op": "append_section", "text": f"Merged note from {src}."}
                        ],
                        "adds_new_claim": False,
                    }
                )
            return _scripted_responder(params)

        classify_client = _FakeClient(_citation_only_responder, allow_sync=False)
        write_client = _FakeClient(
            _citation_only_responder, allow_sync=False, never_end=True
        )
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)
        usage = TokenUsage()
        page = root / "wiki" / "acme1234-acme-corp.md"

        process_batch_run(
            raw_files,
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            write_client=write_client,
            sleep=lambda s: None,
            deadline=time.monotonic() - 1.0,
            cache_dir=cache_dir,
        )
        write_client.batches._never_end = False
        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            write_client=write_client,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        assert out.updated == 1
        body = page.read_text(encoding="utf-8")
        assert "Original body line." in body
        # The whole point: ops (which WOULD have appended "Merged note
        # from...") must never apply when adds_new_claim is false.
        assert "Merged note from" not in body
        assert "sessions/20240410T120000Z-aabbccd0.md" in body
        assert usage.citation_only_merges == 1
        assert usage.full_merges == 0
        assert batch_state.load(cache_dir) == {}

    def test_a_batch_that_has_not_ended_keeps_its_handle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Still in flight: keep the handle, keep the lease, do NOT resubmit."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "c5",
            ["Standalone fact about WidgetPending gadget.\n"],
            content_reader=content_reader,
        )
        client.batches._never_end = True  # still running at collect time
        submitted_before = len(client.batches.submitted)

        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        assert out.kept_handles and out.retired_handles == []
        assert out.in_flight_refs == [raw_files[0].ref]
        assert out.created == 0
        # Nothing was resubmitted — the work is already paid for.
        assert len(client.batches.submitted) == submitted_before
        assert list(batch_state.load(cache_dir)) == out.kept_handles
        assert raw_files[0].path.exists()

    def test_a_leased_raw_file_that_vanished_is_dropped_not_applied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """A result whose raw file is gone cannot finalize, so it is dropped."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "c6",
            ["Standalone fact about WidgetGone gadget.\n"],
            content_reader=content_reader,
        )
        raw_files[0].path.unlink()

        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        assert out.created == 0
        assert out.failed_refs == [raw_files[0].ref]
        # The handle still retires — nothing is left holding a lease over a
        # file that no longer exists.
        assert batch_state.load(cache_dir) == {}

    def test_no_handles_is_a_no_op(self, tmp_path: Path, content_reader) -> None:
        cache_dir = tmp_path / "empty-cache"
        cache_dir.mkdir()
        root = _seed_root(tmp_path, "c7", [])
        client = _FakeClient(_scripted_responder, allow_sync=False)

        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            cache_dir=cache_dir,
        )

        assert out.collected_refs == []
        assert client.batches.submitted == []


class TestCollectOrderingAndIndexFreshness:
    def test_collected_creations_are_tier1_matchable_by_the_next_claim(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC6: a collected tier-2 handle's creations are in the index first.

        Collect runs before the claim loop, so a fresh ``EntityIndex`` built
        for the new cohort reads the pages the collect just wrote — which is
        what lets this run's ``tier1_programmatic_match`` match an entity this
        run created, rather than deferring it a further run.
        """
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, _raws = _spill_a_classify_batch(
            tmp_path,
            "o1",
            ["Standalone fact about WidgetFresh gadget.\n"],
            content_reader=content_reader,
        )
        collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        # The index the claim loop would build next sees the created page...
        fresh_index = wiki_index(root / "wiki", reader=content_reader)
        assert "widgetfresh" in _index_names(fresh_index)
        # ...and a newly-claimed file naming it tier-1 matches, rather than
        # paying for a tier-2 classify to rediscover it.
        later = _seed_root(tmp_path, "o1-later", ["More on WidgetFresh gadget.\n"])
        later_raw = discover_raw_files(_store_over(later), reader=content_reader)[0]
        matched = tier1_programmatic_match(later_raw, fresh_index, config=None)
        assert [name for name, _uid, _path in matched] == ["widgetfresh"]

    def test_collect_precedes_the_claim_loop_and_any_new_submit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC1: asserted by CALL SEQUENCE, not by reading the code.

        The three events must occur in this order: the collect's ``retrieve``
        of the outstanding batch, the claim loop's ``discover_raw_files``, and
        the new cohort's ``batches.create``.
        """
        _patch_uids(monkeypatch)
        root, cache_dir, client, _usage, _raws = _spill_a_classify_batch(
            tmp_path,
            "o2",
            ["Standalone fact about WidgetOrder gadget.\n"],
            content_reader=content_reader,
        )
        # A second, unleased file for this run to claim and submit.
        _write_extra_raw(root, "Standalone fact about WidgetSecond gadget.\n")

        sequence: list[str] = []
        real_retrieve = client.batches.retrieve
        real_create = client.batches.create

        def traced_retrieve(batch_id: str) -> Any:
            sequence.append("collect-retrieve")
            return real_retrieve(batch_id)

        def traced_create(*, requests: list[dict[str, Any]]) -> Any:
            # Distinguish the NEW COHORT's classify submit from the collect's
            # own pipelined tier-3 submit: both are submissions, but only the
            # first is the "new submit" the ordering has to come before. The
            # collect's tier-3 submit happening BEFORE the claim is athenaeum#1145
            # AC7 working, not a violation of AC1.
            model = requests[0]["params"]["model"]
            sequence.append(
                "submit-classify"
                if model == DEFAULT_CLASSIFY_MODEL
                else "submit-write"
            )
            return real_create(requests=requests)

        client.batches.retrieve = traced_retrieve  # type: ignore[method-assign]
        client.batches.create = traced_create  # type: ignore[method-assign]

        import athenaeum.librarian as lib_mod

        real_discover = lib_mod.discover_raw_files

        def traced_discover(*args: Any, **kwargs: Any) -> Any:
            sequence.append("claim")
            return real_discover(*args, **kwargs)

        monkeypatch.setattr(lib_mod, "discover_raw_files", traced_discover)
        monkeypatch.setattr(
            batch_state, "resolve_cache_dir", lambda: cache_dir
        )
        _clean_env(monkeypatch)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)

        run(
            _store_over(root),
            batch_mode=True,
        )

        # Collect first, then claim, then the new cohort's classify submit.
        assert sequence.index("collect-retrieve") < sequence.index("claim")
        assert sequence.index("claim") < sequence.index("submit-classify")
        # AC7: the collected classify handle pipelined into its tier-3 submit
        # within this same run — before the claim, since the collect owns the
        # whole phase.
        assert sequence.index("submit-write") < sequence.index("claim")

    def test_a_collect_only_run_succeeds_and_reports_progress(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC4: collecting a prior batch is the whole of a valid run."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, _usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "o3",
            ["Standalone fact about WidgetOnly gadget.\n"],
            content_reader=content_reader,
        )
        monkeypatch.setattr(batch_state, "resolve_cache_dir", lambda: cache_dir)
        _clean_env(monkeypatch)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)

        stats: dict[str, Any] = {}
        rc = run(
            _store_over(root),
            batch_mode=True,
            out_run_stats=stats,
        )

        assert rc == 0
        assert stats["collected_refs"] == [raw_files[0].ref]
        assert list((root / "wiki").glob("*widgetonly*"))
        # Collected work is progress: the zero-yield alarm must not fire on a
        # run that drained a file, even though it claimed none.
        assert stats.get("zero_yield") is not True

    def test_dry_run_collects_nothing_and_retires_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC8."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, _usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "o4",
            ["Standalone fact about WidgetDry gadget.\n"],
            content_reader=content_reader,
        )
        before = batch_state.load(cache_dir)
        monkeypatch.setattr(batch_state, "resolve_cache_dir", lambda: cache_dir)
        _clean_env(monkeypatch)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)

        run(
            _store_over(root),
            batch_mode=True,
            dry_run=True,
        )

        assert batch_state.load(cache_dir) == before
        assert raw_files[0].path.exists()
        assert not list((root / "wiki").glob("*widgetdry*"))

    def test_a_collected_file_with_a_failed_request_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC2: the all-or-nothing guarantee survives the across-run split.

        The collect path does not get its own write path, so the per-file
        "every call succeeded before anything is written" rule is the SAME
        code — a file with one errored request writes nothing, keeps its raw,
        and is retried next run.
        """
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "c8", ["Standalone fact about WidgetBad gadget.\n"]
        )
        cache_dir = tmp_path / "c8-cache"
        cache_dir.mkdir()
        classify_client = _FakeClient(_scripted_responder, allow_sync=False)
        # The tier-3 create for WidgetBad comes back errored on collect.
        write_client = _FakeClient(
            _scripted_responder,
            allow_sync=False,
            never_end=True,
            fail_marker="WidgetBad",
        )
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)

        process_batch_run(
            raw_files,
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            write_client=write_client,
            sleep=lambda s: None,
            deadline=time.monotonic() - 1.0,
            cache_dir=cache_dir,
        )
        write_client.batches._never_end = False

        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            classify_client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            write_client=write_client,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        assert out.created == 0
        assert out.failed_refs == [raw_files[0].ref]
        assert out.collected_refs == []
        # Nothing written, raw preserved for a fresh claim next run.
        assert not list((root / "wiki").glob("*widgetbad*"))
        assert raw_files[0].path.exists()
        # The handle still retires: its results are consumed, and leaving the
        # lease on would strand the file it just declined to write.
        assert batch_state.load(cache_dir) == {}


# ---------------------------------------------------------------------------
# Issue athenaeum#1146 — reconciling every way a pending handle can become
# un-collectible.
#
# The distinction the whole issue turns on, routinely conflated and with
# OPPOSITE correct responses:
#
#   batch processing_status != "ended"   -> in flight, PAID FOR. Keep the
#                                          handle, extend the lease, do not
#                                          resubmit.
#   per-request result.type == "expired" -> that request never reached the
#                                          model and is NOT billed. Ordinary
#                                          per-file failure path; raw stays.
#
# Treating the first as the second resubmits work already paid for and
# running. Treating the second as the first strands files forever.
# ---------------------------------------------------------------------------


class TestHandleReconciliation:
    def test_in_flight_batch_keeps_the_handle_and_extends_the_lease(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC1. Keeping WITHOUT extending is a resubmit decision in disguise."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "r1",
            ["Standalone fact about WidgetInflight gadget.\n"],
            content_reader=content_reader,
        )
        client.batches._never_end = True
        before = next(iter(batch_state.load(cache_dir).values())).leased_until
        submitted_before = len(client.batches.submitted)

        out = _collect(root, cache_dir, client, usage, content_reader=content_reader)

        assert out.reconciliation == {"in-flight": 1}
        assert out.kept_handles and out.retired_handles == []
        # Nothing resubmitted: the work is in flight and already billed.
        assert len(client.batches.submitted) == submitted_before
        after = next(iter(batch_state.load(cache_dir).values())).leased_until
        assert after is not None and before is not None
        assert after >= before
        assert raw_files[0].path.exists()

    def test_a_per_request_expired_result_takes_the_per_file_failure_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC2: NOT billed, NOT in flight — raw stays, ref fails, lease freed.

        The opposite case from a batch that has not ended, and the one most
        easily conflated with it.
        """
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "r2", ["Standalone fact about WidgetExpired gadget.\n"]
        )
        cache_dir = tmp_path / "r2-cache"
        cache_dir.mkdir()
        client = _FakeClient(
            _scripted_responder,
            allow_sync=False,
            never_end=True,
            expire_marker="WidgetExpired",
        )
        raw_files = discover_raw_files(_store_over(root), reader=content_reader)

        process_batch_run(
            raw_files,
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            deadline=time.monotonic() - 1.0,
            cache_dir=cache_dir,
        )
        client.batches._never_end = False

        out = _collect(root, cache_dir, client, TokenUsage(), content_reader=content_reader)

        assert out.reconciliation.get("request-expired") == 1
        # Handle-level: NOT kept. The batch ended; only the request expired.
        assert out.kept_handles == []
        assert out.retired_handles
        assert out.failed_refs == [raw_files[0].ref]
        assert raw_files[0].path.exists()
        assert batch_state.load(cache_dir) == {}

    def test_a_404_on_retrieve_retires_the_handle_and_records_the_waste(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC3 + AC8: unretrievable → retired, refs released, waste recorded."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "r3",
            ["Standalone fact about WidgetGone404 gadget.\n"],
            content_reader=content_reader,
        )

        def gone(batch_id: str) -> Any:
            raise anthropic_mod.NotFoundError(
                "no such batch",
                response=httpx.Response(
                    404, request=httpx.Request("GET", "https://api.anthropic.com")
                ),
                body=None,
            )

        client.batches.retrieve = gone  # type: ignore[method-assign]

        out = _collect(root, cache_dir, client, usage, content_reader=content_reader)

        assert out.reconciliation == {"unretrievable": 1}
        assert out.retired_handles and out.kept_handles == []
        assert batch_state.load(cache_dir) == {}
        # The raw file survives and becomes claimable again.
        assert raw_files[0].path.exists()
        # AC8: the wasted spend is visible after the fact.
        ledger = batch_state.read_reconcile_ledger(_store_over(root), cache_dir=cache_dir)
        assert [r["reason"] for r in ledger] == ["unretrievable"]
        assert ledger[0]["refs"] == [raw_files[0].ref]
        assert ledger[0]["knob"] == "classify"

    def test_a_transient_retrieve_failure_never_retires_a_live_batch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC3's guard: only an authoritative 404 retires. Everything else waits.

        Retiring on a timeout would discard a batch that is running and paid
        for, and the SDK does not distinguish the two for us — so the test is
        narrow and the default is to keep.
        """
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "r4",
            ["Standalone fact about WidgetFlaky gadget.\n"],
            content_reader=content_reader,
        )

        def flaky(batch_id: str) -> Any:
            raise anthropic_mod.APIConnectionError(
                request=httpx.Request("GET", "https://api.anthropic.com")
            )

        client.batches.retrieve = flaky  # type: ignore[method-assign]

        out = _collect(root, cache_dir, client, usage, content_reader=content_reader)

        assert out.reconciliation == {"retrieve-error": 1}
        assert out.kept_handles and out.retired_handles == []
        assert list(batch_state.load(cache_dir)) == out.kept_handles
        assert batch_state.read_reconcile_ledger(
            _store_over(root), cache_dir=cache_dir
        ) == []

    def test_a_handle_past_the_retention_window_retires_without_a_retrieve(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC3: past retention is decidable locally, so it decides locally."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "r5",
            ["Standalone fact about WidgetOld gadget.\n"],
            content_reader=content_reader,
        )
        retrieves: list[str] = []
        real_retrieve = client.batches.retrieve

        def traced(batch_id: str) -> Any:
            retrieves.append(batch_id)
            return real_retrieve(batch_id)

        client.batches.retrieve = traced  # type: ignore[method-assign]

        out = _collect(
            root,
            cache_dir,
            client,
            usage,
            now=datetime.now(timezone.utc) + timedelta(days=BATCH_RETENTION_DAYS + 1),
            content_reader=content_reader,
        )

        assert out.reconciliation == {"retention-expired": 1}
        assert retrieves == [], "an expired handle must not need the network"
        assert batch_state.load(cache_dir) == {}
        assert raw_files[0].path.exists()
        ledger = batch_state.read_reconcile_ledger(_store_over(root), cache_dir=cache_dir)
        assert [r["reason"] for r in ledger] == ["retention-expired"]

    def test_a_mutated_raw_file_never_has_a_stale_result_applied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC5, the case most likely to be missed.

        The handle still looks completely valid: the batch ended, the results
        are there, the file is on disk. But the file's BYTES changed, so the
        classification describes content that no longer exists — applying it
        would write a classification of the old text onto the new.
        """
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "r6",
            ["Standalone fact about WidgetMutant gadget.\n"],
            content_reader=content_reader,
        )
        raw_files[0].path.write_text(
            "Something else entirely about WidgetOther.\n", encoding="utf-8"
        )

        out = _collect(root, cache_dir, client, usage, content_reader=content_reader)

        assert out.reconciliation.get("raw-mutated") == 1
        assert out.created == 0
        assert out.collected_refs == []
        assert out.failed_refs == [raw_files[0].ref]
        # Nothing written from the stale classification...
        assert not list((root / "wiki").glob("*widgetmutant*"))
        # ...and the file is re-claimed from scratch next run.
        assert raw_files[0].path.exists()
        assert batch_state.load(cache_dir) == {}

    def test_a_missing_raw_file_is_dropped_and_the_handle_still_retires(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC4."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "r7",
            ["Standalone fact about WidgetVanish gadget.\n"],
            content_reader=content_reader,
        )
        raw_files[0].path.unlink()

        out = _collect(root, cache_dir, client, usage, content_reader=content_reader)

        assert out.reconciliation.get("raw-missing") == 1
        assert out.created == 0
        assert batch_state.load(cache_dir) == {}

    def test_an_expired_lease_does_not_stop_a_retrievable_batch_collecting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC6: retention beats lease expiry when both apply.

        The lease exists to stop a RECLAIM, not to gate a collect. A batch
        whose results are still retrievable is still worth collecting however
        long its lease has been dead.
        """
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "r8",
            ["Standalone fact about WidgetStale gadget.\n"],
            content_reader=content_reader,
        )
        # Expire the lease the way the claim loop's own sweep does.
        released = batch_state.release_expired_leases(
            cache_dir, now=datetime.now(timezone.utc) + timedelta(days=365)
        )
        assert released
        assert next(iter(batch_state.load(cache_dir).values())).leased_until is None

        out = _collect(root, cache_dir, client, usage, content_reader=content_reader)

        assert out.created == 1
        assert out.collected_refs == [raw_files[0].ref]
        assert out.reconciliation.get("collected") == 1
        assert batch_state.load(cache_dir) == {}

    def test_a_write_handle_with_no_usable_context_retires_and_is_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC7 + AC8: a handle that cannot be applied is never silent."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "r9",
            ["Standalone fact about WidgetNoCtx gadget.\n"],
            content_reader=content_reader,
        )
        # A pre-athenaeum#1145 shaped handle: a write knob with no work document.
        stored = batch_state.load(cache_dir)
        old = next(iter(stored.values()))
        batch_state.record_handle(
            cache_dir,
            batch_id=old.batch_id,
            knob="write",
            refs=old.refs,
            config=None,
        )

        out = _collect(root, cache_dir, client, usage, content_reader=content_reader)

        assert out.reconciliation == {"no-context": 1}
        assert batch_state.load(cache_dir) == {}
        assert raw_files[0].path.exists()
        ledger = batch_state.read_reconcile_ledger(_store_over(root), cache_dir=cache_dir)
        assert [r["reason"] for r in ledger] == ["no-context"]

    def test_reconciliation_reaches_the_run_summary(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        content_reader,
    ) -> None:
        """AC7: no outcome is silent — the tally rides the run-summary line."""
        _patch_uids(monkeypatch)
        caplog.set_level(logging.INFO, logger="athenaeum")
        root, cache_dir, client, _usage, _raws = _spill_a_classify_batch(
            tmp_path,
            "r10",
            ["Standalone fact about WidgetSummary gadget.\n"],
            content_reader=content_reader,
        )
        client.batches._never_end = True
        monkeypatch.setattr(batch_state, "resolve_cache_dir", lambda: cache_dir)
        _clean_env(monkeypatch)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)

        stats: dict[str, Any] = {}
        run(
            _store_over(root),
            batch_mode=True,
            out_run_stats=stats,
        )

        assert stats["batch_reconciliation"] == {"in-flight": 1}
        summary = [
            rec.getMessage()
            for rec in caplog.records
            if rec.getMessage().startswith("librarian-run-summary")
        ]
        assert summary and "reconciled=in-flight:1" in summary[-1]

    def test_one_vanished_ref_does_not_stop_its_siblings_collecting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC4: the handle retires cleanly FOR THE REMAINING REFS.

        A single un-applicable ref must not cost the rest of its cohort the
        work they already paid for.
        """
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, raw_files = _spill_a_classify_batch(
            tmp_path,
            "r11",
            [
                "Standalone fact about WidgetKeeps gadget.\n",
                "Standalone fact about WidgetLoses gadget.\n",
            ],
            content_reader=content_reader,
        )
        assert len(raw_files) == 2
        loser = next(
            r for r in raw_files if "WidgetLoses" in r.path.read_text(encoding="utf-8")
        )
        keeper = next(r for r in raw_files if r is not loser)
        loser.path.unlink()

        out = _collect(root, cache_dir, client, usage, content_reader=content_reader)

        assert out.reconciliation.get("raw-missing") == 1
        assert out.reconciliation.get("collected") == 1
        assert out.collected_refs == [keeper.ref]
        assert out.failed_refs == [loser.ref]
        assert out.created == 1
        assert list((root / "wiki").glob("*widgetkeeps*"))
        assert batch_state.load(cache_dir) == {}


# ---------------------------------------------------------------------------
# Issue athenaeum#1175 — per-knob batch selection, at the TRANSPORT.
#
# Accepting a config the transport then cannot honour would be worse than
# refusing it, so the guard-narrowing AC is only meaningful if a mixed run
# actually works. These pin that: an unbatched knob takes the SYNCHRONOUS path
# inside the same function, so the two can genuinely be mixed.
# ---------------------------------------------------------------------------


class TestPerKnobBatchTransport:
    def _run_mixed(
        self,
        tmp_path: Path,
        name: str,
        content: str,
        *,
        batch_classify: bool,
        batch_write: bool,
        content_reader,
    ) -> tuple[Path, _FakeClient, Any]:
        root = _seed_root(tmp_path, name, [content])
        client = _FakeClient(_scripted_responder, allow_sync=True)
        result = process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=batch_classify,
            batch_write=batch_write,
        )
        return root, client, result

    def _batched_knobs(self, client: _FakeClient) -> set[str]:
        """Which knobs actually reached the Batch API on *client*."""
        return {
            "classify"
            if req["params"]["model"] == DEFAULT_CLASSIFY_MODEL
            else "write"
            for batch in client.batches.submitted
            for req in batch
        }

    def test_write_batched_classify_synchronous(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The motivating combination: discount the expensive knob only."""
        _patch_uids(monkeypatch)
        root, client, result = self._run_mixed(
            tmp_path,
            "p1",
            "Standalone fact about WidgetMixedA gadget.\n",
            batch_classify=False,
            batch_write=True,
            content_reader=content_reader,
        )

        assert result.created == 1
        assert list((root / "wiki").glob("*widgetmixeda*"))
        # tier-2 went through the SYNCHRONOUS messages.create...
        assert [c["model"] for c in client.sync_calls] == [DEFAULT_CLASSIFY_MODEL]
        # ...and only the tier-3 write batch reached the Batch API.
        assert self._batched_knobs(client) == {"write"}

    def test_classify_batched_write_synchronous(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The mirror image, so an accepted config is never a broken one."""
        _patch_uids(monkeypatch)
        root, client, result = self._run_mixed(
            tmp_path,
            "p2",
            "Standalone fact about WidgetMixedB gadget.\n",
            batch_classify=True,
            batch_write=False,
            content_reader=content_reader,
        )

        assert result.created == 1
        assert list((root / "wiki").glob("*widgetmixedb*"))
        assert self._batched_knobs(client) == {"classify"}
        # The tier-3 create ran live, on the write knob's model.
        assert [c["model"] for c in client.sync_calls] != []
        assert DEFAULT_CLASSIFY_MODEL not in [c["model"] for c in client.sync_calls]

    def test_both_knobs_batched_is_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The pre-athenaeum#1175 default: two batches, no synchronous calls."""
        _patch_uids(monkeypatch)
        root, client, result = self._run_mixed(
            tmp_path,
            "p3",
            "Standalone fact about WidgetBoth gadget.\n",
            batch_classify=True,
            batch_write=True,
            content_reader=content_reader,
        )

        assert result.created == 1
        assert client.sync_calls == []
        assert self._batched_knobs(client) == {"classify", "write"}
        assert len(client.batches.submitted) == 2

    def test_an_unbatched_write_merge_updates_the_page_synchronously(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """An unbatched merge routes down the path same-page groups already take.

        One synchronous merge implementation, not two.
        """
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "p4", ["Acme Corp shipped a thing.\n"], with_acme=True
        )
        client = _FakeClient(_scripted_responder, allow_sync=True)

        result = process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=True,
            batch_write=False,
        )

        assert result.updated == 1
        body = (root / "wiki" / "acme1234-acme-corp.md").read_text(encoding="utf-8")
        assert "Original body line." in body
        assert "Merged note from" in body
        assert self._batched_knobs(client) == {"classify"}

    def test_a_synchronous_classify_still_counts_one_api_call_per_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The athenaeum#220 budget must not be charged twice for one call.

        The batch path bumps ``api_calls`` by hand at assembly because
        ``add_batch_tokens`` does not; the synchronous path's ``add_tokens``
        already does. Doing both would eat the budget at double rate on a
        mixed run.
        """
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "p5", ["Standalone fact about WidgetBudget gadget.\n"]
        )
        client = _FakeClient(_scripted_responder, allow_sync=True)
        usage = TokenUsage()

        process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=usage,
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=False,
            batch_write=True,
        )

        # One synchronous classify + one batched tier-3 create = 2 attempts.
        assert usage.api_calls == 2

    def test_a_run_defaults_to_batching_both_knobs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC: a caller that passes neither flag is byte-identical to before."""
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "p6", ["Standalone fact about WidgetDefault gadget.\n"]
        )
        client = _FakeClient(_scripted_responder, allow_sync=False)

        process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
        )

        assert len(client.batches.submitted) == 2

    def test_run_level_write_only_batching_reaches_the_transport(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End to end: ``librarian.batch.write: true`` alone is a batch run."""
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "p7", ["Standalone fact about WidgetE2E gadget.\n"]
        )
        (root / "athenaeum.yaml").write_text(
            "librarian:\n  batch:\n    write: true\n", encoding="utf-8"
        )
        _clean_env(monkeypatch)
        client = _FakeClient(_scripted_responder, allow_sync=True)
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)

        rc = run(
            _store_over(root),
        )

        assert rc == 0
        assert list((root / "wiki").glob("*widgete2e*"))
        # Batch mode was never set globally, yet the write knob batched.
        assert self._batched_knobs(client) == {"write"}


# ---------------------------------------------------------------------------
# Issue athenaeum#1147 — batch spend reservation and settlement.
#
# ``TokenUsage.add_batch_tokens`` fires at COLLECT. Under the athenaeum#1138
# submit/collect split the SUBMITTING run's ``usage`` therefore never sees the
# cost of the batch it just submitted -- and that cost is committed
# server-side and cannot be halted, so ``ceiling_tripped`` is structurally
# blind to it.
#
# Three moments, which must not be collapsed: reserve at submit, settle at
# collect, count outstanding reservations at ceiling-check time.
#
# Note what this does NOT change: athenaeum#483's pre-submit checks at the
# tier-2 and tier-3 phase boundaries are preserved, not replaced. They simply
# now see in-flight commitments as well as this run's own accrual.
# ---------------------------------------------------------------------------


class TestBatchSpendReservation:
    def test_a_submit_reserves_and_a_collect_settles_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC2 + AC3: reserved at submit, superseded by a settlement at collect."""
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "s1", ["Standalone fact about WidgetReserve gadget.\n"]
        )
        cache_dir = tmp_path / "s1-cache"
        cache_dir.mkdir()
        client = _FakeClient(_scripted_responder, allow_sync=False)

        process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        ledger = spend.read_reservation_ledger(_store_over(root), cache_dir=cache_dir)
        states = [r["state"] for r in ledger]
        # Both phases reserved, and both settled within the run.
        assert states.count("reserved") == 2
        assert states.count("settled") == 2
        # Nothing left outstanding: the batches were collected.
        assert spend.outstanding_reservations(_store_over(root), cache_dir=cache_dir) == []

        reserved = [r for r in ledger if r["state"] == "reserved"]
        assert {r["knob"] for r in reserved} == {"classify", "write"}
        for record in reserved:
            assert record["est_input_tokens"] > 0
            assert record["est_output_tokens"] > 0
            assert record["est_usd"] > 0
            assert record["day"]  # the submit run's ACCOUNTING day

        settled = [r for r in ledger if r["state"] == "settled"]
        for record in settled:
            assert record["actual_source"] == "measured"
            assert record["actual_input_tokens"] > 0
            # AC3: the estimate-vs-actual delta rides the settlement.
            assert "delta_usd" in record

    def test_a_spilled_batch_leaves_an_outstanding_reservation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """The gap this closes: a submit run exits, its cost unbilled."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, _usage, _raws = _spill_a_classify_batch(
            tmp_path,
            "s2",
            ["Standalone fact about WidgetOutstanding gadget.\n"],
            content_reader=content_reader,
        )

        outstanding = spend.outstanding_reservations(
            _store_over(root), cache_dir=cache_dir
        )
        assert [r["batch_id"] for r in outstanding] == ["msgbatch_1"]
        assert outstanding[0]["knob"] == "classify"
        assert spend.outstanding_reservation_usd(
            _store_over(root), cache_dir=cache_dir
        ) == pytest.approx(outstanding[0]["est_usd"])

    def test_the_collect_settles_a_reservation_from_an_earlier_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC3: the settlement carries the COLLECT run's day, not the submit's."""
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, _raws = _spill_a_classify_batch(
            tmp_path,
            "s3",
            ["Standalone fact about WidgetSettle gadget.\n"],
            content_reader=content_reader,
        )
        assert spend.outstanding_reservations(_store_over(root), cache_dir=cache_dir)

        _collect(root, cache_dir, client, usage, content_reader=content_reader)

        assert spend.outstanding_reservations(_store_over(root), cache_dir=cache_dir) == []
        settled = [
            r
            for r in spend.read_reservation_ledger(_store_over(root), cache_dir=cache_dir)
            if r["state"] == "settled" and r["batch_id"] == "msgbatch_1"
        ]
        assert len(settled) == 1
        assert settled[0]["actual_source"] == "measured"
        assert settled[0]["actual_input_tokens"] > 0

    def test_reservations_are_priced_at_the_batch_discount(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC5. Pricing at the synchronous rate trips the ceiling ~2x too early.

        Asserted against the ONE pricing site rather than a second hardcoded
        multiplication: the same tokens booked as synchronous cost exactly
        twice what they cost booked as batch.
        """
        _patch_uids(monkeypatch)
        root, cache_dir, _client, _usage, _raws = _spill_a_classify_batch(
            tmp_path,
            "s4",
            ["Standalone fact about WidgetPrice gadget.\n"],
            content_reader=content_reader,
        )
        record = spend.outstanding_reservations(_store_over(root), cache_dir=cache_dir)[0]

        batched = TokenUsage()
        batched.add_batch_tokens(
            record["est_input_tokens"],
            record["est_output_tokens"],
            model=record["model"],
            knob=record["knob"],
        )
        synchronous = TokenUsage()
        synchronous.add_tokens(
            record["est_input_tokens"],
            record["est_output_tokens"],
            model=record["model"],
            knob=record["knob"],
        )

        assert record["est_usd"] == pytest.approx(batched.estimated_cost_usd)
        assert batched.estimated_cost_usd == pytest.approx(
            synchronous.estimated_cost_usd / 2
        )

    def test_a_large_outstanding_reservation_refuses_a_new_submit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC4, the whole point: the ceiling stops being blind to in-flight cost.

        The same run, the same ledger, the same ceiling — the ONLY difference
        is whether a committed-but-unbilled batch is counted.
        """
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "s5", ["Standalone fact about WidgetCeiling gadget.\n"]
        )
        cache_dir = tmp_path / "s5-cache"
        cache_dir.mkdir()
        config: dict[str, Any] = {"spend": {"max_usd_per_run": 0.10}}

        # No reservation on the ledger: a fresh run is under the ceiling.
        assert (
            spend.ceiling_tripped(
                TokenUsage(),
                provider="api",
                config=config,
                store=_store_over(root),
                cache_dir=cache_dir,
            )
            is None
        )

        spend.record_reservation(
            _store_over(root),
            batch_id="msgbatch_big",
            knob="write",
            est_input_tokens=1_000_000,
            est_output_tokens=200_000,
            est_usd=5.00,
            model=DEFAULT_CLASSIFY_MODEL,
            requests=300,
            config=None,
            cache_dir=cache_dir,
        )

        tripped = spend.ceiling_tripped(
            TokenUsage(),
            provider="api",
            config=config,
            store=_store_over(root),
            cache_dir=cache_dir,
        )
        assert tripped is not None
        assert "committed in flight" in tripped

        # And the batch transport actually refuses to submit: the athenaeum#483
        # pre-submit gate is unchanged, it just sees more.
        client = _FakeClient(_scripted_responder, allow_sync=False)
        result = process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=config,
            max_api_calls=100,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )
        assert client.batches.submitted == []
        assert result.created == 0
        assert result.deferred_refs

    def test_ceiling_without_a_wiki_root_is_unchanged(self, tmp_path: Path) -> None:
        """AC7: every pre-athenaeum#1147 caller resolves byte-identically.

        ``wiki_root`` omitted means no reservation ledger is consulted at all,
        so the athenaeum#483 regression tests — which never pass one — keep
        their exact behaviour.
        """
        root = _seed_root(tmp_path, "s6", [])
        cache_dir = tmp_path / "s6-cache"
        cache_dir.mkdir()
        spend.record_reservation(
            _store_over(root),
            batch_id="msgbatch_ignored",
            knob="write",
            est_input_tokens=1_000_000,
            est_output_tokens=200_000,
            est_usd=99.00,
            config=None,
            cache_dir=cache_dir,
        )
        assert (
            spend.ceiling_tripped(
                TokenUsage(),
                provider="api",
                config={"spend": {"max_usd_per_run": 0.10}},
                cache_dir=cache_dir,
            )
            is None
        )

    def test_an_all_expired_batch_settles_to_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC6: the API documents an expired request as NOT billed."""
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "s7", ["Standalone fact about WidgetZero gadget.\n"]
        )
        cache_dir = tmp_path / "s7-cache"
        cache_dir.mkdir()
        client = _FakeClient(
            _scripted_responder, allow_sync=False, expire_marker="WidgetZero"
        )

        process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            cache_dir=cache_dir,
        )

        settled = [
            r
            for r in spend.read_reservation_ledger(_store_over(root), cache_dir=cache_dir)
            if r["state"] == "settled"
        ]
        assert settled
        assert settled[0]["actual_source"] == "expired"
        assert settled[0]["actual_usd"] == 0.0
        assert spend.outstanding_reservations(_store_over(root), cache_dir=cache_dir) == []

    def test_a_handle_retired_uncollected_settles_at_the_estimate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC6: never a permanent phantom charge, and never a false zero.

        The batch RAN and WAS billed; its results are simply gone. Settling at
        zero would under-report real spend, and leaving it open would count
        against every future ceiling check forever.
        """
        _patch_uids(monkeypatch)
        root, cache_dir, client, usage, _raws = _spill_a_classify_batch(
            tmp_path,
            "s8",
            ["Standalone fact about WidgetPhantom gadget.\n"],
            content_reader=content_reader,
        )
        reserved = spend.outstanding_reservations(_store_over(root), cache_dir=cache_dir)[0]

        out = _collect(
            root,
            cache_dir,
            client,
            usage,
            now=datetime.now(timezone.utc) + timedelta(days=BATCH_RETENTION_DAYS + 1),
            content_reader=content_reader,
        )
        assert out.reconciliation == {"retention-expired": 1}

        assert spend.outstanding_reservations(_store_over(root), cache_dir=cache_dir) == []
        settled = [
            r
            for r in spend.read_reservation_ledger(_store_over(root), cache_dir=cache_dir)
            if r["state"] == "settled"
        ]
        assert len(settled) == 1
        assert settled[0]["actual_source"] == "estimate"
        assert settled[0]["reason"] == "retention-expired"
        assert settled[0]["actual_usd"] == pytest.approx(reserved["est_usd"])
        assert settled[0]["actual_usd"] > 0

    def test_the_ledger_tolerates_a_torn_trailing_line(self, tmp_path: Path) -> None:
        """AC1: mirrors spend.read_ledger — one torn record is not a broken check."""
        root = _seed_root(tmp_path, "s9", [])
        cache_dir = tmp_path / "s9-cache"
        cache_dir.mkdir()
        spend.record_reservation(
            _store_over(root),
            batch_id="msgbatch_ok",
            knob="write",
            est_input_tokens=10,
            est_output_tokens=5,
            est_usd=0.01,
            config=None,
            cache_dir=cache_dir,
        )
        path = spend.reservation_ledger_path(_store_over(root), cache_dir=cache_dir)
        with path.open("a", encoding="utf-8") as fh:
            fh.write('{"v": 1, "state": "reser')

        records = spend.read_reservation_ledger(_store_over(root), cache_dir=cache_dir)
        assert [r["batch_id"] for r in records] == ["msgbatch_ok"]

    def test_the_ledger_path_always_resolves_into_the_cache_dir(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2469: always ``<cache_dir>/…``, never ``<wiki_root>/``.

        Supersedes this test's previous form, which asserted the pre-athenaeum#2469
        convention (``<wiki_root>/…`` with a legacy ``<cache_dir>`` fallback).
        The reservation ledger is telemetry, and
        :meth:`athenaeum.storage.filestore.FilesystemStore.snapshot` is ``git add -A`` over
        *wiki_root*, so a ledger left there is committed into corpus history.
        """
        root = _seed_root(tmp_path, "s10", [])
        cache_dir = tmp_path / "s10-cache"
        cache_dir.mkdir()
        # Fresh store: the cache dir, with nothing at the legacy location.
        assert spend.reservation_ledger_path(
            _store_over(root), cache_dir=cache_dir
        ) == cache_dir / spend.RESERVATION_LEDGER_FILENAME
        # A populated cache-dir ledger keeps resolving to the same place.
        (cache_dir / spend.RESERVATION_LEDGER_FILENAME).write_text(
            '{"batch_id":"msgbatch_existing"}\n', encoding="utf-8"
        )
        assert spend.reservation_ledger_path(
            _store_over(root), cache_dir=cache_dir
        ) == cache_dir / spend.RESERVATION_LEDGER_FILENAME

    def test_a_legacy_wiki_root_ledger_is_migrated_and_removed(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#2469: the one-time move, seen through this transport.

        The unit-level migration tests live in ``tests/test_spend.py``; this one
        pins the behaviour at the batch transport's own call site, which is what
        the superseded test above was guarding.
        """
        root = _seed_root(tmp_path, "s11", [])
        cache_dir = tmp_path / "s11-cache"
        cache_dir.mkdir()
        legacy = root / "wiki" / spend.RESERVATION_LEDGER_FILENAME
        legacy.write_text(
            json.dumps(
                {"v": spend.RESERVATION_LEDGER_VERSION, "batch_id": "msgbatch_legacy"}
            )
            + "\n",
            encoding="utf-8",
        )

        resolved = spend.reservation_ledger_path(_store_over(root), cache_dir=cache_dir)

        assert resolved == cache_dir / spend.RESERVATION_LEDGER_FILENAME
        assert not legacy.exists()
        records = spend.read_reservation_ledger(_store_over(root), cache_dir=cache_dir)
        assert [r["batch_id"] for r in records] == ["msgbatch_legacy"]


# ---------------------------------------------------------------------------
# Issue athenaeum#1182 — page-size invariant on the BATCH transport
# ---------------------------------------------------------------------------
#
# check_page_size_gate (athenaeum.tiers) is applied at BOTH of this
# transport's merge-dispatch sites: the batch-submission assembly loop
# (``batch_write=True``, an over-threshold page never becomes a batch
# request) and the finalize-time ``sync_merges`` fallback (``batch_write=
# False``, or a same-page multi-merge group — the same synchronous
# ``tier3_merge`` call ``tier3_derive_actions`` makes on the process_one
# transport). Both sites reuse check_page_size_gate UNCHANGED.


def _seed_oversized_acme_root(
    tmp_path: Path, name: str, raw_contents: list[str]
) -> Path:
    """Like ``_seed_root(..., with_acme=True)`` but Acme Corp's existing body
    is over the page-size threshold, so a merge into it must be suppressed."""
    root = _seed_root(tmp_path, name, raw_contents, with_acme=True)
    oversized_body = "Original body line. " * 600
    assert len(oversized_body) > DEFAULT_PAGE_SIZE_THRESHOLD_CHARS
    (root / "wiki" / "acme1234-acme-corp.md").write_text(
        textwrap.dedent(
            f"""\
            ---
            uid: acme1234
            type: company
            name: Acme Corp
            access: internal
            created: '2024-01-01'
            updated: '2024-01-01'
            ---

            # Acme Corp

            {oversized_body}
        """
        ),
        encoding="utf-8",
    )
    return root


class TestPageSizeGateBatchTransport:
    def test_oversized_page_is_merged_and_flagged_on_the_batched_write_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Issue athenaeum#2078 AC1: batch_write=True. The gate no longer
        refuses at ASSEMBLY -- the over-threshold page becomes a normal
        batch merge item, lands, and carries ``needs_split: true``."""
        _patch_uids(monkeypatch)
        root = _seed_oversized_acme_root(
            tmp_path, "p-batch-oversize", ["Acme Corp shipped a thing.\n"]
        )
        client = _FakeClient(_scripted_responder, allow_sync=False)

        result = process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=True,
            batch_write=True,
        )

        assert result.updated == 1
        assert result.escalated == 0
        after = (root / "wiki" / "acme1234-acme-corp.md").read_text(encoding="utf-8")
        assert "Merged note from" in after
        meta, _body = parse_frontmatter(after)
        assert meta["needs_split"] is True

    def test_oversized_page_is_merged_and_flagged_on_the_sync_merges_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Issue athenaeum#2078 AC1: batch_write=False routes the merge to
        the finalize-time sync_merges fallback, which must also merge into
        the oversized page and flag it."""
        _patch_uids(monkeypatch)
        root = _seed_oversized_acme_root(
            tmp_path, "p-sync-oversize", ["Acme Corp shipped a thing.\n"]
        )
        client = _FakeClient(_scripted_responder, allow_sync=True)

        result = process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=True,
            batch_write=False,
        )

        assert result.updated == 1
        assert result.escalated == 0
        after = (root / "wiki" / "acme1234-acme-corp.md").read_text(encoding="utf-8")
        assert "Merged note from" in after
        meta, _body = parse_frontmatter(after)
        assert meta["needs_split"] is True

    def test_under_threshold_page_still_merges_on_both_sub_transports(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Regression guard: the small (pre-existing fixture) Acme page must
        merge exactly as before on BOTH the batched-write assembly path and
        the unbatched-write sync_merges fallback."""
        _patch_uids(monkeypatch)

        root_batched = _seed_root(
            tmp_path, "p-batched-ok", ["Acme Corp shipped a thing.\n"], with_acme=True
        )
        client_batched = _FakeClient(_scripted_responder, allow_sync=False)
        result_batched = process_batch_run(
            discover_raw_files(_store_over(root_batched), reader=content_reader),
            wiki_index(root_batched / "wiki", reader=content_reader),
            _store_over(root_batched),
            client_batched,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=True,
            batch_write=True,
        )
        assert result_batched.updated == 1
        body_batched = (root_batched / "wiki" / "acme1234-acme-corp.md").read_text(
            encoding="utf-8"
        )
        assert "Merged note from" in body_batched

        root_sync = _seed_root(
            tmp_path, "p-sync-ok", ["Acme Corp shipped a thing.\n"], with_acme=True
        )
        client_sync = _FakeClient(_scripted_responder, allow_sync=True)
        result_sync = process_batch_run(
            discover_raw_files(_store_over(root_sync), reader=content_reader),
            wiki_index(root_sync / "wiki", reader=content_reader),
            _store_over(root_sync),
            client_sync,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=True,
            batch_write=False,
        )
        assert result_sync.updated == 1
        body_sync = (root_sync / "wiki" / "acme1234-acme-corp.md").read_text(
            encoding="utf-8"
        )
        assert "Merged note from" in body_sync


class TestThinkingOnlyTruncationBatchTransport:
    def test_thinking_only_max_tokens_merge_falls_back_not_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Issue athenaeum#2110: ``process_batch_run`` reaches the same
        ``tier3_merge`` as the sync path, so a thinking-only ``max_tokens``
        patch response must route to the full-echo fallback and land the
        merge -- no ValueError escapes (which would feed the stuck ledger).

        Note: unlike a Tier-2 truncation, a Tier-3 merge truncation has no
        ``BatchResult.truncated`` counter; the fallback recovering the merge
        (``updated == 1``) is the observable.
        """
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "p-thinking-only", ["Acme Corp shipped a thing.\n"], with_acme=True
        )
        client = _FakeClient(_scripted_responder, allow_sync=True)
        merge_calls: list[dict[str, Any]] = []

        def create(**params: Any) -> Any:
            merge_calls.append(params)
            if len(merge_calls) == 1:
                return SimpleNamespace(
                    content=[SimpleNamespace(type="thinking")],
                    stop_reason="max_tokens",
                    usage=SimpleNamespace(input_tokens=0, output_tokens=0),
                )
            existing = parse_frontmatter(
                (root / "wiki" / "acme1234-acme-corp.md").read_text(encoding="utf-8")
            )[1].strip()
            return _msg(f"{existing}\n\nMerged note from raw.")

        client.messages.create = create

        result = process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=True,
            batch_write=False,
        )

        assert len(merge_calls) == 2  # thinking-only patch + full-echo fallback
        assert result.updated == 1
        assert result.escalated == 0
        assert "Merged note from" in (
            root / "wiki" / "acme1234-acme-corp.md"
        ).read_text(encoding="utf-8")

    def test_batched_write_thinking_only_max_tokens_merge_falls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Issue athenaeum#2110: the DEFAULT ``batch_write=True`` finalize loop
        is its own ``parse_merge_ops_response`` call site (it does not go
        through ``tier3_merge``). A thinking-only ``max_tokens`` batch result
        must take the sync full-echo fallback, not land in ``failed_refs``."""
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "p-thinking-batched", ["Acme Corp shipped a thing.\n"], with_acme=True
        )
        client = _FakeClient(
            _scripted_responder, allow_sync=True, thinking_only_merge=True
        )
        sync_calls: list[dict[str, Any]] = []

        def create(**params: Any) -> Any:
            sync_calls.append(params)
            existing = parse_frontmatter(
                (root / "wiki" / "acme1234-acme-corp.md").read_text(encoding="utf-8")
            )[1].strip()
            return _msg(f"{existing}\n\nMerged note from raw.")

        client.messages.create = create

        result = process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=True,
            batch_write=True,
        )

        assert len(sync_calls) == 1  # the full-echo fallback only
        assert result.updated == 1
        assert result.escalated == 0
        assert not result.failed_refs
        assert "Merged note from" in (
            root / "wiki" / "acme1234-acme-corp.md"
        ).read_text(encoding="utf-8")

    def test_batched_write_thinking_only_max_tokens_create_escalates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Issue athenaeum#2112: the finalize loop's CREATE branch is its own
        ``response_text`` call site beside the merge branch athenaeum#2110
        fixed. A thinking-only ``max_tokens`` create result read the text
        first, so the ``ValueError`` escaped and failed the whole raw file
        (discarding every other action derived for it). It must instead
        escalate that ONE create and let the run finish cleanly.

        Create has no fallback contract behind it, so unlike the merge case
        there is nothing to recover — ``escalated == 1`` with an empty
        ``failed_refs`` is the observable, and the escalation reaches
        ``_pending_questions.md``.
        """
        _patch_uids(monkeypatch)
        root = _seed_root(
            tmp_path, "p-thinking-create", ["WidgetTrunc was mentioned.\n"]
        )
        client = _FakeClient(
            _scripted_responder, allow_sync=False, thinking_only_create=True
        )

        result = process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            sleep=lambda s: None,
            batch_classify=True,
            batch_write=True,
        )

        assert result.created == 0
        assert result.escalated == 1
        assert not result.failed_refs
        questions = (root / "wiki" / "_pending_questions.md").read_text(
            encoding="utf-8"
        )
        assert "WidgetTrunc" in questions
        assert "max_tokens" in questions
        # Seer review on PR athenaeum#2128: the raw file is unlinked at the end of a
        # clean finalize, so the parked observation in the escalation is the
        # only surviving copy of the claim. It must reach the queue, in the
        # fenced ``**Observation**:`` field tier4_escalate renders from the
        # description's post-blank-line tail (athenaeum#2078 AC4).
        assert "**Observation**:" in questions
        assert "Facts about WidgetTrunc." in questions
        assert not (root / "raw" / "sessions" / "20240410T120000Z-aabbccd0.md").exists()


class TestFirstNameOfAnotherPersonInBatch:
    """athenaeum#4511: the batch transport applies the same rule as the single-note one."""

    @pytest.mark.parametrize("registry", [False, True], ids=["tier1", "hint"])
    def test_full_name_without_a_page_is_offered_as_new(
        self, tmp_path: Path, content_reader, caplog: pytest.LogCaptureFixture, registry: bool
    ) -> None:
        root = _seed_root(tmp_path, "k", ["Alex Other joined. Alex Other leads support.\n"])
        page = root / "wiki" / "aaaa0001.md"
        page.write_text(
            "---\nuid: aaaa0001\ntype: person\nname: Alex\n---\n\nBody.\n", encoding="utf-8"
        )
        before = page.read_bytes()
        client = _FakeClient(lambda params: "[]", allow_sync=False)
        caplog.set_level(logging.INFO)

        process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            _store_over(root),
            client,
            FALLBACK_TYPES,
            FALLBACK_TAGS,
            FALLBACK_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            person_registry=PersonRegistry(root / "wiki") if registry else None,
        )

        [[request]] = client.batches.submitted
        prompt = request["params"]["messages"][0]["content"]
        assert "Alex Other" in prompt
        assert "aaaa0001" not in prompt
        skip_list = prompt.partition("## Already matched entities (skip these)")[2]
        assert "alex" not in skip_list.split("##")[0].lower()
        assert page.read_bytes() == before
        assert ("person hint skipped (issue athenaeum#4511)" in caplog.text) == registry
        assert "not counted (issue athenaeum#4511)" in caplog.text

    def test_a_resumed_collect_applies_it_too(
        self, tmp_path: Path, content_reader, caplog: pytest.LogCaptureFixture
    ) -> None:
        root = _seed_root(tmp_path, "k", ["Alex Other joined. Alex Other leads support.\n"])
        page = root / "wiki" / "aaaa0001.md"
        page.write_text(
            "---\nuid: aaaa0001\ntype: person\nname: Alex\n---\n\nBody.\n", encoding="utf-8"
        )
        before = page.read_bytes()
        cache = tmp_path / "cache"
        cache.mkdir()
        client = _FakeClient(lambda params: "[]", allow_sync=False, never_end=True)
        common: dict[str, Any] = {
            "usage": TokenUsage(),
            "config": None,
            "max_api_calls": 100,
            "sleep": lambda seconds: None,
            "cache_dir": cache,
            "person_registry": PersonRegistry(root / "wiki"),
        }
        args = (_store_over(root), client, FALLBACK_TYPES, FALLBACK_TAGS, FALLBACK_ACCESS)

        submitted = process_batch_run(
            discover_raw_files(_store_over(root), reader=content_reader),
            wiki_index(root / "wiki", reader=content_reader),
            *args,
            deadline=time.monotonic() - 1,
            **common,
        )
        assert submitted.in_flight_refs
        client.batches._never_end = False
        caplog.set_level(logging.INFO)
        collected = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader), *args, **common
        )

        assert len(collected.collected_refs) == 1
        assert len(client.batches.submitted) == 1, "no write batch"
        assert page.read_bytes() == before
        assert "T1 match" not in caplog.text
        assert "not counted (issue athenaeum#4511)" in caplog.text
