#!/usr/bin/env bash
set -euo pipefail

# ── config ──────────────────────────────────────────────────────────
APPDIR=Fuwari.AppDir
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYVER=3.14
BUNDLE_LAYERSHELL=true  # set false once you confirm QML doesn't use LayerShell

export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt  # manylinux py needs this for TLS
# The bundled Python must not see ~/.local/lib/pythonX.Y: with the same
# version as the host, pip would count packages there as already installed
# and leave them out of the bundle.
export PYTHONNOUSERSITE=1

# ── 0. prerequisites: fail early, not after a 1GB download ───────────
command -v appimagetool >/dev/null || { echo "ERROR: appimagetool missing (AUR: appimagetool-bin)"; exit 1; }
command -v cargo >/dev/null || { echo "ERROR: cargo missing (rustup or pacman: rust)"; exit 1; }
[ -f "$SRC/requirements.txt" ] || { echo "ERROR: requirements.txt missing"; exit 1; }
[ -f "$SRC/fuwari.desktop" ]   || { echo "ERROR: fuwari.desktop missing"; exit 1; }
[ -f "$SRC/assets/fuwari.png" ] || { echo "ERROR: assets/fuwari.png missing"; exit 1; }

# ── 1. fetch + extract the manylinux Python base (old glibc → Deck-safe) ──
if ! ls python${PYVER}*-manylinux2014_x86_64.AppImage >/dev/null 2>&1; then
  echo "Fetching Python base..."
  URL=$(curl -s "https://api.github.com/repos/niess/python-appimage/releases/tags/python${PYVER}" \
        | grep browser_download_url | grep manylinux2014_x86_64 | grep -v aarch64 | grep -v 'cp3[0-9]*t-' \
        | cut -d '"' -f4 | head -1)
  [ -n "$URL" ] || { echo "ERROR: couldn't find base; grab it from the python-appimage releases page"; exit 1; }
  curl -L -o "$(basename "$URL")" "$URL"
  chmod +x python${PYVER}*-manylinux2014_x86_64.AppImage
fi
./python${PYVER}*-manylinux2014_x86_64.AppImage --appimage-extract >/dev/null
rm -rf "$APPDIR"; mv squashfs-root "$APPDIR"
PYBIN=$(ls "$APPDIR"/opt/python*/bin/python3.* | grep -E 'python3\.[0-9]+$' | head -1)

# ── 2. dependencies ──────────────────────────────────────────────────
"$PYBIN" -m pip install --no-warn-script-location -r requirements.txt

# ── 4. Fuwari source + native layer-shell .so ────────────────────────
install -d "$APPDIR/opt/fuwari"
cp "$SRC"/*.py "$APPDIR/opt/fuwari/"
cp -r "$SRC/ui" "$SRC/dictionary" "$SRC/ocr" "$SRC/anki" "$SRC/wayland" "$SRC/udev" "$APPDIR/opt/fuwari/"
rm -rf "$APPDIR/opt/fuwari/wayland/fuwari-layer-shell/target"
# dev-only helpers live in scripts/ and are simply not copied
# development-only helpers, not part of the app

# build the release .so and bundle it at the path layer_shell.py expects
echo "Building layer-shell crate (release)..."
( cd "$SRC/wayland/fuwari-layer-shell" && cargo build --release )
install -d "$APPDIR/opt/fuwari/wayland/fuwari-layer-shell/target/release"
cp "$SRC/wayland/fuwari-layer-shell/target/release/libfuwari_layer_shell.so" \
   "$APPDIR/opt/fuwari/wayland/fuwari-layer-shell/target/release/"
[ -f "$APPDIR/opt/fuwari/wayland/fuwari-layer-shell/target/release/libfuwari_layer_shell.so" ] \
  || { echo "ERROR: libfuwari_layer_shell.so did not land in the AppDir"; exit 1; }


# ── 5. wl-paste (clipboard texthook; SteamOS may not ship wl-clipboard) ──
cp "$(command -v wl-paste)" "$APPDIR/usr/bin/" 2>/dev/null || echo "WARN: wl-paste not bundled"

# ── 6. KDE LayerShell (QML module + Wayland shell integration plugin) ──
if [ "$BUNDLE_LAYERSHELL" = true ]; then
  # Fail loudly. Skipping this silently produces an AppImage where every
  # window falls back to an ordinary toplevel -- indistinguishable from the
  # legacy_windows setting being on, so the resulting bug reports blame the
  # setting rather than the build.
  [ -d /usr/lib/qt6/qml/org/kde/layershell ] \
    || { echo "ERROR: /usr/lib/qt6/qml/org/kde/layershell missing (pacman: layer-shell-qt)"; exit 1; }
  echo "Bundling KDE LayerShell..."
  # LayerShell is copied from THIS machine, so it is built against the host Qt.
  # Qt refuses plugins built against a newer Qt than the one loading them, so
  # a host Qt newer than the bundled PySide6 gives an AppImage where layer-shell
  # silently falls back to ordinary windows.
  BUNDLED_QT="$("$PYBIN" -c 'from PySide6.QtCore import qVersion; print(qVersion())')"
  HOST_QT="$(readlink -f /usr/lib/libQt6Core.so.6 | sed 's/.*\.so\.//')"
  if [ "$(printf '%s\n%s\n' "$HOST_QT" "$BUNDLED_QT" | sort -V | tail -1)" != "$BUNDLED_QT" ]; then
    echo "ERROR: host Qt $HOST_QT is newer than the bundled PySide6 Qt $BUNDLED_QT."
    echo "       Build on a machine whose qt6-base is not newer than PySide6, or wait for a matching PySide6 release."
    exit 1
  fi
  KDE_QML="$("$PYBIN" -c 'import PySide6,os;print(os.path.join(os.path.dirname(PySide6.__file__),"Qt","qml","org","kde"))')"
  QT_LIB="$("$PYBIN" -c 'import PySide6,os;print(os.path.join(os.path.dirname(PySide6.__file__),"Qt","lib"))')"
  QT_PLUGINS="$("$PYBIN" -c 'import PySide6,os;print(os.path.join(os.path.dirname(PySide6.__file__),"Qt","plugins"))')"

  # the QML module itself
  mkdir -p "$KDE_QML" "$APPDIR/usr/lib"
  cp -r /usr/lib/qt6/qml/org/kde/layershell "$KDE_QML/"
  PLUGIN_SO="$(find "$KDE_QML/layershell" -name '*.so' | head -1)"
  [ -n "$PLUGIN_SO" ] || { echo "ERROR: layershell .so not found after copy"; exit 1; }

  # the shell-integration plugin LayerShellQt selects at runtime; without it
  # the import resolves but the surface is never created
  SHELL_SO=/usr/lib/qt6/plugins/wayland-shell-integration/liblayer-shell.so
  [ -f "$SHELL_SO" ] || { echo "ERROR: $SHELL_SO missing"; exit 1; }
  mkdir -p "$QT_PLUGINS/wayland-shell-integration"
  cp "$SHELL_SO" "$QT_PLUGINS/wayland-shell-integration/"

  # bundle both plugins' non-system, non-Qt-already-present deps
  for so in "$PLUGIN_SO" "$QT_PLUGINS/wayland-shell-integration/liblayer-shell.so"; do
    ldd "$so" | awk '/=> \//{print $3}' | while read -r lib; do
      name="$(basename "$lib")"
      [ -f "$QT_LIB/$name" ] && continue                       # already in PySide6's Qt
      case "$name" in libc.so*|libm.so*|libstdc++.so*|libgcc_s.so*|libdl.so*|libpthread.so*|librt.so*|libresolv.so*|libnss_*) continue;; esac
      cp "$lib" "$APPDIR/usr/lib/"
    done
  done
fi

# ── 6b. drop libraries that must come from the host ──────────────────
# Some bundled plugins (e.g. libqgtk3.so) load host libraries at runtime, and
# AppRun puts the bundle's usr/lib first on LD_LIBRARY_PATH. That breaks whenever
# the bundle ships an OLDER copy of a library the host side needs: the
# manylinux2014 base carries CentOS 7-era liblzma, which fails host libraries
# with "version `XZ_5.4' not found".
#
# The OpenGL libraries are glvnd: the layer that hands GL calls to the user's
# GPU driver. They must match that driver, so they always come from the host.
# Step 6's ldd loop drags them in through the host Qt; a bundled copy crashed
# Qt Quick at startup (null glGetString in QEGLPlatformContext::updateFormatFromGL)
# after an NVIDIA driver update.
#
# These are on the standard AppImage excludelist for exactly this reason: they
# exist on every target system and must never be shadowed by the bundle.
echo "Removing host-provided libraries from the bundle..."
for pat in 'liblzma.so*' 'libbz2.so*' 'libselinux.so*' \
           'libGL.so*' 'libEGL.so*' 'libGLX.so*' 'libGLdispatch.so*' 'libOpenGL.so*' 'libGLESv2.so*'; do
  find "$APPDIR" -name "$pat" -print -delete 2>/dev/null || true
done

# ── 7. AppRun ────────────────────────────────────────────────────────
rm -f "$APPDIR/AppRun"
cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/bash
HERE="$(dirname "$(readlink -f "$0")")"
PYBIN="$(ls -d "$HERE"/opt/python*/bin/python3.* 2>/dev/null | grep -E 'python3\.[0-9]+$' | head -1)"
[ -n "$PYBIN" ] || { echo "ERROR: bundled Python not found"; exit 1; }
# Same at runtime: never load packages from the user's ~/.local, which may be
# different versions built for a different setup.
export PYTHONNOUSERSITE=1
QTLIB="$("$PYBIN" -c 'import PySide6,os;print(os.path.join(os.path.dirname(PySide6.__file__),"Qt","lib"))')"
export LD_LIBRARY_PATH="$HERE/usr/lib:$QTLIB:${LD_LIBRARY_PATH:-}"
export PATH="$HERE/usr/bin:$PATH"
export QT_QPA_PLATFORM_PLUGIN_PATH="$("$PYBIN" -c 'import PySide6,os;print(os.path.join(os.path.dirname(PySide6.__file__),"Qt","plugins","platforms"))')"
if [ -n "${WAYLAND_DISPLAY:-}" ]; then
  export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-wayland}"
else
  export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"
fi
# theme: follow the user's desktop, using only theme code that ships inside
# the bundle. Host Qt plugins are never loaded: a plugin built for a different
# Qt version than the bundled one is either refused (wrong palette) or loaded
# and crashes the app.
#   kde              -> Qt's built-in KDE theme; reads the Plasma colour scheme
#                       straight from ~/.config/kdeglobals (needs KDE_SESSION_VERSION)
#   gtk3             -> bundled libqgtk3.so
#   xdgdesktopportal -> bundled portal theme (light/dark + accent colour)
#   qt6ct            -> the plugin is host-only, so FUWARI_QT6CT_PALETTE=1 tells
#                       qt6ct_palette.py to read the qt6ct colour scheme itself
QT6CT_CONF="${XDG_CONFIG_HOME:-$HOME/.config}/qt6ct/qt6ct.conf"
case "${QT_QPA_PLATFORMTHEME:-}" in
  ""|kde|gnome|gtk3|xdgdesktopportal|generic) ;;
  qt6ct)
    export FUWARI_QT6CT_PALETTE=1
    unset QT_QPA_PLATFORMTHEME
    ;;
  *)
    echo "fuwari: QT_QPA_PLATFORMTHEME=$QT_QPA_PLATFORMTHEME needs a host Qt plugin the AppImage can't load safely; picking a bundled theme instead." >&2
    unset QT_QPA_PLATFORMTHEME
    ;;
esac
if [ -z "${QT_QPA_PLATFORMTHEME:-}" ]; then
  if [ -n "${KDE_SESSION_VERSION:-}" ]; then
    export QT_QPA_PLATFORMTHEME=kde
  else
    # Outside Plasma, a qt6ct config means the user themes Qt with qt6ct even
    # when QT_QPA_PLATFORMTHEME isn't exported (the old AppRun picked qt6ct
    # this way too).
    [ -f "$QT6CT_CONF" ] && export FUWARI_QT6CT_PALETTE=1
    case ":${XDG_CURRENT_DESKTOP:-}:" in
      *:GNOME:*|*:Unity:*|*:XFCE:*|*:Cinnamon:*|*:X-Cinnamon:*|*:MATE:*|*:Budgie:*|*:Pantheon:*)
        export QT_QPA_PLATFORMTHEME=gtk3 ;;
      *)
        export QT_QPA_PLATFORMTHEME=xdgdesktopportal ;;
    esac
  fi
fi
# Qt Quick Controls styles such as Breeze live in the host's QML path, which the
# bundled Qt does not search -- so a style the source run picks up is missing
# here and Controls fall back to their plain default. Opt-in, because loading
# host QML into a bundled Qt can mismatch across Qt versions.
if [ -n "${FUWARI_HOST_QML:-}" ] && [ -d /usr/lib/qt6/qml ]; then
  export QML2_IMPORT_PATH="/usr/lib/qt6/qml:${QML2_IMPORT_PATH:-}"
  export QML_IMPORT_PATH="/usr/lib/qt6/qml:${QML_IMPORT_PATH:-}"
fi
if [ -n "${FUWARI_DEBUG_THEME:-}" ]; then
  echo "fuwari: platformtheme=${QT_QPA_PLATFORMTHEME:-<none>}" >&2
  echo "fuwari: qt6ct palette=${FUWARI_QT6CT_PALETTE:-off}" >&2
  echo "fuwari: controls style=${QT_QUICK_CONTROLS_STYLE:-<default>}" >&2
  echo "fuwari: qml path=${QML2_IMPORT_PATH:-<bundled only>}" >&2
fi
export QT_QML_APPLICATION_ICON="$HERE/fuwari.png"
cd "$HERE/opt/fuwari" || { echo "source missing"; exit 1; }
exec "$PYBIN" main.py "$@"
EOF
chmod +x "$APPDIR/AppRun"

# ── 8. desktop + icon ────────────────────────────────────────────────
cp "$SRC/fuwari.desktop" "$APPDIR/"
cp "$SRC/assets/fuwari.png" "$APPDIR/"

# strip the Python base's own desktop entry + icon so they don't win
rm -f "$APPDIR"/python*.desktop "$APPDIR"/python*.png
rm -f "$APPDIR"/usr/share/applications/python*.desktop 2>/dev/null || true

# make YOUR icon the bundle icon
rm -f "$APPDIR/.DirIcon"
cp "$APPDIR/fuwari.png" "$APPDIR/.DirIcon"

# ── 9. pack ──────────────────────────────────────────────────────────
appimagetool --no-appstream "$APPDIR" Fuwari-x86_64.AppImage
