#!/bin/sh
# What the OpenRC service runs (as user mcp-webos). Loads the environment
# file, then replaces itself with the server, so supervise-daemon watches the
# server process itself. Run it by hand to see exactly what the service does:
#   su -s /bin/sh mcp-webos -c /opt/mcp-server-webos/run.sh
# (or /opt/mcp-server-webos/current/run.sh under ha-deploy's release mode, deploy/app.toml)
set -eu
ENV_FILE="${MCP_WEBOS_ENV:-/etc/mcp-server-webos/env}"
if [ -r "$ENV_FILE" ]; then
	set -a  # export every variable the file sets
	# shellcheck disable=SC1090
	. "$ENV_FILE"
	set +a
fi
export WEBOS_CONFIG_DIR="${WEBOS_CONFIG_DIR:-/var/lib/mcp-server-webos}"
# The venv beside this script: /opt/mcp-server-webos/venv after install.sh, or the release's own
# under ha-deploy's release mode, where this is /opt/mcp-server-webos/current/run.sh (a link to
# the running release, hence readlink). `python -m`, not the venv's mcp-server-webos script: that
# script names the interpreter by the path the venv was built at, and a release is built in one
# place and run from another.
here=$(dirname "$(readlink -f "$0")")
# MCP_SERVE_ARGS is split into words on purpose (e.g. "--dry-run --no-redact")
# shellcheck disable=SC2086
exec "$here/venv/bin/python" -m webos_mcp serve --http ${MCP_SERVE_ARGS:-}
