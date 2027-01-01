# Athenaeum

[![PyPI version](https://img.shields.io/pypi/v/athenaeum.svg)](https://pypi.org/project/athenaeum/)
[![Python versions](https://img.shields.io/pypi/pyversions/athenaeum.svg)](https://pypi.org/project/athenaeum/)
[![License](https://img.shields.io/pypi/l/athenaeum.svg)](https://github.com/Kromatic-Innovation/athenaeum/blob/main/LICENSE)

**Compiled, provenance-carrying memory for AI agents whose knowledge has outgrown a flat memory file.**

## Quick start

athenaeum needs **Python 3.13 or later** and `git`. The `uv` command below
fetches Python 3.13 for you if your system Python is older.

The 3.13 floor is a CI-scope choice, not a technical requirement: nothing in
athenaeum or its dependencies needs a 3.13 feature, but CI tests one Python
version at a time and the package declares only the version CI verifies.
There is no plan to test or declare 3.11 or 3.12; see
[Supported Python version](CONTRIBUTING.md#supported-python-version).

```bash
uv tool install --python 3.13 'athenaeum[mcp]'
athenaeum --version
athenaeum test-mcp    # smoke-tests remember/recall against a scratch dir
```

The later steps (`athenaeum run`, which compiles notes) need a logged-in `claude` CLI or an `ANTHROPIC_API_KEY`; see [Supplying an API key](docs/guides/install.md#i-want-to-supply-an-api-key-without-1password).

**That block needs no API key.** `test-mcp` runs against a scratch directory,
so you can confirm the install works before wiring anything up or spending API
budget.

**Plain `pip` on Python 3.12 or older cannot install the current release.**
It stops with `No matching distribution found for athenaeum`, listing only
old versions such as 0.15.0, or it quietly installs one of those old
releases. Neither means the package is broken: your interpreter is older than
the 3.13 floor. Use the `uv` command above, or run `pip` from a Python 3.13
environment.

See [Install](docs/guides/install.md) for the `PATH` setup `uv tool install`
needs, and the wrong-interpreter warning to check against if `athenaeum --version`
ever looks stale. No git identity is needed (`init` sets a repo-local one if you have none).
Only the current release is supported; see the [support policy](docs/guides/install.md#support-policy) and
[what counts as stable](docs/guides/stability.md).
Upgrading an existing install? See [Upgrading](docs/guides/upgrading.md).

The `[mcp]` extra in the install command above is required by `athenaeum serve` and
`athenaeum test-mcp`. Now set up your knowledge directory:

```bash
# Create a knowledge directory (default: ~/knowledge)
athenaeum init

# Wire it into Claude Code — it auto-starts with every session
claude mcp add --scope user athenaeum -- athenaeum serve --path ~/knowledge
```

> **Extras:** `[mcp]` is all a fresh install needs. `[vector]` adds semantic search;
> without it `athenaeum init` writes `search_backend: fts5`, so the first `session-end`
> logs no fallback warning. Change it to `vector` after you install the extra.
> See [Install](docs/guides/install.md) for both extras.

Then check the install (read-only):

```bash
athenaeum doctor
```

On a fresh install, steps you have not done yet show as `WARN` with
`setup pending` and the command that finishes each one; `doctor` still exits
`0`. Only something present but broken is a `FAIL` and exits non-zero. See
[sample output](docs/guides/install.md#i-want-to-check-what-is-set-up).

After an upgrade, `doctor` also checks `athenaeum.yaml` for removed and unknown
keys: a removed key that would stop a stage is a `FAIL`, an ignored or misspelt
one a `WARN`. See
[Upgrading](docs/guides/upgrading.md#i-want-to-check-my-config-for-removed-or-unknown-keys-before-an-upgrade-takes-over).
Its `storage_layout` row is a `FAIL` when the store still holds data in a form
the release no longer reads; `athenaeum run` refuses such a store until you run
`athenaeum storage migrate --apply`.

Run it again once you have finished the quick start (through
`athenaeum session-end`): `search_index` is then OK. `mcp` is OK only after you
run the `claude mcp add` line above; `init`, `doctor`, `run` and `session-end`
do not register the server, so it stays `WARN` until you do. `hooks` stays
a `WARN` because the per-turn recall hook is optional and the quick start does
not wire it (see [Per-turn recall via hooks](docs/guides/sidecar.md)).
The session-start, session-end and pre-compact hooks ship as the
`athenaeum-claude-lifecycle` console script, with one subcommand per hook; the same
guide lists them and the `settings.json` entries that register them.

Once wired up, your agent can call many tools. The two you will use most are `remember`, to write an
observation, and `recall`, to search the compiled wiki; the rest (reading a whole entity, listing
and answering pending decisions, and so on) are there when you need them. A round-trip looks like this:

> **You:** Jordan's partner is Priya; they met at Stanford GSB.
>
> *Claude calls `remember(...)`. A raw observation lands in
> `~/knowledge/raw/claude-session/…md`.*

Nothing is in the wiki yet — `remember` only appends. Compile it by hand now;
once you run `athenaeum schedule install`, compilation runs nightly:

```bash
athenaeum run                    # add --dry-run to inspect without writing
athenaeum status
```

`athenaeum init` already chose the compile provider and printed it. If it
found a logged-in `claude` CLI it selected `claude-cli`, and compiles use that
login with no key (they draw on your Claude Code plan's usage limits; about
2,800 to 7,000 tokens and 17 to 50 s per note, measured on 0.28.0, 0.29.0 and 0.32.0 between 2026-11-20 and 2026-12-01, see [Install](docs/guides/install.md)).
An Anthropic API key is the alternative: `export ANTHROPIC_API_KEY=...` before
`athenaeum run` if `init` told you no login was found.

The librarian creates or updates Jordan's entity page, creates Priya's, and links them.
A later session asking *"who is Priya?"* gets the compiled page back from `recall`.

Two more commands you will use daily:

```bash
athenaeum session-end   # make this session's memories recallable now, not tonight
athenaeum decisions list   # anything the pipeline refused to resolve on its own
```

→ [Daily operation](docs/guides/daily-operation.md) ·
[Per-turn recall via hooks](docs/guides/sidecar.md) ·
[MCP tool reference](docs/modules/mcp.md) ·
[Glossary](docs/glossary.md)

<p align="center">
  <img src="https://github.com/Kromatic-Innovation/athenaeum/raw/main/docs/assets/athena.png" alt="Athena with her owl companion, holding an open book showing a knowledge graph" width="360">
</p>

## What is this?

A context window forgets everything the moment a session ends, and even within a session
it can't tell a durable fact ("Acme is a client") from a passing remark not worth
remembering ("the weather is nice"). And when two sessions disagree, most memory systems
resolve the contradiction silently rather than escalating it to a source of truth — such as
a human authority.

Athenaeum is a memory layer that sits outside any one agent session. Agents **write**
observations to an append-only intake log. A separate compiler — **the librarian** — turns
that raw stream into a structured, deduplicated **wiki** of entities. **Per-turn recall** injects
the relevant slice of that wiki back into context automatically, on every turn.

The result is memory that survives across sessions, across agents, and across a team — not
just across turns of one conversation.

> **Is this for me?** Three cases, in order of how well they are established:
>
> - **Your corpus no longer fits your agent's native memory.** Claude Code's auto memory
>   loads the first 200 lines or 25KB of its index and nothing more; past a few hundred
>   pages the agent is grepping a directory. If you have thousands of pages of people,
>   projects, decisions and retros, you are already past that line. This is the case
>   Athenaeum is being measured against, head to head, and the result decides whether the
>   project continues — see [use cases](docs/use-cases.md) §1.
> - **You need to know where a fact came from before you act on it.** Relationship and
>   client memory where a stale scraped value must never overwrite what a person told
>   you, and where contact data has to stay off the searchable corpus.
> - **Several agents, or agents and humans, write the same knowledge.** This is what the
>   write path is built for. It is the design goal, not yet a validated market: we run it
>   this way ourselves, but we have not confirmed that teams want it.
>
> If you are building a single-user chatbot that needs conversational continuity and
> your memory fits in a file, [mem0](https://github.com/mem0ai/mem0),
> [Letta](https://github.com/letta-ai/letta), or the agent's own memory is a better fit.

The full argument, including how this differs from Claude's built-in memory, Anthropic's
memory tool, RAG, and the existing agent-memory libraries, is in
[**Why Athenaeum**](docs/why-athenaeum.md).

## Key features

**A single librarian writes the wiki.** Multiple agents writing the same store produce
duplicate, drifting, and contradictory pages that nobody can arbitrate. One compiler is the
only writer, so the schema stays consistent, duplicates merge, contradictions get caught —
and everything a merge or a removal replaces is first copied to a local undo area, so a bad
merge can be undone within the undo window (`librarian.undo_window_days`, 7 days by
default), or through your storage medium after it (on a git store, one `revert`). A page that
moves to a private store is the exception: its undo copies are deleted.
→ [modules/librarian](docs/modules/librarian.md)

**Agents append; they never edit.** Once a bad write is in the store it is
indistinguishable from a good one. Intake is append-only, so the raw record survives the
write, and safety is a property of the structure rather than of trusting every agent to be a
careful writer. Once a raw record is compiled and retired, it is recoverable within the undo
window, or through your storage medium after it. → [modules/intake](docs/modules/intake.md)

**Sources rank; they don't race.** Last-write-wins lets a stale scraped fact quietly
overwrite something the user said directly. Every claim carries a source and, by
default, conflicts resolve through a fixed nine-tier precedence order, so low-authority data
does not clobber high-authority data. A [trust policy](docs/extending/trust-policy.md) you
install and set to `active` can decide field corrections differently.
→ [modules/conflicts](docs/modules/conflicts.md)

**Unresolvable conflicts go to a human, not a coin flip.** A memory system that silently
picks a side on every ambiguity will eventually pick the wrong one, and nobody will know to
check. Conflicts the pipeline can't settle land in a durable decisions queue you can list,
answer, and audit — `athenaeum decisions list` shows the one queue for every pending item (questions,
merge proposals, and more). An opt-in model can read the pages and recommend an answer. It
settles nothing by itself unless you also allow that, for two narrow, reversible kinds of item, and only
while it matches your own past answers. → [guides/decisions](docs/guides/decisions.md)

**Recall is scoped, and fails closed.** A scheduled agent that needs operational context
must not be able to reach PII or client-confidential pages — and "visible unless labeled
private" means one missed label is a leak. A restricted reader sees only what the `access:`
policy grants it, by store and location; a page's own labels do not decide.
→ [modules/sensitivity](docs/modules/sensitivity.md)

**Private values stay off pages, and only you let one stay.** A privacy rule says what one
kind of private information is and where it goes. One rule ships and needs no setting: when a
page is compiled, email addresses, phone numbers and street addresses move to a private place
and leave a pointer. A model may call a value private, but it cannot decide that one stays on a
page. When it is not sure, you get a question in `athenaeum decisions list`, and without an
answer the value stays private. The rules find what their detectors recognise, and nothing else.
→ [guides/privacy-rules](docs/guides/privacy-rules.md)

**The background compiler is bounded.** An unattended LLM batch job with no ceiling turns a
bad day into an unbounded bill, and two overlapping runs writing the same store is a
correctness bug. Every run takes a single-writer lock and enforces a hard per-run API
budget. API spending also has default limits of $10 per run and $20 per day; raise them
with `spend.max_usd_per_run` and `spend.max_usd_per_day` in `athenaeum.yaml`, or set a key
to `null` (the word `none` or `null` in the matching environment variable) for no limit. → [modules/librarian](docs/modules/librarian.md)

**Page recompile restructures oversized pages automatically, on by default.** Once scheduling is installed, it costs
model calls every night; the cost, bounds and off switch are in
[guides/nightly-cost](docs/guides/nightly-cost.md).

**Recall happens without being asked.** Memory an agent has to remember to look things up
in is memory that goes unused. Per-turn recall injects the relevant slice of the wiki into
context on every turn, no tool call required. → [Per-turn recall via hooks](docs/guides/sidecar.md)

**Runs on an API key or your Claude subscription.** Metering a separate API key for a
nightly batch job is a barrier when you already pay for Claude Code. One provider seam, two
transports, identical prompts either way. → [modules/provider](docs/modules/provider.md)

**Can be served remotely (experimental).** A host that cannot launch a local process,
such as ChatGPT or the Grok apps, can't reach a stdio memory server at all.
`athenaeum serve --transport http` serves the store over HTTPS behind your reverse proxy,
with OIDC bearer-token auth (`serve.auth.*`) and a `remote` serve profile that narrows
what leaves your machine, and each remote tool call is written to an audit log
(digests and page ids only, never page text). Experimental, and not covered by the `athenaeum.__all__`
compatibility promise: flags and keys may change in a minor release.
→ [guides/remote](docs/guides/remote.md)

**Transcript authorship can be attested (experimental).** The separate `athenaeum-witness`
package (the `witness` extra, which exact-pins the pre-release `athenaeum-witness==0.2.0rc1`
and also provides the `athenaeum-witness` command; see
[install](docs/guides/install.md)) keeps a hash-chained ledger recording how each prompt's
channel and kind were classified from process signals, with no prompt text stored, so a
transcript can later be checked against it. A ledger line is not proof that a person typed
the prompt.
Experimental, and not part of `athenaeum.__all__`: its CLI and formats may change in a
minor release. → [design/witness-ledger](docs/design/witness-ledger.md)

## Stability and versioning

- **Pre-1.0.** Athenaeum follows semantic versioning, but until 1.0 a minor
  version (0.x) may make breaking changes. Read the [CHANGELOG](CHANGELOG.md)
  before upgrading across a minor.
- **Compatibility promise.** It covers the names in `athenaeum.__all__`, which are the
  public Python API, and the documented surfaces listed in
  [What counts as stable](docs/guides/stability.md), such as the trust-policy interface.
  Everything else, including every other importable module and each CLI flag, config
  key and file format that page does not cover, is internal and may change.
- **Experimental surfaces** are marked as such where they are documented (remote
  serving with OIDC auth, the `athenaeum-witness` integration, and the source trust
  graph). They sit
  outside `athenaeum.__all__` and may change in any minor release without a
  deprecation cycle.
- **Removed surfaces.** 0.24.0 removed `athenaeum merges` and `athenaeum questions`
  (use `athenaeum decisions`), `athenaeum rebuild-index` (use `athenaeum reindex`),
  `athenaeum split-oversize` (use `athenaeum recompile`), seven one-shot repair
  commands, the legacy `block` / `error` / `resolved_block` keys in MCP responses,
  and a set of config keys and switches that had no effect or only turned
  always-on behaviour off. See [Upgrading](docs/guides/upgrading.md) for the
  command-by-command mapping and the [CHANGELOG](CHANGELOG.md) for the full list.
- **Security fixes** go to the latest release only; see [SECURITY.md](SECURITY.md)
  for supported versions and how to report a vulnerability.

## Status

Athenaeum is a side project, owned by Kromatic. Development continues at an
irregular cadence: releases happen when changes are ready, and issues are
triaged on a best-effort basis, so expect replies in days or weeks, not hours.
It is not in maintenance mode and it is not archived.

Security reports go to the mailbox named in [SECURITY.md](SECURITY.md). If the
project is ever discontinued, the repository will be archived and this README
will say so at the top.

## Where to go next

| | |
|---|---|
| **Why this exists** | [Why Athenaeum](docs/why-athenaeum.md) · [North star](docs/north-star.md) |
| **Get it running** | [Install](docs/guides/install.md) · [What runs unattended, and what happens when a prerequisite is missing](docs/guides/install.md#what-runs-unattended-after-install) · [Other clients and platforms](docs/guides/clients.md) · [Reading a shared store from a second install](docs/guides/shared-store-reader.md) · [Daily operation](docs/guides/daily-operation.md) · [Troubleshooting](docs/guides/troubleshooting.md) |
| **How it works** | [Module reference](docs/index.md#modules) — what each part does, reads, writes, and refuses |
| **Every knob** | [Configuration](docs/reference/configuration.md) · [Environment](docs/reference/environment.md) · [Data formats](docs/reference/data-formats.md) |
| **Extend it** | [Adapter contracts](docs/extending/) · [Storage surfaces](docs/extending/storage-adapter-contract.md) |
| **Everything** | [**docs/index.md**](docs/index.md) — the complete map |

## Known limitations

Stated plainly, because you will hit these:

- **Anthropic only.** The provider seam has two backends — the Anthropic API and the
  `claude` CLI. There is no OpenAI, local-model, or Ollama backend. But it's extensible and other providers can be added.
  If you are weighing whether a local model would be good enough, we measured two on
  the compile steps where mistakes cost most, on an Apple M2 Max with 96 GB of memory:

  | model | claim-kind (memory-type) accuracy | duplicate-check agreement | wrong merges (of 49) | time per duplicate check |
  |---|---|---|---|---|
  | Anthropic (current default) | 0.72 | 0.97 | 1 | about 2 s |
  | `llama3.3:70b` (local, via Ollama) | 0.70 | 0.955 | 3 | about 37 s |
  | `gemma3:27b` (local, via Ollama) | 0.62 | 0.92 | 9 | about 16 s |

  The 70B model comes close on accuracy but merges slightly more non-duplicates
  (3 vs about 1 of 49 pairs, a small sample), and is about 20 times slower. The
  Anthropic row uses the re-run figures. Method and caveats:
  [open-weight compile backend eval](docs/measurements/open-weight-compile-backend-eval-2026-12-10.md).
- **Single-owner by default, not multi-tenant.** Who may read what is decided by the
  `access:` policy in `athenaeum.yaml` (`athenaeum.access`); with no policy, the install
  has one owner. A page's `access:` and `audience:` frontmatter no longer filters reads, and
  the audience pin (`serve.audience`, `--audience`, `ATHENAEUM_AUDIENCE`) is gone. There is
  no per-user memory isolation **yet**. See
  [Moving to an access policy](docs/guides/access-migration.md).
- **The librarian is a batch job.** Compilation runs nightly once scheduling is installed (`athenaeum schedule install`); `session-end` closes
  the same-day gap (as does `athenaeum schedule install --interval`, which compiles
  [during the day](docs/guides/daily-operation.md#i-want-intake-compiled-during-the-day)),
  but there is no streaming write path to the wiki.
- **Storage is markdown on disk.** The storage-adapter seam exists, but no database-backed
  wiki ships in-tree today.
- **Reasoning-tier screening is off by default.** The T2 tier can auto-apply a merge with
  no human review, so it stays opt-in. So does letting `athenaeum triage run`
  [settle an item without you](docs/guides/decisions.md#letting-triage-settle-an-item-without-you).
- **Undo is short; the storage medium keeps the backup.** Athenaeum copies what a merge or
  a removal replaces into a local undo area and purges it after the undo window
  (`librarian.undo_window_days`, 7 days by default). After that, recovery is through your
  storage medium: git history for a git store, the service's version history for a synced
  folder. A plain directory has none. A page that a privacy rule moves to a private store
  leaves no undo copy, and there is no undo command for the move. See [the undo window](docs/design/undo-window.md).

Full list: [docs/index.md#limitations](docs/index.md#limitations).

## Contributing

Development setup, branch flow, and the review gate are in
[CONTRIBUTING.md](CONTRIBUTING.md). Security policy: [SECURITY.md](SECURITY.md).

## Getting help

Open an issue at
[Kromatic-Innovation/athenaeum](https://github.com/Kromatic-Innovation/athenaeum/issues).

## License

Apache 2.0. See [LICENSE](LICENSE).
