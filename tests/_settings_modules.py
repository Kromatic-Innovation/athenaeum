# SPDX-License-Identifier: Apache-2.0
"""The modules configuration is read from: ``config``, ``config_core`` and every
``*_settings.py`` next to them, found by glob.

A test that asks "is there a resolver called X?" asks all of them: since
athenaeum#3344 ``athenaeum.config`` no longer offers the settings modules' names,
so a check on ``config`` alone would pass for a resolver that came back in one of
them.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from types import ModuleType

import athenaeum

_PKG = Path(athenaeum.__file__).resolve().parent


def settings_modules() -> list[ModuleType]:
    """``config`` first, then ``config_core``, then the settings modules by name."""
    stems = ["config", "config_core", *sorted(p.stem for p in _PKG.glob("*_settings.py"))]
    return [importlib.import_module(f"athenaeum.{stem}") for stem in stems]


def modules_with(name: str) -> list[str]:
    """The names of the settings modules that have an attribute *name*."""
    return [module.__name__ for module in settings_modules() if hasattr(module, name)]
