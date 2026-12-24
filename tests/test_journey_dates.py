import unittest
from unittest.mock import patch
from koleo.api import arrival_day_label, arrival_day_offset
from koleo.mcp import _compact_connection
from koleo.tui import KoleoTUI


class JourneyDateTests(unittest.TestCase):
    def test_calendar_day_difference_and_missing_values(self):
        dep = '2026-12-31T23:30:00+01:00'
        self.assertEqual(arrival_day_offset(dep, '2027-01-01T01:00:00+01:00'), 1)
        self.assertEqual(arrival_day_label(dep, '2027-01-01T01:00:00+01:00'), 'następny dzień (+1)')
        self.assertEqual(arrival_day_label(dep, '2027-01-02T01:00:00+01:00'), '+2 dni')
        self.assertEqual(arrival_day_label(dep, '2026-12-31T23:45:00+01:00'), '')
        self.assertIsNone(arrival_day_offset(dep, None))
        self.assertIsNone(arrival_day_offset('2026-02-31T12:00', '2026-03-01T12:00'))

    def test_mcp_keeps_iso_timestamps_and_explicit_day_offset(self):
        result = _compact_connection({'departure': '2026-12-31T23:30:00+01:00', 'arrival': '2027-01-01T01:00:00+01:00'})
        self.assertEqual(result['arrival_day_offset'], 1)
        self.assertEqual(result['arrival_formatted'], '01-01-2027 01:00')
        self.assertEqual(result['arrival'], '2027-01-01T01:00:00+01:00')

    def test_results_show_both_dates_and_next_day_at_minimum_width(self):
        tui = KoleoTUI.__new__(KoleoTUI)
        tui.w, tui.h = 48, 16
        tui.search_meta, tui.search_sort = {}, 'time'
        tui.results = [{'departure': '2026-12-31T23:30:00+01:00', 'arrival': '2027-01-01T01:00:00+01:00', 'duration': 90}]
        tui.selected_idx, tui.scroll = 0, 0
        tui.zones = []
        drawn = []
        tui.put = lambda y, x, text, attr=0: drawn.append((y, text))
        tui.button = lambda *a, **k: 0
        with patch('koleo.tui.cp', return_value=0):
            tui.draw_results()
        self.assertTrue(any('31-12-2026 23:30' in text and '01-01-2027 01:00' in text for _, text in drawn))
        self.assertTrue(any('następny dzień (+1)' in text for _, text in drawn))
        self.assertEqual(len([z for z in tui.zones if z.action == 'open_reserve']), 2)

if __name__ == '__main__':
    unittest.main()
