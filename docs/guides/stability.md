**Reference:** [mcp](../modules/mcp.md) · [librarian](../modules/librarian.md)

# What counts as stable

Athenaeum is pre-1.0 and follows semantic versioning loosely: a minor release
(0.x) may make breaking changes, and breaking changes ship without a deprecation
period. This page says which surfaces you can build on and which you cannot. For
the release cadence and what "supported" means, see the
[support policy](install.md#support-policy); for what makes a release a minor one, see
[What makes a release MINOR](../../CONTRIBUTING.md#what-makes-a-release-minor).

## The compatibility promise

Two kinds of surface are stable:

- the names in `athenaeum.__all__`, and
- the documented surfaces in the table below.

"Stable" here means a change to one of them is a breaking change, and a
breaking change is never made silently: it is announced in the
[CHANGELOG](../../CHANGELOG.md) under `### Removed` or `### Changed`, with the
upgrade steps for that release. It does not mean a deprecation period; a minor
release (0.x) can still make the change. Read the CHANGELOG before upgrading
across a minor.

## Stable surfaces beyond `__all__`

| Surface | Where it is documented | What to expect |
|---|---|---|
| CLI commands and flags | [CLI reference](../reference/cli.md) | Generated from the real argparse tree, so the page is always current. A command can be removed or renamed in a minor release; see [Upgrading](upgrading.md) for the mapping. |
| Config keys | [Configuration reference](../reference/configuration.md) | Generated from the `resolve_*` functions. Keys that have no effect are removed rather than deprecated. |
| MCP tool names and schemas | [The MCP surface](../modules/mcp.md) | The tool list and argument shapes are documented there. A tool or argument can change in a minor release, so pin a version if a client depends on a schema. |
| On-disk file formats (raw intake, wiki frontmatter, run artifacts) | [Data formats](../reference/data-formats.md) | Existing knowledge directories are read by later releases; what a release does to an existing wiki is described in [Upgrading](upgrading.md). |
| Trust-policy interface | [Trust policy](../extending/trust-policy.md) | The question and answer shapes a policy package is written against. A change that is not additive raises `INTERFACE_VERSION` and is announced in the CHANGELOG. |
| Exit codes and environment variables | [Exit codes](../reference/exit-codes.md), [Environment variables](../reference/environment.md) | Documented; changes are announced in the CHANGELOG. |

## Experimental surfaces

These are marked experimental where they are documented. They sit outside the
promise above and may change or be removed in any minor release without a
deprecation cycle.

- Remote serving (`athenaeum serve --transport http`) and the `serve.auth.*`
  keys, see [Remote mode](remote.md).
- The witness integration (the `witness` extra and the separate
  `athenaeum-witness` package it installs).
- The source trust graph and the commands and keys that configure it.

## Internal

Everything else is internal and may change at any time without notice:

- Every importable module and name that is not in `athenaeum.__all__`.
- CLI flags, config keys, MCP tool fields and file contents that no reference
  page documents.
- Generated state under a knowledge directory (indexes, caches, sidecar files,
  lock files). Read them through the CLI or MCP tools, not directly.
- Log and diagnostic message wording.

If you need a firmer promise for one of the documented surfaces, open an issue
asking for it.

## Running athenaeum in production

Only the latest release is supported, and breaking changes ship without a
deprecation period (see the [support policy](install.md#support-policy)).
That policy is not changing, so a production install has to plan for it:

- **Pin an exact version.** Use `athenaeum==X.Y.Z`, not a range, in the
  install command from [Install](install.md), so an upgrade happens only when
  you choose it.
- **Read each release's Upgrading block before moving.** Every release
  section in the [CHANGELOG](../../CHANGELOG.md) opens with a summary and an
  `Upgrading from ...` block that lists breaking changes, behaviour changes
  and the steps to take.
- **Upgrade one minor at a time.** Going from 0.27 to 0.29, install the
  latest 0.28 first, follow its Upgrading block and run `athenaeum doctor`,
  then do the same for 0.29. Each block is written against the release
  before it, not against older ones.
- **Security fixes ship only in the latest release.** There is no
  backport to an older minor, so staying pinned on an old version means
  going without its security fixes. Watch the `### Security` entries in each
  release and upgrade promptly when one applies to you.
