#!/bin/sh
set -eu
cd "$(dirname "$0")"

PKG_NAME="debian-gnome-esim-manager"
VERSION=$(awk '/^Version:/ {print $2}' debian-pkg/DEBIAN/control)
OUT_DEB="${PKG_NAME}_${VERSION}_all.deb"

stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT

pkg="$stage/pkg"
cp -a debian-pkg "$pkg"

install -d \
    "$pkg/usr/bin" \
    "$pkg/usr/lib/$PKG_NAME/esim_manager" \
    "$pkg/usr/share/$PKG_NAME" \
    "$pkg/usr/share/icons/hicolor/scalable/apps" \
    "$pkg/usr/share/doc/$PKG_NAME"

# Application Python package (exclude __pycache__)
for f in esim_manager/*.py; do
    install -m 0644 "$f" "$pkg/usr/lib/$PKG_NAME/$f"
done
chmod 0755 "$pkg/usr/lib/$PKG_NAME/esim_manager/helper.py"

# CLI launcher
install -m 0755 esim-manager "$pkg/usr/bin/esim-manager"

# Root-owned Polkit helper entry point
cat > "$pkg/usr/lib/$PKG_NAME/esim-manager-helper" <<'EOF'
#!/usr/bin/python3
import sys
sys.path.insert(0, "/usr/lib/debian-gnome-esim-manager")
from esim_manager.helper import main
sys.exit(main())
EOF
chmod 0755 "$pkg/usr/lib/$PKG_NAME/esim-manager-helper"

# Assets & docs
install -m 0644 assets/gsma-rsp2-root-ci1.pem "$pkg/usr/share/$PKG_NAME/gsma-rsp2-root-ci1.pem"
install -m 0644 assets/debian-gnome-esim-manager.svg "$pkg/usr/share/icons/hicolor/scalable/apps/debian-gnome-esim-manager.svg"
install -m 0644 README.md "$pkg/usr/share/doc/$PKG_NAME/README.md"
install -m 0644 LICENSE "$pkg/usr/share/doc/$PKG_NAME/copyright"

chmod 0755 "$pkg/DEBIAN/postinst" "$pkg/DEBIAN/postrm"

if command -v desktop-file-validate >/dev/null 2>&1; then
    desktop-file-validate "$pkg/usr/share/applications/debian-gnome-esim-manager.desktop"
fi

dpkg-deb --root-owner-group --build "$pkg" "$OUT_DEB"
echo "Built $OUT_DEB"
