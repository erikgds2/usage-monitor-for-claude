"""
Peripherals
============

Battery levels of wireless peripherals (mice, keyboards, headsets, Bluetooth
devices) and the low-battery alert state.

Reading the levels is OS-specific and lives in
:mod:`usage_monitor_for_claude.platforms.battery`.  This module only merges
what the readers report and decides when a device deserves an alert, so the
logic stays testable without any hardware.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

__all__ = ['BATTERY_REARM_MARGIN', 'REMEMBER_SECONDS', 'BatteryAlerts', 'Peripheral', 'ReadingMemory', 'by_charge', 'merge_peripherals', 'peripheral_key']

# A device that dropped below the threshold alerts again only after it has
# climbed this many points above it, so a level hovering around the threshold
# (voltage-based readings jitter by a few percent) does not alert repeatedly.
BATTERY_REARM_MARGIN = 5

# How long the last reading of a device that stopped answering stays on
# screen.  Wireless mice sleep after a few minutes without movement and do not
# answer until they are moved again; a device switched off for good drops out
# after this.
REMEMBER_SECONDS = 6 * 3600


@dataclass(frozen=True)
class Peripheral:
    """One battery-powered device and its last reported level.

    Attributes
    ----------
    name : str
        Display name as reported by the device or its driver.
    percentage : int
        Remaining charge, 0-100.
    charging : bool
        Whether the device is currently charging.
    kind : str
        Coarse device type (``mouse``, ``keyboard``, ``headset``, ``other``).
    source : str
        Which reader found it (``hidpp``, ``ghub``, ``bluetooth``, ``sysfs``).
    stale : bool
        The device did not answer the latest reading; this is the last value it reported.
    """

    name: str
    percentage: int
    charging: bool = False
    kind: str = 'other'
    source: str = ''
    stale: bool = False


def peripheral_key(name: str) -> str:
    """Return a name normalized for matching the same device across readers.

    Logitech G HUB and the device itself spell some names differently
    (``G515 LIGHTSPEED TKL`` versus ``G515 LS TKL``), so the long product
    line name is shortened before case and spacing are dropped.
    """
    upper = name.upper().replace('LIGHTSPEED', 'LS')

    return re.sub(r'[^A-Z0-9]', '', upper)


def merge_peripherals(*sources: list[Peripheral]) -> list[Peripheral]:
    """Combine reader results, keeping the first reading of each device.

    Readers are passed in order of preference.  The result is sorted by
    name so the popup and tooltip keep a stable order between polls.
    """
    merged: dict[str, Peripheral] = {}
    for readings in sources:
        for peripheral in readings:
            key = peripheral_key(peripheral.name)
            if not key or key in merged:
                continue
            merged[key] = peripheral

    return sorted(merged.values(), key=lambda peripheral: peripheral.name.lower())


def by_charge(peripherals: list[Peripheral]) -> list[Peripheral]:
    """Return the devices emptiest first, with charging devices after all others."""
    return sorted(peripherals, key=lambda peripheral: (peripheral.charging, peripheral.percentage, peripheral.name.lower()))


class ReadingMemory:
    """Keeps showing devices that stopped answering, with their last reading.

    A wireless mouse goes to sleep minutes after its last movement and then
    misses every reading until it is moved again.  Without a memory it would
    vanish from the popup and tooltip for most of the time it is not in use.
    """

    def __init__(self) -> None:
        self._last_seen: dict[str, tuple[Peripheral, float]] = {}

    def update(self, current: list[Peripheral], now: float) -> list[Peripheral]:
        """Record *current* and return it together with remembered devices, marked stale.

        Parameters
        ----------
        current : list of Peripheral
            Devices that answered this reading.
        now : float
            Current time in seconds (``time.time()``).
        """
        answered: set[str] = set()
        for peripheral in current:
            key = peripheral_key(peripheral.name)
            answered.add(key)
            self._last_seen[key] = (peripheral, now)

        remembered: list[Peripheral] = []
        for key, (peripheral, seen_at) in list(self._last_seen.items()):
            if key in answered:
                continue
            if now - seen_at > REMEMBER_SECONDS:
                del self._last_seen[key]
                continue
            remembered.append(replace(peripheral, stale=True))

        return merge_peripherals(current, remembered)


class BatteryAlerts:
    """Tracks which devices have already been reported as low.

    A device alerts once when its level is at or below the threshold while it
    is not charging.  It is re-armed when it charges or climbs
    ``BATTERY_REARM_MARGIN`` points above the threshold.  A device that
    disappears (switched off, out of range) keeps its state, so reconnecting
    a still-low device does not alert a second time.
    """

    def __init__(self) -> None:
        self._alerted: set[str] = set()

    def check(self, peripherals: list[Peripheral], threshold: int) -> list[Peripheral]:
        """Return the devices that have just fallen to or below *threshold*.

        Parameters
        ----------
        peripherals : list of Peripheral
            Current readings.
        threshold : int
            Alert level in percent, 1-100.
        """
        assert 1 <= threshold <= 100, f'threshold must be between 1 and 100, got {threshold}'

        newly_low: list[Peripheral] = []
        for peripheral in peripherals:
            key = peripheral_key(peripheral.name)
            if peripheral.charging or peripheral.percentage >= threshold + BATTERY_REARM_MARGIN:
                self._alerted.discard(key)
                continue
            if peripheral.percentage > threshold or key in self._alerted:
                continue
            self._alerted.add(key)
            newly_low.append(peripheral)

        return newly_low
