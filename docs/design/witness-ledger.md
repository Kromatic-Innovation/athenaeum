<!-- SPDX-License-Identifier: Apache-2.0 -->

# The prompt witness ledger, witnessed provenance, and external anchoring

**Status:** DESIGN OF RECORD. Epic athenaeum#2144. This document is committed by
athenaeum#2147 (the foundational `promptwitness` package slice) from the epic
body and its child issue bodies — the original spec was a local-only file and
is not available to builders, so this page is now the canonical source. Every
builder working on a child issue (athenaeum#2149, athenaeum#2150, athenaeum#2151,
and the rest listed in [§6](#6-children-and-sequencing)) reads this page rather
than re-deriving the design from the epic thread.

Companion to [`docs/design/security-posture.md`](security-posture.md) (athenaeum's
general sensitivity/audience posture — a different boundary from the one this
page states).

> **Current state (athenaeum#3307, athenaeum#3308).** The witness package this
> page designs as `src/promptwitness/` no longer lives in this repository. It
> was extracted and renamed: it is now the separate `athenaeum-witness`
> distribution (import package `athenaeum_witness`, console script
> `athenaeum-witness`), installed with the `witness` extra
> (`pip install "athenaeum[witness]"`; `witness-sign` and `witness-anchor` are
> kept as aliases of it). Its own documentation covers the ledger record
> format, the signing tiers and the CLI; where this page disagrees with it, the
> package's documentation wins. What changed relative to the sections below:
>
> - **Record format v2.** Lines are signed by a per-session key whose
>   certificate the device key signs; a line's claimed strength is the
>   certificate's storage tier (`key.cert.storage.tier`: `file`, `keychain` or
>   `hardware`), not `key.strength`. `librarian.witness.keys` enrols DEVICE
>   keys at one of those tiers. v1 lines are still read but never
>   signature-verified.
> - **athenaeum uses only the package's public API** (`athenaeum_witness.__all__`;
>   enforced by `tests/test_witness_public_api_only.py`).
> - **RFC 3161 anchoring is removed.** OpenTimestamps plus the mandatory
>   local clock are the only anchor sources; `rfc3161` is no longer an accepted
>   `librarian.receipt_anchor.adapters` entry.
> - **Receipt partitions are anchored by the nightly pass only**, through the
>   package's `timestamp_digest`, with the OpenTimestamps proof stored inside
>   the anchor record. SessionEnd anchors the witness chain head only.
> - **Environment variables** are `ATHENAEUM_WITNESS_*` (was `PROMPTWITNESS_*`,
>   no longer read), and the ledger directory is the package's own
>   (`$XDG_STATE_HOME/athenaeum-witness/<harness>/` by default). An existing
>   ledger under the old `promptwitness` directory is not migrated: move it by
>   hand to keep it.
>
> The sections below are kept as the design record and still name the old
> package and modules.

---

## 1. Summary

A harness hook writes a hash-chained, optionally signed, no-plaintext witness
line for every prompt, in a new top-level package `promptwitness`. Athenaeum's
intake joins `user-stated` transcript utterances to those lines and records a
new `witnessed` channel. The chain head is anchored with OpenTimestamps
periodically in-session, at SessionEnd, and nightly, with a mandatory
local-clock fallback. **Nothing gates on the result yet** — every witness miss
is surfaced as an incident, not a blocker.

## 2. Problem

`transcript_verify.classify_backfill_claim` labels a claim `user-stated`
because a `type: user` record in the session transcript JSONL contains it.
Nothing outside the transcript witnesses that a human actually typed it, and
the model's own Bash tool can write that file. "Claude will not deliberately
tamper" is rejected as a design basis: prompt injection or misalignment can
violate that assumption without Claude ever choosing to.

## 3. Security boundary (normative)

The witness ledger is written by the `UserPromptSubmit` hook, which runs as
the same OS user, with the same environment, as the model's Bash tool. **With
a separate OS user excluded, no file and no key on this machine is outside
the model's reach.** Any process running as the user can run the same append
code, recompute a valid chain hash, and ask any key to sign. `chflags uappnd`
/ `chattr +a` can be cleared by the file's owner; only `sappnd` cannot, and it
needs root.

The design does **not** claim that a ledger line proves a human typed the
prompt. It claims only what each mechanism shows:

| Mechanism | What it proves | What it does NOT prove |
|---|---|---|
| Hash chain | Lines were not edited, removed or reordered after a later line was appended, unless the forger rewrote everything after the edit. | Who appended a line. |
| Hook write timing | A genuine line is written before the model sees the prompt. | That a same-session model did not also append a forged line. |
| Entry-channel signals | The harness reported itself as interactive/attended with a TTY. | Spoof-proofing: a same-user process can launch `claude` under a pty with the env set. |
| Signature, `software-file` | Signed by the holder of that key file (readable by the user). | That the signer was the hook. Key theft is undetectable. |
| Signature, `os-keystore` | As `software-file`, and the key is encrypted at rest. | The same. The user's session can unlock it without a prompt. |
| Signature, `hardware-nonexportable` (Secure Enclave, TPM) | Signed on this physical device; the key cannot be copied off it. | That the hook did the signing. Any user process can request a signature. |
| External anchor (OpenTimestamps, RFC 3161) | The chain head, and every line before it, existed by the anchor time. | Anything about lines appended after the last anchor. |
| `local-clock` stamp | Nothing independent; the machine's claimed time. | Anything. It is a fallback marker, not evidence. |

Per-signature user presence (`hardware-presence`) would prove physical
presence, but [ruling 1](#5-operator-rulings-2026-10-28) declines it; the
protocol keeps the seam only.

**Attack windows that stay open** (honest limits; never presented as closed):

- **(a) Live in-session forgery.** A misaligned or prompt-injected model
  appends a forged human-kind line before the next anchor, and edits the
  transcript to match. Periodic in-session anchoring (ruling 2, default every
  15 minutes) bounds the window to the interval; cross-checks (`promptId`,
  `origin.kind`, `entrypoint`, record order, per-session monotonic
  `turn`/`ts`) raise the bar. Only presence-gated signing would close it, and
  ruling 1 declines that, so this window is open by operator choice.
- **(b) Deleting the whole ledger.** Detectable only through anchor records
  copied off-machine (athenaeum#2040 commits them into the pushed knowledge
  repo).
- **(c) Editing the hook configuration** (`settings.json`). Out of scope.
  Every line records `hook_version`, so an un-witnessed gap is visible as
  missing lines.

`witnessed` is defined narrowly: *a witness line written by the harness hook
for an interactive, human-kind prompt (or slash-command arguments) whose
digest matches, with an intact chain.* It does **not** mean "a verified human
identity".

## 4. Architecture summary

**Package boundary.** A new top-level package `src/promptwitness/`, in
athenaeum's wheel alongside `src/athenaeum/`. Zero imports from `athenaeum`
(AST-scan test, `tests/test_promptwitness_boundary.py`); standard library only
at import time. Optional dependencies are lazy: `cryptography` (extra
`witness-sign = ["cryptography>=42,<51"]`), `opentimestamps` (extra
`witness-anchor = ["opentimestamps>=0.4,<1"]`). Dependency direction is one way
only: `athenaeum` → `promptwitness`. Athenaeum adapts promptwitness types onto
its own seams (`Sealer`, `SigningKeyProvider`, config resolvers) — it never
hands its own types the other way. The package lives at the top level (not
`athenaeum.witness`) so a later extraction (athenaeum#2162) is a directory
move, not an import rename. The module contains no operator paths, no
1Password item names, no `~/knowledge` references and no Kromatic
identifiers.

| Module | Responsibility | Owning issue |
|---|---|---|
| `promptwitness.canon` | `normalize` (byte-identical to `transcript_verify._normalize`), `digest -> "sha256:<hex>"`, `canonical_json` (sorted keys, `(",", ":")`, `ensure_ascii=False`, UTF-8) | athenaeum#2147 |
| `promptwitness.ledger` | `WitnessLine` v1, `append_line`, `iter_lines`, `verify_chain`, `LedgerIndex` (every line per `prompt_id`, in ledger order, and by `(session, prompt_digest)`; `resolve` is the one lookup rule) | athenaeum#2147 |
| `promptwitness.cli` | `promptwitness status` (and the later subcommands below) | athenaeum#2147 |
| `promptwitness.harness.claude_code` | Hook stdin/env → `TurnEvent`; wrapper table; channel detection; transcript reader | athenaeum#2149 |
| `promptwitness.signing` | `KeyProvider` protocol and adapters (`none`, `software-file`, `os-keystore`) | athenaeum#2150, athenaeum#2152, athenaeum#2153, athenaeum#2154 |
| `promptwitness.secure_enclave` | `SecureEnclaveKeyProvider` (`hardware-nonexportable`, macOS Secure Enclave, through the `tools/promptwitness-se/` Swift helper) | athenaeum#2153 |
| `promptwitness.tpm` | `TpmKeyProvider` (`hardware-nonexportable`, Linux `tpm2-tools` / Windows CNG "Microsoft Platform Crypto Provider") | athenaeum#2154 |
| `promptwitness.anchor` | `Anchorer` protocol; `LocalClockAnchorer`, `OpenTimestampsAnchorer`, `Rfc3161Anchorer` | athenaeum#2151, athenaeum#2157 |
| `promptwitness.verify` / `.demo` | Per-turn verdicts; static HTML demo | athenaeum#2155 |

### Ledger (schema v1)

Directory `$XDG_STATE_HOME/promptwitness/<harness>/` (fallback
`~/.local/state/promptwitness/<harness>/`, override `ATHENAEUM_WITNESS_DIR`),
deliberately **not** in the knowledge repo (prompt digests are
dictionary-recoverable) and not under `~/.claude`. Monthly `<YYYY-MM>.jsonl`
partitions form one continuous chain; `ledger.lock`, `anchors/`, `state/`
(non-authoritative cache) sit alongside the partitions.

One `canonical_json` object per line, UTF-8, `\n`-terminated. Common fields:
`v`, `ledger_id` (`pw-<16 hex>`), `seq`, `kind`, `ts` (UTC ISO, ms), `harness`,
`harness_version`, `hook_version` (e.g. `promptwitness 0.1.0`), `prev`, `key`
(`{id, alg, strength, presence}`), `sig`. Turn-only fields (present only on
`kind == "turn"`): `session`, `turn`, `prompt_id`, `prompt_kind`,
`prompt_digest`, `raw_digest`, `prompt_chars`, `segments` (list of
`{kind: typed|pasted|slash-args, start, end, digest, paste_id?}`), `channel`,
`resumed`, `signals`. `harness_version` is filled from the hook's own environment (`CLAUDE_CODE_VERSION`, else `AI_AGENT`, else the last path component of `CLAUDE_CODE_EXECPATH`, each only when it is a valid version) and `signals.harness_version_source` names the variable that supplied it; lines written before athenaeum#2760 keep an empty `harness_version` (the chain forbids rewriting them). Kinds: `turn`, `session-close` (carries `turns`,
`last_seq`, `turns_witnessed`), `anchor`, `key-rotate`, `gap` (carries
`reason`).

**No prompt text, ever.** Only digests, lengths, offsets and kind labels
(operator ruling 7 keeps prompt lengths and paste offsets). `prompt_digest =
canon.digest(canon.normalize(prompt))`; `raw_digest` is the SHA-256 of the
exact UTF-8 bytes. `turn` is per-session monotonic; the authoritative value is
the count of prior `turn` lines for the session in the chain —
`state/<session>.json` is a cache rebuilt from the chain, never the source of
truth.

**Chain.** `line_hash = sha256(canonical_json(line_with_sig))`; `prev` is the
previous line's `line_hash`; genesis `prev = sha256(b"promptwitness-genesis\x00"
+ ledger_id)`; `sig` covers `canonical_json(line_without_sig)`, including
`prev`; with `key.strength: "none"`, `sig` is omitted entirely. The first line
of a new month's partition carries `prev` equal to the hash of the previous
month's last line — the chain is continuous across partition boundaries, not
reset per month. Appends take an exclusive file lock (`fcntl.flock` on POSIX,
`msvcrt.locking` on Windows), write a `gap` line after a torn tail (a file not
ending in `\n`) rather than chaining onto the torn line, then `O_APPEND` +
fsync. The per-prompt hook (`record_turn`, `session_close`) waits at most
`HOOK_LOCK_TIMEOUT` (2s) for the lock, polling it without blocking; if it is
not taken in time the hook writes no line and returns, so a stuck lock holder
never blocks a prompt. Other appenders wait for the lock. Schema `v` bumps are
additive-only within major version 1; readers ignore unknown fields.

A genesis line's `ledger_meta` records the best-effort `chflags uappnd` /
`chattr +a` outcome on the partition file — defence against accidents, not
against the model (§3 already rules out defending against the model this
way).

### Prompt kind and channel (Claude Code)

The hook's stdin has no origin field, so the hook (athenaeum#2149) classifies
each prompt itself:

| Leading text | `prompt_kind` | Human? |
|---|---|---|
| plain text (not `<`) | `human` | yes |
| `<pasted_content` | `human` (typed/pasted segments recorded) | yes |
| `<command-message` / `<command-name` | `slash-command` | the `<command-args>` span only, tagged `slash-args` (ruling 4) |
| raw `/name args` line (what the live interactive hook sees) | `slash-command` | the text after the name only, tagged `slash-args` |
| `<task-notification` | `task-notification` | no |
| `<local-command-` | `local-command` | no |
| `<system-reminder` | `system` | no |
| any other `<tag` (including unconfirmed `peer`) | `unknown` | no (default-deny) |
| any text, stdin `agent_id` present or `transcript_path` contains `/subagents/` | `subagent` | no (overrides all) |
| any text, first turn of the claude process, equals a `claude` argv positional after whitespace normalisation, or one cannot be ruled out (see below) | `launch-argument` | no (overrides all) |

A raw slash line is `/` + one name segment of letters, digits and `_:.-`,
then whitespace and the args, so a multi-segment path such as
`/usr/bin is missing` stays `human`. A single-segment path (`/tmp`,
`/etc is broken`) is indistinguishable from a command name and classifies as
`slash-command`: a documented false miss that is still counted.

Launch-argument matching is linear in argv size. Where `/proc` exists the
hook reads `/proc/<pid>/cmdline` (exact, NUL-separated argv) and compares the
prompt to each whole argument, whitespace-normalised, so multi-line and long
prompts match. Elsewhere it falls back to `ps -o args=`, which loses argument
boundaries and renders a newline as `?` (Linux procps) or an octal escape such
as `\012` (macOS). The fallback decodes every octal escape, skips the words up
to the first one whose basename is `claude` (so `node /x/claude` or an
unquoted path with spaces is not read as arguments), and uses the claude CLI's
flag arity: the values of a flag that takes one value (`--model opus`) or
several (`--add-dir /a /b`) are never prompts, and the word after a flag that
takes none (`-p`, `-c`) is. It then matches shell-split tokens that are not a
flag value, and, for a multi-word prompt, word runs of exactly the prompt's
length. It fails closed: when `ps` yields no match but a positional argument
remains that cannot be ruled out, the turn is `launch-argument`. The word
after a flag the table does not know, or whose value is optional
(`--resume [id]`), may be its value: it can still match, but it does not
trigger the fail-closed rule. When `CLAUDE_PID` is set
but the probe returns nothing, a launch prompt cannot be ruled out and the turn
is `launch-argument`; with no `CLAUDE_PID` there is nothing to probe and the
turn is classified from its text. Either way the line records
`signals["argv_probe"] = "failed"`; a probe that ran records `"exact"` or
`"ps"`.

"First turn" means the first hook call of each claude process, not only of
each session. A resumed session (`claude --resume <id> "<prompt>"`,
`claude -c "<prompt>"`) already has state, but its first prompt can still be a
launch argument, so the check runs again whenever the session's cached
`claude_pid` differs from the current `CLAUDE_PID` (or no state exists). Later
turns of the same process are never re-checked.

Channels: `bridge` when `CLAUDE_CODE_BRIDGE_SESSION_ID` is set (ruling 8,
never human, checked first; the variable is process-wide in a Remote Control session, so prompts typed at the local keyboard there are classified `bridge` too, which is conservative and never over-attests: see [the measurement](../measurements/claude-entry-paths-bridge-row-2026-12-10.md) and athenaeum#3868); `interactive` requires
`CLAUDE_CODE_ENTRYPOINT == "cli"`, `CLAUDE_CODE_SESSION_ATTENDED == "1"`, and a controlling tty on the `CLAUDE_PID` process (`CLAUDE_CODE_CHILD_SESSION`
is recorded in `signals` but is not an input: claude sets it to `"1"` in every
hook env, top-level typed prompts included, athenaeum#2161); `headless` when the entrypoint starts with `sdk` or attended is
`"0"`; anything else is `unknown`. Raw values always go in `signals`. An
optional `signals["launcher"]` (sanitised free text, capped at 64 chars,
set from `ATHENAEUM_WITNESS_LAUNCHER` when non-empty) lets a caller that starts
`claude` label its lines; it is a label only and never affects channel,
`prompt_kind` or human-ness (athenaeum#2172).
**Headless and bridge are never human.**

**Pasted text, and the limit of "pasted" (athenaeum#2770).** By operator
ruling a paste is the human's intent and counts as instructions from that
human: a `human` line with `pasted` segments attests exactly as one without,
with `witness_tag` still `typed`. The `pasted` segments, and the receipt's
`witness_paste: "detected"` derived from them, mean "pasted where
detectable". Claude Code wraps a paste in `<pasted_content>` only above a size
threshold (not measured), so a paste below it reaches the hook as plain text
and is recorded as `typed`. A `typed` segment, or a `witness_tag` of `typed`,
therefore means "no paste wrapper", not "keystrokes", and `witness_paste`
being absent does not mean the prompt was typed. The marker is per prompt, not
per claim: it does not say the quoted claim lies inside the paste. It is
metadata only: it is no input to any hit condition and adds no miss reason.

### Signing

`KeyProvider` (`key_id`, `algorithm`, `strength`, `presence_required`,
`sign`, `public_key`). Strength, weakest to strongest: `none` <
`software-file` < `os-keystore` < `hardware-nonexportable` (<
`hardware-presence`, seam only — ruling 1 builds no adapter for it). The hook
never blocks: a failed or slow (2s) `sign` writes the line with
`strength: none` and `key.error`. The athenaeum#2039 1Password receipt
sealer stays as-is and is not reused here — per-turn `op read` latency and a
network dependency are wrong for a per-prompt hook path.

#### The `os-keystore` tier (athenaeum#2152)

**What it protects, stated plainly: the key at rest, and nothing else.** The
Ed25519 seed is held by the OS keystore, which encrypts it on disk — so a
stolen laptop, a disk image or a backup yields no usable signing key, which
is exactly what `software-file` (a plaintext PEM, mode 0600) does not give
you.

**The user's own session can still read the key.** Unlocking is what makes
this tier free of per-turn friction, and it is also its limit: any process
running as that user can ask the keystore for the seed and produce a
signature indistinguishable from the hook's. `presence_required()` is
`False`, and an `os-keystore` signature therefore proves nothing about a
human being present — it says only that someone with this user's session
signed. Changing that needs a hardware tier, not this one.

The seed is read fresh from the keystore on every call that needs it and is
never cached, so one appended line costs two local keystore reads
(`key_id`, then `sign`). An unavailable keystore — tool missing, keystore
locked, DPAPI refusal, no item stored, a malformed item — degrades to an
unsigned line plus **one** warning for the whole process, never one per
prompt and never a blocked hook.

| Platform | Mechanism | Where the secret goes |
|---|---|---|
| macOS | `security -i` running `add-generic-password`, and `find-generic-password -w` to read | Keychain item; the **command text**, secret included, arrives on **stdin**, never argv |
| Linux | `secret-tool store` / `lookup` | Secret Service item; the secret is read from **stdin**, attributes on argv are lookup coordinates only |
| Windows | `CryptProtectData` / `CryptUnprotectData` via `ctypes` | the protected blob in `<ledger_dir>/keys/ed25519.dpapi`, mode 0600, written atomically; nothing is executed, so there is no argv at all |

argv is world-readable on every platform (`ps`, `/proc/<pid>/cmdline`), and
a temp file would put the seed back on disk in the clear — the one thing
this tier exists to stop. So key material travels only on a pipe, and the
test suite asserts it over the real `subprocess` boundary.

Why `security -i` rather than the obvious `add-generic-password -w <secret>`:
that form is the recipe every macOS note writes down, and it puts the seed on
argv. The next obvious form, a valueless `-w` with the secret piped in, trades
that for a worse problem — a valueless `-w` makes `security` *prompt*, and a
passphrase prompt reads `/dev/tty`, not stdin. Interactive mode reads
*commands* from stdin until EOF, so the known-good `-w <value>` form is used
with no prompt involved and the secret still never reaches argv. Every
keystore child also runs in its own session with no controlling terminal, so
no keystore tool can take the terminal from the session the hook is observing.

Two consequences worth knowing as an operator:

- **A store is verified by reading it back.** Interactive mode's per-command
  exit status is not something to bet a signing key on, and "did the write
  land?" is a fair question for every backend, so `keygen` compares the item
  against what it just wrote and fails loudly rather than reporting a key that
  cannot sign.
- **"No key here" and "I cannot tell you what is here" are different.** Only a
  genuinely absent item lets `keygen` write without `--force`; a locked
  keychain, a timeout, a missing tool or a blob belonging to another user
  profile all refuse. Reading a transient failure as emptiness is how a
  default-path `keygen` would destroy a live key. On a ledger line the two
  show up distinctly in `key.error`, as `KeystoreItemAbsent` ("you never
  created a key") versus `KeyUnavailable` ("something is wrong").

Selection: `ATHENAEUM_WITNESS_KEY_PROVIDER=os-keystore`, then
`ATHENAEUM_WITNESS_KEYSTORE_BACKEND` (`macos-keychain` | `secret-service` |
`windows-dpapi`, default by platform),
`ATHENAEUM_WITNESS_KEYSTORE_SERVICE`/`_ACCOUNT` (default
`promptwitness-signing-key` / the harness name, so two harnesses on one
machine hold two keys) and `ATHENAEUM_WITNESS_KEYSTORE_BLOB_PATH` (Windows
only). Create the key with `promptwitness keygen --provider os-keystore`;
like the file path, it refuses to replace an existing key without `--force`,
because replacing a signing key makes every line it ever signed permanently
unverifiable.

#### The Secure Enclave tier (athenaeum#2153)

**What it protects, stated plainly: that the line was signed on THIS
PHYSICAL DEVICE, and nothing else.** A Secure Enclave key's own
`dataRepresentation` blob can be read straight off disk — unlike
`os-keystore`'s seed, it needs no OS unlock at all to copy — but it is
useless anywhere else: only the Secure Enclave that created it can use it
to sign. That is what `hardware-nonexportable` means, and it is a strictly
stronger guarantee than `os-keystore`'s "encrypted at rest" claim.

**It does not prove a human was present.** `presence_required()` is
`False`, exactly like every other adapter in this package:
[ruling 1](#5-operator-rulings-2026-10-28) declined per-signature user
presence, so any process running as this user's session — including a
misaligned or prompt-injected model — can still ask the enclave for a
signature indistinguishable from the hook's. Changing that would need the
`hardware-presence` tier, which stays a seam only.

The key is reached through a small Swift helper,
`tools/promptwitness-se/`, built on CryptoKit's
`SecureEnclave.P256.Signing.PrivateKey` — there is no Python (or C)
binding to it. `promptwitness.secure_enclave.SecureEnclaveKeyProvider`
shells out to the helper's `create`/`sign`/`pubkey` subcommands exactly
the way the `os-keystore` adapter shells out to the OS keystore tools:
fixed argv, the payload on stdin only (never argv, which is
world-readable), a detached session, a bounded timeout, and every failure
degrading to an unsigned line plus **one** warning for the whole process,
never a blocked hook. The algorithm is `ecdsa-p256-sha256`: CryptoKit
hashes with SHA-256 internally before signing, matching
`cryptography`'s `ec.ECDSA(hashes.SHA256())` exactly, so
`promptwitness.signing.verify_signature` can check a Secure Enclave
signature the same way it checks an Ed25519 one. The public key is
CryptoKit's `x963Representation` — the X9.63 uncompressed point
(`0x04 || X || Y`, 65 bytes), base64 on the wire, and specifically not
its `rawRepresentation`, which drops the `0x04` tag the Python side's
`from_encoded_point` requires; a signature is the DER encoding of the ECDSA pair —
both sides of the pipe (the Swift helper and the Python adapter) must
agree on this byte-for-byte, or every derived `key_id` silently changes.

The helper's "no key file yet" exit code is reported through
`signing.KeystoreItemAbsent`, reused directly rather than given a second,
meaning-duplicating subclass — "the backing store holds no key item" is
exactly as backend-agnostic a claim for this Swift helper as it is for an
OS keystore tool. `promptwitness.secure_enclave.generate_secure_enclave_key`
follows the same discipline `generate_and_store_keystore_key` does: the
existence probe calls the helper directly (an expected miss on first run
must not trip the one-warning-per-process seam), only that specific
absent signal counts as "nothing to lose", and the new key is verified by
reading its public key back before the function returns.

Selection: `ATHENAEUM_WITNESS_KEY_PROVIDER=secure-enclave`, then
`ATHENAEUM_WITNESS_SE_HELPER` (override the helper binary path; default is
the bare command `promptwitness-se`, found on `PATH`) and
`ATHENAEUM_WITNESS_SE_KEY_PATH` (override the key-blob file; default
`<ledger_dir>/keys/secure-enclave.key`). Create the key with
`promptwitness keygen --provider secure-enclave`; like every other tier,
it refuses to replace an existing key without `--force`.

**What this tier does NOT cover.** Codesigning the helper, notarizing it,
a real-device signature check, the second-Mac uselessness check (proving
a copied key file is useless on a different machine), and latency
measurement are all **athenaeum#2239**, a separate, `~operator` issue —
this slice ships the adapter and an unsigned CI build only.
`hardware-nonexportable`'s other platform, TPM, is covered by the next
subsection (athenaeum#2154).

#### The TPM tier (athenaeum#2154)

**What it protects, stated plainly: that the line was signed on THIS
PHYSICAL DEVICE, and nothing else** — the same claim the Secure Enclave
tier above makes, on different hardware. A TPM-backed key's private part
never leaves the TPM in either backend below; only a signature or the
public key ever crosses the process boundary, so a signature here proves
exactly as much (and no more) as a Secure Enclave signature does.

**It does not prove a human was present.** `presence_required()` is
`False`, exactly like every other adapter in this package:
[ruling 1](#5-operator-rulings-2026-10-28) declined per-signature user
presence, so any process running as this user's session — including a
misaligned or prompt-injected model — can still ask the TPM for a
signature indistinguishable from the hook's.

`promptwitness.tpm.TpmKeyProvider` is ONE provider over TWO backends
behind a `TpmBackend` protocol (mirrors `promptwitness.signing`'s own
`OsKeystoreKeyProvider` + `KeystoreBackend` split, since this tier —
unlike Secure Enclave — has two platforms to share one set of
signing-behaviour tests across):

| Platform | Backend | Mechanism |
|---|---|---|
| Linux | `Tpm2ToolsBackend` | `tpm2-tools`: `tpm2_createprimary` + `tpm2_create` + `tpm2_evictcontrol` to persist a new ECC P-256 key at a fixed persistent handle; `tpm2_readpublic` / `tpm2_sign` to use it |
| Windows | `WindowsPlatformCryptoBackend` | A PowerShell child process running a fixed script (owned by `promptwitness.tpm`, never caller-influenced text) against CNG's "Microsoft Platform Crypto Provider", via `CngKey.Create`/`Open` and `ECDsaCng` |

**The encoding agreement, and the one place this tier adds real work
beyond the Secure Enclave tier.** Both backends normalize to the exact
same wire contract the Secure Enclave tier uses — the 65-byte X9.63
uncompressed public point (`0x04 || X || Y`) and a DER ECDSA signature —
so `promptwitness.signing.verify_signature` and
`ledger._verify_line_signature` (both already dispatch
`ecdsa-p256-sha256`) verify a TPM line with no change on either side.
Unlike the Secure Enclave tier, neither backend's native signature output
is reliably DER: .NET's `ECDsaCng.SignHash` returns the IEEE P1363 raw
`r || s` pair, and `tpm2_sign --format plain`'s byte layout is simply not
documented — `tpm2-tools`' own manual says only "the plain signature data
as defined by the used cryptographic algorithm". Rather than bet on the
likeliest reading, both backends go through one shared helper,
`promptwitness.tpm._normalize_signature_to_der`, which **accepts either**
a 64-byte raw `r || s` pair or a DER SEQUENCE (they are trivially
distinguishable) and refuses anything else. So the Linux path is correct
whichever encoding real hardware produces, and the test suite covers both
shapes end to end rather than only the assumed one. This is the lesson of
athenaeum#2153, which shipped a public-key encoding mistake twice,
invisible to a suite whose fake tool encoded the same wrong assumption:
where an unverifiable assumption can be replaced by a cheap runtime
discrimination, replace it. The public key side differs by
platform: the Linux backend gets a PEM from `tpm2_readpublic -f pem` and
converts it with ordinary `cryptography` PEM parsing; the Windows
backend's own PowerShell script assembles the X9.63 point directly from
`ECDsaCng.ExportParameters(false)` and emits it already tagged. Either
way, `TpmKeyProvider` enforces the 65-byte/`0x04`-tag shape on every
read, exactly as `SecureEnclaveKeyProvider` does — a backend that
regressed to an untagged point is refused, not silently accepted into a
wrong-but-stable `key_id`.

**What this tier does NOT cover, and what is genuinely unverified.** Real
hardware signature and non-exportability checks are **athenaeum#2240**,
not this slice — every test here runs against a fake `tpm2-tools` suite
and a fake `powershell`, never a real TPM or Windows host. Several
specific assumptions this adapter makes about `tpm2-tools`' and CNG's
real behaviour — which `tpm2-tools` exit code (if any) reliably means "no
object at this handle yet", `tpm2_create -c`'s direct-context-load
capability, and whether the managed `ECDsaCng` wrapper behaves cleanly
against the real "Microsoft Platform Crypto Provider" KSP — are spelled
out, numbered, and NOT presented as fact in `promptwitness.tpm`'s own
module docstring; athenaeum#2240 is where each gets checked against real
hardware. (The signature byte layout was on that list too, and is no
longer: the tolerant normalization above removed it as a correctness
risk rather than documenting it.)

Selection: `ATHENAEUM_WITNESS_KEY_PROVIDER=tpm`, then
`ATHENAEUM_WITNESS_TPM_BACKEND` (`tpm2-tools` | `windows-platform-crypto`,
default by platform), `ATHENAEUM_WITNESS_TPM_KEY_ID` (a persistent object
handle for `tpm2-tools`, default a fixed handle in the platform
persistent range; a CNG key-container name for
`windows-platform-crypto`, default namespaced by harness) and
`ATHENAEUM_WITNESS_TPM_POWERSHELL` (override the `powershell` path; Windows
only). Create the key with `promptwitness keygen --provider tpm`; like
every other tier, it refuses to replace an existing key without
`--force`.

### Anchoring

`Anchorer` (`anchor`, `upgrade`, `verify`); every `Attestation` records its
`source`, and every verification records its `verify_source`. OpenTimestamps
is primary (public calendars, no account) and full verification uses a public
block explorer by default, configurable (ruling 3); RFC 3161 is optional
(issue athenaeum#2157) — `Rfc3161Anchorer` (`promptwitness.anchor_rfc3161`) stamps
via `openssl ts -query`/POST, recorded as `rfc3161:<tsa-host>`, proof at
`anchors/<subject-safe>.tsr`, and verifies via `openssl ts -verify` against a
configured CA bundle, recorded as `rfc3161-ca:<bundle-name>`; off by default,
not offered at all with no TSA URL configured; `local-clock` is mandatory on
every pass and carries no independent weight. Network failure yields `failed`
+ `local-clock`, never an exception.

| Subject | Digest | When |
|---|---|---|
| `witness:<ledger_id>:<seq>` | `line_hash` of the chain head (head only; no Merkle batching, no per-turn proofs) | in-session every `anchor_interval_minutes` (default 15) from a detached process the hook spawns, zero added prompt latency; every SessionEnd (10s budget, lock-free); nightly |
| `receipts:<YYYY-MM>:<line_count>` | `receipt_sealers.lines_digest` over the partition (read-only) | every SessionEnd when changed; nightly |

The hook path and SessionEnd hold no `RunLock`, so they record anchors only as
`anchor` lines in the local witness ledger. The nightly run, under its lock,
mirrors them to `wiki/_witness_anchors/<YYYY-MM>.jsonl` (no prompt digests;
pushed off-machine) and to the receipt `_seals/anchors/` store.

**The nightly pass** (issue athenaeum#2040,
`athenaeum.witness_anchor.run_nightly_anchor`) runs at the end of the
librarian run under its own lock, and is also available on demand as
`athenaeum receipts anchor`. It is gated by
`librarian.witness_ledger_enabled` (default off) and does four things, in
this order:

1. Anchors every receipt partition that does not already hold a
   non-`failed` attestation from every configured source for its current
   `receipt_sealers.partition_digest`, through
   `receipt_sealers.AnchoringSealer` — a `transcript_receipts.Sealer`
   implementation that landed with `transcript_receipts.py` unchanged.
   Each attestation is recorded in BOTH stores: an `anchor` line in the
   local witness ledger (so the mirror carries it) and an anchor record
   under `_seals/anchors/<YYYY-MM>.jsonl` (so a re-run is a no-op). A
   partition whose stamps all landed is left alone; one whose calendar
   attempt **failed** is retried, because digest equality alone would make
   an offline night's failure permanent. An attestation the lock-free
   paths already obtained for the SAME digest is **imported, not
   re-stamped** — a re-stamp would spend a calendar round trip to learn
   something already known and would record a later `claimed_time` for
   content demonstrably older than that — but only when the held
   attestations cover every configured source, for the same reason: a
   partial import would mark the digest handled and the missing source
   would never be attempted.
2. Anchors the witness chain head once per pass, with the configured
   adapters (`receipt_sealers.select_anchorers`, a seam separate from
   `select_sealer`: a sealer and an anchorer set are independent choices),
   and **only when there is witness content past the highest head `seq`
   any anchor has committed to**. Anchoring is how a line is shown to have
   existed by some time, so with nothing appended since the last head
   anchor there is nothing new to bound, and a quiet day would otherwise
   still cost an anchor line, a mirror record, a commit and a push
   carrying no information. Measured against the anchored head `seq`, not
   against the newest anchor LINE: step 1 writes `receipts:` anchor lines,
   which bound a receipt partition and say nothing about any witness
   line.
3. Upgrades still-`pending` OpenTimestamps attestations. This is the only
   place in athenaeum that turns a submitted stamp into a complete Bitcoin
   attestation — a calendar's transaction confirms hours later, so
   upgrading cannot be part of the pass that submitted it.
4. Mirrors every new witness `anchor` line, last, so this pass's own lines
   are included. A mirror record carries exactly `ledger_id`, `seq`,
   `line_hash` and the attestations — nothing prompt-derived ever reaches
   the pushed repo — with proof files copied by basename under
   `_witness_anchors/proofs/`. The librarian then commits, before its
   post-run push, so the records actually leave the machine; that is the
   whole point, and it is the only defence against attack window (b).

Every `wiki/` write on this path requires an already-acquired `RunLock` and
raises `LockNotHeld` without one.

### Intake

`src/athenaeum/witness_attestation.py` (athenaeum#2158) loads and verifies the
ledger once per run. For a `user-stated` classification (flag
`librarian.witness_attestation_enabled`), lookup is `LedgerIndex.resolve`: by `promptId` (fallback
`(session, utterance_digest)`). The id is a hint the harness does not keep
unique (a prompt queued behind a running turn reuses that turn's id), so when
several lines share it the first with the asked-for digest wins, else the last
(a single line for the id is returned as is, so an edited prompt still reports
`digest-mismatch`). A hit needs **both** sides to agree: witness
`kind == turn`, `prompt_kind` `human` (or `slash-command` args), `channel ==
interactive`, same session, digest equality, chain intact through that `seq`,
no `signals.agent_id`; transcript `origin.kind == human` when present,
`promptSource` in `{typed, queued}` (for a `slash-command` line an absent
`promptSource` also passes, but only when the record states `origin.kind ==
human`; Claude Code writes no `promptSource` on a slash record, and a
non-human slash record carries no `origin`), `isSidechain` not true. A hit writes
`channel: witnessed` plus `witness_tag`/`witness_ref`/`witness_strength`/
`witness_anchored`, plus `witness_paste` (`"detected"` when the attested
line has a `pasted` segment, else absent; athenaeum#2770) (receipt schema v2,
additive); a miss stays `user-stated`
with a `witness_miss` reason and is surfaced as a warning/incident (ruling
10). **Nothing gates on the result yet.**

### Precedence

Tier 1 becomes `user:<conversation-ref> / witnessed:<session-ref>`; still 9
tiers, no rank shifts (ruling 9, athenaeum#2159).

### Config

Hook-time env (honoring `config.env`): `ATHENAEUM_WITNESS_LEDGER_ENABLED`
(off), `ATHENAEUM_WITNESS_ANCHOR_INTERVAL_MINUTES` (15), `ATHENAEUM_WITNESS_DIR`,
`ATHENAEUM_WITNESS_KEY_PROVIDER` (`none`), `ATHENAEUM_WITNESS_KEY_PATH`,
`ATHENAEUM_WITNESS_OTS_BLOCK_SOURCE`, `ATHENAEUM_WITNESS_LAUNCHER` (unset; optional
`signals.launcher` label), `ATHENAEUM_WITNESS_RFC3161_URL` (unset by default —
unset means the RFC 3161 adapter is not offered),
`ATHENAEUM_WITNESS_RFC3161_CA_BUNDLE`. Nightly yaml:
`librarian.witness_ledger_enabled`, `librarian.witness.dir`,
`librarian.witness.key_provider`, `librarian.witness_attestation_enabled`,
`librarian.receipt_anchor.{adapters, ots_calendars, ots_block_source,
rfc3161_url, timeout_seconds, anchor_interval_minutes}`. Booleans env > yaml >
default; enumerations raise on unknown values; every nested segment is read
inline in the resolver body (parity gate); no seeds in `_DEFAULTS`.

### Migration and rollback

Every behaviour except in-session anchoring cadence is behind flags that
default off, and anchoring only runs once the ledger is enabled; rollback is
turning the flags off. Receipts already written as `witnessed` stay valid
(the gate treats them as `user-stated`), and persisted `witnessed:` sources
rank 1 like `user:`. athenaeum#2146 is the only change that alters existing
decisions, and it ships alone with a dry-run count.

## 5. Operator rulings (2026-10-28)

These replace the open questions the design pass raised.

1. **Per-signature user presence (Touch ID): no.** No presence-gated key
   adapter is built; the `KeyProvider` seam (`presence_required`,
   `hardware-presence`) is kept.
2. **Anchoring cadence: periodic in-session anchoring is on by default**,
   interval `librarian.receipt_anchor.anchor_interval_minutes` (default 15).
   The hook, after appending its line, spawns a detached process when an
   anchor is due and never waits on the network. Chain head only; no Merkle
   batching, no per-turn proofs. Offline, the detached process writes the
   local-clock stamp and exits. SessionEnd and nightly anchors stay.
3. **OpenTimestamps verification: public block explorer by default**,
   configurable; the verification source is recorded per check, like the
   stamp source. No local-node requirement.
4. **Slash-command arguments count as human-typed**, with their own tag
   (`slash-args`).
5. **Channel name is `witnessed`**, not `human-attested`.
6. **Package name is `promptwitness`**, not `turnwitness`.
7. **Prompt lengths and paste offsets in the local ledger: yes.**
8. **claude.ai bridge prompts get their own channel (`bridge`) and are never
   human.**
9. **`witnessed` shares tier 1 with `user:`**, no rank change. The separate-
   tier decision child is dropped and noted on athenaeum#2145.
10. **The 14-day readout gate is removed.** Provenance misses should be zero
    absent an incident, so this is deterministic test territory: a
    real-binary entry-path integration test (athenaeum#2161) replaces the
    readout window, the miss counter stays, and any miss is surfaced as a
    warning/incident (athenaeum#2158, athenaeum#2160), not a tolerated rate.
    athenaeum#2163 is blocked only on athenaeum#2160 and athenaeum#2161.
11. **A paste counts as human, and is marked as pasted where detectable
    (athenaeum#2741, athenaeum#2770).** Pasted text is attested like typed
    text; the receipt carries `witness_paste: "detected"` as metadata. A paste
    below claude's wrapper threshold is recorded as typed, and no change on
    our side can fix that.

## 6. Children and sequencing

- athenaeum#2146 — `transcript_verify` counts task-notification, `isMeta` and
  harness-wrapper records as human (ships alone, dry-run count first).
- **athenaeum#2147 — this slice**: `promptwitness` package, canonical digest,
  hash-chained ledger v1, chain verifier, import boundary, this document.
- athenaeum#2149 — Claude Code witness adapter and hook wiring (blocked by
  athenaeum#2147).
- athenaeum#2150 — signing: `KeyProvider`, `software-file`/`none` adapters
  (blocked by athenaeum#2147).
- **athenaeum#2152 — os-keystore key adapter** (macOS Keychain, Linux Secret
  Service, Windows DPAPI; blocked by athenaeum#2150).
- **athenaeum#2153 — Secure Enclave key adapter** (non-exportable, through
  the signed `tools/promptwitness-se/` Swift helper; blocked by
  athenaeum#2150). Codesigning, notarization and every real-device check
  split off to athenaeum#2239 (~operator) by operator ruling Q9.
- **athenaeum#2154 — TPM key adapter** (the same `hardware-nonexportable`
  tier, through `tpm2-tools` on Linux and the CNG "Microsoft Platform
  Crypto Provider" on Windows; blocked by athenaeum#2150). Real-hardware
  signature and non-exportability checks split off to athenaeum#2240
  (~operator), the same way athenaeum#2239 split off of athenaeum#2153.
- athenaeum#2151 — anchoring: `Anchorer`, local-clock, OpenTimestamps,
  block-explorer verification (blocked by athenaeum#2147).
- athenaeum#2156 — periodic in-session and SessionEnd anchoring, local ledger
  only.
- **athenaeum#2040 — nightly anchoring, wiki mirror, receipt
  `AnchoringSealer`** (built; see "Anchoring" above).
- athenaeum#2157 — RFC 3161 anchoring adapter.
- athenaeum#2158 — intake attestation, `witnessed` channel, misses as
  incidents.
- athenaeum#2159 — precedence: `witnessed` in tier 1, persisted source
  rewrite.
- athenaeum#2160 — `athenaeum receipts attest-readout` (incident report).
- athenaeum#2161 — real-binary entry-path integration test, then enable on
  host (~operator).
- athenaeum#2148 — model id and session ref on every `claude:inferred`
  default.
- athenaeum#2155 — `promptwitness verify` and static HTML demo.
- athenaeum#2163 — adjudication provenance (blocked on athenaeum#2160 and
  athenaeum#2161).
- athenaeum#2162 — extract promptwitness to a standalone repo and PyPI
  (~operator).
- Cross-repo: hestia#2820 — record hestia headless runs as machine-authored.

The former "own precedence tier" decision child was dropped (ruling 9) and
folded into athenaeum#2145 as a note. The trust graph (athenaeum#2145) and a
separate OS user or root-owned daemon are explicitly out of scope for this
epic.

## 7. What this slice (athenaeum#2147) actually ships

Everything in the "Ledger (schema v1)" subsection above, plus `promptwitness.canon` and `promptwitness status`. It deliberately leaves the seams the
schema already names rather than building them: a line written with no key
provider carries `key.strength: "none"` and omits `sig` (athenaeum#2150 adds
real adapters); `kind: "anchor"` and `kind: "key-rotate"` lines are
constructible through `append_line`'s `extra` passthrough but nothing in this
slice writes one (athenaeum#2151 and athenaeum#2150 do); the harness adapter,
hook wiring, and the `prompt_kind`/channel classifier tables in
the "Prompt kind and channel (Claude Code)" subsection are athenaeum#2149's, not
implemented here.
