#!/bin/sh
set -eu

if [ "$#" -ne 2 ]; then
    echo "Usage: $0 TESTED_ELF OUTPUT_DIRECTORY" >&2
    exit 2
fi
elf=$1
out=$2
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
expected=ae25ae6de373c5ba040bdce9611a4b3079e40dac1c64b61e1a3c377213762009
printf '%s  %s\n' "$expected" "$elf" | sha256sum --check --status || {
    echo 'The supplied file does not match the tested e9dd490 RISC-V daemon.' >&2
    exit 1
}

export SOURCE_DATE_EPOCH=1795845596
name=cyberdeck-service-native
version=0.1+native.3-1
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
install -Dm755 "$elf" "$root/usr/lib/$name/cyberdeck_daemon"
install -Dm644 "$here/native-uart.conf" "$root/usr/share/$name/native-uart.conf"
install -Dm644 "$here/README.md" "$root/usr/share/doc/$name/README.md"
install -Dm644 "$here/../copyright" "$root/usr/share/doc/$name/copyright"
install -d "$root/DEBIAN" "$out"
cat > "$root/DEBIAN/control" <<CONTROL
Package: $name
Version: $version
Architecture: riscv64
Section: utils
Priority: optional
Maintainer: Eric Migicovsky <ericmigi@gmail.com>
Depends: cyberdeck-service, libc6 (>= 2.34), libgcc-s1, libstdc++6 (>= 13.2)
Description: Opt-in native K230 PPoUART backend for Cyberdeck
 Adds a separately selectable native backend for the existing Cyberdeck
 service, including keyboard, touchpad and display endpoint handling.
CONTROL
(cd "$root" && find usr -type f -print0 | LC_ALL=C sort -z | xargs -0 md5sum > DEBIAN/md5sums)
chmod 755 "$root"
find "$root" -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +
dpkg-deb --root-owner-group --uniform-compression --threads-max=1 -Zxz -z6 \
    --build "$root" "$out/${name}_${version}_riscv64.deb"
