"""Windows' firewall and the phone link: rules that let the phone reach Pixel Cat on this PC.

Adding them needs admin rights - only after the user's own yes (a popup), never under ``PIXELCAT_NO_ADMIN``
(the tests).  They allow only Pixel Cat's program, only the phone link's ports (TCP: the chat and the app's
download; UDP: finding the PC), only on Private and Domain networks - on a network Windows calls Public, the
phone can't reach the PC.  Checking whether they're there needs no admin.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys

from .protocol import PORT

log = logging.getLogger(__name__)

RULE = "Pixel Cat (phone)"
TRIES = 10                                           # (the server takes the first free port from PORT)


def program() -> str:
    return os.path.normcase(os.path.abspath(sys.executable))


def has_rule() -> bool | None:
    """Are the rules there, for this program?  None: couldn't tell."""
    try:
        r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", f"name={RULE}", "verbose"],
                           capture_output=True, text=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
                           encoding="mbcs", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return False                                     # ("No rules match")
    return os.path.normcase(r.stdout).count(program()) >= 2


def add_rule() -> tuple[bool, str]:
    """Windows asks for admin rights (UAC); the user decides.  (ok, message)"""
    if os.environ.get("PIXELCAT_NO_ADMIN"):
        return False, "admin rights are switched off here (PIXELCAT_NO_ADMIN)"
    from ..desktop.control import _shell_execute_admin

    common = f'name="{RULE}" dir=in action=allow program="{program()}" enable=yes profile=private,domain'
    tcp = f"netsh advfirewall firewall add rule {common} protocol=TCP localport={PORT}-{PORT + TRIES}"
    udp = f"netsh advfirewall firewall add rule {common} protocol=UDP localport={PORT}-{PORT + TRIES - 1}"
    gone = f'netsh advfirewall firewall delete rule name="{RULE}"'
    ok, msg = _shell_execute_admin("cmd.exe", f'/c "{gone} >nul & {tcp} & {udp}"', 0, 20000)
    log.info("firewall rules for the phone: %s (%s)", "added" if ok else "not added", msg)
    return ok, msg
