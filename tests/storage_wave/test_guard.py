# SPDX-License-Identifier: Apache-2.0
"""What the no-disk guard records: not the first read of a time zone (athenaeum#4533)."""

from __future__ import annotations

import os
import zoneinfo
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.storage_wave.support import SRC, Guard

pytestmark = pytest.mark.storage_wave


def _as_product_code(source: str) -> dict[str, Any]:
    """*source*, compiled so that the guard sees it as a module outside storage."""
    names: dict[str, Any] = {}
    exec(compile(source, str(SRC / "spend_settings.py"), "exec"), names)
    return names


def _recorded(source: str, *args: Any) -> list[str]:
    run = _as_product_code(source)["run"]
    guard = Guard()
    with guard.active():
        run(*args)
    return guard.disk


def test_the_first_load_of_a_time_zone_is_not_recorded() -> None:
    source = "import zoneinfo\ndef run():\n    zoneinfo.ZoneInfo('UTC')\n"
    zoneinfo.ZoneInfo.clear_cache()

    assert _recorded(source) == []


def test_a_read_of_another_file_is_recorded(tmp_path: Path) -> None:
    other = tmp_path / "UTC"
    other.write_text("x")
    source = "import os\ndef run(path):\n    os.stat(path)\n    open(path).close()\n"

    said = _recorded(source, str(other))

    assert [line.split("(")[0] for line in said] == ["os.stat", "open"]


@pytest.fixture
def zones(tmp_path: Path) -> Iterator[Path]:
    """A time zone folder of the test's own, so that a write there can be tried."""
    root = tmp_path / "zones"
    root.mkdir()
    (root / "Zone").write_text("x")
    (tmp_path / "beside").write_text("x")
    zoneinfo.reset_tzpath([str(root)])
    yield root
    zoneinfo.reset_tzpath()


@pytest.mark.parametrize(
    "statement",
    [
        "open(path, 'a').close()",
        "open(path, mode='r+').close()",
        "os.close(os.open(path, os.O_WRONLY))",
        "os.replace(path, path)",
    ],
)
def test_a_write_below_the_time_zone_folder_is_recorded(zones: Path, statement: str) -> None:
    source = f"import os\ndef run(path):\n    {statement}\n"

    assert len(_recorded(source, str(zones / "Zone"))) == 1


def test_a_path_that_leaves_the_time_zone_folder_is_recorded(zones: Path) -> None:
    source = "import os\ndef run(path):\n    os.stat(path)\n"

    assert len(_recorded(source, f"{zones}{os.sep}..{os.sep}beside")) == 1


def test_a_read_of_the_tzdata_package_is_not_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "site" / "tzdata"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    monkeypatch.delitem(__import__("sys").modules, "tzdata", raising=False)
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    source = "import os\ndef run(path):\n    os.stat(path)\n"

    assert _recorded(source, str(package / "__init__.py")) == []
