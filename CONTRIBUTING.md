# Contributing to Athenaeum

Thank you for your interest in contributing to Athenaeum!

## Development setup

1. Fork and clone the repository
2. Install in development mode: `pip install -e ".[dev,vector]"`
3. Install the repo's git hooks: `bash scripts/install-git-hooks.sh`
4. Run the test suite: `pytest tests/ -v`, or `scripts/run-tests.sh` (see below)
5. Run the linter: `ruff check src/ tests/`

The `[dev,vector]` install matches what CI installs
(`.github/workflows/ci.yml`), so a fresh clone following these steps runs the
same test set CI runs — nothing is silently skipped. The `vector` extra pulls
in `chromadb`, which the vector-search and clustering tests need. If you don't
intend to touch search or clustering, `[dev]` alone works and those tests skip
automatically (vector-backend tests skip without the `vector` extra); MCP server tests need `fastmcp` (already included in `[dev]`).

Read the next section before you file a bug about a red suite: a handful of
tests depend on properties of your MACHINE rather than of athenaeum, and they
name the property they need when they skip.

## Test-suite environment contract

CI is green on `develop`. Your clean checkout may not be, and that is not
automatically a defect — parts of the suite need something from the environment
that CI happens to provide. Those preconditions are a documented contract, not
folklore. They live in one place, [`tests/env_contract.py`](tests/env_contract.py),
and a test whose precondition is unmet **skips with that precondition named**
rather than failing. If you see a bare failure in one of these areas, that is a
bug worth reporting (athenaeum#2136 is the issue that established this).

What the suite assumes:

- **Run from the repository root**, with your virtualenv's `bin/` on `PATH`.
  A number of tests spawn the installed `athenaeum` console script as a
  subprocess; without the venv on `PATH` they resolve a different interpreter.
- **A git committer identity** (`user.name` / `user.email`, or the
  `GIT_AUTHOR_*` / `GIT_COMMITTER_*` variables). Many fixtures `git init` and
  `git commit` a throwaway corpus; with no identity, those commits refuse and
  the tests fail inside the fixture rather than in the code under test.
  `tests/conftest.py`'s `_git_identity` fixture supplies one for the suite's own
  subprocesses.
- **No git-config setup of your own.** The suite isolates git config itself:
  an autouse fixture in `tests/conftest.py` points `GIT_CONFIG_GLOBAL` at an
  empty-hooks config, sets `GIT_CONFIG_NOSYSTEM=1`, and strips
  `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_<n>` / `GIT_CONFIG_VALUE_<n>`, so a
  global `core.hooksPath` or a hook manager cannot reach fixture commits. A test
  that must see your real git config opts out with
  `@pytest.mark.real_git_config`.
- **No outbound network.** The default selection is offline *by enforcement*,
  not by convention: `tests/conftest.py` blocks every non-loopback socket
  connection, and routes chromadb's model-downloading embedding function
  through an offline stand-in. A test that needs the network carries the
  `eval`, `live` or `embedding` marker and is deselected by default.
- **`ANTHROPIC_API_KEY` is not needed** — and an EMPTY value is treated the
  same as an absent one. (An environment exporting the variable with no value
  used to fail six `tests/evals/test_write_path.py` tests; see athenaeum#2136.)
- **Host tooling the shell-hook tests shell out to** — `bash`, `git`, `jq`,
  and in places an `sqlite3` *binary* (the Python `sqlite3` module is a
  different thing and does not satisfy those). Each is probed by
  `tests/test_shell_hooks.py`'s `_require`, which skips naming the missing
  tool.
- **A volume that folds names, for the tests that are about folding.** The
  storage path tests that exercise case aliases and Unicode normalisation
  variants need a temporary directory where two spellings of a name are one
  file: the `case_folding_volume` and `normalisation_folding_volume` contract
  properties. macOS's default volume has both; Linux has neither, so those
  tests skip there, naming the property. CI's macOS job
  (`storage-paths-macos` in `.github/workflows/ci.yml`, part of `CI Required`
  when storage paths change) runs them in strict mode, where a skip is a
  failure.
- **You do NOT need to isolate `HOME`.** The suite redirects
  `ATHENAEUM_CACHE_DIR` and `ATHENAEUM_SPEND_LEDGER` to a throwaway directory
  (`tests/conftest.py`'s `pytest_configure` hook, narrowed per test by the
  `_isolate_cache_dir` fixture), and every test that resolves a path from
  `HOME` directly — the real default knowledge root or cache dir — is either
  isolated the same way or, for the handful whose documented job is reading
  the real tree, opted in via the `reads_live_knowledge_tree` marker.
  `tests/fixtures/default_root_guard.py` enforces this: any OTHER open under
  either real default root fails loudly instead of silently reading (or
  writing) your actual knowledge base. The suite passes whether your machine
  has a real athenaeum install or not (athenaeum#2452).
- **Do NOT, however, carry ambient athenaeum or knowledge configuration in
  your environment.** `KNOWLEDGE_ROOT`, `KNOWLEDGE_WIKI_PATH`,
  `KNOWLEDGE_RAW_PATH` and the `ATHENAEUM_*` knobs are honoured by config
  resolution exactly as they are in production, so an exported value wins
  over a test's own tmp fixture and the test fails on a path it never chose.
  Measured: with `KNOWLEDGE_WIKI_PATH` exported,
  `tests/test_cli.py::TestServe::test_serve_reads_vector_backend_from_config`
  resolves `wiki_root` to that value instead of its fixture and fails; unset
  it and the same test passes. If you keep such variables in your shell
  profile, run the suite with them cleared (`env -u KNOWLEDGE_WIKI_PATH …`).
  This is the one respect in which a *clean* environment is genuinely
  required, and it is the opposite of the HOME/XDG point above — the suite
  can isolate its own outputs, but it cannot tell your deliberate
  configuration apart from an accident.

### Known environment-sensitive modules

If the suite is red, check this list before anything else:

- `tests/test_cli.py` — `TestServe` / `TestReindex` need the vector
  backend, and `TestServe` is sensitive to ambient `KNOWLEDGE_*` variables.
- `tests/test_search.py` — `TestReindexUnderLiveServer` and eleven
  `pytest.importorskip("chromadb")` sites need the `[vector]` extra.
- `tests/test_runlock.py` — `TestIngestPathHeartbeatWiring`'s `session_end`
  case reindexes, so it needs the vector backend.
- `tests/test_shell_hooks.py` — shells out to `bash`/`git`/`jq`/`sqlite3`,
  isolates its own `HOME`, and its `rebuild-index.sh` cases drive the real
  vector backend.
- `tests/test_surface_divergence.py` — `TestInstalledCli` builds a wheel and
  a child venv; see `runtime_deps_in_base_interpreter` below.
- `tests/evals/test_write_path.py` — drives the real librarian end to end
  against a canned client; needs no credential, but see the
  `ANTHROPIC_API_KEY` note above.
- `tests/test_mcp_server.py`, `tests/test_scoped_access.py`,
  `tests/test_session_end.py`, `tests/test_delta.py`,
  `tests/test_delta_compile_equivalence.py`,
  `tests/test_librarian_clusters.py`, `tests/test_merge_fold_write_paths.py`,
  `tests/test_retrieval_golden_1420.py`, `tests/test_pii_off_corpus.py`,
  `tests/test_type_filter.py` — all carry `pytest.importorskip("chromadb")`
  guards for the `[vector]` extra (44 sites across the suite).

The properties enforced mechanically, by name, are:

- **`vector_backend`** — `chromadb` is importable, i.e. you installed the
  `[vector]` extra. Six tests need the real vector backend and cannot be
  faked; they skip under a `[dev]`-only install.
- **`runtime_deps_in_base_interpreter`** — athenaeum's runtime dependencies
  live in the *base* interpreter's `site-packages`.
  `tests/test_surface_divergence.py`'s fresh-install test builds a wheel and
  installs it into a `--system-site-packages` child venv; PEP 405 venvs do not
  nest, so that child can only import athenaeum's dependencies when they are in
  the base interpreter — true for CI (which `pip install`s straight into the
  runner's Python), false for the virtualenv this page tells you to create. The
  test skips in a virtualenv and runs in CI.

### The clean-venv CI job

`.github/workflows/ci.yml`'s `clean-venv` job installs exactly what step 2
above installs — `pip install -e ".[dev]"`, **without** `requirements-ci.txt`
— then collects the whole suite, runs a dependency-surface smoke subset, and
runs `scripts/check_declared_imports.py`. It exists because the undeclared-
`httpx` incident (athenaeum#2136) was invisible to every other job: CI installs
with the lock, which pinned an `anthropic` that still happened to carry `httpx`,
so a dependency the tests import directly and pyproject declared nowhere looked
fine for as long as the resolver cooperated.

In that job `ATHENAEUM_TEST_ENV_CONTRACT=strict` is set, which promotes every
contract skip above into a **failure** — otherwise "skipped" could mask
"undeclared", which is exactly the masking this job exists to prevent. A test
added to that job's smoke subset must therefore satisfy every contract property
a `[dev]`-only install provides.

`scripts/check_declared_imports.py` is runnable locally and needs no network:

```bash
python scripts/check_declared_imports.py
```

It fails, naming the import and its file, when `src/` or `tests/` imports a
third-party package that `pyproject.toml` declares nowhere. A genuinely
optional import is exempt when it is guarded by `try: ... except ImportError`;
a *lazy* import inside a function body is not (athenaeum#542 settled that —
deferring the crash does not declare the dependency).

### Hash-locked installs

A workflow job that reads a secret, or that may request an identity token
(`id-token: write`), installs only packages whose exact files are known in
advance (athenaeum#4404). Two generated files list them, each with a version
and the sha256 of every file PyPI has for it:

- `requirements-evals.txt`, for the jobs in `evals.yml`;
- `requirements-release.txt`, for the release build.

Two more hold tools that jobs without a sign-in install beside athenaeum
(athenaeum#4512): `requirements-uv.txt` for the `test` job in `ci.yml`, and
`requirements-checkers.txt` (twine and pyroma) for `oss-readiness.yml`.

Their versions come from `requirements-ci.txt`, or from `pyproject.toml` for a
package it pins with `==`. After changing a version in either place, rebuild
all four files and commit them with the change:

```bash
python scripts/lock_hashed_requirements.py          # needs network, no packages
python scripts/lock_hashed_requirements.py --check  # offline: do the versions agree?
```

The result is the same on any machine. Dependabot's version bumps should not
need this step, because it edits every requirements file that lists the package,
hashes included. If its pull request is red on `tests/test_hashed_requirements_parity.py`,
run the first command on its branch.

If you add a dependency to the core, `dev` or `vector` list in `pyproject.toml`,
add its pin, and a pin for anything new it brings in, to `requirements-ci.txt`
first. On every pull request, two required jobs in `ci.yml` install the files
and name a package that is missing: `locked-install` for the eval jobs, and
`locked-release-build` for the release build, which it also runs. A package listed in
`requirements-ci.txt` that the eval jobs do not need belongs in the script's
`NOT_NEEDED` set.

`tests/test_locked_installs_ci_wiring.py` fails when a job that can sign in
gains any other install command. Its docstring lists what it cannot see.

## Git hooks: public-safe-lint at the push boundary

Cloning does not install hooks by itself, which is why step 3 above is a
separate, explicit command (safe to re-run). It sets `core.hooksPath` to
the tracked `.githooks/` directory, which wires in `.githooks/pre-push`
(athenaeum#1104).

That hook runs `public-safe-lint.sh` (the same org-agnostic leak scanner
`.github/workflows/public-safe-lint.yml` runs in CI) against a **clean
`git archive` export** of each commit you're about to push — never your
working tree, so gitignored clutter (`.venv`, `.zenodotus`, ...) can't hide
a real hit or, conversely, can't produce a false one CI would never see
either. It also fails if any rule's suppressions
(`.public-safe-lintignore`) aren't already reviewed and named in
`.public-safe-lint-suppression-allowlist` at the repo root — a rule that
starts being suppressed for the first time is a signal worth a human
noticing before it reaches a public remote, not something CI-after-the-fact
should be the first to catch.

**Bypass**, for a repo that is genuinely private, or a push that carries no
doc/prose change at all:

```bash
SKIP_PUBLIC_LINT=1 SKIP_PUBLIC_LINT_REASON=private-repo   git push ...
SKIP_PUBLIC_LINT=1 SKIP_PUBLIC_LINT_REASON=no-doc-change  git push ...
```

`SKIP_PUBLIC_LINT_REASON` must be one of those two values — an unset or
unrecognized reason is refused rather than silently allowed. Every bypass
is appended (never silently) to the untracked `.git/public-safe-lint-bypass.log`
with a timestamp, branch, remote and reason, and printed to the push
transcript.

**If you're pushing from a container or CI-like environment that forces
`core.hooksPath` to something else** (some sandboxed dev environments do
this workspace-wide, for their own unrelated hook needs — environment-based
git config outranks a repo's own `.git/config` setting, so the hook above
can be silently skipped there), use `scripts/git-push-safe.sh` instead of
`git push`; it forces the correct hooks path via `git -c`, which outranks
even that kind of override.
## Machine-local kinds and their anchors

Machine-local files are reached through `athenaeum.storage.local` by a registered
*kind* (`register_kind`), never by a path. A kind's *anchor* says what its relpath is
relative to:

| anchor | resolves to | with `home=` given |
|---|---|---|
| `cache` | the cache root | n/a (`cache_dir=`) |
| `root` | a store root passed by the caller (only `config` and `quiesce_marker`) | n/a |
| `home` | the home directory | that directory |
| `xdg_config`, `xdg_data`, `xdg_state` | `$XDG_CONFIG_HOME`, `$XDG_DATA_HOME`, `$XDG_STATE_HOME` when absolute, else `~/.config`, `~/.local/share`, `~/.local/state` | `<home>/.config` etc.; the variables are ignored |
| `claude_config` | `$CLAUDE_CONFIG_DIR` when non-empty, else `~/.claude` | `<home>/.claude`; the variable is ignored |

Take the relpath from the code that writes the file, byte for byte, and let the code win
where a table or an issue disagrees with it (`schedule.py` hard-codes `~/.config` and
`~/.local/state`, so those kinds are at `home`, not at an XDG anchor). Host kinds are read
with `host_file` and `host_dir`; a kind registered `host_file_read` or `host_dir_read` cannot
be written or removed. Add a registry row for every kind you register (a store file that
waits for athenaeum#3227 names it as `interim_kind`), and keep a public method name off the
boundary lint's Path-method list.

## Storage-wave lanes: run the preflight before you hand back

A storage-wave lane (the issues of the storage rework, athenaeum#3221) runs one command
before it hands back, from the lane's checkout with its branch pushed:

```bash
python scripts/lane_preflight.py --pr-body-file <your PR body>
```

It prints a receipt, one PASS, FAIL or SKIP line per check, and exits non-zero on any FAIL.
The checks are the defects reviewers kept finding by hand: `ruff` at 100 columns, `mypy` as CI
runs it, the public-safe lint on a clean export of `HEAD` (a bare `#N` issue reference), the
import-cycle test, a swallowed storage refusal (`except OSError` around a storage call that
does not first re-raise `AccessDenied`, `LocalRefusal` or `BackendKeyError`), a new
monkeypatch of `pathlib.Path`, `shutil` or `builtins.open` in a test, the lane scope check, the eval receipt check, an unpushed branch
(`origin/<branch>` missing or not equal to `HEAD`), and the tests of every touched module on
a scratch `git merge origin/develop` tree. The merged-tree run uses a temporary worktree and
never changes your checkout. `--only` and `--skip` choose checks; a skipped check is printed
as SKIP, not as a pass.

One rule the preflight enforces:

- **Count facade calls, do not spy on the stdlib.** A test that has to prove a module goes
  through storage uses the `facade_io_counts` fixture (`tests/storage_wave/seam.py`), not a
  monkeypatch of `Path.read_text`, `shutil.move` or `open`. The offenders that predate the
  lint are in `tests/storage_wave/seam_monkeypatch_allowlist.txt`, and so are the
  `except OSError` handlers in `tests/storage_wave/oserror_swallow_allowlist.txt`. Both lists
  only shrink: delete a line when you fix its site, and never add one.

A new machine-local kind also needs a row in `tests/storage_wave/kind_write_modes.csv` naming
the module and function of the writer it replaces and the file mode that writer used
(`private` for 0600 and 0700, `umask` otherwise); `tests/storage_wave/test_invariants.py`
fails when the kind's `private` flag disagrees with that row.

## Making "the tests passed" a checkable claim

Plain `pytest tests/ -v` is fine for a quick check or a single test
(`pytest tests/test_x.py::test_y -v` — nothing here changes that). For the
"is the full suite green" question that gates a PR, use
`scripts/run-tests.sh` instead (athenaeum#1105):

```bash
scripts/run-tests.sh                 # same as `pytest tests/`, plus a baseline diff
scripts/run-tests.sh tests/test_x.py # narrower target, same diff logic
scripts/run-tests.sh --update-baseline   # after confirming a new CI-environment failure is real, not a mistake
```

Two problems this closes, both hit in the same real session
(athenaeum#1105's own report): a pytest exit code silently masked by piping
through `tee`/`tail` (bash reports the *last* command's exit status, not
pytest's — this script never internally pipes pytest into anything; it
redirects straight to a file), and "the suite passed" being unfalsifiable
because the failing set is environment-sensitive — 0 on CI, a different
handful on each of two other hosts a past session measured.

`tests/known-ci-failures.txt` is the committed baseline this script diffs
against, and it is deliberately the **CI-environment** baseline only (empty,
since CI is green on develop) — not a stand-in for whatever your particular
host happens to fail. So a failure that is really an unmet precondition from
the [environment contract](#test-suite-environment-contract) does **not**
belong in this file: the fix is a named skip at the test, which is what makes
it legible to the next person, where a baseline line would only make it
invisible. The baseline stays a statement about CI.

A failing nodeid the script has never seen in that
file is reported under an **UNRECOGNIZED** heading and always makes the
script exit non-zero, even if you're fairly sure it's a pre-existing quirk
of your host rather than something your change broke — this script can't
tell those apart from a single run, so it surfaces the failure instead of
guessing. See the script's own header comment for the full rationale, and
`scripts/run-tests.sh --help`-style usage at the top of the file.

**If you're piping this script's own output** (`scripts/run-tests.sh | tee
run.log`), a bare `$?` afterward reports `tee`'s exit status, not this
script's — that is a property of the pipe, unrelated to anything this
script can control from inside itself. Read `${PIPESTATUS[0]}` (bash) for
the real exit code, or skip the pipe and redirect instead:
`scripts/run-tests.sh > run.log 2>&1`.

## Supported Python version

Athenaeum supports **one Python version at a time — currently 3.13.** CI
(`.github/workflows/ci.yml`) tests that version only.

This is a maintenance-burden decision, not a cost saving: athenaeum is a
public repo, so GitHub-hosted Linux runner minutes are free and unlimited
here, and the org pays nothing for extra matrix legs. What extra legs cost is
maintenance surface — every dependency bump has to satisfy every pinned
interpreter, every version-conditional code path has to be kept alive, and
every red leg has to be triaged even when the others are green. Read a
single-version matrix as intentional, not an oversight — do not re-add legs
to "restore compatibility" or "save CI cost" (there is none to save).

**What works on which Python.** Only 3.13 is supported, and it is the only
version the test suite runs on. Newer releases are watched, not supported: the
`extras-resolve` job in `ci.yml` resolves each extra (`mcp`, `vector`,
`witness`, and the combined `mcp,vector,witness`) for 3.13, 3.14 and 3.15 and
reports the result per version in its job summary. It is not part of
`CI Required`, so a red leg on a newer Python is a report, not a blocker. As
resolved with uv on 2026-12-11:

| Python | `mcp` | `witness` | `vector` |
|--------|-------|-----------|----------|
| 3.13 (supported, CI-tested) | resolves | resolves | resolves |
| 3.14 | resolves | resolves | resolves (resolve-only; the suite is not run) |
| 3.15 | resolves | resolves | installs **without** `chromadb` |

On 3.15 `chromadb` needs `onnxruntime`, which has no 3.15 wheel yet, so
`pyproject.toml` marks it `python_version < "3.15"`. `pip install
"athenaeum[vector]"` then succeeds instead of failing with
`ResolutionImpossible`, and selecting `search_backend: vector` logs why the
backend is unavailable and falls back to `fts5`. The unblocking path is
athenaeum#3345 (moving text embedding into the provider seam): once
embedding no longer needs `onnxruntime` locally, drop the marker. An
`onnxruntime` 3.15 wheel would do the same.

Bumping the supported version is one change, not three independent ones —
update these together, in the same PR:

- `strategy.matrix.python-version` in `.github/workflows/ci.yml` (plus the
  `types` job's `Set up Python` step and its `[tool.mypy] python_version` in
  `pyproject.toml`, which track the same version)
- `requires-python` in `pyproject.toml`
- the `Programming Language :: Python :: 3.*` trove classifiers in
  `pyproject.toml`
- the `extras-resolve` matrix in `ci.yml` and the table above

## Pull requests

- Open PRs against the `develop` branch. Never open a PR directly against `main` — `main` is the release branch and is only updated via the promotion workflow.
- Include tests for new functionality
- Add a `CHANGELOG.md` entry under `## [Unreleased]` — see [Changelog rules](#changelog-rules) for which category it belongs in and why a removal has to say so explicitly
- Ensure all existing tests pass
- Follow the existing code style (enforced by ruff)
- Keep mechanical reformat commits separate from behavior changes — a reviewer (or release gate) should never have to dig a logic change out of a formatting diff
- **Write tracker citations as `athenaeum#NNN`, never bare `#NNN`.** This repo is public and cites several trackers, so a bare `#NNN` (in a CHANGELOG entry, a doc, or a code comment) doesn't say which one it means. The required `public-safe-lint` check (folded into `CI Required`) flags a bare `#NNN` as `bare-issue-ref`, so qualifying it keeps your first commit green. A reference to another repo's tracker uses that repo's qualifier instead (e.g. `hestia#123`); an already-qualified GitHub link `[#123](https://github.com/owner/repo/issues/123)` is fine as-is. After a closing keyword (`Closes`, `Fixes`, `Resolves` and their variants), write `Kromatic-Innovation/athenaeum#NNN` instead: GitHub does not close an issue on `athenaeum#NNN`, so a pull request whose body says `Closes athenaeum#NNN` merges and leaves the issue open.
  Only the prefixes in the allow-list in `tests/test_tracker_citation_prefixes.py` are accepted: a `<prefix>#<number>` naming a tracker a reader of this repository cannot open fails that test.

## Inbound contribution licensing

Athenaeum does **not** require a Developer Certificate of Origin (DCO) sign-off
or a Contributor License Agreement. Inbound contributions are licensed under the
project's Apache-2.0 License by **Section 5** of that license: any contribution
you intentionally submit for inclusion in the work is under the same terms as
the work itself, with no separate agreement required. Opening a pull request
against this repository is that intentional submission — nothing further (no
`Signed-off-by` trailer, no `git commit -s`) is needed to certify it.

## Branch flow and promotion

Athenaeum uses a develop-first flow, matching the rest of the Kromatic repos:

1. **Feature work** — branch from `develop`, open a PR with `--base develop`, merge when CI is green.
2. **Release promotion** — once `develop` is in a shippable state, a maintainer triggers the [`Promote Main`](.github/workflows/promote-main.yml) workflow (`workflow_dispatch`). It validates that `main` is a strict ancestor of `develop`, confirms required CI checks passed on the `develop` SHA, and fast-forwards `main` to that SHA via the GitHub refs API. No merge commits are introduced on `main`, so `main` history stays linear.
3. **If the fast-forward precondition fails** (e.g., commits landed on `main` directly), open a `chore: sync develop with main` PR from `main` → `develop` first, then re-run the promotion.

There is no `staging` branch — unlike our deploy-pipeline repos, athenaeum is a library, and PyPI releases are handled separately via [`release.yml`](.github/workflows/release.yml).

The running MCP server records the commit it is on in `dist/.build-sha`, kept in sync via [`scripts/deploy-guard.sh`](scripts/deploy-guard.sh) or [`scripts/deploy-sync.sh`](scripts/deploy-sync.sh), so a deployed instance can report how far behind `main` it is — see [`docs/measurements/deploy-sha-stamp.md`](docs/measurements/deploy-sha-stamp.md). Both scripts also constrain that refresh under `requirements-ci.txt` when it is present in the deploy tree, for dependency parity with CI; after a fast-forward, run the [post-ship re-sync check](docs/measurements/deploy-sha-stamp.md#post-ship-re-sync-athenaeum1960) to confirm it landed.

## Versioning and releases

The version number changes when a release is cut, and at no other time. There
is no per-merge version bump: any number of pull requests can merge to
`develop` between two releases while `version` in `pyproject.toml` stays where
it was. A large gap between two versions therefore means a long span between
releases, not a long list of them.

- **Releases ship when their changes are ready**, on no fixed schedule, from
  whatever `develop` reads at the time of the cut. Sometimes several land
  close together, and only the latest is supported. The cut sets `version` in
  `pyproject.toml` and tags that commit; the tag is what publishes. Pushing a
  `v*` tag is the only trigger on [`release.yml`](.github/workflows/release.yml),
  which builds from the tag and publishes to PyPI with provenance
  attestations. A span with no merges produces no cut.
- **MAJOR is reserved for 1.0.** Until then it stays at `0`, and no change
  bumps it.
- **Contributors leave `version` alone.** Write the changelog entry; the cut
  reads your entry, not your version number.

### What makes a release MINOR

Athenaeum is pre-1.0, so under semver a MINOR bump is the signal for a
significant consumer-visible addition or a removal (`0.y.z` gives MAJOR no such
role). The decision is derived from the changelog content for the span, not
from a judgement call at cut time: a release is MINOR when its `[Unreleased]`
block has an `### Added` heading, a `### Removed` heading or a `BREAKING`
marker, and the cut bumps MINOR and resets PATCH. Otherwise (only Changed,
Fixed, Security or docs entries) it is a PATCH.

A reader comparing two published versions should look at the MINOR digit to
ask "could this break me?". How to pin a version in production is in
[Running athenaeum in production](docs/guides/stability.md#running-athenaeum-in-production).

**A tag with no GitHub Release.** `release.yml` creates the Release for every new
tag. If a `v*` tag ever lacks one (the early tags predate that job), maintainers
run `python scripts/backfill_github_releases.py`. It prints a plan by default and
creates nothing; `--apply` creates the missing Releases from the changelog
(`CHANGELOG.md`, then `CHANGELOG-archive.md`, then the annotated tag message),
never marks them Latest, and skips any tag that already has one, so a rerun
changes nothing.

### Changelog rules

`CHANGELOG.md` is [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
format, with one addition established by `[0.22.43]` and expected of every
release section from here on. A release section is ordered:

1. **An `Upgrading from <previous tag>: breaking and removed` block** —
   collecting every breaking and removed item in the span, so an upgrader does
   not have to read the whole section to find what will bite them. Each bullet
   restates (and is also detailed in) a `### Removed` or `### Changed` entry
   further down; the block is a summary, never the only mention.
2. **A `Highlights` block** — a handful of bullets covering what a reader would
   actually want to know landed, grouped by theme rather than by category.
3. **The Keep-a-Changelog categories** — `### Added` / `### Changed` /
   `### Fixed` / `### Removed`. Because a release section can span many merges,
   these are grouped in merge order (newest first) and so each category may
   appear more than once in a single release section. That is expected; do not
   flatten a published section into one block per category.

For a contributor this means: **append your entry under `## [Unreleased]`**, in
the matching category, creating the category heading if it is not there yet. Do
not add an `Upgrading from` or `Highlights` block to `[Unreleased]` — both are
written at cut time, from the accumulated entries. If your change removes or
breaks public surface, say so explicitly in a `### Removed` entry (or mark the
`### Changed` entry as breaking), because that entry is what the cut reads to
decide whether the release is MINOR (see [What makes a release MINOR](#what-makes-a-release-minor)). Tracker citations follow the
`athenaeum#NNN` rule above.

### Removed-key notices expire

When a release removes a configuration key, `_REMOVED_CONFIG_KEYS` in
`src/athenaeum/config_core.py` gets a notice for it, and
`_REMOVED_CONFIG_KEY_RELEASES` records the release that removed the key.
Compatibility code has an end date: **delete the entry two MINOR releases
after the one that removed its key** (a key removed in `0.31.x` goes in the
`0.33.0` release). `test_removed_key_notice_is_deleted_two_minors_after_its_release`
in `tests/test_config_unknown_keys.py` computes this from the package version
and fails when an entry becomes due, so the release that makes it due is the
one that deletes it. Deleting an entry also deletes its row in
`_REMOVED_CONFIG_KEY_RELEASES` and any test that asserts its notice, and the
`### Removed` entry in `CHANGELOG.md` names the keys that no longer get one.

The exception is a key whose stale presence would silently change what a
reader can see: it never expires, because ignoring it is worse than a
permanent notice. List such a key in `_NEVER_EXPIRING_REMOVED_CONFIG_KEYS`
instead of letting it lapse.

## Project continuity

Athenaeum currently has a single primary maintainer, and it is worth saying so plainly: if the project goes quiet for a stretch, issues and PRs may sit unanswered. The mitigations are structural rather than aspirational. The code is Apache-2.0, so anyone can fork it and carry on without permission. The repository and its full history stay public on GitHub. And every release is reproducible from source — tags live on `main` and [`release.yml`](.github/workflows/release.yml) builds and publishes from the tag with provenance attestations — so you are never dependent on the maintainer to keep using or rebuilding what you already run. If you are betting on Athenaeum for something important and want to shrink that risk further, contributing reviews, tests, or docs is the most direct way to widen the bus factor.

**Most commits here are authored by bots, and you should know what that does and does not mean.** The `kromatic-development-agent[bot]` and `dijkstra-kromatic[bot]` identities account for the large majority of commits in a typical release window; the named human commit count is small by comparison. Those bots are autonomous coding agents operating under the maintainer's direction — they are not a second maintainer, and they do not widen the bus factor. Every branch they produce lands through the same pull request, the same required CI, and the same maintainer approval that a human contribution does; none of them can merge to `develop` or `main` on their own authority, and branch protection is what enforces that rather than convention. Read the commit graph as *one maintainer with a lot of automation*, because that is what it is. An external contributor's PR is reviewed by the same person, on the same terms.

## Reporting issues

Please use [GitHub Issues](https://github.com/Kromatic-Innovation/athenaeum/issues) to report bugs or request features.

## License

By contributing, you agree that your contributions will be licensed under the Apache 2.0 License.
