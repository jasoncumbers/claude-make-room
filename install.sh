#!/usr/bin/env bash
# Installs the make-room skill into your own Claude Code folder.
# It writes only:  <claude folder>/skills/make-room/
# Your claude folder is $CLAUDE_CONFIG_DIR if you set it, otherwise ~/.claude. Run uninstall.sh to remove it.
set -euo pipefail
NAME="make-room"
MARK=".installed-by-claude-$NAME"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
CLAUDE_DIR="${CLAUDE_DIR%/}"
SKILL_DIR="$CLAUDE_DIR/skills/$NAME"

if [[ -e "$SKILL_DIR" && ! -e "$SKILL_DIR/$MARK" ]]; then
  echo "$SKILL_DIR already exists and wasn't installed by this repo. Nothing was changed."
  echo "Rename or remove that folder yourself if you want this one instead."
  exit 1
fi
if [[ -e "$SKILL_DIR" && "${1:-}" != "--force" ]]; then
  echo "$NAME is already installed. Re-run with --force to update it."
  exit 1
fi

mkdir -p "$CLAUDE_DIR/skills"
rm -rf "$SKILL_DIR"
cp -R "$SRC/skill/$NAME" "$SKILL_DIR"
touch "$SKILL_DIR/$MARK"
[[ -d "$SKILL_DIR/bin" ]] && chmod +x "$SKILL_DIR/bin/"*
find "$SKILL_DIR" \( -name '*.sh' -o -name '*.py' \) -exec chmod +x {} +

echo "Installed $NAME into $SKILL_DIR"
echo "Open a new Claude Code session to use it."
