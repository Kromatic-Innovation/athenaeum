# SPDX-License-Identifier: Apache-2.0
"""Installed-metadata vs. source version-drift check (issue athenaeum#685).

An editable install (``pip install -e .``) picks up code changes on a git
fast-forward but **not** metadata changes: the ``.dist-info`` version is frozen
at install time. So ``importlib.metadata.version("athenaeum")`` — which is what
:data:`athenaeum.__version__`, and therefore everything that reports, logs, or
gates on the version, reads — can silently lag the deploy tree's
``pyproject.toml`` across a version bump. The live deploy reported ``0.16.1``
while running ``0.16.3`` for exactly this reason.

A drifted install produces no error and degrades nothing, so nothing surfaces
it: the version string is the thing you check to decide whether a fix is live,
and it lies. This module makes the drift **loud**:

- :func:`check_version_drift` compares the installed distribution version against
  the version declared in a deploy tree's ``pyproject.toml``;
- it **fails loudly** (:class:`VersionDriftError`) when it cannot determine
  either side — a comparison that silently passes because one version was
  unreadable would reproduce this bug in a new place;
- :func:`check_live_config` runs the live ``athenaeum.yaml`` against the
  current schema (removed and unknown keys) so a stale key is caught before
  new code takes over (``--config-check``, athenaeum#3460);
- :func:`main` is the CLI surface (``python -m athenaeum.deploy_check --check
  <tree>``) the deploy guard runs to decide whether to refresh the metadata.
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum import storage
from athenaeum.storage import local

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: Exit codes, mirroring ``scripts/deploy-guard.sh --check``'s convention so the
#: guard can branch on them directly: 0 in-sync, 10 drift, 20 undetermined.
EXIT_IN_SYNC = 0
EXIT_DRIFT = 10
EXIT_UNDETERMINED = 20

#: Exit codes of ``--config-check`` (athenaeum#3460): ``0`` config clean (or only
#: ignored/unknown keys, printed as warnings), ``30`` a removed key that makes a
#: stage refuse or skip is still set (the deploy guard blocks the cutover on
#: this one), ``20`` the config could not be read or parsed (undetermined; the
#: guard warns and continues, never blocking a deploy on a broken check).
EXIT_CONFIG_REFUSING = 30

DIST_NAME = "athenaeum"


class VersionDriftError(RuntimeError):
    """A version could not be determined — the fail-loud path.

    Raised when the installed distribution metadata is absent, or the deploy
    tree's ``pyproject.toml`` is missing / unparseable / carries no
    ``[project].version``. Never swallowed into a silent "in sync": an
    undetermined version is a distinct, reportable state from a matching one.
    """


def installed_version(dist: str = DIST_NAME) -> str:
    """Return the installed distribution's version from its ``.dist-info``.

    This is the exact value :data:`athenaeum.__version__` reads, so it is the
    version the runtime *reports*. Raises :class:`VersionDriftError` when the
    distribution is not installed (a bare source checkout), rather than
    returning a placeholder that could mask the drift.
    """
    try:
        return _pkg_version(dist)
    except PackageNotFoundError as exc:
        raise VersionDriftError(
            f"cannot determine the installed version of {dist!r}: distribution "
            "metadata not found — is it `pip install`-ed in this environment?"
        ) from exc


def pyproject_version(tree: Path) -> str:
    """Return the ``[project].version`` declared in ``tree/pyproject.toml``.

    This is the version the deploy tree's *source* declares — what the install
    metadata should match. Raises :class:`VersionDriftError` when the file is
    unreadable, unparseable, or carries no string ``[project].version``.
    """
    path = tree / "pyproject.toml"
    try:
        raw = local.export(path).read().decode("utf-8")
    except OSError as exc:
        raise VersionDriftError(f"cannot read {path}: {exc}") from exc
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise VersionDriftError(f"cannot parse {path}: {exc}") from exc
    try:
        value = data["project"]["version"]
    except (KeyError, TypeError) as exc:
        raise VersionDriftError(
            f"{path} declares no [project].version (dynamic versioning is not "
            "supported by this check)"
        ) from exc
    if not isinstance(value, str) or not value.strip():
        raise VersionDriftError(f"{path} [project].version is empty or non-string")
    return value.strip()


@dataclass(frozen=True)
class DriftResult:
    """The outcome of a version-drift check."""

    installed: str
    declared: str

    @property
    def in_sync(self) -> bool:
        return self.installed == self.declared


def check_version_drift(tree: Path, *, dist: str = DIST_NAME) -> DriftResult:
    """Compare the installed *dist* version against *tree*'s declared version.

    Both sides are read strictly: either being undeterminable raises
    :class:`VersionDriftError` (the fail-loud contract) rather than producing a
    false in-sync verdict.
    """
    return DriftResult(installed=installed_version(dist), declared=pyproject_version(tree))


@dataclass(frozen=True)
class ConfigCheckResult:
    """Removed and unknown keys found in a live ``athenaeum.yaml``."""

    #: ``(dotted_key, what_it_stops)`` for removed keys that make a stage refuse or skip.
    refusing: list[tuple[str, str]]
    #: ``(dotted_key, reason)`` for removed keys that are only ignored.
    ignored: list[tuple[str, str]]
    #: Unknown top-level sections (typos).
    unknown: list[str]


def check_live_config(store: StorageFacade) -> ConfigCheckResult:
    """Validate the ``athenaeum.yaml`` in *store*'s directory against the current schema.

    Reads the RAW file (not the defaults-merged config) so only keys the
    operator actually wrote are reported. Raises :class:`VersionDriftError`
    (the module's undetermined-state error) when the file is absent,
    unreadable, or not a YAML mapping -- never a silent "clean".
    """
    return _check_config_file(store.directory())


def _check_config_file(knowledge_dir: Path) -> ConfigCheckResult:
    """:func:`check_live_config` over the ``athenaeum.yaml`` in *knowledge_dir*.

    ``main`` calls it when the root opens no store: the check reads the raw file, so a
    configuration that does not load must not stop it reporting that.
    """
    import yaml

    from athenaeum.config_core import (
        find_refusing_removed_config_keys,
        find_removed_config_keys,
        find_unknown_config_keys,
    )

    path = knowledge_dir / "athenaeum.yaml"
    try:
        text = local.read_config(knowledge_dir)
        if text is None:
            raise FileNotFoundError(f"No such file or directory: {str(path)!r}")
        raw = yaml.safe_load(text)
    except local.LocalRefusal as exc:
        raise VersionDriftError(f"cannot read config {path}: refused: {exc}") from exc
    except (OSError, yaml.YAMLError) as exc:
        raise VersionDriftError(f"cannot read config {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise VersionDriftError(f"config {path} is not a YAML mapping")
    refusing = find_refusing_removed_config_keys(raw)
    refusing_keys = {k for k, _ in refusing}
    ignored = [(k, r) for k, r in find_removed_config_keys(raw) if k not in refusing_keys]
    return ConfigCheckResult(
        refusing=refusing, ignored=ignored, unknown=find_unknown_config_keys(raw)
    )


def _run_config_check(knowledge_dir: Path, store: StorageFacade | None) -> int:
    """``--config-check`` over *store*, or over the file in *knowledge_dir* when none opened."""
    from athenaeum.config_core import format_removed_key_notice, removed_config_key_reason

    try:
        if store is not None:
            result = check_live_config(store)
        else:
            result = _check_config_file(knowledge_dir)
    except VersionDriftError as exc:
        print(f"config-check: UNDETERMINED — {exc}", file=sys.stderr)
        return EXIT_UNDETERMINED
    for key, reason in result.ignored:
        print(f"config-check: WARN {format_removed_key_notice(key, reason)}", file=sys.stderr)
    if result.unknown:
        print(
            "config-check: WARN unknown top-level config key(s) "
            + ", ".join(result.unknown)
            + " (no section by that name is read; typo?)",
            file=sys.stderr,
        )
    if result.refusing:
        for key, stops in result.refusing:
            where = knowledge_dir / "athenaeum.yaml"
            print(
                f"config-check: REFUSING key `{key}` is set in {where}: {stops}. "
                f"{format_removed_key_notice(key, removed_config_key_reason(key))}"
                + (
                    " `athenaeum corrections-trust-dryrun` prints the replacement block."
                    if key == "librarian.corrections.sensitive_fields"
                    else ""
                ),
                file=sys.stderr,
            )
        return EXIT_CONFIG_REFUSING
    print("config-ok")
    return EXIT_IN_SYNC


def main(argv: list[str] | None = None) -> int:
    """CLI: report installed-vs-declared version drift for a deploy tree.

    ``python -m athenaeum.deploy_check --check <tree>`` prints the two versions
    and exits ``0`` (in-sync), ``10`` (drift), or ``20`` (a version could not be
    determined — printed loudly to stderr). The deploy guard branches on these
    codes to decide whether to refresh the editable install's metadata.

    ``--config-check`` swaps the version check for the live-config check
    (:func:`check_live_config`): ``0`` clean, ``30`` a refusing removed key is
    set, ``20`` undetermined.
    """
    parser = argparse.ArgumentParser(
        prog="athenaeum.deploy_check",
        description="Detect installed-metadata vs pyproject version drift (athenaeum#685).",
    )
    parser.add_argument(
        "tree",
        nargs="?",
        default=".",
        help="deploy tree containing pyproject.toml (default: current directory)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="report only; never mutate (kept for symmetry with deploy-guard --check)",
    )
    parser.add_argument("--dist", default=DIST_NAME, help="distribution name to check")
    parser.add_argument(
        "--config-check",
        action="store_true",
        help=(
            "instead of the version check, validate the live athenaeum.yaml for "
            "removed/unknown keys: exit 0 clean, 30 a refusing removed key is "
            "set, 20 undetermined (athenaeum#3460)"
        ),
    )
    parser.add_argument(
        "--knowledge-root",
        default=None,
        help="knowledge root holding athenaeum.yaml for --config-check (default: ~/knowledge)",
    )
    args = parser.parse_args(argv)

    if args.config_check:
        from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT

        root = Path(args.knowledge_root) if args.knowledge_root else DEFAULT_KNOWLEDGE_ROOT
        # athenaeum#3919: the check takes a store, opened with an empty configuration because
        # it reads the raw ``athenaeum.yaml`` itself (a config that does not load must not stop
        # it reporting that); a root that opens no store is checked as a folder.
        config_root = root.expanduser()
        try:
            config_store: StorageFacade | None = storage.facade_for(config_root, {})
        except Exception:  # noqa: BLE001 - the check reports on the file, whatever the store does
            config_store = None
        return _run_config_check(config_root, config_store)

    try:
        result = check_version_drift(Path(args.tree), dist=args.dist)
    except VersionDriftError as exc:
        print(f"version-check: UNDETERMINED — {exc}", file=sys.stderr)
        return EXIT_UNDETERMINED

    if result.in_sync:
        print(f"in-sync {result.installed}")
        return EXIT_IN_SYNC
    print(
        f"drift installed={result.installed} declared={result.declared} "
        f"(the runtime reports {result.installed} while the tree is {result.declared})",
        file=sys.stderr,
    )
    return EXIT_DRIFT


if __name__ == "__main__":  # pragma: no cover — exercised via subprocess/CLI
    sys.exit(main())
