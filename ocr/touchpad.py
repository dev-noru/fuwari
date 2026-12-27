"""Takes over a PlayStation controller's touchpad while the overlay is up.

Some games lock the mouse for their camera, and to Linux the controller's
touchpad is a mouse. So while Fuwari holds the pad the game sees nothing from
it, and clicking the pad asks Fuwari to freeze the screen instead.

It works the way keyd does for keyboards:

    real touchpad --(grabbed)--> this file --> virtual copy --> desktop

The desktop always sees the virtual copy. While playing, nothing is passed on
to it. While the screen is frozen everything is, so the cursor, clicks and
two-finger scrolling all work as they normally do.

If Fuwari exits or crashes the kernel drops the grab, and the real touchpad
goes straight back to the desktop.
"""
from __future__ import annotations

import glob
import os
import select
import socket
import threading
import time

SONY = '054c'
VIRTUAL_NAME = 'Fuwari Touchpad'     # the udev rule matches this too
UINPUT = '/dev/uinput'

# How far a finger must slide before the desktop hears about it, in pad units.
# The pad is about 1920 of them across 52mm, so this is roughly 2mm: more than
# the desktop allows in a tap.
SLIDE = 75

# How often to look for a controller that has just been connected.
RESCAN = 2.0


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


def find_touchpads():
    """/dev/input paths of connected PlayStation touchpads.

    Read from sysfs rather than evdev.list_devices(), which leaves out
    devices we have no permission for, so "not connected" and "not allowed"
    would look the same. Only Sony's are matched: a laptop's own touchpad must
    never be taken over.
    """
    found = []
    for event in sorted(glob.glob('/sys/class/input/event*')):
        name = _read(f'{event}/device/name')
        vendor = _read(f'{event}/device/id/vendor')
        if (vendor.lower() == SONY and name.endswith('Touchpad')
                and name != VIRTUAL_NAME):
            found.append('/dev/input/' + os.path.basename(event))
    return found


def status():
    """What stands in the way of using the touchpad, if anything.

    One of "ready", "no_library", "no_touchpad" or "no_permission".
    """
    try:
        import evdev  # noqa: F401
    except ImportError:
        return 'no_library'
    pads = find_touchpads()
    if not pads:
        return 'no_touchpad'
    if not os.access(UINPUT, os.W_OK):
        return 'no_permission'
    if not any(os.access(p, os.R_OK | os.W_OK) for p in pads):
        return 'no_permission'
    return 'ready'


class _Touch:
    """One finger on the pad."""

    def __init__(self, touch_id):
        self.id = touch_id
        self.x = None
        self.y = None
        self.start = None           # where it landed

    def travelled(self):
        return max(abs(self.x - self.start[0]), abs(self.y - self.start[1]))


class _Pad:
    """One grabbed touchpad and its virtual copy."""

    def __init__(self, path):
        import evdev
        self._e = evdev.ecodes
        self.dev = evdev.InputDevice(path)
        try:
            # Same axes, buttons and ids, so the desktop treats the copy as the
            # same kind of device.
            info = self.dev.info
            self.copy = evdev.UInput.from_device(
                self.dev, name=VIRTUAL_NAME, input_props=self.dev.input_props(),
                vendor=info.vendor, product=info.product,
                version=info.version, bustype=info.bustype)
        except Exception:
            self.dev.close()
            raise
        self.fd = self.dev.fd
        self.grabbed = False
        self.passing = False
        # Set when events were lost: ignore the pad until it is let go of.
        self.wait_for_lift = False
        self.lifted = False
        # The pad as it really is, kept up to date even when nothing is passed
        # on. Passing can start with a finger already resting on it.
        self.slot = self.dev.absinfo(self._e.ABS_MT_SLOT).value
        self.touches = {}           # slot -> _Touch
        self.button = False         # pressed in, and meant for the desktop
        # What the copy has been told: slot -> touch id.
        self.sent = {}

    def try_grab(self):
        """Grab, but only while nobody is touching the pad.

        The desktop never hears about anything after the grab. If a finger or
        the button were down at that moment, it would think they still are.
        """
        if self.grabbed or self.dev.active_keys():
            return
        self.dev.grab()
        if self.dev.active_keys():
            self.dev.ungrab()       # touched in that very moment: next time
            return
        self.grabbed = True
        for _ in self._pending():
            pass                    # queued before the grab, already delivered
        self.slot = self.dev.absinfo(self._e.ABS_MT_SLOT).value

    def _pending(self):
        try:
            yield from self.dev.read()
        except BlockingIOError:
            return

    def close(self):
        """Give the pad back, once it is let go of or after a second."""
        try:
            self.set_passing(False)
            deadline = time.monotonic() + 1.0
            while (self.grabbed and self.dev.active_keys()
                   and time.monotonic() < deadline):
                time.sleep(0.02)
            if self.grabbed:
                self.dev.ungrab()
        except OSError:
            pass                    # unplugged
        for thing in (self.copy, self.dev):
            try:
                thing.close()
            except OSError:
                pass

    # --- events --------------------------------------------------------------

    def read(self):
        """Handle what the pad has sent. True if it was clicked to freeze."""
        e = self._e
        clicked = False
        for ev in self._pending():
            if not self.grabbed:
                continue            # the desktop is still getting these itself
            if ev.type == e.EV_SYN:
                if ev.code == e.SYN_DROPPED:
                    self._lost_events()
                elif self.wait_for_lift:
                    self.wait_for_lift = not self.lifted
                elif self.passing:
                    self._send()
            elif self.wait_for_lift:
                if ev.type == e.EV_ABS and ev.code == e.ABS_MT_SLOT:
                    self.slot = ev.value
                elif (ev.type == e.EV_KEY and ev.code == e.BTN_TOUCH
                        and ev.value == 0):
                    self.lifted = True
            elif self._track(ev):
                clicked = True
        return clicked

    def _track(self, ev):
        """Keep our picture of the pad current. True on a click to freeze."""
        e = self._e
        if ev.type == e.EV_KEY and ev.code == e.BTN_LEFT:
            if not ev.value:
                self.button = False
            elif self.passing:
                self.button = True
            else:
                # This press belongs to Fuwari, so the desktop never hears of
                # it, even if passing has started by the time it is released.
                return True
        elif ev.type == e.EV_ABS:
            if ev.code == e.ABS_MT_SLOT:
                self.slot = ev.value
            elif ev.code == e.ABS_MT_TRACKING_ID:
                self.touches.pop(self.slot, None)
                if ev.value >= 0:
                    self.touches[self.slot] = _Touch(ev.value)
            elif self.slot in self.touches:
                touch = self.touches[self.slot]
                if ev.code == e.ABS_MT_POSITION_X:
                    touch.x = ev.value
                elif ev.code == e.ABS_MT_POSITION_Y:
                    touch.y = ev.value
        return False

    def _lost_events(self):
        # Too many events arrived at once and some were thrown away, so our
        # picture of the pad may be wrong. Lift everything and start clean.
        self.touches.clear()
        self.button = False
        if self.passing:
            self._send()
        self.slot = self.dev.absinfo(self._e.ABS_MT_SLOT).value
        self.lifted = not self.dev.active_keys()
        self.wait_for_lift = True

    # --- passing on ----------------------------------------------------------

    def set_passing(self, on):
        if on == self.passing:
            return
        self.passing = on
        if on:
            # Fingers already on the pad count as having landed just now.
            for touch in self.touches.values():
                touch.start = None
        else:
            self.button = False
            self._send(lift=True)

    def _send(self, lift=False):
        """Bring the copy in line with the real pad.

        A finger is only passed on once it slides or the pad is pressed in.
        One that lands and lifts without moving is a tap, which the desktop
        may turn into a click: lifting your finger after clicking to freeze
        would then click the frozen screen away again.
        """
        e = self._e
        copy = self.copy
        wanted = {}
        if not lift:
            for slot, touch in self.touches.items():
                if touch.start is None and touch.x is not None and touch.y is not None:
                    touch.start = (touch.x, touch.y)
                if touch.start and (slot in self.sent or self.button
                                    or touch.travelled() >= SLIDE):
                    wanted[slot] = touch

        changed = False
        for slot in list(self.sent):
            if slot not in wanted or wanted[slot].id != self.sent[slot]:
                copy.write(e.EV_ABS, e.ABS_MT_SLOT, slot)
                copy.write(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
                del self.sent[slot]
                changed = True

        landed = [slot for slot in wanted if slot not in self.sent]
        for slot in landed:
            # Where it first touched, so the slide is seen from its start.
            touch = wanted[slot]
            copy.write(e.EV_ABS, e.ABS_MT_SLOT, slot)
            copy.write(e.EV_ABS, e.ABS_MT_TRACKING_ID, touch.id)
            copy.write(e.EV_ABS, e.ABS_MT_POSITION_X, touch.start[0])
            copy.write(e.EV_ABS, e.ABS_MT_POSITION_Y, touch.start[1])
            self.sent[slot] = touch.id
        if landed or changed:
            count = len(self.sent)
            copy.write(e.EV_KEY, e.BTN_TOUCH, int(count > 0))
            copy.write(e.EV_KEY, e.BTN_TOOL_FINGER, int(count == 1))
            copy.write(e.EV_KEY, e.BTN_TOOL_DOUBLETAP, int(count == 2))
        if landed:
            copy.syn()

        for slot, touch in wanted.items():
            copy.write(e.EV_ABS, e.ABS_MT_SLOT, slot)
            copy.write(e.EV_ABS, e.ABS_MT_POSITION_X, touch.x)
            copy.write(e.EV_ABS, e.ABS_MT_POSITION_Y, touch.y)
        copy.write(e.EV_KEY, e.BTN_LEFT, int(self.button))
        copy.syn()


class TouchpadGrabber:
    """Runs the takeover on its own thread, for as long as the overlay is up.

    on_click is called from that thread when the pad is clicked while nothing
    is being passed on.
    """

    def __init__(self, on_click, on_problem=None):
        self._on_click = on_click
        self._on_problem = on_problem
        self._passing = False
        self._running = False
        self._thread = None
        self._pads = {}             # path -> _Pad
        self._failed = set()        # paths already complained about
        # Written to when something changes, so the thread reacts at once
        # instead of at its next timeout.
        self._wake_r, self._wake_w = socket.socketpair()

    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        """Give every pad back. Returns without waiting for that to finish."""
        self._running = False
        self._wake()

    def set_passing(self, on):
        """True: the pad moves the cursor. False: the pad only freezes."""
        self._passing = bool(on)
        self._wake()

    def _wake(self):
        try:
            self._wake_w.send(b'x')
        except OSError:
            pass                    # already stopped

    def _open_new(self):
        present = find_touchpads()
        self._failed &= set(present)
        for path in present:
            if path in self._pads:
                continue
            try:
                self._pads[path] = _Pad(path)
                print(f"touchpad: using {self._pads[path].dev.name}")
            except Exception as ex:
                if path not in self._failed:
                    self._failed.add(path)
                    print(f"touchpad: cannot use {path}: {ex}")
                    if self._on_problem:
                        self._on_problem(str(ex))

    def _drop(self, path):
        print("touchpad: disconnected")
        self._pads.pop(path).close()

    def _run(self):
        next_scan = 0.0
        try:
            while self._running:
                now = time.monotonic()
                if now >= next_scan:
                    self._open_new()
                    next_scan = now + RESCAN
                waiting = False
                for path, pad in list(self._pads.items()):
                    try:
                        pad.try_grab()
                        pad.set_passing(self._passing and pad.grabbed)
                        waiting = waiting or not pad.grabbed
                    except OSError:
                        self._drop(path)
                # A pad that is being touched cannot be grabbed yet, so look
                # again soon.
                timeout = 0.05 if waiting else max(0.0, next_scan - time.monotonic())
                fds = {pad.fd: path for path, pad in self._pads.items()}
                ready, _, _ = select.select([self._wake_r, *fds], [], [], timeout)
                for fd in ready:
                    if fd is self._wake_r:
                        self._wake_r.recv(64)
                        continue
                    path = fds[fd]
                    try:
                        if self._pads[path].read():
                            self._on_click()
                    except OSError:
                        self._drop(path)
        except Exception as ex:
            print(f"touchpad: stopped after an error: {ex!r}")
            if self._on_problem:
                self._on_problem(str(ex))
        finally:
            for pad in self._pads.values():
                pad.close()
            self._pads.clear()
            self._wake_r.close()
            self._wake_w.close()
