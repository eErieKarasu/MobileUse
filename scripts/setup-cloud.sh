#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
python3 -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11+ is required"'
node -e 'if (Number(process.versions.node.split(".")[0]) < 22) throw new Error("Node.js 22+ is required")'

python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt -r requirements-vision.txt
npm --prefix dashboard/ui ci
npm --prefix dashboard/ui run build
