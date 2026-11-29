# SPDX-License-Identifier: Apache-2.0
"""Offline proof that nothing this issue adds runs in ci.yml, becomes a
required check, or is selected by evals.yml (issue athenaeum#1521 AC6).

UNMARKED — no network, no credential; reads the committed workflow/config
files directly (the "most direct way the repo already uses" — see
``tests/test_retrieval_golden_1420.py``'s docstring, which reasons about
the same `pyproject.toml` addopts/markers mechanism in prose; this module
asserts it mechanically instead).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pytest_ini_options() -> dict[str, object]:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    result = data["tool"]["pytest"]["ini_options"]
    assert isinstance(result, dict)
    return result


def test_rollout_marker_is_registered() -> None:
    markers = _pytest_ini_options()["markers"]
    assert any(str(m).startswith("rollout:") for m in markers)


def test_default_addopts_deselects_rollout() -> None:
    addopts = str(_pytest_ini_options()["addopts"])
    assert "not rollout" in addopts
    # Same for its siblings, so a regression here would also be caught by
    # existing behaviour -- belt and suspenders on the one line that matters.
    assert "not eval" in addopts
    assert "not embedding" in addopts


def test_ci_yml_test_job_uses_default_addopts_no_marker_override() -> None:
    """ci.yml's `test` job must invoke plain `pytest tests/ ...` with no `-m`
    override -- that is what makes the default addopts (which excludes
    `rollout`, proven above) the actual selection CI runs, rather than an
    independent `-m` expression that could silently diverge from it."""
    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    match = re.search(r"Run tests\s*\n\s*run:\s*(.+)", ci_yml)
    assert match, "could not find the ci.yml 'Run tests' step"
    command = match.group(1)
    assert "pytest tests/" in command
    assert " -m " not in command, (
        f"ci.yml's test step now overrides -m directly: {command!r} -- if it "
        "ever adds 'rollout' to a positive selection this test must fail"
    )


def test_ci_yml_never_mentions_rollout_or_containment() -> None:
    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "rollout" not in ci_yml
    assert "containment" not in ci_yml


def test_evals_yml_never_selects_rollout_marker() -> None:
    """evals.yml's `eval` job selects `-m eval` only, and `embedding-suite`
    selects `-m embedding` only -- a rollout-marked test must never be
    reachable from EITHER, since neither is the required CI gate but both
    ARE workflows that spend real money."""
    evals_yml = (REPO_ROOT / ".github" / "workflows" / "evals.yml").read_text(encoding="utf-8")
    assert "-m rollout" not in evals_yml
    assert "rollout" not in evals_yml
    assert "containment" not in evals_yml


# --- athenaeum#1742: the split cannot drift back together -----------------
#
# PR athenaeum#1740 shipped a regression in test_render_report_leads_with_pull_no_call_rate
# (the athenaeum#1523 report-ordering contract) green, because the whole module
# carried pytest.mark.rollout even though it makes no LLM call and spawns no
# `claude` binary -- the marker deselected it from ci.yml's default job by
# construction. The two tests below pin the fix and guard against it drifting
# back: one proves every REMAINING rollout-marked module in this directory
# actually spends tokens, the other pins the specific modules that must NOT
# carry a deselecting marker.

_EVALS_DIR = REPO_ROOT / "tests" / "evals"

# A module carrying one of these markers is deselected by ci.yml's default
# `pytest tests/` invocation (proven above). Matches this directory's own
# convention -- a single module-level `pytestmark = pytest.mark.<name>` line,
# with nothing else on it (per-test/per-param marks, e.g. test_recall_eval.py's
# `pytest.param(..., marks=pytest.mark.embedding)`, are a second axis this
# helper deliberately does not chase -- the module-level mark already governs
# whether the file is reachable by default).
_MODULE_MARKER_RE = re.compile(
    r"^pytestmark\s*=\s*pytest\.mark\.(eval|embedding|rollout|nightly|calibration)\s*$",
    re.MULTILINE,
)

# Textual proof a test file genuinely spends tokens or spawns the real
# `claude` binary, rather than merely sharing a module family with one that
# does. Kept narrow on purpose -- broadening it is how a future token-free
# test could slip back under `rollout` unnoticed.
_LIVE_SOURCE_SIGNALS = (
    "ANTHROPIC_API_KEY",
    "ATHENAEUM_LIVE_TESTS",
    'shutil.which("claude")',
    "anthropic.Anthropic(",
)


def test_rollout_deselected_tests_are_actually_live() -> None:
    """Every module still carrying `pytest.mark.rollout` must show, in its
    OWN source, that it constructs a live client, spawns the real `claude`
    binary, or gates on a live-test env var -- not merely that it lives
    beside a module that does. `eval`/`embedding` get no such per-source
    check here: those markers are pre-existing and out of this issue's
    scope, and their OWN pyproject.toml `markers` reason string already
    documents the live/real-model cost they mean (see
    test_rollout_marker_is_registered's sibling assertions above) -- exactly
    the "marker reason string" escape the issue names. `rollout` gets no
    such pass: a marker string alone, undischarged by the file's own
    content, is exactly what let athenaeum#1740's regression ship deselected
    without spending a token."""
    offenders = []
    for path in sorted(_EVALS_DIR.glob("test_*.py")):
        source = path.read_text(encoding="utf-8")
        match = _MODULE_MARKER_RE.search(source)
        if match is None or match.group(1) != "rollout":
            continue
        if not any(signal in source for signal in _LIVE_SOURCE_SIGNALS):
            offenders.append(path.name)
    assert not offenders, (
        f"rollout-marked with no live-client/claude-binary/live-env-gate "
        f"signal found in source: {offenders} -- either the test genuinely "
        f"spends no tokens (drop pytest.mark.rollout) or it needs a "
        f"recognizable live signal added to _LIVE_SOURCE_SIGNALS"
    )


def test_token_free_report_modules_carry_no_deselecting_marker() -> None:
    """Pins the athenaeum#1740 regression class directly: these modules render
    reports, round-trip payloads, or drive a CLI or an api-mode tool loop
    from synthetic fixtures and stub clients -- no LLM call, no `claude`
    spawn -- so they run in ci.yml's default job and must never be silently
    deselected again.

    The last three landed `rollout`-marked with athenaeum#1743 while this
    issue was in flight, each one token-free by its own docstring's account:
    the drift this issue exists to stop recurred within a single PR, which
    is why they are pinned by name here and not merely unmarked.
    """
    token_free_modules = [
        "test_north_star_report.py",
        "test_rollout.py",
        "test_north_star_cli.py",
        "test_rollout_payload.py",
        # Its single-probe byte-equivalence test runs by default; only the
        # multi-probe sweep carries a FUNCTION-level `nightly` marker, which
        # this module-level check deliberately does not see.
        "test_rollout_push_breadcrumb_spike.py",
        "test_north_star_verdicts.py",
        "test_rollout_api_mode.py",
        "test_rollout_api_mode_hardening.py",
        "test_rollout_mode_labelling.py",
        # athenaeum#1751: the grid's concurrency and partial-run tests. Both
        # drive `main()` through stub runners and `tests.conftest.FakeLLMClient`
        # only -- the drift risk is identical (they import
        # `tests.evals.rollout`, which reads like a reason to mark them), so
        # they are pinned by name for the same reason the eight above are.
        "test_north_star_concurrency.py",
        "test_north_star_partial_safety.py",
    ]
    for name in token_free_modules:
        source = (_EVALS_DIR / name).read_text(encoding="utf-8")
        match = _MODULE_MARKER_RE.search(source)
        assert match is None, (
            f"{name} carries pytest.mark.{match.group(1) if match else '?'} -- "
            "expected no deselecting marker"
        )


# ---------------------------------------------------------------------------
# The `nightly` tier: token-free tests too slow or measurement-only for the
# PR gate. They must stay deselected by default, run somewhere (nightly.yml),
# and never be able to spend tokens there.
# ---------------------------------------------------------------------------

_NIGHTLY_YML = REPO_ROOT / ".github" / "workflows" / "nightly.yml"


def test_nightly_marker_is_registered_and_deselected_by_default() -> None:
    options = _pytest_ini_options()
    assert any(str(m).startswith("nightly:") for m in options["markers"])  # type: ignore[union-attr]
    assert "not nightly" in str(options["addopts"])


def test_nightly_workflow_selects_exactly_the_nightly_marker() -> None:
    text = _NIGHTLY_YML.read_text(encoding="utf-8")
    run_lines = [line for line in text.splitlines() if "pytest " in line and "-m " in line]
    assert run_lines, "nightly.yml must run pytest with an explicit -m selection"
    for line in run_lines:
        assert "-m nightly" in line, line
        assert "rollout" not in line and "eval" not in line, line


def test_nightly_workflow_has_no_model_credentials() -> None:
    """A test that spends tokens belongs under `rollout`/`eval`, which only
    run where a key is deliberately loaded. nightly.yml loads none, so a
    mis-marked live test fails or skips there instead of spending."""
    text = _NIGHTLY_YML.read_text(encoding="utf-8")
    for forbidden in ("ANTHROPIC_API_KEY", "load-secrets-action", "OP_SERVICE_ACCOUNT_TOKEN"):
        assert forbidden not in text, forbidden


def test_no_test_is_both_nightly_and_rollout() -> None:
    """`nightly` is the token-free tier; a test carrying both markers would
    be ambiguous about whether it may spend."""
    offenders = []
    for path in sorted((REPO_ROOT / "tests").rglob("test_*.py")):
        if path.resolve() == Path(__file__).resolve():
            continue  # this guard names both markers in its own source
        source = path.read_text(encoding="utf-8")
        if "pytest.mark.nightly" in source and re.search(r"pytest\.mark\.rollout\b", source):
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, offenders


# ---------------------------------------------------------------------------
# The `calibration` tier (athenaeum#2287): the operator-run calibration SWEEP.
# It spends millions of tokens (eval run 41325591218: 3,686,060 against
# EVAL_TOKEN_CEILING's 250,000), so it must stay out of BOTH the default
# selection and the `-m eval` selection -- locally and in evals.yml -- and
# run only from the suite-gated `calibration` job under its own ceiling.
# ---------------------------------------------------------------------------

_EVALS_YML = REPO_ROOT / ".github" / "workflows" / "evals.yml"
_CALIBRATION_MODULES = ("test_attribution_eval.py",)


def _evals_yml_jobs() -> dict[str, str]:
    """Split evals.yml into ``{job_id: job_text}`` on its two-space job keys.

    Text-level on purpose, like every check in this module -- no YAML
    dependency, and the workflow's own two-space indentation is stable.
    """
    text = _EVALS_YML.read_text(encoding="utf-8")
    body = text.split("\njobs:\n", 1)[1]
    jobs: dict[str, str] = {}
    for chunk in re.split(r"\n(?=  [A-Za-z0-9_-]+:\s*\n)", "\n" + body):
        match = re.match(r"\n?  ([A-Za-z0-9_-]+):", chunk)
        if match:
            jobs[match.group(1)] = chunk
    return jobs


def _pytest_run_lines(job_text: str) -> list[str]:
    return [line for line in job_text.splitlines() if re.search(r"\bpytest\s", line)]


def test_calibration_marker_is_registered_and_deselected_by_default() -> None:
    options = _pytest_ini_options()
    assert any(str(m).startswith("calibration:") for m in options["markers"])  # type: ignore[union-attr]
    assert "not calibration" in str(options["addopts"])


def test_calibration_modules_carry_calibration_not_eval() -> None:
    """The sweep is marked `calibration` INSTEAD of `eval`, never as well --
    that is what keeps a local `pytest -m eval tests/evals/` (which replaces
    addopts' `-m` entirely) from selecting it."""
    for name in _CALIBRATION_MODULES:
        source = (_EVALS_DIR / name).read_text(encoding="utf-8")
        match = _MODULE_MARKER_RE.search(source)
        assert match is not None and match.group(1) == "calibration", name
        assert not re.search(r"pytest\.mark\.eval\b", source), name


def test_no_test_is_both_calibration_and_eval() -> None:
    offenders = []
    for path in sorted((REPO_ROOT / "tests").rglob("test_*.py")):
        if path.resolve() == Path(__file__).resolve():
            continue  # this guard names both markers in its own source
        source = path.read_text(encoding="utf-8")
        if re.search(r"pytest\.mark\.calibration\b", source) and re.search(
            r"pytest\.mark\.eval\b", source
        ):
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, offenders


def test_calibration_sweep_uses_its_own_session_not_eval_session() -> None:
    """Its usage must accumulate into `calibration_session` (guarded by
    CALIBRATION_TOKEN_CEILING), never `eval_session` (EVAL_TOKEN_CEILING)."""
    for name in _CALIBRATION_MODULES:
        source = (_EVALS_DIR / name).read_text(encoding="utf-8")
        assert "calibration_session" in source, name
        assert "eval_session" not in source, name


def test_eval_token_ceiling_is_not_raised_for_calibration() -> None:
    from tests.evals.harness import CALIBRATION_TOKEN_CEILING, EVAL_TOKEN_CEILING

    assert EVAL_TOKEN_CEILING == 250_000
    # Sized to the measured 3,686,060-token sweep -- strictly above it.
    assert CALIBRATION_TOKEN_CEILING > 3_686_060


def test_evals_yml_default_eval_job_never_selects_calibration() -> None:
    jobs = _evals_yml_jobs()
    eval_job = jobs["eval"]
    lines = _pytest_run_lines(eval_job)
    assert lines, "evals.yml's eval job must run pytest"
    for line in lines:
        assert "-m eval" in line, line
        assert "calibration" not in line, line
    assert "github.event.inputs.suite != 'calibration'" in eval_job


def test_evals_yml_calibration_job_selects_only_calibration_and_is_suite_gated() -> None:
    jobs = _evals_yml_jobs()
    assert "calibration" in jobs, "evals.yml must have a `calibration` job"
    job = jobs["calibration"]
    assert "github.event_name == 'workflow_dispatch'" in job
    assert "github.event.inputs.suite == 'calibration'" in job
    lines = _pytest_run_lines(job)
    assert lines, "evals.yml's calibration job must run pytest"
    for line in lines:
        assert "-m calibration" in line, line
        assert "-m eval" not in line, line
    # And no OTHER job selects the marker.
    for job_id, text in jobs.items():
        if job_id == "calibration":
            continue
        for line in _pytest_run_lines(text):
            assert "calibration" not in line, (job_id, line)


# ---------------------------------------------------------------------------
# The `storage_wave` tier (athenaeum#3241): the storage boundary worklist. Red
# by design until the storage wave lands, so it must stay deselected by default
# and no workflow may select it.
# ---------------------------------------------------------------------------


def test_storage_wave_marker_is_registered_and_deselected_by_default() -> None:
    options = _pytest_ini_options()
    assert any(str(m).startswith("storage_wave:") for m in options["markers"])  # type: ignore[union-attr]
    assert "not storage_wave" in str(options["addopts"])


#: The lane scope check (athenaeum#3481) is the one non-comment mention a
#: workflow may carry: it runs a script, it does not select the marker.
_STORAGE_WAVE_SCOPE_SCRIPT = "scripts/storage_wave_check.py"


def _storage_wave_selecting_lines(text: str) -> list[str]:
    """Workflow lines that could select the ``storage_wave`` marker: any
    pytest line naming it, and any other non-comment line naming it except
    through the lane scope script."""
    found = []
    for line in text.splitlines():
        if "storage_wave" not in line or line.lstrip().startswith("#"):
            continue
        if _pytest_run_lines(line) or "storage_wave" in line.replace(
            _STORAGE_WAVE_SCOPE_SCRIPT, ""
        ):
            found.append(line.strip())
    return found


def test_no_workflow_selects_the_storage_wave_marker() -> None:
    for workflow in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        assert not _storage_wave_selecting_lines(text), workflow.name


def test_the_storage_wave_guard_catches_a_marker_selection() -> None:
    """Control: the narrowed guard still fails on what it exists to stop."""
    assert _storage_wave_selecting_lines("run: pytest -m storage_wave tests/")
    assert _storage_wave_selecting_lines('run: python -m pytest -m "storage_wave" tests/')
    assert _storage_wave_selecting_lines("run: pytest tests/storage_wave/test_x.py")
    assert _storage_wave_selecting_lines("PYTEST_ADDOPTS: -m storage_wave")
    assert not _storage_wave_selecting_lines(
        'run: python3 scripts/storage_wave_check.py "$LANE"\n  # storage_wave note'
    )
