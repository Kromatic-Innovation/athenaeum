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
#      there that names a python (dependency entry points, pip), names the
#      SAME interpreter, and that interpreter exists;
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

# Verify the install in venv directory $1 against the comma-separated extras $2.
athenaeum_verify_venv() {
  local venv="$1" extras="$2" script name shebang first="" first_name="" interp
  local extra mod rc=0 found=0
  local -a parts
  # 1. one interpreter across every console script. The athenaeum* scripts
  # fix the reference interpreter; then EVERY other script in bin/ that names a
  # python (a dependency's entry point, pip, ...) must name the same one, so a
  # stale dependency shebang is caught too.
  for script in "$venv"/bin/athenaeum*; do
    [ -f "$script" ] || continue
    found=1
    name="${script##*/}"
    shebang="$(head -n 1 "$script" | sed -n 's/^#![[:space:]]*//p')"
    if [ -z "$shebang" ]; then
      echo "deploy-verify: FAIL console script ${name} has no interpreter shebang (${script})" >&2
      rc=1
      continue
    fi
    if [ -z "$first" ]; then
      first="$shebang"
      first_name="$name"
    elif [ "$shebang" != "$first" ]; then
      echo "deploy-verify: FAIL mixed interpreters: ${name} names '${shebang}' but ${first_name} names '${first}'" >&2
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
      shebang="$(head -n 1 "$script" | sed -n 's/^#![[:space:]]*//p')"
      case "$shebang" in *python*) ;; *) continue ;; esac
      if [ "$shebang" != "$first" ]; then
        echo "deploy-verify: FAIL mixed interpreters: ${name} names '${shebang}' but ${first_name} names '${first}'" >&2
        rc=1
      fi
    done
  fi
  [ "$rc" = 0 ] || return 1
  interp="${first%% *}"
  if [ ! -x "$interp" ]; then
    echo "deploy-verify: FAIL ${first_name} names interpreter '${interp}' which is not executable" >&2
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
