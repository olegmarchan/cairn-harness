#!/usr/bin/env bash
# Install the `orch` command from the develop branch, to try unreleased work on this machine.
#
#   scripts/deploy-dev.sh             install from the local develop branch (works before you push)
#   scripts/deploy-dev.sh --remote    install from GitHub: git+https://github.com/olegmarchan/cairn-harness.git@develop
#   scripts/deploy-dev.sh --editable  install this checkout in editable mode; edits apply immediately
#   scripts/deploy-dev.sh --main      go back to the released main branch on GitHub
#
# Set BRANCH=<name> to deploy another branch. Requires uv (https://docs.astral.sh/uv/).
set -euo pipefail

REPO_URL="https://github.com/olegmarchan/cairn-harness.git"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BRANCH="${BRANCH:-develop}"

command -v uv >/dev/null || { echo "uv is not installed; see https://docs.astral.sh/uv/" >&2; exit 1; }

report() {
  local installed
  installed="$(uv tool dir --bin)/orch"
  echo "Installed: $installed"
  "$installed" --version 2>/dev/null || echo "(this build predates 'orch --version')"
  if [ "$(command -v orch || true)" != "$installed" ]; then
    echo "warning: 'orch' on your PATH resolves to '$(command -v orch || echo nothing)', not to the file above." >&2
    echo "         Put $(uv tool dir --bin) first on PATH or remove the other one." >&2
  fi
}

case "${1:-}" in
  "")         spec="git+file://${ROOT}@${BRANCH}" ;;
  --remote)   spec="git+${REPO_URL}@${BRANCH}" ;;
  --main)     spec="git+${REPO_URL}" ;;
  --editable) uv tool install --force --editable "$ROOT"; report; exit 0 ;;
  *)          sed -n '2,10p' "${BASH_SOURCE[0]}" >&2; exit 2 ;;
esac

echo "Installing cairn-harness from ${spec}"
uv tool install --force --reinstall "$spec"
report
