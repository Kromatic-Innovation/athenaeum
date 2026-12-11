# Athenaeum — Agent Policy

## GitHub

- **Owner:** Kromatic-Innovation
- **Repo:** athenaeum
- **Package:** [athenaeum](https://pypi.org/project/athenaeum/) on PyPI
- **License:** Apache 2.0

## Project overview

Athenaeum is an entity-centric long-term memory system for AI agents.
Published to PyPI; tagged releases ship to real users.

## Deployment boundary — this repo ships mechanism, not policy

Athenaeum is the engine. A *running deployment* — its configuration, its
corpus, and the state of that corpus — lives outside this repository, at a
location the operator configures. Nothing tracked here should name, assume, or
depend on any particular deployment.

Two consequences for anything you write in this repo:

- **No operator specifics in tracked files.** No real names, addresses, or
  identifiers drawn from a live corpus; no absolute or home-relative paths to
  one. Documentation examples use invented people and organizations.
- **Corpus-state work is not tracked here.** An issue of the form "repair these
  N pages", "relocate these records", "provision this credential", or "arm this
  ceiling on the live deployment" describes one operator's data, not a defect in
  the engine. It belongs in that deployment's own tracker.

The dividing line is **what the work is about**, not **who can run it**. An
issue only the operator can execute — because it needs a host, a credential, or
a human decision — still belongs *here* when what it produces is evidence about
the engine: a parity report, a benchmark, a comparison that informs the design.
Label those `~operator` and leave them in place.

**When those two pull in different directions, ask what closes the issue.**
If closing it means writing a finding into the project's record — a number, a
verdict, a recommendation that changes what the engine should do — it belongs
here, however much deployment state it had to touch along the way. If closing
it means leaving a deployment in a different state, it does not. An issue that
would be closed by *both* is two issues: keep the finding here, and file the
state change against the deployment.

When work does move, **close the issue here with a reason, never with a link to
where it went.** This repo is public and a deployment's tracker may not be — a
reference no reader can resolve is worse than no reference at all. "Out of
scope: operator corpus state, tracked privately" is the whole comment.

## Strategy tier

**T1.** The relationship substrate the outreach machinery reads.

Band rationale: `code-workspace-config/docs/strategy/portfolio.md`. Canonical
strategy: `code-workspace-config/docs/strategy/README.md`. Strategy is stated in
prose there and nowhere else — do not restate or paraphrase it here.

## Branch policy

- Default branch: `develop`
- Tags cut from `main` after `develop → main` fast-forward
- PyPI publish workflow fires on tag push to `main`
  (`PYPI_RELEASE_ON_MAIN_TAG=true`)

## Release process

Athenaeum is on PyPI; release quality matters in a way that internal-only
repos don't impose. The README, install path, error UX, and public API
are seen by strangers who have no internal context.

**Which releases get Zenodotus.** A MINOR or MAJOR release (`0.x` → `0.x+1.0`,
or a major bump) runs the Zenodotus gate below. A PATCH release does not: it
needs only an accurate CHANGELOG section for that version, and the tag is
pushed on that (see "Who pushes the tag" below). Whether a release is MINOR or PATCH is decided by the rule in
[CONTRIBUTING.md](CONTRIBUTING.md#what-makes-a-release-minor).

Before any MINOR or MAJOR release tag (`vX.Y.0`):

1. Confirm `develop` is at the intended release-candidate tip.
2. Run the workspace `/zenodotus` skill against this repo:
   ```
   /zenodotus --repo . --ref develop --version <X.Y.Z> --prior-tag <vA.B.C>
   ```
3. Zenodotus spawns a 4-persona no-context reviewer panel
   (drive-by installer, production evaluator, maintainer's maintainer,
   drive-by contributor) — each reading only the public surface
   (README, CHANGELOG, LICENSE, CONTRIBUTING, public API, tests, release
   diff) and **nothing else**. The verdict lands in
   `.zenodotus/<version>/verdict.md`.
4. Verdict gates the tag. The gate passes on **Pass**, or on
   **Conditional** with an empty blocking set:
   - **Gate passed** → promote `develop → main` (fast-forward), then push
     the tag as described in step 5. PyPI publish fires automatically on
     the tag push.
   - **Conditional with blockers** / **Fail** → fix the must-fix items on
     `develop`, re-run `/zenodotus`, retry.
5. **Who pushes the tag.** Once the gate has passed (or, for a PATCH, once
   the CHANGELOG section is accurate), hestia or the orchestrator pushes the
   tag; the operator does not have to tag by hand. Before pushing, it
   verifies that:
   - the release tip is on `main`;
   - the version in `pyproject.toml` at that commit matches `X.Y.Z`;
   - the tag `vX.Y.Z` does not already exist, locally or on the remote.

   It then creates an annotated `git tag vX.Y.Z` on that commit with the
   drafted `.zenodotus/<version>/tag-message.md` as the tag body (for a
   PATCH, the CHANGELOG section), and pushes it. Zenodotus itself still
   does not run `git tag`.

The `.zenodotus/` directory is gitignored — verdict artifacts are local
record, not durable repo state.

Internal Quine review and CI remain in place for every release; Zenodotus is
**additive** for MINOR and MAJOR releases, not a substitute. Internal reviewers cannot unsee design intent; Zenodotus
reviewers cannot read it.

## Testing

- Unit + integration tests under `tests/`
- Run: `pytest`
- Coverage: `pytest --cov=athenaeum`

## Checking the merge queue

Never hand-parse `wiki/_pending_merges.md` with grep/awk — it's a hand-rolled
markdown sidecar with nested code fences and multi-line fields, and doing
this by hand has already cost a full investigation arc (four failed attempts
on one question `athenaeum decisions revalidate` answers in one call).
`parse_pending_merges()` (`src/athenaeum/pending_merges.py`) is the only
sanctioned reader; `athenaeum decisions
{list,next,count,revalidate,recompare,scrub-pii,propose-fold,provenance}`
(source: `src/athenaeum/_cmd_merges.py`, registered under `decisions` by
`src/athenaeum/_cmd_decisions.py`) is the sanctioned CLI surface built on it.
`decisions` is the only CLI surface for the queue.
Full flag reference: [`docs/reference/cli.md` § athenaeum decisions](docs/reference/cli.md#athenaeum-decisions).

**"Is the merge queue healthy?" → run `athenaeum decisions revalidate` first.**
It re-validates every unresolved proposal against the *current* suppression
gate, reports per-proposal `n_sources` and the suppression reason, and is
**dry-run by default** — `--apply` archives stale proposals to
`wiki/_pending_merges_archive.md` (moved, never deleted).

The MCP `list_pending_decisions` view carries **derived fields that do not
exist in the file** — `sources_omitted` (computed in `decisions.py`) is the
known example. Don't assume a field seen in that view is present in the raw
markdown or in `athenaeum decisions` JSON output.

## Bundled skills

- `skills/adapter-authoring/SKILL.md` — **adapter-authoring**: how to build a
  custom source → raw-intake adapter against the contract in
  `docs/extending/adapter-contract.md`. Ships inside the published package (under
  `skills/`) so any consumer — human or agent — can invoke it. Point a session
  at it whenever someone wants to feed a new external source into a knowledge
  base.
- `skills/resolve-decisions/SKILL.md` — **resolve-decisions**: walks the user
  through the decision queue's actionable items in Claude Code's question UI
  (up to 4 per round, recommended option first) and records each answer with
  its shown fingerprint and channel `{host: claude-code, surface: question-ui}`.
  Replaces the removed `resolve-questions` skill; ships in the package like
  `adapter-authoring`.

## Conventions

- Python 3.13+ (`requires-python = ">=3.13"`; CI tests 3.13 only, see
  CONTRIBUTING.md "Supported Python version")
- Apache 2.0 license; inbound contributions are covered by Apache-2.0 §5 (no
  DCO sign-off or CLA required)
- Public API exposed via `athenaeum/__init__.py`; anything not in `__all__`
  is internal and subject to change without a major-version bump
- **Tracker citations are written `athenaeum#NNN`, never bare `#NNN`** (a
  cross-repo ref uses that repo's qualifier, e.g. `hestia#123`). This repo is
  periodically re-exported to a public tree, where a bare `#NNN` ties public
  text back to a private tracker with no context; the required
  `public-safe-lint` check (`.github/workflows/public-safe-lint.yml`, folded
  into `CI Required`) flags a bare `#NNN` as `bare-issue-ref`. Writing the
  qualifier keeps your CHANGELOG line and doc/code comments green on their
  first commit — the check is not a formality, and a lane that writes a bare
  `#NNN` reds it. **After a closing keyword** (`Closes`, `Fixes`, `Resolves`
  and their variants) write `Kromatic-Innovation/athenaeum#NNN` instead:
  GitHub does not close an issue on `athenaeum#NNN`, so a PR body that says
  `Closes athenaeum#NNN` merges and leaves the issue open.
