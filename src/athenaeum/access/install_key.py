# SPDX-License-Identifier: Apache-2.0
"""The per-installation Ed25519 key (athenaeum#3290, access epic athenaeum#3282).

Every installation has one key, made on first use with no configuration. Its
fingerprint is the installation id: the device element of a request context.

Layering: L3 (imports :mod:`athenaeum.storage.local` only; ``cryptography`` is
imported lazily so importing this module costs nothing).

* **Where the seed lives.** In the machine-local private secret kind
  ``install_key``, never in a store. The file is created by *exclusive create*
  (:meth:`athenaeum.storage.local.Secret.create_exclusive`), so two first runs
  racing produce one key: the loser reads the winner's.
* **No configuration changes the key.** The kind is not overridable and nothing
  here reads configuration. The one input is the cache root the machine-local
  face resolves (an explicit ``cache_dir`` or ``ATHENAEUM_CACHE_DIR``): it
  decides *where* the machine-local files live, so a different cache root is
  a different installation, not a different key for this one.
* **Signing** uses the domain-separation prefix :data:`DOMAIN` so a signature
  made here can never be replayed as a signature over some other protocol's bytes.
  Rotation and revocation records are signed under their own prefixes
  (:data:`ROTATION_DOMAIN`, :data:`REVOKE_DOMAIN`), so no payload handed to
  :func:`sign` can produce a valid record signature.
* **Rotation** writes a record signed by both the old and the new key to the
  ``install_key_ledger`` kind. The old *public* key stays in that record, so
  every earlier signature still verifies; the old seed is dropped.
* **Revocation** (``revoke --self``) marks the current key revoked locally. A
  revoked key refuses to sign; its fingerprint is still the installation id until
  the key is rotated. Revocation state fails closed: a ledger with an unreadable
  line, or a revocation row whose signature does not verify, raises
  :class:`InstallKeyError` instead of reading as "not revoked".
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.storage import local

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

__all__ = [
    "DOMAIN",
    "REVOKE_DOMAIN",
    "ROTATION_DOMAIN",
    "InstallKeyError",
    "KeyRevokedError",
    "installation_id",
    "installation_id_if_present",
    "is_revoked",
    "public_key",
    "revoke_self",
    "rotate",
    "rotation_records",
    "sign",
    "verify",
    "verify_rotation",
]

#: Domain-separation prefix prepended to every payload before signing.
DOMAIN = b"athenaeum-install-v1\0"
#: Prefix for rotation records; distinct from :data:`DOMAIN` so ``sign`` cannot forge one.
ROTATION_DOMAIN = b"athenaeum-install-rotation-v1\0"
#: Prefix for revocation records; distinct from :data:`DOMAIN` and :data:`ROTATION_DOMAIN`.
REVOKE_DOMAIN = b"athenaeum-install-revoke-v1\0"

_KIND = "install_key"
_LEDGER = "install_key_ledger"
_LOCK = "install_key_lock"
_SEED_LEN = 32
_PARTIAL_RETRIES = 50
_PARTIAL_WAIT = 0.02


class InstallKeyError(Exception):
    """The key file is unusable (wrong size), or an operation cannot proceed."""


class KeyRevokedError(InstallKeyError):
    """The current key was revoked with ``athenaeum keys revoke --self``."""


def fingerprint_of(public_key_raw: bytes) -> str:
    """``SHA256:`` plus unpadded standard base64 of sha256 over the raw 32-byte public key.

    The OpenSSH ``SHA256:`` style, so the same string reads the same in both places.
    """
    digest = hashlib.sha256(public_key_raw).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _ed25519() -> Any:
    from cryptography.hazmat.primitives.asymmetric import ed25519

    return ed25519


def _private_from_seed(seed: bytes) -> Ed25519PrivateKey:
    if len(seed) != _SEED_LEN:
        raise InstallKeyError(
            f"the installation key file holds {len(seed)} bytes, expected {_SEED_LEN}; "
            "it is not replaced automatically"
        )
    return _ed25519().Ed25519PrivateKey.from_private_bytes(seed)


def _raw_public(private: Ed25519PrivateKey) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


def _seed_of(private: Ed25519PrivateKey) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return private.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )


def _read_seed(secret: local.Secret) -> bytes | None:
    """Read the seed; a short or empty file may be a creation in progress, so retry briefly.

    The exclusive create is atomic where hard links work; on filesystems without them it
    falls back to an in-place write that a reader can catch half-done.
    """
    seed = secret.read()
    for _ in range(_PARTIAL_RETRIES):
        if seed is None or len(seed) >= _SEED_LEN:
            break
        time.sleep(_PARTIAL_WAIT)
        seed = secret.read()
    return seed


def _load(cache_dir: Path | str | None, *, create: bool) -> Ed25519PrivateKey | None:
    secret = local.secret(_KIND, cache_dir=cache_dir)
    seed = _read_seed(secret)
    if seed is None:
        if not create:
            return None
        fresh = _ed25519().Ed25519PrivateKey.generate()
        if not secret.create_exclusive(_seed_of(fresh)):
            # Lost the race: the winner's file is complete the moment it exists.
            seed = _read_seed(secret)
            if seed is None:  # deleted between the two calls; take the slow path again
                return _load(cache_dir, create=True)
            return _private_from_seed(seed)
        return fresh
    return _private_from_seed(seed)


def installation_id(cache_dir: Path | str | None = None) -> tuple[str, str]:
    """``("install", "SHA256:<base64>")``; creates the key on the first call."""
    private = _load(cache_dir, create=True)
    assert private is not None
    return ("install", fingerprint_of(_raw_public(private)))


def installation_id_if_present(cache_dir: Path | str | None = None) -> tuple[str, str] | None:
    """The installation id, or ``None`` when no key exists. Never creates one."""
    private = _load(cache_dir, create=False)
    if private is None:
        return None
    return ("install", fingerprint_of(_raw_public(private)))


def public_key(cache_dir: Path | str | None = None) -> bytes:
    """The raw 32-byte public key of the current key (created on first use)."""
    private = _load(cache_dir, create=True)
    assert private is not None
    return _raw_public(private)


def _ledger_rows(cache_dir: Path | str | None) -> list[dict[str, Any]]:
    """Every ledger row; any unreadable line raises (revocation state fails closed)."""
    try:
        rows = local.ledger(_LEDGER, cache_dir=cache_dir).read()
    except (ValueError, UnicodeDecodeError) as exc:
        raise InstallKeyError(
            f"the installation key ledger has an unreadable line ({exc}); refusing to treat "
            "the key as un-revoked. Repair or remove the damaged line by hand."
        ) from exc
    if not all(isinstance(r, dict) for r in rows):
        raise InstallKeyError("the installation key ledger has a line that is not a record")
    return rows


def _revocation_body(record: dict[str, Any]) -> bytes:
    return _canonical({k: record[k] for k in ("type", "v", "fingerprint", "at")})


def _verify_revocation(record: dict[str, Any], pubkey: bytes) -> bool:
    try:
        return _verify_in(
            REVOKE_DOMAIN,
            record["fingerprint"],
            pubkey,
            _revocation_body(record),
            base64.b64decode(record["sig"], validate=True),
        )
    except Exception:  # noqa: BLE001 - a malformed record is not verified
        return False


def _revocation_of(
    private: Ed25519PrivateKey, cache_dir: Path | str | None
) -> dict[str, Any] | None:
    """The verified revocation row for *private*'s key, ``None`` when there is none.

    A row naming this key whose signature does not verify raises: a forged or damaged
    revocation row must not quietly read as "not revoked".
    """
    pub = _raw_public(private)
    fp = fingerprint_of(pub)
    found: dict[str, Any] | None = None
    for row in _ledger_rows(cache_dir):
        if row.get("type") == "revocation" and row.get("fingerprint") == fp:
            if not _verify_revocation(row, pub):
                raise InstallKeyError(
                    f"a revocation row for {fp} in the installation key ledger does not "
                    "verify; refusing to sign. Repair the ledger by hand."
                )
            found = found or row
    return found


def is_revoked(cache_dir: Path | str | None = None) -> bool:
    """Whether the current key has a local revocation record.

    Raises :class:`InstallKeyError` when the ledger cannot be read or a revocation row
    for this key does not verify (fail closed).
    """
    private = _load(cache_dir, create=False)
    if private is None:
        return False
    return _revocation_of(private, cache_dir) is not None


def _sign_with(private: Ed25519PrivateKey, payload: bytes, domain: bytes = DOMAIN) -> bytes:
    return bytes(private.sign(domain + bytes(payload)))


def sign(payload: bytes, cache_dir: Path | str | None = None) -> bytes:
    """Sign ``DOMAIN + payload`` with the current key (created on first use).

    Raises :class:`KeyRevokedError` once the key is revoked, and :class:`InstallKeyError`
    when revocation state cannot be established (unreadable ledger).
    """
    private = _load(cache_dir, create=True)
    assert private is not None
    if _revocation_of(private, cache_dir) is not None:
        fp = fingerprint_of(_raw_public(private))
        raise KeyRevokedError(f"the installation key {fp} is revoked; run `athenaeum keys rotate`")
    return _sign_with(private, payload)


def verify(fingerprint: str, pubkey: bytes, payload: bytes, sig: bytes) -> bool:
    """Whether *pubkey* has fingerprint *fingerprint* and *sig* signs ``DOMAIN + payload``.

    Never raises on malformed input; a bad key, fingerprint or signature is ``False``.
    """
    return _verify_in(DOMAIN, fingerprint, pubkey, payload, sig)


def _verify_in(domain: bytes, fingerprint: str, pubkey: bytes, payload: bytes, sig: bytes) -> bool:
    try:
        if len(pubkey) != _SEED_LEN or fingerprint_of(bytes(pubkey)) != fingerprint:
            return False
        ed = _ed25519()
        ed.Ed25519PublicKey.from_public_bytes(bytes(pubkey)).verify(
            bytes(sig), domain + bytes(payload)
        )
    except Exception:  # noqa: BLE001 - any failure to verify is "not verified"
        return False
    return True


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _rotation_body(record: dict[str, Any]) -> bytes:
    keys = ("type", "v", "old", "old_pub", "new", "new_pub", "at")
    return _canonical({k: record[k] for k in keys})


def rotate(cache_dir: Path | str | None = None) -> dict[str, Any]:
    """Replace the current key with a new one and return the rotation record.

    The record names both fingerprints and public keys and carries two signatures over the
    same bytes, one by each key, so it verifies under both (:func:`verify_rotation`). It is
    appended to the ledger *before* the new seed replaces the old, so a crash between the
    two leaves the old key current; running ``rotate`` again simply makes a fresh record.
    A revoked key may be rotated (that is the way out of revocation).
    """
    with local.lock(_LOCK, cache_dir=cache_dir):
        old = _load(cache_dir, create=True)
        assert old is not None
        new = _ed25519().Ed25519PrivateKey.generate()
        old_pub, new_pub = _raw_public(old), _raw_public(new)
        record: dict[str, Any] = {
            "type": "rotation",
            "v": 1,
            "old": fingerprint_of(old_pub),
            "old_pub": _b64(old_pub),
            "new": fingerprint_of(new_pub),
            "new_pub": _b64(new_pub),
            "at": _now(),
        }
        body = _rotation_body(record)
        record["sig_old"] = _b64(_sign_with(old, body, ROTATION_DOMAIN))
        record["sig_new"] = _b64(_sign_with(new, body, ROTATION_DOMAIN))
        local.ledger(_LEDGER, cache_dir=cache_dir).append(record)
        local.secret(_KIND, cache_dir=cache_dir).write(_seed_of(new))
        return record


def verify_rotation(record: dict[str, Any]) -> bool:
    """Whether *record* is signed by both the key it replaces and the key it installs."""
    try:
        body = _rotation_body(record)
        old_pub = base64.b64decode(record["old_pub"], validate=True)
        new_pub = base64.b64decode(record["new_pub"], validate=True)
        return _verify_in(
            ROTATION_DOMAIN,
            record["old"],
            old_pub,
            body,
            base64.b64decode(record["sig_old"], validate=True),
        ) and _verify_in(
            ROTATION_DOMAIN,
            record["new"],
            new_pub,
            body,
            base64.b64decode(record["sig_new"], validate=True),
        )
    except Exception:  # noqa: BLE001 - a malformed record is not verified
        return False


def rotation_records(cache_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Every rotation record, oldest first."""
    return [r for r in _ledger_rows(cache_dir) if r.get("type") == "rotation"]


def revoke_self(cache_dir: Path | str | None = None) -> dict[str, Any]:
    """Mark the current key revoked locally; returns the (self-signed) revocation record.

    Idempotent: a key already revoked returns its existing record.
    """
    with local.lock(_LOCK, cache_dir=cache_dir):
        private = _load(cache_dir, create=True)
        assert private is not None
        existing = _revocation_of(private, cache_dir)
        if existing is not None:
            return existing
        fp = fingerprint_of(_raw_public(private))
        record: dict[str, Any] = {"type": "revocation", "v": 1, "fingerprint": fp, "at": _now()}
        record["sig"] = _b64(_sign_with(private, _revocation_body(record), REVOKE_DOMAIN))
        local.ledger(_LEDGER, cache_dir=cache_dir).append(record)
        return record
