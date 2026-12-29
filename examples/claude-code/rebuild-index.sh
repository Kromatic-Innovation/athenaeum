#!/usr/bin/env bash
# Out-of-band knowledge index rebuild — for SessionEnd or on-demand use.
#
# `session-start-recall.sh` builds the index synchronously at session start.
# That works for small wikis but becomes painful (~45s+) once the wiki
# has thousands of pages. This script is the deferred-rebuild alternative:
# wire it into a SessionEnd hook (detached via `nohup ... &`) so the
# rebuild happens between sessions instead of on the critical path.
#
# Uses an atomic directory lock at $CACHE_DIR/rebuild.lock to prevent
# concurrent rebuilds when multiple sessions exit at once. Stale locks
# (>1h old) are reclaimed automatically.
#
# Reads backend selection from $CACHE_DIR/config.env (written by
# session-start-recall.sh on a prior run). Defaults to vector (issue
# athenaeum#1825; fts5 is the opt-out written into config.env when
# athenaeum.yaml names it explicitly).
#
# Configure as a SessionEnd hook in ~/.claude/settings.json:
#   "SessionEnd": [{
#     "hooks": [{
#       "type": "command",
#       "command": "nohup /path/to/rebuild-index.sh >/dev/null 2>&1 &"
#     }]
#   }]
#
# Environment variables:
#   KNOWLEDGE_ROOT       Knowledge base root (default: ~/knowledge)
#   KNOWLEDGE_WIKI_PATH  Wiki directory (default: $KNOWLEDGE_ROOT/wiki)
#   ATHENAEUM_PYTHON     Python interpreter with athenaeum deps
#   ATHENAEUM_SRC        Path to athenaeum source checkout (optional)

set -euo pipefail

# ── Kill switch (issue athenaeum#379) ───────────────────────────────────────────────
# Honour ~/.cache/athenaeum/disabled (+ ATHENAEUM_DISABLED). Mirrors
# athenaeum.killswitch.is_disabled("recall"): the "all" scope no-ops every
# hook; the "compile" scope leaves recall on. Costs no Python startup.
__athenaeum_recall_disabled() {
  # Normalize like killswitch._env_scope()'s `raw.strip().lower()`. `read`
  # with default IFS strips leading/trailing whitespace while preserving
  # internal (so `tr ue` stays unrecognised, matching Python). The case
  # patterns fold case explicitly: `${_val,,}` is bash 4.0+ and stock macOS
  # ships bash 3.2.57 -- see the athenaeum#1104 / athenaeum#1343 precedents
  # in user-prompt-recall.sh. Both constructs are fork-free.
  local _val=""
  read -r _val <<< "${ATHENAEUM_DISABLED:-}" || true
  case "$_val" in
    1 | [Tt][Rr][Uu][Ee] | [Yy][Ee][Ss] | [Oo][Nn] | [Aa][Ll][Ll]) return 0 ;;
    [Cc][Oo][Mm][Pp][Ii][Ll][Ee]) return 1 ;;
  esac
  local f="${ATHENAEUM_CACHE_DIR:-$HOME/.cache/athenaeum}/disabled"
  [ -f "$f" ] || return 1
  grep -Eq '"scope"[[:space:]]*:[[:space:]]*"compile"|^[[:space:]]*compile[[:space:]]*$' "$f" 2>/dev/null && return 1
  return 0
}
__athenaeum_recall_disabled && exit 0

KNOWLEDGE_ROOT="${KNOWLEDGE_ROOT:-$HOME/knowledge}"
WIKI_ROOT="${KNOWLEDGE_WIKI_PATH:-$KNOWLEDGE_ROOT/wiki}"
# The folder the per-prompt hook reads, `~` expanded as it does (athenaeum#4389).
CACHE_DIR="${ATHENAEUM_CACHE_DIR:-$HOME/.cache/athenaeum}"
case "$CACHE_DIR" in
  '~') CACHE_DIR="$HOME" ;;
  '~/'*) CACHE_DIR="$HOME/${CACHE_DIR#\~/}" ;;
esac
CONFIG_ENV="${CACHE_DIR}/config.env"
LOCK_DIR="${CACHE_DIR}/rebuild.lock"
LOG_FILE="${CACHE_DIR}/rebuild.log"
PYTHON="${ATHENAEUM_PYTHON:-python3}"

[ -d "$WIKI_ROOT" ] || exit 0

mkdir -p "$CACHE_DIR"

# ── Atomic lock acquisition ──────────────────────────────────────────────
# `mkdir` is atomic on POSIX. Either we own the lock or someone else does
# and we exit cheaply. Stale locks (>1h) are reclaimed — covers the case
# where a prior rebuild crashed without releasing.
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  lock_age=0
  if ctime_mac="$(stat -f %c "$LOCK_DIR" 2>/dev/null)"; then
    lock_age=$(( $(date +%s) - ctime_mac ))
  elif ctime_linux="$(stat -c %Y "$LOCK_DIR" 2>/dev/null)"; then
    lock_age=$(( $(date +%s) - ctime_linux ))
  fi
  if [ "$lock_age" -gt 3600 ]; then
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] rebuild: stale lock (${lock_age}s old), reclaiming" >> "$LOG_FILE"
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR"
  else
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] rebuild: another rebuild in progress (lock ${lock_age}s old), skipping" >> "$LOG_FILE"
    exit 0
  fi
fi
trap 'rm -rf "$LOCK_DIR"' EXIT

# ── Read backend ─────────────────────────────────────────────────────────
if [ -f "$CONFIG_ENV" ]; then
  # shellcheck disable=SC1090
  source "$CONFIG_ENV"
fi
SEARCH_BACKEND="${SEARCH_BACKEND:-vector}"

# ── Delegate to athenaeum.search ─────────────────────────────────────────
start_ts="$(date +%s)"

# Builds every index the backend reads, in one call: for `vector` that is the
# vector index and the FTS5 index beside it (athenaeum#4418).
_run_python_build() {
  "$PYTHON" -c "
import logging, sys, os
src = os.environ.get('ATHENAEUM_SRC', '')
if src:
    sys.path.insert(0, os.path.join(src, 'src'))
from pathlib import Path
try:
    from athenaeum.search import refresh_search_indexes
except ImportError:
    sys.exit('rebuild: REFUSED: this script needs a newer athenaeum package; upgrade it')
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import facade_for, load_config, location_of
wiki = Path(sys.argv[1])
try:
    config = load_config(wiki.parent)
    store = facade_for(wiki.parent, config)
    location = location_of(store, wiki, 'wiki')
    # A hook says nothing about an intake folder that is not there; commands do.
    logging.getLogger('athenaeum.config').setLevel(logging.ERROR)
except Exception as e:
    print(f'rebuild: REFUSED: {e}', file=sys.stderr)
    sys.exit(1)
# With no caller set, relevance-policy.md cannot be read and its 'never' notes get indexed.
with acting_as(RequestContext.system('hook')):
    built = refresh_search_indexes(
        store, Path(sys.argv[2]), backend=sys.argv[3], config=config, wiki_location=location
    )
if built.vector_unavailable is not None:
    print(f'vector backend unavailable: {built.vector_unavailable}', file=sys.stderr)
print(f'{built.backend} index: {built.pages} pages')
" "$WIKI_ROOT" "$CACHE_DIR" "$SEARCH_BACKEND" 2>&1
}

{
  echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] rebuild: start backend=${SEARCH_BACKEND}"

  case "$SEARCH_BACKEND" in
    vector | fts5) _run_python_build ;;
    *)
      echo "unknown search backend: $SEARCH_BACKEND" >&2
      exit 1
      ;;
  esac

  duration=$(( $(date +%s) - start_ts ))
  echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] rebuild: done duration=${duration}s"
} >> "$LOG_FILE" 2>&1
