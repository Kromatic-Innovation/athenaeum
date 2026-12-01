# SPDX-License-Identifier: Apache-2.0
"""The ungated reader of a store's access declaration (athenaeum#3269).

The authorizer decides whether a caller may write a surface by reading that
surface's declaration, ``_store/access.yaml``. A read that passed through the
directory view's gate would call the authorizer again, and write an access-audit
row for what is the authorizer's own check. This reader therefore opens the file
directly: it never reaches ``StorageFacade._view_gate`` and writes no audit row.

It is deliberately narrow, and only :mod:`athenaeum.storage.authz` and
:mod:`athenaeum.storage.routing` import it (``tests/storage/test_declaration_reader.py``
pins that). Everything else reads a declaration through
:func:`athenaeum.storage.routing.read_store_declaration`, the one public door,
which :func:`athenaeum.store_access.load_store_declaration` uses.
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["DECLARATION_RELPATH", "read_declaration_text"]

DECLARATION_RELPATH = "_store/access.yaml"


def read_declaration_text(surface_root: Path) -> str | None:
    """The text of ``<surface_root>/_store/access.yaml``, or ``None`` when it is absent.

    A dangling symlink counts as present, so reading it raises. Raises
    :class:`OSError` or :class:`UnicodeDecodeError` when the file cannot be read or
    decoded; the caller turns that into an invalid declaration.
    """
    path = Path(surface_root) / DECLARATION_RELPATH
    if not os.path.lexists(path):
        return None
    return path.read_text(encoding="utf-8")
