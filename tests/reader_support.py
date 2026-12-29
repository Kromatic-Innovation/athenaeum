# SPDX-License-Identifier: Apache-2.0
"""A content reader for tests that read pages and raw files from a scratch directory.

athenaeum#3486: ``RawFile``, ``AutoMemoryFile``, ``EntityIndex.read_page_record`` and
``load_entity_index`` read through a reader the caller supplies. Most tests keep their
files anywhere under ``tmp_path`` (a wiki directly in it, a raw file beside it), so the
reader here is a real :class:`~athenaeum.storage.facade.StorageFacade` whose one
location is *root* with the surface layout, which classifies every path under *root*.
Tests of the store's own behaviour (what it refuses, gates and audits) open a real
store with ``open_store`` instead.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from athenaeum.models import ContentReader
from athenaeum.storage.authz import DefaultAuthorizer, NoStamper
from athenaeum.storage.backends.files import SURFACE_LAYOUT, NamespaceLayout
from athenaeum.storage.facade import StorageFacade, _build_location
from athenaeum.storage.routing import DEFAULT_ADAPTER_NAME, available_adapters

#: Here a raw file or a scratch note counts as a page too, so the check of what a page may
#: have (athenaeum#4002) would hold files that are none. Its tests open a real store.
NO_PRIVACY_RULE: dict[str, Any] = {
    "privacy": {
        "rules": [
            {
                "name": "contact-details",
                "description": "Off: these files are not pages of a store.",
                "detectors": [],
                "to": {"field": "contact_details"},
            }
        ]
    }
}


def facade_over(
    root: Path, layout: Mapping[str, NamespaceLayout] = SURFACE_LAYOUT
) -> StorageFacade:
    """A facade whose only location is *root*, every path of which is a readable page
    (in the default *layout*)."""
    config: dict[str, Any] = {"storage": {"history": "none"}, **NO_PRIVACY_RULE}
    adapter = available_adapters(config)[DEFAULT_ADAPTER_NAME]
    location = _build_location(
        DEFAULT_ADAPTER_NAME, adapter, Path(root), layout, "none", False
    )
    return StorageFacade(
        config=config,
        knowledge_root=Path(root),
        locations={DEFAULT_ADAPTER_NAME: location},
        authorizer=DefaultAuthorizer(config, Path(root)),
        stamper=NoStamper(),
        # Beside the root, never inside it: a machine-local area (the undo area a page
        # replace files its copy in, athenaeum#3790) is refused inside a store location.
        cache_dir=Path(root).parent / f".reader-cache-{Path(root).name}",
    )


def reader_over(root: Path) -> ContentReader:
    """The content reader of :func:`facade_over`."""
    return facade_over(root).content_reader()
