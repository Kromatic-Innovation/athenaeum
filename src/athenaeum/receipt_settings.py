# SPDX-License-Identifier: Apache-2.0
"""Settings for transcript receipts, the witness ledger and the writer registry (tier 1).

The resolvers for ``librarian.transcript_receipts_enabled``,
``librarian.receipt_sealer``, ``librarian.receipt_signing.*``,
``librarian.receipt_anchor.*``, ``librarian.witness_attestation_enabled``,
``librarian.witness_ledger_enabled``, ``librarian.witness.keys`` and
``librarian.writer_registry_path``, moved out of :mod:`athenaeum.config`
(athenaeum#3336). Behaviour is unchanged: same keys, same defaults, same
errors. :mod:`athenaeum.config` imports every name here back, so
``from athenaeum.config import resolve_receipt_sealer`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

from athenaeum.config_core import logger
from athenaeum.env_flags import env_bool


def resolve_transcript_receipts_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the transcript-receipt ledger opt-in (issue athenaeum#753). DEFAULT OFF.

    Gates the ENTIRE durable-transcript-receipt subsystem
    (:mod:`athenaeum.transcript_receipts`): with this off, nightly intake
    never touches ``wiki/_transcript_receipts/`` (no new file, no new
    run-summary line) and the athenaeum#752 ``correct_*`` authorship gate
    (``resolutions._transcript_authorizes_correct``) makes the EXACT same
    decision it always did — byte-identical to before this issue existed,
    pinned by ``tests/test_transcript_receipts.py::TestGateFlagOffByteIdentical``.
    With it on, intake writes one no-plaintext receipt per memory with a
    resolvable origin and a present transcript, and the gate additionally
    authorizes a rolled-off memory against a matching ``"user-stated"``
    receipt and refuses when a receipt's recorded transcript prefix no
    longer matches the live file (tamper detection).

    Mirrors :func:`resolve_verdict_ledger_enabled`'s shape exactly: env
    ``ATHENAEUM_TRANSCRIPT_RECEIPTS_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.transcript_receipts_enabled`` >
    default ``False``. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    Non-bool yaml values and unrecognized env strings log a warning and fall through to the next
    source.
    """
    env_value = env_bool("ATHENAEUM_TRANSCRIPT_RECEIPTS_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("transcript_receipts_enabled")
            if isinstance(raw, bool):
                return raw
    return False


class ReceiptSealerConfigError(ValueError):
    """An unknown transcript-receipt sealer or key-provider value (issue athenaeum#2039).

    Raised rather than falling back to not sealing: a typo in a security
    knob that silently disabled signing would be invisible in the ledger,
    which is the one failure mode an operator could not detect after the
    fact. Mirrors :class:`SensitivityRoutingConfigError`'s shape.
    """


#: Accepted ``librarian.receipt_sealer`` values (issue athenaeum#2039).
RECEIPT_SEALERS = ("noop", "signing")

#: Accepted key-provider values behind the signing sealer. One adapter today;
#: a hardware key or KMS is a later ENTRY here plus its own provider class,
#: never a variant of the 1Password one (operator ruling 2026-10-25).
RECEIPT_SIGNING_KEY_PROVIDERS = ("onepassword",)

#: There is NO default private-key reference (issue athenaeum#2205,
#: operator ruling 2026-10-30: no specific vault or item may be named in a
#: shipped default). Receipt signing is opt-in and now requires an
#: explicit ``librarian.receipt_signing.op_reference``; with none set,
#: :class:`athenaeum.receipt_sealers.OnePasswordServiceAccountKeyProvider`
#: raises :class:`athenaeum.receipt_sealers.KeyUnavailable`, which is the
#: SAME degradation path as a missing credential — intake appends unsealed
#: lines and logs one warning. It is deliberately not a hard config error:
#: a nightly run must not start failing because signing was switched on
#: before the reference was set.
#:
#: What the reference should point at, for an operator writing one: a
#: 1Password **SSH Key** item (Ed25519), bare ``private key`` field —
#: ``op://<vault>/<item>/private key``. ``op read`` on that field returns
#: **PKCS8 PEM**, a plain ``PRIVATE KEY`` PEM block, not OpenSSH, and
#: specifically the RFC 5958 *v2* ``OneAsymmetricKey`` encoding, private
#: key plus the optional public key, which is what 1Password emits for
#: Ed25519 (issue athenaeum#2142 corrected an earlier comment here that
#: claimed OpenSSH). Appending ``?ssh-format=openssh`` yields an
#: ``OPENSSH PRIVATE KEY`` block instead. The query is OPTIONAL: all three
#: encodings load (see
#: :func:`athenaeum.receipt_sealers._load_private_key`), so a reference
#: needs no vendor query syntax.
DEFAULT_RECEIPT_SIGNING_OP_REFERENCE = ""

#: No default public-key reference either (issue athenaeum#2205). Normally
#: the public reference is DERIVED from whatever private reference is
#: configured (see :func:`resolve_receipt_signing_public_key_ref`); this
#: constant is only reached when the private reference is unset or has no
#: field segment to replace, and an empty string there means "derive the
#: public half from the private key", not "read this other item".
DEFAULT_RECEIPT_SIGNING_PUBLIC_KEY_REF = ""


def resolve_receipt_sealer(config: dict[str, Any] | None) -> str:
    """Resolve which receipt sealer to use (issue athenaeum#2039). DEFAULT ``"noop"``.

    ``librarian.receipt_sealer`` selects the
    :class:`athenaeum.transcript_receipts.Sealer`
    :func:`athenaeum.receipt_sealers.select_sealer` builds: ``noop`` (the
    default — git history of the knowledge repo is the only tamper evidence,
    which is a log and not a seal) or ``signing`` (Ed25519 signatures over
    each appended receipt range, with the key held outside the nightly
    process).

    Turning this on does NOT make the nightly need the key: with ``signing``
    set and no credential reachable, intake appends UNSEALED lines and logs
    exactly one warning. Sealing is then ``athenaeum receipts seal``, a
    supervised step.

    yaml only, no env override — this is a durable property of a knowledge
    repo, not a per-invocation one. Any value outside ``noop``/``signing``
    raises :class:`ReceiptSealerConfigError`; it never falls back to off.
    """
    if isinstance(config, dict):
        librarian = config.get("librarian")
        if isinstance(librarian, dict):
            raw = librarian.get("receipt_sealer")
            if raw is not None:
                if not isinstance(raw, str) or raw not in RECEIPT_SEALERS:
                    raise ReceiptSealerConfigError(
                        f"librarian.receipt_sealer: unknown sealer {raw!r}; "
                        f"expected one of {list(RECEIPT_SEALERS)}"
                    )
                return raw
    return "noop"


def resolve_receipt_signing_key_provider(config: dict[str, Any] | None) -> str:
    """Resolve where the receipt signing key lives (issue athenaeum#2039).

    ``librarian.receipt_signing.key_provider`` names the adapter behind
    :class:`athenaeum.receipt_sealers.SigningKeyProvider`. One adapter today,
    ``onepassword`` (a 1Password service account reading an ``op://``
    reference through the ``op`` CLI), which is therefore also the default.

    Key placement is an adapter seam by operator ruling: a hardware key or a
    KMS becomes a NEW value here with its own provider class, never a branch
    inside the 1Password one. An unknown value raises
    :class:`ReceiptSealerConfigError`.
    """
    raw: Any = None
    # The three key segments are read INLINE, in order, rather than
    # through a shared helper: `tests/test_config_resolver_parity_generic.py`
    # discovers a resolver's yaml path from the string literals in its own
    # body (following only `_resolve*`-named helpers), so a factored-out
    # lookup hides `librarian`/`receipt_signing` from that gate and the
    # key reads as dead.
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _signing = _librarian.get("receipt_signing")
            if isinstance(_signing, dict):
                raw = _signing.get("key_provider")
    if raw is not None:
        if not isinstance(raw, str) or raw not in RECEIPT_SIGNING_KEY_PROVIDERS:
            raise ReceiptSealerConfigError(
                f"librarian.receipt_signing.key_provider: unknown provider {raw!r}; "
                f"expected one of {list(RECEIPT_SIGNING_KEY_PROVIDERS)}"
            )
        return raw
    return "onepassword"


def resolve_receipt_signing_op_reference(config: dict[str, Any] | None) -> str:
    """Resolve the private-key ``op://`` reference (issue athenaeum#2039).

    ``librarian.receipt_signing.op_reference`` is read with ``op read`` by the
    1Password provider, inside the signing call only — the key is never
    written to disk or cached.

    **There is NO default** (issue athenaeum#2205): unset, this returns the
    empty string and signing is unavailable rather than pointed at some
    operator's vault. Point it at an Ed25519 **SSH Key** item's bare
    ``private key`` field — ``op://<vault>/<item>/private key``.

    **What ``op read`` actually returns for that field is PKCS8 PEM** — a
    plain ``PRIVATE KEY`` PEM block, not OpenSSH: 1Password serves the
    RFC 5958 *v2* ``OneAsymmetricKey`` encoding for an Ed25519 SSH Key item,
    168 bytes over four lines. Appending ``?ssh-format=openssh`` to the
    reference yields an ``OPENSSH PRIVATE KEY`` block instead.

    **The query is optional.** All three encodings are accepted — OpenSSH, v1
    PKCS8 PEM, and the v2 form the bare field serves — so a reference needs
    the query only when something else downstream wants the OpenSSH shape,
    and rotating to a plain PEM item needs no code or config change.
    """
    raw: Any = None
    # The three key segments are read INLINE, in order, rather than
    # through a shared helper: `tests/test_config_resolver_parity_generic.py`
    # discovers a resolver's yaml path from the string literals in its own
    # body (following only `_resolve*`-named helpers), so a factored-out
    # lookup hides `librarian`/`receipt_signing` from that gate and the
    # key reads as dead.
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _signing = _librarian.get("receipt_signing")
            if isinstance(_signing, dict):
                raw = _signing.get("op_reference")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return DEFAULT_RECEIPT_SIGNING_OP_REFERENCE


def resolve_receipt_signing_public_key_ref(config: dict[str, Any] | None) -> str:
    """Resolve the public-key ``op://`` reference (issue athenaeum#2039).

    ``librarian.receipt_signing.public_key_ref`` lets verification read only
    the PUBLIC half, which is all ``athenaeum receipts verify`` needs — so a
    machine that may verify need not be a machine that may sign. Prefer the
    inline form (see :func:`resolve_receipt_signing_public_key_openssh`) when
    verification should run with no 1Password access at all.

    **Unset, it is DERIVED from the private-key reference** — the same vault
    and item, field ``public key`` — never a fixed constant (Seer review on
    PR athenaeum#2137). A constant default would pair a custom private-key
    reference with the stock item's public key, so signing and verification
    would use different keys and every seal would fail for a reason the
    output could not explain. Derivation keeps the pair coherent by
    construction; an item whose public field is named something else needs
    this key set explicitly. With no private reference configured either
    (the default since issue athenaeum#2205) this is the empty string,
    which the provider reads as "derive from the private key" — and there
    being no private key to read is what makes signing unavailable.
    """
    raw: Any = None
    # The three key segments are read INLINE, in order, rather than
    # through a shared helper: `tests/test_config_resolver_parity_generic.py`
    # discovers a resolver's yaml path from the string literals in its own
    # body (following only `_resolve*`-named helpers), so a factored-out
    # lookup hides `librarian`/`receipt_signing` from that gate and the
    # key reads as dead.
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _signing = _librarian.get("receipt_signing")
            if isinstance(_signing, dict):
                raw = _signing.get("public_key_ref")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    private_ref = resolve_receipt_signing_op_reference(config)
    head, sep, _field = private_ref.rpartition("/")
    if sep and head:
        return f"{head}/public key"
    return DEFAULT_RECEIPT_SIGNING_PUBLIC_KEY_REF


def resolve_receipt_signing_public_key_openssh(config: dict[str, Any] | None) -> str | None:
    """Resolve an inline public key for verification (issue athenaeum#2039). DEFAULT none.

    ``librarian.receipt_signing.public_key_openssh`` holds an
    ``ssh-ed25519 AAAA...`` line verbatim. A public key is not a secret, and
    committing it to the knowledge repo is what lets ``athenaeum receipts
    verify`` run unattended, anywhere, with no credential and no ``op``
    binary. When set it takes precedence over the ``op://`` public-key
    reference.
    """
    raw: Any = None
    # The three key segments are read INLINE, in order, rather than
    # through a shared helper: `tests/test_config_resolver_parity_generic.py`
    # discovers a resolver's yaml path from the string literals in its own
    # body (following only `_resolve*`-named helpers), so a factored-out
    # lookup hides `librarian`/`receipt_signing` from that gate and the
    # key reads as dead.
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _signing = _librarian.get("receipt_signing")
            if isinstance(_signing, dict):
                raw = _signing.get("public_key_openssh")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def resolve_writer_registry_path(
    knowledge_dir: Path,
    config: dict[str, Any] | None = None,
) -> Path:
    """Resolve the writer registry path (issue athenaeum#2041).

    The writer registry (:func:`athenaeum.access.load_writer_registry`) LABELS named
    writers; it does not verify them and never confers authority. Mirrors
    :func:`resolve_authority_manifest_path`:

    - ``ATHENAEUM_WRITER_REGISTRY`` env -- explicit path (highest).
    - ``librarian.writer_registry_path`` yaml -- relative values resolve
      against ``knowledge_dir``; absolute values pass through.
    - default: ``<knowledge_dir>/writer-registry.yaml``.

    Does not check for existence: a missing file is an empty registry. No
    seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    env = os.environ.get("ATHENAEUM_WRITER_REGISTRY")
    if env is not None and env.strip():
        return Path(env).expanduser()

    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("writer_registry_path")
            if isinstance(raw, str) and raw.strip():
                candidate = Path(raw.strip()).expanduser()
                if not candidate.is_absolute():
                    candidate = knowledge_dir / candidate
                return candidate

    return knowledge_dir / "writer-registry.yaml"


def resolve_witness_attestation_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the witness-ledger attestation opt-in (issue athenaeum#2158). DEFAULT OFF.

    Gates :mod:`athenaeum.witness_attestation` entirely: with this off,
    :func:`athenaeum.transcript_receipts.write_receipt_for_origin` never
    loads the witness ledger and a ``user-stated`` classification
    is written exactly as it was before this issue existed — the
    ``correct_*`` authorship gate's live-classification decision is
    byte-identical, pinned by
    ``tests/test_transcript_receipts.py::TestGateFlagOffByteIdentical``.
    With it on, a ``user-stated`` claim is additionally checked against the
    hash-chained witness ledger (``docs/design/witness-ledger.md``); a hit
    upgrades the receipt's channel to ``witnessed``, and a miss is logged
    at WARNING with a ``witness_miss`` reason. Nothing gates on the result
    yet — this flag is intake-only. The gate, the readout, and the
    real-binary integration test are separate, later changes.

    Mirrors :func:`resolve_transcript_receipts_enabled`'s shape exactly: env
    ``ATHENAEUM_WITNESS_ATTESTATION_ENABLED`` (``1``/``true``/``yes``/``on``,
    case-insensitive) > yaml ``librarian.witness_attestation_enabled`` >
    default ``False``. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    Non-bool yaml values and unrecognized env strings log a warning and fall through to the next
    source.
    """
    env_value = env_bool("ATHENAEUM_WITNESS_ATTESTATION_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("witness_attestation_enabled")
            if isinstance(raw, bool):
                return raw
    return False


# ---------------------------------------------------------------------------
# Issue athenaeum#2156: `librarian.receipt_anchor.*` -- config surface for
# anchoring the witness-chain head and receipt-partition digests (see
# docs/design/witness-ledger.md "Anchoring" and athenaeum#2144 operator
# ruling 3). Six resolvers, kept together in one contiguous block appended
# at the end of this file (athenaeum#2158 is adding its own resolvers to
# this file concurrently; a shared end-of-file append point lets both
# lanes' diffs merge without conflict).
#
# Every nested segment below is read INLINE, in the resolver's own body,
# never through a shared helper -- so
# `tests/test_config_resolver_parity_generic.py`'s source-literal scan can
# see `librarian`/`receipt_anchor`/`<key>` (a factored-out lookup would
# hide the key and the resolver would read as dead to that gate), mirroring
# `resolve_receipt_signing_op_reference`'s identical note above. No seeds
# in `_DEFAULTS` (issue athenaeum#231).
#
# These five keys are the NIGHTLY anchoring path's config surface
# (athenaeum#2040, out of scope here). The two anchor paths athenaeum#2156
# itself ships -- the `UserPromptSubmit` hook's periodic spawn and the
# `session-end` anchor step, both in `athenaeum.claude_code_adapter` --
# use the witness package's own env-based configuration: the hook never loads
# athenaeum.yaml at all (it is a latency-sensitive per-prompt hook), and
# session-end's own constraint is a wall-clock budget, not adapter
# selection. These resolvers exist so the nightly lane, this parity gate,
# and `docs/reference/configuration.md` have a documented, discoverable
# home for the five knobs the design names, ahead of athenaeum#2040 wiring
# them to a consumer.
# ---------------------------------------------------------------------------


class ReceiptAnchorConfigError(ValueError):
    """An unknown ``librarian.receipt_anchor.adapters`` entry, or a
    malformed ``ots_calendars``/``ots_block_source`` (issue athenaeum#2156).

    Raised rather than silently dropping the value — mirrors
    :class:`ReceiptSealerConfigError`'s reasoning exactly: a typo in a
    security/evidence knob that silently disabled an anchor source would be
    invisible after the fact.
    """


#: Accepted ``librarian.receipt_anchor.adapters`` entries (issue
#: athenaeum#2156). They are the witness package's timestamping methods.
#: ``local-clock`` is the mandatory fallback and is always present in
#: :func:`resolve_receipt_anchor_adapters`'s return value even when absent
#: from an explicit list; ``opentimestamps`` is the optional network source.
RECEIPT_ANCHOR_ADAPTERS = ("local-clock", "opentimestamps")

#: Default OpenTimestamps calendars (issue athenaeum#2156) — a copy of the
#: witness package's own default calendar list rather than an import: this
#: module is the import root of nearly every CLI command, and the optional
#: ``athenaeum-witness`` distribution must not be needed just to resolve
#: one yaml default.
DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS = (
    "https://a.pool.opentimestamps.org",
    "https://b.pool.opentimestamps.org",
    "https://a.pool.eternitywall.com",
)

#: Default public block explorer for full OpenTimestamps verification
#: (issue athenaeum#2156) — a copy of the witness package's default, for
#: the same reason.
DEFAULT_RECEIPT_ANCHOR_OTS_BLOCK_SOURCE = "https://blockstream.info/api"


def resolve_receipt_anchor_adapters(config: dict[str, Any] | None) -> list[str]:
    """Resolve which anchoring adapters the nightly anchoring path
    (athenaeum#2040) should submit to (issue athenaeum#2156). DEFAULT
    ``["local-clock"]``.

    ``librarian.receipt_anchor.adapters`` must be a non-empty list drawn
    from :data:`RECEIPT_ANCHOR_ADAPTERS`; any other value, or an unknown
    entry, raises :class:`ReceiptAnchorConfigError` rather than silently
    dropping it (mirrors :func:`resolve_receipt_sealer`'s "never falls back
    to off" discipline). ``"local-clock"`` — the mandatory fallback — is
    ALWAYS present in the returned list: appended if the operator's own
    list omitted it, kept in its given position otherwise. Duplicate
    entries collapse to one. yaml only, no env override.
    """
    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _receipt_anchor = _librarian.get("receipt_anchor")
            if isinstance(_receipt_anchor, dict):
                raw = _receipt_anchor.get("adapters")
    if raw is None:
        return ["local-clock"]
    if not isinstance(raw, list) or not raw:
        raise ReceiptAnchorConfigError(
            f"librarian.receipt_anchor.adapters: expected a non-empty list "
            f"drawn from {list(RECEIPT_ANCHOR_ADAPTERS)}, got {raw!r}"
        )
    adapters: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or entry not in RECEIPT_ANCHOR_ADAPTERS:
            raise ReceiptAnchorConfigError(
                f"librarian.receipt_anchor.adapters: unknown adapter {entry!r}; "
                f"expected one of {list(RECEIPT_ANCHOR_ADAPTERS)}"
            )
        if entry not in adapters:
            adapters.append(entry)
    if "local-clock" not in adapters:
        adapters.append("local-clock")
    return adapters


def resolve_receipt_anchor_ots_calendars(config: dict[str, Any] | None) -> list[str]:
    """Resolve the OpenTimestamps calendar URLs the nightly anchoring path
    (athenaeum#2040) submits to (issue athenaeum#2156). DEFAULT the three
    public pools (:data:`DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS`).

    ``librarian.receipt_anchor.ots_calendars`` must be a non-empty list of
    non-empty strings; any other shape raises
    :class:`ReceiptAnchorConfigError`. yaml only, no env override — an
    operator who wants a per-invocation override uses the
    ``athenaeum-witness anchor`` command's own flags directly.
    """
    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _receipt_anchor = _librarian.get("receipt_anchor")
            if isinstance(_receipt_anchor, dict):
                raw = _receipt_anchor.get("ots_calendars")
    if raw is None:
        return list(DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS)
    if not isinstance(raw, list) or not raw or not all(
        isinstance(item, str) and item for item in raw
    ):
        raise ReceiptAnchorConfigError(
            f"librarian.receipt_anchor.ots_calendars: expected a non-empty "
            f"list of URL strings, got {raw!r}"
        )
    return list(raw)


def resolve_receipt_anchor_ots_block_source(config: dict[str, Any] | None) -> str:
    """Resolve the Esplora-compatible block explorer the nightly anchoring
    path's full Bitcoin verification reads (issue athenaeum#2156). DEFAULT
    the public block explorer
    (:data:`DEFAULT_RECEIPT_ANCHOR_OTS_BLOCK_SOURCE`).

    ``librarian.receipt_anchor.ots_block_source`` — ``"offline"`` is a
    valid value here too, the same sentinel the witness package recognizes
    (no network access at all). yaml only, no env override.
    """
    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _receipt_anchor = _librarian.get("receipt_anchor")
            if isinstance(_receipt_anchor, dict):
                raw = _receipt_anchor.get("ots_block_source")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return DEFAULT_RECEIPT_ANCHOR_OTS_BLOCK_SOURCE


def resolve_receipt_anchor_timeout_seconds(config: dict[str, Any] | None) -> float:
    """Resolve the per-adapter network timeout, in seconds, for the
    nightly anchoring path (issue athenaeum#2156). DEFAULT ``10``.

    ``librarian.receipt_anchor.timeout_seconds``. yaml only, no env
    override. Any positive int or float is accepted; anything else
    (including a non-positive value, or a bool — ``bool`` is an ``int``
    subclass in Python, so it is rejected explicitly rather than silently
    accepted as ``0``/``1`` seconds) falls back to the default rather than
    raising — a malformed timeout is a nuisance, not a security knob,
    unlike ``adapters`` above.
    """
    raw: Any = None
    if isinstance(config, dict):
        _librarian = config.get("librarian")
        if isinstance(_librarian, dict):
            _receipt_anchor = _librarian.get("receipt_anchor")
            if isinstance(_receipt_anchor, dict):
                raw = _receipt_anchor.get("timeout_seconds")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return 10.0


def resolve_witness_ledger_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the witness-ledger NIGHTLY opt-in (issue athenaeum#2040). DEFAULT OFF.

    Gates :func:`athenaeum.witness_anchor.run_nightly_anchor` entirely at
    its librarian call site: with this off, a nightly run writes nothing
    under ``wiki/_witness_anchors/`` or
    ``wiki/_transcript_receipts/_seals/anchors/``, makes no calendar call,
    and is byte-identical to a run from before this issue existed. That is
    the epic's migration rule (athenaeum#2144, "Migration and rollback"):
    every behaviour except the in-session anchoring cadence is behind a
    flag that defaults off, and rollback is turning the flag off.

    **One knob, two readers.** ``ATHENAEUM_WITNESS_LEDGER_ENABLED`` is the
    SAME env var the ``UserPromptSubmit`` hook reads
    (``athenaeum.claude_code_adapter._witness_ledger_enabled``) — the
    witness ledger being on is one fact, not two. Both read it through :func:`env_bool`, so ``1``
    and ``true`` arm the hook and the nightly run alike; this resolver adds
    the yaml home the nightly needs (the hook never loads ``athenaeum.yaml``).
    An operator who sets ``true`` (the documented value) gets both.

    Precedence: ``ATHENAEUM_WITNESS_LEDGER_ENABLED`` env
    (``1``/``true``/``yes``/``on``, case-insensitive) > yaml
    ``librarian.witness_ledger_enabled`` > default ``False``. No seed in
    ``_DEFAULTS`` (issue athenaeum#231). Non-bool yaml values and
    unrecognized env strings log a warning and fall through to the next source, exactly like
    :func:`resolve_witness_attestation_enabled`.
    """
    env_value = env_bool("ATHENAEUM_WITNESS_LEDGER_ENABLED", None)
    if env_value is not None:
        return env_value
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("witness_ledger_enabled")
            if isinstance(raw, bool):
                return raw
    return False


# ---------------------------------------------------------------------------
# Issue athenaeum#2333 (TG5): `librarian.witness.keys` -- the operator-declared
# witness-signing key registry. Appended here, at the end of the file, per
# this module's own established convention (see the `librarian.receipt_
# anchor.*` block above) of giving a concurrently-landing lane's resolver its
# own append point so two lanes' diffs don't collide on the same hunk.
#
# NAMING NOTE (recorded for the lane report): today's witness config is
# FLAT -- `librarian.witness_attestation_enabled` / `librarian.
# witness_ledger_enabled` above -- there is no existing `librarian.
# witness.*` nested family. Issue athenaeum#2333 names `librarian.witness.keys`
# explicitly, so this resolver INTRODUCES that nested family rather than
# joining one that already existed; the two flat keys are left exactly as
# they are (no migration asked for, none performed).
# ---------------------------------------------------------------------------


#: The signing-key strength vocabulary, weakest to strongest (issue
#: athenaeum#2333): ``none``, then the witness package's device-key storage
#: tiers (issue athenaeum#3307). A copy, not an import: this module has no
#: ``athenaeum_witness`` import. Bound to the package's own tier list by
#: `tests/test_witness_keys_config.py::test_strengths_match_witness_tiers`.
WITNESS_KEY_STRENGTHS: tuple[str, ...] = (
    "none",
    "file",
    "keychain",
    "hardware",
)


def resolve_witness_keys(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve the operator-declared witness-signing key registry at
    ``librarian.witness.keys`` (issue athenaeum#2333, TG5). DEFAULT ``{}``.

    .. code-block:: yaml

        librarian:
          witness:
            keys:
              ed25519:abcdef0123456789:
                public_key: "<standard base64 of the raw 32-byte Ed25519 public key>"
                strength: keychain

    Each entry is one enrolled witness DEVICE key (the key that certifies
    each session's signing key; see the witness package's
    ``make_enrolment``). ``public_key`` is standard base64 of the RAW
    Ed25519 public-key bytes -- never PEM, never OpenSSH wire format -- the
    encoding the witness package's ``TrustedKey`` takes. ``strength`` must
    be one of :data:`WITNESS_KEY_STRENGTHS` (the storage tier the key was
    enrolled at); this is the key's REGISTERED strength,
    independent of (and the yardstick for) whatever strength a ledger line
    signed by it claims -- see :meth:`athenaeum.witness_attestation.
    AttestationIndex.verified_strength`.

    Yaml only -- a signing-key registry is not an emergency override -- and
    strictly defensive, per-entry: a ``key_id`` that is not a non-empty
    string, a value that is not a mapping, a ``public_key`` that is
    missing / not a string / not valid base64 (leading/trailing whitespace
    stripped first -- a yaml scalar commonly carries it, and it must not
    turn a correctly-declared key into a dropped one) / not exactly 32
    bytes once decoded, or a ``strength`` outside
    :data:`WITNESS_KEY_STRENGTHS` drops that ONE entry rather than the
    whole map (or raising) -- one operator typo must not silently disable
    every OTHER registered key. Default ``{}``: with no declared keys,
    no witness-ledger signature is checked at all, and every line's
    verified strength is ``none``.

    **Every per-entry drop is LOUD** (``logger.warning``, naming the
    ``key_id``), matching this module's own malformed-value policy (see
    the module docstring's "Malformed-env-value policy" -- the same
    WARN-and-fall-back posture applied here to a malformed YAML entry
    rather than a malformed env var). An operator who declares a key that
    silently fails to register, with every line it signs reading back as
    unverified and no log line anywhere explaining why, cannot fix what
    they cannot see.
    """
    if not isinstance(config, dict):
        return {}
    librarian = config.get("librarian")
    if not isinstance(librarian, dict):
        return {}
    witness = librarian.get("witness")
    if not isinstance(witness, dict):
        return {}
    raw = witness.get("keys")
    if not isinstance(raw, dict):
        return {}
    keys: dict[str, dict[str, Any]] = {}
    for key_id, entry in raw.items():
        if not isinstance(key_id, str) or not key_id.strip():
            logger.warning(
                "librarian.witness.keys: key id %r is not a non-empty string -- dropping "
                "(issue athenaeum#2333)",
                key_id,
            )
            continue
        if not isinstance(entry, dict):
            logger.warning(
                "librarian.witness.keys[%r]: entry is not a mapping -- dropping (issue "
                "athenaeum#2333)",
                key_id,
            )
            continue
        raw_public_key = entry.get("public_key")
        strength = entry.get("strength")
        if not isinstance(raw_public_key, str) or not raw_public_key.strip():
            logger.warning(
                "librarian.witness.keys[%r]: public_key is missing or empty -- dropping "
                "(issue athenaeum#2333)",
                key_id,
            )
            continue
        if not isinstance(strength, str) or strength not in WITNESS_KEY_STRENGTHS:
            logger.warning(
                "librarian.witness.keys[%r]: strength %r is not one of %s -- dropping "
                "(issue athenaeum#2333)",
                key_id,
                strength,
                list(WITNESS_KEY_STRENGTHS),
            )
            continue
        try:
            public_key = base64.b64decode(raw_public_key.strip(), validate=True)
        except (ValueError, TypeError):
            logger.warning(
                "librarian.witness.keys[%r]: public_key is not valid base64 -- dropping "
                "(issue athenaeum#2333)",
                key_id,
            )
            continue
        if len(public_key) != 32:
            logger.warning(
                "librarian.witness.keys[%r]: public_key decodes to %d bytes, expected "
                "32 -- dropping (issue athenaeum#2333)",
                key_id,
                len(public_key),
            )
            continue
        keys[key_id.strip()] = {"public_key": public_key, "strength": strength}
    return keys
