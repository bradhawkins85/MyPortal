#!/bin/bash
# Zips the built macOS chat app for release, as devices download it. Each
# processor type gets its own zip, so a Mac downloads only the one it runs.
#
# build-id.txt hashes what the chat app is built from, so a device can tell
# that a new release did not change the chat app and keep the copy it has.
#
# Usage: package-macos.sh <amd64|arm64> <output.zip>   (after npm run build:mac)
set -euo pipefail

ARCH="${1:?Usage: $0 <amd64|arm64> <output.zip>}"
OUTPUT="${2:?Usage: $0 <amd64|arm64> <output.zip>}"
SHELL_DIR="$(cd "$(dirname "$0")" && pwd)"

case "$ARCH" in
    amd64) BUILT="$SHELL_DIR/dist/mac"; MACHO_ARCH=x86_64 ;;
    arm64) BUILT="$SHELL_DIR/dist/mac-arm64"; MACHO_ARCH=arm64 ;;
    *) echo "Unknown architecture: $ARCH" >&2; exit 2 ;;
esac

APP="$BUILT/myportal-tray-chat.app"
EXECUTABLE="Contents/MacOS/myportal-tray-chat"
if [ ! -x "$APP/$EXECUTABLE" ]; then
    echo "$APP does not hold a built chat app." >&2
    ls -l "$BUILT" "$APP/Contents/MacOS" >&2 || true
    exit 1
fi
if [ "$(lipo -archs "$APP/$EXECUTABLE")" != "$MACHO_ARCH" ]; then
    echo "$APP is not built for $ARCH." >&2
    exit 1
fi

mkdir -p "$(dirname "$OUTPUT")"
OUTPUT="$(cd "$(dirname "$OUTPUT")" && pwd)/$(basename "$OUTPUT")"
STAGING="$(mktemp -d)"
trap 'rm -rf "$STAGING"' EXIT
ditto "$APP" "$STAGING/myportal-tray-chat.app"

# The architecture is part of the ID, so a Mac whose files were migrated from
# another processor type downloads the right build.
{
    echo "darwin-$ARCH"
    cd "$SHELL_DIR"
    shasum -a 256 main.js preload.js package.json package-lock.json ../scripts/build-macos-icons.sh
} | shasum -a 256 | cut -d' ' -f1 > "$STAGING/build-id.txt"

rm -f "$OUTPUT"
# -y keeps the links inside the frameworks as links.
(cd "$STAGING" && zip -9 -qryX "$OUTPUT" build-id.txt myportal-tray-chat.app)
echo "Packaged chat app build $(cat "$STAGING/build-id.txt") for $ARCH ($(( $(stat -f %z "$OUTPUT") / 1048576 )) MB)"
