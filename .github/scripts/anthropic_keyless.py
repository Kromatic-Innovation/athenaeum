#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Keyless Anthropic sign-in for CI jobs (workload identity federation).

The eval harness builds its client from ``ANTHROPIC_API_KEY`` alone, so the
SDK's own federation support never runs, and a single token would not outlast
a long job anyway: a GitHub identity token is single use, and the Anthropic
token minted from it lives at most twice the identity token's remaining life.

``run -- CMD`` therefore serves a loopback forwarder for the life of CMD. It
adds a federated bearer token to each request, renews it from a fresh GitHub
identity token before it expires, and points CMD at itself through
``ANTHROPIC_BASE_URL``. ``check`` does one exchange and records which sign-in
route the job should take.

Standard library only. Tokens, headers and bodies are never logged; minted
tokens appear only in ``::add-mask::`` commands.
"""

from __future__ import annotations

import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import quote, unquote, urlsplit

#: The only host requests are ever forwarded to. Not configurable from the
#: environment on purpose; tests replace the attribute.
UPSTREAM = "https://api.anthropic.com"
DEFAULT_AUDIENCE = "https://api.anthropic.com"
PLACEHOLDER_KEY = "keyless-placeholder"
#: The API accepts a bearer token only with this beta flag, and routes the
#: exchange with the second one (both as the official SDK sends them).
OAUTH_BETA = "oauth-2025-04-20"
EXCHANGE_BETA = f"{OAUTH_BETA},oidc-federation-2026-04-01"

REQUIRED_SETTINGS = {
    "ANTHROPIC_FEDERATION_RULE_ID": "federation_rule_id",
    "ANTHROPIC_ORGANIZATION_ID": "organization_id",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "service_account_id",
    "ANTHROPIC_WORKSPACE_ID": "workspace_id",
}
AUDIENCE_SETTING = "ANTHROPIC_FEDERATION_AUDIENCE"
GITHUB_TOKEN_SETTINGS = ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")

#: Renew this long before expiry (less for very short tokens).
RENEW_MARGIN_SECONDS = 120.0
RETRY_RENEWAL_SECONDS = 10.0
UPSTREAM_TIMEOUT_SECONDS = 900.0
EXCHANGE_TIMEOUT_SECONDS = 30.0

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_DROP_REQUEST = _HOP_BY_HOP | {
    "host",
    "x-api-key",
    "authorization",
    "content-length",
    "accept-encoding",
    "expect",
}

_output_lock = threading.Lock()


class SignInError(Exception):
    """A sign-in failure. The message never carries a token or a body."""


def _header(text: str) -> str:
    """*text* as one header line: a folded or crafted value cannot start another."""
    return text.replace("\r", "").replace("\n", "")


def _emit(line: str) -> None:
    # Leading newline so a workflow command starts its own line even when the
    # child command is in the middle of one. One write keeps it whole.
    with _output_lock:
        os.write(1, f"\n{line}\n".encode())


def _mask(secret: str) -> None:
    _emit(f"::add-mask::{secret}")


def _connect(url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    parts = urlsplit(url)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    path = parts.path or "/"
    if parts.query:
        path += f"?{parts.query}"
    return cls(parts.hostname or "", parts.port, timeout=timeout), path


def _json_request(
    method: str, url: str, headers: dict[str, str], body: bytes | None, what: str
) -> dict[str, Any]:
    conn, path = _connect(url, EXCHANGE_TIMEOUT_SECONDS)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        payload = response.read()
        if response.status != 200:
            raise SignInError(f"{what} was refused (HTTP {response.status})")
        data = json.loads(payload)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise SignInError(f"{what} failed ({type(exc).__name__})") from None
    finally:
        conn.close()
    if not isinstance(data, dict):
        raise SignInError(f"{what} returned an unexpected shape")
    return data


class TokenSource:
    """Holds one federated access token and renews it under a lock."""

    def __init__(self, env: Mapping[str, str]) -> None:
        missing = [n for n in (*REQUIRED_SETTINGS, *GITHUB_TOKEN_SETTINGS) if not env.get(n)]
        if missing:
            raise SignInError(f"not configured: {', '.join(missing)} unset")
        self._exchange_fields = {field: env[name] for name, field in REQUIRED_SETTINGS.items()}
        self._audience = env.get(AUDIENCE_SETTING) or DEFAULT_AUDIENCE
        self._github_url = env["ACTIONS_ID_TOKEN_REQUEST_URL"]
        self._github_token = env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
        self._lock = threading.Lock()
        self._token = ""
        self._expires_at = 0.0
        self._renew_at = 0.0

    def token(self, *, rejected: str | None = None) -> str:
        """Return a usable token; *rejected* names one the API just refused."""
        with self._lock:
            now = time.monotonic()
            stale = rejected is not None and rejected == self._token
            if self._token and not stale and now < self._renew_at:
                return self._token
            try:
                self._renew()
            except SignInError as exc:
                if not self._token or stale or now >= self._expires_at - 5:
                    raise
                _emit(f"::warning::Anthropic token renewal failed, keeping current one: {exc}")
                # Back off, so waiting requests do not each retry in turn.
                self._renew_at = now + RETRY_RENEWAL_SECONDS
            return self._token

    def _renew(self) -> None:
        # A fresh identity token every time: GitHub's are single use.
        joiner = "&" if "?" in self._github_url else "?"
        identity = _json_request(
            "GET",
            f"{self._github_url}{joiner}audience={quote(self._audience, safe='')}",
            {"Authorization": f"Bearer {self._github_token}", "Accept": "application/json"},
            None,
            "GitHub identity token request",
        ).get("value")
        if not isinstance(identity, str) or not identity:
            raise SignInError("GitHub identity token request returned no token")
        _mask(identity)
        body = json.dumps(
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": identity,
                **self._exchange_fields,
            }
        ).encode()
        started = time.monotonic()
        data = _json_request(
            "POST",
            f"{UPSTREAM}/v1/oauth/token",
            {"Content-Type": "application/json", "anthropic-beta": EXCHANGE_BETA},
            body,
            "Anthropic token exchange",
        )
        token = data.get("access_token")
        lifetime = data.get("expires_in")
        if not isinstance(token, str) or not token or not isinstance(lifetime, (int, float)):
            raise SignInError("Anthropic token exchange returned no usable token")
        _mask(token)
        self._token = token
        self._expires_at = started + lifetime
        self._renew_at = self._expires_at - min(RENEW_MARGIN_SECONDS, lifetime / 2)


class _Forwarder(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: KeylessServer

    def log_message(self, format: str, *args: Any) -> None:
        """Silent: request lines and headers stay out of the job log."""

    def do_GET(self) -> None:
        self._forward()

    def do_POST(self) -> None:
        self._forward()

    def do_DELETE(self) -> None:
        self._forward()

    def _refuse(self, status: int, message: str) -> None:
        body = json.dumps(
            {"type": "error", "error": {"type": "api_error", "message": message}}
        ).encode()
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _forward(self) -> None:
        path = unquote(self.path.split("?", 1)[0])
        if not path.startswith("/v1/") or path.startswith("/v1/oauth/") or ".." in path.split("/"):
            self._refuse(404, "path is not forwarded")
            return
        if self.headers.get("Transfer-Encoding"):
            self._refuse(411, "Content-Length is required")
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _DROP_REQUEST}
        headers["Accept-Encoding"] = "identity"
        beta_name = next((k for k in headers if k.lower() == "anthropic-beta"), "anthropic-beta")
        flags = [f.strip() for f in headers.get(beta_name, "").split(",") if f.strip()]
        if OAUTH_BETA not in flags:
            headers[beta_name] = ",".join([*flags, OAUTH_BETA])

        conn: http.client.HTTPConnection | None = None
        try:
            token = self.server.tokens.token()
            for attempt in (1, 2):
                headers["Authorization"] = f"Bearer {token}"
                conn, _ = _connect(UPSTREAM, UPSTREAM_TIMEOUT_SECONDS)
                conn.request(self.command, self.path, body=body, headers=headers)
                response = conn.getresponse()
                if response.status != 401 or attempt == 2:
                    break
                response.read()
                conn.close()
                token = self.server.tokens.token(rejected=token)
            self._relay(path, response)
        except SignInError as exc:
            _emit(f"::error::{exc}")
            self._refuse(503, "keyless sign-in failed")
        except (OSError, http.client.HTTPException) as exc:
            _emit(f"::warning::forwarding failed ({type(exc).__name__})")
            self.close_connection = True
            if not getattr(self, "_started", False):
                self._refuse(502, "upstream request failed")
        finally:
            self._started = False
            if conn is not None:
                conn.close()

    def _relay(self, path: str, response: http.client.HTTPResponse) -> None:
        passed = [
            (_header(k), _header(v))
            for k, v in response.getheaders()
            if k.lower() not in _HOP_BY_HOP | {"content-length", "date", "server"}
        ]
        # A batch names its results by absolute URL, which the SDK would fetch
        # directly, without a token. Point it back here.
        rewrite = (
            path.startswith("/v1/messages/batches")
            and not path.endswith("/results")
            and (response.getheader("Content-Type") or "").startswith("application/json")
        )
        fixed: bytes | None = None
        if rewrite:
            fixed = response.read().replace(
                f"{UPSTREAM}/v1/".encode(), f"{self.server.base_url}/v1/".encode()
            )
        has_body = response.status not in (204, 304)
        upstream_length = response.getheader("Content-Length")
        length = upstream_length and str(int(upstream_length))
        if fixed is not None:
            length = str(len(fixed))
        chunked = has_body and length is None

        self._started = True
        self.send_response(response.status)
        for name, value in passed:
            self.send_header(name, value)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        elif has_body:
            self.send_header("Content-Length", _header(length or "0"))
        self.end_headers()
        if not has_body:
            return
        if fixed is not None:
            self.wfile.write(fixed)
            return
        sent = 0
        while chunk := response.read1(65536):
            sent += len(chunk)
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk) if chunked else chunk)
            self.wfile.flush()
        # read1 reports a cut-off body as a quiet end, so check for it: a
        # truncated reply must not be closed off as a complete one.
        if response.length not in (None, 0) or (length is not None and sent != int(length)):
            raise http.client.IncompleteRead(b"")
        if chunked:
            if response.chunked and response.chunk_left not in (None, 0):
                raise http.client.IncompleteRead(b"")
            self.wfile.write(b"0\r\n\r\n")


class KeylessServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, tokens: TokenSource) -> None:
        super().__init__(("127.0.0.1", 0), _Forwarder)
        self.tokens = tokens
        self.base_url = f"http://127.0.0.1:{self.server_address[1]}"

    def handle_error(self, request: Any, client_address: Any) -> None:
        _emit(f"::warning::forwarder error ({type(sys.exc_info()[1]).__name__})")


def child_env(env: Mapping[str, str], base_url: str) -> dict[str, str]:
    """The wrapped command's environment: no way to mint tokens of its own."""
    drop = {*REQUIRED_SETTINGS, AUDIENCE_SETTING, *GITHUB_TOKEN_SETTINGS, "ANTHROPIC_AUTH_TOKEN"}
    out = {k: v for k, v in env.items() if k not in drop}
    out["ANTHROPIC_BASE_URL"] = base_url
    out["ANTHROPIC_API_KEY"] = PLACEHOLDER_KEY
    return out


def check(env: Mapping[str, str]) -> int:
    """Try one exchange and record the route. Never fails the job."""
    try:
        TokenSource(env).token()
        route = "keyless"
        _emit("::notice::Anthropic sign-in route: keyless (workload identity federation)")
    except SignInError as exc:
        route = "1password"
        _emit(f"::warning::Anthropic sign-in route: 1Password API key ({exc})")
    output = env.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"route={route}\n")
    return 0


def run(command: list[str], env: Mapping[str, str]) -> int:
    try:
        tokens = TokenSource(env)
        tokens.token()
    except SignInError as exc:
        _emit(f"::error::Keyless Anthropic sign-in failed: {exc}")
        return 1
    server = KeylessServer(tokens)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        child = subprocess.Popen(command, env=child_env(env, server.base_url))
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda received, _frame: child.send_signal(received))
        code = child.wait()
    finally:
        server.shutdown()
        server.server_close()
    return code if code >= 0 else 128 - code


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["check"]:
        return check(os.environ)
    if args[:2] == ["run", "--"] and len(args) > 2:
        return run(args[2:], os.environ)
    print("usage: anthropic_keyless.py check | run -- COMMAND [ARG ...]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
