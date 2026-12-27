import ctypes
import os
import threading
import time
import numpy as np

_here = os.path.dirname(os.path.abspath(__file__))
lib = ctypes.CDLL(os.path.join(
    _here, "fuwari-layer-shell", "target", "release", "libfuwari_layer_shell.so"
))

# handle is stored as c_uint64 rather than c_void_p due to a Python 3.14
# regression in c_void_p pointer round-tripping across FFI boundaries
lib.fuwari_start.restype = ctypes.c_uint64
lib.fuwari_start.argtypes = []
lib.fuwari_shutdown.restype = None
lib.fuwari_shutdown.argtypes = [ctypes.c_uint64]
lib.fuwari_free.restype = None
lib.fuwari_free.argtypes = [ctypes.c_uint64]

lib.fuwari_show.restype = None
lib.fuwari_show.argtypes = [ctypes.c_uint64]
lib.fuwari_hide.restype = None
lib.fuwari_hide.argtypes = [ctypes.c_uint64]

lib.fuwari_start_region_select.restype = None
lib.fuwari_start_region_select.argtypes = [ctypes.c_uint64]
lib.fuwari_stop_region_select.restype = None
lib.fuwari_stop_region_select.argtypes = [ctypes.c_uint64]
lib.fuwari_poll_region.restype = ctypes.c_char_p
lib.fuwari_poll_region.argtypes = [ctypes.c_uint64]

lib.fuwari_start_drag.restype = None
lib.fuwari_start_drag.argtypes = [
    ctypes.c_uint64,                                    # handle
    ctypes.c_int32, ctypes.c_int32,                     # x, y
    ctypes.c_int32, ctypes.c_int32,                     # width, height
    ctypes.c_int32, ctypes.c_int32,                     # grab_x, grab_y
]
lib.fuwari_set_drag_style.restype = None
lib.fuwari_set_drag_style.argtypes = [
    ctypes.c_uint64,                                    # handle
    ctypes.c_uint32,                                    # rgb, packed 0xRRGGBB
    ctypes.c_int32,                                     # border
    ctypes.c_int32,                                     # radius
    ctypes.c_int32,                                     # fill_pct
]
lib.fuwari_stop_drag.restype = None
lib.fuwari_stop_drag.argtypes = [ctypes.c_uint64]
lib.fuwari_poll_drag.restype = ctypes.c_char_p
lib.fuwari_poll_drag.argtypes = [ctypes.c_uint64]

def _bind(name, restype, argtypes):
    """Bind an optional symbol, tolerating a library older than this file.

    ctypes resolves symbols on attribute access, so a missing one raises at
    module scope and takes every feature down with it, including ones that
    have nothing to do with it. Returning None instead confines the damage to
    the feature that needs the symbol.
    """
    try:
        fn = getattr(lib, name)
    except AttributeError:
        print(f"fuwari: {name} is missing from libfuwari_layer_shell.so; "
              f"rebuild it with 'cd fuwari-layer-shell && cargo build --release'")
        return None
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


class Region(ctypes.Structure):
    """Mirrors types::Region. Lengths are compositor logical pixels."""
    _fields_ = [
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
        ("width", ctypes.c_int32),
        ("height", ctypes.c_int32),
        ("index", ctypes.c_size_t),
    ]


_set_regions = _bind("fuwari_set_regions", None, [
    ctypes.c_uint64,                    # handle
    ctypes.POINTER(Region),             # regions
    ctypes.c_size_t,                    # count
])
_poll_hover = _bind("fuwari_poll_hover", ctypes.c_int64, [ctypes.c_uint64])
_set_highlight = _bind("fuwari_set_highlight", None, [
    ctypes.c_uint64,                    # handle
    ctypes.c_int32, ctypes.c_int32,     # x, y
    ctypes.c_int32, ctypes.c_int32,     # width, height
    ctypes.c_char_p,                    # premultiplied ARGB8888
    ctypes.c_size_t,                    # byte count
])
_clear_highlight = _bind("fuwari_clear_highlight", None, [ctypes.c_uint64])
_warned_highlight = False
_set_debug_boxes = _bind("fuwari_set_debug_boxes", None, [
    ctypes.c_uint64,                    # handle
    ctypes.c_int32,                     # on
    ctypes.c_uint32,                    # rgb, packed 0xRRGGBB
])

_freeze = _bind("fuwari_freeze", None, [
    ctypes.c_uint64,                    # handle
    ctypes.c_uint32, ctypes.c_uint32,   # width, height, physical pixels
    ctypes.c_void_p,                    # RGB888
    ctypes.c_size_t,                    # byte count
])
_unfreeze = _bind("fuwari_unfreeze", None, [ctypes.c_uint64])
_hold_freeze = _bind("fuwari_hold_freeze", None, [ctypes.c_uint64, ctypes.c_int32])
_poll_unfrozen = _bind("fuwari_poll_unfrozen", ctypes.c_int32, [ctypes.c_uint64])

lib.fuwari_screen_size.restype = None
lib.fuwari_screen_size.argtypes = [
    ctypes.c_uint64,
    ctypes.POINTER(ctypes.c_uint32),
    ctypes.POINTER(ctypes.c_uint32),
]

# Origin-aware replacement for fuwari_screen_size. Optional so an older .so
# still loads; screen_geometry() falls back to the size-only call.
_screen_geometry = _bind("fuwari_screen_geometry", ctypes.c_int32, [
    ctypes.c_uint64,                    # handle
    ctypes.POINTER(ctypes.c_int32),     # out_x
    ctypes.POINTER(ctypes.c_int32),     # out_y
    ctypes.POINTER(ctypes.c_uint32),    # out_w
    ctypes.POINTER(ctypes.c_uint32),    # out_h
])
_set_output_name = _bind("fuwari_set_output_name", None, [
    ctypes.c_uint64,                    # handle
    ctypes.c_char_p,                    # output name, e.g. b"DP-1"
])

lib.fuwari_capture.restype = ctypes.POINTER(ctypes.c_ubyte)
lib.fuwari_capture.argtypes = [
    ctypes.c_uint64,                    # handle
    ctypes.c_int32, ctypes.c_int32,     # x, y
    ctypes.c_int32, ctypes.c_int32,     # width, height
    ctypes.POINTER(ctypes.c_uint32),    # out_w
    ctypes.POINTER(ctypes.c_uint32),    # out_h
]


class LayerShell:
    def __init__(self) -> None:
        self.handle = ctypes.c_uint64(lib.fuwari_start())
        # The crate keeps one captured frame, which the next capture frees.
        # OCR captures on its own thread and freezing on Qt's, so without this
        # one could free the frame the other is still copying.
        self._capture_lock = threading.Lock()

    def shutdown(self):
        lib.fuwari_shutdown(self.handle)
        lib.fuwari_free(self.handle)
        self.handle = None

    def show(self):
        lib.fuwari_show(self.handle)

    def hide(self):
        lib.fuwari_hide(self.handle)

    def screen_size(self):
        """(width, height) in compositor logical pixels, or (0, 0) if the
        Wayland thread has not seen an output yet."""
        w = ctypes.c_uint32(0)
        h = ctypes.c_uint32(0)
        lib.fuwari_screen_size(self.handle, ctypes.byref(w), ctypes.byref(h))
        return w.value, h.value

    def screen_geometry(self):
        """(x, y, width, height, valid) for the output Fuwari is on, in
        compositor logical pixels.

        `valid` is False when no output has been resolved yet -- distinct from
        a real zero. On a multi-monitor session (x, y) is the output's top-left
        in global space and is NOT (0, 0) for secondary monitors.
        """
        if _screen_geometry is None:
            w, h = self.screen_size()
            return 0, 0, w, h, bool(w and h)
        x = ctypes.c_int32(0)
        y = ctypes.c_int32(0)
        w = ctypes.c_uint32(0)
        h = ctypes.c_uint32(0)
        ok = _screen_geometry(self.handle, ctypes.byref(x), ctypes.byref(y),
                              ctypes.byref(w), ctypes.byref(h))
        return x.value, y.value, w.value, h.value, bool(ok)

    def set_output_name(self, name):
        """Tell the crate which monitor the window is on, by wl_output name."""
        if _set_output_name is None or not name:
            return
        _set_output_name(self.handle, name.encode("utf-8"))

    def capture(self, x, y, w, h):
        out_w = ctypes.c_uint32(0)
        out_h = ctypes.c_uint32(0)
        with self._capture_lock:
            ptr = lib.fuwari_capture(self.handle, x, y, w, h,
                                     ctypes.byref(out_w), ctypes.byref(out_h))
            if not ptr:
                return None
            cw, ch = out_w.value, out_h.value
            n = cw * ch * 4
            buf = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_ubyte * n)).contents
            rgba = np.frombuffer(buf, dtype=np.uint8).reshape((ch, cw, 4))
            return rgba[:, :, :3].copy()

    # --- OCR overlay ---

    def set_regions(self, regions):
        """regions: iterable of (x, y, width, height, index), logical pixels.

        The union of these rectangles becomes the surface's input region, so
        the overlay is transparent to the pointer everywhere else. index is
        carried back on hover and click, and several rectangles may share one
        index when a token spans several characters.
        """
        if _set_regions is None:
            return
        regions = list(regions)
        if not regions:
            _set_regions(self.handle, None, 0)
            return
        arr = (Region * len(regions))()
        for slot, (x, y, w, h, index) in zip(arr, regions):
            slot.x, slot.y = int(x), int(y)
            slot.width, slot.height = int(w), int(h)
            slot.index = int(index)
        _set_regions(self.handle, arr, len(regions))

    def poll_hover(self):
        """Region index under the pointer, -1 once it has left them all, or
        -2 if nothing changed since the last call."""
        if _poll_hover is None:
            return -2
        return int(_poll_hover(self.handle))

    def set_highlight(self, x, y, width, height, data):
        """Paint premultiplied ARGB8888 pixels over the hovered token.

        Copied on the Rust side before the call returns, so `data` does not
        need to outlive it.
        """
        if _set_highlight is None:
            global _warned_highlight
            if not _warned_highlight:
                _warned_highlight = True
                print("fuwari: set_highlight is a no-op, the Rust library "
                      "predates it -- rebuild fuwari-layer-shell")
            return
        _set_highlight(self.handle, int(x), int(y), int(width), int(height),
                       data, len(data))

    def clear_highlight(self):
        if _clear_highlight is None:
            return
        _clear_highlight(self.handle)

    def set_debug_boxes(self, on, rgb=0x00FF00):
        """Outline every region, to check placement against the glyphs."""
        if _set_debug_boxes is None:
            return
        _set_debug_boxes(self.handle, 1 if on else 0, int(rgb) & 0xFFFFFF)

    # --- frozen screen ---

    def freeze(self, image):
        """Cover the screen with `image` and take input away from the game.

        image: the whole output as an RGB array, physical pixels, which is
        what capture() returns for the output's full geometry. Regions set
        before this are dropped; set new ones for the frozen frame. Returns
        False if the library is too old to do it.
        """
        if _freeze is None:
            return False
        rgb = np.ascontiguousarray(image[:, :, :3], dtype=np.uint8)
        h, w = rgb.shape[:2]
        _freeze(self.handle, w, h, rgb.ctypes.data, rgb.nbytes)
        return True

    def unfreeze(self):
        if _unfreeze is not None:
            _unfreeze(self.handle)

    def hold_freeze(self, on):
        """Whether clicking the frozen screen leaves it up."""
        if _hold_freeze is not None:
            _hold_freeze(self.handle, 1 if on else 0)

    def poll_unfrozen(self):
        """True once after the user has clicked the frozen screen away."""
        return _poll_unfrozen is not None and bool(_poll_unfrozen(self.handle))

    def select_region(self, timeout=30.0):
        lib.fuwari_start_region_select(self.handle)
        deadline = time.time() + timeout
        while time.time() < deadline:
            ptr = lib.fuwari_poll_region(self.handle)
            if ptr:
                return ptr.decode("utf-8")
            time.sleep(0.05)
        lib.fuwari_stop_region_select(self.handle)
        return None

    # --- window drag ---
    #
    # Non-blocking, unlike select_region: the caller drives poll_drag from a
    # QTimer so the Qt event loop keeps running while the ghost is on screen.

    def set_drag_style(self, rgb, border, radius, fill_pct):
        lib.fuwari_set_drag_style(self.handle, int(rgb) & 0xFFFFFF,
                                  int(border), int(radius), int(fill_pct))

    def start_drag(self, x, y, w, h, grab_x, grab_y):
        lib.fuwari_start_drag(self.handle, int(x), int(y), int(w), int(h),
                              int(grab_x), int(grab_y))

    def poll_drag(self):
        """Returns "x,y" on drop, "cancel" if aborted, or None if still dragging."""
        ptr = lib.fuwari_poll_drag(self.handle)
        if not ptr:
            return None
        return ptr.decode("utf-8")

    def stop_drag(self):
        lib.fuwari_stop_drag(self.handle)
