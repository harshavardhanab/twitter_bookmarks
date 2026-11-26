#!/bin/bash
# Always-on Telegram command bot (`bm bot`), run by launchd (see scripts/install-bot-launchd.sh).
set -u

REPO="$(cd "$(dirname "$0")/.." && pwd)"
export BM_HOME="${BM_HOME:-$REPO/data}"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

exec uv run --project "$REPO" bm bot
