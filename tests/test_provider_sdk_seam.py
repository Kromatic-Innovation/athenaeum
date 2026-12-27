# SPDX-License-Identifier: Apache-2.0
"""Only the provider seam imports the ``anthropic`` library (athenaeum#3326).

An install that uses only the command-line client works without the library, so the seam
and the batch module must import with it missing, and the seam's exception checks must
answer ``False`` rather than fail. ``tests/test_tier_boundary.py`` keeps every other
module from importing the library again.
"""

from __future__ import annotations

import subprocess
import sys

import anthropic
import httpx
import pytest

from athenaeum import batch, provider

_WITHOUT_THE_LIBRARY = """
import sys

sys.modules["anthropic"] = None  # `import anthropic` now raises ImportError

try:
    import anthropic
except ImportError:
    pass
else:
    raise SystemExit("the library was still importable, so this proves nothing")

from athenaeum import batch, batch_transport, provider

error = RuntimeError("x")
assert provider.is_not_found(error) is False
assert provider.is_unreadable_response(error) is False
assert provider.is_api_error(error) is False
assert provider.is_sdk_error(error) is False

gone = RuntimeError("x")
gone.status_code = 404
assert provider.is_not_found(gone) is True
assert batch._is_about_the_batch(ValueError("x")) is True
assert batch._is_about_the_batch(error) is False
print("IMPORTED")
"""


def test_provider_and_batch_import_without_the_library() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", _WITHOUT_THE_LIBRARY],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "IMPORTED" in proc.stdout


def test_importing_provider_and_batch_does_not_load_the_library() -> None:
    script = (
        "import sys; from athenaeum import batch, batch_transport, provider; "
        "print('anthropic' in sys.modules)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False"


_REQUEST = httpx.Request("GET", "https://api.example.com")


def _status_error(kind: type[anthropic.APIStatusError], status: int) -> anthropic.APIStatusError:
    return kind("x", response=httpx.Response(status, request=_REQUEST), body=None)


_ERRORS: dict[str, tuple[BaseException, tuple[bool, bool, bool, bool]]] = {
    # error: (is_not_found, is_unreadable_response, is_api_error, is_sdk_error)
    "not found": (_status_error(anthropic.NotFoundError, 404), (True, False, True, True)),
    "bad request": (_status_error(anthropic.BadRequestError, 400), (False, False, True, True)),
    "unreadable": (
        anthropic.APIResponseValidationError(httpx.Response(200, request=_REQUEST), None),
        (False, True, True, True),
    ),
    "connection": (anthropic.APIConnectionError(request=_REQUEST), (False, False, True, True)),
    "library base": (anthropic.AnthropicError("x"), (False, False, False, True)),
    "unrelated": (ValueError("x"), (False, False, False, False)),
}


@pytest.mark.parametrize("name", sorted(_ERRORS))
def test_each_check_recognises_its_own_errors(name: str) -> None:
    exc, expected = _ERRORS[name]
    assert (
        provider.is_not_found(exc),
        provider.is_unreadable_response(exc),
        provider.is_api_error(exc),
        provider.is_sdk_error(exc),
    ) == expected


def test_batch_judges_library_errors_as_before() -> None:
    about = {name: batch._is_about_the_batch(exc) for name, (exc, _) in _ERRORS.items()}
    assert about == {
        "not found": True,
        "bad request": True,
        "unreadable": True,
        "connection": False,
        "library base": True,
        "unrelated": True,
    }
