"""Apply the user's qt6ct colour scheme without loading the qt6ct plugin.

Handles both qt6ct's own *.conf schemes and the KDE *.colors schemes that the
qt6ct-kde fork can select.

The AppImage ships its own Qt and must never load the host's Qt plugins: a
plugin built for a different Qt version is refused or crashes the app. qt6ct's
colours, however, are just an ini file, so Fuwari reads that file itself and
sets the palette directly -- the same steps qt6ct's plugin takes
(Qt6CTPlatformTheme::readSettings and Qt6CT::loadColorScheme).

AppRun sets FUWARI_QT6CT_PALETTE=1 when the user's theme is qt6ct. A source run
does not set it, because there the real qt6ct plugin loads and does this job.
"""
import os
import re

from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor, QPalette

# Colour lists in a qt6ct scheme are in QPalette::ColorRole order, one entry
# per role up to (not including) NColorRoles.
_N_ROLES = QPalette.ColorRole.NColorRoles.value
_ACCENT = QPalette.ColorRole.Accent.value
_HIGHLIGHT = QPalette.ColorRole.Highlight.value


def _config_file():
    base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'qt6ct', 'qt6ct.conf')


def _resolve_path(path):
    """Expand ~ and $VARS/ the way qt6ct's resolvePath does."""
    path = path.replace('~', os.path.expanduser('~'))
    return re.sub(r'\$([A-Z_]+)/',
                  lambda m: os.environ.get(m.group(1), '') + '/', path)


def _as_list(value):
    """QSettings returns a list for comma-separated values, a str for one."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def _load_scheme(path):
    """Build a QPalette from a qt6ct colour scheme file, or None if unusable."""
    scheme = QSettings(path, QSettings.Format.IniFormat)
    groups = {
        QPalette.ColorGroup.Active: _as_list(scheme.value('ColorScheme/active_colors')),
        QPalette.ColorGroup.Inactive: _as_list(scheme.value('ColorScheme/inactive_colors')),
        QPalette.ColorGroup.Disabled: _as_list(scheme.value('ColorScheme/disabled_colors')),
    }
    palette = QPalette()
    for group, colors in groups.items():
        # Schemes written before Qt 6.6 have no Accent entry; qt6ct reuses
        # Highlight for it, so do the same.
        if len(colors) == _ACCENT:
            colors.append(colors[_HIGHLIGHT])
        if len(colors) < _N_ROLES:
            return None
        for i in range(_N_ROLES):
            palette.setColor(group, QPalette.ColorRole(i), QColor(colors[i]))
    return palette


def _read_kde_ini(path):
    """Parse a KDE-style ini file into {section: {key: value}}.

    Not QSettings: KDE files nest groups as "[Colors:Window][Inactive]", which
    QSettings folds into the parent group so the inactive values overwrite the
    normal ones. Nested sections are skipped here; only plain ones are kept.
    """
    sections, current = {}, None
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith(('#', ';')):
                    continue
                if line.startswith('['):
                    current = None
                    if line.endswith(']') and line.count('[') == 1:
                        current = sections.setdefault(line[1:-1], {})
                    continue
                if current is not None and '=' in line:
                    key, value = line.split('=', 1)
                    key = key.split('[', 1)[0].strip()   # drop "[$e]"-style flags
                    current[key] = value.strip()
    except OSError:
        return {}
    return sections


def _kde_rgb(value):
    """'r,g,b' (optionally ',a') -> QColor, or None if malformed."""
    if not value:
        return None
    try:
        parts = [int(p) for p in value.split(',')]
    except ValueError:
        return None
    if len(parts) < 3:
        return None
    return QColor(*parts[:4])


# The same set-to-role mapping KColorScheme::createApplicationPalette uses,
# which is what qt6ct-kde calls for a .colors scheme.
_KDE_ROLES = {
    QPalette.ColorRole.WindowText: ('Window', 'ForegroundNormal'),
    QPalette.ColorRole.Window: ('Window', 'BackgroundNormal'),
    QPalette.ColorRole.Base: ('View', 'BackgroundNormal'),
    QPalette.ColorRole.Text: ('View', 'ForegroundNormal'),
    QPalette.ColorRole.Button: ('Button', 'BackgroundNormal'),
    QPalette.ColorRole.ButtonText: ('Button', 'ForegroundNormal'),
    QPalette.ColorRole.Highlight: ('Selection', 'BackgroundNormal'),
    QPalette.ColorRole.HighlightedText: ('Selection', 'ForegroundNormal'),
    QPalette.ColorRole.ToolTipBase: ('Tooltip', 'BackgroundNormal'),
    QPalette.ColorRole.ToolTipText: ('Tooltip', 'ForegroundNormal'),
    QPalette.ColorRole.PlaceholderText: ('View', 'ForegroundInactive'),
    QPalette.ColorRole.Accent: ('Selection', 'BackgroundNormal'),
    QPalette.ColorRole.AlternateBase: ('View', 'BackgroundAlternate'),
    QPalette.ColorRole.Link: ('View', 'ForegroundLink'),
    QPalette.ColorRole.LinkVisited: ('View', 'ForegroundVisited'),
}
_KDE_TEXT_ROLES = (
    QPalette.ColorRole.WindowText, QPalette.ColorRole.Text,
    QPalette.ColorRole.ButtonText, QPalette.ColorRole.PlaceholderText,
)


def _blend(fg, bg, t):
    return QColor(round(fg.red() * t + bg.red() * (1 - t)),
                  round(fg.green() * t + bg.green() * (1 - t)),
                  round(fg.blue() * t + bg.blue() * (1 - t)))


def _load_kde_scheme(path):
    """Build a QPalette from a KDE .colors scheme, or None if unusable.

    KColorScheme also derives the Inactive/Disabled states and the bevel
    shades (Light, Mid, Dark, ...) through its colour-effects code. That is
    approximated here: Inactive reuses the normal colours, Qt derives the
    shades from the button and window colours, and disabled text is the
    normal text faded halfway into its background.
    """
    ini = _read_kde_ini(path)
    colors = {}
    for role, (cset, key) in _KDE_ROLES.items():
        color = _kde_rgb(ini.get(f'Colors:{cset}', {}).get(key))
        if color is not None:
            colors[role] = color
    needed = (QPalette.ColorRole.Window, QPalette.ColorRole.WindowText,
              QPalette.ColorRole.Base, QPalette.ColorRole.Text,
              QPalette.ColorRole.Highlight)
    if any(r not in colors for r in needed):
        return None
    window = colors[QPalette.ColorRole.Window]
    button = colors.get(QPalette.ColorRole.Button, window)
    palette = QPalette(button, window)
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive,
                  QPalette.ColorGroup.Disabled):
        for role, color in colors.items():
            palette.setColor(group, role, color)
    base = colors[QPalette.ColorRole.Base]
    for role in _KDE_TEXT_ROLES:
        if role in colors:
            bg = base if role in (QPalette.ColorRole.Text,
                                  QPalette.ColorRole.PlaceholderText) else window
            palette.setColor(QPalette.ColorGroup.Disabled, role,
                             _blend(colors[role], bg, 0.5))
    return palette


def apply(app):
    """Set the qt6ct palette on `app` if AppRun asked for it. Returns True if applied."""
    if os.environ.get('FUWARI_QT6CT_PALETTE') != '1':
        return False
    conf = _config_file()
    if not os.path.isfile(conf):
        return False
    settings = QSettings(conf, QSettings.Format.IniFormat)
    # qt6ct only uses the scheme when "custom palette" is ticked; otherwise it
    # leaves the style's default palette alone, so we do too.
    if str(settings.value('Appearance/custom_palette', 'false')).lower() != 'true':
        return False
    scheme_path = settings.value('Appearance/color_scheme_path', '')
    if not scheme_path:
        return False
    scheme_path = _resolve_path(str(scheme_path))
    # qt6ct-kde also accepts KDE colour schemes (*.colors), which use a
    # different format from qt6ct's own *.conf schemes.
    if scheme_path.endswith('.colors'):
        palette = _load_kde_scheme(scheme_path)
    else:
        palette = _load_scheme(scheme_path)
    if palette is None:
        print(f"fuwari: qt6ct colour scheme {scheme_path!r} is missing or incomplete; "
              "keeping the default palette")
        return False
    app.setPalette(palette)
    if os.environ.get('FUWARI_DEBUG_THEME'):
        print(f"fuwari: applied qt6ct palette from {scheme_path}")
    return True
