# SPDX-License-Identifier: Apache-2.0
"""Erasure classification and taint-propagation rules (athenaeum#985).

Split (c) of athenaeum#718's three-way re-scope (athenaeum#911 design lock
§8, `docs/extending/whole-store-adapter-design.md`): the nine acceptance criteria that
are **classification and taint-propagation logic**, sitting *above* wherever
the bytes land — decisions about *which* content is erasure-class and *what
may be written about it*, answerable without knowing whether the bytes land
on a filesystem or in a database. Split (b) (athenaeum#984, off-corpus
storage mechanics) and the store-contract work it depends on are **not**
touched or depended on here; this module builds its own test fixtures rather
than waiting for or wrapping either.

**No production caller was migrated onto this module in THIS slice (athenaeum#985).**
This mirrored the precedent :mod:`athenaeum.sensitivity` set for exactly this
shape of split (its own docstring: *"No production module imports this one
yet as of S1a/S1b ... that was slice S3"*) — the classification/taint logic
shipped fully implemented and fully tested, with wiring into a live write
path deferred as store-dependent, athenaeum#984-and-later territory. Every
function below has direct unit-test coverage exercising a real read/write
round trip, which is the "consumed, not dark" bar this repo's own precedent
sets for a slice in this position.

**That S3 migration is athenaeum#1116**, mirroring how :mod:`athenaeum.sensitivity`'s
own S3 (athenaeum#992) migrated S1a/S1b onto live callers. As of athenaeum#1116:
:mod:`athenaeum.merge` calls :func:`classify_inference_taint` at both compiled-page
write sites; :mod:`athenaeum.answer_ingest` calls :func:`classify_by_provenance` /
:func:`off_corpus_recall_source` on its re-ingestion path; and
:mod:`athenaeum.decay_sweep` calls :func:`reconcile_bucket_daily_with_pack`
(gated on an explicit ``data_class`` frontmatter field — see that function's
docstring). All three route to :mod:`athenaeum.off_corpus` when it is
configured, and log a structured warning naming the taint and the page when
it is not (a reversible default — no deployment breaks for lack of an
off-corpus surface).

This module covers:

- **AC1 — HMAC-keyed erasure-class hashes.** :func:`erasure_content_hash`
  plus the purgeable per-corpus key lifecycle (:func:`load_or_create_erasure_key`,
  :func:`purge_erasure_key`). A plain hash of a short, low-entropy erasure-class
  fact (an email, a role string) is dictionary-reversible and would smuggle
  pseudonymized personal data into git history through a ledger's back door;
  keying the hash means erasing the key erases linkability, without touching
  git history at all.
- **AC2 — opaque, uid-based person-entity slugs and pair ids.**
  :func:`opaque_person_slug`, :func:`opaque_pair_id`. Deliberately narrower
  than the ordinary wiki filename convention
  (``f"{uid}-{slugify(name)}.md"``, :class:`athenaeum.models.EntityIndex`),
  which embeds the display name for human readability — an erasure-class
  identity reference must never do that.
- **AC3 — conservative default classification.** :func:`classify_retention`
  enforces "a data subject whose jurisdiction is unknown at write time is
  classified erasure-class" *ahead of* any retention-pack lookup, so no pack
  can loosen it by omission.
- **AC4/AC5/AC6 — the three taint rules.**
  :func:`classify_inference_taint` (derivation — a claim/``## Inference``
  block whose basis cites erasure-class content is itself erasure-class),
  :func:`classify_by_provenance` (re-ingestion — content re-entering from an
  off-corpus recall is erasure-class by provenance, never re-guessed from
  content), and :data:`EGRESS_DISCLOSURE` (push-is-egress — the honest
  disclosure that a session transcript is an enumerable-but-unreachable copy
  the erasure cascade cannot reach), carried in every
  :class:`RedactionLedgerRecord`.
- **AC7 — named remediation path.** Documented in
  `docs/design/security-posture.md` ("Erasure remediation: misclassified in-git
  content"); :func:`build_history_rewrite_remediation_record` builds (never
  executes) the ledger entry that protocol requires.
- **AC8 — the redaction ledger.** :class:`RedactionLedgerRecord` records
  THAT something was redacted/erased and WHY — structurally, not by
  convention: the dataclass has no content/free-text field for a caller to
  misuse.
- **AC9 — retention policy packs as data.** :class:`RetentionPack` /
  :class:`RetentionRule`, loaded from the packaged YAML files under
  `src/athenaeum/retention_packs/` (never a Python literal — see that
  package's own docstring), selected/overridden via
  ``erasure.retention_pack`` / ``erasure.retention_packs.<name>`` in
  ``athenaeum.yaml`` (:func:`athenaeum.storage_settings.resolve_retention_pack_selection`
  / :func:`athenaeum.storage_settings.resolve_retention_pack_overrides`). Honors the
  ``bucket: daily`` -> ``delete-after`` mapping
  `docs/design/provenance-shape.md` §8.8 commits to
  (:func:`reconcile_bucket_daily_with_pack`) as a **documented mapping**,
  not a rewrite of :mod:`athenaeum.decay_sweep`'s current (unchanged)
  behavior — see that function's docstring.

**Layering:** L3 service, peer to :mod:`athenaeum.sensitivity` /
:mod:`athenaeum.provenance` / :mod:`athenaeum.fingerprint`. Imports
:mod:`athenaeum.storage.filestore` and :mod:`athenaeum.storage.filestore` (L0/L1, for the durable
write primitives), :mod:`athenaeum.models` (L1, for :func:`slugify`),
:mod:`athenaeum.provenance` (L1, for :class:`SourceRef` / :func:`parse_source`)
and :mod:`athenaeum.config` (L2, for ``resolve_cache_dir`` and the two new
``resolve_retention_pack_*`` functions) at module scope — the same
"L3 reach down to L2" direction :mod:`athenaeum.sensitivity` already uses.
:mod:`athenaeum.inference_blocks` is imported function-locally inside
:func:`classify_inference_taint` purely for locality with the one function
that needs it; there is no cycle either way (``inference_blocks`` has no
athenaeum imports at all).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, Protocol

import yaml

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.config_core import StorageConfigError, resolve_cache_dir
from athenaeum.models import slugify
from athenaeum.provenance import SourceRef, parse_source
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    available_adapters,
    erase_file,
    local,
    repository,
)
from athenaeum.storage_settings import (
    ErasureKeySourceSpec,
    erasure_key_source_ref,
    resolve_erasure_key_source,
    resolve_redaction_ledger_location,
    resolve_retention_pack_overrides,
    resolve_retention_pack_selection,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# AC1 — HMAC-keyed erasure-class hashes + purgeable per-corpus key
# ---------------------------------------------------------------------------

#: Key filename under the cache dir (machine-local / ``operational``, R3 —
#: `docs/extending/whole-store-adapter-design.md` §5.2). Deliberately NOT under
#: ``knowledge_root`` (wiki/raw): a key that ever entered git history would
#: need the same history-rewrite remediation (AC7) this module exists to
#: avoid for ordinary key rotation. Purging is then a plain file delete —
#: instant, no git operation, no clone to chase (see "Reversible defaults
#: taken" in the athenaeum#985 PR for the one-key-per-machine consequence
#: this choice carries).
ERASURE_KEY_FILENAME = "_erasure_hmac_key"

_ERASURE_KEY_BYTES = 32
_HEX_KEY_RE = re.compile(r"^[0-9a-f]{%d}$" % (_ERASURE_KEY_BYTES * 2))


class ErasureKeyError(RuntimeError):
    """Raised when the erasure HMAC key file exists but is unreadable/corrupt.

    Loud by design, mirroring every other fail-closed config/state error in
    this codebase (:class:`athenaeum.storage.StorageConfigError`,
    :class:`athenaeum.sensitivity.SensitivityConfigError`): a corrupt key
    file must never silently fall back to hashing unkeyed, since that would
    reintroduce exactly the plain-hash leak AC1 exists to close.
    """


class ErasureKeySource(Protocol):
    """Where the per-corpus erasure HMAC key lives (issue athenaeum#3477).

    The seam both key consumers (the redaction-ledger fingerprint and
    :mod:`athenaeum.contact_index_cache`) resolve the key through, so a key held
    somewhere other than a local file is a new source, not a change to either consumer.
    Three exist: :class:`LocalFileKeySource` (the default), :class:`KeychainKeySource`
    (the macOS login keychain) and :class:`OnePasswordKeySource` (the 1Password command
    line); athenaeum#3498.
    """

    def load_or_create(self) -> bytes:
        """The key, generating and persisting one if the source holds none.

        Raises :class:`ErasureKeyError` when the source cannot be read or holds a
        corrupt key; never returns a substitute key.
        """
        ...

    def load(self) -> bytes | None:
        """The key the source already holds, or ``None``; never creates one (athenaeum#4229).

        What a read uses. Raises :class:`ErasureKeyError` as :meth:`load_or_create` does.
        """
        ...

    def purge(self) -> bool:
        """Delete the key. ``True`` iff a key was deleted. Purge is total, with no grace window."""
        ...


class LocalFileKeySource:
    """The key in a private file: today's behaviour, behind :class:`ErasureKeySource`.

    The file is the ``erasure_key`` kind of :mod:`athenaeum.storage.local`: ``0600``,
    created atomically, and refused inside any registered store location. *path* is the
    operator's ``erasure.key_source.path``; without it the file is
    ``<cache_dir>/_erasure_hmac_key`` (``arg > ATHENAEUM_CACHE_DIR env > ~/.cache/athenaeum``).
    """

    def __init__(self, path: Path | None = None, *, cache_dir: Path | None = None) -> None:
        self._path = path
        self._cache_dir = cache_dir

    @property
    def path(self) -> Path:
        """Where the key file is (or would be)."""
        if self._path is not None:
            return self._path
        return resolve_erasure_key_path(self._cache_dir)

    def _secret(self) -> local.Secret:
        try:
            return local.secret("erasure_key", cache_dir=self._cache_dir, override=self._path)
        except local.LocalRefusal as exc:
            raise ErasureKeyError(f"erasure key at {self.path} is refused: {exc}") from exc

    def load(self) -> bytes | None:
        secret = self._secret()
        try:
            data = secret.read()
        except OSError as exc:
            raise ErasureKeyError(f"erasure key at {self.path} is unreadable: {exc}") from exc
        if data is None:
            return None
        raw = data.decode("utf-8", errors="replace").strip()
        if not _HEX_KEY_RE.match(raw):
            raise ErasureKeyError(
                f"erasure key at {self.path} is corrupt (expected "
                f"{_ERASURE_KEY_BYTES * 2} hex chars); purge it explicitly "
                "before a new one can be generated (purge_configured_erasure_key() for "
                "a configured key source; purge_erasure_key() for the cache default)"
            )
        return bytes.fromhex(raw)

    def load_or_create(self) -> bytes:
        stored = self.load()
        if stored is not None:
            return stored
        secret = self._secret()
        key = os.urandom(_ERASURE_KEY_BYTES)
        try:
            secret.write(key.hex().encode("ascii"))
        except (OSError, local.LocalRefusal) as exc:
            raise ErasureKeyError(f"erasure key at {self.path} cannot be written: {exc}") from exc
        return key

    def purge(self) -> bool:
        secret = self._secret()
        if local.probe(self.path).is_symlink:
            # Unlinking a link removes the link and leaves the key it points at, so the
            # purge would report a shred that did not happen. Fail closed; follow nothing.
            raise ErasureKeyError(
                f"erasure key path {self.path} is a symlink: refusing to purge, because "
                "that would remove the link and leave the key behind. Point "
                "erasure.key_source.path at the key file itself and purge again"
            )
        existed = secret.read() is not None
        secret.delete()
        return existed


def _parse_hex_key(raw: str, where: str) -> bytes:
    """The key bytes of a stored hex string, or :class:`ErasureKeyError` naming *where*."""
    raw = raw.strip()
    if not _HEX_KEY_RE.match(raw):
        raise ErasureKeyError(
            f"erasure key in {where} is corrupt (expected {_ERASURE_KEY_BYTES * 2} hex chars); "
            "purge it explicitly before a new one can be generated "
            "(purge_configured_erasure_key())"
        )
    return bytes.fromhex(raw)


#: The macOS Keychain item the ``keychain`` source uses: fixed, so there is one erasure key
#: per login keychain and nothing for an operator to misname.
KEYCHAIN_SERVICE = "athenaeum"
KEYCHAIN_ACCOUNT = "erasure-hmac-key"


class KeychainKeySource:
    """The key in the macOS login keychain (``erasure.key_source.type: keychain``).

    The item is :data:`KEYCHAIN_SERVICE` / :data:`KEYCHAIN_ACCOUNT`, held as the same hex
    text the local file holds. Access goes through :func:`athenaeum.storage.local.keychain`,
    which pins the ``keyring`` macOS backend (the ``athenaeum[keychain]`` extra); off macOS,
    without the extra, or on any backend error the source raises :class:`ErasureKeyError`
    and never falls back to a file. ``keyring`` documents that any script run by the same
    Python executable as the same user can read the item without a prompt.

    *backend* is for tests: a ``keyring`` backend used instead of the macOS one.
    """

    def __init__(self, *, backend: Any = None) -> None:
        self._item = local.keychain(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, backend=backend)

    def load(self) -> bytes | None:
        try:
            stored = self._item.read()
        except local.LocalRefusal as exc:
            raise ErasureKeyError(f"erasure key in the macOS keychain is refused: {exc}") from exc
        return None if stored is None else _parse_hex_key(stored, "the macOS keychain")

    def load_or_create(self) -> bytes:
        try:
            stored = self._item.read()
            if stored is not None:
                return _parse_hex_key(stored, "the macOS keychain")
            key = os.urandom(_ERASURE_KEY_BYTES)
            self._item.write(key.hex())
        except local.LocalRefusal as exc:
            raise ErasureKeyError(f"erasure key in the macOS keychain is refused: {exc}") from exc
        return key

    def purge(self) -> bool:
        try:
            return self._item.delete()
        except local.LocalRefusal as exc:
            raise ErasureKeyError(f"erasure key in the macOS keychain is refused: {exc}") from exc


#: Seconds one ``op`` call may take. Generous: an unlock prompt waits on the operator.
_OP_TIMEOUT_SECONDS = 60.0


class OnePasswordKeySource:
    """The key in a 1Password item (``erasure.key_source.type: 1password``).

    *ref* is ``op://<vault>/<item>/<field>``, validated by
    :func:`athenaeum.storage_settings.erasure_key_source_ref`. The 1Password CLI (``op``) does the
    work, run through :func:`athenaeum.storage.local.run`: its absolute path is resolved
    once, the argument list never goes through a shell, standard input is closed (or, to
    create the item, carries the item template so the key is never in an argument list),
    each call has a timeout, and its output is never logged. A missing ``op``, a signed-out
    account, a timeout, a non-zero exit or empty output is a refusal
    (:class:`ErasureKeyError`) and never a fallback. Exit codes are undocumented, so none
    is interpreted: an item that is absent is told from a signed-out account by listing
    the vault, which succeeds only when signed in.

    Purge deletes the item rather than archiving it; the service may still keep it in
    Recently Deleted until that is emptied or expires. ``op item list`` names the
    item; a title or id that matches more than one item is refused.
    """

    def __init__(self, ref: str, *, timeout: float = _OP_TIMEOUT_SECONDS) -> None:
        self._ref = ref
        self._vault, self._item, self._field = ref[len("op://") :].split("/")
        self._timeout = timeout
        self._op: str | None = None

    def _binary(self) -> str:
        if self._op is None:
            found = local.which("op", executable=True)
            if found is None:
                raise ErasureKeyError(
                    "the 1Password CLI ('op') was not found on PATH; install it and sign in "
                    "(the key is not falling back to a file)"
                )
            if not os.path.isabs(found):
                # A relative or empty PATH entry would resolve against the working
                # directory, and the program found there would be sent the key.
                raise ErasureKeyError(
                    "the 1Password CLI ('op') resolves to a relative path (a relative or "
                    "empty PATH entry); put an absolute directory first on PATH"
                )
            self._op = found
        return self._op

    def _run(self, *args: str, stdin: bytes = b"", expect_output: bool = True) -> str:
        """One ``op`` call; its standard output, never logged.

        Empty output is a refusal unless the call has none to give (``item delete``).
        """
        timed_out = False
        try:
            done = local.run(
                [self._binary(), *args],
                input=stdin,
                capture_output=True,
                timeout=self._timeout,
                check=False,
            )
        except local.TimeoutExpired:
            timed_out = True
        except (OSError, local.SubprocessError, local.LocalRefusal) as exc:
            raise ErasureKeyError(
                f"the 1Password CLI ('op') could not be run: {type(exc).__name__}"
            ) from exc
        if timed_out:
            # Raised outside the handler so no exception, with its partial output (which
            # may hold the key), is attached as the cause or the context.
            raise ErasureKeyError("the 1Password CLI ('op') timed out")
        out = done.stdout.decode("utf-8", errors="replace") if done.stdout else ""
        if done.returncode != 0 or (expect_output and not out.strip()):
            raise ErasureKeyError(
                f"the 1Password CLI ('op') failed or returned nothing for {self._ref}: it may be "
                "signed out or the item or field may be unreachable (the key is not falling "
                "back to a file)"
            )
        return out

    def _matching_ids(self) -> list[str]:
        """The ids of the vault's items titled (or identified) as the reference's item."""
        out = self._run("item", "list", f"--vault={self._vault}", "--format=json")
        try:
            items = json.loads(out)
        except ValueError as exc:
            raise ErasureKeyError("the 1Password CLI ('op') returned an unreadable list") from exc
        if not isinstance(items, list):
            raise ErasureKeyError("the 1Password CLI ('op') returned an unreadable list")
        ids = [
            str(entry["id"])
            for entry in items
            if isinstance(entry, dict)
            and entry.get("id")
            and self._item in (entry.get("title"), entry.get("id"))
        ]
        if len(ids) > 1:
            raise ErasureKeyError(
                f"{len(ids)} 1Password items match {self._ref}; name one by its id or "
                "remove the duplicates"
            )
        if ids and ids[0].startswith("-"):
            raise ErasureKeyError("the 1Password CLI ('op') returned an unusable item id")
        return ids

    def _read(self) -> str:
        return self._run("read", "--no-newline", self._ref)

    def _create(self, key_hex: str) -> None:
        field: dict[str, str] = {
            "id": self._field,
            "label": self._field,
            "type": "CONCEALED",
            "value": key_hex,
        }
        if self._field == "password":
            field["purpose"] = "PASSWORD"
        template = {"title": self._item, "category": "PASSWORD", "fields": [field]}
        self._run(
            "item",
            "create",
            "-",  # read the item template from standard input
            f"--vault={self._vault}",
            "--format=json",
            stdin=json.dumps(template).encode("utf-8"),
            expect_output=False,
        )

    def load(self) -> bytes | None:
        if not self._matching_ids():
            return None
        return _parse_hex_key(self._read(), "the 1Password item")

    def load_or_create(self) -> bytes:
        stored = self.load()
        if stored is not None:
            return stored
        key = os.urandom(_ERASURE_KEY_BYTES)
        self._create(key.hex())
        # A key that cannot be read back by its reference would be lost with this process.
        try:
            text = self._read()
        except ErasureKeyError:
            self._discard_created()
            raise
        if _parse_hex_key(text, "the 1Password item") != key:
            self._discard_created()
            raise ErasureKeyError(f"the 1Password item {self._ref} did not return the new key")
        return key

    def _delete(self, item_id: str) -> None:
        self._run("item", "delete", item_id, f"--vault={self._vault}", expect_output=False)

    def _discard_created(self) -> None:
        try:
            for item_id in self._matching_ids():
                self._delete(item_id)
        except ErasureKeyError:
            log.warning("a freshly created 1Password erasure key item could not be removed")

    def purge(self) -> bool:
        ids = self._matching_ids()
        for item_id in ids:
            self._delete(item_id)
        return bool(ids)


#: One constructor per ``erasure.key_source.type``. ``athenaeum.config`` validates the
#: type against ``IMPLEMENTED_KEY_SOURCE_TYPES``; a test pins the two sets together.
KEY_SOURCE_TYPES: dict[
    str, Callable[[ErasureKeySourceSpec, Path | None, dict[str, Any] | None], ErasureKeySource]
] = {
    "local-file": lambda spec, cache_dir, config: LocalFileKeySource(
        spec.path, cache_dir=cache_dir
    ),
    "keychain": lambda spec, cache_dir, config: KeychainKeySource(),
    "1password": lambda spec, cache_dir, config: OnePasswordKeySource(
        erasure_key_source_ref(config)
    ),
}


def key_source_from_config(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
    *,
    cache_dir: Path | None = None,
) -> ErasureKeySource:
    """The configured key source: ``erasure.key_source`` of *config*, validated.

    Raises :class:`athenaeum.config_core.StorageConfigError` for an unimplemented type
    (athenaeum#3498), a malformed block, or a local-file key inside a store location
    (the redaction ledger is always written to the store). There is no fallback to the
    local file. Without an ``erasure.key_source`` block the source is the local file in
    the cache directory, exactly as before the setting existed, so purge still shreds.
    """
    spec = resolve_erasure_key_source(config)
    if spec.type == "local-file":
        _refuse_key_beside_the_ledger(config, spec, store, cache_dir)
    return KEY_SOURCE_TYPES[spec.type](spec, cache_dir, config)


def refuse_local_key_inside_a_store(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
    *,
    cache_dir: Path | None = None,
) -> None:
    """Raise :class:`StorageConfigError` when the configured local-file key lies in a store.

    The check :func:`key_source_from_config` makes, without building a key source, so
    ``athenaeum storage migrate`` can run it before it moves redaction rows into the
    store (athenaeum#3662). A key source of any other type is never in a store location.
    """
    spec = resolve_erasure_key_source(config)
    if spec.type == "local-file":
        _refuse_key_beside_the_ledger(config, spec, store, cache_dir)


def _refuse_key_beside_the_ledger(
    config: dict[str, Any] | None,
    spec: ErasureKeySourceSpec,
    store: storage.StorageFacade,
    cache_dir: Path | None,
) -> None:
    """Refuse a ``local-file`` key inside a store location: the ledger is in the store.

    A key kept beside the fingerprints it protects reaches that store's history, and purging
    it would no longer shred. Decides by file identity
    (:func:`athenaeum.storage.local.is_within`: case aliases, symlinks and ``..`` cannot
    slip past, and a path the kernel cannot resolve counts as inside) against every store
    location root of *config* under *knowledge_root*, for the cache default as well as a
    named ``path``. Does not rely on the local face's refusal, which
    acts only once a store has been opened. Applies whatever ``erasure.redaction_ledger``
    says: since athenaeum#3662 ``machine`` writes the store too.
    """
    _ledger_location(config)
    knowledge_root = store.directory()
    key_path = spec.path if spec.path is not None else resolve_erasure_key_path(cache_dir)
    roots = [knowledge_root]
    for name, adapter in available_adapters(config).items():
        if name != DEFAULT_ADAPTER_NAME:
            roots.append(adapter.resolve_root(knowledge_root))
    for root in roots:
        try:
            inside = local.is_within(key_path, root)
        except local.LocalRefusal:
            # A path the kernel cannot resolve is not provably outside the store.
            inside = True
        if inside:
            raise StorageConfigError(
                f"the erasure key at {key_path} lies inside the store location {root}, "
                "where the redaction ledger is written: a key kept beside the fingerprints "
                "it protects reaches that store's history and purging it would no longer "
                "shred. Put the key outside every store (erasure.key_source.path), or use "
                "a keychain or 1password key source"
            )


def purge_configured_erasure_key(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
    *,
    cache_dir: Path | None = None,
) -> bool:
    """Purge the key of the CONFIGURED source (:func:`key_source_from_config`).

    ``True`` iff a key was deleted. :func:`purge_erasure_key` only ever reaches the cache
    default, so with an ``erasure.key_source.path`` it would delete the wrong file (or none)
    and leave every fingerprint linkable; a caller that holds a config purges through this.
    A refused configuration raises and purges nothing.
    """
    return key_source_from_config(config, store, cache_dir=cache_dir).purge()


def resolve_erasure_key_path(cache_dir: Path | None = None) -> Path:
    """Resolve the erasure HMAC key path: ``<cache_dir>/_erasure_hmac_key``.

    Same resolver shape as every other cache-dir artifact in this codebase
    (:func:`athenaeum.push_metrics.push_records_path`): ``arg >
    ATHENAEUM_CACHE_DIR env > ~/.cache/athenaeum``.
    """
    return resolve_cache_dir(cache_dir) / ERASURE_KEY_FILENAME


def load_or_create_erasure_key(cache_dir: Path | None = None) -> bytes:
    """Load the per-corpus HMAC key, generating and persisting one if absent.

    A thin wrapper over :class:`LocalFileKeySource` at the default cache path, which is
    the key source when none is configured. A caller that holds a config resolves the key
    through :func:`key_source_from_config` instead. A 32-byte (256-bit)
    cryptographically random key (:func:`os.urandom`), persisted as its hex encoding,
    ``0600``. Idempotent: a second call with the same *cache_dir* returns the SAME key.

    Raises :class:`ErasureKeyError` when the file exists but does not decode
    as the expected hex shape — a corrupt key must never be silently
    replaced (that would orphan every hash already computed with it, which
    is exactly what :func:`purge_erasure_key` is for, deliberately) or
    silently bypassed (that would fall back toward an unkeyed/plain hash).
    """
    return LocalFileKeySource(cache_dir=cache_dir).load_or_create()


def purge_erasure_key(cache_dir: Path | None = None) -> bool:
    """Delete the per-corpus HMAC key. Returns ``True`` iff a key was deleted.

    This is the whole point of AC1: every hash previously computed with the
    purged key is now permanently unlinkable from the content that produced
    it — the content hash stays in whatever ledger recorded it (that ledger
    entry's own "that-and-why, never what" guarantee, AC8, was never the
    hash's job), but nobody can any longer take a candidate string, hash it
    with the (now-gone) key, and match it against that stored hash. A
    subsequent :func:`load_or_create_erasure_key` call generates a brand-new,
    unrelated key — this function performs no rotation bookkeeping and keeps
    none: purge is deliberately total, not a rotation with an old-key
    grace window (a grace window would keep the exact linkability this
    function exists to destroy). A thin wrapper over :class:`LocalFileKeySource` at the cache
    default: with a configured key source use :func:`purge_configured_erasure_key`.
    """
    return LocalFileKeySource(cache_dir=cache_dir).purge()


def erasure_content_hash(text: str, *, key: bytes) -> str:
    """HMAC-SHA256 keyed hash of *text* — the ONLY hash an erasure-class
    claim's content may ever be reduced to for ledger/breadcrumb storage.

    Never a plain ``hashlib.sha256(text)`` / ``hashlib.sha1(text)`` /
    ``hashlib.md5(text)`` — see the module docstring's AC1 rationale. Two
    different keys over the SAME text produce two DIFFERENT, uncorrelatable
    hashes (verified by ``tests/test_erasure.py``'s
    ``test_different_keys_produce_different_hashes``) — the property that
    makes :func:`purge_erasure_key` meaningful: once the key that produced a
    stored hash is gone, no plain re-hash of a candidate string, with any
    key, can ever reproduce it again.
    """
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# AC2 — opaque, uid-based person-entity slugs and pair ids
# ---------------------------------------------------------------------------

#: The shape :func:`athenaeum.models.generate_uid` produces (16-char lowercase
#: hex from ``secrets.token_hex(8)``; pages minted before athenaeum#2771 carry
#: 8-char uids, which stay valid) — the SAME opaque identity primitive the
#: rest of the codebase already uses (:class:`athenaeum.models.EntityIndex`,
#: :func:`athenaeum.pii.uid_on_record`), not a new id scheme. This module
#: only adds NAME-FREE renderings of it for erasure-class ledgers/filenames;
#: it does not mint uids itself.
_UID_RE = re.compile(r"^(?:[0-9a-f]{8}|[0-9a-f]{16})$")


class OpaqueIdentityError(ValueError):
    """Raised when a value handed to an opaque-identity builder is not a uid.

    Loud by design: silently accepting an arbitrary string (which could be a
    slugified NAME) here would defeat AC2's entire purpose.
    """


def _require_uid(uid: str) -> str:
    if not isinstance(uid, str) or not _UID_RE.match(uid):
        raise OpaqueIdentityError(
            "uid must be an 8- or 16-char lowercase-hex id "
            "(athenaeum.models.generate_uid() shape); got "
            f"{uid!r} — erasure-class identity references must never be "
            "name-derived (AC2)"
        )
    return uid


def opaque_person_slug(uid: str) -> str:
    """Return a name-free identity reference for an erasure-class person.

    Deliberately narrower than the ordinary wiki filename convention
    (``f"{uid}-{slugify(name)}.md"``, :meth:`athenaeum.models.EntityRecord.filename`) —
    that convention embeds the display name for human readability, which is
    exactly what an erasure-class reference must never do. Any ledger,
    breadcrumb, or off-corpus key this module (or a future consumer)
    constructs for an erasure-class person MUST use this instead.
    """
    return f"person-{_require_uid(uid)}"


def opaque_pair_id(uid_a: str, uid_b: str) -> str:
    """Return an order-independent, name-free id for a pair of erasure-class entities.

    Sorts the two uids before joining, so ``opaque_pair_id(a, b) ==
    opaque_pair_id(b, a)`` — the same order-independence
    :func:`athenaeum.fingerprint.claim_pair_fingerprint` already establishes
    for claim-pair hashing, applied here to entity-pair identity instead.
    """
    a, b = sorted((_require_uid(uid_a), _require_uid(uid_b)))
    return f"pair-{a}-{b}"


# ---------------------------------------------------------------------------
# AC9 — retention policy packs as data (keyed on memory_class/data_class/jurisdiction)
# ---------------------------------------------------------------------------

#: The closed action vocabulary a retention rule may name (issue athenaeum#985's
#: own AC9 wording, verbatim).
RETENTION_ACTIONS: frozenset[str] = frozenset(
    {"refuse-write", "store-off-corpus", "demote-cold", "delete-after", "retain-until"}
)

#: The two actions whose meaning REQUIRES a ``period`` — the other three
#: (``refuse-write``, ``store-off-corpus``, ``demote-cold``) are unconditional.
_PERIOD_REQUIRED_ACTIONS: frozenset[str] = frozenset({"delete-after", "retain-until"})

#: The normalized token for "no jurisdiction recorded" — never a pack key
#: (see :func:`classify_retention`'s docstring for why).
UNKNOWN_JURISDICTION = "unknown"

#: AC3's hard, pack-independent conservative default. No retention pack,
#: built-in or operator-authored, may loosen this: it is enforced in
#: :func:`classify_retention` BEFORE any pack lookup runs, never read out of
#: a pack's own table (see that function's docstring).
UNKNOWN_JURISDICTION_ACTION = "store-off-corpus"

#: The two action names that mean "this content is erasure-class" (AC3's
#: "misclassifying toward the strict side is recoverable" reads: content the
#: system either refuses to keep in git-versioned form at all, or keeps only
#: off-corpus where a true delete is possible — see
#: `docs/extending/whole-store-adapter-design.md` §4.5, "git is a capability... git's
#: durability is precisely what makes erasure impossible").
ERASURE_CLASS_ACTIONS: frozenset[str] = frozenset({"refuse-write", "store-off-corpus"})

#: The two packaged pack names shipped under ``src/athenaeum/retention_packs/``.
PACKAGED_RETENTION_PACK_NAMES: tuple[str, ...] = ("us-default", "eu-gdpr")


class RetentionPackError(ValueError):
    """Raised when a retention pack (built-in or operator-authored) is malformed.

    Loud by design, matching :class:`athenaeum.sensitivity.SensitivityConfigError`
    / :class:`athenaeum.storage.StorageConfigError`: a bad pack must never
    silently resolve to "no rule" — that would be a classification gap with
    a data-protection consequence, not a cosmetic config typo.
    """


@dataclass(frozen=True)
class RetentionRule:
    """One ``(memory_class, data_class, jurisdiction) -> action`` mapping.

    ``period`` is an opaque string (e.g. ``"P7Y"``, ``"P1Y"`` — ISO-8601
    duration shorthand, never parsed here) carried through for a future
    enforcement slice to interpret; this issue ships the classification and
    the data shape, not execution against live data.
    """

    memory_class: str
    data_class: str
    jurisdiction: str
    action: str
    period: str | None = None

    def __post_init__(self) -> None:
        if self.action not in RETENTION_ACTIONS:
            raise RetentionPackError(
                f"retention rule action {self.action!r} must be one of {sorted(RETENTION_ACTIONS)}"
            )
        if self.action in _PERIOD_REQUIRED_ACTIONS and not self.period:
            raise RetentionPackError(f"retention rule action {self.action!r} requires a period")

    def is_erasure_class(self) -> bool:
        """``True`` iff this rule's action means the content is erasure-class."""
        return self.action in ERASURE_CLASS_ACTIONS


@dataclass(frozen=True)
class RetentionPack:
    """A named, ordered set of retention rules plus a fallback default.

    ``default_action``/``default_period`` govern any ``(memory_class,
    data_class, jurisdiction)`` triple the pack's own ``rules`` do not name —
    a pack need not enumerate every triple. This is genuinely different from
    AC3's hard-coded unknown-jurisdiction default
    (:data:`UNKNOWN_JURISDICTION_ACTION`): the pack default applies to a
    KNOWN jurisdiction the pack's table simply hasn't covered; the AC3
    default applies to an UNKNOWN jurisdiction and is never routed through a
    pack's default at all (see :func:`classify_retention`).
    """

    name: str
    default_action: str
    rules: tuple[RetentionRule, ...] = ()
    default_period: str | None = None

    def __post_init__(self) -> None:
        if self.default_action not in RETENTION_ACTIONS:
            raise RetentionPackError(
                f"retention pack {self.name!r}: default_action "
                f"{self.default_action!r} must be one of {sorted(RETENTION_ACTIONS)}"
            )
        if self.default_action in _PERIOD_REQUIRED_ACTIONS and not self.default_period:
            raise RetentionPackError(
                f"retention pack {self.name!r}: default_action "
                f"{self.default_action!r} requires default_period"
            )

    def lookup(self, *, memory_class: str, data_class: str, jurisdiction: str) -> RetentionRule:
        """The governing rule for one triple: an exact match, else this pack's default.

        *jurisdiction* here is always a KNOWN jurisdiction — callers route
        :data:`UNKNOWN_JURISDICTION` through :func:`classify_retention`'s
        hard-coded AC3 default instead of reaching this method at all.
        """
        for rule in self.rules:
            if (rule.memory_class, rule.data_class, rule.jurisdiction) == (
                memory_class,
                data_class,
                jurisdiction,
            ):
                return rule
        return RetentionRule(
            memory_class=memory_class,
            data_class=data_class,
            jurisdiction=jurisdiction,
            action=self.default_action,
            period=self.default_period,
        )


def _pack_from_dict(name: str, data: dict[str, Any]) -> RetentionPack:
    if not isinstance(data, dict):
        raise RetentionPackError(f"retention pack {name!r} must be a mapping")
    default_action = data.get("default_action")
    if not isinstance(default_action, str):
        raise RetentionPackError(f"retention pack {name!r} is missing a string default_action")
    default_period = data.get("default_period")
    if default_period is not None and not isinstance(default_period, str):
        raise RetentionPackError(f"retention pack {name!r}: default_period must be a string")

    raw_rules = data.get("rules") or []
    if not isinstance(raw_rules, list):
        raise RetentionPackError(f"retention pack {name!r}: rules must be a list")
    rules: list[RetentionRule] = []
    for i, raw in enumerate(raw_rules):
        if not isinstance(raw, dict):
            raise RetentionPackError(f"retention pack {name!r}: rules[{i}] must be a mapping")
        try:
            rules.append(
                RetentionRule(
                    memory_class=str(raw["memory_class"]),
                    data_class=str(raw["data_class"]),
                    jurisdiction=str(raw["jurisdiction"]),
                    action=str(raw["action"]),
                    period=raw.get("period"),
                )
            )
        except KeyError as exc:
            raise RetentionPackError(
                f"retention pack {name!r}: rules[{i}] missing required key {exc}"
            ) from exc

    return RetentionPack(
        name=name,
        default_action=default_action,
        rules=tuple(rules),
        default_period=default_period,
    )


def _load_packaged_pack(name: str) -> dict[str, Any]:
    """Read one packaged pack YAML file via ``importlib.resources`` (never a Path literal)."""
    raw = local.resource("athenaeum.retention_packs", f"{name}.yaml").decode("utf-8")
    loaded = yaml.safe_load(raw) or {}
    if not isinstance(loaded, dict):
        raise RetentionPackError(f"packaged retention pack {name!r} did not parse to a mapping")
    return loaded


def available_retention_packs(config: dict[str, Any] | None) -> dict[str, RetentionPack]:
    """Every retention pack available to this config, keyed by name.

    Precedence: the two packaged packs
    (:data:`PACKAGED_RETENTION_PACK_NAMES`), then
    ``erasure.retention_packs.<name>`` operator entries
    (:func:`athenaeum.storage_settings.resolve_retention_pack_overrides`) — an operator
    entry reusing a packaged name OVERRIDES it wholesale (no field-level
    merge), the same "config wins, wholesale" rule
    :func:`athenaeum.sensitivity.available_classes` already uses for
    sensitivity classes. Raises :class:`RetentionPackError` at build time for
    any malformed pack (built-in or operator-authored) — never a silent
    fallback to "no rule."
    """
    packs: dict[str, RetentionPack] = {}
    for name in PACKAGED_RETENTION_PACK_NAMES:
        packs[name] = _pack_from_dict(name, _load_packaged_pack(name))
    for name, raw in resolve_retention_pack_overrides(config).items():
        packs[name] = _pack_from_dict(name, raw)
    return packs


def resolve_active_retention_pack(config: dict[str, Any] | None) -> RetentionPack:
    """The single active :class:`RetentionPack` for this config.

    Selected by :func:`athenaeum.storage_settings.resolve_retention_pack_selection`
    (default ``"us-default"``). Raises :class:`RetentionPackError` when the
    selected name is not among :func:`available_retention_packs`'s result —
    a typo'd selection must never silently fall back to a different pack's
    rules.
    """
    selected = resolve_retention_pack_selection(config)
    packs = available_retention_packs(config)
    if selected not in packs:
        raise RetentionPackError(
            f"erasure.retention_pack {selected!r} is not a known pack; known packs: {sorted(packs)}"
        )
    return packs[selected]


def classify_retention(
    *,
    memory_class: str,
    data_class: str,
    jurisdiction: str | None,
    pack: RetentionPack,
) -> RetentionRule:
    """The governing retention rule for one write, AC3 enforced ahead of any pack lookup.

    *jurisdiction* is normalized (stripped, lower-cased); ``None``/empty/
    whitespace-only all collapse to :data:`UNKNOWN_JURISDICTION`. When the
    normalized jurisdiction is unknown, this function returns
    :data:`UNKNOWN_JURISDICTION_ACTION` directly — it never calls
    ``pack.lookup`` for that case, so a pack cannot loosen the conservative
    default by defining (or failing to define) a ``jurisdiction: unknown``
    row of its own; neither packaged pack defines one, for the same reason
    (see each pack YAML's header comment).

    A known jurisdiction is routed through ``pack.lookup`` — an exact
    ``(memory_class, data_class, jurisdiction)`` match if the pack has one,
    else the pack's own ``default_action``.
    """
    jurisdiction_norm = (jurisdiction or "").strip().lower() or UNKNOWN_JURISDICTION
    if jurisdiction_norm == UNKNOWN_JURISDICTION:
        return RetentionRule(
            memory_class=memory_class,
            data_class=data_class,
            jurisdiction=UNKNOWN_JURISDICTION,
            action=UNKNOWN_JURISDICTION_ACTION,
        )
    return pack.lookup(
        memory_class=memory_class, data_class=data_class, jurisdiction=jurisdiction_norm
    )


def reconcile_bucket_daily_with_pack(
    *, memory_class: str, data_class: str, pack: RetentionPack
) -> RetentionRule:
    """What ``bucket: daily`` COMPILES TO under *pack*, per `docs/design/provenance-shape.md` §8.8.

    That doc's §8.8 commits to a specific, already-published mapping:
    ``bucket: daily`` is v0 shorthand for a ``delete-after <period>`` rule
    keyed by ``(memory_class, data_class)`` — once a policy pack exists for
    that key, THAT rule becomes authoritative for expiry/deletion, and
    ``bucket:`` stays as write-time sugar rather than a second, competing
    expiry mechanism. This function computes what that authoritative rule
    IS for a given pack (looked up with jurisdiction always
    :data:`UNKNOWN_JURISDICTION`, since ``bucket:`` carries no jurisdiction
    signal of its own — see the note below).

    **Wired into** :mod:`athenaeum.decay_sweep` **by issue athenaeum#1116.** This
    athenaeum#985 PR shipped the mapping COMPUTABLE and TESTED but did not wire
    it — ``decay_sweep.py`` imported nothing from this module then. athenaeum#1116
    is that wiring slice; see :func:`athenaeum.decay_sweep.build_sweep_report`.

    Because ``bucket:``-driven expiry never carried a jurisdiction, this
    reconciliation always evaluates at :data:`UNKNOWN_JURISDICTION`, which
    means it always resolves to :data:`UNKNOWN_JURISDICTION_ACTION`
    (``store-off-corpus``) rather than a ``delete-after`` rule from the pack
    table — a real behavior difference from a plain git-archival sweep, which
    is why athenaeum#1116's wiring gates this function's call on a page's
    frontmatter carrying an explicit ``data_class`` (no shipped write path
    stamps one, so the gate does not fire on any corpus produced by shipped
    code as of that issue) rather than calling it for every ``bucket: daily``
    page unconditionally — the latter would silently stop archiving EVERY
    daily-bucket page (PII or not) the moment any pack is active, which is
    always true by default. A period-bearing pack action
    (``delete-after``/``retain-until``) is deliberately NOT enforced by that
    wiring either — this function's own docstring above already establishes
    that ``period`` is opaque and unparsed; date arithmetic against it is a
    still-later slice's job, not this one's.
    """
    return classify_retention(
        memory_class=memory_class,
        data_class=data_class,
        jurisdiction=None,
        pack=pack,
    )


# ---------------------------------------------------------------------------
# AC4 — taint rule 1: derivation (## Inference blocks)
# ---------------------------------------------------------------------------


def classify_inference_taint(text: str, *, erasure_class_slugs: Collection[str]) -> list[Any]:
    """The ``## Inference`` blocks in *text* whose basis cites erasure-class content.

    A paraphrase in git is the same leak as a quote: any block whose
    ``**Basis**:`` wikilinks name a page in *erasure_class_slugs* is itself
    erasure-class, regardless of what its own prose says. Both sides are
    compared through :func:`athenaeum.models.slugify` so a basis wikilink's
    raw text (``[[Fact A]]``) matches a page slug (``fact-a``) the same way
    the rest of the codebase already normalizes wiki references.

    Returns the tainted subset of :class:`athenaeum.inference_blocks.InferenceBlock`
    (empty when none are tainted, or when *text* has no ``## Inference``
    blocks at all) — callers decide what "erasure-class" means for the page
    as a whole (e.g. "at least one tainted block" vs. "every block").
    """
    from athenaeum.inference_blocks import parse_inference_blocks

    normalized_erasure = {slugify(s) for s in erasure_class_slugs}
    if not normalized_erasure:
        return []
    tainted = []
    for block in parse_inference_blocks(text):
        if any(slugify(basis) in normalized_erasure for basis in block.basis):
            tainted.append(block)
    return tainted


# ---------------------------------------------------------------------------
# AC5 — taint rule 2: re-ingestion (classify by provenance, never re-guess)
# ---------------------------------------------------------------------------

#: The ``SourceRef.type`` a re-ingested off-corpus recall is written with.
#: Deliberately a NEW value inside the free-form ``<type>:<ref>`` scalar
#: namespace (:mod:`athenaeum.provenance`'s ``_SCALAR_RE`` accepts any
#: ``[a-z][a-z0-9_-]*`` type) rather than an addition to the CLOSED
#: ``source_type`` channel vocabulary (``models.SOURCE_TYPES`` —
#: `docs/design/provenance-shape.md` §10.1). That vocabulary carries an explicit
#: cross-file lock discipline (resolver prompt + golden snapshot + the
#: conflict-resolution doc all have to move together for any change to it),
#: which this issue's taint rule has no need to touch — a source `type` is
#: exactly the right-sized, low-blast-radius place for this.
OFF_CORPUS_RECALL_SOURCE_TYPE = "recall-offcorpus"


def off_corpus_recall_source(ref: str) -> str:
    """Build the ``source:`` scalar a re-ingested off-corpus recall should carry.

    A write path that re-ingests content whose basis was an off-corpus
    recall (rather than fresh user input) should attribute it with this
    scalar's shape (``"recall-offcorpus:<ref>"``) so
    :func:`classify_by_provenance` recognizes it on the next round trip —
    "the system knows where it came from; it must not re-guess" (AC5).
    *ref* should be an opaque reference to the recalled record (e.g.
    :func:`opaque_person_slug`'s output, or a pair id) — never the content
    itself, and never a bare name.
    """
    return f"{OFF_CORPUS_RECALL_SOURCE_TYPE}:{ref}"


def classify_by_provenance(source: str | SourceRef | None) -> bool:
    """``True`` iff *source* traces to an off-corpus recall (taint rule 2, AC5).

    Accepts the same shapes :func:`athenaeum.provenance.parse_source` does —
    a raw ``"<type>:<ref>"`` scalar, an already-parsed :class:`SourceRef`, or
    ``None`` (returns ``False``: no provenance recorded is not itself a
    taint signal). This function never inspects the CONTENT the source is
    attached to — that is the entire point of a provenance-keyed taint rule
    over a content-keyed one: a paraphrase of off-corpus content might not
    trip any sensitivity recogniser, but its `source:` still says where it
    came from.
    """
    if source is None:
        return False
    ref = source if isinstance(source, SourceRef) else parse_source(source)
    if ref is None:
        return False
    return ref.type == OFF_CORPUS_RECALL_SOURCE_TYPE


# ---------------------------------------------------------------------------
# AC6 — taint rule 3: push is egress (honest disclosure, carried in the ledger)
# ---------------------------------------------------------------------------

#: The honest guarantee this module (and `docs/design/security-posture.md`) states
#: about erasure's actual reach. Embedded verbatim in every
#: :class:`RedactionLedgerRecord`'s :meth:`~RedactionLedgerRecord.to_dict`
#: output (AC6: "record that disclosure in the redaction ledger's output"),
#: and in `docs/design/security-posture.md`'s "Erasure egress disclosure" section —
#: ONE string, not two independently-drifting copies (the doc section quotes
#: this constant rather than restating it).
EGRESS_DISCLOSURE = (
    "Erasure is a single-store delete of every copy the system controls "
    "(corpus + off-corpus + the HMAC-keyed hash pointers this module writes), "
    "PLUS enumerable-but-unreachable copies in session transcripts and "
    "downstream agent outputs. Recall into a session is an egress event; "
    "the erasure cascade cannot reach a session transcript or a cache built "
    "from one — that is a disclosed gap, not a silent one. See "
    "docs/design/security-posture.md, 'Erasure egress disclosure'."
)


# ---------------------------------------------------------------------------
# AC7 — named remediation path (documented; this builds the ledger entry, not
# the history rewrite itself)
# ---------------------------------------------------------------------------

#: Reason code for a redaction-ledger entry recording that the last-resort
#: in-git history-rewrite remediation (`docs/design/security-posture.md`, "Erasure
#: remediation: misclassified in-git content") was invoked for one piece of
#: misclassified content.
HISTORY_REWRITE_REMEDIATION_REASON = "history-rewrite-remediation"


# ---------------------------------------------------------------------------
# AC8 — the redaction ledger: that-and-why, never what
# ---------------------------------------------------------------------------

#: The ledger's name in the store's ``ledgers`` namespace (``wiki/_redaction_ledger.jsonl``).
#: Releases before athenaeum#3662 could keep it in the cache dir under the same name
#: (``erasure.redaction_ledger: machine``); ``athenaeum storage migrate`` merges that file
#: into the store ledger.
REDACTION_LEDGER_FILENAME = "_redaction_ledger.jsonl"

REDACTION_LEDGER_SCHEMA_VERSION = 1

#: The closed vocabulary a redaction-ledger entry's ``reason_code`` may take.
#: Closed (not free text) for the same reason ``action`` is closed: a
#: free-text reason field is exactly where an operator/agent would be
#: tempted to paste the redacted content "for context" — the failure mode
#: AC8 exists to structurally prevent.
REDACTION_REASON_CODES: frozenset[str] = frozenset(
    {
        "erasure-demand",
        "misclassification-correction",
        "jurisdiction-update",
        HISTORY_REWRITE_REMEDIATION_REASON,
    }
)


class RedactionLedgerError(ValueError):
    """Raised when a :class:`RedactionLedgerRecord` is built with an invalid field."""


@dataclass(frozen=True)
class RedactionLedgerRecord:
    """One redaction-ledger row: THAT something was redacted/erased, and WHY — never WHAT.

    This is a STRUCTURAL guarantee, not a convention a caller could violate
    by passing the wrong string: there is no content/free-text field on this
    dataclass at all. ``subject_ref`` is an opaque reference
    (:func:`opaque_person_slug` / :func:`opaque_pair_id` output — never a
    name); ``content_hash`` is an :func:`erasure_content_hash` output (HMAC-
    keyed, AC1 — never a plain hash, and never the content itself).
    """

    record_id: str
    ts: str
    reason_code: str
    subject_ref: str
    data_class: str
    memory_class: str
    content_hash: str
    action_taken: str

    def __post_init__(self) -> None:
        if self.reason_code not in REDACTION_REASON_CODES:
            raise RedactionLedgerError(
                f"reason_code {self.reason_code!r} must be one of {sorted(REDACTION_REASON_CODES)}"
            )
        if self.action_taken not in RETENTION_ACTIONS:
            raise RedactionLedgerError(
                f"action_taken {self.action_taken!r} must be one of {sorted(RETENTION_ACTIONS)}"
            )

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable shape. Carries :data:`EGRESS_DISCLOSURE` (AC6) in every row."""
        return {
            "v": REDACTION_LEDGER_SCHEMA_VERSION,
            "record_id": self.record_id,
            "ts": self.ts,
            "reason_code": self.reason_code,
            "subject_ref": self.subject_ref,
            "data_class": self.data_class,
            "memory_class": self.memory_class,
            "content_hash": self.content_hash,
            "action_taken": self.action_taken,
            "egress_guarantee": EGRESS_DISCLOSURE,
        }


def _make_record_id(subject_ref: str, ts: str) -> str:
    payload = f"{subject_ref}:{ts}".encode("utf-8")
    return hashlib.sha1(payload).hexdigest()[:12]


def build_redaction_record(
    *,
    reason_code: str,
    subject_ref: str,
    data_class: str,
    memory_class: str,
    content_hash: str,
    action_taken: str,
    ts: str | None = None,
) -> RedactionLedgerRecord:
    """Build one :class:`RedactionLedgerRecord`, stamping ``record_id``/``ts``."""
    stamp = ts or now_iso()
    return RedactionLedgerRecord(
        record_id=_make_record_id(subject_ref, stamp),
        ts=stamp,
        reason_code=reason_code,
        subject_ref=subject_ref,
        data_class=data_class,
        memory_class=memory_class,
        content_hash=content_hash,
        action_taken=action_taken,
    )


def build_history_rewrite_remediation_record(
    *,
    subject_ref: str,
    data_class: str,
    memory_class: str,
    content_hash: str,
    ts: str | None = None,
) -> RedactionLedgerRecord:
    """Build (never execute) the ledger entry for the last-resort history-rewrite remediation.

    AC7: "Documented, not implemented — but documented precisely enough to
    execute." The protocol itself — forced re-clone of every machine, ledger
    re-anchor — is documented in `docs/design/security-posture.md` ("Erasure
    remediation: misclassified in-git content"); this function builds the
    redaction-ledger entry that protocol requires, with ``action_taken``
    fixed to ``"refuse-write"`` — the remediation's outcome is that the
    misclassified content stops being writable in-git going forward, which
    is the strictest action this vocabulary has, matching the "last resort"
    framing.
    """
    return build_redaction_record(
        reason_code=HISTORY_REWRITE_REMEDIATION_REASON,
        subject_ref=subject_ref,
        data_class=data_class,
        memory_class=memory_class,
        content_hash=content_hash,
        action_taken="refuse-write",
        ts=ts,
    )


#: Whether this process has logged that ``erasure.redaction_ledger: machine`` is retired.
_MACHINE_LOCATION_WARNED = False


def _ledger_location(config: dict[str, Any] | None) -> None:
    """Validate ``erasure.redaction_ledger``; warn that ``machine`` now means the store.

    The ledger is always written to the store (athenaeum#3662). A misspelt value still
    raises :class:`athenaeum.config_core.StorageConfigError`, as it did when the value decided
    where erasure history lived. ``machine`` is accepted so an existing configuration keeps
    loading, and is logged as retired, once per process.
    """
    global _MACHINE_LOCATION_WARNED
    if resolve_redaction_ledger_location(config) == "machine" and not _MACHINE_LOCATION_WARNED:
        _MACHINE_LOCATION_WARNED = True
        log.warning(
            "erasure.redaction_ledger: machine is retired (athenaeum#3662): the redaction "
            "ledger is written to the store. Remove the setting; `athenaeum storage "
            "migrate` moves an old cache-dir ledger into the store"
        )


def _require_store(store: StorageFacade | None) -> StorageFacade:
    if store is None:
        raise RedactionLedgerError(
            "the redaction ledger lives in the store but no store was passed: refusing to "
            "fall back to a machine-local cache file, which a restore or a second machine "
            "would not carry. Pass the store"
        )
    return store


def append_redaction_ledger(
    records: Collection[RedactionLedgerRecord],
    *,
    store: StorageFacade | None,
    config: dict[str, Any] | None = None,
) -> None:
    """Append *records* to the durable redaction ledger in *store*.

    The rows are appended through *store*'s ``ledgers`` namespace, so the write is gated
    and audited and the ledger travels with the store. A *store* is required, and none is
    a :class:`RedactionLedgerError`, never a silent write to the cache. Since
    athenaeum#3662 this holds for ``erasure.redaction_ledger: machine`` too, which once
    kept the ledger in the cache dir (see :func:`_ledger_location`). Raises on
    failure, matching :func:`athenaeum.decay_sweep.write_sweep_ledger`'s
    posture rather than the best-effort ``record_merge_provenance``/
    ``record_push`` one: this ledger sits upstream of a redaction/erasure
    decision, and "zero destructive operations without a ledger entry" is
    only enforceable if a write failure propagates to the caller instead of
    being logged and swallowed.
    """
    if not records:
        return
    _ledger_location(config)
    target = _require_store(store)
    lines = "".join(json.dumps(rec.to_dict(), separators=(",", ":")) + "\n" for rec in records)
    target.ledgers.append(REDACTION_LEDGER_FILENAME, lines.encode("utf-8"), whole_lines=True)


def read_redaction_ledger(
    *,
    store: StorageFacade | None,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Read every redaction-ledger record from *store*.

    Tolerates a torn trailing line and a missing ledger (``[]``). No *store* raises
    :class:`RedactionLedgerError`: an empty answer would claim that no erasure happened.
    """
    _ledger_location(config)
    source = _require_store(store)
    if source.ledgers.meta(REDACTION_LEDGER_FILENAME) is None:
        return []
    text = source.ledgers.read(REDACTION_LEDGER_FILENAME).decode("utf-8", errors="replace")
    out: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


# ---------------------------------------------------------------------------
# The erasure mark (sync S16): a commit line that carries a uid and nothing else
# ---------------------------------------------------------------------------

#: The commit trailer key (design note federation-multi-writer-sync section 5.1).
ERASURE_COMMIT_KEY = "Athenaeum-Erasure"

_MARK_UID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
#: Parses only a uid :func:`erasure_commit_line` would itself write, so a
#: hand-written mark naming anything else is never honoured, and integrate can
#: always re-emit the mark it read (Seer review on PR athenaeum#3024).
_MARK_LINE_RE = re.compile(rf"^{ERASURE_COMMIT_KEY}: ({_MARK_UID_RE.pattern})$")


def erasure_commit_line(uid: str) -> str:
    """The one commit line that marks a page's deletion as an erasure: the uid only.

    Integrate does not read the redaction ledger; this line in history is how it
    recognises an erasure. It must never carry a name, a path or a reason.
    """
    if not isinstance(uid, str) or not _MARK_UID_RE.fullmatch(uid):
        raise OpaqueIdentityError(f"an erasure mark carries a bare uid; got {uid!r}")
    return f"{ERASURE_COMMIT_KEY}: {uid}"


def erasure_marks(message: str) -> frozenset[str]:
    """The uids a commit message marks as erased (one ``Athenaeum-Erasure:`` line each)."""
    found = (_MARK_LINE_RE.match(line.rstrip()) for line in message.splitlines())
    return frozenset(m.group(1) for m in found if m)


def erase_pages_and_commit(root: Path, pages: Collection[tuple[Path, str]]) -> str | None:
    """Delete each ``(page path, uid)`` and commit the deletions with the erasure mark.

    One commit, one ``Athenaeum-Erasure: <uid>`` line per page, a fixed subject
    and nothing else: no name, path or reason is in the message. Returns the new
    HEAD SHA, or ``None`` when *root* is not in a git repository (the files are
    still deleted; there is no history to mark).
    """
    if not pages:
        return None
    lines = [erasure_commit_line(uid) for _, uid in pages]  # validate before any delete
    paths = [Path(p) for p, _ in pages]
    from athenaeum.registry import prune_body_email_index

    erased: set[Path] = set()
    try:
        for path in paths:
            erase_file(path)  # no undo copy, and none filed earlier survives (athenaeum#3790)
            erased.add(path)
    finally:  # athenaeum#4241: what is gone leaves the index, whatever stopped the rest
        for wiki in {path.parent for path in paths}:
            # A file can be gone though its erase raised. An unlisted folder says nothing.
            listed = local.page_names(wiki)
            gone = [
                p.name
                for p in paths
                if p.parent == wiki
                and (p in erased or (listed is not None and p.name not in listed))
            ]
            prune_body_email_index(wiki, gone)
    message = "athenaeum: erasure\n\n" + "\n".join(lines) + "\n"
    repo = repository(root)
    return None if repo is None else repo.commit_paths(paths, message)


__all__ = [
    # sync S16
    "ERASURE_COMMIT_KEY",
    "erasure_commit_line",
    "erasure_marks",
    "erase_pages_and_commit",
    # AC1
    "ErasureKeyError",
    "ErasureKeySource",
    "KeychainKeySource",
    "OnePasswordKeySource",
    "KEY_SOURCE_TYPES",
    "LocalFileKeySource",
    "key_source_from_config",
    "purge_configured_erasure_key",
    "resolve_erasure_key_path",
    "load_or_create_erasure_key",
    "purge_erasure_key",
    "erasure_content_hash",
    # AC2
    "OpaqueIdentityError",
    "opaque_person_slug",
    "opaque_pair_id",
    # AC9 (+ AC3's enforcement point)
    "RETENTION_ACTIONS",
    "UNKNOWN_JURISDICTION",
    "UNKNOWN_JURISDICTION_ACTION",
    "ERASURE_CLASS_ACTIONS",
    "PACKAGED_RETENTION_PACK_NAMES",
    "RetentionPackError",
    "RetentionRule",
    "RetentionPack",
    "available_retention_packs",
    "resolve_active_retention_pack",
    "classify_retention",
    "reconcile_bucket_daily_with_pack",
    # AC4
    "classify_inference_taint",
    # AC5
    "OFF_CORPUS_RECALL_SOURCE_TYPE",
    "off_corpus_recall_source",
    "classify_by_provenance",
    # AC6
    "EGRESS_DISCLOSURE",
    # AC7
    "HISTORY_REWRITE_REMEDIATION_REASON",
    "build_history_rewrite_remediation_record",
    # AC8
    "REDACTION_LEDGER_FILENAME",
    "REDACTION_LEDGER_SCHEMA_VERSION",
    "REDACTION_REASON_CODES",
    "RedactionLedgerError",
    "RedactionLedgerRecord",
    "build_redaction_record",
    "refuse_local_key_inside_a_store",
    "append_redaction_ledger",
    "read_redaction_ledger",
]
