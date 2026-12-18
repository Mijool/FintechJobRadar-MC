#!/usr/bin/env bash
git update-index --chmod=+x start_mac.command
set -euo pipefail

# Always run from the folder containing this script (even when launched via Finder)
cd "$(dirname "$0")"

echo "==============================================="
echo "  Starting Local Host Server For Job Radar..."
echo "==============================================="

# Ensure common user/Homebrew binary directories are on PATH
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# Auto-install uv if missing (uv also downloads Python automatically)
if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found. Installing uv (one-time setup)..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

# Sync dependencies from uv.lock and launch server + browser
uv run job-radar || {
  echo ""
  echo "[ERROR] The app stopped unexpectedly. Check the message above."
  read -r -p "Press Enter to close..."
}