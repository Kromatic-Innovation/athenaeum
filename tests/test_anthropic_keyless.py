# SPDX-License-Identifier: Apache-2.0
"""``.github/scripts/anthropic_keyless.py`` against fake local servers.

No network beyond loopback and no real credential: one fake server plays both
GitHub's identity-token endpoint and the Anthropic API.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
import yaml

from tests.environ_support import child_environ

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "anthropic_keyless.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "evals.yml"
PAID_JOBS = ("eval", "calibration", "north-star")

_spec = importlib.util.spec_from_file_location("anthropic_keyless", SCRIPT)
assert _spec is not None and _spec.loader is not None
keyless = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(keyless)

MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-haiku-4-5",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


class FakeServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakeHandler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.lock = threading.Lock()
        self.identities = 0
        self.exchanges: list[dict[str, Any]] = []
        self.exchange_betas: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.refuse_exchange = False
        self.lifetime = 3600
        self.revoked: set[str] = set()
        self.release_stream = threading.Event()


class _FakeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: FakeServer

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", **(headers or {})}.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def _handle(self) -> None:
        server = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        headers = {k.lower(): v for k, v in self.headers.items()}
        path = self.path.split("?", 1)[0]

        if path == "/gh":
            assert headers["authorization"] == "Bearer fake-runner-token"
            assert "audience=https%3A%2F%2Fapi.anthropic.com" in self.path
            with server.lock:
                server.identities += 1
                number = server.identities
            self._send(200, {"value": f"fake-identity-{number}"})
            return
        if path == "/v1/oauth/token":
            with server.lock:
                server.exchanges.append(json.loads(body))
                server.exchange_betas.append(headers.get("anthropic-beta", ""))
                number = len(server.exchanges)
            if server.refuse_exchange:
                self._send(401, {"error": {"message": "echo fake-identity-1"}})
                return
            self._send(
                200,
                {
                    "access_token": f"fake-access-{number}",
                    "token_type": "Bearer",
                    "expires_in": server.lifetime,
                },
            )
            return

        with server.lock:
            server.requests.append({"path": self.path, "headers": headers, "body": body})
        token = headers.get("authorization", "").removeprefix("Bearer ")
        if not token.startswith("fake-access-") or token in server.revoked:
            self._send(401, {"error": {"type": "authentication_error", "message": "no"}})
        elif path == "/v1/limited":
            self._send(
                429,
                {"error": "slow down"},
                {"retry-after": "7", "anthropic-ratelimit-requests-remaining": "0"},
            )
        elif path in ("/v1/stream", "/v1/truncated"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self._chunk(b"data: first\n\n")
            if path == "/v1/truncated":
                self.close_connection = True
                return
            server.release_stream.wait(10)
            self._chunk(b"data: last\n\n")
            self.wfile.write(b"0\r\n\r\n")
        elif path == "/v1/messages" and json.loads(body).get("stream"):
            events = [
                ("message_start", {"message": {**MESSAGE, "content": []}}),
                (
                    "content_block_start",
                    {"index": 0, "content_block": {"type": "text", "text": ""}},
                ),
                (
                    "content_block_delta",
                    {"index": 0, "delta": {"type": "text_delta", "text": "ok"}},
                ),
                ("content_block_stop", {"index": 0}),
                (
                    "message_delta",
                    {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
                ),
                ("message_stop", {}),
            ]
            text = "".join(
                f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n"
                for name, data in events
            )
            self._send(200, text.encode(), {"Content-Type": "text/event-stream"})
        elif path == "/v1/messages/batches/msgbatch_1":
            self._send(
                200,
                {
                    "id": "msgbatch_1",
                    "type": "message_batch",
                    "processing_status": "ended",
                    "results_url": f"{server.url}/v1/messages/batches/msgbatch_1/results",
                },
            )
        elif path == "/v1/messages/batches/msgbatch_1/results":
            line = {"custom_id": "a", "result": {"type": "succeeded", "message": MESSAGE}}
            self._send(
                200, json.dumps(line).encode() + b"\n", {"Content-Type": "application/x-jsonl"}
            )
        else:
            self._send(200, MESSAGE)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeServer]:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    server = FakeServer()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(keyless, "UPSTREAM", server.url)
    yield server
    server.release_stream.set()
    server.shutdown()
    server.server_close()


def _env(fake: FakeServer) -> dict[str, str]:
    return child_environ({
        "ANTHROPIC_FEDERATION_RULE_ID": "rule-under-test",
        "ANTHROPIC_ORGANIZATION_ID": "org-under-test",
        "ANTHROPIC_SERVICE_ACCOUNT_ID": "account-under-test",
        "ANTHROPIC_WORKSPACE_ID": "workspace-under-test",
        "ACTIONS_ID_TOKEN_REQUEST_URL": f"{fake.url}/gh?api-version=1",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "fake-runner-token",
    })


@pytest.fixture
def proxy(fake: FakeServer) -> Iterator[Any]:
    server = keyless.KeylessServer(keyless.TokenSource(_env(fake)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _call(proxy: Any, path: str = "/v1/messages", **headers: str) -> Any:
    request = Request(
        proxy.base_url + path,
        data=b"{}",
        headers={"x-api-key": "placeholder", "Content-Type": "application/json", **headers},
    )
    return urlopen(request, timeout=10)


def test_bearer_token_replaces_the_placeholder_key(fake: FakeServer, proxy: Any) -> None:
    assert json.load(_call(proxy, **{"anthropic-beta": "some-beta"}))["id"] == "msg_1"
    seen = fake.requests[0]["headers"]
    assert seen["authorization"] == "Bearer fake-access-1"
    assert "x-api-key" not in seen
    assert seen["anthropic-beta"] == "some-beta,oauth-2025-04-20"
    # Asserted one by one: joined in one literal, the secret scan reads them as a key.
    assert len(fake.exchange_betas) == 1
    betas = fake.exchange_betas[0].split(",")
    assert len(betas) == 2
    assert "oauth-2025-04-20" in betas
    assert "oidc-federation-2026-04-01" in betas
    assert fake.exchanges[0] == {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": "fake-identity-1",
        "federation_rule_id": "rule-under-test",
        "organization_id": "org-under-test",
        "service_account_id": "account-under-test",
        "workspace_id": "workspace-under-test",
    }


def test_renewal_uses_a_fresh_identity_token_each_time(
    fake: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(keyless.time, "monotonic", lambda: clock[0])
    fake.lifetime = 600
    source = keyless.TokenSource(_env(fake))
    assert source.token() == "fake-access-1"
    clock[0] += 479
    assert source.token() == "fake-access-1"
    clock[0] += 2  # inside the 120s margin
    assert source.token() == "fake-access-2"
    clock[0] += 600
    assert source.token() == "fake-access-3"
    assert [e["assertion"] for e in fake.exchanges] == [
        "fake-identity-1",
        "fake-identity-2",
        "fake-identity-3",
    ]


def test_failed_renewal_keeps_a_live_token_and_backs_off(
    fake: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(keyless.time, "monotonic", lambda: clock[0])
    fake.lifetime = 600
    source = keyless.TokenSource(_env(fake))
    source.token()
    fake.refuse_exchange = True
    clock[0] += 500
    assert source.token() == "fake-access-1"
    assert source.token() == "fake-access-1"
    assert len(fake.exchanges) == 2
    clock[0] += 100
    with pytest.raises(keyless.SignInError):
        source.token()


def test_concurrent_requests_share_one_exchange(fake: FakeServer, proxy: Any) -> None:
    with ThreadPoolExecutor(16) as pool:
        statuses = list(pool.map(lambda _: _call(proxy).status, range(64)))
    assert statuses == [200] * 64
    assert len(fake.exchanges) == 1
    assert len(fake.requests) == 64


def test_rejected_token_is_renewed_once_and_the_request_retried(
    fake: FakeServer, proxy: Any
) -> None:
    fake.revoked.add("fake-access-1")
    assert _call(proxy).status == 200
    assert len(fake.exchanges) == 2
    fake.revoked.update({"fake-access-2", "fake-access-3"})
    with pytest.raises(HTTPError) as caught:
        _call(proxy)
    assert caught.value.code == 401
    assert len(fake.exchanges) == 3


def test_errors_and_rate_limit_headers_pass_through(proxy: Any) -> None:
    with pytest.raises(HTTPError) as caught:
        _call(proxy, "/v1/limited")
    assert caught.value.code == 429
    assert caught.value.headers["retry-after"] == "7"
    assert caught.value.headers["anthropic-ratelimit-requests-remaining"] == "0"
    assert json.load(caught.value) == {"error": "slow down"}


def test_a_relayed_header_stays_on_one_line() -> None:
    assert keyless._header("a\r\n b: c\nd") == "a b: cd"


def test_stream_arrives_before_the_upstream_finishes(fake: FakeServer, proxy: Any) -> None:
    response = _call(proxy, "/v1/stream")
    assert response.read1(1024) == b"data: first\n\n"
    fake.release_stream.set()
    assert response.read() == b"data: last\n\n"


def test_truncated_stream_is_not_passed_off_as_complete(proxy: Any) -> None:
    response = _call(proxy, "/v1/truncated")
    with pytest.raises(Exception, match="IncompleteRead"):
        response.read()


@pytest.mark.parametrize(
    "path", ["/", "/v2/messages", "/v1/../admin", "/v1/%2e%2e/admin", "/v1/oauth/token"]
)
def test_other_paths_are_not_forwarded(fake: FakeServer, proxy: Any, path: str) -> None:
    with pytest.raises(HTTPError) as caught:
        _call(proxy, path)
    assert caught.value.code == 404
    assert fake.requests == []


def test_listens_on_loopback_only(proxy: Any) -> None:
    assert proxy.server_address[0] == "127.0.0.1"


def test_upstream_defaults_to_the_anthropic_api() -> None:
    assert keyless.UPSTREAM == "https://api.anthropic.com"


def _check(env: dict[str, str], tmp_path: Path) -> str:
    output = tmp_path / "github_output"
    code = keyless.check(child_environ({**env, "GITHUB_OUTPUT": str(output)}))
    assert code == 0
    return output.read_text(encoding="utf-8")


def test_check_chooses_keyless_when_the_exchange_works(
    fake: FakeServer, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    assert _check(_env(fake), tmp_path) == "route=keyless\n"
    assert "route: keyless" in capfd.readouterr().out


def test_refused_exchange_falls_back_without_echoing_the_body(
    fake: FakeServer, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    fake.refuse_exchange = True
    assert _check(_env(fake), tmp_path) == "route=1password\n"
    out = capfd.readouterr().out
    assert "::warning::Anthropic sign-in route: 1Password API key" in out
    assert "HTTP 401" in out
    assert "echo" not in out


def test_unset_variables_fall_back_without_any_request(
    fake: FakeServer, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    env = {**_env(fake), "ANTHROPIC_FEDERATION_RULE_ID": ""}
    assert _check(env, tmp_path) == "route=1password\n"
    assert "ANTHROPIC_FEDERATION_RULE_ID unset" in capfd.readouterr().out
    assert fake.identities == 0


CHILD = """
import os, sys
import anthropic
from athenaeum.provider import build_llm_client

assert os.environ["ANTHROPIC_API_KEY"] == "keyless-placeholder"
assert not [n for n in os.environ if n.startswith("ACTIONS_ID_TOKEN")]
client = build_llm_client(None, aspect="compile")
request = dict(model="claude-haiku-4-5", max_tokens=8,
               messages=[{"role": "user", "content": "private prompt"}])
print("plain", client.messages.create(**request).content[0].text)
sdk = anthropic.Anthropic()
with sdk.messages.stream(**request) as stream:
    print("streamed", stream.get_final_text())
print("batch", [r.result.type for r in sdk.messages.batches.results("msgbatch_1")])
sys.exit(3)
"""


def _run_wrapper(fake: FakeServer, *command: str) -> subprocess.CompletedProcess[str]:
    launcher = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('k', {str(SCRIPT)!r})\n"
        "k = importlib.util.module_from_spec(spec); spec.loader.exec_module(k)\n"
        f"k.UPSTREAM = {fake.url!r}\n"
        "sys.exit(k.main(sys.argv[1:]))\n"
    )
    base = child_environ(
        {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "ATHENAEUM_"))}
    )
    return subprocess.run(
        [sys.executable, "-c", launcher, "run", "--", *command],
        env=child_environ({**base, **_env(fake)}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_sdk_calls_work_through_run_and_nothing_secret_is_printed(fake: FakeServer) -> None:
    done = _run_wrapper(fake, sys.executable, "-c", CHILD)
    assert done.returncode == 3, done.stdout + done.stderr
    for expected in ("plain ok", "streamed ok", "batch ['succeeded']"):
        assert expected in done.stdout
    assert {r["headers"]["authorization"] for r in fake.requests} == {"Bearer fake-access-1"}

    lines = (done.stdout + done.stderr).splitlines()
    assert "::add-mask::fake-identity-1" in lines
    assert "::add-mask::fake-access-1" in lines
    rest = "\n".join(line for line in lines if not line.startswith("::add-mask::"))
    for secret in ("fake-identity", "fake-access", "fake-runner-token", "private prompt"):
        assert secret not in rest


def test_run_fails_clearly_when_the_exchange_is_refused(fake: FakeServer) -> None:
    fake.refuse_exchange = True
    done = _run_wrapper(fake, sys.executable, "-c", "print('should not run')")
    assert done.returncode == 1
    assert "::error::Keyless Anthropic sign-in failed" in done.stdout
    assert "should not run" not in done.stdout


def _jobs() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def test_only_the_paid_jobs_may_request_an_identity_token() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        expected = {"contents": "read", "id-token": "write"} if name in PAID_JOBS else None
        assert job.get("permissions") == expected, name


@pytest.mark.parametrize("name", PAID_JOBS)
def test_the_stored_key_is_loaded_only_when_keyless_is_not_chosen(name: str) -> None:
    steps = _jobs()[name]["steps"]
    ids = [step.get("id") for step in steps]
    assert ids.index("auth") < ids.index("op-key")
    auth, load = steps[ids.index("auth")], steps[ids.index("op-key")]
    assert auth["continue-on-error"] is True
    assert load["if"] == "steps.auth.outputs.route != 'keyless'"
    run = [s for s in steps if "SIGN_IN_ROUTE" in s.get("env", {})]
    assert len(run) == 1
    assert '"${LAUNCH[@]}" ' in run[0]["run"]
    not_passed_on = sorted(set(auth["env"]) - set(run[0]["env"]))
    assert not_passed_on == []
    assert all(value.startswith("${{ vars.") for value in auth["env"].values())


def test_embedding_suite_gets_nothing_new() -> None:
    text = json.dumps(_jobs()["embedding-suite"])
    assert "ANTHROPIC" not in text
    assert "anthropic_keyless" not in text
