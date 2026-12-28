# SPDX-License-Identifier: Apache-2.0
"""FastMCP wiring for athenaeum's OAuth 2.1 resource-server mode (issue athenaeum#2384).

:mod:`athenaeum.access.serve_auth` owns the resolved SHAPE of the four
``serve.auth.*`` pins and every decision that can be made without a web
framework. This module owns the other half: turning a
:class:`~athenaeum.access.serve_auth.ServeAuth` into the live FastMCP objects that
verify a bearer token and serve RFC 9728 protected resource metadata. The
split is deliberate and matches :mod:`athenaeum.remote_policy` /
:mod:`athenaeum.mcp_server` — the policy module stays stdlib-only and
unit-testable, and the ``fastmcp`` import is confined to the presentation
layer that already depends on it.

Two FastMCP behaviours are overridden here, each for one acceptance criterion:

1. **The audience is the process pin, not the mount path.** FastMCP derives
   the advertised resource URL by appending the MCP endpoint's path to the
   provider's ``base_url``, so a default build would advertise
   ``<resource>/mcp`` while verifying tokens against ``<resource>`` — two
   different audiences for one process. :class:`_PinnedResourceAuthProvider`
   returns ``serve.auth.resource`` verbatim instead, which makes the verified
   audience, the advertised ``resource``, and the metadata URL in the
   ``WWW-Authenticate`` challenge one value by construction rather than by
   three settings agreeing.
2. **The identity allowlist runs after, and only after, the token verifies.**
   :class:`_IdentityAllowlistVerifier` subclasses FastMCP's ``JWTVerifier``
   rather than wrapping it, so signature / ``iss`` / ``aud`` are all
   decided by the library's own code path and the allowlist is a strictly
   ADDITIONAL narrowing on top. A non-allowlisted identity returns ``None``
   exactly as a bad signature does, which is what makes it a 401 carrying the
   same ``WWW-Authenticate`` challenge rather than a distinguishable 403 — a
   caller must not be able to probe which subjects are on an operator's
   allowlist.

**No token is ever logged, formatted or returned by anything here.** The
rejection path logs the ``sub`` claim it refused, which is an identifier the
operator put in their own configuration, never the credential that carried
it. FastMCP's own verifier was checked for the same property: every one of
its rejection messages names the derived ``client_id`` and the expected
value, never the token, including the ``ValueError`` path that formats a
malformed-token exception.
``tests/test_mcp_oauth_resource_server.py::TestTokensNeverReachLogs`` is the
standing guard on that, across both a failed and a successful call.

Layering: L5 — presentation, peer of :mod:`athenaeum.mcp_server`. Imports
``fastmcp`` at module scope, so :mod:`athenaeum.mcp_server` imports THIS
module function-locally (from ``create_server``) and the ``fastmcp``
dependency stays optional for every non-serve code path.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp.server.auth import RemoteAuthProvider
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.middleware import Middleware
from pydantic import AnyHttpUrl

from athenaeum.access import SIGNING_ALGORITHM, ServeAuth

if TYPE_CHECKING:  # pragma: no cover - typing only
    from fastmcp.server.auth import AccessToken

logger = logging.getLogger(__name__)


class _IdentityAllowlistVerifier(JWTVerifier):
    """A ``JWTVerifier`` that additionally requires an allowlisted identity.

    Subclassed, not composed: ``RemoteAuthProvider`` reads
    ``token_verifier.required_scopes`` and ``scopes_supported`` off whatever
    it is handed, and FastMCP's JWKS cache, refresh lock and claim extraction
    are all behaviour worth inheriting rather than re-deriving. The override
    is three lines on top of the library's result.

    *audit_log_path* (issue athenaeum#2603) is this process's resolved
    ``serve.audit_log`` location, or ``None`` when no audit record should be
    written (every caller outside ``create_server``'s HTTP+auth wiring).
    When set, a refusal from EITHER branch below -- a token that fails
    ``JWTVerifier``'s own signature/issuer/audience/expiry checks, or a
    verified token whose identity is not on the allowlist -- appends one
    ``outcome: "refused"`` line. This is the ONE place either refusal can be
    attributed at all: both happen before any tool is named, strictly
    upstream of ``mcp_server._guarded`` (the dispatch point
    ``docs/guides/remote.md`` and this module's own audit-log wiring
    otherwise rely on exclusively), so there is no tool-name field to
    populate and none is written.
    """

    def __init__(
        self,
        serve_auth: ServeAuth,
        *,
        audit_log_path: Path | None = None,
        **kwargs: Any,
    ) -> None:
        # fastmcp >= 4.2 ships its own refresh throttle (constructor keyword
        # ``jwks_refresh_interval``, default 30 s) layered above
        # ``_fetch_jwks``. Hand it the configured interval when the installed
        # release accepts it, so the two throttles agree instead of the
        # library's default silently overriding ``serve.auth.
        # jwks_refetch_interval``; older releases (the 4.0.x lock) have no
        # such keyword and rely on the override below alone.
        if "jwks_refresh_interval" in inspect.signature(JWTVerifier.__init__).parameters:
            kwargs.setdefault("jwks_refresh_interval", float(serve_auth.jwks_refetch_interval))
        super().__init__(**kwargs)
        self._serve_auth = serve_auth
        self._audit_log_path = audit_log_path
        # Monotonic time of the last key-set fetch this process allowed.
        self._last_jwks_fetch: float | None = None

    async def _fetch_jwks(self) -> dict[str, Any]:
        """FastMCP's key-set fetch, but at most one fetch per interval.

        FastMCP 4.0.x refetches the key set for EVERY token whose ``kid`` is
        not in the cache, so an unauthenticated caller can make this server
        hammer the issuer's key endpoint (athenaeum#2601). The throttle sits on
        the FETCH, not on the key lookup: ``_get_jwks_key`` only reaches here
        on a cache miss (empty cache, TTL expiry, unknown ``kid``), so a cache
        hit is never throttled and this override needs no knowledge of how the
        library timestamps its cache (fastmcp 4.2 moved that clock from
        ``time.time`` to ``time.monotonic``). A fetch inside
        ``serve.auth.jwks_refetch_interval`` seconds of the last allowed one is
        refused with ``ValueError`` -- which FastMCP turns into a rejected
        token -- and no request is made. The interval counts from the last
        ATTEMPT, so a failing key endpoint is also hit at most once per
        interval; ``0`` disables the throttle.
        """
        now = time.monotonic()
        interval = self._serve_auth.jwks_refetch_interval
        if self._last_jwks_fetch is not None and now - self._last_jwks_fetch < interval:
            logger.warning(
                "Bearer token rejected: signing key not in the cached key set and "
                "the key set was already fetched within the last %d s "
                "(serve.auth.jwks_refetch_interval)",
                interval,
            )
            raise ValueError("Signing key not in the cached key set; refetch throttled")
        self._last_jwks_fetch = now
        return await super()._fetch_jwks()

    def _record_refusal(self, *, reason: str, claims: Mapping[str, Any] | None) -> None:
        """Append one ``refused`` audit record, swallowing an OSError.

        Issue athenaeum#2603 review finding (PR athenaeum#2637, MEDIUM): this
        site sits one layer further out than ``mcp_server._guarded``'s own
        write -- the caller here is Starlette's ``AuthenticationMiddleware``,
        which catches only ``AuthenticationError``, not a bare ``OSError``.
        Letting a write failure (full disk, a read-only cache directory)
        propagate from here does not fail one request the way it does in
        ``_guarded``; it tears down the whole ASGI session-manager task
        group (verified empirically: an unhandled ``OSError`` here raises
        as an ``ExceptionGroup`` out of the streamable-HTTP lifespan).

        Swallowing it here is NOT the "fail-open" this issue's review
        explicitly rules out: fail-open would mean an UNAUDITED call is
        allowed to SUCCEED. This call was ALREADY going to be refused --
        both callers below return ``None`` (deny) immediately after this
        method returns, regardless of whether the write succeeded. There is
        no tool to run and no data to disclose either way, so there is
        nothing a dropped record here could let through. The audit
        COMPLETENESS guarantee narrows by exactly one case (a refusal that
        could not be written is not retried or escalated), which is the
        deliberate, documented, loud-logged trade-off against the
        alternative -- a process-visible crash -- for a line that would
        have recorded a denial, not a disclosure.
        """
        if self._audit_log_path is None:
            return
        from athenaeum.access import record_tool_call
        from athenaeum.storage.local import LocalRefusal

        try:
            record_tool_call(
                self._audit_log_path,
                tool_name=None,
                outcome="refused",
                claims=claims,
                reason=reason,
            )
        except (OSError, LocalRefusal):
            # LocalRefusal: the local face refused the append (the log sits in a store
            # location, or has another hard link, athenaeum#3513). The request is
            # refused either way, for the same reason as an OSError above.
            logger.error(
                "Failed to append a remote-audit-log refusal record to %s "
                "(reason=%r): the audit log is unwritable (full disk, "
                "permissions, or a read-only path). The request is still "
                "refused -- this only means the refusal itself went "
                "unrecorded.",
                self._audit_log_path,
                reason,
                exc_info=True,
            )

    async def verify_token(self, token: str) -> AccessToken | None:
        """Verify *token*, then require sound time claims and an allowlisted identity.

        Time claims (athenaeum#2599): ``exp`` is required, ``nbf`` / ``iat``
        may not be later than now plus ``serve.auth.clock_leeway``, and an
        optional ``serve.auth.max_token_lifetime`` caps the validity window.

        Returns ``None`` — indistinguishable from an invalid token, by design
        — when the verified claims present no allowlisted ``sub`` or verified
        email. A caller must not be able to tell "your signature is fine but
        you are not on the list" from "your signature is wrong": the first
        answer turns the endpoint into an oracle for the operator's allowlist.
        """
        access = await super().verify_token(token)
        if access is None:
            # The token itself is unavailable here (JWTVerifier.load_access_token
            # never returns it on a signature/issuer/audience/expiry failure),
            # and so are its claims -- there is nothing to attribute this
            # refusal to beyond the fact that it happened.
            self._record_refusal(reason="invalid_token", claims=None)
            return None
        # FastMCP checks `exp` only when present and never `nbf`; the time
        # claims are enforced here so the guarantee does not depend on the
        # library (athenaeum#2599). Signature/iss/aud are already verified.
        time_refusal = self._serve_auth.time_claim_refusal(access.claims, time.time())
        if time_refusal is not None:
            self._record_refusal(reason=time_refusal, claims=access.claims)
            logger.warning(
                "Bearer token rejected: subject %r failed the time-claim "
                "check (%s)",
                access.claims.get("sub"),
                time_refusal,
            )
            return None
        identity = self._serve_auth.identity_of(access.claims)
        if identity is None:
            self._record_refusal(reason="identity_not_allowlisted", claims=access.claims)
            # `sub`, never the token. `%r` on a possibly-absent claim rather
            # than `%s` so a missing subject reads as `None` instead of an
            # empty gap in the line.
            logger.warning(
                "Bearer token rejected: subject %r is not in "
                "serve.auth.allowed_identities",
                access.claims.get("sub"),
            )
            return None
        # Issue athenaeum#2602: the client allowlist. Checked AFTER the
        # identity so a stranger's token is still refused as an identity
        # first, and answered with the same bare 401 for the same oracle
        # reason. The log line names the client id the token presented
        # (both claims, since a disagreement between them is itself the
        # refusal), never the token.
        client_refusal = self._serve_auth.client_refusal(access.claims)
        if client_refusal is not None:
            self._record_refusal(reason=client_refusal, claims=access.claims)
            logger.warning(
                "Bearer token rejected: client azp=%r client_id=%r is not in "
                "serve.auth.allowed_clients (%s)",
                access.claims.get("azp"),
                access.claims.get("client_id"),
                client_refusal,
            )
            return None
        # The per-client read-only cap narrows the token's scopes here, at
        # the one place every request passes, so no downstream check can see
        # the write scope for a capped client. `capped_scopes` only removes.
        capped = self._serve_auth.capped_scopes(access.claims, access.scopes)
        if capped != list(access.scopes):
            access = access.model_copy(update={"scopes": capped})
        return access


class _PinnedResourceAuthProvider(RemoteAuthProvider):
    """A ``RemoteAuthProvider`` whose resource URL is the operator's pin.

    ``AuthProvider._get_resource_url`` appends the MCP endpoint path to
    ``base_url``; this returns ``serve.auth.resource`` unchanged for every
    *path*, including ``None``. Everything downstream — the RFC 9728 route's
    own path, the ``resource`` field in its body, and the
    ``resource_metadata=`` parameter FastMCP puts in the ``WWW-Authenticate``
    challenge — is derived from this one method, so overriding it is what
    makes those three agree with the audience the verifier enforces.
    """

    def __init__(self, resource: str, issuer: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._pinned_resource = AnyHttpUrl(resource)
        self._issuer = issuer

    def _get_resource_url(self, path: str | None = None) -> AnyHttpUrl:
        """The pinned resource URL, whatever endpoint path is mounted."""
        return self._pinned_resource

    def get_routes(self, mcp_path: str | None = None) -> list[Any]:
        """FastMCP's routes, with the metadata body carrying the raw issuer.

        The SDK's metadata model types ``authorization_servers`` as
        ``AnyHttpUrl``, which renders a path-less issuer with a trailing slash
        (``https://id.example.net`` -> ``https://id.example.net/``). RFC 8414
        and RFC 9207 compare the issuer as an exact string, and verification
        here already uses it verbatim, so the advertised value must be the
        configured string byte for byte. Each metadata route's response is
        re-rendered with that one field replaced; the status, headers (CORS,
        cache) and every other field are exactly what FastMCP serves.
        """
        routes: list[Any] = super().get_routes(mcp_path)
        for route in routes:
            if str(getattr(route, "path", "")).startswith(
                "/.well-known/oauth-protected-resource"
            ):
                # ``Route.app`` is the ASGI callable Starlette dispatches to
                # (CORS wrapper included); swapping it keeps path, methods and
                # every header the route already carries.
                route.app = self._with_raw_issuer(route.app)
        return routes

    def _with_raw_issuer(self, app: Any) -> Any:
        """Wrap the route's ASGI app, rewriting only its 200 JSON body."""

        async def wrapped(scope: Any, receive: Any, send: Any) -> None:
            start: dict[str, Any] | None = None
            chunks: list[bytes] = []

            async def intercept(message: dict[str, Any]) -> None:
                nonlocal start
                if message["type"] == "http.response.start":
                    start = message
                    return
                if message["type"] != "http.response.body" or start is None:
                    await send(message)
                    return
                # Buffer a (possibly multi-chunk) body so the start message is
                # sent exactly once, with a Content-Length matching what is
                # actually sent.
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body = b"".join(chunks)
                if start["status"] == 200 and body:
                    document = json.loads(body)
                    document["authorization_servers"] = [self._issuer]
                    # Same compact, non-ASCII-escaping form pydantic emits, so
                    # no byte other than the issuer's differs from the SDK's.
                    body = json.dumps(
                        document, separators=(",", ":"), ensure_ascii=False
                    ).encode("utf-8")
                start = {
                    **start,
                    "headers": [
                        (k, str(len(body)).encode() if k.lower() == b"content-length" else v)
                        for k, v in start.get("headers", [])
                    ],
                }
                await send(start)
                await send({"type": "http.response.body", "body": body, "more_body": False})

            # Only the GET document is JSON; a CORS preflight answers 200 with
            # a plain-text body that must pass through untouched.
            await app(scope, receive, intercept if scope.get("method") == "GET" else send)

        return wrapped


class ReadOnlyClientToolFilter(Middleware):
    """Hide write tools from ``tools/list`` for a read-only-capped client.

    Issue athenaeum#2602. Installed by ``create_server`` only when some
    ``serve.auth.allowed_clients`` entry sets ``read_only: true``, so every
    other server's ``tools/list`` stays identical for every token. For a
    capped client, a tool whose ``readOnlyHint`` is not literally ``True``
    is dropped from the listing -- the same fail-closed reading
    :meth:`ServeAuth.required_scope` uses. Listing is a convenience only:
    the call itself is still refused by the scope check whether or not the
    tool was listed.
    """

    def __init__(self, serve_auth: ServeAuth) -> None:
        self._serve_auth = serve_auth

    async def on_list_tools(self, context: Any, call_next: Any) -> Any:
        from fastmcp.server.dependencies import get_access_token

        tools = await call_next(context)
        access = get_access_token()
        if access is None or not self._serve_auth.client_is_read_only(access.claims):
            return tools
        return [
            tool
            for tool in tools
            if tool.annotations is not None and tool.annotations.read_only_hint is True
        ]


def build_auth_provider(
    serve_auth: ServeAuth,
    *,
    jwks_http_client: Any | None = None,
    audit_log_path: Path | None = None,
) -> RemoteAuthProvider:
    """Build the resource-server auth provider for *serve_auth*.

    The returned provider does three things when ``FastMCP`` is constructed
    with it: it verifies every bearer token (JWKS signature, ``iss``, ``aud``
    against the process pin; ``exp`` required, ``nbf``/``iat`` within the clock
    leeway, optional lifetime cap) and narrows to the identity
    allowlist; it serves the RFC 9728 protected resource metadata route; and
    it makes FastMCP answer 401 with a ``WWW-Authenticate`` challenge naming
    that route.

    Scopes are deliberately NOT required at the transport: ``required_scopes``
    stays empty and the read/write distinction is enforced per tool, in
    ``create_server``, from each tool's own ``readOnlyHint`` annotation. A
    transport-level requirement cannot express it — a single required-scope
    list applies to every request alike, so requiring the read scope would
    401 a write-only token and requiring both would 401 a read-only one. Both
    names are still advertised in ``scopes_supported`` and asked for in the
    challenge, so a client knows what to request.

    Args:
        serve_auth: The resolved pins. Never ``None`` — a caller with no auth
            configured must not build a provider at all.
        jwks_http_client: Optional pre-built async HTTP client for the JWKS
            fetch — FastMCP's ``JWTVerifier`` takes one directly, and this
            passes it straight through. Production passes nothing and FastMCP
            opens its own client per fetch; the test suite passes a client
            bound to an in-process ASGI app, which is how
            ``tests/test_mcp_oauth_resource_server.py`` serves a key set with
            no socket open. The CLIENT rather than a transport, deliberately:
            constructing one here would mean importing FastMCP's HTTP library
            into ``src/``, i.e. declaring a runtime dependency athenaeum does
            not otherwise have, for a seam only tests use. The caller owns the
            client's lifecycle — FastMCP does not close a client it was
            handed. It is an operator-side argument on an operator-side
            object, so — like every other serve-time pin — there is nothing a
            remote caller can pass here.
        audit_log_path: issue athenaeum#2603 — this process's resolved
            ``serve.audit_log`` location. ``None`` (default) means no record
            is written for a refusal this verifier makes; ``create_server``
            always passes its own resolved path when *serve_auth* is set, so
            in production this is only ``None`` for a caller that builds a
            provider directly, outside ``create_server``.
    """
    verifier = _IdentityAllowlistVerifier(
        serve_auth,
        audit_log_path=audit_log_path,
        jwks_uri=serve_auth.jwks_uri,
        issuer=serve_auth.issuer,
        audience=serve_auth.resource,
        algorithm=SIGNING_ALGORITHM,
        http_client=jwks_http_client,
    )
    return _PinnedResourceAuthProvider(
        serve_auth.resource,
        serve_auth.issuer,
        token_verifier=verifier,
        authorization_servers=[AnyHttpUrl(serve_auth.issuer)],
        base_url=AnyHttpUrl(serve_auth.resource),
        scopes_supported=serve_auth.scopes_supported,
        challenge_scopes=serve_auth.scopes_supported,
        resource_name="athenaeum",
    )
