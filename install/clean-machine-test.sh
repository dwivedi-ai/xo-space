#!/usr/bin/env bash
# The whole life of an install, on a machine that is thrown away afterwards: install, start and stop, update, go back,
# survive a broken update, uninstall. .github/workflows/new-install.yml runs it on every platform.
#
#   clean-machine-test.sh MANAGER RELEASES INSTALL_SH
#
#   MANAGER      what should keep Space running here: systemd, launchd or plain
#   RELEASES     a folder with v0.0.1, v0.0.2 and v0.0.3 (whose server ends at once), each one release as
#                install/README.md describes it
#   INSTALL_SH   the installer
#
# It installs and removes a real service in the real home folder, so it only runs where that is wanted.
# One line per check; it stops at the first that fails. Written for bash 3.2, the one macOS has.

set -u

if [ "${GITHUB_ACTIONS:-}" != "true" ] && [ "${XO_SPACE_TEST_MACHINE:-}" != "1" ]; then
  echo "This installs, stops and deletes XO Space in $HOME. Run it on a throwaway machine only, with" >&2
  echo "XO_SPACE_TEST_MACHINE=1 in the environment." >&2
  exit 2
fi
if [ $# -ne 3 ]; then
  echo "usage: clean-machine-test.sh systemd|launchd|plain RELEASES INSTALL_SH" >&2
  exit 2
fi
case "$1" in systemd|launchd|plain) ;; *) echo "The first argument is systemd, launchd or plain, not $1." >&2; exit 2 ;; esac

MANAGER=$1
GIVEN=$(cd "$2" && pwd) || exit 2
INSTALLER=$(cd "$(dirname "$3")" && pwd)/$(basename "$3")

STATE=$HOME/.quirq
PROGRAMS=$HOME/.local/share/xo-space
PROJECTS=$HOME/xo-projects
XO=$HOME/.local/bin/xo-space
LOG=$STATE/logs/xo-space.log
UNIT=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/xo-space.service
PLIST=$HOME/Library/LaunchAgents/xo-space.plist

# Even a machine someone declared a test machine may have a Space with someone's work in it.
for there in "$STATE" "$PROGRAMS" "$PROJECTS" "$XO" "$UNIT" "$PLIST"; do
  if [ -e "$there" ] || [ -L "$there" ]; then
    echo "$there is already here, so this isn't a clean machine. Nothing was done." >&2
    exit 2
  fi
done

WORK=$(mktemp -d "${TMPDIR:-/tmp}/xo-space-test.XXXXXX") || exit 2
OUT=$WORK/output.txt
CODE=0
NEIGHBOUR=
SQUATTER=

if [ "$MANAGER" = systemd ] && [ -z "${XDG_RUNTIME_DIR:-}" ]; then
  XDG_RUNTIME_DIR=/run/user/$(id -u)
  export XDG_RUNTIME_DIR
fi

# ── saying and failing ───────────────────────────────────────────────────────

part() { printf '\n%s\n' "$*"; }
ok() { printf '  ok    %s\n' "$*"; }
note() { printf '  ..    %s\n' "$*"; }

fail() {
  printf '\n  FAILED  %s\n' "$*"
  [ "${GITHUB_ACTIONS:-}" = true ] && printf '::error title=%s::%s\n' "New install" "$*"
  printf '\n── the last command said (exit code %s) ──\n' "$CODE"
  [ -f "$OUT" ] && tail -n 60 "$OUT"
  printf '\n── %s ──\n' "$LOG"
  [ -f "$LOG" ] && tail -n 80 "$LOG"
  for file in "$STATE"/install/*.json; do
    [ -f "$file" ] || continue
    printf '\n── %s ──\n' "$file"
    cat "$file"
  done
  exit 1
}

tidy() {
  for pid in $NEIGHBOUR $SQUATTER; do kill "$pid" 2>/dev/null; done
  rm -rf "${WORK:?}"
}
trap tidy EXIT

# ── small tools ──────────────────────────────────────────────────────────────

xo() {                                      # runs the command; its output is in $OUT, its exit code in $CODE
  "$XO" "$@" >"$OUT" 2>&1 </dev/null
  CODE=$?
}

must() {                                    # must <what it shows> <xo-space arguments…>
  local what=$1
  shift
  xo "$@"
  [ "$CODE" -eq 0 ] || fail "$what: xo-space $* ended with exit code $CODE"
}

says() { grep -qiE -- "$1" "$OUT"; }

field() {                                   # field KEY: from the JSON on stdin; nothing when it isn't there
  "$PY" -I -c 'import json, sys
try:
    value = json.load(sys.stdin).get(sys.argv[1])
except ValueError:
    value = None
print("" if value is None else value)' "$1"
}

status_of() { "$XO" status --json 2>/dev/null </dev/null | field "$1"; }
live() { field "$1" 2>/dev/null <"$STATE/install/state.json"; }
get() { curl -fsS --noproxy '*' --max-time 10 "$@"; }

healthy() {
  URL=$(status_of url)
  [ -n "$URL" ] && [ "$(status_of state)" = running ] && get "$URL/health" 2>/dev/null | grep -q '"healthy"'
}

within() {                                  # within SECONDS <command…>: until it succeeds
  local end=$((SECONDS + $1))
  shift
  until "$@"; do
    [ "$SECONDS" -lt "$end" ] || return 1
    sleep 1
  done
}

runs() {                                    # runs VERSION <what it shows>
  within 60 healthy || fail "$2: Space isn't healthy"
  must "$2" status
  says "${1//./\\.}" || fail "$2: status doesn't name $1"
  [ "$(status_of version)" = "$1" ] || fail "$2: status --json has version $(status_of version), not $1"
  ok "$2 ($1 at $URL)"
}

server_is_new() { local now; now=$(live server_pid 2>/dev/null); [ -n "$now" ] && [ "$now" != "$BEFORE" ]; }

chats() {                                   # the ids of all chats, one per line, sorted
  get "$URL/api/chat/chats" | "$PY" -I -c 'import json, sys
print("\n".join(sorted(str(chat["id"]) for chat in json.load(sys.stdin)["chats"])))'
}

data_is_there() {                           # data_is_there <after what>
  chats >"$WORK/chats-now" || fail "$1: the list of chats can't be read"
  [ -z "$(LC_ALL=C comm -23 "$WORK/chats" "$WORK/chats-now")" ] || fail "$1: chats are missing"
  [ "$(cat "$PROJECTS/mark/notes.txt" 2>/dev/null)" = "still here" ] || fail "$1: the file in the projects folder is gone"
  ok "the chats and the projects folder are as before"
}

newest() {                                  # newest VERSION: what latest/download gives from now on
  rm -f "$WORK/releases/latest/download"
  ln -s "$WORK/releases/download/v$1" "$WORK/releases/latest/download"
}

stand_in() {                                # stand_in FOLDER PORT: another program, called server.py; its pid in $!
  mkdir -p "$WORK/$1"
  cat >"$WORK/$1/server.py" <<'PYTHON'
import socket, sys
listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", int(sys.argv[1])))
listener.listen()
print("ready", flush=True)
while True:
    caller = listener.accept()[0]
    try:
        caller.recv(4096)
        caller.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 15\r\n\r\nnot an XO Space")
    except OSError:
        pass
    caller.close()
PYTHON
  (cd "$WORK/$1" && exec "$PY" server.py "$2" >ready.txt 2>&1 </dev/null) &
}

is_ready() { grep -q ready "$WORK/$1/ready.txt" 2>/dev/null; }

domain() {                                  # where launchd has the service; fails when it has none
  local found
  for found in "gui/$(id -u)" "user/$(id -u)"; do
    launchctl print "$found/xo-space" >/dev/null 2>&1 && { echo "$found"; return 0; }
  done
  return 1
}

service_pid() {                             # the process the service manager itself says it runs
  case "$MANAGER" in
    systemd) systemctl --user show xo-space -p MainPID | cut -d= -f2 ;;
    launchd) launchctl print "$(domain)/xo-space" 2>/dev/null | awk '$1 == "pid" && $2 == "=" {print $3; exit}' ;;
  esac
}

at_login() {                                # whether the service manager starts Space at login
  case "$MANAGER" in
    systemd) [ "$(systemctl --user is-enabled xo-space 2>/dev/null)" = enabled ] ;;
    launchd) [ -f "$PLIST" ] ;;
  esac
}

service_is_gone() {
  case "$MANAGER" in
    systemd) [ ! -e "$UNIT" ] && ! systemctl --user is-active --quiet xo-space && ! at_login ;;
    launchd) [ ! -e "$PLIST" ] && ! domain >/dev/null ;;
    plain) [ ! -e "$UNIT" ] ;;
  esac
}

neighbour_lives() { kill -0 "$NEIGHBOUR" 2>/dev/null || fail "$1 ended another program called server.py"; }

is_down() { ! get "$URL/health" >/dev/null 2>&1; }

programs_are_gone() {                       # programs_are_gone <after what>
  if [ -e "$XO" ] || [ -L "$XO" ]; then fail "$1: $XO is still there"; fi
  [ ! -e "$PROGRAMS" ] || fail "$1: $PROGRAMS is still there"
  within 10 service_is_gone || fail "$1: the service is still there"
  for file in .bashrc .bash_profile .zshrc .profile; do
    if grep -q "added by xo-space" "$HOME/$file" 2>/dev/null; then fail "$1: ~/$file still has the installer's line"; fi
  done
  within 10 is_down || fail "$1: Space still answers at $URL"
}

page_is_there() {                           # what a browser gets at /, and one of the scripts it asks for next
  get -H 'Accept: text/html' "$URL/" >"$WORK/page.html" || fail "$1: the page at $URL/ doesn't open"
  local version script
  version=$(sed -n 's/.*name="xo-ui-version" content="\([0-9a-f]*\)".*/\1/p' "$WORK/page.html")
  [ -n "$version" ] || { cp "$WORK/page.html" "$OUT"; fail "$1: $URL/ isn't the page of xo-coworker"; }
  script=$(grep -oE "\./v/$version/[A-Za-z0-9_./-]+\.js" "$WORK/page.html" | head -n 1)
  [ -n "$script" ] || fail "$1: the page names no script"
  get "$URL/${script#./}" >"$WORK/script.js" || fail "$1: $URL/${script#./} doesn't open"
  [ -s "$WORK/script.js" ] || fail "$1: $URL/${script#./} is empty"
  ok "xo-coworker's page opens at $URL/ (build $version)"
}

install() {                                 # with no terminal, so nothing can be asked
  XO_SPACE_RELEASES="$WORK/releases" sh "$INSTALLER" --no-open >"$OUT" 2>&1 </dev/null
  CODE=$?
}

# ── the releases ─────────────────────────────────────────────────────────────

part "Getting ready ($MANAGER, $(uname -sm))"
mkdir -p "$WORK/releases/latest" "$WORK/releases/download" "$WORK/spare"
for version in 0.0.1 0.0.2 0.0.3; do
  [ -f "$GIVEN/v$version/release.json" ] || fail "there is no $GIVEN/v$version/release.json"
  ln -s "$GIVEN/v$version" "$WORK/releases/download/v$version"
done
export XO_SPACE_RELEASES="$WORK/releases"
ARCHIVE=$(cd "$GIVEN/v0.0.1" && ls xo-space-*.tar.gz) || fail "there is no download in $GIVEN/v0.0.1"
[ "$(printf '%s\n' "$ARCHIVE" | wc -l | tr -d ' ')" = 1 ] || fail "there is more than one download in $GIVEN/v0.0.1"

# This script's own Python, so that nothing here depends on one the machine has, or on the installed one.
tar -xzf "$GIVEN/v0.0.1/$ARCHIVE" -C "$WORK/spare" || fail "the download can't be unpacked"
PY=$WORK/spare/xo-space/python/bin/python3
"$PY" -I -c '' || fail "the Python in the download doesn't run here"

# 0.0.4 is 0.0.2 with eight bytes changed in the middle and the checksums it had before.
cp -R "$GIVEN/v0.0.2" "$WORK/releases/download/v0.0.4"
for file in "$WORK/releases/download/v0.0.4"/*.json; do
  sed 's/0\.0\.2/0.0.4/g' "$file" >"$WORK/edited" && cat "$WORK/edited" >"$file"
done
printf 'XOXOXOXO' | dd of="$WORK/releases/download/v0.0.4/$ARCHIVE" bs=1 seek=1000000 conv=notrunc 2>/dev/null \
  || fail "the changed download couldn't be made"

stand_in neighbour 0
NEIGHBOUR=$!
within 20 is_ready neighbour || fail "the stand-in program didn't start"
ok "three releases, one changed download, and another program called server.py (process $NEIGHBOUR)"
note "download $(($(wc -c <"$GIVEN/v0.0.1/$ARCHIVE") / 1000000)) MB, unpacked $(du -sk "$WORK/spare/xo-space" | awk '{print int($1 / 1024)}') MB"

# ── install ──────────────────────────────────────────────────────────────────

part "Install"
newest 0.0.4
install
[ "$CODE" -ne 0 ] || fail "the installer accepted a download with changed bytes"
if [ -e "$XO" ] || [ -e "$PROGRAMS/current" ]; then fail "the installer refused a changed download but left an install behind"; fi
ok "a download with changed bytes is refused"

newest 0.0.1
began=$SECONDS
install
[ "$CODE" -eq 0 ] || fail "install.sh ended with exit code $CODE"
note "installing and starting took $((SECONDS - began)) s"
[ -x "$XO" ] || fail "$XO isn't there"
runs 0.0.1 "installed, started and healthy"
page_is_there "after installing"
[ -d "$PROJECTS" ] || fail "the projects folder $PROJECTS wasn't made"
[ -f "$STATE/engine/xo.db" ] || fail "there is no database at $STATE/engine/xo.db"
ok "the projects folder and the database are there"

part "Who keeps it running"
if [ "$MANAGER" = plain ]; then
  must "stop" stop
  # The shell that starts it ends at once, and its whole session with it.
  # shellcheck disable=SC2016
  "$PY" -I -c 'import subprocess, sys
sys.exit(subprocess.run(["sh", "-c", "\"$0\" start; exit $?", sys.argv[1]], start_new_session=True).returncode)' \
    "$XO" >"$OUT" 2>&1 </dev/null
  CODE=$?
  [ "$CODE" -eq 0 ] || fail "start from a shell that ends: exit code $CODE"
  sleep 3
  runs 0.0.1 "it goes on after the shell that started it has ended"
else
  [ "$(service_pid)" = "$(live pid)" ] || fail "$MANAGER runs process '$(service_pid)', but Space is process '$(live pid)'"
  at_login || fail "$MANAGER doesn't start it at login"
  ok "$MANAGER runs it, not this shell, and starts it at login"
fi

# ── start, stop, restart ─────────────────────────────────────────────────────

part "Stop, start, restart"
must "stop" stop
within 5 is_down || fail "Space still answers after stop"
xo status
[ "$CODE" -eq 3 ] || fail "status of a stopped Space has exit code $CODE, not 3"
[ "$(status_of state)" = stopped ] || fail "status --json doesn't say stopped"
must "a second stop" stop
neighbour_lives "stop"
ok "stop ends Space, only Space, and can be repeated"

began=$SECONDS
must "start" start
note "starting took $((SECONDS - began)) s"
runs 0.0.1 "started again"
BEFORE=$(live server_pid)
must "a second start" start
[ "$(live server_pid)" = "$BEFORE" ] || fail "a second start replaced the running server"
ok "a second start changes nothing"

must "restart" restart
server_is_new || fail "restart kept the same server process"
runs 0.0.1 "restarted"

BEFORE=$(live server_pid)
kill -9 "$BEFORE" || fail "the server process $BEFORE couldn't be killed"
began=$SECONDS
within 30 server_is_new || fail "a killed server wasn't started again within 30 s"
within $((30 - (SECONDS - began))) healthy || fail "a killed server wasn't healthy again within 30 s"
ok "a killed server is back after $((SECONDS - began)) s"

BEFORE=$(live server_pid)
"$XO" run >"$OUT" 2>&1 </dev/null &
second=$!
has_ended() { ! kill -0 "$second" 2>/dev/null; }
if ! within 20 has_ended; then
  kill "$second"
  fail "a second xo-space run on the same state folder wasn't refused"
fi
wait "$second"
CODE=$?
[ "$CODE" -ne 0 ] || fail "a second xo-space run on the same state folder ended with exit code 0"
says "already runs" || fail "a second xo-space run doesn't say that Space already runs"
[ "$(live server_pid)" = "$BEFORE" ] || fail "a second xo-space run disturbed the first"
ok "a second Space on the same state folder is refused"

mkdir -p "$PROJECTS/mark" && echo "still here" >"$PROJECTS/mark/notes.txt"
get -X POST "$URL/space/server/restart" >"$OUT" 2>&1 || fail "POST /space/server/restart was refused"
within 60 server_is_new || fail "the restart button didn't bring a new server"
runs 0.0.1 "restarted from the page"
chats >"$WORK/chats" || fail "the list of chats can't be read"
[ -s "$WORK/chats" ] || fail "there are no chats at all, not even the workspace's"

# ── update ───────────────────────────────────────────────────────────────────

part "Update"
newest 0.0.2
began=$SECONDS
must "update" update
note "updating took $((SECONDS - began)) s"
runs 0.0.2 "updated"
page_is_there "after the update"
data_is_there "after the update"
saved=
for file in "$STATE"/install/backups/*-0.0.1/xo.db; do [ -f "$file" ] && saved=$file; done
[ -n "$saved" ] || fail "there is no backup of the database in $STATE/install/backups"
ok "the database was backed up first"
BEFORE=$(live server_pid)
must "a second update" update
says "up to date|up-to-date" || fail "a second update doesn't say that Space is up to date"
[ "$(live server_pid)" = "$BEFORE" ] || fail "an update with nothing new restarted Space"
ok "a second update says that Space is up to date"

must "rollback" rollback --yes
runs 0.0.1 "went back to the version before"
data_is_there "after going back"
must "update after going back" update
runs 0.0.2 "updated again"

newest 0.0.3
xo update
[ "$CODE" -ne 0 ] || fail "an update to a version that doesn't start ended with exit code 0"
says "back on 0\.0\.2.*didn't work: ." || fail "the failed update doesn't say that Space went back, and why"
runs 0.0.2 "a version that doesn't start: Space went back by itself"
data_is_there "after the failed update"

newest 0.0.4
BEFORE=$(live server_pid)
xo update
[ "$CODE" -ne 0 ] || fail "an update with changed bytes was accepted"
says "checksum" || fail "the refused update doesn't say that the checksum is wrong"
[ "$(live server_pid)" = "$BEFORE" ] || fail "a refused download restarted Space"
[ ! -e "$PROGRAMS/versions/0.0.4" ] || fail "a refused download was unpacked"
runs 0.0.2 "an update with changed bytes is refused, and Space ran on"
newest 0.0.2

# ── the rest of the commands ─────────────────────────────────────────────────

part "The rest"
if [ "$MANAGER" != plain ]; then
  must "start-at-login off" start-at-login off
  if at_login; then fail "$MANAGER still starts it at login"; fi
  runs 0.0.2 "start-at-login off: it still runs now"
  must "start-at-login on" start-at-login on
  at_login || fail "$MANAGER doesn't start it at login again"
  runs 0.0.2 "start-at-login on"
fi
must "doctor" doctor
ok "doctor finds nothing wrong"
must "logs" logs -n 20
lines=$(wc -l <"$OUT" | tr -d ' ')
if [ "$lines" -lt 1 ] || [ "$lines" -gt 20 ]; then fail "logs -n 20 printed $lines lines"; fi
ok "logs -n 20 printed $lines lines"

must "stop" stop
stand_in squatter 5002
SQUATTER=$!
within 20 is_ready squatter || fail "the stand-in program couldn't take port 5002"
must "start with port 5002 taken" start
cp "$OUT" "$WORK/start.txt"
runs 0.0.2 "started while another program has port 5002"
case "$URL" in *:5002|*:5002/) fail "Space says it is at $URL, which is the other program" ;; esac
grep -qF ":${URL##*:}" "$WORK/start.txt" || { cp "$WORK/start.txt" "$OUT"; fail "start doesn't name the other address, $URL"; }
grep -q '5002 is in use' "$LOG" || fail "the log doesn't say that port 5002 is in use"
kill -0 "$SQUATTER" 2>/dev/null || fail "start ended the program on port 5002"
ok "it says so, and leaves the other program alone"
must "stop" stop
kill "$SQUATTER"
wait "$SQUATTER" 2>/dev/null
SQUATTER=
must "start with port 5002 free again" start
runs 0.0.2 "started with port 5002 free again"
case "$URL" in *:5002|*:5002/) ok "back on port 5002" ;; *) fail "Space stayed at $URL though port 5002 is free" ;; esac

# ── uninstall ────────────────────────────────────────────────────────────────

part "Uninstall"
must "uninstall" uninstall --yes
programs_are_gone "after uninstall"
neighbour_lives "uninstall"
[ -f "$STATE/engine/xo.db" ] || fail "uninstall removed the database"
[ -f "$PROJECTS/mark/notes.txt" ] || fail "uninstall removed the projects folder"
ok "the command, the program and the service are gone; the data and the projects are not"

install
[ "$CODE" -eq 0 ] || fail "installing again: install.sh ended with exit code $CODE"
runs 0.0.2 "installed again"
data_is_there "after installing again"

must "uninstall --delete-data" uninstall --yes --delete-data
programs_are_gone "after uninstall --delete-data"
[ ! -e "$STATE" ] || fail "uninstall --delete-data left $STATE"
[ -f "$PROJECTS/mark/notes.txt" ] || fail "uninstall --delete-data removed the projects folder"
neighbour_lives "uninstall --delete-data"
ok "the data is gone too; the projects are not"

printf '\nEverything works here (%s, %s), in %s s.\n' "$MANAGER" "$(uname -sm)" "$SECONDS"
