#!/bin/sh
# Build one release for ha-deploy's release mode (deploy/app.toml names this as `build`).
#
# ha-deploy runs it as the unprivileged deploy-build user, in a read-only export of the commit,
# with only PATH, HOME, HADEPLOY_OUT, and HADEPLOY_SHA set. Everything the service needs to run
# goes into $HADEPLOY_OUT, which ha-deploy then installs as /opt/lanscape-atlas/releases/<sha>
# and stamps with COMMIT (what /healthz reports). This script must not write COMMIT itself.
#
# The release has to work from a different path than it was built in:
#   - `venv --copies`: a default venv links bin/python3 to /usr/bin/python3, a link that leaves
#     the tree, which ha-deploy refuses.
#   - the init script starts the service with `venv/bin/python -m lanscape_atlas serve`, never
#     through venv/bin/lanscape-atlas: that script's first line is the build-time interpreter.
#
# The dependencies are the versions in constraints.txt (what CI tested, and what
# deploy/setup-alpine.sh installs), from wheels only where one exists (--prefer-binary): the
# host has no compiler.
#
# Beside the venv: config.example.toml, which deploy/setup-alpine.sh renders config.toml from
# in release mode, and the logrotate file it installs. ha-deploy adds the init script itself.
set -eu
: "${HADEPLOY_OUT:?run by ha-deploy, or set HADEPLOY_OUT to an empty directory}"

# hatchling writes nothing beside the sources, but pip may: the export is read-only, so build
# from a copy.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp -R . "$work/src"

python3 -m venv --copies "$HADEPLOY_OUT/venv"
"$HADEPLOY_OUT/venv/bin/python" -m pip install --quiet --disable-pip-version-check --no-cache-dir \
	--no-input --prefer-binary -c constraints.txt "$work/src"
install -m 0644 config.example.toml "$HADEPLOY_OUT/config.example.toml"
install -d "$HADEPLOY_OUT/deploy/logrotate"
install -m 0644 deploy/logrotate/lanscape-atlas "$HADEPLOY_OUT/deploy/logrotate/lanscape-atlas"
