#!/usr/bin/env bash
# Install the browser extras if needed, then run the Facebook scraper.
# All arguments are forwarded:  ./scripts/start_fb_scraping.sh --delay 8 --limit 50
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v outreach &>/dev/null; then
    echo "❌  'outreach' not found. Activate your virtualenv and run: pip install -e '.[browser]'"
    exit 1
fi

if ! python3 -c "import playwright.sync_api" &>/dev/null; then
    echo "⚠  Playwright not found. Installing..."
    pip install -e '.[browser]'
    playwright install chromium
fi

echo "▶  Starting Facebook email scraper (a browser window will open)…"
exec outreach scrape facebook "$@"
