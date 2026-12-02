"""
Battery Reader (Windows)
=========================

Reads peripheral batteries from three local sources, in order of preference:

1. **Logitech HID++ 2.0** - asks mice and keyboards behind a Unifying,
   LIGHTSPEED or Bolt receiver, plugged in by cable, or paired directly over
   Bluetooth, through ``hidapi``.  Windows itself never sees most of these
   batteries.
2. **Logitech G HUB** - the local websocket G HUB serves on this machine
   (``ws://127.0.0.1:9010``).  Covers headsets that speak a vendor protocol
   of their own.  Read only when G HUB is running.
3. **Bluetooth** - the battery level Windows stores for connected Bluetooth
   devices (the value shown under Settings > Bluetooth & devices).

Every source is optional: a missing package, a busy device or G HUB not
running only leaves that source out.  Nothing leaves the machine.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import re
import time
import uuid
from typing import Any

from ..peripherals import Peripheral, merge_peripherals

__all__ = ['GHUB_URL', 'read_peripheral_batteries']

GHUB_URL = 'ws://127.0.0.1:9010'

_LOGITECH_VENDOR_ID = 0x046D
_HIDPP_USAGE_PAGE = 0xFF00
_HIDPP_SHORT_USAGE = 0x0001
_HIDPP_LONG_USAGE = 0x0002
_HIDPP_LONG_REPORT = 0x11
_HIDPP_LONG_LENGTH = 20
_HIDPP_SOFTWARE_ID = 0x0A
# Wireless devices in power-saving mode take up to about a second to answer.
_HIDPP_TIMEOUT_MS = 2000
# Receiver slots hold up to six devices; 0xFF addresses a device plugged in directly.
_HIDPP_DEVICE_INDEXES = (1, 2, 3, 4, 5, 6, 0xFF)
# A Logitech device paired over Bluetooth (MX Master, MX Keys, ...) exposes
# HID++ in a page of its own, with long reports only, and answers as 0xFF.
_HIDPP_BLUETOOTH_USAGE_PAGE = 0xFF43
_HIDPP_BLUETOOTH_LONG_USAGE = 0x0202
_HIDPP_BLUETOOTH_DEVICE_INDEXES = (0xFF,)

_FEATURE_DEVICE_NAME = 0x0005
_FEATURE_BATTERY_STATUS = 0x1000
_FEATURE_BATTERY_VOLTAGE = 0x1001
_FEATURE_UNIFIED_BATTERY = 0x1004

_DEVICE_KINDS = {0: 'keyboard', 1: 'keyboard', 2: 'keyboard', 3: 'mouse', 4: 'mouse', 5: 'mouse', 8: 'headset'}
_GHUB_KINDS = {'MOUSE': 'mouse', 'KEYBOARD': 'keyboard', 'HEADSET': 'headset'}

# Approximate discharge curve of a single Li-ion cell (millivolts, percent),
# the same shape Solaar uses for devices that only report a voltage.
_LI_ION_CURVE = (
    (4186, 100), (4067, 90), (3989, 80), (3922, 70), (3859, 60), (3811, 50), (3778, 40),
    (3751, 30), (3717, 20), (3671, 10), (3646, 5), (3579, 2), (3500, 0),
)
# A single AA cell (alkaline or NiMH) as used by e.g. the G305.
_AA_CURVE = ((1500, 100), (1350, 70), (1250, 40), (1150, 15), (1050, 0))

_GHUB_TIMEOUT_SECONDS = 2

# Bluetooth battery level Windows keeps per device node (DEVPKEY_Bluetooth_Battery).
_BLUETOOTH_BATTERY_KEY = ('{104EA319-6EE2-4701-BD47-8DDBF425BBE5}', 2)
_FRIENDLY_NAME_KEY = ('{A45C254E-DF1C-4EFD-8020-67D146A850E0}', 14)
_DEVICE_NAME_KEY = ('{B725F130-47EF-101A-A5F1-02608C9EBAC0}', 10)
_DIGCF_PRESENT = 0x02
_DIGCF_ALLCLASSES = 0x04


def read_peripheral_batteries() -> list[Peripheral]:
    """Return the battery level of every peripheral one of the sources can read."""
    return merge_peripherals(_read_hidpp(), _read_ghub(), _read_bluetooth())


# ---------------------------------------------------------------------------
# Logitech HID++ 2.0
# ---------------------------------------------------------------------------

def _read_hidpp() -> list[Peripheral]:
    """Query every Logitech HID++ long-report interface for its devices' batteries."""
    try:
        import hid  # type: ignore[import-not-found]  # optional, compiled extension without stubs
    except ImportError:
        return []

    all_interfaces = hid.enumerate(_LOGITECH_VENDOR_ID)
    interfaces = [info for info in all_interfaces if info.get('usage_page') == _HIDPP_USAGE_PAGE]
    targets: list[tuple[dict[str, Any], bytes | None, tuple[int, ...]]] = []
    for info in all_interfaces:
        if info.get('usage_page') == _HIDPP_USAGE_PAGE and info.get('usage') == _HIDPP_LONG_USAGE:
            targets.append((info, _short_report_path(info, interfaces), _HIDPP_DEVICE_INDEXES))
        elif info.get('usage_page') == _HIDPP_BLUETOOTH_USAGE_PAGE and info.get('usage') == _HIDPP_BLUETOOTH_LONG_USAGE:
            targets.append((info, None, _HIDPP_BLUETOOTH_DEVICE_INDEXES))

    readings: list[Peripheral] = []
    for info, short_path, device_indexes in targets:
        channel = _HidppChannel(hid, info['path'], short_path)
        try:
            for device_index in device_indexes:
                peripheral = _hidpp_peripheral(channel, device_index)
                if peripheral is not None:
                    readings.append(peripheral)
        except (OSError, IOError, ValueError):
            pass
        finally:
            channel.close()

    return readings


def _short_report_path(long_info: dict[str, Any], interfaces: list[dict[str, Any]]) -> bytes | None:
    """Return the path of the short-report collection that belongs to the same interface as *long_info*.

    Windows splits one HID++ interface into a collection per report length.
    Requests go out as long reports, but a receiver answers an unpaired or
    sleeping slot with a short error report, which arrives only on the
    short collection.
    """
    for info in interfaces:
        if (
            info.get('usage') == _HIDPP_SHORT_USAGE
            and info.get('product_id') == long_info.get('product_id')
            and info.get('interface_number') == long_info.get('interface_number')
            and _collection_stem(info['path']) == _collection_stem(long_info['path'])
        ):
            return info['path']

    return None


def _collection_stem(path: bytes) -> bytes:
    """Strip the parts that tell the collections of one HID interface apart.

    ``\\\\?\\HID#VID_046D&PID_C547&MI_02&Col02#8&2e7f21bc&0&0001#{...}`` and
    its ``Col01`` sibling differ in the ``&ColNN`` suffix and in the last
    four-digit field of the instance id.
    """
    stem = re.sub(rb'&col\d+', b'', path.lower())

    return re.sub(rb'&[0-9a-f]{4}#', b'#', stem)


class _HidppChannel:
    """The long- and short-report collections of one HID++ interface, read as one stream."""

    def __init__(self, hid: Any, long_path: bytes, short_path: bytes | None) -> None:
        self._handles: list[Any] = []
        for path in (long_path, short_path):
            if path is None:
                continue
            handle = hid.device()
            try:
                handle.open_path(path)
            except (OSError, IOError):
                continue
            self._handles.append(handle)

    def write(self, message: bytes) -> None:
        if not self._handles:
            raise OSError('HID++ interface could not be opened')
        self._handles[0].write(message)

    def read(self, size: int, timeout_ms: int) -> list[int]:
        """Return the next report from either collection, or an empty list after *timeout_ms*."""
        per_handle = max(1, timeout_ms // max(1, len(self._handles)))
        for handle in self._handles:
            report = handle.read(size, per_handle)
            if report:
                return report

        return []

    def close(self) -> None:
        for handle in self._handles:
            handle.close()


def _hidpp_peripheral(device: Any, device_index: int) -> Peripheral | None:
    """Return name and battery of the device at *device_index*, or None when it does not answer."""
    name_feature = _hidpp_feature_index(device, device_index, _FEATURE_DEVICE_NAME)
    if name_feature is None:
        return None

    battery = _hidpp_battery(device, device_index)
    if battery is None:
        return None

    name, kind = _hidpp_name(device, device_index, name_feature)
    percentage, charging = battery

    return Peripheral(name=name, percentage=percentage, charging=charging, kind=kind, source='hidpp')


def _hidpp_request(device: Any, device_index: int, feature_index: int, function: int, params: bytes = b'') -> bytes | None:
    """Send one HID++ 2.0 long request and return the response parameters, or None on error or timeout."""
    message = bytes([_HIDPP_LONG_REPORT, device_index, feature_index, (function << 4) | _HIDPP_SOFTWARE_ID]) + params
    device.write(message.ljust(_HIDPP_LONG_LENGTH, b'\x00'))

    deadline = time.monotonic() + _HIDPP_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        response = bytes(device.read(64, 100))
        if len(response) < 4 or response[1] != device_index:
            continue
        # 0x8F (HID++ 1.0) and 0xFF (HID++ 2.0) are error replies: device unreachable, asleep or feature missing.
        if response[2] in (0x8F, 0xFF):
            return None
        if response[2] == feature_index and response[3] & 0x0F == _HIDPP_SOFTWARE_ID:
            return response[4:]

    return None


def _hidpp_feature_index(device: Any, device_index: int, feature_id: int) -> int | None:
    """Look a feature up in the device's root feature table."""
    response = _hidpp_request(device, device_index, 0x00, 0, bytes([feature_id >> 8, feature_id & 0xFF]))
    if not response or response[0] == 0:
        return None

    return response[0]


def _hidpp_name(device: Any, device_index: int, name_feature: int) -> tuple[str, str]:
    """Read the device name (in chunks) and type through the DEVICE_NAME feature."""
    length_response = _hidpp_request(device, device_index, name_feature, 0)
    length = length_response[0] if length_response else 0
    name = b''
    while len(name) < length:
        chunk = _hidpp_request(device, device_index, name_feature, 1, bytes([len(name)]))
        if not chunk:
            break
        name += chunk[:length - len(name)]

    type_response = _hidpp_request(device, device_index, name_feature, 2)
    kind = _DEVICE_KINDS.get(type_response[0], 'other') if type_response else 'other'

    return name.decode('utf-8', errors='replace').strip('\x00 ') or 'Logitech', kind


def _hidpp_battery(device: Any, device_index: int) -> tuple[int, bool] | None:
    """Return ``(percentage, charging)`` from whichever battery feature the device has."""
    unified = _hidpp_feature_index(device, device_index, _FEATURE_UNIFIED_BATTERY)
    if unified is not None:
        status = _hidpp_request(device, device_index, unified, 1)
        if status:
            # Byte 2 is the charging state: 1 charging, 2 slow charging, 3 complete.
            return min(100, status[0]), status[2] in (1, 2, 3)

    legacy = _hidpp_feature_index(device, device_index, _FEATURE_BATTERY_STATUS)
    if legacy is not None:
        status = _hidpp_request(device, device_index, legacy, 0)
        if status:
            # Byte 2 is the charging state: 1 recharging, 2 almost full, 3 full.
            return min(100, status[0]), status[2] in (1, 2, 3)

    voltage_feature = _hidpp_feature_index(device, device_index, _FEATURE_BATTERY_VOLTAGE)
    if voltage_feature is not None:
        status = _hidpp_request(device, device_index, voltage_feature, 0)
        if status:
            millivolts = (status[0] << 8) | status[1]
            # Bit 7 of the flags byte marks an external power source.
            return voltage_to_percentage(millivolts), bool(status[2] & 0x80)

    return None


def voltage_to_percentage(millivolts: int) -> int:
    """Estimate the charge left from a cell voltage by interpolating a discharge curve.

    Readings below 2 V come from a single AA cell, everything else from a
    Li-ion cell.
    """
    curve = _AA_CURVE if millivolts < 2000 else _LI_ION_CURVE
    if millivolts >= curve[0][0]:
        return 100
    if millivolts <= curve[-1][0]:
        return 0

    for (upper_mv, upper_pct), (lower_mv, lower_pct) in zip(curve, curve[1:]):
        if lower_mv <= millivolts <= upper_mv:
            share = (millivolts - lower_mv) / (upper_mv - lower_mv)
            return round(lower_pct + share * (upper_pct - lower_pct))

    return 0


# ---------------------------------------------------------------------------
# Logitech G HUB
# ---------------------------------------------------------------------------

def _read_ghub() -> list[Peripheral]:
    """Ask the local G HUB agent for the battery of every device it manages."""
    try:
        import websocket  # type: ignore[import-untyped]  # websocket-client ships no stubs
    except ImportError:
        return []

    try:
        connection = websocket.create_connection(GHUB_URL, subprotocols=['json'], origin='file://', timeout=_GHUB_TIMEOUT_SECONDS)
    except (OSError, websocket.WebSocketException):
        return []

    readings: list[Peripheral] = []
    try:
        devices = (_ghub_get(connection, '/devices/list') or {}).get('deviceInfos') or []
        for device in devices:
            peripheral = _ghub_peripheral(connection, device)
            if peripheral is not None:
                readings.append(peripheral)
    except (OSError, ValueError, websocket.WebSocketException):
        pass
    finally:
        connection.close()

    return readings


def _ghub_peripheral(connection: Any, device: Any) -> Peripheral | None:
    """Return the battery reading of one G HUB device, or None when it has none."""
    if not isinstance(device, dict) or not (device.get('capabilities') or {}).get('hasBatteryStatus'):
        return None

    device_id = device.get('id')
    if not isinstance(device_id, str) or not device_id.isalnum():
        return None

    state = _ghub_get(connection, f'/battery/{device_id}/state')
    if not isinstance(state, dict) or not isinstance(state.get('percentage'), int):
        return None

    return Peripheral(
        name=str(device.get('displayName') or device_id),
        percentage=max(0, min(100, state['percentage'])),
        charging=bool(state.get('charging')),
        kind=_GHUB_KINDS.get(str(device.get('deviceType')), 'other'),
        source='ghub',
    )


def _ghub_get(connection: Any, path: str) -> Any:
    """Send a GET to G HUB and return the payload of the reply for *path*.

    G HUB pushes unsolicited events on the same connection, so replies are
    matched by path and anything else is skipped.
    """
    connection.send(json.dumps({'msgId': '', 'verb': 'GET', 'path': path}))
    for _ in range(20):
        message = json.loads(connection.recv())
        if isinstance(message, dict) and message.get('path') == path:
            return message.get('payload')

    return None


# ---------------------------------------------------------------------------
# Bluetooth (Windows device properties)
# ---------------------------------------------------------------------------

class _GUID(ctypes.Structure):
    _fields_ = [('Data1', wt.DWORD), ('Data2', wt.WORD), ('Data3', wt.WORD), ('Data4', ctypes.c_ubyte * 8)]


class _DEVPROPKEY(ctypes.Structure):
    _fields_ = [('fmtid', _GUID), ('pid', wt.ULONG)]


class _SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [('cbSize', wt.DWORD), ('ClassGuid', _GUID), ('DevInst', wt.DWORD), ('Reserved', ctypes.c_void_p)]


def _property_key(key: tuple[str, int]) -> _DEVPROPKEY:
    parsed = uuid.UUID(key[0])
    guid = _GUID(parsed.time_low, parsed.time_mid, parsed.time_hi_version, (ctypes.c_ubyte * 8)(*parsed.bytes[8:]))

    return _DEVPROPKEY(guid, key[1])


def _setupapi() -> Any:
    """Load SetupAPI with explicit signatures (pointer-sized handles on Win64)."""
    setupapi = ctypes.WinDLL('setupapi', use_last_error=True)
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.c_void_p, wt.LPCWSTR, wt.HWND, wt.DWORD]
    setupapi.SetupDiEnumDeviceInfo.restype = wt.BOOL
    setupapi.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_SP_DEVINFO_DATA)]
    setupapi.SetupDiGetDevicePropertyW.restype = wt.BOOL
    setupapi.SetupDiGetDevicePropertyW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.POINTER(_DEVPROPKEY), ctypes.POINTER(wt.ULONG),
        ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.DWORD,
    ]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wt.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

    return setupapi


def _read_bluetooth() -> list[Peripheral]:
    """Return every present device node that carries a Bluetooth battery level."""
    try:
        setupapi = _setupapi()
    except OSError:
        return []

    device_list = setupapi.SetupDiGetClassDevsW(None, None, None, _DIGCF_PRESENT | _DIGCF_ALLCLASSES)
    if not device_list or device_list == ctypes.c_void_p(-1).value:
        return []

    battery_key = _property_key(_BLUETOOTH_BATTERY_KEY)
    name_keys = (_property_key(_FRIENDLY_NAME_KEY), _property_key(_DEVICE_NAME_KEY))
    readings: list[Peripheral] = []
    try:
        index = 0
        node = _SP_DEVINFO_DATA()
        node.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
        while setupapi.SetupDiEnumDeviceInfo(device_list, index, ctypes.byref(node)):
            index += 1
            level = _device_property(setupapi, device_list, node, battery_key)
            if not level or len(level) != 1:
                continue
            name = ''
            for name_key in name_keys:
                raw_name = _device_property(setupapi, device_list, node, name_key)
                if raw_name:
                    name = raw_name.decode('utf-16-le', errors='replace').rstrip('\x00')
                    break
            if name:
                readings.append(Peripheral(name=name, percentage=min(100, level[0]), source='bluetooth'))
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(device_list)

    return readings


def _device_property(setupapi: Any, device_list: int, node: _SP_DEVINFO_DATA, key: _DEVPROPKEY) -> bytes | None:
    """Return the raw bytes of one device property, or None when the node does not have it."""
    property_type = wt.ULONG()
    buffer = ctypes.create_string_buffer(512)
    required = wt.DWORD()
    found = setupapi.SetupDiGetDevicePropertyW(
        device_list, ctypes.byref(node), ctypes.byref(key), ctypes.byref(property_type), buffer, len(buffer), ctypes.byref(required), 0,
    )
    if not found:
        return None

    return buffer.raw[:required.value]
