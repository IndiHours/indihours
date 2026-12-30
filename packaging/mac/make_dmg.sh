#!/bin/sh
# Wrap dist/IndiHours.app in a disk image with a shortcut to Applications,
# so installing is "drag IndiHours onto Applications". From the repo root,
# after PyInstaller:
#
#   sh packaging/mac/make_dmg.sh 0.1.0
#
# Output: dist/IndiHours-<version>-mac.dmg
set -eu
version="$1"
stage="build/dmg"
rm -rf "$stage"
mkdir -p "$stage"
cp -R dist/IndiHours.app "$stage/"
ln -s /Applications "$stage/Applications"
hdiutil create -volname "IndiHours" -srcfolder "$stage" -ov -format UDZO "dist/IndiHours-$version-mac.dmg"
