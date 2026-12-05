# Source adapters — examples

An **adapter** turns an external source (an API, an export file, a message feed,
a scraper) into raw-intake files that Athenaeum's librarian compiles into the
wiki. The contract every adapter follows is documented in
[`docs/extending/adapter-contract.md`](../../docs/extending/adapter-contract.md); the bundled
[`adapter-authoring`](../../skills/adapter-authoring/SKILL.md) skill is the
guided walkthrough.

## Contents

- **[`minimal_adapter.py`](minimal_adapter.py)** — a synthetic, generic,
  runnable Lane-A adapter. It writes one raw-intake file under
  `raw/<source>/<timestamp>-<uuid8>.md` using only Athenaeum's public
  `render_frontmatter` helper, writes atomically, path-guards
  the write to stay inside `raw/`, and declares provenance. Copy it as a
  starting point for a real adapter.

  ```bash
  athenaeum init --path /tmp/kb                          # scaffold raw/ + wiki/
  python examples/adapters/minimal_adapter.py /tmp/kb --source press-releases
  athenaeum run --path /tmp/kb                           # compile raw → wiki
  ls /tmp/kb/wiki                                        # see the compiled entity
  ```

- **[`linkedin_export.py`](linkedin_export.py)** — reads the archive from
  LinkedIn's "Download your account data" and writes one raw file per connection
  (name, company, position, date connected, profile address). `messages.csv` is
  read only with `--messages`, one raw file per conversation.

  ```bash
  python examples/adapters/linkedin_export.py linkedin-export.zip /tmp/kb --dry-run
  python examples/adapters/linkedin_export.py linkedin-export.zip /tmp/kb
  athenaeum intake check --path /tmp/kb /tmp/kb/raw/linkedin
  ```

- **[`slack_export.py`](slack_export.py)** — reads a Slack workspace export and
  writes one raw file per channel per month, with user ids resolved to display
  names and join, leave and bot messages dropped. With no `--channel` it lists the
  channels and their message counts and writes nothing; pick channels with
  `--channel NAME` (repeatable).

  ```bash
  python examples/adapters/slack_export.py slack-export.zip /tmp/kb
  python examples/adapters/slack_export.py slack-export.zip /tmp/kb --channel general
  athenaeum intake check --path /tmp/kb /tmp/kb/raw/slack
  ```

  **Both export adapters** take the export as an unpacked directory or a `.zip`,
  need no sign-in, key or network, and import nothing from `athenaeum`. They
  accept `--dry-run` (counts only, nothing written) and `--limit N` (the first N
  records). Standard output is counts only, never a name, address or message text
  (the Slack channel listing prints channel names, since that is how you choose
  one). They read and check the whole input before writing, so a missing column or
  key stops the run with a message naming it and no file written, and they refuse
  an archive that has a path escaping the archive root. Each file's docstring says
  on what date the vendor's published export format was checked; export formats
  change, and a clear failure is all these examples promise.

  - **Re-runs.** The contract lets a producer re-emit a record and leaves the merge
    to the compile run. These examples also keep a state file beside their output
    (`raw/linkedin/.linkedin_export_state.json`, `raw/slack/.slack_export_state.json`)
    that holds one hash of each record's `source` and one of its content, nothing
    readable. A record whose content has not changed is not written again; one
    whose content changed is written as a new file. Raw discovery reads only `.md`
    and `.jsonl` files, so the engine ignores the state file. Delete it to re-emit
    everything.
  - **What is left out.** The contract has no front-matter field for a contact's
    email address, so the LinkedIn adapter does not read `Email Address`. The Slack
    adapter reads only the channels in `channels.json`, not private channels or
    direct messages.
  - **Other people's data.** An export contains other people's personal information,
    and you are responsible for where the output is stored: keep the knowledge
    directory somewhere you would keep the export itself.

These examples are intentionally **synthetic and generic** — no PII, no
credentials, no private integration details. Real production adapters live in
their own host repositories by design; Athenaeum's OSS contract stops at the
on-disk raw-intake shape (see [`docs/design/provenance-shape.md`](../../docs/design/provenance-shape.md) §6).

For an adapter that bridges an agent runtime's own memory folder (Lane B —
`raw/auto-memory/<scope>/…`), see
[`docs/guides/claude-code.md`](../../docs/guides/claude-code.md)
instead.
