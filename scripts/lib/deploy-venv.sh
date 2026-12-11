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
#     requires-python (or is unusable), and then by BUILD-BESIDE-AND-SWAP:
#     build `.venv.new`, install the extras into it, check it, swap it in, and
#     remove the old venv only after the swap held. A failed build leaves the
#     old venv untouched.
#   * Never run `-m venv` over an existing venv, with or without `--clear`: a
#     venv is only ever created into a directory that does not exist yet
#     (`.venv` when there is none, otherwise the fresh `.venv.new`).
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
#            ($2, optional absolute interpreter path): build beside and swap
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

# Build-beside-and-swap. Run from the deploy checkout (cwd = <dir>).
#   $1    absolute path of the interpreter to build the new venv with
#   $2    the comma-separated extras (for the shared install check)
#   $3..  the full `pip install` argument list (e.g. -q -e ".[mcp]" -c x.txt)
# The install check is lib/deploy-verify.sh's athenaeum_verify_venv, run on the
# new venv before the swap and again on the swapped-in venv; a test may point
# ATHENAEUM_VERIFY_FN at another function taking the same (venv, extras).
# Returns 0 only when the new venv is live as `.venv` and the old one is gone;
# any failure leaves the previous `.venv` in place and says why on stderr.
athenaeum_venv_rebuild_beside() {
  local py="$1" extras="$2" venv=".venv" new=".venv.new" old=".venv.old"
  local verify="${ATHENAEUM_VERIFY_FN:-athenaeum_verify_venv}"
  shift 2
  # A previous run that died between the two renames left the live venv
  # parked aside: put it back before doing anything else.
  if [ ! -e "$venv" ] && [ -d "$old" ]; then
    mv "$old" "$venv" || {
      echo "deploy-venv: cannot restore ${old} to ${venv}" >&2
      return 1
    }
  fi
  rm -rf "$new" "$old"

  if ! "$py" -m venv "$new"; then
    echo "deploy-venv: could not create ${new} with ${py}; existing ${venv} left untouched" >&2
    rm -rf "$new"
    return 1
  fi
  if ! "$new/bin/python" -m pip install "$@"; then
    echo "deploy-venv: extras install failed under $("$new/bin/python" -c 'import sys; print(sys.version.split()[0])' 2>/dev/null || echo "${py}"); existing ${venv} left untouched" >&2
    rm -rf "$new"
    return 1
  fi
  if ! "$verify" "$new" "$extras"; then
    echo "deploy-venv: ${new} failed the install check; existing ${venv} left untouched" >&2
    rm -rf "$new"
    return 1
  fi

  if [ -e "$venv" ]; then
    mv "$venv" "$old" || {
      echo "deploy-venv: cannot move ${venv} aside; existing ${venv} left untouched" >&2
      rm -rf "$new"
      return 1
    }
  fi
  if ! mv "$new" "$venv"; then
    [ -d "$old" ] && mv "$old" "$venv"
    echo "deploy-venv: cannot move ${new} into place; previous ${venv} restored" >&2
    return 1
  fi

  # The console-script shebangs and activate scripts were written for the
  # `.venv.new` path. Reinstalling in place rewrites them for `.venv`
  # (dependencies are already present, so this resolves nothing new).
  if ! "$venv/bin/python" -m pip install "$@" \
    || ! "$verify" "$venv" "$extras"; then
    rm -rf "$venv"
    if [ -d "$old" ]; then
      mv "$old" "$venv"
    fi
    echo "deploy-venv: reinstall after swap failed; previous ${venv} restored" >&2
    return 1
  fi
  rm -rf "$old"
  return 0
}
