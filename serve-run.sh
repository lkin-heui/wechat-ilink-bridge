#!/usr/bin/env bash
# Launcher for the WeChat bridge serve loop.
# Waits until a login session exists, then execs the bridge serve command.
set -u
cd "$(dirname "$0")"
while [ ! -f state/session.json ]; do
  echo "wechat-bridge: waiting for login session (state/session.json)..."
  sleep 15
done
echo "wechat-bridge: session found, starting serve"
exec ./run.sh serve
