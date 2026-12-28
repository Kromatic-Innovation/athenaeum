# Environment variables and configuration

**Reference page.** Settings resolve in the order **CLI flag > environment variable >
`<knowledge_root>/athenaeum.yaml` > built-in default**, so a one-off shell export beats the
yaml without requiring an edit.

For the exhaustive per-knob reference, see [configuration](configuration.md).

## On/off values

Every environment variable that switches something on or off reads its value the same
way, after trimming surrounding whitespace and ignoring case:

| Value | Meaning |
|---|---|
| `1`, `true`, `yes`, `on` | on |
| `0`, `false`, `no`, `off`, or empty | off |
| unset | the knob's default (or the next source in the precedence order) |
| anything else | a warning naming the variable is logged and the value is ignored, as if unset |

A few switches that must fail closed (for example `ATHENAEUM_GIT_HOOKS_AND_SIGNING`,
`ATHENAEUM_SENSITIVITY_ROUTING_ENABLED` and the decision-provider redaction switch) raise a
configuration error on an unrecognized value instead of ignoring it. `ATHENAEUM_DISABLED` and
`ATHENAEUM_SERVE_SENSITIVE_READS` keep their own vocabularies, documented with each.

## The common knobs

The table below covers the common knobs. The exhaustive list — every env var,
yaml key, and CLI flag with its code default and precedence chain — lives in
[`configuration.md`](configuration.md).

| Variable | Required | Description |
|----------|----------|-------------|
| `ANTHROPIC_API_KEY` | For `run` under the default `api` provider (not with `--dry-run` or `llm.provider: claude-cli`) | API key for Tier 2/3 LLM calls and the per-turn topic extractor. `run`/`ingest`/`session-end`/`drain` read it from their own process environment only — see "Credentials" below |
| `ATHENAEUM_CLASSIFY_MODEL` | No | Override Tier 2 model. Precedence: env > `models.classify` in `athenaeum.yaml` > default `claude-haiku-4-5-20251001` |
| `ATHENAEUM_WRITE_MODEL` | No | Override Tier 3 model. Precedence: env > `models.write` in `athenaeum.yaml` > default `claude-sonnet-4-6` |
| `ATHENAEUM_LLM_PROVIDER` | No | LLM backend for the compile path: `api` (default, metered Anthropic API) or `claude-cli` (run the librarian on a Claude Code **subscription** via the `claude` binary, no API key). Precedence: env > `llm.provider` in `athenaeum.yaml` > `api`. Batch mode is API-only. See [`configuration.md`](configuration.md) → "LLM provider selection" |
| `ATHENAEUM_CLAUDE_CLI_BIN` | No | Path or name of the `claude` binary for the `claude-cli` provider (default: `claude`, resolved on `PATH`) |
| `ATHENAEUM_CLAUDE_CLI_TIMEOUT` | No | Per-call timeout in seconds for the `claude-cli` subprocess (default: `300`) |
| `ATHENAEUM_RESOLVE_MODEL` | No | Override the contradiction-resolver model (default: `claude-opus-4-7`) |
| `ATHENAEUM_RESOLVE_MAX_PER_RUN` | No | Cap resolver calls per ingest run (default: `250`) |
| `ATHENAEUM_MAX_API_CALLS` | No | Run-level API call budget for `athenaeum run`. Precedence: `--max-api-calls` CLI flag > env > `librarian.max_api_calls` in `athenaeum.yaml` > default `800`. Env `0` is valid and defers the entire intake (writes `wiki/_deferred_work.md` and logs the DEGRADED summary); the CLI flag rejects `0` |
| `ATHENAEUM_MAX_FILES` | No | Per-run intake batch size for `athenaeum run`. Precedence: `--max-files` CLI flag > env > `librarian.max_files` in `athenaeum.yaml` > default `50`. Env `0` is valid (defer-everything window); the CLI flag rejects `0` |
| `ATHENAEUM_BATCH_MODE` | No | Opt-in [Batch API](https://platform.claude.com/docs/en/build-with-claude/batch-processing) mode for `athenaeum run`: tier-2/tier-3 calls are submitted as batches at a 50% token discount. Latency-tolerant — most batches finish within an hour, 24h worst case — intended for the nightly run. Precedence: `--batch-mode` / `--no-batch-mode` CLI flags > env > `librarian.batch_mode` in `athenaeum.yaml` > default off (`--no-batch-mode` forces the synchronous path even when env/yaml turn batch mode on) |
| `ATHENAEUM_RESOLVE_AUTO_APPLY` | No | Auto-apply high-confidence resolutions (default: `true`). See [`../design/auto-resolve.md`](../design/auto-resolve.md) |
| `ATHENAEUM_RESOLVE_AUTO_APPLY_THRESHOLD` | No | Confidence floor for auto-apply, in `[0.0, 1.0]` (default: `0.90`) |
| `ATHENAEUM_RESOLVE_FULL_BODY_TOKEN_CAP` | No | Per-side body cap for the resolver's full-body context, ~4 chars/token (default: `1500`; must be positive) |
| `ATHENAEUM_CACHE_DIR` | No | Cache root for the librarian's embedding/cluster pass (default: `~/.cache/athenaeum`) |
| `ATHENAEUM_TOPIC_MODEL` | No | Override query-topic model. Precedence: env > `models.topic` in `athenaeum.yaml` > default `claude-haiku-4-5-20251001` |
| `JEV_API_KEY` | No | API key for the optional Jev decision provider. Supplied the same ways as `ANTHROPIC_API_KEY` (see "Credentials" below) |
| `JEV_BASE_URL` | No | Endpoint the optional Jev decision provider POSTs to (default: `https://api.typesafe.ai/v1/systemone`). **It changes where decision text is sent:** with it set, every decision payload goes to that URL, along with the `JEV_API_KEY` bearer token, in place of the default endpoint. It must be an `https://` URL; any other scheme is refused at startup so the bearer token is never sent in the clear. Set it only to a host you control or trust; redaction (`llm.decision_providers.<knob>.redact_outbound`, on by default; email and phone only) applies before the payload leaves either way. See "Decision providers and outbound text" below |
| `ATHENAEUM_RESOLVE_DECISION_PROVIDER` | No | Decision provider for the contradiction resolver: `none` (default) or `jev`. Precedence: env > `llm.decision_providers.resolve.provider` in `athenaeum.yaml` > `none` |
| `ATHENAEUM_RESOLVE_DECISION_PROVIDER_REDACT_OUTBOUND` | No | Whether decision text is passed through outbound redaction before it is sent. Redaction covers email addresses and phone numbers only; SSNs, card numbers, API keys, street addresses, and obfuscated or full-width emails pass through unchanged. **Default: `true`.** Precedence: env > `llm.decision_providers.resolve.redact_outbound` in `athenaeum.yaml` > `true`. Accepted values: `true`/`1`/`yes`/`on` (redact) and `false`/`0`/`no`/`off` (send unredacted); unset or empty uses the next source. Any other value is a configuration error, so a typo cannot silently turn redaction off |
| `KNOWLEDGE_REBUILD_TIMEOUT` | No | Outer wall-clock limit, in whole seconds, for a `session-end` run (default: `900`; a non-numeric value falls back to `900`). `athenaeum session-end` derives its own inner deadline from it (this value minus a safety margin) so it can stop cleanly and commit partial progress before an external `timeout` wrapper using the same variable would kill it |
| `ATHENAEUM_PYTHON` | No | Python interpreter used by the example hooks (default: `python3`) |
| `AUTO_RECALL` | No | Per-turn recall on/off, using the on/off values above (hook shell env; overrides `athenaeum.yaml`'s `auto_recall`). Default: `true` |
| `SEARCH_BACKEND` | No | `fts5` or `vector` (hook shell env; overrides `athenaeum.yaml`'s `search_backend`). Default: the resolved `search_backend`, `vector` on a default install |

Three more variables name where the knowledge tree lives. They predate
`athenaeum.yaml` and keep older MCP and hook configurations working:

| Variable | Description |
|----------|-------------|
| `KNOWLEDGE_ROOT` | Knowledge root the shipped hook adapter resolves the `wiki/` directory under, when set in the process environment or in `~/.cache/athenaeum/config.env`. Default: `~/knowledge` |
| `KNOWLEDGE_RAW_PATH` | `athenaeum serve` and the Claude Code `rebuild` worker: overrides the `raw/` root, independently of `KNOWLEDGE_WIKI_PATH`. For `serve` it must be `<path>/raw`; the `rebuild` worker also takes a folder inside it. Any other value is refused (exit 1). Default: `<path>/raw` |
| `KNOWLEDGE_WIKI_PATH` | `athenaeum serve`: overrides the `wiki/` root, independently of `KNOWLEDGE_RAW_PATH`. It must be `<path>/wiki` or the root of a surface that holds pages directly under `<path>`; any other value is refused (exit 1). Default: `<path>/wiki` |

The `athenaeum-claude-lifecycle` hooks also read these (the full table is in
[Passive recall via hooks](../guides/sidecar.md)):

| Variable | Description |
|----------|-------------|
| `KNOWLEDGE_LOCK_PATH` | `drift-check`: the librarian run lock whose live holder silences the drift report. Default: `$KNOWLEDGE_ROOT/.athenaeum.lock` |
| `KNOWLEDGE_SESSION_ID` | `rebuild`: scopes the ingest to one session when `--session` is not given. Default: `$CLAUDE_CODE_SESSION_ID` |
| `KNOWLEDGE_REFERENCES_SESSION_ID` | `rebuild`: the session reference determination runs for when `--references-session` is not given. Default: the ingest session |
| `KNOWLEDGE_REBUILD_SETSID` | `rebuild`: `1` starts a new session before the run. Default: unset |
| `OP_TOKEN_PREFER_ENV` | `index-check`: `1` keeps an inherited `OP_SERVICE_ACCOUNT_TOKEN` instead of reading the keychain item. Default: unset |

**One resolution rule, every entry point** (issue athenaeum#2458). There is a
single answer to "which backend answers a recall query", and it is
`athenaeum.recall_settings.resolve_search_backend`: `athenaeum.yaml`'s `search_backend`
over the shipped default `vector` (`config_core._DEFAULTS["search_backend"]`). The
`recall` CLI, the MCP `recall` tool, `athenaeum context`,
`athenaeum codex-context`, the Codex Tier-2 adapter, the packaged
`athenaeum-claude-hook` adapter, `reindex`/`session-end`, `doctor` and the
shell hooks (whose `${SEARCH_BACKEND:-vector}` mirrors the same default) all
read that one value.

Two things still override it, in this order: `SEARCH_BACKEND` in the hook
shell environment, and an explicit `--backend` on a command that offers the
flag. Omitting `--backend` on `athenaeum context` / `athenaeum codex-context`
means "whatever is configured" — until athenaeum#2458 those two flags carried
their own `fts5` default, and that per-entry-point divergence
(issue athenaeum#2232) no longer exists.

`context.build_context` / `build_context_for_turn` take
`search_backend=None` by default and resolve it the same way, so an
in-process caller that omits the argument also gets the configured backend
rather than a fixed one.

The recall-cap ceiling has exactly one rule too
(`athenaeum.recall_settings.resolve_recall_cap_ceiling`):
`ATHENAEUM_RECALL_CAP_CEILING` env over `recall.cap.ceiling` yaml over
`RECALL_CAP_CEILING_DEFAULT`. `session-start-recall.sh` caches the resolved
**yaml** value into `config.env` as `RECALL_CAP_CEILING`; the env override is
applied per turn, never baked into that cache.

**Shell-env overrides.** `AUTO_RECALL` and `SEARCH_BACKEND` are read from the
shell environment after the hook sources `~/.cache/athenaeum/config.env`, so
exports in your shell profile beat the cached config. Intentional (lets you
A/B-test a backend without editing `athenaeum.yaml`), but it's the first
thing to check when the hook "ignores" a config change.

**Scheduled and scripted runs.** A routine whose prompt already carries all
of its input (a templated classifier, extractor or planner prompt) gains
nothing from the per-turn push: the pages it matches are matched on the
template's own words. The routine's launcher sets `AUTO_RECALL=false` in the
environment it starts that run with, and the per-turn push is skipped for
that run only. The explicit `recall` tool still works in that run, so a
routine that does want memory can still ask for it. The setting is per
process: the hook reads it from the environment it was started with, and
when it loads `~/.cache/athenaeum/config.env` it never overwrites a key the
process environment already has. So a launcher value beats the cached config,
and other sessions keep whatever their own environment or the cache says.

**Debugging the per-turn hook.** `user-prompt-recall.sh` is a thin launcher
for the packaged `athenaeum.claude_code_adapter`, and that adapter is
fail-silent by design — a recall failure, a missing index, or no matching
pages all exit `0` with nothing printed, rather than surfacing hook noise.
`ATHENAEUM_HOOK_DEBUG` is no longer read by anything in that path. To see
the error instead of the silence, run the same per-turn sequence directly:
`athenaeum context --stdin-json` with the hook's stdin JSON on stdin.

**Claude Code auth caveat.** Claude Code's own `CLAUDE_CODE_OAUTH_TOKEN` is
scoped to its inference endpoint, and the Anthropic Messages API rejects it
with `401 OAuth authentication is currently not supported`. The pipeline and
example hooks need a separate console API key (or `llm.provider: claude-cli`).

## Decision providers and outbound text

An external decision provider receives the text of the decision it is asked to
make. Three settings govern what leaves the machine:

- **Redaction is on by default.** `llm.decision_providers.<knob>.redact_outbound`
  (env `ATHENAEUM_<KNOB>_DECISION_PROVIDER_REDACT_OUTBOUND`; today the only
  knob is `resolve`) defaults to `true`, so choosing a provider does not send
  unredacted text unless you also write `redact_outbound: false`. What
  redaction removes is defined by `athenaeum.outbound_pii.redact_outbound_text`.
- **The endpoint is configurable.** `JEV_BASE_URL` redirects the payload to
  another URL; see its row above.
- **The provider is off by default.** With `none` nothing is sent.

## Credentials

How to supply `ANTHROPIC_API_KEY` / `JEV_API_KEY` is documented in one
place: the "Supplying an API key" section of
[`examples/claude-code/README.md`](../../examples/claude-code/README.md#supplying-an-api-key),
which covers:

- the environment versus `~/.cache/athenaeum/config.env`;
- which commands read `config.env` and which don't;
- using your own secret manager.

1Password is optional and off by default. The hook variables below matter
only if you opt into it.

`docs/reference/configuration.md` is generated from the settings modules' resolvers
and covers resolver-backed knobs only. The variables below are read by the
shell hook (and, for the two `OP_*` flags, by `op` itself), so they are
listed here instead.

**No secret manager is assumed, and nothing below has a default reference.**
A credential is fetched only when you name a source: a shell command, or an
explicit `op://` reference. With neither set, the hook spawns no credential
subprocess and spends no timeout. A command beats a reference when both are
set. See
[`../../examples/claude-code/README.md`](../../examples/claude-code/README.md)
("Using your own secret manager") for per-store commands.

| Variable | Read by | Description |
|----------|---------|-------------|
| `ATHENAEUM_ANTHROPIC_KEY_COMMAND` | `session-start-recall.sh` | Shell command whose stdout is `ANTHROPIC_API_KEY`, run through `sh -c` (so a pipeline works). Run at most once while a value is cached in `config.env`. No default |
| `ATHENAEUM_JEV_KEY_COMMAND` | `session-start-recall.sh` | Same, for `JEV_API_KEY`. No default |
| `ATHENAEUM_CRED_COMMAND_TIMEOUT_SECONDS` | `session-start-recall.sh` | Bound on a single credential command, whole seconds. Default `10`; a non-positive-integer value falls back to `10` |
| `ATHENAEUM_CRED_REFRESH` | `session-start-recall.sh` | `1` re-fetches from the configured source even when `config.env` already caches the credential. Default unset. `ATHENAEUM_OP_REFRESH` is the older name and still works |
| `ATHENAEUM_OP_KEY_PATH` | `session-start-recall.sh` | 1Password reference (`op://<vault>/<item>/credential`) for `ANTHROPIC_API_KEY`. **No default:** `op` is used only when this is set and the `op` gate below is open |
| `ATHENAEUM_OP_JEV_KEY_PATH` | `session-start-recall.sh` | Same, for `JEV_API_KEY`. No default |
| `OP_SERVICE_ACCOUNT_TOKEN` | `session-start-recall.sh`, `op`, the receipt-sealing key provider | 1Password service-account token. Setting it is one of the two ways to open the hook's `op` gate |
| `ATHENAEUM_OP_INTERACTIVE` | `session-start-recall.sh` | `1` opens the `op` gate without a service-account token and uses 1Password's interactive desktop-app integration; the two `OP_*` suppression flags are then NOT set. Default unset |
| `ATHENAEUM_OP_REFRESH` | `session-start-recall.sh` | Older name for `ATHENAEUM_CRED_REFRESH` above; still honoured. Default unset |
| `ATHENAEUM_OP_TIMEOUT_SECONDS` | `session-start-recall.sh` | Bound on a single `op read`, whole seconds. Default `10`; a non-positive-integer value falls back to `10` |
| `OP_LOAD_DESKTOP_APP_SETTINGS` | `op` | Set to `false` wherever `op` runs to stop its macOS App Data probe ("would like to access data from other apps"). The hook sets it on its own `op` calls unless `ATHENAEUM_OP_INTERACTIVE=1` |
| `OP_BIOMETRIC_UNLOCK_ENABLED` | `op` | Set to `false` alongside the flag above to stop the matching biometric-unlock prompt |

## Precedence and yaml shape

Settings are resolved in the order **CLI flag > env var > `<knowledge_root>/athenaeum.yaml` > built-in default**, so a one-off shell export beats the yaml without requiring an edit. The canonical reference for every knob — librarian budgets, model selection, contradiction/resolver tuning, recall/search, and hook environment — is [`configuration.md`](configuration.md). As one example, the resolver model lives under the top-level `models:` block, and the rest of the resolver's behavior knobs live under `resolve:`:

```yaml
models:
  resolve: claude-opus-4-7        # ATHENAEUM_RESOLVE_MODEL

resolve:
  auto_apply: true                # ATHENAEUM_RESOLVE_AUTO_APPLY (default: true)
  auto_apply_threshold: 0.90      # ATHENAEUM_RESOLVE_AUTO_APPLY_THRESHOLD, [0.0, 1.0]
  full_body_token_cap: 1500       # ATHENAEUM_RESOLVE_FULL_BODY_TOKEN_CAP, per-side body cap (~4 chars/token)
```

When `auto_apply` is on and a proposal's confidence meets or exceeds `auto_apply_threshold`, the pending-question block is auto-flipped to answered with an `Auto-resolved: true` audit-trail tag. See [`../design/auto-resolve.md`](../design/auto-resolve.md) for the full lane, including how to disable, lower the threshold, or reverse an auto-resolution.

**Alternative model gateways.** All model calls go through the Anthropic SDK, which honors `ANTHROPIC_BASE_URL` — so a LiteLLM proxy or any Anthropic-compatible gateway can serve alternative models with zero code change. Only Claude models are first-party tested.

## See also

- [Configuration](configuration.md) — every key, with defaults and precedence chains.
- [Provider](../modules/provider.md) — what the `api` and `claude-cli` backends each honor.
- [Librarian](../modules/librarian.md) — the budget and lock the run-level knobs bound.
- [Daily operation](../guides/daily-operation.md) — which command reads which knob.
