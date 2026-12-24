import curses
import unittest
from unittest.mock import Mock, patch
from koleo import mcp
from koleo.tui import KoleoTUI


class CaptureFlowTests(unittest.TestCase):
    def test_preference_payload_matches_successful_capture(self):
        value = mcp._prepare_seat_preference({'seat_preference': {'train_nr': 6108, 'place_type_id': 4, 'compartment_type_id': 2, 'placement_ids': [1, 1]}})
        self.assertEqual(value['place_types'], [{'train_nr': 6108, 'place_type_id': 4}])
        self.assertEqual(value['seats_reservations'], [{'train_nr': 6108, 'seats': [], 'preference': {'compartment_type_id': 2, 'placement_ids': [1, 1]}, 'used_reservation_mode': 'preferences'}])
        with self.assertRaises(ValueError):
            mcp._prepare_seat_preference({'seat_preference': {'train_nr': 6108, 'place_type_id': 4, 'compartment_type_id': 2, 'placement_ids': []}})
        with self.assertRaises(ValueError):
            mcp._prepare_seat_preference({'seat_preference': {}, 'seat_selection': {}})

    def test_quote_capture_and_unavailable_extras(self):
        client = Mock()
        client.resolve_connection_id.return_value = 10
        client.tariffs.return_value = [2211]
        client.connection_price.return_value = '117.92'
        client.seat_types.return_value = []
        client.flatten_seat_types.return_value = [{'train_nr': 6108, 'id': 4, 'price': 270.08}]
        client.travel_options.return_value = {'extras': [{'type': 'dogs', 'is_purchasable': True, 'values': [{'id': 2, 'price': '23.8'}]}, {'type': 'luggage', 'is_purchasable': True, 'values': [{'id': 2, 'price': '23.8'}]}]}
        args = {'uuid': 'u', 'place_types': [{'train_nr': 6108, 'place_type_id': 4}], 'dogs': 2, 'luggage': 2}
        self.assertEqual(mcp._quote(client, args)['estimated_price'], '435.60')
        with self.assertRaises(ValueError):
            mcp._quote(client, dict(args, bikes=2))
        with self.assertRaises(ValueError):
            mcp._quote(client, dict(args, tariff_ids=[999]))

    def test_results_reservation_and_seat_keyboard_navigation(self):
        t = KoleoTUI.__new__(KoleoTUI)
        t.editing = False
        t.screen = 'results'
        t.results = [{}, {}]
        t.selected_idx = 0
        t.open_reserve = Mock()
        t.handle_key(curses.KEY_DOWN)
        self.assertEqual(t.selected_idx, 1)
        t.handle_key('\n')
        t.open_reserve.assert_called_once_with(1)
        t.screen = 'reserve'
        t._reserve_focus_items = lambda: ['seat_map', 'confirm', 'back']
        t._ensure_res_focus = lambda: t.res_focus_key
        t.res_focus_key = 'seat_map'
        t.open_seat_map = Mock()
        t.handle_key('\n')
        t.open_seat_map.assert_called_once()
        t.handle_key(curses.KEY_DOWN)
        self.assertEqual(t.res_focus_key, 'confirm')
        t.screen = 'seat_map'
        t._map_seats = lambda: [{}, {}]
        t._map_carriages = lambda: [{'number': '11'}]
        t.map_cursor = 0
        t.handle_key(curses.KEY_DOWN)
        self.assertEqual(t.map_cursor, 1)
        t._pick_map_seat = Mock()
        t.handle_key(' ')
        t._pick_map_seat.assert_called_once_with(1)

if __name__ == '__main__':
    unittest.main()
