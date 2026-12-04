**Reference:** [mcp](../modules/mcp.md) · [sensitivity](../modules/sensitivity.md)

# Walkthrough: claude.ai to your own store (Auth0, Cloudflare Tunnel, launchd)

> **Experimental.** Remote mode (`athenaeum serve --transport http` and
> `serve.auth.*`) is experimental; see [Remote mode](remote.md).

This walkthrough connects claude.ai's custom connector to an athenaeum store on a
Mac you own. It is one concrete path through [Remote mode](remote.md), which
explains every setting used here. It is not a second source of truth for those
settings: where the two differ, the guide wins.

The stack:

- **Cloudflare named tunnel.** An outbound connection from the Mac, so there are
  no inbound ports, no router changes and no TLS certificate to manage.
- **Auth0.** The authorization server. claude.ai sends you there to sign in, and
  Auth0 issues the token athenaeum checks.
- **launchd.** Keeps `athenaeum serve` and the tunnel connector running.

Before starting, meet the guide's [Prerequisites](remote.md#prerequisites): the
`mcp` extra installed, and a store that has been initialised, compiled and
indexed. Otherwise `recall` returns nothing, and no error says why. Custom
connectors also need a claude.ai plan that offers them.

Every name below is invented. `kb.example.com` is the public hostname,
`example-tenant.us.auth0.com` the Auth0 tenant, and `com.example.*` the launchd
labels. `__HOME__` stands for your home directory, written out in full, because launchd and
the cloudflared config file do not expand `~`. Substitute your own.

> **Before you start, decide the read scope.** One server process serves one
> `--audience` to every allowlisted login, and every page that `recall` returns
> goes to the host provider. `owner` serves every page. A role such as `ops`
> serves only `access: open` pages and pages tagged for that role. Count how many
> pages a role would actually see before choosing one, because an untagged store
> looks almost empty to a role. See
> [Every recall result is egress](remote.md#every-recall-result-is-egress).

## 1. Hostname and tunnel

Pick a hostname in a Cloudflare zone you control. Any single-level label is
covered by Cloudflare's wildcard certificate, so its name does not appear in
certificate-transparency logs. A random label (`k7x2q9mfp.example.com` rather
than `kb.example.com`) is also hard to guess. That makes it less likely to be
probed. It does not hide it (DNS is public) and it does not protect it:
authentication does.

```bash
cloudflared tunnel login                                  # browser sign-in; pick the zone
cloudflared tunnel create athenaeum
cloudflared tunnel route dns athenaeum kb.example.com
chmod 600 ~/.cloudflared/*.json                           # the tunnel credential
```

`~/.cloudflared/config.yml`:

```yaml
tunnel: <tunnel-uuid>
credentials-file: __HOME__/.cloudflared/<tunnel-uuid>.json
no-autoupdate: true
ingress:
  - hostname: kb.example.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

In the zone's dashboard:

1. Turn **Bot Fight Mode** off, or serve from a zone where it is off. A hosted
   connector cannot solve a challenge page ([why](remote.md#3-zone-wide-bot-challenges-break-mcp-connectors)).
2. Add a **WAF custom rule** with action **Block**:

   ```text
   (http.host eq "kb.example.com"
     and not (starts_with(http.request.uri.path, "/mcp")
              or http.request.uri.path eq "/.well-known/oauth-protected-resource/mcp"))
   ```

   Do not make it a challenge, and do not block the two allowed paths. The first
   unauthenticated request must reach athenaeum and get its `401`
   ([why](remote.md#4-do-not-let-the-edge-answer-403-to-the-first-request)).

## 2. Auth0

The free plan allows **one tenant**. If you already have one (from a smoke test,
say), plan to clean and reuse it rather than create another.

### Tenant settings

Under **Settings → Advanced**:

- **Resource Parameter Compatibility Profile: on.** This setting is what puts
  the `resource` value claude.ai requests into the token's `aud` claim. Without
  it, tokens carry an audience athenaeum does not serve, and athenaeum refuses
  them.
- **Dynamic Client Registration: off.** claude.ai can take a pasted client ID
  instead (step 4), which avoids an open registration endpoint and a manual
  grant for every self-registered client.

### The API

**Applications → APIs → Create API**:

- **Identifier:** exactly `https://kb.example.com/mcp`. It becomes the token
  audience, and it **cannot be changed later**: a new hostname means a new API.
- **Signing algorithm:** RS256.
- **User-delegated access:** Per-app authorization.
- **Client (machine-to-machine) access:** No apps allowed.
- On the **Permissions** tab, add `athenaeum:read` and `athenaeum:write`.

Creating an API also creates a machine-to-machine "(Test Application)" client.
Delete it from **Applications** unless you need it.

### Login: passkeys

1. **Authentication → Authentication Profile:** choose **Identifier First**.
   Passkeys require it.
2. **Authentication → Database → Username-Password-Authentication →
   Authentication Methods → Passkey:** enable it, with progressive enrollment
   on.
3. On the same connection's **Settings** tab, turn **Disable Sign Ups** on, so
   nobody else can register.
4. **Password policy.** Under Authentication Methods → Password → Policy, set
   password sign-up and self-service password change to **Block**. Auth0 refuses
   that save until **Support users without a password** (at the bottom of the
   same Policy panel) is on, so turn it on first.
   The "password for login" Block option may be greyed out; why is not
   established. If it is, password login stays possible, so give your user a
   long random password.

### Your user

With sign-ups disabled, create the user from **User Management → Users → Create
User**. Give it a long random password from your password manager: password
login may stay possible, so the password should never be a weak temporary one. Then sign in once through the
connection's **Try Connection** button and accept the passkey prompt.

Dashboard user creation may send an MFA-enrollment email. If no MFA factors are
enabled, its link fails. It is unrelated to passkey login, so ignore it.

Copy the user's `user_id` (`auth0|...`). That is the `sub` for the allowlist.

### The client claude.ai uses

**Applications → Create Application → Regular Web Application**, first-party:

- **Allowed Callback URLs:** `https://claude.ai/api/mcp/auth_callback` and
  `https://claude.com/api/mcp/auth_callback`.
- **API Access** tab: edit the athenaeum API row, choose **Grant Access**, and
  select both permissions.
- **Connections** tab: Google social login is on by default. Turn it off, so
  only your database user can get a token.

Keep the Client ID and Client Secret for step 4. The secret belongs in Auth0 and
in the connector, nowhere else.

Before going on, read the tenant's discovery document and note the exact
`issuer`:

```bash
curl -s https://example-tenant.us.auth0.com/.well-known/openid-configuration | python3 -m json.tool | grep '"issuer"'
```

Auth0's issuer ends in a slash (`https://example-tenant.us.auth0.com/`).
`--auth-issuer` must match it byte for byte.

## 3. athenaeum under launchd

Put every remote setting on the command line. If you also run a local stdio MCP
server against the same store, leave `serve:` out of `athenaeum.yaml`: that file
is read by both processes, so a `serve.transport: http` there would change the
local one too. Point `ATHENAEUM_CACHE_DIR` at the same directory your scheduled
`run` jobs use (`~/.cache/athenaeum` unless you set it), or the server reads an
index the compiler never wrote.

A per-user LaunchAgent fits a single-user Mac. The
[guide's LaunchDaemon example](remote.md#running-the-server-under-launchd-on-macos)
is the system-wide alternative. Every path must be absolute: launchd does not
expand `~`, and its `PATH` is minimal.

`__HOME__/Library/LaunchAgents/com.example.athenaeum-serve.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.athenaeum-serve</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/venv/bin/athenaeum</string><string>serve</string>
    <string>--path</string><string>__HOME__/knowledge</string>
    <string>--transport</string><string>http</string>
    <string>--host</string><string>127.0.0.1</string>
    <string>--port</string><string>8000</string>
    <string>--path-prefix</string><string>/mcp</string>
    <string>--profile</string><string>remote</string>
    <string>--sensitive-reads</string><string>off</string>
    <string>--audience</string><string>owner</string>  <!-- or your role -->
    <string>--auth-issuer</string><string>https://example-tenant.us.auth0.com/</string>
    <string>--auth-resource</string><string>https://kb.example.com/mcp</string>
    <string>--auth-allowed-identities</string><string>auth0|0123456789abcdef</string>
    <string>--auth-scopes</string><string>read=athenaeum:read,write=athenaeum:write</string>
    <string>--audit-log</string><string>__HOME__/.cache/athenaeum/remote-audit.jsonl</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>ATHENAEUM_CACHE_DIR</key><string>__HOME__/.cache/athenaeum</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>__HOME__/Library/Logs/athenaeum-serve.log</string>
  <key>StandardErrorPath</key><string>__HOME__/Library/Logs/athenaeum-serve.log</string>
</dict>
</plist>
```

The tunnel connector gets its own agent, `com.example.athenaeum-tunnel`, built
the same way, whose `ProgramArguments` are cloudflared's absolute path (for
example `/opt/homebrew/bin/cloudflared`), then `tunnel`, `--config`, the config
file's absolute path, `run` and `athenaeum`. Two agents keep both jobs managed
the same way.

Start the server alone first. The tunnel exposes whatever is listening, so
confirm authentication before anything is public:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.athenaeum-serve.plist
grep -E '^\[(auth|transport)\]' ~/Library/Logs/athenaeum-serve.log
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8000/mcp   # must be 401
```

The startup lines must include `[auth]`
([what they should say](remote.md#athenaeums-settings)). A missing `[auth]` line
means the server is running without authentication: stop it and fix the flags.
Only then start the tunnel:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.athenaeum-tunnel.plist
```

Per-user agents run only while you are logged in and the Mac is awake, and
claude.ai's calls fail while it sleeps. The connector should re-establish the
tunnel after a network change; check the tunnel log if the hostname stops
answering.

## 4. Connect claude.ai

First check the public side:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://kb.example.com/mcp                # 401
curl -s https://kb.example.com/.well-known/oauth-protected-resource/mcp                  # JSON naming the tenant
curl -s -o /dev/null -w '%{http_code}\n' https://kb.example.com/                           # 403 (WAF)
```

Run from the serving machine, these go out through Cloudflare and back, which
tests the edge rules. Repeat them once from another network (a phone hotspot
will do) to be sure nothing depends on where you are.

Then, in claude.ai, open **Settings → Connectors → Add custom connector**:

- **URL:** `https://kb.example.com/mcp`.
- **Advanced settings:** OAuth Client ID and Client Secret from the Auth0 app.

**Connect**, sign in with the passkey, and ask for a `recall`.

## 5. Accept it properly

An OAuth handshake in the server log (`401`, then the metadata fetch, then
`200`s) proves only that a token was accepted. Acceptance is a **new line in the
audit log** for a real tool call: `tool: recall`, your `sub`, and the Auth0
client ID, with a timestamp after your last configuration change.

```bash
tail -3 ~/.cache/athenaeum/remote-audit.jsonl
```

The allowlist is the control that protects whatever `--audience` serves, so also
prove it refuses. Create a throwaway second user in the tenant. Disconnect the
connector, reconnect and sign in as that user, and confirm that athenaeum
refuses the call and the audit log records the refusal for that `sub`. Then
delete the throwaway user and reconnect as yourself.

Repeat both checks after every change to Auth0, the WAF, the tunnel or the
plist.

## Operating it

| Task | Command or place |
|---|---|
| Restart (also after upgrading athenaeum) | `launchctl kickstart -k gui/$(id -u)/com.example.athenaeum-serve`. A restart drops MCP sessions, so reconnect the connector if a call says the session is gone. |
| Cut public access, keep the server | `launchctl bootout gui/$(id -u)/com.example.athenaeum-tunnel`, then `launchctl disable gui/$(id -u)/com.example.athenaeum-tunnel`. A per-user agent reloads at the next login unless disabled. |
| Re-enable | `launchctl enable gui/$(id -u)/<label>`, then `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist` |
| Revoke a login now | Remove its `sub` from `--auth-allowed-identities` and kickstart. Blocking the user, revoking their grant, or rotating the client secret in Auth0 stops new tokens. An access token already issued stays valid until it expires (the API's token lifetime, shown on its Settings tab). |
| Add another host | Create another first-party app with that host's callback, then grant it the API scopes. If the host cannot take a pasted client ID, you need DCR on, a manual grant per self-registered client, and the database connection promoted to domain level so third-party clients can use it (see [what your authorization server must provide](remote.md#what-your-authorization-server-must-provide)). With DCR on, restrict which clients may connect with `serve.auth.allowed_clients`. That setting is yaml-only, and the store's `athenaeum.yaml` is also read by any local server on the same store, so check that the `serve.auth` block has no effect on a stdio server before you add it. |

| Symptom at `https://kb.example.com/mcp` | Meaning |
|---|---|
| `401` with `WWW-Authenticate` | Healthy, and not signed in. |
| `502` | The tunnel is up but the server is not running. |
| `530` or Cloudflare error 1033 | The tunnel connector is down. |
| `403` or an HTML challenge page | The WAF rule or a bot setting is answering before athenaeum. |
| The server will not start | Read its log. An `--auth-issuer` that does not match the discovery document (a missing trailing slash, say) is refused at startup. |
| `401` on every call after signing in | Read the `reason` on the refusal in the audit log ([what it records](remote.md#the-per-call-audit-log)). It tells apart a wrong audience (resource-parameter profile off, or an API identifier that is not exactly the URL), a `sub` not on the allowlist, and an app that was not granted the scopes. |

## See also

- [Remote mode](remote.md): every setting used here, and why.
- [Security posture](../design/security-posture.md).
