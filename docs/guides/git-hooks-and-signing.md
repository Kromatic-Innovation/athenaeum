**Reference:** [routing](../modules/routing.md) · [librarian](../modules/librarian.md)

# Git hooks and commit signing

When your knowledge directory keeps its history in git (`storage.history: git`, the
default), athenaeum runs git for its own commits, tags and pushes. **By default every
one of those git commands skips your git hooks and your commit signing.** This page
says what that covers, why, and how to turn your hooks and signing back on.

`athenaeum init` prints a short notice about this when it creates a git-backed
knowledge directory. With `--no-history` there is no git repository and nothing here
applies.

## Git hooks and commit signing

### The default

Unless you opt in, each git command athenaeum starts runs with:

- `core.hooksPath` pointed at an empty directory, so no hook runs;
- `commit.gpgsign`, `tag.gpgsign`, `tag.forceSignAnnotated` and `push.gpgSign` off,
  so nothing is signed and nothing waits for a signing key.

Your git configuration files are never edited; the settings apply only to the
commands athenaeum itself starts, and only inside the repositories it manages.

### Why

Athenaeum commits and pushes unattended: the nightly run, session-end snapshots and
sync. An unattended run must not hang on a signing passphrase prompt, and a hook must
not be able to alter or block it. A failing `pre-commit` hook or an unavailable
signing key would otherwise stop a nightly run.

### What is affected

- **All hooks**, for athenaeum's own git operations: `pre-commit`, `commit-msg`,
  `pre-push`, `post-merge` and the rest. A secret scanner that you run as a
  `pre-commit` or `pre-push` hook does not run on athenaeum's commits and pushes.
- **Signing** of commits, annotated tags and pushes.

Git commands you run yourself in the same repository are not touched: your hooks and
signing apply to them as usual.

### A remote that requires signed commits

A remote that rejects unsigned commits will reject athenaeum's pushes while the
default is in force. If your remote requires signed commits, opt in (below) and make
sure the signing key is available to the account that runs athenaeum, without a
prompt.

### How to opt in

Set the key in `athenaeum.yaml` at the knowledge directory:

```yaml
storage:
  git:
    hooks_and_signing: true
```

or set the environment variable, which wins over the file:

```
ATHENAEUM_GIT_HOOKS_AND_SIGNING=1
```

`0`, `1`, `true` and `false` are accepted in the environment variable; any other
value is an error rather than a guess. With the setting on, athenaeum's git commands
use your own git configuration: your hooks run and your signing settings apply. A hook
that fails or a key that is unavailable then makes the command fail, and an unattended
run that hits it stops.

The key is described in the [configuration reference](../reference/configuration.md#resolve_storage_git_hooks_and_signing).

## See also

- Guides — [Install](install.md) · [Daily operation](daily-operation.md) · [Troubleshooting](troubleshooting.md)
- Modules — [routing](../modules/routing.md) · [librarian](../modules/librarian.md)
- Reference — [configuration](../reference/configuration.md) · [CLI](../reference/cli.md#athenaeum-init)
