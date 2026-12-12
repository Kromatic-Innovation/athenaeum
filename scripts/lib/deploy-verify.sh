#!/usr/bin/env bash
# deploy-verify.sh -- the ONE post-refresh install check (athenaeum#3871).
#
# Sourced by scripts/deploy-guard.sh and scripts/deploy-sync.sh (and, through
# lib/deploy-venv.sh's rebuild path, run on a rebuilt venv before the old one is
# discarded), so the two scripts cannot drift apart. A venv refresh can
# "succeed" and still leave console scripts on an interpreter that lacks the
# deploy extras; the first symptom is otherwise a feature quietly degrading
# hours later. Checks, in order:
#
#   1. every athenaeum console script in <venv>/bin, and every other script
#      there that names a python (dependency entry points, pip), runs on the
#      SAME interpreter, and that interpreter exists. "Same" is decided after
#      resolving: `pip` naming `.venv/bin/python3.13` (pip is bootstrapped
#      through it) and `athenaeum` naming `.venv/bin/python` agree when both
#      sit in the same directory and resolve to the same file (or to
#      byte-identical copies, for a `--copies` venv). A python in another
#      directory (the base install, another venv) never agrees: it lacks this
#      venv's site-packages, and the interpreter itself must sit in
#      <venv>/bin. pip's `#!/bin/sh` exec trampoline (written when the venv
#      path is long or contains spaces; quoted only in the second case) is
#      read through to the interpreter on its exec line, and one that cannot
#      be read fails loudly rather than reading as /bin/sh;
#   2. under that interpreter, every module the configured extras provide
#      imports;
#   3. `athenaeum --version` runs.
#
# Each failure goes to stderr naming the script or module, and the function
# returns non-zero.

# The extra -> import-module map. The ONE place it lives; extend it here when
# the deploy extras gain a dependency worth proving. Extras with no entry
# (dev, types, ...) add no module check.
athenaeum_extra_module() {
  case "$1" in
    mcp) printf 'mcp' ;;
    vector) printf 'chromadb' ;;
    witness) printf 'athenaeum_witness' ;;
    *) return 1 ;;
  esac
}

# Read console script $1: sets _AV_CMD to what it runs under (its shebang, or
# for pip's `#!/bin/sh` exec trampoline the interpreter on its exec line) and
# _AV_INTERP to the interpreter path in it (the trampoline's path as is, since
# it may contain spaces; else the shebang's first word). Both empty when the
# script has no shebang. pip writes the trampoline when the venv path is too
# long for a shebang (over 127 bytes on Linux, 512 on macOS) or contains a
# space, and quotes the path ONLY when it contains a space:
#   '''exec' "/path with space/.venv/bin/python" "$0" "$@"
#   '''exec' /very/long/path/.venv/bin/python "$0" "$@"
# _AV_TRAMP is `ok` for a parsed trampoline, `bad` for a `#!/bin/sh` script
# with an `'''exec'` line whose interpreter cannot be read, `none` otherwise.
_athenaeum_read_script() {
  local line2 rest pre="'''exec' "
  _AV_TRAMP=none
  _AV_CMD="$(head -n 1 "$1" 2>/dev/null | sed -n 's/^#![[:space:]]*//p')"
  _AV_INTERP="${_AV_CMD%% *}"
  case "$_AV_CMD" in
    /bin/sh | "/bin/sh "*) ;;
    *) return 0 ;;
  esac
  line2="$(sed -n '2p' "$1" 2>/dev/null)"
  case "$line2" in
    "$pre"*) ;;
    *) return 0 ;;  # a plain shell script, not a python trampoline
  esac
  rest="${line2#"$pre"}"
  case "$rest" in
    \"*\"*)
      rest="${rest#\"}"
      rest="${rest%%\"*}"
      ;;
    \"*) rest="" ;;  # an opening quote with no closing one
    *) rest="${rest%% *}" ;;
  esac
  case "$rest" in
    /*)
      _AV_TRAMP=ok
      _AV_CMD="$rest"
      _AV_INTERP="$rest"
      ;;
    *) _AV_TRAMP=bad ;;
  esac
}

# Follow symlinks to the real file (portable: plain `readlink`, no -f), with
# its directory made physical. Echoes the resolved path.
_athenaeum_resolve_path() {
  local p="$1" t n=0
  while [ -L "$p" ] && [ "$n" -lt 40 ]; do
    t="$(readlink "$p")" || break
    case "$t" in
      /*) p="$t" ;;
      *) p="${p%/*}/$t" ;;
    esac
    n=$((n + 1))
  done
  if [ -d "${p%/*}" ]; then
    printf '%s/%s' "$(cd -P "${p%/*}" && pwd -P)" "${p##*/}"
  else
    printf '%s' "$p"
  fi
}

# True when interpreter paths $1 and $2 are the same interpreter: identical,
# or in the same directory and resolving to the same file (or to byte-identical
# copies). See check 1 above for why another directory never counts.
_athenaeum_same_interp() {
  local a="$1" b="$2" da db ra rb
  [ "$a" = "$b" ] && return 0
  [ -e "$a" ] && [ -e "$b" ] || return 1
  da="$(cd -P "${a%/*}" 2>/dev/null && pwd -P)" || return 1
  db="$(cd -P "${b%/*}" 2>/dev/null && pwd -P)" || return 1
  [ "$da" = "$db" ] || return 1
  ra="$(_athenaeum_resolve_path "$a")"
  rb="$(_athenaeum_resolve_path "$b")"
  [ "$ra" = "$rb" ] && return 0
  cmp -s "$ra" "$rb"
}

# Verify the install in venv directory $1 against the comma-separated extras $2.
athenaeum_verify_venv() {
  local venv="$1" extras="$2" script name first="" first_name="" first_cmd=""
  local interp extra mod rc=0 found=0 _AV_CMD _AV_INTERP _AV_TRAMP vbin ibin
  local -a parts
  # 1. one interpreter across every console script. The athenaeum* scripts
  # fix the reference interpreter; then EVERY other script in bin/ that names a
  # python (a dependency's entry point, pip, ...) must run on the same one, so
  # a stale dependency shebang is caught too.
  for script in "$venv"/bin/athenaeum*; do
    [ -f "$script" ] || continue
    found=1
    name="${script##*/}"
    _athenaeum_read_script "$script"
    if [ -z "$_AV_CMD" ]; then
      echo "deploy-verify: FAIL console script ${name} has no interpreter shebang (${script})" >&2
      rc=1
      continue
    fi
    if [ "$_AV_TRAMP" != ok ] && [ "${_AV_INTERP##*/}" = sh ]; then
      # A `#!/bin/sh` athenaeum script must be pip's trampoline; never fall
      # back to /bin/sh as "the interpreter".
      echo "deploy-verify: FAIL cannot read the python interpreter from ${name}'s #!/bin/sh exec line (${script})" >&2
      rc=1
      continue
    fi
    if [ -z "$first" ]; then
      first="$_AV_INTERP"
      first_name="$name"
      first_cmd="$_AV_CMD"
    elif ! _athenaeum_same_interp "$_AV_INTERP" "$first"; then
      echo "deploy-verify: FAIL mixed interpreters: ${name} names '${_AV_CMD}' but ${first_name} names '${first_cmd}'" >&2
      rc=1
    fi
  done
  if [ "$found" = 0 ]; then
    echo "deploy-verify: FAIL no athenaeum console script found in ${venv}/bin" >&2
    return 1
  fi
  if [ "$rc" = 0 ]; then
    for script in "$venv"/bin/*; do
      [ -f "$script" ] || continue
      name="${script##*/}"
      case "$name" in athenaeum*) continue ;; esac
      _athenaeum_read_script "$script"
      if [ "$_AV_TRAMP" = bad ]; then
        echo "deploy-verify: FAIL cannot read the python interpreter from ${name}'s #!/bin/sh exec line (${script})" >&2
        rc=1
        continue
      fi
      case "$_AV_CMD" in *python*) ;; *) continue ;; esac
      if ! _athenaeum_same_interp "$_AV_INTERP" "$first"; then
        echo "deploy-verify: FAIL mixed interpreters: ${name} names '${_AV_CMD}' but ${first_name} names '${first_cmd}'" >&2
        rc=1
      fi
    done
  fi
  [ "$rc" = 0 ] || return 1
  interp="$first"
  if [ ! -x "$interp" ]; then
    echo "deploy-verify: FAIL ${first_name} names interpreter '${interp}' which is not executable" >&2
    return 1
  fi
  # The interpreter must be THIS venv's: a script on any python outside
  # <venv>/bin (the base install, another venv) runs without this venv's
  # site-packages, even when every script agrees on it. Compared on the
  # physical directory of the path the scripts name (a venv's bin/python is
  # itself a symlink out to the base install, so its target never is inside).
  vbin="$(cd -P "$venv/bin" 2>/dev/null && pwd -P)"
  ibin="$(cd -P "${interp%/*}" 2>/dev/null && pwd -P)"
  if [ -z "$vbin" ] || [ "$ibin" != "$vbin" ]; then
    echo "deploy-verify: FAIL ${first_name} names interpreter '${interp}', which is not in ${venv}/bin" >&2
    return 1
  fi

  # 2. every module the configured extras provide imports under that interpreter
  # (-I: isolated, so a module in the cwd/checkout cannot mask a broken install).
  IFS=',' read -r -a parts <<<"$extras"
  for extra in "${parts[@]}"; do
    extra="${extra#"${extra%%[![:space:]]*}"}"
    extra="${extra%"${extra##*[![:space:]]}"}"
    mod="$(athenaeum_extra_module "$extra")" || continue
    if ! "$interp" -I -c "import ${mod}" >/dev/null 2>&1; then
      echo "deploy-verify: FAIL module '${mod}' (extra '${extra}') does not import under ${interp}" >&2
      rc=1
    fi
  done

  # 3. the CLI itself runs.
  if [ -x "$venv/bin/athenaeum" ]; then
    if ! "$venv/bin/athenaeum" --version >/dev/null 2>&1; then
      echo "deploy-verify: FAIL '${venv}/bin/athenaeum --version' did not run" >&2
      rc=1
    fi
  else
    echo "deploy-verify: FAIL ${venv}/bin/athenaeum is missing or not executable" >&2
    rc=1
  fi
  return "$rc"
}
