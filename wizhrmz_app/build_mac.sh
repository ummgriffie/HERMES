#!/bin/bash
# Builds WizHrmz.app and WizHrmz.dmg on a Mac.
# Needs Python 3.10+ from python.org (or Homebrew). Run:  bash build_mac.sh
set -e
cd "$(dirname "$0")"
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --quiet --upgrade pip
python -m pip install --quiet pyinstaller pywebview pyobjc-framework-WebKit
pyinstaller --noconfirm --clean --windowed \
  --name WizHrmz \
  --icon wizhrmz.icns \
  --osx-bundle-identifier com.wizhrmz.dashboard \
  --add-data "wizhrmz_app.html:." \
  --add-data "logo.svg:." \
  --add-data "wizhrmz.ico:." \
  wizhrmz_app.py
rm -f dist/WizHrmz.dmg
hdiutil create -volname WizHrmz -srcfolder dist/WizHrmz.app -ov -format UDZO dist/WizHrmz.dmg
echo "Built dist/WizHrmz.app and dist/WizHrmz.dmg"
