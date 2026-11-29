athenaeum 0.32.0
**Summary.** 0.32.0 has two themes. The first is that athenaeum no longer
guesses which fields are private: only fields a `storage.routes` rule names are
kept off the page, and the two older field tables are removed. The second is
safer unattended runs: API spending now has default dollar limits, the nightly
`athenaeum run` waits for a busy run lock instead of exiting, and a refused lock
names its holder. It is a MINOR release because it removes configuration keys
and built-in defaults, adds a flag and a status field, and carries two breaking
changes. `athenaeum.__all__` is unchanged.

For most users:

- Breaking changes: two entries are marked `**BREAKING:**`, and each has a step
  below. (1) The built-in private-field lists (`emails`, `phones`,
  `former_emails`, `alt_emails` for the `pii` class, and every field for any
  other class mapped outside the corpus) are gone; an install that relied on
  them has undeclared vault data, and `athenaeum run` and the contact writers
  refuse to start until a `storage.routes` rule names the fields. (2)
  `storage.excluded_fields` and `storage.excluded_read_mapping` are removed and
  refused at first use.
- Behaviour changes: API spending is limited to 10 US dollars per run and 20
  US dollars per day unless you set `spend.max_usd_per_run` or
  `spend.max_usd_per_day`. A real `athenaeum run` waits up to 3600 seconds for a
  live holder of the run lock (`--wait 0` restores fail-fast). `athenaeum
  disable --compile` now also stops `ingest`, `drain` and the other model-calling
  commands, and the two model-client builders take a required `aspect`
  argument. The corrections ledger names records by ordinal, so a script reading
  the old keys needs the new ones.
- Security-relevant: a correction value rejected for an unlisted field is no
  longer written in plain text to the committed corrections ledger or the handoff
  note (see `### Security`).

**Upgrading from 0.31.0**

1. `pip install -U athenaeum` (or `uv tool upgrade athenaeum`), then
   `athenaeum doctor`.
2. If `athenaeum.yaml` maps any class to a location outside the corpus (for
   example `pii: excluded`), run `athenaeum storage status --suggest-routes` and
   copy the printed `storage.routes` entries into `athenaeum.yaml`. They
   reproduce the previous behaviour exactly. Then delete `storage.excluded_fields`
   and `storage.excluded_read_mapping` if you set them. An install with no
   location outside the corpus in use needs neither step.
3. If a run may spend more than 10 dollars, or a day more than 20, set
   `spend.max_usd_per_run` or `spend.max_usd_per_day` in `athenaeum.yaml`. Set a
   key to `null` (or the environment variable to `none`) to turn a limit off. A
   first large import may need a higher limit.
4. If a scheduler step runs `athenaeum run` with its own timeout, make that
   timeout longer than 3600 seconds, or pass `--wait` explicitly.
5. The old read-flag names (`with_pii`, `include_excluded`, `--with-pii`,
   `--include-excluded`, `--excluded-fields`) and the `athenaeum retire-pages`
   alias still work in this release and print a notice. The 0.31.0 notes said
   they would go in the next minor release; they did not, so keep renaming
   (`include_sensitive`, `--sensitive-reads`, `athenaeum retire`).
6. If you run `athenaeum disable --compile` or `ATHENAEUM_DISABLED=compile`,
   note that `ingest`, `drain` and the other model-calling commands now stop
   too. Code that builds a model client outside the CLI must pass `aspect`.

## Reviewer attestation

Reviewed by Zenodotus panel (drive-by-installer, production-evaluator,
maintainers-maintainer) against ref d626e5751e2d4849c0151d57d0d6020fe2c434b7 on 2026-11-28.
Trigger: tag.
Verdict: conditional (release-gate mode; 4 follow-ups filed).
Time-to-first-success (drive-by-installer): 3 min.
One in-diff test failure the panel found (an empty [Unreleased] after the release cut) was fixed in 90b36d53369cc7bc8fedc9cd454145de7c88dc59.
