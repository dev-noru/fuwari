"""Reads a PlayStation controller's buttons while Fuwari has the screen.

Unlike the touchpad, the buttons are only listened to and never taken over.
A game could not be kept from seeing them anyway: Proton and Steam can read
the controller by another route. Games normally ignore the controller while
another window has the focus, which the frozen screen does.
"""
from __future__ import annotations

import glob
import os
import select
import socket
import threading
import time

from ocr.touchpad import RESCAN, SONY, _read

# Holding a direction repeats it, like a held key.
REPEAT_DELAY = 0.40
REPEAT_EVERY = 0.11
# How far the stick must be pushed before it counts, from 0 to 1.
DEADZONE = 0.25
SCROLL_EVERY = 1 / 60


def find_gamepads():
    """/dev/input paths of what may be a PlayStation controller's buttons.

    The controller shows up as several devices. The touchpad and the motion
    sensors are left out by name, anything else without buttons on opening.
    """
    found = []
    for event in sorted(glob.glob('/sys/class/input/event*')):
        name = _read(f'{event}/device/name')
        if (_read(f'{event}/device/id/vendor').lower() == SONY
                and not name.endswith(('Touchpad', 'Motion Sensors'))):
            found.append('/dev/input/' + os.path.basename(event))
    return found


class GamepadReader:
    """Turns buttons into actions, on its own thread.

    on_action(name) gets "left", "right", "up", "down", "block_prev",
    "block_next", "card", "confirm" or "back".
    on_scroll(amount) gets -1 to 1, repeatedly while the stick is pushed.
    on_present(bool) says whether a controller is connected.
    """

    def __init__(self, on_action, on_scroll, on_present):
        self._on_action = on_action
        self._on_scroll = on_scroll
        self._on_present = on_present
        self._listening = False
        self._running = False
        self._thread = None
        self._pads = {}             # path -> InputDevice
        self._ignored = set()       # paths that turned out not to be gamepads
        self._down = set()          # buttons pressed since listening began
        self._held = None           # direction being held
        self._repeat_at = 0.0
        self._stick = 0.0
        self._wake_r, self._wake_w = socket.socketpair()

    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        self._wake()

    def set_listening(self, on):
        """Whether buttons mean anything at the moment."""
        if bool(on) != self._listening:
            self._listening = bool(on)
            self._wake()

    def _wake(self):
        try:
            self._wake_w.send(b'x')
        except OSError:
            pass                    # already stopped

    def _open_new(self):
        import evdev
        e = evdev.ecodes
        present = find_gamepads()
        self._ignored &= set(present)
        for path in present:
            if path in self._pads or path in self._ignored:
                continue
            try:
                dev = evdev.InputDevice(path)
            except OSError as ex:
                print(f"gamepad: cannot read {path}: {ex}")
                self._ignored.add(path)
                continue
            if e.BTN_SOUTH not in dev.capabilities().get(e.EV_KEY, []):
                dev.close()
                self._ignored.add(path)
                continue
            self._pads[path] = dev
            print(f"gamepad: using {dev.name}")
            if len(self._pads) == 1:
                self._on_present(True)

    def _drop(self, path):
        print("gamepad: disconnected")
        try:
            self._pads.pop(path).close()
        except OSError:
            pass
        self._let_go()
        if not self._pads:
            self._on_present(False)

    def _let_go(self):
        self._down.clear()
        self._held = None
        self._stick = 0.0

    # --- buttons -------------------------------------------------------------

    def _handle(self, ev):
        import evdev
        e = evdev.ecodes
        if ev.type == e.EV_KEY:
            # These act on the press.
            pressed = {e.BTN_NORTH: 'card', e.BTN_TL: 'block_prev',
                       e.BTN_TR: 'block_next'}
            # These can close Fuwari's window and give the game its focus
            # back. On the press the game would find the button held down and
            # react to it, so they wait until it is let go.
            released = {e.BTN_SOUTH: 'confirm', e.BTN_EAST: 'back'}
            if ev.value == 1:
                self._down.add(ev.code)
                if ev.code in pressed:
                    self._on_action(pressed[ev.code])
            elif ev.value == 0:
                # Only if the press was meant for Fuwari as well.
                if ev.code in self._down and ev.code in released:
                    self._on_action(released[ev.code])
                self._down.discard(ev.code)
        elif ev.type == e.EV_ABS:
            if ev.code == e.ABS_HAT0X:
                self._direction({-1: 'left', 1: 'right'}.get(ev.value),
                                ('left', 'right'))
            elif ev.code == e.ABS_HAT0Y:
                self._direction({-1: 'up', 1: 'down'}.get(ev.value),
                                ('up', 'down'))
            elif ev.code == e.ABS_RY:
                pushed = (ev.value - 127.5) / 127.5
                self._stick = pushed if abs(pushed) > DEADZONE else 0.0

    def _direction(self, name, axis):
        if name:
            self._held = name
            self._repeat_at = time.monotonic() + REPEAT_DELAY
            self._on_action(name)
        elif self._held in axis:
            self._held = None

    # --- thread --------------------------------------------------------------

    def _run(self):
        next_scan = next_scroll = 0.0
        was_listening = False
        try:
            while self._running:
                now = time.monotonic()
                if now >= next_scan:
                    self._open_new()
                    next_scan = now + RESCAN
                if self._listening != was_listening:
                    # Whatever is held right now was pressed for something else.
                    was_listening = self._listening
                    self._let_go()
                timeout = max(0.0, next_scan - now)
                if self._held:
                    if now >= self._repeat_at:
                        self._repeat_at = now + REPEAT_EVERY
                        self._on_action(self._held)
                    timeout = min(timeout, self._repeat_at - now)
                if self._stick:
                    if now >= next_scroll:
                        next_scroll = now + SCROLL_EVERY
                        self._on_scroll(self._stick)
                    timeout = min(timeout, max(0.0, next_scroll - now))

                fds = {dev.fd: path for path, dev in self._pads.items()}
                ready, _, _ = select.select([self._wake_r, *fds], [], [], timeout)
                for fd in ready:
                    if fd is self._wake_r:
                        self._wake_r.recv(64)
                        continue
                    path = fds[fd]
                    try:
                        for ev in self._pads[path].read():
                            if self._listening and was_listening:
                                self._handle(ev)
                    except BlockingIOError:
                        pass
                    except OSError:
                        self._drop(path)
        except Exception as ex:
            print(f"gamepad: stopped after an error: {ex!r}")
        finally:
            for dev in self._pads.values():
                try:
                    dev.close()
                except OSError:
                    pass
            self._pads.clear()
            self._wake_r.close()
            self._wake_w.close()
