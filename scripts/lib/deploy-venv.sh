#!/usr/bin/env bash
# deploy-venv.sh -- shared deploy-venv interpreter policy and rebuild
# (athenaeum#3870).
#
# Sourced by scripts/deploy-guard.sh and scripts/deploy-sync.sh (after
# lib/deploy-verify.sh) so the two cannot drift apart. The policy, in one place:
#
#   * KEEP the interpreter the venv was built with. A newer Python appearing
#     on PATH is not a reason to switch (a venv re-pointed in place at a
#     Python that cannot install the extras ends up with console scripts on an
#     interpreter that lacks them).
#   * Switch only when the venv's own interpreter no longer satisfies
#     requires-python (or is unusable), and then by PARK-THEN-BUILD-IN-PLACE:
#     park the old venv as `.venv.old`, create the new one directly as `.venv`,
#     install the extras into it, check it, and remove `.venv.old` only after
#     that. Any failure removes the new `.venv` and restores the old one. (The
#     new venv is built at its final path, never renamed, because a venv's
#     console-script shebangs and activate scripts embed the path it was
#     built at.) An interrupted run is undone by athenaeum_venv_restore_parked.
#   * A rebuild holds `.venv.lock` (a directory recording the holder's PID)
#     for its whole run. Recovery never touches `.venv`/`.venv.old` while a
#     live process holds that lock, so a deploy-sync run during a guard
#     rebuild cannot mistake the half-built `.venv` for a dead run's leftovers.
#   * Never run `-m venv` over an existing venv, with or without `--clear`: a
#     venv is only ever created into a directory that does not exist yet.
#   * Install through `<venv>/bin/python -m pip`, never `bin/pip`.
#
# Only bash builtins plus sed/tr/head are used on the decision path, so a test
# can own PATH completely (see tests/test_deploy_guard.py).

# The `>=MAJ.MIN` floor declared by <dir>/pyproject.toml's requires-python.
# Echoes "MAJ.MIN"; non-zero when there is no readable/parseable constraint.
athenaeum_requires_python_floor() {
  local pyproject="$1/pyproject.toml" spec floor
  [ -f "$pyproject" ] || return 1
  # The raw requires-python value, e.g. ">=3.13" or ">=3.13,<4.0".
  spec="$(sed -n 's/^[[:space:]]*requires-python[[:space:]]*=[[:space:]]*["'"'"']\([^"'"'"']*\)["'"'"'].*/\1/p' \
    "$pyproject" | head -1)"
  [ -n "$spec" ] || return 1
  # The `>=` clause, normalized to MAJ.MIN (a bare `>=3` floor means 3.0).
  floor="$(printf '%s' "$spec" | tr ',' '\n' \
    | sed -n 's/^[[:space:]]*>=[[:space:]]*\([0-9][0-9]*\)\.\([0-9][0-9]*\).*/\1.\2/p' | head -1)"
  if [ -z "$floor" ]; then
    floor="$(printf '%s' "$spec" | tr ',' '\n' \
      | sed -n 's/^[[:space:]]*>=[[:space:]]*\([0-9][0-9]*\)[[:space:]]*$/\1.0/p' | head -1)"
  fi
  [ -n "$floor" ] || return 1
  printf '%s' "$floor"
}

# An interpreter's own MAJ.MIN, asked of the interpreter itself rather than
# inferred from its name.
athenaeum_python_version() {
  "$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null
}

# True when interpreter $1 is at or above the MAJ.MIN floor $2.
athenaeum_python_satisfies() {
  local got rmaj rmin gmaj gmin
  got="$(athenaeum_python_version "$1")" || return 1
  case "$got" in [0-9]*.[0-9]*) ;; *) return 1 ;; esac
  rmaj="${2%%.*}"; rmin="${2#*.}"
  gmaj="${got%%.*}"; gmin="${got#*.}"
  [ "$gmaj" -gt "$rmaj" ] && return 0
  [ "$gmaj" -eq "$rmaj" ] && [ "$gmin" -ge "$rmin" ]
}

# What a refresh of <dir>/.venv must do about the interpreter. Echoes one of:
#   fresh    no .venv yet: create it (into a directory that does not exist)
#   keep     the venv's own interpreter is fine: install into it, nothing else
#   rebuild  the venv exists but its interpreter is unusable, no longer meets
#            requires-python, or differs from the explicitly forced one
#            ($2, optional absolute interpreter path): park the old venv as
#            .venv.old and build the new one in place (athenaeum_venv_rebuild)
athenaeum_venv_plan() {
  local dir="${1:-.}" forced="${2:-}" floor vpy="$1/.venv/bin/python"
  if [ ! -e "$dir/.venv" ]; then
    printf 'fresh'
    return 0
  fi
  if [ ! -x "$vpy" ]; then
    printf 'rebuild'
    return 0
  fi
  floor="$(athenaeum_requires_python_floor "$dir")" || floor=""
  if [ -n "$floor" ] && ! athenaeum_python_satisfies "$vpy" "$floor"; then
    printf 'rebuild'
    return 0
  fi
  if [ -n "$forced" ] \
    && [ "$(athenaeum_python_version "$vpy")" != "$(athenaeum_python_version "$forced")" ]; then
    printf 'rebuild'
    return 0
  fi
  printf 'keep'
}

# Exit status for "another live process holds the venv lock" (EX_TEMPFAIL).
ATHENAEUM_VENV_BUSY=75

# The venv lock: `<dir>/.venv.lock`, a directory created with mkdir (atomic and
# portable; macOS ships no flock). It holds RECORDS of the processes doing the
# work, each with the process's start time so a reused PID never reads as the
# holder:
#   pid        the acquiring shell: its PID, start time and a run token
#   w.<pid>    a worker of that run: a subshell that joined it, or a pip/venv
#              child started by athenaeum_venv_run_registered
# The lock is LIVE while any record names a live process, so killing only the
# top-level deploy script leaves the lock held by the rebuild and pip it
# started, and no other run touches `.venv` or `.venv.old` under them.
# (deploy-sync.sh drops its own record from an EXIT trap; the guard sets no
# trap, so a killed guard's dead owner record stays until the workers end and
# the next run clears the lock as stale.) Accepted race: clearing a stale lock
# renames it first, but a run that read it as stale just before another run
# cleared it and took a fresh one can rename that fresh lock; this needs two
# runs to judge the same stale lock within the same instant. Also accepted
# (athenaeum#3885): how the caller signals a timed-out guard (its PID alone, or
# its process group) is not decided here, and both are safe: a PID-only signal
# leaves the rebuild and its pip running as recorded workers that keep the lock
# live; a group signal reaches the rebuild's TERM/INT/HUP traps, which stop the
# step and drop its record, and the next run restores the parked `.venv.old`.
# A lock with no live record is a crashed
# run's and is cleared. A lock directory with no record at all is treated as
# live for one minute (its owner may be between mkdir and the record write).
#
# athenaeum_venv_lock_acquire <dir> returns:
#   0   acquired now; this process is the owner
#   2   this same process already owns it (a no-op; release is a no-op too)
#   3   a subshell of the owning run: joined as a worker (release drops it)
#   75  held by another live run: nothing touched, the holder PID and the
#       manual remedy on stderr
#   1   could not create it
# Run identity is a token in an unexported shell variable, which `( ... )`
# subshells inherit and other processes do not.

# This shell's own PID, also inside a `( ... )` subshell. bash 3.2 (macOS
# /bin/bash) has no BASHPID; `exec` makes sh a direct child of this shell.
# Sets _AV_SELF (call it directly, never inside $(...)).
_athenaeum_self_pid() {
  _AV_SELF="${BASHPID:-}"
  [ -n "$_AV_SELF" ] || _AV_SELF="$(exec sh -c 'echo $PPID')"
}

# A process's start time as `ps` reports it, normalised; empty when unknown.
# `ps` formats lstart in the caller's locale and time zone, so it always runs
# under LC_ALL=C TZ=UTC here: the run that records a start time and a later
# run that compares it (under any LANG/LC_ALL/TZ, or after the machine's time
# zone changed) see the same text for the same process.
# Always exits 0 (empty output for an unknown or already-exited PID): the
# deploy scripts run under `set -euo pipefail`, where a failing `ps` inside a
# record write would otherwise abort the caller mid-install.
_athenaeum_proc_start() {
  local out
  out="$(LC_ALL=C LANG=C TZ=UTC ps -o lstart= -p "$1" 2>/dev/null)" || out=""
  printf '%s\n' "$out" | head -1 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//'
}

# True when PID $1 is alive and (when $2 is non-empty) still the process that
# started at $2. Without a usable `ps`, falls back to kill -0, where EPERM (a
# live process of another user) counts as alive. Accepted residual
# (athenaeum#3885): with no `ps` a reused PID cannot be told from the holder, so
# a dead run's lock can read busy; that only delays a deploy, and the busy
# message names the `rm -rf` remedy. `ps` ships on every supported host.
_athenaeum_pid_alive() {
  local now
  case "$1" in '' | *[!0-9]*) return 1 ;; esac
  now="$(_athenaeum_proc_start "$1")"
  if [ -n "$now" ]; then
    [ -z "$2" ] || [ "$now" = "$2" ]
    return
  fi
  kill -0 "$1" 2>/dev/null && return 0
  case "$(kill -0 "$1" 2>&1)" in *ermit*) return 0 ;; esac
  return 1
}

# Echo the first live PID recorded in lock dir $1; non-zero when none.
_athenaeum_lock_live_pid() {
  local lock="$1" rec pid start
  if [ -f "$lock/pid" ]; then
    pid="$(sed -n 1p "$lock/pid" 2>/dev/null)"
    start="$(sed -n 2p "$lock/pid" 2>/dev/null)"
    _athenaeum_pid_alive "$pid" "$start" && { printf '%s' "$pid"; return 0; }
  fi
  for rec in "$lock"/w.*; do
    [ -f "$rec" ] || continue
    pid="${rec##*/w.}"
    start="$(sed -n 1p "$rec" 2>/dev/null)"
    _athenaeum_pid_alive "$pid" "$start" && { printf '%s' "$pid"; return 0; }
  done
  return 1
}

# True when lock dir $1 holds no record at all.
_athenaeum_lock_empty() {
  local rec
  [ -f "$1/pid" ] && return 1
  for rec in "$1"/w.*; do [ -f "$rec" ] && return 1; done
  return 0
}

_athenaeum_lock_busy_msg() {
  echo "deploy-venv: ${2}/.venv.lock is held by live pid ${1} (a venv rebuild or reinstall is running); leaving ${2}/.venv alone. Retry after it finishes. If pid ${1} is not a deploy run: rm -rf ${2}/.venv.lock" >&2
}

athenaeum_venv_lock_acquire() {
  local dir="${1:-.}" lock owner tok live moved start
  lock="${1:-.}/.venv.lock"
  _athenaeum_self_pid
  if mkdir "$lock" 2>/dev/null; then
    _athenaeum_lock_write_owner "$lock"
    return 0
  fi
  [ -d "$lock" ] || return 1
  owner="$(sed -n 1p "$lock/pid" 2>/dev/null)"
  tok="$(sed -n 3p "$lock/pid" 2>/dev/null)"
  if [ -n "$tok" ] && [ "$tok" = "${_AV_LOCK_TOKEN:-}" ]; then
    [ "$owner" = "$_AV_SELF" ] && return 2
    _athenaeum_lock_add_worker "$dir" "$_AV_SELF"
    return 3
  fi
  if live="$(_athenaeum_lock_live_pid "$lock")"; then
    _athenaeum_lock_busy_msg "$live" "$dir"
    return "$ATHENAEUM_VENV_BUSY"
  fi
  if _athenaeum_lock_empty "$lock" \
    && [ -z "$(find "$lock" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
    echo "deploy-venv: ${lock} is being taken by another run; leaving ${dir}/.venv alone. If no deploy is running: rm -rf ${lock}" >&2
    return "$ATHENAEUM_VENV_BUSY"
  fi
  echo "deploy-venv: removing stale ${lock} (no recorded process is running)" >&2
  # Rename first (atomic: one contender wins), then take it with ONE mkdir; a
  # contender that loses either step reads as busy, never as the owner.
  moved="${lock}.stale.${_AV_SELF}.${RANDOM}"
  mv "$lock" "$moved" 2>/dev/null || {
    echo "deploy-venv: another run is clearing ${lock}; leaving ${dir}/.venv alone" >&2
    return "$ATHENAEUM_VENV_BUSY"
  }
  rm -rf "$moved"
  if mkdir "$lock" 2>/dev/null; then
    _athenaeum_lock_write_owner "$lock"
    return 0
  fi
  echo "deploy-venv: another run took ${lock}; leaving ${dir}/.venv alone" >&2
  return "$ATHENAEUM_VENV_BUSY"
}

_athenaeum_lock_write_owner() {
  local start
  start="$(_athenaeum_proc_start "$_AV_SELF")"
  _AV_LOCK_TOKEN="${_AV_SELF}.${RANDOM}${RANDOM}"
  printf '%s\n%s\n%s\n' "$_AV_SELF" "$start" "$_AV_LOCK_TOKEN" >"$1/pid"
}

# Record PID $2 as a worker of the run holding <dir>'s lock (no-op without one).
_athenaeum_lock_add_worker() {
  [ -d "$1/.venv.lock" ] || return 0
  _athenaeum_proc_start "$2" >"$1/.venv.lock/w.$2" || :
  return 0
}

# Drop record file $2 of lock dir $1; remove the lock once no record is left.
_athenaeum_lock_drop() {
  rm -f "$2"
  _athenaeum_lock_empty "$1" && rm -rf "$1"
  return 0
}

# Release this process's part of <dir>'s lock: the owner record when this
# process owns it (with this run's token), else this process's worker record.
# Idempotent, so a trap firing after the normal release is harmless.
athenaeum_venv_lock_release() {
  local lock="${1:-.}/.venv.lock"
  [ -d "$lock" ] || return 0
  _athenaeum_self_pid
  if [ "$(sed -n 1p "$lock/pid" 2>/dev/null)" = "$_AV_SELF" ] \
    && [ "$(sed -n 3p "$lock/pid" 2>/dev/null)" = "${_AV_LOCK_TOKEN:-}" ]; then
    _athenaeum_lock_drop "$lock" "$lock/pid"
  elif [ -f "$lock/w.$_AV_SELF" ]; then
    _athenaeum_lock_drop "$lock" "$lock/w.$_AV_SELF"
  fi
  return 0
}

# Signal path of athenaeum_venv_run_registered: stop the child, drop its
# record, exit with status $1.
_athenaeum_runner_stop() {
  if [ -n "$_AV_CHILD" ]; then
    kill "$_AV_CHILD" 2>/dev/null
    wait "$_AV_CHILD" 2>/dev/null
    [ -d "$dir/.venv.lock" ] && _athenaeum_lock_drop "$dir/.venv.lock" "$dir/.venv.lock/w.$_AV_CHILD"
  fi
  exit "$1"
}

# Run a command (pip, `-m venv`) as a registered worker of the lock on <dir>:
# it starts in the background, its PID and start time are recorded in the lock
# while it runs, and a TERM/INT/HUP to this runner kills it explicitly (a
# background child of a non-interactive shell ignores SIGINT). The exit status
# is the command's. Every pip path of both deploy scripts goes through this.
# It sets traps and exits, so ALWAYS run it in its own process: inside
# `( ... )` or with `&` (a brace body, so `&` forks exactly one process, the
# one whose PID the caller holds and can signal).
#   $1 the deploy checkout   $2.. the command
athenaeum_venv_run_registered() {
  local dir="$1" rc
  shift
  _AV_CHILD=""
  trap '_athenaeum_runner_stop 130' INT
  trap '_athenaeum_runner_stop 143' TERM
  trap '_athenaeum_runner_stop 129' HUP
  "$@" &
  _AV_CHILD=$!
  _athenaeum_lock_add_worker "$dir" "$_AV_CHILD"
  rc=0
  wait "$_AV_CHILD" || rc=$?  # `||`: a caller's set -e must not skip the drop
  [ -d "$dir/.venv.lock" ] && _athenaeum_lock_drop "$dir/.venv.lock" "$dir/.venv.lock/w.$_AV_CHILD"
  exit "$rc"
}

# Run command STRING $2 as `( cd <dir> && eval "$2" )`, as a registered worker
# of <dir>'s lock (a no-op registration when no lock is held). Used for the
# deploy scripts' configurable pip commands, which are strings. The subshell,
# not the caller, is what the lock records, so a caller killed on its own
# leaves the lock held until the command ends.
#   $1 the deploy checkout   $2 the command string
athenaeum_venv_eval_registered() {
  local dir="$1" cmd="$2" pid rc lock
  lock="$(cd -P "$dir" && pwd -P)/.venv.lock" || return 1
  # The subshell drops its own record when the command ends, so the record
  # does not outlive it when this caller is killed first.
  (
    cd "$dir" || exit 1
    erc=0
    eval "$cmd" || erc=$?
    _athenaeum_self_pid
    [ -d "$lock" ] && _athenaeum_lock_drop "$lock" "$lock/w.$_AV_SELF"
    exit "$erc"
  ) &
  pid=$!
  _athenaeum_lock_add_worker "$dir" "$pid"
  rc=0
  wait "$pid" || rc=$?  # `||`: a caller's set -e must not skip the drop
  [ -d "$dir/.venv.lock" ] && _athenaeum_lock_drop "$dir/.venv.lock" "$dir/.venv.lock/w.$pid"
  return "$rc"
}

# Run a command under <dir>'s lock: acquire (or join), run, release. Returns
# ATHENAEUM_VENV_BUSY untouched when another live run holds it.
#   $1 the deploy checkout   $2.. the command
athenaeum_venv_with_lock() {
  local dir="$1" rc out
  shift
  athenaeum_venv_lock_acquire "$dir"
  rc=$?
  case "$rc" in 0 | 2 | 3) ;; *) return "$rc" ;; esac
  "$@"
  out=$?
  case "$rc" in 0 | 3) athenaeum_venv_lock_release "$dir" ;; esac
  return "$out"
}

# Crash recovery for a rebuild that died while the old venv was parked as
# `.venv.old`: put it back as `.venv`. Runs only under the venv lock, so it
# never acts while a live rebuild owns `.venv`/`.venv.old`: then it touches
# nothing and returns ATHENAEUM_VENV_BUSY (75). With the lock free or stale,
# whatever sits at `.venv` beside a `.venv.old` is the partial build of the
# dead run (or nothing), so it is removed first. $1 is the deploy checkout
# (default: cwd). Callers run this before planning, so a half-finished rebuild
# never reads as "no venv yet".
athenaeum_venv_restore_parked() {
  local dir="${1:-.}" rc out
  # Nothing parked and no lock: nothing to recover, and no lock is taken, so
  # concurrent guard runs on a clean tree never contend for it.
  [ -e "$dir/.venv.old" ] || [ -e "$dir/.venv.lock" ] || return 0
  athenaeum_venv_lock_acquire "$dir"
  rc=$?
  case "$rc" in
    0 | 2 | 3) ;;
    *) return "$rc" ;;
  esac
  _athenaeum_venv_restore_parked_locked "$dir"
  out=$?
  case "$rc" in 0 | 3) athenaeum_venv_lock_release "$dir" ;; esac
  return "$out"
}

_athenaeum_venv_restore_parked_locked() {
  local dir="${1:-.}"
  [ -d "$dir/.venv.old" ] || return 0
  echo "deploy-venv: restoring ${dir}/.venv.old left by an interrupted rebuild" >&2
  rm -rf "$dir/.venv"
  mv "$dir/.venv.old" "$dir/.venv" || {
    echo "deploy-venv: cannot restore ${dir}/.venv.old to ${dir}/.venv" >&2
    return 1
  }
}

# Park-then-build-in-place rebuild. Run from the deploy checkout (cwd = <dir>).
#   $1    absolute path of the interpreter to build the new venv with
#   $2    the comma-separated extras (for the shared install check)
#   $3..  the full `pip install` argument list (e.g. -q -e ".[mcp]" -c x.txt)
# The install check is lib/deploy-verify.sh's athenaeum_verify_venv, run on the
# new `.venv` before the old one is discarded; a test may point
# ATHENAEUM_VERIFY_FN at another function taking the same (venv, extras).
# The whole rebuild holds the venv lock (see athenaeum_venv_lock_acquire), so a
# concurrent restore never touches it; a live holder elsewhere makes it return
# ATHENAEUM_VENV_BUSY without touching anything. The old venv is parked as
# `.venv.old`, the new one is created directly as `.venv` (a directory that
# does not exist, so `-m venv` never runs over an existing venv) and installed
# through its own `python -m pip`, so every shebang and activate script names
# `.venv` and nothing is rewritten later. Success removes `.venv.old`; ANY
# failure removes the new `.venv`, puts the old one back and returns non-zero
# with the reason on stderr. The body is a subshell: it records ITSELF in the
# lock (as owner, or as a worker of a caller already holding it), its venv and
# pip steps run as registered workers, and its EXIT trap drops its record on
# every exit path without replacing a caller's trap. TERM/INT/HUP stop the
# running step explicitly before it exits.
athenaeum_venv_rebuild() (
  py="$1"
  extras="$2"
  shift 2
  athenaeum_venv_lock_acquire .
  rc=$?
  case "$rc" in
    0 | 3) trap 'athenaeum_venv_lock_release .' EXIT ;;
    2) ;;
    *) exit "$rc" ;;
  esac
  _AV_STEP=""
  trap '[ -n "$_AV_STEP" ] && kill "$_AV_STEP" 2>/dev/null; exit 130' INT
  trap '[ -n "$_AV_STEP" ] && kill "$_AV_STEP" 2>/dev/null; exit 143' TERM
  trap '[ -n "$_AV_STEP" ] && kill "$_AV_STEP" 2>/dev/null; exit 129' HUP
  _athenaeum_venv_rebuild_locked "$py" "$extras" "$@"
)

# One rebuild step as a registered worker, in the background so the rebuild
# subshell's signal traps can stop it (cwd = <dir>).
_athenaeum_venv_step() {
  athenaeum_venv_run_registered . "$@" &
  _AV_STEP=$!
  wait "$_AV_STEP"
}

_athenaeum_venv_rebuild_locked() {
  local py="$1" extras="$2" venv=".venv" old=".venv.old"
  local verify="${ATHENAEUM_VERIFY_FN:-athenaeum_verify_venv}"
  shift 2
  _athenaeum_venv_restore_parked_locked . || return 1
  if [ -e "$venv" ]; then
    mv "$venv" "$old" || {
      echo "deploy-venv: cannot park ${venv} as ${old}; existing ${venv} left untouched" >&2
      return 1
    }
  fi

  if ! _athenaeum_venv_step "$py" -m venv "$venv"; then
    athenaeum_venv_rollback "could not create ${venv} with ${py}"
    return 1
  fi
  if ! _athenaeum_venv_step "$venv/bin/python" -m pip install "$@"; then
    athenaeum_venv_rollback "extras install failed under $("$venv/bin/python" -c 'import sys; print(sys.version.split()[0])' 2>/dev/null || echo "${py}")"
    return 1
  fi
  if ! "$verify" "$venv" "$extras"; then
    athenaeum_venv_rollback "the new ${venv} failed the install check"
    return 1
  fi
  rm -rf "$old"
  return 0
}

# The Python <dir>/.venv was built from, to rebuild it on the SAME interpreter
# when its install check fails (athenaeum#3871): the venv python's own
# sys._base_executable, else its symlink target (_athenaeum_resolve_path, from
# lib/deploy-verify.sh, which both deploy scripts source first). Non-zero with
# nothing echoed when that is unknown or lies inside the venv itself, which a
# park-then-build could not use.
athenaeum_venv_base_python() {
  local dir="${1:-.}" vpy base vdir bdir
  vpy="$dir/.venv/bin/python"
  [ -x "$vpy" ] || return 1
  base="$("$vpy" -I -c 'import sys; print(getattr(sys, "_base_executable", "") or "")' 2>/dev/null | head -1)"
  [ -n "$base" ] && [ -x "$base" ] || base="$(_athenaeum_resolve_path "$vpy")"
  [ -x "$base" ] || return 1
  vdir="$(cd -P "$dir/.venv" 2>/dev/null && pwd -P)" || return 1
  bdir="$(cd -P "${base%/*}" 2>/dev/null && pwd -P)" || return 1
  case "$bdir/" in "$vdir"/*) return 1 ;; esac
  printf '%s' "$base"
}

# Discard the failed new `.venv` and put the parked one back (cwd = <dir>).
athenaeum_venv_rollback() {
  rm -rf .venv
  if [ -d .venv.old ]; then
    mv .venv.old .venv
  fi
  echo "deploy-venv: $1; previous .venv restored (if there was one)" >&2
}
