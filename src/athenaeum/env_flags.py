"""The one rule for reading an on/off value from the environment.

Stdlib only, so a hook entry point or a low-tier module can use it without
growing its import set; :mod:`athenaeum.config` re-exports :func:`env_bool`.
"""

from __future__ import annotations

import logging
import os
from typing import overload

__all__ = ["ENV_FALSE_VALUES", "ENV_TRUE_VALUES", "env_bool"]

_log = logging.getLogger(__name__)

#: Spellings that mean on (compared after ``strip().lower()``).
ENV_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
#: Spellings that mean off. The empty string also means off.
ENV_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})


@overload
def env_bool(name: str, default: bool, *, strict: bool = False) -> bool: ...
@overload
def env_bool(name: str, default: None, *, strict: bool = False) -> bool | None: ...
def env_bool(name: str, default: bool | None, *, strict: bool = False) -> bool | None:
    """Read the on/off environment variable *name*.

    ``1``/``true``/``yes``/``on`` (any case, surrounding whitespace ignored)
    is on; ``0``/``false``/``no``/``off`` and the empty string are off; unset
    returns *default*. Any other value logs one warning naming the variable
    (never its value, which may be a secret pasted into the wrong variable),
    then returns *default*. Pass ``default=None`` to let the
    caller fall through to its next source (a config file) on unset or
    unrecognized values.

    With ``strict=True`` an unrecognized value raises :class:`ValueError`
    instead, for the few switches that must fail closed.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ENV_TRUE_VALUES:
        return True
    if value in ENV_FALSE_VALUES or value == "":
        return False
    if strict:
        raise ValueError(f"{name} must be one of 1/true/yes/on or 0/false/no/off")
    _log.warning(
        "%s is not a recognized on/off value (use 1/true/yes/on or 0/false/no/off); "
        "using the default %r",
        name,
        default,
    )
    return default
