"""
Codex Monitor Tests
===================

Unit tests for the Codex quota reader (codex_usage), the four-bar tray icon
(create_provider_icon()) and the compact tooltip reset time (reset_clock()).
"""
from __future__ import annotations

import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import usage_monitor_for_claude.codex_usage as codex_usage
from usage_monitor_for_claude.formatting import reset_clock
from usage_monitor_for_claude.i18n import T
from usage_monitor_for_claude.tray_icon import create_provider_icon

_NOW_LOCAL = datetime(2026, 12, 3, 12, 0).astimezone()


class _FixedDatetime(datetime):
    """datetime whose now() is pinned to local noon on 2026-12-03."""

    @classmethod
    def now(cls, tz=None):
        return _NOW_LOCAL.replace(tzinfo=None) if tz is None else _NOW_LOCAL.astimezone(tz)


@patch('usage_monitor_for_claude.formatting.datetime', _FixedDatetime)
class TestResetClock(unittest.TestCase):
    """Tests for reset_clock() compact reset times."""

    def test_same_day_shows_clock_only(self):
        self.assertEqual(reset_clock((_NOW_LOCAL + timedelta(hours=2)).isoformat(), clock_24h=True), '14:00')

    def test_within_week_shows_weekday(self):
        reset = _NOW_LOCAL + timedelta(days=2)
        self.assertEqual(reset_clock(reset.isoformat(), clock_24h=True), f"{T['weekdays'][reset.weekday()]} 12:00")

    def test_week_or_more_ahead_shows_date(self):
        """A reset on the same weekday next week shows its date, not a weekday that reads as today."""
        self.assertEqual(reset_clock((_NOW_LOCAL + timedelta(days=7)).isoformat(), clock_24h=True), '10/12 12:00')

    def test_twelve_hour_clock(self):
        self.assertEqual(reset_clock((_NOW_LOCAL + timedelta(hours=2)).isoformat(), clock_24h=False), '2:00 PM')

    def test_past_reset_is_empty(self):
        self.assertEqual(reset_clock((_NOW_LOCAL - timedelta(minutes=1)).isoformat(), clock_24h=True), '')

    def test_missing_or_invalid_is_empty(self):
        for value in ('', 'not a date', None):
            with self.subTest(value=value):
                self.assertEqual(reset_clock(value, clock_24h=True), '')  # type: ignore[arg-type]  # None arrives from null JSON

    def test_naive_timestamp_is_empty(self):
        self.assertEqual(reset_clock('2026-12-03T14:00:00', clock_24h=True), '')


class TestQuotaRows(unittest.TestCase):
    """Tests for _quota_rows() conversion of Codex rate limits into popup rows."""

    @staticmethod
    def _window(used: int, minutes: int, seconds_left: float) -> dict:
        resets_at = int((datetime.now(timezone.utc) + timedelta(seconds=seconds_left)).timestamp())
        return {'usedPercent': used, 'windowDurationMins': minutes, 'resetsAt': resets_at}

    def test_rows_carry_used_percentage(self):
        """Session and weekly windows become rows with the used percentage and their period."""
        rows = codex_usage._quota_rows({'rateLimits': {
            'primary': self._window(32, 300, 150 * 60),
            'secondary': self._window(4, 10080, 3 * 86400),
        }})

        self.assertEqual([row['period'] for row in rows], ['5h', '7d'])
        self.assertEqual([row['pct_text'] for row in rows], ['32%', '4%'])
        self.assertAlmostEqual(rows[0]['fill_pct'], 0.32)
        self.assertTrue(all(row['main'] for row in rows))
        self.assertTrue(rows[0]['resets_at'])

    def test_marker_shows_elapsed_share_of_window(self):
        """Half of a five-hour window gone puts the time marker in the middle of the bar."""
        rows = codex_usage._quota_rows({'rateLimits': {'primary': self._window(10, 300, 150 * 60)}})

        self.assertAlmostEqual(rows[0]['marker_rel'], 0.5, places=2)

    def test_full_window_warns(self):
        rows = codex_usage._quota_rows({'rateLimits': {'primary': self._window(100, 300, 60)}})

        self.assertTrue(rows[0]['warn'])
        self.assertEqual(rows[0]['fill_pct'], 1.0)

    def test_other_buckets_follow_codex_and_are_not_main(self):
        rows = codex_usage._quota_rows({'rateLimitsByLimitId': {
            'zeta': {'limitName': 'Zeta', 'primary': self._window(50, 300, 60)},
            'codex': {'primary': self._window(10, 300, 60)},
        }})

        self.assertEqual([row['main'] for row in rows], [True, False])
        self.assertEqual(rows[1]['label'], 'Zeta · 5h')

    def test_window_without_integer_usage_is_skipped(self):
        rows = codex_usage._quota_rows({'rateLimits': {'primary': {'usedPercent': None}, 'secondary': 'bad'}})

        self.assertEqual(rows, [])


class TestReadCodex(unittest.TestCase):
    """Tests for read_codex() talking to a stubbed `codex app-server`."""

    @staticmethod
    def _process(*replies: dict) -> MagicMock:
        process = MagicMock()
        process.stdout = io.StringIO(''.join(json.dumps(reply) + '\n' for reply in replies))
        return process

    def test_missing_cli(self):
        with patch.object(codex_usage, '_command', return_value=None):
            self.assertEqual(codex_usage.read_codex(), {'state': 'missing'})

    def test_cli_that_cannot_start_counts_as_missing(self):
        with patch.object(codex_usage, '_command', return_value=['codex']), \
             patch.object(codex_usage.subprocess, 'Popen', side_effect=OSError):
            self.assertEqual(codex_usage.read_codex(), {'state': 'missing'})

    def test_ready_with_profile_and_usage(self):
        process = self._process(
            {'id': 1, 'result': {}},
            {'id': 2, 'result': {'account': {'email': 'dev@example.com', 'planType': 'plus'}}},
            {'id': 3, 'result': {'rateLimits': {'primary': {'usedPercent': 20, 'windowDurationMins': 300}}}},
        )
        with patch.object(codex_usage, '_command', return_value=['codex']), \
             patch.object(codex_usage.subprocess, 'Popen', return_value=process):
            result = codex_usage.read_codex()

        self.assertEqual(result['state'], 'ready')
        self.assertEqual(result['profile'], {'email': 'dev@example.com', 'plan': 'Plus'})
        self.assertEqual(result['usage'][0]['pct_text'], '20%')
        process.stdin.close.assert_called_once()

    def test_signed_out(self):
        process = self._process({'id': 1, 'result': {}}, {'id': 2, 'result': {'account': None}}, {'id': 3, 'result': {}})
        with patch.object(codex_usage, '_command', return_value=['codex']), \
             patch.object(codex_usage.subprocess, 'Popen', return_value=process):
            self.assertEqual(codex_usage.read_codex()['state'], 'signed_out')

    def test_failed_handshake_is_unavailable(self):
        process = self._process({'id': 1, 'error': {'message': 'nope'}})
        with patch.object(codex_usage, '_command', return_value=['codex']), \
             patch.object(codex_usage.subprocess, 'Popen', return_value=process):
            self.assertEqual(codex_usage.read_codex(), {'state': 'unavailable'})


class TestCreateProviderIcon(unittest.TestCase):
    """Tests for create_provider_icon() - four bars, Claude above Codex."""

    _CLAUDE = (217, 119, 87, 255)
    _CODEX = (120, 101, 255, 255)
    _DARK_TRACK = (71, 70, 72, 255)

    def test_size_and_mode(self):
        image = create_provider_icon([None, None, None, None])

        self.assertEqual(image.size, (64, 64))
        self.assertEqual(image.mode, 'RGBA')

    def test_full_bars_use_provider_colors(self):
        image = create_provider_icon([100, 100, 100, 100])

        self.assertEqual(image.getpixel((40, 7)), self._CLAUDE)
        self.assertEqual(image.getpixel((40, 22)), self._CLAUDE)
        self.assertEqual(image.getpixel((40, 39)), self._CODEX)
        self.assertEqual(image.getpixel((40, 54)), self._CODEX)

    def test_unknown_value_leaves_only_the_track(self):
        image = create_provider_icon([None, 0, None, None])

        self.assertEqual(image.getpixel((40, 7)), self._DARK_TRACK)
        self.assertEqual(image.getpixel((40, 22)), self._DARK_TRACK)

    def test_fill_proportional_to_usage(self):
        image = create_provider_icon([25, None, None, None])

        self.assertEqual(image.getpixel((10, 7)), self._CLAUDE)
        self.assertEqual(image.getpixel((40, 7)), self._DARK_TRACK)

    def test_light_taskbar_track(self):
        image = create_provider_icon([None, None, None, None], light_taskbar=True)

        self.assertEqual(image.getpixel((40, 7)), (199, 198, 195, 255))


if __name__ == '__main__':
    unittest.main()
