#!/bin/sh
# Build dist/linux-rp1210_<version>_<arch>.deb (needs dpkg-deb, gzip, python3, make and a C compiler).
#   ARCH=arm64 CC=aarch64-linux-gnu-gcc packaging/build-deb.sh     cross-build for another architecture
set -eu
cd "$(dirname "$0")/.."
PKG=linux-rp1210
VER=$(python3 -c 'import inline6can; print(inline6can.__version__)')
ARCH=${ARCH:-$(dpkg --print-architecture)}
R=build/root
rm -rf build && mkdir -p "$R/DEBIAN" dist build/rp1210

# RP1210 library and test client, built in a copy so native and cross builds don't mix
cp rp1210/Makefile rp1210/*.c rp1210/*.h build/rp1210/
make -s -C build/rp1210 VERSION="$VER" CC="${CC:-cc}" inline6.so rp1210-test
${STRIP:-strip} --strip-unneeded build/rp1210/inline6.so build/rp1210/rp1210-test

install -d "$R/usr/lib/python3/dist-packages/inline6can"
install -m 644 inline6can/*.py "$R/usr/lib/python3/dist-packages/inline6can/"
install -D -m 755 packaging/inline6d "$R/usr/bin/inline6d"
install -D -m 755 packaging/inline6-can "$R/usr/bin/inline6-can"
install -D -m 755 build/rp1210/rp1210-test "$R/usr/bin/rp1210-test"
install -D -m 755 packaging/vcan-up "$R/usr/lib/linux-rp1210/vcan-up"
install -D -m 755 packaging/rp1210-register "$R/usr/lib/linux-rp1210/rp1210-register"
install -D -m 644 packaging/inline6d.service "$R/usr/lib/systemd/system/inline6d.service"
install -D -m 644 packaging/60-cummins-inline6.rules "$R/usr/lib/udev/rules.d/60-cummins-inline6.rules"
install -D -m 644 packaging/inline6d.default "$R/etc/default/inline6d"

# RP1210E non-Windows layout (owner rp1210 is set in postinst)
install -d -m 775 "$R/rp1210" "$R/rp1210/so" "$R/rp1210/inline6"
install -m 555 build/rp1210/inline6.so "$R/rp1210/so/inline6.so"
sed "s/@VERSION@/$VER/" packaging/inline6.ini > "$R/rp1210/inline6.ini"
chmod 664 "$R/rp1210/inline6.ini"

for m in inline6-can.1 rp1210-test.1 inline6d.8; do
    s=${m##*.}
    install -D -m 644 "packaging/$m" "$R/usr/share/man/man$s/$m"
    gzip -9n "$R/usr/share/man/man$s/$m"
done
D="$R/usr/share/doc/$PKG"
install -D -m 644 README.md "$D/README.md"
install -m 644 docs/PROTOCOL.md "$D/PROTOCOL.md"
install -m 644 packaging/debian/copyright "$D/copyright"
printf '%s (%s) stable; urgency=medium\n\n  * Release %s. See https://github.com/UncleAndy123/linux_rp1210/releases\n\n -- UncleAndy123 <UncleAndy123@users.noreply.github.com>  %s\n' \
    "$PKG" "$VER" "$VER" "$(date -R -d "@${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct 2>/dev/null || date +%s)}")" \
    | gzip -9n > "$D/changelog.gz"

for f in preinst postinst prerm postrm; do install -m 755 "packaging/debian/$f" "$R/DEBIAN/$f"; done
install -m 644 packaging/debian/conffiles "$R/DEBIAN/conffiles"
SIZE=$(du -sk --exclude=DEBIAN "$R" | cut -f1)
sed -e "s/@VERSION@/$VER/" -e "s/@ARCH@/$ARCH/" packaging/debian/control.in > "$R/DEBIAN/control"
echo "Installed-Size: $SIZE" >> "$R/DEBIAN/control"

find "$R" -type d ! -path "$R/rp1210*" -exec chmod 755 {} +
OUT="dist/${PKG}_${VER}_${ARCH}.deb"
dpkg-deb --root-owner-group -Zxz --build "$R" "$OUT"
echo "$OUT"
