# SPDX-License-Identifier: Apache-2.0
"""Whether a store's ``athenaeum.yaml`` can be used, and what it says, without loading it.

:func:`athenaeum.storage.loading.load_config` answers a file that cannot be read or
parsed with the defaults and a warning. That is not good enough where the defaults would
turn off a rule that keeps something private: a run, every write of a store and every
commit ask here and stop.

Layering: tier 3, storage group. Imports no storage module but
:mod:`athenaeum.storage.local`, so :mod:`athenaeum.storage.backends.git` can import it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum.config_core import ConfigFileError, refusal_text, settings_in_text
from athenaeum.storage import local

__all__ = ["config_file_problem", "require_usable_config_file", "settings_in_file"]

#: The last answer of :func:`config_file_problem` for a root whose file could be read, and
#: the file it was about.
_PROBLEMS: dict[str, tuple[tuple[int, ...], str | None]] = {}


def config_file_problem(root: Path | str) -> str | None:
    """Why the ``athenaeum.yaml`` at the store *root* cannot be used, or ``None``.

    A file that is there must be readable, UTF-8, valid YAML and a mapping. A missing or
    empty file is no problem: such a store has the defaults. The answer names the file
    and, for YAML, the line; it never quotes the file, which may hold a secret. Asked on
    every write, so a file that has not changed is not parsed again. A file that could not
    be read is asked again each time: that can pass without the file changing.
    """
    stamp = local.config_stamp(root)
    known = _PROBLEMS.get(str(root))
    if stamp is not None and known is not None and known[0] == stamp:
        return known[1]
    text, why = local.read_config_checked(root)
    if text is not None:
        why = settings_in_text(text)[1]
    answer = refusal_text(root, why)
    if stamp is not None and text is not None:
        _PROBLEMS[str(root)] = (stamp, answer)
    return answer


def require_usable_config_file(root: Path | str) -> None:
    """Raise :class:`~athenaeum.config_core.ConfigFileError` when the ``athenaeum.yaml`` at
    the store *root* is there and cannot be used."""
    problem = config_file_problem(root)
    if problem is not None:
        raise ConfigFileError(problem)


def settings_in_file(root: Path | str) -> dict[str, Any] | None:
    """The user's own settings in the ``athenaeum.yaml`` at the store *root*, without the
    defaults and without a notice; ``None`` when there is no such file. Raises
    :class:`~athenaeum.config_core.ConfigFileError` for one that cannot be used."""
    text, why = local.read_config_checked(root)
    settings: dict[str, Any] = {}
    if text is not None:
        settings, why = settings_in_text(text)
    problem = refusal_text(root, why)
    if problem is not None:
        raise ConfigFileError(problem)
    return None if text is None else settings
