"""Offline tests for scripts/deploy-guard.sh (athenaeum#510).

Exercises the guard's decision + sync logic hermetically: a throwaway local git
repo stands in for the deploy checkout, and the script's documented test hooks
(ATHENAEUM_GUARD_FETCH=0, ATHENAEUM_GUARD_REF_SHA, ATHENAEUM_GUARD_FF_CMD,
ATHENAEUM_GUARD_INSTALL_CMD, ATHENAEUM_GUARD_STAMP_CMD, ...) keep every case
fully offline — no network, no `hestia redeploy`, no real deploy dir, no venv
build. Mirrors the determinism approach of athenaeum's own
tests/test_write_build_sha.py.

CI runs bash on ubuntu-latest; these tests skip cleanly if bash/git is absent.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.environ_support import child_environ

GUARD = Path(__file__).resolve().parent.parent / "scripts" / "deploy-guard.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None,
    reason="deploy-guard.sh needs bash + git",
)

ZERO_SHA = "0" * 40


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "deploy"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("v1\n")
    # Mirror the real athenaeum deploy checkout: `dist/` and `.venv/` are
    # gitignored, so the `dist/.build-sha` stamp and a test-constructed fake
    # `.venv/` never show as untracked changes (either would make the guard's
    # dirty-refuse trip on itself).
    (repo / ".gitignore").write_text("dist/\n.venv/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c1")
    return repo


def _head(repo: Path) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _status_porcelain(repo: Path) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _stamp(repo: Path, sha: str) -> None:
    """Write the built marker deploy-sync.sh / the guard use: a bare SHA line."""
    (repo / "dist").mkdir(parents=True, exist_ok=True)
    (repo / "dist" / ".build-sha").write_text(sha + "\n")


def _run(args: list[str], env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = child_environ(os.environ)
    env.pop("ATHENAEUM_DEPLOY_DIR", None)
    env.pop("LOCAL_DEPLOYS_DIR", None)
    # A caller shell that exports ATHENAEUM_GUARD_PYTHON (a real operator
    # override) must not leak into tests that never asked for one -- scrub it
    # here so each test's own env_extra is the only source (athenaeum#2256).
    env.pop("ATHENAEUM_GUARD_PYTHON", None)
    env["ATHENAEUM_GUARD_FETCH"] = "0"  # never hit the network
    # The fixtures' fake venvs have no real console scripts; the install check
    # (athenaeum#3871) has its own tests, so default it off here. A test that
    # wants the real check sets ATHENAEUM_GUARD_VERIFY_CMD="" (empty = default).
    env["ATHENAEUM_GUARD_VERIFY_CMD"] = "true"
    env.update(env_extra)
    return subprocess.run(
        ["bash", str(GUARD), *args], capture_output=True, text=True, env=child_environ(env)
    )


def test_script_present_and_executable() -> None:
    # AC1: repo ships scripts/deploy-guard.sh, committed executable.
    assert GUARD.exists()
    assert os.access(GUARD, os.X_OK)


def test_lib_local_deploys_present() -> None:
    # AC2: scripts/lib/local-deploys.sh ships alongside the guard.
    lib = GUARD.parent / "lib" / "local-deploys.sh"
    assert lib.exists()
    assert "local_deploy_dir()" in lib.read_text()


def test_pre_activation_when_deploy_dir_absent(tmp_path: Path) -> None:
    absent = tmp_path / "nope"
    r = _run(["--check"], {"ATHENAEUM_DEPLOY_DIR": str(absent)})
    assert r.returncode == 0
    assert "pre-activation" in r.stdout

    r2 = _run([], {"ATHENAEUM_DEPLOY_DIR": str(absent)})
    assert r2.returncode == 0
    assert "pre-activation" in r2.stderr


def test_in_sync_exits_zero_and_changes_nothing(tmp_path: Path) -> None:
    # AC3: --check reports in-sync; the mutating mode is idempotent on a
    # synced+stamped checkout (stamp == deploy-ref sha).
    repo = _make_repo(tmp_path)
    head = _head(repo)
    _stamp(repo, head)
    env = {"ATHENAEUM_DEPLOY_DIR": str(repo), "ATHENAEUM_GUARD_REF_SHA": head}

    r = _run(["--check"], env)
    assert r.returncode == 0
    assert "in-sync" in r.stdout

    # Run the mutating mode twice; both must be no-ops on an in-sync checkout.
    for _ in range(2):
        r2 = _run([], env)
        assert r2.returncode == 0
        assert "in-sync" in r2.stderr
    assert _head(repo) == head
    assert _status_porcelain(repo) == ""


def test_check_reports_drift_when_unstamped(tmp_path: Path) -> None:
    # AC3: an unstamped (or stale-stamped) checkout is drift, not an error.
    repo = _make_repo(tmp_path)
    env = {"ATHENAEUM_DEPLOY_DIR": str(repo), "ATHENAEUM_GUARD_REF_SHA": _head(repo)}
    r = _run(["--check"], env)
    assert r.returncode == 10
    assert "drift" in r.stdout


def test_check_reports_drift_on_stale_stamp(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _stamp(repo, ZERO_SHA)  # a stale stamp from a previous deploy
    env = {"ATHENAEUM_DEPLOY_DIR": str(repo), "ATHENAEUM_GUARD_REF_SHA": _head(repo)}
    r = _run(["--check"], env)
    assert r.returncode == 10
    assert "drift" in r.stdout


def test_check_error_when_ref_unresolvable(tmp_path: Path) -> None:
    # No injected ref sha + fetch disabled + no origin remote -> error (exit 20),
    # never a silent "in-sync".
    repo = _make_repo(tmp_path)
    r = _run(["--check"], {"ATHENAEUM_DEPLOY_DIR": str(repo)})
    assert r.returncode == 20
    assert "error" in r.stdout


def _new_commit(repo: Path, content: str) -> str:
    """Add a commit on top of HEAD and return its sha (for drift/rewind cases)."""
    (repo / "f.txt").write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c2")
    return _head(repo)


def test_forward_drift_reconciles_to_newer_ref(tmp_path: Path) -> None:
    # Common case: the deploy checkout is BEHIND the ref (a normal forward
    # deploy). The guard reconciles HEAD up to origin/<ref>, refreshes the venv,
    # stamps, and reports the OBSERVED head. All side-effect steps are stubbed to
    # stay offline; the reconcile does a real (in-repo) reset so HEAD truly moves.
    repo = _make_repo(tmp_path)
    c1 = _head(repo)
    c2 = _new_commit(repo, "v2\n")
    _git(repo, "reset", "--hard", c1)  # move the checkout BEHIND the ref
    assert _head(repo) == c1
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": c2,
        "ATHENAEUM_GUARD_RECONCILE_CMD": f'git -C "{repo}" reset --hard {c2}',
        "ATHENAEUM_GUARD_INSTALL_CMD": "true",
        "ATHENAEUM_GUARD_STAMP_CMD": "true",
    }
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "drift" in r.stderr
    assert "synced" in r.stderr
    assert "refreshed .venv" in r.stderr
    assert c2 in r.stderr  # reports the OBSERVED head, not a stale target
    assert _head(repo) == c2


def test_rewind_reconciles_backward_and_reports_observed_head(tmp_path: Path) -> None:
    # athenaeum#614 happy path: origin/<ref> was REWOUND to an ancestor, so HEAD
    # is AHEAD of the ref -- a case `merge --ff-only` cannot express. `reset
    # --hard` moves HEAD BACKWARD to the ref; the guard reports the observed
    # (moved) HEAD.
    repo = _make_repo(tmp_path)
    c1 = _head(repo)
    c2 = _new_commit(repo, "v2\n")  # HEAD now at c2 (descendant of c1)
    assert _head(repo) == c2
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": c1,  # ref is the ANCESTOR (a rewind/rollback)
        "ATHENAEUM_GUARD_RECONCILE_CMD": f'git -C "{repo}" reset --hard {c1}',
        "ATHENAEUM_GUARD_INSTALL_CMD": "true",
        "ATHENAEUM_GUARD_STAMP_CMD": "true",
    }
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "synced" in r.stderr
    assert c1 in r.stderr  # observed HEAD == the (older) ref
    assert _head(repo) == c1  # HEAD actually moved BACKWARD


def test_rewind_noop_reconcile_fails_loud_not_false_sync(tmp_path: Path) -> None:
    # THE regression for athenaeum#614. origin/<ref> was rewound to an ancestor
    # and the reconcile is a NO-OP -- exactly what `merge --ff-only` was against
    # an ancestor: exit 0, HEAD unchanged. The post-condition must detect that
    # HEAD never reached the ref and abort LOUDLY, naming both SHAs -- never a
    # silent false "synced" while the deploy serves stale code.
    repo = _make_repo(tmp_path)
    c1 = _head(repo)
    c2 = _new_commit(repo, "v2\n")  # HEAD at c2; ref (c1) is behind it
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": c1,
        "ATHENAEUM_GUARD_RECONCILE_CMD": "true",  # succeeds but moves nothing
        "ATHENAEUM_GUARD_INSTALL_CMD": "true",
        "ATHENAEUM_GUARD_STAMP_CMD": "true",
    }
    r = _run([], env)
    assert r.returncode != 0
    assert "ABORT" in r.stderr
    assert "post-condition" in r.stderr.lower()
    assert c1 in r.stderr and c2 in r.stderr  # names both expected ref and stuck HEAD
    assert "synced" not in r.stderr  # never a false success
    assert _head(repo) == c2  # HEAD unchanged by the no-op reconcile


def test_ff_cmd_accepted_as_reconcile_alias(tmp_path: Path) -> None:
    # ATHENAEUM_GUARD_FF_CMD is kept as a deprecated alias for the reconcile
    # command so older callers/tests keep working after the rename.
    repo = _make_repo(tmp_path)
    c1 = _head(repo)
    _new_commit(repo, "v2\n")
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": c1,
        "ATHENAEUM_GUARD_FF_CMD": f'git -C "{repo}" reset --hard {c1}',  # deprecated alias
        "ATHENAEUM_GUARD_INSTALL_CMD": "true",
        "ATHENAEUM_GUARD_STAMP_CMD": "true",
    }
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert _head(repo) == c1


def test_head_at_ref_but_unstamped_rebuilds_and_stamps(tmp_path: Path) -> None:
    # HEAD already at the ref but the build marker is stale/absent: the running
    # code is correct, the venv/stamp are not. The guard rebuilds venv + stamp
    # WITHOUT moving git, and the post-condition (HEAD == ref) holds trivially.
    repo = _make_repo(tmp_path)
    head = _head(repo)  # no stamp written => marker absent
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": head,
        "ATHENAEUM_GUARD_INSTALL_CMD": "true",
        "ATHENAEUM_GUARD_STAMP_CMD": "true",
    }
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "refreshed .venv" in r.stderr
    assert _head(repo) == head


def test_abort_loud_on_reconcile_failure(tmp_path: Path) -> None:
    # A reconcile that FAILS (not a no-op) aborts loudly with a recovery hint.
    repo = _make_repo(tmp_path)
    c1 = _head(repo)
    _new_commit(repo, "v2\n")  # HEAD ahead of ref => drift => reconcile runs
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": c1,
        "ATHENAEUM_GUARD_RECONCILE_CMD": "false",  # reconcile fails
    }
    r = _run([], env)
    assert r.returncode != 0
    assert "ABORT" in r.stderr
    assert "reconcile to origin/" in r.stderr
    assert "Recovery:" in r.stderr


def test_abort_loud_on_install_failure(tmp_path: Path) -> None:
    # HEAD at ref, unstamped => reach the venv-refresh step; make it fail.
    repo = _make_repo(tmp_path)
    head = _head(repo)
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": head,
        "ATHENAEUM_GUARD_INSTALL_CMD": "false",
    }
    r = _run([], env)
    assert r.returncode != 0
    assert "ABORT" in r.stderr
    assert "venv refresh failed" in r.stderr


def test_abort_loud_on_stamp_failure(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    head = _head(repo)
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": head,
        "ATHENAEUM_GUARD_INSTALL_CMD": "true",
        "ATHENAEUM_GUARD_STAMP_CMD": "false",
    }
    r = _run([], env)
    assert r.returncode != 0
    assert "ABORT" in r.stderr
    assert "build-sha stamp failed" in r.stderr


def test_dirty_worktree_refused(tmp_path: Path) -> None:
    # A main-pinned deploy worktree must never be hand-edited: a dirty tree is
    # refused loudly on the in-sync path too, and never force-reset.
    repo = _make_repo(tmp_path)
    _stamp(repo, _head(repo))
    (repo / "f.txt").write_text("hand-edited\n")
    env = {"ATHENAEUM_DEPLOY_DIR": str(repo), "ATHENAEUM_GUARD_REF_SHA": _head(repo)}
    r = _run([], env)
    assert r.returncode != 0
    assert "dirty" in r.stderr
    assert "never force-resets" in r.stderr
    # The guard must not have discarded the local edit.
    assert (repo / "f.txt").read_text() == "hand-edited\n"


def test_local_deploy_dir_contract(tmp_path: Path) -> None:
    # AC2: with LOCAL_DEPLOYS_DIR set and no explicit override, the guard must
    # resolve $LOCAL_DEPLOYS_DIR/athenaeum via the sourced lib/local-deploys.sh.
    # Point it at an absent dir; the pre-activation line names the resolved path,
    # proving the contract without a real checkout.
    root = tmp_path / "local-deploys"
    root.mkdir()
    env = child_environ(os.environ)
    env.pop("ATHENAEUM_DEPLOY_DIR", None)
    env["ATHENAEUM_GUARD_FETCH"] = "0"
    env["LOCAL_DEPLOYS_DIR"] = str(root)
    r = subprocess.run(
        ["bash", str(GUARD), "--check"], capture_output=True, text=True, env=child_environ(env)
    )
    assert r.returncode == 0
    assert str(root / "athenaeum") in r.stdout



# Resolved once, up front, against the TEST HOST's real PATH -- not looked up
# again inside a test's deliberately-restricted env. subprocess.run() searches
# for argv[0] using the PATH of the *env it is given* (verified: passing a
# restricted env without this resolved raises FileNotFoundError: 'bash'), so a
# hermetic PATH fixture that owns PATH exactly (athenaeum#1441) would otherwise
# make bash itself unfindable before the guard script ever runs.
_BASH = shutil.which("bash") or "/bin/bash"


def _source_and_eval(func_call: str, env_extra: dict[str, str]) -> str:
    """Source the guard (entrypoint is source-guarded) and echo one helper's output."""
    env = child_environ(os.environ)
    env.pop("ATHENAEUM_DEPLOY_EXTRAS", None)
    # Same caller-leak scrub as _source_and_eval_rc/_run below (athenaeum#2256):
    # a real ATHENAEUM_GUARD_PYTHON in the invoking shell must not silently
    # override the shimmed PATH a test builds for default-resolution cases.
    env.pop("ATHENAEUM_GUARD_PYTHON", None)
    env.update(env_extra)
    r = subprocess.run(
        [_BASH, "-c", f'. "{GUARD}"; {func_call}'],
        capture_output=True,
        text=True,
        env=child_environ(env),
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _source_and_eval_rc(func_call: str, env_extra: dict[str, str]) -> tuple[int, str]:
    """_source_and_eval's variant for helpers that signal failure via exit status."""
    env = child_environ(os.environ)
    env.pop("ATHENAEUM_DEPLOY_EXTRAS", None)
    env.pop("ATHENAEUM_GUARD_PYTHON", None)
    env.update(env_extra)
    r = subprocess.run(
        [_BASH, "-c", f'. "{GUARD}"; {func_call}'],
        capture_output=True,
        text=True,
        env=child_environ(env),
    )
    return r.returncode, r.stdout.strip()


def _shim_dir(tmp_path: Path, versions: dict[str, str]) -> Path:
    """A PATH dir of fake interpreters that report a fixed MAJ.MIN.

    The guard asks an interpreter for its OWN version rather than trusting its
    name, so a two-line shim is enough to stand in for a real 3.11/3.13 — which
    is what keeps the athenaeum#832 regression tests hermetic: no pyenv, no
    homebrew, no real venv build, and identical behavior on any CI runner.
    """
    shims = tmp_path / "shims"
    shims.mkdir(exist_ok=True)
    for name, version in versions.items():
        shim = shims / name
        shim.write_text(f"#!/bin/sh\necho {version}\n")
        shim.chmod(0o755)
    return shims


def _tree_with_floor(tmp_path: Path, spec: str) -> Path:
    """A throwaway package tree declaring `requires-python = <spec>`."""
    tree = tmp_path / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    (tree / "pyproject.toml").write_text(
        f'[project]\nname = "athenaeum"\nrequires-python = "{spec}"\n'
    )
    return tree


# The external (non-bash-builtin) commands deploy-guard.sh actually invokes
# by bare name on the path a resolver test walks: `dirname` to source
# lib/local-deploys.sh (unconditional at source time, scripts/deploy-guard.sh
# line ~116), and `sed`/`tr`/`head` inside _dg_requires_python. Verified
# empirically (athenaeum#1441): with PATH restricted to a shim dir alone,
# sourcing prints "dirname: command not found" and _dg_requires_python's
# floor parse silently fails, which routes _dg_resolve_python into its
# no-declared-floor fallback -- the WRONG branch for a resolver test, and one
# that happens to still return a plausible-looking path, so it doesn't fail
# loudly. Nothing else in the resolver's call graph shells out: `command -v`,
# `printf`, `[`, arithmetic, and `read` are all bash builtins.
_HERMETIC_BINS = ("dirname", "sed", "tr", "head")


def _hermetic_bin_dir(tmp_path: Path) -> Path:
    """A fixture-owned dir of symlinks to just the coreutils the guard needs.

    Built once per test's tmp_path and cached there. These binaries carry no
    interpreter of their own, so admitting them to PATH cannot let a host
    python outrank the shim -- unlike admitting a whole system directory
    (e.g. /usr/bin) wholesale, which would re-admit a real python3.
    """
    bindir = tmp_path / "bin"
    if bindir.exists():
        return bindir
    bindir.mkdir(exist_ok=True)
    for name in _HERMETIC_BINS:
        real = shutil.which(name)
        assert real, f"test host is missing {name!r}, needed to build a hermetic PATH"
        (bindir / name).symlink_to(real)
    return bindir


def _shimmed_path(shims: Path) -> str:
    """PATH that is EXACTLY the shim dir plus the coreutils the guard needs --
    never the inherited host PATH (athenaeum#1441). Prepending the shim dir to
    the inherited PATH left a real host interpreter (e.g. Homebrew's
    /opt/homebrew/opt/python@3.13/bin/python3.13) reachable and able to
    outrank the shim on a developer machine, even though CI's clean container
    never has a competing interpreter to expose it. Owning PATH like this is
    what makes the resolver hermetic BY CONSTRUCTION regardless of what else
    is installed on the host running the suite.
    """
    bindir = _hermetic_bin_dir(shims.parent)
    return f"{shims}:{bindir}"


def _assert_resolved_under_tmp(path_str: str, tmp_path: Path) -> None:
    """AC4 (athenaeum#1441): the resolver must never hand back a host
    interpreter. Assert the returned path is under THIS test's own tmp_path so
    a future PATH leak fails as an explicit wrong-prefix error instead of an
    opaque string-equality mismatch.
    """
    resolved = Path(path_str).resolve()
    root = tmp_path.resolve()
    assert resolved.is_relative_to(root), (
        f"resolved interpreter {path_str!r} is not under this test's own tmp "
        f"dir {tmp_path} -- PATH leaked a host interpreter"
    )


def _cmd_interpreter(cmd: str) -> str:
    """Pull the interpreter path out of a `"<path>" -m venv ...` install cmd."""
    assert cmd.startswith('"'), cmd
    return cmd[1 : cmd.index('"', 1)]


def test_default_install_cmd_uses_athenaeum_extras(tmp_path: Path) -> None:
    # The Python build step is adapted to athenaeum's real deploy (deploy-sync.sh):
    # editable install WITH the mcp+vector+witness extras (athenaeum#3748), not a
    # bare uv sync / pip install.
    # Since athenaeum#832 the interpreter is a RESOLVED absolute path rather than
    # bare `python3`; the shim pins it so the assertion stays machine-independent.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    shims = _shim_dir(tmp_path, {"python3": "3.13"})
    out = _source_and_eval(f"_dg_default_install_cmd {tree}", {"PATH": _shimmed_path(shims)})
    assert out == (
        f'"{shims}/python3" -m venv .venv && '
        '.venv/bin/python -m pip install -q -e ".[mcp,vector,witness]"'
    )
    _assert_resolved_under_tmp(_cmd_interpreter(out), tmp_path)


def test_deploy_extras_override_flows_into_install(tmp_path: Path) -> None:
    tree = _tree_with_floor(tmp_path, ">=3.13")
    shims = _shim_dir(tmp_path, {"python3": "3.13"})
    out = _source_and_eval(
        f"_dg_default_install_cmd {tree}",
        {"ATHENAEUM_DEPLOY_EXTRAS": "mcp", "PATH": _shimmed_path(shims)},
    )
    assert out == (
        f'"{shims}/python3" -m venv .venv && '
        '.venv/bin/python -m pip install -q -e ".[mcp]"'
    )
    _assert_resolved_under_tmp(_cmd_interpreter(out), tmp_path)


def test_deploy_extras_default_is_defined_once_and_includes_witness() -> None:
    # athenaeum#3748: both deploy scripts take their default extras from
    # scripts/lib/deploy-extras.sh rather than each carrying its own literal,
    # so the guard (venv refresh and rebuild) and deploy-sync.sh cannot drift
    # apart. The per-script install-command tests above and in
    # test_write_build_sha.py fail if `witness` is dropped from that default.
    lib = GUARD.parent / "lib" / "deploy-extras.sh"
    assert "athenaeum_default_deploy_extras()" in lib.read_text()
    for script in (GUARD, GUARD.parent / "deploy-sync.sh"):
        text = script.read_text()
        assert "lib/deploy-extras.sh" in text, script.name
        assert "$(athenaeum_default_deploy_extras)" in text, script.name
        assert ":-mcp,vector" not in text, script.name


def test_install_cmd_adds_constraints_flag_when_lock_present(tmp_path: Path) -> None:
    # athenaeum#1960 AC1, case 1: requirements-ci.txt exists in the deploy
    # tree -> the default install is constrained to CI's resolved versions
    # instead of letting pip re-resolve pyproject.toml's open ranges fresh.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    (tree / "requirements-ci.txt").write_text("mcp==1.29.0\n")
    shims = _shim_dir(tmp_path, {"python3": "3.13"})
    out = _source_and_eval(f"_dg_default_install_cmd {tree}", {"PATH": _shimmed_path(shims)})
    assert out == (
        f'"{shims}/python3" -m venv .venv && '
        '.venv/bin/python -m pip install -q -e ".[mcp,vector,witness]" -c requirements-ci.txt'
    )
    _assert_resolved_under_tmp(_cmd_interpreter(out), tmp_path)


def test_install_cmd_omits_constraints_flag_when_lock_absent(tmp_path: Path) -> None:
    # athenaeum#1960 AC1, case 2: no requirements-ci.txt in the deploy tree
    # -> unconstrained install, unchanged from before this issue.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    assert not (tree / "requirements-ci.txt").exists()
    shims = _shim_dir(tmp_path, {"python3": "3.13"})
    out = _source_and_eval(f"_dg_default_install_cmd {tree}", {"PATH": _shimmed_path(shims)})
    assert out == (
        f'"{shims}/python3" -m venv .venv && '
        '.venv/bin/python -m pip install -q -e ".[mcp,vector,witness]"'
    )
    assert "-c requirements-ci.txt" not in out
    _assert_resolved_under_tmp(_cmd_interpreter(out), tmp_path)


# athenaeum#1960 AC1, case 3 ("ATHENAEUM_GUARD_INSTALL_CMD still overrides the
# default unchanged") is already covered by
# test_install_cmd_override_bypasses_interpreter_resolution above: an explicit
# override runs as-is and never consults _dg_constraints_flag at all, so the
# lock's presence/absence cannot affect it either way.


def test_default_reconcile_cmd_is_hard_reset_to_origin_ref() -> None:
    # The drift reconcile is a `reset --hard origin/<ref>`, NOT `merge --ff-only`
    # -- so a rewind to an ancestor is actually applied, not a silent no-op
    # (athenaeum#614). This locks the fix's key behavior change.
    out = _source_and_eval("_dg_default_reconcile_cmd /tmp/deploy main", {})
    assert out == 'git -C "/tmp/deploy" reset --hard "origin/main"'


# ---------------------------------------------------------------------------
# Metadata-drift reconcile (issue athenaeum#685) — an in-sync HEAD with a stale editable
# install's .dist-info version must be refreshed, or fail loudly.
# ---------------------------------------------------------------------------


def _insync_env(repo: Path, head: str, extra: dict[str, str]) -> dict[str, str]:
    env = {"ATHENAEUM_DEPLOY_DIR": str(repo), "ATHENAEUM_GUARD_REF_SHA": head}
    env.update(extra)
    return env


def test_metadata_in_sync_does_not_refresh(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    head = _head(repo)
    _stamp(repo, head)
    # version-check reports in-sync (exit 0); the refresh must NOT run (would fail).
    env = _insync_env(
        repo,
        head,
        {
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": "true",
            "ATHENAEUM_GUARD_METADATA_REFRESH_CMD": "false",
        },
    )
    r = _run([], env)
    assert r.returncode == 0
    assert "in-sync" in r.stderr
    assert "refreshing" not in r.stderr
    assert _status_porcelain(repo) == ""


def test_metadata_drift_triggers_refresh_then_reverifies(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    head = _head(repo)
    _stamp(repo, head)
    marker = tmp_path / "refreshed.flag"
    # Stateful stub: drift (exit 10) until the refresh creates the marker, then
    # in-sync (exit 0). The refresh creates the marker — proving it ran and that
    # the guard re-verifies afterward.
    check = f'bash -c "[ -f {marker} ] && exit 0 || exit 10"'
    refresh = f"touch {marker}"
    env = _insync_env(
        repo,
        head,
        {
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": check,
            "ATHENAEUM_GUARD_METADATA_REFRESH_CMD": refresh,
        },
    )
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "metadata drift" in r.stderr
    assert "metadata refreshed" in r.stderr
    assert marker.exists()


def test_metadata_refresh_failure_aborts_loud(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    head = _head(repo)
    _stamp(repo, head)
    env = _insync_env(
        repo,
        head,
        {
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": 'bash -c "exit 10"',  # always drifted
            "ATHENAEUM_GUARD_METADATA_REFRESH_CMD": "false",  # refresh fails
        },
    )
    r = _run([], env)
    assert r.returncode != 0
    assert "metadata refresh failed" in r.stderr


def test_metadata_still_drifted_after_refresh_aborts_loud(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    head = _head(repo)
    _stamp(repo, head)
    env = _insync_env(
        repo,
        head,
        {
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": 'bash -c "exit 10"',  # never clears
            "ATHENAEUM_GUARD_METADATA_REFRESH_CMD": "true",  # refresh "succeeds"
        },
    )
    r = _run([], env)
    assert r.returncode != 0
    assert "still drifted after refresh" in r.stderr


def test_metadata_check_undetermined_warns_but_does_not_block(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    head = _head(repo)
    _stamp(repo, head)
    # An undetermined/unrunnable check (e.g. the deploy venv predates the module,
    # before the one-off pip install -e . in AC5) is WARNED, not a hard abort —
    # the standalone `python -m athenaeum.deploy_check` surface still reports it.
    env = _insync_env(
        repo,
        head,
        {
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": 'bash -c "exit 20"',
            "ATHENAEUM_GUARD_METADATA_REFRESH_CMD": "false",  # must not run
        },
    )
    r = _run([], env)
    assert r.returncode == 0
    assert "WARN version-check could not confirm metadata" in r.stderr


def test_default_version_check_cmd_targets_deploy_venv() -> None:
    out = _source_and_eval("_dg_default_version_check_cmd /tmp/deploy", {})
    assert out == '"/tmp/deploy/.venv/bin/python" -m athenaeum.deploy_check --check "/tmp/deploy"'


def test_default_metadata_refresh_cmd_is_no_deps_editable() -> None:
    # athenaeum#894 AC2: routed through the venv's OWN python (`python -m
    # pip`), never bare `.venv/bin/pip` — see module docstring on
    # _dg_default_metadata_refresh_cmd for why the split matters.
    out = _source_and_eval("_dg_default_metadata_refresh_cmd /tmp/deploy", {})
    assert out == '"/tmp/deploy/.venv/bin/python" -m pip install -q -e . --no-deps'


# ---------------------------------------------------------------------------
# Multi-tree detection (issue athenaeum#894 AC3/AC4) — a deploy venv whose
# bin/python and bin/pip resolve to DIFFERENT interpreters (or that carries
# more than one lib/python*/ tree) explains "metadata still drifted after
# refresh" far better than a generic drift message, and the OLD recovery text
# (re-run `.venv/bin/pip install -e .`) provably cannot fix it — that command
# is exactly what the incident showed succeeding while changing nothing.
# ---------------------------------------------------------------------------


def _make_venv_bins(
    repo: Path,
    py_version: str,
    pip_version: str,
    extra_lib_trees: list[str] | None = None,
) -> None:
    """A throwaway `.venv/bin/{python,pip}` pair under `repo`, for exercising
    the multi-tree detector hermetically — no real venv build. The shims
    ignore their arguments and just report a fixed version, same pattern as
    `_shim_dir` above. `repo`'s `.gitignore` already excludes `.venv/`, so
    this never dirties the worktree the guard's dirty-refuse checks.
    """
    venv = repo / ".venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text(f"#!/bin/sh\necho {py_version}\n")
    py.chmod(0o755)
    pip = venv / "bin" / "pip"
    pip.write_text(f'#!/bin/sh\necho "pip 25.3 from /fake (python {pip_version})"\n')
    pip.chmod(0o755)
    (venv / "lib" / f"python{py_version}" / "site-packages").mkdir(parents=True)
    for extra in extra_lib_trees or []:
        (venv / "lib" / extra / "site-packages").mkdir(parents=True)


def test_multi_tree_reason_detects_python_pip_interpreter_mismatch(tmp_path: Path) -> None:
    # THE athenaeum#894 condition: bin/python and bin/pip resolve to DIFFERENT
    # interpreters (a stray python3.14 pip layered onto a python3.13 venv), so
    # a refresh through bin/pip writes into a tree bin/python never reads.
    _make_venv_bins(tmp_path, "3.13", "3.14")
    reason = _source_and_eval(f"_dg_venv_multi_tree_reason {tmp_path}", {})
    assert "3.13" in reason
    assert "3.14" in reason


def test_multi_tree_reason_detects_multiple_lib_trees(tmp_path: Path) -> None:
    _make_venv_bins(tmp_path, "3.13", "3.13", extra_lib_trees=["python3.14"])
    reason = _source_and_eval(f"_dg_venv_multi_tree_reason {tmp_path}", {})
    assert "python3.13" in reason
    assert "python3.14" in reason


def test_multi_tree_reason_silent_on_healthy_single_interpreter_venv(tmp_path: Path) -> None:
    # AC3: the detector must NOT trip on a healthy venv — bin/python and
    # bin/pip agree, and there is exactly one lib/python*/ tree.
    _make_venv_bins(tmp_path, "3.13", "3.13")
    rc, out = _source_and_eval_rc(f"_dg_venv_multi_tree_reason {tmp_path}", {})
    assert rc != 0
    assert out == ""


def test_multi_tree_reason_silent_when_venv_absent(tmp_path: Path) -> None:
    # Nothing to detect before a venv has been built (e.g. pre-activation).
    rc, out = _source_and_eval_rc(f"_dg_venv_multi_tree_reason {tmp_path}", {})
    assert rc != 0
    assert out == ""


def test_sync_still_drifted_after_refresh_names_multi_tree_cause(tmp_path: Path) -> None:
    # The exact incident from athenaeum#894: the version-check STILL fails
    # after the refresh runs (the "recovery succeeds and the next check fails
    # identically" loop), and the deploy venv shows the multi-tree signature.
    # The abort must name that as the cause and must NOT repeat the old,
    # proven-ineffective recovery command.
    repo = _make_repo(tmp_path)
    head = _head(repo)
    _stamp(repo, head)
    _make_venv_bins(repo, "3.13", "3.14")
    env = _insync_env(
        repo,
        head,
        {
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": 'bash -c "exit 10"',  # never clears
            "ATHENAEUM_GUARD_METADATA_REFRESH_CMD": "true",  # "succeeds", changes nothing
        },
    )
    r = _run([], env)
    assert r.returncode != 0
    assert "ABORT" in r.stderr
    assert "different interpreters" in r.stderr
    assert "3.13" in r.stderr and "3.14" in r.stderr
    assert ".venv/bin/pip install -e ." not in r.stderr  # the proven-ineffective recovery


def test_sync_still_drifted_after_refresh_generic_when_single_interpreter(tmp_path: Path) -> None:
    # AC3: a healthy single-interpreter venv must not trip the new detector —
    # the abort falls back to the pre-existing generic message rather than
    # naming a multi-tree cause that is not actually present.
    repo = _make_repo(tmp_path)
    head = _head(repo)
    _stamp(repo, head)
    _make_venv_bins(repo, "3.13", "3.13")
    env = _insync_env(
        repo,
        head,
        {
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": 'bash -c "exit 10"',
            "ATHENAEUM_GUARD_METADATA_REFRESH_CMD": "true",
        },
    )
    r = _run([], env)
    assert r.returncode != 0
    assert "ABORT" in r.stderr
    assert "still drifted after refresh" in r.stderr
    assert "CAUSE:" not in r.stderr  # detector did not trip; no cause to name


# ---------------------------------------------------------------------------
# Interpreter selection (issue athenaeum#832) — the venv rebuild must resolve an
# interpreter that SATISFIES the deploy tree's requires-python, never trust bare
# `python3` on $PATH. AC3: these cover the case where `python3` does not meet it.
# ---------------------------------------------------------------------------


def test_requires_python_floor_parsed_from_pyproject(tmp_path: Path) -> None:
    for i, (spec, expected) in enumerate(
        [
            (">=3.13", "3.13"),
            (">=3.13,<4.0", "3.13"),
            (">= 3.13", "3.13"),
            (">=3", "3.0"),
        ]
    ):
        tree = _tree_with_floor(tmp_path / f"case{i}", spec)
        assert _source_and_eval(f"_dg_requires_python {tree}", {}) == expected, spec


def test_requires_python_absent_is_not_an_error(tmp_path: Path) -> None:
    # A tree that declares no floor has none to enforce -> non-zero, and the
    # caller keeps the historical bare-`python3` behavior rather than aborting.
    empty = tmp_path / "no-pyproject"
    empty.mkdir()
    rc, out = _source_and_eval_rc(f"_dg_requires_python {empty}", {})
    assert rc != 0
    assert out == ""


def test_resolver_rejects_too_old_bare_python3(tmp_path: Path) -> None:
    # THE athenaeum#832 REGRESSION: `python3` resolves to 3.11 (the deploy host's
    # pyenv shim) while a satisfying 3.13 exists under a versioned name. Before
    # the fix the guard built the venv with 3.11 and pip failed with
    # "requires a different Python: 3.11.15 not in '>=3.13'".
    tree = _tree_with_floor(tmp_path, ">=3.13")
    shims = _shim_dir(tmp_path, {"python3": "3.11", "python3.13": "3.13"})
    out = _source_and_eval(f"_dg_resolve_python {tree}", {"PATH": _shimmed_path(shims)})
    assert out == f"{shims}/python3.13"
    _assert_resolved_under_tmp(out, tmp_path)

    cmd = _source_and_eval(f"_dg_default_install_cmd {tree}", {"PATH": _shimmed_path(shims)})
    assert cmd.startswith(f'"{shims}/python3.13" -m venv')
    _assert_resolved_under_tmp(_cmd_interpreter(cmd), tmp_path)


def test_resolver_prefers_bare_python3_when_it_already_satisfies(tmp_path: Path) -> None:
    # A healthy machine keeps today's exact behavior and cost — the fix must not
    # start preferring a versioned interpreter over a perfectly good `python3`.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    shims = _shim_dir(tmp_path, {"python3": "3.13", "python3.14": "3.14"})
    out = _source_and_eval(f"_dg_resolve_python {tree}", {"PATH": _shimmed_path(shims)})
    assert out == f"{shims}/python3"
    _assert_resolved_under_tmp(out, tmp_path)


def test_resolver_accepts_a_newer_minor_than_the_floor(tmp_path: Path) -> None:
    # A floor no real interpreter can meet, so the ONLY satisfying candidate is
    # the shim — otherwise a genuine pythonX.Y sitting on the runner's PATH
    # between the floor and the shim wins on the nearest-the-floor rule and the
    # assertion becomes environment-dependent (it did: CI ships a real 3.13).
    tree = _tree_with_floor(tmp_path, ">=3.90")
    shims = _shim_dir(tmp_path, {"python3": "3.11", "python3.95": "3.95"})
    out = _source_and_eval(f"_dg_resolve_python {tree}", {"PATH": _shimmed_path(shims)})
    assert out == f"{shims}/python3.95"
    _assert_resolved_under_tmp(out, tmp_path)


def test_resolver_fails_when_nothing_satisfies(tmp_path: Path) -> None:
    # No interpreter on PATH meets the floor -> silent non-zero, so the caller
    # can abort loudly instead of handing pip an interpreter it will reject.
    tree = _tree_with_floor(tmp_path, ">=3.99")
    shims = _shim_dir(tmp_path, {"python3": "3.11"})
    rc, out = _source_and_eval_rc(f"_dg_resolve_python {tree}", {"PATH": _shimmed_path(shims)})
    assert rc != 0
    assert out == ""


def test_guard_python_override_is_used_when_it_satisfies(tmp_path: Path) -> None:
    tree = _tree_with_floor(tmp_path, ">=3.13")
    shims = _shim_dir(tmp_path, {"python3": "3.11", "python3.13": "3.13"})
    out = _source_and_eval(
        f"_dg_resolve_python {tree}",
        {"PATH": _shimmed_path(shims), "ATHENAEUM_GUARD_PYTHON": "python3.13"},
    )
    assert out == f"{shims}/python3.13"
    _assert_resolved_under_tmp(out, tmp_path)


def test_guard_python_override_that_does_not_satisfy_is_refused(tmp_path: Path) -> None:
    # An operator's explicit choice is the ONLY candidate: silently probing past
    # a bad ATHENAEUM_GUARD_PYTHON would hide the misconfiguration.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    shims = _shim_dir(tmp_path, {"python3": "3.11", "python3.13": "3.13"})
    rc, out = _source_and_eval_rc(
        f"_dg_resolve_python {tree}",
        {"PATH": _shimmed_path(shims), "ATHENAEUM_GUARD_PYTHON": "python3"},
    )
    assert rc != 0
    assert out == ""


def _fake_venv_python(tree: Path, version: str) -> Path:
    py = tree / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text(f"#!/bin/sh\necho {version}\n")
    py.chmod(0o755)
    return py


def test_stale_venv_below_the_floor_is_rebuilt_not_re_pointed_in_place(tmp_path: Path) -> None:
    # athenaeum#3870: a .venv built by 3.11 can no longer install the package,
    # but it is never re-pointed in place (no `-m venv` over it, with or
    # without --clear): the interpreter change parks the old venv and builds a new one.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    _fake_venv_python(tree, "3.11")
    shims = _shim_dir(tmp_path, {"python3": "3.13"})
    out = _source_and_eval(f"_dg_default_install_cmd {tree}", {"PATH": _shimmed_path(shims)})
    expected = f'athenaeum_venv_rebuild "{shims}/python3" "mcp,vector,witness" -q -e '
    assert out.startswith(expected)
    assert "-m venv" not in out


def test_satisfying_venv_keeps_its_interpreter_and_is_never_re_venved(tmp_path: Path) -> None:
    tree = _tree_with_floor(tmp_path, ">=3.13")
    _fake_venv_python(tree, "3.13")
    shims = _shim_dir(tmp_path, {"python3": "3.13"})
    out = _source_and_eval(f"_dg_default_install_cmd {tree}", {"PATH": _shimmed_path(shims)})
    assert out == '.venv/bin/python -m pip install -q -e ".[mcp,vector,witness]"'


def test_newer_python_first_on_path_does_not_switch_a_313_venv(tmp_path: Path) -> None:
    # athenaeum#3870 AC1: a venv built on 3.13, with a NEWER satisfying Python
    # first on PATH (the 3.15 incident), keeps 3.13: the refresh installs
    # through the venv's own python and never names the 3.15 interpreter.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    _fake_venv_python(tree, "3.13")
    shims = _shim_dir(tmp_path, {"python3": "3.15", "python3.13": "3.13", "python3.15": "3.15"})
    out = _source_and_eval(f"_dg_default_install_cmd {tree}", {"PATH": _shimmed_path(shims)})
    assert out.startswith(".venv/bin/python -m pip install")
    assert str(shims) not in out
    assert "-m venv" not in out


def test_guard_python_override_to_a_different_minor_is_an_explicit_switch(
    tmp_path: Path,
) -> None:
    tree = _tree_with_floor(tmp_path, ">=3.13")
    _fake_venv_python(tree, "3.13")
    shims = _shim_dir(tmp_path, {"python3.14": "3.14"})
    out = _source_and_eval(
        f"_dg_default_install_cmd {tree}",
        {"PATH": _shimmed_path(shims), "ATHENAEUM_GUARD_PYTHON": "python3.14"},
    )
    assert out.startswith(f'athenaeum_venv_rebuild "{shims}/python3.14"')


def test_venv_without_a_usable_python_is_rebuilt(tmp_path: Path) -> None:
    tree = _tree_with_floor(tmp_path, ">=3.13")
    (tree / ".venv" / "bin").mkdir(parents=True)  # a venv dir with no bin/python
    shims = _shim_dir(tmp_path, {"python3": "3.13"})
    out = _source_and_eval(f"_dg_default_install_cmd {tree}", {"PATH": _shimmed_path(shims)})
    assert out.startswith("athenaeum_venv_rebuild ")


# A fake interpreter for the rebuild tests: `-m venv DIR` makes DIR/bin/python
# a copy of itself, `-m pip install` fails when FAKE_PIP_FAIL=1 (and, with
# FAKE_PIP_HOLD=<file>, first blocks until that file exists), `-c` answers the
# version probe or (for `import athenaeum`) succeeds.
_FAKE_PY = """#!/bin/sh
VERSION=__VERSION__
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
  mkdir -p "$3/bin" && cp "$0" "$3/bin/python" && chmod +x "$3/bin/python"
  # like a real venv: a script (and activate) embedding the venv's own path
  here="$(cd "$3" && pwd)"
  printf '#!%s/bin/python\n' "$here" > "$3/bin/pip"
  printf 'VIRTUAL_ENV=%s\n' "$here" > "$3/bin/activate"
  exit 0
fi
if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then
  if [ -n "${FAKE_PIP_HOLD:-}" ]; then
    # Block mid-install until the test creates $FAKE_PIP_HOLD (60s cap).
    : > "$FAKE_PIP_HOLD.started"
    n=0
    while [ ! -e "$FAKE_PIP_HOLD" ] && [ "$n" -lt 1200 ]; do
      sleep 0.05; n=$((n + 1))
    done
  fi
  if [ "${FAKE_PIP_FAIL:-0}" = "1" ]; then
    echo "ERROR: no onnxruntime wheel for $VERSION" >&2
    exit 1
  fi
  if [ -n "${FAKE_PIP_LOCK_LOG:-}" ]; then
    # what the lock holds while this pip runs, and this pip's own PID
    { ls "$(dirname "$0")/../../.venv.lock"; echo "self=$$"; } > "$FAKE_PIP_LOCK_LOG" 2>&1
  fi
  here="$(cd "$(dirname "$0")/.." && pwd)"
  printf '#!%s/bin/python\n' "$here" > "$here/bin/chroma"
  printf '#!%s/bin/python\n' "$here" > "$here/bin/athenaeum"
  chmod +x "$here/bin/athenaeum"
  exit 0
fi
[ "$1" = "-I" ] && shift
case "$2" in
  *sys.version_info*) echo "$VERSION" ;;
  *sys.version.split*) echo "$VERSION.0" ;;
  *_base_executable*) echo "${FAKE_BASE:-}" ;;
  "import ${FAKE_IMPORT_FAILS:-}") [ -n "${FAKE_IMPORT_FAILS:-}" ] && exit 1 ;;
  *) exit 0 ;;
esac
"""


def _fake_interpreter(path: Path, version: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_FAKE_PY.replace("__VERSION__", version))
    path.chmod(0o755)
    return path


def _rebuild(
    tree: Path, py: Path, env_extra: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    env = child_environ(os.environ)
    env["ATHENAEUM_VERIFY_FN"] = "true"  # the install check has its own tests
    env.update(env_extra)
    return subprocess.run(
        [
            _BASH,
            "-c",
            f'. "{GUARD}"; cd "{tree}" && athenaeum_venv_rebuild "{py}" mcp -q -e ".[mcp]"',
        ],
        capture_output=True,
        text=True,
        env=child_environ(env),
    )


def test_failed_extras_install_leaves_the_old_venv_untouched(tmp_path: Path) -> None:
    # athenaeum#3870 AC2: the new interpreter cannot install the extras ->
    # non-zero, the reason on stderr, the old venv byte-for-byte as it was.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    old = _fake_interpreter(tree / ".venv" / "bin" / "python", "3.13")
    before = old.read_text()
    (tree / ".venv" / "marker").write_text("old\n")
    new_py = _fake_interpreter(tmp_path / "py315" / "python3", "3.15")
    r = _rebuild(tree, new_py, {"FAKE_PIP_FAIL": "1"})
    assert r.returncode != 0
    assert "extras install failed" in r.stderr and "previous .venv restored" in r.stderr
    assert "no onnxruntime wheel" in r.stderr
    assert old.read_text() == before
    assert (tree / ".venv" / "marker").read_text() == "old\n"
    assert not (tree / ".venv.lock").exists()  # released on the failure path
    assert not (tree / ".venv.old").exists()


def test_successful_rebuild_swaps_and_removes_the_old_venv(tmp_path: Path) -> None:
    tree = _tree_with_floor(tmp_path, ">=3.13")
    _fake_interpreter(tree / ".venv" / "bin" / "python", "3.11")
    (tree / ".venv" / "marker").write_text("old\n")
    new_py = _fake_interpreter(tmp_path / "py313" / "python3", "3.13")
    r = _rebuild(tree, new_py, {})
    assert r.returncode == 0, r.stderr
    assert "3.13" in (tree / ".venv" / "bin" / "python").read_text()
    assert not (tree / ".venv" / "marker").exists()
    assert not (tree / ".venv.lock").exists()  # released on the success path
    assert not (tree / ".venv.old").exists()
    _assert_no_stale_venv_paths(tree)


def _assert_no_stale_venv_paths(tree: Path) -> None:
    """Every script a rebuilt venv holds names `.venv`: no `.venv.old` path
    survives in bin/ (shebangs of the project's AND its dependencies' entry
    points, and the activate script)."""
    venv = tree / ".venv"
    scripts = [f for f in (venv / "bin").iterdir() if f.name != "python" and f.is_file()]
    assert {f.name for f in scripts} >= {"pip", "activate", "chroma"}
    for f in scripts:
        text = f.read_text()
        assert ".venv.old" not in text, f
        assert f"{venv}" in text, f


def _guard_rebuild_repo(tmp_path: Path, old_version: str) -> tuple[Path, Path]:
    """A deploy checkout declaring requires-python >=3.13 with a fake old venv."""
    repo = _make_repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "athenaeum"\nrequires-python = ">=3.13"\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "declare requires-python")
    old = _fake_interpreter(repo / ".venv" / "bin" / "python", old_version)
    (repo / ".venv" / "marker").write_text("old\n")
    return repo, old


def _guard_env(repo: Path, new_py: Path) -> dict[str, str]:
    return child_environ({
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": _head(repo),
        "ATHENAEUM_GUARD_PYTHON": str(new_py),
        "ATHENAEUM_GUARD_STAMP_CMD": "true",
        "ATHENAEUM_GUARD_VERSION_CHECK_CMD": "true",
        "ATHENAEUM_VERIFY_FN": "true",  # the install check has its own tests
    })


def test_guard_end_to_end_rebuilds_below_the_floor(tmp_path: Path) -> None:
    # athenaeum#3870: run the real guard as a subprocess (the default install
    # command is a shell FUNCTION call, so this proves the guard's
    # `eval` runs it in the shell that sourced lib/deploy-venv.sh). A venv
    # below the floor is parked and a fresh one built at .venv.
    repo, _old = _guard_rebuild_repo(tmp_path, "3.11")
    new_py = _fake_interpreter(tmp_path / "py313" / "python3", "3.13")
    r = _run([], _guard_env(repo, new_py))
    assert r.returncode == 0, r.stderr
    assert "command not found" not in r.stderr
    assert "VERSION=3.13" in (repo / ".venv" / "bin" / "python").read_text()
    assert not (repo / ".venv" / "marker").exists()
    assert not (repo / ".venv.lock").exists()
    assert not (repo / ".venv.old").exists()
    assert "refreshed .venv" in r.stderr
    _assert_no_stale_venv_paths(repo)


def test_guard_end_to_end_forced_switch_rebuilds(tmp_path: Path) -> None:
    # A venv that still satisfies the floor but differs from an explicitly
    # forced interpreter is switched through the same rebuild.
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    new_py = _fake_interpreter(tmp_path / "py314" / "python3", "3.14")
    r = _run([], _guard_env(repo, new_py))
    assert r.returncode == 0, r.stderr
    assert "VERSION=3.14" in (repo / ".venv" / "bin" / "python").read_text()
    assert not (repo / ".venv.old").exists()
    _assert_no_stale_venv_paths(repo)


@pytest.mark.parametrize("partial_venv", [False, True])
def test_guard_end_to_end_restores_a_venv_parked_by_a_crashed_rebuild(
    tmp_path: Path, partial_venv: bool
) -> None:
    # A rebuild that died after parking the old venv leaves `.venv.old` (and
    # maybe a partial `.venv`). The guard itself must put the old venv back
    # before planning -- not see "no .venv" and build a fresh one.
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    (repo / ".venv").rename(repo / ".venv.old")
    if partial_venv:
        (repo / ".venv" / "bin").mkdir(parents=True)
        (repo / ".venv" / "partial").write_text("x\n")
    env = _guard_env(repo, Path("x"))
    del env["ATHENAEUM_GUARD_PYTHON"]  # keep the venv's own interpreter
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "restoring" in r.stderr
    assert (repo / ".venv" / "marker").read_text() == "old\n"  # the ORIGINAL venv
    assert not (repo / ".venv" / "partial").exists()
    assert not (repo / ".venv.old").exists()


def test_guard_end_to_end_failed_extras_install_keeps_old_venv(tmp_path: Path) -> None:
    repo, old = _guard_rebuild_repo(tmp_path, "3.11")
    before = old.read_text()
    new_py = _fake_interpreter(tmp_path / "py313" / "python3", "3.13")
    r = _run([], {**_guard_env(repo, new_py), "FAKE_PIP_FAIL": "1"})
    assert r.returncode != 0
    assert "extras install failed" in r.stderr
    assert "venv refresh failed" in r.stderr
    assert old.read_text() == before
    assert (repo / ".venv" / "marker").read_text() == "old\n"
    assert not (repo / ".venv.lock").exists()
    assert not (repo / ".venv.old").exists()


# --- the venv lock (athenaeum#3870 quine review) ------------------------------
# deploy-guard.sh and deploy-sync.sh share no other lock, so recovery of a
# parked `.venv.old` must not run while a live rebuild owns `.venv`.


def _restore_parked(tree: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_BASH, "-c", f'. "{GUARD}"; athenaeum_venv_restore_parked "{tree}"'],
        capture_output=True,
        text=True,
    )


def _mid_rebuild_tree(tmp_path: Path) -> Path:
    """A tree as a rebuild leaves it mid-run: the original parked as
    `.venv.old`, a half-built `.venv`."""
    tree = _tree_with_floor(tmp_path, ">=3.13")
    (tree / ".venv.old" / "bin").mkdir(parents=True)
    (tree / ".venv.old" / "marker").write_text("old\n")
    (tree / ".venv" / "bin").mkdir(parents=True)
    (tree / ".venv" / "partial").write_text("x\n")
    return tree


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_restore_parked_is_a_no_op_while_a_live_holder_has_the_lock(
    tmp_path: Path,
) -> None:
    tree = _mid_rebuild_tree(tmp_path)
    holder = subprocess.Popen(["sleep", "60"])
    try:
        (tree / ".venv.lock").mkdir()
        (tree / ".venv.lock" / "pid").write_text(f"{holder.pid}\n")
        r = _restore_parked(tree)
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode == 75, r.stderr  # ATHENAEUM_VENV_BUSY
    assert f"held by live pid {holder.pid}" in r.stderr
    assert "rm -rf" in r.stderr  # the manual remedy rides on every busy message
    # Nothing touched: the live run's half-built .venv and its parked original.
    assert (tree / ".venv" / "partial").read_text() == "x\n"
    assert (tree / ".venv.old" / "marker").read_text() == "old\n"
    assert (tree / ".venv.lock" / "pid").read_text() == f"{holder.pid}\n"


def test_restore_parked_takes_no_lock_on_a_clean_tree(tmp_path: Path) -> None:
    # Every guard run calls restore_parked, in-sync path included. With nothing
    # parked it must not even try the lock, or two guards starting together
    # would abort each other with "being rebuilt" when nothing is.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    (tree / ".venv" / "bin").mkdir(parents=True)
    shims = tmp_path / "shims"
    shims.mkdir()
    marker = tmp_path / "lock-attempted"
    mkdir_shim = shims / "mkdir"
    mkdir_shim.write_text(
        "#!/bin/sh\n"
        f'case "$*" in *.venv.lock) : > "{marker}"; exit 1 ;; esac\n'
        'exec /bin/mkdir "$@"\n'
    )
    mkdir_shim.chmod(0o755)
    r = subprocess.run(
        [_BASH, "-c", f'. "{GUARD}"; athenaeum_venv_restore_parked "{tree}"'],
        capture_output=True,
        text=True,
        env=child_environ({**os.environ, "PATH": f"{shims}:{os.environ.get('PATH', '')}"}),
    )
    assert r.returncode == 0, r.stderr
    assert not marker.exists()
    assert not (tree / ".venv.lock").exists()


def test_restore_parked_treats_a_dead_pid_lock_as_stale(tmp_path: Path) -> None:
    tree = _mid_rebuild_tree(tmp_path)
    (tree / ".venv.lock").mkdir()
    (tree / ".venv.lock" / "pid").write_text(f"{_dead_pid()}\n")
    r = _restore_parked(tree)
    assert r.returncode == 0, r.stderr
    assert "stale" in r.stderr and "restoring" in r.stderr
    assert (tree / ".venv" / "marker").read_text() == "old\n"
    assert not (tree / ".venv" / "partial").exists()
    assert not (tree / ".venv.old").exists()
    assert not (tree / ".venv.lock").exists()


def test_rebuild_refuses_while_another_live_rebuild_holds_the_lock(
    tmp_path: Path,
) -> None:
    tree = _mid_rebuild_tree(tmp_path)
    holder = subprocess.Popen(["sleep", "60"])
    try:
        (tree / ".venv.lock").mkdir()
        (tree / ".venv.lock" / "pid").write_text(f"{holder.pid}\n")
        new_py = _fake_interpreter(tmp_path / "py313" / "python3", "3.13")
        r = _rebuild(tree, new_py, {})
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode == 75, r.stderr
    assert (tree / ".venv" / "partial").exists()
    assert (tree / ".venv.old" / "marker").read_text() == "old\n"


def _wait_for(path: Path, proc: subprocess.Popen[str], timeout: float = 30.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while not path.exists():
        if proc.poll() is not None:
            out, err = proc.communicate()
            pytest.fail(f"guard exited early ({proc.returncode}): {err}")
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for {path}")
        time.sleep(0.05)


def test_sync_during_a_guard_rebuild_never_leaves_no_venv(tmp_path: Path) -> None:
    # The quine-review sequence: a guard rebuild parks the original as
    # .venv.old and is mid-install into the new .venv when deploy-sync.sh runs.
    # Without the lock, the sync's recovery deleted the half-built .venv and
    # moved the original back; the rebuild then failed and its rollback deleted
    # that restored original -- leaving no venv at all.
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    new_py = _fake_interpreter(tmp_path / "py314" / "python3", "3.14")
    hold = tmp_path / "release-pip"
    env = child_environ(os.environ)
    for k in ("ATHENAEUM_DEPLOY_DIR", "LOCAL_DEPLOYS_DIR", "ATHENAEUM_GUARD_PYTHON"):
        env.pop(k, None)
    env.update(
        {
            "ATHENAEUM_GUARD_FETCH": "0",
            **_guard_env(repo, new_py),
            "FAKE_PIP_HOLD": str(hold),
            "FAKE_PIP_FAIL": "1",
        }
    )
    guard = subprocess.Popen(
        ["bash", str(GUARD)],
        env=child_environ(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for(Path(f"{hold}.started"), guard)
        assert (repo / ".venv.old" / "marker").exists()  # mid-rebuild
        sync_env = child_environ({
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("ATHENAEUM_", "FAKE_PIP_"))
        })
        sync_env.update(
            {
                "ATHENAEUM_DEPLOY_DIR": str(repo),
                "ATHENAEUM_SYNC_FETCH": "0",
                "ATHENAEUM_PYTHON": sys.executable,
            }
        )
        sync = subprocess.run(
            ["bash", str(GUARD.parent / "deploy-sync.sh")],
            env=child_environ(sync_env),
            capture_output=True,
            text=True,
        )
        # The sync left the live rebuild's directories alone.
        assert sync.returncode != 0
        assert "locked by another deploy run" in sync.stderr, sync.stderr
        assert (repo / ".venv.old" / "marker").exists()
    finally:
        hold.touch()
        _out, err = guard.communicate(timeout=60)
    assert guard.returncode != 0
    assert "extras install failed" in err
    # The rebuild's rollback put the ORIGINAL venv back: a venv exists.
    assert (repo / ".venv" / "marker").read_text() == "old\n"
    assert not (repo / ".venv.old").exists()
    assert not (repo / ".venv.lock").exists()


def _plain_sync_env(repo: Path, **extra: str) -> dict[str, str]:
    env = child_environ(
        {k: v for k, v in os.environ.items() if not k.startswith(("ATHENAEUM_", "FAKE_"))}
    )
    env.update(
        {
            "ATHENAEUM_DEPLOY_DIR": str(repo),
            "ATHENAEUM_SYNC_FETCH": "0",
            "ATHENAEUM_PYTHON": sys.executable,
            # the fake venvs here have no console scripts; the install check
            # has its own tests (athenaeum#3871)
            "ATHENAEUM_SYNC_VERIFY_CMD": "true",
            **extra,
        }
    )
    return env


def _run_sync(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(GUARD.parent / "deploy-sync.sh")],
        env=child_environ(env),
        capture_output=True,
        text=True,
    )


def _live_records(lock: Path) -> list[Path]:
    return [p for p in lock.glob("w.*")] if lock.exists() else []


def _poll(cond, timeout: float = 30.0) -> bool:  # type: ignore[no-untyped-def]
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_guard_killed_alone_mid_rebuild_never_leaves_no_venv(tmp_path: Path) -> None:
    # Quine's orphan sequence (athenaeum#3880 review 6309263438): only the guard's own
    # PID gets SIGTERM mid-rebuild; the rebuild and its pip run on as orphans.
    # The lock must still read as live (they are recorded in it), so a sync run
    # now leaves .venv/.venv.old alone, and the orphan's rollback restores the
    # ORIGINAL venv instead of deleting the one a sync had put back.
    import signal

    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    new_py = _fake_interpreter(tmp_path / "py314" / "python3", "3.14")
    hold = tmp_path / "release-pip"
    env = child_environ({k: v for k, v in os.environ.items() if not k.startswith("ATHENAEUM_")})
    env.update(
        {
            "ATHENAEUM_GUARD_FETCH": "0",
            **_guard_env(repo, new_py),
            "FAKE_PIP_HOLD": str(hold),
            "FAKE_PIP_FAIL": "1",
        }
    )
    guard = subprocess.Popen(
        ["bash", str(GUARD)],
        env=child_environ(env),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    lock = repo / ".venv.lock"
    try:
        _wait_for(Path(f"{hold}.started"), guard)  # type: ignore[arg-type]
        os.kill(guard.pid, signal.SIGTERM)
        guard.wait(timeout=30)
        assert _live_records(lock), "the orphaned rebuild must still be recorded"
        sync = _run_sync(_plain_sync_env(repo))
        assert sync.returncode != 0
        assert "locked by another deploy run" in sync.stderr, sync.stderr
        assert (repo / ".venv.old" / "marker").exists()  # untouched
    finally:
        hold.touch()
        assert _poll(lambda: not _live_records(lock)), "orphans did not finish"
    # The orphan's rollback restored the original: a venv exists.
    assert (repo / ".venv" / "marker").read_text() == "old\n"
    assert not (repo / ".venv.old").exists()


# (athenaeum#3870's isolated `import athenaeum` check is replaced on this branch by the
# shared install check, ATHENAEUM_VERIFY_FN: its rollback is pinned by
# test_rebuild_runs_the_shared_check_and_keeps_the_old_venv, and the check's
# own -I by test_verify_imports_are_isolated_from_the_cwd.)


def test_sync_releases_the_lock_when_pip_fails(tmp_path: Path) -> None:
    # deploy-sync runs under `set -e`: a failing pip exits the script, and the
    # EXIT trap must still drop the lock.
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    sync = _run_sync(_plain_sync_env(repo, FAKE_PIP_FAIL="1"))
    assert sync.returncode != 0
    assert "no onnxruntime wheel" in sync.stderr
    assert not (repo / ".venv.lock").exists()


def test_sync_releases_the_lock_before_stamping(tmp_path: Path) -> None:
    # The lock covers the restore and the reinstall only; the stamp runs after
    # the explicit release (not just at exit).
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    seen = tmp_path / "lock-during-stamp"
    wrapper = tmp_path / "stamp-python"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'if [ -e "{repo}/.venv.lock" ]; then echo held; else echo free; fi > "{seen}"\n'
        f'exec "{sys.executable}" "$@"\n'
    )
    wrapper.chmod(0o755)
    sync = _run_sync(_plain_sync_env(repo, ATHENAEUM_PYTHON=str(wrapper)))
    assert sync.returncode == 0, sync.stderr
    assert seen.read_text() == "free\n"


def test_sync_restores_a_venv_parked_by_a_crashed_rebuild(tmp_path: Path) -> None:
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    (repo / ".venv").rename(repo / ".venv.old")
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "partial").write_text("x\n")
    sync = _run_sync(_plain_sync_env(repo))
    assert sync.returncode == 0, sync.stderr
    assert "restoring" in sync.stderr
    assert (repo / ".venv" / "marker").read_text() == "old\n"
    assert (repo / ".venv" / "bin" / "chroma").exists()  # reinstalled into it
    assert not (repo / ".venv" / "partial").exists()
    assert not (repo / ".venv.old").exists()
    assert not (repo / ".venv.lock").exists()


def test_a_lock_with_no_record_is_busy_for_a_minute_then_stale(tmp_path: Path) -> None:
    tree = _mid_rebuild_tree(tmp_path)
    (tree / ".venv.lock").mkdir()  # its owner may be between mkdir and write
    r = _restore_parked(tree)
    assert r.returncode == 75, r.stderr
    assert (tree / ".venv" / "partial").exists()
    aged = (tree / ".venv.lock").stat().st_mtime - 120
    os.utime(tree / ".venv.lock", (aged, aged))
    r = _restore_parked(tree)
    assert r.returncode == 0, r.stderr
    assert (tree / ".venv" / "marker").read_text() == "old\n"
    assert not (tree / ".venv.lock").exists()


def test_a_reused_pid_does_not_hold_the_lock(tmp_path: Path) -> None:
    # The record carries the holder's start time: a live process with the
    # recorded PID but a different start time is not the holder.
    tree = _mid_rebuild_tree(tmp_path)
    (tree / ".venv.lock").mkdir()
    (tree / ".venv.lock" / "pid").write_text(f"{os.getpid()}\nMon Jan  1 00:00:00 2001\ntok\n")
    r = _restore_parked(tree)
    assert r.returncode == 0, r.stderr
    assert (tree / ".venv" / "marker").read_text() == "old\n"


@pytest.mark.parametrize("signame", ["SIGTERM", "SIGINT", "SIGHUP"])
def test_a_signalled_rebuild_stops_pip_and_releases_the_lock(
    tmp_path: Path, signame: str
) -> None:
    import signal

    tree = _tree_with_floor(tmp_path, ">=3.13")
    _fake_interpreter(tree / ".venv" / "bin" / "python", "3.11")
    (tree / ".venv" / "marker").write_text("old\n")
    new_py = _fake_interpreter(tmp_path / "py313" / "python3", "3.13")
    hold = tmp_path / "release-pip"
    env = child_environ(os.environ)
    env["FAKE_PIP_HOLD"] = str(hold)
    proc = subprocess.Popen(
        [_BASH, "-c", f'. "{GUARD}"; cd "{tree}" && athenaeum_venv_rebuild "{new_py}" -q -e .'],
        env=child_environ(env),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    lock = tree / ".venv.lock"
    try:
        _wait_for(Path(f"{hold}.started"), proc)  # type: ignore[arg-type]
        assert _poll(lambda: bool(_live_records(lock)))
        worker = int((lock / "pid").read_text().split()[0])  # the rebuild subshell
        pip_pid = int(_live_records(lock)[0].name.split(".", 1)[1])
        os.kill(worker, getattr(signal, signame))
        assert _poll(lambda: not lock.exists()), "lock not released"
        assert _poll(lambda: subprocess.run(["kill", "-0", str(pip_pid)]).returncode != 0), (
            "pip child survived"
        )
    finally:
        hold.touch()
        proc.wait(timeout=30)
    r = _restore_parked(tree)
    assert r.returncode == 0, r.stderr
    assert (tree / ".venv" / "marker").read_text() == "old\n"


def test_no_default_path_runs_venv_over_an_existing_venv() -> None:
    # athenaeum#3870 AC3: `-m venv` appears only (a) for a venv that does not
    # exist yet (`.venv` when absent, or `.venv` just after the old one was parked).
    lines = [
        ln.strip()
        for f in ("deploy-guard.sh", "deploy-sync.sh", "lib/deploy-venv.sh")
        for ln in (GUARD.parent / f).read_text().splitlines()
        if "-m venv" in ln and not ln.strip().startswith("#")
    ]
    for ln in lines:
        assert '-m venv .venv &&' in ln or '-m venv "$venv"' in ln, ln
        assert "--clear" not in ln


def test_sync_aborts_loud_when_no_interpreter_satisfies(tmp_path: Path) -> None:
    # End-to-end on the drift path: rather than surface pip's opaque "requires a
    # different Python" AFTER reconciling the checkout, the guard aborts with the
    # constraint and a recovery hint naming ATHENAEUM_GUARD_PYTHON.
    repo = _make_repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "athenaeum"\nrequires-python = ">=3.13"\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "declare requires-python")
    head = _head(repo)
    shims = _shim_dir(tmp_path, {"python3": "3.11"})
    r = _run(
        [],
        {
            "ATHENAEUM_DEPLOY_DIR": str(repo),
            "ATHENAEUM_GUARD_REF_SHA": head,
            "ATHENAEUM_GUARD_PYTHON": str(shims / "python3"),  # forced, too old
            "ATHENAEUM_GUARD_STAMP_CMD": "true",
        },
    )
    assert r.returncode != 0
    assert "no Python interpreter satisfying requires-python >=3.13" in r.stderr
    assert "ATHENAEUM_GUARD_PYTHON" in r.stderr


def test_install_cmd_override_bypasses_interpreter_resolution(tmp_path: Path) -> None:
    # ATHENAEUM_GUARD_INSTALL_CMD stays a full escape hatch: an explicit command
    # is run as-is, and resolution never gets a chance to veto it.
    repo = _make_repo(tmp_path)
    head = _head(repo)
    marker = tmp_path / "installed"
    r = _run(
        [],
        {
            "ATHENAEUM_DEPLOY_DIR": str(repo),
            "ATHENAEUM_GUARD_REF_SHA": head,
            "ATHENAEUM_GUARD_PYTHON": "/nonexistent/python",  # would fail resolution
            "ATHENAEUM_GUARD_INSTALL_CMD": f"touch {marker}",
            "ATHENAEUM_GUARD_STAMP_CMD": "true",
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": "true",
        },
    )
    assert r.returncode == 0, r.stderr
    assert marker.exists()


def test_real_repo_resolves_an_interpreter_meeting_its_own_floor() -> None:
    # Not a shim: against THIS repo's real pyproject.toml, whatever the guard
    # resolves must genuinely satisfy the declared floor. Skips (rather than
    # fails) on a machine with no satisfying interpreter on PATH — that is the
    # abort path, covered hermetically by the shim tests above.
    repo_root = GUARD.parent.parent
    floor = _source_and_eval(f"_dg_requires_python {repo_root}", {})
    assert floor, "athenaeum's pyproject.toml must declare a >= requires-python floor"
    rc, resolved = _source_and_eval_rc(f"_dg_resolve_python {repo_root}", {})
    if rc != 0:
        pytest.skip(f"no Python >={floor} on PATH; the guard's abort path is covered by shims")
    assert Path(resolved).exists()
    reported = subprocess.run(
        [resolved, "-c", 'import sys; print("%d.%d" % sys.version_info[:2])'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    want = tuple(int(p) for p in floor.split("."))
    got = tuple(int(p) for p in reported.split("."))
    assert got >= want, f"resolved {resolved} is {reported}, below requires-python >={floor}"


# ---------------------------------------------------------------------------
# Pre-cutover live-config check (athenaeum#3460) -- a removed config key that
# makes a stage refuse must abort the redeploy BEFORE the new code takes over.
# ---------------------------------------------------------------------------


def _drift_env(repo: Path, extra: dict[str, str]) -> tuple[dict[str, str], str, str]:
    """A forward-drift scenario (checkout BEHIND the ref) with side effects stubbed."""
    c1 = _head(repo)
    c2 = _new_commit(repo, "v2\n")
    _git(repo, "reset", "--hard", c1)
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": c2,
        "ATHENAEUM_GUARD_RECONCILE_CMD": f'git -C "{repo}" reset --hard {c2}',
        "ATHENAEUM_GUARD_INSTALL_CMD": "true",
        "ATHENAEUM_GUARD_STAMP_CMD": "true",
        "ATHENAEUM_GUARD_VERSION_CHECK_CMD": "true",
    }
    env.update(extra)
    return env, c1, c2


def test_refusing_removed_key_aborts_before_cutover(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    logdir = tmp_path / "log"
    cmd = (
        "echo 'config-check: REFUSING key `librarian.corrections.sensitive_fields` "
        "is set' >&2; exit 30"
    )
    env, c1, _c2 = _drift_env(
        repo,
        {"ATHENAEUM_GUARD_CONFIG_CHECK_CMD": cmd, "ATHENAEUM_GUARD_LOG_DIR": str(logdir)},
    )
    r = _run([], env)
    assert r.returncode != 0
    assert "ABORT" in r.stderr
    assert "librarian.corrections.sensitive_fields" in r.stderr
    assert "Recovery:" in r.stderr
    assert "synced" not in r.stderr
    # Blocked BEFORE the reconcile: the checkout still runs the old code.
    assert _head(repo) == c1
    # The existing JSONL abort-log mechanism carries it for a supervising job.
    lines = [ln for f in logdir.glob("*.jsonl") for ln in f.read_text().splitlines()]
    assert len(lines) == 1
    assert '"outcome":"abort"' in lines[0]
    assert "librarian.corrections.sensitive_fields" in lines[0]


def test_clean_config_check_proceeds_to_cutover(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    env, _c1, c2 = _drift_env(repo, {"ATHENAEUM_GUARD_CONFIG_CHECK_CMD": "echo config-ok"})
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "synced" in r.stderr
    assert _head(repo) == c2


@pytest.mark.parametrize("rc", [2, 20, 127])
def test_unrunnable_config_check_warns_and_does_not_block(tmp_path: Path, rc: int) -> None:
    # A broken check (import error, no config file, missing venv) never blocks a deploy.
    repo = _make_repo(tmp_path)
    env, _c1, c2 = _drift_env(repo, {"ATHENAEUM_GUARD_CONFIG_CHECK_CMD": f"exit {rc}"})
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "WARN live-config check could not run" in r.stderr
    assert _head(repo) == c2


def test_config_check_not_run_when_in_sync(tmp_path: Path) -> None:
    # In sync means the checkout already runs the ref's code: nothing to cut over to.
    repo = _make_repo(tmp_path)
    head = _head(repo)
    _stamp(repo, head)
    env = _insync_env(repo, head, {"ATHENAEUM_GUARD_CONFIG_CHECK_CMD": "exit 30"})
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "in-sync" in r.stderr


def test_default_config_check_cmd_runs_incoming_code_on_pythonpath() -> None:
    out = _source_and_eval("_dg_default_config_check_cmd /tmp/export /tmp/deploy", {})
    assert out == (
        'PYTHONPATH="/tmp/export/src" "/tmp/deploy/.venv/bin/python" '
        "-m athenaeum.deploy_check --config-check"
    )


def _deploy_repo_with_real_src(tmp_path: Path) -> tuple[Path, str]:
    """A deploy checkout committing this repo's real ``src/`` plus a fake venv python."""
    repo = _make_repo(tmp_path)
    src = Path(__file__).resolve().parent.parent / "src"
    shutil.copytree(src, repo / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c2 with src")
    c2 = _head(repo)
    _git(repo, "reset", "--hard", "HEAD~1")
    py = repo / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    # Stand-in for the deploy venv's python: the interpreter that has the deps.
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    py.chmod(0o755)
    return repo, c2


@pytest.mark.parametrize(
    "yaml_text, aborts",
    [
        ("librarian:\n  corrections:\n    sensitive_fields:\n      emails: pii\n", True),
        ("libarian:\n  retire: true\n", False),  # unknown key: warn only
        ("librarian:\n  dimensions_registry_epoch: 2\n", False),  # ignored key
        ("search_backend: fts5\n", False),
    ],
)
def test_default_config_check_reads_live_config_with_incoming_code(
    tmp_path: Path, yaml_text: str, aborts: bool
) -> None:
    # End to end through the DEFAULT command: export the incoming ref's src/, run
    # its deploy_check against the live ~/knowledge/athenaeum.yaml, block on 30.
    repo, c2 = _deploy_repo_with_real_src(tmp_path)
    home = tmp_path / "home"
    (home / "knowledge").mkdir(parents=True)
    (home / "knowledge" / "athenaeum.yaml").write_text(yaml_text)
    c1 = _head(repo)
    env = {
        "ATHENAEUM_DEPLOY_DIR": str(repo),
        "ATHENAEUM_GUARD_REF_SHA": c2,
        "ATHENAEUM_GUARD_RECONCILE_CMD": f'git -C "{repo}" reset --hard {c2}',
        "ATHENAEUM_GUARD_INSTALL_CMD": "true",
        "ATHENAEUM_GUARD_STAMP_CMD": "true",
        "ATHENAEUM_GUARD_VERSION_CHECK_CMD": "true",
        "HOME": str(home),
        "ATHENAEUM_CACHE_DIR": str(tmp_path / "cache"),
    }
    r = _run([], env)
    if aborts:
        assert r.returncode != 0, r.stderr
        assert "ABORT" in r.stderr
        assert "librarian.corrections.sensitive_fields" in r.stderr
        assert _head(repo) == c1
    else:
        assert r.returncode == 0, r.stderr
        assert _head(repo) == c2
        assert "ABORT" not in r.stderr


# ---------------------------------------------------------------------------
# Post-refresh install check (athenaeum#3871) -- scripts/lib/deploy-verify.sh,
# shared by deploy-guard.sh and deploy-sync.sh. Hermetic: fake venvs built
# under tmp_path from shell shims, nothing installed.
# ---------------------------------------------------------------------------

_FAKE_VENV_PY = """#!/bin/sh
# Fake venv interpreter: `import <mod>` fails for each module in MISSING_MODULES.
[ "$1" = "-I" ] && shift
if [ "$1" = "-c" ]; then
  for m in $MISSING_MODULES; do
    [ "$2" = "import $m" ] && { echo "ModuleNotFoundError: $m" >&2; exit 1; }
  done
  exit 0
fi
exit 0
"""


def _fake_install(tmp_path: Path, scripts: dict[str, str | None]) -> Path:
    """A `.venv` whose `bin/` holds a fake interpreter plus console scripts.

    `scripts` maps script name -> interpreter path for its shebang (None = the
    venv's own python).
    """
    venv = tmp_path / "vdeploy" / ".venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text(_FAKE_VENV_PY)
    py.chmod(0o755)
    other = tmp_path / "other-python"
    other.write_text(_FAKE_VENV_PY)
    other.chmod(0o755)
    for name, interp in scripts.items():
        sc = venv / "bin" / name
        sc.write_text(f"#!{interp or py}\n# console script\n")
        sc.chmod(0o755)
    return venv


_ALL_SCRIPTS: dict[str, str | None] = {
    "athenaeum": None,
    "athenaeum-claude-hook": None,
    "athenaeum-witness": None,
}


def _verify(
    venv: Path,
    extras: str,
    env_extra: dict[str, str] | None = None,
    cwd: Path | None = None,
    bash: str | None = None,
) -> tuple[int, str]:
    env = child_environ(os.environ)
    env.update(env_extra or {})
    r = subprocess.run(
        [bash or _BASH, "-c", f'. "{GUARD}"; athenaeum_verify_venv "{venv}" "{extras}"'],
        capture_output=True,
        text=True,
        env=child_environ(env),
        cwd=cwd,
    )
    return r.returncode, r.stderr


def test_verify_passes_on_a_healthy_install(tmp_path: Path) -> None:
    venv = _fake_install(tmp_path, _ALL_SCRIPTS)
    rc, err = _verify(venv, "mcp,vector,witness")
    assert rc == 0, err


def test_verify_fails_on_mixed_shebangs_naming_the_script(tmp_path: Path) -> None:
    # athenaeum#3871 AC1/AC3: a refresh that rewrote only some scripts onto a
    # different interpreter (the 3.15 incident).
    venv = _fake_install(
        tmp_path, {**_ALL_SCRIPTS, "athenaeum-witness": str(tmp_path / "other-python")}
    )
    rc, err = _verify(venv, "mcp,vector,witness")
    assert rc != 0
    assert "mixed interpreters" in err
    assert "athenaeum-witness" in err


def test_verify_fails_on_a_stale_dependency_shebang_naming_the_script(tmp_path: Path) -> None:
    # A dependency's entry point (not an athenaeum script) still names an
    # interpreter that is not the venv's -- what a rename-based rebuild leaves.
    venv = _fake_install(tmp_path, {**_ALL_SCRIPTS, "chroma": str(tmp_path / "other-python")})
    rc, err = _verify(venv, "mcp,vector,witness")
    assert rc != 0
    assert "mixed interpreters" in err
    assert "chroma" in err


def test_verify_accepts_dependency_scripts_on_the_same_interpreter(tmp_path: Path) -> None:
    venv = _fake_install(tmp_path, {**_ALL_SCRIPTS, "chroma": None, "pip": None})
    rc, err = _verify(venv, "mcp,vector,witness")
    assert rc == 0, err


def test_verify_fails_on_a_missing_extra_naming_the_module(tmp_path: Path) -> None:
    venv = _fake_install(tmp_path, _ALL_SCRIPTS)
    rc, err = _verify(venv, "mcp,vector,witness", {"MISSING_MODULES": "chromadb"})
    assert rc != 0
    assert "module 'chromadb' (extra 'vector')" in err


@pytest.mark.parametrize(
    ("extra", "module"),
    [("mcp", "mcp"), ("vector", "chromadb"), ("witness", "athenaeum_witness")],
)
def test_verify_derives_modules_from_the_configured_extras(
    tmp_path: Path, extra: str, module: str
) -> None:
    venv = _fake_install(tmp_path, _ALL_SCRIPTS)
    env = {"MISSING_MODULES": module}
    rc, err = _verify(venv, extra, env)
    assert rc != 0 and f"module '{module}'" in err
    # ...and an extra that is NOT configured is not checked.
    rc, err = _verify(venv, "dev", env)
    assert rc == 0, err


def test_verify_fails_when_no_console_script_is_installed(tmp_path: Path) -> None:
    venv = _fake_install(tmp_path, {})
    rc, err = _verify(venv, "mcp")
    assert rc != 0 and "no athenaeum console script" in err


def test_verify_fails_when_the_shebang_interpreter_is_gone(tmp_path: Path) -> None:
    venv = _fake_install(
        tmp_path, {name: str(tmp_path / "gone" / "python") for name in _ALL_SCRIPTS}
    )
    rc, err = _verify(venv, "mcp")
    assert rc != 0 and "not executable" in err


def test_verify_reads_through_a_sh_exec_trampoline(tmp_path: Path) -> None:
    # pip writes `#!/bin/sh` + an `'''exec' "<python>" "$0" "$@"` line when
    # the venv path is long or has spaces. The check must use that python,
    # never run `/bin/sh -I -c "import mcp"`.
    venv = tmp_path / ("with space " + "x" * 120) / ".venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text(_FAKE_VENV_PY)
    py.chmod(0o755)
    for name in (*_ALL_SCRIPTS, "pip"):
        sc = venv / "bin" / name
        sc.write_text(f"#!/bin/sh\n'''exec' \"{py}\" \"$0\" \"$@\"\n' '''\nimport sys\n")
        sc.chmod(0o755)
    rc, err = _verify(venv, "mcp", {"MISSING_MODULES": "chromadb"})
    assert rc == 0, err
    rc, err = _verify(venv, "mcp", {"MISSING_MODULES": "mcp"})
    assert rc != 0 and f"does not import under {py}" in err


# --- the check against a REAL venv (athenaeum#3871 quine review) -------------
# `python3.X -m venv` bootstraps pip through bin/python3.X, so pip/pip3/pip3.X
# get `#!.../bin/python3.X` while everything installed later through
# `.venv/bin/python -m pip` gets `#!.../bin/python`. Same interpreter, different
# strings: an exact string compare reported "mixed interpreters" for every
# healthy venv. These build a real venv and install a tiny local wheel (no
# network) that ships an `athenaeum` console script and an `mcp` module.


def _probe_wheel(dest: Path) -> Path:
    import base64
    import hashlib
    import zipfile

    name, ver = "athenaeum_probe", "0.1"
    di = f"{name}-{ver}.dist-info"
    files = {
        f"{name}/__init__.py": "def main():\n    print('probe 0.1')\n",
        "mcp/__init__.py": "",
        f"{di}/METADATA": f"Metadata-Version: 2.1\nName: athenaeum-probe\nVersion: {ver}\n",
        f"{di}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{di}/entry_points.txt": (
            "[console_scripts]\nathenaeum = athenaeum_probe:main\n"
            "athenaeum-claude-hook = athenaeum_probe:main\n"
        ),
    }
    record = []
    for path, text in files.items():
        digest = hashlib.sha256(text.encode()).digest()
        b64 = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        record.append(f"{path},sha256={b64},{len(text.encode())}")
    files[f"{di}/RECORD"] = "\n".join([*record, f"{di}/RECORD,,"]) + "\n"
    dest.mkdir(parents=True, exist_ok=True)
    wheel = dest / f"{name}-{ver}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as z:
        for path, text in files.items():
            z.writestr(path, text)
    return wheel


def _real_venv(tmp_path: Path, where: Path) -> Path:
    import importlib.util

    if importlib.util.find_spec("venv") is None or importlib.util.find_spec("ensurepip") is None:
        pytest.skip("this Python has no venv/ensurepip, so no real venv with pip can be built")
    venv = where / ".venv"
    made = subprocess.run(
        [sys.executable, "-m", "venv", str(venv)], capture_output=True, text=True
    )
    if made.returncode != 0 or not (venv / "bin" / "pip").exists():
        pytest.skip(f"`python -m venv` with pip is unavailable here: {made.stderr.strip()}")
    wheels = _probe_wheel(tmp_path / "wheels")
    subprocess.run(
        [
            str(venv / "bin" / "python"),
            "-m",
            "pip",
            "install",
            "-q",
            "--no-index",
            "--find-links",
            str(wheels.parent),
            "athenaeum-probe",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return venv


def test_verify_passes_on_a_real_venv_with_pip(tmp_path: Path) -> None:
    venv = _real_venv(tmp_path, tmp_path / "real")
    pip_line = (venv / "bin" / "pip").read_text().splitlines()[0]
    cli_line = (venv / "bin" / "athenaeum").read_text().splitlines()[0]
    # The layout the quine review predicted (pip via bin/python3.X, the rest
    # via bin/python) -- the check must accept it either way.
    assert pip_line.startswith(f"#!{venv}/bin/python"), pip_line
    assert cli_line == f"#!{venv}/bin/python", cli_line
    rc, err = _verify(venv, "mcp")
    assert rc == 0, err


def test_verify_still_rejects_the_base_interpreter_on_a_real_venv(tmp_path: Path) -> None:
    # Resolving symlinks must not make a script on the BASE python (which
    # lacks this venv's site-packages) count as the venv's interpreter.
    venv = _real_venv(tmp_path, tmp_path / "real")
    base = (venv / "bin" / "python").resolve()
    pip = venv / "bin" / "pip"
    pip.write_text(f"#!{base}\n" + "\n".join(pip.read_text().splitlines()[1:]) + "\n")
    rc, err = _verify(venv, "mcp")
    assert rc != 0
    assert "mixed interpreters" in err and "pip names" in err


def test_verify_passes_on_a_real_venv_with_sh_trampolines(tmp_path: Path) -> None:
    venv = _real_venv(tmp_path, tmp_path / ("with space " + "x" * 120))
    assert (venv / "bin" / "athenaeum").read_text().startswith("#!/bin/sh\n")
    rc, err = _verify(venv, "mcp")
    assert rc == 0, err


def test_guard_aborts_on_a_failed_install_check(tmp_path: Path) -> None:
    # End-to-end on the drift path: the refresh "succeeds" (the install cmd
    # is a no-op) but the venv is left with mixed shebangs -> the guard exits
    # non-zero, names the script, and never stamps.
    repo = _make_repo(tmp_path)
    head = _head(repo)
    py = repo / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text(_FAKE_VENV_PY)
    py.chmod(0o755)
    for name, interp in (("athenaeum", py), ("athenaeum-witness", tmp_path / "elsewhere")):
        sc = repo / ".venv" / "bin" / name
        sc.write_text(f"#!{interp}\n")
        sc.chmod(0o755)
    r = _run(
        [],
        {
            "ATHENAEUM_DEPLOY_DIR": str(repo),
            "ATHENAEUM_GUARD_REF_SHA": head,
            "ATHENAEUM_GUARD_INSTALL_CMD": "true",
            "ATHENAEUM_GUARD_VERIFY_CMD": "",  # empty = the real default check
            "ATHENAEUM_GUARD_STAMP_CMD": "true",
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": "true",
        },
    )
    assert r.returncode != 0
    assert "athenaeum-witness" in r.stderr
    assert "install check failed" in r.stderr
    assert not (repo / "dist" / ".build-sha").exists()


def test_rebuild_runs_the_shared_check_and_keeps_the_old_venv(tmp_path: Path) -> None:
    # The rebuild path runs the SAME check before discarding the old venv: a new venv
    # that installed "fine" but cannot import an extra's module is not swapped in.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    old = _fake_interpreter(tree / ".venv" / "bin" / "python", "3.11")
    before = old.read_text()
    new_py = _fake_interpreter(tmp_path / "py313" / "python3", "3.13")
    r = _rebuild(
        tree, new_py, {"ATHENAEUM_VERIFY_FN": "athenaeum_verify_venv", "FAKE_IMPORT_FAILS": "mcp"}
    )
    assert r.returncode != 0
    assert "deploy-verify: FAIL" in r.stderr
    assert "failed the install check" in r.stderr
    assert old.read_text() == before
    assert not (tree / ".venv.old").exists()  # rolled back, not left parked
    assert not (tree / ".venv.lock").exists()


def test_both_scripts_use_the_one_shared_check() -> None:
    sync = (GUARD.parent / "deploy-sync.sh").read_text()
    guard = GUARD.read_text()
    for text in (sync, guard):
        assert "lib/deploy-verify.sh" in text
        assert "athenaeum_verify_venv" in text
    for name in ("deploy-sync.sh", "deploy-guard.sh"):
        assert "athenaeum_extra_module" not in (GUARD.parent / name).read_text()


# --- athenaeum#3883 quine review 6309246263 -------------------------------------------


def _long_nospace_dir(base: Path) -> Path:
    """A directory whose venv python path is past pip's shebang limit (512 on
    darwin, 127 elsewhere) with no space, so pip writes the UNQUOTED
    `'\'\'\'exec' /path/python` trampoline. Nested so no component exceeds 255."""
    limit = 512 if sys.platform == "darwin" else 127
    d = base
    while len(str(d / ".venv" / "bin" / "python3.99")) <= limit + 16:
        d = d / ("z" * 200)
    return d


def test_verify_passes_on_a_real_venv_at_a_long_path_without_spaces(tmp_path: Path) -> None:
    venv = _real_venv(tmp_path, _long_nospace_dir(tmp_path / "long"))
    line2 = (venv / "bin" / "athenaeum").read_text().splitlines()[1]
    assert line2.startswith(f"'''exec' {venv}/bin/python "), line2  # unquoted form
    pip2 = (venv / "bin" / "pip").read_text().splitlines()[1]
    assert pip2.startswith(f"'''exec' {venv}/bin/python"), pip2  # a dependency script too
    rc, err = _verify(venv, "mcp")
    assert rc == 0, err
    rc, err = _verify(venv, "mcp", bash="/bin/bash")
    assert rc == 0, err


def _trampoline(path: Path, line2: str) -> None:
    path.write_text(f"#!/bin/sh\n{line2}\n' '''\nimport sys\n")
    path.chmod(0o755)


def test_verify_reads_the_unquoted_trampoline_and_rejects_a_stale_one(tmp_path: Path) -> None:
    venv = _fake_install(tmp_path, {})
    py = venv / "bin" / "python"
    for name in (*_ALL_SCRIPTS, "pip"):
        _trampoline(venv / "bin" / name, f"'''exec' {py} \"$0\" \"$@\"")
    rc, err = _verify(venv, "mcp")
    assert rc == 0, err
    # a dependency trampoline on another interpreter is caught, not skipped
    _trampoline(venv / "bin" / "chroma", f"'''exec' {tmp_path / 'other-python'} \"$0\" \"$@\"")
    rc, err = _verify(venv, "dev")
    assert rc != 0 and "mixed interpreters" in err and "chroma" in err


def test_verify_fails_loudly_on_an_unreadable_trampoline(tmp_path: Path) -> None:
    venv = _fake_install(tmp_path, _ALL_SCRIPTS)
    _trampoline(venv / "bin" / "athenaeum", "'''exec' \"unterminated")
    rc, err = _verify(venv, "dev")
    assert rc != 0 and "cannot read the python interpreter" in err


def test_verify_rejects_a_same_directory_python_that_is_a_different_interpreter(
    tmp_path: Path,
) -> None:
    # The athenaeum#3870 in-place re-point leftover: bin/python3.12 in the venv, but a
    # different real interpreter (different file, different bytes) than
    # bin/python. Same directory is not enough.
    venv = _fake_install(tmp_path, _ALL_SCRIPTS)
    real_other = tmp_path / "base312" / "python3.12"
    real_other.parent.mkdir()
    real_other.write_text(_FAKE_VENV_PY + "# 3.12\n")
    real_other.chmod(0o755)
    (venv / "bin" / "python3.12").symlink_to(real_other)
    stale = venv / "bin" / "pip"
    stale.write_text(f"#!{venv}/bin/python3.12\n")
    stale.chmod(0o755)
    rc, err = _verify(venv, "dev")
    assert rc != 0 and "mixed interpreters" in err and "pip" in err


def test_verify_requires_the_interpreter_to_be_the_venvs_own(tmp_path: Path) -> None:
    # Every script agrees, on a python OUTSIDE the venv: still a failure, even
    # with no mapped extras to import-check.
    outside = str(tmp_path / "other-python")
    venv = _fake_install(tmp_path, {name: outside for name in _ALL_SCRIPTS})
    rc, err = _verify(venv, "dev")
    assert rc != 0 and "not in" in err


def test_verify_imports_are_isolated_from_the_cwd(tmp_path: Path) -> None:
    # Pins -I: a `chromadb.py` in the cwd must not satisfy the import check
    # for a venv that does not have chromadb installed.
    venv = _real_venv(tmp_path, tmp_path / "real")
    cwd = tmp_path / "checkout"
    cwd.mkdir()
    (cwd / "chromadb.py").write_text("")
    rc, err = _verify(venv, "vector", cwd=cwd)
    assert rc != 0 and "module 'chromadb'" in err


def _mixed_keep_repo(tmp_path: Path) -> tuple[Path, Path]:
    """A deploy checkout whose venv keeps its interpreter (plan keep) but whose
    pip names another python: the live-deploy shape (athenaeum#3883 review)."""
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    base = _fake_interpreter(tmp_path / "base313" / "python3.13", "3.13")
    venv = repo / ".venv"
    cli = venv / "bin" / "athenaeum"
    cli.write_text(f"#!{venv}/bin/python\n")
    cli.chmod(0o755)
    pip = venv / "bin" / "pip"
    pip.write_text(f"#!{tmp_path}/elsewhere/python3.15\n")
    pip.chmod(0o755)
    return repo, base


def test_guard_escalates_a_failed_check_on_keep_to_one_rebuild(tmp_path: Path) -> None:
    repo, base = _mixed_keep_repo(tmp_path)
    env = {**_guard_env(repo, base), "ATHENAEUM_GUARD_VERIFY_CMD": "", "FAKE_BASE": str(base)}
    del env["ATHENAEUM_GUARD_PYTHON"]  # plan keep: the venv's own interpreter
    del env["ATHENAEUM_VERIFY_FN"]  # the rebuild runs the real check too
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "mixed interpreters" in r.stderr  # the first check failed
    assert f"rebuilding {repo}/.venv once on {base}" in r.stderr
    assert "install check passes" in r.stderr
    venv = repo / ".venv"
    assert not (venv / "marker").exists()  # a new venv
    assert (venv / "bin" / "pip").read_text().startswith(f"#!{venv}/bin/python")
    assert not (repo / ".venv.old").exists() and not (repo / ".venv.lock").exists()
    assert "re-run the guard" not in r.stderr


def test_guard_escalation_that_fails_restores_and_names_a_runnable_recovery(
    tmp_path: Path,
) -> None:
    repo, base = _mixed_keep_repo(tmp_path)
    env = {**_guard_env(repo, base), "ATHENAEUM_GUARD_VERIFY_CMD": "", "FAKE_BASE": str(base)}
    del env["ATHENAEUM_GUARD_PYTHON"]
    env["ATHENAEUM_VERIFY_FN"] = "false"  # the rebuild's own check fails
    r = _run([], env)
    assert r.returncode != 0
    assert "failed too; the previous .venv was put back" in r.stderr
    assert "mv .venv .venv.bak" in r.stderr and "-m venv .venv" in r.stderr
    assert "re-run the guard" not in r.stderr
    assert "athenaeum_venv_rebuild" not in r.stderr.split("Recovery:")[-1]
    assert (repo / ".venv" / "marker").read_text() == "old\n"  # original back


def test_sync_escalates_a_failed_check_to_one_rebuild(tmp_path: Path) -> None:
    repo, base = _mixed_keep_repo(tmp_path)
    env = _plain_sync_env(repo, FAKE_BASE=str(base))
    del env["ATHENAEUM_SYNC_VERIFY_CMD"]  # the real check
    sync = _run_sync(env)
    assert sync.returncode == 0, sync.stderr
    assert "mixed interpreters" in sync.stderr
    assert f"rebuilding {repo}/.venv once on {base}" in sync.stderr
    venv = repo / ".venv"
    assert (venv / "bin" / "pip").read_text().startswith(f"#!{venv}/bin/python")
    assert not (repo / ".venv.lock").exists()


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="no /bin/bash on this host")
def test_verify_suite_shapes_under_bin_bash(tmp_path: Path) -> None:
    # Production launchd runs /bin/bash (3.2 on macOS): the check's parsing must
    # hold there, not only under whatever bash is first on PATH.
    venv = _fake_install(tmp_path, _ALL_SCRIPTS)
    assert _verify(venv, "mcp", bash="/bin/bash")[0] == 0
    _trampoline(venv / "bin" / "athenaeum", f"'''exec' {venv}/bin/python \"$0\" \"$@\"")
    assert _verify(venv, "mcp", bash="/bin/bash")[0] == 0
    (venv / "bin" / "chroma").write_text(f"#!{tmp_path}/other-python\n")
    rc, err = _verify(venv, "dev", bash="/bin/bash")
    assert rc != 0 and "chroma" in err


# --- athenaeum#3880 quine review 6309626798 -------------------------------------------


@pytest.mark.parametrize(
    "sync_locale",
    [
        {"LC_ALL": "en_GB.UTF-8"},
        {"TZ": "UTC"},
        {"LC_ALL": "fr_FR.UTF-8", "TZ": "Asia/Tokyo"},
    ],
    ids=["en_GB", "TZ-UTC", "fr_FR-Tokyo"],
)
def test_a_live_holder_stays_live_under_another_locale_or_time_zone(
    tmp_path: Path, sync_locale: dict[str, str]
) -> None:
    # The lock records each holder's `ps` start time. A sync run under a
    # different LC_ALL/TZ than the rebuild that recorded it must still read the
    # live rebuild as live, not as a reused PID: no stale clear, no restore.
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    new_py = _fake_interpreter(tmp_path / "py314" / "python3", "3.14")
    hold = tmp_path / "release-pip"
    env = child_environ({
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ATHENAEUM_") and k not in ("LC_ALL", "LANG", "TZ")
    })
    env.update(
        {
            "ATHENAEUM_GUARD_FETCH": "0",
            **_guard_env(repo, new_py),
            "FAKE_PIP_HOLD": str(hold),
            "FAKE_PIP_FAIL": "1",
        }
    )
    guard = subprocess.Popen(
        ["bash", str(GUARD)],
        env=child_environ(env),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for(Path(f"{hold}.started"), guard)  # type: ignore[arg-type]
        sync = _run_sync(_plain_sync_env(repo, **sync_locale))
        assert sync.returncode != 0
        assert "locked by another deploy run" in sync.stderr, sync.stderr
        assert "removing stale" not in sync.stderr
        assert (repo / ".venv.old" / "marker").exists()
    finally:
        hold.touch()
        guard.wait(timeout=60)
    assert (repo / ".venv" / "marker").read_text() == "old\n"


def _record_lock_cmd(rec: Path) -> str:
    return f'if [ -f .venv.lock/pid ]; then echo held; else echo free; fi > "{rec}"'


def test_guard_drift_path_runs_under_the_lock(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    rec = tmp_path / "lock-during-install"
    r = _run(
        [],
        {
            "ATHENAEUM_DEPLOY_DIR": str(repo),
            "ATHENAEUM_GUARD_REF_SHA": _head(repo),  # HEAD at ref, unstamped: drift
            "ATHENAEUM_GUARD_INSTALL_CMD": _record_lock_cmd(rec),
            "ATHENAEUM_GUARD_STAMP_CMD": "true",
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": "true",
        },
    )
    assert r.returncode == 0, r.stderr
    assert rec.read_text() == "held\n"
    assert not (repo / ".venv.lock").exists()  # released afterwards


def test_guard_in_sync_metadata_refresh_runs_under_the_lock(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    head = _head(repo)
    (repo / "dist").mkdir()
    (repo / "dist" / ".build-sha").write_text(head + "\n")  # in sync
    seen = tmp_path / "version-checked"
    rec = tmp_path / "lock-during-refresh"
    r = _run(
        [],
        {
            "ATHENAEUM_DEPLOY_DIR": str(repo),
            "ATHENAEUM_GUARD_REF_SHA": head,
            # drifted metadata on the first check (rc 10), fixed afterwards
            "ATHENAEUM_GUARD_VERSION_CHECK_CMD": (
                f'if [ -e "{seen}" ]; then exit 0; fi; : > "{seen}"; exit 10'
            ),
            "ATHENAEUM_GUARD_METADATA_REFRESH_CMD": _record_lock_cmd(rec),
        },
    )
    assert r.returncode == 0, r.stderr
    assert "in-sync" in r.stderr
    assert rec.read_text() == "held\n"
    assert not (repo / ".venv.lock").exists()


def test_sync_pip_is_a_recorded_worker_of_the_lock(tmp_path: Path) -> None:
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    log = tmp_path / "lock-during-pip"
    sync = _run_sync(_plain_sync_env(repo, FAKE_PIP_LOCK_LOG=str(log)))
    assert sync.returncode == 0, sync.stderr
    lines = log.read_text().split()
    self_pid = next(x for x in lines if x.startswith("self=")).split("=", 1)[1]
    assert "pid" in lines  # the sync script's own record
    assert f"w.{self_pid}" in lines  # the pip process itself


def _shim(dir_: Path, name: str, body: str) -> None:
    dir_.mkdir(exist_ok=True)
    f = dir_ / name
    f.write_text("#!/bin/sh\n" + body)
    f.chmod(0o755)


def _restore_parked_with_path(tree: Path, shims: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_BASH, "-c", f'. "{GUARD}"; athenaeum_venv_restore_parked "{tree}"'],
        capture_output=True,
        text=True,
        env=child_environ({**os.environ, "PATH": f"{shims}:{os.environ.get('PATH', '')}"}),
    )


def test_eperm_from_kill_counts_as_alive(tmp_path: Path) -> None:
    # Without a usable `ps`, liveness falls back to kill -0; a live process of
    # another user (pid 1) answers EPERM and must read as alive.
    if os.geteuid() == 0:
        pytest.skip("root can signal pid 1, so kill -0 never answers EPERM")
    tree = _mid_rebuild_tree(tmp_path)
    (tree / ".venv.lock").mkdir()
    (tree / ".venv.lock" / "pid").write_text("1\n\ntok\n")
    shims = tmp_path / "shims"
    _shim(shims, "ps", "exit 1\n")
    r = _restore_parked_with_path(tree, shims)
    assert r.returncode == 75, r.stderr
    assert (tree / ".venv" / "partial").exists()


def test_stale_clear_is_a_rename_and_losing_it_reads_busy(tmp_path: Path) -> None:
    # A stale lock is renamed away (atomic: one contender wins), never rm'd in
    # place. When the rename loses (another run moved it first), this run must
    # read busy and touch nothing.
    tree = _mid_rebuild_tree(tmp_path)
    (tree / ".venv.lock").mkdir()
    (tree / ".venv.lock" / "pid").write_text(f"{_dead_pid()}\n\ntok\n")
    shims = tmp_path / "shims"
    _shim(
        shims,
        "mv",
        'case "$1" in *.venv.lock) exit 1 ;; esac\nexec /bin/mv "$@"\n',
    )
    r = _restore_parked_with_path(tree, shims)
    assert r.returncode == 75, r.stderr
    assert (tree / ".venv" / "partial").exists()
    assert (tree / ".venv.old" / "marker").exists()


def test_guard_busy_abort_is_an_escalated_alert(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / ".venv.old").mkdir()
    holder = subprocess.Popen(["sleep", "60"])
    logdir = tmp_path / "log"
    try:
        (repo / ".venv.lock").mkdir()
        (repo / ".venv.lock" / "pid").write_text(f"{holder.pid}\n")
        r = _run(
            [],
            {
                "ATHENAEUM_DEPLOY_DIR": str(repo),
                "ATHENAEUM_GUARD_REF_SHA": _head(repo),
                "ATHENAEUM_GUARD_LOG_DIR": str(logdir),
            },
        )
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode != 0
    assert "deploy-guard: ABORT" in r.stderr
    entries = "".join(p.read_text() for p in logdir.glob("*.jsonl"))
    assert '"escalation":true' in entries and "locked by another deploy run" in entries


def test_runner_survives_set_e_when_ps_cannot_see_the_child(tmp_path: Path) -> None:
    # deploy-sync runs under `set -euo pipefail`. On Linux a short pip can exit
    # (and be reaped) before its start time is read, so `ps -p` fails; that
    # must not abort the runner before it waits and drops the child's record.
    # A failing `ps` shim makes the race deterministic on any platform.
    tree = tmp_path / "tree"
    (tree / ".venv.lock").mkdir(parents=True)
    (tree / ".venv.lock" / "pid").write_text("1\n\ntok\n")
    shims = tmp_path / "shims"
    _shim(shims, "ps", "exit 1\n")
    r = subprocess.run(
        [
            _BASH,
            "-c",
            # top level, not under `||`, so errexit is live inside the runner
            f'. "{GUARD}"; set -euo pipefail; '
            f'athenaeum_venv_run_registered "{tree}" sh -c "exit 3"',
        ],
        capture_output=True,
        text=True,
        env=child_environ({**os.environ, "PATH": f"{shims}:{os.environ.get('PATH', '')}"}),
    )
    assert r.returncode == 3, r.stderr  # the command's status, from wait
    assert not list((tree / ".venv.lock").glob("w.*"))  # the record was dropped


# --- athenaeum#3885: the non-blocking review findings ------------------------------
# Every test below was proved by mutation: the behaviour it names was removed
# from the script and the test went red (see the PR for the mutation list).


def test_verify_runs_the_cli_and_fails_when_it_does_not(tmp_path: Path) -> None:
    # Check 3: `athenaeum --version` must run. Everything else about this venv is
    # healthy (one interpreter, no extras to import), so only the CLI probe can
    # fail it.
    venv = _fake_install(tmp_path, _ALL_SCRIPTS)
    assert _verify(venv, "dev")[0] == 0
    py = venv / "bin" / "python"
    # a CLI that fails on --version (the script is run as `python <script> --version`)
    py.write_text('#!/bin/sh\n[ "$2" = "--version" ] && exit 1\nexit 0\n')
    rc, err = _verify(venv, "dev")
    assert rc != 0 and "--version' did not run" in err
    # and a venv whose CLI is not executable at all
    py.write_text(_FAKE_VENV_PY)
    (venv / "bin" / "athenaeum").chmod(0o644)
    rc, err = _verify(venv, "dev")
    assert rc != 0 and "athenaeum is missing or not executable" in err


def test_verify_fails_loudly_on_an_unreadable_dependency_trampoline(tmp_path: Path) -> None:
    # The athenaeum scripts are fine; a DEPENDENCY's `#!/bin/sh` exec line cannot
    # be read. It must fail by name, not read as `/bin/sh` and be skipped as "not
    # a python script".
    venv = _fake_install(tmp_path, _ALL_SCRIPTS)
    _trampoline(venv / "bin" / "chroma", "'''exec' \"unterminated")
    rc, err = _verify(venv, "dev")
    assert rc != 0
    assert "cannot read the python interpreter from chroma's #!/bin/sh exec line" in err


def test_guard_escalates_a_failed_check_on_a_fresh_plan_to_one_rebuild(tmp_path: Path) -> None:
    # Plan `fresh` (no .venv yet): the install check fails once, the guard
    # rebuilds once on the interpreter it just chose, and the check then passes.
    repo, _old = _guard_rebuild_repo(tmp_path, "3.13")
    shutil.rmtree(repo / ".venv")
    py = _fake_interpreter(tmp_path / "py313" / "python3", "3.13")
    seen = tmp_path / "check-ran"
    env = {
        **_guard_env(repo, py),
        "ATHENAEUM_GUARD_VERIFY_CMD": f'if [ -e "{seen}" ]; then exit 0; fi; : > "{seen}"; exit 1',
    }
    r = _run([], env)
    assert r.returncode == 0, r.stderr
    assert "install check failed after the fresh refresh" in r.stderr
    assert f"rebuilding {repo}/.venv once on {py}" in r.stderr
    assert "install check passes" in r.stderr
    assert (repo / ".venv" / "bin" / "python").exists()
    assert not (repo / ".venv.old").exists() and not (repo / ".venv.lock").exists()


def _base_python(tree: Path, env_extra: dict[str, str]) -> tuple[int, str]:
    r = subprocess.run(
        [_BASH, "-c", f'. "{GUARD}"; athenaeum_venv_base_python "{tree}"'],
        capture_output=True,
        text=True,
        env=child_environ({**os.environ, **env_extra}),
    )
    return r.returncode, r.stdout


def test_base_python_refuses_an_interpreter_inside_the_venv(tmp_path: Path) -> None:
    tree = _tree_with_floor(tmp_path, ">=3.13")
    vpy = _fake_interpreter(tree / ".venv" / "bin" / "python", "3.13")
    outside = _fake_interpreter(tmp_path / "base" / "python3.13", "3.13")
    # control: a base interpreter outside the venv is returned
    assert _base_python(tree, {"FAKE_BASE": str(outside)}) == (0, str(outside))
    # sys._base_executable points back into the venv: nothing a rebuild could use
    inside = _fake_interpreter(tree / ".venv" / "bin" / "python3.13", "3.13")
    assert _base_python(tree, {"FAKE_BASE": str(inside)}) == (1, "")
    # no usable sys._base_executable and bin/python a regular file in the venv
    # (its own resolved target is inside the venv)
    assert vpy.exists() and _base_python(tree, {"FAKE_BASE": ""}) == (1, "")
    # a symlink out to the base install is the normal venv shape
    vpy.unlink()
    vpy.symlink_to(outside)
    assert _base_python(tree, {"FAKE_BASE": ""}) == (0, str(outside))


def test_guard_busy_at_the_lock_after_the_restore_is_an_escalated_alert(tmp_path: Path) -> None:
    # The SECOND busy branch of _dg_sync: nothing is parked and no lock exists at
    # the restore, then a live run takes the lock before the guard does (the
    # config check stands in for the window), so the guard's own acquire reads
    # busy. It must raise the same escalated alert as the restore's busy branch.
    holder = subprocess.Popen(["sleep", "60"])
    try:
        repo = _make_repo(tmp_path)
        logdir = tmp_path / "log"
        take_lock = f"mkdir .venv.lock && echo {holder.pid} > .venv.lock/pid"
        env, c1, _c2 = _drift_env(
            repo,
            {"ATHENAEUM_GUARD_CONFIG_CHECK_CMD": take_lock, "ATHENAEUM_GUARD_LOG_DIR": str(logdir)},
        )
        r = _run([], env)
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode != 0
    assert f"held by live pid {holder.pid}" in r.stderr
    assert "deploy-guard: ABORT" in r.stderr
    assert _head(repo) == c1  # busy before any git change
    entries = "".join(p.read_text() for p in logdir.glob("*.jsonl"))
    assert '"escalation":true' in entries and "locked by another deploy run" in entries


def test_guard_busy_at_the_in_sync_metadata_refresh_is_an_escalated_alert(
    tmp_path: Path,
) -> None:
    # The busy branch of _dg_reconcile_metadata on the in-sync path: the version
    # check reports drift (rc 10) and, standing in for the race window, a live
    # run takes the lock before the refresh acquires it. The guard must raise
    # the escalated busy alert, not a plain message (athenaeum#3885).
    holder = subprocess.Popen(["sleep", "60"])
    try:
        repo = _make_repo(tmp_path)
        head = _head(repo)
        (repo / "dist").mkdir()
        (repo / "dist" / ".build-sha").write_text(head + "\n")  # in sync
        logdir = tmp_path / "log"
        refreshed = tmp_path / "refreshed"
        r = _run(
            [],
            {
                "ATHENAEUM_DEPLOY_DIR": str(repo),
                "ATHENAEUM_GUARD_REF_SHA": head,
                "ATHENAEUM_GUARD_LOG_DIR": str(logdir),
                "ATHENAEUM_GUARD_VERSION_CHECK_CMD": (
                    f"mkdir .venv.lock && echo {holder.pid} > .venv.lock/pid; exit 10"
                ),
                "ATHENAEUM_GUARD_METADATA_REFRESH_CMD": f': > "{refreshed}"',
            },
        )
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode != 0
    assert "locked by another deploy run" in r.stderr
    assert not refreshed.exists()  # the refresh never ran under someone else's lock
    entries = "".join(p.read_text() for p in logdir.glob("*.jsonl"))
    assert '"escalation":true' in entries and "locked by another deploy run" in entries


def _under_set_e(body: str, shims: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_BASH, "-c", f'. "{GUARD}"; set -euo pipefail; {body}'],
        capture_output=True,
        text=True,
        env=child_environ({**os.environ, "PATH": f"{shims}:{os.environ.get('PATH', '')}"}),
    )


def test_proc_start_exits_zero_when_ps_fails(tmp_path: Path) -> None:
    # Fix 1 of the Linux race, alone: `_athenaeum_proc_start` itself exits 0
    # when `ps` cannot see the process (its documented contract). Called bare,
    # under errexit, so a nonzero status would abort the script. (Every
    # existing call site wraps it in `$( )` or `||`, which swallow a failure, so
    # only the bare call can tell the two apart.)
    shims = tmp_path / "shims"
    _shim(shims, "ps", "exit 1\n")
    r = _under_set_e("_athenaeum_proc_start 1; echo survived", shims)
    assert r.returncode == 0 and "survived" in r.stdout, r.stderr


def test_lock_add_worker_returns_zero_when_the_record_cannot_be_written(tmp_path: Path) -> None:
    # Fix 2 of the Linux race, alone: `_athenaeum_lock_add_worker` never fails,
    # whatever happens to the record write (here the record path is a directory,
    # so the redirect fails on any platform and uid).
    tree = tmp_path / "tree"
    (tree / ".venv.lock" / "w.12345").mkdir(parents=True)
    r = _under_set_e(f'_athenaeum_lock_add_worker "{tree}" 12345; echo survived', tmp_path)
    assert r.returncode == 0 and "survived" in r.stdout, r.stderr


def test_eval_registered_subshell_keeps_the_lock_live_when_its_caller_dies(
    tmp_path: Path,
) -> None:
    # The caller (the lock's owner) is killed alone while the eval'd command
    # runs. The eval subshell's own record must keep the lock live, so a second
    # run reads busy rather than clearing it as stale.
    import signal

    tree = tmp_path / "tree"
    tree.mkdir()
    release = tmp_path / "release"
    started = tmp_path / "started"
    cmd = f': > "{started}"; while [ ! -e "{release}" ]; do sleep 0.05; done'
    proc = subprocess.Popen(
        [
            _BASH,
            "-c",
            f'. "{GUARD}"; athenaeum_venv_with_lock "{tree}" '
            f"athenaeum_venv_eval_registered \"{tree}\" '{cmd}'",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    lock = tree / ".venv.lock"
    try:
        _wait_for(started, proc)  # type: ignore[arg-type]
        assert _poll(lambda: bool(_live_records(lock))), "the eval subshell was not recorded"
        os.kill(proc.pid, signal.SIGKILL)  # the owner dies; its record is now dead
        proc.wait(timeout=30)
        r = subprocess.run(
            [_BASH, "-c", f'. "{GUARD}"; athenaeum_venv_lock_acquire "{tree}"'],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 75, r.stderr
        assert "removing stale" not in r.stderr
    finally:
        release.touch()
        assert _poll(lambda: not _live_records(lock)), "the subshell did not finish"


def test_rebuild_inside_a_held_lock_joins_as_a_recorded_worker_not_the_owner(
    tmp_path: Path,
) -> None:
    # Called under a lock its caller holds (the guard's shape), the rebuild joins
    # as a recorded WORKER: it is on the lock while it runs, and when it ends the
    # caller's own owner record is still the one on the lock.
    tree = _tree_with_floor(tmp_path, ">=3.13")
    _fake_interpreter(tree / ".venv" / "bin" / "python", "3.11")
    new_py = _fake_interpreter(tmp_path / "py313" / "python3", "3.13")
    log = tmp_path / "lock-during-pip"
    body = (
        f'cd "{tree}" && athenaeum_venv_rebuild "{new_py}" mcp -q -e . || exit 9; '
        f'echo "owner=$(sed -n 1p .venv.lock/pid) outer=$$"; ls .venv.lock'
    )
    script = (
        f'. "{GUARD}"; export ATHENAEUM_VERIFY_FN=true FAKE_PIP_LOCK_LOG="{log}"; '
        f"_inner() {{ {body}; }}; "
        f'athenaeum_venv_with_lock "{tree}" _inner'
    )
    r = subprocess.run([_BASH, "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.split()
    owner = next(x for x in lines if x.startswith("owner=")).split("=", 1)[1]
    outer = next(x for x in lines if x.startswith("outer=")).split("=", 1)[1]
    assert owner == outer  # still the caller's record after the rebuild ended
    assert "pid" in lines and not [x for x in lines if x.startswith("w.")]  # workers dropped
    during = log.read_text().split()
    pip_pid = next(x for x in during if x.startswith("self=")).split("=", 1)[1]
    workers = [x for x in during if x.startswith("w.")]
    assert f"w.{pip_pid}" in workers
    assert len(workers) == 2, during  # the rebuild subshell itself, and its pip
    assert not (tree / ".venv.lock").exists()  # released by the caller at the end
