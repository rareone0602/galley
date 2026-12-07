#!/usr/bin/env bash
# Install Galley for this user: a virtualenv in ~/.local/share/galley, the
# `galley` command in ~/.local/bin, and the UI built from source.
#
# The install is editable, so it runs the code in this checkout: pull, rebuild
# the UI, and restart the hub to update. Run `galley hub` to start it.
set -euo pipefail
cd "$(dirname "$0")/.."

data="${XDG_DATA_HOME:-$HOME/.local/share}/galley"
# GALLEY_VENV puts the virtualenv somewhere else, for a machine whose home
# directory is not the place for a few hundred megabytes:
#   GALLEY_VENV=/scratch/users/$USER/venvs/galley-hub ./deploy/install.sh
venv="${GALLEY_VENV:-$data/venv}"
mkdir -p "$data" "$HOME/.local/bin"
python3 -m venv "$venv"
"$venv/bin/pip" install -q -e .
ln -sfn "$venv/bin/galley" "$HOME/.local/bin/galley"
(cd ui && npm ci --silent && npx vite build >/dev/null)

echo "installed: $(command -v galley || echo "$HOME/.local/bin/galley")"
echo "start it:  galley hub        (http://127.0.0.1:8120 with --port 8120)"
echo "keep it:   see deploy/galley-hub.service"
