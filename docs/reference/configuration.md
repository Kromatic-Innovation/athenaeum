# Configuration Reference

This page is GENERATED from `src/athenaeum/config.py` and the settings modules by `scripts/gen_config_reference.py` — do not hand-edit it. CI (`tests/test_generated_docs_parity.py`) regenerates it and fails the build on any diff. To change an entry, change the resolver's own docstring (or its default/precedence, if that's what actually changed) and regenerate:

```
python scripts/gen_config_reference.py
```

Every `resolve_*` function in `athenaeum.config` and the settings modules beside it appears below, grouped by the top-level `athenaeum.yaml` section it reads (or under **Other** when it reads no yaml key of its own). `athenaeum.yaml` lives at the knowledge root (`<knowledge_root>/athenaeum.yaml`, default `~/knowledge/athenaeum.yaml`). An em dash (—) means that layer does not exist for a given knob.

Defaults were captured by actually invoking each resolver with no config and no `ATHENAEUM_*` environment variables set, except for a small, explicit set of resolvers whose signature takes a required non-config argument (a model knob, a decay bucket, a recall backend) or whose return value is a filesystem path relative to a knowledge root — those are hand-annotated because invoking them generically would either be meaningless (no single "the" default) or bake this generator's own machine into a committed file.

## Models

All model values are free-form model-id strings passed to the Anthropic SDK. One row per model-choosing knob passed to `spend_settings.resolve_model` — see `resolve_model` above for the shared resolution mechanism. Each Default value below is read live from the knob's own module, never a hand-typed copy.

| Knob | Env var | YAML key | Default | Used by |
|---|---|---|---|---|
| Classifier | `ATHENAEUM_CLASSIFY_MODEL` | `models.classify` | `claude-haiku-4-5-20251001` | Tier-2 classifier and the C4 contradiction detector — one knob by design. |
| Writer | `ATHENAEUM_WRITE_MODEL` | `models.write` | `claude-sonnet-5` | Tier-3 wiki writer. |
| Topic extractor | `ATHENAEUM_TOPIC_MODEL` | `models.topic` | `claude-haiku-4-5-20251001` | `athenaeum query-topics` recall query rewriting. |
| Resolver | `ATHENAEUM_RESOLVE_MODEL` | `models.resolve` | `claude-opus-5` | Contradiction resolver (proposes a winner once the detector flags a conflict). |
| Reasoning tier 1 | `ATHENAEUM_REASONING_T1_MODEL` | `models.reasoning_t1` | `claude-haiku-4-5-20251001` | First-pass model for the reasoning-tier chain. |
| Reasoning tier 2 | `ATHENAEUM_REASONING_T2_MODEL` | `models.reasoning_t2` | `claude-opus-4-8` | Escalation model for the reasoning-tier chain. |
| Rule proposals | `ATHENAEUM_RULE_PROPOSALS_MODEL` | `models.rule_proposals` | `claude-opus-4-8` | Rule-proposal drafting call. |
| Triage page reader | `ATHENAEUM_TRIAGE_MODEL` | `models.triage` | `claude-sonnet-5` | `athenaeum triage run` with `triage.researcher: page-reader`. |
| Privacy decisions | `ATHENAEUM_PRIVACY_MODEL` | `models.privacy` | `claude-haiku-4-5-20251001` | Whether a value a privacy rule flagged on a compiled page is private. Does not follow `models.classify`. |

## `access`

### `resolve_access_declared`

- **YAML path:** `access`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** `athenaeum.yaml` > code default

Whether the configuration declares an access policy.

Reads ``access``: present (with any value) or absent.

### `resolve_contact_details`

- **YAML path:** `access.contact_details`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

The deployment's ``access.contact_details`` choice.

Returns ``("protect", <location>)`` when the access block routes
contact-class values to a vault location, ``("readable", None)`` when it
switches routing off for them (new values stay where they are written),
and ``None`` when no choice is written (no ``access:`` block, or one without
the key). The full block is validated by
`athenaeum.access.load_policy`; this resolver reads only the one key,
so the storage seam can honour it without importing the access package.

Raises `SensitivityRoutingConfigError` for a value that is neither
``readable`` nor a mapping with exactly one key, ``protect``, naming a
location: an unreadable choice must never fall through to "not protected".

### `resolve_access_drops`

- **YAML path:** `access.drops`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `(False, None)`
- **Precedence:** `athenaeum.yaml` > code default

Who the dropped files under ``raw/`` belong to, as ``access.drops`` says it.

``(whether there is an access block, the value)``. With no block there is one
owner and nothing to ask. The value is ``owner``, or a mapping of intake folder
(or ``default``) to ``owner``, ``person:<id>`` or ``service:<id>``; ``None`` when
the block does not say, and then, with more than one principal, a dropped file is
held. Returned as written: the access policy validates it.

### `resolve_principals_path`

- **YAML path:** `access.principals`
- **Environment variable:** `ATHENAEUM_PRINCIPALS`
- **CLI flag:** —
- **Default:** `<knowledge_root>/principals.yaml`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the principals registry path.

``principals.yaml`` names the people, services and installations an install
knows (`athenaeum.access.principals`). It labels and links; it never
confers a right. Precedence, highest first:

- ``ATHENAEUM_PRINCIPALS`` env -- explicit path.
- ``access.principals`` yaml -- relative values resolve against
 ``knowledge_dir``; absolute values pass through.
- the legacy writer-registry location (``ATHENAEUM_WRITER_REGISTRY`` env, or
 ``librarian.writer_registry_path`` yaml), when set: the old key is read as a
 fallback, and the loader upgrades a version-1 file in memory.
- default: ``<knowledge_dir>/principals.yaml``, or the legacy
 ``<knowledge_dir>/writer-registry.yaml`` when only that file exists.

Does not check the explicit forms for existence: a missing file is an empty
registry. No seed in ``_DEFAULTS``.

## `access_ledgers`

### `resolve_access_at_limit`

- **YAML path:** `access_ledgers.at_limit`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'archive'`
- **Precedence:** `athenaeum.yaml` > code default

What happens to the oldest segment of an access ledger at a bound.

Reads ``access_ledgers.at_limit``: ``archive`` (compress and move it to the
archive) or ``drop`` (delete it). Any other value means ``archive``.

### `resolve_access_max_age_days`

- **YAML path:** `access_ledgers.max_age_days`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `90.0`
- **Precedence:** `athenaeum.yaml` > code default

The age past which a segment of an access ledger leaves it.

Reads ``access_ledgers.max_age_days``. ``0`` switches the age bound off; a
value that is not a number, or is under one day, keeps the default.

### `resolve_access_max_bytes`

- **YAML path:** `access_ledgers.max_bytes`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `268435456`
- **Precedence:** `athenaeum.yaml` > code default

The most live bytes each access ledger keeps before its oldest segment leaves.

Reads ``access_ledgers.max_bytes``. ``0`` switches the size bound off; a value
that is not a number, or is under 1048576 (1 MiB), keeps the default.

### `resolve_access_own_reads`

- **YAML path:** `access_ledgers.own_reads`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'counts'`
- **Precedence:** `athenaeum.yaml` > code default

How the engine's own granted reads are recorded in the access ledgers.

Reads ``access_ledgers.own_reads``: ``counts`` (summary rows with a count per
location and operation, written at intervals and at the end of a run) or
``rows`` (a row where a count would be: one for each scan and one for each
record returned, not one for each record looked at). Under an ``access:`` block
only the local owner's
own reads are counted, and a store that sets ``audit_reads: true`` keeps its
rows (`athenaeum.access.authorization.AccessAuthorizer.summarises_own_read`).
Any other value means ``counts``.

## `audit`

### `resolve_audit_date_fill`

- **YAML path:** `audit.date_fill`
- **Environment variable:** `ATHENAEUM_AUDIT_DATE_FILL`
- **CLI flag:** —
- **Default:** `'constrained'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the audit date-fill mode (Decision 1).

Precedence: ``ATHENAEUM_AUDIT_DATE_FILL`` env > ``audit.date_fill`` yaml
> ``"constrained"``. Only ``"constrained"`` and ``"off"`` are valid
values (case-insensitive); anything else -- malformed env override,
unrecognised yaml value, missing config -- falls back to
`DEFAULT_AUDIT_DATE_FILL`, the safer default that still routes
every fill through `athenaeum.audit._excluded_date_values`
rather than silently accepting every model-proposed date.

### `resolve_audit_nightly_max_pages`

- **YAML path:** `audit.nightly_max_pages`
- **Environment variable:** `ATHENAEUM_AUDIT_NIGHTLY_MAX_PAGES`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the nightly re-audit drain's per-run page cap.

Strictly opt-in, like the subscription token ceilings this module resolves
(`_resolve_optional_positive_number`; the API dollar limits are the
exception, they ship defaults): unset means ``None``, and
`athenaeum.audit_queue.run_nightly_drain` treats ``None`` as "the
phase does not run at all" — the librarian's nightly re-audit phase
(``athenaeum.librarian._run_audit_nightly_drain_phase``) is OFF by
default and only wires in once an operator sets this key. Precedence:
``ATHENAEUM_AUDIT_NIGHTLY_MAX_PAGES`` env > ``audit.nightly_max_pages``
yaml > ``None`` (disabled).

### `resolve_audit_nightly_spend_share`

- **YAML path:** `audit.nightly_spend_share`
- **Environment variable:** `ATHENAEUM_AUDIT_NIGHTLY_SPEND_SHARE`
- **CLI flag:** —
- **Default:** `0.5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the nightly drain's share of the daily spend ceiling.

The fraction of `resolve_spend_max_usd_per_day` the nightly
re-audit drain may spend before it stops
submitting further pages this run and records the remainder of its
page window as skipped for budget — see
`athenaeum.audit_queue.run_nightly_drain`. This knob NEVER changes
the underlying daily USD ceiling itself, via yaml or otherwise (out of
scope for); it only narrows how much of that
ceiling the nightly drain, specifically, may claim on top of whatever
else has already spent today. The daily ceiling now ships a default
(20 US dollars while the spend ledger is on), so this share applies on a
default install too. Only when the daily limit is switched off (``null`` /
``none``, or the ledger is off so the default is skipped) does this knob
do nothing — the drain is then bounded only by
`resolve_audit_nightly_max_pages`. NOT opt-in itself — always
resolves to a usable fraction (`DEFAULT_AUDIT_NIGHTLY_SPEND_SHARE`
when unset). Precedence: ``ATHENAEUM_AUDIT_NIGHTLY_SPEND_SHARE`` env >
``audit.nightly_spend_share`` yaml > ``0.5``. A ``bool`` / non-numeric /
value outside ``(0, 1]`` (env or yaml) falls through to the default.

### `resolve_audit_stale_after_days`

- **YAML path:** `audit.stale_after_days`
- **Environment variable:** `ATHENAEUM_AUDIT_STALE_AFTER_DAYS`
- **CLI flag:** —
- **Default:** `90`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the stale-page age threshold, in days.

A page whose ``last_audited`` is missing, or older than this many days,
is stale (see `athenaeum.audit_queue`). NOT opt-in — always
resolves to a usable value (`DEFAULT_AUDIT_STALE_AFTER_DAYS` when
unset), mirroring `resolve_spend_warning_threshold_pct`'s "always
resolves" shape rather than the ceilings' "unset means off" shape,
because the stale-page REPORT itself is always on (only the nightly
drain phase is opt-in — see `resolve_audit_nightly_max_pages`).
Precedence: ``ATHENAEUM_AUDIT_STALE_AFTER_DAYS`` env > ``audit.stale_after_days``
yaml > ``90``. A ``bool`` / non-int / ``<= 0`` value (env or yaml) falls
through to the default — a zero/negative age would mark every page
stale unconditionally.

### `resolve_audit_transitory_horizon_days`

- **YAML path:** `audit.transitory_horizon_days`
- **Environment variable:** `ATHENAEUM_AUDIT_TRANSITORY_HORIZON_DAYS`
- **CLI flag:** —
- **Default:** `90`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the transitory-class default decay horizon, in days.

Precedence: ``ATHENAEUM_AUDIT_TRANSITORY_HORIZON_DAYS`` env >
``audit.transitory_horizon_days`` yaml > `DEFAULT_AUDIT_TRANSITORY_HORIZON_DAYS`
— mirrors `resolve_audit_date_fill`'s precedence shape, placed
alongside it per this issue's own plan. A non-positive, non-numeric, or
``bool`` override (env or yaml) falls back to the default rather than
producing a zero-or-negative (or immediately-expired) window.

## `auto_recall`

### `resolve_auto_recall`

- **YAML path:** `auto_recall`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the top-level ``auto_recall`` switch -- per-turn recall on or off.

The session-start hook caches this value as
``AUTO_RECALL`` in its cached settings file, which the per-turn hook reads (the hook-shell
``AUTO_RECALL`` variable overrides it for one session; see the environment
reference). Accepts a yaml boolean or any of the on/off spellings
(``1``/``true``/``yes``/``on``, ``0``/``false``/``no``/``off``, any case).
An empty value reads as off and an unset or unrecognised one as on, which is
how the per-turn hook reads the cached value.

Precedence: yaml ``auto_recall`` > code default (on).

## `decay`

### `resolve_decay_horizon_days`

- **YAML path:** `decay.daily_horizon_days` / `decay.weekly_horizon_days` (one leaf per bucket; see docstring)
- **Environment variable:** per-bucket (`ATHENAEUM_DECAY_DAILY_HORIZON_DAYS` / `ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS`)
- **CLI flag:** —
- **Default:** `1` day for `daily`, `7` days for `weekly`, `0` (no horizon, so no derived `valid_until`) for `durable` and for an unset/unknown bucket
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the decay horizon, in days, for a memory *bucket*.

Precedence per bucket, mirroring
`resolve_audit_transitory_horizon_days` exactly — env > yaml >
code default:

- ``daily`` => ``ATHENAEUM_DECAY_DAILY_HORIZON_DAYS`` env >
 ``decay.daily_horizon_days`` yaml > `DEFAULT_DECAY_DAILY_HORIZON_DAYS`
- ``weekly`` => ``ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS`` env >
 ``decay.weekly_horizon_days`` yaml > `DEFAULT_DECAY_WEEKLY_HORIZON_DAYS`

Every OTHER value — ``durable``, the unset ``""``, or anything outside
`athenaeum.models.MEMORY_BUCKETS` — resolves to ``0``, which callers
read as "this bucket has NO horizon; derive no ``valid_until`` at all".
``durable`` is the load-bearing case: a durable page must never acquire a
derived expiry, so there is deliberately no ``decay.durable_horizon_days``
knob for an operator to set one with.

A non-positive, non-numeric, or ``bool`` override (env or yaml) falls back
to the default rather than producing a zero-or-negative (i.e.
immediately-expired) window — same posture as
`resolve_audit_transitory_horizon_days`, and the reason this
resolver can never turn a live page into an already-expired one by
accident.

``bucket``-first signature: the bucket is the knob SELECTOR (which of the
two horizon families to resolve), not a value read out of *config*.

## `decisions`

### `resolve_decisions_digest_batch_size`

- **YAML path:** `decisions.digest_batch_size`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `4`
- **Precedence:** `athenaeum.yaml` > code default

Resolve how many items the digest's ``actionable_now`` offers at once.

Read from ``decisions.digest_batch_size``. The default of ``4`` matches
the most options a single host question prompt can carry. Boolean,
non-integer and ``<= 0`` values fall through to the default.

### `resolve_decisions_notify`

- **YAML path:** `decisions.notify`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** per-user `notify.yaml` > code default (never read from `athenaeum.yaml`)

Resolve ``decisions.notify`` -- the decision-queue push notifier block.

Read from the per-user ``notify.yaml`` in the user's config directory, never
from the corpus ``athenaeum.yaml``: a command named in a shared corpus would
run on every clone, so a ``decisions.notify`` block found in the corpus
config is refused with a warning. The block holds ``trigger``, ``payload``,
``daily_at``, ``quiet_hours``, ``min_interval_minutes`` and ``channels``;
pass the loaded ``notify.yaml`` mapping. Returns the block, or an empty
mapping when it is absent or not a mapping (push stays off).

Precedence: per-user ``notify.yaml`` ``decisions.notify`` > code default (empty).

### `resolve_decisions_surface_caps`

- **YAML path:** `decisions.surface_caps`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{'audit': 3}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the digest's per-type daily surfacing caps.

Read from ``decisions.surface_caps``, a mapping of decision item type to
the number of items of that type the digest will OFFER per day. A cap
limits what is offered, never what may be answered. Entries override the
built-in default (``audit: 3``); a type with no entry is uncapped, and
``0`` offers none of that type. Non-integer, negative and boolean values
are ignored (the built-in default for that type applies, if any).

## `dedupe`

### `resolve_google_contact_keys`

- **YAML path:** `dedupe.google_contact_keys`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `[]`
- **Precedence:** `athenaeum.yaml` > code default

Resolve extra Google-contact dedup join-key field-names.

``dedupe persons`` always compares the generic ``google_contact``
frontmatter field, and the merge keeps it. Some operators carry the same Google contact id
under additional namespace-specific field names (e.g. a separate field per
Google Workspace account). Those EXTRA field names are operator-specific
and must never be hardcoded in shipped source -- they come entirely from
``athenaeum.yaml``:
```
dedupe:
  google_contact_keys:
    - google_contact_<namespace>
```

``dedupe persons --find`` compares each listed field with the same field on
other pages, never one account's field with another's or with the generic
one, and names the ``google_contact_*`` fields it saw that are not listed.
``--apply`` keeps the listed fields on the merged page.

Returns the configured list of extra field names (the base
``google_contact`` key is implicit and not included here). Returns an
empty list when unset -- a fresh install dedups on the generic
``google_contact`` key only, with no personal namespace literal in source.
No seed in ``_DEFAULTS``.

### `resolve_strong_identifier_keys`

- **YAML path:** `dedupe.strong_identifier_keys`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** the shipped Apollo fields -- `apollo_id`, `apollo_headline`, `apollo_location`, `apollo_employment_history`, `current_title`, `current_company` (see `athenaeum.dedupe._DEFAULT_STRONG_IDENTIFIER_KEYS`); an explicit empty list (`[]`) disables vendor strong-identifier matching and merge-time coalescing entirely
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``dedupe.strong_identifier_keys`` -- person-dedupe's
strong-identifier + coalesced-namespace field names.

Person dedupe's HIGH-confidence vendor-enrichment signal hard-coded
which frontmatter fields it treated as a strong identifier and which
namespace fields it coalesced on merge. Which enrichment vendor a
deployment uses is deployment policy, not engine behaviour, so those
field names are supplied entirely through ``athenaeum.yaml``:
```
dedupe:
  strong_identifier_keys:
    - apollo_id
    - apollo_headline
    - apollo_location
    - apollo_employment_history
    - current_title
    - current_company
```

This is a deliberate, PERMANENT configurable default, not a temporary
flag: the current Apollo fields above are the shipped default and
documented example -- an unconfigured install reproduces today's
behaviour exactly (see
`athenaeum.dedupe._DEFAULT_STRONG_IDENTIFIER_KEYS`, the one place
that default list lives; this module does not import it, so it stays
out of ``athenaeum.config``'s own import surface). The FIRST entry is
the field `athenaeum.dedupe.find_duplicate_persons` matches two
pages on; every entry (including the first) is coalesced onto the
canonical page in `athenaeum.dedupe.merge_duplicate_persons`.

Returns ``None`` when unset (key absent, ``dedupe`` missing or not a
mapping, or the value is not a list) so the caller applies its OWN
default -- unlike `resolve_google_contact_keys`'s always-empty
default, this knob's shipped default is non-empty, so "unset" and
"explicitly emptied" must stay distinguishable here. An explicit empty
list (``strong_identifier_keys: []``) resolves to ``[]``, which the
caller takes literally: vendor strong-identifier matching and
namespace coalescing are both disabled, with no error.

## `dimensions`

### `resolve_dimensions`

- **YAML path:** `dimensions`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `DimensionRegistry(dimensions=(Dimension(name='recorded-time', kind='interval', null_means='unknown', values=None, separates=False, applies_to={}, state='enforced', origin='builtin', since=None, coverage_threshold=1.0), Dimension(name='observed-time', kind='interval', null_means='unknown', values=None, separates=False, applies_to={}, state='enforced', origin='builtin', since=None, coverage_threshold=1.0), Dimension(name='valid-time', kind='interval', null_means='universal', values=None, separates=True, applies_to={}, state='enforced', origin='builtin', since=None, coverage_threshold=1.0), Dimension(name='scope', kind='hierarchy', null_means='universal', values=None, separates=True, applies_to={}, state='enforced', origin='builtin', since=None, coverage_threshold=1.0), Dimension(name='subject', kind='identity', null_means='unknown', values=None, separates=True, applies_to={}, state='enforced', origin='builtin', since=None, coverage_threshold=1.0), Dimension(name='memory-class', kind='enum', null_means='unknown', values=('axiom', 'decision', 'entity', 'fact', 'guideline', 'procedure', 'reference'), separates=True, applies_to={}, state='backfill', origin='builtin', since=None, coverage_threshold=1.0)))`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the ``dimensions:`` config block into a validated registry.

Returns a `athenaeum.dimensions.DimensionRegistry` — always
non-empty: the six kernel dimensions (recorded-time, observed-time,
valid-time, scope, subject, memory-class) are builtin and present
regardless of config. ``dimensions:`` in ``athenaeum.yaml`` is a list of
ADDITIONAL, deployment-declared dimensions (``engagement``, ``repo``,
``maturity``,...) layered on top; a fresh install with no ``dimensions:``
key gets the kernel-only registry, and ``athenaeum run`` behaves
unchanged either way (nothing in the librarian pipeline consults a
deployment dimension's ``applies_to`` unless one is declared).

No env var: ``dimensions:`` is a structural block (a list of typed
entries), not a scalar knob — there is no single value an env override
could sensibly replace. Raises
`athenaeum.dimensions.DimensionRegistryError` on a malformed
entry (unknown ``kind``/``null_means``/``state``, non-kebab-case name,
duplicate name, an ``enum`` kind missing ``values``, or a name colliding
with a kernel dimension) — a mis-declared dimension is a real config
error, not something to silently drop, matching ``resolve_screening``'s
fail-loud posture for a structural (not scalar) knob.

## `entity_resolution`

### `resolve_name_similarity_threshold`

- **YAML path:** `entity_resolution.name_similarity_threshold`
- **Environment variable:** `ATHENAEUM_NAME_SIMILARITY_THRESHOLD`
- **CLI flag:** —
- **Default:** `0.9`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the embedding cosine-similarity threshold for entity NAME
resolution.

Gates `athenaeum.entity_resolution.resolve_same_subject`'s
candidate-generation stage: a normalized-name embedding must score at or
above this threshold to even reach the tier-2 confirmation step. Below
it, the candidate is never surfaced and the create path proceeds as
today (`NoMatch`).

Deliberately its OWN key — AC6 is explicit that no
code path may reuse `athenaeum.fingerprint._DEFAULT_RESOLVED_SIMILARITY_THRESHOLD`'s
0.83, which was tuned for claim-pair resolution
(matching two DESCRIPTIONS of a fact), not short entity names. A wrong
merge here welds two real people/companies/projects together and is
hard to detect, so this ships HIGHER than the claim-pair value: 0.90.
Two independent normalized-name variants of the same subject (e.g.
"Bryan Went" vs. "Bryan Went 🦁", which normalize identically
via `athenaeum.entity_resolution.normalize_name`) score at or near
1.0, comfortably above 0.90; two DIFFERENT people who merely share a
surname or a common given name sit well below it. No seed in
``_DEFAULTS`` so the code default stays reachable. Env
``ATHENAEUM_NAME_SIMILARITY_THRESHOLD`` > yaml
``entity_resolution.name_similarity_threshold`` > this default. A
malformed env value logs a WARNING (via `env_number`) and falls
back to yaml/default; a ``bool``/non-numeric yaml value falls back to
the default.

## `erasure`

### `resolve_erasure_key_source`

- **YAML path:** `erasure.key_source`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `ErasureKeySourceSpec(type='local-file', path=None)`
- **Precedence:** `athenaeum.yaml` > code default

Resolve and validate ``erasure.key_source``.

``type`` defaults to ``local-file``; for it an optional ``path`` names the key file
(absolute after ``~`` expansion). ``keychain`` keeps the key in the macOS login
keychain under a fixed service and account and takes no other key. ``1password`` keeps
it in the 1Password item that ``ref`` names (``op://<vault>/<item>/<field>``, required,
read through the ``op`` command line; see `erasure_key_source_ref`). Refused with
`StorageConfigError`:

* a block that is not a mapping, or carries a key this type does not take;
* a ``type`` with no implementation (any name other than ``local-file``, ``keychain``
 and ``1password``). There is no fallback to the local file: an operator who asked for
 a keychain key must never silently get a file;
* a ``1password`` block without a well-formed ``ref``;

The co-location refusal (a ``local-file`` key inside a store location while the
redaction ledger is in the store) needs the store roots, so it lives in
``athenaeum.erasure.key_source_from_config``, which every key consumer goes through.

Not seeded in ``_DEFAULTS``.

### `resolve_redaction_ledger_location`

- **YAML path:** `erasure.redaction_ledger`
- **Environment variable:** `ATHENAEUM_REDACTION_LEDGER`
- **CLI flag:** —
- **Default:** `'store'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``erasure.redaction_ledger``: ``store`` or ``machine``.

Both write the store since; ``machine`` is retired and only validated.

Precedence: env ``ATHENAEUM_REDACTION_LEDGER`` > yaml ``erasure.redaction_ledger`` >
default ``"store"``; an empty or whitespace-only value at either tier counts as unset
(the `resolve_retention_pack_selection` convention). Any other value raises
`StorageConfigError`: a misspelt location must never fall back to a default,
because ``machine`` for ``store`` (or the reverse) decides whether erasure history
survives a restore. Not seeded in ``_DEFAULTS``.

### `resolve_retention_pack_selection`

- **YAML path:** `erasure.retention_pack`
- **Environment variable:** `ATHENAEUM_RETENTION_PACK`
- **CLI flag:** —
- **Default:** `'us-default'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve which retention pack is ACTIVE (AC9).

Precedence: env ``ATHENAEUM_RETENTION_PACK`` > yaml ``erasure.retention_pack``
> default ``"us-default"``. This is the SELECTION axis only — it names
which pack (of `athenaeum.erasure.available_retention_packs`'s
result) governs; the pack's own rule table is a separate axis
(`resolve_retention_pack_overrides`), mirroring how
`resolve_sensitivity_routing` keeps "is a class routed" separate
from `resolve_sensitivity_classes`' "what does the class contain."
An empty/whitespace-only override at either tier is treated as unset.

### `resolve_retention_pack_overrides`

- **YAML path:** `erasure.retention_packs`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``erasure.retention_packs.<name>`` operator-authored pack overrides/additions.

Returns the RAW (still-unvalidated) per-pack mapping dicts keyed by pack
name — `athenaeum.erasure.available_retention_packs` validates each
and builds the `athenaeum.erasure.RetentionPack` objects, exactly
mirroring `resolve_sensitivity_classes`'s split with
`athenaeum.sensitivity.available_classes`. Returns an EMPTY dict
when unset — the two packaged packs (``us-default``, ``eu-gdpr``) are
still resolved regardless, from ``src/athenaeum/retention_packs/*.yaml``,
not from this function — so this resolver is NOT seeded in
``_DEFAULTS`` ('s rule: seeding here would make the
packaged-file default unreachable). Non-string keys and non-mapping
values are dropped defensively; a malformed entry surfaces loudly later,
at pack-build time, with the pack name in the message.

## `librarian`

### `resolve_attribution_accuracy_floor`

- **YAML path:** `librarian.attribution.accuracy_floor`
- **Environment variable:** `ATHENAEUM_ATTRIBUTION_ACCURACY_FLOOR`
- **CLI flag:** —
- **Default:** `0.95`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the contact-attribution calibration's accuracy floor.

Read from ``librarian.attribution.accuracy_floor``. DEFAULT 0.95 (design
§12.3). Env ``ATHENAEUM_ATTRIBUTION_ACCURACY_FLOOR`` > yaml
``librarian.attribution.accuracy_floor`` > this default. A parsed env
value is authoritative over yaml (mirroring
`resolve_min_merge_confidence`'s M1 precedent); a malformed env
value logs a WARNING (via `env_number`) and falls back to yaml. A
``bool``/non-numeric/out-of-``[0, 1]`` yaml value falls through to the
default — an accuracy floor outside ``[0, 1]`` is never a usable bar.

### `resolve_attribution_context_labels`

- **YAML path:** `librarian.attribution.context_labels`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `frozenset()`
- **Precedence:** `athenaeum.yaml` > code default

Operator-extended C3 attribution-label phrases.

Read from ``librarian.attribution.context_labels``. Layered onto
`athenaeum.pii_attribution.BUILTIN_CONTEXT_LABELS` by
`athenaeum.pii_attribution.build_attribution_context` -- this
resolver returns only the operator's additions, matching every other
``resolve_*`` knob's DEFAULT-EMPTY convention; the
built-in list is that module's business to merge, not config's. See
`resolve_relay_local_prefixes` for why this inlines its own
``librarian.attribution.*`` chain rather than sharing a helper.

### `resolve_attribution_context_window_chars`

- **YAML path:** `librarian.attribution.context_window_chars`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `200`
- **Precedence:** `athenaeum.yaml` > code default

C3's source-context proximity window, in characters each side of a
value occurrence.

Read from ``librarian.attribution.context_window_chars``. Design
``docs/design/attribution-verification.md`` §5.1 (C3) calls for "a short
window" around a value's occurrence in its cited source but states no
number -- tuning the figure against a real store is explicitly out of
scope for this issue (the issue's own "Out of scope" section: deployment
calibration is operator-side). ``200`` is this issue's chosen starting
default: wide enough to catch a same-paragraph "Referred by..." / "cc
..." line near a signature block, narrow enough to stay a SHORT window
rather than scanning the whole source. An operator who finds it too wide
or too narrow for their store tunes it here with no code change. See
`resolve_relay_local_prefixes` for why this inlines its own
``librarian.attribution.*`` chain rather than sharing a helper (the
nested path also rules out `_resolve_positive_int_knob`, which only
reads one level, ``librarian.<key>``).

Malformed (non-int, bool, or ``<= 0``) yaml values fall through to the
default rather than silently disabling or widening the window
unexpectedly.

### `resolve_attribution_escalate`

- **YAML path:** `librarian.attribution.escalate`
- **Environment variable:** `ATHENAEUM_ATTRIBUTION_ESCALATE`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.attribution.escalate`` (default False). DEFAULT OFF.

: gates the librarian's shadow-escalation phase
(``librarian._run_attribution_shadow_phase``), which escalates already-
parked SHADOW attribution suspects to the measured tier and logs the
placement it would have made. With this off (the default), that phase
returns immediately — no client constructed, no suspect directory read,
no model call, and no change to any writer's output.

DEFAULT OFF is deliberate, for the same reason
`resolve_rule_proposals_enabled` is: this wiring adds a NEW
unattended model call to the nightly run. It is also the design's own
staging (§9.1): until the mode knob lands, "the code observes", and an
operator opts into even the observe-mode model spend.

Mirrors `resolve_rule_proposals_enabled`'s shape: env
``ATHENAEUM_ATTRIBUTION_ESCALATE`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``librarian.attribution.escalate`` > default
``False``. Non-bool yaml values and unrecognized env strings log a warning and fall through to
the next source.

### `resolve_attribution_max_escalations_per_run`

- **YAML path:** `librarian.attribution.max_escalations_per_run`
- **Environment variable:** `ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN`
- **CLI flag:** —
- **Default:** `25`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.attribution.max_escalations_per_run`` (default 25).

: caps how many parked SHADOW suspects the
librarian's shadow-escalation phase escalates in one run, so a store
with a large parked backlog pays a bounded increment per run instead of
one model call per suspect. ``<= 0`` disables the phase entirely (the
same "a non-positive value means off" escape hatch
`athenaeum.run_settings.librarian_max_runtime` uses for its own
deadline).

Env ``ATHENAEUM_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN`` > yaml
``librarian.attribution.max_escalations_per_run`` >
`DEFAULT_ATTRIBUTION_MAX_ESCALATIONS_PER_RUN`. A malformed env
value logs a WARNING (via `env_number`) and falls back to yaml; a
``bool`` or non-integer yaml value falls through to the default. See
`resolve_relay_local_prefixes` for why this inlines its own
``librarian.attribution.*`` chain rather than sharing a helper.

### `resolve_attribution_mode`

- **YAML path:** `librarian.attribution.mode`
- **Environment variable:** `ATHENAEUM_ATTRIBUTION_MODE`
- **CLI flag:** —
- **Default:** `'auto'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.attribution.mode`` (env ``ATHENAEUM_ATTRIBUTION_MODE``,
default ``"auto"``).

 (design §9.1): governs how a contact-value writer
acts on `athenaeum.pii_attribution.check_contact_attribution`'s
verdict, per question class:

- ``"observe"`` -- every writer logs the verdict and behaves exactly as
 it does today. Suspects are parked as shadow entries.
- ``"enforce"`` -- a ``suspect`` value is parked and not written to its
 target; a ``non-personal`` value is not written to its target;
 escalation places what it can and sends the rest to the human queue.
- ``"auto"`` (the default) -- enforces a question class only when BOTH
 hold (design §17, decision 1): a valid calibration record exists for
 the model and prompt that class resolves to, AND the operator has
 acknowledged a clean observe report for this deployment covering that
 class under the same model and prompt sha. Otherwise that class
 observes. A fresh install therefore observes every class.

An unrecognized value raises `AttributionModeConfigError` naming
the key -- env beats yaml beats default, mirroring
`resolve_pii_hazard_classifier_mode`. See
`resolve_relay_local_prefixes` for why this inlines its own
``librarian.attribution.*`` chain rather than sharing a helper.

### `resolve_operator_mailer_domains`

- **YAML path:** `librarian.attribution.operator_mailer_domains`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `frozenset()`
- **Precedence:** `athenaeum.yaml` > code default

The operator's mailer domains for D1-narrow.

Read from ``librarian.attribution.operator_mailer_domains``. An address
at one of these domains, on a page that is not the configured owner's
own, is a non-personal identifier enforced from day one (design
``docs/design/attribution-verification.md`` §5.1, D1-narrow). DEFAULT-
EMPTY: unconfigured, this check never fires. See
`resolve_relay_local_prefixes` for why this inlines its own
``librarian.attribution.*`` chain rather than sharing a helper.

### `resolve_relay_domains`

- **YAML path:** `librarian.attribution.relay_domains`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `frozenset()`
- **Precedence:** `athenaeum.yaml` > code default

Whole-domain relay entries for D1-domain.

Read from ``librarian.attribution.relay_domains``. Logged as
``non-personal`` but OBSERVE-ONLY (design §5.1, D1-domain) — a
whole-domain entry over-denies that domain's real employees, so unlike
`resolve_relay_local_prefixes`
and `resolve_operator_mailer_domains` this set is never enforced in
this issue. DEFAULT-EMPTY: unconfigured, this check never fires. See
`resolve_relay_local_prefixes` for why this inlines its own
``librarian.attribution.*`` chain rather than sharing a helper.

### `resolve_relay_local_prefixes`

- **YAML path:** `librarian.attribution.relay_local_prefixes`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `frozenset()`
- **Precedence:** `athenaeum.yaml` > code default

Operator-extended local-part relay/notification prefixes.

Read from ``librarian.attribution.relay_local_prefixes``. Layered onto
`athenaeum.pii_attribution.BUILTIN_RELAY_LOCAL_PREFIXES` by
`athenaeum.pii_attribution.build_attribution_context` — this
resolver returns only the operator's additions, matching every other
``resolve_*`` knob's DEFAULT-EMPTY convention; the
built-in set is this module's business to merge, not config's.

Deliberately NOT delegated through a shared per-key helper (unlike most
of this module's other list-valued resolvers): this function, and its
two siblings below, each inline the full ``librarian`` ->
``attribution`` -> ``<key>`` chain so
``tests/test_config_resolver_parity_generic.py`` — which discovers a
resolver's yaml nesting by scanning ITS OWN source for string literals
in outer-to-inner order — finds all three literals in the right order.
A shared helper taking the leaf key as a parameter would discover that
leaf-key literal at the CALL SITE, ahead of "librarian"/"attribution"
found inside the helper, which is backwards for this nesting.

### `resolve_attribution_thresholds`

- **YAML path:** `librarian.attribution.thresholds`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Per-question-class calibrated-probability thresholds.

Read from ``librarian.attribution.thresholds``, a mapping of question
class to the CALIBRATED probability an escalation must reach before its
placement is filed (design ``docs/design/attribution-verification.md``
§8.2: "A deployment can override them in
``librarian.attribution.thresholds.<class>``. A threshold is a calibrated
probability, not a raw score"). DEFAULT-EMPTY: unconfigured, every class
falls back to the shipped calibration record's own threshold
(`athenaeum.pii_attribution.threshold_for_class`).

SINGLE-ARGUMENT by design: this returns the WHOLE mapping and the caller
selects its class, rather than taking a class parameter. A two-argument
``resolve_*`` cannot be exercised by
``tests/test_config_resolver_parity_generic.py``'s prober (which only
ever calls ``fn(config)``) and would have to be excluded from it.

Keys are NOT filtered against the question-class vocabulary: an unknown
key is simply never looked up by the one caller, so dropping it here
would buy nothing and would hide a typo behind a silent empty result
instead of leaving it visible in the returned mapping. VALUES are
validated: a non-numeric value, a ``bool`` (``int`` subclass guard), or
one outside ``[0, 1]`` is logged at WARNING and omitted rather than
raising — a malformed threshold must not take a run down, and omitting it
falls back to the calibration record, which is the safe direction (design
§8.1 sends an item with no valid threshold to a human).

See `resolve_relay_local_prefixes` for why this inlines its own
``librarian`` -> ``attribution`` -> ``thresholds`` chain rather than
sharing a helper.

### `resolve_audit_max_per_cluster`

- **YAML path:** `librarian.audit_max_per_cluster`
- **Environment variable:** `ATHENAEUM_AUDIT_MAX_PER_CLUSTER`
- **CLI flag:** —
- **Default:** `5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-``cluster_id`` cap on calibration audit items.

`athenaeum.calibration.sample_tier_decision` draws each ``(tier,
proposal_id)`` independently at a flat rate
(`resolve_audit_sample_rate_t1_rejects` etc.) — a uniform per-item
rate still lets one abnormally LARGE ``cluster_id`` dominate the sample
purely by volume: every pairwise T1/T2 screen generated from one
near-duplicate-page burst shares the same ``cluster_id``
(`athenaeum.cluster_comparator.t1_rejects_pair_paths` /
`athenaeum.wiki_dedupe`), so a single oversized burst draws many
more independent samples than a normal, small cluster at the identical
rate. Observed live: 140+ of 158 human-reviewed T1-reject audit samples
came from one such burst family.

This caps how many ``kind: "audit"`` records any one ``cluster_id`` may
contribute to the calibration ledger; once a cluster has already
reached the cap, further draws from it are skipped outright — the
sample for that run is simply smaller, never backfilled from another
cluster (a smaller, more representative sample is the point; silently
reallocating the skipped slot would just move the skew elsewhere).
Callers that have no ``cluster_id`` to offer (e.g. the ATTRIBUTION
tier) are unaffected — the cap only applies when a caller supplies one.

Env ``ATHENAEUM_AUDIT_MAX_PER_CLUSTER`` > yaml
``librarian.audit_max_per_cluster`` > `DEFAULT_AUDIT_MAX_PER_CLUSTER`.
``<= 0`` disables the cap (every draw is kept, pre- behavior).

### `resolve_audit_on_touch_freshness_hours`

- **YAML path:** `librarian.audit_on_touch_freshness_hours`
- **Environment variable:** `ATHENAEUM_AUDIT_ON_TOUCH_FRESHNESS_HOURS`
- **CLI flag:** —
- **Default:** `24.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the audit-on-touch freshness window in hours.

A page whose ``last_audited`` falls inside this window of "now" is
skipped by `athenaeum.audit_on_touch.audit_on_touch` (counted
``audit_on_touch.skipped_fresh``) rather than re-audited before the
librarian touches it again — the plan's "a page touched repeatedly in
one run is audited once" rule, generalized to any window an operator
configures, not just a single run.

Precedence: ``ATHENAEUM_AUDIT_ON_TOUCH_FRESHNESS_HOURS`` env > yaml
``librarian.audit_on_touch_freshness_hours`` > the issue's suggested
default, ``24.0``. A non-positive value (env or yaml) falls through to
the default — mirrors `_resolve_positive_int_knob`'s "cannot
silently disable the guardrail" reasoning: a zero/negative window would
make every touch re-audit, defeating the freshness gate this knob
configures. No seed in ``_DEFAULTS``. This default
(``24.0``) intentionally mirrors `athenaeum.audit_on_touch.
DEFAULT_FRESHNESS_HOURS` — kept as a separate literal rather than an
import since this module (L2) may not import that one (L4, layering).

### `resolve_audit_sample_rate_agent_triage`

- **YAML path:** `librarian.audit_sample_rate_agent_triage`
- **Environment variable:** `ATHENAEUM_AUDIT_SAMPLE_RATE_AGENT_TRIAGE`
- **CLI flag:** —
- **Default:** `0.15`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the share of agent-triage resolutions sampled for human audit.

A second calibration-sampling channel alongside the T1/T2 ones above,
for `athenaeum.triage`'s research-resolved ``decisions answer``
submissions — reusing the SAME ``should_sample`` primitive
(`athenaeum.calibration.sample_triage_decision`) against the SAME
ledger, keyed to a distinct tier name
(`athenaeum.calibration.TRIAGE_TIER_NAME`) rather than a new
mechanism. Env ``ATHENAEUM_AUDIT_SAMPLE_RATE_AGENT_TRIAGE`` > yaml
``librarian.audit_sample_rate_agent_triage`` > default ``0.15`` (15%,
roughly double the settled T1/T2 band — this is a brand-new automated
channel with no track record yet, so a higher initial sampling share is
the conservative choice until the confirmed-wrong rate
(`athenaeum.calibration.triage_confirmed_wrong_threshold_breached`)
says otherwise). Clamped to ``[0.0, 1.0]``.

### `resolve_audit_sample_rate_attribution`

- **YAML path:** `librarian.audit_sample_rate_attribution`
- **Environment variable:** `ATHENAEUM_AUDIT_SAMPLE_RATE_ATTRIBUTION`
- **CLI flag:** —
- **Default:** `0.1`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the share of above-threshold ATTRIBUTION placements sampled
for human audit (design
``docs/design/attribution-verification.md`` §8.3).

A third calibration-sampling channel alongside the T1/T2 ones above,
watching `athenaeum.pii.place_contact_value`'s ``own`` /
``other-known`` / ``alias`` verdicts (`athenaeum.calibration.
ATTRIBUTION_TIER_NAME`) through the SAME `athenaeum.calibration.
sample_tier_decision` / ``should_sample`` primitives, not a new
mechanism. Env ``ATHENAEUM_AUDIT_SAMPLE_RATE_ATTRIBUTION`` > yaml
``librarian.audit_sample_rate_attribution`` > default ``0.1`` (10%, the
design's own stated default). Clamped to ``[0.0, 1.0]``.

### `resolve_audit_sample_rate_t1_rejects`

- **YAML path:** `librarian.audit_sample_rate_t1_rejects`
- **Environment variable:** `ATHENAEUM_AUDIT_SAMPLE_RATE_T1_REJECTS`
- **CLI flag:** —
- **Default:** `0.075`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the share of T1 rejects sampled for human audit.

The calibration loop catches false-REJECTS: a random share of T1's reject
verdicts is surfaced for a human to confirm or overturn. Env
``ATHENAEUM_AUDIT_SAMPLE_RATE_T1_REJECTS`` > yaml
``librarian.audit_sample_rate_t1_rejects`` > default ``0.075`` (7.5%,
the midpoint of the settled 5-10% band). Clamped to ``[0.0, 1.0]``.

### `resolve_audit_sample_rate_t2_approvals`

- **YAML path:** `librarian.audit_sample_rate_t2_approvals`
- **Environment variable:** `ATHENAEUM_AUDIT_SAMPLE_RATE_T2_APPROVALS`
- **CLI flag:** —
- **Default:** `0.075`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the share of T2 approvals sampled for human audit.

The calibration loop catches false-APPROVES: a random share of T2's
approve verdicts is surfaced for a human to confirm or overturn. Env
``ATHENAEUM_AUDIT_SAMPLE_RATE_T2_APPROVALS`` > yaml
``librarian.audit_sample_rate_t2_approvals`` > default ``0.075`` (7.5%,
the midpoint of the settled 5-10% band). Clamped to ``[0.0, 1.0]``.

### `resolve_authority_manifest_path`

- **YAML path:** `librarian.authority_manifest_path`
- **Environment variable:** `ATHENAEUM_AUTHORITY_MANIFEST`
- **CLI flag:** —
- **Default:** `<knowledge_root>/authority-manifest.yaml`
- **Precedence:** environment variable > `athenaeum.yaml` (relative to `knowledge_root`) > code default

Resolve the authority manifest path.

The authority manifest maps authoritative LIVE sources (skill files, code
paths, config) to the topics/slugs they own, so the librarian can detect a
memory that merely duplicates content a live source already owns. Mirrors
the module's standard precedence (env > yaml > default), matching
`resolve_spend_ledger_path`'s "explicit path override" shape:

- ``ATHENAEUM_AUTHORITY_MANIFEST`` env — explicit path (highest).
- ``librarian.authority_manifest_path`` yaml — relative values are
 resolved against ``knowledge_dir``; absolute values pass through.
- default: ``<knowledge_dir>/authority-manifest.yaml`` — a sibling of
 ``athenaeum.yaml`` at the knowledge root, following the same "config
 lives at the root of the knowledge tree" convention.

Does not check for existence — callers (`athenaeum.authority.
load_authority_manifest`) handle a missing file as "no manifest configured"
(empty, not an error). No seed in ``_DEFAULTS`` so this code
default stays reachable.

### `resolve_auto_apply_proposals_enabled`

- **YAML path:** `librarian.auto_apply_proposals.enabled`
- **Environment variable:** `ATHENAEUM_AUTO_APPLY_PROPOSALS_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.auto_apply_proposals.enabled`` (default False). DEFAULT OFF.

: the switch for the auto-apply-threshold drafter and
the attribution-threshold drafter that the nightly
``auto_apply_proposals`` phase runs. Needs ``librarian.signal_mining.enabled``
on as well (signal mining stays the master switch); with either off, neither
drafter runs, and the only write is the withdrawal of pending proposals
drafted under an old evidence rule. Env
``ATHENAEUM_AUTO_APPLY_PROPOSALS_ENABLED`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``librarian.auto_apply_proposals.enabled`` >
default ``False``.

### `resolve_auto_apply_proposals_evidence_days`

- **YAML path:** `librarian.auto_apply_proposals.evidence_days`
- **Environment variable:** `ATHENAEUM_AUTO_APPLY_PROPOSALS_EVIDENCE_DAYS`
- **CLI flag:** —
- **Default:** `90`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.auto_apply_proposals.evidence_days`` (default 90).

Only a resolver action's verdicts sampled in this many past days are
evidence for a proposal. Env
``ATHENAEUM_AUTO_APPLY_PROPOSALS_EVIDENCE_DAYS`` > yaml > default. A value
that is not a positive integer is ignored.

### `resolve_auto_apply_proposals_max_overturn_rate`

- **YAML path:** `librarian.auto_apply_proposals.max_overturn_rate`
- **Environment variable:** `ATHENAEUM_AUTO_APPLY_PROPOSALS_MAX_OVERTURN_RATE`
- **CLI flag:** —
- **Default:** `0.05`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.auto_apply_proposals.max_overturn_rate`` (default 0.05).

The highest share of a resolver action's reviewed verdicts that may be
overturned for a proposal to lower that action's auto-apply floor. Env
``ATHENAEUM_AUTO_APPLY_PROPOSALS_MAX_OVERTURN_RATE`` > yaml > default.
Clamped to ``[0.0, 1.0]``.

### `resolve_auto_apply_proposals_min_reviewed`

- **YAML path:** `librarian.auto_apply_proposals.min_reviewed`
- **Environment variable:** `ATHENAEUM_AUTO_APPLY_PROPOSALS_MIN_REVIEWED`
- **CLI flag:** —
- **Default:** `20`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.auto_apply_proposals.min_reviewed`` (default 20).

How many of a resolver action's verdicts from the evidence period must be
reviewed before a proposal is drafted for it. Env
``ATHENAEUM_AUTO_APPLY_PROPOSALS_MIN_REVIEWED`` > yaml > default. A value
that is not a positive integer is ignored.

### `resolve_auto_apply_proposals_widen_step`

- **YAML path:** `librarian.auto_apply_proposals.widen_step`
- **Environment variable:** `ATHENAEUM_AUTO_APPLY_PROPOSALS_WIDEN_STEP`
- **CLI flag:** —
- **Default:** `0.05`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.auto_apply_proposals.widen_step`` (default 0.05).

 (Plan step 6): how far a single
auto-apply-threshold proposal widens (LOWERS) the resolver action's
current `athenaeum.resolutions.resolve_auto_apply_threshold_for`
floor. Deliberately small and additive, never multiplicative: a single
approved proposal moves the floor one conservative step, and the next
detection pass proposes the next step if the evidence still supports it.
Clamped to ``[0.0, 1.0]``.

### `resolve_auto_supersession_enabled`

- **YAML path:** `librarian.auto_supersession_enabled`
- **Environment variable:** `ATHENAEUM_AUTO_SUPERSESSION_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the auto-supersession opt-in. DEFAULT OFF.

Auto-supersession RETIRES a claim -- the one genuinely destructive effect
in the comparator's verdict set -- so it ships behind its own switch
*inside* the always-on comparator rather than riding on it. An operator who wants the
comparator's verdicts without any automatic retirement turns this off and every contradiction
routes to the decision queue instead.

Env ``ATHENAEUM_AUTO_SUPERSESSION_ENABLED``
(``1``/``true``/``yes``/``on``, case-insensitive) > yaml
``librarian.auto_supersession_enabled`` > default ``False``. No seed in
``_DEFAULTS``.

### `resolve_batch_failure_report_after`

- **YAML path:** `librarian.batch_failure_report_after`
- **Environment variable:** `ATHENAEUM_BATCH_FAILURE_REPORT_AFTER`
- **CLI flag:** —
- **Default:** `5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Failed attempts on one batch before the run reports it.

At that count the run summary names the batch. A batch with that many
failures about itself, the first at least three days ago, is retired, so its
files are classified again. Files whose requests failed that many times
in a row without counting against them are reported as needing a person
:
```
librarian:
  batch_failure_report_after: 5
```

Precedence: ``ATHENAEUM_BATCH_FAILURE_REPORT_AFTER`` env, then
``librarian.batch_failure_report_after`` yaml, then
`DEFAULT_BATCH_FAILURE_REPORT_AFTER` (5). ``bool``, non-numeric and
``<= 0`` values fall through to the default.

### `resolve_batch_lease_seconds`

- **YAML path:** `librarian.batch_lease_seconds`
- **Environment variable:** `ATHENAEUM_BATCH_LEASE_SECONDS`
- **CLI flag:** —
- **Default:** `259200.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the pending-batch raw-file lease in seconds (default 72h).

`athenaeum.batch_state.record_handle` leases the raw files a
submitted-but-uncollected batch was built from for this many seconds, and
the entity-phase claim loop skips a leased file until the lease expires —
so a submit-and-exit run cannot have its own intake rediscovered and
re-submitted, at full price, by the next run:
```
librarian:
  batch_lease_seconds: 259200   # seconds; <= 0 disables leasing
```

Precedence: ``ATHENAEUM_BATCH_LEASE_SECONDS`` env, then
``librarian.batch_lease_seconds`` yaml, then
`DEFAULT_BATCH_LEASE_SECONDS` (72h). ``bool`` and non-numeric values
fall through to the default. A value ``<= 0`` disables leasing entirely
(returns ``None``) — the explicit operator opt-out, matching the
``max_runtime`` escape-hatch convention and mirroring
`resolve_lock_break_stale_after`'s shape exactly.

### `resolve_batch_mode`

- **YAML path:** `librarian.batch_mode`
- **Environment variable:** `ATHENAEUM_BATCH_MODE`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``librarian.batch_mode`` -- submit LLM calls through the Batch API.

Off by default. The ``--batch-mode`` flag, where a command offers it, wins
over this setting. An unrecognised environment value is logged and ignored,
and a non-boolean yaml value reads as off.

Precedence: environment variable ``ATHENAEUM_BATCH_MODE`` > yaml
``librarian.batch_mode`` > code default (off).

### `resolve_classify_note_chars`

- **YAML path:** `librarian.classify_note_chars`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `4000`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.classify_note_chars`` -- how much of a note the classifier reads.

At the default a thing that is not a person, has no page yet and is first
named after character 4,000 is not seen. A higher number
reads further in the same request, and what a long note holds past it goes
into the note's question. 12,000 adds about 2,000 input tokens to the
request of a note that long; a note of up to 4,000 characters costs and gives
the same at any setting. A number under 4,000 counts as 4,000, one over 20,000
as 20,000, and a value that is not a whole number (``12000.0``, ``"12,000"``)
as the default, each with a warning. For a note whose ``access`` is stricter
than ``internal`` the question says how much was not read and leaves it out. Change
it when no classify batch is waiting to be collected: the answer is taken to
cover what the setting says at that time.

Precedence: yaml ``librarian.classify_note_chars`` > code default (``4000``).

### `resolve_cluster_threshold`

- **YAML path:** `librarian.cluster_threshold`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `0.55`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.cluster_threshold`` -- the auto-memory clustering cutoff.

Two auto-memory files whose embeddings have at least this cosine similarity
can land in the same cluster. A value that is not a number falls back to the
default.

Precedence: yaml ``librarian.cluster_threshold`` > code default (``0.55``).

### `resolve_corrections_fields`

- **YAML path:** `librarian.corrections.fields`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.corrections.fields`` — the attribute allowlist
that bounds what a correction may write CHEAPLY at tier 0
(`docs/design/field-corrections.md` §6.3).

Maps an attribute name to ``{"shape": "scalar"|"list", "writers":
[...], "monotone": bool}``. **Empty by default** (§10.3) — with no
config, no attribute is allowlisted, so every correction takes the
reasoning-tier fallthrough (§8) and nothing is written cheaply. A fresh
deployment cannot have its wiki written by a mechanical writer until an
operator opts in per-attribute. Malformed entries (non-string attribute
name, non-dict definition) are dropped defensively rather than raised —
a config typo degrades to "this attribute reasons instead of writing
cheaply," never a crash.

### `resolve_corrections_max_batch_bytes`

- **YAML path:** `librarian.corrections.max_batch_bytes`
- **Environment variable:** `ATHENAEUM_CORRECTIONS_MAX_BATCH_BYTES`
- **CLI flag:** —
- **Default:** `33554432`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

§10.2 ``librarian.corrections.max_batch_bytes`` (default 32 MiB).

Caps the on-disk size of a single correction batch file
`athenaeum.corrections.run_correction_phase` will process in one
pass; an oversize batch is carried over rather than read in full.

### `resolve_corrections_max_escalations_per_run`

- **YAML path:** `librarian.corrections.max_escalations_per_run`
- **Environment variable:** `ATHENAEUM_CORRECTIONS_MAX_ESCALATIONS_PER_RUN`
- **CLI flag:** —
- **Default:** `50`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

§10.2 ``librarian.corrections.max_escalations_per_run`` (default 50).

Caps how many correction conflicts the librarian's escalation phase may
push onto ``_pending_questions.md`` in a single run, tracked per
(submitter, field) so the operator sees which target tripped the flood
guard rather than an undifferentiated count.

### `resolve_corrections_max_records_per_batch`

- **YAML path:** `librarian.corrections.max_records_per_batch`
- **Environment variable:** `ATHENAEUM_CORRECTIONS_MAX_RECORDS_PER_BATCH`
- **CLI flag:** —
- **Default:** `5000`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

§10.2 ``librarian.corrections.max_records_per_batch`` (default 5,000).

Caps how many records `athenaeum.corrections.run_correction_phase`
reads out of a single correction batch file in one pass; the remainder
is carried over to a later run rather than processed in the same pass.

### `resolve_corrections_max_records_per_run`

- **YAML path:** `librarian.corrections.max_records_per_run`
- **Environment variable:** `ATHENAEUM_CORRECTIONS_MAX_RECORDS_PER_RUN`
- **CLI flag:** —
- **Default:** `50000`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

§10.2 ``librarian.corrections.max_records_per_run`` (default 50,000).

Caps how many correction records `athenaeum.corrections.run_correction_phase`
applies across ALL batch files in one run; once the cap is hit, every
remaining batch is left untouched and carried over to the next run.

### `resolve_corrections_retry_days`

- **YAML path:** `librarian.corrections.retry_days`
- **Environment variable:** `ATHENAEUM_CORRECTIONS_RETRY_DAYS`
- **CLI flag:** —
- **Default:** `30`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

§8.2 ``librarian.corrections.retry_days`` (default 30).

How long a parked ``email-handle-no-match`` correction
(`athenaeum.corrections.run_correction_phase`'s parked-corrections store)
is retried before it falls through to the ordinary §8.1 handoff.

### `resolve_corrections_runtime_share`

- **YAML path:** `librarian.corrections.runtime_share`
- **Environment variable:** `ATHENAEUM_CORRECTIONS_RUNTIME_SHARE`
- **CLI flag:** —
- **Default:** `0.05`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

§10.2 ``librarian.corrections.runtime_share`` (default 0.05).

Mirrors `athenaeum.run_settings.librarian_entity_runtime_share`'s
coercion rules: only ``0 < share < 1`` reserves anything; a bool
(int-subclass guard), non-numeric, or out-of-range value falls back to
the default rather than disabling the reserve — unlike the entity
share, an operator who sets this key at all almost certainly wants SOME
reserve, so a malformed value should not silently zero it out.

### `resolve_corrections_schema_slots`

- **YAML path:** `librarian.corrections.schema_slots`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.corrections.schema_slots`` — the §7.2 schema-
evolution table (`docs/design/field-corrections.md` §7.2) for attributes that
ARE on the `resolve_corrections_fields` allowlist but that the
deployment's schema has no dedicated slot for.

Maps an attribute name to one of three shapes deciding which §7.2
disposition an allowlisted-but-slot-less attribute takes:

- ``{"alias_of": "<other-field>"}`` — a slot exists under a different
 name; the write is transparently redirected there.
- ``{"propose_amendment": true}`` — no slot, and the deployment wants a
 human-decision schema-amendment proposal (``held-schema-proposal``,
 recorded on `_pending_questions.md`).
- ``{"prose": true}`` — no slot, one-off; recorded as body prose on the
 entity (``recorded-as-prose``).

An allowlisted attribute with NO entry here writes directly as ordinary
frontmatter (schemas.py's per-type models already tolerate unknown keys
via ``extra="allow"``, the same mechanism source-handle keys use) — §7.2
only fires when the deployment explicitly asks for non-default routing.
Empty by default: a deployment opts in per attribute.

### `resolve_create_name_escalate_max_chars`

- **YAML path:** `librarian.create_name_escalate_max_chars`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `7`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.create_name_escalate_max_chars`` -- the short-name escalation length.

A create whose name is one all-lowercase token of at most this many
characters is escalated for review instead of minted as a new page. Must be
at least 1; non-numeric, non-positive, missing and boolean values fall back
to the default.

Precedence: yaml ``librarian.create_name_escalate_max_chars`` > code default (``7``).

### `resolve_decisions_budget_decision_minutes_p50_max`

- **YAML path:** `librarian.decisions_budget_decision_minutes_p50_max`
- **Environment variable:** `ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P50_MAX`
- **CLI flag:** —
- **Default:** `30`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the decision queue's p50 decision-time effort bound, in
minutes.

 states this bound as <= 30 min/day at p50. This metric measures
QUEUE WAIT TIME (``answered_at`` minus ``raised_at``/``created_at``),
not the human-effort-per-day 's own prose names — the two are not
the same measurement, and this issue's PR description states that
mismatch rather than silently comparing wait time against an effort
bound. See `athenaeum.metrics.minutes_between`.

Precedence: ``ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P50_MAX`` env >
yaml ``librarian.decisions_budget_decision_minutes_p50_max`` > ``30``.
See `_resolve_positive_int_knob` for the coercion contract
(``bool`` / non-int / ``<= 0`` values fall through to the default).

### `resolve_decisions_budget_decision_minutes_p95_max`

- **YAML path:** `librarian.decisions_budget_decision_minutes_p95_max`
- **Environment variable:** `ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P95_MAX`
- **CLI flag:** —
- **Default:** `60`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the decision queue's p95 decision-time effort bound, in
minutes.

 states this bound as <= 60 min/day at p95 — see
`resolve_decisions_budget_decision_minutes_p50_max` for the same
queue-wait-time-vs-effort caveat, which applies identically here.

Precedence: ``ATHENAEUM_DECISIONS_BUDGET_DECISION_MINUTES_P95_MAX`` env >
yaml ``librarian.decisions_budget_decision_minutes_p95_max`` > ``60``.
See `_resolve_positive_int_knob` for the coercion contract
(``bool`` / non-int / ``<= 0`` values fall through to the default).

### `resolve_decisions_budget_item_age_p95_days_max`

- **YAML path:** `librarian.decisions_budget_item_age_p95_days_max`
- **Environment variable:** `ATHENAEUM_DECISIONS_BUDGET_ITEM_AGE_P95_DAYS_MAX`
- **CLI flag:** —
- **Default:** `7`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the decision queue's p95 item-age effort bound, in days

 states this bound as p95 item age <= 7 days.

Precedence: ``ATHENAEUM_DECISIONS_BUDGET_ITEM_AGE_P95_DAYS_MAX`` env >
yaml ``librarian.decisions_budget_item_age_p95_days_max`` > ``7``. See
`_resolve_positive_int_knob` for the coercion contract (``bool`` /
non-int / ``<= 0`` values fall through to the default).

### `resolve_decisions_budget_items_per_day_max`

- **YAML path:** `librarian.decisions_budget_items_per_day_max`
- **Environment variable:** `ATHENAEUM_DECISIONS_BUDGET_ITEMS_PER_DAY_MAX`
- **CLI flag:** —
- **Default:** `20`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the decision queue's items/day effort bound.

 states this bound as <= 20 items/day, averaged over the rolling
window `resolve_decisions_budget_window_days` resolves. Breaching
it is reported prominently by ``athenaeum decisions budget`` /
``athenaeum status`` rather than silently absorbed.

Precedence: ``ATHENAEUM_DECISIONS_BUDGET_ITEMS_PER_DAY_MAX`` env > yaml
``librarian.decisions_budget_items_per_day_max`` > ``20``. See
`_resolve_positive_int_knob` for the coercion contract (``bool`` /
non-int / ``<= 0`` values fall through to the default).

### `resolve_decisions_budget_window_days`

- **YAML path:** `librarian.decisions_budget_window_days`
- **Environment variable:** `ATHENAEUM_DECISIONS_BUDGET_WINDOW_DAYS`
- **CLI flag:** —
- **Default:** `30`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the decision-budget instrumentation's rolling-window size, in
days.

The window ``athenaeum decisions budget`` / ``athenaeum status`` average
items/day and reconstruct the queue-depth trend over. states the
figure as a rolling 30-day mean.

Precedence: ``ATHENAEUM_DECISIONS_BUDGET_WINDOW_DAYS`` env > yaml
``librarian.decisions_budget_window_days`` > ``30``. See
`_resolve_positive_int_knob` for the coercion contract (``bool`` /
non-int / ``<= 0`` values fall through to the default).

### `resolve_decisions_max_item_context_tokens`

- **YAML path:** `librarian.decisions_max_item_context_tokens`
- **Environment variable:** `ATHENAEUM_DECISIONS_MAX_ITEM_CONTEXT_TOKENS`
- **CLI flag:** —
- **Default:** `1500`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the unified decision queue's PER-ITEM context cap.

Human decision load is bounded in EFFORT, not count: an items/day budget
alone is gameable, because batching lets a system size its own items. So
the queue caps the context a single item may carry — about one screen —
and `athenaeum.decision_framing.frame_decision` enforces it as the
queue's single admission gate rather than aspirationally. An item over
cap is decomposed; one still over cap after decomposition is admitted as
a scheduled review, never as an oversized item a human is expected to
answer in a sitting.

The default is the ~1,500-token one-screen figure the memory-model design
lock states. Raising it is an operator decision with a measurable cost:
it directly raises the p95 decision time the queue's own budget
instrumentation reports.

Precedence: ``ATHENAEUM_DECISIONS_MAX_ITEM_CONTEXT_TOKENS`` env > yaml
``librarian.decisions_max_item_context_tokens`` > ``1500``. See
`_resolve_positive_int_knob` for the coercion contract (``bool`` /
non-int / ``<= 0`` values fall through to the default).

### `resolve_decisions_max_sources_per_merge`

- **YAML path:** `librarian.decisions_max_sources_per_merge`
- **Environment variable:** `ATHENAEUM_DECISIONS_MAX_SOURCES_PER_MERGE`
- **CLI flag:** —
- **Default:** `20`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the decisions-view per-merge source fan-out cap.

The ``decisions`` view (`athenaeum.decisions.merge_to_decision`)
rendered EVERY source of a pending merge with no cap — a merge proposal
with a very large source list (or the pathological over-cluster shape
 targets on the write path) would blow out a single decision item's
payload. This bounds the rendered source list to this many entries, with
the remainder surfaced as an accurate ``sources_omitted`` count rather
than silently dropped.

Precedence: ``ATHENAEUM_DECISIONS_MAX_SOURCES_PER_MERGE`` env > yaml
``librarian.decisions_max_sources_per_merge`` > ``20``. See
`_resolve_positive_int_knob` for the coercion contract (``bool`` /
non-int / ``<= 0`` values fall through to the default).

### `resolve_decisions_page_limit`

- **YAML path:** `librarian.decisions_page_limit`
- **Environment variable:** `ATHENAEUM_DECISIONS_PAGE_LIMIT`
- **CLI flag:** —
- **Default:** `50`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the decisions-view MCP read-path page size.

The ``list_pending_decisions`` and ``list_pending_questions`` MCP tools
returned every pending item in one unbounded JSON array — against the
live corpus that was 11,355,998 bytes across 8,632 items, which breaks
the MCP stdio transport (``Connection closed``). This bounds the number
of top-level items those tools return per call, with the remainder
reachable via ``offset``/``limit`` paging. It is the sibling cap to
`resolve_decisions_max_sources_per_merge`, which
bounds the number of sources rendered WITHIN a single merge item; this
one bounds the number of items in the top-level list.

Precedence: ``ATHENAEUM_DECISIONS_PAGE_LIMIT`` env > yaml
``librarian.decisions_page_limit`` > ``50``. See
`_resolve_positive_int_knob` for the coercion contract (``bool`` /
non-int / ``<= 0`` values fall through to the default).

### `resolve_default_acceptance_audit_sample_rate`

- **YAML path:** `librarian.default_acceptance_audit_sample_rate`
- **Environment variable:** `ATHENAEUM_DEFAULT_ACCEPTANCE_AUDIT_SAMPLE_RATE`
- **CLI flag:** —
- **Default:** `0.1`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the share of human DEFAULT-ACCEPTANCES sampled for second
review (ratchet guard 2).

A "default acceptance" is a human answer to a queue item that accepts
the item's ``proposed_default`` unmodified (see
`athenaeum.decision_framing.is_default_acceptance`) rather than
overriding it. This population is RETIRED: an acceptance that originated
from a human ``decision_answer`` is never sampled (reviewing your own
ruling is circular), and every answer file reaches the sampler carrying
that source, so in practice nothing is sampled. The knob and the sampling
code path are kept; ``athenaeum calibration close-not-applicable`` closes
any leftover pending audit items.
This is the rubber-stamp-rate measurement's own sample
rate -- deliberately a SEPARATE knob from
`resolve_audit_sample_rate_t1_rejects` /
`resolve_audit_sample_rate_t2_approvals`, even though all three
resolve through the same `athenaeum.calibration.should_sample`
primitive, because this measures a different population (human
default-acceptances, not T1/T2 tier verdicts) and an operator may
reasonably want to sample it at a different rate.

Env ``ATHENAEUM_DEFAULT_ACCEPTANCE_AUDIT_SAMPLE_RATE`` > yaml
``librarian.default_acceptance_audit_sample_rate`` > default ``0.1``
(10% -- a looser default than the T1/T2 7.5%: this population is
expected to be smaller per the effort-budget bounds, so a
slightly higher rate still keeps the absolute review volume small).
Clamped to ``[0.0, 1.0]``.

### `resolve_delta_max_affected_clusters`

- **YAML path:** `librarian.delta.max_affected_clusters`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `8`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the delta closure's affected-cluster cap (PR2, default 8).

When the change-closure fixpoint pulls in MORE than this many clusters, the
delta is no longer a small local update — the run falls back to a full
whole-corpus compile (fallback trigger D2) rather than churning most of the
corpus through the "delta" path. ``librarian.delta.max_affected_clusters``;
``bool`` and non-positive / non-int values fall through to the default.

### `resolve_delta_max_affected_members`

- **YAML path:** `librarian.delta.max_affected_members`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `200`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the delta closure's pooled-member cap (PR2, default 200).

Companion to `resolve_delta_max_affected_clusters`: when the pool of
files entering the delta re-cluster exceeds this many members, fall back to
a full compile (fallback trigger D2). Bounds the worst-case
re-cluster cost so a pathological closure can never do MORE work than a full
run. ``librarian.delta.max_affected_members``; ``bool`` and non-positive /
non-int values fall through to the default.

### `resolve_dimension_proposals_dry_run`

- **YAML path:** `librarian.dimension_proposals.dry_run`
- **Environment variable:** `ATHENAEUM_DIMENSION_PROPOSALS_DRY_RUN`
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.dimension_proposals.dry_run`` (default True).

's dry-run-listing AC (Plan step 2's
remaining half): drafted proposals are computed and reported but never
appended to ``_dimension_proposals.jsonl`` while this is true; OR'd with the
run's own dry run and ``librarian.signal_mining.dry_run``.
Consulted only when `resolve_dimension_proposals_enabled` is True. Mirrors
`resolve_signal_mining_dry_run`'s env/yaml/default precedence.

### `resolve_dimension_proposals_enabled`

- **YAML path:** `librarian.dimension_proposals.enabled`
- **Environment variable:** `ATHENAEUM_DIMENSION_PROPOSALS_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.dimension_proposals.enabled`` (default False). DEFAULT OFF.

 (Plan step 3), wired by:
with this off the signal-mining phase drafts no dimension proposal and
writes nothing to ``_dimension_proposals.jsonl``. Needs
``librarian.signal_mining.enabled`` on as well (signal mining stays the
master switch). Mirrors `resolve_signal_mining_enabled`'s shape exactly:
env ``ATHENAEUM_DIMENSION_PROPOSALS_ENABLED``
(``1``/``true``/``yes``/``on``, case-insensitive) > yaml
``librarian.dimension_proposals.enabled`` > default ``False``.

### `resolve_drain_warn_days`

- **YAML path:** `librarian.drain_warn_days`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `3`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the backlog-drain ETA warning threshold in days (default 3) from ``librarian.drain_warn_days``.

At the end of any run that leaves raw intake undrained (and in ``athenaeum
status``), the backlog-drain advisor (`athenaeum.drain_advisor.build_advisory`)
projects time-to-drain from observed throughput and emits a WARNING — naming
the one-command ``athenaeum drain`` remedy — only when that projection
EXCEEDS this many days. Below the threshold the run stays silent. Lives
directly under ``librarian`` (a run-cadence advisory, not a delta/merge
knob). ``bool`` and non-positive / non-int values fall through to the
default.

### `resolve_drop_action`

- **YAML path:** `librarian.drop_action`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'delete'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve what happens to a dropped raw file's bytes on disk from ``librarian.drop_action``.

One of `VALID_DROP_ACTIONS`: ``"delete"`` (today's behaviour, and
the DEFAULT — unlinked exactly as before this issue) or ``"quarantine"``
(copied into the shared undo area before the raw file is removed, so the
whole file — not just the drop ledger's capped excerpt — survives for
``athenaeum drops restore`` to recover within the undo window,
``librarian.undo_window_days``; after it, recovery is through the storage
medium). This key does not
change WHETHER a drop ledger row is written — only what happens to the
file; see `resolve_drop_log` for the separate off switch.

No env override (only the off switch above gets one; this is a local
disk-hygiene choice an operator makes once, not something a CI/cron
invocation needs to flip per-run). A non-string or out-of-vocabulary
yaml value RAISES `ValueError` rather than silently falling back
— mirroring `resolve_screening`'s posture for its own closed
``action`` vocabulary — so a typo'd ``librarian.drop_action: qurantine``
is loud, not a silent no-op that only surfaces the next time something
needs restoring. No seed in ``_DEFAULTS``.

### `resolve_drop_log`

- **YAML path:** `librarian.drop_log`
- **Environment variable:** `ATHENAEUM_DROP_LOG`
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the drop-ledger off switch.

Every raw file the entity loop consumes without creating or updating
anything (a Tier-2 classify response that dropped every entity, an
observation-filter-shaped empty classify, a never-ingest refusal, or any
other all-skip outcome) gets one row in the drop ledger
(`athenaeum.drops`) by default — ON, because a silent drop with no
record at all is exactly the gap this issue closes. Precedence:
``ATHENAEUM_DROP_LOG`` env > ``librarian.drop_log`` yaml > ``True``. Any
env value other than a falsey token (``0`` / ``false`` / ``no`` / ``off``,
case-insensitive) is truthy; a non-bool yaml value falls through to the
default. No seed in ``_DEFAULTS``.

When this resolves ``False``, the entity loop writes NO drop rows at
all this run, and the run summary's ``drops=`` token renders the literal
``disabled`` instead of a count (see
`athenaeum.librarian._render_run_summary`'s entity-phase fields) —
deliberately never ``drops=0``, which would read as "nothing was
dropped" rather than "nobody was watching".

### `resolve_ephemeral_scopes`

- **YAML path:** `librarian.ephemeral_scopes`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `['*hestia-routine*', '*var-folders*', '*private-tmp*', '*-cctest-*']`
- **Precedence:** `athenaeum.yaml` > code default

Resolve glob patterns for throwaway auto-memory scope dirs.

Returns the operator's ``librarian.ephemeral_scopes`` list when set
(authoritative -- it REPLACES the defaults so an operator owns the full
set), else the built-in `_DEFAULT_EPHEMERAL_SCOPES`. A present-but-
empty list disables scope-based ephemeral classification entirely.

### `resolve_page_type_field_groups`

- **YAML path:** `librarian.field_groups`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.field_groups`` -- per page type, the declared
single-valued field groups a misfit can fire against
(``librarian.field_groups.<page_type>.<group_name>``: a list of field
names, or a mapping with ``fields`` and ``identity``). Returns the fields
of each group.

A field group names a set of frontmatter fields that, together, hold
ONE record's worth of data for a page -- a second, distinct record's
values competing for the same fields is a misfit the structured-upsert
merge (`athenaeum.structured_upsert`) must not silently overwrite,
interleave, or drop (see that module's ``field_group_misfits`` output).

Example -- a CRM importer flattens each person's deals onto `crm_*`
fields, and a person page also holds one current job:
```
librarian:
  field_groups:
    person:
      deal:
        fields: [crm_deal_name, crm_deal_amount, crm_deal_stage]
        identity: [crm_deal_name]
      job:
        fields: [employer, job_title, start_date]
        identity: [employer, job_title]
```

**Which record a raw belongs to.** With ``identity``
declared (one field or several), a raw updates the record already on the
page only when every identity field is in the group, has a value on both
the raw and the page, and the two values are equal. An identity field that
differs is a misfit. Otherwise (an identity field is missing on either
side, or is not one of the group's ``fields``, or ``identity`` lists no
usable name) the record is not confirmed, and a raw that would change any
field of a group the page already holds is a misfit; a group the page
holds nothing of takes the raw's values. A misfit refuses the whole raw,
which stays on disk.

A group that declares no ``identity`` (the plain list form) keeps the
older rule, and is named in a warning: a differing value is a misfit only
when no other field of the group agrees, so one shared low-variety value
such as a deal stage lets a second record overwrite the first.

**Declared groups only -- there is no built-in grouping heuristic.** An
importer-prefix default was considered and explicitly dropped as
deployment policy (operator ruling 2026-11-13). A page type absent from
this config -- or present with no groups -- has NO field groups, however
related its field names look; the misfit path in
`athenaeum.structured_upsert` never fires for it. Only fields also
listed under that type's ``librarian.structured_upsert.<type>.set_keys``
(`resolve_structured_upsert`) are eligible: a field group names
scalar, single-valued slots, not the list-valued ``union_keys`` this
module's structured-upsert merge unions instead of overwriting.

Validation never raises: a non-dict ``field_groups``/page-type/group
entry, a non-string page type or group name, or a group with no
non-empty string field names is dropped (logged at WARNING) rather than
half-applied. Missing or malformed config returns an empty mapping, so
every existing deployment is unaffected.

### `resolve_full_compile_every_days`

- **YAML path:** `librarian.full_compile_every_days`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `7`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the periodic whole-corpus reconciliation cadence (default 7 days) from ``librarian.full_compile_every_days``.

The live-client delta path is a corpus-consistency optimization
over the auto-memory C2-C4 compile; this cadence is its backstop. When the
last successful whole-corpus compile (`athenaeum.librarian.
_load_full_compile_stamp`) is at least this many days old — or there has
never been one — the next run forces a whole-corpus compile regardless of
the delta gate, re-entering any TTL-decayed auto-suppressions and
resolving drift a delta pass could not see. Note this key lives directly
under ``librarian``, NOT under ``librarian.delta`` (it also bounds the
non-live delta path indirectly via the stamp, but is a run-cadence
setting, not a delta-mechanism setting). ``bool`` and non-positive /
non-int values fall through to the default.

### `resolve_heartbeat_interval`

- **YAML path:** `librarian.heartbeat_interval`
- **Environment variable:** `ATHENAEUM_HEARTBEAT_INTERVAL`
- **CLI flag:** —
- **Default:** `60.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the progress-heartbeat emit interval (seconds).

The dark-zone phases (the entity phase,; T3 merge; C4
contradiction detection; the wiki-dedup pass; the
re-resolve pass) emit a periodic ``librarian-heartbeat`` progress line via
`athenaeum.progress.PhaseHeartbeat`
so a stall in one of these phases is visible in the log and detectable by
a watchdog. This resolves how often (in seconds) a slow/wedged phase
emits a tick:
```
librarian:
  heartbeat_interval: 60   # seconds; <= 0 = emit every tick
```

Precedence: ``ATHENAEUM_HEARTBEAT_INTERVAL`` env, then
``librarian.heartbeat_interval`` yaml, then ``60.0`` (default). ``bool``
and non-numeric values fall through to the default. A value ``<= 0``
means "emit every tick" and returns ``0.0`` (NOT the default — 0 is a
valid, distinct configuration, unlike ``resolve_lock_timeout``'s
fail-fast collapse).

### `resolve_hold_unscreened_raw`

- **YAML path:** `librarian.hold_unscreened_raw`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.hold_unscreened_raw``.

A boolean, default ``True``; read beside ``librarian.push_after_run``. A value
that is not a boolean is a configuration error and fails the run.

**When it takes effect.** Only when at least one routing or discard rule is
configured (``sensitivity.routing.enabled`` is on, or any ``storage.routes``
rule exists). With no rule nothing is held, whatever the value, and every
commit is exactly what it was. The hold is off only when the key is set to
``false`` explicitly. A note stricter than
``privacy.labels.unlabelled`` is held whatever this value is.

**What it does.** The compile run starts with a screening phase, before its
first commit (the snapshot taken before a sync included). For every raw file
not yet screened it applies value routing, discard and declared-field rules,
writes any vault record first, replaces the raw file atomically with the
screened text, then marks it screened. Screening a screened file changes
nothing. With the hold on, no commit athenaeum makes includes a raw file that
is neither screened nor processed: the whole-directory snapshots skip it, and
the retirement snapshot commits the screened text. A file that cannot be
screened without being processed (no declared page type on an installation
that routes or discards a whole page type) is held until it has been
processed; held files are counted in the run summary (``held=`` in the ``raw-screen`` segment).
A file whose screening failed, including a failed vault write, stays
unscreened and uncommitted and is reported. With the hold off the screening
phase still runs first, but the snapshots stage raw files as before,
including one that could not be screened, and the run summary names each
(``unscreened_staged=``).

**Messages.** With the hold on and a rule configured, a notice is printed when
the rule is first loaded and by ``athenaeum storage status``: "Raw notes are
not snapshotted before they are processed. Routed or discarded values are
screened out of history and kept only in their vault, or nowhere for a
discard." With the hold off and a rule configured, and raw intake kept in a git
working tree, a warning is printed at the same two places: "librarian.hold_unscreened_raw
is off and raw intake is kept in a git working tree: routed or discarded values
can leak into that history." In either case, whenever raw intake is inside a git
working tree or the knowledge directory is not a git repository, the output also
says: "Anything else that commits or copies the knowledge directory can capture a
raw file before it is screened, and a value already committed stays in history."
``athenaeum doctor`` lists raw files that are already committed and hold a routed
or discarded value, by path and class only. It also warns about committed raw files
git could not read, and raw folders git could not list: those are not known to be
clean. A link in ``raw/`` is followed as it was committed, whatever the disk has now.

**Outside the guarantee.** Raw intake addressed to a shared store
(``raw/_stores/``) and answer files (``raw/answers/``) are not held: they are
records other installs wait for. Sources named in
``librarian.non_intake_sources`` are a tool's operational files, not intake,
and are not screened or held. Another program, or a sync client, that copies
the directory can capture a raw file before it is screened; a value already
committed stays in history (history is not rewritten). With
``storage.history: none`` the phase still rewrites raw files, since a synced
folder has no commit to wait for: the file was readable, and may have been
copied by a sync client, between being written and being screened. Text that no
recogniser and no declared field identifies is not screened.

### `resolve_intake_runtime_floor`

- **YAML path:** `librarian.intake_runtime_floor`
- **Environment variable:** `ATHENAEUM_INTAKE_RUNTIME_FLOOR`
- **CLI flag:** —
- **Default:** `0.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``librarian.intake_runtime_floor``.

Reserves a MINIMUM share of ``max_runtime`` for the intake path that
feeds C4 (auto-memory C2 cluster / C3 merge / C4 contradiction-detect /
resolve) — the phase `athenaeum.run_settings.librarian_entity_runtime_share`
 *caps* the entity phase against, but never itself
*guarantees* anything to the phases after it. needs an
honest per-contract LLM schema-mismatch rate and cannot compute one: the
resolution contract had 7 observations because the resolver made ~1 call
on the 2026-08-06 run, and the entity phase's wall-clock overrun (93.6%
of a 3944s window on 3 files) is why. This floor is the lever an operator
can arm to reserve intake a guaranteed minimum of the SAME wall-clock
window ``entity_runtime_share`` already caps the entity phase against —
`athenaeum.librarian._arm_run_deadline` combines the two by taking
the EARLIER (tighter) of the two candidate entity deadlines, so whichever
constraint binds actually wins.

**Unit (deliberate choice):** a fraction of ``max_runtime``
WALL-CLOCK, mirroring ``entity_runtime_share`` exactly — not an LLM-call
count, even though calls are the resource ultimately counts.
The nightly window itself is wall-clock, the motivating
data (entity consuming 93.6% of wall-clock while nowhere near
``max_api_calls``) is a wall-clock-shaped failure, and the entity phase
already stops independently on the run-level call ceiling
(``ctx.usage.api_calls >= ctx.max_api_calls``) regardless of this floor —
a calls-based floor would duplicate a cap that already exists. What nothing
guarantees today is that the entity phase leaves intake any WALL-CLOCK
TIME to spend its own calls in; that is exactly what this floor reserves.

DEFAULT 0.0 (OFF, AC4): arming this needs a value
chosen against measured figures ('s own review) — an operator
decision, out of scope for this issue. No seed in ``_DEFAULTS``
so the code default stays reachable. With the key unset, phase scheduling
is byte-for-byte identical to before this issue.

Only ``0 < floor < 1`` reserves anything (AC6: a non-positive or malformed
value falls through to disabled, matching `resolve_max_merge_sources`'s
own "0 disables" convention — env authoritative including a parsed zero or
negative value, via `env_number`, which WARNs on a genuinely
malformed value rather than swallowing it silently). AC7: a floor ``>= 1.0``
(reserving the WHOLE window or more) is REFUSED, not clamped — it falls
through to disabled exactly like any other out-of-range value, mirroring
`athenaeum.run_settings.librarian_entity_runtime_share`'s own
``0 < share < 1`` guard. Refusing (rather than clamping to some
less-than-1 ceiling) means a misconfigured floor can never invert the
starvation this issue fixes by starving the ENTITY phase instead — the
reserve simply does not arm, which is the same as never having set the
key.

Env ``ATHENAEUM_INTAKE_RUNTIME_FLOOR`` > yaml
``librarian.intake_runtime_floor`` > this default (``0.0``).

### `resolve_live_session_guard_enabled`

- **YAML path:** `librarian.live_session_guard`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the move-then-retire live-session guard opt-out.

Resolved from ``librarian.live_session_guard`` in ``athenaeum.yaml``.

The move-then-retire pass must not retire a memory
file while the Claude Code session that owns its scope is still live --
doing so races a session that might still amend or contradict the fact
on disk. This guard is DEFAULT-ON: only ``librarian.live_session_guard:
false`` turns it off, and the ``athenaeum run --no-live-session-guard``
CLI flag overrides to off at the call site. No seed in ``_DEFAULTS``
 -- the default lives here in code so it stays
reachable. Non-bool yaml values fall through to the default (on).

This is a deliberate, kept-configurable default: it exists so an
operator running athenaeum against a scope they KNOW has no live
session owner (for example a one-off batch import with no Claude Code
transcript ever written for that scope) can set this ``false`` to get
the pre- retire behaviour back and stop files piling up
HELD for a session that will never close. Held files are always counted
and named in the run summary and ``--dry-run`` report regardless.

### `resolve_live_session_guard_quiet_window_seconds`

- **YAML path:** `librarian.live_session_guard_quiet_window_seconds`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `1800`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the live-session guard's quiet window in seconds
from ``librarian.live_session_guard_quiet_window_seconds``.

A scope is treated as still live when one of its Claude Code transcripts
(``<projects_root>/<scope>/*.jsonl``) was modified within this many
seconds of "now" -- the fallback signal used when no session-end marker
for the scope is newer than the candidate file (see
`athenaeum.live_session_guard`). Defaults to
`DEFAULT_LIVE_SESSION_GUARD_QUIET_WINDOW_SECONDS` (30 minutes).
``bool`` (an ``int`` subclass) and non-positive/non-int yaml values fall
through to the default. No seed in ``_DEFAULTS``.

### `resolve_lock_break_stale_after`

- **YAML path:** `librarian.lock_break_stale_after`
- **Environment variable:** `ATHENAEUM_LOCK_BREAK_STALE_AFTER`
- **CLI flag:** —
- **Default:** `21600.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the age at which a stale run-lock heartbeat is reported (default 6h).

A contended `athenaeum.storage.runlock.RunLock.acquire` that finds the
holder alive but its heartbeat older than this many seconds logs a warning
that the holder is asleep, stopped or hung, and names ``--force``. It does
not break the lock. Despite its name, this setting no longer breaks
anything: a laptop that slept longer than the threshold looks exactly like a
hung run, and that run goes on writing when the laptop wakes. Only
``--force`` breaks the lock of a process that is still alive:
```
librarian:
  lock_break_stale_after: 21600   # seconds; <= 0 disables the warning
```

Precedence: ``ATHENAEUM_LOCK_BREAK_STALE_AFTER`` env, then
``librarian.lock_break_stale_after`` yaml, then ``21600.0`` (6h). ``bool``
and non-numeric values fall through to the default. A value ``<= 0``
disables this warning entirely (returns ``None``).

### `resolve_lock_heartbeat_interval`

- **YAML path:** `librarian.lock_heartbeat_interval`
- **Environment variable:** `ATHENAEUM_LOCK_HEARTBEAT_INTERVAL`
- **CLI flag:** —
- **Default:** `30.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the run lock's guaranteed background bump interval (default 30s).

`athenaeum.storage.runlock.RunLock` starts a daemon thread the moment a
lock is acquired that refreshes the lockfile's ``heartbeat`` line every
this-many seconds, independent of whatever the caller's own run loop is
doing — see that module's "Staleness contract" docstring section for the
full reasoning (this closes the gap where the ONLY bumps came from
caller-driven phase/file-boundary ticks, which could go tens of minutes
between bumps on one long phase even while fully healthy):
```
librarian:
  lock_heartbeat_interval: 30   # seconds
```

Precedence: ``ATHENAEUM_LOCK_HEARTBEAT_INTERVAL`` env, then
``librarian.lock_heartbeat_interval`` yaml, then ``30.0`` — matching
`athenaeum.storage.runlock.HEARTBEAT_INTERVAL_SECONDS`, duplicated here as a
literal rather than imported (this module stays L2 and does not import
``athenaeum.storage.runlock`` at module or function scope, mirroring how
``resolve_lock_break_stale_after``/``resolve_lock_warn_stale_after`` above
hardcode their own defaults instead of reaching into ``runlock``). ``bool``
and non-numeric values fall through to the default. Unlike
``lock_break_stale_after``/``lock_warn_stale_after`` there is no
``<= 0``-disables convention here — a non-positive value falls back to
the default instead, so a stray ``0`` in config can never silently turn
the heartbeat thread off (a live lock should always get one).

### `resolve_lock_timeout`

- **YAML path:** `librarian.lock_timeout`
- **Environment variable:** `ATHENAEUM_LOCK_TIMEOUT`
- **CLI flag:** —
- **Default:** `0.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the default run-lock wait (seconds) from env > yaml > 0.

The single-machine run lock (`athenaeum.storage.runlock`) fails fast by default
when another ``athenaeum run`` (or other mutating command) already holds
``<knowledge_root>/.athenaeum.lock``. Operators who prefer a mutating
command to WAIT rather than exit — e.g. a manual run overlapping the nightly
cron — can set a default block window:
```
librarian:
  lock_timeout: 300   # seconds; 0 = fail-fast (default)
```

Precedence: ``ATHENAEUM_LOCK_TIMEOUT`` env, then ``librarian.lock_timeout``
yaml, then the command's own default (``0``, fail-fast, except for
``athenaeum run``, which waits 3600 seconds). An explicit
``0`` in env or yaml is honoured as fail-fast. The per-command ``--wait``
flag overrides this.
No seed in ``_DEFAULTS`` so the code default stays reachable. ``bool``
and non-numeric values fall through to the command's default (3600 for
``athenaeum run``, otherwise 0); a negative value means fail-fast (0).

### `resolve_lock_warn_stale_after`

- **YAML path:** `librarian.lock_warn_stale_after`
- **Environment variable:** `ATHENAEUM_LOCK_WARN_STALE_AFTER`
- **CLI flag:** —
- **Default:** `7200.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the loud-warning staleness threshold in seconds (default 2h).

A contended `athenaeum.storage.runlock.RunLock.acquire` logs a prominent
"likely wedged" warning naming the holder once its heartbeat age exceeds
this many seconds — independent of (and typically lower than)
``lock_break_stale_after``, whose warning replaces this one past its own
threshold. Neither breaks the lock:
```
librarian:
  lock_warn_stale_after: 7200   # seconds; <= 0 disables the warning
```

Precedence: ``ATHENAEUM_LOCK_WARN_STALE_AFTER`` env, then
``librarian.lock_warn_stale_after`` yaml, then ``7200.0`` (2h). ``bool``
and non-numeric values fall through to the default. A value ``<= 0``
disables the warning entirely (returns ``None``).

### `resolve_maintenance_scan_interval_hours`

- **YAML path:** `librarian.maintenance_scan_interval_hours`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `24.0`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.maintenance_scan_interval_hours`` (default ``24``).

How often a triggered ``ingest`` tick re-runs each proposal-only
maintenance scan (name collisions, qualified names, wiki dedup, signal
mining with its dimension proposals, tier-movement proposals). A tick
skips a scan that already ran within this many hours, and records the skip
in the run summary. Page recompile follows the same interval on a tick,
though it is not proposal-only. The nightly ``run`` is not affected: it
runs every scan. ``0`` or a negative number turns the skip off, so every tick runs
every scan; a bool or a non-number resolves to the default.

### `resolve_max_api_calls`

- **YAML path:** `librarian.max_api_calls`
- **Environment variable:** `ATHENAEUM_MAX_API_CALLS`
- **CLI flag:** —
- **Default:** `800`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``librarian.max_api_calls`` -- the run-level API call cap.

A run stops starting new work once it has made this many API calls, and the
rest of the intake waits for the next run. The ``--max-api-calls`` flag, where
a command offers it, wins over this setting. Negative, non-numeric and boolean
values fall back to the default.

Precedence: environment variable ``ATHENAEUM_MAX_API_CALLS`` > yaml
``librarian.max_api_calls`` > code default (``800``).

### `resolve_max_files`

- **YAML path:** `librarian.max_files`
- **Environment variable:** `ATHENAEUM_MAX_FILES`
- **CLI flag:** —
- **Default:** `50`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``librarian.max_files`` -- the per-run intake batch size.

A run stops after processing this many files; the rest wait for the next
run. The ``--max-files`` flag, where a command offers it, wins over this
setting. Negative, non-numeric and boolean values fall back to the default.

Precedence: environment variable ``ATHENAEUM_MAX_FILES`` > yaml
``librarian.max_files`` > code default (``50``).

### `resolve_max_merge_sources`

- **YAML path:** `librarian.max_merge_sources`
- **Environment variable:** `ATHENAEUM_MAX_MERGE_SOURCES`
- **CLI flag:** —
- **Default:** `5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the resolver merge-proposal source-count cap.

The resolver's merge-proposal path (``propose_merge`` → ``_pending_merges.md``)
had no size cap, so a degenerate over-cluster — 1,600+ source memories folded
into one proposed page at ~0.33 confidence — was emitted (and re-emitted every
run) to the human queue. A merge above this many sources is by definition not
the pairwise / small-group refinement a merge proposal is for, so it is
suppressed before it reaches ``_pending_merges.md`` (neither proposed nor
escalated as a pending question).

DEFAULT 5 (active) — tightened from 25 (settled design). A merge
PROPOSAL is a pairwise / small-group refinement; a fold of more than ~5
sources is not that shape, and complete-linkage means the members of
a genuine small merge are mutually similar, so 5 sits well inside the
legitimate-merge margin while excluding the observed 1,600-1,700-source
degenerates decisively. (The pooled contradiction-cluster path that the
wider size-25 cap used to govern was retired along with the C4 detector;
this cap is specifically the merge-PROPOSAL fan-in.)
Env ``ATHENAEUM_MAX_MERGE_SOURCES`` > yaml ``librarian.max_merge_sources`` >
this default; ``0`` (or negative) disables the cap. No seed in ``_DEFAULTS``
 so the code default stays reachable. ``bool`` and non-numeric yaml
values fall through to the default.

### `resolve_merge_body_preview_chars`

- **YAML path:** `librarian.merge_body_preview_chars`
- **Environment variable:** `ATHENAEUM_MERGE_BODY_PREVIEW_CHARS`
- **CLI flag:** —
- **Default:** `2000`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the ``list_pending_merges`` draft-body preview cap.

Complements the write-path suppression in `resolve_max_merge_sources`
: that gate keeps a degenerate over-cluster from ever reaching
``_pending_merges.md``, but a single legitimate-looking proposal can still
carry an oversized ``draft_merged_body`` (the withdrawn runaway that
prompted this issue had a ~878 KB draft). The raw MCP tool returned that
body in full, unbounded, on every ``list_pending_merges`` call — this caps
it to a bounded preview by default. The full body stays retrievable via
``list_pending_merges(full_body=True)`` for a caller that actually needs it
(e.g. immediately before ``resolve_merge`` writes it to disk).

Precedence: ``ATHENAEUM_MERGE_BODY_PREVIEW_CHARS`` env > yaml
``librarian.merge_body_preview_chars`` > ``2000``. See
`_resolve_positive_int_knob` for the coercion contract (``bool`` /
non-int / ``<= 0`` values fall through to the default).

### `resolve_min_cluster_cohesion`

- **YAML path:** `librarian.min_cluster_cohesion`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `0.0`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the cluster-cohesion floor from ``librarian.min_cluster_cohesion``.

The cross-scope ``similarity`` clustering path over-clusters: single-linkage
chains a coherent source doc together with vaguely-similar operational
session-notes from many OTHER scopes into one LOW-COHESION blend page. The
floor lets the merge pass refuse to materialize such a cluster into a
durable ``wiki/auto-*.md`` page: a cluster whose ``cluster_centroid_score``
(mean intra-cluster cosine) is strictly BELOW this floor AND which spans at
least `resolve_min_cluster_cohesion_scopes` distinct origin scopes is
suppressed. Its raw members stay in place (not retired) for a coherent
cluster to pick up later.

DEFAULT 0.0 (OFF): athenaeum ships to PyPI, and the clean ~0.47 cohesion gap
is specific to one corpus -- a baked-in non-zero floor could suppress
legitimate clusters in a corpus with a different cohesion distribution.
Operators opt in via ``athenaeum.yaml``. No seed in ``_DEFAULTS`` so
the code default stays reachable. ``bool`` (an ``int`` subclass) and
non-numeric / negative yaml values fall through to 0.0 (off).

### `resolve_min_cluster_cohesion_scopes`

- **YAML path:** `librarian.min_cluster_cohesion_scopes`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `4`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the distinct-origin-scope floor for the cohesion gate.

The cohesion floor (`resolve_min_cluster_cohesion`) only suppresses a
cluster that ALSO spans at least this many distinct ``origin_scopes`` -- the
cross-scope over-cluster signature. Gating on scope count too prevents
false-suppression of a low-cohesion SINGLE-scope cluster (legitimately
diverse intake from one project) or a small 2-3 scope coherent cluster.

DEFAULT 4: observed over-clusters span 8-17 origin scopes while legitimate
auto-memory pages span 1-3, so a floor of 4 sits in the clean margin. No
seed in ``_DEFAULTS``. ``bool`` and non-int / ``< 2`` yaml values
fall through to the default.

### `resolve_min_merge_confidence`

- **YAML path:** `librarian.min_merge_confidence`
- **Environment variable:** `ATHENAEUM_MIN_MERGE_CONFIDENCE`
- **CLI flag:** —
- **Default:** `0.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the resolver merge-proposal confidence floor.

A second, opt-in gate on the merge-proposal path: a proposal whose resolver
confidence is strictly below this floor is suppressed before it reaches
``_pending_merges.md``. Complements `resolve_max_merge_sources` — the
size cap catches the degenerate over-clusters by shape, this lets an operator
additionally keep low-confidence small merges out of the human queue.

DEFAULT 0.0 (OFF): a baked-in confidence floor is a corpus-specific product
call (what confidence a human wants to review is deployment-dependent), so it
ships disabled and is opt-in via ``athenaeum.yaml`` — mirroring
`resolve_min_cluster_cohesion`. Env ``ATHENAEUM_MIN_MERGE_CONFIDENCE`` >
yaml ``librarian.min_merge_confidence`` > this default. No seed in
``_DEFAULTS``. (M1): a parsed env value is authoritative
over yaml — ``ATHENAEUM_MIN_MERGE_CONFIDENCE=0`` (or negative) disables the
floor even when yaml sets one, instead of silently falling through. A
malformed env value logs a WARNING (M2, via `env_number`) and falls
back to yaml. A ``bool`` / non-numeric / ``<= 0`` yaml value falls through
to 0.0 (off).

### `resolve_name_collision_automerge_enabled`

- **YAML path:** `librarian.name_collision_automerge`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the name-collision auto-merge opt-in. DEFAULT OFF.

Gates only the UNAMBIGUOUS-collision auto-merge branch of
`athenaeum.name_collisions.resolve_name_collisions` — with this
off (the default), every collision the nightly scan finds still writes
a proposal block to ``_pending_merges.md``, it just never self-approves.

This default is a deliberate, reasoned choice, not an oversight: was split on 2026-08-31 from the one-time destructive
repair sweep over collisions ALREADY PRESENT in the operator's live
corpus, which is — ``~operator``-gated and blocked
by this issue. Shipping auto-merge ON by default here would make the
very next nightly run perform exactly that unattended sweep, defeating
the split -> was meant to create. So the
auto-merge path is fully built and fully tested (see
`athenaeum.name_collisions` and its test suite) and ships OFF: an
operator who explicitly sets ``librarian.name_collision_automerge:
true`` gets auto-merge of the unambiguous subset only (an ambiguous
collision always queues for human review regardless of this flag), and
every auto-merge is reversible via ``git revert``/``git show`` by
construction (the same ``fold-into-existing`` write path
already made recoverable).

Precedence: yaml ``librarian.name_collision_automerge`` (a plain
``bool``) overrides the ``False`` default; anything else (missing,
non-bool) falls through to ``False``.

### `resolve_non_intake_sources`

- **YAML path:** `librarian.non_intake_sources`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `set()`
- **Precedence:** `athenaeum.yaml` > code default

Resolve `raw/<source>/` dirs excluded from entity intake, from
``librarian.non_intake_sources``.

A source directory named here is skipped WHOLE by
`athenaeum.intake.discover_raw_files` — none of its files become
entity intake. This is for a tool that writes its own OPERATIONAL
artifacts into ``raw/<source>/`` (the same tree ``remember``-authored
content uses): action logs, launchd logs, state dumps. Those match the
``*.md`` / ``*.jsonl`` glob and are not correction-batch envelopes, so
without this knob they enter ``tier2_classify`` → ``tier3_derive_actions`` as if
they were memory content, and a multi-megabyte log gets read whole and
handed to the classifier.

Generalizes the hardcoded ``source == "answers"`` skip, which stays as-is: this is a SECOND, operator-controlled
mechanism alongside it, so the next occurrence is a config change rather
than another patch to ``discover_raw_files``.

Matched against ``source_dir.name`` exactly (no globbing, no case folding
— a directory name on disk is what it is). DEFAULT-EMPTY: a fresh install
excludes nothing, so unconfigured discovery is byte-identical to
pre- behaviour. No seed in ``_DEFAULTS``.

### `resolve_operational_markers`

- **YAML path:** `librarian.operational_markers`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `[]`
- **Precedence:** `athenaeum.yaml` > code default

Resolve content markers for operational auto-memory families.

These are lower-cased substrings; the classifier requires a MULTI-SIGNAL
match (>= 2 distinct markers present) before it will drop an intake on
markers alone, so a single incidental word can never clobber a legit
architecture note. DEFAULT-EMPTY: a fresh install never classifies on
markers -- only the operator opts in via ``librarian.operational_markers``.
No seed in ``_DEFAULTS``.

### `resolve_oversize_hard_ceiling_chars`

- **YAML path:** `librarian.oversize_hard_ceiling_chars`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `40000`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.oversize_hard_ceiling_chars``.

The body size above which a page-recompile candidate is treated as
most urgent -- see `DEFAULT_OVERSIZE_HARD_CEILING_CHARS`'s own
comment for the current consumers. Same validation contract as
`resolve_page_size_threshold_chars`: must be ``>= 1`` (bool
rejected as an int subclass); anything else falls back to
`DEFAULT_OVERSIZE_HARD_CEILING_CHARS`.

### `resolve_page_flag_bytes`

- **YAML path:** `librarian.page_flag_bytes`
- **Environment variable:** `ATHENAEUM_PAGE_FLAG_BYTES`
- **CLI flag:** —
- **Default:** `16384`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the wiki-page flag-for-split size threshold in bytes.

Precedence: ``ATHENAEUM_PAGE_FLAG_BYTES`` env > ``librarian.page_flag_bytes``
yaml > ``16384``. A page over this is flagged more loudly (and logged during
``athenaeum run``) as one that should be broken into linked sub-entities.
Kept comfortably below the tier-3 merge body cap so flagging precedes any
hard merge-budget pressure. See `_resolve_positive_int_knob`.

DEPRECATED: the byte vocabulary disagrees with
the split machinery, which measures BODY chars against
``librarian.page_size_threshold_chars`` /
``librarian.oversize_hard_ceiling_chars`` and honours ``needs_split``.
Read ``athenaeum status``'s chars-based page-recompile backlog block
(``page_recompile`` in ``--json``) instead. ``athenaeum status`` no
longer prints the ``Oversized pages (warn/flag)`` line or the
``pages_warn`` / ``pages_flag`` keys; the nightly run's
log warning and ``correct-notes`` still read this knob.

### `resolve_page_recompile_auto_apply_class`

- **YAML path:** `librarian.page_recompile.auto_apply_class`
- **Environment variable:** `ATHENAEUM_PAGE_RECOMPILE_AUTO_APPLY_CLASS`
- **CLI flag:** —
- **Default:** `'structure-only'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.auto_apply_class`` (AC3, AC1).

One of `PAGE_RECOMPILE_AUTO_APPLY_CLASSES`. Same env > yaml >
default precedence and same warn-and-fall-back-to-the-default contract
as `resolve_page_recompile_mode`.

**Read AND acted on, as of **: in mode ``auto``
(`resolve_page_recompile_mode`), `athenaeum.page_recompile_nightly`
applies a plan unattended only when this resolves to ``structure-only``
AND the plan's own `athenaeum.page_recompile_plan.RecompilePlan.scope`
is `athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY` -- this
knob narrows which plans the phase MAY apply; it never widens what a
plan's own scope already permits, and a ``cross-page`` plan is queued
regardless of its value.

### `resolve_page_recompile_max_api_calls_per_run`

- **YAML path:** `librarian.page_recompile.max_api_calls_per_run`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `40`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.max_api_calls_per_run`` (AC4): how many model calls the nightly page-recompile
phase may make in one run.

Validated by `_page_recompile_budget_value`; default
`DEFAULT_PAGE_RECOMPILE_MAX_API_CALLS_PER_RUN`.

### `resolve_page_recompile_max_auto_applies_per_run`

- **YAML path:** `librarian.page_recompile.max_auto_applies_per_run`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `3`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.max_auto_applies_per_run`` (AC5): how many plans the nightly phase may APPLY
unattended in one run, in mode ``auto``.

A structure-only plan that would otherwise auto-apply but finds this
bound already spent in the current run is neither applied nor queued
(`athenaeum.page_recompile_plan.SCOPE_STRUCTURE_ONLY` plans under
``auto_apply_class: structure-only`` are never queued, by the same
reasoning `resolve_page_recompile_auto_apply_class` gives) -- it
waits for a later run, when the bound resets.

Validated by `_page_recompile_budget_value`; default
`DEFAULT_PAGE_RECOMPILE_MAX_AUTO_APPLIES_PER_RUN`.

### `resolve_page_recompile_max_input_chars_per_run`

- **YAML path:** `librarian.page_recompile.max_input_chars_per_run`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `200000`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.max_input_chars_per_run`` (AC4): the per-run total of candidate page-body characters
the phase may plan over.

Checked BEFORE each page's first model call, against that page's own
body size, so it is a real pre-spend gate rather than an after-the-fact
report. A page that does not fit the remaining allowance is counted
``skipped_budget`` and costs nothing.

Validated by `_page_recompile_budget_value`; default
`DEFAULT_PAGE_RECOMPILE_MAX_INPUT_CHARS_PER_RUN`.

### `resolve_page_recompile_max_open_items`

- **YAML path:** `librarian.page_recompile.max_open_items`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `5`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.max_open_items`` (AC4).

Validated by `_page_recompile_budget_value`; default
`DEFAULT_PAGE_RECOMPILE_MAX_OPEN_ITEMS`.

### `resolve_page_recompile_max_pages_per_run`

- **YAML path:** `librarian.page_recompile.max_pages_per_run`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `3`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.max_pages_per_run`` (AC4): how many pages the nightly phase may PLAN in one
run once no candidate is over the hard ceiling.

Validated by `_page_recompile_budget_value`; default
`DEFAULT_PAGE_RECOMPILE_MAX_PAGES_PER_RUN`.

### `resolve_page_recompile_min_parent_chars`

- **YAML path:** `librarian.page_recompile.min_parent_chars`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `200`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.min_parent_chars`` (AC3).

Only a yaml layer (no ``ATHENAEUM_*`` env override) — this is a per-corpus
editorial judgement call, not a cost/behavior toggle an operator needs to
flip from a shell one-off. Must be a non-negative, non-bool int; anything
else (missing key/section, wrong type, negative) falls back to
`DEFAULT_PAGE_RECOMPILE_MIN_PARENT_CHARS`.

### `resolve_page_recompile_mode`

- **YAML path:** `librarian.page_recompile.mode`
- **Environment variable:** `ATHENAEUM_PAGE_RECOMPILE_MODE`
- **CLI flag:** —
- **Default:** `'auto'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.mode`` (AC2,
 AC1).

One of `PAGE_RECOMPILE_MODES`. Env
``ATHENAEUM_PAGE_RECOMPILE_MODE`` > yaml
``librarian.page_recompile.mode`` > default
`DEFAULT_PAGE_RECOMPILE_MODE`.

**An unknown value falls back to the default and logs a WARNING** (the
AC asks for exactly this). Deliberately not a hard error: a typo in one
optional key must not take the whole nightly run down. The fallback is
the DEFAULT mode, not necessarily the most conservative one -- as of
 that is ``auto``, which the operator ruling on
 made the safe-by-construction choice: it only ever writes
a ``structure-only`` plan that passed every validation, and every write
is reversible with ``athenaeum recompile undo``. Case- and
whitespace-insensitive, so ``Queue`` and `` queue `` resolve rather than
warning.

### `resolve_page_recompile_never_auto_types`

- **YAML path:** `librarian.page_recompile.never_auto_types`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `()`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.never_auto_types`` (AC8): page ``type:`` values (`athenaeum.models.resolve_page_type`)
whose plans always go to the queue, never the unattended applier,
regardless of ``mode``/``auto_apply_class`` or the plan's own scope.

Yaml only, like `resolve_model_rates` and
`resolve_storage_routes` -- a whole list of operator-named
types is not the single scalar the ``ATHENAEUM_*`` env convention fits.
A non-list value, or a non-dict ``page_recompile`` section, resolves to
`DEFAULT_PAGE_RECOMPILE_NEVER_AUTO_TYPES`; a non-string or blank
entry within an otherwise-valid list is dropped rather than rejecting
the whole list, the same per-entry tolerance
`resolve_storage_routes` already applies to its own list values.

### `resolve_page_recompile_opening_max_pages_per_run`

- **YAML path:** `librarian.page_recompile.opening_max_pages_per_run`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `10`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.opening_max_pages_per_run`` (AC4): the per-run page budget used while ANY candidate is
over the hard ceiling.

Validated by `_page_recompile_budget_value`; default
`DEFAULT_PAGE_RECOMPILE_OPENING_MAX_PAGES_PER_RUN`. Once no
over-ceiling candidate remains, the steady
`resolve_page_recompile_max_pages_per_run` applies instead -- the
switch is a property of the corpus, not a second knob.

### `resolve_page_recompile_rejoin_fraction`

- **YAML path:** `librarian.page_recompile.rejoin_fraction`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `0.5`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_recompile.rejoin_fraction`` (AC12).

Only a yaml layer, same rationale as
`resolve_page_recompile_min_parent_chars`. Must be a positive,
non-bool number ``<= 1.0``; anything else falls back to
`DEFAULT_PAGE_RECOMPILE_REJOIN_FRACTION`.

### `resolve_page_size_threshold_chars`

- **YAML path:** `librarian.page_size_threshold_chars`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `10000`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.page_size_threshold_chars``.

Mirrors `athenaeum.tiers.resolve_mention_density_min_occurrences`'s
validation contract exactly: must be ``>= 1`` (bool rejected as an int
subclass, so ``page_size_threshold_chars: yes`` in yaml cannot silently
become a threshold of 1); non-numeric, non-positive, missing, or bool
values fall back to `DEFAULT_PAGE_SIZE_THRESHOLD_CHARS`.

### `resolve_page_warn_bytes`

- **YAML path:** `librarian.page_warn_bytes`
- **Environment variable:** `ATHENAEUM_PAGE_WARN_BYTES`
- **CLI flag:** —
- **Default:** `8192`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the wiki-page soft-warn size threshold in bytes.

Precedence: ``ATHENAEUM_PAGE_WARN_BYTES`` env > ``librarian.page_warn_bytes``
yaml > ``8192``. A page whose UTF-8 size (frontmatter + body) exceeds this
is surfaced in ``status`` as a warn-level oversized page — a nudge to split,
never a block. See `_resolve_positive_int_knob` for the coercion
contract.

DEPRECATED: the byte vocabulary disagrees with
the split machinery, which measures BODY chars against
``librarian.page_size_threshold_chars`` /
``librarian.oversize_hard_ceiling_chars`` and honours ``needs_split``.
Read ``athenaeum status``'s chars-based page-recompile backlog block
(``page_recompile`` in ``--json``) instead. ``athenaeum status`` no
longer prints the ``Oversized pages (warn/flag)`` line or the
``pages_warn`` / ``pages_flag`` keys; the nightly run's
log warning and ``correct-notes`` still read this knob.

### `resolve_pre_entity_runtime_share`

- **YAML path:** `librarian.pre_entity_runtime_share`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `0.3`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.pre_entity_runtime_share`` (default ``0.3``).

The most of ``max_runtime`` that the phases ahead of the entity tier (the
shape-rule and field-correction passes, and the opted-in name-collision
auto-merge) may spend TOGETHER, counted from the moment the run deadline
starts.
Their own shares (``librarian.shape_rules.runtime_share``,
``librarian.corrections.runtime_share``) still apply, but neither can run
past this limit, so the entity tier always starts with most of the run
left whatever those shares are set to. An ``ingest`` that found no new
or changed raw file has nothing to compile and is not held to it.

Only ``0 < share < 1`` is usable; anything else (a bool, a non-number, a
value outside the range) resolves to the default, because there is no
setting under which compiling the backlog may be starved.

### `resolve_preserved_log_adapter`

- **YAML path:** `librarian.preserved_log_adapter`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the preserved-log routing adapter from
``librarian.preserved_log_adapter``.

Names a registered ``storage.adapters.<name>`` (see
`athenaeum.storage`) that the `preserve` disposition
(`athenaeum.rules`) should route through INSTEAD of the local,
in-repo area `resolve_preserved_log_dir` names — the seam that lets
a preserved log land outside the knowledge git repo (a different
filesystem, a mounted corpus, an operator-defined adapter whose
``surface_root`` is absolute), which ``preserved_log_dir`` structurally
cannot do. When both keys are set, the adapter wins and the rules engine
logs a warning that it shadows ``preserved_log_dir`` — see
`athenaeum.rules`'s `preserve` branch.

This resolver only reads the operator's raw string; it does **not**
validate that the named adapter actually exists — that check belongs to
`athenaeum.storage` (`athenaeum.storage.available_adapters`),
which this L2 config module must not import (it would cycle back:
``storage.py`` already imports ``config.py`` to resolve its own adapter
definitions). The caller resolving an unknown adapter name raises
`athenaeum.storage.StorageConfigError` loudly rather than
silently falling back to the local directory.

Returns ``None`` when unset or blank — DEFAULT-NONE, matching
`resolve_preserved_log_dir`: a fresh install has no adapter
override configured. No seed in ``_DEFAULTS``.

### `resolve_preserved_log_dir`

- **YAML path:** `librarian.preserved_log_dir`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the preserved-log area from ``librarian.preserved_log_dir``.

A **preserved log is a source document, not intake.** The operator names a
folder under the knowledge root here — e.g. ``preserved_log_dir: logs`` —
and declares that its contents are artifacts to be kept whole, referenced
as provenance, and never compiled into wiki prose. The `preserve`
disposition (`athenaeum.rules`) MOVES a matching raw file into it.

Why a directory OUTSIDE ``raw/`` rather than another flag on a file that
stays put. `retain` already covers "mark it exempt where it
lies", and that is the weaker guarantee: the file remains in the intake
tree, so every future mechanism that walks ``raw/`` must remember to
consult the exempt manifest, and a manifest that fails open (by design —
see `athenaeum.compiled_exempt`) silently re-offers it. Moving the
file makes the guarantee structural instead of advisory: a preserved log
is not skipped by discovery, it is *not discoverable*, because
`athenaeum.intake.discover_raw_files` only ever walks ``raw/``.

Returns the operator's value as a **relative POSIX path string**, or
``None`` when unset or unusable. Rejected (with a ``log.warning``, never a
raise — an unusable value must not take the nightly run down): an absolute
path, and any value escaping the knowledge root via ``..``.

This key is deliberately scoped to the LOCAL, in-repo case only — an
operator who needs a preserved artifact to land outside the knowledge
root uses ``librarian.preserved_log_adapter`` instead (see
`resolve_preserved_log_adapter`), which routes
through a registered `athenaeum.storage` adapter whose resolved root
may be absolute. Before the absolute/escaping rejection here was
reasoned as a blanket prohibition — "outside the repo it is neither
versioned nor recoverable" — but S3 replaced the old
``.git``-existence gate with a declared, per-store
``Store.capabilities.versioned``/recoverability capability that a
non-git surface can satisfy on its own terms. "Outside the repo" is
therefore no longer categorically unrecoverable, it is a property of
whichever store an artifact is routed through — checked there, not
assumed impossible here. This resolver still refuses an absolute or
escaping value, but now simply because THIS key's contract is "a
directory under the knowledge root": a scoping rule, not a
recoverability argument.

DEFAULT-NONE: a fresh install has no preserved area, so a `preserve` rule
is inert until an operator configures one (the feature is opt-in twice
over — the area AND a rule). No seed in ``_DEFAULTS``.

### `resolve_pull_before_run`

- **YAML path:** `librarian.pull_before_run`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the pre-run ``git pull`` opt-in.

Symmetric to `resolve_push_after_run`: with
``librarian.pull_before_run: true`` (or the ``athenaeum run --pull`` CLI
override), the librarian invokes ``git pull --ff-only --autostash`` on
the knowledge repo BEFORE the run starts, so the run compiles against
origin's latest instead of a possibly-stale local checkout. Default OFF:
a fresh install must never side-effect an operator's git remote, and
athenaeum itself handles no credentials — pulls (like pushes) rely
entirely on the operator's ambient git auth (credential helper / SSH).

There is no shipped nightly cron wrapper in this repo, so pull and push
both stay independently opt-in via yaml/CLI rather than being bundled
into an assumed scheduler script. An operator wanting full bidirectional
sync sets both ``pull_before_run: true`` and ``push_after_run: true`` in
``athenaeum.yaml``. Non-bool yaml values fall through to the default
(off).

### `resolve_push_after_run`

- **YAML path:** `librarian.push_after_run`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the post-run ``git push`` opt-in.

Closes the move-then-retire recovery gap: a scheduled nightly ``athenaeum
run`` commits locally but, without this opt-in, never pushes — so the
git-only retired-raw recovery story only holds on the machine that ran
the librarian. With ``librarian.push_after_run: true`` (or the
``athenaeum run --push`` CLI override), the librarian invokes ``git push``
after a successful run that produced at least one commit, using the
operator's ambient git credentials. Default OFF: no push without explicit
opt-in, and athenaeum itself handles no tokens/secrets. No seed in
``_DEFAULTS``. Non-bool yaml values fall through to off.

### `resolve_push_branch`

- **YAML path:** `librarian.push_branch`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the post-run push branch from ``librarian.push_branch``.

Returns ``None`` when unset (the librarian will push the knowledge repo's
current branch, which is what nightly schedulers expect). A non-string
or empty yaml value also returns ``None``.

### `resolve_push_remote`

- **YAML path:** `librarian.push_remote`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'origin'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the post-run push remote from ``librarian.push_remote``.

Defaults to ``origin`` — the conventional name the knowledge repo's
remote will carry on every operator we ship to. A non-string or empty
yaml value falls through to the default.

### `resolve_quarantine_bound_relax_factor`

- **YAML path:** `librarian.quarantine_bound_relax_factor`
- **Environment variable:** `ATHENAEUM_QUARANTINE_BOUND_RELAX_FACTOR`
- **CLI flag:** —
- **Default:** `1.5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-retry relaxation of the LLM-call and wall-clock bounds.

Precedence: ``ATHENAEUM_QUARANTINE_BOUND_RELAX_FACTOR`` env >
``librarian.quarantine_bound_relax_factor`` yaml > ``1.5``. A file on its
``n``-th retry (``n`` = tripped attempts so far) is allowed
``factor ** n`` times its normal LLM-call and wall-clock bound. Must be
``>= 1.0``; anything lower, non-numeric or ``bool`` falls through.

### `resolve_quarantine_max_attempts`

- **YAML path:** `librarian.quarantine_max_attempts`
- **Environment variable:** `ATHENAEUM_QUARANTINE_MAX_ATTEMPTS`
- **CLI flag:** —
- **Default:** `3`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve how many tripped attempts precede a human-parked quarantine.

Precedence: ``ATHENAEUM_QUARANTINE_MAX_ATTEMPTS`` env >
``librarian.quarantine_max_attempts`` yaml > ``3``. A raw file that trips
its LLM-call or wall-clock bound is retried on the backoff schedule of
`resolve_quarantine_retry_delays_days`, each retry with the bound
relaxed one step, and is only quarantined for a human after this many
tripped attempts. ``1`` restores the old park-on-first-trip behaviour. The
byte-size bound is deterministic and keeps the plain
``librarian.quarantine_threshold`` consecutive-run rule. See
`_resolve_positive_int_knob` for the coercion contract.

### `resolve_quarantine_retry_delays_days`

- **YAML path:** `librarian.quarantine_retry_delays_days`
- **Environment variable:** `ATHENAEUM_QUARANTINE_RETRY_DELAYS_DAYS`
- **CLI flag:** —
- **Default:** `[3, 4]`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the days to wait after each tripped attempt.

Precedence: ``ATHENAEUM_QUARANTINE_RETRY_DELAYS_DAYS`` env (comma-separated
ints) > ``librarian.quarantine_retry_delays_days`` yaml (list of ints) >
``[3, 4]``. Entry ``i`` is the wait after tripped attempt ``i + 1`` before
the next attempt; the last entry repeats when
``quarantine_max_attempts`` needs more. The default spreads the default 3
attempts over seven days. During the wait the file stays in ``raw/`` and is
skipped by the entity phase without spending an LLM call. Invalid entries
(non-int, bool, ``< 0``) make the whole value fall through.

### `resolve_quiesce_max_hours`

- **YAML path:** `librarian.quiesce.max_hours`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `6`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the quiesce sentinel's maximum ``--for`` duration in hours
(default 6) from ``librarian.quiesce.max_hours``.

``athenaeum quiesce --for <duration>`` (`athenaeum.quiesce`) rejects
a request whose duration exceeds this many hours — see
`athenaeum.quiesce.write_quiesce`, which raises
``athenaeum.quiesce.QuiesceDurationExceeded`` rather than silently
clamping. Like `resolve_reasoning_trigger_nightly_backstop_hours`,
this resolver is always ON — there is no "unset means unlimited" escape
hatch, because an unbounded quiesce window would let one crashed lane's
forgotten sentinel silently pause the scheduler forever, exactly the
``launchctl bootout`` fragility replaces. ``bool``
and non-positive / non-int values fall through to the default.

### `resolve_raw_file_llm_calls_chunk_chars`

- **YAML path:** `librarian.raw_file_llm_calls_chunk_chars`
- **Environment variable:** `ATHENAEUM_RAW_FILE_LLM_CALLS_CHUNK_CHARS`
- **CLI flag:** —
- **Default:** `2000`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the size step of the size-aware per-file LLM-call bound.

Precedence: ``ATHENAEUM_RAW_FILE_LLM_CALLS_CHUNK_CHARS`` env >
``librarian.raw_file_llm_calls_chunk_chars`` yaml > ``2000``. The per-file
LLM-call bound is a SIZE proxy, not a failure signal: a large multi-entity
retro legitimately spends more calls than a one-line note. The effective
bound for a file is ``base + (len(content) // chunk_chars) *
raw_file_llm_calls_per_chunk``, where ``base`` is
``librarian.raw_file_max_api_calls_by_source[<source>]`` when that source is
listed, else ``raw_file_max_api_calls`` (see
`resolve_raw_file_max_api_calls`). Each retry of a quarantined file
then relaxes the result by ``librarian.quarantine_bound_relax_factor`` (see
`resolve_quarantine_bound_relax_factor`). See
`_resolve_positive_int_knob` for the coercion contract.

### `resolve_raw_file_llm_calls_per_chunk`

- **YAML path:** `librarian.raw_file_llm_calls_per_chunk`
- **Environment variable:** `ATHENAEUM_RAW_FILE_LLM_CALLS_PER_CHUNK`
- **CLI flag:** —
- **Default:** `1`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the LLM calls allowed per size step.

Precedence: ``ATHENAEUM_RAW_FILE_LLM_CALLS_PER_CHUNK`` env >
``librarian.raw_file_llm_calls_per_chunk`` yaml > ``1``. The call allowance
added to the per-file bound for every
``librarian.raw_file_llm_calls_chunk_chars`` characters of raw content; see
`resolve_raw_file_llm_calls_chunk_chars` for the formula. To switch
the size scaling off, set ``raw_file_llm_calls_chunk_chars`` very large.
See `_resolve_positive_int_knob` for the coercion contract.

### `resolve_raw_file_max_api_calls`

- **YAML path:** `librarian.raw_file_max_api_calls`
- **Environment variable:** `ATHENAEUM_RAW_FILE_MAX_API_CALLS`
- **CLI flag:** —
- **Default:** `60`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-raw-file LLM-call bound (recalibrated).

Precedence: ``ATHENAEUM_RAW_FILE_MAX_API_CALLS`` env >
``librarian.raw_file_max_api_calls`` yaml > ``60``. Checked
INCREMENTALLY by `athenaeum.tiers.tier3_derive_actions`, after each
entity action a raw file drives, against the running count of LLM calls
THAT ONE FILE has consumed so far (``usage.api_calls`` before the file
started vs. now) — see `athenaeum.models.RawFileOverBudgetError`'s
docstring for why the check moved from "once, after the whole file" to
"after every action".

The original ``8`` default assumed an ordinary file costs roughly 1-3
calls (tier-2 classify plus one tier-3 action or two). Measured reality
on the live deployment (2026-08-15/16 nightly logs, api provider) put an
ordinary file at **20-46 calls** — un-batched ``tier3_derive_actions`` spends one
call per entity action, and a file with several entities easily clears a
dozen — so ``8`` sat 3-6x below the median file and rejected normal
input rather than catching loopers. ``60`` covers the measured
distribution with headroom while still catching a file whose action set
genuinely loops. See `_resolve_positive_int_knob` for the coercion
contract.

### `resolve_raw_file_max_api_calls_by_source`

- **YAML path:** `librarian.raw_file_max_api_calls_by_source`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the per-source base LLM-call bound overrides.

Precedence: ``librarian.raw_file_max_api_calls_by_source`` yaml > empty
(no env var; a mapping does not fit one). A ``source: calls`` mapping, for
example ``{retros: 120}``: a raw file from a listed source uses that value
as the BASE of its size-aware LLM-call bound instead of
``raw_file_max_api_calls``. Entries that are not a positive int (``bool``,
zero, negative, non-numeric) are dropped individually.

### `resolve_raw_file_max_bytes`

- **YAML path:** `librarian.raw_file_max_bytes`
- **Environment variable:** `ATHENAEUM_RAW_FILE_MAX_BYTES`
- **CLI flag:** —
- **Default:** `5242880`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-raw-file byte bound in bytes.

Precedence: ``ATHENAEUM_RAW_FILE_MAX_BYTES`` env > ``librarian.raw_file_max_bytes``
yaml > ``5242880`` (5 MiB). Enforced by `athenaeum.models.RawFile.content`
— a raw intake file over this is refused BEFORE it is read into memory or
handed to the classifier (`athenaeum.models.RawFileTooLargeError`).
The default sits comfortably below the 9.7MB dry-run artifact that
motivated this bound (it accounted for 93% of timed entity-phase LLM
calls for roughly three months) while staying generous for a legitimately
large note or document dump — ordinary `remember`-authored intake is KB-
sized. See `_resolve_positive_int_knob` for the coercion contract.

### `resolve_raw_file_max_runtime_seconds`

- **YAML path:** `librarian.raw_file_max_runtime_seconds`
- **Environment variable:** `ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS`
- **CLI flag:** —
- **Default:** `900`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-raw-file wall-clock bound, in seconds.

, recalibrated.

Precedence: ``ATHENAEUM_RAW_FILE_MAX_RUNTIME_SECONDS`` env >
``librarian.raw_file_max_runtime_seconds`` yaml > ``900``. Checked
alongside `resolve_raw_file_max_api_calls`, incrementally, after
each entity action — the wall-clock spent inside ONE file's processing
so far, compared against this bound.

The original ``120`` default assumed a single file's tier-2/tier-3
round trip(s) stayed well under it. Measured reality on the live
deployment (2026-08-15/16 nightly logs, api provider) put an ordinary
file at **300-690 seconds** — in line with the same un-batched
per-action call pattern that drove the call-count recalibration above —
so ``120`` rejected normal input long before it caught anything
pathological. ``900`` covers the measured distribution with headroom
while still catching a file that genuinely hangs or loops. See
`_resolve_positive_int_knob` for the coercion contract.

### `resolve_raw_retention_max_file_bytes`

- **YAML path:** `librarian.raw_retention.max_file_bytes`
- **Environment variable:** `ATHENAEUM_RAW_RETENTION_MAX_FILE_BYTES`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-file raw-intake size ceiling in bytes
from ``librarian.raw_retention.max_file_bytes``.

A single file anywhere under `raw/<source>/` at or above this many bytes
is reported as an oversize file (`raw-oversize-file`, see
`athenaeum.intake.check_raw_retention`) — the file is never
blocked, moved, or exempted, only named in the run summary. ``None``
(the default — key unset) DISABLES this check entirely, matching a
fresh install imposing no limit.

Precedence: ``ATHENAEUM_RAW_RETENTION_MAX_FILE_BYTES`` env >
``librarian.raw_retention.max_file_bytes`` yaml > disabled. A malformed
env value WARNs and falls through (see `env_number`); ``bool``
(an ``int`` subclass) and non-int / non-positive values — env OR yaml —
fall through to disabled, same as an unset key.

### `resolve_raw_retention_max_source_bytes`

- **YAML path:** `librarian.raw_retention.max_source_bytes`
- **Environment variable:** `ATHENAEUM_RAW_RETENTION_MAX_SOURCE_BYTES`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-source aggregate raw-intake size ceiling in bytes
 from ``librarian.raw_retention.max_source_bytes``.

The SUM of every file's on-disk size anywhere under one
`raw/<source>/` tree, at or above this many bytes, is reported as an
oversize source (`raw-oversize-source`, see
`athenaeum.intake.check_raw_retention`) — nothing is blocked,
moved, or exempted. This is the dimension a per-file-only limit cannot
substitute for: it is what catches many individually-small files
aggregating past a ceiling (the corpus that motivated this issue was
943 MB across 2,247 files, ~420 KB average — a per-file threshold sized
for git hygiene would not have fired on a single one of them).
``None`` (the default — key unset) DISABLES this check entirely.

Precedence: ``ATHENAEUM_RAW_RETENTION_MAX_SOURCE_BYTES`` env >
``librarian.raw_retention.max_source_bytes`` yaml > disabled. Same
malformed-env / bool-rejection / non-positive-falls-through-to-disabled
contract as `resolve_raw_retention_max_file_bytes`.

### `resolve_reasoning_tier_auditing_enabled`

- **YAML path:** `librarian.reasoning_tier_auditing_enabled`
- **Environment variable:** `ATHENAEUM_REASONING_TIER_AUDITING_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the T1 reasoning-tier screen's opt-in. DEFAULT OFF.

**Re-read as T1-ONLY as of.** Before this single
key gated BOTH the harmless T1 screen (reject-or-pass-up, no write
authority) and T2's UNREVIEWED AUTO-APPLY (safe-class merges written to
the wiki with no human review) together — one key arming two very
different blast radii. split them: this key now gates ONLY

- the T1 reasoning screen in the merge path
 (`athenaeum.merge.merge_clusters_to_wiki`) — a confident T1 reject
 drops a merge proposal before it reaches the human queue.

T2's auto-apply authority now requires its OWN, separate, explicit
opt-in — see `resolve_reasoning_tier_t2_auto_apply_enabled`, which
defaults OFF independent of this key's value (AC3). The
calibration display surface (``athenaeum calibration summary`` / the
``calibration_summary`` MCP tool) checks BOTH keys via
`resolve_reasoning_tier_any_screen_enabled`, not this function
alone, so it stays accurate for a (T1 off, T2 on) config too.

**Migration note for an existing config (AC4/AC5):** a
config that already sets ``librarian.reasoning_tier_auditing_enabled:
true`` keeps its T1 screen exactly as before, but as of this change no
longer also arms T2's auto-apply — T2 now requires the new key below to
be set as well. This is a change in what the EXISTING key's value means,
and it changes it in the safe direction only: it can only ever REMOVE
auto-apply authority an old config previously had, never grant new
authority a config didn't already have. To restore the exact
pre- combined behavior, add ONE line:
``librarian.reasoning_tier_t2_auto_apply_enabled: true``. See
``docs/reference/configuration.md``'s "Reasoning-tier screening" section for the
full migration story.

Env ``ATHENAEUM_REASONING_TIER_AUDITING_ENABLED`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``librarian.reasoning_tier_auditing_enabled`` >
default ``False``. No seed in ``_DEFAULTS``. Default OFF is
deliberate: wiring the T1 screen changes what reaches the human merge
queue, so it stays opt-in until an operator turns it on — production merge
behavior is byte-identical to today until then. Non-bool yaml values and
unrecognized env strings log a warning and fall through to the next source.

### `resolve_reasoning_tier_t2_auto_apply_enabled`

- **YAML path:** `librarian.reasoning_tier_t2_auto_apply_enabled`
- **Environment variable:** `ATHENAEUM_REASONING_TIER_T2_AUTO_APPLY_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve T2's unreviewed-auto-apply opt-in. DEFAULT OFF.

Split out of `resolve_reasoning_tier_auditing_enabled`: T1 (a harmless reject-or-pass-up screen with no write
authority) and T2 (which can auto-apply a safe-class merge into the wiki
with NO human review, via ``merge_resolution.resolve_merge(...,
auto_applied=True)``) used to share one flag. This key is T2's OWN,
independent opt-in — resolved separately from, and NOT implied by,
`resolve_reasoning_tier_auditing_enabled` (T1's key). A config can
set either key alone, both, or neither; T1 being on does not turn T2 on,
and T2 being on does not require T1 (see
`athenaeum.merge.merge_clusters_to_wiki` — T2's screen call is
gated by this value directly, exactly as T1's is gated by its own).

Env ``ATHENAEUM_REASONING_TIER_T2_AUTO_APPLY_ENABLED``
(``1``/``true``/``yes``/``on``, case-insensitive) > yaml
``librarian.reasoning_tier_t2_auto_apply_enabled`` > default ``False``.
No seed in ``_DEFAULTS``. **Default OFF regardless of
the T1 key's value (AC3)** — an operator who already
has ``reasoning_tier_auditing_enabled: true`` in a live config does NOT
get T2 auto-apply for free; it must be armed explicitly. Non-bool yaml
values and unrecognized env strings log a warning and fall through to the next source.

### `resolve_reasoning_trigger_backlog_bytes`

- **YAML path:** `librarian.reasoning_triggers.backlog_bytes`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the backlog-depth-by-byte-count trigger threshold
from ``librarian.reasoning_triggers.backlog_bytes``.

``M bytes`` is the LITERAL on-disk size of pending raw intake (sum of
`athenaeum.intake.discover_raw_files`'s files' ``stat.st_size``,
via `athenaeum.intake.discover_raw_backlog_bytes`) — not a cost or
token estimate. When the backlog reaches or exceeds this many bytes, the
backlog-depth trigger fires (see `athenaeum.reasoning_triggers`).
``None`` (the default — key unset) DISABLES this trigger entirely.
``bool`` and non-positive / non-int values fall through to disabled, same
as an unset key.

### `resolve_reasoning_trigger_backlog_files`

- **YAML path:** `librarian.reasoning_triggers.backlog_files`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the backlog-depth-by-file-count trigger threshold
from ``librarian.reasoning_triggers.backlog_files``.

When the pending-reasoning raw-intake backlog (`athenaeum.intake.
discover_raw_files`) reaches or exceeds this many files, the backlog-depth
trigger fires (see `athenaeum.reasoning_triggers`). ``None`` (the
default — key unset) DISABLES this trigger entirely; it never fires on
file count. ``bool`` and non-positive / non-int values fall through to
disabled, same as an unset key.

### `resolve_reasoning_trigger_interval_hours`

- **YAML path:** `librarian.reasoning_triggers.interval_hours`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the elapsed-interval trigger threshold in hours
from ``librarian.reasoning_triggers.interval_hours``.

When at least this many hours have elapsed since the last completed
triggered reasoning run (see `athenaeum.reasoning_triggers` and the
reasoning-trigger last-run stamp), the interval trigger fires regardless
of backlog depth — so a quiet night still gets a bounded, incremental
look rather than going dark until the nightly backstop. ``None`` (the
default — key unset) DISABLES this trigger entirely. ``bool`` and
non-positive / non-int values fall through to disabled, same as an unset
key.

### `resolve_reasoning_trigger_nightly_backstop_hours`

- **YAML path:** `librarian.reasoning_triggers.nightly_backstop_hours`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `24`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the nightly-backstop trigger threshold in hours (default 24) from ``librarian.reasoning_triggers.nightly_backstop_hours``.

Unlike the other three reasoning triggers, the backstop is always ON —
tying reasoning to a single nightly window is exactly the failure mode
 removes (a bad night goes invisible for 24h). The backstop fires
when at least this many hours have elapsed since the last completed
triggered reasoning run AND no other trigger fired this evaluation (see
`athenaeum.reasoning_triggers`) — it is the demoted fallback, not the
primary path. ``bool`` and non-positive / non-int values fall through to
the default.

### `resolve_receipt_anchor_adapters`

- **YAML path:** `librarian.receipt_anchor.adapters`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `['local-clock']`
- **Precedence:** `athenaeum.yaml` > code default

Resolve which anchoring adapters the nightly anchoring path
 should submit to. DEFAULT
``["local-clock"]``.

``librarian.receipt_anchor.adapters`` must be a non-empty list drawn
from `RECEIPT_ANCHOR_ADAPTERS`; any other value, or an unknown
entry, raises `ReceiptAnchorConfigError` rather than silently
dropping it (mirrors `resolve_receipt_sealer`'s "never falls back
to off" discipline). ``"local-clock"`` — the mandatory fallback — is
ALWAYS present in the returned list: appended if the operator's own
list omitted it, kept in its given position otherwise. Duplicate
entries collapse to one. yaml only, no env override.

### `resolve_receipt_anchor_ots_block_source`

- **YAML path:** `librarian.receipt_anchor.ots_block_source`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'https://blockstream.info/api'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the Esplora-compatible block explorer the nightly anchoring
path's full Bitcoin verification reads. DEFAULT
the public block explorer
(`DEFAULT_RECEIPT_ANCHOR_OTS_BLOCK_SOURCE`).

``librarian.receipt_anchor.ots_block_source`` — ``"offline"`` is a
valid value here too, the same sentinel the witness package recognizes
(no network access at all). yaml only, no env override.

### `resolve_receipt_anchor_ots_calendars`

- **YAML path:** `librarian.receipt_anchor.ots_calendars`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `['https://a.pool.opentimestamps.org', 'https://b.pool.opentimestamps.org', 'https://a.pool.eternitywall.com']`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the OpenTimestamps calendar URLs the nightly anchoring path
 submits to. DEFAULT the three
public pools (`DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS`).

``librarian.receipt_anchor.ots_calendars`` must be a non-empty list of
non-empty strings; any other shape raises
`ReceiptAnchorConfigError`. yaml only, no env override — an
operator who wants a per-invocation override uses the
``athenaeum-witness anchor`` command's own flags directly.

### `resolve_receipt_anchor_timeout_seconds`

- **YAML path:** `librarian.receipt_anchor.timeout_seconds`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `10.0`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the per-adapter network timeout, in seconds, for the
nightly anchoring path. DEFAULT ``10``.

``librarian.receipt_anchor.timeout_seconds``. yaml only, no env
override. Any positive int or float is accepted; anything else
(including a non-positive value, or a bool — ``bool`` is an ``int``
subclass in Python, so it is rejected explicitly rather than silently
accepted as ``0``/``1`` seconds) falls back to the default rather than
raising — a malformed timeout is a nuisance, not a security knob,
unlike ``adapters`` above.

### `resolve_receipt_sealer`

- **YAML path:** `librarian.receipt_sealer`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'noop'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve which receipt sealer to use. DEFAULT ``"noop"``.

``librarian.receipt_sealer`` selects the
`athenaeum.transcript_receipts.Sealer`
`athenaeum.receipt_sealers.select_sealer` builds: ``noop`` (the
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
raises `ReceiptSealerConfigError`; it never falls back to off.

### `resolve_receipt_signing_key_provider`

- **YAML path:** `librarian.receipt_signing.key_provider`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'onepassword'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve where the receipt signing key lives.

``librarian.receipt_signing.key_provider`` names the adapter behind
`athenaeum.receipt_sealers.SigningKeyProvider`. One adapter today,
``onepassword`` (a 1Password service account reading an ``op://``
reference through the ``op`` CLI), which is therefore also the default.

Key placement is an adapter seam by operator ruling: a hardware key or a
KMS becomes a NEW value here with its own provider class, never a branch
inside the 1Password one. An unknown value raises
`ReceiptSealerConfigError`.

### `resolve_receipt_signing_op_reference`

- **YAML path:** `librarian.receipt_signing.op_reference`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `''`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the private-key ``op://`` reference.

``librarian.receipt_signing.op_reference`` is read with ``op read`` by the
1Password provider, inside the signing call only — the key is never
written to disk or cached.

**There is NO default**: unset, this returns the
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

### `resolve_receipt_signing_public_key_openssh`

- **YAML path:** `librarian.receipt_signing.public_key_openssh`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve an inline public key for verification. DEFAULT none.

``librarian.receipt_signing.public_key_openssh`` holds an
``ssh-ed25519 AAAA...`` line verbatim. A public key is not a secret, and
committing it to the knowledge repo is what lets ``athenaeum receipts
verify`` run unattended, anywhere, with no credential and no ``op``
binary. When set it takes precedence over the ``op://`` public-key
reference.

### `resolve_receipt_signing_public_key_ref`

- **YAML path:** `librarian.receipt_signing.public_key_ref`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `''`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the public-key ``op://`` reference.

``librarian.receipt_signing.public_key_ref`` lets verification read only
the PUBLIC half, which is all ``athenaeum receipts verify`` needs — so a
machine that may verify need not be a machine that may sign. Prefer the
inline form (see `resolve_receipt_signing_public_key_openssh`) when
verification should run with no 1Password access at all.

**Unset, it is DERIVED from the private-key reference** — the same vault
and item, field ``public key`` — never a fixed constant (Seer review on
PR). A constant default would pair a custom private-key
reference with the stock item's public key, so signing and verification
would use different keys and every seal would fail for a reason the
output could not explain. Derivation keeps the pair coherent by
construction; an item whose public field is named something else needs
this key set explicitly. With no private reference configured either
(the default since) this is the empty string,
which the provider reads as "derive from the private key" — and there
being no private key to read is what makes signing unavailable.

### `resolve_reindex_full_rehash_max_age_days`

- **YAML path:** `librarian.reindex.full_rehash_max_age_days`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `7.0`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the periodic full-re-hash backstop age in days (default 7).

The stat pre-filter reuses a stored content hash whenever a file's
``(mtime_ns, size)`` match the manifest, so a content edit that preserved
BOTH would slip past until a full re-hash. On an INCREMENTAL build, when the
manifest has not recorded a full re-hash within this many days, the search
backend re-reads and re-hashes EVERY file for one build (still applying the
change delta incrementally — no full re-embed / FTS5 rebuild). Read from
``librarian.reindex.full_rehash_max_age_days``.

``0`` or negative => always re-hash; a very large value => effectively never.
``bool`` (an ``int`` subclass) and non-numeric values fall through to the
default so ``full_rehash_max_age_days: yes`` cannot read as ``1``.

### `resolve_rejected_merge_cooldown_days`

- **YAML path:** `librarian.rejected_merge_cooldown_days`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `0`
- **Precedence:** `athenaeum.yaml` > code default

Resolve how long a HUMAN merge rejection suppresses re-proposal.

The merge proposers (`athenaeum.name_structure.propose_qualified_name_merges`
and `athenaeum.wiki_dedupe.propose_wiki_page_merges`) skip any
source set a human rejected in ``_pending_merges.md`` /
``_pending_merges_archive.md``.
``librarian.rejected_merge_cooldown_days`` is the decay: after this many
days since the rejection the pair may be proposed again (the new
proposal's rationale names the earlier rejection). ``0`` (the default)
means a rejection never expires. An approved-then-folded source set is
never re-proposed regardless of this value.

Precedence: yaml ``librarian.rejected_merge_cooldown_days`` (a
non-negative ``int``) > default ``0``. Negative, non-integer and
boolean values fall through to the default. No seed in ``_DEFAULTS``

### `resolve_retire`

- **YAML path:** `librarian.retire`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the move-then-retire opt-out from yaml ``librarian.retire``.

The move-then-retire pass moves non-contradictory raw
auto-memory into the wiki and ``git rm``s it. It is DEFAULT-ON
(owner-confirmed): only ``librarian.retire: false`` in ``athenaeum.yaml``
turns it off, and the ``athenaeum run --no-retire`` CLI flag overrides to
off at the call site. No seed in ``_DEFAULTS`` — the default
lives here in code so it stays reachable. Non-bool yaml values fall through
to the default (on).

This is a deliberate, kept-configurable default, not a candidate for
removal: an operator debugging what the compile pass just wrote, or who
is not yet confident in a fresh wiki and wants every compiled page's raw
source to stay inspectable in the intake queue, sets this ``false`` to
keep raw auto-memory around after it is compiled (nothing is moved into
the wiki or ``git rm``'d). See
[the upgrading guide's "I want to turn move-then-retire off"](../guides/upgrading.md)
for the full worked example.

### `resolve_reversible_verdict_auto_apply_enabled`

- **YAML path:** `librarian.reversible_verdict_auto_apply_enabled`
- **Environment variable:** `ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the five-verdict comparator's reversible-operation auto-apply
opt-in. DEFAULT OFF.

Gates whether `athenaeum.verdict_effects.apply_verdict_effect` may
ENACT a reversible operation automatically — today that means: the
``duplicate`` branch folding a pair into an existing canonical page
(tombstoning the source, rewriting inbound links, recording a reversible
merge-provenance entry) instead of only writing fold EVIDENCE and queuing
it for a human. It does NOT gate `athenaeum.verdict_effects`'s
pre-existing ``specialization`` -> ``refines:`` write (that write has been
unconditional since shipped the comparator and is
retained unchanged — see
``tests/test_verdict_effects.py::TestEF6SpecializationWritesRefines``),
and it does not gate `athenaeum.supersession`'s own auto-apply
decision for the ``contradiction`` branch ('s own
conditions own that call entirely; this module only records what
supersession decided).
Every operation this key *can* arm is required by to
be REVERSIBLE (see `athenaeum.unfold`) and to additionally require a
FRESH verdict basis (`athenaeum.verdicts.can_authorize_auto_operation`
— a verdict marked stale by 's invalidation waves cannot
authorize a NEW automatic fold even while this key is on; an operation
already applied under an earlier, then-fresh verdict is unaffected either
way). Anything irreversible (a ``contradiction`` that supersession could
not decide, ``distinct``, ``underdetermined``) never reaches this gate at
all — see `athenaeum.verdict_effects.AUTO_APPLY_OPERATIONS` for the
enumerated allowlist and its accompanying refusal test.

Env ``ATHENAEUM_REVERSIBLE_VERDICT_AUTO_APPLY_ENABLED``
(``1``/``true``/``yes``/``on``, case-insensitive) > yaml
``librarian.reversible_verdict_auto_apply_enabled`` > default ``False``.
No seed in ``_DEFAULTS``. **Default OFF for the first
release**, mirroring `resolve_reasoning_tier_t2_auto_apply_enabled`'s
own rationale: flipping this changes what reaches the live corpus with no
human in the loop, so it stays opt-in until an operator has watched the
evidence/queue path's proposals for a while and decides to arm it
deliberately — production behavior is byte-identical to pre-
until then. Non-bool yaml values and unrecognized env strings log a warning and fall through to
the next source.

### `resolve_rule_proposals_enabled`

- **YAML path:** `librarian.rule_proposals.enabled`
- **Environment variable:** `ATHENAEUM_RULE_PROPOSALS_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.rule_proposals.enabled`` (default False). DEFAULT OFF.

: gates the wiring of
`athenaeum.rule_proposals.run_rule_proposal_detection` into the
nightly ``athenaeum run`` loop (``librarian._run_rule_proposal_phase``).
With this off (the default), the phase returns immediately -- zero LLM
calls, no client constructed, no disposition-ledger read.

Mirrors `resolve_verdict_ledger_enabled`'s shape: env
``ATHENAEUM_RULE_PROPOSALS_ENABLED`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``librarian.rule_proposals.enabled`` > default
``False``. Default OFF is deliberate: this wiring adds a NEW unattended
language-model call to the nightly run -- real recurring spend an
operator must opt into rather than discover behind a detector issue (see
's own text). Set ``librarian.rule_proposals.enabled: true``
(or the env var) to turn it on. Non-bool yaml values and unrecognized env strings log a warning
and fall through to the next source.

### `resolve_rule_proposals_exemplar_count`

- **YAML path:** `librarian.rule_proposals.exemplar_count`
- **Environment variable:** `ATHENAEUM_RULE_PROPOSALS_EXEMPLAR_COUNT`
- **CLI flag:** —
- **Default:** `5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.rule_proposals.exemplar_count`` (default 5).

 AC2's "K exemplars" -- how many readable raw records
of a detected shape are embedded in the one drafting call.

### `resolve_rule_proposals_max_usd`

- **YAML path:** `librarian.rule_proposals.max_usd`
- **Environment variable:** `ATHENAEUM_RULE_PROPOSALS_MAX_USD`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.rule_proposals.max_usd`` (default: unset, no ceiling of its own).

A dollar ceiling on what rule proposals have spent. Before each drafting
call the recorded ``rule_proposals`` spend, plus this run's own, plus an
upper estimate of the call, is compared with it; when the sum passes the
ceiling no call is made and the shape waits for a later run. The counted
spend is every ``rule_proposals`` record in the spend ledger, or those from
``librarian.rule_proposals.max_usd_since`` on. It is priced from the
recorded tokens at the current rates. ``spend.max_usd_per_run`` and
``spend.max_usd_per_day`` still apply on top.

No call is made when the ledger cannot be read or written (or is turned
off), or the model has no price. The estimate counts the full prompt, the
whole ``max_tokens`` budget and every retry, so it is far above a normal
call's cost: a ceiling below one estimate allows no call at all. Like the
other dollar limits it bounds metered API dollars only; the ``claude-cli``
subscription provider bills none, so it is not limited by this.

Env ``ATHENAEUM_RULE_PROPOSALS_MAX_USD`` > yaml. ``none`` or ``null`` (or a
yaml ``null``) means no ceiling, and ``0`` allows no call. Any other value
that is not a finite number of zero or more (`RULE_PROPOSALS_MAX_USD_UNUSABLE`)
also allows no call, so a typo never removes the ceiling.

### `resolve_rule_proposals_max_usd_since`

- **YAML path:** `librarian.rule_proposals.max_usd_since`
- **Environment variable:** `ATHENAEUM_RULE_PROPOSALS_MAX_USD_SINCE`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.rule_proposals.max_usd_since`` (default: unset).

The ISO date or date-time (UTC when it names no zone) from which spend
counts against ``librarian.rule_proposals.max_usd``. Unset counts all
recorded ``rule_proposals`` spend, which is everything since the feature was
first switched on. Env ``ATHENAEUM_RULE_PROPOSALS_MAX_USD_SINCE`` > yaml.
A value that is not a date logs a warning and counts all recorded spend, the
stricter reading.

### `resolve_rule_proposals_threshold`

- **YAML path:** `librarian.rule_proposals.threshold`
- **Environment variable:** `ATHENAEUM_RULE_PROPOSALS_THRESHOLD`
- **CLI flag:** —
- **Default:** `50`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.rule_proposals.threshold`` (default 50).

 AC1/AC2, respecified by part 2: the
count of DISTINCT RECORDS (by ``source_ref``, never disposition ROWS --
see `athenaeum.rule_proposals._distinct_record_count`, the single
function that makes this concrete) -- grouped by ``(source,
key_fingerprint)``, restricted to rows the shape-rules pass deferred to
the reasoning ladder (``tier is None`` in
``_shape_rule_dispositions.jsonl``; see `athenaeum.rule_proposals`)
-- that must be crossed within `resolve_rule_proposals_window_days`
before the librarian drafts a candidate rule for that shape.

Counting rows instead of records is a real, ~9.5x-consequential
difference in practice: before the ledger deduped re-evaluations at
write time (part 1), a handful of records
re-evaluated on every nightly run alone crossed a threshold of 50 by
row count while their DISTINCT record count stayed far below it (57 of
66 shapes crossed by row count vs. 6 by distinct record on the
deployment that motivated). This docstring's "record count"
was always the intent; `athenaeum.rule_proposals` now measures it,
not rows.

### `resolve_rule_proposals_window_days`

- **YAML path:** `librarian.rule_proposals.window_days`
- **Environment variable:** `ATHENAEUM_RULE_PROPOSALS_WINDOW_DAYS`
- **CLI flag:** —
- **Default:** `30`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.rule_proposals.window_days`` (default 30).

's "configurable window": the detector only counts
``_shape_rule_dispositions.jsonl`` rows whose ``at`` timestamp falls
within this many days of "now".

### `resolve_shape_rules_dispositions_retention_days`

- **YAML path:** `librarian.shape_rules.dispositions_retention_days`
- **Environment variable:** `ATHENAEUM_SHAPE_RULES_DISPOSITIONS_RETENTION_DAYS`
- **CLI flag:** —
- **Default:** `30`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.shape_rules.dispositions_retention_days`` (default 30).

How many days of ``wiki/_shape_rule_dispositions.jsonl`` rows
`athenaeum.rules.prune_shape_rule_dispositions` keeps at the tail of
every shape-rules phase -- the ledger's retention policy, and what gives
it a bounded steady state instead of monotonic growth.

 split this out of
`resolve_rule_proposals_window_days`, which had
doing double duty. Those are two different questions: ``window_days`` is
a READ window (how far back the detector counts), this is a
RETENTION policy (how much history the file physically carries). Coupled,
narrowing the detector's window silently deleted ledger history, and an
operator who disabled ``librarian.rule_proposals`` outright still had
retention governed by a key belonging to a phase they had turned off.
The default matches 's effective behaviour (``window_days``
also defaults to 30), so this split is a no-op for existing deployments.

### `resolve_shape_rules_log_no_match`

- **YAML path:** `librarian.shape_rules.log_no_match`
- **Environment variable:** `ATHENAEUM_SHAPE_RULES_LOG_NO_MATCH`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.shape_rules.log_no_match`` (default False). DEFAULT OFF.

: whether the shape-rules pass writes a per-record
``disposition: "no-match"`` row to ``wiki/_shape_rule_dispositions.jsonl``
for every candidate no rule claimed. On a real deployment those rows were
99.8% of a 341 MB ledger (1,485,942 of 1,488,689 rows over 9 days) --
a negative result, regenerated on every nightly pass and re-derivable at
any time by re-running the phase, sitting inside a git repo whose stated
value is being small and diffable.

**Default OFF is safe only because the sole consumer is also off by
default.** ``no-match`` rows carry ``tier: None``, which is exactly what
`athenaeum.rule_proposals._grouped_deferred_rows` reads for
's shape-frequency detector -- so these rows are NOT inert.
But that detector is reached only through
``librarian._run_rule_proposal_phase``, itself gated on
`resolve_rule_proposals_enabled` (also default False), which
returns before any disposition-ledger read when off. With both at their
defaults, suppressing the write loses nothing.

**An operator turning on ``librarian.rule_proposals.enabled`` must turn
this on too**, and must then wait
`resolve_rule_proposals_window_days` (default 30 days) for the
detector to accumulate enough history to propose anything -- the ledger
holds no ``no-match`` history from the period this was off. That coupling
is deliberately NOT expressed as a derived default: every resolver in
this module resolves to a literal, and a config value whose default is
another config value would make "enable detection" quietly mean "wait a
month" with nothing in config to show for it.

Mirrors `resolve_rule_proposals_enabled`'s shape: env
``ATHENAEUM_SHAPE_RULES_LOG_NO_MATCH`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``librarian.shape_rules.log_no_match`` > default
``False``. Non-bool yaml values and unrecognized env strings log a warning and fall through to
the next source.

### `resolve_shape_rules_max_records_per_run`

- **YAML path:** `librarian.shape_rules.max_records_per_run`
- **Environment variable:** `ATHENAEUM_SHAPE_RULES_MAX_RECORDS_PER_RUN`
- **CLI flag:** —
- **Default:** `50000`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.shape_rules.max_records_per_run`` (default 50,000).

Run-level cap on candidate raw files the engine evaluates against rules
in one run. Mirrors ``librarian.corrections.max_records_per_run``
(§10.2) — once the cap is hit, remaining candidates are left untouched
for the next run (never dropped, never partially processed).

### `resolve_shape_rules_runtime_share`

- **YAML path:** `librarian.shape_rules.runtime_share`
- **Environment variable:** `ATHENAEUM_SHAPE_RULES_RUNTIME_SHARE`
- **CLI flag:** —
- **Default:** `0.05`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.shape_rules.runtime_share`` (default 0.05).

Fraction of ``librarian.max_runtime`` the shape-rule phase may spend,
mirroring `resolve_corrections_runtime_share`'s mechanism exactly
(own env var, own yaml key, same coercion rules: only ``0 < share < 1``
reserves anything).

### `resolve_shared_content_page_type`

- **YAML path:** `librarian.shared_content_page_type`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `''`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.shared_content_page_type`` -- the ONE page type,
if any, a fold or recompile plan may mint a shared-content page as
(AC2).

**Mechanism, not policy.** This resolver does not decide WHEN content is
shared by two or more distinct subjects -- that judgement is made in
code, elsewhere (`athenaeum.page_recompile_apply`'s handling of a
``shared:<group>`` disposition); this resolver only answers WHICH page
type, if any, a deployment has opted a shared page into. **With nothing
declared, the value is the empty string, and every caller treats that
as "the mechanism is off": no shared page is ever minted, and a
``shared:<group>`` disposition downgrades to a plain ``child:<group>``
instead** -- the same "re-planned without it" downgrade a
``shared:<group>`` disposition gets. Example:
```
librarian:
  shared_content_page_type: relationship
```

Validation never raises: a non-dict ``librarian`` section, a non-dict
value nested there, or a non-string / empty
``shared_content_page_type``, all resolve to ``""`` rather than
half-applying a malformed value -- the same fail-to-off posture every
other knob in this module takes.

### `resolve_signal_mining_dry_run`

- **YAML path:** `librarian.signal_mining.dry_run`
- **Environment variable:** `ATHENAEUM_SIGNAL_MINING_DRY_RUN`
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.signal_mining.dry_run`` (default True).

's wiring AC: "Provide a dry-run mode that lists
proposals without queueing them." Consulted only when
`resolve_signal_mining_enabled` is True. Defaulting to True means
the first time an operator flips the master switch on, the loop lists
what it would have proposed rather than immediately queueing anything —
the operator must take a second, explicit step
(``librarian.signal_mining.dry_run: false``) to let proposals reach the
queue. Mirrors `resolve_signal_mining_enabled`'s env/yaml/default
precedence.

### `resolve_signal_mining_enabled`

- **YAML path:** `librarian.signal_mining.enabled`
- **Environment variable:** `ATHENAEUM_SIGNAL_MINING_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.signal_mining.enabled`` (default False). DEFAULT OFF.

's self-tuning loop (mining -> dimension proposals ->
ratification -> convergence reporting): with this off, the nightly
librarian's mining phase is not invoked at all and nothing about an
existing deployment's behavior changes. Mirrors
`resolve_verdict_ledger_enabled`'s shape exactly: env
``ATHENAEUM_SIGNAL_MINING_ENABLED`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``librarian.signal_mining.enabled`` > default
``False``. An operator enables this deliberately, after seeing what the
loop would have proposed via `resolve_signal_mining_dry_run`.

### `resolve_signal_mining_threshold`

- **YAML path:** `librarian.signal_mining.threshold`
- **Environment variable:** `ATHENAEUM_SIGNAL_MINING_THRESHOLD`
- **CLI flag:** —
- **Default:** `5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.signal_mining.threshold`` (default 5).

 AC1: the self-tuning loop's shape-mining pass groups
the verdict ledger's ``underdetermined`` entries by typed shape (missing
dimensions + memory class + scope pattern — see
`athenaeum.signal_mining`). A shape recurring across at least this
many DISTINCT pairs within `resolve_signal_mining_window_days` is
the trigger for a dimension proposal. Deliberately a small default: the
loop's own convergence-reporting AC requires this to be low enough that
real recurrence is visible quickly, not tuned only after a huge backlog
accumulates.

### `resolve_signal_mining_window_days`

- **YAML path:** `librarian.signal_mining.window_days`
- **Environment variable:** `ATHENAEUM_SIGNAL_MINING_WINDOW_DAYS`
- **CLI flag:** —
- **Default:** `30`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``librarian.signal_mining.window_days`` (default 30).

 AC1's "configurable window": the shape-mining pass
only counts verdict-ledger entries whose ``at`` timestamp falls within
this many days of "now".

### `resolve_source_trust_edges`

- **YAML path:** `librarian.source_trust_edges`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `()`
- **Precedence:** `athenaeum.yaml` > code default

Experimental: may change or be removed without a deprecation cycle; the
trust-graph design is under reconsideration. Do not build on it.

Resolve the operator-declared pairwise source-trust edges that `athenaeum.trust_graph.compare_sources` consults.
DEFAULT ```` (empty tuple).

``librarian.source_trust_edges`` -- a list of mappings, each shaped:
```
domain: {entity_type: ..., field: ..., evidence_kind: ...}
over: "<type>[:<ref>]"
under: "<type>[:<ref>]"
note: "<optional operator commentary>"
```

Each returned element is an ``athenaeum.trust_graph.SourceTrustEdge``.

Yaml only. Defensive at the TOP level only: a missing or non-list
``librarian.source_trust_edges`` silently resolves to the empty tuple,
the same policy every other resolver in this module uses for an absent
knob. Each PRESENT entry, by contrast, is FAIL-LOUD: it is parsed by
`athenaeum.trust_graph.parse_edge`, which raises
`athenaeum.trust_graph.TrustGraphConfigError` (a ``ValueError``
subclass) on a malformed edge -- a non-dict entry, an ``api`` selector
with no ``:ref``, or a ``domain.evidence_kind`` outside
`athenaeum.trust_graph.EVIDENCE_KINDS` -- exactly the "never
silently drop a typo in an evidence-ranking knob" policy
`ReceiptAnchorConfigError` states above for anchoring adapters.
This resolver deliberately does NOT catch that exception: an operator
error here changes which source wins a conflict, so it must surface
loudly at config load, never get swallowed into "as if the edge were
never declared".

Also runs the load-time lint the issue requires: once every entry
parses, `athenaeum.trust_graph.find_contradictory_edges` finds
any two edges that contradict each other (``A over B`` and ``B over A``)
in an overlapping domain, and this resolver logs one ``logger.warning``
per contradictory pair, naming both edges' positions and descriptions.
The lint only warns -- it never raises and never drops an edge;
``compare_sources`` itself is what resolves a live contradiction to
``incomparable`` at comparison time (the actual correctness guarantee),
so this warning is purely an early, load-time heads-up for the
operator who wrote the contradiction. No seed in ``_DEFAULTS``.

### `resolve_source_trust_enabled`

- **YAML path:** `librarian.source_trust_enabled`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** `athenaeum.yaml` > code default

Experimental: may change or be removed without a deprecation cycle; the
trust-graph design is under reconsideration. Do not build on it.

Resolve the trust-graph pairwise-override feature flag. DEFAULT ``False``.

``librarian.source_trust_enabled``. Yaml only, no env override -- an
operator overriding source precedence for a domain is a deliberate,
reviewed change to evidence ranking, not an emergency knob. Non-bool
yaml values fall back to the default, same policy as
`resolve_witness_attestation_enabled`. No seed in ``_DEFAULTS``
This is the flag the (not-yet-wired) TG3/TG4
callers will gate on before consulting `source_trust_edges` at all --
this slice adds no caller, so the flag currently has no effect on any
existing behaviour.

### `resolve_standing_state_claim_kinds`

- **YAML path:** `librarian.standing_state_claim_kinds`
- **Environment variable:** `ATHENAEUM_STANDING_STATE_CLAIM_KINDS`
- **CLI flag:** —
- **Default:** `['decision', 'fact', 'policy']`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve which `athenaeum.models.CLAIM_KINDS` count as STANDING STATE.

's first auto-supersession precondition is "it is a
standing-state fact" -- a claim about a state that holds until something
changes it, so that a later claim about the same coordinates genuinely
REPLACES it. The default set is ``fact``, ``decision``, ``policy``.

The three excluded kinds are excluded on purpose, and an operator
widening this set should know why:

- ``observation`` is a point-in-time event. A later observation does not
 retire an earlier one; both happened.
- ``opinion`` is evaluative -- two asserters may hold different, both-valid
 opinions. already routes an opinion pair to ``attribute_both``
 rather than a precedence winner; auto-retiring one would contradict that.
- ``definition`` is timeless.

An UNCLASSIFIED claim (``claim_kind`` absent -- the fail-open ``""`` of
`athenaeum.models.parse_claim_kind`) is never standing-state here.
That is deliberate fail-CLOSED behaviour for a destructive action: the
rest of the codebase fails open on an unclassified claim because the
consequence is only a missed optimisation, whereas here the consequence
is retiring a claim nobody classified.

Env ``ATHENAEUM_STANDING_STATE_CLAIM_KINDS`` (comma-separated) > yaml
``librarian.standing_state_claim_kinds`` (a list) > the default set.
Values outside `athenaeum.models.CLAIM_KINDS` are dropped; an empty
result falls through to the default rather than disabling every
precondition silently.

### `resolve_structured_upsert`

- **YAML path:** `librarian.structured_upsert`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.structured_upsert``.

Maps an entity ``type`` to the deterministic merge rules the tier-0
structured upsert applies when a pre-structured raw of that type names a
uid that already exists in the wiki. A type that is not listed here is
untouched: every other path behaves exactly as before.

Per type, all keys optional: ``sections`` (canonical H2 order),
``replace_sections`` (replaced when the raw's section is non-empty),
``append_sections`` (raw lines not already present are appended),
``drop_sections`` (section replace/drop rules, below), ``union_keys``
(list-valued frontmatter keys, set-unioned), ``set_keys`` (scalar
frontmatter keys, overwritten when the raw's value is non-empty),
``ordered_keys`` (key to a low-to-high value list; a value never moves
down the list), and ``keep_keys`` (keys whose raw value is deliberately
ignored: the page's value always wins, for example a first-seen date
that must never be overwritten).

``drop_sections`` is a list of ``{when_any: [...], drop: [...]}`` rules:
when the raw carries non-empty content for any section named in
``when_any`` (each must also be listed in ``sections`` -- it is a
destination the new layout writes to), every section named in ``drop``
is removed from the page outright, even one not listed in ``sections``
at all (it is naming an OLD layout being retired, not a destination the
new layout still writes to). This is what lets a page's section layout
actually CHANGE shape on upsert, rather than only ever gain sections
alongside whatever was already there.

A raw whose frontmatter carries a key outside the identity keys, the
provenance keys the ``remember`` MCP tool itself stamps (``model``,
``originSessionId``, ``source`` -- accepted on every type, unconditionally,
and never merged onto the page), and these configured lists is refused
rather than having the key silently dropped, so every OTHER key a
producer writes must be named in one of the lists.

Validation never raises: a non-dict entry, a type name that is not a
non-empty string, a ``replace_sections``/``append_sections`` name absent
from ``sections``, or a malformed/empty ``drop_sections`` rule (not a
dict, no ``when_any`` section actually listed in ``sections``, or no
``drop`` section named) is dropped (logged at WARNING) rather than
half-applied. The identity keys ``uid``, ``type``, ``created``, ``access``
and ``updated`` are stripped from every key list, so no config can make
the upsert rewrite them. Missing or malformed config returns an empty
mapping.

Worked example -- converting a recipe page from an ``Ingredients``/
``Steps`` layout to a household ``Shopping``/``Prep``/``Cooking``/``Serve``
layout, the deployment config an operator applies after this lands (the
exact shape this repo's engine stays agnostic to; nothing here knows the
word "recipe"):
```
librarian:
  structured_upsert:
    recipe:
      sections: [Shopping, "Check pantry", Prep, Cooking, Serve, Notes, Source]
      append_sections: [Notes, Source]
      drop_sections:
        - when_any: [Shopping, "Check pantry", Prep, Cooking, Serve]
          drop: [Ingredients, Steps]
      set_keys: [recipe_format]
```

### `resolve_supersession_asserter_weekly_max`

- **YAML path:** `librarian.supersession_asserter_weekly_max`
- **Environment variable:** `ATHENAEUM_SUPERSESSION_ASSERTER_WEEKLY_MAX`
- **CLI flag:** —
- **Default:** `10`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the PER-ASSERTER weekly self-revision cap.

"An asserter whose same-asserter auto-supersessions of single-source
facts exceed 10/week corpus-wide has condition (a) suspended pending
review" -- this is the 10. Unlike the per-claim limit, exceeding this
suspends condition (a) for that asserter ENTIRELY (every claim), because
the failure it catches is one sloppy or compromised writer drifting the
corpus a little in many places rather than oscillating in one.

Env ``ATHENAEUM_SUPERSESSION_ASSERTER_WEEKLY_MAX`` > yaml
``librarian.supersession_asserter_weekly_max`` > ``10``.

### `resolve_supersession_claim_window_max`

- **YAML path:** `librarian.supersession_claim_window_max`
- **Environment variable:** `ATHENAEUM_SUPERSESSION_CLAIM_WINDOW_MAX`
- **CLI flag:** —
- **Default:** `3`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the PER-CLAIM self-revision cap inside the window.

The ORDINAL of the auto-supersession that must queue-flag rather than
auto-apply: at the default ``3``, the first two same-asserter
self-revisions of one claim inside
`resolve_supersession_self_revision_window_days` auto-apply and the
third does not. Counting is over the audit trail
(`athenaeum.supersession`'s ledger), not over frontmatter.

Env ``ATHENAEUM_SUPERSESSION_CLAIM_WINDOW_MAX`` > yaml
``librarian.supersession_claim_window_max`` > ``3``.

### `resolve_supersession_self_revision_window_days`

- **YAML path:** `librarian.supersession_self_revision_window_days`
- **Environment variable:** `ATHENAEUM_SUPERSESSION_SELF_REVISION_WINDOW_DAYS`
- **CLI flag:** —
- **Default:** `90`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the PER-CLAIM self-revision rate-limit window, in days.

"The third auto-supersession of the same claim by the same asserter
within 90 days queue-flags instead of auto-applying" -- this is the 90.
Per-claim limits catch OSCILLATION (one asserter flip-flopping a single
fact); the per-asserter limit
(`resolve_supersession_asserter_weekly_max`) catches diffuse drift.

Env ``ATHENAEUM_SUPERSESSION_SELF_REVISION_WINDOW_DAYS`` > yaml
``librarian.supersession_self_revision_window_days`` > ``90``. See
`_resolve_positive_int_knob` for the coercion contract.

### `resolve_tier_movement_proposals_enabled`

- **YAML path:** `librarian.tier_movement_proposals_enabled`
- **Environment variable:** `ATHENAEUM_TIER_MOVEMENT_PROPOSALS_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the tier-movement proposal drafter's opt-in.
DEFAULT OFF.

Gates `athenaeum.tier_movement_proposals.run_tier_movement_proposal_drafting`
entirely — with this off, that function does no I/O at all (not even a
read of the push-metrics ledgers). 's own DoD requires a
self-tuning trigger to land dark behind a documented config key the
operator enables deliberately, mirroring
`resolve_auto_supersession_enabled`'s shape exactly.

Precedence: ``ATHENAEUM_TIER_MOVEMENT_PROPOSALS_ENABLED`` env
(``1``/``true``/``yes``/``on``, case-insensitive) > yaml
``librarian.tier_movement_proposals_enabled`` > default ``False``. No
seed in ``_DEFAULTS``.

### `resolve_tier_movement_pushed_min`

- **YAML path:** `librarian.tier_movement_pushed_min`
- **Environment variable:** `ATHENAEUM_TIER_MOVEMENT_PUSHED_MIN`
- **CLI flag:** —
- **Default:** `5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the tier-movement proposal drafter's minimum push count

A claim pushed at least this many times in the window
(`resolve_tier_movement_window_days`) is a candidate for the
"referenced at most X times" half of the threshold
(`resolve_tier_movement_referenced_max`) — both conditions must
hold. Precedence: ``ATHENAEUM_TIER_MOVEMENT_PUSHED_MIN`` env > yaml
``librarian.tier_movement_pushed_min`` > ``5``. See
`_resolve_positive_int_knob` for the coercion contract.

### `resolve_tier_movement_referenced_max`

- **YAML path:** `librarian.tier_movement_referenced_max`
- **Environment variable:** `ATHENAEUM_TIER_MOVEMENT_REFERENCED_MAX`
- **CLI flag:** —
- **Default:** `0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the tier-movement proposal drafter's maximum referenced count

A claim referenced AT MOST this many times (zero, by default — never
actually used after being pushed) in the window is the "low value"
half of the threshold. Precedence:
``ATHENAEUM_TIER_MOVEMENT_REFERENCED_MAX`` env > yaml
``librarian.tier_movement_referenced_max`` > ``0``. Unlike
`_resolve_positive_int_knob`'s siblings, ``0`` is the intended
default and a valid operator override (an unused-but-pushed claim is
EXACTLY the ``referenced_count == 0`` case), so this resolver accepts
any non-negative int rather than rejecting ``<= 0``; a negative or
non-int value (env or yaml) falls through to the default.

### `resolve_tier_movement_window_days`

- **YAML path:** `librarian.tier_movement_window_days`
- **Environment variable:** `ATHENAEUM_TIER_MOVEMENT_WINDOW_DAYS`
- **CLI flag:** —
- **Default:** `30`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the tier-movement proposal drafter's usage-window size, in
days.

The trailing window `athenaeum.usage_report.compute_usage_report`
is queried over when deciding whether a claim's usage crosses the
drafter's threshold. Precedence:
``ATHENAEUM_TIER_MOVEMENT_WINDOW_DAYS`` env > yaml
``librarian.tier_movement_window_days`` > ``30``. See
`_resolve_positive_int_knob` for the coercion contract.

### `resolve_transcript_receipts_enabled`

- **YAML path:** `librarian.transcript_receipts_enabled`
- **Environment variable:** `ATHENAEUM_TRANSCRIPT_RECEIPTS_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the transcript-receipt ledger opt-in. DEFAULT OFF.

Gates the ENTIRE durable-transcript-receipt subsystem
(`athenaeum.transcript_receipts`): with this off, nightly intake
never touches ``wiki/_transcript_receipts/`` (no new file, no new
run-summary line) and the ``correct_*`` authorship gate
(``resolutions._transcript_authorizes_correct``) makes the EXACT same
decision it always did — byte-identical to before this issue existed,
pinned by ``tests/test_transcript_receipts.py::TestGateFlagOffByteIdentical``.
With it on, intake writes one no-plaintext receipt per memory with a
resolvable origin and a present transcript, and the gate additionally
authorizes a rolled-off memory against a matching ``"user-stated"``
receipt and refuses when a receipt's recorded transcript prefix no
longer matches the live file (tamper detection).

Mirrors `resolve_verdict_ledger_enabled`'s shape exactly: env
``ATHENAEUM_TRANSCRIPT_RECEIPTS_ENABLED`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``librarian.transcript_receipts_enabled`` >
default ``False``. No seed in ``_DEFAULTS``.
Non-bool yaml values and unrecognized env strings log a warning and fall through to the next
source.

### `resolve_type_gate_allowed_types`

- **YAML path:** `librarian.type_gate_allowed_types`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.type_gate_allowed_types`` -- page types the exact-match tier may match.

Unset, malformed or an empty list means no type gate: the exact-match tier
matches every type. No allow-list ships by default, because the types a
narrowing would keep or drop are only worth choosing after measuring a
corpus. A non-empty list narrows matching to those types, plus every
untyped key.

Precedence: yaml ``librarian.type_gate_allowed_types`` > code default (no gate).

### `resolve_type_gate_excluded_keys`

- **YAML path:** `librarian.type_gate_excluded_keys`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``librarian.type_gate_excluded_keys`` -- index keys the exact-match tier never uses.

An explicit set of index keys, matched case-insensitively, always dropped
from exact matching whatever their page type. Unset or empty means no key is
excluded.

Precedence: yaml ``librarian.type_gate_excluded_keys`` > code default (none excluded).

### `resolve_undo_window_days`

- **YAML path:** `librarian.undo_window_days`
- **Environment variable:** `ATHENAEUM_UNDO_WINDOW_DAYS`
- **CLI flag:** —
- **Default:** `7`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the one undo window, in days.

Every Athenaeum undo area reads this single setting; entries in the shared undo
area (`athenaeum.storage.undo`) older than it are purged by the nightly run.
See ``docs/design/undo-window.md``.

Precedence: ``ATHENAEUM_UNDO_WINDOW_DAYS`` env > yaml
``librarian.undo_window_days`` > ``7``. See `_resolve_positive_int_knob`
for the coercion contract (``bool`` / non-int / ``<= 0`` values fall through to
the default).

### `resolve_unmarked_sentence_max_ratio`

- **YAML path:** `librarian.unmarked_sentence_max_ratio`
- **Environment variable:** `ATHENAEUM_UNMARKED_SENTENCE_MAX_RATIO`
- **CLI flag:** —
- **Default:** `0.5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the tolerated share of UNCITED prose sentences on a page.

A compiled page is itself a source for the level above
(``docs/use-cases.md`` §3.5), so an agent following breadcrumbs needs the
sentence it is reading to resolve to its own source. The deterministic
post-check in `athenaeum.footnote_markers` counts prose sentences
carrying no inline ``[^src-N]`` marker; a page whose ratio EXCEEDS this is
surfaced in ``athenaeum status``.

Warn-only, exactly like the page-size guardrail (``docs/why-athenaeum.md``
§5) — nothing is ever blocked, rewritten, or refused on this number.

Env ``ATHENAEUM_UNMARKED_SENTENCE_MAX_RATIO`` > yaml
``librarian.unmarked_sentence_max_ratio`` > default ``0.5``. Clamped to
``[0.0, 1.0]``; ``1.0`` tolerates an entirely uncited page and is the
off switch. The default is deliberately loose: most of the corpus predates
inline markers, and a guardrail that flags every page on the day it ships
is one an operator learns to ignore.

### `resolve_unused_record_days`

- **YAML path:** `librarian.unused_record_days`
- **Environment variable:** `ATHENAEUM_UNUSED_RECORD_DAYS`
- **CLI flag:** —
- **Default:** `30`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve how long a private record waits before ``athenaeum privacy prune`` removes it.

The days that must pass, after the record was first found with nothing pointing to it,
before ``--apply`` removes it. Never less than the undo window
(`resolve_undo_window_days`), so that a page which can still be undone keeps its
value.

Precedence: ``ATHENAEUM_UNUSED_RECORD_DAYS`` env > yaml
``librarian.unused_record_days`` > ``30``, then raised to the undo window. See
`_resolve_positive_int_knob` for the coercion contract.

### `resolve_verdict_ledger_enabled`

- **YAML path:** `librarian.verdict_ledger_enabled`
- **Environment variable:** `ATHENAEUM_VERDICT_LEDGER_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the verdict-ledger opt-in. DEFAULT OFF.

Gates the ENTIRE verdict-ledger subsystem (`athenaeum.verdicts`):
with this off, ``athenaeum run`` never touches ``wiki/_verdicts/`` (no
new file, no new run-summary phase, no exit-code change — byte-identical
to before), and a merge approve/reject via ``athenaeum
ingest-answers`` never writes a verdict entry. Mirrors
`resolve_reasoning_tier_auditing_enabled`'s shape exactly: env
``ATHENAEUM_VERDICT_LEDGER_ENABLED`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``librarian.verdict_ledger_enabled`` > default
``False``. No seed in ``_DEFAULTS``. Default OFF is
deliberate — the comparator that would populate the ledger with real
verdicts does not exist yet (a separate, future child of);
turning this on before then only exercises the store/schema/epoch
machinery via the merge approve/reject decisions the pipeline already
makes. Non-bool yaml values and unrecognized env strings log a warning and fall through to the
next source.

### `resolve_wiki_dedupe_min_body_chars`

- **YAML path:** `librarian.wiki_dedupe_min_body_chars`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `0`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the wiki-dedupe eligibility body-length floor from
``librarian.wiki_dedupe_min_body_chars``.

``athenaeum.wiki_dedupe.discover_wiki_dedupe_candidates`` excludes a
candidate page whose body (post-frontmatter, stripped) is shorter than
this many characters. Rationale, from 's corpus-level
characterization (counts only, see the issue and the module docstring
of ``wiki_dedupe.py`` for the full measurement): 's
chunk-and-mean-pool fix only DILUTES a structurally uniform lede's
contribution to a page's pooled vector when there is a SECOND chunk to
average it against. A page short enough to fit in one
`athenaeum.wiki_dedupe._CHUNK_CHARS`-sized chunk gets a mean-pool
of exactly one vector -- a mathematical no-op, byte-identical to the
pre- whole-page embedding -- so this provides it
ZERO protection against boilerplate-lede dominance. A two-chunk page
(one lede chunk + one body chunk, the modal shape in the operator's
live corpus) gets only 50% dilution, the weakest non-zero case. This
floor lets an operator exclude that short end of the eligible
population from vector-similarity candidacy entirely -- a
deterministic, LLM-free gate -- rather than trust a similarity score
computed over one or two chunks where the boilerplate signal
dominates.

DEFAULT 0 (OFF): whether a given corpus's short pages are actually
driving over-clustering is corpus-specific and was NOT re-measured
against the live embedder (blocked in the environment that produced
this fix -- see the issue). Shipping a non-zero default would silently
change which pages are eligible for merge/dedup comparison across the
operator's whole corpus without a live re-measurement to justify a
specific cutoff. Operators opt in via ``athenaeum.yaml`` once they can
re-measure cluster composition at a chosen floor. No seed in
``_DEFAULTS`` so the code default stays reachable.
``bool`` (an ``int`` subclass) and non-int / ``<= 0`` yaml values fall
through to 0 (off) -- mirrors `resolve_min_cluster_cohesion`'s
coercion contract.

### `resolve_wiki_dedupe_min_confidence`

- **YAML path:** `librarian.wiki_dedupe_min_confidence`
- **Environment variable:** `ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE`
- **CLI flag:** —
- **Default:** `0.75`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the wiki-dedupe proposal cosine-confidence floor.

The wiki-dedupe pass records each candidate pair's embedding cosine as its
``confidence``. A pair the comparator rules ``duplicate`` whose confidence
is strictly below this floor is NOT queued for a human: it is archived with
a ``below_confidence_floor`` outcome in the dedupe attribution snapshot
(the verdict itself is still ledgered). The floor is a queue-side filter,
never a verdict input -- the comparator never sees it. It is only applied
to cosines from the real embedder; the hashing-trick fallback embedder's
scores are on a different scale and are recorded but never gated on.

DEFAULT 0.75. Env ``ATHENAEUM_WIKI_DEDUPE_MIN_CONFIDENCE`` > yaml
``librarian.wiki_dedupe_min_confidence`` > this default. A parsed env value
is authoritative over yaml (``0`` or negative disables the floor); a
malformed env value logs a WARNING and falls back to yaml. A ``bool`` or
non-numeric yaml value falls back to the default; ``0`` or negative yaml
disables the floor.

### `resolve_witness_keys`

- **YAML path:** `librarian.witness.keys`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the operator-declared witness-signing key registry at
``librarian.witness.keys`` (TG5). DEFAULT ``{}``.

```yaml
librarian:
  witness:
    keys:
      ed25519:abcdef0123456789:
        public_key: "<standard base64 of the raw 32-byte Ed25519 public key>"
        strength: keychain
```

Each entry is one enrolled witness DEVICE key (the key that certifies
each session's signing key; see the witness package's
``make_enrolment``). ``public_key`` is standard base64 of the RAW
Ed25519 public-key bytes -- never PEM, never OpenSSH wire format -- the
encoding the witness package's ``TrustedKey`` takes. ``strength`` must
be one of `WITNESS_KEY_STRENGTHS` (the storage tier the key was
enrolled at); this is the key's REGISTERED strength,
independent of (and the yardstick for) whatever strength a ledger line
signed by it claims -- see `athenaeum.witness_attestation.
AttestationIndex.verified_strength`.

Yaml only -- a signing-key registry is not an emergency override -- and
strictly defensive, per-entry: a ``key_id`` that is not a non-empty
string, a value that is not a mapping, a ``public_key`` that is
missing / not a string / not valid base64 (leading/trailing whitespace
stripped first -- a yaml scalar commonly carries it, and it must not
turn a correctly-declared key into a dropped one) / not exactly 32
bytes once decoded, or a ``strength`` outside
`WITNESS_KEY_STRENGTHS` drops that ONE entry rather than the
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

### `resolve_witness_attestation_enabled`

- **YAML path:** `librarian.witness_attestation_enabled`
- **Environment variable:** `ATHENAEUM_WITNESS_ATTESTATION_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the witness-ledger attestation opt-in. DEFAULT OFF.

Gates `athenaeum.witness_attestation` entirely: with this off,
`athenaeum.transcript_receipts.write_receipt_for_origin` never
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

Mirrors `resolve_transcript_receipts_enabled`'s shape exactly: env
``ATHENAEUM_WITNESS_ATTESTATION_ENABLED`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``librarian.witness_attestation_enabled`` >
default ``False``. No seed in ``_DEFAULTS``.
Non-bool yaml values and unrecognized env strings log a warning and fall through to the next
source.

### `resolve_witness_ledger_enabled`

- **YAML path:** `librarian.witness_ledger_enabled`
- **Environment variable:** `ATHENAEUM_WITNESS_LEDGER_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the witness-ledger NIGHTLY opt-in. DEFAULT OFF.

Gates `athenaeum.witness_anchor.run_nightly_anchor` entirely at
its librarian call site: with this off, a nightly run writes nothing
under ``wiki/_witness_anchors/`` or
``wiki/_transcript_receipts/_seals/anchors/``, makes no calendar call,
and is byte-identical to a run from before this issue existed. That is
the epic's migration rule ("Migration and rollback"):
every behaviour except the in-session anchoring cadence is behind a
flag that defaults off, and rollback is turning the flag off.

**One knob, two readers.** ``ATHENAEUM_WITNESS_LEDGER_ENABLED`` is the
SAME env var the ``UserPromptSubmit`` hook reads
(``athenaeum.claude_code_adapter._witness_ledger_enabled``) — the
witness ledger being on is one fact, not two. Both read it through `env_bool`, so ``1``
and ``true`` arm the hook and the nightly run alike; this resolver adds
the yaml home the nightly needs (the hook never loads ``athenaeum.yaml``).
An operator who sets ``true`` (the documented value) gets both.

Precedence: ``ATHENAEUM_WITNESS_LEDGER_ENABLED`` env
(``1``/``true``/``yes``/``on``, case-insensitive) > yaml
``librarian.witness_ledger_enabled`` > default ``False``. No seed in
``_DEFAULTS``. Non-bool yaml values and
unrecognized env strings log a warning and fall through to the next source, exactly like
`resolve_witness_attestation_enabled`.

### `resolve_writer_registry_path`

- **YAML path:** `librarian.writer_registry_path`
- **Environment variable:** `ATHENAEUM_WRITER_REGISTRY`
- **CLI flag:** —
- **Default:** `<knowledge_root>/writer-registry.yaml`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the writer registry path.

The writer registry (`athenaeum.access.load_writer_registry`) LABELS named
writers; it does not verify them and never confers authority. Mirrors
`resolve_authority_manifest_path`:

- ``ATHENAEUM_WRITER_REGISTRY`` env -- explicit path (highest).
- ``librarian.writer_registry_path`` yaml -- relative values resolve
 against ``knowledge_dir``; absolute values pass through.
- default: ``<knowledge_dir>/writer-registry.yaml``.

Does not check for existence: a missing file is an empty registry. No
seed in ``_DEFAULTS``.

## `llm`

### `resolve_llm_provider`

- **YAML path:** `llm.provider`
- **Environment variable:** `ATHENAEUM_LLM_PROVIDER`
- **CLI flag:** —
- **Default:** `'api'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``llm.provider`` -- which backend serves the LLM calls.

Returns the configured name as written (surrounding whitespace removed),
``"api"`` when it is unset or blank. The caller lower-cases it and checks it
against the set of known providers, so an unknown name is refused there
rather than silently replaced. A per-knob choice made under the ``providers`` mapping
is a separate setting and is resolved by the provider layer.

Precedence: environment variable ``ATHENAEUM_LLM_PROVIDER`` > yaml
``llm.provider`` > code default (``"api"``).

## `models`

### `resolve_model`

- **YAML path:** `models.<knob>`
- **Environment variable:** caller-supplied (one per knob, e.g. `ATHENAEUM_WRITE_MODEL`)
- **CLI flag:** —
- **Default:** caller-supplied
- **Precedence:** environment variable > `athenaeum.yaml` > caller-supplied default

Resolve a model id from env > yaml ``models.<knob>`` > code default.

Mirrors `athenaeum.run_settings.librarian_max_api_calls`:
the env var wins over the yaml key so an operator can swap a model for a
single run without editing config, and the yaml key is read only when
the operator actually set it — no seed in ``_DEFAULTS``.
Non-string or blank yaml values fall through to *default*. The
contradiction-resolver model routes through here too, via
`athenaeum.resolutions._get_model` (knob ``resolve``), passing
`athenaeum.resolutions.DEFAULT_RESOLVE_MODEL` straight through as
*default* -- the legacy ``resolve.model`` yaml key it used to thread in
below ``models.resolve`` was removed here.

## `off_corpus`

### `resolve_off_corpus_adapter_name`

- **YAML path:** `off_corpus.adapter`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the off-corpus adapter name from ``off_corpus.adapter``: the
``storage.adapters`` entry name that backs the off-corpus
purgeable surface. yaml-only, no env var — a physical
surface name is not the shape of knob this repo's env-var convention
covers (mirrors ``storage.mapping``/``storage.adapters`` themselves,
which are also yaml-only). Returns ``None`` when unset; a ``None`` name
with `resolve_off_corpus_enabled` true is a configuration error
`athenaeum.off_corpus` raises loudly (D6: fail closed, loudly) —
this resolver itself stays defensive/non-raising like every other
resolver in this module.

### `resolve_off_corpus_enabled`

- **YAML path:** `off_corpus.enabled`
- **Environment variable:** `ATHENAEUM_OFF_CORPUS_ENABLED`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the off-corpus indexable-store master switch. DEFAULT OFF.

Gates the ENTIRE off-corpus subsystem (`athenaeum.off_corpus`): with
this off, `athenaeum.librarian.reindex` never touches a second
index, ``recall`` never federates a second result set, and
`athenaeum.verdicts.record_pair_decision` keeps its pre-
behavior of refusing (not writing) an erasure-class pair — byte-identical
to before this issue existed. Mirrors `resolve_verdict_ledger_enabled`'s
shape exactly: env ``ATHENAEUM_OFF_CORPUS_ENABLED`` (``1``/``true``/``yes``/``on``,
case-insensitive) > yaml ``off_corpus.enabled`` > default ``False``. No seed
in ``_DEFAULTS`` ('s precedent). Non-bool yaml values and
unrecognized env strings log a warning and fall through to the next source.

## `owner`

### `resolve_owner`

- **YAML path:** `owner`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the workspace owner identity from config.

The owner is the single canonical person the knowledge base belongs to.
Athenaeum ships to PyPI, so the owner identity must NEVER be hardcoded in
source — it comes entirely from ``athenaeum.yaml``:
```
owner:
  uid: <owner-person-uid>                # canonical owner person UID
  google_contact: people/<contact-id>    # owner Google contact id
  aliases: ["<your_user_handle>", ...]   # optional name/handle aliases
  emails: ["<you@example.com>", ...]     # optional owner addresses
```

Aliases used for name matching must be FULL names (≥2 tokens); a
single-token alias is ignored for name matching so it cannot absorb
every stranger who shares that one name.

``emails`` lists the owner's OWN mailbox addresses. It is not a match
signal — nothing binds a page to the owner because it shares an address.
It is an EXCLUSION list: the person merge refuses to union one of these
onto a page that is not the owner's, so a contaminated import fragment
cannot silently attribute the operator's mailbox to an unrelated contact
Addresses are lowercased and blanks dropped.

Returns a normalized dict ``{"uid", "google_contact", "aliases", "emails"}``
when at least one usable field is set, else ``None``. A ``None`` return
makes every owner-aware behavior (auto-bind, owner join keys, ``user_*``
routing, the merge address guard) inert so the package works for any user
with no owner configured. No default is seeded into ``_DEFAULTS`` — an unset owner is genuinely empty.

### `resolve_owner_asserter`

- **YAML path:** `owner.asserter`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Return the owner's OIDC ``asserter`` identity block, or ``None``.

Read from ``owner.asserter`` in ``athenaeum.yaml``. Used by
``repair --backfill-sources`` to stamp ``on_behalf_of`` on a
``user-stated`` upgrade WHEN a durable identity is configured. Transcripts
carry no OIDC identity, so an unset block leaves ``on_behalf_of`` absent
(the fallback). Returns the raw dict unchanged for
`athenaeum.models.asserter_identity_key` to key on; a non-dict or
empty block is inert.

### `resolve_owner_bridge_memory_types`

- **YAML path:** `owner.bridge_memory_types`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `['user']`
- **Precedence:** `athenaeum.yaml` > code default

Return the auto-memory ``memory_type`` values bridged to the owner page.

Read from ``owner.bridge_memory_types`` in ``athenaeum.yaml``. A first-person
auto-memory note otherwise compiles only into ``wiki/auto-*.md``; every
note whose author-set ``memory_type`` is in this list is also handed to the
entity tier once per content, where the owner candidate classify and the
owner-verify merge file it on the owner page. It does nothing unless an
owner is configured (``owner.uid``) and that page resolves.

Default ``["user"]``: ``user`` is the type an author gives a note about the
person themselves. ``feedback`` is excluded on purpose, since those notes
are mostly standing instructions to the assistant and would flood the
owner's Preferences section with operating rules. An explicitly empty list
disables the bridge. Unknown type names are ignored; an absent key, or a
value that is not a list, falls back to the default.

## `person_registry`

### `resolve_person_registry_root`

- **YAML path:** `person_registry.root`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `<knowledge_root>/wiki`
- **Precedence:** `athenaeum.yaml` (relative to `knowledge_root`) > code default

Resolve the on-disk root `athenaeum.person_registry.PersonRegistry`
scans for ``type: person`` pages.

Default: ``<knowledge_dir>/wiki`` — the SAME directory
`athenaeum.models.EntityIndex` already scans. This is deliberate
backward compatibility: demotes ``type: person`` pages out of
the general entity-index NAME keys (see
`athenaeum.models.DEMOTED_NAME_MATCH_TYPES`), but does not itself
move a single file — a person page keeps living wherever it already
lives on disk, under ``wiki/`` by default, so this resolver has to keep
pointing there for `athenaeum.person_registry.PersonRegistry`
to find anything. An operator who relocates person pages out of
``wiki/`` (a corpus-layout change this module does not perform itself)
sets ``person_registry.root`` (relative paths resolve against
*knowledge_dir*; an absolute path is used as-is) to repoint this
WITHOUT a code change.

No env override: unlike a run-level budget knob, this is a structural
corpus-layout fact an operator sets once (if ever), not a per-invocation
dial — so it is yaml-only.

## `pii`

### `resolve_pii_hazard_classifier_interpreter`

- **YAML path:** `pii.hazard_classifier.interpreter`
- **Environment variable:** `ATHENAEUM_MAYA_PYTHON`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``pii.hazard_classifier.interpreter`` (env ``ATHENAEUM_MAYA_PYTHON``, default unset).

A Python interpreter with ``torch``/``transformers`` installed, that
`athenaeum.yesno.SubprocessYesNoScorer` launches as a CHILD
process — keeps those packages out of the deploy
venv and out of this process's own crash domain. Unset means the
classifier is unavailable and every mode falls back to regex-only.

### `resolve_pii_hazard_classifier_mode`

- **YAML path:** `pii.hazard_classifier.mode`
- **Environment variable:** `ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE`
- **CLI flag:** —
- **Default:** `'none'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``pii.hazard_classifier.mode`` (env ``ATHENAEUM_PII_HAZARD_CLASSIFIER_MODE``,
default ``"none"``).

 (Vitruvius design): gates whether Maya (a local
yes/no cross-encoder) scores the post-allowlist email/phone tokens
``storage lint-pii`` and ``merges recompare`` already found via regex.

- ``"none"`` (the default) is byte-identical to pre-
 behaviour: no scoring, no ledger, no classifier import.
- ``"shadow"`` scores those tokens and appends one ledger line per
 token under the cache directory — it never changes a verdict or the
 gate's exit code.
- ``"prefilter"`` (operator ruling of 2026-10-25)
 lets the model DECIDE a candidate, but only on the phone axis and
 only outside the abstention band: a PHONE-shaped candidate that is a
 bare 10-to-12-digit identifier run clears the regex flag below the
 band and keeps it above, while anything inside the band — and every
 EMAIL-shaped candidate, in every mode — stays regex-decided. The
 shadow adjudication found Maya wrong on every email-axis "no" and
 right on every phone-axis one, which is exactly why the axes differ.
 An allowlist entry and a sticky off-corpus "is PII" verdict both
 still win over any score.

An unrecognized value raises `PiiHazardClassifierConfigError`
naming the key — env beats yaml beats default, mirroring
`athenaeum.decision_provider.resolve_decision_provider`.

### `resolve_pii_hazard_classifier_timeout_secs`

- **YAML path:** `pii.hazard_classifier.timeout_secs`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `300.0`
- **Precedence:** `athenaeum.yaml` > code default

``pii.hazard_classifier.timeout_secs`` (yaml only, default ``300.0``).

A whole-batch bound on the out-of-process Maya worker — expiry means the batch is unavailable, never a partial
score. No env override is offered for this knob (the interpreter and
weights paths are the operator-facing knobs that matter at startup; this
is a tuning value). A non-numeric yaml value falls back to the default
with a WARNING, mirroring `env_number`'s malformed-value policy
for every other numeric knob in this module.

### `resolve_pii_hazard_classifier_weights_path`

- **YAML path:** `pii.hazard_classifier.weights_path`
- **Environment variable:** `ATHENAEUM_MAYA_WEIGHTS_PATH`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

``pii.hazard_classifier.weights_path`` (env ``ATHENAEUM_MAYA_WEIGHTS_PATH``, default unset).

The local Maya weights directory. Reuses the
eval script's existing env var name
(``scripts/eval_maya_pii_hazard.py:WEIGHTS_PATH_ENV``) rather than
inventing a second one for the same artifact. Unset means the classifier
is unavailable and every mode falls back to regex-only — there is no
implicit download, ever, and no path default: the only paths that exist
today sit under lane scratch (``~/.local/state/occam-lanes/``), which
must never become a code default.

## `pricing`

### `resolve_model_rates`

- **YAML path:** `pricing`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the per-MTok pricing table from ``athenaeum.yaml``'s ``pricing:``
section.

``pricing.<prefix>: [input_usd_per_mtok, output_usd_per_mtok]`` — the SAME
longest-prefix-match convention `athenaeum.models._rates_for_model`
already uses for the code-default table, so a dated model id
(``claude-sonnet-4-6-20260301``) still resolves via the shortest prefix
that matches. Only a yaml layer exists for this knob — no env-var
override (a whole pricing TABLE is not the single scalar the existing
``ATHENAEUM_*`` env convention fits) and, deliberately, no per-prefix code
default merged in HERE: this function returns EXACTLY what
``athenaeum.yaml`` says, nothing more. See
`athenaeum.models.configure_model_rates` for what an empty return
does at the call site (falls back to the code-default table WHOLESALE,
not per missing prefix) and the issue's "Design decision" for why a
per-prefix merge (yaml overlaying the code table, which stays the floor
for anything yaml omits) was rejected: an omission in yaml would keep
silently reading the code default — the invisible second source of truth
the startup preflight (`preflight_model_rates`) exists to kill
for a model a run actually resolves to.

Schema contract ("Schema note for the implementer"): **one rate per
prefix, no mode dimension.** A prefix key cannot express a time-boxed
promo rate (Sonnet 5's introductory $2/$10 through 2026-08-31 — Occam
decision 2026-07-31, deliberately not encoded: a prefix-keyed rate cannot
expire, so a promo would go silently wrong the day it ends) or a
per-request-mode rate (Opus 5's ``speed: "fast"`` $10/$50 — athenaeum does
not use fast mode). Both are explicitly out of scope for; if either is
ever needed, it is a schema change here (e.g. a mode-keyed sub-block), not
a workaround layered on top of this function.

Malformed entries WARN and are REJECTED (excluded from the returned
dict — treated as unset for that prefix), mirroring
`athenaeum.provider.resolve_max_tokens`'s malformed-override
convention rather than inventing a new one: wrong arity (not exactly 2
elements), a non-numeric element, a ``bool`` element (``bool`` is an
``int`` subclass — ``[true, false]`` must not silently become
``[1.0, 0.0]``), or a negative rate.

## `privacy`

### `resolve_privacy_rules`

- **YAML path:** `privacy.rules`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

The ``privacy`` block that holds ``privacy.rules``, as written.

``None`` when there is none. ``athenaeum.storage.load_config`` adds one rule for
each ``privacy-rules/*.yaml`` file of the knowledge root.
`athenaeum.privacy_rules` validates the block.

Precedence: yaml ``privacy.rules`` > code default (no written rules; the shipped
rule still applies). No environment variable.

``privacy.labels`` (``key``, ``order``, ``unlabelled``, ``private_part.store``) keeps
a note with a stricter label off a looser page, and keeps such a note out of commits
of ``raw/`` whatever ``librarian.hold_unscreened_raw`` says; see
`athenaeum.page_labels`. Without ``order``, ``unlabelled`` and ``private_part``
it does neither. ``key`` alone names the frontmatter field that rules with
``select: {label:...}`` read.

## `push_budget`

### `resolve_push_token_budget`

- **YAML path:** `push_budget.tokens_per_turn`
- **Environment variable:** `ATHENAEUM_PUSH_TOKEN_BUDGET`
- **CLI flag:** —
- **Default:** `1200`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the unprompted push budget in tokens-per-turn.

The one documented dial for how much recall pushes into a turn
unprompted — deliberately "the entire expensive-and-noisy dial" per
that issue's AC. Enforced at
`athenaeum.recall_service._recall_via_backend`'s ``unprompted=True``
path: hits are greedily packed, in their existing relevance order,
while the running token total (`athenaeum.push_metrics.estimate_tokens`)
stays within this budget — a hit that would exceed it is skipped, never
truncated. (removed the retrieval-cost-tier
restriction and coordinate-fit re-ranking that used to sit in front of
this budget check, and retired the tier vocabulary
itself — selection lives in `athenaeum.context._apply_budget` and
in the per-turn recall hook.)

Precedence: ``ATHENAEUM_PUSH_TOKEN_BUDGET`` env > ``push_budget.tokens_per_turn``
yaml > ``1200``. A malformed env value WARNs and falls through (see
`env_number`); a non-int / ``<= 0`` yaml value falls through to
the default. No seed in ``_DEFAULTS``.

## `push_metrics`

### `resolve_push_metrics_enabled`

- **YAML path:** `push_metrics.enabled`
- **Environment variable:** `ATHENAEUM_PUSH_METRICS_ENABLED`
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve whether push-precision/coverage instrumentation runs.

ON by default: it is passive measurement — one small append-only JSONL
row per recall push and per session-end reference determination, both
under the cache dir, never inside the wiki corpus — and the whole point
of the v6 memory-model epic's precision baseline is that it starts
recording BEFORE any later slice changes what recall pushes. Precedence:
``ATHENAEUM_PUSH_METRICS_ENABLED`` env > ``push_metrics.enabled`` yaml >
``True``. Any env value other than a falsey token (``0`` / ``false`` /
``no`` / ``off``, case-insensitive) is truthy; a non-bool yaml value falls
through to the default. No seed in ``_DEFAULTS`` — mirrors
`resolve_spend_ledger_enabled`'s shape exactly.

### `resolve_push_record_query_terms`

- **YAML path:** `push_metrics.record_query_terms`
- **Environment variable:** `ATHENAEUM_PUSH_RECORD_QUERY_TERMS`
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve whether a push ledger row records its extracted query terms
and the extractor that produced them.

ON by default. The ledger otherwise holds only opaque page ids, a query
hash and token counts; these terms are the one free-text-derived field it
carries, so the default is a judgement, made for this reason: the terms
are what separates "the extractor picked the wrong terms" from "ranking
missed", and a measurement field that is off records nothing until
someone has already lost the data they needed. The risk is bounded: the
prompt itself is never stored, only the few short topic terms the
extractor derived from it (at most 12, each cut to 64 characters), in the
same local cache-dir ledger as the pushed-page ids, which never enters
the wiki corpus. A deployment that treats a topic word as sensitive
should set this ``false``: new rows then carry neither field. Precedence:
``ATHENAEUM_PUSH_RECORD_QUERY_TERMS`` env >
``push_metrics.record_query_terms`` yaml > ``True``. Any env value other
than a falsey token (``0`` / ``false`` / ``no`` / ``off``,
case-insensitive) is truthy; a non-bool yaml value falls through to the
default. No seed in ``_DEFAULTS``.

## `recall`

### `resolve_recall_cap_ceiling`

- **YAML path:** `recall.cap.ceiling`
- **Environment variable:** `ATHENAEUM_RECALL_CAP_CEILING`
- **CLI flag:** —
- **Default:** `7`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the push-path relevance-bounded cap's ceiling.

Precedence: ``ATHENAEUM_RECALL_CAP_CEILING`` env > ``recall.cap.ceiling``
yaml > `RECALL_CAP_CEILING_DEFAULT`, mirroring
`resolve_push_token_budget`'s own env > yaml > default shape. A
malformed env value WARNs and falls through (see `env_number`); a
non-int / ``<= 0`` yaml value falls through to the default. YAML shape:
```
recall:
  cap:
    ceiling: 7
```

This is the PUSH-PATH ceiling only -- an explicit ``recall`` MCP call
keeps passing its own ``top_k`` (default 5, unaffected by this
resolver) as the cap function's limit; see
`athenaeum.search.apply_relevance_cap`'s docstring for the shared
mechanism both callers use.

### `resolve_index_globs (exclude_globs)`

- **YAML path:** `recall.exclude_globs`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None` (unset — index everything)
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``(include_globs, exclude_globs)`` for corpus scoping.

COULD-tier footprint/relevance knob. Default (unset) returns
``(None, None)`` — index everything — because the Apollo contact wikis
are legitimate name-recall targets and must stay indexed by default.

### `resolve_extra_intake_roots`

- **YAML path:** `recall.extra_intake_roots`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `[]` (yaml default is `["raw/auto-memory", "raw/claude-session", "raw/remote-session"]`; relative entries resolve against `knowledge_root` and relative entries that aren't real directories are dropped with a warning; an absolute entry that isn't a directory fails the config load)
- **Precedence:** `athenaeum.yaml` > code default

Resolve configured extra intake roots to absolute `Path` values.

Values under ``recall.extra_intake_roots`` that are relative are
resolved against ``knowledge_dir``; absolute paths are passed through.
Missing relative directories are dropped (with a warning) — a half-initialized
knowledge base (no ``raw/auto-memory`` yet) should not break index
rebuild. An absolute entry that is missing or is not a directory is an error
when the configuration is loaded (`StorageConfigError` naming the path),
because each one is declared as an intake root the store reads, read only
(no step is needed for a configuration that already names one). Returns an
empty list when no extras are configured.

With *include_missing* every declared folder is returned, there now or not,
which is what asking whether a file is really gone needs.

### `resolve_recall_hybrid`

- **YAML path:** `recall.hybrid`
- **Environment variable:** `ATHENAEUM_RECALL_HYBRID`
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``recall.hybrid`` -- the vector-backend RRF fusion opt-out.

DEFAULT ON. This is the opt-OUT knob for the reciprocal-rank-fusion
hybrid the vector dispatch path in the ``recall_search`` MCP tool
applies by construction: fetch a second ranked list from the FTS5
backend over the same index root, apply each backend's OWN relevance
floor (see ``resolve_recall_relevance_floor`` and the per-backend
direction ``meets_relevance_floor`` keeps intact) to its own list
BEFORE fusion, then combine via reciprocal rank fusion (``k=60``) and
truncate to ``top_k`` -- never applying a floor to the fused score
itself. See ``recall_search``'s hybrid block for the mechanics, and see
the PR body for why RRF (rank-based, so it needs no
cross-backend score normalisation) was chosen over a proper-noun boost.

Only the ``vector`` dispatch path ever calls this. The ``fts5`` and
``keyword`` paths do not consult it at all -- "default off for fts5" is
true by construction, not by a stored default here, which is what keeps
every fts5-only caller (including the offline recall-covers-grep eval's
fts5 half) byte-identical to before this issue.

SIDE EFFECT WORTH NAMING (review): with this on
(the default), a ``vector``-backend call now ALSO resolves and applies
``recall.relevance_floor.fts5`` (and its ``push.fts5`` sibling for the
unprompted path) to the FTS5 side list it fuses in, even though the
caller never selected ``fts5`` as its own backend. An operator who
configures an fts5 floor for the fts5 dispatch path only, without
realizing a vector call now reads it too, would see that floor start
influencing vector recall output the moment this knob is on (which it
is, by default). Setting ``recall.hybrid: false`` is the way to opt a
deployment back out of that coupling, in addition to opting out of
fusion itself.

``recall.hybrid`` accepts TWO yaml shapes, both read here: a plain
``bool`` (the original shape), or a dict whose own ``enabled`` key is
the bool (the shape `resolve_recall_hybrid_fts5_weight`'s
``fts5_weight`` sibling key lives under) -- a dict with no ``enabled``
key present is treated as opted-in (``True``), so adding
``fts5_weight:`` alone, without also repeating ``enabled: true``, does
not silently turn hybrid off.

Precedence: ``ATHENAEUM_RECALL_HYBRID`` env (``1``/``true``/``yes``/``on``,
case-insensitive, and their negations for false) > ``recall.hybrid``
yaml (``bool``, or ``dict`` with an ``enabled`` key) > default ``True``.
No seed in ``_DEFAULTS``.

### `resolve_recall_hybrid_fts5_weight`

- **YAML path:** `recall.hybrid.fts5_weight`
- **Environment variable:** `ATHENAEUM_RECALL_HYBRID_FTS5_WEIGHT`
- **CLI flag:** —
- **Default:** `1.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``recall.hybrid.fts5_weight`` (/).

The FTS5 (``secondary``) list's weight in
`athenaeum.search.reciprocal_rank_fusion`'s hybrid dispatch --
an independent lever investigated for the cross-lane regression
's FTS5 body-indexing PR exposed, and MEASURED NOT TO FIX
IT without breaking far more than it fixed (see that function's own
docstring and `athenaeum.recall_settings.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT`'s
own comment for the swept values). Only meaningful when
`resolve_recall_hybrid` is on -- resolved and read from the SAME
nesting.

Default `athenaeum.recall_settings.RECALL_HYBRID_FTS5_WEIGHT_DEFAULT` (``1.0``,
a no-op) -- see that constant's own comment for the sweep: any value
below ``1.0`` in a ``{0.9, 0.8, 0.7, 0.6, 0.5, 0.4}`` sweep produced the
IDENTICAL 32-failure set (28 new regressions beyond the four this issue
targets, none of the four actually fixed) -- a uniform down-weight
breaks the many cases that rely on a full-weight secondary-only rescue
(the mechanism this whole feature exists for) long before
it weakens the specific moderately-ranked-both-list hits causing the
four regressions.

Re-swept directly on the real embedder for (the
stand-in sweep above predates a real-model measurement existing at
all): at the now-shipped ``guard_rank=1``, every ``fts5_weight`` in the
issue's grid (``{0.5, 0.75, 1.0, 1.5, 2.0, 3.0}``) produced the SAME
real-model failure count -- this knob changes nothing at any swept
value once ``guard_rank`` is at its own winning default, so it stays at
``1.0`` (closest to the tie-break's identity value) rather than moved.
See ``docs/measurements/recall-hybrid-fusion-sweep.md`` for the full
96-combination table.

Precedence: ``ATHENAEUM_RECALL_HYBRID_FTS5_WEIGHT`` env (any float) >
``recall.hybrid.fts5_weight`` yaml (only read when ``recall.hybrid`` is
the dict shape -- the plain-``bool`` shape has no sibling key to read
from) > the search-module default. A malformed env value WARNs and
falls through (see `env_number`); a non-numeric or out-of-range
(``< 0`` or ``> 1``) yaml value is ignored the same way -- a weight
outside ``[0, 1]`` would either invert the intended "at most as strong
as primary" relationship or make the secondary list actively
subtractive, neither of which this knob is meant to express.

### `resolve_recall_hybrid_guard_rank`

- **YAML path:** `recall.hybrid.guard_rank`
- **Environment variable:** `ATHENAEUM_RECALL_HYBRID_GUARD_RANK`
- **CLI flag:** —
- **Default:** `1`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``recall.hybrid.guard_rank`` (/).

The rank-guard threshold `athenaeum.search.reciprocal_rank_fusion`'s
hybrid dispatch passes as ``guard_rank`` -- an independent lever
investigated for the cross-lane regression 's FTS5
body-indexing PR exposed, and MEASURED NOT TO FIX IT (see that
function's own docstring, and `RECALL_HYBRID_GUARD_RANK_DEFAULT`'s
own comment, for the swept values and why). A hit present in only ONE
of the vector/fts5 lists, ranked at or better than this threshold
WITHIN that list, cannot be crowded out of the fused result by a hit
both lists agree on only moderately.

Default `athenaeum.recall_settings.RECALL_HYBRID_GUARD_RANK_DEFAULT` (``1``) -- superseding the earlier ``0`` (OFF) default,
which was picked on a mismatched stand-in/real-model instrument (see
that issue's Motivation). Re-swept directly on the real embedder:
``guard_rank=1`` strictly reduces real-model failures relative to fully
unguarded fusion, with no regression on any real-model case that
previously passed. The original "no movement in the default (offline
stand-in) selection's pass/xfail set" claim does NOT hold on the
-corrected default instrument: re-measured directly,
``guard_rank=1`` still wins on failure count (6 vs 7 at
``guard_rank=0``) but changes WHICH cells fail -- see
`athenaeum.recall_settings.RECALL_HYBRID_GUARD_RANK_DEFAULT`'s own comment
and the committed sweep (``docs/measurements/
recall-hybrid-fusion-sweep.md``) for the winner-selection detail.
Values above ``1`` were re-measured on the real embedder too (the
issue's own swept grid, ``{0, 1, 2, 3}``) and regress: ``guard_rank=2``
or ``3`` newly crowds out the ``person_not_repo`` disambiguation guard
at BOTH scales (ineligible under winner rule (a)) -- the same
protect-too-much failure mode the cross-lane-regression
sweep found on the stand-in, now reproduced directly on the real
model.

Precedence: ``ATHENAEUM_RECALL_HYBRID_GUARD_RANK`` env (a non-negative
int; ``0`` explicitly disables guarding) > ``recall.hybrid.guard_rank``
yaml (only read when ``recall.hybrid`` is the dict shape) > the
search-module default. A malformed env value WARNs and falls through
(see `env_number`); a non-int or negative yaml value is ignored
the same way.

### `resolve_recall_hybrid_k`

- **YAML path:** `recall.hybrid.k`
- **Environment variable:** `ATHENAEUM_RECALL_HYBRID_K`
- **CLI flag:** —
- **Default:** `60`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``recall.hybrid.k`` (/).

The RRF constant `athenaeum.search.reciprocal_rank_fusion`'s
hybrid dispatch passes as ``k`` -- an independent lever investigated
for the cross-lane regression 's FTS5 body-indexing PR
exposed, alongside ``fts5_weight`` down-weighting and rank-guarding
(see `athenaeum.search.reciprocal_rank_fusion`'s own docstring
for the full mechanism and the swept values). A smaller ``k`` sharpens
rank discrimination within each list -- at the extreme (``k=1``) this
fixed ONE of the four regressions (``core/person_not_repo``'s guard)
but not the other three, and introduced common exact-score ties
decided by dict-insertion order rather than genuine relevance --
measurably not a safe default.

Default `athenaeum.recall_settings.RECALL_HYBRID_K_DEFAULT` (``60``, matching
`athenaeum.search.reciprocal_rank_fusion`'s own unweighted
default -- a no-op) -- see that constant's own comment for the sweep
(``k`` in ``{1, 2, 3, 5, 8, 10, 15, 20, 30}`` against the four measured
regressions) and the root-cause finding: the four regressions trace to
the FTS5 arm's OWN ranking (or a page's absence from both candidate
lists entirely), not to how fusion weighs two otherwise-good rankings
-- no fusion parameter can fix that from this side.

Re-swept directly on the real embedder for: at the
now-shipped ``guard_rank=1``, every ``k`` in the issue's grid
(``{10, 20, 30, 60}``) produced the SAME real-model failure count -- a
four-way tie, resolved by the winner rule's tie-break (larger ``k``
preferred among ties) in favour of ``k=60``, which is also
`athenaeum.search._DEFAULT_RRF_K` (the RRF-standard value). Kept
equal to it rather than moved. See ``docs/measurements/recall-hybrid-fusion-sweep.md`` for
the full 96-combination table.

Precedence: ``ATHENAEUM_RECALL_HYBRID_K`` env (a positive int) >
``recall.hybrid.k`` yaml (only read when ``recall.hybrid`` is the dict
shape) > the search-module default. A malformed env value WARNs and
falls through (see `env_number`); a non-int or non-positive
yaml value is ignored the same way (``k=0`` divides by the raw rank
alone, which is a valid RRF variant but not one this knob is meant to
express -- pass a real positive int).

### `resolve_index_globs (include_globs)`

- **YAML path:** `recall.include_globs`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None` (unset — index everything)
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``(include_globs, exclude_globs)`` for corpus scoping.

COULD-tier footprint/relevance knob. Default (unset) returns
``(None, None)`` — index everything — because the Apollo contact wikis
are legitimate name-recall targets and must stay indexed by default.

### `resolve_push_context_carryover`

- **YAML path:** `recall.push_context_carryover`
- **Environment variable:** `ATHENAEUM_PUSH_CONTEXT_CARRYOVER`
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve whether the per-turn push carries the previous turn into topic
extraction.

When on, the per-turn hook reads the previous user message and the end of
the assistant's last reply from the session transcript and gives them to
the topic extractor together with the new prompt, and a prompt under 8
characters gets a search when such a previous turn exists. When off, the
extractor sees the new prompt alone and short prompts are skipped, exactly
as before this switch existed.

Precedence: ``ATHENAEUM_PUSH_CONTEXT_CARRYOVER`` env (``1``/``true``/
``yes``/``on`` enable, any other value disables, case-insensitive) >
``recall.push_context_carryover`` yaml (a bool; anything else falls
through) > `PUSH_CONTEXT_CARRYOVER_DEFAULT`. YAML shape:
```
recall:
  push_context_carryover: true
```

The ``athenaeum-claude-hook`` adapter resolves this with no yaml config,
so for the hook set the environment variable, in the hook's environment
or in the hook cache's ``config.env`` (which the adapter loads).

### `resolve_push_excerpt_chars`

- **YAML path:** `recall.push_excerpt_chars`
- **Environment variable:** `ATHENAEUM_PUSH_EXCERPT_CHARS`
- **CLI flag:** —
- **Default:** `600`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-turn push's top-hit excerpt length in characters

Precedence: ``ATHENAEUM_PUSH_EXCERPT_CHARS`` env > ``recall.push_excerpt_chars``
yaml > `PUSH_EXCERPT_CHARS_DEFAULT`. ``0`` turns the excerpt off
(the push is then the bare breadcrumb it was before), and is honoured from
either source. A negative or malformed env value WARNs or falls through
(see `env_number`); a non-int / negative yaml value falls through to
the default. A value above `PUSH_EXCERPT_CHARS_MAX` is clamped to it.
YAML shape:
```
recall:
  push_excerpt_chars: 600
```

### `resolve_recall_relevance_floor`

- **YAML path:** `recall.relevance_floor.<backend>` (see docstring — the `unprompted` call path resolves a sibling, push-specific key)
- **Environment variable:** per-backend (see docstring)
- **CLI flag:** —
- **Default:** `None` (no floor — today's behavior, unchanged, until an operator opts in)
- **Precedence:** environment variable > `athenaeum.yaml` > `None`

Resolve the recall relevance floor for one (backend, call path).

``None`` — the value at every precedence level, for every backend and
both call paths, until an operator opts in — means NO FLOOR: today's
behavior, unchanged. That is the acceptance criterion this function
exists to satisfy: merging it changes no existing recall output.

This is the MECHANISM, not the tuning. Two of the issue's four open
design questions are settled here at the mechanism-SHAPE level (not the
value level), and recorded rather than left ambiguous:

* absolute vs. relative-to-the-result-set threshold -> ABSOLUTE. Each
 hit's own score is compared against a fixed configured number.
* per-backend vs. one normalized cross-backend confidence -> PER-BACKEND.
 FTS5's ``rank`` and the keyword scorer's additive score are different
 scales with different "better" directions (see
 `athenaeum.search.meets_relevance_floor`), so this resolves and
 compares in each backend's own units rather than inventing a
 normalization this issue does not scope. A normalized layer could
 still be built on top later without reshaping this resolver.

The other two open questions are genuinely NOT decided here: whether the
push path should in practice be set stricter than explicit recall (this
function only makes that independently *settable* via ``unprompted``,
AC3 — it expresses no opinion on which, if either, should be stricter),
and whether a below-floor hit should be suppressed or surfaced as
low-confidence (`athenaeum.search.meets_relevance_floor` only
supports suppression — marking is a rendering decision for the
follow-up).

Precedence per (backend, path): env var > ``recall.relevance_floor``
yaml > ``None``. Vars: ``ATHENAEUM_RECALL_MIN_SCORE_FTS5`` /
``ATHENAEUM_RECALL_MIN_SCORE_KEYWORD`` for an explicit ``recall_search``
call; ``ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5`` /
``ATHENAEUM_RECALL_PUSH_MIN_SCORE_KEYWORD`` for the ``unprompted=True``
push path. YAML shape:
```
recall:
  relevance_floor:
    fts5: -6.0
    keyword: 12.0
    push:
      fts5: -3.0
      keyword: 20.0
```

``"vector"`` is in the allowlist too, YAML-only: unlike
``fts5``/``keyword``, it has no corresponding entry in
``_RECALL_FLOOR_ENV`` (adding a vector-suffixed env var pair is not here's scope), so a vector floor can only be set via
``recall.relevance_floor.vector`` / ``...push.vector`` in yaml -- the
env-var precedence step below is simply a no-op for it. gate 2, the
comparison DIRECTION for a vector floor once resolved, is
`athenaeum.search.meets_relevance_floor`,
not this function.

A genuinely unrecognized ``backend_name`` (anything other than
``"fts5"``, ``"keyword"``, or ``"vector"``) always resolves to ``None``:
no floor is applied regardless of config. A malformed env value WARNs
and falls through to yaml/default (see `env_number`); a
non-numeric yaml value is ignored the same way.

### `resolve_recall_sub_pages_cap`

- **YAML path:** `recall.sub_pages_cap`
- **Environment variable:** `ATHENAEUM_RECALL_SUB_PAGES_CAP`
- **CLI flag:** —
- **Default:** `5`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve how many of a parent hit's sub-pages ``recall`` names on its
``**Sub-pages:**`` line before folding the rest into a remainder count

Precedence: ``ATHENAEUM_RECALL_SUB_PAGES_CAP`` env > ``recall.sub_pages_cap``
yaml > ``5``. A malformed env value WARNs and falls through (see
`env_number`); a non-int / ``<= 0`` yaml value falls through to
the default. No seed in ``_DEFAULTS``. The cap is
applied AFTER the same read filters the hit itself passed
through (`athenaeum.recall_service._render_relation_lines`) — a
sub-page the caller may not see is excluded before this cap, and
therefore before the remainder count, ever sees it.

## `screening`

### `resolve_screening`

- **YAML path:** `screening.medical.action`
- **Environment variable:** `ATHENAEUM_SCREEN_MEDICAL`
- **CLI flag:** —
- **Default:** `{'medical': {'action': 'off', 'access': 'personal'}}`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve intake-screening settings for ``remember``.

Returns ``{"medical": {"action", "access"}}``. This first slice screens
only the ``medical`` category; the action is one of ``off`` (default) /
``label_restrict``. Precedence per the module convention (env > yaml >
default, no seed in ``_DEFAULTS`` so the code default stays reachable):
``ATHENAEUM_SCREEN_MEDICAL`` env > ``screening.medical.action`` yaml >
``off``.

Raises `athenaeum.screening.ScreeningConfigError` on an invalid or
unsupported setting (unknown action, ``drop`` on medical, or a bad access
level) so a mis-configured operator gets a clear signal at serve time
rather than a silent no-op. ``label_restrict`` is inert until content
actually matches, so an ``off``/unset install never touches intake.

## `search_backend`

### `resolve_search_backend`

- **YAML path:** `search_backend`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'vector'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``search_backend`` -- which backend answers a recall query.

``"vector"`` is the shipped default: hybrid semantic search (chromadb
local embeddings) fused with FTS5 via reciprocal rank fusion, on by
default -- see `resolve_recall_hybrid` for that opt-out knob.
``"fts5"`` (SQLite FTS5, BM25 ranking, no extra dependencies) is the
opt-out: set ``search_backend: fts5`` in the yaml config to use it
exclusively. ``"keyword"`` (scan-on-query, zero setup) is also a valid
value but has no dedicated resolver of its own -- callers compare this
resolver's return value directly against the three recognized names.

When ``"vector"`` is configured but chromadb (the ``[vector]`` extra) is
not installed, `athenaeum.search.VectorBackend.query` degrades to
the ``fts5`` backend for that call with one logged warning and no
traceback -- this resolver itself reports only the CONFIGURED backend
name, not the one that actually answered a given call.

Precedence: yaml ``search_backend`` > code default (``"vector"``). No
dedicated environment variable.

## `sensitivity`

### `resolve_sensitivity_classes`

- **YAML path:** `sensitivity.classes`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the ``sensitivity.classes`` class-definition blocks (S1b).

Returns the raw (still-unvalidated) per-class mapping dicts keyed by class
name; `athenaeum.sensitivity.available_classes` validates each,
resolves ``inherits`` chains, and builds the
`athenaeum.sensitivity.SensitivityClass` objects. Returns an EMPTY
dict when unset — the shipped built-in ``pii`` class (defined in
`athenaeum.sensitivity._BUILTIN_CLASSES`, not here — this dict's
own source-of-truth rule, §2.4 of ``docs/design/sensitivity-class-vocabulary.md``)
is still resolved by ``available_classes`` regardless, so this resolver is
NOT seeded in ``_DEFAULTS``: seeding it here would make the code default
unreachable, the exact regression that rule exists to
prevent. Non-string keys and non-mapping values are dropped defensively
(a malformed entry is surfaced loudly later, at build time, with the
class name in the message — same posture as `resolve_storage_adapters`).

### `resolve_sensitivity_routing`

- **YAML path:** `sensitivity.routing`
- **Environment variable:** `ATHENAEUM_SENSITIVITY_ROUTING_ENABLED`
- **CLI flag:** —
- **Default:** `{'classes': {}, 'enabled': False}`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the ``sensitivity.routing`` config surface (design note §8).

Slice 1/4 of 's design note (`docs/design/sensitivity-value-routing.md`).

Returns ``{"enabled": bool, "classes": {<name>: {"action": "route"|"off"}}}``.
A separate axis from `resolve_sensitivity_classes` ('s
own ``sensitivity.classes.*`` — the *definition* of a class): this block
decides whether a matched class gets intercepted at intake, so a class
can be defined without being routed. This slice adds no behavior on its
own — nothing reads this resolver yet (for the slices that do).

Precedence per the module convention (env > yaml > default, no seed in
``_DEFAULTS`` so the code default stays reachable):
``ATHENAEUM_SENSITIVITY_ROUTING_ENABLED`` env (``true``/``false``,
case-insensitive) > ``sensitivity.routing.enabled`` yaml > ``False``
(dark by default — the whole stage is a no-op, byte-identical to
pre- behavior, until an operator opts in).

Each entry under ``sensitivity.routing.classes.<name>`` may set
``action`` to ``"route"`` or ``"off"``; when a class block is present but
``action`` is unset, it defaults to ``"route"`` (defining a class and
turning routing on is read as "protect it" unless the operator
explicitly opts the class out). A yaml boolean true (an unquoted ``on`` or
``yes``) means ``"route"``. A boolean false (an unquoted ``off`` or ``no``)
is refused, because it used to be ignored and left the class routed; so is
any other value that is not text.

``access.contact_details: {protect: <location>}`` forces
the contact class (`CONTACT_DETAILS_CLASS`) to ``route``. With the
switch otherwise off it sets ``enabled`` and switches every other defined
class ``off``, so only contact details are routed. ``access.contact_details:
readable`` sets the contact class to ``off``: its values are not routed, even
when ``sensitivity.routing.enabled`` is on and a ``storage.routes`` rule names
the class. Either choice overrides ``sensitivity.routing.classes.<contact
class>``.

Raises `SensitivityRoutingConfigError` on a malformed ``enabled``
value (yaml value that isn't a bool, or an env value that isn't
``true``/``false``), a malformed ``access.contact_details``, or an unknown
per-class ``action`` — fail loud, no
silent fallback, matching `athenaeum.screening.ScreeningConfigError`
/ `athenaeum.storage.StorageConfigError`'s existing posture.

## `serve`

### `resolve_serve_audit_log`

- **YAML path:** `serve.audit_log`
- **Environment variable:** `ATHENAEUM_SERVE_AUDIT_LOG`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve an explicit per-call remote-audit-log path override.

Returns the operator's override, or ``None`` to take the default --
``<cache_dir>/remote-audit.jsonl`` (see
`athenaeum.access.audit_log.default_audit_log_path`). This resolver only
ever returns an explicit override or ``None``; folding ``None`` with the
resolved cache directory is `athenaeum.access.audit_log.resolve_audit_log_file`'s
job, the same split `resolve_spend_ledger_path` /
`athenaeum.spend.resolve_ledger_path` already use for the spend
ledger, because the cache directory itself is not known inside this
module's resolvers.

One JSON line is appended per remote tool call -- a UTC timestamp, the
verified caller's identity, the tool name, a digest of its arguments
(never the argument text), the outcome, and which page uids came back
(never page text). Only written under ``--transport http`` with
``serve.auth.*`` configured; stdio and an unauthenticated HTTP server
write nothing here, as there is no verified caller to attribute a line
to. See ``docs/guides/remote.md``.

Precedence follows the repo convention CLI > env > yaml > default:

- ``cli_value`` -- the ``athenaeum serve --audit-log`` flag.
- ``ATHENAEUM_SERVE_AUDIT_LOG`` -- env var.
- ``serve.audit_log`` -- yaml string.
- ``None`` -- the default location under the cache directory.

An empty string at any tier means "use the default", matching
`resolve_serve_profile`'s empty-means-unset convention, rather than
resolving to a literal empty path.

### `resolve_serve_auth_allowed_clients`

- **YAML path:** `serve.auth.allowed_clients`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the optional client allowlist.

Returns the raw ``serve.auth.allowed_clients`` entries, or ``None`` when
the key is absent. ``None`` means the client is not consulted at all --
the behaviour before this setting existed. When it is set, a verified
token must name a listed client in its ``azp`` or ``client_id`` claim or
it is refused with the same 401 an invalid token gets; a token naming
neither (or two different ones) is refused too, so the allowlist fails
closed. Client ids are matched exactly, without case folding.

Each entry is a client id string, or a mapping
``{id: <client id>, read_only: true}``. A ``read_only`` client has the
write scope withheld even when its token carries it, so it can call read
tools only, and the write tools are left out of its ``tools/list``. The
cap only narrows: it never grants a scope the token lacks.

yaml only: a list of entries, or a comma-separated string of ids (all
with full access). There is no environment variable and no flag, because
neither has a shape for the per-client ``read_only`` cap.

Entries are validated, and an empty list refused, by
`athenaeum.access.serve_auth.build_serve_auth`. Raises
`athenaeum.access.serve_auth.ServeAuthError` here on a value that is
neither a list nor a string. No seed in ``_DEFAULTS``.

### `resolve_serve_auth_allowed_identities`

- **YAML path:** `serve.auth.allowed_identities`
- **Environment variable:** `ATHENAEUM_SERVE_AUTH_ALLOWED_IDENTITIES`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the identity allowlist.

Returns the set of ``sub`` values and issuer-verified email addresses
permitted to use this server, case-folded and de-duplicated, or ``None``
when nothing is configured. A verified token whose identity is not in the
set is refused with the same 401 an invalid token gets, so the endpoint is
not an oracle for the allowlist.

An EMPTY value resolves to ``None``, not to the empty set: the two would
be indistinguishable here, and the distinction is drawn one level up --
`athenaeum.access.serve_auth.build_serve_auth` refuses an empty allowlist
outright when any other ``serve.auth.*`` pin IS set, rather than reading
it as "every identity the issuer vouches for". That is the one reading a
typo produces, and on a public authorization server it means everyone who
can sign up.

Precedence follows the repo convention CLI > env > yaml > default:

- ``cli_value`` -- the ``--auth-allowed-identities`` flag's
 comma-separated value.
- ``ATHENAEUM_SERVE_AUTH_ALLOWED_IDENTITIES`` -- comma-separated env var.
- ``serve.auth.allowed_identities`` -- a yaml list (or comma string).
- ``None`` -- no allowlist configured.

Raises `athenaeum.access.serve_auth.ServeAuthError` on a yaml value that
is neither a list nor a string, and on a list entry that is not a string.
No seed in ``_DEFAULTS``.

### `resolve_serve_auth_clock_leeway`

- **YAML path:** `serve.auth.clock_leeway`
- **Environment variable:** `ATHENAEUM_SERVE_AUTH_CLOCK_LEEWAY`
- **CLI flag:** —
- **Default:** `60`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the ``nbf`` / ``iat`` clock-skew leeway in seconds.

A token whose ``nbf`` or ``iat`` is later than now plus this is refused.
Non-negative; ``0`` means no tolerance. Default
`athenaeum.access.serve_auth.DEFAULT_CLOCK_LEEWAY` (60). It does not widen
``exp``: an expired token is refused regardless.

Precedence CLI > env > yaml > default: ``cli_value``,
``ATHENAEUM_SERVE_AUTH_CLOCK_LEEWAY``, ``serve.auth.clock_leeway``.
Raises `athenaeum.access.serve_auth.ServeAuthError` on a negative or
non-integer value. No seed in ``_DEFAULTS``.

### `resolve_serve_auth_issuer`

- **YAML path:** `serve.auth.issuer`
- **Environment variable:** `ATHENAEUM_SERVE_AUTH_ISSUER`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the OAuth authorization server issuer.

Returns the issuer identifier whose signatures this resource server
trusts -- the value a bearer token's ``iss`` claim must carry, and the
base the JSON Web Key Set URI is derived from
(`athenaeum.access.serve_auth.JWKS_PATH`). ``None`` means no auth is
configured, which is the shipped default and keeps
``athenaeum serve --transport http`` refusing every non-loopback bind.

athenaeum never issues a token. Setting this names someone ELSE's
authorization server; see ``docs/modules/mcp.md``.

Precedence follows the repo convention CLI > env > yaml > default:

- ``cli_value`` -- the ``athenaeum serve --auth-issuer`` flag.
- ``ATHENAEUM_SERVE_AUTH_ISSUER`` -- env var.
- ``serve.auth.issuer`` -- yaml string.
- ``None`` -- no auth.

Raises `athenaeum.access.serve_auth.ServeAuthError` on a non-string yaml
value rather than falling through to ``None``. Falling through is the
unsafe direction for this one knob specifically: ``None`` here is what
LIFTS nothing and keeps the loopback-only refusal, but a half-read issuer
next to a configured resource would make the whole block look unset. The
URL itself is validated once, with the resource, by
`athenaeum.access.serve_auth.build_serve_auth`. No seed in ``_DEFAULTS``.

### `resolve_serve_auth_jwks_refetch_interval`

- **YAML path:** `serve.auth.jwks_refetch_interval`
- **Environment variable:** `ATHENAEUM_SERVE_AUTH_JWKS_REFETCH_INTERVAL`
- **CLI flag:** —
- **Default:** `60`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the minimum seconds between unknown-``kid`` key-set fetches.

A token whose ``kid`` is not in the cached key set triggers a fetch; at
most one such fetch happens per interval, and further unknown-``kid``
tokens inside it are refused without one. Non-negative (``0`` disables the
throttle); default
`athenaeum.access.serve_auth.DEFAULT_JWKS_REFETCH_INTERVAL` (60).

Precedence CLI > env > yaml > default: ``cli_value``,
``ATHENAEUM_SERVE_AUTH_JWKS_REFETCH_INTERVAL``,
``serve.auth.jwks_refetch_interval``. Raises
`athenaeum.access.serve_auth.ServeAuthError` on a negative or non-integer
value. No seed in ``_DEFAULTS``.

### `resolve_serve_auth_jwks_uri`

- **YAML path:** `serve.auth.jwks_uri`
- **Environment variable:** `ATHENAEUM_SERVE_AUTH_JWKS_URI`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the optional explicit JSON Web Key Set URL.

When set it is used verbatim, with no discovery. ``None`` (the default)
means: discover ``jwks_uri`` from the issuer's metadata, else derive
`athenaeum.access.serve_auth.JWKS_PATH` under the issuer. The URL is
validated as an absolute http(s) URL by
`athenaeum.access.serve_auth.build_serve_auth`.

Precedence CLI > env > yaml > default: ``cli_value``,
``ATHENAEUM_SERVE_AUTH_JWKS_URI``, ``serve.auth.jwks_uri``. Raises
`athenaeum.access.serve_auth.ServeAuthError` on a non-string yaml value.
No seed in ``_DEFAULTS``.

### `resolve_serve_auth_max_token_lifetime`

- **YAML path:** `serve.auth.max_token_lifetime`
- **Environment variable:** `ATHENAEUM_SERVE_AUTH_MAX_TOKEN_LIFETIME`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the optional access-token lifetime ceiling.

Seconds, positive. When set, a token whose ``exp - iat`` exceeds it is
refused, and so is one with no ``iat`` whose ``exp`` is further than this
from now. ``None`` (the default) sets no ceiling.

Precedence CLI > env > yaml > default: ``cli_value``,
``ATHENAEUM_SERVE_AUTH_MAX_TOKEN_LIFETIME``, ``serve.auth.max_token_lifetime``.
Raises `athenaeum.access.serve_auth.ServeAuthError` on a non-positive or
non-integer value rather than ignoring it. No seed in ``_DEFAULTS``.

### `resolve_serve_auth_resource`

- **YAML path:** `serve.auth.resource`
- **Environment variable:** `ATHENAEUM_SERVE_AUTH_RESOURCE`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve this server's canonical public resource URL.

Returns the URL that IS this process's audience: the value every bearer
token's ``aud`` claim must carry, the ``resource`` advertised in RFC 9728
protected resource metadata, and the identifier a client passes as the
``resource`` parameter when it asks the authorization server for a token.
One process serves exactly one audience (decision D3), which is why this
is a serve-time pin and not a per-request value.

It is NEVER read back from a token claim or a request parameter. A token
that carries an audience-like claim naming something broader is still
served this process's pin -- see
`athenaeum.access.serve_auth`'s module docstring.

Precedence follows the repo convention CLI > env > yaml > default:

- ``cli_value`` -- the ``athenaeum serve --auth-resource`` flag.
- ``ATHENAEUM_SERVE_AUTH_RESOURCE`` -- env var.
- ``serve.auth.resource`` -- yaml string.
- ``None`` -- no auth.

Raises `athenaeum.access.serve_auth.ServeAuthError` on a non-string yaml
value, for the same reason `resolve_serve_auth_issuer` does. No seed
in ``_DEFAULTS``.

### `resolve_serve_auth_scopes`

- **YAML path:** `serve.auth.scopes`
- **Environment variable:** `ATHENAEUM_SERVE_AUTH_SCOPES`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the read/write scope names.

Returns ``{"read": <name>, "write": <name>}`` -- the OAuth scope a caller
must hold to invoke a read tool and a write tool respectively -- or
``None`` to take `athenaeum.access.serve_auth.DEFAULT_READ_SCOPE` /
`athenaeum.access.serve_auth.DEFAULT_WRITE_SCOPE`. The read/write class of
each tool is NOT configurable: it is read off the tool's own MCP
``readOnlyHint`` annotation at registration, so it cannot drift from what
the server actually serves.

A mapping is the yaml spelling; a ``read=<name>,write=<name>`` string is
the CLI/env spelling. Both roles are required in both spellings --
`athenaeum.access.serve_auth.parse_scope_pair` refuses a single name rather
than applying it to both roles, because that would make the read scope
sufficient for every write tool.

Precedence follows the repo convention CLI > env > yaml > default:

- ``cli_value`` -- the ``--auth-scopes`` flag.
- ``ATHENAEUM_SERVE_AUTH_SCOPES`` -- env var, same ``read=,write=`` form.
- ``serve.auth.scopes`` -- a yaml mapping (or the same string form).
- ``None`` -- the default pair.

Raises `athenaeum.access.serve_auth.ServeAuthError` on anything it cannot
read as a complete pair, rather than falling back to the defaults: a
deployment that renamed its scopes and typo'd the rename would otherwise
silently enforce ``athenaeum:read``/``athenaeum:write``, which its
authorization server never issues, and every tool call would fail for a
reason the operator cannot see from the configuration. No seed in
``_DEFAULTS``.

### `resolve_serve_host`

- **YAML path:** `serve.host`
- **Environment variable:** `ATHENAEUM_SERVE_HOST`
- **CLI flag:** —
- **Default:** `'127.0.0.1'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the HTTP-transport bind address.

Precedence CLI > env > yaml > default, matching
`resolve_serve_transport`:

- ``cli_value`` — the ``--host`` flag.
- ``ATHENAEUM_SERVE_HOST`` — env var.
- ``serve.host`` — yaml.
- `DEFAULT_SERVE_HOST` (``127.0.0.1``).

The value is returned verbatim (whitespace-trimmed) and is deliberately
NOT validated here. This resolver answers only "which address did the
operator ask for"; whether that address may be bound with no auth issuer
configured is a separate, security-bearing decision, made by the loopback
bind guard in the ``serve`` command itself. Keeping the two
apart is what stops a mistyped or hostile address from falling back to
the loopback default and binding something nobody asked for — a resolver
that "corrected" it would make the refusal unreachable. Ignored entirely
under the ``stdio`` transport, which binds nothing.

### `resolve_serve_port`

- **YAML path:** `serve.port`
- **Environment variable:** `ATHENAEUM_SERVE_PORT`
- **CLI flag:** —
- **Default:** `8000`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the HTTP-transport TCP port.

Precedence CLI > env > yaml > default, matching
`resolve_serve_transport`:

- ``cli_value`` — the ``--port`` flag.
- ``ATHENAEUM_SERVE_PORT`` — env var.
- ``serve.port`` — yaml.
- `DEFAULT_SERVE_PORT` (``8000``).

Only a port in the usable TCP range 1-65535 is accepted; a non-numeric,
``bool``, or out-of-range value at any tier WARNs and falls through to
the next, per this module's malformed-value policy. Port 0 — which asks
the kernel for an arbitrary free port — is deliberately NOT accepted:
nobody can connect to a port they were never told, so a server whose
address changes on every restart is not something configuration should
be able to express. Ignored entirely under the ``stdio`` transport,
which binds nothing.

### `resolve_serve_profile`

- **YAML path:** `serve.profile`
- **Environment variable:** `ATHENAEUM_SERVE_PROFILE`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the serve-time profile preset.

Returns a validated `athenaeum.remote_policy.VALID_SERVE_PROFILES`
member, or ``None`` for no profile — which keeps every existing install
unchanged. ``remote`` is the one profile today: it presets the serve-time
tool allowlist and the excluded-fields pin for a server exposed to a
third-party host (see `athenaeum.remote_policy`).

Precedence follows the repo convention CLI > env > yaml > default:

- ``cli_value`` — the ``athenaeum serve --profile`` flag.
- ``ATHENAEUM_SERVE_PROFILE`` — env var.
- ``serve.profile`` — yaml string.
- ``None`` — no profile.

Raises `athenaeum.remote_policy.RemotePolicyError` on an
unrecognized value rather than warning and falling back, so
``athenaeum serve`` exits non-zero at startup instead of serving a WIDER
surface than the operator asked for — the same fail-loud posture
`resolve_screening` takes for the other serve-time safety pin, and
the documented exception to this module's warn-and-fall-back policy for
a knob whose silent default has a safety cost. No seed in ``_DEFAULTS``
so the code default stays reachable.

### `resolve_serve_sensitive_reads`

- **YAML path:** `serve.sensitive_reads`
- **Environment variable:** `ATHENAEUM_SERVE_SENSITIVE_READS`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the serve-time sensitive-reads pin.

Returns ``True`` (sensitive values are resolvable, the historical
behaviour), ``False`` (withheld), or ``None`` for "not set" — which lets
`athenaeum.remote_policy.build_remote_policy` fall back to the
active profile's default (``off`` under ``remote``) and keeps a server
with no serve-time pins at all unchanged. A plain ``bool`` could not
express that third state.

Precedence follows the repo convention CLI > env > yaml > default:

- ``cli_value`` — the ``athenaeum serve --sensitive-reads`` flag.
- ``ATHENAEUM_SERVE_SENSITIVE_READS`` — env var.
- ``serve.sensitive_reads`` — yaml string.
- ``None`` — not set.

The names this setting had before its rename are removed and each is
refused with the replacement named: the ``ATHENAEUM_SERVE_EXCLUDED_FIELDS``
env var and the ``serve.excluded_fields`` yaml key (see
``_REMOVED_CONFIG_KEYS``). The ``--excluded-fields`` flag is refused by
``cli.main`` before any parser runs.

The vocabulary is the words ``off`` / ``on``
(`athenaeum.remote_policy.VALID_SENSITIVE_READS_VALUES`), not a
bool, so YAML's permissive truthiness cannot quietly pick a side on a
PII-egress boundary; anything else raises
`athenaeum.remote_policy.RemotePolicyError` and
``athenaeum serve`` exits non-zero, exactly as
`resolve_serve_profile` does. No seed in ``_DEFAULTS``.

### `resolve_serve_tools`

- **YAML path:** `serve.tools`
- **Environment variable:** `ATHENAEUM_SERVE_TOOLS`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the serve-time tool ALLOWLIST.

Returns the set of MCP tool names this server process may register, or
``None`` for no allowlist (every tool, the existing behaviour). A tool
outside a non-``None`` allowlist is never registered, so it is ABSENT
from ``tools/list`` rather than present and refusing — see
`athenaeum.remote_policy`.

Precedence follows the repo convention CLI > env > yaml > default:

- ``cli_value`` — the ``athenaeum serve --tools`` flag's comma-separated
 value.
- ``ATHENAEUM_SERVE_TOOLS`` — comma-separated env var.
- ``serve.tools`` — a yaml list (or comma string).
- ``None`` — no allowlist.

Names are trimmed and case-folded but NOT validated here: whether a name
is a real tool is only knowable from what ``create_server`` actually
registers, so that check lives at startup in
`athenaeum.remote_policy.RemotePolicy.validate_tool_names` rather
than against a constant in this module that could drift. An explicitly
EMPTY value resolves to ``None`` (no allowlist) for the same reason
the sibling serve knobs treat a blank flag as unset — to narrow the
served surface you must name at least one tool. No seed in ``_DEFAULTS``.

### `resolve_serve_transport`

- **YAML path:** `serve.transport`
- **Environment variable:** `ATHENAEUM_SERVE_TRANSPORT`
- **CLI flag:** —
- **Default:** `'stdio'`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the ``athenaeum serve`` transport.

Precedence follows the repo convention CLI > env > yaml > default — the
same shape the sibling ``serve`` knobs use:

- ``cli_value`` — the ``--transport`` flag.
- ``ATHENAEUM_SERVE_TRANSPORT`` — env var.
- ``serve.transport`` — yaml.
- `DEFAULT_SERVE_TRANSPORT` (``stdio``).

The value is filtered against the closed vocabulary
`SERVE_TRANSPORTS` (case-insensitive, whitespace-trimmed). An
out-of-vocabulary value at any tier WARNs and falls through to the next
tier, per this module's malformed-value policy (see
`env_number`). The fallback direction is the safe one here:
every rejected value eventually lands on ``stdio``, which binds no
socket, so a typo cannot start a listener.

## `spend`

### `resolve_spend_account`

- **YAML path:** `spend.account`
- **Environment variable:** `ATHENAEUM_SPEND_ACCOUNT`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the spend-ledger ``account`` label (env > yaml > None).

An opaque operator-chosen name for whoever pays for this installation's
model calls, such as ``team-api-key`` or ``personal``. Every spend
record written while it is set carries it as ``account``, so a reader of
``spend.jsonl`` can attribute spend when one API key or subscription is
shared by several tools. It is a label only: athenaeum never derives it
from, or compares it with, the key or credential in use.

Precedence: ``ATHENAEUM_SPEND_ACCOUNT`` env > ``spend.account`` yaml >
``None``. ``None`` means "not configured", and the ledger then leaves the
``account`` key out of the record entirely (it never writes ``null``).
A blank value falls through to the next layer. A value that is not a
short token (``[A-Za-z0-9._-]``, 1 to 64 characters) is dropped with a
warning and resolves to ``None``; it never fails the run. One label per
installation: a run split across providers writes the same label on
every row.

### `resolve_spend_accounting_timezone`

- **YAML path:** `spend.accounting_timezone`
- **Environment variable:** `ATHENAEUM_SPEND_ACCOUNTING_TIMEZONE`
- **CLI flag:** —
- **Default:** the host's system-local timezone (see `_system_local_timezone`)
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the timezone the per-day spend ceilings account against.

Every per-day ceiling (`resolve_spend_max_tokens_per_day`,
`resolve_spend_max_usd_per_day`, and the weekly-percent derivation
in `resolve_spend_max_pct_per_day`) is enforced by
`athenaeum.spend.ceiling_tripped` against
`athenaeum.spend.spend_today`'s "since the start of the accounting
day" window — this is the knob that decides where that day BEGINS.

**Why this defaults to the system's local timezone, not UTC**: a per-day ceiling is an OPERATOR budget — "how much may be
spent today" means the operator's today. A UTC-midnight default silently
opens the accounting window mid-evening for any operator west of UTC:
for an operator in US Eastern time (UTC-4/-5), UTC midnight lands at
20:00/19:00 local — squarely inside a typical evening working session —
so that session can exhaust the WHOLE day's ceiling before a scheduled
job firing after local midnight (but still inside the SAME UTC calendar
day) ever gets a fresh window. That was observed in production: a
nightly librarian run at 02:16 local inherited a ceiling an evening
session had already exhausted three hours earlier, and compiled zero
entities on every observed night. Defaulting to UTC would leave this
starvation in place until an operator discovers the config key and sets
it themselves — exactly what makes it a bug rather than a setting. An
operator who already runs in UTC sees zero behavior change (their local
day already equals the UTC day).

Precedence: ``ATHENAEUM_SPEND_ACCOUNTING_TIMEZONE`` env >
``spend.accounting_timezone`` yaml > the system's local timezone (see
`_system_local_timezone`). Both the env var and the yaml key take
an IANA zone name (e.g. ``America/New_York``). A name
`zoneinfo.ZoneInfo` cannot resolve — a typo, or a name absent
from the running system's tzdata — WARNs and falls back to UTC rather
than raising: a malformed timezone string must never crash a run any
more than a malformed number does elsewhere in this module (see
`env_number`).

### `resolve_spend_ledger_enabled`

- **YAML path:** `spend.ledger_enabled`
- **Environment variable:** `ATHENAEUM_SPEND_LEDGER_ENABLED`
- **CLI flag:** —
- **Default:** `True`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve whether the spend ledger is written (env > yaml > True).

The durable LLM-spend ledger (``~/.cache/athenaeum/spend.jsonl``) is ON by
default — it is append-only, crash-safe, and records only counts (never
content or credentials), so the cost is negligible. Precedence:
``ATHENAEUM_SPEND_LEDGER_ENABLED`` env > ``spend.ledger_enabled`` yaml >
``True``. Any env value other than a falsey token (``0`` / ``false`` /
``no`` / ``off``, case-insensitive) is truthy; a non-bool yaml value falls
through to the default. No seed in ``_DEFAULTS``.

This is a deliberate, kept-configurable default, and turning it off is a
real tradeoff rather than a free cleanup: ``drain.run_drain``'s MANDATORY
cumulative dollar ceiling is computed by re-reading this ledger, so
setting this ``false`` disables the cumulative spend ceilings entirely —
every run reports its own cost but nothing bounds the running total
across runs. The only legitimate reason to turn it off is a deployment
that tracks spend some other way (for example a provider-side budget
alert) and does not want a second, redundant on-disk ledger. Every per-day
limit (``spend.max_usd_per_day``, ``spend.max_tokens_per_day``,
``spend.max_pct_per_day``) needs the ledger: setting one while this is
``false`` is a configuration error at load.

### `resolve_spend_ledger_path`

- **YAML path:** `spend.ledger_path`
- **Environment variable:** `ATHENAEUM_SPEND_LEDGER`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve an explicit spend-ledger path override (env > yaml > None).

``None`` means "use the default" — ``<cache_dir>/spend.jsonl`` under
``~/.cache/athenaeum`` (see `athenaeum.spend.default_ledger_path`).
Precedence: ``ATHENAEUM_SPEND_LEDGER`` env > ``spend.ledger_path`` yaml >
``None``. Chiefly a test/relocation seam. No seed in ``_DEFAULTS``.

### `resolve_spend_max_pct_per_day`

- **YAML path:** `spend.max_pct_per_day`
- **Environment variable:** `ATHENAEUM_SPEND_MAX_PCT_PER_DAY`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the max-percent-of-weekly-allowance-per-day knob.

Paired with `resolve_spend_weekly_token_limit`: this is the percentage
taken OF that weekly figure to produce a daily subscription token ceiling.
On its own (the weekly limit unset) it does nothing — there is no
denominator to apply a percentage to, so setting only one of the two knobs
leaves behavior unchanged, exactly like every other ceiling's opt-in
contract. Precedence: ``ATHENAEUM_SPEND_MAX_PCT_PER_DAY`` env >
``spend.max_pct_per_day`` yaml > ``None`` (no ceiling). Needs the spend
ledger: paired with a weekly limit and ``spend.ledger_enabled: false``, the
configuration is refused at load.

### `resolve_spend_max_tokens_per_day`

- **YAML path:** `spend.max_tokens_per_day`
- **Environment variable:** `ATHENAEUM_SPEND_MAX_TOKENS_PER_DAY`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-day SUBSCRIPTION token ceiling (env > yaml > None).

Summed across every ledger record on the subscription path since the
start of the current ACCOUNTING day (— see
`resolve_spend_accounting_timezone`; UTC by default only when the
operator's own local timezone is UTC), plus the current run's accrued
tokens. Precedence: ``ATHENAEUM_SPEND_MAX_TOKENS_PER_DAY`` env >
``spend.max_tokens_per_day`` yaml > ``None`` (no ceiling). Needs the spend
ledger: set with ``spend.ledger_enabled: false``, the configuration is refused
at load.

### `resolve_spend_max_tokens_per_run`

- **YAML path:** `spend.max_tokens_per_run`
- **Environment variable:** `ATHENAEUM_SPEND_MAX_TOKENS_PER_RUN`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-run SUBSCRIPTION token ceiling (env > yaml > None).

A run served by the ``claude-cli`` provider consumes subscription quota
rather than dollars, so its ceiling is a TOKEN count. When set and the
run-level total tokens reach it, the pass stops early and loudly (the
remaining intake defers to the next run, exactly like the ``max_api_calls``
budget). Precedence: ``ATHENAEUM_SPEND_MAX_TOKENS_PER_RUN`` env >
``spend.max_tokens_per_run`` yaml > ``None`` (no ceiling).

### `resolve_spend_max_usd_per_day`

- **YAML path:** `spend.max_usd_per_day`
- **Environment variable:** `ATHENAEUM_SPEND_MAX_USD_PER_DAY`
- **CLI flag:** —
- **Default:** `20.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-day API DOLLAR ceiling (env > yaml > 20.0).

Summed across every ledger record on the metered API path since the
start of the current ACCOUNTING day (— see
`resolve_spend_accounting_timezone`; UTC by default only when the
operator's own local timezone is UTC), plus the current run's accrued
USD. An absent key takes the shipped default of 20 US dollars, but only
while the spend ledger is on; ``null`` in yaml or the word ``none`` in the
environment variable means no limit. Precedence:
``ATHENAEUM_SPEND_MAX_USD_PER_DAY`` env > ``spend.max_usd_per_day`` yaml >
``20.0`` (ledger on) or ``None`` (ledger off). Needs the spend ledger: set
explicitly with ``spend.ledger_enabled: false``, the configuration is refused
at load; only the default is skipped.

### `resolve_spend_max_usd_per_run`

- **YAML path:** `spend.max_usd_per_run`
- **Environment variable:** `ATHENAEUM_SPEND_MAX_USD_PER_RUN`
- **CLI flag:** —
- **Default:** `10.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the per-run API DOLLAR ceiling (env > yaml > 10.0).

A run served by the metered ``anthropic`` API path is constrained in real
dollars. When set and the run's estimated USD reaches it, the pass stops
early and loudly. Absent keys take the shipped default of 10 US dollars;
``null`` in yaml or the word ``none`` in the environment variable means no
limit. Precedence: ``ATHENAEUM_SPEND_MAX_USD_PER_RUN`` env >
``spend.max_usd_per_run`` yaml > ``10.0``.

### `resolve_spend_warning_threshold_pct`

- **YAML path:** `spend.warning_threshold_pct`
- **Environment variable:** `ATHENAEUM_SPEND_WARNING_THRESHOLD_PCT`
- **CLI flag:** —
- **Default:** `75.0`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the spend-headroom warning threshold, as a percent of either
API dollar cap.

Unlike the ceilings above, this knob is NOT opt-in — it always resolves to
a usable value (`DEFAULT_SPEND_WARNING_THRESHOLD_PCT` when unset),
because the warning it gates is meant to fire by default the first time a
run gets close to a dollar limit in force (the shipped defaults count);
there is nothing to warn about only when both ``max_usd_per_run`` and
``max_usd_per_day`` are switched off (see `athenaeum.spend.spend_headroom`,
which reports a distinct "not configured" state for that case rather than
reading as 0% or 100% consumed). Precedence:
``ATHENAEUM_SPEND_WARNING_THRESHOLD_PCT`` env > ``spend.warning_threshold_pct``
yaml > ``75.0``. A ``bool`` / non-numeric / ``<= 0`` value (env or yaml)
falls through to the default — a zero/negative threshold would warn on
every run, including one that spent nothing. No seed in ``_DEFAULTS``
, matching every other spend knob in this module.

### `resolve_spend_weekly_token_limit`

- **YAML path:** `spend.weekly_token_limit`
- **Environment variable:** `ATHENAEUM_SPEND_WEEKLY_TOKEN_LIMIT`
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve the operator-declared SUBSCRIPTION weekly token limit.

Claude Code subscription limits are rolling-window and are not exposed to
athenaeum as a readable quota, so there is no denominator to derive a
percentage ceiling from until the operator states one. This value is that
denominator — combined with `resolve_spend_max_pct_per_day` it
produces an effective daily subscription token ceiling of
``weekly_token_limit / 7 * (max_pct_per_day / 100)`` (see
`athenaeum.spend.ceiling_tripped`). On its own (the other knob
unset) it does nothing — strictly opt-in, like the subscription token
ceilings. (The API dollar limits are the exception: they ship defaults.)
Precedence: ``ATHENAEUM_SPEND_WEEKLY_TOKEN_LIMIT`` env >
``spend.weekly_token_limit`` yaml > ``None`` (no ceiling).

## `storage`

### `resolve_storage_adapters`

- **YAML path:** `storage.adapters`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the ``storage.adapters`` custom-adapter definitions.

Returns the raw (still-primitive) per-adapter mapping dicts keyed by adapter
name; `athenaeum.storage.available_adapters` validates each and builds
the `athenaeum.storage.StorageAdapter` objects. Returns an EMPTY
dict when unset — the built-in ``wiki-markdown-embedded`` and ``excluded``
adapters are always available regardless. Non-string keys and non-mapping
values are dropped defensively (a malformed entry is surfaced loudly later,
at build time, with the adapter name in the message).

An entry may set ``read_only: true`` (default ``false``; a non-boolean is
rejected with ``StorageConfigError``) to declare the surface a read-only
mount, such as a clone of a shared git repository: it is
pulled before each index build, indexed and served as compiled pages, and
never written or pushed. Every write path refuses it with
``ReadOnlySurfaceError``.

An entry that mounts a store with a ``_store/access.yaml`` declaration may
carry ``store_id``, the id that declaration must carry. The
install does not mount the store (it is not indexed or recalled, and nothing
is deleted) when the ids differ, or when the declaration does not grant
``owner.asserter`` read. A store with no declaration mounts as before.

An entry may carry an integer ``visibility``: how widely
the surface is shared, higher = more widely shared, default 0 (the most
private, same as the built-in wiki surface). A page may not link to a page
on a lower-ranked surface, and pages on different surfaces are never merged.
A negative or non-integer value is a ``StorageConfigError``. With no
``visibility`` declared anywhere nothing is refused.

An entry may set ``opaque_filenames: true`` (; default ``false``;
a non-boolean is a ``StorageConfigError``): every NEW page written to that
surface is named ``<uid>.md`` instead of ``<uid>-<slug-of-name>.md``, so the
store's file listing does not reveal whose records it holds. Pages already
on disk keep their names; commit messages and page bodies are untouched; it
is not encryption.

An entry may set ``sensitive: true`` (; default ``false``; a
non-boolean is a ``StorageConfigError``), marking the location a vault. A
vault is a separate place with a read gate: a read of a value held there
returns a redaction marker unless the caller sets the read flag. It is not
encryption -- the files are plain text on disk, and anyone with file access
reads them. A sensitive location is never in the main index, so an entry
that sets ``sensitive: true`` with any ``corpus_policy`` capability true is
a ``StorageConfigError``. The built-in ``excluded`` location is sensitive;
the built-in wiki location is not and cannot be made so. A custom location
outside the corpus keeps its read behaviour whether or not it is marked;
``athenaeum doctor`` warns for each one that holds routed fields but is
unmarked.

An entry may set ``history: git`` or ``history: none`` to
override ``storage.history`` (see `resolve_storage_history`) for that
one location: a location that is its own git repository keeps its own
history and its own remote while the rest of the installation has none, or
the reverse. Unset, it follows the installation; any other value is a
``StorageConfigError``. Under ``none`` that location has no restore point,
no undo, and no history-based commands.

A per-type store that ``athenaeum storage move-type`` moves pages into
 is an entry with ``embedded: true`` whose ``surface_root``
is a directory that is its OWN git repository (not the wiki's), e.g.:
```
storage:
  adapters:
    recipes:
      backing_store: markdown
      surface_root: /srv/shared/recipes   # a git repository
      corpus_policy: {embedded: true, recallable: true}
      visibility: 1                        # more widely shared than wiki (0)
  mapping:
    recipe: recipes                        # see storage.mapping
```

``visibility`` is what the store-link rule reads: once moved, a ``recipe``
page may link to nothing on a lower-ranked surface (the wiki, rank 0).

``surface_root`` is relative to the knowledge root; an absolute path (or one
starting with ``~``) is used as-is, so a mount may live anywhere on disk. A
second install that only READS a shared repository declares its clone
``read_only`` (see ``docs/guides/shared-store-reader.md``; the whole setup from
both sides, with the store declaration, is ``docs/guides/shared-page-type.md``):
```
storage:
  adapters:
    shared-recipes:
      backing_store: markdown
      surface_root: ~/shared-recipes   # the clone
      read_only: true                  # pulled and indexed, never written
      visibility: 1
      # sync_mode: fast_forward        # optional: never merge, even if the
      #                                # store declares sync.mode: integrate
      corpus_policy: {embedded: true, recallable: true}
  mapping:
    recipe: shared-recipes
```

### `resolve_storage_config_with_adapter`

- **YAML path:** `storage.adapters`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

*config*, with surface *name* declared as *held* declares it when *config* does not.

Reads ``storage.adapters``. A compile into a surface whose own configuration does
not name it takes the surface's declaration from the open store; a declaration
*config* does make, ``read_only`` included, is kept.

### `resolve_storage_git_hooks_and_signing`

- **YAML path:** `storage.git.hooks_and_signing`
- **Environment variable:** `ATHENAEUM_GIT_HOOKS_AND_SIGNING`
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** environment variable > `athenaeum.yaml` > code default

Resolve ``storage.git.hooks_and_signing``: whether athenaeum's git uses hooks and signing.

``False`` (the default, operator ruling 2026-11-29) means every git command
the storage seam starts runs with ``core.hooksPath`` pointed at an empty
directory and ``commit.gpgsign`` / ``tag.gpgsign`` off, so athenaeum's own
commits never run a hook or wait for a signing key. ``True`` leaves the
operator's own git configuration in force. The environment variable
``ATHENAEUM_GIT_HOOKS_AND_SIGNING`` overrides it at run time. Anything but a
YAML boolean raises `StorageConfigError`. What is affected, why it is
off by default, and what happens to a remote that requires signed commits: see
[Git hooks and commit signing](../guides/git-hooks-and-signing.md). Not seeded
in ``_DEFAULTS``.

### `resolve_storage_history`

- **YAML path:** `storage.history`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'git'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``storage.history``: whether the knowledge directory keeps history.

``git`` (the default) means the installation keeps its history in a git
repository: ``athenaeum init`` creates one, ``snapshot`` commits to it, and
a destructive operation relies on it as the restore point. ``none`` declares
plain files: ``athenaeum init --no-history`` writes it and creates no
repository, and ``snapshot`` returns ``None`` without running git. Under
``none`` there is no history-based restore point or command: a removal or
replacement is recoverable only from the shared undo area, within the undo window
(``librarian.undo_window_days``), and through the storage medium after it.
Any other value raises `StorageConfigError`. A single location can
override this with ``storage.adapters.<name>.history``; unset, it follows
the installation. Not seeded in ``_DEFAULTS``.

### `resolve_storage_intake_roots`

- **YAML path:** `storage.intake_roots`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``storage.intake_roots``: the outside folders ``raw/`` may link to.

Each entry names one symlink under ``raw/`` and the directory it leads to:
```
storage:
  intake_roots:
    - link: raw/auto-memory/my-project
      target: /path/to/that/project/memory
```

``link`` is relative to the knowledge directory and starts with ``raw/``;
``target`` is an absolute path (``~`` is expanded). The store reads through a
symlink at exactly that place, and only while it leads to exactly that
directory, compared by device and inode; it never writes, moves or deletes
through it, except that the retire pass may delete a file it has compiled, through
the folder's own location at its real path. Every other symlinked directory is
refused. Each absolute ``recall.extra_intake_roots`` entry is declared the same
way by its entry, and is not listed here.

Returns ``(link, target)`` pairs, or ``None`` when the key is absent. Absent
means the installation has never recorded its linked folders: the first
``athenaeum run`` does that once
(`athenaeum.storage.intake_roots.write_storage_intake_roots`), and
until then nothing outside is trusted. A present key, even an empty list,
is the whole list. A malformed entry raises `StorageConfigError`.
Not seeded in ``_DEFAULTS``.

### `resolve_storage_mapping`

- **YAML path:** `storage.mapping`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the ``storage.mapping`` entity-class → adapter-name table.

Maps a wiki frontmatter ``type`` (``person``, ``pii``, …) onto the name of
a storage adapter (``wiki-markdown-embedded``, ``excluded``, or a custom
one). Returns an EMPTY dict when unset — the code default that keeps every
class on the default wiki surface, so an unconfigured base is byte-identical
(no seed in ``_DEFAULTS`` so this default stays reachable).
Non-string keys/values and blank entries are dropped defensively.

Moving a type into its own store: after
``athenaeum storage move-type recipe --to recipes --apply`` the operator
adds ``recipe: recipes`` under ``storage.mapping`` (the target adapter is
defined under ``storage.adapters`` with its ``visibility``, see
``resolve_storage_adapters``). The move itself does not edit the config;
the mapping is what routes NEW pages of the type to the store, while pages
that already moved are found wherever they live. ``move-type`` is a dry run
unless ``--apply`` is given and prints the exact ``--undo`` command that
restores both repositories to their pre-move snapshots.

### `resolve_pii_scan_exclude`

- **YAML path:** `storage.pii_scan_exclude`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `[]`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``storage.pii_scan_exclude`` — extra PII-scan filename exclusions.

``storage lint-pii`` walks every file under ``wiki/`` (and, separately,
``raw/``) looking for inline emails/phones. A handful of files are
machine-generated audit logs whose content is regenerated wholesale on a
schedule — ``_shape_rule_dispositions.jsonl`` is the confirmed case: a
341+ MB log of epoch-millisecond timestamps that the phone-axis detector
misreads by the hundred-thousand, and whose distinct-value set never
stabilises (fresh timestamps nightly), so no allowlist entry can ever
absorb it. This is the OPERATOR'S list of ADDITIONAL filenames (matched
by name only, not full path) to exclude beyond the shipped default —
mirrors `resolve_google_contact_keys`'s shape exactly: the code
default (`athenaeum.pii.DEFAULT_PII_SCAN_EXCLUDE_FILENAMES`) is
additive and lives there, not here, so an unconfigured base still
protects itself with no seed in ``_DEFAULTS``.
Returns an empty list when unset. Non-string entries and blank entries
are dropped defensively.

```
storage:
  pii_scan_exclude:
    - _some_other_machine_log.jsonl
```

### `resolve_storage_routes`

- **YAML path:** `storage.routes`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `[]`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the ``storage.routes`` table of routing rules.

Each rule is a mapping with ``page_type`` (or, in its place,
``sensitivity_class``), an optional ``fields`` list, and ``to``, one location
name (``storage.adapters`` names plus the built-ins), written ``to: <name>`` or
``to: [<name>]``, or an empty list. A rule with ``fields`` sends those
fields of that page type to the target, and the target must be a location
marked ``sensitive: true``; a rule without ``fields`` sends the whole page
type (the long form of a ``storage.mapping`` entry, which stays as the short
form); a ``sensitivity_class`` rule gives the location for values recognised
in free text and replaces the per-class lookup in ``sensitivity_routing``.
A field named in a rule needs no value on any page: fields are declared by
the operator and none is built in.
The letter case of a page type does not matter, here or in ``storage.mapping``.

**An empty ``to`` discards.** ``to: []`` marks what the rule names as private
with nowhere to keep it, and the value is stored nowhere. A field rule with
``to: []`` drops those fields at compile (the rest of the page is written),
makes the contact write and a field correction write nothing for them (a
correction ends with the outcome ``discarded``, never reaches the decision
queue, and leaves no value or value-derived id in the corrections ledger,
the handoff note or a log), and a ``sensitivity_class`` rule with ``to: []``
replaces each value recognised in free text with a fixed marker naming the
class and saying the value was not stored, with no record written. A page
type rule with ``to: []`` is not captured: the intake decision drops it,
naming the rule. Each discard is counted per rule in the run summary (the
``discard`` phase), with no value and no hash of one. The same holds for a value
that a privacy rule's detector flags on a compiled page: when any rule that flags
it sends its field nowhere for that page, the value is cut before a model is asked
about it. Only a rule discards: a field, page type or class that no rule names is
ordinary content. **The limit:** this governs what the compile run writes. A
value already in a raw file is not removed by it; that is the write-time screen
and the screening phase.

**One destination.** A rule names exactly one location, because one piece of
information has one place; backups are the storage medium's job. A ``to`` that
lists two or more names is refused at load, naming the rule and printing the fix
(keep one, ``to: [<first>]``; reads already used the first). Multi-destination
routes were removed; for one release ``athenaeum doctor``
still reads such a config and lists the copies it left on the other
destinations, marking any the kept one lacks.

**One place per thing.** ``storage.mapping``, ``storage.routes``,
``access.contact_details: {protect: <location>}`` and ``off_corpus.adapter`` are
compiled into one placement table keyed by what is placed: a whole page type, a
field (of one page type, or of every page type with ``page_type: "*"`` and
``fields``), a class of value, or erasure-class records. Two settings that place
the same thing in different locations are refused at load, naming both settings
and both locations and saying nothing was moved. The same
location from two settings is fine, except a page type named in both
``storage.routes`` and ``storage.mapping``. **A field rule wins over its page
type's rule for that field.** The order for field ``F`` of page type ``T`` is the
``(T, F)`` rule, the rule for ``F`` on every page type, the rule for the whole of
``T``, then the value stays on the page. With the contact class mapped in
``storage.mapping``, the values the engine writes for the contact fields are placed
at that location for every page type, and for a uid with no page, by a default
rule, as they have been; a value already on a page stays there unless a rule names
it, so a company page's own ``emails`` are not moved. The field list is in
``athenaeum.storage_settings.DEFAULT_CONTACT_RULE_FIELDS``. ``athenaeum doctor`` reports a
conflict. Readers follow the table: a rule for a field on every page type moves
that field's value on every page, and ``athenaeum.storage.field_destination``,
``record_destination`` and ``value_class_destination`` answer where a write goes.

**A class with no rule is refused.** With ``sensitivity.routing.enabled`` on,
every sensitivity class that has a recogniser and is not switched ``off``
needs a ``sensitivity_class`` rule (or a ``storage.mapping`` entry), written
as ``to: [<location>]`` or ``to: []``. Without one the run is refused at
load with a message naming the rule to write. The built-in excluded
location is no longer a fallback, and the value is not discarded.

Returns the raw list (still primitive) or an EMPTY list when unset, the code
default: nothing is routed unless a rule says so, so an unconfigured base is
byte-identical. A value that is not a list is returned as is so that
`athenaeum.storage.configured_routes` can refuse it loudly with the key
in the message. The rules are validated there (duplicate rules, a page type
in both ``storage.routes`` and ``storage.mapping``, an unknown ``to``, a
field rule whose target is not sensitive, a ``to`` of several names)
and each raises ``StorageConfigError``. Records already on disk are read
through a rule without being moved.

## `triage`

### `resolve_triage_auto_settle`

- **YAML path:** `triage.auto_settle`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `()`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``triage.auto_settle``: the kinds of item triage may settle by itself.

A list, empty by default. A kind in it is settled only while the page
reader's measured agreement with you meets the bar. Only ``coordinate`` and
``merge`` can be listed: every other answer lacks a tested way back. Of a merge
only the approval of a small one without personal data is given. Any other entry,
or a value that is not a list, raises ``ValueError``.

### `resolve_triage_confirm_first`

- **YAML path:** `triage.confirm_first`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `20`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``triage.confirm_first``: how many settled answers you review before sampling.

Default 20. Until you have confirmed that many answers of a kind that triage
settled with the present version, every one comes back to you as an audit item,
whatever ``librarian.audit_sample_rate_agent_triage`` says. A lower value is
raised to the default, with a warning. Anything that is not a whole number
raises ``ValueError``.

### `resolve_triage_max_items_per_run`

- **YAML path:** `triage.max_items_per_run`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `50`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``triage.max_items_per_run``: the most items one run reads.

Default 50. ``0`` reads nothing. Anything that is not a whole number of
zero or more raises ``ValueError``.

### `resolve_triage_max_usd_per_run`

- **YAML path:** `triage.max_usd_per_run`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `1.0`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``triage.max_usd_per_run``: the dollar limit of one run.

Default 1.00. ``0`` reads nothing. Anything that is not a finite number of
zero or more raises ``ValueError``.

### `resolve_triage_min_agreement`

- **YAML path:** `triage.min_agreement`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `0.95`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``triage.min_agreement``: the share of answers that must agree.

Default 0.95. A lower value is raised to the default, with a warning.
Anything that is not a number, or is over 1, raises ``ValueError``.

### `resolve_triage_min_answers`

- **YAML path:** `triage.min_answers`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `40`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``triage.min_answers``: the fewest answers the share is taken over.

Default 40. A lower value is raised to the default, with a warning.
Anything that is not a whole number raises ``ValueError``.

### `resolve_triage_researcher`

- **YAML path:** `triage.researcher`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'deterministic'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``triage.researcher``: who ``athenaeum triage run`` asks.

``deterministic``, the default, makes no model call. ``page-reader`` reads
the pages an item names with a model and recommends an answer. Any other
value raises ``ValueError``.

## `trust_policy`

### `resolve_trust_policy_mode`

- **YAML path:** `trust_policy.mode`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'shadow'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``trust_policy.mode``: what athenaeum does with a policy's answers.

``shadow``, the default: the policy is asked and athenaeum's own rules
decide. ``active``: the policy's answers decide. Any other value raises
``ValueError``.

The key is not read when the provider is ``builtin``.

### `resolve_trust_policy_options`

- **YAML path:** `trust_policy.options`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `{}`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``trust_policy.options``: the settings of the selected policy.

athenaeum hands the mapping to the policy's factory and does not interpret
it. The factory gets a copy, so a policy that changes it changes nothing in
the configuration. An absent or blank key means no options. A value that is
not a mapping raises ``ValueError``.

The key is not read when the provider is ``builtin``.

### `resolve_trust_policy_provider`

- **YAML path:** `trust_policy.provider`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `'builtin'`
- **Precedence:** `athenaeum.yaml` > code default

Resolve ``trust_policy.provider``: which trust policy is selected.

``builtin`` means athenaeum's own rules, and nothing is asked. Any other
value is the name of an installed entry point in the group
``athenaeum.trust_policies``. The setting can only name a policy that is
already installed: a module path, a file path or a command is not accepted.

An absent section or key means ``builtin``. A section that is not a mapping,
or a value that is not a non-empty string, raises ``ValueError``.

## `vector`

### `resolve_embedding_model`

- **YAML path:** `vector.embedding_model`
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `None`
- **Precedence:** `athenaeum.yaml` > code default

Resolve the configured vector embedding model (seam).

Returns ``None`` when unset so the VectorBackend uses its documented
default (``all-MiniLM-L6-v2``) unchanged.

## Other (no yaml key of its own)

### `resolve_cache_dir`

- **YAML path:** —
- **Environment variable:** `ATHENAEUM_CACHE_DIR`
- **CLI flag:** `--cache-dir` (several subcommands)
- **Default:** `~/.cache/athenaeum`
- **Precedence:** explicit argument (CLI `--cache-dir`) > environment variable > code default

Resolve the athenaeum cache dir: ``arg > ATHENAEUM_CACHE_DIR env > default``.

Returns an ``expanduser``-ed path (``~`` expanded); callers that need a
fully-resolved absolute path call ``.resolve`` on the result. This is the
one place ``~/.cache/athenaeum`` is defaulted and the env override applied.

### `resolve_hook_budget_seconds`

- **YAML path:** —
- **Environment variable:** `ATHENAEUM_HOOK_BUDGET_SECONDS`
- **CLI flag:** —
- **Default:** `10`
- **Precedence:** environment variable > code default

Resolve the shared foreground time budget for a shipped Claude Code
hook, in whole seconds.

Precedence: ``ATHENAEUM_HOOK_BUDGET_SECONDS`` env >
`HOOK_BUDGET_SECONDS_DEFAULT`. Env-only -- no yaml key (see
``resolve_hook_budget_seconds`` in ``scripts/gen_config_reference.py``'s
``_YAML_PATH_DECLARED``, ``None`` = genuinely no yaml key) -- because the
value must be readable from a bare shell hook with no guaranteed
python/yaml-parse path (``session-start-recall.sh`` already falls back to
a yaml-less bash parser when the python config read fails), the same
reasoning `resolve_reasoning_tier_any_screen_enabled` documents for
its own env-only knob. A malformed or non-positive env value WARNs (see
`env_number`) and falls back to the default.

``session-start-recall.sh`` mirrors this exact precedence in bash (its
own ``HOOK_BUDGET_SECONDS`` local, with the identical fallback literal)
so the shell hook never needs a python call just to learn its own
budget; ``tests/test_hook_budget_2204.py`` pins the two literals equal.
The packaged ``athenaeum-claude-hook`` adapter
(`athenaeum.claude_code_adapter`) calls this resolver directly
(it already imports `athenaeum.config`) -- one variable, one
resolver, read by both paths, per this issue's explicit ruling that two
independently-tuned budgets would be a second thing to keep in sync.

### `resolve_reasoning_tier_any_screen_enabled`

- **YAML path:** —
- **Environment variable:** —
- **CLI flag:** —
- **Default:** `False`
- **Precedence:** code default only (no yaml key or env var of its own)

Whether EITHER reasoning-tier screen is armed.

``resolve_reasoning_tier_auditing_enabled(config) or
resolve_reasoning_tier_t2_auto_apply_enabled(config)`` — the calibration
display surface (``athenaeum calibration summary``, the
``calibration_summary`` / ``review_audit_item`` MCP tools) uses this
rather than the T1 key alone, so a (T1 off, T2 on) config — unusual, but
not forbidden — still shows T2's sampled audit items instead of a
misleading "tier auditing not enabled" that would hide an ACTIVELY
auto-applying tier from the one loop meant to catch it being wrong.

## Other environment variables

`ATHENAEUM_*` variables read somewhere in `src/` that are NOT sourced from a `config.py` `resolve_*` function — either a resolver in a different module (e.g. `fingerprint.py`, `clusters.py`, `batch_state.py`), a per-knob model-routing variable, or a variable read directly outside the resolver layer. A resolver that reads more than one variable (a knob and its deprecated alias) lists all of them here, since its section names only one. Listed here (rather than omitted) so this page stays the complete answer to "what `ATHENAEUM_*` variables exist" — the same guarantee `scripts/check_env_docs.py` enforces in both directions.

| Env var | Referenced in |
|---|---|
| `ATHENAEUM_ATTRIBUTION_MAX_TOKENS` | `src/athenaeum/pii_attribution.py` |
| `ATHENAEUM_ATTRIBUTION_MODEL` | `src/athenaeum/pii_attribution.py` |
| `ATHENAEUM_ATTRIBUTION_THINKING` | `src/athenaeum/pii_attribution.py` |
| `ATHENAEUM_AUDIENCE` | `src/athenaeum/access/migrate.py`, `src/athenaeum/config_core.py` |
| `ATHENAEUM_BIN` | `src/athenaeum/claude_code_lifecycle.py` |
| `ATHENAEUM_CLAIM_KIND_MAX_TOKENS` | `src/athenaeum/claim_kind.py` |
| `ATHENAEUM_CLAIM_KIND_THINKING` | `src/athenaeum/claim_kind.py` |
| `ATHENAEUM_CLASSIFY_MAX_TOKENS` | `src/athenaeum/memory_class_backfill.py`, `src/athenaeum/page_description.py`, `src/athenaeum/tiers.py` |
| `ATHENAEUM_CLASSIFY_MODEL` | `src/athenaeum/_cmd_audit.py`, `src/athenaeum/comparator.py`, `src/athenaeum/contradictions.py`, `src/athenaeum/decision_answers.py`, `src/athenaeum/init.py`, `src/athenaeum/librarian.py`, `src/athenaeum/memory_class_backfill.py`, `src/athenaeum/page_description.py`, `src/athenaeum/page_recompile_plan.py`, `src/athenaeum/spend_settings.py` |
| `ATHENAEUM_CLASSIFY_RETRY_MAX_TOKENS` | `src/athenaeum/tiers.py` |
| `ATHENAEUM_CLASSIFY_THINKING` | `src/athenaeum/memory_class_backfill.py`, `src/athenaeum/page_description.py`, `src/athenaeum/tiers.py` |
| `ATHENAEUM_CLAUDE_CLI_BIN` | `src/athenaeum/_cmd_import_memory.py`, `src/athenaeum/doctor.py`, `src/athenaeum/init.py`, `src/athenaeum/provider.py`, `src/athenaeum/schedule.py` |
| `ATHENAEUM_CLAUDE_CLI_TIMEOUT` | `src/athenaeum/provider.py` |
| `ATHENAEUM_COMPARATOR_CONTENT_RELATION_MAX_TOKENS` | `src/athenaeum/comparator.py`, `src/athenaeum/shadow_parity.py` |
| `ATHENAEUM_COMPARATOR_CONTENT_RELATION_THINKING` | `src/athenaeum/comparator.py` |
| `ATHENAEUM_CONTRADICTION_DETECT_MAX_TOKENS` | `src/athenaeum/contradictions.py`, `src/athenaeum/shadow_parity.py` |
| `ATHENAEUM_CONTRADICTION_DETECT_THINKING` | `src/athenaeum/contradictions.py` |
| `ATHENAEUM_CREATE_NAME_VARIANT_DECISION_MAX_TOKENS` | `src/athenaeum/tiers.py` |
| `ATHENAEUM_DECAY_BUCKET_MAX_TOKENS` | `src/athenaeum/decay_bucket.py` |
| `ATHENAEUM_DECAY_BUCKET_THINKING` | `src/athenaeum/decay_bucket.py` |
| `ATHENAEUM_DECAY_DAILY_HORIZON_DAYS` | `src/athenaeum/audit_settings.py` |
| `ATHENAEUM_DECAY_WEEKLY_HORIZON_DAYS` | `src/athenaeum/audit_settings.py` |
| `ATHENAEUM_DISABLED` | `src/athenaeum/context.py`, `src/athenaeum/killswitch.py` |
| `ATHENAEUM_ENTITY_RUNTIME_SHARE` | `src/athenaeum/run_settings.py` |
| `ATHENAEUM_FREETEXT_EDIT_MAX_TOKENS` | `src/athenaeum/resolutions.py` |
| `ATHENAEUM_FREETEXT_EDIT_THINKING` | `src/athenaeum/resolutions.py` |
| `ATHENAEUM_MAX_RUNTIME` | `src/athenaeum/_cmd_run.py`, `src/athenaeum/config_core.py`, `src/athenaeum/drain.py`, `src/athenaeum/librarian.py`, `src/athenaeum/run_settings.py`, `src/athenaeum/schedule_interval.py` |
| `ATHENAEUM_MERGE_CREATE_MAX_TOKENS` | `src/athenaeum/tiers.py` |
| `ATHENAEUM_MERGE_CREATE_THINKING` | `src/athenaeum/tiers.py` |
| `ATHENAEUM_MERGE_FULL_MAX_TOKENS` | `src/athenaeum/tiers.py` |
| `ATHENAEUM_MERGE_FULL_THINKING` | `src/athenaeum/tiers.py` |
| `ATHENAEUM_MERGE_PATCH_MAX_TOKENS` | `src/athenaeum/tiers.py` |
| `ATHENAEUM_MERGE_PATCH_THINKING` | `src/athenaeum/tiers.py` |
| `ATHENAEUM_NAME_RESOLUTION_CONFIRM_MAX_TOKENS` | `src/athenaeum/tiers.py` |
| `ATHENAEUM_OP_JEV_KEY_PATH` | `src/athenaeum/claude_code_lifecycle.py` |
| `ATHENAEUM_OP_KEY_PATH` | `src/athenaeum/claude_code_lifecycle.py` |
| `ATHENAEUM_OP_TOKEN_KEYCHAIN_ACCOUNT` | `src/athenaeum/claude_code_lifecycle.py` |
| `ATHENAEUM_OP_TOKEN_KEYCHAIN_SERVICE` | `src/athenaeum/claude_code_lifecycle.py` |
| `ATHENAEUM_PAGE_RECOMPILE_LABEL_MAX_TOKENS` | `src/athenaeum/page_recompile_plan.py` |
| `ATHENAEUM_PAGE_RECOMPILE_LABEL_THINKING` | `src/athenaeum/page_recompile_plan.py` |
| `ATHENAEUM_PAGE_RECOMPILE_MAX_TOKENS` | `src/athenaeum/page_recompile_plan.py` |
| `ATHENAEUM_PAGE_RECOMPILE_MODEL` | `src/athenaeum/page_recompile_plan.py` |
| `ATHENAEUM_PAGE_RECOMPILE_THINKING` | `src/athenaeum/page_recompile_plan.py` |
| `ATHENAEUM_PAGE_RECOMPILE_VERIFY_MAX_TOKENS` | `src/athenaeum/page_recompile_plan.py` |
| `ATHENAEUM_PAGE_RECOMPILE_VERIFY_THINKING` | `src/athenaeum/page_recompile_plan.py` |
| `ATHENAEUM_PRINCIPALS` | `src/athenaeum/config.py` |
| `ATHENAEUM_PRIVACY_MAX_TOKENS` | `src/athenaeum/privacy_decide.py` |
| `ATHENAEUM_PRIVACY_MODEL` | `src/athenaeum/privacy_decide.py` |
| `ATHENAEUM_PRIVACY_THINKING` | `src/athenaeum/privacy_decide.py` |
| `ATHENAEUM_PUSH_FAILURE_ALERT_THRESHOLD` | `src/athenaeum/librarian.py`, `src/athenaeum/run_settings.py` |
| `ATHENAEUM_PYTHON` | `src/athenaeum/claude_code_lifecycle.py` |
| `ATHENAEUM_QUARANTINE_THRESHOLD` | `src/athenaeum/run_settings.py` |
| `ATHENAEUM_REASONING_T1_LLM_PROVIDER` | `src/athenaeum/provider.py` |
| `ATHENAEUM_REASONING_T1_MAX_TOKENS` | `src/athenaeum/reasoning_tiers.py` |
| `ATHENAEUM_REASONING_T1_MODEL` | `src/athenaeum/reasoning_tiers.py` |
| `ATHENAEUM_REASONING_T1_THINKING` | `src/athenaeum/reasoning_tiers.py` |
| `ATHENAEUM_REASONING_T2_MAX_TOKENS` | `src/athenaeum/reasoning_tiers.py`, `src/athenaeum/relevance_classify.py` |
| `ATHENAEUM_REASONING_T2_MODEL` | `src/athenaeum/reasoning_tiers.py`, `src/athenaeum/relevance_classify.py` |
| `ATHENAEUM_REASONING_T2_THINKING` | `src/athenaeum/reasoning_tiers.py`, `src/athenaeum/relevance_classify.py` |
| `ATHENAEUM_RECALL_MIN_SCORE_FTS5` | `src/athenaeum/recall_settings.py` |
| `ATHENAEUM_RECALL_MIN_SCORE_KEYWORD` | `src/athenaeum/recall_settings.py` |
| `ATHENAEUM_RECALL_PUSH_MIN_SCORE_FTS5` | `src/athenaeum/recall_settings.py` |
| `ATHENAEUM_RECALL_PUSH_MIN_SCORE_KEYWORD` | `src/athenaeum/recall_settings.py` |
| `ATHENAEUM_RECOVERY_YIELD_THRESHOLD` | `src/athenaeum/recovery_yield.py` |
| `ATHENAEUM_RESOLVE_AUTO_APPLY` | `src/athenaeum/resolutions.py` |
| `ATHENAEUM_RESOLVE_AUTO_APPLY_THRESHOLD` | `src/athenaeum/calibration.py`, `src/athenaeum/config.py`, `src/athenaeum/resolutions.py` |
| `ATHENAEUM_RESOLVE_DECISION_PROVIDER` | `src/athenaeum/decision_provider.py` |
| `ATHENAEUM_RESOLVE_DECISION_PROVIDER_REDACT_OUTBOUND` | `src/athenaeum/decision_provider.py` |
| `ATHENAEUM_RESOLVE_FULL_BODY_TOKEN_CAP` | `src/athenaeum/resolutions.py` |
| `ATHENAEUM_RESOLVE_LLM_PROVIDER` | `src/athenaeum/_cmd_pending.py` |
| `ATHENAEUM_RESOLVE_MAX_PER_RUN` | `src/athenaeum/init.py`, `src/athenaeum/resolutions.py` |
| `ATHENAEUM_RESOLVE_MAX_TOKENS` | `src/athenaeum/resolutions.py` |
| `ATHENAEUM_RESOLVE_MODEL` | `src/athenaeum/init.py`, `src/athenaeum/resolutions.py` |
| `ATHENAEUM_RESOLVE_THINKING` | `src/athenaeum/provider.py`, `src/athenaeum/resolutions.py` |
| `ATHENAEUM_ROTATION_RETENTION` | `src/athenaeum/clusters.py`, `src/athenaeum/init.py` |
| `ATHENAEUM_RULE_PROPOSALS_MAX_TOKENS` | `src/athenaeum/rule_proposals.py` |
| `ATHENAEUM_RULE_PROPOSALS_MODEL` | `src/athenaeum/rule_proposals.py` |
| `ATHENAEUM_RULE_PROPOSALS_THINKING` | `src/athenaeum/rule_proposals.py` |
| `ATHENAEUM_RUN_TYPE` | `src/athenaeum/_cmd_index.py`, `src/athenaeum/_cmd_run.py`, `src/athenaeum/librarian.py`, `src/athenaeum/spend.py`, `src/athenaeum/storage/filestore.py` |
| `ATHENAEUM_SCOPE_SAMENESS_MAX_TOKENS` | `src/athenaeum/decision_answers.py` |
| `ATHENAEUM_SCOPE_SAMENESS_THINKING` | `src/athenaeum/decision_answers.py` |
| `ATHENAEUM_SERVE_EXCLUDED_FIELDS` | `src/athenaeum/serve_settings.py` |
| `ATHENAEUM_SERVE_SENSITIVE_READS` | `src/athenaeum/_cmd_serve.py`, `src/athenaeum/serve_settings.py` |
| `ATHENAEUM_SESSION_END_RUNTIME_MARGIN` | `src/athenaeum/run_settings.py` |
| `ATHENAEUM_SPEND_MAX_USD_PER_DAY` | `src/athenaeum/_cmd_drain.py`, `src/athenaeum/drain.py`, `src/athenaeum/spend.py`, `src/athenaeum/spend_settings.py` |
| `ATHENAEUM_SPEND_MAX_USD_PER_RUN` | `src/athenaeum/drain.py`, `src/athenaeum/init.py`, `src/athenaeum/spend.py`, `src/athenaeum/spend_settings.py` |
| `ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS` | `src/athenaeum/run_settings.py` |
| `ATHENAEUM_STUCK_FILE_THRESHOLD` | `src/athenaeum/run_settings.py` |
| `ATHENAEUM_TOPIC_LLM_PROVIDER` | `src/athenaeum/_cmd_lifecycle.py`, `src/athenaeum/query_topics.py` |
| `ATHENAEUM_TOPIC_MAX_TOKENS` | `src/athenaeum/query_topics.py` |
| `ATHENAEUM_TOPIC_MODEL` | `src/athenaeum/init.py`, `src/athenaeum/query_topics.py` |
| `ATHENAEUM_TOPIC_THINKING` | `src/athenaeum/query_topics.py` |
| `ATHENAEUM_TRIAGE_MAX_TOKENS` | `src/athenaeum/triage_researcher.py` |
| `ATHENAEUM_TRIAGE_MODEL` | `src/athenaeum/triage_researcher.py` |
| `ATHENAEUM_TRIAGE_THINKING` | `src/athenaeum/triage_researcher.py` |
| `ATHENAEUM_VERIFY_MODEL` | `src/athenaeum/page_recompile_plan.py` |
| `ATHENAEUM_WIKI_DEDUP_RUNTIME_SHARE` | `src/athenaeum/run_settings.py` |
| `ATHENAEUM_WITNESS_ANCHOR_INTERVAL_MINUTES` | `src/athenaeum/claude_code_adapter.py` |
| `ATHENAEUM_WRITER_IDENTITY_ENFORCED` | `src/athenaeum/config_core.py` |
| `ATHENAEUM_WRITER_REGISTRY` | `src/athenaeum/config.py`, `src/athenaeum/receipt_settings.py` |
| `ATHENAEUM_WRITE_MODEL` | `src/athenaeum/drain_advisor.py`, `src/athenaeum/init.py`, `src/athenaeum/librarian.py`, `src/athenaeum/tiers.py` |
| `ATHENAEUM_ZERO_YIELD_ALERT_THRESHOLD` | `src/athenaeum/librarian.py`, `src/athenaeum/recovery_yield.py`, `src/athenaeum/run_settings.py` |
