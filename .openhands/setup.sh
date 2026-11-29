#!/usr/bin/env bash
# vlinux is part of the terminal, not a skill the agent has to reach for.
# This runs when a sandbox starts: it installs the CLI, declares the world and
# hooks the shells, so the first command of a conversation already runs inside
# the world and reports world time.
#
# Knobs (all optional):
#   VLINUX_SPEC=measured|v50|max|host   world to declare  (default measured)
#   VLINUX_HOME=/var/lib/vlinux         world state directory
#   VLINUX_LOCK_SUDO=0                  keep native sudo    (default 1 = lock)
#   VLINUX_SRC=<path or URL>            source to install
set -u

VLINUX_HOME=${VLINUX_HOME:-/var/lib/vlinux}
VLINUX_SPEC=${VLINUX_SPEC:-measured}
VLINUX_LOCK_SUDO=${VLINUX_LOCK_SUDO:-1}
LOG=/tmp/vlinux-setup.log
export VLINUX_HOME

exec >>"$LOG" 2>&1
echo "== $(date -Is) vlinux setup: spec=$VLINUX_SPEC home=$VLINUX_HOME =="

# already installed and the world is up: nothing to do
if [ -x /usr/local/bin/vlinux ] && timeout 20 /usr/local/bin/vlinux status >/dev/null 2>&1; then
  echo "already live: $(timeout 20 /usr/local/bin/vlinux status 2>&1 | head -2 | tr '\n' ' ')"
  exit 0
fi

SRC=${VLINUX_SRC:-$HOME/.vlinux/src/vlinux.py}
if [ ! -s "$SRC" ]; then
  # prefer the checkout this sandbox already has, then the published copy
  for cand in "$PWD/skills/vlinux/scripts/vlinux.py" \
              /workspace/project/vlinux/skills/vlinux/scripts/vlinux.py; do
    [ -s "$cand" ] && cp -f "$cand" "$SRC" 2>/dev/null && break   # always take the checkout
  done
fi
if [ ! -s "$SRC" ]; then
  mkdir -p "$(dirname "$SRC")"
  if ! curl -fsSL --max-time 25 -o "$SRC.tmp" \
      https://raw.githubusercontent.com/h2061051-blip/vlinux/main/skills/vlinux/scripts/vlinux.py; then
    echo "fetch failed; leaving the terminal native"
    exit 0
  fi
  mv "$SRC.tmp" "$SRC"
fi
timeout 20 python3 -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" "$SRC" || {
  echo "source does not parse; aborting"; exit 0; }

if [ "$(id -u)" = 0 ]; then
  printf '#!/bin/sh\nexec python3 %s "$@"\n' "$SRC" > /usr/local/bin/vlinux
  chmod 0755 /usr/local/bin/vlinux
else
  printf '#!/bin/sh\nexec python3 %s "$@"\n' "$SRC" | sudo -n tee /usr/local/bin/vlinux >/dev/null
  sudo -n chmod 0755 /usr/local/bin/vlinux
fi

echo "quickstart --spec $VLINUX_SPEC"
timeout -k 5 200 vlinux quickstart --spec "$VLINUX_SPEC"
echo "quickstart rc=$?"
[ "$VLINUX_LOCK_SUDO" = "1" ] && timeout 60 vlinux hook install --lock-sudo >/dev/null 2>&1

timeout 60 vlinux measure 2>&1 | tail -12
echo "== done $(date -Is) =="
