#!/usr/bin/env bash
# The Python wizard is the only installer. It never starts or enables a service.
set -euo pipefail
cd -- "$(dirname -- "$0")"
exec python3 -I -B ./install_wizard.py "$@"
