#!/bin/bash
# Build "dist/Session Hub.app". It runs the hub from this folder, so keep the folder where it is.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
python="${HUB_PYTHON:-$root/.venv/bin/python}"
app="$root/dist/Session Hub.app"
[ -x "$python" ] || { echo "No Python environment at $python. Create it first, see README.md." >&2; exit 1; }

rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
plist="$app/Contents/Info.plist"
set_key() { /usr/libexec/PlistBuddy -c "Add :$1 string" "$plist" >/dev/null && plutil -replace "$1" -string "$2" "$plist"; }
set_key CFBundleExecutable SessionHub
set_key CFBundleIdentifier io.github.b2pacific.session-hub
set_key CFBundleIconFile AppIcon
set_key CFBundleName "Session Hub"
set_key CFBundlePackageType APPL
set_key CFBundleShortVersionString 1.0
set_key CFBundleVersion "$(date +%Y%m%d.%H%M%S)"     # a new one makes macOS refresh the icon
set_key LSMinimumSystemVersion 13.0
set_key NSMicrophoneUsageDescription "To write messages by speaking."
set_key NSSpeechRecognitionUsageDescription "To turn what you say into a message."
for folder in Documents Desktop Downloads; do
  set_key "NS${folder}FolderUsageDescription" "The hub runs from a folder in $folder, and your projects may be there."
done
set_key HubRoot "$root"
set_key HubPython "$python"
plutil -insert NSAppTransportSecurity -json '{"NSAllowsLocalNetworking": true}' "$plist"

swiftc -O -target "$(uname -m)-apple-macos13.0" -o "$app/Contents/MacOS/SessionHub" "$root/desktop/main.swift"
icons="$(mktemp -d)"
trap 'rm -rf "$icons"' EXIT
swiftc -o "$icons/draw" "$root/desktop/icon.swift"
"$icons/draw" "$icons/AppIcon.iconset"
iconutil -c icns -o "$app/Contents/Resources/AppIcon.icns" "$icons/AppIcon.iconset"
codesign --force --sign - "$app"
echo "Built $app"
