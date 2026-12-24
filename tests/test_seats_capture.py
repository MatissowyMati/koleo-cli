import json
from pathlib import Path
import unittest
from unittest.mock import patch

from koleo.api import KoleoClient
from koleo.mcp import _seat_list, dispatch_tool
from koleo.tui import KoleoTUI

DATA = json.loads((Path(__file__).parent / 'fixtures' / 'seats_capture.json').read_text())


class CapturedSeatTests(unittest.TestCase):
    def test_capture_is_normalized_and_blocked_never_free(self):
        client = KoleoClient(token='')
        with patch.object(client, 'seat_map', return_value=DATA):
            args = {'train_nr': 6100, 'place_type_id': 4, 'carriage_nr': '11', 'limit': 200}
            result = _seat_list(client, 1, args)
            self.assertEqual(len(result['seats']), 54)
            self.assertEqual(sum(s['state'] == 'BLOCKED' for s in result['seats']), 6)
            self.assertTrue(all(s['class'] == 1 for s in result['seats']))
            self.assertTrue(all(s['position'] is None for s in result['seats']))
            free = _seat_list(client, 1, dict(args, free_only=True))
            self.assertEqual(len(free['seats']), 46)
            self.assertTrue(all(s['state'] == 'FREE' for s in free['seats']))

    def test_second_class_seats_with_unknown_availability_stay_unknown(self):
        client = KoleoClient(token='')
        with patch.object(client, 'seat_map', return_value=DATA):
            result = _seat_list(client, 1, {'train_nr': 6100, 'place_type_id': 4, 'carriage_nr': '16', 'limit': 200})
        self.assertEqual(len(result['seats']), 72)
        self.assertTrue(all(s['class'] == 2 and s['state'] is None for s in result['seats']))

    def test_blocked_seat_is_visible_and_cannot_be_selected(self):
        tui = KoleoTUI.__new__(KoleoTUI)
        tui.map_data = DATA
        tui.map_car_index = 0
        tui.map_selected = []
        tui.map_cursor = next(i for i, seat in enumerate(tui._map_seats()) if seat['availability'].get('state') == 'BLOCKED')
        tui.set_status = lambda *a: None
        tui.map_option = {'train_nr': 6100, 'name': 'Klasa 1'}
        tui.h, tui.w, tui.zones = 24, 110, []
        drawn = []
        tui.put = lambda y, x, text, attr=0: drawn.append(text)
        with patch('koleo.tui.cp', return_value=0):
            tui.draw_seat_map()
            self.assertTrue(any('Zablokowane' in text for text in drawn))
        tui._pick_map_seat(tui.map_cursor)
        self.assertEqual(tui.map_selected, [])

    def test_options_post_uses_selected_tariffs(self):
        client = KoleoClient(token='token')
        with patch.object(client, '_request', return_value=DATA['travel_options']) as req:
            result = client.travel_options(123, [2211])
        self.assertEqual(req.call_args.args, ('POST', 'connections/123/options/tariff_ids'))
        self.assertEqual(req.call_args.kwargs['payload'], {'tariff_ids': [2211]})
        self.assertTrue(any(extra['type'] == 'bikes' for extra in result['extras']))
        with patch('koleo.mcp.KoleoClient', return_value=client), patch.object(client, 'travel_options', return_value=result):
            self.assertEqual(dispatch_tool('koleo_travel_options', {'connection_id': 123, 'tariff_ids': [2211]})['options'], result)


if __name__ == '__main__':
    unittest.main()
