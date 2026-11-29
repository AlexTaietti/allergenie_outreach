#!/usr/bin/env bash
# ╔══════════════════════════════════════════════════════════════╗
# ║         run_fb_scraper.sh                                    ║
# ║  Sets up the environment and runs fb_email_scraper.py        ║
# ║  The script launches its own browser via Playwright.         ║
# ╚══════════════════════════════════════════════════════════════╝
#
# USAGE:
#   chmod +x run_fb_scraper.sh
#   ./run_fb_scraper.sh                      # default settings
#   ./run_fb_scraper.sh --batch 100          # pass args to the scraper
#   ./run_fb_scraper.sh --delay 8 --limit 50
#
# All arguments are forwarded to fb_email_scraper.py

set -euo pipefail

# Resolve the directory containing this shell script, following symlinks
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRAPER_SCRIPT="${SCRIPT_DIR}/../scrapers/fb_email_scraper.py"

# ── Check Python is available ─────────────────────────────────────────────────
if ! command -v python3 &>/dev/null; then
    echo "❌  python3 not found. Please install Python 3.9 or later."
    exit 1
fi

# ── Check the scraper script exists ───────────────────────────────────────────
if [[ ! -f "$SCRAPER_SCRIPT" ]]; then
    echo "❌  Cannot find fb_email_scraper.py at: $SCRAPER_SCRIPT"
    echo "    Expected at: $SCRAPER_SCRIPT"
    exit 1
fi

# ── Check Playwright is installed ─────────────────────────────────────────────
if ! python3 -c "from playwright.sync_api import sync_playwright" &>/dev/null; then
    echo "⚠  Playwright not found. Installing..."
    pip install playwright
    playwright install chromium
    echo "✔  Playwright installed."
fi

# ── Run the scraper ───────────────────────────────────────────────────────────
echo ""
echo "▶  Starting Facebook email scraper..."
echo "   A browser window will open automatically."
echo "   Args: $*"
echo ""

python3 "$SCRAPER_SCRIPT" "$@"