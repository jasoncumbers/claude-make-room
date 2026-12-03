#!/usr/bin/env bash
# Removes the make-room skill from your Claude Code folder, only if this repo's install.sh put it there.
# Files it made for you elsewhere are untouched.
set -euo pipefail
NAME="make-room"
MARK=".installed-by-claude-$NAME"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
CLAUDE_DIR="${CLAUDE_DIR%/}"
SKILL_DIR="$CLAUDE_DIR/skills/$NAME"
if [[ -e "$SKILL_DIR/$MARK" ]]; then
  rm -rf "$SKILL_DIR"
  echo "Removed $NAME from $CLAUDE_DIR"
elif [[ -e "$SKILL_DIR" ]]; then
  echo "$SKILL_DIR wasn't installed by this repo, so it was left alone."
else
  echo "$NAME isn't installed in $CLAUDE_DIR. Nothing to remove."
fi
