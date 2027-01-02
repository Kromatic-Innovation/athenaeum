# SPDX-License-Identifier: Apache-2.0
"""Central logging config + per-run correlation id (issue athenaeum#540, M25)."""

from __future__ import annotations

import logging
import re

from athenaeum import logconf


def test_new_run_id_sets_contextvar_and_is_unique() -> None:
    a = logconf.new_run_id()
    assert logconf.run_id_var.get() == a
    assert len(a) == 8
    b = logconf.new_run_id()
    assert b != a
    assert logconf.run_id_var.get() == b


def test_run_id_filter_stamps_record() -> None:
    logconf.new_run_id()
    rid = logconf.run_id_var.get()
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "hi", None, None)
    assert logconf._RunIdFilter().filter(rec) is True
    assert rec.run_id == rid


def test_configure_logging_installs_iso_name_runid_format() -> None:
    root = logging.getLogger()
    saved = root.handlers[:]
    saved_level = root.level
    try:
        logconf.new_run_id()
        rid = logconf.run_id_var.get()
        logconf.configure_logging(verbose=True, force=True)
        assert root.level == logging.DEBUG
        assert root.handlers, "configure_logging installed no handler"
        handler = root.handlers[0]
        fmt = handler.formatter
        assert fmt is not None
        # The format carries logger name, an ISO date (not just H:M:S), and the
        # run id — the three things the old format lacked.
        assert "%(name)s" in fmt._fmt
        assert "%(run_id)s" in fmt._fmt
        assert fmt.datefmt == "%Y-%m-%dT%H:%M:%S"
        # A record routed through the handler's filter gets the run id, and the
        # rendered line contains both the module name and that id.
        rec = logging.LogRecord(
            "athenaeum.demo", logging.INFO, __file__, 1, "hello", None, None
        )
        for f in handler.filters:
            f.filter(rec)
        rendered = fmt.format(rec)
        assert "athenaeum.demo" in rendered
        assert rid in rendered
        assert "hello" in rendered
    finally:
        root.handlers[:] = saved
        root.setLevel(saved_level)


def test_configure_logging_default_is_noop_when_root_has_handlers() -> None:
    # force=False must NOT disturb an already-configured root (e.g. pytest's
    # caplog handler) — this is what keeps caplog working under the CLI cmds.
    root = logging.getLogger()
    saved = root.handlers[:]
    try:
        sentinel = logging.NullHandler()
        root.handlers[:] = [sentinel]
        logconf.configure_logging(verbose=False)  # force defaults to False
        assert root.handlers == [sentinel]
    finally:
        root.handlers[:] = saved


def test_a_log_line_holds_no_whole_address_or_number() -> None:
    import io

    root = logging.getLogger()
    saved, saved_level, out = root.handlers[:], root.level, io.StringIO()
    address, phone = "cara.moss@fernhill.example.org", "+44 20 7946 0958"
    try:
        logconf.configure_logging(force=True)
        root.handlers[0].setStream(out)  # type: ignore[attr-defined]
        log = logging.getLogger("athenaeum.demo")
        log.info("page %r of %s, batch 20261231T044311Z-9b634a87", f"Bo ({address})", phone)
        try:
            raise ValueError(f"no page for {address}")
        except ValueError:
            log.exception("failed")
    finally:
        root.handlers[:] = saved
        root.setLevel(saved_level)
    text = out.getvalue()
    # The random id of the run can have these digits (athenaeum#4618).
    left = re.sub(r"\[run:[0-9a-f]{8}\]", "", text)
    assert address not in left and "7946" not in left
    assert "page 'Bo (c***@fernhill.example.org)' of ***58, batch 20261231T044311Z-9b634a87" in text
    assert "ValueError: no page for c***@fernhill.example.org" in text


def test_the_ledger_of_stuck_files_holds_no_whole_address() -> None:
    from athenaeum.stuck_ledger import error_detail

    detail = error_detail(ValueError("the name 'Bo cara.moss@fernhill.example.org' is taken"))
    assert "fernhill" not in detail and "sensitive:contact-details" in detail


def test_a_library_logs_with_our_formatter() -> None:
    import subprocess
    import sys

    code = """
import fastmcp, logging
from athenaeum.logconf import configure_logging, through_the_root
configure_logging(force=True)
through_the_root("fastmcp")
log = logging.getLogger("fastmcp.server.server")
try:
    raise ValueError("no page cara.moss@fernhill.example.org")
except ValueError:
    log.exception("Error calling tool 'x' for cara.moss@fernhill.example.org")
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stderr.count("c***@fernhill.example.org") >= 2 and "ValueError" in done.stderr
    assert "cara.moss" not in done.stderr + done.stdout


def test_the_web_server_logs_with_our_formatter() -> None:
    """Also the traceback of an error while it handles a request, as ``athenaeum serve`` runs it."""
    import subprocess
    import sys

    code = """
import socket, threading, time, urllib.error, urllib.request
import uvicorn
from athenaeum.logconf import configure_logging
configure_logging(force=True)
async def app(scope, receive, send):
    raise ValueError("no page cara.moss@fernhill.example.org")
sock = socket.socket(); sock.bind(("127.0.0.1", 0))
server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None))
thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
thread.start()
while not server.started:
    time.sleep(0.01)
url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp/cara.moss@fernhill.example.org"
try:
    urllib.request.urlopen(url, timeout=20)
except urllib.error.HTTPError:
    pass
server.should_exit = True
thread.join()
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "Exception in ASGI application" in done.stderr and "ValueError" in done.stderr
    # The line for the request: an older uvicorn quotes the path, a newer one writes it as it came.
    spellings = ("/mcp/c***%40fernhill.example.org", "/mcp/c***@fernhill.example.org")
    assert any(spelling in done.stderr for spelling in spellings)
    assert "cara.moss" not in done.stderr + done.stdout


def test_a_long_line_is_masked_fast() -> None:
    import time

    from athenaeum.logconf import masked

    begun = time.monotonic()
    for text in ("a" * 40_000 + "%4", "a%2B" * 10_000, "a%40" * 10_000):
        assert masked(text) == text
    assert time.monotonic() - begun < 5
