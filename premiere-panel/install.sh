#!/bin/sh
# macOS: installs the panel for the current user and enables unsigned CEP panels.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/Library/Application Support/Adobe/CEP/extensions/com.autocut.panel"
mkdir -p "$DEST"
cp -R "$HERE/CSXS" "$HERE/jsx" "$HERE/client" "$DEST"
for v in 9 10 11 12; do defaults write com.adobe.CSXS.$v PlayerDebugMode 1; done
echo "Installed to $DEST. Restart Premiere, then Window > Extensions > AutoCut."
