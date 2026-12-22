#!/usr/bin/env bash
# Installs or updates the bot as a service that starts by itself and restarts
# after a crash. macOS: launchd (your user). Linux: systemd (asks for sudo).
set -euo pipefail
cd "$(dirname "$0")"
DIR=$(pwd -P)
LABEL=com.fictionmind.memeconomy

PYTHON=""
for candidate in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$candidate" >/dev/null &&
       "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
        PYTHON=$candidate
        break
    fi
done
if [ -z "$PYTHON" ]; then
    echo "Python 3.10 or newer is needed (macOS: brew install python@3.13)." >&2
    exit 1
fi

if [ ! -f .env ]; then
    cp .env.example .env
    chmod 600 .env
    echo "Created $DIR/.env. Fill in BOT_TOKEN and CHANNEL_ID, then run ./install.sh again."
    exit 1
fi
chmod 600 .env

[ -x .venv/bin/python ] || "$PYTHON" -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade -r requirements.txt
.venv/bin/python check.py

case "$(uname -s)" in
Darwin)
    PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
    mkdir -p "$HOME/Library/LaunchAgents"
    LABEL="$LABEL" DIR="$DIR" .venv/bin/python - "$PLIST" <<'PY'
import os, plistlib, sys
d = os.environ["DIR"]
with open(sys.argv[1], "wb") as f:
    plistlib.dump({
        "Label": os.environ["LABEL"],
        # caffeinate keeps the Mac from idle-sleeping while the bot runs
        "ProgramArguments": ["/usr/bin/caffeinate", "-i", f"{d}/.venv/bin/python", "-u", f"{d}/bot.py"],
        "WorkingDirectory": d,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "StandardOutPath": f"{d}/memeconomy.log",
        "StandardErrorPath": f"{d}/memeconomy.log",
    }, f)
PY
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    for _ in 1 2 3 4 5; do  # bootout returns before the old process is gone
        if launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then break; fi
        sleep 2
    done
    launchctl print "gui/$(id -u)/$LABEL" >/dev/null || { echo "launchd did not start the bot." >&2; exit 1; }
    echo "Started. Log: tail -f \"$DIR/memeconomy.log\""
    echo "Stop:    launchctl bootout gui/$(id -u)/$LABEL"
    ;;
Linux)
    sudo tee /etc/systemd/system/memeconomy.service >/dev/null <<UNIT
[Unit]
Description=Memeconomy Discord bot
Wants=network-online.target
After=network-online.target

[Service]
User=$(id -un)
ExecStart="$DIR/.venv/bin/python" -u "$DIR/bot.py"
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload
    sudo systemctl enable memeconomy
    sudo systemctl restart memeconomy
    echo "Started. Log: journalctl -u memeconomy -f"
    echo "Stop:    sudo systemctl disable --now memeconomy"
    ;;
*)
    echo "Only macOS and Linux are supported by this script." >&2
    exit 1
    ;;
esac
