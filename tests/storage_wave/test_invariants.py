# SPDX-License-Identifier: Apache-2.0
"""Properties the storage-wave reviewers kept catching by hand (athenaeum#3602).

1. A finished module never swallows a storage refusal: no ``except OSError`` around a
   storage call without first re-raising ``AccessDenied``/``LocalRefusal``/
   ``BackendKeyError`` (the scan is ``tests/storage_wave/invariants.py``). Handlers that
   predate the gate are listed in ``oserror_swallow_allowlist.txt``, which only shrinks.
2. Each machine-local kind's privacy matches the mode its pre-storage writer used. A kind
   needs a row in ``kind_write_modes.csv`` naming that writer and mode, so a new kind
   cannot be registered without stating it.
"""

from __future__ import annotations

import pytest

from athenaeum.storage import local, registry
from tests.storage_wave.invariants import (
    done_modules,
    read_allowlist,
    read_kind_modes,
    swallow_keys,
    swallowing_handlers,
)
from tests.storage_wave.test_storage_boundary import _load_script, modules

# -- 1. swallowed refusals ----------------------------------------------------------------

_IMPORT = "from athenaeum.storage import facade\n"


def _fn(body: str, handlers: str) -> str:
    return f"{_IMPORT}def f(p):\n    try:\n{body}\n{handlers}\n    return None\n"


_CALL = "        facade.read(p)"
_SWALLOW = "    except OSError:\n        return None"


def test_a_planted_swallowing_except_oserror_is_found() -> None:
    assert swallowing_handlers(_fn(_CALL, _SWALLOW)) == ["f:1"]
    assert swallowing_handlers(_fn(_CALL, "    except (OSError, ValueError):\n        pass")) == [
        "f:1"
    ]
    assert swallowing_handlers(_fn(_CALL, "    except PermissionError:\n        pass")) == ["f:1"]


@pytest.mark.parametrize(
    "handlers",
    [
        "    except (AccessDenied, LocalRefusal, BackendKeyError):\n        raise\n" + _SWALLOW,
        "    except AccessDenied:\n        raise\n" + _SWALLOW,
        "    except OSError:\n        raise",
        "    except (LocalRefusal, OSError):\n        return None",
    ],
)
def test_a_refusal_that_is_reraised_or_named_is_not_swallowed(handlers: str) -> None:
    assert swallowing_handlers(_fn(_CALL, handlers)) == []


def test_a_handler_that_reraises_something_else_first_does_not_cover() -> None:
    handlers = "    except ValueError:\n        raise\n" + _SWALLOW
    assert swallowing_handlers(_fn(_CALL, handlers)) == ["f:1"]


def test_oserror_around_a_non_storage_call_is_not_flagged() -> None:
    assert swallowing_handlers(_fn("        open(p)", _SWALLOW)) == []


def test_the_scan_finds_the_handler_in_a_method_and_numbers_repeats() -> None:
    source = (
        _IMPORT
        + "class C:\n    def m(self, p):\n"
        + "        try:\n            facade.read(p)\n        except OSError:\n            pass\n"
        + "        try:\n            facade.read(p)\n        except OSError:\n            pass\n"
    )
    assert swallowing_handlers(source) == ["C.m:1", "C.m:2"]


def _current() -> set[str]:
    return swallow_keys(modules(), done_modules())


def test_no_finished_module_swallows_a_storage_refusal() -> None:
    new = sorted(_current() - read_allowlist())
    assert not new, (
        "an `except OSError` in a finished module wraps a storage call and would swallow "
        "AccessDenied (a PermissionError). Put `except (AccessDenied, LocalRefusal, "
        "BackendKeyError): raise` before it, or re-raise inside it. Do not add the "
        "handler to oserror_swallow_allowlist.txt.\n" + "\n".join(new)
    )


def test_the_allowlist_only_shrinks() -> None:
    stale = sorted(read_allowlist() - _current())
    assert not stale, (
        "these oserror_swallow_allowlist.txt lines no longer match a handler (fixed or moved): "
        "delete them.\n" + "\n".join(stale)
    )


# -- 2. local kind privacy matches the pre-storage writer ----------------------------------

#: ``baseline`` rows record the flag as it stood when the catalog was created; a new kind
#: names the module and function of the writer it replaces, so this number never grows.
BASELINE_ROWS = 72


def _registered_kinds() -> set[str]:
    return {
        e.kind or e.interim_kind for e in registry.ARTIFACT_REGISTRY if e.kind or e.interim_kind
    }  # type: ignore[misc]


def test_every_registered_kind_states_the_mode_of_its_pre_storage_writer() -> None:
    rows = read_kind_modes()
    missing = sorted(_registered_kinds() - set(rows))
    assert not missing, (
        "add a row to tests/storage_wave/kind_write_modes.csv for each new local kind, naming "
        "the module.function whose file mode it keeps and `private` (0600/0700) or `umask`:\n"
        + "\n".join(missing)
    )
    assert sorted(set(rows) - _registered_kinds()) == [], "rows for kinds that no longer exist"


def test_each_kinds_privacy_matches_its_writers_mode() -> None:
    rows = read_kind_modes()
    wrong = []
    for name in sorted(_registered_kinds()):
        mode, source = rows[name]
        assert mode in ("private", "umask"), f"{name}: mode must be private or umask"
        assert source, f"{name}: name the pre-storage writer"
        if (mode == "private") != local.kind(name).private:
            wrong.append(f"{name}: writer used {mode}, kind private={local.kind(name).private}")
    assert not wrong, "\n".join(wrong)


def test_the_baseline_does_not_grow() -> None:
    rows = read_kind_modes()
    assert sum(1 for _m, s in rows.values() if s == "baseline") <= BASELINE_ROWS


def test_a_kind_whose_flag_disagrees_with_its_row_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control: the comparison can fail."""
    name = sorted(_registered_kinds())[0]
    flipped = local.kind(name).__class__(
        **{**local.kind(name).__dict__, "private": not local.kind(name).private}
    )
    monkeypatch.setattr(local, "kind", lambda n: flipped)
    with pytest.raises(AssertionError, match="writer used"):
        test_each_kinds_privacy_matches_its_writers_mode()


def test_scripts_loader_still_resolves() -> None:
    assert _load_script("storage_wave_owners").all_modules()
