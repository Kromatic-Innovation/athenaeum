# SPDX-License-Identifier: Apache-2.0
"""Tests for the sensitivity recogniser protocol + registry, and the class vocabulary.

S1a (recogniser protocol + registry; athenaeum#989) and S1b (class config
resolver, read_policy inheritance, classify(); athenaeum#990) of athenaeum#910's
design note.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from athenaeum import sensitivity
from athenaeum.sensitivity import (
    ClassifiedMatch,
    ReadPolicy,
    SensitivityClass,
    SensitivityConfigError,
    SensitivityMatch,
    SensitivityRecognizer,
    available_classes,
    available_recognizers,
    classify,
    register_recognizer,
)
from athenaeum.storage_settings import resolve_sensitivity_classes
from tests.environ_support import child_environ
from tests.fixtures.phone_2027_fixtures import FALSE_POSITIVES, STILL_MATCHES
from tests.fixtures.phone_2031_fixtures import (
    FALSE_POSITIVES as FALSE_POSITIVES_2031,
)
from tests.fixtures.phone_2031_fixtures import (
    STILL_MATCHES as STILL_MATCHES_2031,
)
from tests.fixtures.street_address_fixtures import NEGATIVE_FIXTURES, POSITIVE_FIXTURES


@pytest.fixture(autouse=True)
def _isolate_registered_recognizers() -> None:
    """Snapshot/restore the in-process recogniser registry between tests.

    Mirrors :mod:`tests.test_storage`'s ``_isolate_registered_adapters``
    fixture for the same reason: a test that registers a custom recogniser
    (or attempts to and fails) must never leak state into the next test.
    """
    snapshot = dict(sensitivity._REGISTERED_RECOGNIZERS)
    try:
        yield
    finally:
        sensitivity._REGISTERED_RECOGNIZERS.clear()
        sensitivity._REGISTERED_RECOGNIZERS.update(snapshot)


# ---------------------------------------------------------------------------
# SensitivityMatch / SensitivityConfigError shape
# ---------------------------------------------------------------------------


class TestShapes:
    def test_sensitivity_match_is_a_frozen_dataclass(self) -> None:
        m = SensitivityMatch(recognizer="email", value="a@example.com", field=None, span=(0, 7))
        assert (m.recognizer, m.value, m.field, m.span) == ("email", "a@example.com", None, (0, 7))
        with pytest.raises(Exception):
            m.value = "changed"  # type: ignore[misc]

    def test_sensitivity_match_field_and_span_default_none(self) -> None:
        m = SensitivityMatch(recognizer="email", value="a@example.com")
        assert m.field is None
        assert m.span is None

    def test_sensitivity_config_error_is_a_value_error(self) -> None:
        assert issubclass(SensitivityConfigError, ValueError)

    def test_protocol_shape(self) -> None:
        # AC1: the protocol carries a `name` attribute and a keyword-only
        # `detect(*, text, frontmatter)` method.
        assert hasattr(SensitivityRecognizer, "detect")
        recognizers = available_recognizers(None)
        for rec in recognizers.values():
            assert isinstance(rec, SensitivityRecognizer)
            assert isinstance(rec.name, str) and rec.name


# ---------------------------------------------------------------------------
# register_recognizer — the three documented outcomes (AC2)
# ---------------------------------------------------------------------------


class TestRegisterRecognizer:
    def test_cannot_shadow_builtin(self) -> None:
        class _FakeEmail:
            name = "email"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return []

        with pytest.raises(SensitivityConfigError, match="shadows a built-in"):
            register_recognizer(_FakeEmail())

    def test_cannot_shadow_builtin_even_with_replace(self) -> None:
        class _FakePhone:
            name = "phone"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return []

        with pytest.raises(SensitivityConfigError, match="shadows a built-in"):
            register_recognizer(_FakePhone(), replace=True)

    def test_duplicate_registration_raises_without_replace(self) -> None:
        class _Custom:
            name = "custom-dup"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return []

        register_recognizer(_Custom())
        with pytest.raises(SensitivityConfigError, match="already registered"):
            register_recognizer(_Custom())

    def test_replace_true_overrides(self) -> None:
        class _CustomV1:
            name = "custom-replace"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return [SensitivityMatch(recognizer=self.name, value="v1")]

        class _CustomV2:
            name = "custom-replace"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return [SensitivityMatch(recognizer=self.name, value="v2")]

        register_recognizer(_CustomV1())
        register_recognizer(_CustomV2(), replace=True)
        result = available_recognizers(None)["custom-replace"].detect(text="", frontmatter=None)
        assert result == [SensitivityMatch(recognizer="custom-replace", value="v2")]


# ---------------------------------------------------------------------------
# available_recognizers — built-ins union code-registered; config never
# springs one into existence (AC3)
# ---------------------------------------------------------------------------


class TestAvailableRecognizers:
    def test_builtins_present_by_default(self) -> None:
        recognizers = available_recognizers(None)
        assert {"email", "phone"} <= set(recognizers)

    def test_config_naming_an_unregistered_recognizer_does_not_create_one(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "custom": {"recognizers": ["totally-unregistered-recognizer"]}
                }
            }
        }
        recognizers = available_recognizers(config)
        assert "totally-unregistered-recognizer" not in recognizers
        # Built-ins are unaffected by an unrelated config block.
        assert {"email", "phone"} <= set(recognizers)

    def test_custom_recognizer_indistinguishable_in_shape_from_builtins(self) -> None:
        class _Custom:
            name = "custom-shape"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return [SensitivityMatch(recognizer=self.name, value="x")]

        register_recognizer(_Custom())
        recognizers = available_recognizers(None)
        assert set(["email", "phone", "custom-shape"]) <= set(recognizers)
        # Every entry — built-in or custom — is reached the same way: a plain
        # dict lookup returning something satisfying the SAME protocol, with
        # no is-builtin flag or wrapper distinguishing the two populations.
        for name in ("email", "phone", "custom-shape"):
            rec = recognizers[name]
            assert isinstance(rec, SensitivityRecognizer)
            assert rec.name == name
            assert isinstance(rec.detect(text="", frontmatter=None), list)


# ---------------------------------------------------------------------------
# Built-in registration happens through the public call, at import time (AC4)
# ---------------------------------------------------------------------------


class TestBuiltinRegistrationCall:
    def test_email_and_phone_are_registered_at_import_time(self) -> None:
        # No test in this module calls register_recognizer(email/phone) —
        # they must already be present purely from having imported the module.
        assert "email" in sensitivity._REGISTERED_RECOGNIZERS
        assert "phone" in sensitivity._REGISTERED_RECOGNIZERS

    def test_builtin_names_are_the_protected_set(self) -> None:
        assert sensitivity._BUILTIN_RECOGNIZER_NAMES == frozenset(
            {"email", "phone", "street-address"}
        )


# ---------------------------------------------------------------------------
# detect() purity/offline-ness + phone false-positive suppression (AC5)
# ---------------------------------------------------------------------------


class TestEmailRecognizer:
    def test_detects_emails_with_spans(self) -> None:
        rec = available_recognizers(None)["email"]
        text = "reach alice@example.com or bob@example.com"
        matches = rec.detect(text=text, frontmatter=None)
        assert [m.value for m in matches] == ["alice@example.com", "bob@example.com"]
        for m in matches:
            assert m.recognizer == "email"
            assert m.span is not None
            start, end = m.span
            assert text[start:end] == m.value

    def test_no_match_returns_empty_list(self) -> None:
        rec = available_recognizers(None)["email"]
        assert rec.detect(text="no email here", frontmatter=None) == []

    def test_repeated_value_yields_one_match_per_occurrence(self) -> None:
        # Option (a)'s span decision: unlike find_inline_emails (deduped),
        # each occurrence gets its own SensitivityMatch with its own span.
        rec = available_recognizers(None)["email"]
        text = "alice@example.com and again alice@example.com"
        matches = rec.detect(text=text, frontmatter=None)
        assert len(matches) == 2
        assert matches[0].span != matches[1].span


class TestPhoneRecognizer:
    def test_detects_phones_with_spans(self) -> None:
        rec = available_recognizers(None)["phone"]
        text = "call +1-555-0100 now"
        matches = rec.detect(text=text, frontmatter=None)
        assert [m.value for m in matches] == ["+1-555-0100"]
        start, end = matches[0].span
        assert text[start:end] == "+1-555-0100"

    def test_repeated_value_yields_one_match_per_occurrence(self) -> None:
        rec = available_recognizers(None)["phone"]
        text = "call +1-555-0100 now and again +1-555-0100 later"
        matches = rec.detect(text=text, frontmatter=None)
        assert len(matches) == 2
        assert matches[0].value == matches[1].value == "+1-555-0100"
        assert matches[0].span != matches[1].span

    def test_no_match_returns_empty_list(self) -> None:
        rec = available_recognizers(None)["phone"]
        assert rec.detect(text="issue athenaeum#427 page 12", frontmatter=None) == []

    @pytest.mark.parametrize(
        "text",
        [
            "Last contact: 2015-12-03 per CRM",  # ISO date (athenaeum#500)
            "Active 2019-2020 season",  # year range
            "uid 00075741 tail",  # bare id fragment below E.164 band
            "closed 2026-04-27)\n\n1 item done",  # line-spanning bleed (athenaeum#683)
            "see 9798183760910 elsewhere",  # bare ISBN-13 (athenaeum#732)
            "410-414-416-412",  # 4-group single-dash list (athenaeum#732)
        ],
    )
    def test_suppresses_excluded_phone_shapes(self, text: str) -> None:
        # AC5: is_excluded_phone_shape's exclusions (ISO dates, year ranges,
        # bare id/analytics fragments, line-spanning bleed, bare ISBN-13, and
        # the 4-group-no-plus list shape) must still be suppressed.
        rec = available_recognizers(None)["phone"]
        assert rec.detect(text=text, frontmatter=None) == []

    @pytest.mark.parametrize(
        "text",
        [
            'the business entity "Kromatic" (QBO realm 1008563730)',
            "prod GA4 stream (`G-EYDNWEV55B`, stream `5139685489`)",
            "billing realm: 1008563730 for the tenant",
        ],
    )
    def test_suppresses_labeled_identifier_prefixes(self, text: str) -> None:
        # AC5: has_labeled_identifier_prefix's exclusions (athenaeum#732) must
        # still be suppressed.
        rec = available_recognizers(None)["phone"]
        assert rec.detect(text=text, frontmatter=None) == []

    def test_label_does_not_eat_an_unrelated_following_phone(self) -> None:
        rec = available_recognizers(None)["phone"]
        matches = rec.detect(text="realm42 917-231-6130", frontmatter=None)
        assert [m.value for m in matches] == ["917-231-6130"]

    @pytest.mark.parametrize(
        "example",
        [pytest.param(text, id=label) for label, text in FALSE_POSITIVES],
    )
    def test_suppresses_second_false_positive_class_2027(self, example: str) -> None:
        # AC5: fixtures shared with find_inline_phones (athenaeum#2027) so
        # the two detection paths cannot drift.
        rec = available_recognizers(None)["phone"]
        assert rec.detect(text=example, frontmatter=None) == []

    @pytest.mark.parametrize(
        "text,expected",
        [pytest.param(text, expected, id=label) for label, text, expected in STILL_MATCHES],
    )
    def test_still_matches_2027(self, text: str, expected: str) -> None:
        rec = available_recognizers(None)["phone"]
        matches = rec.detect(text=text, frontmatter=None)
        assert [m.value for m in matches] == [expected]

    @pytest.mark.parametrize(
        "example",
        [pytest.param(text, id=label) for label, text in FALSE_POSITIVES_2031],
    )
    def test_suppresses_third_false_positive_class_2031(self, example: str) -> None:
        # Fixtures shared with find_inline_phones (issue athenaeum#2031) so
        # the two detection paths cannot drift.
        rec = available_recognizers(None)["phone"]
        assert rec.detect(text=example, frontmatter=None) == []

    @pytest.mark.parametrize(
        "text,expected",
        [
            pytest.param(text, expected, id=label)
            for label, text, expected in STILL_MATCHES_2031
        ],
    )
    def test_still_matches_2031(self, text: str, expected: str) -> None:
        rec = available_recognizers(None)["phone"]
        matches = rec.detect(text=text, frontmatter=None)
        assert [m.value for m in matches] == [expected]


class TestStreetAddressRecognizer:
    """Issue athenaeum#991 (S2). Fixture-bounded — see
    ``tests/fixtures/street_address_fixtures.py``'s header comment for the
    in-scope forms and non-goals this class scores the recogniser against.
    """

    def test_positive_fixtures_each_match_the_expected_value(self) -> None:
        rec = available_recognizers(None)["street-address"]
        for fixture_id, text, expected in POSITIVE_FIXTURES:
            values = [m.value for m in rec.detect(text=text, frontmatter=None)]
            assert values == [expected], fixture_id

    def test_negative_fixtures_never_match(self) -> None:
        # AC: non-goals (non-US formats, PO-box-only, bare postal codes) and
        # the named false-positive shapes (numbered list item, version/build
        # string, date-like run, labeled record id) must not fire.
        rec = available_recognizers(None)["street-address"]
        for fixture_id, text in NEGATIVE_FIXTURES:
            values = [m.value for m in rec.detect(text=text, frontmatter=None)]
            assert values == [], fixture_id

    def test_precision_and_recall_on_the_committed_fixture_set(self) -> None:
        # Thresholds: 1.0 for both. The fixture set is small (10 positive /
        # 13 negative) and hand-curated to be EXACTLY the forms this slice
        # claims to cover (recall) and the exact false-positive shapes it
        # commits not to fire on (precision) -- unlike the open-ended
        # detection this issue explicitly scopes out, there is no accepted
        # miss on a fixture we ourselves wrote into the corpus. A single
        # miss here means either a claimed in-scope form silently stopped
        # matching (recall regression) or a named non-goal/false-positive
        # shape started firing (precision regression) -- both are real
        # regressions this design's own "individually justified suppression"
        # posture (design note §1, the phone-recogniser precedent) commits
        # to catching, not noise to tolerate with a looser threshold.
        recall_threshold = 1.0
        precision_threshold = 1.0

        rec = available_recognizers(None)["street-address"]

        true_positives = 0
        for _fixture_id, text, expected in POSITIVE_FIXTURES:
            values = [m.value for m in rec.detect(text=text, frontmatter=None)]
            if values == [expected]:
                true_positives += 1
        recall = true_positives / len(POSITIVE_FIXTURES)

        false_positives = 0
        for _fixture_id, text in NEGATIVE_FIXTURES:
            false_positives += len(rec.detect(text=text, frontmatter=None))
        # Precision over the combined positive+negative corpus: every
        # positive fixture contributes exactly one true positive when
        # matched; every match on a negative fixture is a false positive.
        total_positive_matches = sum(
            len(rec.detect(text=text, frontmatter=None)) for _fid, text, _exp in POSITIVE_FIXTURES
        )
        precision = (
            true_positives / (total_positive_matches + false_positives)
            if (total_positive_matches + false_positives)
            else 1.0
        )

        assert recall >= recall_threshold, recall
        assert precision >= precision_threshold, precision

    def test_purity_and_determinism_covered_generically(self) -> None:
        # detect()'s purity/offline/determinism is asserted generically by
        # TestDetectIsPureAndOffline below (it iterates every registered
        # recogniser, including this one, and this module imports nothing
        # network/filesystem-capable). This test just pins that the
        # recogniser participates in that generic sweep, so a future refactor
        # that narrows the sweep's scope cannot silently stop covering it.
        assert "street-address" in available_recognizers(None)

    def test_bound_to_pii_by_default_all_three_recognizers(self) -> None:
        classes = available_classes(None)
        assert classes["pii"].recognizers == ("email", "phone", "street-address")

    def test_partition_invariant_still_holds_on_default_config(self) -> None:
        # AC: available_classes() on the default config raises nothing.
        classes = available_classes(None)
        assert set(classes) == {"pii"}

    def test_frontmatter_accepted_but_not_consulted(self) -> None:
        rec = available_recognizers(None)["street-address"]
        assert rec.detect(text="123 Maple Street", frontmatter={"anything": "x"}) == rec.detect(
            text="123 Maple Street", frontmatter=None
        )

    def test_no_match_returns_empty_list(self) -> None:
        rec = available_recognizers(None)["street-address"]
        assert rec.detect(text="nothing address-shaped here", frontmatter=None) == []

    def test_matches_carry_correct_spans(self) -> None:
        rec = available_recognizers(None)["street-address"]
        text = "Please deliver the package to 742 Evergreen Terrace before 5pm."
        matches = rec.detect(text=text, frontmatter=None)
        assert len(matches) == 1
        start, end = matches[0].span
        assert text[start:end] == matches[0].value == "742 Evergreen Terrace"


class TestDetectIsPureAndOffline:
    def test_no_module_level_io_or_network_symbol_imported(self) -> None:
        # AC5: pure, offline, deterministic. sensitivity.py imports nothing
        # network- or filesystem-capable (see the module's own layering note).
        src = Path(sensitivity.__file__).read_text(encoding="utf-8")
        for forbidden in ("socket", "requests", "urllib", "httpx", " open(", "atomic_write_text"):
            assert forbidden not in src, forbidden

    def test_detect_is_deterministic(self) -> None:
        text = "alice@example.com and +1-555-0100"
        for rec in available_recognizers(None).values():
            first = rec.detect(text=text, frontmatter=None)
            second = rec.detect(text=text, frontmatter=None)
            assert first == second


# ---------------------------------------------------------------------------
# pii.py is untouched (AC7) — a repo-level check, not a unit test of
# behaviour, but cheap and load-bearing enough to assert here.
# ---------------------------------------------------------------------------


class TestPiiModuleUntouched:
    def test_pii_public_detectors_still_importable_and_unchanged_shape(self) -> None:
        from athenaeum.contact_patterns import (
            find_inline_emails,
        )
        from athenaeum.pii import (
            find_inline_phones,
        )

        assert find_inline_emails("a@example.com") == ["a@example.com"]
        assert find_inline_phones("call +1-555-0100 now") == ["+1-555-0100"]


# ---------------------------------------------------------------------------
# Import-time side effects (AC8) — fresh interpreter, track every open()
# ---------------------------------------------------------------------------


#: The exact path macOS's stdlib `platform`/`sysconfig` version probe opens
#: as a side effect of interpreter startup (not athenaeum code) -- CPython's
#: own machinery reads this file by this precise path on every macOS import,
#: never a prefix/substring (athenaeum#2255 cause 5). Tolerating only this
#: EXACT literal, rather than a blanket macOS-path allowance, keeps the
#: open-tracker able to catch a genuinely unexpected open of a NEARBY macOS
#: system file -- see the positive control below.
_MACOS_VERSION_PROBE_PATH = "/System/Library/CoreServices/SystemVersion.plist"


def test_import_has_no_file_io_beyond_module_source_loading() -> None:
    """Importing athenaeum.sensitivity reads/writes no data file (AC8).

    Runs in a FRESH interpreter (a subprocess) so nothing already imported by
    the test session's own collection masks a real side effect. Every
    ``open()`` call made while importing the module is recorded; the only
    tolerated opens are Python's own module-source loading (``.py``/``.pyc``,
    ``__pycache__``) and, by EXACT path, macOS's stdlib version probe (see
    ``_MACOS_VERSION_PROBE_PATH`` above) — anything else (a wiki page, a
    config file, a knowledge corpus path) would mean the module does I/O
    merely by being imported, which the design note's layering note says it
    must not.
    """
    src_root = Path(__file__).resolve().parent.parent / "src"
    script = f"""
import builtins
opened = []
_real_open = builtins.open

def _tracking_open(file, *a, **kw):
    opened.append(str(file))
    return _real_open(file, *a, **kw)

builtins.open = _tracking_open

import athenaeum.sensitivity  # noqa: F401

def _is_source_load(p):
    if p.endswith(".py") or p.endswith(".pyc") or "__pycache__" in p:
        return True
    return p == {_MACOS_VERSION_PROBE_PATH!r}

non_source = [p for p in opened if not _is_source_load(p)]
assert non_source == [], f"unexpected file I/O during import: {{non_source!r}}"
print("OK")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env=child_environ({"PYTHONPATH": str(src_root), "PATH": "/usr/bin:/bin"}),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


def test_import_io_tracker_still_catches_an_unexpected_non_source_open() -> None:
    """Positive control for the test above (athenaeum#2255 cause 5 AC):
    proves the tracker genuinely CATCHES a non-tolerated open, so the
    macOS-probe exact-path tolerance above cannot silently widen into a
    blanket allowance without this test going red. Injects an open of a
    throwaway file created inside the very same subprocess -- no real
    filesystem assumption beyond ``tempfile`` itself."""
    src_root = Path(__file__).resolve().parent.parent / "src"
    script = f"""
import builtins
import tempfile

opened = []
_real_open = builtins.open

def _tracking_open(file, *a, **kw):
    opened.append(str(file))
    return _real_open(file, *a, **kw)

builtins.open = _tracking_open

import athenaeum.sensitivity  # noqa: F401

# Simulate a regression: some import-time code path opens an unexpected,
# non-source file.
fd, injected_path = tempfile.mkstemp()
import os as _os
_os.close(fd)
_tracking_open(injected_path).close()

def _is_source_load(p):
    if p.endswith(".py") or p.endswith(".pyc") or "__pycache__" in p:
        return True
    return p == {_MACOS_VERSION_PROBE_PATH!r}

non_source = [p for p in opened if not _is_source_load(p)]
assert non_source == [injected_path], f"tracker missed the injected open: {{non_source!r}}"
print("CAUGHT")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env=child_environ({"PYTHONPATH": str(src_root), "PATH": "/usr/bin:/bin"}),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CAUGHT" in result.stdout


# ===========================================================================
# S1b (athenaeum#990) — the class-vocabulary half: resolve_sensitivity_classes,
# SensitivityClass/available_classes, read_policy inheritance, classify().
# ===========================================================================


# ---------------------------------------------------------------------------
# resolve_sensitivity_classes (storage_settings.py) — raw, still-unvalidated blocks
# ---------------------------------------------------------------------------


class TestResolveSensitivityClasses:
    def test_returns_empty_dict_when_key_absent(self) -> None:
        assert resolve_sensitivity_classes(None) == {}
        assert resolve_sensitivity_classes({}) == {}
        assert resolve_sensitivity_classes({"sensitivity": {}}) == {}

    def test_reads_sensitivity_classes_block(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "hipaa": {"recognizers": [], "read_policy": {"access": "confidential"}},
                }
            }
        }
        result = resolve_sensitivity_classes(config)
        assert result == {
            "hipaa": {"recognizers": [], "read_policy": {"access": "confidential"}}
        }

    def test_drops_non_dict_and_blank_entries_defensively(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "": {"read_policy": {"access": "open"}},
                    "  ": {"read_policy": {"access": "open"}},
                    "good": {"read_policy": {"access": "open"}},
                    "bad": "not-a-dict",
                    123: {"read_policy": {"access": "open"}},
                }
            }
        }
        result = resolve_sensitivity_classes(config)
        assert set(result) == {"good"}

    def test_not_seeded_in_defaults(self) -> None:
        from athenaeum.config_core import _DEFAULTS

        assert "sensitivity" not in _DEFAULTS


# ---------------------------------------------------------------------------
# Fresh-install behavior unchanged (AC: "A fresh install's behaviour is
# unchanged") — the built-in `pii` class comes from the module constant.
# ---------------------------------------------------------------------------


class TestBuiltinPiiClass:
    def test_pii_class_resolved_with_no_config(self) -> None:
        classes = available_classes(None)
        assert set(classes) == {"pii"}
        pii = classes["pii"]
        assert pii == SensitivityClass(
            name="pii",
            recognizers=("email", "phone", "street-address"),
            # athenaeum#3304: the built-in class has no read policy.
            read_policy=None,
        )

    def test_pii_class_comes_from_the_module_constant(self) -> None:
        assert "pii" in sensitivity._BUILTIN_CLASSES
        assert sensitivity._BUILTIN_CLASSES["pii"]["recognizers"] == [
            "email",
            "phone",
            "street-address",
        ]

    def test_pii_not_seeded_in_config_defaults(self) -> None:
        # The shipped default lives in sensitivity._BUILTIN_CLASSES, not
        # config_core._DEFAULTS (design note §2.4's rule) — an empty config still
        # resolves it via available_classes, never via _DEFAULTS.
        from athenaeum.config_core import _DEFAULTS

        assert resolve_sensitivity_classes({}) == {}
        assert "sensitivity" not in _DEFAULTS
        assert available_classes({})["pii"].recognizers == (
            "email",
            "phone",
            "street-address",
        )


# ---------------------------------------------------------------------------
# available_classes — operator override of a built-in class name
# ---------------------------------------------------------------------------


class TestAvailableClassesOverride:
    def test_operator_can_redefine_pii_read_policy(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "pii": {
                        "recognizers": ["email"],
                        "read_policy": {"access": "confidential"},
                    }
                }
            }
        }
        classes = available_classes(config)
        assert classes["pii"].read_policy == ReadPolicy(access="confidential", audience=())
        assert classes["pii"].recognizers == ("email",)

    def test_override_is_wholesale_not_field_merged(self) -> None:
        # An operator override that omits `recognizers:` gets an EMPTY
        # recogniser list, not the built-in's — the whole block replaces,
        # it does not merge field-by-field.
        config = {
            "sensitivity": {
                "classes": {"pii": {"read_policy": {"access": "confidential"}}}
            }
        }
        classes = available_classes(config)
        assert classes["pii"].recognizers == ()
        assert classes["pii"].read_policy.access == "confidential"

    def test_operator_can_define_a_brand_new_class(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "hipaa": {
                        "recognizers": [],
                        "read_policy": {"access": "confidential", "audience": ["compliance"]},
                    }
                }
            }
        }
        classes = available_classes(config)
        assert set(classes) == {"pii", "hipaa"}
        assert classes["hipaa"].read_policy == ReadPolicy(
            access="confidential", audience=("compliance",)
        )
        assert classes["hipaa"].recognizers == ()


# ---------------------------------------------------------------------------
# Partition invariant (design note §7 Decision D6)
# ---------------------------------------------------------------------------


class TestPartitionInvariant:
    def test_recognizer_bound_to_two_classes_raises(self) -> None:
        class _Custom:
            name = "custom-partition"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return []

        register_recognizer(_Custom())
        config = {
            "sensitivity": {
                "classes": {
                    "a": {
                        "recognizers": ["custom-partition"],
                        "read_policy": {"access": "open"},
                    },
                    "b": {
                        "recognizers": ["custom-partition"],
                        "read_policy": {"access": "open"},
                    },
                }
            }
        }
        with pytest.raises(SensitivityConfigError, match="custom-partition"):
            available_classes(config)

    def test_same_recognizer_named_twice_in_one_class_is_fine(self) -> None:
        class _Custom:
            name = "custom-dup-in-one-class"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return []

        register_recognizer(_Custom())
        config = {
            "sensitivity": {
                "classes": {
                    "a": {
                        "recognizers": ["custom-dup-in-one-class", "custom-dup-in-one-class"],
                        "read_policy": {"access": "open"},
                    }
                }
            }
        }
        classes = available_classes(config)
        assert classes["a"].recognizers == (
            "custom-dup-in-one-class",
            "custom-dup-in-one-class",
        )


# ---------------------------------------------------------------------------
# Unknown recognizer names fail loud
# ---------------------------------------------------------------------------


class TestUnknownRecognizerFailsLoud:
    def test_unknown_recognizer_name_raises(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "a": {
                        "recognizers": ["not-registered-anywhere"],
                        "read_policy": {"access": "open"},
                    }
                }
            }
        }
        with pytest.raises(SensitivityConfigError, match="not-registered-anywhere"):
            available_classes(config)


# ---------------------------------------------------------------------------
# Empty recognizers: [] honoured literally
# ---------------------------------------------------------------------------


class TestEmptyRecognizersHonoredLiterally:
    def test_explicit_empty_list_yields_no_recognizers(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "classified": {
                        "recognizers": [],
                        "read_policy": {"access": "personal"},
                    }
                }
            }
        }
        classes = available_classes(config)
        assert classes["classified"].recognizers == ()

    def test_omitted_recognizers_key_also_yields_empty(self) -> None:
        config = {
            "sensitivity": {"classes": {"classified": {"read_policy": {"access": "personal"}}}}
        }
        classes = available_classes(config)
        assert classes["classified"].recognizers == ()

    def test_never_auto_detected_only_reachable_via_classify_no_route(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "classified": {
                        "recognizers": [],
                        "read_policy": {"access": "personal"},
                    }
                }
            }
        }
        # No recognizer feeds "classified", so classify() can never route a
        # match to it — it is only reachable by explicit tagging.
        matches = classify(text="anything at all", config=config)
        assert all(m.sensitivity_class != "classified" for m in matches)


# ---------------------------------------------------------------------------
# read_policy inheritance — default-fill only (design note §4)
# ---------------------------------------------------------------------------


class TestReadPolicyInheritance:
    _CONFIG = {
        "sensitivity": {
            "classes": {
                "classified": {
                    "recognizers": [],
                    "read_policy": {"access": "personal", "audience": ["cleared"]},
                },
                "secret": {
                    "inherits": "classified",
                    "read_policy": {"audience": ["cleared-secret"]},
                },
                "top-secret": {
                    "inherits": "secret",
                    "read_policy": {"audience": ["cleared-top-secret"]},
                },
            }
        }
    }

    def test_child_inherits_unset_field_from_parent(self) -> None:
        classes = available_classes(self._CONFIG)
        # "secret" doesn't set access — it takes classified's.
        assert classes["secret"].read_policy.access == "personal"
        assert classes["secret"].read_policy.audience == ("cleared-secret",)

    def test_multi_hop_chain_resolves_parent_first(self) -> None:
        classes = available_classes(self._CONFIG)
        assert classes["top-secret"].read_policy.access == "personal"
        assert classes["top-secret"].read_policy.audience == ("cleared-top-secret",)

    def test_explicit_child_field_always_wins(self) -> None:
        classes = available_classes(self._CONFIG)
        policy = classes["secret"].read_policy
        assert (policy.access, policy.audience) == ("personal", ("cleared-secret",))

    def test_child_may_resolve_looser_than_parent(self) -> None:
        # No monotonic-restriction floor (design note §7 Decision D4): a
        # child may set a WEAKER access than its parent.
        config = {
            "sensitivity": {
                "classes": {
                    "parent-strict": {
                        "recognizers": [],
                        "read_policy": {"access": "personal"},
                    },
                    "child-loose": {
                        "inherits": "parent-strict",
                        "read_policy": {"access": "open"},
                    },
                }
            }
        }
        classes = available_classes(config)
        assert classes["parent-strict"].read_policy.access == "personal"
        assert classes["child-loose"].read_policy.access == "open"


# ---------------------------------------------------------------------------
# Inheritance cycles and dangling parents
# ---------------------------------------------------------------------------


class TestInheritanceCyclesAndDangling:
    def test_self_inherit_raises(self) -> None:
        config = {
            "sensitivity": {
                "classes": {"a": {"inherits": "a", "read_policy": {"access": "open"}}}
            }
        }
        with pytest.raises(SensitivityConfigError, match="cycle"):
            available_classes(config)

    def test_two_hop_cycle_raises(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "a": {"inherits": "b", "read_policy": {}},
                    "b": {"inherits": "a", "read_policy": {"access": "open"}},
                }
            }
        }
        with pytest.raises(SensitivityConfigError, match="cycle"):
            available_classes(config)

    def test_multi_hop_cycle_names_all_members(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "a": {"inherits": "b", "read_policy": {"access": "open"}},
                    "b": {"inherits": "c", "read_policy": {}},
                    "c": {"inherits": "a", "read_policy": {}},
                }
            }
        }
        with pytest.raises(SensitivityConfigError) as excinfo:
            available_classes(config)
        message = str(excinfo.value)
        assert "cycle" in message
        for name in ("a", "b", "c"):
            assert name in message

    def test_dangling_parent_raises_naming_missing_parent(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "child": {"inherits": "does-not-exist", "read_policy": {}}
                }
            }
        }
        with pytest.raises(SensitivityConfigError, match="does-not-exist"):
            available_classes(config)


# ---------------------------------------------------------------------------
# read_policy.access validation against screening._ACCESS_RANK; audience
# unvalidated
# ---------------------------------------------------------------------------


class TestAccessAndAudienceValidation:
    @pytest.mark.parametrize("level", ["open", "internal", "confidential", "personal"])
    def test_valid_access_levels_accepted(self, level: str) -> None:
        config = {
            "sensitivity": {"classes": {"a": {"read_policy": {"access": level}}}}
        }
        classes = available_classes(config)
        assert classes["a"].read_policy.access == level

    def test_out_of_vocabulary_access_raises(self) -> None:
        config = {
            "sensitivity": {"classes": {"a": {"read_policy": {"access": "top-clearance"}}}}
        }
        with pytest.raises(SensitivityConfigError, match="top-clearance"):
            available_classes(config)

    def test_unset_access_with_no_inheritance_raises(self) -> None:
        config = {"sensitivity": {"classes": {"a": {"read_policy": {}}}}}
        with pytest.raises(SensitivityConfigError):
            available_classes(config)

    def test_audience_is_unvalidated_opaque_role_list(self) -> None:
        config = {
            "sensitivity": {
                "classes": {
                    "a": {
                        "read_policy": {
                            "access": "confidential",
                            "audience": ["anything-goes", "not-a-known-role"],
                        }
                    }
                }
            }
        }
        classes = available_classes(config)
        assert classes["a"].read_policy.audience == ("anything-goes", "not-a-known-role")


# ---------------------------------------------------------------------------
# classify()
# ---------------------------------------------------------------------------


class TestClassify:
    def test_no_matches_returns_empty_list(self) -> None:
        assert classify(text="nothing sensitive here") == []

    def test_one_match_routes_to_its_class(self) -> None:
        results = classify(text="reach alice@example.com for details")
        assert len(results) == 1
        assert isinstance(results[0], ClassifiedMatch)
        assert results[0].sensitivity_class == "pii"
        assert results[0].match.value == "alice@example.com"

    def test_two_recognizers_bound_to_different_classes_both_match_same_text(self) -> None:
        # design note §7 Decision D6's escape hatch: two thin recognisers
        # wrapping the same detection function, each bound to a different
        # class, both fire on the same value.
        class _DupA:
            name = "dup-a"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return [SensitivityMatch(recognizer=self.name, value="shared-value")]

        class _DupB:
            name = "dup-b"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return [SensitivityMatch(recognizer=self.name, value="shared-value")]

        register_recognizer(_DupA())
        register_recognizer(_DupB())
        config = {
            "sensitivity": {
                "classes": {
                    "class-a": {
                        "recognizers": ["dup-a"],
                        "read_policy": {"access": "internal"},
                    },
                    "class-b": {
                        "recognizers": ["dup-b"],
                        "read_policy": {"access": "internal"},
                    },
                }
            }
        }
        results = classify(text="irrelevant", config=config)
        assert len(results) == 2
        assert {r.sensitivity_class for r in results} == {"class-a", "class-b"}
        assert all(r.match.value == "shared-value" for r in results)

    def test_frontmatter_is_threaded_through_to_recognizers(self) -> None:
        class _FieldRecognizer:
            name = "field-recognizer"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                if frontmatter and frontmatter.get("secret_field"):
                    return [
                        SensitivityMatch(
                            recognizer=self.name,
                            value=frontmatter["secret_field"],
                            field="secret_field",
                        )
                    ]
                return []

        register_recognizer(_FieldRecognizer())
        config = {
            "sensitivity": {
                "classes": {
                    "custom": {
                        "recognizers": ["field-recognizer"],
                        "read_policy": {"access": "internal"},
                    }
                }
            }
        }
        results = classify(
            text="", frontmatter={"secret_field": "sensitive-value"}, config=config
        )
        assert len(results) == 1
        assert results[0].sensitivity_class == "custom"
        assert results[0].match.field == "secret_field"

    def test_unbound_recognizer_contributes_nothing(self) -> None:
        # A recognizer that's registered but not named by any class's
        # recognizers: list is a legal no-route case, not an error.
        class _Unbound:
            name = "unbound-recognizer"

            def detect(self, *, text: str, frontmatter=None) -> list[SensitivityMatch]:
                return [SensitivityMatch(recognizer=self.name, value="x")]

        register_recognizer(_Unbound())
        results = classify(text="anything")
        assert all(r.match.recognizer != "unbound-recognizer" for r in results)
