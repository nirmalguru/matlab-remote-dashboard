#!/usr/bin/env bash
# Build the files of a release into dist/ - nothing is installed or uploaded.
#   mrdash_<version>_all.deb   Ubuntu / Debian
#   mrdash-<version>.tar.gz    any Linux, with install.sh
#   SHA256SUMS                 to check a download:  sha256sum -c SHA256SUMS
# The version comes from APP_VERSION in backend.py, the release notes (build/NOTES.md) from CHANGELOG.md.
#
#   packaging/build-release.sh           build
#   packaging/build-release.sh v1.0.1    build, but stop if the version is not 1.0.1 (used on GitHub)
set -euo pipefail
umask 022
cd "$(dirname "${BASH_SOURCE[0]}")/.."

VERSION="$(sed -n 's/^APP_VERSION = "\([0-9]*\.[0-9]*\.[0-9]*\)".*/\1/p' backend.py)"
[ -n "$VERSION" ] || { echo "backend.py needs APP_VERSION = \"major.minor.patch\""; exit 1; }
if [ -n "${1:-}" ] && [ "$1" != "v$VERSION" ]; then
  echo "The tag is $1, but APP_VERSION in backend.py is $VERSION"; exit 1
fi

for f in "mrdash_${VERSION}_all.deb" "mrdash-$VERSION.tar.gz"; do
  grep -qF "$f" README.md || { echo "README.md does not name $f (update the version in its commands)"; exit 1; }
done

mkdir -p build dist
awk -v v="## $VERSION" '/^## /{on = ($0 == v || index($0, v " ") == 1); next} on' CHANGELOG.md > build/NOTES.md
grep -q '[^[:space:]]' build/NOTES.md || { echo "CHANGELOG.md has no section '## $VERSION'"; exit 1; }

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK:?}"' EXIT
APP=(mrdash.py backend.py mrdash_icon.svg README.md GUIDE.md CHANGELOG.md LICENSE.txt screenshot.png examples)

# ---- .deb
P="$WORK/deb"
mkdir -p "$P"/DEBIAN "$P"/usr/{bin,share/{mrdash,applications,doc/mrdash,icons/hicolor/scalable/apps}}
cp -R "${APP[@]}" "$P/usr/share/mrdash/"
cp LICENSE.txt "$P/usr/share/doc/mrdash/copyright"
cp mrdash_icon.svg "$P/usr/share/icons/hicolor/scalable/apps/mrdash.svg"
cp packaging/mrdash.desktop "$P/usr/share/applications/"
printf '#!/bin/sh\nexec /usr/bin/python3 /usr/share/mrdash/mrdash.py "$@"\n' > "$P/usr/bin/mrdash"
cp packaging/debian/{postinst,prerm} "$P/DEBIAN/"
find "$P" -type d -name __pycache__ -prune -exec rm -r {} +
find "$P" -type d -exec chmod 755 {} +
find "$P" -type f -exec chmod 644 {} +
chmod 755 "$P/usr/bin/mrdash" "$P/DEBIAN/postinst" "$P/DEBIAN/prerm"
SIZE="$(du -sk "$P/usr" | cut -f1)"
sed -e "s/@VERSION@/$VERSION/" -e "s/@SIZE@/$SIZE/" packaging/debian/control > "$P/DEBIAN/control"
dpkg-deb --root-owner-group --build "$P" "dist/mrdash_${VERSION}_all.deb" > /dev/null

# ---- .tar.gz
T="$WORK/mrdash-$VERSION"
mkdir "$T"
cp -R "${APP[@]}" install.sh tests "$T/"
find "$T" -type d -name __pycache__ -prune -exec rm -r {} +
chmod 755 "$T/install.sh"
tar -C "$WORK" --owner=0 --group=0 --sort=name -czf "dist/mrdash-$VERSION.tar.gz" "mrdash-$VERSION"

(cd dist && sha256sum "mrdash_${VERSION}_all.deb" "mrdash-$VERSION.tar.gz" > SHA256SUMS)
echo "Built version $VERSION:"
(cd dist && ls -l "mrdash_${VERSION}_all.deb" "mrdash-$VERSION.tar.gz" SHA256SUMS)
