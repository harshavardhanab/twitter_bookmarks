#!/bin/bash
# Install (or remove) the always-on `bm bot` LaunchAgent for the current user.
#
#   scripts/install-bot-launchd.sh               # install and start now
#   scripts/install-bot-launchd.sh --dry-run     # print the plist, change nothing
#   scripts/install-bot-launchd.sh --uninstall   # unload and delete it
#
# Logs: data/logs/bot.log
set -euo pipefail

LABEL="local.bm.bot"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
TEMPLATE="$REPO/launchd/$LABEL.plist.template"
WRAPPER="$REPO/scripts/bm-bot.sh"
LOGDIR="${BM_HOME:-$REPO/data}/logs"
TARGET="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

MODE="install"
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) MODE="dry-run"; shift ;;
    --uninstall) MODE="uninstall"; shift ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ "$MODE" = "uninstall" ]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$TARGET"
  echo "Removed $LABEL."
  exit 0
fi

xml_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
sed_escape() { printf '%s' "$1" | sed -e 's/[\\|&]/\\&/g'; }

render() {
  sed -e "s|__WRAPPER__|$(sed_escape "$(xml_escape "$WRAPPER")")|" \
      -e "s|__LOGDIR__|$(sed_escape "$(xml_escape "$LOGDIR")")|" \
      "$TEMPLATE"
}

TMP="$(mktemp -t "$LABEL")"
trap 'rm -f "$TMP"' EXIT
render > "$TMP"
plutil -lint "$TMP" >/dev/null

if [ "$MODE" = "dry-run" ]; then
  cat "$TMP"
  echo "--- plist is valid; would install to $TARGET" >&2
  exit 0
fi

command -v uv >/dev/null || [ -x "$HOME/.local/bin/uv" ] || [ -x /opt/homebrew/bin/uv ] || {
  echo "uv not found; install it first (https://docs.astral.sh/uv/)" >&2; exit 1; }
chmod +x "$WRAPPER"
mkdir -p "$LOGDIR" "$(dirname "$TARGET")"
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
cp "$TMP" "$TARGET"
launchctl bootstrap "$DOMAIN" "$TARGET"
echo "Installed $LABEL: running in background, logs in $LOGDIR/bot.log"
