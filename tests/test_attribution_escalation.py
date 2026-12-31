# SPDX-License-Identifier: Apache-2.0
"""Attribution escalation, the verdict memo and shadow mode (athenaeum#2212).

``docs/design/attribution-verification.md`` §6 to §9 is the normative spec.
This file covers the ESCALATION half of child E; the placement executor it
hands verdicts to is covered in ``tests/test_contact_value_placement.py``.

Every model call is mocked and every fixture is synthetic
(``example.org``/``example.com``). Two deliberate test doubles carry the
load:

- ``_NoCallClient`` raises on ``.messages.create``, so "makes no model call"
  is asserted by construction rather than by counting. What it raises is a
  ``BaseException`` (:class:`_UnexpectedModelCall`), because the two
  fail-closed ``except Exception`` handlers between a test and the client
  would otherwise swallow it and report ``unclear``.
- ``_entry`` / ``_patch_record`` install a SYNTHETIC passing calibration
  record. The shipped one ships ``passes: false`` with ``bins: []`` for
  every class (by design, until a live eval runs), so no above-threshold
  path is reachable through it — which is itself asserted, in
  ``TestShippedRecordIsNotAutoFiling``.

Cases:

- ``TestCalibratedProbability`` — the bin mapping and every documented edge.
- ``TestThresholdForClass`` — record, override, and the ``None`` cases.
- ``TestQuestionClassDrivesModelAndThreshold`` — per-class resolution.
- ``TestSuspectOnly`` — ``pass``/``non-personal`` make no call.
- ``TestMemo`` — a repeat makes none either; a changed sha or model re-asks.
- ``TestHumanQueueTriggers`` — every design §8.1 trigger, one test each,
  plus the two malformed-answer guards.
- ``TestQueueItemContents`` — what the description must name.
- ``TestRawValueNeverReachesPendingQuestions`` — the explicit AC, through a
  real ``tier4_escalate`` write.
- ``TestPlacementHandoff`` — at or above threshold, and the re-check path.
- ``TestNeverGrantsOutreachEligibility`` — end to end from escalation.
- ``TestSuspectJudgementRecord`` — the suspect-file stamp and its
  interaction with ``park_suspect``'s idempotency.
- ``TestReadSuspect`` — the one-way-out read and its fail-closed gate.
- ``TestShadowSweepObserveMode`` — the pipeline hook files nothing and the
  writers' output is byte-identical.
- ``TestLibrarianShadowPhase`` — the wiring, its default-off gate and its
  per-run cap.
"""

from __future__ import annotations

import argparse
import inspect
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import contact_patterns, pii, pii_attribution
from athenaeum.attribution_settings import (
    DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN,
    DEFAULT_ATTRIBUTION_MODE,
    AttributionModeConfigError,
    resolve_attribution_context_window_chars,
    resolve_attribution_escalate,
    resolve_attribution_max_escalations_per_run,
    resolve_attribution_mode,
)
from athenaeum.calibration import (
    ATTRIBUTION_TIER_NAME,
    read_calibration_ledger,
    sample_tier_decision,
)
from athenaeum.cli import main
from athenaeum.decisions import list_pending_decisions
from athenaeum.models import TokenUsage, parse_frontmatter, render_frontmatter
from athenaeum.tiers import tier4_escalate
from tests._settings_modules import settings_modules
from tests.conftest import FakeLLMClient
from tests.store_support import queue_store

EXCLUDED_CONFIG: dict[str, Any] = {"storage": {"mapping": {"pii": "excluded"}}}

#: Issue athenaeum#2219: a config that both clears EXCLUDED_CONFIG's storage
#: mapping AND samples every above-threshold attribution placement.
_FULL_SAMPLE_ATTRIBUTION_CONFIG: dict[str, Any] = {
    **EXCLUDED_CONFIG,
    "librarian": {"audit_sample_rate_attribution": 1.0},
}

_VALUE = "introducer@example.org"
_TARGET_UID = "uid-target"
_TARGET_NAME = "Target Person"
_HOLDER_UID = "uid-holder"
_HOLDER_NAME = "Holder Person"
_MODEL = "synthetic-attribution-model"


# ---------------------------------------------------------------------------
# Doubles and fixture builders
# ---------------------------------------------------------------------------


class _UnexpectedModelCall(BaseException):
    """Raised by :class:`_NoCallClient` when a model call is attempted.

    **Derived from ``BaseException``, not ``Exception``, and that is the
    whole point.** Both layers between a test and the client swallow
    ``Exception`` by design: ``judge_contact_attribution`` wraps the call in
    ``except Exception`` (``# noqa: BLE001 -- fail closed, never raise``,
    design §6.3) and ``escalate_contact_attribution_suspect`` wraps its whole
    body the same way. An ``AssertionError`` raised from inside the client
    is an ``Exception``, so it was caught, logged as "judge call failed", and
    turned into an ``unclear`` judgement — the double reported nothing and
    the test only failed later, on a downstream assertion, if at all.
    ``BaseException`` passes through both fail-closed handlers untouched, so
    the failure is attributed to the unexpected call itself.
    """


class _NoCallClient:
    """Raises if any model call is attempted.

    Shaped like the anthropic client slice ``judge_contact_attribution``
    uses (``client.messages.create``). Asserting "no call" with a double
    that cannot be called is stronger than asserting a call count: a future
    edit that adds a second call site fails here immediately — but only
    because what it raises is a :class:`_UnexpectedModelCall`
    (``BaseException``). See that class for why an ``AssertionError`` here
    was silently swallowed by the fail-closed handlers and bought nothing.
    """

    def __init__(self) -> None:
        self.messages = self

    def create(self, **_kwargs: Any) -> Any:
        raise _UnexpectedModelCall(
            "a model call was made where none was expected"
        )


def _judge_client(**payload: Any) -> FakeLLMClient:
    """A client answering with one strict-JSON judgement payload."""
    return FakeLLMClient(text=json.dumps(payload))


def _entry(
    question_class: str = pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE,
    *,
    signal: str = pii_attribution.SIGNAL_SELF_REPORTED,
    bins: tuple[tuple[float, float, float], ...] = (
        (0.0, 0.5, 0.20),
        (0.5, 0.9, 0.70),
        (0.9, 1.0, 0.98),
    ),
    threshold: float = 0.90,
    passes: bool = True,
    model: str = _MODEL,
) -> pii_attribution.CalibrationEntry:
    return pii_attribution.CalibrationEntry(
        question_class=question_class,
        model=model,
        prompt_sha256="synthetic-prompt-sha",
        signal=signal,
        bins=bins,
        threshold=threshold,
        n_fit=60,
        n_holdout=40,
        holdout_accuracy_above=0.98,
        holdout_wilson_lb=0.95,
        abstain_share=0.18,
        dataset_sha256="synthetic-dataset-sha",
        measured_at="2026-10-31",
        passes=passes,
        ece=0.03,
        auroc=0.81,
    )


def _patch_record(
    monkeypatch: pytest.MonkeyPatch,
    *entries: pii_attribution.CalibrationEntry,
) -> None:
    record = {e.question_class: e for e in entries}
    monkeypatch.setattr(pii_attribution, "load_calibration_record", lambda: record)


def _write_page(
    wiki_root: Path,
    *,
    uid: str,
    name: str,
    type_: str = "person",
    aliases: list[str] | None = None,
) -> Path:
    wiki_root.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {"uid": uid, "name": name, "type": type_}
    if aliases:
        meta["aliases"] = aliases
    path = wiki_root / f"{uid}-{name.lower().replace(' ', '-')}.md"
    path.write_text(render_frontmatter(meta) + "\nSynthetic page.\n", encoding="utf-8")
    return path


def _write_contact_record(
    contacts_root: Path, filename: str, *, uid: str, emails: list[str]
) -> Path:
    contacts_root.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {"uid": uid, "pii": True, "emails": list(emails)}
    path = contacts_root / filename
    path.write_text(
        render_frontmatter(meta) + "\nSynthetic contact record.\n", encoding="utf-8"
    )
    return path


#: Facades the tests of this file opened over their knowledge roots (athenaeum#3919):
#: closed after each test, under the ``cli`` caller a store's writes need.
_OPENED: list[Any] = []


@pytest.fixture(autouse=True)
def _cli_caller():
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    with storage.acting_as(RequestContext.system("cli")):
        yield
        while _OPENED:
            close = getattr(_OPENED.pop(), "close", None)
            if callable(close):
                close()


def _store_over(root: Path, config: dict[str, Any] | None = None) -> Any:
    """An open store over the knowledge root *root*, with *config*'s storage mapping."""
    from athenaeum import storage

    base = dict((config or {}).get("storage") or {})
    facade = storage.open_facade({"storage": {**base, "history": "none"}}, root, create=True)
    _OPENED.append(facade)
    return facade


def _wiki_store(context: pii_attribution.AttributionContext) -> Any:
    """The store ``_context`` opened over *context*'s knowledge root."""
    assert context.store is not None
    return context.store


def _context(
    tmp_path: Path, *, pages: bool = True
) -> pii_attribution.AttributionContext:
    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    if pages:
        _write_page(wiki, uid=_TARGET_UID, name=_TARGET_NAME)
        _write_page(wiki, uid=_HOLDER_UID, name=_HOLDER_NAME, aliases=["H. Person"])
    return pii_attribution.build_attribution_context(
        _store_over(knowledge, EXCLUDED_CONFIG), EXCLUDED_CONFIG
    )


def _suspect_verdict(
    context: pii_attribution.AttributionContext,
    *,
    value: str = _VALUE,
    checks: tuple[pii_attribution.CheckEvidence, ...] | None = None,
    candidates: tuple[str, ...] = (_HOLDER_UID,),
) -> pii_attribution.AttributionVerdict:
    if checks is None:
        checks = (
            pii_attribution.CheckEvidence(
                check_id=pii_attribution.CHECK_D2_HELD_ELSEWHERE, uids=(_HOLDER_UID,)
            ),
        )
    return pii_attribution.AttributionVerdict(
        disposition=pii_attribution.DISPOSITION_SUSPECT,
        checks=checks,
        candidates=candidates,
        value_key=pii_attribution.value_key_for(context, value),
    )


def _escalate(
    context: pii_attribution.AttributionContext,
    verdict: pii_attribution.AttributionVerdict,
    *,
    value: str = _VALUE,
    client: Any = None,
    config: dict[str, Any] | None = None,
    **kwargs: Any,
) -> pii_attribution.EscalationOutcome:
    return pii_attribution.escalate_contact_attribution_suspect(
        context,
        value,
        verdict,
        target_uid=kwargs.pop("target_uid", _TARGET_UID),
        target_name=kwargs.pop("target_name", _TARGET_NAME),
        target_type=kwargs.pop("target_type", "person"),
        source_ref=kwargs.pop("source_ref", "raw/intake/note.md"),
        writer=kwargs.pop("writer", pii_attribution.WRITER_OBSERVED_CONTACT),
        client=client,
        config=config if config is not None else EXCLUDED_CONFIG,
        **kwargs,
    )


def _snapshot(root: Path, *, skip_attribution: bool = True) -> dict[str, bytes]:
    """Byte snapshot of every file under *root*.

    ``skip_attribution`` drops the ``_attribution*`` namespace -- the log,
    the memo and the suspect files. Observe mode is DEFINED as writing
    exactly there (design §4.3, §9.2) and nowhere else, so those paths are
    excluded to make the real assertion ("nothing a writer produced moved")
    testable rather than trivially false.
    """
    out: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if skip_attribution and "_attribution" in rel:
            continue
        out[rel] = path.read_bytes()
    return out


# ---------------------------------------------------------------------------
# B1 -- the calibrated mapping
# ---------------------------------------------------------------------------


class TestCalibratedProbability:
    def test_score_maps_through_its_bin(self) -> None:
        entry = _entry()
        assert pii_attribution.calibrated_probability(entry, 0.1) == 0.20
        assert pii_attribution.calibrated_probability(entry, 0.6) == 0.70
        assert pii_attribution.calibrated_probability(entry, 0.95) == 0.98

    def test_lower_bound_is_inclusive_and_upper_bound_exclusive(self) -> None:
        entry = _entry()
        # 0.5 is the first bin's `hi` AND the second bin's `lo`: it must land
        # in the SECOND bin, which is the only reading under which the
        # design's shared-endpoint bins partition.
        assert pii_attribution.calibrated_probability(entry, 0.5) == 0.70
        assert pii_attribution.calibrated_probability(entry, 0.9) == 0.98

    def test_last_bin_is_closed_at_its_upper_bound(self) -> None:
        entry = _entry()
        assert pii_attribution.calibrated_probability(entry, 1.0) == 0.98

    def test_score_below_the_first_bin_is_unmappable(self) -> None:
        entry = _entry(bins=((0.2, 0.6, 0.5), (0.6, 1.0, 0.9)))
        assert pii_attribution.calibrated_probability(entry, 0.1) == 0.0

    def test_score_above_the_last_bin_is_unmappable(self) -> None:
        entry = _entry(bins=((0.0, 0.4, 0.3),))
        assert pii_attribution.calibrated_probability(entry, 0.9) == 0.0

    def test_score_in_a_gap_between_bins_is_unmappable(self) -> None:
        entry = _entry(bins=((0.0, 0.3, 0.2), (0.7, 1.0, 0.95)))
        assert pii_attribution.calibrated_probability(entry, 0.5) == 0.0

    def test_empty_bins_mean_no_measured_mapping(self) -> None:
        entry = _entry(bins=())
        assert pii_attribution.calibrated_probability(entry, 0.99) == 0.0

    def test_unmappable_can_never_clear_a_real_threshold(self) -> None:
        """The fail-safe property, stated as an assertion rather than prose."""
        entry = _entry(bins=())
        probability = pii_attribution.calibrated_probability(entry, 1.0)
        assert probability == 0.0
        assert probability < _entry().threshold

    def test_class_level_signal_bypasses_the_bins_entirely(self) -> None:
        passing = _entry(signal=pii_attribution.SIGNAL_CLASS_LEVEL, bins=(), passes=True)
        failing = _entry(signal=pii_attribution.SIGNAL_CLASS_LEVEL, bins=(), passes=False)
        # The score is a constant for this signal, so it cannot change the answer.
        assert pii_attribution.calibrated_probability(passing, 0.0) == 1.0
        assert pii_attribution.calibrated_probability(passing, 1.0) == 1.0
        assert pii_attribution.calibrated_probability(failing, 1.0) == 0.0

    def test_non_numeric_score_is_unmappable(self) -> None:
        entry = _entry()
        assert pii_attribution.calibrated_probability(entry, float("nan")) == 0.0

    def test_an_agreement_k3_entry_ignores_a_single_self_reported_score(self) -> None:
        """A bin measured over K=3 agreement is not a map for one call's score.

        Regression for the Sentry finding on the athenaeum#2260 calibration
        record: ``source-context`` ships ``agreement-k3`` bins of
        ``(1.0, 1.0, 1.0)``, and the runtime makes ONE call and feeds the
        model's own ``score`` to the mapping. Without the signal gate a
        self-reported 1.0 read as "all three calls agreed" and cleared a
        threshold of 1.0.
        """
        entry = _entry(
            pii_attribution.QUESTION_CLASS_SOURCE_CONTEXT,
            signal=pii_attribution.SIGNAL_AGREEMENT_K3,
            bins=((1.0, 1.0, 1.0),),
            threshold=1.0,
        )
        assert pii_attribution.calibrated_probability(entry, 1.0) == 0.0
        assert (
            pii_attribution.calibrated_probability(
                entry, 1.0, signal=pii_attribution.SIGNAL_SELF_REPORTED
            )
            == 0.0
        )

    def test_an_agreement_k3_entry_maps_a_score_that_is_an_agreement_share(self) -> None:
        entry = _entry(
            pii_attribution.QUESTION_CLASS_SOURCE_CONTEXT,
            signal=pii_attribution.SIGNAL_AGREEMENT_K3,
            bins=((1.0, 1.0, 1.0),),
            threshold=1.0,
        )
        assert (
            pii_attribution.calibrated_probability(
                entry, 1.0, signal=pii_attribution.SIGNAL_AGREEMENT_K3
            )
            == 1.0
        )

    def test_a_self_reported_entry_ignores_an_agreement_score(self) -> None:
        assert (
            pii_attribution.calibrated_probability(
                _entry(), 0.95, signal=pii_attribution.SIGNAL_AGREEMENT_K3
            )
            == 0.0
        )

    def test_for_class_returns_zero_without_a_valid_entry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(passes=False))
        assert (
            pii_attribution.calibrated_probability_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE, 0.99
            )
            == 0.0
        )

    def test_for_class_maps_through_a_valid_entry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        assert (
            pii_attribution.calibrated_probability_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE, 0.95
            )
            == 0.98
        )


class TestThresholdForClass:
    def test_reads_the_calibration_entry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.93))
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE
            )
            == 0.93
        )

    def test_config_override_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.93))
        config = {"librarian": {"attribution": {"thresholds": {"held-elsewhere": 0.55}}}}
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE, config
            )
            == 0.55
        )

    def test_override_is_per_class(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_record(
            monkeypatch,
            _entry(pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE, threshold=0.93),
            _entry(pii_attribution.QUESTION_CLASS_NAMES_OTHER, threshold=0.91),
        )
        config = {"librarian": {"attribution": {"thresholds": {"names-other": 0.42}}}}
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE, config
            )
            == 0.93
        )
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_NAMES_OTHER, config
            )
            == 0.42
        )

    def test_none_when_no_entry_at_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_record(monkeypatch)
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE
            )
            is None
        )

    def test_a_non_passing_entry_yields_none_not_its_stored_threshold(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `passes: false` row must never auto-file.

        The shipped record carries `threshold: 0.0` with `passes: false`, and
        a 0.0 threshold would clear for every probability -- the exact
        inversion this must not allow.
        """
        _patch_record(monkeypatch, _entry(threshold=0.0, passes=False))
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE
            )
            is None
        )

    def test_malformed_override_is_ignored_not_fatal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.93))
        config = {
            "librarian": {
                "attribution": {"thresholds": {"held-elsewhere": "very confident"}}
            }
        }
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE, config
            )
            == 0.93
        )

    def test_out_of_range_override_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.93))
        config = {"librarian": {"attribution": {"thresholds": {"held-elsewhere": 42}}}}
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE, config
            )
            == 0.93
        )


class TestShippedRecordAutoFilesOnlyPassingClasses:
    """The measured record (athenaeum#2260) auto-files a class only when it
    passes; names-other failed the bar and must stay with a human."""

    def test_names_other_has_no_threshold_and_no_model(self) -> None:
        assert pii_attribution.threshold_for_class("names-other") is None
        assert pii_attribution.recommended_model_for_class("names-other") is None
        assert (
            pii_attribution.calibrated_probability_for_class("names-other", 1.0)
            == 0.0
        )

    def test_passing_classes_carry_their_recorded_model(self) -> None:
        record = pii_attribution.load_calibration_record()
        assert set(record) == set(pii_attribution.QUESTION_CLASSES)
        for question_class, entry in record.items():
            if question_class == "names-other":
                continue
            assert entry.passes is True
            assert pii_attribution.recommended_model_for_class(question_class) == (
                entry.model
            )


@pytest.mark.parametrize(
    ("check_ids", "expected"),
    [
        ((pii_attribution.CHECK_D2_HELD_ELSEWHERE,), "held-elsewhere"),
        ((pii_attribution.CHECK_D4_FAN_OUT,), "held-elsewhere"),
        ((pii_attribution.CHECK_C1_INLINE_ELSEWHERE,), "held-elsewhere"),
        ((pii_attribution.CHECK_C2_LOCAL_PART_NAMES_OTHER,), "names-other"),
        ((pii_attribution.CHECK_C3_SOURCE_CONTEXT,), "source-context"),
        ((pii_attribution.CHECK_D3_NOT_A_PERSON,), "non-person-target"),
        ((pii_attribution.CHECK_D1_ROLE,), "role-unmatched"),
        # Design §6.6: "When several classes fire, the class is the first one
        # in this table's order." Every pair below is deliberately listed
        # with the LOWER-ranked check first, so citation order cannot be
        # what produces the answer.
        (
            (
                pii_attribution.CHECK_D1_ROLE,
                pii_attribution.CHECK_D3_NOT_A_PERSON,
                pii_attribution.CHECK_C3_SOURCE_CONTEXT,
                pii_attribution.CHECK_C2_LOCAL_PART_NAMES_OTHER,
                pii_attribution.CHECK_D2_HELD_ELSEWHERE,
            ),
            "held-elsewhere",
        ),
        (
            (
                pii_attribution.CHECK_D1_ROLE,
                pii_attribution.CHECK_D3_NOT_A_PERSON,
                pii_attribution.CHECK_C3_SOURCE_CONTEXT,
                pii_attribution.CHECK_C2_LOCAL_PART_NAMES_OTHER,
            ),
            "names-other",
        ),
        (
            (
                pii_attribution.CHECK_D1_ROLE,
                pii_attribution.CHECK_D3_NOT_A_PERSON,
                pii_attribution.CHECK_C3_SOURCE_CONTEXT,
            ),
            "source-context",
        ),
        (
            (pii_attribution.CHECK_D1_ROLE, pii_attribution.CHECK_D3_NOT_A_PERSON),
            "non-person-target",
        ),
    ],
)
def test_question_class_table_order(check_ids: tuple[str, ...], expected: str) -> None:
    checks = tuple(pii_attribution.CheckEvidence(check_id=c) for c in check_ids)
    assert pii_attribution.question_class_for(checks) == expected


class TestQuestionClassDrivesModelAndThreshold:
    def test_model_and_threshold_both_resolve_per_class(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(
            monkeypatch,
            _entry(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE,
                model="model-held-elsewhere",
                threshold=0.93,
            ),
            _entry(
                pii_attribution.QUESTION_CLASS_NAMES_OTHER,
                model="model-names-other",
                threshold=0.81,
            ),
        )
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODEL", raising=False)
        held_model, held_sha = pii_attribution.attribution_call_identity(
            pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE, EXCLUDED_CONFIG
        )
        names_model, names_sha = pii_attribution.attribution_call_identity(
            pii_attribution.QUESTION_CLASS_NAMES_OTHER, EXCLUDED_CONFIG
        )
        assert held_model == "model-held-elsewhere"
        assert names_model == "model-names-other"
        # One prompt, so one sha for both classes (design §6.6).
        assert held_sha == names_sha
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE, EXCLUDED_CONFIG
            )
            == 0.93
        )
        assert (
            pii_attribution.threshold_for_class(
                pii_attribution.QUESTION_CLASS_NAMES_OTHER, EXCLUDED_CONFIG
            )
            == 0.81
        )

    def test_the_escalation_calls_the_class_model(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(model="model-held-elsewhere"))
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODEL", raising=False)
        context = _context(tmp_path)
        client = _judge_client(verdict="own", score=0.95)
        outcome = _escalate(context, _suspect_verdict(context), client=client)
        assert client.calls[0]["model"] == "model-held-elsewhere"
        assert outcome.judgement is not None
        assert outcome.judgement.model == "model-held-elsewhere"


# ---------------------------------------------------------------------------
# B3 -- suspect only (issue AC 1)
# ---------------------------------------------------------------------------


class TestSuspectOnly:
    @pytest.mark.parametrize(
        "disposition",
        [pii_attribution.DISPOSITION_PASS, pii_attribution.DISPOSITION_NON_PERSONAL],
    )
    def test_non_suspect_makes_no_model_call(
        self, tmp_path: Path, disposition: str
    ) -> None:
        context = _context(tmp_path)
        verdict = pii_attribution.AttributionVerdict(
            disposition=disposition,
            value_key=pii_attribution.value_key_for(context, _VALUE),
        )
        outcome = _escalate(context, verdict, client=_NoCallClient())
        assert outcome.escalated is False
        assert outcome.judgement is None
        assert outcome.queue_items == ()
        assert outcome.placement is None
        assert disposition in outcome.reason

    def test_non_suspect_writes_nothing_at_all(self, tmp_path: Path) -> None:
        context = _context(tmp_path)
        before = _snapshot(tmp_path, skip_attribution=False)
        verdict = pii_attribution.AttributionVerdict(
            disposition=pii_attribution.DISPOSITION_PASS,
            value_key=pii_attribution.value_key_for(context, _VALUE),
        )
        _escalate(context, verdict, client=_NoCallClient())
        assert _snapshot(tmp_path, skip_attribution=False) == before


# ---------------------------------------------------------------------------
# B2 -- the memo
# ---------------------------------------------------------------------------


class TestMemo:
    def test_memo_path_is_on_the_excluded_surface(self, tmp_path: Path) -> None:
        context = _context(tmp_path)
        path = pii_attribution.default_attribution_memo_path(context.contacts_root)
        assert path.parent == context.contacts_root
        assert path.name == "_attribution_memo.jsonl"
        assert pii_attribution.ATTRIBUTION_MEMO_FILENAME == "_attribution_memo.jsonl"

    def test_key_is_built_from_exactly_the_five_components(self) -> None:
        base = {
            "value_key": "vk",
            "target_uid": "uid-a",
            "source_ref": "raw/x.md",
            "prompt_sha256": "sha",
            "model": "m",
        }
        baseline = pii_attribution.attribution_memo_key(**base)
        for field, changed in (
            ("value_key", "vk2"),
            ("target_uid", "uid-b"),
            ("source_ref", "raw/y.md"),
            ("prompt_sha256", "sha2"),
            ("model", "m2"),
        ):
            assert (
                pii_attribution.attribution_memo_key(**{**base, field: changed})
                != baseline
            ), field

    def test_dict_source_ref_is_key_order_independent(self) -> None:
        a = pii_attribution.attribution_memo_key(
            value_key="vk",
            target_uid="uid-a",
            source_ref={"path": "raw/x.md", "ref": "x"},
            prompt_sha256="sha",
            model="m",
        )
        b = pii_attribution.attribution_memo_key(
            value_key="vk",
            target_uid="uid-a",
            source_ref={"ref": "x", "path": "raw/x.md"},
            prompt_sha256="sha",
            model="m",
        )
        assert a == b

    def test_key_never_contains_the_raw_value(self, tmp_path: Path) -> None:
        context = _context(tmp_path)
        key = pii_attribution.attribution_memo_key(
            value_key=pii_attribution.value_key_for(context, _VALUE),
            target_uid=_TARGET_UID,
            source_ref="raw/x.md",
            prompt_sha256="sha",
            model="m",
        )
        assert _VALUE not in key
        assert "introducer" not in key

    def test_a_repeat_makes_no_model_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        client = _judge_client(verdict="other-known", owner_uid=_HOLDER_UID, score=0.95)
        first = _escalate(context, verdict, client=client)
        assert first.memo_hit is False
        assert len(client.calls) == 1

        second = _escalate(context, verdict, client=_NoCallClient())
        assert second.memo_hit is True
        assert second.judgement is not None
        assert second.judgement.verdict == pii_attribution.JUDGEMENT_OTHER_KNOWN
        assert second.judgement.owner_uid == _HOLDER_UID

    def test_a_changed_prompt_sha_re_asks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        client = _judge_client(verdict="own", score=0.95)
        _escalate(context, verdict, client=client)
        assert len(client.calls) == 1

        monkeypatch.setattr(
            pii_attribution,
            "CONTACT_ATTRIBUTION_JUDGE_SYSTEM",
            pii_attribution.CONTACT_ATTRIBUTION_JUDGE_SYSTEM + "\nAn edited instruction.\n",
        )
        outcome = _escalate(context, verdict, client=client)
        assert outcome.memo_hit is False
        assert len(client.calls) == 2

    def test_a_changed_model_re_asks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        client = _judge_client(verdict="own", score=0.95)
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", "model-one")
        _escalate(context, verdict, client=client)
        assert len(client.calls) == 1

        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", "model-two")
        outcome = _escalate(context, verdict, client=client)
        assert outcome.memo_hit is False
        assert len(client.calls) == 2
        assert client.calls[1]["model"] == "model-two"

    def test_a_malformed_line_is_skipped_not_fatal(self, tmp_path: Path) -> None:
        context = _context(tmp_path)
        path = pii_attribution.default_attribution_memo_path(context.contacts_root)
        good = {
            "key": "k-good",
            "verdict": "own",
            "score": 0.5,
            "model": "m",
            "prompt_sha256": "s",
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "not json at all\n"
            + json.dumps(["a", "list", "not", "an", "object"])
            + "\n"
            + json.dumps({"verdict": "own"})  # keyless
            + "\n"
            + json.dumps({"key": "k-bad", "verdict": "not-a-verdict"})
            + "\n"
            + json.dumps(good)
            + "\n",
            encoding="utf-8",
        )
        entries = pii_attribution.read_attribution_memo(path)
        assert set(entries) == {"k-good"}

    def test_last_write_wins_on_a_duplicate_key(self, tmp_path: Path) -> None:
        context = _context(tmp_path)
        path = pii_attribution.default_attribution_memo_path(context.contacts_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"key": "k", "verdict": "own", "score": 0.1})
            + "\n"
            + json.dumps({"key": "k", "verdict": "other-unknown", "score": 0.9})
            + "\n",
            encoding="utf-8",
        )
        entries = pii_attribution.read_attribution_memo(path)
        assert entries["k"].verdict == pii_attribution.JUDGEMENT_OTHER_UNKNOWN
        assert entries["k"].score == 0.9

    def test_missing_memo_reads_as_empty(self, tmp_path: Path) -> None:
        assert pii_attribution.read_attribution_memo(tmp_path / "nope.jsonl") == {}

    def test_memo_row_stores_the_value_key_not_the_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        _escalate(context, verdict, client=_judge_client(verdict="own", score=0.95))
        rows = [
            json.loads(line)
            for line in pii_attribution.default_attribution_memo_path(context.contacts_root)
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        assert rows
        for row in rows:
            assert row["value_key"] == verdict.value_key
            assert "value" not in row


class TestFailClosedUnclearIsNotMemoised:
    """Issue athenaeum#2212 — a transient failure must not be permanent.

    ``unclear`` is the fail-closed verdict for an API error, an unparseable
    response, an out-of-vocabulary verdict and a missing client (design
    §6.3). Memoising one suppressed re-asking that whole ``(value_key,
    target_uid, source_ref, prompt_sha256, model)`` identity forever, so a
    single 429 parked the item with a human and no retry could ever reach
    it.
    """

    def _memo_rows(self, context: pii_attribution.AttributionContext) -> list[dict]:
        path = pii_attribution.default_attribution_memo_path(context.contacts_root)
        if not path.is_file():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_a_failed_call_records_no_memo_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=FakeLLMClient(raises=RuntimeError("provider returned 529")),
        )
        assert outcome.judgement is not None
        assert outcome.judgement.verdict == pii_attribution.JUDGEMENT_UNCLEAR
        assert self._memo_rows(context) == []

    def test_a_transient_failure_then_a_success_re_asks_and_records(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The whole point: the way back exists.

        The first call raises (the judge's own ``except Exception`` turns it
        into the fail-closed ``unclear`` -- a retried 429/529 arrives at the
        identical handler after ``with_retry`` gives up). The second must
        re-ask the SAME question and record the real verdict; the third must
        then cost nothing.
        """
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        attempts: list[int] = []

        def _responder(**_kwargs: Any) -> str:
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("provider returned 529")
            return json.dumps(
                {"verdict": "other-known", "owner_uid": _HOLDER_UID, "score": 0.95}
            )

        client = FakeLLMClient(responder=_responder)

        first = _escalate(context, verdict, client=client)
        assert first.memo_hit is False
        assert first.judgement is not None
        assert first.judgement.verdict == pii_attribution.JUDGEMENT_UNCLEAR
        assert self._memo_rows(context) == []

        second = _escalate(context, verdict, client=client)
        assert second.memo_hit is False  # re-asked, not suppressed
        assert second.judgement is not None
        assert second.judgement.verdict == pii_attribution.JUDGEMENT_OTHER_KNOWN
        assert second.judgement.owner_uid == _HOLDER_UID
        assert len(attempts) == 2
        assert [r["verdict"] for r in self._memo_rows(context)] == ["other-known"]

        # The real verdict IS memoised: a third ask makes no call at all.
        third = _escalate(context, verdict, client=_NoCallClient())
        assert third.memo_hit is True
        assert third.judgement is not None
        assert third.judgement.verdict == pii_attribution.JUDGEMENT_OTHER_KNOWN

    def test_a_real_verdict_is_still_memoised_and_makes_no_second_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        client = _judge_client(verdict="own", score=0.95)
        _escalate(context, verdict, client=client)
        assert [r["verdict"] for r in self._memo_rows(context)] == ["own"]
        second = _escalate(context, verdict, client=_NoCallClient())
        assert second.memo_hit is True
        assert len(client.calls) == 1

    def test_an_unclear_the_model_evidenced_is_memoised(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A genuine model ``unclear`` is distinguishable when it carries any
        payload-derived field -- ``judge_contact_attribution``'s fail-closed
        path cannot produce one."""
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        client = _judge_client(
            verdict="unclear", score=0.0, quote="could be either of them"
        )
        first = _escalate(context, verdict, client=client)
        assert first.judgement is not None
        assert first.judgement.verdict == pii_attribution.JUDGEMENT_UNCLEAR
        assert [r["verdict"] for r in self._memo_rows(context)] == ["unclear"]
        second = _escalate(context, verdict, client=_NoCallClient())
        assert second.memo_hit is True

    def test_a_bare_unclear_is_treated_as_a_failure_and_re_asked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Byte-indistinguishable from ``_unclear()``, so it re-asks: one
        extra call beats a permanently unreachable parked item."""
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        client = _judge_client(verdict="unclear", score=0.0)
        _escalate(context, verdict, client=client)
        assert self._memo_rows(context) == []
        second = _escalate(context, verdict, client=client)
        assert second.memo_hit is False
        assert len(client.calls) == 2

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"verdict": "own", "score": 0.0}, True),
            ({"verdict": "other-unknown", "score": 0.0}, True),
            ({"verdict": "unclear", "score": 0.0}, False),
            ({"verdict": "unclear", "score": 0.4}, True),
            ({"verdict": "unclear", "quote": "an excerpt"}, True),
            ({"verdict": "unclear", "owner_uid": _HOLDER_UID}, True),
            ({"verdict": "unclear", "alias_relation": "shared"}, True),
        ],
        ids=[
            "own-is-an-answer",
            "other-unknown-is-an-answer",
            "bare-unclear-is-a-failure",
            "unclear-with-score",
            "unclear-with-quote",
            "unclear-with-owner-uid",
            "unclear-with-alias-relation",
        ],
    )
    def test_the_discriminator(self, kwargs: dict, expected: bool) -> None:
        judgement = pii_attribution.AttributionJudgement(**kwargs)
        assert pii_attribution.is_memoisable_judgement(judgement) is expected

    def test_the_fail_closed_shape_is_exactly_what_the_judge_returns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pins the discriminator to the judge's OWN fail-closed output rather
        than to a transcription of it, for all four design §6.3 paths."""
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        question = pii_attribution.build_attribution_question(
            context,
            _VALUE,
            _suspect_verdict(context),
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            target_type="person",
            source_ref="raw/intake/note.md",
        )
        clients: list[Any] = [
            None,  # no client
            FakeLLMClient(raises=RuntimeError("api error")),
            FakeLLMClient(text="not json at all"),
            FakeLLMClient(text=json.dumps({"verdict": "obliterate"})),
        ]
        for client in clients:
            judgement = pii_attribution.judge_contact_attribution(
                question, client, EXCLUDED_CONFIG
            )
            assert judgement.verdict == pii_attribution.JUDGEMENT_UNCLEAR
            assert pii_attribution.is_memoisable_judgement(judgement) is False


# ---------------------------------------------------------------------------
# B3 -- the human queue
# ---------------------------------------------------------------------------


class TestHumanQueueTriggers:
    def _queued(self, outcome: pii_attribution.EscalationOutcome) -> str:
        assert outcome.escalated is True
        assert len(outcome.queue_items) == 1
        assert outcome.queue_items[0].conflict_type == "ambiguous"
        return outcome.queue_items[0].description

    def test_below_threshold(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.90))
        context = _context(tmp_path)
        # score 0.6 -> the middle bin -> calibrated 0.70 < 0.90.
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.6),
        )
        assert outcome.calibrated_p == 0.70
        assert outcome.threshold == 0.90
        assert outcome.above_threshold is False
        assert outcome.placement is None
        assert "below this class's threshold" in self._queued(outcome)

    def test_unclear_verdict(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="unclear", score=0.0),
        )
        assert outcome.judgement is not None
        assert outcome.judgement.verdict == pii_attribution.JUDGEMENT_UNCLEAR
        assert "unclear" in self._queued(outcome)

    def test_a_failed_call(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=FakeLLMClient(raises=RuntimeError("provider is down")),
        )
        assert outcome.judgement is not None
        assert outcome.judgement.verdict == pii_attribution.JUDGEMENT_UNCLEAR
        assert "the call failed" in self._queued(outcome)

    def test_no_client_at_all(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        outcome = _escalate(context, _suspect_verdict(context), client=None)
        assert outcome.judgement is not None
        assert outcome.judgement.verdict == pii_attribution.JUDGEMENT_UNCLEAR
        self._queued(outcome)

    def test_no_valid_calibration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch)  # an empty record: no entry for any class
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=1.0),
        )
        assert outcome.threshold is None
        assert "no valid calibration record" in self._queued(outcome)

    def test_alias_with_no_relation_never_reaches_the_executor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`place_contact_value` RAISES on this; it must not get the chance.

        `judge_contact_attribution` nulls an out-of-vocabulary relation, so
        a model answering `alias` with a relation it invented produces
        exactly this shape.
        """
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(
                verdict="alias", alias_relation="not-a-real-relation", score=1.0
            ),
        )
        assert outcome.judgement is not None
        assert outcome.judgement.alias_relation is None
        assert outcome.placement is None
        assert "no valid identifier relation" in self._queued(outcome)

    @pytest.mark.parametrize("verdict", ["other-known", "same-entity"])
    def test_owner_bearing_verdict_with_no_owner_uid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict=verdict, score=1.0),
        )
        assert outcome.placement is None
        assert "without naming an" in self._queued(outcome)

    def test_a_single_self_reported_1_0_on_an_agreement_k3_class_does_not_auto_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Sentry finding on the athenaeum#2260 record, end to end.

        ``source-context`` is calibrated on agreement over K=3 calls; the
        escalation makes one call and gets a self-reported ``score``. A
        self-reported 1.0 must not be read as unanimous agreement, so the
        item goes to a human even though the bins and the threshold are
        both 1.0.
        """
        _patch_record(
            monkeypatch,
            _entry(
                pii_attribution.QUESTION_CLASS_SOURCE_CONTEXT,
                signal=pii_attribution.SIGNAL_AGREEMENT_K3,
                bins=((1.0, 1.0, 1.0),),
                threshold=1.0,
            ),
        )
        context = _context(tmp_path)
        verdict = _suspect_verdict(
            context,
            checks=(
                pii_attribution.CheckEvidence(
                    check_id=pii_attribution.CHECK_C3_SOURCE_CONTEXT, label="label:from"
                ),
            ),
        )
        outcome = _escalate(
            context,
            verdict,
            client=_judge_client(verdict="other-known", owner_uid=_HOLDER_UID, score=1.0),
            apply=True,
        )
        assert outcome.question_class == pii_attribution.QUESTION_CLASS_SOURCE_CONTEXT
        assert outcome.calibrated_p == 0.0
        assert outcome.above_threshold is False
        assert outcome.placement is None
        assert "below this class's threshold" in self._queued(outcome)

    def test_the_recheck_returning_suspect(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Design §7.2: it goes to the queue and never back to the model."""
        _patch_record(monkeypatch, _entry(threshold=0.5))
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        _write_page(wiki, uid=_TARGET_UID, name=_TARGET_NAME)
        _write_page(wiki, uid=_HOLDER_UID, name=_HOLDER_NAME)
        _write_page(wiki, uid="uid-third", name="Third Person")
        contacts = knowledge / "excluded"
        # Two OTHER uids already hold the value, so the re-check against the
        # owner fires D2 and D4 and answers `suspect`.
        _write_contact_record(contacts, "holder.md", uid=_HOLDER_UID, emails=[_VALUE])
        _write_contact_record(contacts, "third.md", uid="uid-third", emails=[_VALUE])
        context = pii_attribution.build_attribution_context(
            _store_over(knowledge, EXCLUDED_CONFIG), EXCLUDED_CONFIG
        )
        verdict = _suspect_verdict(context)
        outcome = _escalate(
            context,
            verdict,
            client=_judge_client(verdict="other-known", owner_uid="uid-third", score=1.0),
            apply=True,
        )
        assert outcome.above_threshold is True
        assert outcome.placement is not None
        assert outcome.placement.outcome == pii.PLACEMENT_QUEUED
        assert "re-check returned 'suspect'" in self._queued(outcome)

    def test_an_internal_failure_degrades_to_the_queue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Never raises: design §6.3's fail-closed rule, for ANY failure."""
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("the memo disk is on fire")

        monkeypatch.setattr(pii_attribution, "memo_lookup", _boom)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=1.0),
        )
        assert outcome.escalated is True
        assert "the escalation itself failed" in self._queued(outcome)


class TestQueueItemContents:
    def _item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[pii_attribution.EscalationOutcome, str]:
        _patch_record(monkeypatch, _entry(threshold=0.99))
        context = _context(tmp_path)
        verdict = _suspect_verdict(
            context,
            checks=(
                pii_attribution.CheckEvidence(
                    check_id=pii_attribution.CHECK_D2_HELD_ELSEWHERE, uids=(_HOLDER_UID,)
                ),
                pii_attribution.CheckEvidence(
                    check_id=pii_attribution.CHECK_C2_LOCAL_PART_NAMES_OTHER,
                    uids=(_HOLDER_UID,),
                ),
            ),
        )
        outcome = _escalate(
            context,
            verdict,
            client=_judge_client(verdict="other-known", owner_uid=_HOLDER_UID, score=0.6),
        )
        assert len(outcome.queue_items) == 1
        return outcome, outcome.queue_items[0].description

    def test_names_the_target_by_name_and_uid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _outcome, description = self._item(tmp_path, monkeypatch)
        assert f"{_TARGET_NAME} (uid={_TARGET_UID})" in description

    def test_names_the_holders_by_name_and_uid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _outcome, description = self._item(tmp_path, monkeypatch)
        assert f"{_HOLDER_NAME} (uid={_HOLDER_UID})" in description
        assert "Other uids holding or naming the value:" in description

    def test_names_the_candidates_by_name_and_uid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context(tmp_path)
        _patch_record(monkeypatch, _entry(threshold=0.99))
        verdict = _suspect_verdict(
            context,
            checks=(
                pii_attribution.CheckEvidence(
                    check_id=pii_attribution.CHECK_C2_LOCAL_PART_NAMES_OTHER,
                    uids=(_HOLDER_UID,),
                ),
            ),
            candidates=(_HOLDER_UID,),
        )
        outcome = _escalate(
            context, verdict, client=_judge_client(verdict="own", score=0.6)
        )
        description = outcome.queue_items[0].description
        assert (
            f"Candidate owners the evidence points at: {_HOLDER_NAME} (uid={_HOLDER_UID})"
            in description
        )

    def test_names_the_fired_checks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _outcome, description = self._item(tmp_path, monkeypatch)
        assert "Checks that fired: D2, C2" in description

    def test_names_the_verdict_and_the_calibrated_probability(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outcome, description = self._item(tmp_path, monkeypatch)
        assert "Model verdict: other-known" in description
        assert f"(owner {_HOLDER_UID})" in description
        assert outcome.calibrated_p == 0.70
        assert "Calibrated probability: 0.700" in description
        assert "class threshold: 0.990" in description

    def test_carries_the_suspect_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outcome, description = self._item(tmp_path, monkeypatch)
        expected = pii_attribution.suspect_id_for(
            pii_attribution.value_key_for(_context(tmp_path), _VALUE), _TARGET_UID
        )
        assert outcome.suspect_id == expected
        assert f"Suspect id: {expected}" in description
        assert f"athenaeum attribution show {expected}" in description

    def test_shows_the_value_masked_in_the_description_and_the_entity_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outcome, description = self._item(tmp_path, monkeypatch)
        masked = pii.mask_contact_address(_VALUE)
        assert masked in description
        assert _VALUE not in description
        assert masked in outcome.queue_items[0].entity_name
        assert _VALUE not in outcome.queue_items[0].entity_name

    def test_names_the_originating_writer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _outcome, description = self._item(tmp_path, monkeypatch)
        assert f"writer: {pii_attribution.WRITER_OBSERVED_CONTACT}" in description


class TestSourceExcerpt:
    """Design §6.2: "a window ... around each occurrence of the value"."""

    def _question(
        self, tmp_path: Path, source_ref: Any
    ) -> pii_attribution.AttributionQuestion:
        context = _context(tmp_path)
        return pii_attribution.build_attribution_question(
            context,
            _VALUE,
            _suspect_verdict(context),
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            target_type="person",
            source_ref=source_ref,
        )

    def test_a_window_around_the_occurrence(self, tmp_path: Path) -> None:
        source = tmp_path / "note.md"
        source.write_text(
            "A" * 500 + f"\nReferred by {_VALUE} at the conference.\n" + "B" * 500,
            encoding="utf-8",
        )
        question = self._question(tmp_path, str(source))
        assert question.source_excerpt is not None
        assert _VALUE in question.source_excerpt
        assert "Referred by" in question.source_excerpt
        # Bounded by the KNOB, not by a slack magic number: one window is at
        # most `context_window_chars` each side of the occurrence plus the
        # value itself. The file is 1000+ chars, so a regression that returned
        # it whole would have passed a `< 700` bound for the wrong reason.
        window = resolve_attribution_context_window_chars(None)
        assert window == 200
        assert len(question.source_excerpt) <= 2 * window + len(_VALUE)

    def test_overlapping_windows_are_merged_once(self, tmp_path: Path) -> None:
        source = tmp_path / "note.md"
        source.write_text(f"cc: {_VALUE} and again {_VALUE}\n", encoding="utf-8")
        question = self._question(tmp_path, str(source))
        assert question.source_excerpt is not None
        assert question.source_excerpt.count("\n...\n") == 0
        # MERGED, not deduplicated: the separator's absence alone would also
        # pass if the second occurrence were dropped entirely.
        assert question.source_excerpt.count(_VALUE) == 2
        assert "and again" in question.source_excerpt

    def test_distant_occurrences_are_separate_windows(self, tmp_path: Path) -> None:
        source = tmp_path / "note.md"
        source.write_text(
            f"first {_VALUE}\n" + "X" * 2000 + f"\nsecond {_VALUE}\n", encoding="utf-8"
        )
        question = self._question(tmp_path, str(source))
        assert question.source_excerpt is not None
        assert "\n...\n" in question.source_excerpt

    @pytest.mark.parametrize("source_ref", [None, "raw/does/not/exist.md", {}])
    def test_no_resolvable_source_yields_no_excerpt(
        self, tmp_path: Path, source_ref: Any
    ) -> None:
        assert self._question(tmp_path, source_ref).source_excerpt is None

    def test_a_source_the_value_is_absent_from_yields_no_excerpt(
        self, tmp_path: Path
    ) -> None:
        """C3's own "the value is absent from it" branch: there is no window
        around an occurrence that does not exist, and inventing one would
        hand the judge text with no established relation to the value."""
        source = tmp_path / "note.md"
        source.write_text("No addresses in this note at all.\n", encoding="utf-8")
        assert self._question(tmp_path, str(source)).source_excerpt is None

    def test_the_excerpt_is_fenced_in_the_prompt_not_here(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fencing happens ONCE, at the prompt-assembly site that already
        owns it -- double-fencing would nest delimiters inside a fence."""
        _patch_record(monkeypatch, _entry())
        source = tmp_path / "note.md"
        source.write_text(f"Referred by {_VALUE}.\n", encoding="utf-8")
        context = _context(tmp_path)
        client = _judge_client(verdict="own", score=0.5)
        _escalate(
            context,
            _suspect_verdict(context),
            client=client,
            source_ref=str(source),
        )
        sent = client.calls[0]["messages"][0]["content"]
        assert sent.count("<source_excerpt") == 1
        assert "Referred by" in sent

    def test_a_dict_source_ref_resolves_through_its_path_key(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "note.md"
        source.write_text(f"cc: {_VALUE}\n", encoding="utf-8")
        question = self._question(tmp_path, {"path": str(source), "ref": "note"})
        assert question.source_excerpt is not None
        assert _VALUE in question.source_excerpt


class TestRawValueNeverReachesPendingQuestions:
    """The explicit AC, through a REAL ``tier4_escalate`` write.

    Asserting on the ``EscalationItem`` alone would not settle it: the raw
    value must be absent from the file ``_pending_questions.md`` actually
    ends up holding, after whatever rendering ``tier4_escalate`` applies.
    """

    def _render(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
        _patch_record(monkeypatch, _entry(threshold=0.99))
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="other-known", owner_uid=_HOLDER_UID, score=0.6),
        )
        assert outcome.queue_items
        pending = tmp_path / "knowledge" / "wiki" / "_pending_questions.md"
        tier4_escalate(list(outcome.queue_items), pending, store=queue_store(pending))
        return pending.read_text(encoding="utf-8")

    def test_the_raw_value_is_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        text = self._render(tmp_path, monkeypatch)
        assert _VALUE not in text
        assert "introducer@" not in text

    def test_the_masked_form_is_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Weak BY CONSTRUCTION, and kept only as a readable statement of
        intent: it applies the same ``mask_contact_address`` helper production
        applies, so it survives any change to the masking rule.
        ``test_the_block_still_identifies_the_value_to_a_human`` below
        hardcodes the expected masked form and is the LOAD-BEARING assertion
        of this property; change that one when the masking changes.
        """
        text = self._render(tmp_path, monkeypatch)
        assert pii.mask_contact_address(_VALUE) in text

    def test_the_pii_scanner_finds_no_inline_address_in_the_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Stronger than a substring check: the masked form must not itself
        be detectable as a fresh inline contact token by the very scanner
        the wiki is protected with."""
        text = self._render(tmp_path, monkeypatch)
        assert contact_patterns.find_inline_emails(text) == []

    def test_the_block_still_identifies_the_value_to_a_human(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        text = self._render(tmp_path, monkeypatch)
        assert "i***@example.org" in text


# ---------------------------------------------------------------------------
# B3 -- the placement handoff
# ---------------------------------------------------------------------------


class TestPlacementHandoff:
    def test_at_threshold_reaches_the_executor_in_observe_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.95),
        )
        # calibrated 0.98 == threshold 0.98 -> "at or above".
        assert outcome.calibrated_p == 0.98
        assert outcome.above_threshold is True
        assert outcome.queue_items == ()
        assert outcome.placement is not None
        assert outcome.placement.outcome == pii.PLACEMENT_PROPOSED
        assert outcome.placement.placed_uid == _TARGET_UID
        assert outcome.placement.field == "emails"

    def test_apply_mode_files_with_the_model_provenance(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.95),
            apply=True,
        )
        assert outcome.placement is not None
        assert outcome.placement.outcome == pii.PLACEMENT_FILED
        assert outcome.placement.path is not None
        meta, _ = parse_frontmatter(outcome.placement.path.read_text(encoding="utf-8"))
        source = meta["field_sources"]["emails"][0]["source"]
        assert source["type"] == "attribution"
        assert source["decided_by"] == "model"
        assert source["writer"] == pii_attribution.WRITER_RE_ATTRIBUTION
        assert source["original_target"] == _TARGET_UID
        assert source["calibrated_p"] == 0.98
        assert source["model"] == _MODEL
        assert source["prompt_sha256"]

    def test_same_entity_proposes_a_merge_and_writes_no_contact_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        before = _snapshot(tmp_path)
        calls: list[dict[str, Any]] = []

        def _proposer(**kwargs: Any) -> None:
            calls.append(kwargs)

        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(
                verdict="same-entity", owner_uid=_HOLDER_UID, score=0.95
            ),
            apply=True,
            propose_merge=_proposer,
        )
        assert outcome.placement is not None
        assert outcome.placement.outcome == pii.PLACEMENT_MERGE_PROPOSED
        assert len(calls) == 1
        assert outcome.merge_proposal is not None
        assert outcome.merge_proposal.owner_uid == _HOLDER_UID
        assert outcome.merge_proposal.target_uid == _TARGET_UID
        # The rationale an adapter may render carries only the masked value.
        assert pii.mask_contact_address(_VALUE) in outcome.merge_proposal.rationale
        assert _VALUE not in outcome.merge_proposal.rationale
        assert _snapshot(tmp_path) == before

    def test_same_entity_with_no_proposer_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        before = _snapshot(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(
                verdict="same-entity", owner_uid=_HOLDER_UID, score=0.95
            ),
            apply=True,
        )
        assert outcome.placement is not None
        assert outcome.placement.outcome == pii.PLACEMENT_SKIPPED
        assert outcome.merge_proposal is None
        assert _snapshot(tmp_path) == before

    def test_other_unknown_stays_parked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        pii_attribution.park_suspect(
            context,
            _VALUE,
            verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=True,
        )
        outcome = _escalate(
            context,
            verdict,
            client=_judge_client(verdict="other-unknown", score=0.95),
            apply=True,
        )
        assert outcome.placement is not None
        assert outcome.placement.outcome == pii.PLACEMENT_PARKED
        suspect = pii_attribution.read_suspect(context.contacts_root, outcome.suspect_id)
        assert suspect is not None
        assert suspect.judgement is not None
        assert suspect.judgement["verdict"] == pii_attribution.JUDGEMENT_OTHER_UNKNOWN

    def test_the_escalation_logs_the_proposal_with_its_calibrated_probability(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.95),
        )
        rows = [
            json.loads(line)
            for line in pii_attribution.default_attribution_log_path(context.contacts_root)
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        escalations = [
            r
            for r in rows
            if r.get("kind") == pii_attribution.ATTRIBUTION_LOG_KIND_ESCALATION
        ]
        assert len(escalations) == 1
        row = escalations[0]
        assert row["placement"] == pii.PLACEMENT_PROPOSED
        assert row["calibrated_p"] == 0.98
        assert row["threshold"] == 0.98
        assert row["above_threshold"] is True
        assert row["question_class"] == pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE
        assert row["mode"] == "observe"
        assert row["value_key"] == _suspect_verdict(context).value_key
        assert outcome.judgement is not None
        assert row["model"] == outcome.judgement.model

    def test_the_escalation_log_row_carries_no_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.95),
        )
        text = pii_attribution.default_attribution_log_path(
            context.contacts_root
        ).read_text(encoding="utf-8")
        assert _VALUE not in text
        assert contact_patterns.find_inline_emails(text) == []


class TestNeverGrantsOutreachEligibility:
    """Design §3: a model never grants outreach eligibility.

    Lane A asserts this at the executor. This asserts it END TO END from the
    escalation, for every verdict that writes -- the path a real run takes.
    """

    @pytest.mark.parametrize(
        ("judge_payload", "expected_field"),
        [
            ({"verdict": "own", "score": 0.95}, "emails"),
            (
                {"verdict": "other-known", "owner_uid": _HOLDER_UID, "score": 0.95},
                "emails",
            ),
            (
                {"verdict": "alias", "alias_relation": "role-inbox", "score": 0.95},
                "alt_emails",
            ),
        ],
    )
    def test_no_placement_writes_observed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        judge_payload: dict[str, Any],
        expected_field: str,
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(**judge_payload),
            apply=True,
        )
        assert outcome.placement is not None
        assert outcome.placement.outcome == pii.PLACEMENT_FILED
        assert outcome.placement.field == expected_field
        assert outcome.placement.usage_class == pii.USAGE_CLASS_UNCLASSIFIED
        assert outcome.placement.path is not None
        meta, _ = parse_frontmatter(outcome.placement.path.read_text(encoding="utf-8"))
        entries = meta.get(pii.CONTACT_CLASSIFICATION_FIELD) or []
        assert entries
        # The POSITIVE form: a bogus third usage class passes `!= observed`.
        for entry in entries:
            assert entry.get("usage_class") == pii.USAGE_CLASS_UNCLASSIFIED
        assert (
            pii.classification_for_value(meta, _VALUE).usage_class
            == pii.USAGE_CLASS_UNCLASSIFIED
        )

    def test_no_file_anywhere_on_the_surface_records_observed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.95),
            apply=True,
        )
        # PARSED, not a substring of rendered YAML: a quoting or flow-style
        # change would void a `"usage_class: observed" not in text` check
        # silently, and this is a security invariant. Asserted in the
        # POSITIVE form (every entry IS `unclassified`) for the same reason
        # the placement-file twin is -- a bogus third class passes a `!=`.
        seen = 0
        for path in sorted(context.contacts_root.rglob("*.md")):
            meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
            for entry in pii.contact_classification_entries(
                meta if isinstance(meta, dict) else {}
            ):
                seen += 1
                assert entry.get("usage_class") == pii.USAGE_CLASS_UNCLASSIFIED
            for identifier in pii.identifiers_on_record(
                meta if isinstance(meta, dict) else {}
            ):
                assert (
                    pii.is_outreach_eligible(
                        meta if isinstance(meta, dict) else {}, identifier
                    )
                    is False
                )
        assert seen, "no classification entry was examined; the sweep was vacuous"


# ---------------------------------------------------------------------------
# B3 -- the suspect-file judgement record
# ---------------------------------------------------------------------------


class TestSuspectJudgementRecord:
    def _parked(
        self, tmp_path: Path
    ) -> tuple[
        pii_attribution.AttributionContext, pii_attribution.AttributionVerdict, Path
    ]:
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        path = pii_attribution.park_suspect(
            context,
            _VALUE,
            verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=True,
        )
        return context, verdict, path

    def test_records_the_judgement_additively(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.99))
        context, verdict, path = self._parked(tmp_path)
        before, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        _escalate(
            context,
            verdict,
            client=_judge_client(verdict="other-unknown", score=0.6),
        )
        after, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        # Nothing park_suspect wrote was dropped or reordered.
        assert list(after)[: len(before)] == list(before)
        for key in before:
            if key != "updated_at":
                assert after[key] == before[key]
        assert after["judgement"]["verdict"] == pii_attribution.JUDGEMENT_OTHER_UNKNOWN
        assert after["judgement"]["calibrated_p"] == 0.70
        assert after["judgement"]["threshold"] == 0.99
        assert (
            after["judgement"]["question_class"]
            == pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE
        )

    def test_a_re_park_carries_the_judgement_forward(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.99))
        context, verdict, path = self._parked(tmp_path)
        _escalate(context, verdict, client=_judge_client(verdict="own", score=0.6))
        pii_attribution.park_suspect(
            context,
            _VALUE,
            verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=True,
        )
        meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        assert meta["judgement"]["verdict"] == pii_attribution.JUDGEMENT_OWN

    def test_an_unchanged_re_park_still_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``park_suspect``'s idempotency property, preserved."""
        _patch_record(monkeypatch, _entry(threshold=0.99))
        context, verdict, path = self._parked(tmp_path)
        _escalate(context, verdict, client=_judge_client(verdict="own", score=0.6))
        before = path.read_bytes()
        mtime = path.stat().st_mtime_ns
        pii_attribution.park_suspect(
            context,
            _VALUE,
            verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=True,
        )
        assert path.read_bytes() == before
        assert path.stat().st_mtime_ns == mtime

    def test_re_recording_the_same_judgement_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The compare-EXCLUDING-``at`` branch, with two different ``at``s.

        ``store.now_iso`` is second-precision, so two back-to-back calls
        render identical bytes and the earlier ``if new_text == text``
        short-circuit fires -- which left
        ``record_suspect_judgement``'s own idempotency logic (the comparison
        that drops the judgement's timestamp before comparing) never
        executed. The clock is stepped here so the rendered bytes genuinely
        differ and that branch is what has to hold the property.
        """
        _patch_record(monkeypatch, _entry(threshold=0.99))
        context, verdict, path = self._parked(tmp_path)
        judgement = pii_attribution.AttributionJudgement(
            verdict=pii_attribution.JUDGEMENT_OWN, score=0.6, model="m", prompt_sha256="s"
        )
        stamps = iter(["2026-10-31T09:00:00Z", "2026-10-31T09:00:01Z"])
        monkeypatch.setattr(pii_attribution, "now_iso", lambda: next(stamps))

        def _record() -> Path | None:
            return pii_attribution.record_suspect_judgement(
                context,
                suspect_id=path.stem,
                question_class=pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE,
                judgement=judgement,
                calibrated_p=0.7,
                threshold=0.99,
            )

        _record()
        before = path.read_bytes()
        mtime = path.stat().st_mtime_ns
        assert b"2026-10-31T09:00:00Z" in before  # the first `at` landed

        _record()

        # The second call rendered DIFFERENT bytes (a later `at`), so the
        # byte-equality short-circuit cannot be what spared the file.
        assert path.read_bytes() == before
        assert path.stat().st_mtime_ns == mtime
        assert b"2026-10-31T09:00:01Z" not in path.read_bytes()

    def test_an_absent_suspect_file_is_not_an_error(
        self, tmp_path: Path
    ) -> None:
        context = _context(tmp_path)
        result = pii_attribution.record_suspect_judgement(
            context,
            suspect_id=pii_attribution.suspect_id_for("0" * 64, "uid-nobody"),
            question_class=pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE,
            judgement=pii_attribution.AttributionJudgement(verdict="own"),
            calibrated_p=None,
            threshold=None,
        )
        assert result is None


class TestReadSuspect:
    def test_reads_a_parked_suspect_with_its_raw_value(self, tmp_path: Path) -> None:
        context = _context(tmp_path)
        verdict = _suspect_verdict(context)
        pii_attribution.park_suspect(
            context,
            _VALUE,
            verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=True,
        )
        suspect_id = pii_attribution.suspect_id_for(verdict.value_key, _TARGET_UID)
        suspect = pii_attribution.read_suspect(
            context.contacts_root,
            suspect_id,
            read=pii_attribution.suspect_value_reader(context),
        )
        assert suspect is not None
        assert suspect.value == _VALUE
        assert suspect.target_uid == _TARGET_UID
        assert suspect.target_name == _TARGET_NAME
        assert suspect.checks == (pii_attribution.CHECK_D2_HELD_ELSEWHERE,)
        assert suspect.candidates == (_HOLDER_UID,)
        assert suspect.shadow is True

    def test_missing_suspect_is_none_not_an_error(self, tmp_path: Path) -> None:
        context = _context(tmp_path)
        assert (
            pii_attribution.read_suspect(
                context.contacts_root,
                pii_attribution.suspect_id_for("a" * 64, "uid-nobody"),
            )
            is None
        )

    def test_an_unreadable_surface_raises_rather_than_reporting_absence(
        self, tmp_path: Path
    ) -> None:
        """The fail-closed gate: a false "no such suspect" is the failure
        mode ``pii``'s readable-surface check exists to prevent."""
        with pytest.raises(pii.ExcludedSurfaceUnavailable):
            pii_attribution.read_suspect(
                tmp_path / "not-a-surface",
                pii_attribution.suspect_id_for("a" * 64, "uid-nobody"),
            )

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "not-a-suspect-id",
            "../../etc/passwd",
            "a" * 64 + "-../escape",
            "a" * 63 + "-uid",  # too short a digest
            "z" * 64 + "-uid",  # not hex
            "a" * 64,  # no uid
        ],
    )
    def test_a_malformed_suspect_id_is_rejected(self, tmp_path: Path, bad: str) -> None:
        with pytest.raises(pii_attribution.SuspectIdError):
            pii_attribution.suspect_path_for_id(tmp_path, bad)

    def test_a_well_formed_id_resolves_inside_the_suspects_directory(
        self, tmp_path: Path
    ) -> None:
        path = pii_attribution.suspect_path_for_id(
            tmp_path, pii_attribution.suspect_id_for("a" * 64, "uid-x")
        )
        assert path.parent == tmp_path / pii_attribution.ATTRIBUTION_SUSPECTS_DIRNAME


# ---------------------------------------------------------------------------
# B4 -- observe mode
# ---------------------------------------------------------------------------


class TestShadowSweepObserveMode:
    def _park(
        self,
        context: pii_attribution.AttributionContext,
        *,
        value: str,
        target_uid: str,
        shadow: bool = True,
    ) -> pii_attribution.AttributionVerdict:
        verdict = pii_attribution.AttributionVerdict(
            disposition=pii_attribution.DISPOSITION_SUSPECT,
            checks=(
                pii_attribution.CheckEvidence(
                    check_id=pii_attribution.CHECK_D2_HELD_ELSEWHERE, uids=(_HOLDER_UID,)
                ),
            ),
            candidates=(_HOLDER_UID,),
            value_key=pii_attribution.value_key_for(context, value),
        )
        pii_attribution.park_suspect(
            context,
            value,
            verdict,
            target_uid=target_uid,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=shadow,
        )
        return verdict

    def _park_with_disposition(
        self,
        context: pii_attribution.AttributionContext,
        *,
        value: str,
        target_uid: str,
        disposition: str,
    ) -> pii_attribution.AttributionVerdict:
        """A parked suspect whose recorded ``disposition`` is NOT ``suspect``.

        ``park_suspect`` stores the verdict's disposition verbatim, and
        ``verdict_from_parked_suspect`` reads it back, so this is the shape
        the sweep must skip without spending a cap slot on it.
        """
        verdict = pii_attribution.AttributionVerdict(
            disposition=disposition,
            checks=(
                pii_attribution.CheckEvidence(
                    check_id=pii_attribution.CHECK_D2_HELD_ELSEWHERE, uids=(_HOLDER_UID,)
                ),
            ),
            candidates=(_HOLDER_UID,),
            value_key=pii_attribution.value_key_for(context, value),
        )
        pii_attribution.park_suspect(
            context,
            value,
            verdict,
            target_uid=target_uid,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=True,
        )
        return verdict

    def test_logs_a_proposed_placement_and_files_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        _write_contact_record(
            context.contacts_root, "target.md", uid=_TARGET_UID, emails=["old@example.com"]
        )
        self._park(context, value=_VALUE, target_uid=_TARGET_UID)
        before = _snapshot(tmp_path)

        summary = pii_attribution.escalate_shadow_suspects(
            context,
            client=_judge_client(verdict="own", score=0.95),
            config=EXCLUDED_CONFIG,
            usage=TokenUsage(),
        )
        assert summary.considered == 1
        assert summary.escalated == 1
        assert summary.proposed == 1
        assert summary.queued == 0
        assert [p.outcome for p in summary.placements] == [pii.PLACEMENT_PROPOSED]

        # Nothing a writer produced moved: the wiki pages and the contact
        # record are byte-identical, and no new record appeared.
        assert _snapshot(tmp_path) == before

        rows = [
            json.loads(line)
            for line in pii_attribution.default_attribution_log_path(context.contacts_root)
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        escalations = [
            r
            for r in rows
            if r.get("kind") == pii_attribution.ATTRIBUTION_LOG_KIND_ESCALATION
        ]
        assert len(escalations) == 1
        assert escalations[0]["placement"] == pii.PLACEMENT_PROPOSED
        assert escalations[0]["calibrated_p"] == 0.98

    def test_the_target_record_never_gains_the_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        record = _write_contact_record(
            context.contacts_root, "target.md", uid=_TARGET_UID, emails=["old@example.com"]
        )
        self._park(context, value=_VALUE, target_uid=_TARGET_UID)
        pii_attribution.escalate_shadow_suspects(
            context,
            client=_judge_client(verdict="own", score=0.95),
            config=EXCLUDED_CONFIG,
        )
        assert _VALUE not in record.read_text(encoding="utf-8")

    def test_non_shadow_suspects_are_not_escalated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        self._park(context, value=_VALUE, target_uid=_TARGET_UID, shadow=False)
        summary = pii_attribution.escalate_shadow_suspects(
            context, client=_NoCallClient(), config=EXCLUDED_CONFIG
        )
        assert summary.considered == 0
        assert summary.escalated == 0

    def test_no_client_is_a_no_op(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A clientless sweep must not flood the human queue with `unclear`."""
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        self._park(context, value=_VALUE, target_uid=_TARGET_UID)
        before = _snapshot(tmp_path, skip_attribution=False)
        summary = pii_attribution.escalate_shadow_suspects(
            context, client=None, config=EXCLUDED_CONFIG
        )
        assert summary == pii_attribution.ShadowEscalationSummary()
        assert summary.queue_items == ()
        assert _snapshot(tmp_path, skip_attribution=False) == before

    def test_the_cap_bounds_the_work_and_reports_the_remainder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        for n in range(5):
            self._park(context, value=f"person{n}@example.org", target_uid=f"uid-t{n}")
        client = _judge_client(verdict="own", score=0.95)
        summary = pii_attribution.escalate_shadow_suspects(
            context, client=client, config=EXCLUDED_CONFIG, limit=2
        )
        assert summary.considered == 5
        assert summary.escalated == 2
        assert summary.skipped_over_cap == 3
        assert len(client.calls) == 2

    def test_a_non_positive_cap_disables_the_sweep(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        self._park(context, value=_VALUE, target_uid=_TARGET_UID)
        summary = pii_attribution.escalate_shadow_suspects(
            context, client=_NoCallClient(), config=EXCLUDED_CONFIG, limit=0
        )
        assert summary == pii_attribution.ShadowEscalationSummary()

    def test_a_second_sweep_over_the_same_backlog_makes_no_model_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The cost-control property of a RUN-LEVEL phase.

        ``TestMemo`` proves the memo short-circuits one escalation. This
        proves the property an operator actually depends on: a nightly run
        over an unchanged backlog adds NO model spend. The second sweep gets
        ``_NoCallClient``, so a regression that re-asks is not merely counted
        -- it raises.

        Issue athenaeum#2212 moved WHERE that is decided: the already-answered
        suspects are now filtered out before the cap is spent on them, so
        the second sweep reports them as ``skipped_already_answered`` rather
        than re-escalating each one into a free ``memo_hit``. The spend
        property is identical and the cap is no longer consumed by work
        with no outcome.
        """
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        for n in range(3):
            self._park(context, value=f"person{n}@example.org", target_uid=f"uid-t{n}")

        client = _judge_client(verdict="own", score=0.95)
        first = pii_attribution.escalate_shadow_suspects(
            context, client=client, config=EXCLUDED_CONFIG, usage=TokenUsage()
        )
        assert first.escalated == 3
        assert first.memo_hits == 0
        assert first.skipped_already_answered == 0
        assert len(client.calls) == 3
        assert [p.outcome for p in first.placements] == [pii.PLACEMENT_PROPOSED] * 3

        second = pii_attribution.escalate_shadow_suspects(
            context, client=_NoCallClient(), config=EXCLUDED_CONFIG, usage=TokenUsage()
        )
        assert second.considered == 3
        assert second.escalated == 0
        # The counter an operator reads must move, not just stay consistent.
        assert second.skipped_already_answered == 3
        assert second.skipped_over_cap == 0

    def test_a_bumped_model_still_re_asks_the_whole_backlog(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The already-answered filter keys on the memo, so the memo's own
        "a CHANGED prompt sha or model re-asks" contract survives it.

        A filter on the suspect file's ``judgement`` stamp would skip these
        silently -- the stamp records that SOME model answered, not that the
        current one did.
        """
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        for n in range(3):
            self._park(context, value=f"person{n}@example.org", target_uid=f"uid-t{n}")

        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", "model-one")
        first_client = _judge_client(verdict="own", score=0.95)
        first = pii_attribution.escalate_shadow_suspects(
            context, client=first_client, config=EXCLUDED_CONFIG
        )
        assert first.escalated == 3

        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", "model-two")
        second_client = _judge_client(verdict="own", score=0.95)
        second = pii_attribution.escalate_shadow_suspects(
            context, client=second_client, config=EXCLUDED_CONFIG
        )
        assert second.escalated == 3
        assert second.skipped_already_answered == 0
        assert len(second_client.calls) == 3

    def test_a_failed_call_leaves_the_suspect_pending_for_the_next_sweep(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#2212's two fixes have to compose: not memoising a
        fail-closed ``unclear`` is only a way back if the next sweep still
        SELECTS the suspect."""
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        self._park(context, value=_VALUE, target_uid=_TARGET_UID)

        first = pii_attribution.escalate_shadow_suspects(
            context,
            client=FakeLLMClient(raises=RuntimeError("provider returned 529")),
            config=EXCLUDED_CONFIG,
        )
        assert first.escalated == 1
        assert first.queued == 1

        second = pii_attribution.escalate_shadow_suspects(
            context, client=_judge_client(verdict="own", score=0.95), config=EXCLUDED_CONFIG
        )
        assert second.skipped_already_answered == 0
        assert second.escalated == 1
        assert [p.outcome for p in second.placements] == [pii.PLACEMENT_PROPOSED]

    def test_a_capped_sweep_reaches_every_suspect_across_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#2212 — the progress property, asserted on WHICH
        suspects each sweep touched.

        Before the fix the cap sliced the full sorted listing, so every
        sweep processed the same first ``limit`` entries and the tail was
        unreachable; the memo made the repeat calls free, which is what kept
        the stall silent. Counts alone could not see it: ``escalated`` was
        ``limit`` on every run either way.
        """
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        for n in range(5):
            self._park(context, value=f"person{n}@example.org", target_uid=f"uid-t{n}")
        everyone = [
            s.suspect_id
            for s in pii_attribution.iter_parked_suspects(
                context.contacts_root, shadow_only=True
            )
        ]
        assert len(everyone) == 5

        touched: list[list[str]] = []
        remaining: list[int] = []
        for _ in range(3):
            summary = pii_attribution.escalate_shadow_suspects(
                context,
                client=_judge_client(verdict="own", score=0.95),
                config=EXCLUDED_CONFIG,
                limit=2,
            )
            touched.append([o.suspect_id for o in summary.outcomes])
            remaining.append(summary.skipped_over_cap)

        # Three disjoint slices, in sorted order, covering everyone exactly
        # once -- not the same prefix three times.
        assert touched == [everyone[0:2], everyone[2:4], everyone[4:5]]
        assert sorted(sum(touched, [])) == sorted(everyone)
        # The remainder an operator reads drains to zero instead of sticking.
        assert remaining == [3, 1, 0]

        # A fourth sweep has nothing left to do and makes no call at all.
        fourth = pii_attribution.escalate_shadow_suspects(
            context, client=_NoCallClient(), config=EXCLUDED_CONFIG, limit=2
        )
        assert fourth.considered == 5
        assert fourth.escalated == 0
        assert fourth.skipped_already_answered == 5
        assert fourth.skipped_over_cap == 0

    def test_a_non_suspect_disposition_does_not_consume_cap_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``pass``/``non-personal`` never escalate (design §6.1), so they
        must not take a slot a real suspect needs."""
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        settled = self._park_with_disposition(
            context,
            value="aaa-sorts-first@example.org",
            target_uid="uid-settled",
            disposition=pii_attribution.DISPOSITION_PASS,
        )
        real = self._park(context, value=_VALUE, target_uid=_TARGET_UID)
        del settled, real

        summary = pii_attribution.escalate_shadow_suspects(
            context,
            client=_judge_client(verdict="own", score=0.95),
            config=EXCLUDED_CONFIG,
            limit=1,
        )
        assert summary.considered == 2
        assert summary.skipped_not_suspect == 1
        assert summary.escalated == 1
        assert summary.skipped_over_cap == 0
        assert [o.suspect_id for o in summary.outcomes] == [
            pii_attribution.suspect_id_for(
                pii_attribution.value_key_for(context, _VALUE), _TARGET_UID
            )
        ]

    @pytest.mark.parametrize("limit", [None, 1, 2, 10], ids=["uncapped", "1", "2", "10"])
    def test_the_counters_partition_considered_exactly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int | None
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.98))
        context = _context(tmp_path)
        self._park_with_disposition(
            context,
            value="settled@example.org",
            target_uid="uid-settled",
            disposition=pii_attribution.DISPOSITION_NON_PERSONAL,
        )
        for n in range(3):
            self._park(context, value=f"person{n}@example.org", target_uid=f"uid-t{n}")
        # Answer one of them up front so `skipped_already_answered` is non-zero.
        pii_attribution.escalate_shadow_suspects(
            context,
            client=_judge_client(verdict="own", score=0.95),
            config=EXCLUDED_CONFIG,
            limit=1,
        )

        summary = pii_attribution.escalate_shadow_suspects(
            context,
            client=_judge_client(verdict="own", score=0.95),
            config=EXCLUDED_CONFIG,
            limit=limit,
        )
        assert summary.skipped_already_answered == 1
        assert summary.skipped_not_suspect == 1
        assert summary.considered == (
            summary.escalated
            + summary.skipped_not_suspect
            + summary.skipped_already_answered
            + summary.skipped_over_cap
        )

    def test_the_sweep_order_is_stable_across_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A capped sweep must work through a backlog, not re-roll a subset."""
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        for n in range(4):
            self._park(context, value=f"person{n}@example.org", target_uid=f"uid-t{n}")
        first = [
            s.suspect_id
            for s in pii_attribution.iter_parked_suspects(
                context.contacts_root, shadow_only=True
            )
        ]
        second = [
            s.suspect_id
            for s in pii_attribution.iter_parked_suspects(
                context.contacts_root, shadow_only=True
            )
        ]
        assert first == second == sorted(first)

    def test_the_sweep_queues_what_it_cannot_settle_without_filing_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch)  # no calibration at all
        context = _context(tmp_path)
        self._park(context, value=_VALUE, target_uid=_TARGET_UID)
        summary = pii_attribution.escalate_shadow_suspects(
            context,
            client=_judge_client(verdict="own", score=1.0),
            config=EXCLUDED_CONFIG,
        )
        assert summary.queued == 1
        assert len(summary.queue_items) == 1
        # Returned for an L4 caller to act on -- NOT written anywhere here.
        assert not (tmp_path / "knowledge" / "wiki" / "_pending_questions.md").exists()

    def test_an_unreadable_surface_raises_rather_than_reporting_an_empty_backlog(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(pii.ExcludedSurfaceUnavailable):
            pii_attribution.iter_parked_suspects(tmp_path / "not-a-surface")

    def test_a_malformed_suspect_file_is_skipped_not_fatal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry())
        context = _context(tmp_path)
        self._park(context, value=_VALUE, target_uid=_TARGET_UID)
        bad = (
            context.contacts_root
            / pii_attribution.ATTRIBUTION_SUSPECTS_DIRNAME
            / ("f" * 64 + "-uid-broken.md")
        )
        bad.write_text("no frontmatter here at all\n", encoding="utf-8")
        found = pii_attribution.iter_parked_suspects(
            context.contacts_root, shadow_only=True
        )
        assert len(found) == 1


class TestEscalationKnobs:
    """The two resolvers that gate the shadow phase, tested DIRECTLY.

    Neither had a direct test: ``TestLibrarianShadowPhase`` exercises them
    only through the phase, which cannot see a default at all. The cap's
    default in particular was pinned nowhere, so a typo to ``0`` would have
    silently disabled the sweep in every deployment that does not set it --
    with the phase's own tests still green, because ``limit <= 0`` is a
    documented no-op.
    """

    def test_escalate_is_off_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_ESCALATE", raising=False)
        assert resolve_attribution_escalate(None) is False
        assert resolve_attribution_escalate({}) is False
        assert resolve_attribution_escalate({"librarian": {}}) is False
        assert resolve_attribution_escalate({"librarian": {"attribution": {}}}) is False

    @pytest.mark.parametrize("raw", [True, False])
    def test_escalate_reads_the_yaml_bool(
        self, monkeypatch: pytest.MonkeyPatch, raw: bool
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_ESCALATE", raising=False)
        config = {"librarian": {"attribution": {"escalate": raw}}}
        assert resolve_attribution_escalate(config) is raw

    @pytest.mark.parametrize("raw", ["true", 1, "yes", None, [], {}])
    def test_escalate_falls_through_on_a_non_bool_yaml_value(
        self, monkeypatch: pytest.MonkeyPatch, raw: Any
    ) -> None:
        """Deliberately strict: a stringy ``"true"`` in yaml is a typo, and
        reading it as on would turn the phase's DEFAULT-OFF guarantee into a
        quoting accident."""
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_ESCALATE", raising=False)
        config = {"librarian": {"attribution": {"escalate": raw}}}
        assert resolve_attribution_escalate(config) is False

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            ("1", True),
            ("true", True),
            ("TRUE", True),
            ("yes", True),
            ("on", True),
            (" on ", True),
            ("0", False),
            ("false", False),
            ("off", False),
            ("", False),
        ],
    )
    def test_escalate_env_wins_over_yaml(
        self, monkeypatch: pytest.MonkeyPatch, env: str, expected: bool
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_ESCALATE", env)
        # Set to the OPPOSITE in yaml, so a pass cannot come from yaml.
        config = {"librarian": {"attribution": {"escalate": not expected}}}
        assert resolve_attribution_escalate(config) is expected

    @pytest.mark.parametrize("yaml_value", [True, False])
    def test_escalate_unrecognized_env_falls_through_to_yaml(
        self, monkeypatch: pytest.MonkeyPatch, yaml_value: bool
    ) -> None:
        """athenaeum#3376: an unrecognized value is warned about and ignored."""
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_ESCALATE", "maybe")
        config = {"librarian": {"attribution": {"escalate": yaml_value}}}
        assert resolve_attribution_escalate(config) is yaml_value

    def test_the_cap_default_is_twenty_five(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pinned to the LITERAL as well as the constant: a typo in the
        constant would otherwise move the default and the test with it."""
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN", raising=False)
        assert DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN == 25
        for config in (None, {}, {"librarian": {}}, {"librarian": {"attribution": {}}}):
            assert resolve_attribution_max_escalations_per_run(config) == 25

    @pytest.mark.parametrize(("raw", "expected"), [(1, 1), (100, 100), ("7", 7), (0, 0), (-1, -1)])
    def test_the_cap_reads_the_yaml_value_including_the_disable_hatch(
        self, monkeypatch: pytest.MonkeyPatch, raw: Any, expected: int
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN", raising=False)
        config = {"librarian": {"attribution": {"max_escalations_per_run": raw}}}
        assert resolve_attribution_max_escalations_per_run(config) == expected

    @pytest.mark.parametrize("raw", [True, False, "lots", None, [], {}])
    def test_the_cap_falls_through_on_a_malformed_yaml_value(
        self, monkeypatch: pytest.MonkeyPatch, raw: Any
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN", raising=False)
        config = {"librarian": {"attribution": {"max_escalations_per_run": raw}}}
        assert (
            resolve_attribution_max_escalations_per_run(config)
            == DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN
        )

    def test_the_cap_env_wins_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN", "3")
        config = {"librarian": {"attribution": {"max_escalations_per_run": 50}}}
        assert resolve_attribution_max_escalations_per_run(config) == 3

    def test_a_malformed_cap_env_falls_back_to_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN", "lots")
        config = {"librarian": {"attribution": {"max_escalations_per_run": 50}}}
        assert resolve_attribution_max_escalations_per_run(config) == 50


class TestAttributionModeKnob:
    """``librarian.attribution.mode`` (athenaeum#2220): ``observe`` / ``enforce`` /
    ``auto``, env > yaml > default, closed vocabulary."""

    def test_default_is_auto(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODE", raising=False)
        assert DEFAULT_ATTRIBUTION_MODE == "auto"
        for config in (None, {}, {"librarian": {}}, {"librarian": {"attribution": {}}}):
            assert resolve_attribution_mode(config) == "auto"

    @pytest.mark.parametrize("mode", ["observe", "enforce", "auto"])
    def test_reads_the_yaml_value(
        self, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODE", raising=False)
        config = {"librarian": {"attribution": {"mode": mode}}}
        assert resolve_attribution_mode(config) == mode

    def test_yaml_value_is_case_insensitive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODE", raising=False)
        config = {"librarian": {"attribution": {"mode": "ENFORCE"}}}
        assert resolve_attribution_mode(config) == "enforce"

    def test_env_wins_over_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "enforce")
        config = {"librarian": {"attribution": {"mode": "observe"}}}
        assert resolve_attribution_mode(config) == "enforce"

    def test_unknown_yaml_value_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODE", raising=False)
        config = {"librarian": {"attribution": {"mode": "disabled"}}}
        with pytest.raises(AttributionModeConfigError):
            resolve_attribution_mode(config)

    def test_unknown_env_value_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "sometimes")
        with pytest.raises(AttributionModeConfigError):
            resolve_attribution_mode(None)


def _live_identity(question_class: str, config: dict[str, Any] | None = None) -> tuple[str, str]:
    """The REAL ``(model, prompt_sha256)`` :func:`attribution_call_identity`
    resolves right now -- used to build a calibration entry / observe report
    that genuinely matches, rather than ``_entry``'s fixed synthetic
    ``prompt_sha256``, which by design never matches the live prompt (it
    exists for the pre-athenaeum#2220 callers that never compare it)."""
    return pii_attribution.attribution_call_identity(question_class, config)


def _matching_entry(
    question_class: str, *, model: str, prompt_sha256: str, passes: bool = True
) -> pii_attribution.CalibrationEntry:
    """Like ``_entry``, but with an explicit ``prompt_sha256`` so a caller can
    make it equal the live prompt's sha (:func:`_live_identity`)."""
    return pii_attribution.CalibrationEntry(
        question_class=question_class,
        model=model,
        prompt_sha256=prompt_sha256,
        signal=pii_attribution.SIGNAL_SELF_REPORTED,
        bins=((0.0, 0.5, 0.20), (0.5, 0.9, 0.70), (0.9, 1.0, 0.98)),
        threshold=0.90,
        n_fit=60,
        n_holdout=40,
        holdout_accuracy_above=0.98,
        holdout_wilson_lb=0.95,
        abstain_share=0.18,
        dataset_sha256="synthetic-dataset-sha",
        measured_at="2026-10-31",
        passes=passes,
        ece=0.03,
        auroc=0.81,
    )


class TestObserveReportAcknowledgement:
    """``athenaeum attribution ack-observe-report`` and the ledger behind it
    (athenaeum#2220, design §9.3)."""

    def test_round_trip(self, tmp_path: Path) -> None:
        contacts_root = tmp_path / "contacts"
        report = pii_attribution.append_attribution_observe_report(
            contacts_root,
            per_class_shadow_counts={},
            model_by_class={pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE: "m"},
            prompt_sha256_by_class={pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE: "s"},
        )
        ack = pii_attribution.acknowledge_attribution_observe_report(
            contacts_root, report.report_id
        )
        assert ack.report_id == report.report_id
        acks = pii_attribution.read_attribution_observe_report_acks(contacts_root)
        assert [a.ack_id for a in acks] == [ack.ack_id]

    def test_unknown_report_id_raises(self, tmp_path: Path) -> None:
        contacts_root = tmp_path / "contacts"
        with pytest.raises(pii_attribution.ObserveReportAckError):
            pii_attribution.acknowledge_attribution_observe_report(
                contacts_root, "never-written"
            )

    def test_reading_with_no_ledger_yields_empty(self, tmp_path: Path) -> None:
        assert pii_attribution.read_attribution_observe_report_acks(tmp_path / "contacts") == []

    def test_cli_acknowledges_and_refuses_unknown_id(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_attribution import add_attribution_subparser

        contacts_root = tmp_path / "contacts"
        report = pii_attribution.append_attribution_observe_report(
            contacts_root,
            per_class_shadow_counts={},
            model_by_class={},
            prompt_sha256_by_class={},
        )
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers()
        add_attribution_subparser(subparsers)

        args = parser.parse_args(
            [
                "attribution",
                "ack-observe-report",
                report.report_id,
                "--path",
                str(tmp_path),
                "--contacts-root",
                str(contacts_root),
            ]
        )
        rc = args.func(args)
        assert rc == 0
        out = capsys.readouterr().out
        assert report.report_id in out

        bad_args = parser.parse_args(
            [
                "attribution",
                "ack-observe-report",
                "no-such-report",
                "--path",
                str(tmp_path),
                "--contacts-root",
                str(contacts_root),
            ]
        )
        rc = bad_args.func(bad_args)
        assert rc == 1
        err = capsys.readouterr().err
        assert "no-such-report" in err


class TestAutoModePreflight:
    """``attribution_enforced_classes`` (athenaeum#2220, design §9.1/§9.3):
    the ``auto`` mode's run-start check, both halves (calibration + ack) and
    the staleness rules on each.

    Every case pins the model via ``ATHENAEUM_ATTRIBUTION_MODEL`` so
    :func:`_live_identity` and the fixture's calibration entry agree on it,
    and reads the REAL prompt sha off :func:`_live_identity` so only the
    cases that mean to test a prompt-sha mismatch deliberately diverge.
    """

    QC = pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE

    def _ack_report(
        self, contacts_root: Path, *, model: str, prompt_sha256: str
    ) -> str:
        report = pii_attribution.append_attribution_observe_report(
            contacts_root,
            per_class_shadow_counts={},
            model_by_class={self.QC: model},
            prompt_sha256_by_class={self.QC: prompt_sha256},
        )
        pii_attribution.acknowledge_attribution_observe_report(contacts_root, report.report_id)
        return report.report_id

    def test_fresh_install_observes_every_class(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODE", raising=False)
        enforced = pii_attribution.attribution_enforced_classes(None, tmp_path / "contacts")
        assert enforced == frozenset()

    def test_observe_mode_enforces_nothing_even_with_both_measurements(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "observe")
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", _MODEL)
        model, sha = _live_identity(self.QC)
        contacts_root = tmp_path / "contacts"
        self._ack_report(contacts_root, model=model, prompt_sha256=sha)
        _patch_record(monkeypatch, _matching_entry(self.QC, model=model, prompt_sha256=sha))
        assert pii_attribution.attribution_enforced_classes(None, contacts_root) == frozenset()

    def test_enforce_mode_enforces_everything_unconditionally(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "enforce")
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODEL", raising=False)
        enforced = pii_attribution.attribution_enforced_classes(None, tmp_path / "contacts")
        assert enforced == frozenset(pii_attribution.QUESTION_CLASSES)

    def test_auto_both_present_enforces_the_class(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", _MODEL)
        model, sha = _live_identity(self.QC)
        contacts_root = tmp_path / "contacts"
        self._ack_report(contacts_root, model=model, prompt_sha256=sha)
        _patch_record(monkeypatch, _matching_entry(self.QC, model=model, prompt_sha256=sha))
        assert self.QC in pii_attribution.attribution_enforced_classes(None, contacts_root)

    def test_auto_calibration_valid_but_no_ack_observes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", _MODEL)
        model, sha = _live_identity(self.QC)
        contacts_root = tmp_path / "contacts"
        _patch_record(monkeypatch, _matching_entry(self.QC, model=model, prompt_sha256=sha))
        assert self.QC not in pii_attribution.attribution_enforced_classes(None, contacts_root)

    def test_auto_ack_present_but_no_valid_calibration_observes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", _MODEL)
        model, sha = _live_identity(self.QC)
        contacts_root = tmp_path / "contacts"
        self._ack_report(contacts_root, model=model, prompt_sha256=sha)
        _patch_record(monkeypatch)  # empty record: no entry for QC at all
        assert self.QC not in pii_attribution.attribution_enforced_classes(None, contacts_root)

    def test_auto_model_mismatch_observes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", _MODEL)
        model, sha = _live_identity(self.QC)
        contacts_root = tmp_path / "contacts"
        self._ack_report(contacts_root, model=model, prompt_sha256=sha)
        # The stored entry's model does not match the live model.
        _patch_record(
            monkeypatch, _matching_entry(self.QC, model="some-other-model", prompt_sha256=sha)
        )
        assert self.QC not in pii_attribution.attribution_enforced_classes(None, contacts_root)

    def test_auto_prompt_sha_mismatch_observes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", _MODEL)
        model, sha = _live_identity(self.QC)
        contacts_root = tmp_path / "contacts"
        self._ack_report(contacts_root, model=model, prompt_sha256=sha)
        # The stored entry's prompt sha does not match the live prompt.
        _patch_record(
            monkeypatch, _matching_entry(self.QC, model=model, prompt_sha256="stale-sha")
        )
        assert self.QC not in pii_attribution.attribution_enforced_classes(None, contacts_root)

    def test_auto_passes_false_observes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", _MODEL)
        model, sha = _live_identity(self.QC)
        contacts_root = tmp_path / "contacts"
        self._ack_report(contacts_root, model=model, prompt_sha256=sha)
        _patch_record(
            monkeypatch,
            _matching_entry(self.QC, model=model, prompt_sha256=sha, passes=False),
        )
        assert self.QC not in pii_attribution.attribution_enforced_classes(None, contacts_root)

    def test_ack_under_a_different_prompt_sha_is_stale(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The report was acknowledged while the prompt resolved to ``sha``;
        the live prompt has since changed to a different sha (simulated here
        by acknowledging a report that recorded a sha the LIVE prompt does
        not currently match) -- design §9.3: "A changed model or prompt
        makes the acknowledgement stale."."""
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODEL", _MODEL)
        model, sha = _live_identity(self.QC)
        contacts_root = tmp_path / "contacts"
        # Report+ack recorded under a DIFFERENT prompt sha than the live one.
        self._ack_report(contacts_root, model=model, prompt_sha256="old-prompt-sha")
        _patch_record(monkeypatch, _matching_entry(self.QC, model=model, prompt_sha256=sha))
        assert self.QC not in pii_attribution.attribution_enforced_classes(None, contacts_root)

    def test_warning_logged_once_per_observed_class(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODEL", raising=False)
        with caplog.at_level(logging.WARNING, logger="athenaeum.pii_attribution"):
            pii_attribution.attribution_enforced_classes(None, tmp_path / "contacts")
        warnings_for_qc = [
            r for r in caplog.records if repr(self.QC) in r.getMessage()
        ]
        assert len(warnings_for_qc) == 1

    def test_caching_prevents_repeat_reads_and_repeat_warnings_across_a_run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """athenaeum#2220 (Seer PR review finding on PR athenaeum#2348):
        ``attribution_enforced_classes``'s docstring claims the preflight
        runs once per run and a demoted class logs its WARNING exactly
        once per run. Before the cache this added, that was false:
        ``build_attribution_context`` called it UNCONDITIONALLY on every
        build, and real call sites (``tier0_marks.record_correspondent_contact``,
        the tier-3 scrub wiring in ``librarian.py``) build a fresh context
        once per raw file inside a run-length loop while reusing the SAME
        ``ExcludedRecordIndex`` across that whole loop (issue athenaeum#883)
        -- so a multi-file run paid the calibration-record and
        observe-report-ledger reads, and the WARNINGs, once per FILE.

        This mirrors that real shape -- one shared index, TWO context
        builds -- and would have failed before the cache existed: two
        full re-reads (``load_calibration_record`` called 10 times, not
        5) and two WARNING sets per class (10 total, not 5). The old test
        above calls the function exactly once and therefore cannot tell a
        once-per-call cache apart from a once-per-run one; this one can.
        """
        import logging

        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODEL", raising=False)
        knowledge = tmp_path / "knowledge"
        contacts_root = knowledge / "contacts"
        (knowledge / "wiki").mkdir(parents=True)
        config: dict[str, Any] = {"storage": {"mapping": {"pii": "excluded"}}}

        load_calls = 0
        real_load = pii_attribution.load_calibration_record

        def _counting_load() -> dict[str, pii_attribution.CalibrationEntry]:
            nonlocal load_calls
            load_calls += 1
            return real_load()

        monkeypatch.setattr(pii_attribution, "load_calibration_record", _counting_load)

        # Baseline: what ONE full (uncached -- no excluded_index) preflight
        # pass costs, in `load_calibration_record` calls. Each class reads
        # it more than once internally (the validity check and the model
        # resolution it also needs each call it separately) -- that
        # per-class multiplier is pre-existing and not this fix's concern;
        # what this fix must prove is that the SECOND context build does
        # not pay it a second time.
        baseline_calls = load_calls
        pii_attribution.attribution_enforced_classes(config, contacts_root)
        one_pass_cost = load_calls - baseline_calls
        assert one_pass_cost > 0  # sanity: the counting wrapper is live

        load_calls = 0  # reset before the real two-build exercise
        # caplog accumulates for the WHOLE test regardless of the `with
        # at_level(...)` scope below (that context only adjusts the
        # logger's level, it does not window which records get captured)
        # -- clear the baseline call's own 5 warnings so they cannot be
        # mistaken for ones the two-build exercise below produced.
        caplog.clear()

        # The exact sharing real per-file loops already do (issue
        # athenaeum#883): ONE index, built once, threaded through every
        # context this "run" builds.
        idx = pii.ExcludedRecordIndex(contacts_root)
        with caplog.at_level(logging.WARNING, logger="athenaeum.pii_attribution"):
            store = _store_over(knowledge, config)
            context1 = pii_attribution.build_attribution_context(
                store, config, excluded_index=idx, contacts_root=contacts_root
            )
            context2 = pii_attribution.build_attribution_context(
                store, config, excluded_index=idx, contacts_root=contacts_root
            )

        assert context1.enforced_classes == context2.enforced_classes == frozenset()

        for question_class in pii_attribution.QUESTION_CLASSES:
            warnings_for_qc = [
                r for r in caplog.records if repr(question_class) in r.getMessage()
            ]
            assert len(warnings_for_qc) == 1, (
                f"{question_class!r} warned {len(warnings_for_qc)} time(s) across "
                "two context builds sharing one index; expected exactly 1"
            )

        # TWO context builds must cost exactly ONE pass's worth of reads,
        # not two -- the second build reused the first's cached answer.
        assert load_calls == one_pass_cost

    def test_a_different_contacts_root_under_the_same_index_is_not_a_hit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Staleness guard: a cache hit requires both the resolved mode AND
        the resolved contacts_root to match what produced the cached entry
        -- mirroring ``_CHILD_C_INDEX_CACHE``'s stored-secret check. Reusing
        the SAME index object across two genuinely different contacts
        roots (an edge case, not a real call shape) must not hand back the
        first root's answer for the second."""
        monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "auto")
        monkeypatch.delenv("ATHENAEUM_ATTRIBUTION_MODEL", raising=False)
        idx = pii.ExcludedRecordIndex(tmp_path / "shared-index-root")

        first_root = tmp_path / "contacts-a"
        second_root = tmp_path / "contacts-b"
        first = pii_attribution.attribution_enforced_classes(
            None, first_root, excluded_index=idx
        )
        second = pii_attribution.attribution_enforced_classes(
            None, second_root, excluded_index=idx
        )
        # Both observe everything (fresh install), so the RESULT happens to
        # be equal -- the real assertion is that the cache actually keyed on
        # contacts_root, verified by checking the cache entry itself.
        assert first == second == frozenset()
        cached = pii_attribution._ATTRIBUTION_ENFORCED_CLASSES_CACHE[idx]
        assert cached[1] == second_root  # the LATEST call's root, not the first's


class TestLibrarianShadowPhase:
    def test_the_phase_is_off_by_default(self, tmp_path: Path) -> None:
        from athenaeum.librarian import _run_attribution_shadow_phase
        from tests.test_librarian_run_phases import _make_ctx

        ctx = _make_ctx(tmp_path)
        ctx.config = {}
        _run_attribution_shadow_phase(ctx)
        # A disabled phase never touches the field -- "didn't run" stays
        # distinguishable from "ran and saw nothing".
        assert ctx.attribution_shadow_summary is None

    def test_the_phase_runs_and_files_nothing_when_enabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import librarian
        from tests.test_librarian_run_phases import _make_ctx

        _patch_record(monkeypatch, _entry(threshold=0.98))
        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)
        _write_page(knowledge / "wiki", uid=_TARGET_UID, name=_TARGET_NAME)
        context = pii_attribution.build_attribution_context(
            _store_over(knowledge, EXCLUDED_CONFIG), EXCLUDED_CONFIG
        )
        record = _write_contact_record(
            context.contacts_root, "target.md", uid=_TARGET_UID, emails=["old@example.com"]
        )
        verdict = _suspect_verdict(context)
        pii_attribution.park_suspect(
            context,
            _VALUE,
            verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=True,
        )
        before = record.read_bytes()

        client = _judge_client(verdict="own", score=0.95)
        monkeypatch.setattr(librarian, "build_llm_client", lambda *a, **k: client)
        ctx = _make_ctx(tmp_path, knowledge_root=knowledge)
        ctx.config = {
            **EXCLUDED_CONFIG,
            "librarian": {"attribution": {"escalate": True}},
        }
        librarian._run_attribution_shadow_phase(ctx)

        assert ctx.attribution_shadow_summary == {
            "considered": 1,
            "escalated": 1,
            "proposed": 1,
            "would_queue": 0,
            "memo_hits": 0,
            "skipped_not_suspect": 0,
            "skipped_already_answered": 0,
            "skipped_over_cap": 0,
            # athenaeum#2220: no non-shadow suspects exist in this fixture,
            # so the enforce sweep (a disjoint population) sees nothing.
            "enforced_considered": 0,
            "enforced_escalated": 0,
            "enforced_filed": 0,
            "enforced_queued": 0,
            "enforced_skipped_already_answered": 0,
            "enforced_skipped_over_cap": 0,
        }
        assert record.read_bytes() == before
        assert ctx.knob_models["attribution"]

    def test_the_phase_files_an_enforced_suspect_and_escalates_the_rest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#2220's own AC: an escalation verdict is applied through
        the placement executor in enforce mode. One withheld (non-shadow)
        suspect at/above threshold is FILED for real; a second, below
        threshold, reaches the real `_pending_questions.md` via
        `tier4_escalate` -- the handoff the shadow-only phase (athenaeum#2212)
        deliberately skipped."""
        from athenaeum import librarian
        from tests.test_librarian_run_phases import _make_ctx

        _patch_record(monkeypatch, _entry(threshold=0.90))
        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)
        _write_page(knowledge / "wiki", uid=_TARGET_UID, name=_TARGET_NAME)
        context = pii_attribution.build_attribution_context(
            _store_over(knowledge, EXCLUDED_CONFIG), EXCLUDED_CONFIG
        )
        record = _write_contact_record(
            context.contacts_root, "target.md", uid=_TARGET_UID, emails=["old@example.com"]
        )
        before = record.read_bytes()

        above_verdict = _suspect_verdict(context)
        pii_attribution.park_suspect(
            context,
            _VALUE,
            above_verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/above.md",
            shadow=False,  # withheld by its writer under enforce
        )
        below_value = "below@example.org"
        below_verdict = _suspect_verdict(context, value=below_value)
        pii_attribution.park_suspect(
            context,
            below_value,
            below_verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/below.md",
            shadow=False,
        )

        def _responder(**kwargs: Any) -> str:
            # Suspects are escalated in filename (hash) order, not insertion
            # order, so the answer must be keyed on which VALUE is actually
            # being asked about, not on call sequence.
            messages = kwargs.get("messages") or [{}]
            content = str(messages[0].get("content", ""))
            if _VALUE in content:
                return json.dumps({"verdict": "own", "score": 0.95})
            return json.dumps({"verdict": "other-unknown", "score": 0.10})

        client = FakeLLMClient(responder=_responder)
        monkeypatch.setattr(librarian, "build_llm_client", lambda *a, **k: client)
        ctx = _make_ctx(tmp_path, knowledge_root=knowledge)
        ctx.config = {
            **EXCLUDED_CONFIG,
            "librarian": {"attribution": {"escalate": True}},
        }
        librarian._run_attribution_shadow_phase(ctx)

        summary = ctx.attribution_shadow_summary
        assert summary is not None
        assert summary["enforced_considered"] == 2
        assert summary["enforced_escalated"] == 2
        assert summary["enforced_filed"] == 1
        assert summary["enforced_queued"] == 1

        # The above-threshold value ("own") was actually filed: a fresh
        # per-identifier record now links it to the target's uid (a new
        # value files at its own per-identifier path, design §7.1 "own" --
        # it is not merged into the pre-existing target.md record).
        filed_records = pii.resolve_contact_records(context.contacts_root, _VALUE)
        assert len(filed_records) == 1
        assert pii.uid_on_record(filed_records[0]) == _TARGET_UID
        assert record.read_bytes() == before  # the pre-existing record is untouched

        # The below-threshold one reached the REAL human queue.
        pending_text = (knowledge / "wiki" / "_pending_questions.md").read_text(
            encoding="utf-8"
        )
        assert below_value not in pending_text  # masked, never the raw value
        assert pii.mask_contact_address(below_value) in pending_text

    def test_the_phase_is_skipped_once_the_deadline_tripped(self, tmp_path: Path) -> None:
        from athenaeum.librarian import _run_attribution_shadow_phase
        from tests.test_librarian_run_phases import _make_ctx

        ctx = _make_ctx(tmp_path)
        ctx.config = {"librarian": {"attribution": {"escalate": True}}}
        ctx.deadline_tripped = True
        _run_attribution_shadow_phase(ctx)
        assert ctx.attribution_shadow_summary == {"skipped_deadline_tripped": True}

    def test_a_failure_inside_the_phase_does_not_fail_the_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import librarian
        from tests.test_librarian_run_phases import _make_ctx

        monkeypatch.setattr(librarian, "build_llm_client", lambda *a, **k: _NoCallClient())

        def _boom(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("the surface is gone")

        monkeypatch.setattr(
            librarian.pii_attribution, "build_attribution_context", _boom
        )
        ctx = _make_ctx(tmp_path)
        ctx.config = {"librarian": {"attribution": {"escalate": True}}}
        librarian._run_attribution_shadow_phase(ctx)
        assert ctx.attribution_shadow_summary == {"skipped_failed": True}


class TestOneFloorForEveryOutcome:
    """Design §17 decision 2 / §12.3: ONE accuracy floor
    (``librarian.attribution.accuracy_floor``) for every outcome -- "it
    applies equally to confirming a value as the target's own and to
    re-attributing it. There is no separate, stricter floor for
    re-attribution."

    This AC turned out to be a VERIFICATION, not a code change: no
    outcome-specific floor exists anywhere in the tree (confirmed by a
    repo-wide grep for a second floor/threshold constant namespaced to
    re-attribution/``own`` -- none found; :func:`threshold_for_class` and
    :func:`calibrated_probability_for_class` both take only a question
    class, never a judgement verdict). Pinned two ways: structurally (the
    settings modules have exactly one attribution floor resolver) and
    behaviourally (an ``own`` and an ``other-known`` verdict at the same
    score, for the same class, get the identical threshold and calibrated
    probability).
    """

    def test_config_has_exactly_one_attribution_floor_resolver(self) -> None:
        floor_resolvers = [
            name
            for module in settings_modules()
            for name, fn in inspect.getmembers(module, inspect.isfunction)
            if fn.__module__ == module.__name__
            and name.startswith("resolve_") and "floor" in name and "attribution" in name
        ]
        assert floor_resolvers == ["resolve_attribution_accuracy_floor"]

    def test_own_and_other_known_share_the_same_threshold_at_the_same_score(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.90))
        context = _context(tmp_path)

        own_outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.95),
        )
        other_known_outcome = _escalate(
            context,
            _suspect_verdict(context, value="other@example.org"),
            value="other@example.org",
            client=_judge_client(verdict="other-known", score=0.95, owner_uid=_HOLDER_UID),
        )

        assert own_outcome.threshold == other_known_outcome.threshold
        assert own_outcome.calibrated_p == other_known_outcome.calibrated_p
        assert own_outcome.above_threshold is True
        assert other_known_outcome.above_threshold is True


# ---------------------------------------------------------------------------
# Issue athenaeum#2219, design §8.3 — calibration audit-sampling of
# above-threshold ATTRIBUTION placements, and the human audit review that
# re-files an overturn through the SAME placement executor.
# ---------------------------------------------------------------------------


class TestAttributionCalibrationAuditSampling:
    def test_apply_mode_above_threshold_own_is_sampled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.95),
            apply=True,
            config=_FULL_SAMPLE_ATTRIBUTION_CONFIG,
        )
        assert outcome.placement is not None
        assert outcome.placement.outcome == pii.PLACEMENT_FILED

        ledger = read_calibration_ledger(_wiki_store(context))
        audits = [r for r in ledger if r.get("kind") == "audit"]
        assert len(audits) == 1
        rec = audits[0]
        assert rec["tier"] == ATTRIBUTION_TIER_NAME
        assert rec["verdict"] == "own"
        assert rec["proposal_id"] == outcome.suspect_id
        assert rec["applied"] is True
        assert rec["question_class"] == pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE

    def test_observe_mode_above_threshold_is_never_sampled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#2212's shadow/observe mode files nothing; the
        issue's own motivation ("the live decisions the system actually
        makes") means nothing is sampled either until athenaeum#2220 flips
        callers to ``apply=True``. This also pins
        ``TestShadowSweepObserveMode``'s pre-existing "no new record
        appeared" invariant."""
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        outcome = _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.95),
            apply=False,
            config=_FULL_SAMPLE_ATTRIBUTION_CONFIG,
        )
        assert outcome.placement is not None
        assert outcome.placement.outcome == pii.PLACEMENT_PROPOSED
        assert read_calibration_ledger(_wiki_store(context)) == []

    def test_unwatched_verdict_same_entity_is_never_sampled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="same-entity", owner_uid=_HOLDER_UID, score=0.95),
            apply=True,
            config=_FULL_SAMPLE_ATTRIBUTION_CONFIG,
            propose_merge=lambda **_kw: None,
        )
        assert read_calibration_ledger(_wiki_store(context)) == []

    def test_sampled_item_surfaces_in_decisions_with_masked_values_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        context = _context(tmp_path)
        _escalate(
            context,
            _suspect_verdict(context),
            client=_judge_client(verdict="own", score=0.95),
            apply=True,
            config=_FULL_SAMPLE_ATTRIBUTION_CONFIG,
        )

        # The raw value never lands in the calibration ledger -- the wiki
        # file design §8.1 bars it from.
        ledger_text = (_wiki_store(context).directory("wiki") / "_calibration.jsonl").read_text(
            encoding="utf-8"
        )
        assert _VALUE not in ledger_text
        assert pii.mask_contact_address(_VALUE) in ledger_text

        decisions = list_pending_decisions(_wiki_store(context))
        audits = [d for d in decisions if d["type"] == "audit"]
        assert len(audits) == 1
        audit = audits[0]
        assert audit["payload"]["tier"] == ATTRIBUTION_TIER_NAME
        assert audit["payload"]["question_class"] == (
            pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE
        )
        assert _VALUE not in json.dumps(audit)
        assert pii.mask_contact_address(_VALUE) in json.dumps(audit)


class TestAttributionAuditReview:
    def _sample_a_filed_own(
        self, context: pii_attribution.AttributionContext, monkeypatch: pytest.MonkeyPatch
    ) -> pii_attribution.EscalationOutcome:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        verdict = _suspect_verdict(context)
        # Design §6.1/§4.3: a real (non-shadow) escalation always has an
        # upstream `park_suspect` write before the model is ever called --
        # see `test_other_unknown_stays_parked` for the same prerequisite.
        # Needed here so the overturn re-file below can read the value back
        # through the one documented way out (`read_suspect`).
        pii_attribution.park_suspect(
            context,
            _VALUE,
            verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=False,
        )
        return _escalate(
            context,
            verdict,
            client=_judge_client(verdict="own", score=0.95),
            apply=True,
            config=_FULL_SAMPLE_ATTRIBUTION_CONFIG,
        )

    def _audit_id_for(self, context: pii_attribution.AttributionContext, suspect_id: str) -> str:
        rec = next(
            r
            for r in read_calibration_ledger(_wiki_store(context))
            if r.get("kind") == "audit" and r.get("proposal_id") == suspect_id
        )
        return rec["id"]

    def test_confirm_changes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_own(context, monkeypatch)
        assert outcome.placement is not None and outcome.placement.path is not None
        before = outcome.placement.path.read_bytes()
        audit_id = self._audit_id_for(context, outcome.suspect_id)

        review_outcome = pii_attribution.record_attribution_audit_review(
            context, audit_id=audit_id, human_verdict="own"
        )
        assert review_outcome.overturned is False
        assert review_outcome.placement is None
        assert outcome.placement.path.read_bytes() == before

    def test_overturn_records_the_signal_and_refiles_through_the_executor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_own(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)

        # Overturn to "alias" (same target, different field) rather than
        # re-pointing to a different uid: the value is ALREADY filed on
        # `_TARGET_UID` by the original model answer, so re-filing it onto
        # a DIFFERENT entity here would be exactly the fresh conflict
        # design §7.2's re-check (and the write primitive beneath it)
        # exist to refuse -- that is a real, separate overturn scenario,
        # not this test's.
        review_outcome = pii_attribution.record_attribution_audit_review(
            context,
            audit_id=audit_id,
            human_verdict="alias",
            alias_relation="role-inbox",
        )
        assert review_outcome.overturned is True
        assert review_outcome.review["tier"] == ATTRIBUTION_TIER_NAME
        assert review_outcome.placement is not None
        assert review_outcome.placement.outcome == pii.PLACEMENT_FILED
        assert review_outcome.placement.placed_uid == _TARGET_UID
        assert review_outcome.placement.field == "alt_emails"

        meta, _ = parse_frontmatter(
            review_outcome.placement.path.read_text(encoding="utf-8")
        )
        source = meta["field_sources"]["alt_emails"][0]["source"]
        assert source["decided_by"] == "human"
        assert "calibrated_p" not in source
        assert "model" not in source
        assert source["original_target"] == _TARGET_UID

    def test_overturn_summary_counts_toward_the_question_class(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.calibration import calibration_summary

        context = _context(tmp_path)
        outcome = self._sample_a_filed_own(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        pii_attribution.record_attribution_audit_review(
            context,
            audit_id=audit_id,
            human_verdict="alias",
            alias_relation="role-inbox",
        )
        summary = calibration_summary(_wiki_store(context))
        bucket = summary[ATTRIBUTION_TIER_NAME]["by_class"][
            pii_attribution.QUESTION_CLASS_HELD_ELSEWHERE
        ]
        assert bucket["reviewed"] == 1
        assert bucket["overturned"] == 1
        assert bucket["overturned_applied"] == 1

    def test_unknown_audit_id_raises(self, tmp_path: Path) -> None:
        context = _context(tmp_path)
        with pytest.raises(pii_attribution.AttributionAuditReviewError):
            pii_attribution.record_attribution_audit_review(
                context, audit_id="not-a-real-id", human_verdict="own"
            )

    def test_a_t1_audit_id_is_rejected_as_not_attribution(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.calibration import sample_tier_decision

        context = _context(tmp_path)
        rec = sample_tier_decision(
            _wiki_store(context),
            tier="T1",
            verdict="reject",
            proposal_id="p1",
            reason="r",
            config={"librarian": {"audit_sample_rate_t1_rejects": 1.0}},
        )
        assert rec is not None
        with pytest.raises(pii_attribution.AttributionAuditReviewError):
            pii_attribution.record_attribution_audit_review(
                context, audit_id=rec["id"], human_verdict="own"
            )

    def test_a_placement_failure_after_the_ledger_write_is_wrapped_and_the_signal_stands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#2219, Seer finding B (PR athenaeum#2269,
        REJECTED reorder): AC3 fixes the sequence -- record the
        calibration signal, THEN re-file. If the re-file step raises
        AFTER that write, the signal must already be a fact on disk, the
        caller must get an actionable error (not a bare exception from
        deep inside the placement executor), and a naive retry must NOT
        be able to double-record the signal."""
        from athenaeum.calibration import read_calibration_ledger

        context = _context(tmp_path)
        outcome = self._sample_a_filed_own(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)

        def _boom(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("disk is gone")

        monkeypatch.setattr(pii, "place_contact_value", _boom)

        with pytest.raises(pii_attribution.AttributionAuditReviewError) as excinfo:
            pii_attribution.record_attribution_audit_review(
                context,
                audit_id=audit_id,
                human_verdict="alias",
                alias_relation="role-inbox",
            )
        message = str(excinfo.value)
        assert "RECORDED" in message
        assert "do not retry" in message.lower()
        assert f"athenaeum attribution place {outcome.suspect_id}" in message
        assert isinstance(excinfo.value.__cause__, RuntimeError)

        # The calibration signal IS a fact on disk, despite the failed re-file.
        review = next(
            r
            for r in read_calibration_ledger(_wiki_store(context))
            if r.get("kind") == "review" and r.get("id") == audit_id
        )
        assert review["overturned"] is True
        assert review["human_verdict"] == "alias"

        # A naive retry cannot double-record: calibration.record_audit_review's
        # own "reviewed at most once" guard fires first, as a plain
        # ValueError (not AttributionAuditReviewError) -- never reaching
        # `place_contact_value` a second time.
        with pytest.raises(ValueError, match="already reviewed"):
            pii_attribution.record_attribution_audit_review(
                context,
                audit_id=audit_id,
                human_verdict="alias",
                alias_relation="role-inbox",
            )
        # Still exactly one review record -- the retry truly wrote nothing.
        assert len(
            [
                r
                for r in read_calibration_ledger(_wiki_store(context))
                if r.get("kind") == "review" and r.get("id") == audit_id
            ]
        ) == 1

    def test_suspect_no_longer_readable_after_the_ledger_write_is_wrapped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same contract as the placement-failure test above, for the
        OTHER post-write failure mode: the suspect file is gone by the
        time the re-file step tries to read it back."""
        context = _context(tmp_path)
        outcome = self._sample_a_filed_own(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)

        monkeypatch.setattr(pii_attribution, "read_suspect", lambda *a, **k: None)

        with pytest.raises(pii_attribution.AttributionAuditReviewError):
            pii_attribution.record_attribution_audit_review(
                context,
                audit_id=audit_id,
                human_verdict="alias",
                alias_relation="role-inbox",
            )
        # This specific failure is raised directly (not wrapped from an
        # unrelated exception type), but it is STILL the post-write branch:
        # the signal already landed.
        from athenaeum.calibration import read_calibration_ledger

        review = next(
            r
            for r in read_calibration_ledger(_wiki_store(context))
            if r.get("kind") == "review" and r.get("id") == audit_id
        )
        assert review["overturned"] is True

    # --- the two review routes re-file too (athenaeum#4044) -------------------

    def _sample_a_filed_alias(
        self, context: pii_attribution.AttributionContext, monkeypatch: pytest.MonkeyPatch
    ) -> pii_attribution.EscalationOutcome:
        _patch_record(monkeypatch, _entry(threshold=0.5))
        verdict = _suspect_verdict(context)
        pii_attribution.park_suspect(
            context,
            _VALUE,
            verdict,
            target_uid=_TARGET_UID,
            target_name=_TARGET_NAME,
            writer=pii_attribution.WRITER_OBSERVED_CONTACT,
            source_ref="raw/intake/note.md",
            shadow=False,
        )
        return _escalate(
            context,
            verdict,
            client=_judge_client(verdict="alias", score=0.95, alias_relation="role-inbox"),
            apply=True,
            config=_FULL_SAMPLE_ATTRIBUTION_CONFIG,
        )

    @pytest.mark.parametrize("route", ["decisions answer", "calibration review"])
    def test_an_overturn_by_either_route_refiles_the_value(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        route: str,
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        assert outcome.placement is not None and outcome.placement.path is not None
        record = outcome.placement.path
        assert _VALUE not in (parse_frontmatter(record.read_text("utf-8"))[0].get("emails") or [])
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        _write_review_config(tmp_path / "knowledge")

        argv = _review_argv(route, audit_id, "own", tmp_path / "knowledge")
        assert main(argv) == 0, capsys.readouterr()

        assert _VALUE in str(parse_frontmatter(record.read_text("utf-8"))[0].get("emails"))

    @pytest.mark.parametrize("route", ["decisions answer", "calibration review"])
    def test_an_overturn_that_cannot_refile_says_what_to_run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        route: str,
    ) -> None:
        """``other-known`` needs an owner, which neither route takes."""
        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        _write_review_config(tmp_path / "knowledge")

        argv = _review_argv(route, audit_id, "other-known", tmp_path / "knowledge")
        assert main(argv) == 0

        output = capsys.readouterr()
        assert f"athenaeum attribution place {outcome.suspect_id}" in output.out + output.err
        assert [r["kind"] for r in read_calibration_ledger(_wiki_store(context))].count(
            "review"
        ) == 1

    @pytest.mark.parametrize("kind", ["agent", "unknown"])
    def test_an_overturn_by_a_non_person_leaves_the_item_for_a_person(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        kind: str,
    ) -> None:
        from athenaeum.calibration import calibration_summary
        from athenaeum.decisions import list_pending_decisions

        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        assert outcome.placement is not None and outcome.placement.path is not None
        record = outcome.placement.path
        before = record.read_bytes()
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        knowledge = tmp_path / "knowledge"
        _write_review_config(knowledge)

        argv = _review_argv("decisions answer", audit_id, "own", knowledge)
        assert main([*argv, "--answerer-id", "bot", "--answerer-kind", kind]) == 0

        output = capsys.readouterr()
        assert record.read_bytes() == before
        assert f"athenaeum attribution place {outcome.suspect_id}" in output.out + output.err
        assert "not a person" in output.out + output.err
        store = _wiki_store(context)
        summary = calibration_summary(store)[ATTRIBUTION_TIER_NAME]
        assert (summary["reviewed"], summary["overturned"]) == (0, 0)
        [item] = [d for d in list_pending_decisions(store) if d["id"] == audit_id]
        stamp = "agent:bot" if kind == "agent" else "unknown:unattributed"
        assert item["payload"]["recommended"] == {"by": stamp, "verdict": "own"}

        assert main(_review_argv("calibration review", audit_id, "own", knowledge)) == 0
        assert _VALUE in str(parse_frontmatter(record.read_text("utf-8"))[0].get("emails"))

    @pytest.mark.parametrize("kind", ["agent", "unknown"])
    def test_a_non_person_never_supersedes_a_persons_answer(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        kind: str,
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        assert outcome.placement is not None and outcome.placement.path is not None
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        knowledge = tmp_path / "knowledge"
        _write_review_config(knowledge)
        argv = _review_argv("decisions answer", audit_id, "own", knowledge)
        argv += ["--apply", "deferred", "--answerer-id"]
        assert main([*argv, "sam", "--answerer-kind", "human"]) == 0
        time.sleep(1.1)  # the answer files order by the second
        assert main([*argv, "bot", "--answerer-kind", kind]) == 0

        assert main(["ingest-answers", "--path", str(knowledge)]) == 0

        record = outcome.placement.path
        assert _VALUE in str(parse_frontmatter(record.read_text("utf-8"))[0].get("emails"))

    @pytest.mark.parametrize("verdict", ["alias", "own"])
    def test_a_non_persons_answer_is_recorded_once_and_never_as_a_review(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        verdict: str,
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        knowledge = tmp_path / "knowledge"
        _write_review_config(knowledge)
        argv = _review_argv("decisions answer", audit_id, verdict, knowledge)
        assert main([*argv, "--answerer-id", "bot", "--answerer-kind", "agent"]) == 0
        reply = capsys.readouterr().out
        assert "\nrecorded as a recommendation: agent:bot" in reply
        assert "applied:" not in reply

        for _ in range(3):
            assert main(["ingest-answers", "--path", str(knowledge)]) == 0
        assert "Applied 1 decision" not in capsys.readouterr().out

        kinds = [r["kind"] for r in read_calibration_ledger(_wiki_store(context))]
        assert (kinds.count("recommendation"), kinds.count("review")) == (1, 0)
        assert main(["decisions", "list", "--path", str(knowledge)]) == 0
        assert f"agent:bot recommends {verdict!r}" in capsys.readouterr().out

    @pytest.mark.parametrize("kind", ["agent", "unknown"])
    def test_a_recommendation_records_no_decision(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        kind: str,
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        knowledge = tmp_path / "knowledge"
        _write_review_config(knowledge)

        def rows(name: str) -> list[dict]:
            return [
                json.loads(line)
                for path in knowledge.rglob(name)
                for line in path.read_text(encoding="utf-8").splitlines()
            ]

        argv = _review_argv("decisions answer", audit_id, "alias", knowledge)
        assert main([*argv, "--answerer-id", "bot", "--answerer-kind", kind]) == 0

        assert rows("_resolution_claims.jsonl") == []
        assert rows("_decision_budget_events.jsonl") == []

        argv = _review_argv("decisions answer", audit_id, "own", knowledge)
        assert main([*argv, "--answerer-id", "sam", "--answerer-kind", "human"]) == 0

        [claim] = rows("_resolution_claims.jsonl")
        assert (claim["verdict"], claim["decided_by"]) == ("own", "human")
        assert [r["decision_id"] for r in rows("_decision_budget_events.jsonl")] == [audit_id]

    @pytest.mark.parametrize("verdict", ["other-unknown", "non-personal"])
    def test_an_overturn_that_leaves_the_address_filed_says_so(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        verdict: str,
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_own(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        _write_review_config(tmp_path / "knowledge")

        argv = _review_argv("calibration review", audit_id, verdict, tmp_path / "knowledge")
        assert main(argv) == 0

        said = capsys.readouterr().err
        assert outcome.placement is not None
        assert f"The address is still on {outcome.placement.path}" in said

    @pytest.mark.parametrize("route", ["decisions answer", "calibration review"])
    def test_a_review_route_refuses_undeclared_vault_data(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        route: str,
    ) -> None:
        from athenaeum.storage import UndeclaredVaultDataError

        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        assert outcome.placement is not None and outcome.placement.path is not None
        before = outcome.placement.path.read_bytes()
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        _write_review_config(tmp_path / "knowledge")

        def refuse(*_a: Any, **_k: Any) -> None:
            raise UndeclaredVaultDataError("Undeclared vault data")

        monkeypatch.setattr(pii_attribution, "require_declared_vault_data", refuse)
        argv = _review_argv(route, audit_id, "own", tmp_path / "knowledge")

        # `decisions answer` keeps the answer file and reports why it is not applied.
        assert main(argv) == (2 if route == "calibration review" else 0)

        output = capsys.readouterr()
        assert "Undeclared vault data" in output.out + output.err
        assert outcome.placement.path.read_bytes() == before
        records = read_calibration_ledger(_wiki_store(context))
        assert [r["kind"] for r in records].count("review") == 0

    @pytest.mark.parametrize(
        ("placement", "says"),
        [
            ((pii.PLACEMENT_DECLINED, "the write declined"), "the write declined"),
            ((pii.PLACEMENT_LOGGED, "re-check read non-personal"), "read non-personal"),
        ],
    )
    def test_a_placement_that_files_nothing_is_never_silent(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        placement: tuple[str, str],
        says: str,
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        _write_review_config(tmp_path / "knowledge")
        monkeypatch.setattr(
            pii,
            "place_contact_value",
            lambda *a, **k: pii.ContactPlacement(
                outcome=placement[0], verdict="own", detail=placement[1]
            ),
        )

        argv = _review_argv("calibration review", audit_id, "own", tmp_path / "knowledge")
        assert main(argv) == 0

        said = capsys.readouterr().err
        assert "not re-filed" in said
        assert says in said

    def test_a_context_that_cannot_be_built_still_records_the_review(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        audit_id = self._audit_id_for(context, outcome.suspect_id)

        def broken(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("no index")

        monkeypatch.setattr(pii_attribution, "build_attribution_context", broken)

        record, follow_up = pii_attribution.review_sampled_audit(
            _wiki_store(context), {}, audit_id=audit_id, human_verdict="own"
        )

        assert record["overturned"] is True
        assert "not re-filed (RuntimeError: no index)" in follow_up

    def test_the_refiling_uses_the_reviewed_wiki(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context(tmp_path)
        audit = {"kind": "audit", "id": "a1", "tier": ATTRIBUTION_TIER_NAME, "verdict": "alias"}
        seen: list[Any] = []

        def refile(ctx: Any, **_k: Any) -> Any:
            seen.append(ctx.location)
            return SimpleNamespace(review={"overturned": True}, placement=None)

        monkeypatch.setattr(pii_attribution, "read_calibration_ledger", lambda *a, **k: [audit])
        monkeypatch.setattr(pii_attribution, "require_declared_vault_data", lambda *a: None)
        monkeypatch.setattr(
            pii_attribution, "build_attribution_context", lambda *a, **k: context
        )
        monkeypatch.setattr(pii_attribution, "record_attribution_audit_review", refile)

        pii_attribution.review_sampled_audit(
            _wiki_store(context), {}, audit_id="a1", human_verdict="own", location="team"
        )

        assert seen == ["team"]

    @pytest.mark.parametrize("route", ["decisions answer", "calibration review"])
    def test_an_overturn_the_recheck_withholds_says_it_was_not_filed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        route: str,
    ) -> None:
        context = _context(tmp_path)
        outcome = self._sample_a_filed_alias(context, monkeypatch)
        assert outcome.placement is not None and outcome.placement.path is not None
        record = outcome.placement.path
        before = record.read_bytes()
        audit_id = self._audit_id_for(context, outcome.suspect_id)
        _write_review_config(tmp_path / "knowledge")
        monkeypatch.setattr(
            pii_attribution,
            "check_contact_attribution",
            lambda *a, **k: SimpleNamespace(disposition="suspect", checks=()),
        )

        argv = _review_argv(route, audit_id, "own", tmp_path / "knowledge")
        assert main(argv) == 0

        output = capsys.readouterr()
        said = output.out + output.err
        assert record.read_bytes() == before
        assert "not re-filed" in said
        assert "re-check returned suspect" in said
        assert f"athenaeum attribution place {outcome.suspect_id}" in said

    @pytest.mark.parametrize("route", ["decisions answer", "calibration review"])
    def test_an_overturn_in_another_tier_touches_no_contact_record(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        route: str,
    ) -> None:
        context = _context(tmp_path)
        sampled = sample_tier_decision(
            _wiki_store(context),
            tier="T1",
            proposal_id="proposal-1",
            verdict="reject",
            reason="r",
            config={"librarian": {"audit_sample_rate_t1_rejects": 1.0}},
        )
        assert sampled is not None
        audit_id = sampled["id"]
        _write_review_config(tmp_path / "knowledge")
        monkeypatch.setattr(
            pii_attribution, "build_attribution_context", _refuse_attribution_context
        )

        argv = _review_argv(route, audit_id, "approve", tmp_path / "knowledge")
        assert main(argv) == 0, capsys.readouterr()

        assert [r["kind"] for r in read_calibration_ledger(_wiki_store(context))].count(
            "review"
        ) == 1


def test_audit_review_on_a_surface_wiki_reads_and_writes_that_wikis_ledger(
    tmp_path: Path,
) -> None:
    """A context whose wiki is a surface keeps the surface's calibration ledger.

    The review reads the audit item from, and records the review in, the
    surface's ``_calibration.jsonl``, never the default wiki's (athenaeum#3919).
    """
    import dataclasses

    from athenaeum.calibration import AUDIT_KIND, REVIEW_KIND, sample_tier_decision

    context = _context(tmp_path, pages=False)
    store = _wiki_store(context)
    surface = store.directory() / "excluded"
    surface.mkdir(exist_ok=True)
    surface_context = dataclasses.replace(context, location="excluded")

    audit = sample_tier_decision(
        store,
        location="excluded",
        tier=ATTRIBUTION_TIER_NAME,
        verdict="own",
        proposal_id="suspect-on-the-surface",
        reason="masked reason",
        config=_FULL_SAMPLE_ATTRIBUTION_CONFIG,
    )
    assert audit is not None

    outcome = pii_attribution.record_attribution_audit_review(
        surface_context, audit_id=audit["id"], human_verdict="own"
    )

    assert outcome.overturned is False
    surface_records = read_calibration_ledger(store, location="excluded")
    assert [r.get("kind") for r in surface_records] == [AUDIT_KIND, REVIEW_KIND]
    assert not (store.directory("wiki") / "_calibration.jsonl").exists()


def _refuse_attribution_context(*args: Any, **kwargs: Any) -> None:
    raise AssertionError("another tier must not build an attribution context")


def _review_argv(route: str, audit_id: str, verdict: str, knowledge: Path) -> list[str]:
    flags = (
        ["--id", audit_id, "--type", "audit", "--answer", json.dumps({"verdict": verdict})]
        if route == "decisions answer"
        else ["--id", audit_id, "--verdict", verdict]
    )
    return [*route.split(), *flags, "--path", str(knowledge)]


def _write_review_config(knowledge: Path) -> None:
    (knowledge / "athenaeum.yaml").write_text(
        "storage:\n  mapping:\n    pii: excluded\n  history: none\n"
        "  routes:\n    - page_type: person\n"
        "      fields: [emails, phones, former_emails, alt_emails]\n"
        "      to: [excluded]\n"
        "librarian:\n  reasoning_tier_auditing_enabled: true\n",
        encoding="utf-8",
    )
