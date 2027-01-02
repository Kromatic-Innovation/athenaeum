#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Write the hash-locked requirements files (athenaeum#4404).

Two sets of workflow jobs can sign in somewhere (a repository secret, or
`id-token: write`), so they may only install packages whose exact files are
known in advance:

- `requirements-evals.txt`: every job in `.github/workflows/evals.yml`.
- `requirements-release.txt`: the `build` job in `.github/workflows/release.yml`.

Two more hold the tools that jobs without a sign-in install beside athenaeum
(athenaeum#4512):

- `requirements-uv.txt`: uv, for the `test` job in `.github/workflows/ci.yml`.
- `requirements-checkers.txt`: twine and pyroma, for the `pypi-hygiene` job in
  `.github/workflows/oss-readiness.yml`.

All are installed with `pip install --require-hashes --only-binary :all: -r`.
`--only-binary` matters: installing a source archive runs its build, and pip
downloads that build's own requirements without checking any hash.

VERSIONS are never chosen here. They come from `requirements-ci.txt`, or from
`pyproject.toml` for a package it pins with `==` (such a package is kept out of
`requirements-ci.txt` on purpose; see `scripts/check_exact_pin_parity.py`).
HASHES are the sha256 digests of every file PyPI lists for that version, so the
result does not depend on the machine that ran this script.

    python scripts/lock_hashed_requirements.py            # rewrite all (network)
    python scripts/lock_hashed_requirements.py --check    # compare versions (offline)

`--check` compares names and versions and requires a sha256 for each entry. It
does not compare digests with PyPI: a project may add a file to an old release,
which would turn an unchanged file red.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
import urllib.request
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from check_exact_pin_parity import canonicalize  # noqa: E402

EVALS_FILE = "requirements-evals.txt"
RELEASE_FILE = "requirements-release.txt"
UV_FILE = "requirements-uv.txt"
CHECKERS_FILE = "requirements-checkers.txt"

# Who installs each file, for its header.
_USED_BY = {
    EVALS_FILE: "evals.yml",
    RELEASE_FILE: "release.yml's build job",
    UV_FILE: "ci.yml's test job",
    CHECKERS_FILE: "oss-readiness.yml's pypi-hygiene job",
}
_ISSUE = {UV_FILE: "athenaeum#4512", CHECKERS_FILE: "athenaeum#4512"}

# In requirements-ci.txt, but `.[dev,vector]` does not need them on the Linux
# runner with Python 3.13. `pip install -r` installs every line it is given
# (`-c` only constrains), so they are left out. If a version bump makes one of
# them necessary, the `locked-install` CI job fails and names it: remove it here.
NOT_NEEDED = frozenset(
    {
        "authlib",
        "backports-tarfile",
        "distro",
        "docutils",
        "httpx-sse",
        "id",
        "importlib-metadata",
        "nh3",
        "opentimestamps",
        "pycryptodomex",
        "pyroma",
        "python-bitcoinlib",
        "readme-renderer",
        "requests-toolbelt",
        "rfc3986",
        "setuptools",
        "twine",
        "uv",
        "zipp",
    }
)

# `pyproject.toml` exact pins that `.[dev,vector]` installs.
EVALS_PYPROJECT_PINS = ("athenaeum-witness", "ruff")

# What `python -m build --no-isolation` needs: `build`, the `hatchling` backend
# named in pyproject.toml's [build-system], and what those two require.
RELEASE_PACKAGES = (
    "build",
    "hatchling",
    "packaging",
    "pathspec",
    "pluggy",
    "pyproject-hooks",
    "tomlkit",
    "trove-classifiers",
)

# One wheel, no requirements of its own.
UV_PACKAGES = ("uv",)

# `twine`, `pyroma` and what they require on the Linux runner with Python 3.13.
CHECKERS_PACKAGES = (
    "build",
    "certifi",
    "cffi",
    "charset-normalizer",
    "cryptography",
    "docutils",
    "id",
    "idna",
    "jaraco-classes",
    "jaraco-context",
    "jaraco-functools",
    "jeepney",
    "keyring",
    "markdown-it-py",
    "mdurl",
    "more-itertools",
    "nh3",
    "packaging",
    "pycparser",
    "pygments",
    "pyproject-hooks",
    "pyroma",
    "readme-renderer",
    "requests",
    "requests-toolbelt",
    "rfc3986",
    "rich",
    "secretstorage",
    "setuptools",
    "trove-classifiers",
    "twine",
    "urllib3",
)

# No `name==version` example may appear here: Dependabot edits the first match
# for a package, so an example would be bumped instead of the real line.
_HEADER = """\
# {name} - hash-locked packages for {jobs} ({issue})
#
# GENERATED. Do not edit by hand. Versions come from requirements-ci.txt (and
# pyproject.toml's exact pins); to rebuild this file after changing either:
#
#     python scripts/lock_hashed_requirements.py
#
# Install it with --require-hashes and --only-binary :all: together.
# See "Hash-locked installs" in CONTRIBUTING.md.
"""

_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*([^\s#;,\\]+)")
_HASH_RE = re.compile(r"--hash=sha256:([0-9a-f]{64})(?![0-9a-f])")

Pins = dict[str, tuple[str, str]]  # canonical name -> (name as written, version)


def lock_pins(lock_text: str) -> Pins:
    """Every `name==version` line of `requirements-ci.txt`."""
    pins: Pins = {}
    for line in lock_text.splitlines():
        if match := _PIN_RE.match(line):
            pins[canonicalize(match[1])] = (match[1], match[2])
    return pins


def pyproject_pins(pyproject_text: str) -> Pins:
    """Every requirement `pyproject.toml` pins with a single `==`."""
    project = tomllib.loads(pyproject_text)["project"]
    requirements = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        requirements.extend(extra)
    pins: Pins = {}
    for requirement in requirements:
        if match := _PIN_RE.match(requirement.strip()):
            pins[canonicalize(match[1])] = (match[1], match[2])
    return pins


def expected_pins(lock_text: str, pyproject_text: str) -> dict[str, Pins]:
    """{file name: the pins it must hold}. Raises ValueError on a stale list above."""
    lock = lock_pins(lock_text)
    exact = pyproject_pins(pyproject_text)

    def pick(source: Pins, names: tuple[str, ...], where: str) -> Pins:
        missing = [name for name in names if name not in source]
        if missing:
            raise ValueError(f"{where} has no pin for: {', '.join(missing)}")
        return {name: source[name] for name in names}

    stale = sorted(NOT_NEEDED - set(lock))
    if stale:
        raise ValueError(
            f"requirements-ci.txt no longer pins {', '.join(stale)}: remove from NOT_NEEDED"
        )
    evals = {name: pin for name, pin in lock.items() if name not in NOT_NEEDED}
    evals |= pick(exact, EVALS_PYPROJECT_PINS, "pyproject.toml")
    return {
        EVALS_FILE: evals,
        RELEASE_FILE: pick(lock, RELEASE_PACKAGES, "requirements-ci.txt"),
        UV_FILE: pick(lock, UV_PACKAGES, "requirements-ci.txt"),
        CHECKERS_FILE: pick(lock, CHECKERS_PACKAGES, "requirements-ci.txt"),
    }


def parse_hashed(text: str) -> dict[str, tuple[str, frozenset[str]]]:
    """Hash-locked file text -> {canonical name: (version, sha256 digests)}.

    Raises ValueError on a line it does not understand and on a repeated name.
    """
    entries: dict[str, tuple[str, frozenset[str]]] = {}
    body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    for line in body.replace("\\\n", " ").splitlines():
        if not line.strip():
            continue
        match = _PIN_RE.match(line)
        rest = _HASH_RE.sub("", line[match.end() :]).strip() if match else line
        if match is None or rest:
            raise ValueError(f"unexpected text in a hash-locked file: {rest[:80]!r}")
        name = canonicalize(match[1])
        if name in entries:
            raise ValueError(f"{name} is listed twice")
        entries[name] = (match[2], frozenset(_HASH_RE.findall(line)))
    return entries


def check(name: str, text: str, expected: Pins) -> list[str]:
    """One message per disagreement between a hash-locked file and its pins."""
    try:
        found = parse_hashed(text)
    except ValueError as exc:
        return [f"{name}: {exc}"]
    problems: list[str] = []
    for package in sorted(set(expected) | set(found)):
        if package not in found:
            problems.append(f"{name}: {package} is missing")
        elif package not in expected:
            problems.append(f"{name}: {package} should not be listed")
        else:
            version, hashes = found[package]
            wanted = expected[package][1]
            if version != wanted:
                problems.append(f"{name}: {package} is {version}, but its pin is {wanted}")
            if not hashes:
                problems.append(f"{name}: {package} has no sha256 hash")
    return problems


def fetch_files(package: str, version: str) -> list[dict]:
    """The files PyPI lists for one release."""
    url = f"https://pypi.org/pypi/{package}/{version}/json"
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)["urls"]


def render(name: str, pins: Pins, fetch: Callable[[str, str], list[dict]] = fetch_files) -> str:
    """The text of one hash-locked file."""
    issue = _ISSUE.get(name, "athenaeum#4404")
    lines = [_HEADER.format(name=name, jobs=_USED_BY[name], issue=issue)]
    for package, (written, version) in sorted(pins.items()):
        files = fetch(package, version)
        if not any(f["packagetype"] == "bdist_wheel" for f in files):
            raise ValueError(f"{written} {version} has no wheel, so --only-binary would refuse it")
        digests = sorted({f["digests"]["sha256"] for f in files})
        entry = [f"{written}=={version}", *(f"    --hash=sha256:{d}" for d in digests)]
        lines.append(" \\\n".join(entry) + "\n")
    return "".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the hash-locked requirements files.")
    parser.add_argument("--check", action="store_true", help="compare versions only; no network")
    args = parser.parse_args(argv)
    try:
        expected = expected_pins(
            (REPO_ROOT / "requirements-ci.txt").read_text(encoding="utf-8"),
            (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"),
        )
        if args.check:
            problems = [
                problem
                for name, pins in expected.items()
                for problem in check(name, (REPO_ROOT / name).read_text(encoding="utf-8"), pins)
            ]
            for problem in problems:
                print(f"::error::{problem}")
            if problems:
                print("Run: python scripts/lock_hashed_requirements.py")
                return 1
            print("OK: the hash-locked files match their pins")
            return 0
        # Fetch everything before writing anything, so a failure changes no file.
        rendered = {name: render(name, pins) for name, pins in expected.items()}
    except (OSError, ValueError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    for name, text in rendered.items():
        (REPO_ROOT / name).write_text(text, encoding="utf-8")
        print(f"wrote {name}: {len(expected[name])} packages, {len(text)} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
