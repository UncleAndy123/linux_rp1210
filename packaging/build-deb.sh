#!/bin/sh
# Build dist/linux-rp1210_<version>_all.deb (needs only dpkg-deb, gzip, python3).
set -eu
cd "$(dirname "$0")/.."
PKG=linux-rp1210
VER=$(python3 -c 'import inline6can; print(inline6can.__version__)')
R=build/root
rm -rf build && mkdir -p "$R/DEBIAN" dist

install -d "$R/usr/lib/python3/dist-packages/inline6can"
install -m 644 inline6can/*.py "$R/usr/lib/python3/dist-packages/inline6can/"
install -D -m 755 packaging/inline6-can "$R/usr/bin/inline6-can"
install -D -m 755 packaging/vcan-up "$R/usr/lib/linux-rp1210/vcan-up"
install -D -m 644 packaging/inline6-can.service "$R/usr/lib/systemd/system/inline6-can.service"
install -D -m 644 packaging/60-cummins-inline6.rules "$R/usr/lib/udev/rules.d/60-cummins-inline6.rules"
install -D -m 644 packaging/inline6-can.default "$R/etc/default/inline6-can"
install -D -m 644 packaging/inline6-can.1 "$R/usr/share/man/man1/inline6-can.1"
gzip -9n "$R/usr/share/man/man1/inline6-can.1"
D="$R/usr/share/doc/$PKG"
install -D -m 644 README.md "$D/README.md"
install -m 644 docs/PROTOCOL.md "$D/PROTOCOL.md"
install -m 644 packaging/debian/copyright "$D/copyright"
printf '%s (%s) stable; urgency=medium\n\n  * Release %s. See https://github.com/UncleAndy123/linux_rp1210/releases\n\n -- UncleAndy123 <UncleAndy123@users.noreply.github.com>  %s\n' \
    "$PKG" "$VER" "$VER" "$(date -R -d "@${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct 2>/dev/null || date +%s)}")" \
    | gzip -9n > "$D/changelog.gz"

for f in postinst prerm postrm; do install -m 755 "packaging/debian/$f" "$R/DEBIAN/$f"; done
install -m 644 packaging/debian/conffiles "$R/DEBIAN/conffiles"
SIZE=$(du -sk --exclude=DEBIAN "$R" | cut -f1)
sed -e "s/@VERSION@/$VER/" packaging/debian/control.in > "$R/DEBIAN/control"
echo "Installed-Size: $SIZE" >> "$R/DEBIAN/control"

find "$R" -type d -exec chmod 755 {} +
OUT="dist/${PKG}_${VER}_all.deb"
dpkg-deb --root-owner-group -Zxz --build "$R" "$OUT"
echo "$OUT"
