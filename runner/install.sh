#!/bin/bash
# Install the deal finder runner on the rig: files, its own Python environment, a systemd
# service and a timer.
#
#   ./install.sh --check            what it would do; changes nothing, needs no root
#   sudo ./install.sh               install, or update the code of an install
#   sudo ./install.sh --undo        remove exactly what the install added
#
# The timer is installed but not started: the config must be filled in first. It never reads,
# copies or removes a key. ROOT=/some/folder installs under it and leaves systemd alone.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=${ROOT:-}
RUN_AS=${RUN_AS:-${SUDO_USER:-$(id -un)}}
APP=/opt/aiui-agents
ETC=/etc/aiui-agents
UNITS=/etc/systemd/system
FILES="runner/__init__.py runner/__main__.py runner/config.py runner/deal_finder.py runner/grocery.py runner/hunt.py runner/listings.py
runner/lock.py runner/log.py runner/model.py runner/plan.py runner/progress.py runner/rate.py runner/run.py runner/search.py runner/requirements.txt
python/agent_format.py python/grocery.py python/places.py python/schedules.py python/shopping.py"
NAMES="aiui-agents.service aiui-agents.timer"

say() { printf '%s\n' "$*"; }
die() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
[ "$RUN_AS" != root ] || die "run it with sudo from your own account, or set RUN_AS=you"
HOME_OF=$(getent passwd "$RUN_AS" | cut -d: -f6)
[ -n "$HOME_OF" ] || die "no such user: $RUN_AS"
CACHE=$HOME_OF/.cache/aiui-agents
LIST=$ETC/installed        # what the install added, for --undo

need_root() { [ -n "$ROOT" ] || [ "$(id -u)" = 0 ] || die "this needs root: sudo $0 $*"; }
unit() { sed -e "s|@USER@|$RUN_AS|g; s|@APP@|$APP|g; s|@ETC@|$ETC|g; s|@CACHE@|$CACHE|g" "$HERE/$1"; }
as_user() { if [ "$(id -u)" = 0 ]; then runuser -u "$RUN_AS" -- "$@"; else "$@"; fi; }
added() { grep -qxF "$1" "$ROOT$LIST" 2>/dev/null || echo "$1" >> "$ROOT$LIST"; }
ok() { say "ok    $*"; }
bad() { say "FAIL  $*"; FAILED=1; }

sources() {
    local f
    for f in $FILES; do [ -f "$HERE/../$f" ] || die "missing: $f"; done
    python3 -c 'import sys, venv; sys.exit(sys.version_info < (3, 11))' || die "Python 3.11 or later with venv is needed"
}

check() {
    sources
    local f now
    say "Would install for $RUN_AS (nothing is changed now):"
    for f in $FILES; do
        now=new
        [ ! -f "$ROOT$APP/$f" ] || { cmp -s "$HERE/../$f" "$ROOT$APP/$f" && now=same || now=changed; }
        say "  $now  $APP/$f"
    done
    [ -x "$ROOT$APP/venv/bin/python" ] && say "  keep  $APP/venv, packages brought in line with requirements.txt" \
        || say "  new   $APP/venv, with the packages of requirements.txt from PyPI"
    [ -f "$ROOT$ETC/config.toml" ] && say "  keep  $ETC/config.toml" || say "  new   $ETC/config.toml, from config.example.toml"
    [ -d "$ROOT$CACHE" ] && say "  keep  $CACHE" || say "  new   $CACHE"
    for f in $NAMES; do
        now=new
        [ ! -f "$ROOT$UNITS/$f" ] || { unit "$f" | cmp -s - "$ROOT$UNITS/$f" && now=same || now=changed; }
        say "  $now  $UNITS/$f"
    done
    say "Would then run: systemctl daemon-reload. The timer is not started."
}

verify() {
    FAILED=0
    local f
    for f in $FILES; do cmp -s "$HERE/../$f" "$ROOT$APP/$f" || bad "$APP/$f is not the one here"; done
    for f in $NAMES; do unit "$f" | cmp -s - "$ROOT$UNITS/$f" || bad "$UNITS/$f is not the one here"; done
    [ $FAILED = 1 ] || ok "files and units are in place"
    if (cd "$ROOT$APP" && as_user env PYTHONDONTWRITEBYTECODE=1 venv/bin/python -c \
        'import runner.__main__, runner.run, agent_format, nacl.public, mcp, httpx
from google.cloud import firestore, secretmanager'); then ok "the code and its packages load"
    else bad "the code does not load"; fi
    if as_user test -r "$ROOT$ETC/config.toml"; then ok "$RUN_AS can read the config"; else bad "$RUN_AS cannot read the config"; fi
    if as_user test -w "$ROOT$CACHE" && [ "$(stat -c %a "$ROOT$CACHE")" = 700 ]; then ok "the cache folder is private to $RUN_AS"
    else bad "the cache folder is not private to $RUN_AS"; fi
    if [ -z "$ROOT" ]; then
        if systemd-analyze verify "$UNITS/aiui-agents.service" "$UNITS/aiui-agents.timer"; then ok "systemd takes the units"
        else bad "systemd does not take the units"; fi
    fi
    [ $FAILED = 0 ] || die "the install is not complete; --undo removes it"
}

install_it() {
    need_root
    sources
    if [ ! -e "$ROOT$LIST" ]; then     # never over something that is not this install
        for f in "$APP" "$ETC" "$UNITS/aiui-agents.service" "$UNITS/aiui-agents.timer"; do
            [ ! -e "$ROOT$f" ] || die "$f is there already, and not from this script"
        done
    fi
    umask 022
    mkdir -p "$ROOT$ETC" "$ROOT$UNITS"
    touch "$ROOT$LIST"
    local f
    if [ ! -d "$ROOT$CACHE" ]; then
        as_user mkdir -p "$ROOT$HOME_OF/.cache"
        as_user mkdir -m 700 "$ROOT$CACHE"
        added "$CACHE"
    fi
    added "$APP"
    for f in $FILES; do install -D -m 644 "$HERE/../$f" "$ROOT$APP/$f"; done
    [ -x "$ROOT$APP/venv/bin/python" ] || python3 -m venv "$ROOT$APP/venv"
    "$ROOT$APP/venv/bin/python" -m pip install --quiet --disable-pip-version-check -r "$ROOT$APP/runner/requirements.txt"
    if [ ! -f "$ROOT$ETC/config.toml" ]; then
        install -m 644 "$HERE/config.example.toml" "$ROOT$ETC/config.toml"
        added "$ETC/config.toml"
    fi
    for f in $NAMES; do
        unit "$f" > "$ROOT$UNITS/$f.new"
        chmod 644 "$ROOT$UNITS/$f.new"
        mv "$ROOT$UNITS/$f.new" "$ROOT$UNITS/$f"
        added "$UNITS/$f"
    done
    [ -n "$ROOT" ] || systemctl daemon-reload
    verify
    say
    say "Next: fill in $ETC/config.toml, then, as $RUN_AS:"
    say "  cd $APP && venv/bin/python -m runner --config $ETC/config.toml --check"
    say "and only when all of it is ok: sudo systemctl enable --now aiui-agents.timer"
    say "(after an update, for a timer that runs already: sudo systemctl restart aiui-agents.timer)"
}

undo() {
    need_root --undo
    [ -f "$ROOT$LIST" ] || die "nothing to undo: there is no $LIST"
    local f all
    all=$(cat "$ROOT$LIST")
    if [ -z "$ROOT" ]; then
        systemctl disable --now aiui-agents.timer 2>/dev/null || true
        systemctl stop aiui-agents.service 2>/dev/null || true
    fi
    while IFS= read -r f; do           # only these, whatever the list says
        case $f in
            "$APP"|"$CACHE") rm -rf -- "${ROOT}$f" ;;
            "$ETC/config.toml"|"$UNITS/aiui-agents.service"|"$UNITS/aiui-agents.timer") rm -f -- "$ROOT$f" ;;
            *) say "left alone, not from this script: $f" ;;
        esac
    done <<< "$all"
    rm -f -- "$ROOT$LIST"
    rmdir -- "$ROOT$ETC" 2>/dev/null || say "left: $ETC, there is something of yours in it"
    [ -n "$ROOT" ] || systemctl daemon-reload
    FAILED=0
    for f in "$APP" "$CACHE" "$ETC/config.toml" "$UNITS/aiui-agents.service" "$UNITS/aiui-agents.timer"; do
        if grep -qxF "$f" <<< "$all" && [ -e "$ROOT$f" ]; then bad "still there: $f"; fi
    done
    [ $FAILED = 0 ] || die "not everything is gone"
    ok "all that the install added is gone; key files, the service account and the agents are untouched"
}

case ${1:-} in
    --check) check ;;
    --undo) undo ;;
    "") install_it ;;
    *) die "usage: $0 [--check | --undo]" ;;
esac
