"""
Battery Reader Dispatch
========================

Selects the peripheral battery reader for the running system.

Kept out of :mod:`usage_monitor_for_claude.platforms` because the Windows
reader pulls in ``hid`` and ``websocket``, which the platform package itself
must stay free of.
"""
from __future__ import annotations

import sys

if sys.platform == 'win32':
    from .battery_win32 import read_peripheral_batteries
else:
    from .battery_linux import read_peripheral_batteries

__all__ = ['read_peripheral_batteries']
