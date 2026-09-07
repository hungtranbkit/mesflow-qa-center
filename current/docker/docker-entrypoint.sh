#!/usr/bin/env bash
# Root cause fix (found 2026-09-07, real live evidence: /opt/mesflow-qa-center/
# runtime and this repo's own runtime/, runtime-projectflow-local/ were all
# root-owned -- the image had no USER at all, so the container always wrote
# the ./runtime bind mount as root, and every subsequent host-side read/
# clean/rerun needed a manual `sudo chown`).
#
# Starts as root (the container's default -- needed to fix ownership and to
# read /var/run/docker.sock's real group), then drops to a fixed non-root
# `qa` user for the actual application process. Idempotent: safe, cheap,
# and correct to run on every container start, so a clean rerun never again
# needs a manual sudo step.
set -Eeuo pipefail

APP_UID="${QA_UID:-1000}"
APP_GID="${QA_GID:-1000}"

if ! getent group qa >/dev/null 2>&1; then
  groupadd -g "$APP_GID" qa
fi
if ! id -u qa >/dev/null 2>&1; then
  useradd -m -u "$APP_UID" -g qa -s /bin/bash qa
fi

# Docker-outside-of-Docker (engine/preview_manager.py's UI Preview Lab shells
# out to `docker` against the bind-mounted host socket, see compose.yml) --
# the socket's GID belongs to the HOST's docker group, which varies per
# host and is not knowable at image-build time. Detect it at start instead
# of hardcoding a GID in the image.
if [ -S /var/run/docker.sock ]; then
  SOCK_GID=$(stat -c '%g' /var/run/docker.sock)
  SOCK_GROUP=$(getent group "$SOCK_GID" | cut -d: -f1 || true)
  if [ -z "$SOCK_GROUP" ]; then
    SOCK_GROUP=docker-host
    groupadd -g "$SOCK_GID" "$SOCK_GROUP" 2>/dev/null || true
  fi
  usermod -aG "$SOCK_GROUP" qa
fi

mkdir -p /data/logs /data/reports /data/state /data/backups
if [[ ! -s /data/config.json && -f /app/config.json ]]; then
  cp /app/config.json /data/config.json
fi

# Self-heal any pre-existing root-owned content under /data (e.g. a bind
# mount populated before this fix existed) instead of requiring a one-time
# manual sudo chown. Cheap ownership check first; only pay for a recursive
# chown when something is actually wrong.
if [ "$(stat -c '%u' /data)" != "$APP_UID" ]; then
  chown -R "$APP_UID:$APP_GID" /data
fi

exec gosu qa "$@"
