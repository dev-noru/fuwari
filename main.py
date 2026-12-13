import os
import signal
import sys
import sqlite3
import tracemalloc

# FUWARI_MEMTRACE=1 reports, every 15s, which lines are holding the most
# memory and how that has changed since the previous report. Off by default:
# tracing every allocation slows the interpreter noticeably.
if os.getenv('FUWARI_MEMTRACE') == '1':
    tracemalloc.start(1)

DB_PATH = os.path.expanduser('~/.local/share/fuwari/fuwari.db')


def old_schema_exists():
    if not os.path.exists(DB_PATH):
        print("Running migration...")
        return False
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='jmdict'")
    result = cursor.fetchone()
    conn.close()
    return result is not None


if not os.path.exists(DB_PATH) or old_schema_exists():
    from dictionary.migrate import main as migrate
    migrate()

from bridge import Bridge
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

app = QGuiApplication(sys.argv)
app.setDesktopFileName("fuwari")
# AppImage only: apply the user's qt6ct colours, which the bundled Qt cannot
# load through the qt6ct plugin. Must run before the QML engine creates windows.
import qt6ct_palette
qt6ct_palette.apply(app)


# Qt swallows exceptions raised inside a slot, so a KeyboardInterrupt landing in
# a QTimer callback prints a traceback and the loop carries on. Restoring the C
# default handler makes Ctrl+C terminate the process, which matters when the
# main window is hidden behind the overlay and there is nothing to click.
signal.signal(signal.SIGINT, signal.SIG_DFL)

bridge = Bridge()

engine = QQmlApplicationEngine()
engine.rootContext().setContextProperty("bridge", bridge)

script_dir = os.path.dirname(os.path.abspath(__file__))
engine.load(os.path.join(script_dir, 'ui', 'main.qml'))

if not engine.rootObjects():
    sys.exit("Failed to load main.qml — see the QML errors above")

window = engine.rootObjects()[0]

# The monitor is chosen in main.qml, which binds LayerShell.Window.screen to
# the startup_output setting: layer-shell reads that when it creates the
# surface, and a layer surface cannot be moved between outputs afterwards.
# main.qml leaves the window hidden until here so that binding is in place
# first. Note QWindow::screen() is NOT the answer -- Qt is never told where
# layer-shell actually put the surface, so it often names a different monitor.
_startup_screen = bridge.startup_screen()
window.setProperty("visible", True)

if _startup_screen is not None:
    _effective = _startup_screen
    print(f"startup screen: {_startup_screen.name()} (from startup_output)")
else:
    _effective = window.screen()
    print(f"startup screen: {_effective.name() if _effective is not None else '<none>'}"
          "  (compositor's choice; set startup_output in settings to pin it)")

# Tell the crate which monitor to measure. This has to come from here rather
# than Component.onCompleted: QML's Screen attached property is not meaningful
# until the window has been shown, so reading it there names the wrong monitor
# and every coordinate is then measured against a screen the window is not on.
if _effective is not None:
    bridge.set_output_name(_effective.name())

# The window is needed to force a wl_surface commit after moving: layer-shell
# margins are double-buffered and do not apply until the next frame.
bridge.set_window(window)

if os.getenv('FUWARI_MEMTRACE') == '1':
    from PySide6.QtCore import QTimer as _QTimer
    _mem_state = {'prev': None, 'n': 0}

    def _report_memory():
        snap = tracemalloc.take_snapshot().filter_traces((
            tracemalloc.Filter(False, tracemalloc.__file__),
        ))
        cur, peak = tracemalloc.get_traced_memory()
        _mem_state['n'] += 1
        rss_anon = 0
        with open('/proc/self/status') as _f:
            for _line in _f:
                if _line.startswith('RssAnon:'):
                    rss_anon = int(_line.split()[1]) // 1024
        print(f"\n--- memtrace #{_mem_state['n']}  traced={cur/1e6:.0f}MB "
              f"peak={peak/1e6:.0f}MB  RssAnon={rss_anon}MB ---")
        if _mem_state['prev'] is not None:
            print("  biggest growth since last report:")
            for st in snap.compare_to(_mem_state['prev'], 'lineno')[:6]:
                if st.size_diff <= 0:
                    continue
                print(f"    +{st.size_diff/1e6:7.1f}MB  {st.traceback[0]}")
        print("  largest totals:")
        for st in snap.statistics('lineno')[:6]:
            print(f"    {st.size/1e6:8.1f}MB  {st.count:>7} blocks  {st.traceback[0]}")
        _mem_state['prev'] = snap

    _mem_timer = _QTimer()
    _mem_timer.setInterval(60000)
    _mem_timer.timeout.connect(_report_memory)
    _mem_timer.start()

sys.exit(app.exec())
