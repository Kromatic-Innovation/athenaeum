#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Lane preflight: the checks a lane runs before it hands back (athenaeum#3602).

``python scripts/lane_preflight.py`` prints a receipt, one line per check, and exits
non-zero when any check fails. Each check is a defect storage-wave reviewers kept finding
by hand, so a lane fails here, on its own machine, instead of at review:

========== ==========================================================================
ruff       ``ruff check`` as CI runs it, with E501 at 100 columns, plus changed scripts
mypy       bare ``mypy``, as the CI ``types`` job runs it
lint       ``public-safe-lint.sh`` on a clean ``git archive HEAD`` export (no bare ``#N``)
cycles     the import-graph test: no import cycle outside the pinned baseline
refusals   no ``except OSError`` in a finished module swallows a storage refusal, and the
           shrink-only allowlists did not grow
seam       no new monkeypatch of ``pathlib.Path``/``shutil``/``builtins.open`` in tests
frozen     ``tests/storage_wave/frozen_signatures.txt`` is unchanged
scope      ``scripts/storage_wave_check.py <lane>`` when the branch belongs to a lane
llm        ``scripts/check_llm_surface_receipt.py`` (pass ``--pr-body-file`` for a receipt)
pushed     ``origin/<branch>`` exists, equals local ``HEAD``, and the tree is clean
merged     the tests of every touched module, on a scratch ``git merge origin/develop``
========== ==========================================================================

The merged-tree run uses a temporary worktree; the checkout it was started in is never
changed. ``--only a,b`` runs those checks, ``--skip a,b`` leaves them out; a skipped check
is printed as SKIP, never as a pass.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent
OWN_REPO = HERE.parent
FROZEN_FILE = "tests/storage_wave/frozen_signatures.txt"
FROZEN_MESSAGE = (
    f"{FROZEN_FILE} changed: do not regenerate it, it is frozen until athenaeum#3225. Keep the "
    "signature (put new arguments on a private helper) and remove the new cross-lane import."
)
TRACKER = "Kromatic-Innovation/athenaeum"
PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"


@dataclass(frozen=True)
class Result:
    name: str
    status: str
    detail: str = ""


@dataclass(frozen=True)
class Context:
    repo: Path
    base: str
    branch: str
    lane: str | None
    pr_body_file: Path | None


def _run(
    cmd: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: int = 3000
) -> tuple[int, str]:
    merged = {**os.environ, **(env or {})}
    try:
        done = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, env=merged, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, f"{cmd[0]}: {exc}"
    return done.returncode, (done.stdout + done.stderr).strip()


def _git(ctx: Context | Path, *args: str) -> tuple[int, str]:
    repo = ctx.repo if isinstance(ctx, Context) else ctx
    return _run(["git", *args], repo)


def _tail(text: str, lines: int = 12) -> str:
    return "\n".join(text.splitlines()[-lines:])


def _load(name: str, path: Path) -> ModuleType:
    """Import *path* as module *name* with this repo importable (``tests.storage_wave...``)."""
    if str(OWN_REPO) not in sys.path:
        sys.path.insert(0, str(OWN_REPO))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def changed_files(ctx: Context) -> list[str]:
    """Paths that differ from the merge base with ``base``, plus untracked files."""
    code, base = _git(ctx, "merge-base", ctx.base, "HEAD")
    if code != 0:
        return []
    _, diff = _git(ctx, "diff", "--name-only", "--no-renames", base)
    _, untracked = _git(ctx, "ls-files", "-o", "--exclude-standard")
    return sorted({*diff.splitlines(), *untracked.splitlines()} - {""})


def _has_pyproject(ctx: Context) -> bool:
    return (ctx.repo / "pyproject.toml").is_file()


# -- the checks ----------------------------------------------------------------------------


def check_ruff(ctx: Context) -> Result:
    targets = [d for d in ("src", "tests") if (ctx.repo / d).is_dir()]
    extra = [
        f for f in changed_files(ctx) if f.endswith(".py") and not f.startswith(("src/", "tests/"))
    ]
    targets += [f for f in extra if (ctx.repo / f).is_file()]
    if not targets:
        return Result("ruff", SKIP, "no python files")
    cmd = [sys.executable, "-m", "ruff", "check", "--line-length", "100", "--extend-select", "E501"]
    code, out = _run([*cmd, *targets], ctx.repo)
    return Result("ruff", PASS if code == 0 else FAIL, "" if code == 0 else _tail(out, 30))


def check_mypy(ctx: Context) -> Result:
    if not _has_pyproject(ctx):
        return Result("mypy", SKIP, "no pyproject.toml")
    code, out = _run([sys.executable, "-m", "mypy"], ctx.repo)
    return Result("mypy", PASS if code == 0 else FAIL, "" if code == 0 else _tail(out, 30))


def check_lint(ctx: Context) -> Result:
    script = ctx.repo / "public-safe-lint.sh"
    if not script.is_file():
        script = OWN_REPO / "public-safe-lint.sh"
    with tempfile.TemporaryDirectory(prefix="preflight-lint-") as tmp:
        archive = subprocess.run(
            ["git", "archive", "HEAD"], cwd=ctx.repo, capture_output=True, check=False
        )
        if archive.returncode != 0:
            return Result("lint", FAIL, "git archive HEAD failed: " + archive.stderr.decode()[:300])
        subprocess.run(["tar", "-x", "-C", tmp], input=archive.stdout, check=True)
        code, out = _run(["bash", str(script), tmp], ctx.repo)
    return Result("lint", PASS if code == 0 else FAIL, "" if code == 0 else _tail(out, 30))


def check_cycles(ctx: Context) -> Result:
    test = ctx.repo / "tests" / "test_import_graph_acyclic.py"
    if not test.is_file():
        return Result("cycles", FAIL, "tests/test_import_graph_acyclic.py is missing")
    code, out = _run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-k",
            "test_no_import_scc_outside_allowed_baseline",
            str(test),
        ],
        ctx.repo,
    )
    return Result("cycles", PASS if code == 0 else FAIL, "" if code == 0 else _tail(out, 20))


def _module_paths(repo: Path) -> dict[str, Path]:
    src = repo / "src" / "athenaeum"
    paths: dict[str, Path] = {}
    for path in sorted(src.rglob("*.py")) if src.is_dir() else []:
        rel = path.relative_to(src)
        if rel.parts[0] == "storage":
            continue
        if rel.name == "__init__.py" and len(rel.parts) > 1:
            name = ".".join(rel.parts[:-1])
        else:
            name = ".".join([*rel.parts[:-1], rel.stem])
        paths[name] = path
    return paths


def _allowlist_growth(ctx: Context, relpath: str) -> list[str]:
    """Lines of an allowlist file that were added since the merge base.

    A file that does not exist at the merge base is being created by this branch, so its
    first contents are the baseline, not growth.
    """
    code, base = _git(ctx, "merge-base", ctx.base, "HEAD")
    path = ctx.repo / relpath
    if code != 0 or not path.is_file() or _git(ctx, "cat-file", "-e", f"{base}:{relpath}")[0] != 0:
        return []

    def lines(text: str) -> set[str]:
        stripped = (line.strip() for line in text.splitlines())
        return {line for line in stripped if line and not line.startswith("#")}

    old = _git(ctx, "show", f"{base}:{relpath}")[1]
    return sorted(lines(path.read_text(encoding="utf-8")) - lines(old))


def check_refusals(ctx: Context) -> Result:
    inv = _load("_preflight_invariants", OWN_REPO / "tests" / "storage_wave" / "invariants.py")
    wave = ctx.repo / "tests" / "storage_wave"
    done = inv.done_modules(wave / "done") if (wave / "done").is_dir() else []
    allow = inv.read_allowlist(wave / "oserror_swallow_allowlist.txt")
    problems = [
        f"swallows a storage refusal (re-raise AccessDenied/LocalRefusal/BackendKeyError): {k}"
        for k in sorted(inv.swallow_keys(_module_paths(ctx.repo), done) - allow)
    ]
    for relpath in (
        "tests/storage_wave/oserror_swallow_allowlist.txt",
        "tests/storage_wave/seam_monkeypatch_allowlist.txt",
    ):
        problems += [
            f"{relpath} grew (it only shrinks): {line}" for line in _allowlist_growth(ctx, relpath)
        ]
    return Result("refusals", FAIL if problems else PASS, "\n".join(problems))


def check_seam(ctx: Context) -> Result:
    tests = ctx.repo / "tests"
    allow_file = tests / "storage_wave" / "seam_monkeypatch_allowlist.txt"
    if not allow_file.is_file():
        return Result("seam", SKIP, "no seam_monkeypatch_allowlist.txt")
    seam = _load("_preflight_seam", OWN_REPO / "tests" / "storage_wave" / "seam.py")
    new = sorted(seam.offenders(tests) - seam.read_allowlist(allow_file))
    detail = "\n".join(
        f"new monkeypatch of Path/shutil/open (use facade_io_counts): {n}" for n in new
    )
    return Result("seam", FAIL if new else PASS, detail)


def check_frozen(ctx: Context) -> Result:
    if FROZEN_FILE in changed_files(ctx):
        return Result("frozen", FAIL, FROZEN_MESSAGE)
    return Result("frozen", PASS)


def check_scope(ctx: Context) -> Result:
    script = ctx.repo / "scripts" / "storage_wave_check.py"
    if not script.is_file():
        return Result("scope", SKIP, "no scripts/storage_wave_check.py")
    lane = ctx.lane
    if lane is None:
        code, out = _run([sys.executable, str(script), "--resolve-lane", ctx.branch], ctx.repo)
        if code != 0:
            return Result("scope", FAIL, f"cannot resolve the lane of {ctx.branch!r}: {_tail(out)}")
        lane = out.splitlines()[-1].strip() if out.strip() else ""
    if not lane:
        return Result("scope", SKIP, f"{ctx.branch} is not a storage-wave branch")
    code, out = _run([sys.executable, str(script), lane], ctx.repo)
    return Result("scope", PASS if code == 0 else FAIL, "" if code == 0 else _tail(out, 20))


def check_llm(ctx: Context) -> Result:
    script = ctx.repo / "scripts" / "check_llm_surface_receipt.py"
    if not script.is_file():
        return Result("llm", SKIP, "no scripts/check_llm_surface_receipt.py")
    code, base = _git(ctx, "rev-parse", ctx.base)
    if code != 0:
        return Result("llm", FAIL, f"cannot resolve {ctx.base}: {base}")
    _, head = _git(ctx, "rev-parse", "HEAD")
    with tempfile.TemporaryDirectory(prefix="preflight-body-") as tmp:
        body = ctx.pr_body_file or Path(tmp) / "pr-body.md"
        if ctx.pr_body_file is None:
            body.write_text("", encoding="utf-8")
        code, out = _run(
            [
                sys.executable,
                str(script),
                "--base-sha",
                base,
                "--head-sha",
                head,
                "--pr-body-file",
                str(body),
                "--repo",
                TRACKER,
            ],
            ctx.repo,
        )
    hint = "" if code == 0 or ctx.pr_body_file else "\n(pass --pr-body-file to supply the receipt)"
    return Result("llm", PASS if code == 0 else FAIL, "" if code == 0 else _tail(out, 20) + hint)


def check_pushed(ctx: Context) -> Result:
    code, head = _git(ctx, "rev-parse", "HEAD")
    if code != 0:
        return Result("pushed", FAIL, "no commits")
    problems = []
    code, dirty = _git(ctx, "status", "--porcelain")
    if dirty:
        problems.append("uncommitted changes:\n" + _tail(dirty, 8))
    # The full ref name: a bare branch name matches every ref that ends with it.
    code, remote = _git(ctx, "ls-remote", "origin", f"refs/heads/{ctx.branch}")
    if code != 0:
        # No reachable origin: fall back to the tracking ref a last fetch left behind.
        code, tracked = _git(
            ctx, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{ctx.branch}"
        )
        remote_sha = tracked if code == 0 else ""
    else:
        wanted = f"refs/heads/{ctx.branch}"
        exact = [line.split()[0] for line in remote.splitlines() if line.split()[1:] == [wanted]]
        remote_sha = exact[0] if exact else ""
    if not remote_sha:
        problems.append(f"origin/{ctx.branch} does not exist: push the branch")
    elif remote_sha != head:
        problems.append(f"origin/{ctx.branch} is {remote_sha[:10]} but HEAD is {head[:10]}: push")
    return Result("pushed", FAIL if problems else PASS, "\n".join(problems))


def _touched_tests(repo: Path, files: list[str]) -> list[str]:
    """Test files changed, plus ``test_<module>*.py`` for each changed source module."""
    found: set[str] = {
        f for f in files if f.startswith("tests/") and Path(f).name.startswith("test_")
    }
    stems = {
        Path(f).stem.lstrip("_") if Path(f).name != "__init__.py" else Path(f).parent.name
        for f in files
        if f.startswith("src/athenaeum/") and f.endswith(".py")
    }
    for test in sorted((repo / "tests").rglob("test_*.py")) if (repo / "tests").is_dir() else []:
        name = test.stem.removeprefix("test_")
        if any(name == s or name.startswith(s + "_") for s in stems):
            found.add(test.relative_to(repo).as_posix())
    return sorted(f for f in found if (repo / f).is_file())


def check_merged(ctx: Context) -> Result:
    """Run the touched-module tests on a scratch ``git merge origin/develop`` tree."""
    files = changed_files(ctx)
    scratch = Path(tempfile.mkdtemp(prefix="preflight-merged-"))
    tree = scratch / "tree"
    try:
        code, out = _git(ctx, "worktree", "add", "--detach", str(tree), "HEAD")
        if code != 0:
            return Result("merged", FAIL, "cannot create the scratch worktree: " + _tail(out))
        env = {
            "GIT_CONFIG_GLOBAL": str(scratch / "gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        (scratch / "gitconfig").write_text(
            "[user]\n\tname = preflight\n\temail = p@example.invalid\n"
        )
        code, out = _run(
            ["git", "-c", "core.hooksPath=/dev/null", "merge", "--no-edit", ctx.base], tree, env
        )
        if code != 0:
            return Result("merged", FAIL, f"does not merge cleanly with {ctx.base}:\n{_tail(out)}")
        tests = _touched_tests(tree, files)
        if not tests:
            return Result("merged", SKIP, "no touched-module tests")
        code, out = _run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *tests],
            tree,
            {**env, "PYTHONPATH": os.pathsep.join([str(tree / "src"), str(tree)])},
        )
        detail = f"{len(tests)} test files" if code == 0 else _tail(out, 30)
        return Result("merged", PASS if code == 0 else FAIL, detail)
    finally:
        _git(ctx, "worktree", "remove", "--force", str(tree))
        _git(ctx, "worktree", "prune")
        subprocess.run(["rm", "-rf", str(scratch)], check=False)


CHECKS: dict[str, Callable[[Context], Result]] = {
    "ruff": check_ruff,
    "mypy": check_mypy,
    "lint": check_lint,
    "cycles": check_cycles,
    "refusals": check_refusals,
    "seam": check_seam,
    "frozen": check_frozen,
    "scope": check_scope,
    "llm": check_llm,
    "pushed": check_pushed,
    "merged": check_merged,
}


def run_checks(ctx: Context, names: list[str]) -> list[Result]:
    return [CHECKS[name](ctx) for name in names]


def render(results: list[Result]) -> str:
    lines = ["lane preflight receipt", "----------------------"]
    for r in results:
        lines.append(f"{r.status:<4} {r.name}")
        lines.extend(f"       {line}" for line in r.detail.splitlines())
    failed = [r.name for r in results if r.status == FAIL]
    lines.append("----------------------")
    lines.append("FAILED: " + ", ".join(failed) if failed else "all checks passed")
    return "\n".join(lines)


def _names(value: str | None) -> list[str]:
    names = [n.strip() for n in (value or "").split(",") if n.strip()]
    unknown = [n for n in names if n not in CHECKS]
    if unknown:
        raise SystemExit(f"unknown check(s): {', '.join(unknown)}; known: {', '.join(CHECKS)}")
    return names


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="checkout to check")
    parser.add_argument("--base", default="origin/develop", help="ref the branch merges into")
    parser.add_argument("--branch", help="branch name (default: the checked-out branch)")
    parser.add_argument("--lane", help="storage-wave lane (default: resolved from the branch)")
    parser.add_argument("--pr-body-file", type=Path, help="PR body, for the eval receipt check")
    parser.add_argument("--only", help="comma-separated checks to run")
    parser.add_argument("--skip", help="comma-separated checks to leave out")
    args = parser.parse_args(argv)

    repo = args.repo.resolve()
    branch = args.branch or _git(repo, "rev-parse", "--abbrev-ref", "HEAD")[1]
    ctx = Context(repo, args.base, branch, args.lane, args.pr_body_file)
    names = _names(args.only) or list(CHECKS)
    skipped = _names(args.skip)
    results = [
        Result(n, SKIP, "left out by --skip") if n in skipped else CHECKS[n](ctx) for n in names
    ]
    print(render(results))
    return 1 if any(r.status == FAIL for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
