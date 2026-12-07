#!/usr/bin/env bash
# Install Galley for this user: a virtualenv in ~/.local/share/galley, the
# `galley` command in ~/.local/bin, and the UI built from source.
#
# The install is editable, so it runs the code in this checkout: pull, rebuild
# the UI, and restart the hub to update. Run `galley hub` to start it.
set -euo pipefail
cd "$(dirname "$0")/.."

data="${XDG_DATA_HOME:-$HOME/.local/share}/galley"
mkdir -p "$data" "$HOME/.local/bin"
python3 -m venv "$data/venv"
"$data/venv/bin/pip" install -q -e .
ln -sfn "$data/venv/bin/galley" "$HOME/.local/bin/galley"
(cd ui && npm ci --silent && npx vite build >/dev/null)

echo "installed: $(command -v galley || echo "$HOME/.local/bin/galley")"
echo "start it:  galley hub        (http://127.0.0.1:8120 with --port 8120)"
echo "keep it:   see deploy/galley-hub.service"
