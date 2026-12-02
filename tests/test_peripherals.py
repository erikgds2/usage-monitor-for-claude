"""
Peripheral Battery Tests
=========================

Unit tests for the platform-neutral peripheral logic (merging readers, the
low-battery alert state) and the hardware-free parts of the battery readers.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from usage_monitor_for_claude.peripherals import BATTERY_REARM_MARGIN, REMEMBER_SECONDS, BatteryAlerts, Peripheral, ReadingMemory, by_charge, merge_peripherals, peripheral_key
from usage_monitor_for_claude.platforms import battery_linux


class TestPeripheralKey(unittest.TestCase):

    def test_ghub_and_device_spellings_match(self):
        """G HUB's long product line name matches the abbreviation the device reports."""
        self.assertEqual(peripheral_key('G515 LIGHTSPEED TKL'), peripheral_key('G515 LS TKL'))

    def test_case_and_punctuation_ignored(self):
        self.assertEqual(peripheral_key('JBL Go 4'), peripheral_key('jbl-go 4'))

    def test_empty_name_gives_empty_key(self):
        self.assertEqual(peripheral_key(' - '), '')


class TestMergePeripherals(unittest.TestCase):

    def test_first_source_wins_for_the_same_device(self):
        hidpp = [Peripheral('G515 LS TKL', 59, source='hidpp')]
        ghub = [Peripheral('G515 LIGHTSPEED TKL', 60, source='ghub'), Peripheral('G522', 70, source='ghub')]

        merged = merge_peripherals(hidpp, ghub)

        self.assertEqual([(p.name, p.source) for p in merged], [('G515 LS TKL', 'hidpp'), ('G522', 'ghub')])

    def test_sorted_by_name_case_insensitive(self):
        merged = merge_peripherals([Peripheral('zeta', 1), Peripheral('Alpha', 2), Peripheral('beta', 3)])

        self.assertEqual([p.name for p in merged], ['Alpha', 'beta', 'zeta'])

    def test_nameless_reading_dropped(self):
        self.assertEqual(merge_peripherals([Peripheral('', 50)]), [])

    def test_no_sources(self):
        self.assertEqual(merge_peripherals(), [])


class TestByCharge(unittest.TestCase):

    def test_emptiest_first(self):
        ordered = by_charge([Peripheral('a', 80), Peripheral('b', 20), Peripheral('c', 50)])

        self.assertEqual([p.name for p in ordered], ['b', 'c', 'a'])

    def test_charging_devices_last(self):
        ordered = by_charge([Peripheral('a', 5, charging=True), Peripheral('b', 40)])

        self.assertEqual([p.name for p in ordered], ['b', 'a'])

    def test_empty(self):
        self.assertEqual(by_charge([]), [])


class TestReadingMemory(unittest.TestCase):

    def test_sleeping_device_kept_as_stale(self):
        memory = ReadingMemory()
        memory.update([Peripheral('G305', 80), Peripheral('G515', 59)], now=0)

        shown = memory.update([Peripheral('G515', 58)], now=60)

        self.assertEqual([(p.name, p.percentage, p.stale) for p in shown], [('G305', 80, True), ('G515', 58, False)])

    def test_device_answering_again_is_fresh(self):
        memory = ReadingMemory()
        memory.update([Peripheral('G305', 80)], now=0)
        memory.update([], now=60)

        shown = memory.update([Peripheral('G305', 79)], now=120)

        self.assertEqual(shown, [Peripheral('G305', 79)])

    def test_forgotten_after_remember_period(self):
        memory = ReadingMemory()
        memory.update([Peripheral('G305', 80)], now=0)

        self.assertEqual(len(memory.update([], now=REMEMBER_SECONDS)), 1)
        self.assertEqual(memory.update([], now=REMEMBER_SECONDS + 1), [])

    def test_other_spelling_counts_as_answer(self):
        """A device that moved from one reader to another is not shown twice."""
        memory = ReadingMemory()
        memory.update([Peripheral('G515 LS TKL', 59, source='hidpp')], now=0)

        shown = memory.update([Peripheral('G515 LIGHTSPEED TKL', 59, source='ghub')], now=60)

        self.assertEqual([(p.name, p.stale) for p in shown], [('G515 LIGHTSPEED TKL', False)])


class TestBatteryAlerts(unittest.TestCase):

    def test_alerts_once_when_crossing_threshold(self):
        alerts = BatteryAlerts()

        self.assertEqual(alerts.check([Peripheral('mouse', 31)], 30), [])
        self.assertEqual([p.name for p in alerts.check([Peripheral('mouse', 30)], 30)], ['mouse'])
        self.assertEqual(alerts.check([Peripheral('mouse', 25)], 30), [])

    def test_already_low_at_start_alerts(self):
        """A device that is already low on the first reading is reported."""
        self.assertEqual(len(BatteryAlerts().check([Peripheral('mouse', 10)], 30)), 1)

    def test_charging_device_never_alerts_and_rearms(self):
        alerts = BatteryAlerts()
        alerts.check([Peripheral('mouse', 20)], 30)

        self.assertEqual(alerts.check([Peripheral('mouse', 20, charging=True)], 30), [])
        self.assertEqual(len(alerts.check([Peripheral('mouse', 20)], 30)), 1)

    def test_rearms_only_after_margin(self):
        """A level jittering just above the threshold does not alert again."""
        alerts = BatteryAlerts()
        alerts.check([Peripheral('mouse', 30)], 30)

        self.assertEqual(alerts.check([Peripheral('mouse', 30 + BATTERY_REARM_MARGIN - 1)], 30), [])
        self.assertEqual(alerts.check([Peripheral('mouse', 30)], 30), [])
        self.assertEqual(alerts.check([Peripheral('mouse', 30 + BATTERY_REARM_MARGIN)], 30), [])
        self.assertEqual(len(alerts.check([Peripheral('mouse', 29)], 30)), 1)

    def test_disappearing_device_keeps_its_state(self):
        """Switching a low device off and on again does not repeat the alert."""
        alerts = BatteryAlerts()
        alerts.check([Peripheral('mouse', 10)], 30)
        alerts.check([], 30)

        self.assertEqual(alerts.check([Peripheral('mouse', 10)], 30), [])

    def test_devices_tracked_independently(self):
        alerts = BatteryAlerts()
        alerts.check([Peripheral('mouse', 10)], 30)

        newly_low = alerts.check([Peripheral('mouse', 10), Peripheral('keyboard', 15)], 30)

        self.assertEqual([p.name for p in newly_low], ['keyboard'])

    def test_same_device_under_other_spelling_shares_state(self):
        alerts = BatteryAlerts()
        alerts.check([Peripheral('G515 LS TKL', 10)], 30)

        self.assertEqual(alerts.check([Peripheral('G515 LIGHTSPEED TKL', 10)], 30), [])

    def test_threshold_out_of_range_rejected(self):
        with self.assertRaises(AssertionError):
            BatteryAlerts().check([], 0)


class TestLinuxReader(unittest.TestCase):
    """The sysfs reader runs against a temporary power_supply tree."""

    def _supply(self, root: Path, name: str, **attributes: str) -> None:
        directory = root / name
        directory.mkdir()
        for attribute, value in attributes.items():
            (directory / attribute).write_text(value + '\n', encoding='utf-8')

    def test_reads_device_batteries_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self._supply(root, 'BAT0', scope='System', capacity='90', status='Discharging')
            self._supply(root, 'hidpp_battery_0', scope='Device', capacity='42', status='Discharging', model_name='G305')
            self._supply(root, 'ps-controller', scope='Device', capacity='77', status='Charging')
            self._supply(root, 'no-capacity', scope='Device', status='Unknown')

            with patch.object(battery_linux, '_POWER_SUPPLY_DIR', root):
                readings = battery_linux.read_peripheral_batteries()

        self.assertEqual(
            [(p.name, p.percentage, p.charging) for p in readings],
            [('G305', 42, False), ('ps-controller', 77, True)],
        )

    def test_missing_directory_gives_empty_list(self):
        with patch.object(battery_linux, '_POWER_SUPPLY_DIR', Path('/nonexistent/power_supply')):
            self.assertEqual(battery_linux.read_peripheral_batteries(), [])


@unittest.skipUnless(sys.platform == 'win32', 'Windows battery reader')
class TestWindowsReaderHelpers(unittest.TestCase):

    def test_voltage_curve_li_ion(self):
        from usage_monitor_for_claude.platforms.battery_win32 import voltage_to_percentage

        self.assertEqual(voltage_to_percentage(4200), 100)
        self.assertEqual(voltage_to_percentage(3811), 50)
        self.assertEqual(voltage_to_percentage(3400), 0)
        self.assertEqual(voltage_to_percentage(3835), 55)

    def test_voltage_curve_single_aa_cell(self):
        from usage_monitor_for_claude.platforms.battery_win32 import voltage_to_percentage

        self.assertEqual(voltage_to_percentage(1550), 100)
        self.assertEqual(voltage_to_percentage(1250), 40)
        self.assertEqual(voltage_to_percentage(1000), 0)

    def test_short_collection_paired_with_long_one(self):
        """The short-report collection of the same receiver is found, not that of another receiver."""
        from usage_monitor_for_claude.platforms.battery_win32 import _short_report_path

        def info(pid: str, col: str, instance: str, last: str, usage: int) -> dict:
            path = f'\\\\?\\HID#VID_046D&PID_{pid}&MI_02&Col{col}#8&{instance}&0&{last}#{{4d1e55b2-f16f-11cf-88cb-001111000030}}'
            return {'path': path.encode(), 'usage': usage, 'product_id': int(pid, 16), 'interface_number': 2}

        long_info = info('C547', '02', '2e7f21bc', '0001', 2)
        interfaces = [
            info('C53F', '01', '2609ca03', '0000', 1),
            info('C547', '01', '2e7f21bc', '0000', 1),
            long_info,
        ]

        self.assertEqual(_short_report_path(long_info, interfaces), interfaces[1]['path'])

    def test_no_short_collection(self):
        from usage_monitor_for_claude.platforms.battery_win32 import _short_report_path

        long_info = {'path': b'\\\\?\\HID#VID_046D&PID_C547&MI_02&Col02#x&0001#{g}', 'usage': 2, 'product_id': 0xC547, 'interface_number': 2}

        self.assertIsNone(_short_report_path(long_info, [long_info]))

    def test_ghub_device_without_battery_skipped(self):
        from usage_monitor_for_claude.platforms.battery_win32 import _ghub_peripheral

        self.assertIsNone(_ghub_peripheral(None, {'id': 'dev3', 'capabilities': {'hasBatteryStatus': False}}))
        self.assertIsNone(_ghub_peripheral(None, 'not a dict'))

    def test_ghub_device_id_must_be_alphanumeric(self):
        """The id is placed in a request path, so anything but letters and digits is refused."""
        from usage_monitor_for_claude.platforms.battery_win32 import _ghub_peripheral

        self.assertIsNone(_ghub_peripheral(None, {'id': '../x', 'capabilities': {'hasBatteryStatus': True}}))

    def test_ghub_reading(self):
        from usage_monitor_for_claude.platforms import battery_win32

        device = {'id': 'dev00000000', 'displayName': 'G522', 'deviceType': 'HEADSET', 'capabilities': {'hasBatteryStatus': True}}
        with patch.object(battery_win32, '_ghub_get', return_value={'percentage': 70, 'charging': False}) as ghub_get:
            peripheral = battery_win32._ghub_peripheral(object(), device)

        ghub_get.assert_called_once()
        self.assertEqual(ghub_get.call_args.args[1], '/battery/dev00000000/state')
        self.assertEqual(peripheral, Peripheral('G522', 70, charging=False, kind='headset', source='ghub'))

    def test_ghub_reading_without_percentage(self):
        from usage_monitor_for_claude.platforms import battery_win32

        device = {'id': 'dev1', 'displayName': 'G305', 'capabilities': {'hasBatteryStatus': True}}
        with patch.object(battery_win32, '_ghub_get', return_value=None):
            self.assertIsNone(battery_win32._ghub_peripheral(object(), device))


if __name__ == '__main__':
    unittest.main()
