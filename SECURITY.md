# Security Policy

## Supported versions

Athenaeum is pre-1.0 and has no long-term-support branches. Security fixes are made for the **latest minor release line** only (for example, once 0.25.0 is out, 0.24.x no longer receives fixes). Within that line, a fix ships as a new patch release of the latest version; older minor lines are not patched or backported, so upgrade to receive a fix. Fixes land on `develop` first and are promoted to `main` via the `Promote Main` workflow, and the fixed release is published to PyPI from `main`.

| Version | Security fixes |
| --- | --- |
| Latest minor release line (the newest `0.x` on PyPI) | Yes |
| Any older release | No |

## Reporting a vulnerability

Athenaeum is a side project owned by Kromatic Innovation. Security reports go to **open-source@kromatic.com**, which is monitored by the maintainers.

Please report security vulnerabilities privately via email to **open-source@kromatic.com** with the subject prefix `[athenaeum security]`. Do **not** open a public GitHub issue for security problems.

You may also use GitHub's private vulnerability reporting (Security Advisories) on the repository's Security tab.

Include:

- A description of the vulnerability and its impact
- Steps to reproduce (ideally a minimal failing test or PoC)
- Affected version or commit SHA

Reports are acknowledged as soon as practical.

## Continuity

Athenaeum is maintained on a best-effort basis by a single maintainer. Security fixes go to the latest release only. There is no guaranteed response or fix time. Athenaeum is licensed under Apache-2.0, so if maintenance stops you are free to fork it and carry on.

## Scope

Athenaeum writes files to a user-controlled knowledge directory and makes authenticated calls to the Anthropic API. Security-relevant areas include:

- **Prompt injection** against the tiered LLM pipeline (Tier 2/3) and the `query-topics` preprocessor
- **Path traversal** via entity filenames or `source` parameters
- **API key handling** — we expect callers to source keys from their own secret stores; don't embed keys in configuration or logs
- **`claude-cli` subprocess backend** (`athenaeum.provider`, athenaeum#330) — with `ATHENAEUM_LLM_PROVIDER=claude-cli` the compile path shells out to the `claude` binary via an **argv list** (no shell string; page/raw content is never interpolated into a command line), relying on the operator's **ambient Claude Code login** (no API key is read, stored, or logged on this path), and runs from a **neutral working directory** so the subprocess cannot inherit a project `CLAUDE.md` / `.mcp.json`. Treat command/argument injection, argument smuggling, or credential leakage in this path as in-scope
- **MCP server input handling** — the `remember` / `recall` tools accept arbitrary text from AI agents
- **Write-time intake screening** (`athenaeum.screening`, athenaeum#320) — an opt-in, transparent keyword/regex classifier runs over every `remember()` payload BEFORE the append-only write. It is **off by default**; when enabled (`screening.medical.action: label_restrict`) it auto-stamps an `access:` label (default `personal`) on matched **medical** intake — it labels, never drops. Since 0.36.0 a page's `access:` label no longer withholds it from a read on its own: reads are decided by the `access:` policy (see **Access decisions** below), and `athenaeum access migrate` reads it when it places the pages of an install that used audiences (a `personal` page with no `audience:` goes to the owner-only location). It is deliberately not an ML/PHI model, so the classification boundary stays auditable and diff-reviewable. Unmatched intake is labelled `internal`, but no label (`internal`, `personal` or `open`) decides who can read a page any more: a medical false-negative is as readable as the storage location it lands in, under that location's grants in the `access:` policy. Treat a screening bypass that lets matched medical content skip its label, so that `athenaeum access migrate` places it outside the owner-only location, as in-scope; a read the policy denies is covered under **Access decisions**
- **HTTP transport and OIDC resource-server auth** — `athenaeum serve --transport http` exposes the MCP tools over a network socket, `serve.auth.*` verifies OIDC bearer tokens (JWKS, issuer, audience and subject checks, RFC 9728 metadata), and the `remote` serve profile restricts the served tools and withholds excluded fields. Without an auth issuer the server refuses any non-loopback bind. With an auth issuer it can admit more than one principal, so it refuses to start, before binding, when `athenaeum.yaml` has no `access:` policy or its policy makes no `access.contact_details` choice; `--profile remote` over HTTP likewise refuses to start with no `access:` policy. Which acts are local-only, and so never served over HTTP, is set out under **Access decisions** below. Treat a token-verification bypass (wrong issuer, audience, algorithm or expired token accepted; a token with no `exp` accepted; a token with a future `nbf` or `iat` accepted), a client outside `serve.auth.allowed_clients` served (or a client the allowlist marks read-only allowed to write), `--profile remote` serving with no `access:` policy configured, a server with an auth issuer starting with no `access:` policy or no `access.contact_details` choice, a non-loopback bind without auth, or a tool or excluded field reachable outside the configured allowlist as in-scope. With an issuer configured the Host/Origin guard is off by design and bearer-token validation is the only DNS-rebinding defence, so a request that reaches a tool without a valid token is in scope. TLS termination and any reverse proxy are the operator's responsibility; see `docs/guides/remote.md`.
- **Access decisions** (`athenaeum.access`) — one module decides every read, write and act against the deployment's `access:` policy: grants per storage location, rights such as `approve`, and store conditions (allowed hosts and client type, enforced over HTTP). Acts that approve an answer (`resolve_question`, `resolve_merge`, `review_audit_item`) are accepted only from a local channel and are not served over HTTP. `set_capture_rule` stays available over HTTP as a proposal-only tool: there it needs the `propose` right and only files a relevance-policy proposal into the decision queue for the owner to approve or reject, never editing the policy itself (from a local channel it applies the rule and needs `manage-policy`). A deployment that can admit more than one principal refuses to start without a policy. A lint fails on any authorization decision outside `src/athenaeum/access/`. Treat a read, write or act that succeeds where the policy denies it, an act reached over HTTP, or a policy migration (`athenaeum access migrate`) that widens a read as in-scope
- **Access decision log** — access decisions go to a content-free, hash-chained local ledger that holds identifiers and vocabulary values only; `athenaeum access log verify` names the first row that was edited or deleted.
  - **Written as a row before data returns:** every refusal, write and act, every break-glass read, and every read for any caller other than the local owner's own engine: a remote (HTTP) caller, an MCP client, a hook, an agent acting for a person. Two documented exceptions: a scan writes one row for each location and operation, not one for each page it looks at (each page it returns has its own row), and ordinary reads are not logged where `audit_reads` is false, which is the default on a single-user install (no `access:` block) and can be set on a store under one. That setting never turns off logging for a read of a sensitive location or a vault: it is a row for these callers, and is counted for the owner's own reads (next item).
  - **Counted, and written later:** the local owner's own reads (the command line, a scheduled job or the librarian, on the machine that holds the store), those of a sensitive location or a vault included. They are written as a summary row after 10,000 reads, after 60 seconds, or when the process exits. Counts not yet written, at most 60 seconds' worth, are lost on a `SIGKILL`, a power loss or another abrupt end. Set `access_ledgers.own_reads: rows`, or `audit_reads: true` on a store, to write rows instead.
  - **When the ledger cannot be written:** no row or count is written, for a sensitive location or a vault either, and what happens depends on the install. A single-user install still answers every caller, MCP clients and hooks included, with a warning that decisions were not logged. Under an `access:` block the owner working on the machine that holds the store (the command line, a scheduled job, the librarian, a hook, or an agent on a local stdio server) is still answered, with the same warning, and every other caller is refused. This is intended. It is about this ledger only: a read of a sensitive location is also recorded in `access-audit.jsonl`, and fails when that file cannot be opened.

  The full rules are in [sections 12 and 13 of the access design](docs/design/access.md#12-the-decision-log-unsealed-rows-and-re-sealing). Treat content written to the log, an edit or deletion `verify` does not detect, or data returned before its decision is logged where the first item promises a row first and the ledger can be written, as in-scope. So is data returned under an `access:` block to any caller the third item says is refused. The owner's counted reads, the counts an abrupt end loses, and the answers the third item allows while the ledger cannot be written are documented behaviour, not a vulnerability
- **Installation key, signed stores and writer acceptance** — every installation has an Ed25519 key, made on first use and kept in a machine-local private file (`athenaeum keys show|rotate|revoke`). Separately held stores sign records on write and verify them on arrival, and a new writer is accepted deliberately by its full fingerprint (`athenaeum writers`). Treat a key leak, an unsigned or forged record honoured, or a writer honoured without acceptance as in-scope
- **Break-glass grants** — `athenaeum access break-glass` gives one principal a read-only grant on one store that expires (at most 30 days), only as an act from a local channel, and records it in the decision log. Treat a break-glass grant that allows a write, outlives its expiry, or is made from a non-local channel as in-scope
- **Example hooks under `examples/claude-code/`** — the shell hooks touch `~/.cache/athenaeum/config.env` (which on 1Password-bootstrap setups contains `ANTHROPIC_API_KEY`) and inject text into Claude Code's context. Treat vulnerabilities in them as library vulnerabilities — command injection, path traversal, secret leakage, and symlink attacks are all in-scope. `config.env` is written **in plaintext**; `session-start-recall.sh` restricts it to `0600` (cache dir `0700`) on every run regardless of the file's prior mode, but this is OS-file-permission protection, not encryption — it does not protect the key from another process running as the same OS user (athenaeum#1179).

The raw intake is intentionally append-only. Attacks that rely on overwriting trusted entities are out of scope unless they bypass the append-only invariant.

## chromadb advisories

Four advisories are open against every `chromadb` release in the range Athenaeum allows (`>=0.5.0,<2.0`, the optional `[vector]` extra), and no chromadb release fixes them yet. Last re-checked on 2026-12-20: the newest chromadb release is still 1.5.9, every advisory's affected range still ends at 1.5.9 (`<= 1.5.9`), and none lists a patched version:

| Advisory | Severity | What it is |
| --- | --- | --- |
| GHSA-f4j7-r4q5-qw2c | critical | Code injection before authentication, through the collections endpoint |
| GHSA-36p7-vc44-83pf | critical | Code injection by an authenticated caller, through the collection update endpoint |
| GHSA-2wm9-hf6c-p5cr | high | Any authenticated user can read or change any tenant's collections |
| GHSA-xph7-9rjv-w5fr | high | The simple role provider does not check which tenant a permission applies to |

All four are flaws in chromadb's **HTTP server**. Athenaeum uses chromadb **embedded**, inside its own process (`chromadb.PersistentClient`), and does not start or connect to a chromadb server. `tests/test_chromadb_embedded_only.py` fails if anything under `src/athenaeum` uses `HttpClient`, `AsyncHttpClient`, `chromadb.server`, `chroma run` or `trust_remote_code`, so this statement stays true.

The `chromadb` package also installs a `chroma` command that can start that server. **Do not run `chroma run` (or any chromadb server) over Athenaeum's vector index directory**; doing so exposes the index to these advisories.

## orjson advisories

Four advisories are open against every current `orjson` release, and none has a fixed release yet. Last checked on 2026-12-27: the newest `orjson` release is 3.13.0, which all four affect:

| Advisory | Severity | CVE |
| --- | --- | --- |
| GHSA-x24x-6cph-g679 | critical | CVE-2026-120506 |
| GHSA-8w9h-qcf8-jg86 | high | CVE-2026-111182 |
| GHSA-gxwc-9pfr-x84p | high | CVE-2026-111186 |
| GHSA-xx49-6mph-j9xm | medium | CVE-2026-111189 |

`orjson` is not a dependency of Athenaeum. It arrives with `chromadb`, which only the optional `[vector]` extra installs. In chromadb 1.5.9 only the HTTP server and the HTTP clients use it, and Athenaeum uses neither (see "chromadb advisories" above). `tests/test_orjson_not_reached.py` fails if anything under `src/athenaeum` imports `orjson`, or if building, searching, refreshing or pruning the vector index calls `orjson.loads` or `orjson.dumps`.

## Out of scope

- Issues in `[vector]` dependencies (report upstream to chromadb)
- Issues in the Anthropic SDK (report upstream to anthropic-sdk-python)
- Social-engineering attacks against maintainers or downstream adopters
