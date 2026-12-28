# SPDX-License-Identifier: Apache-2.0
"""A check that a block of code leaves no descriptor open."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager


def _open_descriptors() -> set[tuple[int, int, int]]:
    """Every open descriptor with the object it is open on: ``(number, st_dev, st_ino)``."""
    found = set()
    for name in os.listdir("/dev/fd"):
        try:
            st = os.fstat(int(name))
        except OSError:  # the one the listing itself used
            continue
        found.add((int(name), st.st_dev, st.st_ino))
    return found


@contextmanager
def no_new_descriptor() -> Iterator[None]:
    """Fail if a descriptor opened in the block is still open after it.

    Not a count: a file an earlier test left behind may be closed by the garbage
    collector at any moment, which changes the number and would also hide a leak. A new
    descriptor that takes over a freed number is still seen, as it is open on another
    object.
    """
    before = _open_descriptors()
    yield
    left = _open_descriptors() - before
    assert not left, f"left open (number, device, inode): {sorted(left)}"
