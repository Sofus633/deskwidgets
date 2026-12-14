#!/usr/bin/env bash
# Run the full offline collector test suite.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

cd "${REPO_ROOT}"

bash -n collector/install.sh
export AGENT_USAGE_DISABLE_KEYRING=1
PYTHONPATH=collector python3 -m unittest discover -s collector/tests -v
