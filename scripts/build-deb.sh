#!/usr/bin/env bash
# Build a Debian/Ubuntu package from the PyInstaller one-file binary.
#
# Run AFTER scripts/build-appimage.sh (it leaves dist/ia-interact behind):
#   DEB_ARCH=x86_64 scripts/build-deb.sh        (or aarch64)
# Output: release/ia-interact-linux-<arch>.deb
#
# Layout: /opt/ia-interact/ia-interact (the binary, Python + Tk bundled),
# /usr/bin/ia-interact (launcher: terminal -> CLI, otherwise GUI; arguments
# pass straight through), a desktop entry and the icon.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BINARY="$ROOT_DIR/dist/ia-interact"
ICON_PNG="$ROOT_DIR/assets/icons/internet-archive.png"
RELEASE_DIR="$ROOT_DIR/release"
ARCH_IN="${DEB_ARCH:-${APPIMAGE_ARCH:-x86_64}}"

case "$ARCH_IN" in
  x86_64|amd64)   FILE_ARCH="x86_64";  DEB_ARCH_NAME="amd64" ;;
  aarch64|arm64)  FILE_ARCH="aarch64"; DEB_ARCH_NAME="arm64" ;;
  *) printf 'Unsupported DEB_ARCH: %s (use x86_64 or aarch64)\n' "$ARCH_IN" >&2; exit 1 ;;
esac

if [ ! -x "$BINARY" ]; then
  printf 'Missing %s - run scripts/build-appimage.sh first.\n' "$BINARY" >&2
  exit 1
fi

VERSION="$(sed -n 's/^__version__ *= *"\(.*\)"/\1/p' "$ROOT_DIR/version.py")"
if [ -z "$VERSION" ]; then
  printf 'Could not read the version from version.py\n' >&2
  exit 1
fi

PKG_DIR="$ROOT_DIR/build/deb/ia-interact_${VERSION}_${DEB_ARCH_NAME}"
OUTPUT="$RELEASE_DIR/ia-interact-linux-${FILE_ARCH}.deb"
rm -rf "$PKG_DIR"
mkdir -p "$PKG_DIR/DEBIAN" \
         "$PKG_DIR/opt/ia-interact" \
         "$PKG_DIR/usr/bin" \
         "$PKG_DIR/usr/share/applications" \
         "$PKG_DIR/usr/share/icons/hicolor/256x256/apps" \
         "$PKG_DIR/usr/share/doc/ia-interact"

install -m 0755 "$BINARY" "$PKG_DIR/opt/ia-interact/ia-interact"
install -m 0644 "$ICON_PNG" "$PKG_DIR/usr/share/icons/hicolor/256x256/apps/ia-interact.png"
install -m 0644 "$ROOT_DIR/LICENSE" "$PKG_DIR/usr/share/doc/ia-interact/copyright"

cat > "$PKG_DIR/usr/bin/ia-interact" <<'EOF'
#!/bin/sh
# IA Interact launcher: no arguments in a terminal -> CLI, otherwise GUI.
BIN=/opt/ia-interact/ia-interact
if [ "$#" -eq 0 ]; then
  if [ -t 0 ] && [ -t 1 ]; then
    exec "$BIN" --cli
  fi
  exec "$BIN" --gui
fi
exec "$BIN" "$@"
EOF
chmod 0755 "$PKG_DIR/usr/bin/ia-interact"

cat > "$PKG_DIR/usr/share/applications/ia-interact.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=IA Interact
Comment=Upload, download and manage Internet Archive repositories
Exec=ia-interact --gui
Icon=ia-interact
Terminal=false
Categories=Utility;Network;FileTransfer;
EOF
chmod 0644 "$PKG_DIR/usr/share/applications/ia-interact.desktop"

INSTALLED_KB="$(du -sk "$PKG_DIR" | cut -f1)"
cat > "$PKG_DIR/DEBIAN/control" <<EOF
Package: ia-interact
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: ${DEB_ARCH_NAME}
Installed-Size: ${INSTALLED_KB}
Depends: libc6, libx11-6, libxext6, libxrender1, libxft2, libfontconfig1, libxss1
Maintainer: Harry Munday <noreply@github.com>
Homepage: https://github.com/harrypm/IA-Interact
Description: Desktop and command-line client for the Internet Archive
 IA Interact uploads, downloads and manages Internet Archive (archive.org)
 repositories: folder uploads, staged editing (rename, move, replace,
 delete), metadata editing and repository creation. Python and Tk are
 bundled; no Python installation is needed.
EOF

mkdir -p "$RELEASE_DIR"
dpkg-deb --build --root-owner-group "$PKG_DIR" "$OUTPUT"
printf 'Debian package created at %s\n' "$OUTPUT"
