**Reference:** [mcp](../modules/mcp.md) · [sensitivity](../modules/sensitivity.md)

# Remote mode: serving athenaeum over HTTPS

> **Experimental.** `athenaeum serve --transport http` and the `serve.auth.*`
> configuration keys are experimental and are not covered by the
> `athenaeum.__all__` semver promise, so their flags, keys and formats may change
> in a minor release.

Remote mode is `athenaeum serve --transport http` behind a TLS reverse proxy, with
an external OIDC authorization server in front of it and the `remote` serve profile
pinned on. It is how a host that cannot launch a local process — ChatGPT, the Grok
apps — reaches a knowledge directory at all.

It is also the configuration with the largest blast radius in this project, so read
[Every recall result is egress](#every-recall-result-is-egress) before you read the
commands.

Throughout, `memory.example.net` is the athenaeum deployment and `id.example.net` is
the authorization server. Both are invented; substitute your own.

## What athenaeum supplies, and what you supply

athenaeum ships one half of remote mode: an **OAuth 2.1 resource server**. It verifies
bearer tokens somebody else issued, pins one audience, enforces an identity allowlist
and a read/write scope split, and serves RFC 9728 protected resource metadata. See
[the MCP surface](../modules/mcp.md#authentication--a-resource-server-only) for the
full mechanism and every refusal it makes.

You supply everything else, and none of it is optional:

| Piece | Who owns it |
|---|---|
| TLS certificate and termination | you — a reverse proxy |
| The DNS name and the host it runs on | you |
| The authorization server (issuance, consent, PKCE, client registration) | you, or a hosted provider |
| Keeping the corpus compiled and indexed | you — a scheduler |
| Deciding which identities may read your memory | you — the allowlist |

athenaeum never issues a token, stores a credential, shows a consent screen or
terminates TLS. If you do not already run an authorization server, athenaeum is not
the component that gives you one.

This guide does not cover host-specific connector setup (see
[Other clients and platforms](clients.md)), and it does not cover hosting: no
provider, no image, no IaC. The deployment boundary is deliberate — see
[ChatGPT host and remote mode](../design/host-chatgpt.md) for the reasoning.

## Every recall result is egress

**Every value any tool returns leaves your machine and goes to the remote host
provider.** Not a summary of it, not an embedding of it — the page text itself.
`recall` results, `read_entity` fields, `enumerate_entities` rows, the bodies of
pending questions: all of it crosses into a third party's infrastructure, is
processed by their model, and lands in their logs and their retention policy, not
yours.

Three consequences worth stating in full:

- **Recall into a remote session is an egress event you cannot take back.** Once a
  page has been pushed to a host provider, athenaeum's own erasure cascade has no
  reach into the copies that session created — the provider's transcript, their
  logs, anything a downstream tool wrote from that session's output. This is the
  disclosed gap in [security posture](../design/security-posture.md), not a new one
  remote mode introduces; remote mode is what makes it routine.
- **The `access:` policy is the only thing narrowing what is reachable.** It
  grants each allowlisted login the locations it may read, and the remote caller
  cannot widen it. Everything the policy lets a login read is in scope for egress.
- **Grant each login only what it needs.** The policy is per identity, so two
  callers that should see different subsets get different grants in one policy.

If a class of content must never reach a third-party provider, do not put it behind
a remote server. Leave the content out of every grant in the `access:` policy, or run a separate
store. A narrower prompt is not a control.

## Prerequisites

Before you start, have all of these:

1. **athenaeum installed with the MCP extra**, on the host that will serve —
   see [Install](install.md#i-want-agents-to-write-and-read-memory-through-mcp).
   `--transport http` needs `fastmcp`, which that extra pulls in.
2. **An initialized, compiled knowledge directory** on that host, with a search index
   built: `athenaeum init`, then at least one `athenaeum run` and
   `athenaeum reindex`. A remote host pointed at an unindexed store gets empty
   `recall` results and no error.

   Which index that is depends on your install. The `mcp` extra alone serves
   **FTS5 keyword search**: with `search_backend: vector` (the default) and no
   `chromadb`, both `reindex` and `recall` fall back to FTS5, and the startup check
   looks for the FTS5 index (`wiki-index.db`). Semantic (vector) search needs the
   `vector` extra as well, installed alongside `mcp`; see
   [Install](install.md#i-want-semantic-vector-recall-not-just-keyword-search) and
   [Vector search](vector-search.md).
3. **A DNS name you control**, resolving to the host — `memory.example.net` below.
4. **A TLS certificate** for that name, and a reverse proxy to terminate it.
5. **An OAuth 2.1 / OIDC authorization server** meeting the requirements in the next
   section — `id.example.net` below. A hosted identity provider is the normal answer.
6. **The `sub` or verified email of every identity** that may use the server. There
   is no "anyone my provider vouches for" setting; an empty allowlist is a startup
   error.
7. **git** on the host (`athenaeum init` creates a git repository for the store).
   Slim server images often omit it: `apt-get install git`.
8. **A scheduler** — systemd timers or cron. No Claude Code `SessionStart` hook runs
   on a server, so nothing compiles or reindexes unless you schedule it.
8. **`curl`, or an equivalent, for the verification steps.** This guide checks the
   provider's discovery document and your public endpoints with `curl`, which slim
   server images often lack. Install it, or use Python, which athenaeum already needs:
   `python3 -c "import sys,urllib.request as u; print(u.urlopen(sys.argv[1]).read()[:400].decode())" https://id.example.net/.well-known/openid-configuration`.
   For the status-code check, `urllib.request.urlopen` raises `urllib.error.HTTPError`
   on the refused call; its `.code` is the `401` that `curl` prints.

A loopback dry run first is worth the five minutes, because it separates athenaeum
configuration errors from proxy and provider errors:

```bash
athenaeum serve --path ~/knowledge --transport http --port 8000 --profile remote
```

That binds `127.0.0.1` only and needs no auth block at all. Confirm it starts and
prints its transport line, then stop it and configure the rest.

### The one outbound request at startup

`athenaeum serve --transport http` makes one outbound request when it starts:
`GET https://pypi.org/pypi/fastmcp/json`. It is FastMCP's update check, run while it
prints its startup banner, and it only decides whether to show an "Update available"
box. athenaeum itself makes no request here. It appears in the log as
`INFO httpx2 ... HTTP Request: GET https://pypi.org/pypi/fastmcp/json`. FastMCP caches
the answer under its home directory (`version_cache.json`, 12 hours), so a restart
inside that window sends nothing.

On a host with restricted egress, turn it off with an environment variable on the
serve process (for example `Environment=FASTMCP_CHECK_FOR_UPDATES=off` in the systemd
unit below):

```bash
FASTMCP_CHECK_FOR_UPDATES=off athenaeum serve --path ~/knowledge --transport http --port 8000 --profile remote
```

The value is `off`. `false`, `0` and `no` are not accepted: FastMCP refuses to start
with a validation error. `FASTMCP_SHOW_SERVER_BANNER=false` also stops the request,
because the check runs only when the banner is shown. This was checked against
FastMCP 4.0.11 with a fresh FastMCP home directory: without the variable the log shows
the `GET https://pypi.org/pypi/fastmcp/json` line and a lookup of `pypi.org`; with
`FASTMCP_CHECK_FOR_UPDATES=off` neither appears.

## What your authorization server must provide

A remote MCP host authenticates as a public client against **your** authorization
server. These are the properties it needs from one. Check them in the provider's own
discovery document (`https://id.example.net/.well-known/openid-configuration`)
before you deploy — every one of them fails at connector-registration time or at
first call, not at athenaeum startup.

- **PKCE with `S256`, advertised.** `code_challenge_methods_supported` must contain
  `S256`. A remote host cannot hold a client secret, so proof key for code exchange
  is the only thing binding the authorization code to the client that requested it.
  Advertised matters as much as supported: hosts read the discovery document and
  refuse to register when the method is absent.
- **Client ID metadata documents, or dynamic client registration.** A remote host
  arrives without a pre-registered client id. Either the provider accepts a client
  ID metadata document (a URL the host publishes, which the provider fetches), or it
  supports RFC 7591 dynamic client registration. A provider that only accepts
  hand-registered clients from its own console works only if the host lets you paste
  a client id, and most do not. Registering is not always enough: a provider may also
  require a per-client grant to the API before it issues that client a token for it.
  Auth0 is the worked example (see [Auth0](#auth0-three-things-beyond-the-checklist)).
- **An exact issuer match.** The `iss` claim on every token must equal
  `serve.auth.issuer` byte for byte. A trailing slash, `http` where you configured
  `https`, or a tenant alias instead of the canonical issuer are all total failures,
  not partial ones.
- **The `resource` parameter, mapped to the token audience.** The host sends
  RFC 8707 `resource=https://memory.example.net/mcp` when it requests a token; the
  provider must honour it and put that value in the token's `aud` claim. A provider
  that ignores `resource` and stamps its own default audience issues tokens
  athenaeum rejects, and the rejection looks identical to a bad signature. Auth0 is an
  example: it keys tokens on its own `audience` parameter, and accepts `resource` in its
  place only while the tenant's Resource Parameter Compatibility Profile is on.
- **The `openid` and `email` scopes enabled.** The allowlist matches on `sub`, or on
  `email` — and only when the same token carries `email_verified: true`. Without
  those scopes the token carries nothing to match, and every caller is refused.
- **The two athenaeum scopes issuable.** Register `athenaeum:read` and
  `athenaeum:write` (or whatever you rename them to with `serve.auth.scopes`) as
  scopes the provider will grant. A token carrying neither can call nothing.
- **A JSON Web Key Set, signed `RS256`.** athenaeum finds the key set in this order,
  once, at startup: `serve.auth.jwks_uri` if you set it (used verbatim); otherwise the
  `jwks_uri` published by the issuer's discovery metadata
  (`/.well-known/oauth-authorization-server`, then `/.well-known/openid-configuration`);
  otherwise `<issuer>/.well-known/jwks.json`. `RS256` is the only accepted algorithm and
  is not configurable.

Where an issuer publishes its keys varies by provider and by tenant, so do not assume the
default. If the issuer serves discovery metadata, athenaeum uses it, and **refuses to
start** if that metadata names an issuer other than the one you configured. If discovery
is unreachable or carries no `jwks_uri`, athenaeum falls back to the derived path, so an
issuer without discovery metadata that keeps its keys elsewhere needs `serve.auth.jwks_uri`
set explicitly. The `[auth]` startup line says which URL was chosen and how (`configured`,
`discovered` or `derived`). To check it yourself:

```bash
curl -fsS https://id.example.net/.well-known/openid-configuration | head -c 400
```

A 404 there is not fatal: set `serve.auth.jwks_uri` to the key set URL your provider
documents. A wrong location shows up as every token being rejected.

A token signed with a `kid` athenaeum has not cached triggers a key-set refetch, but at
most one per `serve.auth.jwks_refetch_interval` seconds (default 60; `0` disables the
limit). Further unknown-`kid` tokens inside the interval are refused without a fetch, so
an unauthenticated caller cannot make the server hammer your provider's key endpoint. A
newly rotated key is picked up on the first token that carries it once the interval has
passed.

### Auth0: three things beyond the checklist

Auth0 was the provider in the public-host smoke test of this guide
([report](../measurements/remote-mode-public-host-smoke-2026-12-04.md)). With the
checklist above satisfied, three Auth0 behaviours still stopped a first-time setup. They
are Auth0's, not athenaeum's, and other providers may differ.

- **Each client registered by DCR needs its own grant to the API.** Auth0 treats clients
  created by dynamic client registration as third-party. With the API set to
  "user-delegated access: All apps allowed", every such client was still refused at
  `/authorize`, with `Client "<id>" is not authorized to access resource server`. The fix
  that worked was granting both `athenaeum:read` and `athenaeum:write` to that client in
  the API's **Application Access** tab, where each new client listed 0 permissions. A
  host that registers a fresh client on each connect attempt (Claude.ai did) needs the
  grant again after every registration, and a failed first try leaves an unused client
  behind. This guide does not say whether an Auth0 setting removes the per-client step;
  that was not tested.
- **The Resource Parameter Compatibility Profile must be on.** None of the clients in the
  test sent `audience`; all sent only `resource`. That works only while this tenant
  setting is on. It was on in the new tenant used for the test, although Auth0's help text
  calls "disabled" the default, so read the setting rather than assume it. With it off,
  tokens carry the wrong audience and athenaeum rejects them as described under
  "The `resource` parameter" above.
- **Third-party clients get a consent screen, and plain logout refuses them.** Every DCR
  client showed a consent screen. Auth0's `/v2/logout` called without a `client_id`
  failed with `This endpoint is not available for third-party clients`; it worked when
  given the `client_id` of a first-party application in the tenant. This matters when you
  test the allowlist with a second identity in the same browser, because you must log the
  first identity out first.

## athenaeum's settings

Three blocks matter: the transport, the resource server, and the remote profile. All
three resolve **CLI flag > environment variable > `athenaeum.yaml`**.

```yaml
# ~/knowledge/athenaeum.yaml
serve:
  transport: http
  host: 127.0.0.1          # keep it loopback; the proxy is the only thing exposed
  port: 8000
  profile: remote
  sensitive_reads: off
  auth:
    issuer: https://id.example.net
    resource: https://memory.example.net/mcp
    allowed_identities:
      - ops@example.net
      - 4e6f-operator-subject-id
    scopes:
      read: athenaeum:read
      write: athenaeum:write
    # jwks_uri: https://id.example.net/oauth2/jwks  # optional; skips discovery
    # jwks_refetch_interval: 60                     # seconds; see below
  audit_log: /var/lib/athenaeum/remote-audit.jsonl  # optional; default <cache_dir>/remote-audit.jsonl
```

The equivalent as flags, which is what a service unit carries:

```bash
athenaeum serve --path ~/knowledge \
  --transport http --host 127.0.0.1 --port 8000 --path-prefix /mcp \
  --profile remote --sensitive-reads off \
  --auth-issuer https://id.example.net \
  --auth-resource https://memory.example.net/mcp \
  --auth-allowed-identities ops@example.net \
  --auth-scopes read=athenaeum:read,write=athenaeum:write \
  --audit-log /var/lib/athenaeum/remote-audit.jsonl
```

What each block buys you:

| Setting | Why it is here |
|---|---|
| `serve.transport: http` | The only transport a remote host can reach. Binds a socket; `stdio` does not. |
| `serve.host`, `serve.port` | Keep the bind on loopback and let the proxy be the only listener on a routable address. Configuring an issuer *permits* a routable bind — it does not make one a good idea. |
| `--path-prefix` | The URL path the endpoint is mounted at, default `/mcp`. CLI-only: unlike the three above it has no environment variable and no yaml key. |
| `serve.profile: remote` | Does not serve `resolve_question`, `resolve_merge` or `review_audit_item` — adjudicating your own decision queue is an act, accepted only from a local channel; no process served over HTTP lists one, with or without this profile. `remember`, `raise_decision` and `set_capture_rule` stay on. All three only add to your queue: `set_capture_rule` over HTTP files a relevance-policy proposal into the decision queue for you to approve or reject, and never edits the policy itself. All remote callers together can file 200 such proposals a day (UTC). A proposal is listed only on the computer that holds the store, and for a signed-in caller with the right `manage-policy`. Under an `access:` policy, staying on is not the same as being allowed: `remember` needs `write`, while `raise_decision` and `set_capture_rule` write into the wiki and need `compile`, so a caller without `compile` is refused both. A remote agent contributing memories is the point. |
| `serve.sensitive_reads: off` | Withholds every off-corpus excluded value. The `remote` profile already pins this; setting it explicitly documents the intent. |
| `access:` | Required under `--transport http --profile remote` (a config with no `access:` policy is refused at startup). Decides which locations each allowlisted login may read; the caller cannot widen it. See [Moving to an access policy](access-migration.md). |
| `serve.auth.issuer` | Whose signatures this server trusts. Setting it is also what lifts the non-loopback bind refusal — the same act that makes every request carry a verified token. |
| `serve.auth.resource` | The one audience this process serves, and the `resource` value the host must request. |
| `serve.auth.allowed_identities` | `sub` values, or issuer-verified emails. Never empty. |
| `serve.auth.allowed_clients` | Optional. The apps allowed to connect, by the `azp` / `client_id` their tokens carry; `read_only: true` on an entry keeps that app from writing. Worth setting when your provider allows dynamic client registration. yaml only. |
| `serve.auth.scopes` | Rename the read/write pair to scopes your provider actually issues. |
| `serve.audit_log` | Where the per-call audit log lands (see [The per-call audit log](#the-per-call-audit-log)). Optional; defaults under the cache directory. Only written with `serve.auth.*` configured. |

`serve.sensitive_reads` was named `serve.excluded_fields`, with the flag `--excluded-fields` and the environment variable `ATHENAEUM_SERVE_EXCLUDED_FIELDS`. The flag, the environment variable and the yaml key are all refused (`athenaeum serve` refuses to start while the environment variable or the yaml key is set, and the flag is rejected with the replacement named), so rename each to `serve.sensitive_reads`, `--sensitive-reads` or `ATHENAEUM_SERVE_SENSITIVE_READS`.

`serve.auth.issuer`, `serve.auth.resource` and `serve.auth.allowed_identities` are a
set: configure all three or none. A half-configured block exits non-zero before
anything binds rather than falling back to no auth. Under `stdio` the whole block is
inert and says so on startup.

Confirm the server came up the way you meant by reading its own startup lines
(they go to stderr):

```
[auth] OAuth 2.1 resource server: issuer https://id.example.net, audience https://memory.example.net/mcp, 1 allowed identity, scopes athenaeum:read athenaeum:write
[audit] per-call remote audit log: /var/lib/athenaeum/remote-audit.jsonl
[remote-policy] excluded fields: off (withheld); tools not served: resolve_merge, resolve_question, review_audit_item
[transport] streamable HTTP on http://127.0.0.1:8000/mcp
```

A missing `[auth]` line on an HTTP server is the whole failure: it means the block
did not resolve and the process is serving without authentication.

### What a client id proves, and the access policy's host conditions

If your `access:` block lists `hosts:`, each entry names a registered OAuth
client (`client:`) and its `type` (`public` or `confidential`). Once any host
is listed, a call from a client no host names is refused, whatever it asks for,
and a store's `hosts:` and `client_type:` limit which registered clients may
read or write it over HTTP. A client cannot name its own host: athenaeum matches
the `azp` / `client_id` in the verified token.

That is a statement about registrations, not about software:

- A **public** client id proves nothing about the software. Anyone can present
  any public client id.
- A **confidential** client id proves that the token went to whoever holds the
  registration secret for that client.
- Neither says which model reads the answer, or which program holds the token
  afterwards.

The refusal message says the same. Over stdio the client names itself
(`clientInfo`), so these conditions are not enforced there; each such call is
recorded in the access decision log with the reference `advisory-host-stdio`.
To keep a store's content from a model provider, give the store an `llm:` list
(for example `llm: [claude-cli]`): the librarian builds no client for a provider
outside it and skips those steps.

### With an issuer configured, the token is the only DNS-rebinding defence

With `serve.auth.issuer` set, the Host/Origin guard is off, so a request is not
checked for a foreign `Host` or `Origin`. Bearer-token validation (signature, issuer,
audience, a required `exp`, and `nbf` / `iat` not in the future) is then the only
DNS-rebinding defence: a rebinding web page cannot supply a token your authorization
server issued, and a request without one is refused. The guard is off because a proxy
or tunnel forwards your public hostname, which the strict guard would answer with
`421`. The startup log records which arm you are on, as
`[transport] Host/Origin guard: off (bearer-token auth configured)`; an unauthenticated
loopback server logs `[transport] Host/Origin guard: on` instead. Check the line after
every config change.

## The reverse proxy

The proxy terminates TLS for `memory.example.net` and forwards to the loopback
listener. athenaeum speaks plain HTTP to it and never sees a certificate.

Whatever proxy you already run is the right one. These are the properties it has to
have:

- **Terminate TLS for the exact name in `serve.auth.resource`.** The resource URL,
  the metadata the server advertises and what the host dials must be one value.
- **Forward to loopback**, not to a routable interface.
- **Pass the `Authorization` header through untouched.** A proxy that strips or
  rewrites it turns every request into a 401.
- **Do not buffer responses.** Streamable HTTP is a streaming transport; a buffering
  proxy makes long calls look like hangs.
- **Expose the well-known path.** A resource URL with a path is published at the
  path-scoped variant RFC 9728 §3.1 defines, so
  `/.well-known/oauth-protected-resource/mcp` must be reachable, not just `/mcp`.
- **Do not add a second authentication layer in front of the MCP endpoint.** An
  HTTP-basic prompt, or an IP allowlist a remote host cannot satisfy, breaks the
  OAuth flow rather than hardening it. The one exception is a client certificate,
  which the next section is about.

A minimal Caddy site block, as a shape to translate:

```caddyfile
memory.example.net {
	reverse_proxy 127.0.0.1:8000 {
		flush_interval -1
	}
}
```

`flush_interval -1` is the no-buffering knob; every proxy has one under a different
name. Verify from off-host that the metadata is reachable and that an unauthenticated
call is refused:

```bash
curl -fsS https://memory.example.net/.well-known/oauth-protected-resource/mcp
curl -s -o /dev/null -w '%{http_code}\n' https://memory.example.net/mcp
```

The first returns the protected resource metadata:

```json
{"resource":"https://memory.example.net/mcp","authorization_servers":["https://id.example.net/"],"scopes_supported":["athenaeum:read","athenaeum:write"],"bearer_methods_supported":["header"],"resource_name":"athenaeum"}
```

The second must print `401`. If it prints anything in the 2xx range, stop and fix the
configuration before registering the endpoint anywhere — an unauthenticated 200 on
that path means the whole auth block did not take effect.

Note that only the **path-scoped** metadata URL exists when the resource URL carries a
path: `/.well-known/oauth-protected-resource` with nothing appended is a 404, by
design, and is not a sign of a broken deployment.

If your proxy sets `X-Forwarded-For` (Caddy's `reverse_proxy` does by default), the
server's access log records each client's address rather than loopback, exactly as
behind a tunnel. See
[The origin's access log shows the caller's public address](#1-the-origins-access-log-shows-the-callers-public-address)
for how to keep or drop it.

### Client certificates are defense in depth, not authorization

Some hosts — OpenAI's connectors among them — can present a client certificate when
calling your endpoint, and a proxy can be configured to require and verify one.
Doing so is worthwhile: it means a stranger who learns the URL cannot even complete a
TLS handshake, which removes most background scanning from your logs.

**It is not authorization, and must never be configured as though it were.** A client
certificate identifies the *host platform*, not the person or agent calling through
it — every tenant of that platform presents a certificate from the same issuer. It
says "this request came from that provider's infrastructure"; it says nothing about
who asked. Authorization stays where it is: the verified token, the identity
allowlist, the scope split, and the `access:` policy. Configure mTLS as an extra
outer layer, keep every athenaeum auth setting exactly as it would be without it, and
never widen the allowlist because mTLS is on.

## Behind a tunnel

A tunnel replaces the inbound port and the reverse proxy with an outbound
connection from the host to a provider's edge, which then terminates TLS for your
name. It is a reasonable way to serve from a machine with no routable address, and
Cloudflare Tunnel is the worked example here. The hostname `kb.example.com` is
invented; substitute your own. The same five behaviours apply to any
edge-terminated ingress, and every one of them breaks or weakens a deployment that
has not been told about it.

Everything in [The reverse proxy](#the-reverse-proxy) still holds: keep the athenaeum
bind on loopback, point the tunnel at it, and set `serve.auth.resource` to the public
URL (`https://kb.example.com/mcp`). A tunnel is not an exception to the rule that
athenaeum's own auth block must be configured; it is an authenticated server whose
only listener is the tunnel's local connector. See
[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/)
for creating one.

```yaml
# cloudflared configuration: one public hostname, one loopback origin
ingress:
  - hostname: kb.example.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

### 1. The origin's access log shows the caller's public address

Traffic reaches athenaeum from the local connector on loopback, but the edge adds
`X-Forwarded-For` (and `CF-Connecting-IP`) to every request, and the connector passes
them on. The HTTP server underneath athenaeum (uvicorn) trusts forwarded headers from
loopback by default, so each per-request access line in the service log
(`journalctl -u athenaeum-serve`, or your launchd `StandardErrorPath`) records the
address that connected to the edge. For a desktop or command-line client that is
your own or your user's public IP. For a hosted connector it is the host's egress
address, not the end user's. The edge appends that address last and uvicorn reads
the list from the right, so a client cannot forge it by sending its own
`X-Forwarded-For`. Treat the service log as holding client addresses and set its
retention on that basis.

- **To keep the address:** do nothing. That is the default.
- **To drop it:** start the server with `FORWARDED_ALLOW_IPS=""` in its environment
  (an `EnvironmentVariables` entry in the launchd plist, or an `Environment=` line in
  the systemd unit). Access lines then show `127.0.0.1`. uvicorn then also ignores
  `X-Forwarded-Proto`, so requests reach athenaeum as plain `http`. athenaeum takes
  its public URL from `serve.auth.resource`, not from the request, so this should
  change nothing. That has not been checked against an authenticated athenaeum
  server behind a tunnel. Re-run the `curl` checks in this guide and one hosted
  client connect after setting it.

Either way, the access line carries no identity. Use
[the per-call audit log](#the-per-call-audit-log), which records every scope-gated
call and every refusal that reached athenaeum's bearer-token check, with the caller's
`sub` and client id. Anything the edge answers itself (a blocked path, a challenge
page) never reaches the origin and shows up only in the edge provider's own logs.

### 2. The edge has a proxy read timeout

Cloudflare closes a connection when the origin sends no response bytes for about
125 seconds, and returns its
[error 524](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-524/).
A long streamed tool call must produce output, or finish, inside that window. Keep
individual calls short, and prefer several small `recall` calls to one that scans a
large store. The window is the edge's, not athenaeum's, so no athenaeum setting
changes it. Because the stream passes through the edge, a call that stalls looks to
the client like a dropped connection rather than a slow one.

### 3. Zone-wide bot challenges break MCP connectors

A hosted MCP client is a program, not a browser, and cannot solve a challenge page.
[Bot Fight Mode](https://developers.cloudflare.com/bots/get-started/bot-fight-mode/)
and [Super Bot Fight Mode](https://developers.cloudflare.com/bots/get-started/super-bot-fight-mode/)
apply to the whole zone and challenge API clients, which fails connector
registration and every later call. Either serve the deployment from a hostname in a
zone where those features are off, or exempt the two paths below with a
[WAF custom rule](https://developers.cloudflare.com/waf/custom-rules/) that skips
them. The symptom is an HTML challenge body where the client expected JSON.

### 4. Do not let the edge answer 403 to the first request

An MCP client starts OAuth discovery only after the origin answers its first
unauthenticated request with `401` and a `WWW-Authenticate` header naming the
protected-resource metadata. If an edge rule answers `403` (or a challenge) to that
first request, the client never learns where to authenticate and the connector fails
with no useful error. So the edge must let two paths through to the origin untouched
and may block everything else:

| Path | Why it must reach the origin |
|---|---|
| `/mcp` (the value of `--path-prefix`, plus anything under it) | The endpoint itself, and the source of the `401` challenge. |
| `/.well-known/oauth-protected-resource/mcp` | The RFC 9728 metadata the challenge points to. |

As a WAF custom rule that blocks everything outside those two paths:

```text
(http.host eq "kb.example.com"
  and not (starts_with(http.request.uri.path, "/mcp")
           or http.request.uri.path eq "/.well-known/oauth-protected-resource/mcp"))
```

Set the rule's action to Block. If you changed `--path-prefix`, change both paths to
match; the metadata path ends in the same prefix. Then repeat the two off-host
`curl` checks from [The reverse proxy](#the-reverse-proxy) against the public name:
the metadata must return JSON and the bare endpoint must return `401`, not `403`.

### 5. Edge login layers break hosted MCP clients

A hosted client cannot complete an interactive login, present a service token it was
never given, come from an address you can list, or hold your client certificate
(beyond what a provider's own connector sends). So none of these belong in front of
the MCP path:

- an interactive access gate such as
  [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/access-controls/policies/);
- [service tokens](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/),
  which require a header the host will not send;
- an IP allowlist, because hosted clients call from provider address ranges you do
  not control;
- edge-enforced [mTLS](https://developers.cloudflare.com/ssl/client-certificates/enable-mtls/)
  as the only gate (see
  [Client certificates](#client-certificates-are-defense-in-depth-not-authorization)).

Authentication is athenaeum's resource server and your authorization server. Leave
the edge to path filtering and TLS.

### Running the server under launchd on macOS

A launchd job keeps `athenaeum serve` alive across logins and reboots. The label and
paths are placeholders; adjust them to your own install. Set the cache directory to
the same value the librarian and the scheduled `session-end` and `run` jobs use
(`ATHENAEUM_CACHE_DIR`), or the server reads an index the compiler never wrote.

```xml
<!-- /Library/LaunchDaemons/com.example.athenaeum-serve.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.athenaeum-serve</string>
  <key>UserName</key>
  <string>athenaeum</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/example/athenaeum/venv/bin/athenaeum</string>
    <string>serve</string>
    <string>--path</string>
    <string>/opt/example/athenaeum/knowledge</string>
    <string>--transport</string>
    <string>http</string>
    <string>--host</string>
    <string>127.0.0.1</string>
    <string>--port</string>
    <string>8000</string>
    <string>--profile</string>
    <string>remote</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>ATHENAEUM_CACHE_DIR</key>
    <string>/opt/example/athenaeum/cache</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/var/log/example-athenaeum-serve.log</string>
  <key>StandardErrorPath</key>
  <string>/var/log/example-athenaeum-serve.log</string>
</dict>
</plist>
```

Put the `serve.auth.*` settings in `athenaeum.yaml` or add the `--auth-*` flags to
`ProgramArguments`, as in [athenaeum's settings](#athenaeums-settings). Then:

```bash
# Load and start it
sudo launchctl bootstrap system /Library/LaunchDaemons/com.example.athenaeum-serve.plist

# Restart it (also how a change to the allowlist takes effect)
sudo launchctl kickstart -k system/com.example.athenaeum-serve

# Kill switch: stop it and keep it from restarting
sudo launchctl bootout system/com.example.athenaeum-serve
sudo launchctl disable system/com.example.athenaeum-serve
```

`bootout` unloads the job so `KeepAlive` cannot bring it back; `disable` keeps it
from loading again at the next boot. Re-enable with `launchctl enable` followed by
`bootstrap`. To cut off remote access without touching the server, stop the tunnel
connector instead.

### A restart ends every MCP session

Each connected MCP client holds a session, identified by the `Mcp-Session-Id` header,
and the server keeps those sessions in process memory. Any restart of `athenaeum serve`
drops all of them: the `kickstart -k` above, the launchd or systemd unit restarting a
crashed process, and the restart that revoking an identity or rotating a key calls for.
Nothing is written to the store, and a client's access token is not affected: the same
token is still accepted after the restart. The server also closes a session that has had
no request for 30 minutes, which has the same effect on that one client.

The server answers a request that carries a session id it does not know with
`404 Not Found` and the JSON-RPC error `-32600`, `Session not found`. That is the status
the MCP streamable HTTP transport specifies for a session the server no longer holds, and
`tests/test_serve_unknown_session.py` pins it. The same transport expects the client to
respond by starting a new session: send a fresh `initialize` request with no
`Mcp-Session-Id` header, then carry on with the new id. A client that does this
reconnects on its own, with no new sign-in.

Not every client does. MCP Inspector, in the public-host smoke test, kept sending the old
id and failed every call with `Session not found` until it was disconnected and
reconnected by hand. If a connector stops answering after you restart the server, have the
user disconnect and reconnect it. Plan restarts accordingly: a restart interrupts any call
in flight and any connected session, so do it when no one is mid-conversation, and expect
some clients to need a manual reconnect.

## Keeping the corpus fresh on a server

On a workstation, Claude Code's hooks compile and reindex around each session. **No
such hook exists on a server.** Nothing a remote agent `remember`s becomes recallable
to anyone else, and nothing you add to the store becomes visible at all, unless a
scheduler runs the batch path.

Three jobs, in dependency order:

```bash
athenaeum run --path ~/knowledge             # nightly: the full librarian compile
athenaeum session-end --path ~/knowledge     # often: incremental ingest, then reindex
athenaeum reindex --path ~/knowledge         # on demand: index only, no compile
athenaeum ingest-answers --path ~/knowledge  # periodically: drain the resolved queue
```

`athenaeum run` is the batch compile that turns `remember`ed intake into wiki pages;
`athenaeum reindex` is what makes those pages visible to `recall`. Neither is implied
by the other, and a store that is compiled but not reindexed answers every `recall`
with nothing and no error. `athenaeum reindex --full` is for seeding or after an
embedding-model change; the default incremental hash-diff is what a schedule wants.

`session-end` is the one to schedule frequently. It is change-gated — an incremental
ingest, then a reindex only when the compile ran or the index is actually stale — so a
tick with nothing new costs no model calls and no index work. It never runs a full
rebuild: when an upgrade or a model change makes the whole index unusable, it records
that and leaves the rebuild to `run` or `reindex` (see
[Where full index rebuilds happen](daily-operation.md#where-full-index-rebuilds-happen-and-why-session-end-never-runs-one)). It is what closes the
write-then-recall gap for a remote caller, and running it every few minutes is
cheaper than running `reindex --full` once.

Details specific to remote mode:

- **A remote `remember` lands in `raw/remote-session/`**, not `raw/claude-session/`.
  `athenaeum init` creates it and registers it as a `recall.extra_intake_roots`
  default, so the note is indexed and recallable by the next `recall` once the
  index has refreshed. If you are scheduling against an older store, confirm that
  root exists before assuming a remote write is being picked up.
- **A remote `remember` is not screened or approved before it is recallable.** The
  note is readable by whoever the `access:` policy lets read `raw/remote-session/`,
  and nothing reviews it first. A note marked `internal`, `confidential` or
  `personal`, whether by intake screening or in its own frontmatter, keeps that
  level. Every remote caller sees a fixed text in place of each value a
  [privacy rule](privacy-rules.md) flags in the note, until it is compiled. A note
  whose file name or `uid` holds such a value is left out, and so is one that a rule
  for whole pages may send to a private store, unless the caller may read that store.
- **A remote `remember` reply names the saved file relative to the corpus root**
  (`raw/remote-session/<file>.md`), never an absolute server path, because every
  value returned to the host is egress. A local stdio server keeps the absolute path.
- **Wiki-level sources default to `remote:inferred`** under `--transport http`, not
  `claude:inferred`. That is the string to select on when you want to know what
  arrived over the remote endpoint.

A systemd service plus a timer is the shape that survives a reboot. Adjust the paths
to wherever your own virtualenv and store actually live:

```ini
# /etc/systemd/system/athenaeum-serve.service
[Unit]
Description=athenaeum MCP server (streamable HTTP, loopback bind)
After=network-online.target

[Service]
Type=simple
User=athenaeum
Environment=ATHENAEUM_CACHE_DIR=/opt/athenaeum/cache
ExecStart=/opt/athenaeum/venv/bin/athenaeum serve --path /opt/athenaeum/knowledge --transport http --profile remote
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```ini
# /etc/systemd/system/athenaeum-session-end.service
[Unit]
Description=athenaeum incremental ingest + reindex

[Service]
Type=oneshot
User=athenaeum
Environment=ATHENAEUM_CACHE_DIR=/opt/athenaeum/cache
ExecStart=/opt/athenaeum/venv/bin/athenaeum session-end --path /opt/athenaeum/knowledge
```

```ini
# /etc/systemd/system/athenaeum-session-end.timer
[Unit]
Description=Run athenaeum session-end every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
```

The nightly run is the same pattern with `ExecStart=.../athenaeum run --path
/opt/athenaeum/knowledge` and `OnCalendar=03:30`. The `serve` unit and the scheduled
units must run as the **same user** and share one `ATHENAEUM_CACHE_DIR`, or the
server reads an index the compiler never wrote.

If you prefer cron, the equivalent two lines, with the same user and the same cache
directory in the environment:

```bash
*/5 * * * * /opt/athenaeum/venv/bin/athenaeum session-end --path /opt/athenaeum/knowledge
30 3 * * *  /opt/athenaeum/venv/bin/athenaeum run --path /opt/athenaeum/knowledge
```

`run` needs model credentials in its own environment (`session-end`'s incremental
ingest can compile pre-structured intake with no model call at all, but will need
them for anything else). `serve` needs none — it only reads and writes files. Put the
key in the compile unit's environment, not the server's, and the server process never
holds a credential it cannot use.

Both `run` and `session-end` are single-flight on one run lock, so overlapping ticks
are safe: the second exits rather than racing. Both print a one-line JSON summary and
exit non-zero on failure, which is what makes them worth alerting on.

## Logs

There is no athenaeum STARTUP log file. Every startup line goes to
stdout/stderr, so your service manager owns those — `journalctl -u
athenaeum-serve` under the units above. Per-call forensics are different: see
[The per-call audit log](#the-per-call-audit-log) below.

The same stream also carries one access line per HTTP request, from the HTTP server
underneath athenaeum. Behind a reverse proxy or a tunnel that sets
`X-Forwarded-For`, each of those lines names the client's address, not loopback. See
[The origin's access log shows the caller's public address](#1-the-origins-access-log-shows-the-callers-public-address)
for how to keep or drop it.

What you get from startup lines, and what you do not:

- **A `[warn] search_backend=... but no index at <path>` line at startup means
  `recall` will return nothing.** It is the single most common silent remote-mode
  failure: the server resolved a different `ATHENAEUM_CACHE_DIR` than the compiler
  wrote to. Fix the cache directory, do not ignore the warning — nothing downstream
  reports it again. The `search_backend=` it names is the backend that will actually
  answer: on an install without the `vector` extra a `vector` setting is reported as
  `fts5` and the path is the FTS5 index, because that is what `reindex` built and
  `recall` reads.
- **Startup lines name the whole resolved configuration**: the `[auth]` line carries
  the issuer, the audience and the allowed-identity count; `[remote-policy]` carries
  the profile and the `sensitive_reads` setting; `[transport]` carries the bind and the
  path prefix; `[audit]` carries the resolved audit-log path. These are the lines to
  diff against your intent after a config change, and they are the only place the
  resolved values appear.
- **No token is ever logged**, in whole or in part, by athenaeum, by the verifier
  underneath it, or by the audit log below. An allowlist refusal names the `sub` it
  refused — a value from your own configuration — and nothing else.
- **A rejected request is a 401 with a `WWW-Authenticate` challenge** naming the
  metadata URL and the required scopes. An identity that is not on the allowlist gets
  the same 401 an invalid signature gets, deliberately: a distinguishable 403 would
  let a caller enumerate which subjects you trust. So "401" alone does not tell you
  which of the two happened from the HTTP response alone — the audit log's `reason`
  field does distinguish them, for the operator only; it is never echoed to the caller.
- **`raw/remote-session/` is the durable record of what a remote agent wrote.** Every
  `remember` is one append-only file there, with its own provenance. It is more
  useful than any log line for answering "what did that host put in my store".
- **The local push-metrics ledger records that a `recall` happened**, as a
  best-effort telemetry append — counts and hashes, on your own disk. Useful for
  "is this endpoint being used"; not a substitute for the audit log below.

### Identifier look-ups follow the contact-details right

What a served caller may learn from contact records is decided by its `read` right on
the location that holds them, before any record is opened. A server with
`--sensitive-reads off` treats every remote caller as not holding it.

Without the right:

- `recall` of an exact email address, or of another handle, answers from the wiki
  alone. An address that only a contact record holds is answered exactly as an
  unknown one.
- `read_entity` says `contact_details_withheld: true` and looks up no record: no
  value, field name, count or record name, and the same work whether or not there
  is one. A `do_not_email` mark is reported when the page carries it. The nightly
  run copies a record's mark onto the entity's page (`do_not_email: true`, with no
  reason, date or source); an entity with no page has no mark to show, and taking a
  mark off a record does not take it off the page. Send checks that may read the
  records read them as before.

Page text is not a contact record. An address that stands in the text of a compiled page
the caller may read is found. In a note that is not compiled yet, a remote caller sees a
fixed text in place of each value a [privacy rule](privacy-rules.md) flags, and a search
for the value does not find the note.

The command line, hooks, nightly runs and the librarian on the machine that holds
the store are unchanged.

### A listing is at most 200 rows a call

Over HTTP, `enumerate_entities` returns at most 200 entities in one call, whatever
`limit` asks for, `0` ("unlimited") included. When that ceiling cuts a result the
response carries `truncated: true` and `limit_applied: 200`, and `next_cursor`
fetches the rest. A local (stdio) server and the command line have no ceiling.

### The per-call audit log

Every scope-gated tool call — and every refusal, including one that never reaches a
tool (a bad bearer token, or a verified identity not on the allowlist) — appends one
JSON line to a local file. This is the record this project controls, as opposed to
the authorization server's own logs (which you do not control the retention of) or a
tunnel provider's edge (which may keep none at all): after a suspected token leak or
a prompt-injection exfiltration attempt, this file is where you answer "what did a
remote caller actually do".

Each line carries: a UTC timestamp; the caller's `sub`, client id (`azp` or
`client_id`) and `jti` when the token carries one; the tool name (`null` for a
refusal that never reached a tool); a SHA-256 digest of the call's canonicalised
arguments; the outcome (`ok`, `refused` or `error`); the result count; and the page
uids that came back. A `read_entity` that gave no page (refused, failed or not
found, the last with the reason `not_found` or `not_answered`) names the uid that
was asked for in `requested_uid`, when it has the form of a minted uid with at least one letter in it. Queue listings
name pages by name or file, so they record a uid only where an item carries one.
`request_id` is the call's id, the same one its rows in the
access decision log carry, so the two files join; it is `null` for a refusal that
never reached a tool. A call the access policy refuses is `refused` with the reason
`not_permitted`, whether it was refused before the tool ran or inside it. **No token, no page body and, apart from that uid, no argument
text is ever written — only the digest and the uids.** What this buys you and what it does not:

- **You can tell WHICH pages a caller read, never WHAT was in them.** A `recall` hit
  shows up as a `uid` in `page_uids`; the page's title, tags and body stay off this
  file entirely, the same way they stay off every other log in this project. Cross-
  reference a `uid` against your own wiki to see the content.
- **An `error` outcome never echoes the exception message** — only the exception's
  type name. A tool that happened to raise with caller-controlled text in its message
  cannot use that path to get the text into this file.
- **It is only written under `--transport http` with `serve.auth.*` configured.**
  stdio and an unauthenticated HTTP server write nothing — there is no verified
  caller to attribute a line to, and nothing here changes that default.
- **The file is created at mode `0600`** and appends are line-atomic under concurrent
  callers (one `write(2)` per line, never interleaved mid-line).
- **It still cannot replace the proxy's access log.** A request that never reached
  athenaeum at all — a TLS failure, a path typo, a scanner probing the bare URL with
  no `Authorization` header — is refused by the transport before any athenaeum code
  runs, so there is nothing here to attribute it to either. Keep the proxy's access
  log for that class; this file picks up everything that reached athenaeum's own
  bearer-token check, which the proxy's log cannot distinguish a valid call from.

Configure the location with `serve.audit_log` (`ATHENAEUM_SERVE_AUDIT_LOG` /
`athenaeum serve --audit-log`); the default is `<cache_dir>/remote-audit.jsonl`. Set
it to a path your log rotation tooling already watches, or point your own `logrotate`
(or equivalent) at it directly — it is a plain append-only JSONL file, so a `copytruncate`
rotation strategy is safe as long as it does not truncate mid-append (which a default
`logrotate` run, between requests, will not). athenaeum itself holds the file open only
for the duration of each append and never for the life of the process, so a rename-based
rotation (the non-`copytruncate` default) is equally safe: the next append reopens
whatever path `serve.audit_log` still names.

**If the audit log cannot be written — a full disk, a permissions change, the cache
directory remounted read-only — remote mode fails CLOSED, deliberately.** A tool
call that could not be audited is reported to the caller as a FAILED call, not a
successful one with a gap in the log. The reasoning: this is a security control
whose whole premise is being able to answer "what did a remote caller read" after
the fact, so an audit log that can be silently turned off by exhausting disk space
is worse than no audit log at all — it is a trail you keep trusting after it has
already gone blind. Concretely:

- **Every call fails until the audit path is writable again.** This is a real
  availability cost: a full disk takes remote mode down, not just the write. Watch
  disk space on whatever volume `serve.audit_log` resolves to the same way you would
  watch it for any other append-only store.
- **A write failure is also logged, loudly, to stderr** (`error` level, naming the
  path and the underlying OS error) — independent of whatever the MCP client does
  with its own failed call, so the cause is visible in `journalctl -u athenaeum-serve`
  even before you go looking at a client-side error.
- **For a tool that WRITES (`remember`, a decision-queue resolution), the write may
  already be durable by the time the failure is reported.** The audit record for a
  successful call is appended AFTER the tool's own work completes, so a disk that
  fills at exactly that moment can make the caller see "failed" for work the server
  already did. Treat that the same way you would already have to treat a response
  lost to a dropped connection — no MCP transport here promises exactly-once
  delivery — and check whether the write actually landed before retrying it, rather
  than assuming it did not.
- **A REFUSED call (bad token, insufficient scope, a non-allowlisted identity) never
  has this ambiguity.** Its audit line is written BEFORE anything is read or
  written, so a write failure there still blocks the call with nothing to double-
  check — it was already being refused.

## A computer that has both servers

One client can have the local stdio server and this remote one (as an account connector) at
once. The server instructions tell the model to use the local one when both serve the same
knowledge directory or a synced copy of it. To keep Claude Code on one computer from loading the connector at all, deny
it in that computer's user settings (`~/.claude/settings.json`), with the connector's display
name after `claude.ai `:

```json
{
  "deniedMcpServers": [{ "serverName": "claude.ai <display name>" }]
}
```

By Claude Code's documentation this applies to terminal sessions only. Other clients, and
this computer's other Claude apps, still see the connector.

## Rotation and revocation

athenaeum holds no credential, which makes most of this short: there is nothing of
yours to rotate. What there is:

- **Signing keys rotate at the provider, with no athenaeum action.** The key set is
  fetched from the issuer and cached by key id, so a provider that publishes the new
  key before signing with it rotates transparently. If your provider rotates without
  overlap, expect a window of rejected tokens and plan a restart around it.
- **Revoking one identity is an allowlist edit plus a restart.** Remove the `sub` or
  email from `serve.auth.allowed_identities` and restart the server. The pins are
  resolved once, at startup, and fixed for the life of the process — there is no
  reload signal, by design: a serve-time pin that could change mid-process is a pin
  you cannot reason about. `systemctl restart athenaeum-serve` is the revocation
  mechanism.
- **Revoking at the provider is the faster half, and the incomplete one.** Disabling
  the account or revoking the grant stops new tokens immediately, but an access token
  already issued stays valid until it expires — athenaeum verifies signature,
  issuer, audience, identity and scope, and does not call a token-introspection
  endpoint. Keep access-token lifetimes short at the provider; that lifetime is your
  worst-case revocation delay.
- **Cutting off everything is one command.** Stop the server, or stop the proxy. With
  the bind on loopback, stopping the proxy makes the endpoint unreachable without
  touching athenaeum at all.
- **Rotating the TLS certificate is purely a proxy operation.** athenaeum does not
  read it, so there is nothing to restart on the athenaeum side.
- **Changing `serve.auth.resource` invalidates every outstanding token** and requires
  re-registering the connector at every host. It is the audience those tokens were
  minted for. Treat the resource URL as permanent; pick it once.
- **What revocation cannot reach is what was already recalled.** See
  [Every recall result is egress](#every-recall-result-is-egress). Revoking access
  stops the next read; it does not retrieve the last one.

## Do not

- **Do not bind a non-loopback address without authentication.** With no issuer
  configured, athenaeum refuses it outright and exits before anything binds — that
  refusal is a feature, not an obstacle to route around. Do not route around it with
  a tunnel, an SSH forward, a stdio-to-HTTP shim or a container port mapping either.
  Any of those publishes an unauthenticated server with full read and write access to
  your entire knowledge directory to whoever finds the URL, and URLs are found.
- **Do not expect an unauthenticated loopback server to answer under another name.**
  With no issuer configured, `serve --transport http` turns on a Host/Origin guard
  (DNS-rebinding protection): a request whose `Host` is not `localhost`, `127.0.0.1`
  or `::1` gets `421`, and a foreign `Origin` gets `403`, so a web page in your
  browser cannot reach the server by rebinding a hostname to loopback. The startup
  log says `[transport] Host/Origin guard: on` or `off`. With an issuer configured
  the guard is off, because the proxy or tunnel forwards the public hostname and
  every request already needs a verified token.
- **Do not serve a remote host without an access policy.** With no `access:` policy
  in the config, every page in the store is in scope for a remote host.
  `serve --transport http --profile remote` therefore refuses to start, and the
  message points at `athenaeum access migrate`. Grant the narrowest set of
  locations that makes the deployment useful; widening a grant later, with a
  reason, is the safer path.
- **Do not set `serve.sensitive_reads: on` without understanding where the values go.**
  `on` lets a remote caller resolve excluded, off-corpus fields — the contact data
  deliberately kept off entity pages. Every value it returns goes to the host
  provider, with everything in
  [Every recall result is egress](#every-recall-result-is-egress) applying to it in
  full, and that class of data is exactly what the excluded surface exists to keep
  out of a corpus in the first place. The `remote` profile pins it `off`. Turning it
  back on is a decision about a third party's retention policy, not a convenience
  toggle.
- **Do not treat a client certificate as authorization.** See
  [above](#client-certificates-are-defense-in-depth-not-authorization).
- **Do not reuse one process for two resources.** One process serves one `resource`.
  Run a second process on a second port and name.
- **Do not point the server at an index a different user wrote.** A cache directory
  the serving user cannot read yields empty `recall` results and no error.
- **Do not skip the unauthenticated-request check.** Confirm `401` from off-host,
  every time the proxy or the auth block changes. It is the one test that proves the
  thing you actually care about.

## See also

- Guides — [Walkthrough: claude.ai with Auth0, Cloudflare Tunnel and launchd](remote-claude-ai.md) · [Other clients and platforms](clients.md) · [Install](install.md) · [Day-to-day operation](daily-operation.md) · [Troubleshooting](troubleshooting.md)
- Modules — [mcp](../modules/mcp.md) · [sensitivity](../modules/sensitivity.md) · [recall](../modules/recall.md)
- Design — [ChatGPT host and remote mode](../design/host-chatgpt.md) · [security posture](../design/security-posture.md)
- Reference — [configuration](../reference/configuration.md) · [CLI](../reference/cli.md)
