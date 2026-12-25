#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$SCRIPT_DIR/GeoBridge.app"
MACOS_DIR="$APP_DIR/Contents/MacOS"

mkdir -p "$MACOS_DIR"
cp "$SCRIPT_DIR/Info.plist" "$APP_DIR/Contents/Info.plist"

echo "Compiling GeoBridge.app..."
swiftc \
  -O \
  -framework AppKit \
  -framework Photos \
  -framework CoreLocation \
  -framework ImageIO \
  "$SCRIPT_DIR/Sources/main.swift" \
  -o "$MACOS_DIR/GeoBridge"

# Stable ad-hoc signature so macOS TCC remembers Photos permission across runs
codesign --force --deep --sign - --identifier "com.geosync.photos-bridge" "$APP_DIR"

echo "Built and signed: $APP_DIR"
