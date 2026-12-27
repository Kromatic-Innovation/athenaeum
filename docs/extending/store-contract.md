# The storage interface

> **Status:** published extension point. The names this page uses are on the
> stable `athenaeum.__all__` surface: `Backend`, `Key`, `Meta`, `Page`,
> `Capabilities`, `ANY`, `BackendConformanceTests`, `open_store`, `Ref`, `Caller`,
> `acting_as`, the errors and the corpus-policy queries. The earlier whole-store
> protocol (`Store`, `FilesystemStore`, `StoreKey`, `ObjectMeta`, `Record`,
> `StoreCapabilities`) is **removed from that surface**. The code behind it still
> sits in `athenaeum.storage` for the package's own signatures; it is not an
> extension point and may change in any release. If you wrote a `Store`, port it
> to a `Backend` (see "Porting from the old `Store`" below).

Athenaeum keeps its knowledge in a store. Everything that reads or writes the
store goes through one object, the **facade**, and the facade reaches bytes
through **backends**. This page is the contract for both halves: what a backend
must do, what the facade adds on top, and how a caller identifies itself.

```
caller ──► facade ──► resolve location ──► authorize ──► audit ──► backend
          (open_store)  (route, vault,        (per location)  (sensitive     (files, git,
                         discard rule)                         locations)     memory, yours)
```

Machine-local data (caches, indexes, logs, secrets, scratch space, subprocesses)
is **not** store content. It has its own face, `athenaeum.storage.local`, described
under "The local face".

## Addressing: keys, not paths

A backend holds opaque byte objects addressed by a `Key`: a **namespace** plus a
POSIX-relative **name**. A key is never a filesystem path, and no caller receives
a path for a stored object. The namespaces athenaeum uses are `pages`, `raw`,
`queue`, `ledgers`, `state`, `config` and `quarantine`; a backend may be handed any
two or more.

```python
from athenaeum import Key

Key("pages", "people/ada-lovelace.md")
Key("ledgers", "access/2026-01.jsonl")
```

A key with an empty or absolute name, a `.` or `..` segment, a NUL or a backslash
raises `BackendKeyError`.

**Versions are opaque tokens.** A backend reports a version string for each
object, and callers compare it for equality only. Never parse it, never assume it
is a timestamp. The write calls take it as a precondition (`expect`):

| `put(..., expect=...)` | Meaning |
|---|---|
| `ANY` (the default) | overwrite, whatever is there |
| `None` | create only; `ConflictError` if the object exists |
| a version string | compare-and-swap; `ConflictError` unless the object still has that version |

`delete` takes `ANY` or a version; `delete(expect=None)` is a `TypeError`.
`delete(expect=ANY)` returns `False` for a missing object and `True` otherwise.

**Listing order is the byte order of the UTF-8 name**, across directories: `a-b`,
`a.b`, `a/b`, `ab`. Every backend lists in that order, so a cursor (`after=`)
means the same thing everywhere.

## What a backend implements

Five methods are required. Everything else is optional and declared.

| Method | Contract |
|---|---|
| `read(key, *, max_bytes=None) -> bytes` | the object's bytes (at most `max_bytes` of them); `NotFoundError` when missing |
| `stat(key) -> Meta \| None` | `Meta(key, version, size, modified)`, or `None` when missing |
| `list(namespace, prefix="", *, after=None, limit=1000) -> Page` | one page of `Meta` in byte order; `Page.next` is the last name when more remain, else `None` |
| `put(key, data, *, expect=ANY) -> str` | write the bytes; return the new version |
| `delete(key, *, expect=ANY) -> bool` | remove; return whether something was removed |

A backend also carries a `capabilities` attribute, a `Capabilities` value. A
backend that implements only the five methods declares `Capabilities()`: every
flag `False`.

### What the facade emulates

Callers never call an optional method on a backend directly. They call the helper
of the same name in `athenaeum.storage.backend`, which uses the backend's native
method when the capability is declared and otherwise emulates it over the five
required methods. A backend that declares nothing therefore works everywhere.

| Capability | Native method | Emulation over the five |
|---|---|---|
| `read_many` | `read_many(keys)` | one `read` per key; a missing key is left out |
| `read_stream` | `read_stream(key, chunk_size)` | `read`, then cut into chunks |
| `append` | `append(key, data)` | each append creates one segment object `name/<12 digits>` by create-only `put`, retrying on a clash; `read_appended` joins them |
| `move` | `move(src, dst)` | create `dst` (create-only), then delete `src` by version; a crash leaves the object under both names, never neither |
| `lease` | `acquire_lease`, `renew_lease`, `release_lease` | a lease object written by create-only `put` and compare-and-swap, with an expiry |
| `fenced_writes` | `put_fenced(...)` | check the lease, then write; a stale fence is refused |
| `changes` | `changes(cursor)` | diff of two listings |
| `size` | `size(key)` | `stat(key).size`, which may read the whole object |
| `directories` | `ensure_dir`, `remove_empty_dir` | none: a backend without it has no addressable empty directory |

A plain `append` adds exactly the bytes given. A caller appending complete lines
passes `whole_lines=True`, and the lines then start on a new line when the object
ends part way through one, as a cut-off write leaves it; the bytes already there
are kept. A native backend provides this by setting `appends_whole_lines = True`
and accepting `append(key, data, whole_lines=True)`. One that does not is given
the plain append, so a record that follows a cut-off write is joined to it. An
emulated append creates each segment whole.

Declare a capability only when your native method is faster or stronger than the
emulation. The conformance suite runs every helper against your backend twice,
once with your fast paths and once through `RequiredOnly`, which hides them, so
both routes must give the same observable result.

### A worked minimal backend

This backend holds objects in a dictionary behind a lock and implements only the
five required methods. It imports nothing but names from the package root.
`tests/test_store_contract_doc.py` extracts this block from this page and runs it
through `BackendConformanceTests`, so the example cannot drift from the code.

<!-- worked-backend -->
```python
import threading
from datetime import datetime, timezone

from athenaeum import ANY, Capabilities, ConflictError, Key, Meta, NotFoundError, Page


class ShelfBackend:
    """Objects in a dict: the five required methods and nothing else."""

    def __init__(self) -> None:
        self.capabilities = Capabilities()  # no optional capability is declared
        self._lock = threading.RLock()
        self._objects: dict[tuple[str, str], tuple[bytes, str, datetime]] = {}
        self._counter = 0  # every write gets a fresh version, even of identical bytes

    def _meta(self, key: Key) -> Meta | None:
        found = self._objects.get((key.namespace, key.name))
        if found is None:
            return None
        data, version, modified = found
        return Meta(key=key, version=version, size=len(data), modified=modified)

    def read(self, key: Key, *, max_bytes: int | None = None) -> bytes:
        if max_bytes is not None and (
            isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0
        ):
            raise ValueError(f"max_bytes must be None or a non-negative int, not {max_bytes!r}")
        with self._lock:
            found = self._objects.get((key.namespace, key.name))
            if found is None:
                raise NotFoundError(f"{key} does not exist")
            return found[0] if max_bytes is None else found[0][:max_bytes]

    def stat(self, key: Key) -> Meta | None:
        with self._lock:
            return self._meta(key)

    def list(
        self, namespace: str, prefix: str = "", *, after: str | None = None, limit: int = 1000
    ) -> Page:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit must be a positive integer, not {limit!r}")
        with self._lock:
            names = [n for (ns, n) in self._objects if ns == namespace and n.startswith(prefix)]
            names.sort(key=lambda n: n.encode("utf-8", "surrogateescape"))  # byte order
            if after is not None:
                floor = after.encode("utf-8", "surrogateescape")
                names = [n for n in names if n.encode("utf-8", "surrogateescape") > floor]
            page, more = names[:limit], len(names) > limit
            items = tuple(self._meta(Key(namespace, n)) for n in page)
            return Page(items=items, next=page[-1] if more else None)  # type: ignore[arg-type]

    def put(self, key: Key, data: bytes, *, expect: str | None | object = ANY) -> str:
        if expect is not ANY and expect is not None and not isinstance(expect, str):
            raise TypeError(f"expect must be ANY, None or a version string, not {expect!r}")
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError(f"data must be bytes, not {type(data).__name__}")
        with self._lock:
            current = self._objects.get((key.namespace, key.name))
            if expect is None and current is not None:
                raise ConflictError(f"{key} already exists")
            if isinstance(expect, str) and (current is None or current[1] != expect):
                raise ConflictError(f"{key} is not at version {expect!r}")
            self._counter += 1
            version = f"v{self._counter}"
            self._objects[(key.namespace, key.name)] = (
                bytes(data),
                version,
                datetime.now(timezone.utc),
            )
            return version

    def delete(self, key: Key, *, expect: str | object = ANY) -> bool:
        if expect is not ANY and not isinstance(expect, str):
            raise TypeError(f"delete expect must be ANY or a version string, not {expect!r}")
        with self._lock:
            current = self._objects.get((key.namespace, key.name))
            if isinstance(expect, str) and (current is None or current[1] != expect):
                raise ConflictError(f"{key} is not at version {expect!r}")
            if current is None:
                return False
            del self._objects[(key.namespace, key.name)]
            return True
```

### Proving a backend: the conformance suite

`BackendConformanceTests` is the contract as tests. It imports no pytest (the
checks are plain `assert` statements), so any runner collects it. Subclass it and
supply `make_backend`:

```python
from athenaeum import BackendConformanceTests
from athenaeum.storage.conformance import RequiredOnly


class TestShelfBackend(BackendConformanceTests):
    def make_backend(self):
        return ShelfBackend()


class TestShelfBackendRequiredOnly(BackendConformanceTests):
    def make_backend(self):
        return RequiredOnly(ShelfBackend())
```

The second class runs every helper through its emulation. If your backend takes
only certain names in a namespace, set `vocab` (a `(prefix, suffix)` per
namespace) so the suite builds names the backend accepts; if it addresses
`namespaces` other than `("pages", "raw")`, override that tuple. The suite needs
at least two namespaces.

## Where a backend plugs in

Athenaeum ships three backends: `MemoryBackend` (nothing on disk), `FilesBackend`
(plain files, in today's on-disk layout byte for byte) and the git backend (the
files backend plus history and sync). Configuration chooses among them per
location: `storage.backend: memory` for the whole store, or
`storage.adapters.<name>.backend: files | git | memory` for one location. Files,
git and memory locations mix freely in one store; the facade holds one backend
per location.

What a memory location holds lasts as long as an open store on that root does. A
second store opened on the same root meanwhile sees the same content. It has no
history, so there is no restore point to go back to. When a store that held data has
ended, the next store opened on that root in the same process starts empty and logs
one warning naming the root.

A third-party backend is run against the conformance suite and used through the
`athenaeum.storage.backend` helpers. **Selecting a third-party backend for a
location from configuration is not a published option yet**: the facade builds
only the three backends above.

## The facade

`open_store(config, knowledge_root, ...)` returns a `StorageFacade`:

```python
from athenaeum import Caller, acting_as, open_store

with acting_as(Caller.system("cli")):
    store = open_store({"storage": {"history": "none"}}, "/path/to/knowledge", create=True)
    store.pages.put("people/ada-lovelace.md", b"# Ada Lovelace\n", expect=None)  # create only
    data = store.pages.read("people/ada-lovelace.md")
```

Each namespace has a typed helper with `read`, `stat`, `list`, `put(data,
expect=...)`, `delete`, and (for ledgers) `append`: `store.pages`, `store.raw`,
`store.queue`, `store.ledgers`, `store.state`, `store.config`, `store.quarantine`.
A `Ref(namespace, name, page_type=None, location=None)` names one object when a
call takes a reference instead of a helper.

The facade adds what a bare backend does not have:

- **Routing.** A page type resolves to a location through the storage
  configuration (see [the storage-adapter layer](storage-adapter-contract.md)).
  A pinned `location` never overrides routing, vault routing or a discard rule.
- **Emulation.** The optional capabilities above, through the helpers.
- **Corpus policy.** `corpus_policy_for_class`, `is_embedded`, `is_recallable`,
  `is_merge_eligible`, `is_excluded`, `is_sensitive` and `location_for_class`
  answer, from configuration, whether a class joins the index, recall and merge
  proposals, whether a location is a vault, and where a class lives.
- **`recall`.** Runs a registered engine over the locations the caller may read,
  and drops any hit whose location the caller may not read, even if the engine
  ignored the list it was given.

### Authorization order and the ambient caller

The caller is **ambient**: `with acting_as(caller):` sets it for the work inside
the block, and every facade call reads it. A call with no caller set is refused
with `NoCallerError`. There is no unattributed fallback.

A facade call runs in a fixed order:

1. **resolve** every `(operation, location, key)` the call touches (routing,
   vault routing, discard rules);
2. **authorize** each one with the injected `Authorizer`;
3. **audit**: for a sensitive location, append the decision to the local
   `access_audit` ledger first (a failed audit write fails the call);
4. **only then** call a backend.

A denied call reaches no backend and raises `AccessDenied`. An `Authorizer` is
injected (`open_store(..., authorizer=...)`); the default decides a read of a
vault by who is asking. The entry points set the caller: the command line, each
hook and each served MCP request (as that request's principal).

**Every write needs an open store.** Everything under a store's root is store
content, whatever its name: pages, ledgers, queues, dot-files and internal files
such as `_attribution/_key`. A write, append, move, delete or erasure of store
content goes through an open store, which gates and screens it. A directory view
(`storage.dir_view`) over a path that no open store owns has no configuration, no
authorizer and no classifier, so it refuses to write under a store's root and writes
nothing: the write raises `storage.local.UnboundStoreWrite`, a `LocalRefusal`. A
store's root is a location a store has been opened on in the process, or the nearest
directory holding the store's `athenaeum.yaml`. The path is judged where the kernel
takes it (symlinks and `..` in its order), every directory up to the filesystem root is
checked (a store may be rooted at the home directory), and a path that cannot be
resolved counts as inside. A store writes a minimal `athenaeum.yaml` at its root when it
has none, on its first allowed write (create-only; it sets nothing), so every store
written through carries its marker and a store used only to read writes nothing;
`athenaeum init` replaces that marker with the commented default configuration. The
marker is never written at the home directory, the filesystem root or a directory that
contains the home directory: a store rooted there refuses its first write. Open the store
first (`storage.facade_for`, or a scoped open around the work). A view over a directory
outside every store's root writes plain files.

### Screening

Before a value is written to a raw, queue, quarantine or page object, a
`Classifier` finds the spans a rule acts on. A span whose class has no vault is
replaced in memory by a fixed marker, so the value reaches no backend, journal,
history commit, snapshot or push. A span with a vault is written to the vault
first and stood in for by a pointer. A class no rule places raises
`ScreeningError`; it is never silently discarded and never stored. A raw file an
outside program dropped into `raw/` is *unadopted*: the facade hides it from
listings and keeps it out of commits, snapshots and pushes until it is screened.

### Transactions and the hand-edit guarantee

A backend has no multi-key atomic write, so `store.transaction()` writes several
objects crash-safely over compare-and-swap. Each step is a `put` or `delete`
with the version it expects. The transaction writes a journal first, then applies
the steps in a fixed order (vault versions, then pages, then page deletions), so
a page never points at a version that does not exist.

A transaction holds only for the length of its commit. If a holder loses its
lease midway (`LeaseLostError`), the outcome is **unknown, not rolled back**:
re-read before deciding. A replay applies a step by compare-and-swap, counts it as
done when the object already holds the bytes the step writes, and **skips it when
the object changed since the journal was written**.

That is the hand-edit guarantee. Pages, queue files and config are files an
operator may edit by hand, and the files backend keeps today's layout and keeps no
index of its own. So an edit made between a read and a write changes the version
and the write is refused; an edit made between a journal and its replay is kept,
never overwritten.

### History and sync

History and sync are optional capabilities of a location, reached only through
the facade: `store.history(location)` and `store.sync(location)`. Each call passes
the authorizer first.

- `history`: `snapshot`, `commit`, `head`, `restore`, `read_at`, `list_at`,
  `changed`, `content_id`, `uncommitted` and the rest.
- `sync`: `remote`, `fetch`, `pull`, `integrate`, `push`.

History is declared by configuration (`storage.history: git | none`, with a
per-location override), not probed. A location declared `none` has no repository
by choice, and a pipeline run proceeds on it without a `git` process. Its only restore
point is the shared undo area: a removal or replacement copies the content there first,
recoverable within the undo window (`librarian.undo_window_days`), and through the storage
medium after it. No code outside the storage package may probe for a `.git`
directory; ask the facade for the capability. A call to a capability a location
does not have raises `CapabilityError`; a missing `git` raises `HistoryUnavailable`.

## The local face

Machine-local files are reached by registered **kind**, never by path, through
`athenaeum.storage.local`: `state`, `ledger`, `log`, `secret`, `sqlite`, `temp`,
`export`, `resource` and `run` (the one way to start a subprocess; it refuses
`shell=True`). A kind is registered for the accessors it may be used through, and
a private kind's files are `0600` and its directories `0700`. A kind's location
may not fall inside a store location.

**The handoff.** The single place a path reaches code is
`handoff(kind).call(target, ...)`: it replaces the `HANDOFF_PATH` sentinel in the
arguments with the kind's directory, for an imported third-party callable that
insists on a path (a vector client, for instance).

## Errors

| Error | Raised when |
|---|---|
| `BackendKeyError` | a key, namespace or name the backend cannot address |
| `NotFoundError` | `read` or `move` of a missing key (also an `OSError` and a `KeyError`) |
| `ConflictError` | a `put` or `delete` precondition did not hold |
| `LeaseHeldError`, `LeaseLostError` | a lease is held by someone else; the caller no longer holds it |
| `InvalidCursorError` | a `changes` cursor the backend did not issue |
| `AccessDenied` | the authorizer refused an operation |
| `NoCallerError` | a facade call with no ambient caller |
| `ScreeningError` | a value no rule places |
| `CapabilityError`, `HistoryUnavailable` | the location lacks a capability; git is missing |

All backend errors derive from `BackendError`.

## Porting from the old `Store`

| Old | Now |
|---|---|
| `StoreKey(surface, key)` | `Key(namespace, name)`; the location is the facade's concern |
| `Store.iter_meta`, `iter_records` | `list` (paged, byte order) and one `read` per object |
| `delete(expect=None)` deleted unconditionally | `delete(expect=ANY)` is unconditional; `delete(expect=None)` is a `TypeError`; `put(expect=None)` is create-only, as before |
| `StoreConflictError`, `StoreKeyError` | `ConflictError`, `BackendKeyError` |
| `snapshot`, `bootstrap` | `store.history(location).snapshot(...)`; none (a backend needs no bootstrap) |
| `lease(name, ttl)` | the `lease` capability, or the emulation over the five methods |
| `local_path_for` | removed: no caller is handed a path; use a kind in `athenaeum.storage.local` |
| `athenaeum.store_conformance.StoreConformanceTests` | `athenaeum.BackendConformanceTests` |

Full design history of the whole-store seam, including the decisions that led here:
[`whole-store-adapter-design.md`](whole-store-adapter-design.md). The routing seam
above the store, which maps an entity class to a location and a corpus policy:
[`storage-adapter-contract.md`](storage-adapter-contract.md).
