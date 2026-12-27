import urllib.request
import urllib.parse
import subprocess
import time
import os
import base64
import threading
import json
import numpy as np
from PIL import Image
import sqlite3
from PySide6.QtCore import QObject, Signal, Slot, Property, QTimer
from dictionary.dictionary import lookup_best, get_dictionaries, toggle_dictionary, reorder_dictionary, delete_dictionary, tokenize, dictionary, frequency, kanji_dict, parse_structured_content, parse_sense, DB_PATH
from anki.anki import ankiconnect_request
from anki.recorder import AudioBuffer, RATE as AUDIO_RATE, clip_peaks, export_clip, new_media_path
from settings import settings, save_settings
from dictionary.migrate import import_dictionary
from collections import deque
import websockets
from dictionary.dictionary import cursor
import re
from PySide6.QtGui import QGuiApplication, QCursor, QFontDatabase

# Give up if the crate never answers (e.g. the overlay was killed).
DRAG_TIMEOUT_MS = 30000

# How many times to reopen the share dialog after a wrong choice before giving up.
PORTAL_ATTEMPTS = 3

# Older versions saved scan speed and stale-screen sensitivity as preset
# names rather than numbers. Kept so a choice saved back then still means the
# same thing now.
OCR_SCAN_INTERVALS = {'fast': 0.25, 'normal': 0.5, 'slow': 1.0}
OCR_STALE_EPSILONS = {'sensitive': 1.0, 'normal': 2.0, 'relaxed': 4.0}


def _ocr_number(key, default, lo, hi, legacy_key=None, legacy_map=None):
    """An OCR tab number from settings, kept to a sane range.

    Falls back to the old preset name when no number has been saved yet. The
    range guard means a hand-edited settings file cannot switch recognition
    off or set a scan interval of zero.
    """
    value = settings.get(key)
    if value is None and legacy_key:
        value = (legacy_map or {}).get(settings.get(legacy_key), default)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, value))

# Skip characters during OCR:
_SKIP_CHARS = '「」『』（）〈〉《》【】、。！？…・'

# Yomitan writes a spelling variant that has no definition of its own as a
# bare arrow pointing at the spelling that does. On its own it tells the
# reader nothing, so follow it rather than showing the pointer.
_REDIRECT_ARROW = '\u27f6'

POS_LABELS = {
    'v1': 'Ichidan verb',
    'v5': 'Godan verb',
    'v5r': 'Godan verb',
    'v5k': 'Godan verb',
    'v5s': 'Godan verb',
    'v5t': 'Godan verb',
    'v5n': 'Godan verb',
    'v5b': 'Godan verb',
    'v5m': 'Godan verb',
    'v5g': 'Godan verb',
    'v5u': 'Godan verb',
    'vt': 'Transitive',
    'vi': 'Intransitive',
    'vs': 'Suru verb',
    'vk': 'Kuru verb',
    'aux-v': 'Auxiliary verb',
    'n': 'Noun',
    'n-adv': 'Adverbial noun',
    'n-suf': 'Noun suffix',
    'n-pref': 'Noun prefix',
    'adj-i': 'I-adjective',
    'adj-na': 'Na-adjective',
    'adj-no': 'No-adjective',
    'adv': 'Adverb',
    'prt': 'Particle',
    'conj': 'Conjunction',
    'int': 'Interjection',
    'exp': 'Expression',
    'pn': 'Pronoun',
    'suf': 'Suffix',
    'pref': 'Prefix',
    'unc': 'Unclassified',
}

def katakana_to_hiragana(text):
    return ''.join(chr(ord(c) - 0x60) if 'ァ' <= c <= 'ン' else c for c in text)

_LATIN = re.compile(r'[A-Za-z]')

def _is_related_form(sense):
    """Bare cross-reference 'senses' that are just a kanji form, e.g. 屋's 6.) 屋."""
    joined = ''.join(sense['glosses'])
    return bool(joined) and not _LATIN.search(joined) and len(joined) <= 4

# How long a token must stay under the pointer before it counts as hovered.
# Long enough that crossing words on the way to the popup does not register,
# short enough that reading word by word still feels immediate.
HOVER_DWELL = 0.11
# After moving with the controller, how long to disregard the pointer. The
# popup moving can uncover or cover a word under a pointer that is just lying
# there, which looks the same as hovering it.
NAV_QUIET = 0.4

# Glyph masking. Absolute brightness thresholds do not survive a change of
# scene -- white text over a sunlit sky and white text over a dark room need
# different cutoffs -- so the range is taken from each patch instead. Within
# one character cell the glyph is reliably the brightest, least saturated
# thing present, whatever is behind it.
GLYPH_DARK_PCT = 55        # percentile of the patch treated as background
GLYPH_INK_PCT = 98         # percentile treated as solid ink
GLYPH_SAT_MAX = 0.45       # more colourful than this is scenery, not text


def _is_japanese(text):
    """Whether a block is worth treating as game text.

    A whole-screen capture picks up the panel clock, window titles, browser
    tabs and whatever else is on screen. Requiring at least one kana or kanji
    removes nearly all of it. It also drops all-Latin game text, which is rare
    enough in Japanese games to be worth the trade.
    """
    for ch in text:
        o = ord(ch)
        if (0x3040 <= o <= 0x30FF        # hiragana, katakana
                or 0x4E00 <= o <= 0x9FFF  # kanji
                or 0x3400 <= o <= 0x4DBF):
            return True
    return False


def _grow(acc, key, x0, y0, x1, y1):
    """Accumulate a bounding box per key."""
    b = acc.get(key)
    if b is None:
        acc[key] = [x0, y0, x1, y1]
    else:
        b[0] = min(b[0], x0)
        b[1] = min(b[1], y0)
        b[2] = max(b[2], x1)
        b[3] = max(b[3], y1)


def _rect(b):
    """[x0, y0, x1, y1] -> (x, y, w, h)"""
    return (b[0], b[1], b[2] - b[0], b[3] - b[1])


class Bridge(QObject):
    wordsChanged = Signal()
    clipboardUpdated = Signal()
    sentenceChanged = Signal()
    historyChanged = Signal()
    dictionaryImported = Signal(bool)
    ocrLoadingChanged = Signal()
    windowMoved = Signal(int, int)
    windowDragCancelled = Signal()
    screenSizeChanged = Signal()
    mainSizeChanged = Signal()
    defSizeChanged = Signal()
    uiScaleChanged = Signal()
    screenOriginChanged = Signal()
    popupFontChanged = Signal()
    clipboardFontChanged = Signal()
    # token index, then its bounding rect on screen in logical pixels, then
    # the lemma to look up
    ocrHovered = Signal(int, int, int, int, int, str)
    ocrHoverEnded = Signal()
    overlayActiveChanged = Signal()
    # Bounding box of all recognised text, in compositor logical pixels, so a
    # popup can be placed clear of every line rather than just the hovered word.
    ocrBoundsChanged = Signal(int, int, int, int)
    # The controller's touchpad was clicked. Emitted on the touchpad's thread.
    padClicked = Signal()
    screenFrozenChanged = Signal()
    # How asking for touchpad permission went: "done", "cancelled", "failed".
    touchpadAccessResult = Signal(str)
    # Controller buttons. The first three are emitted on the gamepad's thread.
    padAction = Signal(str)
    padScroll = Signal(float)
    padPresent = Signal(bool)
    padConnectedChanged = Signal()
    padNavigatingChanged = Signal()
    # For QML: make a card of the word shown, and buttons for an open card.
    cardRequested = Signal()
    cardAction = Signal(str)
    # A frozen screen has been read. Emitted on the thread that read it.
    frozenRead = Signal(int)
    # A message for the user about OCR, e.g. that the wrong screen was shared.
    ocrMessage = Signal(str)
    # UniDic download: installed state, progress in MB, and the outcome.
    unidicChanged = Signal()
    unidicProgress = Signal(float, float)
    unidicDownloadFinished = Signal(bool, str)

    def __init__(self):
        super().__init__()
        self._words = []
        self._sentence = ""
        self._history = deque(maxlen=100)
        self._ocr = None
        # FUWARI_OCR_DEBUG=1 outlines the character boxes on the overlay so
        # their placement can be checked against the glyphs underneath.
        self._ocr_debug = os.getenv('FUWARI_OCR_DEBUG') == '1'
        self._layershell = None
        self._ocr_loading = False
        # Regions and tokens as pushed to the overlay, so a hover index can be
        # resolved back to a word and its rectangle.
        self._ocr_regions = []
        self._ocr_words = []
        self._ocr_hover_last = None
        self._overlay_active = False
        # Set on the OCR worker thread, consumed by the hover timer on the Qt
        # thread: the overlay must not come up until the region is chosen, and
        # activating it touches windows, which only the Qt thread may do.
        self._pending_overlay = False
        self._ocr_bounds = (0, 0, 0, 0)
        # Hover intent: a token has to be held before it counts, so a cursor
        # travelling to the popup does not fire a lookup for every word it
        # crosses on the way.
        self._hover_candidate = None
        self._hover_since = 0.0
        # Retained so the hovered token's pixels can be sampled back out of the
        # frame they were recognised in.
        self._ocr_frame = None
        # token index -> (rect on screen, rect in the captured frame)
        self._ocr_tokens = {}
        self._ocr_token_block = {}
        # token index -> its character boxes in the captured frame, so a word
        # that wraps onto the next line is highlighted glyph by glyph rather
        # than as one rectangle spanning both lines
        self._ocr_token_chars = {}
        self._ocr_scale = (1.0, 1.0)
        self._ocr_origin = (0, 0)
        self._highlight_rgb = (255, 190, 60)
        # Frozen screen, see "frozen screen" below.
        self._touchpad = None
        self._window_open = False
        self._frozen = False
        self._frozen_frame = None
        self._frozen_at = 0.0
        # Counts freezes, so OCR that finishes after its frozen screen was
        # closed can tell that nobody is waiting for it any more.
        self._freeze_id = 0
        self.padClicked.connect(self.freeze_screen)
        # Moving between words with the controller.
        self._gamepad = None
        self._pad_connected = False
        self._nav = None            # WordMap of the frozen screen
        self._nav_index = None      # the word selected last
        self._pad_navigating = False
        self._nav_quiet_until = 0.0
        self._ocr_block_ids = {}
        self.padAction.connect(self._on_pad_action)
        self.padPresent.connect(self._on_pad_present)
        self.frozenRead.connect(self._on_frozen_read)
        self._ocr_hover_timer = QTimer(self)
        self._ocr_hover_timer.setInterval(16)
        self._ocr_hover_timer.timeout.connect(self._poll_ocr_hover)
        self._ocr_hover_timer.start()
        self._screen_w = 0
        self._screen_h = 0
        # Top-left of the output in global compositor space. Zero on a single
        # monitor; non-zero for any secondary monitor, which is why it cannot
        # be assumed away.
        self._screen_x = 0
        self._screen_y = 0
        self._screen_valid = False
        self._output_name = ""

        # Sentence audio: the rolling buffer, plus the clip frozen out of it
        # when a card is opened, so audio that keeps playing while the card is
        # being edited does not shift what was selected.
        self._audio = AudioBuffer()
        self._clip = None
        # Set while a card screenshot is being taken, so a word under the
        # pointer cannot bring the popup or highlight back into the shot.
        self._hover_suspended = False
        self._apply_sentence_audio_settings()

        self._drag_timer = QTimer(self)
        self._drag_timer.setInterval(16)          # ~60Hz, matches the ghost redraw
        self._drag_timer.timeout.connect(self._poll_drag)
        self._drag_elapsed = 0

        # _ls() is what spawns the Wayland thread, so the size is not available
        # on the first call. Poll until the compositor has told it about an output.
        self._screen_timer = QTimer(self)
        self._screen_timer.setInterval(100)
        self._screen_timer.timeout.connect(self._refresh_screen_size)
        self._screen_attempts = 0
        self._screen_timer.start()

        source = settings.get('text_source', 'clipboard')
        if source == 'clipboard':
            threading.Thread(target=self.clipboard_watcher, daemon=True).start()
        elif source == 'textractor':
            threading.Thread(target=self.websocket_watcher, daemon=True,
                args=(settings.get('textractor_ws_url', 'ws://localhost:6677'),)).start()
        elif source == 'lunatranslator':
            threading.Thread(target=self.websocket_watcher, daemon=True,
                args=(settings.get('lunatranslator_ws_url', 'ws://localhost:2333/api/ws/text/origin'),)).start()


    # --- window drag ---------------------------------------------------------
    #
    # Everything here is in compositor logical pixels. QML owns the conversion
    # from Qt units, because only QML knows Screen.width; keeping the factor in
    # one place is the difference between this working and drifting.

    def set_window(self, win):
        self._window = win

    @Slot(QObject)
    def nudge_object(self, win):
        """Same as nudge, for any window rather than the main one.

        Layer-shell margins are double-buffered, so moving a surface does
        nothing until that surface renders again.
        """
        if win is not None:
            win.update()

    @Slot()
    def nudge(self):
        """Layer-shell margins are double-buffered and only take effect on the
        next wl_surface.commit, which Qt only sends when it renders a frame."""
        if getattr(self, "_window", None) is not None:
            self._window.update()

    def _ls(self):
        """The lazily created LayerShell instance, shared with OCR region select."""
        if getattr(self, "_layershell", None) is None:
            from wayland.layer_shell import LayerShell
            self._layershell = LayerShell()
        return self._layershell

    def _refresh_screen_size(self):
        if not self.isWayland:
            self._screen_timer.stop()
            return
        self._screen_attempts += 1
        if self._query_screen_geometry():
            self._screen_timer.stop()
        elif self._screen_attempts > 50:      # ~5s
            print("fuwari: crate never reported a screen size; "
                  "positions will fall back to Qt's own screen metrics")
            self._screen_timer.stop()

    def _query_screen_geometry(self):
        """Read geometry from the crate. Returns True once it is real.

        Split out of the timer so a drag can re-query on demand: the timer
        gives up after ~5s and never restarts, so without this a slow
        compositor left the window pinned at 0x0 for the rest of the session.
        """
        try:
            x, y, w, h, valid = self._ls().screen_geometry()
        except Exception as e:
            print("screen_geometry failed:", e)
            return False
        if not valid or w <= 0 or h <= 0:
            return False
        if (x, y, w, h) != (self._screen_x, self._screen_y,
                            self._screen_w, self._screen_h):
            size_changed = (w, h) != (self._screen_w, self._screen_h)
            origin_changed = (x, y) != (self._screen_x, self._screen_y)
            self._screen_x, self._screen_y = x, y
            self._screen_w, self._screen_h = w, h
            print(f"crate screen geometry: {w} x {h} at {x},{y}")
            if size_changed:
                self.screenSizeChanged.emit()
            if origin_changed:
                self.screenOriginChanged.emit()
        self._screen_valid = True
        return True

    @Slot(str)
    def set_output_name(self, name):
        """Tell the crate which monitor the window is on.

        Qt reports the wl_output name via Screen.name. Without it the crate
        cannot distinguish monitors and reports whichever it saw last.
        """
        if not name or name == self._output_name:
            return
        # An explicit startup_output wins. Qt does not know where layer-shell
        # actually put the surface, so onScreenChanged fires with Qt's own idea
        # of the screen and would otherwise re-anchor the crate to the wrong
        # monitor moments after the correct one was set.
        configured = settings.get('startup_output', '')
        if configured and name != configured:
            print(f"ignoring output change to {name!r}; "
                  f"startup_output pins us to {configured!r}")
            return
        self._output_name = name
        if not self.isWayland:
            return
        try:
            self._ls().set_output_name(name)
        except Exception as e:
            print("set_output_name failed:", e)
            return
        # The name usually lands after the outputs are known, so re-poll for a
        # short while rather than waiting on an output event that never comes.
        self._screen_attempts = 0
        self._screen_timer.start()

    @Property(int, notify=screenSizeChanged)
    def screenWidth(self):
        return self._screen_w

    @Property(int, notify=screenSizeChanged)
    def screenHeight(self):
        return self._screen_h

    @Property(int, notify=screenOriginChanged)
    def screenX(self):
        return self._screen_x

    @Property(int, notify=screenOriginChanged)
    def screenY(self):
        return self._screen_y
    @Property(int, notify=mainSizeChanged)
    def mainWidth(self):
        return settings.get('main_width', 400)

    @Property(int, notify=mainSizeChanged)
    def mainHeight(self):
        return settings.get('main_height', 100)

    @Property(int, notify=defSizeChanged)
    def defWidth(self):
        return settings.get('def_width', 300)

    @Property(int, notify=defSizeChanged)
    def defHeight(self):
        return settings.get('def_height', 200)

    @Property(float, notify=uiScaleChanged)
    def uiScale(self):
        return settings.get('ui_scale', 1.0)
    @Property(str, notify=popupFontChanged)
    def popupFont(self):
        return settings.get('popup_font', 'Noto Sans CJK JP')

    @Property(int, notify=popupFontChanged)
    def popupFontSize(self):
        return settings.get('popup_font_size', 11)

    @Property(str, notify=clipboardFontChanged)
    def clipboardFont(self):
        return settings.get('clipboard_font', 'Noto Sans CJK JP')

    @Property(int, notify=clipboardFontChanged)
    def clipboardFontSize(self):
        return settings.get('clipboard_font_size', 12)

    @Slot(result="QVariantList")
    def available_fonts(self):
        return QFontDatabase.families(QFontDatabase.WritingSystem.Japanese)

    @Property(bool, constant=True)
    def isWayland(self):
        return QGuiApplication.platformName().startswith("wayland")

    @Slot(result="QVariantList")
    def cursor_pos(self):
        p = QCursor.pos()
        return [p.x(), p.y()]

    @Slot(int, int, int, int)
    def set_popup_mask(self, x, y, w, h):
        """Tell the OCR loop where the definition popup is, so it can ignore it.

        Coordinates are output-local compositor pixels, the same space the OCR
        region was selected in. Pass a zero width or height to clear it.
        """
        ocr = self._ocr
        if ocr is None:
            return
        ocr.set_mask((x, y, w, h) if w > 0 and h > 0 else None)

    @Slot(str, int, int, int)
    def set_drag_style(self, color, border, radius, fill_pct):
        """color is a QML colour string, "#rrggbb" or "#aarrggbb"."""
        text = color.lstrip("#")
        if len(text) == 8:      # drop the alpha channel
            text = text[2:]
        try:
            rgb = int(text, 16)
        except ValueError:
            rgb = 0xFFFFFF
        try:
            self._ls().set_drag_style(rgb, border, radius, fill_pct)
        except Exception as e:
            print("set_drag_style failed:", e)

    @Slot(int, int, int, int, int, int)
    def start_window_drag(self, x, y, w, h, grab_x, grab_y):
        """Called from the toolbar's onPressed. Hands the window geometry to the
        crate, which maps a stationary full-screen overlay and draws the ghost."""
        # Last chance to learn the real screen geometry. The startup poll gives
        # up after ~5s, so on a compositor that is slow to advertise outputs
        # this is the only thing standing between the user and a dead drag.
        if not self._screen_valid:
            self._query_screen_geometry()
        try:
            self._ls().start_drag(x, y, w, h, grab_x, grab_y)
        except Exception as e:
            print("start_window_drag failed:", e)
            self.windowDragCancelled.emit()
            return
        self._drag_elapsed = 0
        self._drag_timer.start()

    def _poll_drag(self):
        self._drag_elapsed += self._drag_timer.interval()
        if self._drag_elapsed > DRAG_TIMEOUT_MS:
            self._drag_timer.stop()
            self._ls().stop_drag()
            self.windowDragCancelled.emit()
            return

        result = self._ls().poll_drag()
        if result is None:
            return

        self._drag_timer.stop()

        if result == "cancel":
            self.windowDragCancelled.emit()
            return

        try:
            xs, ys = result.split(",")
            self.windowMoved.emit(int(xs), int(ys))
        except ValueError:
            self.windowDragCancelled.emit()

        

    # -------------------------------------------------------------------------

    def process_clipboard(self, sentence):
        sentence = sentence.strip()
        self.set_sentence(sentence)
        words = tokenize(sentence)
        self._history.append({'sentence': sentence, 'words': words})
        self.set_words(words)
        self.clipboardUpdated.emit()
        self.historyChanged.emit()

    def clipboard_watcher(self):
        is_wayland = bool(os.getenv('WAYLAND_DISPLAY'))
        clipboard_cmd = ['wl-paste'] if is_wayland else ['xclip', '-selection', 'clipboard', '-o']
        print(f"Using clipboard command: {clipboard_cmd}")
        result_check = ""
        while True:
            try:
                time.sleep(0.1)
                result = subprocess.run(clipboard_cmd, capture_output=True, text=True)
                # A failed read is not the clipboard changing. Its empty output
                # used to count as new text, and the next good read as new
                # again, so every hiccup re-sent the stale clipboard over
                # whatever OCR had just shown.
                if result.returncode != 0 or not result.stdout.strip():
                    continue
                if result_check != result.stdout:
                    self.process_clipboard(result.stdout)
                    result_check = result.stdout
            except Exception:
                pass

    def websocket_watcher(self, url):
        import asyncio
        async def listen():
            while True:
                try:
                    async with websockets.connect(url) as ws:
                        async for message in ws:
                            self.process_clipboard(message)
                except Exception:
                    await asyncio.sleep(3)
        asyncio.run(listen())

    def get_sentence(self):
        return self._sentence

    def set_sentence(self, sentence):
        self._sentence = sentence
        self.sentenceChanged.emit()

    sentence = Property(str, get_sentence, set_sentence, notify=sentenceChanged)

    def get_words(self):
        return self._words

    def set_words(self, words):
        self._words = words
        self.wordsChanged.emit()
        

    words = Property(list, get_words, set_words, notify=wordsChanged)

    #OCR loading display
    def _get_ocr_loading(self):
        return self._ocr_loading

    def _set_ocr_loading(self, value):
        self._ocr_loading = value
        self.ocrLoadingChanged.emit()

    ocrLoading = Property(bool, _get_ocr_loading, notify=ocrLoadingChanged)

    @Slot()
    def toggle_ocr(self):
        if self._ocr and self._ocr._running:
            self._ocr.stop()
            self._ocr = None
            self._ocr_regions = []
            self._pending_overlay = False
            if self._overlay_active:
                self.set_overlay_active(False)
            else:
                self._ls().set_regions([])
            return

        def start_ocr():
            layershell = self._ls()
            from ocr.portal import portal_needed
            portal = None
            # Share dialog first, then region select: the region is cut out of
            # the shared screen, so there is nothing to select from until the
            # user has picked one.
            if portal_needed():
                portal = self._start_portal(layershell)
                if portal is None:
                    self._pending_overlay = False
                    return
            region = layershell.select_region()
            if not region:
                # Selection cancelled, so nothing is waiting to be shown.
                self._pending_overlay = False
                if portal is not None:
                    portal.stop()
                return
            from ocr.ocr import OCRThread, is_pipeline_loaded, ensure_pipeline_loaded
            if not is_pipeline_loaded():
                self._set_ocr_loading(True)
                ensure_pipeline_loaded()
                self._set_ocr_loading(False)
            self._ocr = OCRThread(
                self._on_live_text, layershell,
                on_geometry=self._on_live_geometry,
                portal=portal,
                on_stale=self._on_ocr_stale,
                # Read here, at OCR start, from bridge's own settings: that is
                # the copy save_settings_slot updates, so a change applies from
                # the next start without restarting Fuwari.
                scan_interval=_ocr_number('ocr_scan_interval', 0.5, 0.1, 2.0,
                                          'ocr_scan_speed', OCR_SCAN_INTERVALS),
                stale_epsilon=_ocr_number('ocr_stale_epsilon', 2.0, 0.5, 10.0,
                                          'ocr_stale_sensitivity', OCR_STALE_EPSILONS),
                join_lines=settings.get('ocr_join_lines', True) is not False,
                min_char_conf=_ocr_number('ocr_char_confidence', 0.25, 0.0, 0.9),
            )
            self._ocr.set_region(region)
            self._ocr.start()

        threading.Thread(target=start_ocr, daemon=True).start()

    def _start_portal(self, layershell):
        """Get the user to share the screen Fuwari is on.

        Reopens the dialog if they share a region or another monitor, since
        the OCR region is cropped out of this stream and either would break it.
        Returns None if they cancel or it cannot be done.
        """
        from ocr.portal import PortalCapture, PortalCancelled, PortalWrongSource
        expected = None
        try:
            _, _, w, h, valid = layershell.screen_geometry()
            if valid:
                expected = (w, h)
        except Exception as e:
            print("screen_geometry failed before screen share:", e)

        for _ in range(PORTAL_ATTEMPTS):
            portal = PortalCapture()
            try:
                portal.start(expected_size=expected)
                return portal
            except PortalWrongSource as e:
                print(f"portal: wrong source ({e}); asking again")
                self.ocrMessage.emit(
                    "Please share the whole screen Fuwari is on, "
                    "not a region or another monitor.")
            except PortalCancelled:
                print("screen share cancelled; OCR not started")
                portal.stop()
                return None
            except Exception as e:
                print("portal capture failed:", e)
                self.ocrMessage.emit(f"Screen capture failed: {e}")
                portal.stop()
                return None
        self.ocrMessage.emit("Screen share was not set up, so OCR did not start.")
        return None

    @Slot(result=bool)
    def reset_portal_selection(self):
        """Forget the shared screen, so the next OCR start asks again.

        A session that is already running keeps going; this only affects
        the next start.
        """
        from ocr.portal import forget_selection
        return forget_selection()

    @Property(bool, constant=True)
    def usesPortal(self):
        """Whether OCR captures through the screen share portal here, so the
        settings window only shows the reset option where it means something."""
        from ocr.portal import portal_needed
        return portal_needed()

    def _on_ocr_geometry(self, blocks, origin, logical, image):
        """Put character boxes back on the screen as overlay input regions.

        Called on the OCR thread. Boxes arrive in capture-image physical
        pixels; the surface wants compositor logical pixels, so this is the one
        place the display scale is applied. Asking for a region of `logical`
        width and getting `image` back that many pixels wide or wider is what
        gives us the scale, without having to be told it.
        """
        ls = self._ls()
        if not blocks or image is None:
            ls.set_regions([])
            return

        req_w, req_h = logical
        phys_h, phys_w = image.shape[0], image.shape[1]
        if req_w <= 0 or req_h <= 0 or phys_w <= 0 or phys_h <= 0:
            return
        # Both axes are measured rather than assumed equal, so a compositor
        # that rounds them differently doesn't skew the boxes.
        sx = phys_w / req_w
        sy = phys_h / req_h
        ox, oy = origin

        # Each block is tokenized on its own. Token indices run globally so a
        # hover still resolves with one number, but a word can never straddle
        # two blocks -- which is what would otherwise let a menu's アイテム and
        # そうび merge into a word that was never on screen.
        regions = []
        phys = {}
        words = []
        blocks = [b for b in blocks if _is_japanese(b[0])]
        if not blocks:
            ls.set_regions([])
            return
        # Which block each token came from, so the popup can clear that block
        # rather than the whole screen -- which matters once the capture is a
        # whole screen rather than one textbox.
        block_of = {}
        char_boxes = {}
        for text, chars in blocks:
            if not text:
                continue
            base = len(words)
            block_tokens = tokenize(text)
            token_of = [-1] * len(chars)
            for j, w in enumerate(block_tokens):
                for i in range(max(0, w['start']), min(w['end'], len(chars))):
                    token_of[i] = base + j
            words.extend(block_tokens)
            block_id = len(block_of)
            for i, c in enumerate(chars):
                ti = token_of[i]
                # A character the tokenizer didn't cover has no word to look up.
                if ti < 0:
                    continue
                if c.char in _SKIP_CHARS:
                    continue
                bx, by, bw, bh = c.box
                regions.append((
                    round(ox + bx / sx),
                    round(oy + by / sy),
                    max(1, round(bw / sx)),
                    max(1, round(bh / sy)),
                    ti,
                ))
                _grow(phys, ti, bx, by, bx + bw, by + bh)
                char_boxes.setdefault(ti, []).append(c.box)
                block_of[ti] = block_id

        regions = self._close_gaps(regions)

        # One record per token, built once per scan: where the word sits on
        # screen, and where to sample it from in the captured frame. Hovering
        # is then a dictionary lookup instead of a scan over every character.
        logical = {}
        blocks_box = {}
        for x, y, w, h, ti in regions:
            _grow(logical, ti, x, y, x + w, y + h)
            if ti in block_of:
                _grow(blocks_box, block_of[ti], x, y, x + w, y + h)
        self._ocr_tokens = {
            ti: (_rect(box), _rect(phys[ti]))
            for ti, box in logical.items() if ti in phys
        }
        # token -> the bounds of the block it belongs to
        self._ocr_token_block = {
            ti: _rect(blocks_box[bid]) for ti, bid in block_of.items()
            if bid in blocks_box
        }
        self._ocr_token_chars = char_boxes
        self._ocr_block_ids = block_of

        self._ocr_regions = regions
        self._ocr_words = words
        self._ocr_frame = image
        self._ocr_scale = (sx, sy)
        self._ocr_origin = (ox, oy)
        # The token numbers are about to change, so a highlight or popup for
        # the old ones would outlive the word they were drawn for. The reset
        # below also throws away an exit that is still waiting out its dwell,
        # so the hover has to be ended here rather than left to that exit.
        if self._ocr_hover_last not in (None, -1):
            ls.clear_highlight()
            self._set_ocr_highlighting(False)
            self.ocrHoverEnded.emit()
        self._reset_hover()
        if logical:
            bx0 = min(b[0] for b in logical.values())
            by0 = min(b[1] for b in logical.values())
            bx1 = max(b[2] for b in logical.values())
            by1 = max(b[3] for b in logical.values())
            self._ocr_bounds = (bx0, by0, bx1 - bx0, by1 - by0)
            self.ocrBoundsChanged.emit(*self._ocr_bounds)
        if self._overlay_active:
            ls.set_regions(regions)

    @staticmethod
    def _close_gaps(regions):
        """Make neighbouring rectangles touch along a line of text.

        The boxes are fitted to each glyph's ink, not to a uniform cell, so
        rounding leaves one-pixel holes between them. The pointer crossing a
        hole leaves every region and re-enters, which reads as the word being
        left and re-entered. Closing gaps up to a quarter of a cell removes
        that without merging rectangles that are genuinely apart.
        """
        if len(regions) < 2:
            return regions
        widths = sorted(r[2] for r in regions)
        cell = widths[len(widths) // 2]
        heights = sorted(r[3] for r in regions)
        line_h = heights[len(heights) // 2]
        limit = max(1, cell // 4)

        ordered = sorted(regions, key=lambda r: (r[1], r[0]))
        out = []
        for i, r in enumerate(ordered):
            x, y, w, h, idx = r
            if i + 1 < len(ordered):
                nx, ny = ordered[i + 1][0], ordered[i + 1][1]
                same_line = abs(ny - y) * 2 < line_h
                gap = nx - (x + w)
                if same_line and 0 < gap <= limit:
                    w += gap
            out.append((x, y, w, h, idx))
        return out

    @Slot(str)
    def set_highlight_color(self, color):
        """color is a QML colour string, "#rrggbb" or "#aarrggbb"."""
        text = color.lstrip("#")
        if len(text) == 8:
            text = text[2:]
        try:
            v = int(text, 16)
        except ValueError:
            return
        self._highlight_rgb = ((v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF)

    def _glyph_patch(self, index):
        """Recoloured pixels for one token, ready to sit over the original.

        The pixels come from the frame the text was recognised in, at the boxes
        it was recognised at, so the result registers with the glyphs exactly:
        no font matching, and nothing to drift. The glyph's own brightness
        becomes the alpha, which keeps the antialiased edges and leaves the
        game's dark outline showing through underneath.

        Returns (x, y, w, h, premultiplied ARGB bytes) in logical pixels.
        """
        frame = self._ocr_frame
        if frame is None:
            return None
        entry = self._ocr_tokens.get(index)
        if entry is None:
            return None
        pxx, pyy, pww, phh = entry[1]
        px0, py0, px1, py1 = pxx, pyy, pxx + pww, pyy + phh
        fh, fw = frame.shape[0], frame.shape[1]
        px0, py0 = max(0, px0), max(0, py0)
        px1, py1 = min(fw, px1), min(fh, py1)
        if px1 <= px0 or py1 <= py0:
            return None

        sx, sy = self._ocr_scale
        ox, oy = self._ocr_origin
        lx = round(ox + px0 / sx)
        ly = round(oy + py0 / sy)
        lw = max(1, round((px1 - px0) / sx))
        lh = max(1, round((py1 - py0) / sy))

        crop = np.asarray(frame[py0:py1, px0:px1, :3], dtype=np.float32)
        # Downscale to the surface's resolution before masking, so the alpha is
        # area-averaged rather than point-sampled and the edges stay smooth.
        if (px1 - px0, py1 - py0) != (lw, lh):
            crop = np.asarray(
                Image.fromarray(crop.astype(np.uint8)).resize((lw, lh), Image.LANCZOS),
                dtype=np.float32,
            )

        mx = crop.max(axis=2)
        mn = crop.min(axis=2)
        value = mx / 255.0
        sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1.0), 0.0)

        # Only the token's own glyphs. A word that wraps has a bounding rect
        # spanning both lines, and everything bright inside it would otherwise
        # be tinted along with it. One pixel of padding keeps antialiased edges.
        fx = lw / (px1 - px0)
        fy = lh / (py1 - py0)
        mask = np.zeros((lh, lw), dtype=bool)
        for bx, by, bw, bh in self._ocr_token_chars.get(index, ()):
            mx0 = max(0, int((bx - px0) * fx) - 1)
            my0 = max(0, int((by - py0) * fy) - 1)
            mx1 = min(lw, int(np.ceil((bx + bw - px0) * fx)) + 1)
            my1 = min(lh, int(np.ceil((by + bh - py0) * fy)) + 1)
            mask[my0:my1, mx0:mx1] = True
        if not mask.any():
            print(f"glyph mask: token {index} "
                  f"boxes={len(self._ocr_token_chars.get(index, ()))} "
                  f"coverage={mask.mean():.0%}")
            mask[:] = True

        lo = np.percentile(value[mask], GLYPH_DARK_PCT)
        hi = np.percentile(value[mask], GLYPH_INK_PCT)
        alpha = (value - lo) / max(1e-6, hi - lo)
        # The dark outline the game draws round its text is low alpha here, so
        # it survives untinted and keeps the glyph legible whatever colour the
        # palette supplies and whatever is behind it.
        alpha *= 1.0 - np.clip(sat / GLYPH_SAT_MAX, 0.0, 1.0)
        alpha *= mask
        np.clip(alpha, 0.0, 1.0, out=alpha)

        r, g, b = self._highlight_rgb
        out = np.zeros((lh, lw, 4), dtype=np.uint8)
        # wl_shm ARGB8888 is premultiplied, so the colour is scaled by alpha
        # rather than carried alongside it.
        out[:, :, 0] = (b * alpha).astype(np.uint8)
        out[:, :, 1] = (g * alpha).astype(np.uint8)
        out[:, :, 2] = (r * alpha).astype(np.uint8)
        out[:, :, 3] = (alpha * 255.0).astype(np.uint8)
        return lx, ly, lw, lh, out.tobytes()

    def _reset_hover(self):
        # None rather than -1: -1 is a real event (the pointer left a word).
        # Resetting to it made the next genuine exit look like a repeat, so it
        # was dropped and the highlight and popup stayed up.
        self._ocr_hover_last = None
        self._hover_candidate = None
        self._hover_since = 0.0

    def _set_ocr_highlighting(self, on, rect=None):
        """Hold OCR while the highlight is on screen, so it never reads it."""
        ocr = self._ocr
        if ocr is not None:
            ocr.set_highlighting(on, rect)

    def _on_ocr_stale(self):
        """The screen changed under the highlight: drop the old screen's state.

        Called on the OCR thread, like _on_ocr_geometry.
        """
        if self._frozen:
            return
        ls = self._ls()
        ls.clear_highlight()
        self._set_ocr_highlighting(False)
        # These boxes and tokens describe a screen that is gone. Leaving them
        # would keep looking up old words under the pointer and raising the
        # highlight again, which is the loop this is here to break.
        self._ocr_regions = []
        self._ocr_tokens = {}
        if self._overlay_active:
            ls.set_regions([])
        self._reset_hover()
        self.ocrHoverEnded.emit()

    def _poll_ocr_hover(self):
        if self._pending_overlay:
            if self._ocr is not None and self._ocr._running:
                self._pending_overlay = False
                self.set_overlay_active(True)
            return
        if self._frozen and self._layershell.poll_unfrozen():
            print(f"freeze: closed by a click after "
                  f"{time.monotonic() - self._frozen_at:.1f}s")
            self._end_freeze()
        if self._hover_suspended:
            return
        if not self._overlay_active or self._layershell is None:
            return
        polled = self._layershell.poll_hover()
        if time.monotonic() < self._nav_quiet_until:
            polled = -2
        elif polled != -2:
            self._set_pad_navigating(False)
        if polled != -2 and polled != self._hover_candidate:
            self._hover_candidate = polled
            self._hover_since = time.monotonic()

        index = self._hover_candidate
        if index is None:
            return
        # take_hover collapses queued events to the latest, so an exit between
        # two enters on the same token can be dropped; without this the same
        # word would be reported twice running.
        if index == self._ocr_hover_last:
            return
        if time.monotonic() - self._hover_since < HOVER_DWELL:
            return
        self._ocr_hover_last = index
        if index < 0:
            print("ocr hover: out")
            self._layershell.clear_highlight()
            self._set_ocr_highlighting(False)
            self.ocrHoverEnded.emit()
            return
        self._show_word(index)

    def _show_word(self, index):
        """Highlight a word and look it up, hovered or picked with buttons."""
        if index >= len(self._ocr_words):
            return
        self._nav_index = index
        entry = self._ocr_tokens.get(index)
        if entry is None:
            return
        x0, y0, tw, th = entry[0]
        x1, y1 = x0 + tw, y0 + th
        # Re-aim the popup at the block this word belongs to. With a whole
        # screen captured, clearing every block at once would leave nowhere
        # to put it.
        blk = self._ocr_token_block.get(index)
        if blk:
            self.ocrBoundsChanged.emit(*blk)
        word = self._ocr_words[index]
        lemma = word.get('lemma') or word.get('surface', '')
        # Unconditional: hover only fires when the token changes, so this is
        # human-paced, and it is the only signal that the chain is alive.
        print(f"ocr hover: [{index}] {word.get('surface','')} -> {lemma} "
              f"rect=({x0},{y0} {x1 - x0}x{y1 - y0})")
        try:
            patch = self._glyph_patch(index)
        except Exception as e:
            print("glyph patch failed:", e)
            patch = None
        if patch:
            # Hold OCR first: the other way round, a scan could land in the
            # moment the highlight is up but OCR has not been told.
            self._set_ocr_highlighting(True, entry[1])
            self._layershell.set_highlight(*patch)
        else:
            self._layershell.clear_highlight()
            self._set_ocr_highlighting(False)
        self.ocrHovered.emit(index, x0, y0, x1 - x0, y1 - y0, lemma)

    def _get_overlay_active(self):
        return self._overlay_active

    overlayActive = Property(bool, _get_overlay_active,
                             notify=overlayActiveChanged)

    @Slot(bool)
    def set_overlay_active(self, on):
        """Put the character regions on screen, or take them off again.

        Kept apart from toggle_ocr because scanning and hovering are different
        things: OCR can run with the text going to the strip and no overlay at
        all, which is the old behaviour.
        """
        on = bool(on)
        if on == self._overlay_active:
            return
        ls = self._ls()
        self._overlay_active = on
        self._reset_hover()
        if on:
            # Surface first: set_regions is a no-op until one exists. Regions
            # may be empty if no scan has landed yet, which is harmless -- an
            # empty input region means the overlay is transparent to the mouse.
            ls.show()
            ls.set_debug_boxes(self._ocr_debug)
            ls.set_regions(self._ocr_regions)
            # A scan may have landed before the overlay came up.
            self.ocrBoundsChanged.emit(*self._ocr_bounds)
        else:
            self.unfreeze_screen()
            ls.clear_highlight()
            self._set_ocr_highlighting(False)
            ls.set_regions([])
            ls.hide()
            self.ocrHoverEnded.emit()
        self._update_touchpad()
        self.overlayActiveChanged.emit()

    # --- frozen screen -------------------------------------------------------
    #
    # For games that lock the mouse. Clicking the controller's touchpad puts a
    # still picture of the screen over the game, which takes the mouse away
    # from it, and OCR reads that picture once. Everything after that is the
    # ordinary overlay: same boxes, same hover, same popup.

    def _on_live_text(self, text):
        # A scan can be halfway through when the screen freezes. What it found
        # belongs to an earlier frame than the one being shown.
        if not self._frozen:
            self.process_clipboard(text)

    def _on_live_geometry(self, *args):
        if not self._frozen:
            self._on_ocr_geometry(*args)

    def _get_screen_frozen(self):
        return self._frozen

    screenFrozen = Property(bool, _get_screen_frozen,
                            notify=screenFrozenChanged)

    @Slot()
    def freeze_screen(self):
        ocr = self._ocr
        if (self._frozen or self._window_open or not self._overlay_active
                or ocr is None or not ocr._running):
            return
        ls = self._ls()
        _, _, sw, sh, valid = ls.screen_geometry()
        if not valid:
            return
        # The picture first: once Fuwari has the focus, the game may react to
        # losing it, by pausing for example.
        try:
            frame = self._grab_screen()
        except Exception as e:
            print(f"freeze: {e}")
            frame = None
        if frame is None:
            self.ocrMessage.emit("Could not capture the screen to freeze it.")
            return
        ocr.set_paused(True)
        self._frozen = True
        self._frozen_frame = frame
        self._frozen_at = time.monotonic()
        # Brightness tells an empty capture from a real one in a bug report.
        print(f"freeze: showing {frame.shape[1]}x{frame.shape[0]}, "
              f"brightness {frame[::16, ::16].mean():.0f}")
        self._freeze_id += 1
        this_freeze = self._freeze_id
        self._forget_ocr_text()
        if not ls.freeze(frame):
            self._end_freeze()
            return
        self.screenFrozenChanged.emit()
        # Not right away: until the picture is up, the game still has the
        # mouse and would turn its camera.
        QTimer.singleShot(100, self._update_touchpad)

        def read():
            try:
                t0 = time.perf_counter()
                found = ocr.read_frame(frame, (sw, sh))
                print(f"freeze: read in {(time.perf_counter() - t0) * 1000:.0f}ms")
            except Exception as e:
                print(f"freeze: OCR failed: {e}")
                return
            if found is None or self._freeze_id != this_freeze:
                return
            text, blocks, origin, size, image = found
            if not text:
                print("freeze: no text found")
                return
            self.process_clipboard(text)
            self._on_ocr_geometry(blocks, origin, size, image)
            self.frozenRead.emit(this_freeze)

        threading.Thread(target=read, daemon=True).start()

    @Slot()
    def unfreeze_screen(self):
        if self._frozen:
            print("freeze: closed by Fuwari")
            self._ls().unfreeze()
            self._end_freeze()

    def _end_freeze(self):
        """The frozen picture is gone; go back to reading the live screen."""
        self._frozen = False
        self._frozen_frame = None
        self._freeze_id += 1
        self._update_touchpad()
        self._set_ocr_highlighting(False)
        self._forget_ocr_text()
        self.ocrHoverEnded.emit()
        if self._ocr is not None:
            self._ocr.resume_fresh()
        self.screenFrozenChanged.emit()

    def _forget_ocr_text(self):
        # The crate drops its own copy of the boxes when freezing or
        # unfreezing, so there is nothing to tell it here.
        self._ocr_regions = []
        self._ocr_tokens = {}
        self._nav = None
        self._nav_index = None
        self._set_pad_navigating(False)
        self._reset_hover()

    # --- moving with the controller ------------------------------------------

    @Slot(int)
    def _on_frozen_read(self, freeze_id):
        if freeze_id != self._freeze_id:
            return
        from ocr.navigation import WordMap
        words = self._ocr_words
        shown = [i for i in sorted(self._ocr_tokens) if i in self._ocr_block_ids]
        # Particles are skipped, unless there is nothing else to stop at.
        worth = [i for i in shown if not words[i].get('grammar')] or shown
        self._nav = WordMap([(i, self._ocr_block_ids[i],
                              self._ocr_token_chars.get(i)) for i in worth])
        # Not without a controller, or if the touchpad got to a word first.
        if self._pad_connected and self._ocr_hover_last in (None, -1):
            self._select_word(self._nav.start())

    def _select_word(self, index):
        if index is None or index not in self._ocr_tokens:
            return
        self._nav_quiet_until = time.monotonic() + NAV_QUIET
        self._set_pad_navigating(True)
        # As if it were being hovered, so moving the pointer takes over.
        self._hover_candidate = index
        self._ocr_hover_last = index
        self._show_word(index)

    @Slot(str)
    def _on_pad_action(self, action):
        if not self._frozen:
            return
        elif self._window_open:
            self.cardAction.emit(action)
        elif action == 'back':
            self.unfreeze_screen()
        elif action == 'card':
            self.cardRequested.emit()
        elif action != 'confirm' and self._nav is not None:
            index = self._nav.move(self._nav_index, action)
            # At an edge it stays put, but a selection the pointer has
            # cleared in the meantime comes back.
            if index != self._nav_index or self._ocr_hover_last != index:
                self._select_word(index)

    @Slot(bool)
    def _on_pad_present(self, present):
        self._pad_connected = present
        self.padConnectedChanged.emit()

    def _set_pad_navigating(self, on):
        if on != self._pad_navigating:
            self._pad_navigating = on
            self.padNavigatingChanged.emit()

    padConnected = Property(bool, lambda self: self._pad_connected,
                            notify=padConnectedChanged)
    # Whether the word shown was picked with buttons rather than hovered, in
    # which case the pointer not being on it means nothing.
    padNavigating = Property(bool, lambda self: self._pad_navigating,
                             notify=padNavigatingChanged)

    @Slot(bool)
    def set_window_open(self, is_open):
        """A window of Fuwari's that needs the mouse has opened or closed.

        The touchpad has to work as a mouse for as long as it is there, and a
        click beside it must not close the frozen screen, or the game would
        take the mouse back with the window still open.
        """
        self._window_open = bool(is_open)
        if self._frozen:
            self._ls().hold_freeze(self._window_open)
            if not is_open and self._pad_navigating:
                # Back to the word the card was for.
                self._select_word(self._nav_index)
        self._update_touchpad()

    def _update_touchpad(self):
        """Bring the touchpad takeover in line with what is going on."""
        wanted = (self._overlay_active
                  and settings.get('touchpad_freeze', False) is True)
        if wanted and self._touchpad is None:
            from ocr.touchpad import TouchpadGrabber, status
            state = status()
            print(f"touchpad: {state}")
            if state == 'no_library':
                self.ocrMessage.emit("The evdev package is needed to use the touchpad.")
                return
            self._touchpad = TouchpadGrabber(self.padClicked.emit,
                                             self.ocrMessage.emit)
            self._touchpad.start()
            from ocr.gamepad import GamepadReader
            self._gamepad = GamepadReader(self.padAction.emit,
                                          self.padScroll.emit,
                                          self.padPresent.emit)
            self._gamepad.start()
        elif not wanted and self._touchpad is not None:
            self._touchpad.stop()
            self._touchpad = None
            self._gamepad.stop()
            self._gamepad = None
            self._on_pad_present(False)
        if self._touchpad is not None:
            in_use = self._frozen or self._window_open
            self._touchpad.set_passing(in_use)
            # Only then: a card left open on the desktop must not react to
            # buttons pressed in a game.
            self._gamepad.set_listening(self._frozen)

    @Slot(result=str)
    def touchpad_status(self):
        from ocr.touchpad import status
        return status()

    @Slot()
    def allow_touchpad(self):
        """Ask for the administrator password and install the udev rule."""
        from ocr.touchpad_access import install
        threading.Thread(target=lambda: self.touchpadAccessResult.emit(install()),
                         daemon=True).start()

    @Slot(result=str)
    def touchpad_commands(self):
        from ocr.touchpad_access import manual_commands
        return manual_commands()

    @Slot()
    def toggle_overlay(self):
        """Overlay on, starting a scan first if none is running."""
        if self._overlay_active:
            self.set_overlay_active(False)
            return
        if self._ocr is None or not self._ocr._running:
            # Region select blocks in its own thread. Defer rather than going
            # up straight away, or the dot floats over the screen while slurp
            # is still waiting for a rectangle to be dragged out.
            self._pending_overlay = True
            self.toggle_ocr()
            return
        self.set_overlay_active(True)

    @Slot(bool)
    def set_ocr_debug(self, on):
        """Outline the character boxes on the overlay, to check alignment."""
        self._ocr_debug = bool(on)
        self._ls().set_debug_boxes(self._ocr_debug)

    @Slot(result=str)
    def get_dictionaries(self):
        return json.dumps(get_dictionaries())

    @Slot(int, bool)
    def toggle_dictionary(self, dict_id, enabled):
        toggle_dictionary(dict_id, enabled)

    @Slot(int, int)
    def reorder_dictionary(self, dict_id, new_priority):
        reorder_dictionary(dict_id, new_priority)

    @Slot(int)
    def delete_dictionary(self, dict_id):
        delete_dictionary(dict_id)

    @Slot(str, result=bool)
    def install_dictionary(self, zip_path):
        try:
            def run():
                try:
                    import_dictionary(zip_path)
                    self.dictionaryImported.emit(True)
                except Exception as e:
                    print(f"Import error: {e}")
                    self.dictionaryImported.emit(False)
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            return True
        except Exception as e:
            return False

    @Slot(result=bool)
    def has_dictionaries(self):
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('SELECT COUNT(*) FROM dictionaries')
        count = c.fetchone()[0]
        conn.close()
        print(f"has_dictionaries: {count}")
        return count > 0

    @Property(bool, notify=unidicChanged)
    def unidicReady(self):
        from dictionary.unidic_setup import is_installed
        return is_installed()

    @Slot()
    def download_unidic(self):
        """Download UniDic in the background, reporting progress to QML."""
        thread = getattr(self, '_unidic_thread', None)
        if thread is not None and thread.is_alive():
            return
        from dictionary.unidic_setup import download
        last_mb = [-1]

        def progress(done, total):
            # One update per MB is plenty for a progress bar.
            mb = done >> 20
            if mb != last_mb[0]:
                last_mb[0] = mb
                self.unidicProgress.emit(done / 1048576, total / 1048576)

        def run():
            try:
                download(progress)
            except Exception as e:
                print("UniDic download failed:", e)
                self.unidicDownloadFinished.emit(False, str(e))
                return
            self.unidicChanged.emit()
            self.unidicDownloadFinished.emit(True, "")

        self._unidic_thread = threading.Thread(target=run, daemon=True)
        self._unidic_thread.start()

    @Slot(result=str)
    def get_history(self):
        return json.dumps(list(self._history))

    @Slot(str, str, result=str)
    def get_audio(self, term, reading):
        try:
            encoded_term = urllib.parse.quote(term)
            encoded_reading = urllib.parse.quote(reading)
            url = f'http://localhost:5050?term={encoded_term}&reading={encoded_reading}'
            request = urllib.request.Request(url)
            response = json.loads(urllib.request.urlopen(request).read())
            sources = response.get('audioSources', [])
            if sources:
                return sources[0]['url']
            return ""
        except Exception as e:
            print(f"Audio error: {e}")
            return ""

    @Slot(str)
    def play_audio(self, url):
        try:
            subprocess.Popen(['mpv', '--no-video', url])
        except Exception as e:
            print(f"Playback error: {e}")

    @Slot(str, str, result=str)
    def store_audio(self, term, reading):
        try:
            encoded_term = urllib.parse.quote(term)
            encoded_reading = urllib.parse.quote(reading)
            url = f'http://localhost:5050?term={encoded_term}&reading={encoded_reading}'
            response = json.loads(urllib.request.urlopen(url).read())
            sources = response.get('audioSources', [])
            if not sources:
                return ""
            audio_url = sources[0]['url']
            audio_data = urllib.request.urlopen(audio_url).read()
            filename = f'{term}_{reading}.opus'
            ankiconnect_request('storeMediaFile',
                filename=filename,
                data=base64.b64encode(audio_data).decode('utf-8'))
            return f'[sound:{filename}]'
        except Exception as e:
            print(f"Store audio error: {e}")
            return ""

    @Slot(result=str)
    def get_decks(self):
        try:
            decks = ankiconnect_request('deckNames')
            return json.dumps(decks)
        except Exception as e:
            print(f"AnkiConnect error: {e}")
            return "[]"

    @Slot(result=str)
    def get_note_types(self):
        try:
            note_types = ankiconnect_request('modelNames')
            return json.dumps(note_types)
        except Exception as e:
            print(f"AnkiConnect error: {e}")
            return "[]"

    @Slot(str, result=str)
    def get_fields(self, note_type):
        try:
            fields = ankiconnect_request('modelFieldNames', modelName=note_type)
            print(f"Fields for {note_type}: {fields}")
            return json.dumps(fields)
        except Exception as e:
            print(f"AnkiConnect error: {e}")
            return "[]"

    @Slot(str, str, str, result=str)
    def add_note(self, deck, note_type, fields_json):
        try:
            fields = json.loads(fields_json)
            result = ankiconnect_request('addNote', note={
                'deckName': deck,
                'modelName': note_type,
                'fields': fields,
                'options': {'allowDuplicate': False}
            })
            print(f"Adding note: deck={deck}, note_type={note_type}, fields={fields}")
            print(f"Result: {result}")
            return json.dumps(result)
        except Exception as e:
            print(f"AnkiConnect error: {e}")
            return ""

    @Slot(result=str)
    def get_settings(self):
        return json.dumps(settings)

    @Property(bool, constant=True)
    def legacyWindows(self):
        """Ordinary windows instead of layer-shell surfaces.

        Constant: a window is or is not a layer surface from the moment its
        surface is created, so this cannot change without a restart.
        """
        return bool(settings.get('legacy_windows', False))

    @Slot(result="QVariantList")
    def available_outputs(self):
        """wl_output names Qt knows about, for the settings dropdown."""
        return [s.name() for s in QGuiApplication.screens() if s.name()]

    @Property(QObject, constant=True)
    def startupScreen(self):
        """QScreen named by startup_output, for LayerShell.Window.screen.

        Bound declaratively in QML so it is in place before the layer surface
        is created: layer-shell-qt reads its own screen property first and only
        falls back to QWindow::screen(), and by the time main.py can call
        setScreen() the platform window may already exist. Constant because a
        layer surface cannot change output once created anyway.
        """
        return self.startup_screen()

    def startup_screen(self):
        """The QScreen named by the startup_output setting, or None.

        None means "no preference": layer-shell is then given a null output and
        the compositor picks, which is the protocol's own default and generally
        lands on the display last interacted with. Wayland offers a client no
        way to locate the pointer itself, so an explicit name is the only way
        to make this deterministic across compositors.
        """
        wanted = settings.get('startup_output', '')
        if not wanted:
            return None
        for screen in QGuiApplication.screens():
            if screen.name() == wanted:
                return screen
        print(f"startup_output is set to {wanted!r}, which is not connected; "
              f"letting the compositor choose")
        return None

    @Slot(str, result=str)
    def store_media_file(self, file_path):
        try:
            clean_path = file_path.replace("file://", "")
            with open(clean_path, 'rb') as f:
                data = base64.b64encode(f.read()).decode('utf-8')
            ext = os.path.splitext(clean_path)[1]
            filename = f"{int(time.time())}{ext}"
            ankiconnect_request('storeMediaFile', filename=filename, data=data)
            return filename
        except Exception as e:
            print(f"Store media error: {e}")
            return ""

    # --- Sentence audio and screenshots for cards ----------------------------

    def _apply_sentence_audio_settings(self):
        """Start, resize or stop the rolling audio buffer to match settings."""
        if settings.get('sentence_audio_buffer', False):
            self._audio.start(settings.get('sentence_audio_seconds', 20))
        else:
            self._audio.stop()
            self._clip = None

    @Slot(result=bool)
    def snapshot_sentence_audio(self):
        """Freeze the buffer for the card being opened. False when it is off."""
        self._clip = self._audio.snapshot() if self._audio.running else None
        return self._clip is not None

    @Slot(result=float)
    def sentence_audio_length(self):
        """Length of the frozen clip in seconds."""
        return 0.0 if self._clip is None else len(self._clip) / AUDIO_RATE

    @Slot(int, result="QVariantList")
    def sentence_audio_peaks(self, count):
        """Bar heights (0..1) for drawing the frozen clip's waveform."""
        return clip_peaks(self._clip, count)

    @Slot(float, float, result=str)
    def export_sentence_audio(self, start, end):
        """Write the part between start and end (0..1) to a file; its path."""
        return export_clip(self._clip, start, end)

    @Slot()
    def prepare_screenshot(self):
        """Take Fuwari's own drawing off the screen before a card screenshot.

        QML hides the popup itself; this drops the glyph highlight and holds
        hover so the word under the pointer cannot raise either again before
        the shot is taken.
        """
        self._hover_suspended = True
        if self._layershell is not None:
            self._layershell.clear_highlight()
        self._set_ocr_highlighting(False)
        self._reset_hover()

    @Slot(result=str)
    def take_screenshot(self):
        """Capture the monitor Fuwari is on; the saved JPEG's path, or ""."""
        try:
            frame = self._grab_screen()
        except Exception as e:
            print(f"screenshot failed: {e}")
            frame = None
        finally:
            self._hover_suspended = False
        if frame is None:
            return ""
        img = Image.fromarray(frame)
        # Anki shows these at card size; full 4K frames only bloat the
        # collection.
        img.thumbnail((1280, 1280))
        path = new_media_path('.jpg')
        img.convert('RGB').save(path, 'JPEG', quality=85)
        return path

    def _grab_screen(self):
        """The whole output as an RGB array, by whichever route OCR uses here."""
        if self._frozen_frame is not None:
            return self._frozen_frame
        if not self.isWayland:
            from PIL import ImageGrab
            return np.asarray(ImageGrab.grab().convert('RGB'))
        ls = self._ls()
        gx, gy, sw, sh, valid = ls.screen_geometry()
        if not valid:
            print("screenshot: output geometry not known yet")
            return None
        portal = getattr(self._ocr, '_portal', None)
        if portal is not None:
            # KDE/GNOME: reuse the screen share OCR already has open.
            return portal.grab_region(0, 0, sw, sh, (sw, sh))
        from ocr.portal import portal_needed
        if portal_needed():
            print("screenshot: this desktop only allows capture through the "
                  "screen share portal, which is open only while OCR runs")
            return None
        # grim wants global layout coordinates, hence the output origin.
        return ls.capture(gx, gy, sw, sh)

    @Slot(str)
    def save_settings_slot(self, settings_json):
        global settings
        settings = json.loads(settings_json)
        save_settings(settings)
        self._apply_sentence_audio_settings()
        self.mainSizeChanged.emit()
        self.defSizeChanged.emit()
        self.uiScaleChanged.emit()
        self.popupFontChanged.emit()
        self.clipboardFontChanged.emit()

    @Slot(str, result=str)
    def lookup(self, word):
        return self._lookup_entries(None, word)

    @Slot(int, result=str)
    def lookup_token(self, index):
        """Look up a token by position, so its part of speech and reading can
        pick between entries that share a spelling.

        Indexes the snapshot taken when the scan ran, not self._words: the
        clipboard watcher rewrites that continuously, so by the time a hover
        arrives the index would refer to a different sentence.
        """
        words = self._ocr_words or self._words
        if not (0 <= index < len(words)):
            return ""
        w = words[index]
        cands = w.get('candidates') or [w['lemma']]
        entries = lookup_best(cands, w.get('reading', ''), w.get('pos', ''))
        print(f"  lookup_token[{index}] {w['surface']} pos={w.get('pos','?')} "
              f"cands={cands} -> {entries[0]['term'] if entries else 'none'}")
        return self._lookup_entries(entries or None, w['lemma'])

    def _lookup_entries(self, entries, word, _following=False):
        print(word)
        try:
            word = word.split('-')[0]
            hiragana = katakana_to_hiragana(word)
            results = []
            # Entries from lookup_token arrive already ordered by the token's
            # reading; a plain lookup only has the database's order.
            plain_lookup = entries is None
            if entries is None:
                entries = dictionary(word) or dictionary(hiragana)
            if entries:
                # group rows by (title, term, reading), preserving first-seen order
                groups = {}
                order = []
                for entry in entries:
                    key = (entry['title'], entry['term'], entry['reading'])
                    if key not in groups:
                        groups[key] = []
                        order.append(key)
                    groups[key].append(entry)

                for key in order:
                    rows = groups[key]
                    title, kanji, reading = key
                    first = rows[0]
                    freq_rank = frequency(kanji, reading) or frequency(reading) or None
                    pos = [POS_LABELS.get(p, p) for p in first['def_tags'].split() if not p.isdigit()]

                    # flatten every sense from every row in this group, numbered continuously
                    senses = []
                    related = []
                    for row in rows:
                        for definition in row['definitions']:
                            sense = parse_sense(definition)
                            if not (sense['glosses'] or sense['notes'] or sense['refs']):
                                continue
                            if _is_related_form(sense):
                                related.extend(sense['glosses'])
                                continue
                            senses.append({
                                'num': len(senses) + 1,
                                'glosses': '; '.join(sense['glosses']),
                                'notes': sense['notes'],
                                'refs': sense['refs'],
                            })

                    results.append({
                        'source': title, 'Kanji': kanji, 'Reading': reading,
                        'Part of Speech': pos, 'Frequency': freq_rank,
                        'Senses': senses, 'Related': related,
                        # flat form kept for Anki mining
                        'Definitions': [f"{s['num']}.) {s['glosses']}" for s in senses],
                    })

            # Without a token reading to go on, put the readings people actually
            # use first: 脳 read のう (rank 2248) before the archaic なずき, which
            # no frequency list ranks at all. Stable, so dictionary priority
            # still decides among entries with the same reading.
            if plain_lookup:
                results.sort(key=lambda r: (r['Frequency'] is None, r['Frequency'] or 0))

            # JMdict gives a spelling variant no definition of its own, just a
            # pointer at the spelling that has one. Showing an arrow and a word
            # tells the reader nothing, so follow it once.
            if results and all(
                    len(r['Senses']) == 1
                    and r['Senses'][0]['glosses'].startswith(_REDIRECT_ARROW)
                    for r in results):
                parts = results[0]['Senses'][0]['glosses'].split('; ')
                target = parts[-1].strip() if len(parts) > 1 else ''
                if target and target != word and not _following:
                    return self._lookup_entries(None, target, _following=True)

            entry = kanji_dict(word)
            if len(word) == 1 and entry:
                on_readings = entry['onyomi'].split()
                kun_readings = entry['kunyomi'].split()
                meanings = entry['meanings']
                results.append({'source': 'KANJIDIC', 'Kanji': entry['character'], 'Reading': '、'.join(on_readings) + ' / ' + '、'.join(kun_readings),
                                'Part of Speech': ['Kanji'], 'Frequency': entry['stats'].get('freq'),
                                'Definitions': [f"{i+1}.) {m}" for i, m in enumerate(meanings)],
                                'Senses': [{'num': i + 1, 'glosses': m, 'notes': [], 'refs': []}
                                           for i, m in enumerate(meanings)],
                                'Related': []})

            if not results:
                for char in word:
                    entry = kanji_dict(char)
                    if entry:
                        on_readings = entry['onyomi'].split()
                        kun_readings = entry['kunyomi'].split()
                        meanings = entry['meanings']
                        results.append({'source': 'KANJIDIC', 'Kanji': entry['character'], 'Reading': '、'.join(on_readings) + ' / ' + '、'.join(kun_readings),
                                        'Part of Speech': ['Kanji'], 'Frequency': entry['stats'].get('freq'),
                                        'Definitions': [f"{i+1}.) {m}" for i, m in enumerate(meanings)],
                                        'Senses': [{'num': i + 1, 'glosses': m, 'notes': [], 'refs': []}
                                                   for i, m in enumerate(meanings)],
                                        'Related': []})

            if not results:
                return ""
            return json.dumps(results, ensure_ascii=False)
        except Exception as e:
            print(e)
            return ""
