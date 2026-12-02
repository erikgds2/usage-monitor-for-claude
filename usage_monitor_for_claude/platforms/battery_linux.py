"""
Battery Reader (Linux)
=======================

Reads peripheral batteries from ``/sys/class/power_supply``.

The kernel drivers (``hid-logitech-hidpp``, the Bluetooth battery service,
game controller drivers) already publish every device battery there with
``scope`` set to ``Device``, which is what separates them from the laptop's
own battery.  Nothing is written and no device is opened.
"""
from __future__ import annotations

from pathlib import Path

from ..peripherals import Peripheral, merge_peripherals

__all__ = ['read_peripheral_batteries']

_POWER_SUPPLY_DIR = Path('/sys/class/power_supply')


def read_peripheral_batteries() -> list[Peripheral]:
    """Return every device battery the kernel reports, or an empty list."""
    readings: list[Peripheral] = []
    try:
        supplies = sorted(_POWER_SUPPLY_DIR.iterdir())
    except OSError:
        return []

    for supply in supplies:
        peripheral = _read_supply(supply)
        if peripheral is not None:
            readings.append(peripheral)

    return merge_peripherals(readings)


def _read_supply(supply: Path) -> Peripheral | None:
    """Return the reading of one power supply, or None when it is not a device battery."""
    if _read_attribute(supply, 'scope') != 'Device':
        return None

    capacity = _read_attribute(supply, 'capacity')
    if not capacity.isdigit():
        return None

    name = _read_attribute(supply, 'model_name') or supply.name
    status = _read_attribute(supply, 'status')

    return Peripheral(name=name, percentage=min(100, int(capacity)), charging=status == 'Charging', source='sysfs')


def _read_attribute(supply: Path, attribute: str) -> str:
    try:
        return (supply / attribute).read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        return ''
