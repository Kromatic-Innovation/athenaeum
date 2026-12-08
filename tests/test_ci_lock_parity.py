"""CI-versus-deploy dependency parity (athenaeum#1960).

CI installs athenaeum's declared dependency ranges under the full transitive
constraints file `requirements-ci.txt`; the deploy refresh (scripts/
deploy-guard.sh / scripts/deploy-sync.sh) now constrains itself to that same
lock (see _dg_constraints_flag / _ds_constraints_flag and
tests/test_deploy_guard.py). That closes the class of drift where the deploy
picks a DIFFERENT version than CI tested, inside the range the range admits
either way (the athenaeum#1953 incident: mcp 2.2.0 via fastmcp 4.0.8 on the
deploy host vs mcp 1.x in CI, both legal under the then-open range).

This module is the other half: an offline parity test asserting the lock and
the declared ranges cannot silently disagree for any DIRECT dependency the
deploy closure actually needs -- `[project].dependencies` plus the `mcp`,
`vector` and `witness` extras (not `dev`, which is CI/tooling-only, and not
`types`). For each one it asserts a `requirements-ci.txt` pin exists and that
the pinned version satisfies the declared specifier, honouring environment
markers. A direct dependency pyproject.toml itself exact-pins (`==`, e.g.
`athenaeum-witness[anchor]==0.2.0rc1`) is the one exception: the lock
deliberately carries no copy of it (its header, athenaeum#2324), so the
pyproject pin IS its pin and must not ALSO appear in the lock.

Fully offline: no network, no host access, no model spend. Runs in the
existing `pytest` CI job -- no new workflow, no pytestmark deselecting it.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"
LOCKFILE = REPO_ROOT / "requirements-ci.txt"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "ci_lock_parity"

# The extras whose direct deps the deploy refresh actually installs --
# `mcp,vector,witness`, matching the default both scripts/deploy-guard.sh and
# scripts/deploy-sync.sh take from scripts/lib/deploy-extras.sh
# (athenaeum#3748 added `witness`). NOT `dev` (pulls in pytest/ruff/build --
# CI/tooling only, never installed on the deploy checkout) and NOT `types`
# (mypy only).
DIRECT_EXTRAS = ("mcp", "vector", "witness")

# pip freeze (`--exclude-editable`) output: `name==version`, optionally with
# a trailing comment or environment marker pip itself never emits but a hand
# edit might; tolerate and ignore anything after the version.
_LOCK_LINE_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([^\s#;]+)")


def parse_lock(lock_text: str) -> dict[str, str]:
    """`requirements-ci.txt` text -> {canonical name: pinned version}."""
    pins: dict[str, str] = {}
    for raw_line in lock_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _LOCK_LINE_RE.match(line)
        if not match:
            continue
        name, version = match.group(1), match.group(2)
        pins[canonicalize_name(name)] = version
    return pins


def direct_requirements(pyproject_text: str) -> list[Requirement]:
    """`[project].dependencies` + the DIRECT_EXTRAS extras, as parsed Requirements."""
    data = tomllib.loads(pyproject_text)
    project = data.get("project", {})
    reqs = [Requirement(s) for s in project.get("dependencies", [])]
    optional = project.get("optional-dependencies", {})
    for extra in DIRECT_EXTRAS:
        for s in optional.get(extra, []):
            reqs.append(Requirement(s))
    return reqs


def applicable_requirements(reqs: list[Requirement]) -> list[Requirement]:
    """Drop requirements whose environment marker does not evaluate true HERE.

    Mirrors the rule requirements-ci.txt's own header already relies on:
    "a constraint for a package not needed on a given interpreter is simply
    ignored." A marker-gated dependency inapplicable to this interpreter /
    platform is not something the lock is obligated to pin on this run.
    """
    return [r for r in reqs if r.marker is None or r.marker.evaluate()]


def is_exact_pin(req: Requirement) -> bool:
    """True when *req* is a single `==` specifier (extras allowed).

    pyproject.toml is the one place such a version lives: the lock leaves it
    out on purpose (requirements-ci.txt's header, athenaeum#2324), so it has
    no lock pin to check.
    """
    specs = list(req.specifier)
    return len(specs) == 1 and specs[0].operator == "=="


def check_parity(pyproject_text: str, lock_text: str) -> list[str]:
    """Direct-dependency parity between a pyproject.toml and a lock file.

    Returns a list of human-readable violation messages; empty means parity
    holds -- every applicable direct dependency has a lock pin that
    satisfies its declared specifier, except an exact-pinned one, which
    must have NO lock pin (pyproject.toml is its single source of truth).
    """
    violations: list[str] = []
    pins = parse_lock(lock_text)
    for req in applicable_requirements(direct_requirements(pyproject_text)):
        canon = canonicalize_name(req.name)
        pinned = pins.get(canon)
        if is_exact_pin(req):
            if pinned is not None:
                violations.append(
                    f"{req.name}: pyproject.toml exact-pins it ({req}), but "
                    f"requirements-ci.txt ALSO pins {pinned}; drop the lock line"
                )
            continue
        if pinned is None:
            violations.append(
                f"{req.name}: declared ({req}) but requirements-ci.txt has no pin"
            )
            continue
        if not req.specifier.contains(Version(pinned), prereleases=True):
            violations.append(
                f"{req.name}: lock pins {pinned}, which does not satisfy "
                f"declared range {req.specifier}"
            )
    return violations


# ---------------------------------------------------------------------------
# The real check: athenaeum's own pyproject.toml against its own lock.
# ---------------------------------------------------------------------------


def test_ci_lock_satisfies_pyproject_ranges_for_direct_deploy_deps() -> None:
    violations = check_parity(PYPROJECT.read_text(), LOCKFILE.read_text())
    assert violations == [], "\n".join(violations)


# ---------------------------------------------------------------------------
# Counter-example fixtures (athenaeum#1960 AC3) -- anti-vacuity controls. A
# parity test that cannot fail proves nothing, so each fixture below must
# fail for its OWN, distinct reason, asserted on the message, not merely
# "raised" / "non-empty".
# ---------------------------------------------------------------------------


def _read_fixture_pair(name: str) -> tuple[str, str]:
    base = FIXTURES / name
    pyproject_text = (base / "pyproject.toml").read_text()
    lock_text = (base / "requirements-ci.txt").read_text()
    return pyproject_text, lock_text


def test_fixture_pin_outside_range_fails_for_the_out_of_range_pin() -> None:
    # (a): mcp==2.2.0 pinned against a declared mcp>=1.24,<2.0 -- the exact
    # shape of the athenaeum#1953 incident this issue closes.
    pyproject_text, lock_text = _read_fixture_pair("pin_outside_range")
    violations = check_parity(pyproject_text, lock_text)
    assert len(violations) == 1, violations
    assert violations[0].startswith("mcp:")
    assert "does not satisfy declared range" in violations[0]
    assert "2.2.0" in violations[0]


def test_fixture_missing_pin_fails_for_the_missing_pin() -> None:
    # (b): a declared direct dependency (mcp) with no pin at all.
    pyproject_text, lock_text = _read_fixture_pair("missing_pin")
    violations = check_parity(pyproject_text, lock_text)
    assert len(violations) == 1, violations
    assert violations[0].startswith("mcp:")
    assert "no pin" in violations[0]


def test_fixture_all_in_range_passes() -> None:
    # Positive control: proves the two failures above are about the
    # deliberate defect in each fixture, not about the harness always
    # failing.
    pyproject_text, lock_text = _read_fixture_pair("all_in_range")
    assert check_parity(pyproject_text, lock_text) == []


# ---------------------------------------------------------------------------
# Environment-marker handling (athenaeum#1960 AC2: "honouring environment
# markers"), both directions.
# ---------------------------------------------------------------------------

_MARKER_PYPROJECT_TEMPLATE = """
[project]
name = "demo"
dependencies = []

[project.optional-dependencies]
mcp = ['marker-demo>=1.0; {marker}']
vector = []
"""


def test_marker_false_in_this_environment_is_not_required_to_have_a_pin() -> None:
    # A dependency gated on a marker that evaluates FALSE here must not be
    # required to carry a lock pin -- same rule `pip -c` itself applies
    # (requirements-ci.txt's header: "a constraint for a package not needed
    # on a given interpreter is simply ignored").
    pyproject_text = _MARKER_PYPROJECT_TEMPLATE.format(marker='python_version < "3.0"')
    assert check_parity(pyproject_text, "") == []


def test_marker_true_in_this_environment_still_requires_a_pin() -> None:
    # The flip side: a marker that DOES apply here still needs its pin, so
    # marker handling can't be used to silently exempt a real dependency.
    pyproject_text = _MARKER_PYPROJECT_TEMPLATE.format(marker='python_version >= "3.0"')
    violations = check_parity(pyproject_text, "")
    assert len(violations) == 1, violations
    assert violations[0].startswith("marker-demo:")
    assert "no pin" in violations[0]


# ---------------------------------------------------------------------------
# Exact-pinned direct dependencies (athenaeum#3748): the `witness` extra's only
# direct dependency is `athenaeum-witness[anchor]==...`, which pyproject.toml
# exact-pins and the lock therefore leaves out.
# ---------------------------------------------------------------------------

_EXACT_PIN_PYPROJECT = """
[project]
name = "demo"
dependencies = []

[project.optional-dependencies]
mcp = []
vector = []
witness = ['pinned-demo[anchor]==1.0rc1']
"""


def test_witness_extra_is_a_direct_deploy_extra() -> None:
    # athenaeum#3748: the deploy installs `witness`, so its direct deps are in
    # scope, and the real pyproject's witness extra is actually read.
    assert "witness" in DIRECT_EXTRAS
    names = {canonicalize_name(r.name) for r in direct_requirements(PYPROJECT.read_text())}
    assert "athenaeum-witness" in names


def test_exact_pinned_direct_dep_needs_no_lock_pin() -> None:
    assert check_parity(_EXACT_PIN_PYPROJECT, "") == []


def test_exact_pinned_direct_dep_duplicated_into_the_lock_fails() -> None:
    violations = check_parity(_EXACT_PIN_PYPROJECT, "pinned-demo==1.0rc1\n")
    assert len(violations) == 1, violations
    assert violations[0].startswith("pinned-demo:")
    assert "ALSO pins" in violations[0]


def test_witness_transitive_deps_are_pinned_in_the_lock() -> None:
    # athenaeum#3748 AC3: the deploy constrains its refresh to the lock, so
    # what `athenaeum-witness[anchor]` pulls in must be pinned there. Its
    # metadata is not readable offline from pyproject.toml, so the names are
    # listed here; they come from athenaeum-witness 0.2.0rc1 (`cryptography`,
    # and `opentimestamps` via `anchor`) and opentimestamps 0.5.0
    # (`python-bitcoinlib`, `pycryptodomex`).
    pins = parse_lock(LOCKFILE.read_text())
    for name in ("cryptography", "opentimestamps", "python-bitcoinlib", "pycryptodomex"):
        assert canonicalize_name(name) in pins, name
