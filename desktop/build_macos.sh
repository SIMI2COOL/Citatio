#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

python3 -m pip install -r ./requirements.txt
python3 -m pip install pyinstaller

ICON_ARG=()
if [ -f "./icon.icns" ]; then
  ICON_ARG=(--icon "./icon.icns")
elif [ -f "./dist/svgviewer-output (3) (1).ico" ]; then
  ICON_ARG=(--icon "./dist/svgviewer-output (3) (1).ico")
elif [ -f "./assets/icon.ico" ]; then
  ICON_ARG=(--icon "./assets/icon.ico")
fi

# On macOS we build an .app bundle (no --onefile) so Finder/Applications launch it naturally.
python3 -m PyInstaller \
  --noconfirm \
  --clean \
  --name "Citatio" \
  --windowed \
  "${ICON_ARG[@]}" \
  ./Citatio.py

# Ensure the built .app bundle has the correct icon and metadata in Info.plist.
APP_BUNDLE="$SCRIPT_DIR/dist/Citatio.app"
if [ -d "$APP_BUNDLE" ]; then
  if [ -f "./icon.icns" ]; then
    mkdir -p "$APP_BUNDLE/Contents/Resources"
    cp "./icon.icns" "$APP_BUNDLE/Contents/Resources/Icon.icns"
  fi

  python3 - <<PY
import os, pathlib, plistlib

app_bundle = pathlib.Path(r"$APP_BUNDLE")
info_plist = app_bundle / "Contents" / "Info.plist"
version = os.environ.get("CITATIO_VERSION", "1.1.0")

if info_plist.exists():
    with info_plist.open("rb") as f:
        plist = plistlib.load(f)
    if (app_bundle / "Contents" / "Resources" / "Icon.icns").exists():
        plist["CFBundleIconFile"] = "Icon"
    plist["CFBundleIdentifier"] = "com.citatio.app"
    plist["CFBundleShortVersionString"] = version
    plist["CFBundleVersion"] = version
    plist["NSHighResolutionCapable"] = True
    with info_plist.open("wb") as f:
        plistlib.dump(plist, f)
PY

  # Refresh bundle timestamp so Finder re-reads metadata.
  touch "$APP_BUNDLE" 2>/dev/null || true
fi

echo "Built (macOS): $SCRIPT_DIR/dist/Citatio.app"
