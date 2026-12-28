#!/bin/bash
# LedgerLens: start everything (Colima, database, viewer) and bring the data up to date.
# Double-click in Finder, or run in Terminal.
#   --start-only   start everything, do not update the data
#   --no-open      do not open the browser
# Exit code: 0 all fine, 1 something failed, 2 unknown option, 3 another update is running.

# Finder gives a minimal PATH. Added at the end, so a tool already on PATH wins.
PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
export PATH
# Talk to Colima for this script only; the user's own Docker context is not touched.
unset DOCKER_HOST
export DOCKER_CONTEXT=colima

VIEWER_URL="http://127.0.0.1:8081"
WEB_URL="http://127.0.0.1:8082"
UPDATE=1
OPEN=1
for arg in "$@"; do
  case "$arg" in
    --start-only) UPDATE=0 ;;
    --no-open) OPEN=0 ;;
    -h | --help)
      echo "Usage: LedgerLens.command [--start-only] [--no-open]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: LedgerLens.command [--start-only] [--no-open]" >&2
      exit 2
      ;;
  esac
done

ROOT=$(cd "$(dirname "$0")" && pwd -P) || exit 1
cd "$ROOT" || exit 1
PY="$ROOT/.venv/bin/python"
mkdir -p "$ROOT/data/logs"

# ---- one update at a time ------------------------------------------------------------------
# The lock is a symlink holding "pid|start time of that process": creating it is atomic, and a
# crashed run (dead pid, or a pid reused later by another process) never blocks the next one.
LOCK="$ROOT/data/.update.lock"
# The time is read in one fixed language and zone, or a live lock could look stale (web.py too).
proc_start() { LC_ALL=C TZ=UTC ps -o lstart= -p "$1" 2>/dev/null | sed 's/^ *//; s/ *$//'; }
MY_LOCK="$$|$(proc_start $$)"
HAVE_LOCK=0

if [ "$UPDATE" = 1 ]; then
  if ! ln -s "$MY_LOCK" "$LOCK" 2>/dev/null; then
    held=$(readlink "$LOCK" 2>/dev/null)
    held_pid=${held%%|*}
    held_start=${held#*|}
    if [ -n "$held_pid" ] && [ -n "$held_start" ] && [ "$(proc_start "$held_pid")" = "$held_start" ]; then
      echo "Another LedgerLens update is already running (started $held_start)."
      echo "Wait for it to finish. Nothing was changed."
      exit 3
    fi
    rm -f "$LOCK"
    if ! ln -s "$MY_LOCK" "$LOCK" 2>/dev/null; then
      echo "Another LedgerLens update has just started. Nothing was changed."
      exit 3
    fi
  fi
  HAVE_LOCK=1
fi

# ---- log (the 20 latest are kept) and clean-up ---------------------------------------------
LOG="$ROOT/data/logs/ledgerlens-$(date +%Y%m%d-%H%M%S).log"
: >"$LOG"
ls -1t "$ROOT"/data/logs/ledgerlens-*.log 2>/dev/null | tail -n +21 | while IFS= read -r old; do
  rm -f "$old"
done
TMP=$(mktemp -d "${TMPDIR:-/tmp}/ledgerlens.XXXXXX") || exit 1
CAFFEINATE_PID=""

cleanup() {
  [ -n "$CAFFEINATE_PID" ] && kill "$CAFFEINATE_PID" 2>/dev/null
  [ "$HAVE_LOCK" = 1 ] && [ "$(readlink "$LOCK" 2>/dev/null)" = "$MY_LOCK" ] && rm -f "$LOCK"
  rm -rf "$TMP"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

say() { printf '%s\n' "$*"; printf '%s\n' "$*" >>"$LOG"; }
note() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" >>"$LOG"; }

PROBLEMS=""
problem() {
  PROBLEMS="$PROBLEMS$*
"
  note "PROBLEM: $*"
}
die() {
  say ""
  say "Stopped: $*"
  say "Details: ${LOG#"$ROOT"/}"
  exit 1
}

# ---- keep the Mac awake while updating (ends with this script, even if it is killed) -------
if [ "$UPDATE" = 1 ] && command -v caffeinate >/dev/null 2>&1; then
  caffeinate -i -s -w $$ >/dev/null 2>&1 &
  CAFFEINATE_PID=$!
fi

say "LedgerLens $([ "$UPDATE" = 1 ] && echo "update" || echo "start") - $(date '+%Y-%m-%d %H:%M')"

# ---- Colima and Docker ---------------------------------------------------------------------
command -v colima >/dev/null 2>&1 || die "Colima is not installed (brew install colima)."
command -v docker >/dev/null 2>&1 || die "Docker is not installed (brew install docker)."
if colima status >>"$LOG" 2>&1; then
  say "Colima:   already running"
else
  say "Colima:   starting (can take a minute)..."
  colima start >>"$LOG" 2>&1 || die "Colima could not start."
  say "Colima:   started"
fi
i=0
until docker info >/dev/null 2>&1; do
  i=$((i + 1))
  [ "$i" -ge 30 ] && die "Docker does not answer, although Colima is running."
  sleep 1
done

# ---- containers ----------------------------------------------------------------------------
running() { docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null; }
db_query() {
  docker exec ledgerlens-db psql -h 127.0.0.1 -U ledgerlens -d ledgerlens -tA -F '|' -c "$1" 2>>"$LOG"
}

DB_OK=0
case "$(running ledgerlens-db)" in
  true) say "Database: already running" ;;
  false)
    say "Database: starting..."
    docker start ledgerlens-db >>"$LOG" 2>&1 || problem "The database container could not be started."
    ;;
  *)
    say "Database: container not found, creating it (make db-up)..."
    make db-up >>"$LOG" 2>&1 || problem "The database container could not be created."
    ;;
esac
i=0
while [ "$i" -lt 90 ]; do
  if [ "$(db_query 'SELECT 1')" = "1" ]; then
    DB_OK=1
    break
  fi
  i=$((i + 1))
  sleep 1
done
if [ "$DB_OK" = 1 ]; then
  say "Database: ready"
else
  problem "The database did not accept queries within 90 seconds, so nothing was updated."
fi

VIEWER_UP=0
case "$(running ledgerlens-viewer)" in
  true)
    VIEWER_UP=1
    say "Viewer:   already running"
    ;;
  false)
    if docker start ledgerlens-viewer >>"$LOG" 2>&1; then
      VIEWER_UP=1
      say "Viewer:   started"
    else
      problem "The viewer container could not be started."
    fi
    ;;
  *) say "Viewer:   container not found, skipped (the database works without it)" ;;
esac

# ---- page to add companies (keeps running after this script ends) ---------------------------
web_answers() { curl -s -m 2 "$WEB_URL/" 2>/dev/null | grep -q LedgerLens; }
WEB_UP=0
if web_answers; then
  WEB_UP=1
  say "Page:     already running"
elif [ -x "$PY" ]; then
  nohup "$PY" -m ledgerlens web </dev/null >>"$ROOT/data/logs/web.log" 2>&1 &
  i=0
  while [ "$i" -lt 30 ] && [ "$WEB_UP" = 0 ]; do
    sleep 1
    web_answers && WEB_UP=1
    i=$((i + 1))
  done
  if [ "$WEB_UP" = 1 ]; then
    say "Page:     started"
  else
    problem "The page to add companies could not be started (see data/logs/web.log)."
  fi
fi

# ---- update --------------------------------------------------------------------------------
documents_before=""
if [ "$DB_OK" = 1 ]; then
  documents_before=$(db_query 'SELECT count(*) FROM documents')
fi

# Runs "python -m ledgerlens ARGS"; prints its last line of output, or one plain sentence if it
# failed. Everything it printed goes to the log; the screen never gets raw error text.
step() {
  label=$1
  what=$2
  shift 2
  note "run: ledgerlens $*"
  "$PY" -m ledgerlens "$@" >"$TMP/out" 2>"$TMP/err"
  rc=$?
  { echo "--- $label (exit code $rc) ---"; cat "$TMP/out" "$TMP/err"; } >>"$LOG"
  if [ "$rc" = 0 ]; then
    say "  $label: $(tail -n 1 "$TMP/out")"
    return 0
  fi
  failed=$(grep -c '^FAILED' "$TMP/err")
  if grep -q 'SEC_USER_AGENT' "$TMP/err"; then
    sentence="the SEC contact (SEC_USER_AGENT) is missing in the .env file."
  elif grep -Eqi 'blocked by SEC|HTTP (403|429)' "$TMP/err" "$TMP/out"; then
    sentence="the SEC is limiting requests right now; try again in a few minutes."
  elif grep -q 'Traceback' "$TMP/err"; then
    sentence="it stopped on an unexpected error."
  elif [ "$failed" -gt 0 ]; then
    sentence="$failed could not be done; the rest was."
  else
    sentence="it did not finish (code $rc)."
  fi
  say "  $label: PROBLEM"
  problem "$what: $sentence"
  return 1
}

if [ "$UPDATE" = 1 ] && [ "$DB_OK" = 1 ]; then
  if [ ! -x "$PY" ]; then
    problem "The Python environment (.venv) is missing; run: make setup"
  elif ! "$PY" -m ledgerlens.db >"$TMP/out" 2>"$TMP/err"; then
    { echo "--- migrate failed ---"; cat "$TMP/out" "$TMP/err"; } >>"$LOG"
    problem "The database structure could not be updated, so nothing else was run."
  else
    cat "$TMP/out" >>"$LOG"
    say "Migrations: $(tail -n 1 "$TMP/out")"
    # No answer at all (DNS or connection failure) means no internet; any HTTP answer is fine.
    if curl -s -m 15 -o /dev/null https://www.sec.gov/ >>"$LOG" 2>&1; then
      step "Looking for new filings" "Looking for new filings" discover
      step "Downloading" "Downloading documents" download
    else
      say "  No connection to the SEC (no internet?). Skipping discover and download."
      problem "The SEC could not be reached, so new filings were not looked for or downloaded."
    fi
    step "Reading documents" "Reading documents" process
    step "Indexing for search" "Indexing for search" index
  fi
fi

# ---- summary -------------------------------------------------------------------------------
say ""
say "Summary"
if [ "$DB_OK" = 1 ]; then
  stats=$(db_query "SELECT count(*), coalesce(to_char(max(published_at), 'YYYY-MM-DD'), '-'),
      count(*) FILTER (WHERE status = 'failed'),
      count(*) FILTER (WHERE status IN ('queued', 'downloaded')),
      count(*) FILTER (WHERE status = 'parsed' AND indexed_at IS NULL) FROM documents")
  IFS='|' read -r total newest failed waiting unindexed <<EOF
$stats
EOF
  if [ "$UPDATE" = 1 ] && [ -n "$documents_before" ] && [ -n "$total" ]; then
    say "  New filings added:  $((total - documents_before))"
  fi
  say "  Total documents:    ${total:-?}"
  say "  Newest filing:      ${newest:-?}"
  [ "${failed:-0}" -gt 0 ] && say "  Documents marked failed: $failed"
  [ "${waiting:-0}" -gt 0 ] && say "  Waiting to be downloaded or read: $waiting"
  [ "${unindexed:-0}" -gt 0 ] && say "  Waiting to be indexed: $unindexed"
fi
if [ -n "$PROBLEMS" ]; then
  say "  Problems:"
  printf '%s' "$PROBLEMS" | while IFS= read -r line; do say "    - $line"; done
  say "  The database and the viewer are still running."
else
  say "  Problems:           none"
fi
if [ "$VIEWER_UP" = 1 ]; then
  say "  Viewer:             $VIEWER_URL"
fi
if [ "$WEB_UP" = 1 ]; then
  say "  Add companies:      $WEB_URL"
fi
say "  Log:                ${LOG#"$ROOT"/}"

if [ "$OPEN" = 1 ]; then
  if [ "$WEB_UP" = 1 ]; then
    open "$WEB_URL" >>"$LOG" 2>&1
  elif [ "$VIEWER_UP" = 1 ]; then
    open "$VIEWER_URL" >>"$LOG" 2>&1
  fi
fi

[ -z "$PROBLEMS" ]
