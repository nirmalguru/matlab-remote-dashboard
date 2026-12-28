#!/usr/bin/env bash
# Install or update MATLAB Remote Dashboard for the current user - no sudo needed.
#   program   ~/.local/share/mrdash        (app/ = the program, venv/ = its private Python)
#   settings  ~/.config/mrdash             (kept by updates and by --uninstall)
#   command   mrdash
#   menu      "MATLAB Remote Dashboard"
#
#   ./install.sh              install, or update the installed version
#   ./install.sh --force      also replace a newer installed version
#   ./install.sh --uninstall  remove the app (keeps its settings, and jobs on the servers)
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
version_in() { sed -n 's/^APP_VERSION = "\([^"]*\)".*/\1/p' "$1" 2>/dev/null || true; }
VERSION="$(version_in "$SRC/backend.py")"
[ -n "$VERSION" ] || { echo "Cannot read APP_VERSION from backend.py"; exit 1; }
[ -n "${HOME:-}" ] || { echo "HOME is not set"; exit 1; }
TITLE="MATLAB Remote Dashboard"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
DEST="$DATA/mrdash"
BIN="$HOME/.local/bin"
DESKTOP="$DATA/applications/mrdash.desktop"
ICONS="$DATA/icons/hicolor"
ICONDIR="$ICONS/scalable/apps"
# The icon name carries a short hash of the picture, so a new mrdash_icon.svg gets a new
# name and GNOME cannot keep showing a cached copy of the old one.
# The menu entry uses the full path: a running GNOME Shell can miss a new icon *name* until
# the next login, but it always finds a file.
ICONNAME="mrdash-$(md5sum "$SRC/mrdash_icon.svg" | cut -c1-8)"
QT="PySide6-Essentials>=6.5"
# (In the rm lines, ${NAME:?} stops the script if a name is ever empty.)

refresh_icons() {
  # Desktops cache icons; bumping the theme folder and its cache makes them reload.
  touch "$ICONS" 2>/dev/null || true
  command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -f -t -q "$ICONS" 2>/dev/null || true
  command -v update-desktop-database >/dev/null && update-desktop-database "$DATA/applications" 2>/dev/null || true
}

case "${1:-}" in
  ""|--force|--uninstall) ;;
  *) echo "Unknown option: $1"; echo "Use: bash install.sh [--force | --uninstall]"; exit 2;;
esac

if pgrep -u "$(id -u)" -f -- "$DEST/app/mrdash.py" >/dev/null 2>&1; then
  echo "$TITLE is open. Close its window and run this again (running jobs are not affected)."
  exit 1
fi

if [ "${1:-}" = "--uninstall" ]; then
  rm -rf "${DEST:?}/app" "${DEST:?}/venv"
  rmdir "$DEST" 2>/dev/null || true
  rm -f "${BIN:?}/mrdash" "${DESKTOP:?}" "${ICONDIR:?}"/mrdash-*.svg
  refresh_icons
  echo "Removed $TITLE."
  echo "Kept: its settings (~/.config/mrdash), its log (~/.cache/mrdash) and your jobs on the servers."
  exit 0
fi

if [ -e /usr/share/mrdash/mrdash.py ]; then
  echo "$TITLE is already installed from the .deb package. Update it with the new .deb, or remove it first:"
  echo "  sudo apt remove mrdash"
  exit 1
fi

INSTALLED="$(version_in "$DEST/app/backend.py")"
if [ -n "$INSTALLED" ] && [ "$INSTALLED" != "$VERSION" ] && [ "${1:-}" != "--force" ] &&
   [ "$(printf '%s\n%s\n' "$INSTALLED" "$VERSION" | sort -V | tail -n1)" = "$INSTALLED" ]; then
  echo "Version $INSTALLED is installed, which is newer than this one ($VERSION). Nothing was changed."
  echo "To go back to $VERSION anyway:  bash install.sh --force"
  exit 1
fi
if [ -e "$BIN/mrdash" ] && ! grep -q "/mrdash/app/" "$BIN/mrdash"; then
  echo "$BIN/mrdash already exists and belongs to another program. Nothing was changed."
  exit 1
fi

if [ -z "$INSTALLED" ]; then echo "==> Installing $TITLE $VERSION"
elif [ "$INSTALLED" = "$VERSION" ]; then echo "==> Reinstalling $TITLE $VERSION"
else echo "==> Updating $TITLE from $INSTALLED to $VERSION"; fi

echo "==> Checking requirements"
command -v python3 >/dev/null || { echo "Missing python3:   sudo apt install python3"; exit 1; }
command -v ssh >/dev/null     || { echo "Missing ssh:       sudo apt install openssh-client"; exit 1; }
if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
  echo "Missing python3-venv:   sudo apt install python3-venv"; exit 1
fi

# Everything new is prepared next to the installed app and swapped in at the end: if a step
# fails (no internet, disk full), the installed version stays as it was.
clean_new() { rm -rf "${DEST:?}/app.new" "${DEST:?}/venv.new"; }
mkdir -p "$DEST"
clean_new
trap 'clean_new; rmdir "$DEST" 2>/dev/null || true' EXIT

mkdir "$DEST/app.new"
cp "$SRC"/{mrdash.py,backend.py,mrdash_icon.svg,README.md,GUIDE.md,CHANGELOG.md,LICENSE.txt,screenshot.png} "$DEST/app.new/"
cp -R "$SRC/examples" "$DEST/app.new/examples"

qt_ok() {   # does this Python have a PySide6 that is new enough?
  "$1/bin/python" -c 'import sys, PySide6.QtWidgets as _, PySide6
sys.exit(tuple(map(int, PySide6.__version__.split(".")[:2])) < (6, 5))' 2>/dev/null
}
if ! qt_ok "$DEST/venv"; then
  echo "==> Installing Qt for Python (PySide6) - about 100 MB, this can take a minute"
  python3 -m venv "$DEST/venv.new"
  "$DEST/venv.new/bin/python" -m pip install --quiet --disable-pip-version-check "$QT"
  qt_ok "$DEST/venv.new" || { echo "PySide6 did not install correctly"; exit 1; }
fi

echo "==> Putting the new version in place"
if [ -d "$DEST/venv.new" ]; then
  rm -rf "${DEST:?}/venv"
  mv "$DEST/venv.new" "$DEST/venv"
fi
rm -rf "${DEST:?}/app.old"
if [ -d "$DEST/app" ]; then mv "$DEST/app" "$DEST/app.old"; fi
mv "$DEST/app.new" "$DEST/app"
rm -rf "${DEST:?}/app.old"

mkdir -p "$BIN" "$DATA/applications" "$ICONDIR"
cat > "$BIN/mrdash.tmp" <<EOT
#!/bin/sh
exec "$DEST/venv/bin/python" "$DEST/app/mrdash.py" "\$@"
EOT
chmod +x "$BIN/mrdash.tmp"
mv -f "$BIN/mrdash.tmp" "$BIN/mrdash"
rm -f "${ICONDIR:?}"/mrdash-*.svg
cp "$SRC/mrdash_icon.svg" "$ICONDIR/$ICONNAME.svg"
cat > "$DESKTOP.tmp" <<EOT
[Desktop Entry]
Type=Application
Name=$TITLE
GenericName=Remote job dashboard
Comment=Launch, watch and stop MATLAB jobs on a remote server over SSH
Exec="$BIN/mrdash"
Icon=$ICONDIR/$ICONNAME.svg
Terminal=false
Categories=Development;Science;Utility;
Keywords=matlab;ssh;server;jobs;simulation;remote;mrdash;
StartupWMClass=mrdash
EOT
mv -f "$DESKTOP.tmp" "$DESKTOP"
refresh_icons

if [ "${XDG_SESSION_TYPE:-}" = "x11" ] && [[ "$(ldconfig -p 2>/dev/null)" != *libxcb-cursor.so.0* ]]; then
  echo
  echo "NOTE: on X11 sessions Qt needs one extra library:  sudo apt install libxcb-cursor0"
fi

echo
echo "Done: $TITLE $VERSION. Start it from the app menu, or run:  mrdash"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "(open a new terminal first so that ~/.local/bin is on your PATH)";; esac
