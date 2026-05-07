#!/bin/bash
# Docker/Podman entrypoint: bootstrap config files into the mounted volume, then run hermes.
set -e

HERMES_HOME="${HERMES_HOME:-/opt/data}"
INSTALL_DIR="/opt/hermes"

# --- Rootless Docker detection ---
# In rootless Docker/Podman, /proc/self/uid_map shows the UID namespace mapping
# (e.g., "0 1000 1" means container root maps to host UID 1000). In rootful
# Docker it shows "0 0 4294967295".
# When rootless, we skip privilege dropping and chown entirely — the container's
# root already maps to the host user, and any chown would mangle UIDs through
# the /etc/subuid range (producing garbage like 109999 on the host).
if grep -q "^0[[:space:]]*0[[:space:]]" /proc/self/uid_map 2>/dev/null; then
    ROOTFUL_MODE=true
else
    ROOTFUL_MODE=false
    echo "Rootless container detected — running as-is, no privilege dropping"
fi

# --- Privilege dropping (rootful mode only) ---
if [ "$(id -u)" = "0" ] && [ "$ROOTFUL_MODE" = true ]; then
    if [ -n "$HERMES_UID" ] && [ "$HERMES_UID" != "$(id -u hermes)" ]; then
        echo "Changing hermes UID to $HERMES_UID"
        usermod -u "$HERMES_UID" hermes
    fi

    if [ -n "$HERMES_GID" ] && [ "$HERMES_GID" != "$(id -g hermes)" ]; then
        echo "Changing hermes GID to $HERMES_GID"
        groupmod -o -g "$HERMES_GID" hermes 2>/dev/null || true
    fi

    # Only chown when HERMES_UID is explicitly set to a non-default value
    needs_chown=false
    if [ -n "$HERMES_UID" ] && [ "$HERMES_UID" != "10000" ]; then
        needs_chown=true
    fi
    if [ "$needs_chown" = true ]; then
        echo "Fixing ownership of $HERMES_HOME to hermes"
        chown -R hermes:hermes "$HERMES_HOME" 2>/dev/null || \
            echo "Warning: chown failed — continuing anyway"
    fi

    if [ -f "$HERMES_HOME/config.yaml" ]; then
        chown hermes:hermes "$HERMES_HOME/config.yaml" 2>/dev/null || true
        chmod 640 "$HERMES_HOME/config.yaml" 2>/dev/null || true
    fi

    echo "Dropping privileges to hermes user"
    exec su -s /bin/sh -c 'exec "$0" "$@"' hermes -- "$0" "$@"
fi

# --- Running as non-root (hermes or rootless root) from here ---
# Activate venv if present (official build), otherwise use system pip install
if [ -f "${INSTALL_DIR}/.venv/bin/activate" ]; then
    source "${INSTALL_DIR}/.venv/bin/activate"
fi

# Create essential directory structure
mkdir -p "$HERMES_HOME"/{cron,sessions,logs,hooks,memories,skills,skins,plans,workspace,home}

# .env
if [ ! -f "$HERMES_HOME/.env" ]; then
    cp "$INSTALL_DIR/.env.example" "$HERMES_HOME/.env"
fi

# config.yaml
if [ ! -f "$HERMES_HOME/config.yaml" ]; then
    cp "$INSTALL_DIR/cli-config.yaml.example" "$HERMES_HOME/config.yaml"
fi

# SOUL.md
if [ ! -f "$HERMES_HOME/SOUL.md" ]; then
    cp "$INSTALL_DIR/docker/SOUL.md" "$HERMES_HOME/SOUL.md"
fi

# Sync bundled skills (manifest-based so user edits are preserved)
if [ -d "$INSTALL_DIR/skills" ]; then
    python3 "$INSTALL_DIR/tools/skills_sync.py"
fi

# Final exec: if first arg is an executable, run it directly;
# otherwise treat args as hermes subcommand.
if [ $# -gt 0 ] && command -v "$1" >/dev/null 2>&1; then
    exec "$@"
fi
exec hermes "$@"
