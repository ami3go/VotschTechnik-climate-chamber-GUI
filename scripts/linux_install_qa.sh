#!/usr/bin/env bash
# Clean-machine install QA for Linux: does what an operator does on a fresh
# machine, then checks the result. Meant for a pristine container or VM
# (for example a distrobox with its own empty HOME); see docs/CLEAN_MACHINE_QA.md.
#
#   bash linux_install_qa.sh [--ref v1.0.0rc1] [--expect-sha <sha>] [--tests] [--out DIR]
#
# Steps: prerequisites (apt), clone the tag from GitHub, `python3 setup_environment.py`
# (web app + the pinned Vötsch driver), `pip check`, then start the server with
# fresh data and check: version, loopback-only listener, /login, local icon sprite,
# path-traversal refusal, no dashboard content for an unauthenticated visitor,
# private data directories, backup/verify without secret keys, restart after
# `kill -9`. --tests also runs the offline suite on the installed copy.
#
# The server runs its SIMULATOR on 127.0.0.1; no chamber, network device or
# credential is used. Writes only under $HOME and --out.
set -u
REF="v1.0.0rc1"; EXPECT_SHA=""; RUN_TESTS=0; OUT=""
REPO_URL="https://github.com/ami3go/VotschTechnik-climate-chamber-GUI"
while [ $# -gt 0 ]; do
  case "$1" in
    --ref) REF="$2"; shift 2;;
    --expect-sha) EXPECT_SHA="$2"; shift 2;;
    --tests) RUN_TESTS=1; shift;;
    --out) OUT="$2"; shift 2;;
    *) echo "unknown option $1" >&2; exit 2;;
  esac
done
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="${OUT:-$HOME/qa-results}/$STAMP"
mkdir -p "$OUT"; LOG="$OUT/log.txt"; RESULTS="$OUT/results.tsv"; : > "$RESULTS"
PORT=18801; SERVER_PID=""; FAILED=0; TOTAL=0
log() { printf '%s %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$LOG"; }
check() {  # check NAME STATUS(0=ok) DETAIL
  TOTAL=$((TOTAL+1)); local status="PASS"; [ "$2" -eq 0 ] || { status="FAIL"; FAILED=$((FAILED+1)); }
  printf '%s\t%s\t%s\n' "$status" "$1" "$3" >> "$RESULTS"; log "$(printf '%-5s %s  %s' "$status" "$1" "$3")"
}
stop_server() { [ -n "$SERVER_PID" ] && kill -9 "$SERVER_PID" 2>/dev/null; SERVER_PID=""; pkill -9 -f "chamber_web|main.py --qa" 2>/dev/null; true; }
wait_http() {  # wait_http URL SECONDS -> prints status code or 000
  local end=$((SECONDS + $2)) code=000
  while [ $SECONDS -lt $end ]; do
    code=$(curl -s -o /dev/null -m 4 -w '%{http_code}' "$1" 2>/dev/null || true)
    [ "$code" = 200 ] && break; sleep 2
  done; printf '%s' "$code"
}
start_server() {  # start_server TAG
  ( cd "$SRC" && CHAMBER_PORT=$PORT nohup .venv/bin/python main.py > "$OUT/server-$1.log" 2>&1 & echo $! > "$OUT/server.pid" )
  SERVER_PID=$(cat "$OUT/server.pid")
}
trap 'stop_server; log "SUMMARY: $TOTAL checks, $FAILED failed"; echo "$TOTAL checks, $FAILED failed" > "$OUT/DONE.txt"' EXIT

log "Clean-machine install QA start ($STAMP)"
. /etc/os-release 2>/dev/null; log "OS: ${PRETTY_NAME:-unknown}; kernel $(uname -r); user $(id -un); python3 $(python3 --version 2>&1 | cut -d' ' -f2 || echo none)"
log "Free space: $(df -h "$HOME" | awk 'NR==2{print $4}')"
check "clean machine: no previous installation data" "$([ ! -e "$HOME/.chamber_web" ] && [ ! -e "$HOME/.local/state/climate-chamber" ] && echo 0 || echo 1)" "no ~/.chamber_web, no climate-chamber state"

# ---- 1. prerequisites an operator installs -------------------------------------------
if command -v sudo >/dev/null 2>&1; then SUDO=sudo; else SUDO=""; fi
{ $SUDO apt-get update -qq && DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y -qq python3 python3-venv python3-pip git ca-certificates curl iproute2 procps; } > "$OUT/apt.log" 2>&1
check "prerequisites install (python3, venv, git, curl)" $? "see apt.log"
PYV=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "?")
check "Python version is one the project supports (3.10-3.12)" "$(python3 -c 'import sys; sys.exit(0 if (3,10) <= sys.version_info[:2] <= (3,12) else 1)' 2>/dev/null; echo $?)" "python $PYV"

# ---- 2. get the release ------------------------------------------------------------------
SRC="$HOME/climate-chamber"
git clone --quiet --depth 1 --branch "$REF" "$REPO_URL" "$SRC" > "$OUT/clone.log" 2>&1
check "clone tag $REF from GitHub" $? "$REPO_URL"
SHA=$(git -C "$SRC" rev-parse HEAD 2>/dev/null || echo none)
if [ -n "$EXPECT_SHA" ]; then check "tag points at the expected commit" "$([ "${SHA:0:${#EXPECT_SHA}}" = "$EXPECT_SHA" ] && echo 0 || echo 1)" "$SHA"; else log "commit: $SHA"; fi
cd "$SRC" || exit 1

# ---- 3. the documented install -----------------------------------------------------------
python3 setup_environment.py > "$OUT/setup.log" 2>&1
check "python3 setup_environment.py (web app + pinned driver)" $? "$(tail -1 "$OUT/setup.log" | cut -c1-120)"
python3 setup_environment.py --check-driver > "$OUT/check-driver.log" 2>&1
check "pinned driver verified" $? "$(tail -1 "$OUT/check-driver.log" | cut -c1-120)"
.venv/bin/python -m pip check > "$OUT/pip-check.log" 2>&1
check "pip check: no broken requirements" $? "$(tail -1 "$OUT/pip-check.log" | cut -c1-100)"
VER=$(.venv/bin/python -c 'import chamber_web; print(chamber_web.__version__)' 2>/dev/null)
check "installed version matches the tag" "$([ "v$VER" = "$REF" ] && echo 0 || echo 1)" "chamber_web $VER, tag $REF"

# ---- 4. start the server with fresh data -----------------------------------------------
unset $(env | grep -o '^CHAMBER_[A-Z_]*' | tr '\n' ' ') 2>/dev/null
start_server first
PAGE=$(wait_http "http://127.0.0.1:$PORT/login" 90)
check "server serves /login (README: python main.py)" "$([ "$PAGE" = 200 ] && echo 0 || echo 1)" "HTTP $PAGE"
if [ "$PAGE" = 200 ]; then
  TITLE=$(curl -s -m 8 "http://127.0.0.1:$PORT/login" | grep -o '<title>[^<]*' | head -1)
  check "login page names the application" "$(echo "$TITLE" | grep -q 'Climate Chamber' && echo 0 || echo 1)" "$TITLE"
  SPR=$(curl -s -m 8 -o /dev/null -w '%{http_code} %{content_type}' "http://127.0.0.1:$PORT/_lucide/sprite.svg")
  check "icon sprite served locally" "$(echo "$SPR" | grep -q '^200 image/svg+xml' && echo 0 || echo 1)" "$SPR"
  TRAV=$(curl -s --path-as-is -m 8 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/_lucide/../main.py")
  check "path traversal under /_lucide is refused" "$([ "$TRAV" -ge 400 ] && echo 0 || echo 1)" "HTTP $TRAV"
  curl -s -m 10 "http://127.0.0.1:$PORT/" > "$OUT/dashboard-unauth.html"
  LEAK=$(grep -c -E '>(Set Target|Run Profile|Temperature Graph)<' "$OUT/dashboard-unauth.html")
  check "unauthenticated / returns no dashboard content" "$([ "$LEAK" -eq 0 ] && echo 0 || echo 1)" "$LEAK protected strings"
  LISTEN=$(ss -ltnH "sport = :$PORT" | awk '{print $4}' | sort -u | tr '\n' ' ')
  check "listens on loopback only" "$(echo "$LISTEN" | grep -qv -E '^(127\.0\.0\.1|\[::1\]):' && echo 1 || echo 0)" "$LISTEN"
fi
SEC="$HOME/.chamber_web/security"
check "default security directory is private (0700)" "$([ "$(stat -c %a "$SEC" 2>/dev/null)" = 700 ] && echo 0 || echo 1)" "$SEC mode $(stat -c %a "$SEC" 2>/dev/null)"
BAD=$(find "$SEC" -maxdepth 1 -type f ! -perm 0600 2>/dev/null | wc -l)
check "credential files are private (0600)" "$([ "$BAD" -eq 0 ] && echo 0 || echo 1)" "$BAD file(s) not 0600"

# ---- 5. backup + verify, hard kill, restart -----------------------------------------
export CHAMBER_UNATTENDED_MAINTENANCE=1
.venv/bin/python -m chamber_web.desktop_runtime --backup-data "$OUT/backup1" > "$OUT/backup.log" 2>&1
check "--backup-data" $? "$(tail -1 "$OUT/backup.log" | cut -c1-110)"
.venv/bin/python -m chamber_web.desktop_runtime --verify-data "$OUT/backup1" > "$OUT/verify.log" 2>&1
check "--verify-data" $? "$(tail -1 "$OUT/verify.log" | cut -c1-110)"
LEAKED=$(find "$OUT/backup1" -type f \( -name backup_signing_key -o -name audit_hmac_key -o -name nicegui_cookie_secret \) | wc -l)
check "backup contains no secret key files" "$([ "$LEAKED" -eq 0 ] && echo 0 || echo 1)" "$LEAKED key file(s)"
stop_server; sleep 3
start_server second
AGAIN=$(wait_http "http://127.0.0.1:$PORT/login" 90)
check "server restarts after kill -9 (no stale lock/port)" "$([ "$AGAIN" = 200 ] && echo 0 || echo 1)" "HTTP $AGAIN"
stop_server

# ---- 6. optional: the offline test suite on the clean install ------------------------
if [ "$RUN_TESTS" -eq 1 ]; then
  python3 setup_environment.py --with-tests > "$OUT/setup-tests.log" 2>&1
  check "install test dependencies (--with-tests)" $? "$(tail -1 "$OUT/setup-tests.log" | cut -c1-100)"
  .venv/bin/python scripts/h02_watchdog_command.py --timeout-s 1800 --idle-timeout-s 600 --cleanup-s 15 \
      --log-dir "$OUT/tests-evidence" -- .venv/bin/python -m pytest -q -p no:cacheprovider tests \
      --ignore=tests/hardware --ignore=tests/test_h01_browser_e2e.py > /dev/null 2>&1
  CODE=$?
  SUMMARY=$(grep -h -E "passed|failed" "$OUT"/tests-evidence/watchdog-*/stdout.log 2>/dev/null | tail -1)
  check "offline test suite on the clean install" $CODE "$SUMMARY"
fi
log "log: $LOG"
[ "$FAILED" -eq 0 ]
