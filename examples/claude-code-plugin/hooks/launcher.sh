#!/usr/bin/env bash
# launcher.sh -- runs the ONE pinned athenaeum release through `uv`, with no
# pip fallback, for the Claude Code plugin tree staged in this directory
# (issue athenaeum#2368). Two callers use this script:
#
#   1. ../.mcp.json's "athenaeum" server: `launcher.sh serve` -- passthrough
#      mode. Blocks (as `uv run` naturally does) if the pinned release has
#      never been materialized yet; that is a one-time cost the MCP
#      connection is allowed to wait on.
#   2. hooks.json's SessionStart entries: `launcher.sh --ensure-ready` --
#      never blocks. It reports which state holds (ready / a LIVE prior
#      prepare still running / a STALE prior prepare that died and is being
#      restarted / one just kicked off) and returns immediately either way,
#      so a slow first-time dependency resolution can never blow a hook's
#      timeout budget. "Stale" (PR athenaeum#2575 review) means the lock
#      directory survived a worker that never reached its own cleanup --
#      SIGKILL, the session closing, a reboot mid-build -- which otherwise
#      wedges every future session in "still preparing" forever with no
#      self-recovery. See `_lock_is_live` below.
#      And `launcher.sh --session-start-hook` -- runs the decision-queue
#      `athenaeum-claude-hook --session-start` from the SAME pinned release,
#      so it works with no athenaeum on PATH (athenaeum#3768). Never blocks
#      either: before the pinned release is ready it prints nothing and
#      exits 0.
#      The other hooks go through here too (athenaeum#4371), so none needs
#      athenaeum on PATH and none fails unseen: `--user-prompt-hook` (per-turn
#      recall from the pinned release), `--index-hook <script>` (the
#      session-start index script, with its python taken from the pinned
#      release through `launcher.sh -c`), and `--shell-hook <script>` (a
#      script that needs no athenaeum).
#
#   3. ../commands/compile.md (the `/athenaeum:compile` slash command):
#      `launcher.sh compile --path <dir>` -- runs `athenaeum run` from the
#      same pinned release, then prints a short report (athenaeum#4374). No
#      hook calls it.
#
# Deliberately POSIX-ish bash with (almost) no external-command dependency
# on its two tested paths (see tests/test_claude_code_plugin.py):
#   - the "uv missing" branch (AC3) returns before touching the filesystem
#     at all.
#   - the "someone else is already preparing" branch of --ensure-ready
#     (AC4) only tests `[ -d ... ]`, `date +%s`, `kill -0` and echoes --
#     no real `uv` invocation.
# `mkdir`/`nohup` are only reached once uv is confirmed present AND this
# invocation is the one that wins the race to prepare, which keeps the
# uv-absent acceptance-criteria test free of any real `uv`/network
# dependency.
#
# No new ATHENAEUM_* environment variable is introduced here -- only
# ATHENAEUM_CACHE_DIR, already documented in docs/reference/configuration.md
# and read the same way examples/claude-code/session-start-recall.sh reads
# it, so scripts/check_env_docs.py's src/+examples/claude-code/ scan surface
# does not need to grow to cover this new script (it lives under
# examples/claude-code-plugin/, outside that scan).
set -u

# ---------------------------------------------------------------------------
# Resolve paths without `dirname`/`realpath` (keeps the uv-missing path free
# of any external command -- see header).
# ---------------------------------------------------------------------------
_script_dir="${0%/*}"
PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-${_script_dir}/..}"
MANIFEST="${PLUGIN_ROOT}/.claude-plugin/plugin.json"

# Sets _expanded to $1 with a leading `~` replaced by $HOME.
_expand_home() {
  case "$1" in
    '~') _expanded="${HOME:-}" ;;
    '~/'*) _expanded="${HOME:-}/${1#\~/}" ;;
    *) _expanded="$1" ;;
  esac
}

_expand_home "${ATHENAEUM_CACHE_DIR:-${HOME:-}/.cache/athenaeum}"
CACHE_DIR="$_expanded"
PLUGIN_CACHE_DIR="${CACHE_DIR}/claude-code-plugin"

# ---------------------------------------------------------------------------
# The `knowledgePath` option (athenaeum#4389). Claude Code exports it to hook
# processes as CLAUDE_PLUGIN_OPTION_KNOWLEDGEPATH, so it is never part of a
# command line. A folder chosen there is the one the server uses, so it wins
# over KNOWLEDGE_ROOT and the two folder overrides. Empty, unsubstituted, or
# left at the manifest's default means not chosen.
# ---------------------------------------------------------------------------
case "${1:-}" in
  --shell-hook | --index-hook | --session-start-hook | --user-prompt-hook)
    case "${CLAUDE_PLUGIN_OPTION_KNOWLEDGEPATH:-}" in
      '' | '~/knowledge' | *'${'*) ;;
      *)
        _expand_home "$CLAUDE_PLUGIN_OPTION_KNOWLEDGEPATH"
        export KNOWLEDGE_ROOT="${_expanded%/}"
        unset KNOWLEDGE_WIKI_PATH KNOWLEDGE_RAW_PATH
        ;;
    esac
    ;;
esac

# ---------------------------------------------------------------------------
# _run_hook <name> <command...> (athenaeum#4371). Runs one hook command with
# the hook's stdin and ALWAYS exits 0, so a failing hook never blocks a prompt
# (exit 2 would). On success its stdout passes through unchanged. On failure
# that output is dropped, and the first failure of each hook in a session is
# reported to the user as `systemMessage`. stderr goes to a log file holding
# the last run. _PINNED_HOOK=1 marks a hook that runs the pinned release.
# A payload with no session id is reported at most once an hour.
# ---------------------------------------------------------------------------
# $1 escaped for use inside a JSON string.
_json_escape() {
  _je_nl=$'\n'
  _je_tab=$'\t'
  _je_cr=$'\r'
  _je="${1//\\/\\\\}"
  _je="${_je//\"/\\\"}"
  _je="${_je//$_je_nl/\\n}"
  _je="${_je//$_je_tab/\\t}"
  _je="${_je//$_je_cr/\\r}"
  printf '%s' "$_je"
}

_PINNED_HOOK=0
_run_hook() {
  _rh_name="$1"
  shift
  _rh_payload=$(cat)
  _rh_log="${PLUGIN_CACHE_DIR}/hook-${_rh_name}.log"
  mkdir -p "$PLUGIN_CACHE_DIR" 2>/dev/null
  { : >"$_rh_log"; } 2>/dev/null || _rh_log=/dev/null
  # The trailing x keeps the command substitution from eating final newlines.
  _rh_out=$(printf '%s' "$_rh_payload" | {
    "$@" 2>>"$_rh_log"
    _rh_ec=$?
    printf x
    exit "$_rh_ec"
  })
  _rh_status=$?
  if [ "$_rh_status" -eq 0 ]; then
    printf '%s' "${_rh_out%x}"
    exit 0
  fi
  # A plain script that stops with status 1 and says nothing had nothing to
  # add (wiki-context-inject.sh, in a folder with no usable path segment).
  if [ "$_PINNED_HOOK" = 0 ] && [ "$_rh_status" -eq 1 ] && [ -z "${_rh_out%x}" ] && [ ! -s "$_rh_log" ]; then
    exit 0
  fi
  # The ready marker outlives a cleared uv cache. Drop it when the release can
  # no longer run offline, so the next session prepares it again.
  if [ "$_PINNED_HOOK" = 1 ] && ! _uv_run --offline python -c 'import athenaeum' >/dev/null 2>&1; then
    rm -f "$READY_MARKER" 2>/dev/null
  fi
  _rh_sid=$(printf '%s' "$_rh_payload" |
    sed -n 's/.*"session_id"[[:space:]]*:[[:space:]]*"\([A-Za-z0-9_-]*\)".*/\1/p' | head -n 1)
  _rh_marks="${PLUGIN_CACHE_DIR}/hook-failed"
  _rh_mark="${_rh_marks}/${_rh_sid:-no-session}--${_rh_name}"
  if [ -e "$_rh_mark" ]; then
    [ -n "$_rh_sid" ] && exit 0
    [ -n "$(find "$_rh_mark" -mmin -60 2>/dev/null)" ] && exit 0
  fi
  mkdir -p "$_rh_marks" 2>/dev/null
  find "$_rh_marks" -type f -mtime +7 -exec rm -f {} + 2>/dev/null
  { : >"$_rh_mark"; } 2>/dev/null
  printf '{"systemMessage": "[athenaeum plugin] the %s hook failed (exit %s) and added nothing. The session goes on without it. Details: %s"}\n' \
    "$_rh_name" "$_rh_status" "$(_json_escape "$_rh_log")"
  exit 0
}

# A hook script that needs no athenaeum, so it runs with or without uv.
if [ "${1:-}" = "--shell-hook" ]; then
  _sh_name="${2##*/}"
  _run_hook "${_sh_name%.sh}" "$2"
fi

# ---------------------------------------------------------------------------
# AC3: uv is a hard prerequisite, no pip fallback. Exit 0 either way -- a
# missing optional tool must not kill the session -- but ALWAYS name `uv`
# and what to do about it, never a silent no-op.
#
# docs/guides/install.md's own "What happens when a prerequisite is missing"
# section is the closest existing athenaeum prose on this exact failure
# ("If `uv` isn't on your PATH, the shell says so immediately (`command not
# found`) -- nothing subtle"); `athenaeum doctor` (src/athenaeum/doctor.py)
# has no uv-specific check to quote -- it checks the INSTALLED package,
# interpreter, MCP registration, hooks, key mode, index and schedule, never
# the presence of uv itself -- so this message is new wording consistent
# with that install guide's remediation (`uv tool install`), not a quote
# lifted from doctor.py. See README.md's "What we could not verify" note.
# ---------------------------------------------------------------------------
if ! command -v uv >/dev/null 2>&1; then
  _uv_msg="[athenaeum plugin] 'uv' was not found on PATH. This plugin requires uv to run the pinned athenaeum release -- there is no pip fallback here. Install it (see https://docs.astral.sh/uv/getting-started/installation/ or run: curl -LsSf https://astral.sh/uv/install.sh | sh), then restart this session. Note: if this plugin's MCP server already failed to connect once, Claude Code caches that failure and may keep athenaeum skipped for about 15 minutes even after uv is installed. To retry at once, edit the plugin config: run /plugin, open athenaeum and save its configuration (or run: claude plugin configure athenaeum@athenaeum-claude-plugin)."
  case "${1:-}" in
    --session-start-hook | --index-hook | --user-prompt-hook)
      # The --ensure-ready entry at session start already showed the uv
      # message; saying it again, or on every prompt, adds nothing.
      exit 0
      ;;
  esac
  if [ "${1:-}" = "--ensure-ready" ]; then
    # SessionStart hook: stdout is the ONLY channel the user and the model
    # both see (stderr only reaches a debug log -- athenaeum#3046). Emit hook
    # JSON: `systemMessage` shows to the user, `additionalContext` goes to the
    # model. The message has no double quotes or backslashes, so it is
    # JSON-safe as written (keep it that way when editing the text).
    echo "{\"systemMessage\": \"${_uv_msg}\", \"hookSpecificOutput\": {\"hookEventName\": \"SessionStart\", \"additionalContext\": \"${_uv_msg}\"}}"
  else
    # MCP passthrough: stdout is the protocol channel, so use stderr.
    echo "$_uv_msg" >&2
  fi
  exit 0
fi

# ---------------------------------------------------------------------------
# Pin: read the SINGLE "version" key out of plugin.json with no jq/grep/sed
# dependency -- a plain bash parameter-expansion scan, matched against the
# FIRST line containing the literal substring "version" (plugin.json's own
# top-level "version" field is the first such line; see
# tests/test_claude_code_plugin.py::test_manifest_version_pin_matches_latest_release
# for the authoritative, real-JSON-parsed comparison against the latest
# released version in CHANGELOG.md).
# ---------------------------------------------------------------------------
PINNED_VERSION=""
if [ -f "$MANIFEST" ]; then
  while IFS= read -r _line; do
    case "$_line" in
      *'"version"'*)
        _rest="${_line#*\"version\"}"
        _rest="${_rest#*:}"
        _rest="${_rest#*\"}"
        PINNED_VERSION="${_rest%%\"*}"
        break
        ;;
    esac
  done < "$MANIFEST"
fi

READY_MARKER="${PLUGIN_CACHE_DIR}/ready-mcp-${PINNED_VERSION}"
LOCK_DIR="${PLUGIN_CACHE_DIR}/prepare.lock"
PREPARE_LOG="${PLUGIN_CACHE_DIR}/prepare.log"

#: Generous ceiling on a cold `uv` dependency build -- a first-time pull on
#: a slow link is minutes, not seconds, so this is picked with headroom
#: rather than tight (see README.md, "Recovering from an interrupted first
#: run"). Past this age a lock is reclaimed even if its recorded PID still
#: happens to resolve to SOME running process (PIDs get reused).
STALE_LOCK_TIMEOUT_SECONDS=1800

#: The pinned requirement. The `[mcp]` extra is what puts `fastmcp` in the
#: environment; without it `athenaeum serve` dies on import (athenaeum#3046).
PINNED_SPEC="athenaeum[mcp]==${PINNED_VERSION}"

#: Default matches `athenaeum serve --path` / `athenaeum init --path`.
DEFAULT_KNOWLEDGE_PATH="~/knowledge"

# ---------------------------------------------------------------------------
# The ONE `uv run` in this script (athenaeum#4372). Nothing about the folder
# Claude Code was opened in may change what runs:
#   --no-project    no project or workspace discovery, so its pyproject.toml
#                   cannot reject Python 3.13, install dependencies, or make uv
#                   write .venv and uv.lock there.
#   --directory /   `--no-project` alone still reads the folder's uv.toml and
#                   [tool.uv] and still builds on its .venv. Looking from `/`
#                   finds neither. `--no-config` would also work, but it drops
#                   the user's own uv settings (a company package index); those
#                   and UV_* variables must still apply.
#   --isolated      without it, uv runs in the environment of whatever Python it
#                   picks when that one already satisfies the requirement, so an
#                   athenaeum installed there, with everything beside it, would
#                   stand in for the pinned release. It is built from uv's cache,
#                   so it works `--offline`, and uv removes it on exit.
#   unset           an activated virtual environment or conda environment would
#                   otherwise lend its packages to the pinned release.
#   cd /            a `uv` that is a version manager's shim (pyenv) picks by the
#                   folder it is started in, before `--directory` can apply.
# The command itself goes back to the starting folder, so relative paths and
# the server's working directory are unchanged. Leading `uv run` options
# (`--offline`) come before `--`.
#
# _uv_exec replaces this shell with uv, so a signal sent to the process Claude
# Code started reaches the server. _uv_run runs it and comes back.
# ---------------------------------------------------------------------------
_uv_exec() {
  _ur_offline=""
  if [ "${1:-}" = "--offline" ]; then
    _ur_offline="--offline"
    shift
  fi
  unset VIRTUAL_ENV CONDA_PREFIX PYENV_DIR
  _ur_from="${PWD:-/}" # unset when the starting folder is gone
  cd / 2>/dev/null
  # shellcheck disable=SC2016 # sh -c expands $0 and $@, not this shell
  exec uv run --no-project --isolated --directory / ${_ur_offline} --python 3.13 --with "$PINNED_SPEC" \
    sh -c 'cd -- "$0" 2>/dev/null; exec "$@"' "$_ur_from" "$@"
}

_uv_run() {
  (_uv_exec "$@")
}

# ---------------------------------------------------------------------------
# MCP passthrough only: make sure the knowledge store is set up before
# `serve`, by calling `athenaeum init` (no layout re-implemented in shell;
# init is non-interactive). Runs synchronously inside the MCP start so a
# first session never depends on the SessionStart warm-up having finished --
# Claude Code caches a failed first MCP connect for ~15 minutes, so a
# start-up race must not be able to fail it (athenaeum#3046). `init` output
# goes to stderr: stdout is the MCP protocol channel.
# ---------------------------------------------------------------------------
# Sets _ek_dir to the resolved directory; the caller then rewrites `--path`
# in the forwarded args to that same value, so `serve` never sees an empty or
# unsubstituted token (it would otherwise use the cwd or fail on the literal).
#: What athenaeum writes as athenaeum.yaml when it opens a store that has none
#: (athenaeum.storage.local.STORE_MARKER_CONFIG). It sets nothing.
STORE_MARKER='# athenaeum store configuration.
# Written when this store was first opened without one: it marks this directory as
# a store'\''s root. It sets nothing; add settings below, or run `athenaeum init` to
# replace it with the commented default configuration.'

#: The same after `athenaeum run` 0.37.0 failed for want of an API key: it
#: records the intake roots first, which sets nothing either.
STORE_MARKER_AFTER_RUN="${STORE_MARKER}

storage:
  intake_roots: []"

# Whether the file $1 is the marker, in either of those two forms.
_is_marker() {
  _im_text=$(cat "$1" 2>/dev/null)
  [ "$_im_text" = "$STORE_MARKER" ] || [ "$_im_text" = "$STORE_MARKER_AFTER_RUN" ]
}

# `init` replaces only the plain marker, so put it back over the longer form in
# folder $1. Called only when `init` is about to run. Fails, with the reason on
# stderr, when it cannot; the caller then must not run `init`, which would leave
# a store without the settings it writes. The new file is written beside the old
# one and renamed, so a full disk cannot leave it empty.
_restore_marker() {
  _rm_file="$1/athenaeum.yaml"
  [ -f "$_rm_file" ] || return 0
  [ "$(cat "$_rm_file" 2>/dev/null)" = "$STORE_MARKER_AFTER_RUN" ] || return 0
  if [ -L "$_rm_file" ]; then
    _rm_why="is a symlink"
  elif [ ! -w "$_rm_file" ]; then
    _rm_why="is read-only"
  else
    _rm_new="${_rm_file}.new.$$"
    if { printf '%s\n' "$STORE_MARKER" >"$_rm_new"; } 2>/dev/null &&
      mv -f "$_rm_new" "$_rm_file" 2>/dev/null; then
      return 0
    fi
    rm -f "$_rm_new" 2>/dev/null
    _rm_why="could not be written"
  fi
  echo "[athenaeum plugin] ${_rm_file} ${_rm_why}, so athenaeum init was not run. Fix that file and try again." >&2
  return 1
}

# ---------------------------------------------------------------------------
# Whether $1 is a store that has been set up: `init` writes wiki/_schema/ and a
# configuration, and the marker is not one. The hooks open only such a folder,
# because opening any other one writes into it (athenaeum#4373).
# ---------------------------------------------------------------------------
_is_set_up() {
  [ -d "$1/wiki/_schema" ] && return 0
  [ -f "$1/athenaeum.yaml" ] && [ -r "$1/athenaeum.yaml" ] && ! _is_marker "$1/athenaeum.yaml"
}

# ---------------------------------------------------------------------------
# Whether `init` may and should run for the folder $1 (athenaeum#4373). It
# makes a git repository and commits what is there, so it runs only for a
# missing or empty folder, or for one that holds nothing but what athenaeum
# itself makes before `init`: the marker configuration, the decision queue
# file, its lock and journal, and notes under raw/<source>/ named the way
# athenaeum names them. Anything not recognised, or any folder that cannot be
# listed, is taken to be someone's and left alone.
# ---------------------------------------------------------------------------
# A folder whose entries can be listed and reached. Without the first, a glob
# over it finds nothing; without the second (mode 400) every file test on an
# entry fails. Either would look like empty.
_can_read_folder() {
  [ -x "$1" ] && ls -A "$1" >/dev/null 2>&1
}

# The same, for a folder that is not a symlink.
_can_list() {
  [ -d "$1" ] && [ ! -L "$1" ] && _can_read_folder "$1"
}

# raw/: only source folders holding only athenaeum's note files.
_raw_is_ours() {
  _can_list "$1" || return 1
  for _ro_dir in "$1"/* "$1"/.[!.]* "$1"/..?*; do
    [ -e "$_ro_dir" ] || [ -L "$_ro_dir" ] || continue
    [ "${_ro_dir##*/}" = .DS_Store ] && continue
    _can_list "$_ro_dir" || return 1
    _ro_notes=0
    for _ro_note in "$_ro_dir"/* "$_ro_dir"/.[!.]* "$_ro_dir"/..?*; do
      [ -e "$_ro_note" ] || [ -L "$_ro_note" ] || continue
      case "${_ro_note##*/}" in
        .DS_Store) ;;
        [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].md)
          [ -f "$_ro_note" ] && [ ! -L "$_ro_note" ] || return 1
          _ro_notes=1
          ;;
        *) return 1 ;;
      esac
    done
    # An empty source folder is athenaeum's only under a name it uses.
    case "${_ro_dir##*/}" in
      auto-memory | claude-session | remote-session | sessions) ;;
      *) [ "$_ro_notes" = 1 ] || return 1 ;;
    esac
  done
}

_needs_init() {
  _ni_dir="$1"
  if [ ! -d "$_ni_dir" ]; then
    [ ! -e "$_ni_dir" ] && [ ! -L "$_ni_dir" ]
    return
  fi
  _can_read_folder "$_ni_dir" || return 1
  _ni_ours=0  # something only athenaeum writes
  _ni_found=0 # anything at all
  for _ni_entry in "$_ni_dir"/* "$_ni_dir"/.[!.]* "$_ni_dir"/..?*; do
    [ -e "$_ni_entry" ] || [ -L "$_ni_entry" ] || continue
    case "${_ni_entry##*/}" in
      .DS_Store) continue ;;
      athenaeum.yaml)
        [ ! -L "$_ni_entry" ] && _is_marker "$_ni_entry" || return 1
        _ni_ours=1
        ;;
      .athenaeum.lock) [ -f "$_ni_entry" ] || return 1 ;;
      .athenaeum) _can_list "$_ni_entry" || return 1 ;;
      raw) _raw_is_ours "$_ni_entry" || return 1 ;;
      wiki)
        _can_list "$_ni_entry" || return 1
        for _ni_page in "$_ni_entry"/* "$_ni_entry"/.[!.]* "$_ni_entry"/..?*; do
          [ -e "$_ni_page" ] || [ -L "$_ni_page" ] || continue
          case "${_ni_page##*/}" in
            .DS_Store) ;;
            _decisions_queue.jsonl) _ni_ours=1 ;;
            *) return 1 ;;
          esac
        done
        ;;
      *) return 1 ;;
    esac
    _ni_found=1
  done
  [ "$_ni_found" = 0 ] || [ "$_ni_ours" = 1 ]
}

# Sets _ek_dir from the `--path` in the arguments, or the default.
_resolve_knowledge_dir() {
  _ek_path="$DEFAULT_KNOWLEDGE_PATH"
  _ek_prev=""
  for _ek_arg in "$@"; do
    case "$_ek_prev" in
      --path) _ek_path="$_ek_arg" ;;
    esac
    case "$_ek_arg" in
      --path=*) _ek_path="${_ek_arg#--path=}" ;;
    esac
    _ek_prev="$_ek_arg"
  done
  # An empty value or an unsubstituted `${user_config...}` token means the
  # option was not supplied: fall back to the default.
  case "$_ek_path" in
    '' | *'${'*) _ek_path="$DEFAULT_KNOWLEDGE_PATH" ;;
  esac
  case "$_ek_path" in
    '~') _ek_dir="$HOME" ;;
    '~/'*) _ek_dir="${HOME}/${_ek_path#\~/}" ;;
    *) _ek_dir="$_ek_path" ;;
  esac
}

_ensure_knowledge_dir() {
  _resolve_knowledge_dir "$@"
  _needs_init "$_ek_dir" || return 0
  # Prepare the release, which may download, and then look again: `init`
  # commits what is in the folder, so the two should be close together.
  _uv_run athenaeum --version >&2 || return 0
  _needs_init "$_ek_dir" || return 0
  echo "[athenaeum plugin] knowledge directory ${_ek_dir} is not set up -- running athenaeum init." >&2
  _restore_marker "$_ek_dir" || return 0
  _uv_run athenaeum init --path "$_ek_dir" >&2 || true
}

# ---------------------------------------------------------------------------
# Liveness check for an existing $LOCK_DIR (issue athenaeum#2368 follow-up,
# PR athenaeum#2575 review). A worker that dies before reaching its own
# `rm -rf "$LOCK_DIR"` -- SIGKILL, the session closing, a reboot mid-build
# -- must not wedge this lock forever; every future --ensure-ready would
# otherwise read the bare `[ -d "$LOCK_DIR" ]` as "still preparing" with no
# self-recovery. "Live" requires BOTH a readable, currently-running PID AND
# a recorded start time inside the timeout above -- any missing/unreadable
# liveness datum (the worker died before writing it, or a reboot wiped
# /proc but left the directory on a persistent cache) reads as STALE, never
# as live by default. `kill -0`/`date +%s` only -- no GNU-only `date`
# flags -- this runs on an operator's Mac, not in CI.
# ---------------------------------------------------------------------------
_lock_is_live() {
  _ll_dir="$1"
  _ll_now=$(date +%s 2>/dev/null) || return 1

  _ll_started=""
  [ -f "${_ll_dir}/started-at" ] && _ll_started=$(cat "${_ll_dir}/started-at" 2>/dev/null)
  case "$_ll_started" in
    '' | *[!0-9]*) return 1 ;; # missing/unreadable/non-numeric -- stale, not live
  esac
  if [ "$(( _ll_now - _ll_started ))" -gt "$STALE_LOCK_TIMEOUT_SECONDS" ]; then
    return 1 # too old, regardless of what the pid file says
  fi

  _ll_pid=""
  [ -f "${_ll_dir}/pid" ] && _ll_pid=$(cat "${_ll_dir}/pid" 2>/dev/null)
  case "$_ll_pid" in
    '' | *[!0-9]*) return 1 ;; # missing/unreadable/non-numeric -- stale, not live
  esac
  kill -0 "$_ll_pid" 2>/dev/null
}

# ---------------------------------------------------------------------------
# Background worker -- invoked as `"$0" --prepare`, only by this script's
# own --ensure-ready branch below (never directly by a hook or .mcp.json).
# Owns the lock end-to-end ON THE NORMAL PATH: creates the ready marker on
# success, always clears the lock whether it succeeded or not (AC4's "first
# run while pending" state is exactly the window between lock-creation in
# --ensure-ready and marker-creation below). If this process is killed
# before reaching its own `rm -rf "$LOCK_DIR"` below, the lock is instead
# reclaimed by a LATER --ensure-ready's `_lock_is_live` staleness check --
# this function does not need to defend against its own death, only do the
# right thing when it runs to completion.
# ---------------------------------------------------------------------------
if [ "${1:-}" = "--prepare" ]; then
  mkdir -p "$PLUGIN_CACHE_DIR" 2>/dev/null || true
  {
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] prepare: start pin=${PINNED_VERSION}"
    if _uv_run athenaeum --version; then
      : > "$READY_MARKER"
      echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] prepare: ready"
    else
      echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] prepare: failed, will retry on next session"
    fi
  } >>"$PREPARE_LOG" 2>&1
  rm -rf "$LOCK_DIR" 2>/dev/null || true
  exit 0
fi

# ---------------------------------------------------------------------------
# AC4: never-blocking hook mode.
# ---------------------------------------------------------------------------
if [ "${1:-}" = "--ensure-ready" ]; then
  if [ -f "$READY_MARKER" ]; then
    echo "[athenaeum plugin] athenaeum ${PINNED_VERSION} is ready."
    exit 0
  fi

  _restarted_after_stale=0
  if [ -d "$LOCK_DIR" ]; then
    if _lock_is_live "$LOCK_DIR"; then
      echo "[athenaeum plugin] still preparing athenaeum ${PINNED_VERSION} via uv (first run) -- recall runs in reduced/FTS5-only mode until this finishes; see ${PREPARE_LOG}."
      exit 0
    fi
    # Stale: the worker that held this lock is gone (dead PID, missing
    # liveness data, or past STALE_LOCK_TIMEOUT_SECONDS) without ever
    # reaching its own cleanup. Reclaim and restart rather than leaving a
    # future session reading "still preparing" forever.
    rm -rf "$LOCK_DIR" 2>/dev/null || true
    _restarted_after_stale=1
  fi

  mkdir -p "$PLUGIN_CACHE_DIR" 2>/dev/null || true
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    date +%s > "${LOCK_DIR}/started-at" 2>/dev/null || true
    nohup "$0" --prepare >>"$PREPARE_LOG" 2>&1 &
    _worker_pid=$!
    echo "$_worker_pid" > "${LOCK_DIR}/pid" 2>/dev/null || true
    disown 2>/dev/null || true
    if [ "$_restarted_after_stale" = "1" ]; then
      echo "[athenaeum plugin] previous attempt to prepare athenaeum ${PINNED_VERSION} via uv appears to have died without finishing -- restarting it. recall runs in reduced/FTS5-only mode until this finishes; see ${PREPARE_LOG}."
    else
      echo "[athenaeum plugin] still preparing athenaeum ${PINNED_VERSION} via uv (first run, just started) -- recall runs in reduced/FTS5-only mode until this finishes; see ${PREPARE_LOG}."
    fi
  else
    # Lost the race to another concurrent --ensure-ready; same message.
    echo "[athenaeum plugin] still preparing athenaeum ${PINNED_VERSION} via uv (first run) -- recall runs in reduced/FTS5-only mode until this finishes; see ${PREPARE_LOG}."
  fi
  exit 0
fi

# ---------------------------------------------------------------------------
# The hooks that run the pinned release (athenaeum#3768, athenaeum#4371),
# never an athenaeum on PATH. Only once the ready marker exists, and always
# `--offline`, so no hook ever downloads anything: before that they print
# nothing and exit 0, while --ensure-ready prepares the release. A source
# checkout named by ATHENAEUM_SRC is not the pinned release, and
# PYTHONSAFEPATH keeps the current folder off `sys.path`.
# ---------------------------------------------------------------------------

# Python from the pinned release. --index-hook names this script as
# ATHENAEUM_PYTHON, so session-start-recall.sh's `"$PYTHON" -c ...` calls land
# here, including those of the background build it leaves running.
if [ "${1:-}" = "-c" ]; then
  unset ATHENAEUM_SRC
  export PYTHONSAFEPATH=1
  _uv_exec --offline python "$@"
fi

# The folder a hook would open. The two adapter hooks resolve the knowledge
# root the way the adapter does; the index script takes the wiki's parent.
_hook_store_dir() {
  if [ "$1" = --index-hook ]; then
    _hs_dir="${KNOWLEDGE_WIKI_PATH:-${KNOWLEDGE_ROOT:-$HOME/knowledge}/wiki}"
    _hs_dir="${_hs_dir%/}"
    _hs_dir="${_hs_dir%/*}"
    return
  fi
  _hs_dir="${KNOWLEDGE_ROOT:-}"
  if [ -z "$_hs_dir" ] && [ -f "${CACHE_DIR}/config.env" ]; then
    _hs_dir=$(sed -n 's/^KNOWLEDGE_ROOT=//p' "${CACHE_DIR}/config.env" | tail -n 1)
  fi
  _hs_dir="${_hs_dir:-$HOME/knowledge}"
}

# $1 as one single-quoted shell word.
_sh_quote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# Whether the notice about folder $1 has not been shown in the last day.
_first_today() {
  _ft_key=$(printf '%s' "$1" | cksum)
  _ft_mark="${PLUGIN_CACHE_DIR}/not-set-up/${_ft_key// /-}"
  _ft_now="${PLUGIN_CACHE_DIR}/not-set-up/.now"
  mkdir -p "${_ft_mark%/*}" 2>/dev/null
  { : >"$_ft_now"; } 2>/dev/null
  # A mark dated in the future (a clock that was wrong) counts as old.
  [ -n "$(find "$_ft_mark" -mmin -1440 2>/dev/null)" ] && ! [ "$_ft_mark" -nt "$_ft_now" ] && return 1
  { : >"$_ft_mark"; } 2>/dev/null
  return 0
}

# Opening a folder writes into it, so no hook goes near one that is not set up:
# that is `init`'s job (athenaeum#4373). For a folder the server will not set
# up either, say so at session start, with the command that does.
_require_store() {
  _hook_store_dir "$1"
  _is_set_up "$_hs_dir" && return 0
  if [ "$1" = --session-start-hook ] && [ -e "$_hs_dir" ] && ! _needs_init "$_hs_dir" &&
    _first_today "$_hs_dir"; then
    printf '{"systemMessage": "[athenaeum plugin] %s is not set up as a knowledge store, so the search index and recall on each message are off. The plugin does not change a folder holding files it does not recognise. If this is meant to be your knowledge store, run: %s (this adds athenaeum files there and, if it is not a git repository yet, commits what is in it)."}\n' \
      "$(_json_escape "$_hs_dir")" \
      "$(_json_escape "$(_sh_quote "$_self") init --path $(_sh_quote "$_hs_dir")")"
  fi
  exit 0
}

case "$0" in
  /*) _self="$0" ;;
  *) _self="${PWD:-.}/$0" ;;
esac

case "${1:-}" in
  --session-start-hook | --index-hook | --user-prompt-hook)
    [ -f "$READY_MARKER" ] || exit 0
    _PINNED_HOOK=1
    unset ATHENAEUM_SRC
    export PYTHONSAFEPATH=1
    ;;
esac

case "${1:-}" in
  --session-start-hook)
    _require_store "$1"
    _run_hook decision-queue _uv_run --offline athenaeum-claude-hook --session-start
    ;;
  --user-prompt-hook)
    _require_store "$1"
    _run_hook prompt-recall _uv_run --offline athenaeum-claude-hook
    ;;
  --index-hook)
    _require_store "$1"
    export ATHENAEUM_PYTHON="$_self"
    _run_hook knowledge-index "$2"
    ;;
esac

# ---------------------------------------------------------------------------
# `/athenaeum:compile` (athenaeum#4374): compile pending notes into wiki pages,
# then report. The full output of `run` is long, so it goes to a log file and
# only the result lines are printed. `--max-runtime` stops the run cleanly
# (exit 75) before the 10-minute limit of the tool call that started this.
# `--wait` is short so a second compile says so instead of hanging.
# Like the hooks, it opens only a folder that is set up as a store: `init` has
# run above if it may, and otherwise the command says what to run.
# ---------------------------------------------------------------------------
if [ "${1:-}" = "compile" ]; then
  _ensure_knowledge_dir "$@"
  if ! _is_set_up "$_ek_dir"; then
    echo "athenaeum compile: exit code 1, knowledge folder ${_ek_dir}"
    echo "error: this folder is not set up as a knowledge store, so nothing was compiled and nothing in it was changed."
    echo "Claude: do not run the next command without asking the user first. It adds athenaeum files to the folder and, if it is not a git repository yet, commits what is in it. If this is meant to be the user's knowledge store, they can run:"
    echo "  $(_sh_quote "$_self") init --path $(_sh_quote "$_ek_dir")"
    exit 1
  fi
  mkdir -p "$PLUGIN_CACHE_DIR" 2>/dev/null || true
  _log="${PLUGIN_CACHE_DIR}/compile.log"
  _uv_run athenaeum run \
    --path "$_ek_dir" --max-runtime 480 --wait 30 >"$_log" 2>&1
  _rc=$?
  echo "athenaeum compile: exit code ${_rc}, knowledge folder ${_ek_dir}"
  _shown=0
  while IFS= read -r _line; do
    case "$_line" in
      *'] Done'* | *'No raw files to process'* | *'Nothing compiled:'* | *' ERROR '* | *'error:'* | 'WARNING: '* | '{"command"'*)
        echo "${_line:0:500}"
        _shown=$((_shown + 1))
        [ "$_shown" -ge 15 ] && break
        ;;
    esac
  done <"$_log"
  # Nothing recognised: show the end of the log rather than nothing.
  if [ "$_shown" = 0 ]; then
    tail -n 15 "$_log"
  fi
  _uv_run athenaeum status --path "$_ek_dir" 2>/dev/null |
    while IFS= read -r _line; do
      case "$_line" in
        'Raw files pending:'* | 'Wiki entities:'* | 'Last compile:'* | '  why:'*) echo "$_line" ;;
      esac
    done
  echo "Full log: ${_log}"
  exit "$_rc"
fi

# ---------------------------------------------------------------------------
# Passthrough mode (.mcp.json's command): run the pinned release for real.
# `uv run` materializes the environment itself on a cold cache -- this is
# allowed to block, unlike --ensure-ready above.
# ---------------------------------------------------------------------------
if [ "${1:-}" = "serve" ]; then
  _ensure_knowledge_dir "$@"
  # Rebuild the args with `--path` pinned to the resolved directory.
  _n=$#
  _prev=""
  _has_path=0
  while [ "$_n" -gt 0 ]; do
    _a="$1"
    shift
    _n=$((_n - 1))
    if [ "$_prev" = "--path" ]; then
      set -- "$@" "$_ek_dir"
      _has_path=1
    else
      case "$_a" in
        --path=*) set -- "$@" "--path=${_ek_dir}"; _has_path=1 ;;
        *) set -- "$@" "$_a" ;;
      esac
    fi
    _prev="$_a"
  done
  if [ "$_has_path" = 0 ]; then
    set -- "$@" --path "$_ek_dir"
  fi
fi
# The `init` the session-start notice names: it has to end in a complete
# configuration on a store left half made, too.
if [ "${1:-}" = "init" ]; then
  _resolve_knowledge_dir "$@"
  _restore_marker "$_ek_dir" || exit 1
fi
_uv_exec athenaeum "$@"
