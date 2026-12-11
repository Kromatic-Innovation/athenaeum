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
#            ($2, optional absolute interpreter path): park the old venv, build the new one in place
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

# Crash recovery for a rebuild that died while the old venv was parked as
# `.venv.old`: put it back as `.venv`. With `.venv.old` present, whatever sits
# at `.venv` is the partial build of the dead run (or nothing), so it is
# removed first. $1 is the deploy checkout (default: cwd). Callers run this
# before planning, so a half-finished rebuild never reads as "no venv yet".
athenaeum_venv_restore_parked() {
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
# The old venv is parked as `.venv.old`, the new one is created directly as
# `.venv` (a directory that does not exist, so `-m venv` never runs over an
# existing venv) and installed through its own `python -m pip`, so every
# shebang and activate script names `.venv` and nothing is rewritten later.
# Success removes `.venv.old`; ANY failure removes the new `.venv`, puts the
# old one back and returns non-zero with the reason on stderr.
athenaeum_venv_rebuild() {
  local py="$1" extras="$2" venv=".venv" old=".venv.old"
  local verify="${ATHENAEUM_VERIFY_FN:-athenaeum_verify_venv}"
  shift 2
  athenaeum_venv_restore_parked . || return 1
  if [ -e "$venv" ]; then
    mv "$venv" "$old" || {
      echo "deploy-venv: cannot park ${venv} as ${old}; existing ${venv} left untouched" >&2
      return 1
    }
  fi

  if ! "$py" -m venv "$venv"; then
    athenaeum_venv_rollback "could not create ${venv} with ${py}"
    return 1
  fi
  if ! "$venv/bin/python" -m pip install "$@"; then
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

# Discard the failed new `.venv` and put the parked one back (cwd = <dir>).
athenaeum_venv_rollback() {
  rm -rf .venv
  if [ -d .venv.old ]; then
    mv .venv.old .venv
  fi
  echo "deploy-venv: $1; previous .venv restored (if there was one)" >&2
}
