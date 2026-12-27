"""Asks the system to let Fuwari use the controller's touchpad.

Taking over a touchpad and creating a virtual one both need a udev rule, and
putting that in place needs an administrator. pkexec is what shows the usual
password window for that. The password never passes through Fuwari.
"""
from __future__ import annotations

import os
import shlex
import subprocess

RULE_NAME = '70-fuwari-touchpad.rules'
RULE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         'udev', RULE_NAME)
TARGET = f'/etc/udev/rules.d/{RULE_NAME}'

# Applied to the devices that are there already, so the controller does not
# have to be reconnected.
APPLY = ('udevadm control --reload',
         'udevadm trigger --action=change --subsystem-match=input '
         '--subsystem-match=misc')

# Runs as root. The rule comes in as $1 rather than as a file to copy, because
# root is not allowed to look inside a running AppImage.
INSTALL = f"""set -e
mkdir -p /etc/udev/rules.d
printf '%s\\n' "$1" > {TARGET}
chmod 644 {TARGET}
modprobe uinput 2>/dev/null || true
{APPLY[0]}
{APPLY[1]}
udevadm settle --timeout=5 || true
"""


def rules():
    """The rules themselves, without the comments."""
    with open(RULE_FILE) as f:
        return [line.strip() for line in f
                if line.strip() and not line.startswith('#')]


def manual_commands():
    """The same thing to paste into a terminal, for when pkexec cannot ask."""
    lines = ' '.join(shlex.quote(rule) for rule in rules())
    return '\n'.join([f"printf '%s\\n' {lines} | sudo tee {TARGET}",
                      *(f'sudo {command}' for command in APPLY)])


def install():
    """Install the rule. Returns "done", "cancelled" or "failed".

    Waits for the password window, so it must not run on the Qt thread.
    """
    try:
        # Without --disable-internal-agent, pkexec would ask in the terminal
        # Fuwari was started from when there is no password window to use.
        # Nobody would be looking there.
        result = subprocess.run(
            ['pkexec', '--disable-internal-agent', '/bin/sh', '-c', INSTALL,
             'sh', '\n'.join(rules())],
            stdin=subprocess.DEVNULL, capture_output=True, text=True)
    except OSError as ex:
        print(f"touchpad access: {ex}")
        return 'failed'
    if result.returncode == 0:
        return 'done'
    print(f"touchpad access: pkexec returned {result.returncode}: "
          f"{result.stderr.strip()}")
    # 126 is the password window being closed.
    return 'cancelled' if result.returncode == 126 else 'failed'
