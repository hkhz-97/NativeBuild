#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
cli="${1:-../target/release/nativebuild}"
[[ -x "$cli" ]] || { echo "Build the release CLI or supply its path." >&2; exit 1; }
swift build -c release
app="${2:-.build/NativeBuild Preview.app}"
mkdir -p "$app/Contents/"{MacOS,Helpers}
cp .build/release/NativeBuild "$app/Contents/MacOS/NativeBuild"
# Debug entries name the local build folder.
strip -S "$app/Contents/MacOS/NativeBuild" 2>/dev/null
cp "$cli" "$app/Contents/Helpers/nativebuild"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>NativeBuild</string>
<key>CFBundleIdentifier</key><string>dev.nativebuild.preview</string>
<key>CFBundleName</key><string>NativeBuild Preview</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleVersion</key><string>1</string>
<key>CFBundleShortVersionString</key><string>0.1</string>
<key>LSMinimumSystemVersion</key><string>14.0</string>
</dict></plist>
PLIST
codesign --force --sign - "$app/Contents/Helpers/nativebuild"
codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
