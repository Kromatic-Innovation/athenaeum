# SPDX-License-Identifier: Apache-2.0
"""Load every module of this package now, so a process keeps to one version (athenaeum#4410).

Many modules are imported the first time a function needs them. When the installed
code is replaced under a running process, such a late import comes from the new
version while the modules in memory are from the old one. A command that runs for
minutes or days calls :func:`load_own_modules` (or :func:`start_loading`) early;
a command that only reads never imports this module, and pays nothing.

It covers modules only. Package data, and a script started as a process of its own,
still come from what is on disk at that moment.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
import threading
import time

_LOGGER = logging.getLogger(__name__)

LOAD_THREAD_NAME = "athenaeum-load-modules"

#: Last name parts that are scripts, not modules: nothing imports them, and running
#: their module scope has effects. ``_yesno_worker`` sets the Hugging Face offline
#: switches for its own process, which here would stop a first model download.
_SCRIPTS = frozenset({"__main__", "_yesno_worker"})

#: Set once, and never undone: after an update, a second pass would add the new
#: version's modules to the old ones.
_loaded = False


def _could_not_load(name: str) -> None:
    # Not fatal: whatever needs the module reports the problem when it asks for it.
    _LOGGER.debug("could not load %s ahead of use", name, exc_info=True)


def load_own_modules() -> None:
    """Import every module of the ``athenaeum`` package, once per process. Never raises."""
    global _loaded
    if _loaded:
        return
    started = time.monotonic()
    package = importlib.import_module(__name__.rpartition(".")[0])
    # Listed in full first, so a file added meanwhile is not picked up half way.
    names = [
        found.name
        for found in pkgutil.walk_packages(
            package.__path__, package.__name__ + ".", onerror=_could_not_load
        )
        if found.name.rpartition(".")[2] not in _SCRIPTS
    ]
    for name in names:
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 - one bad module must not stop the command
            _could_not_load(name)
    _loaded = True
    _LOGGER.debug("loaded %d modules in %.1fs", len(names), time.monotonic() - started)


def start_loading() -> threading.Thread:
    """:func:`load_own_modules` on a daemon thread, for a server that answers at once.

    A request that needs a module being loaded waits for that module only.
    """
    thread = threading.Thread(target=load_own_modules, name=LOAD_THREAD_NAME, daemon=True)
    thread.start()
    return thread
