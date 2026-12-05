<!-- SPDX-License-Identifier: Apache-2.0 -->

# Remote mode end-to-end smoke on a public host with a hosted OIDC provider, 2026-12-04

Closes athenaeum#2389 (epic athenaeum#2199). Result: **PASS on every acceptance check.**
The run also produced six findings against the remote deployment guide
([Remote mode](../guides/remote.md)) and the provider setup it implies. They are listed
under [Findings](#findings).

This is the public-host half of the smoke test. The local half
([remote-mode-local-oidc-smoke-2026-11-18.md](remote-mode-local-oidc-smoke-2026-11-18.md))
used a private CA, a self-hosted provider and a scripted client. This run replaces all
three with real ones:

- a publicly trusted certificate on a public hostname;
- a hosted OIDC provider tenant;
- MCP Inspector, plus one hosted remote MCP client (a Claude.ai custom connector) calling
  from the provider's own network.

The operator was present for the run, set up the tenant, and typed every sign-in and
password.

## Environment

No hostnames, tenant names, account identifiers, client ids or tokens are recorded here.

| Item | Value |
| --- | --- |
| athenaeum | 0.33.0, the operator's deploy install (not a fresh venv), Python 3.14.2 |
| fastmcp | 4.1.2 |
| Host | the operator's Mac. `athenaeum serve` bound `127.0.0.1:8000` only, as the guide recommends |
| Public route and TLS | a Cloudflare quick tunnel (`cloudflared tunnel --url http://127.0.0.1:8000`, cloudflared 2026.1.2). It gave a random, ephemeral public hostname with an edge-terminated, publicly trusted certificate. There was no WAF rule, no bot setting and no Cloudflare account |
| Identity provider | Auth0, a hosted OIDC provider, on a new free development tenant created for this run. It is named because several findings are specific to its behaviour |
| Provider configuration | one API whose identifier is the public resource URL (`https://<host>/mcp`), signed RS256, with the permissions `athenaeum:read` and `athenaeum:write`. Dynamic client registration was on for the run. The database connection was promoted to domain level so third-party clients can use it. Public sign-up was off |
| Users | two users in the tenant's database connection, created in the dashboard: one on the allowlist (matched by `sub`), one not |
| Corpus | a throwaway store in a scratch directory (`athenaeum init`, then `athenaeum reindex --full`, FTS5): four invented wiki pages and one invented excluded-surface contact record. The pages were a person and a company marked `access: open`, a project tagged `audience: [ops]`, and one `access: confidential` page. The contact record held an email and a phone number, with `pii` routed to `excluded` exactly as in `tests/test_mcp_remote_profile.py` |
| Serve flags | the guide's "equivalent as flags" block verbatim, with `--audience ops`, `--auth-allowed-identities` set to the allowlisted user's `sub`, an explicit `--cache-dir`, and `--auth-issuer` set to the issuer copied from the tenant's discovery document |
| Clients | MCP Inspector 2.13.0 (`npx @modelcontextprotocol/inspector`) in a browser, and a Claude.ai custom connector with no pre-registered client id (it registered itself through DCR) |

Teardown: the server, the tunnel and Inspector were stopped. Afterwards nothing listened on
the server or Inspector ports, and the public hostname answered Cloudflare's `530`. The
scratch corpus lives only in a session scratch directory. Tenant cleanup is recorded under
[Teardown](#teardown).

## Results per acceptance criterion

| Check | Result | Evidence |
| --- | --- | --- |
| Startup lines are what the guide promises | **PASS** | `[auth]` named the issuer, the public resource as audience, 1 allowed identity, both scopes, and the JWKS URL as `(discovered)`. `[audit]` named the log path. `[remote-policy]` listed `resolve_merge, resolve_question, review_audit_item` as not served. `[transport]` showed streamable HTTP on `127.0.0.1:8000/mcp`, with `Host/Origin guard: off (bearer-token auth configured)` |
| Unauthenticated `tools/list` gets `401` with `WWW-Authenticate` | **PASS** | through the public hostname: `HTTP/2 401`, `www-authenticate: Bearer scope="athenaeum:read athenaeum:write", resource_metadata="https://<host>/.well-known/oauth-protected-resource/mcp"`. A bare `GET /mcp` is also `401` |
| RFC 9728 metadata resolves through the proxy | **PASS** | the path-scoped URL returned the guide's JSON exactly: the resource, the provider issuer as `authorization_servers`, both scopes, `bearer_methods_supported: ["header"]` and `resource_name: "athenaeum"`. The bare `/.well-known/oauth-protected-resource` was `404`, as the guide says |
| Provider discovery meets the guide's requirements | **PASS** | the tenant's `openid-configuration` advertises `S256`, a `registration_endpoint`, a `jwks_uri` with RS256, and the `openid` and `email` scopes. `/.well-known/oauth-authorization-server` is also served. The issuer ends in `/`, and athenaeum matched it byte for byte with no trailing-slash trouble |
| MCP Inspector completes the OAuth flow and lists tools | **PASS**, after finding 1 | Inspector registered itself (DCR), then ran authorization code + PKCE `S256` with `resource=https://<host>/mcp` and no `audience` parameter. It exchanged the code and listed 15 tools over the tunnel |
| Remote profile hides `resolve_question`, `resolve_merge`, `review_audit_item` | **PASS** | none of the three is in Inspector's tool list. See finding 6 for the fifteenth tool |
| One remote MCP client completes the flow | **PASS**, after finding 1 | a Claude.ai custom connector, given only the public URL, registered itself through DCR. Its authorization request carried PKCE `S256`, `resource=` and `prompt=consent`, with no `audience`. After the grant from finding 1 it connected, and a chat in Claude.ai recalled the invented corpus through it. The audit log recorded the call under a second client id for the same allowlisted `sub` |
| A token for an identity not on the allowlist gets `401` | **PASS** | the second user signed in through Inspector, and the provider issued a token (token endpoint `200`). athenaeum answered `401` with `invalid_token`. The audit log recorded `outcome: refused`, `reason: identity_not_allowlisted`, and Inspector fell back to "re-authentication required" |
| `recall` returns results from the invented corpus | **PASS** | `recall("kiln calibration")` returned the three `ops`-visible pages. The `confidential` page did not appear |
| `recall(include_sensitive=True)` returns no excluded values | **PASS** | the result rendered the person page and the `Sensitive reads withheld` notice. Neither the invented email nor the invented phone number appeared. No owner-process control was run this time; the local run's control showed the same corpus shape returning both values when unpinned |
| One `remember` lands under the remote source with host-neutral provenance | **PASS** | written via Inspector to `raw/remote-session/<timestamp>-<id>.md` with `source: remote:inferred` (not `claude:inferred`) and `audience: [ops]`. The tool returned a relative path, `Saved to raw/remote-session/...`, not an absolute server path (compare the local run's finding 4, athenaeum#2781) |
| A remote `remember` is recallable in the same session | **PASS** | an immediate `recall` from the same remote caller under `--audience ops` returned the new note as an `[uncompiled]` hit, and so did the later Claude.ai call. This is the claim the local run found false (its finding 2, athenaeum#2779); it now holds |
| First-call latency from a cold process | **Measured** | see below |
| Findings summarized on athenaeum#2199 | **Done** | a summary comment was posted on the epic |

### Cold-process latency

For each of three runs, a script killed the server, started a fresh `athenaeum serve`, and
polled the **public** hostname until it answered `401`. Each poll is a full TLS round trip
through the Cloudflare edge to the tunnel connector and back to loopback.

| Run | spawn to public `401` | warm unauthenticated round trip afterwards |
| --- | --- | --- |
| 1 | 1.41 s | 0.044 s |
| 2 | 0.93 s | 0.051 s |
| 3 | 0.87 s | 0.049 s |

Next, a fourth fresh process was started and Inspector reconnected to it with its stored
token. Inspector's network panel showed these timings from the browser, through the edge:

- the first authenticated request, MCP `initialize`, which includes JWT verification: **169 ms**;
- the following list calls: 178 to 183 ms each.

No run measured spawn to first authenticated call end to end. On run 4 the `initialize`
arrived about 13 s after the process was ready, and after it had already answered
unauthenticated polls, so it may not be fully cold. Adding the separately measured figures
gives roughly **1.0 to 1.6 s** from spawn to a first authenticated answer over the public
path. That is an estimate, not a measurement, and either way it is far inside the edge's roughly 125-second read timeout
and any client deadline seen here. The key set is fetched once at startup, so the provider
round trip sits inside the spawn-to-`401` figure. As in the local run, the corpus is four
pages on FTS5, so these numbers bound process start and the network path, not search over a
large store.

## Findings

They are filed under epic athenaeum#3687: findings 1 to 3 as athenaeum#3688, finding 4 as
athenaeum#3689, finding 5 as athenaeum#3690 and finding 6 as athenaeum#3691. Each is a bug
or a gap against the guide, found by following it. Findings 1 and 4 changed how the run had to proceed; the others did
not.

1. **With Auth0, DCR alone does not let a self-registered client get a token.** The API was
   set to "user-delegated access: All apps allowed", yet every client created by dynamic
   registration was refused at `/authorize`:

   ```text
   invalid_request: Client "<id>" is not authorized to access resource server "https://<host>/mcp"
   ```

   Auth0 classes DCR clients as third-party. The API's Application Access tab listed each one
   with 0 of 2 permissions until an operator granted both scopes to that specific client.
   Each new registration needed the grant again. That came to three clients in this run:
   Inspector, Inspector again after its OAuth state was cleared, and Claude.ai, which
   registered a fresh client on each connect attempt and left one orphan.

   So against Auth0, "the host registers itself" still needs a console action per client.
   The guide's provider requirements present DCR as sufficient on its own; they should say
   that a provider may also require a per-client grant to the API. Auth0's "Always grant all
   permissions" option was not tried.
2. **The resource-to-audience mapping depends on a tenant setting, and the default did not
   match the provider's own description.** Auth0 keys tokens on its own `audience`
   parameter. RFC 8707 `resource`, which every client in this run sent (none sent
   `audience`), works only when the tenant's "Resource Parameter Compatibility Profile" is
   on. The setting's help text calls "disabled" the default, but this newly created tenant
   had it on already, and that is why the flow worked. A tenant that has it off would issue
   tokens athenaeum rejects, with a rejection that looks like a bad signature (the guide
   says this happens). The guide could name the setting as an example.
3. **Auth0 shows a third-party client a consent screen, and its plain logout refuses to run
   for one.** Every DCR client got a consent screen (`prompt=consent` was also sent).
   Getting a second identity into the same browser needed an explicit logout.
   `/v2/logout` on its own failed with `This endpoint is not available for third-party
   clients`, because the session belonged to a DCR client. It worked when given the tenant's
   first-party application as `client_id`. This affects anyone testing the allowlist with a
   second identity. It is not an athenaeum bug.
4. **A server restart drops every MCP session, and the guide does not say so.** After the
   server was restarted under Inspector, the next call failed with `Session not found`
   (JSON-RPC `-32600`). Inspector did not re-initialize by itself; disconnecting and
   reconnecting fixed it, and the stored token was still accepted. A scheduled restart, or
   the launchd job restarting the process, will interrupt connected remote sessions. The
   guide should say so and say what clients are expected to do.

   **Follow-up measurement (unknown session id).** A local `athenaeum serve --transport
   http` (athenaeum 0.33.0 source tree, fastmcp 4.1.2, mcp 2.3.0, unauthenticated on
   loopback, throwaway store) was sent a `POST /mcp` with `Accept: application/json,
   text/event-stream`, `Content-Type: application/json` and a made-up `Mcp-Session-Id`.
   It answered **`404 Not Found`** with body
   `{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Session not found"}}`.
   A `GET` and a `DELETE` with the same unknown id gave the same `404` and body, and an
   `initialize` with no session id gave `200` and a new `mcp-session-id`. That is the
   status the MCP streamable HTTP transport specifies for an unknown session, so no
   server change is needed; the guide now says what clients are expected to do. The
   behaviour is pinned by `tests/test_serve_unknown_session.py`.
5. **Behind cloudflared, the origin's access log does show a client address.** The guide's
   tunnel section says the origin "has no meaningful access log and no client address to
   attribute". In this run uvicorn's access line recorded a public, non-loopback address for
   each `POST /mcp`, presumably from the forwarded headers cloudflared adds, which uvicorn
   trusts from `127.0.0.1` by default. Whether that address is the true caller's was not
   checked. Either way the guide's claim is wrong for this setup, and the presence of a
   caller address in a log is worth stating rather than denying.

   *Follow-up, 2026-12-05 (athenaeum#3690).* The address is the real caller's: the one that
   connected to Cloudflare's edge. A live quick-tunnel reproduction (cloudflared 2026.12.0,
   uvicorn 0.55.0, default settings) showed the edge sending `X-Forwarded-For` and
   `CF-Connecting-IP` with the client's egress address, and cloudflared passing them on
   unchanged. uvicorn's `ProxyHeadersMiddleware` trusts loopback peers and takes the
   rightmost untrusted `X-Forwarded-For` entry, so a client-supplied `X-Forwarded-For`
   was ignored (the edge appends the real address last). Starting the server with
   `FORWARDED_ALLOW_IPS=""` logged `127.0.0.1` instead. The uvicorn half was re-checked
   without a tunnel against uvicorn 0.52.0 (CI's pin): a request from loopback carrying
   `X-Forwarded-For: 6.6.6.6,198.51.100.7` logged `198.51.100.7`, and with
   `FORWARDED_ALLOW_IPS=""` it logged `127.0.0.1` with scheme `http`. For a hosted
   connector the logged address is presumably the host's egress, not the end user's; that
   was not checked. The guide's tunnel section now says this.
6. **The remote profile serves a third queue-adding tool, `set_capture_rule`.** The tool
   list had 15 entries, where the local run on 0.26.3 had 14. The code comment and the guide
   describe exactly two mutators left on (`remember`, `raise_decision`). Over HTTP
   `set_capture_rule` only files a relevance-policy proposal into the decision queue, and
   the operator approves or rejects it, so it adds to the queue just as the other two do. It
   should be named alongside them. It was not exercised in this run.

Not defects, but worth knowing:

- The audit record for a recall hit on an uncompiled raw note carries `—` as its page uid.
- The audit record for a refused call carries no `tool` name, since the refusal happens
  before dispatch. It does carry `outcome: refused` and the reason.
- No startup request to PyPI appeared in this run's logs, unlike the local run. The deploy
  install's fastmcp version cache was presumably warm (the guide documents the 12-hour
  cache). It was not investigated.

## What this run does not prove

- **Edge rules.** The quick tunnel had no WAF path rule and no bot setting. The guide's
  tunnel sections 3 to 5 (bot challenges, a `403` at the edge, edge login layers) were not
  exercised, and neither was a named tunnel on an owned domain.
- **ChatGPT, or any connector other than Claude.ai.** That is athenaeum#2200.
- **CIMD.** The tenant offers Client ID Metadata Document registration, but it was off, and
  neither client used it.
- **Scope enforcement.** Every client was granted and requested both scopes. No token
  lacking `athenaeum:write` was tried against `remember`.
- **Token expiry, refresh and key rotation** in a running process.
- **An off-network vantage point for the `curl` checks.** The unauthenticated checks went
  through the public edge, but from the serving host itself. The Claude.ai connector is the
  real off-network caller in this run.
- **Production-shaped latency.** Four pages, FTS5, one or two clients.
- **`set_capture_rule` over HTTP** (finding 6) was not called.

## Teardown

- The server, the tunnel and Inspector were stopped, and nothing remained listening.
- Dynamic client registration was turned off again at the end of the run. The tenant's
  discovery document no longer advertises a `registration_endpoint`.
- The tenant was created for this run. The operator decides whether to delete it, or to
  remove the API, both users and the DCR clients, one of them an orphan. The Claude.ai
  connector is removed on the Claude.ai side.

## Recommendation

Close athenaeum#2389. Every acceptance check passed on a real public host with a real
public certificate, a hosted OIDC provider and a hosted remote client. Two claims the local
run found false now hold: same-session recall of a remote write, and no server path
returned by `remember`.

File the six findings as guide fixes. Findings 1, 2 and 4 matter most to a first-time
operator. Without them, an operator following the guide with Auth0 hits an authorization
error whose cause the guide does not mention.
