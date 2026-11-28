#!/bin/sh
# Provision the world terminal, then hand the container back to the platform.
#
# Runs as root, once, before the agent-server starts. Never blocks startup: a
# failure lands in /etc/vlinux/bootstrap.log and the platform command still runs.

LOG=/etc/vlinux/bootstrap.log
mkdir -p /etc/vlinux 2>/dev/null

if [ -f /opt/vlinux/vlinux.py ]; then
  VLINUX_HOME=/var/lib/vlinux VLINUX_OWNER=openhands python3 /opt/vlinux/vlinux.py \
      bootstrap --quiet --lock-sudo >>"$LOG" 2>&1 || \
    echo "$(date -u +%FT%TZ) bootstrap failed" >>"$LOG"
else
  echo "$(date -u +%FT%TZ) missing /opt/vlinux/vlinux.py" >>"$LOG"
fi

exec "$@"
