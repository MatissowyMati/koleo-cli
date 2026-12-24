import unittest
from unittest.mock import patch
from koleo.api import KoleoClient
from koleo.tui import KoleoTUI


class SeatMapTests(unittest.TestCase):
    def test_nested_options_keep_train_and_leaf(self):
        data = [{"train_nr": 61100, "place_type": {"name": "none", "place_types": [
            {"id": 1, "name": "Siedzące", "place_types": [
                {"id": 4, "name": "Klasa 1", "available": True, "reservation_modes": {"seat_map": True}},
                {"id": 5, "available": False}]}]}}]
        options = KoleoClient(token="").flatten_seat_types(data)
        self.assertEqual([(x["id"], x["train_nr"], x["seat_map"]) for x in options], [(4, 61100, True)])

    def test_fetch_deduplicates_carriage_types(self):
        client = KoleoClient(token="")
        def request(method, path, **kwargs):
            if path.startswith("train_composition"):
                return {"carriages": [{"number": "11", "bookable": True, "carriage_type_id": 126}, {"number": "12", "bookable": True, "carriage_type_id": 126}, {"bookable": False, "carriage_type_id": 61}]}
            if path.startswith("seats_availability"):
                return {"seats": []}
            return {"seats": [{"nr": 35}]}
        with patch.object(client, "_request", side_effect=request) as req:
            data = client.seat_map(123, 61100, 4)
        self.assertEqual(list(data["carriage_types"]), ["126"])
        self.assertEqual(req.call_count, 3)
        with self.assertRaises(ValueError):
            client.seat_map(123, "../bad", 4)

    def test_only_free_seats_can_be_selected(self):
        tui = KoleoTUI.__new__(KoleoTUI)
        tui.map_data = {"composition": {"carriages": [{"number": "11", "bookable": True, "carriage_type_id": 1}]}, "carriage_types": {"1": {"seats": [{"nr": 11, "x": 1, "y": 1}, {"nr": 12, "x": 2, "y": 1}, {"nr": 13, "x": 3, "y": 1}]}}, "availability": {"seats": [{"carriage_nr": "11", "seat_nr": "11", "state": "FREE"}, {"carriage_nr": "11", "seat_nr": "12", "state": "RESERVED"}]}}
        tui.map_car_index = 0
        tui.map_selected = []
        tui.set_status = lambda *args: None
        tui._pick_map_seat(1)
        tui._pick_map_seat(2)
        self.assertEqual(tui.map_selected, [])
        tui._pick_map_seat(0)
        self.assertEqual(tui.map_selected[0]["seat_nr"], 11)
        tui._pick_map_seat(0)
        self.assertEqual(tui.map_selected, [])

    def test_seat_description_uses_only_explicit_metadata(self):
        seat = {"nr": 35, "seat_type": {"key": "ic_first_class_left_expanded"}, "availability": {"placement_id": 7}}
        self.assertEqual(KoleoTUI._seat_description(seat), ("Klasa 1", "Nieznane", "Nieznany"))
        seat["availability"].update({"placement_name": "Okno", "compartment_nr": "3"})
        self.assertEqual(KoleoTUI._seat_description(seat), ("Klasa 1", "Okno", "3"))
        self.assertEqual(KoleoTUI._seat_description({"seat_type": {"key": "ic_second_class_left"}})[0], "Klasa 2")

    def test_seat_list_renders_attributes_and_compact_view(self):
        tui = KoleoTUI.__new__(KoleoTUI)
        tui.map_data = {"composition": {"carriages": [{"number": "11", "bookable": True, "carriage_type_id": 1}]}, "carriage_types": {"1": {"seat_types": [{"id": 23, "key": "ic_first_class_left"}], "seats": [{"nr": 11, "seat_type_id": 23}, {"nr": 12, "seat_type_id": 23}]}}, "availability": {"seats": [{"carriage_nr": "11", "seat_nr": "11", "state": "FREE", "placement_name": "Okno"}, {"carriage_nr": "11", "seat_nr": "12", "state": "RESERVED"}]}}
        tui.map_car_index, tui.map_cursor = 0, 0
        tui.map_selected = []
        tui.map_option = {"train_nr": 61100, "name": "Klasa 1"}
        tui.zones = []
        drawn = []
        tui.put = lambda y, x, text, attr=0: drawn.append((y, x, text))
        with patch("koleo.tui.cp", return_value=0):
            tui.h, tui.w = 24, 110
            tui.draw_seat_map()
            self.assertTrue(any("Klasa 1" in text and "Okno" in text and "Wolne" in text for _, _, text in drawn))
            self.assertTrue(any("Zajęte" in text for _, _, text in drawn))
            drawn.clear()
            tui.zones = []
            tui.h, tui.w = 12, 48
            tui.draw_seat_map()
            self.assertTrue(any("Klasa 1" in text and "Wolne" in text for _, _, text in drawn))
            self.assertTrue(all(y < tui.h - 2 for y, _, _ in drawn))

    def test_reservation_payload_preserves_train_and_seats(self):
        client = KoleoClient(token="token")
        selection = [{"train_nr": 61100, "seats": [{"carriage_nr": "11", "seat_nr": 35, "special_compartment_type_id": None}], "preference": {}, "used_reservation_mode": "seat_map"}]
        with patch.object(client, "resolve_connection_id", return_value=123), patch.object(client, "_request", return_value={}) as req:
            client.reserve("uuid", tariff_ids=[2211], displayed_price=186, place_types=[{"train_nr": 61100, "place_type_id": 4}], seats_reservations=selection)
        payload = req.call_args.kwargs["payload"]
        self.assertEqual(payload["seats_reservations"], selection)
        self.assertEqual(payload["place_types"], [{"train_nr": 61100, "place_type_id": 4}])

if __name__ == "__main__":
    unittest.main()
