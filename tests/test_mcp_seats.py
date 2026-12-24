import json
import unittest
from unittest.mock import patch
from koleo import mcp


DATA = {
    "composition": {"carriages": [{"position": 1, "number": "11", "bookable": True, "carriage_type_id": 126}, {"number": "", "bookable": False, "carriage_type_id": 61}]},
    "availability": {"seats": [{"carriage_nr": "11", "seat_nr": "11", "state": "FREE", "placement_id": 2}, {"carriage_nr": "11", "seat_nr": "12", "state": "RESERVED"}, {"carriage_nr": "11", "seat_nr": "99", "state": "FREE"}]},
    "carriage_types": {"126": {"seat_types": [{"id": 23, "key": "ic_first_class_left"}], "seats": [{"nr": 11, "seat_type_id": 23}, {"nr": 12, "seat_type_id": 23}, {"nr": 13, "seat_type_id": 23}]}}
}


class FakeClient:
    last = None
    def __init__(self):
        FakeClient.last = self
        self.reserved = None
    def seat_map(self, cid, train, place):
        return DATA
    def reserve(self, **kwargs):
        self.reserved = kwargs
        return {"reservation_id": 10}
    def resolve_connection_id(self, uuid):
        return 123


def call(name, args):
    response = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    return response["result"], json.loads(response["result"]["content"][0]["text"])


class McpSeatTests(unittest.TestCase):
    def test_initialize_negotiates_supported_version(self):
        response = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}})
        self.assertEqual(response["result"]["protocolVersion"], mcp.PROTOCOL_VERSION)

    @patch("koleo.mcp.KoleoClient", FakeClient)
    def test_list_filters_and_paginates_without_inventing_attributes(self):
        envelope, value = call("koleo_seats", {"uuid": "abc", "train_nr": 61100, "place_type_id": 4, "free_only": True, "limit": 1})
        self.assertFalse(envelope["isError"])
        self.assertEqual(value["connection_id"], 123)
        self.assertEqual(value["pagination"], {"offset": 0, "limit": 1, "total": 2, "next_offset": 1})
        seat = value["seats"][0]
        self.assertEqual((seat["seat_nr"], seat["class"], seat["state"]), ("11", 1, "FREE"))
        self.assertIsNone(seat["position"])
        self.assertIsNone(seat["compartment"])
        _, next_page = call("koleo_seats", {"connection_id": 123, "train_nr": 61100, "place_type_id": 4, "free_only": True, "limit": 1, "offset": 1})
        self.assertEqual(next_page["seats"][0]["seat_nr"], "99")
        self.assertIsNone(next_page["seats"][0]["class"])
        self.assertIsNone(next_page["pagination"]["next_offset"])

    @patch("koleo.mcp.KoleoClient", FakeClient)
    def test_easy_reservation_translates_and_validates(self):
        args = {"uuid": "abc", "seat_selection": {"train_nr": 61100, "place_type_id": 4, "seats": [{"carriage_nr": "11", "seat_nr": "35"}]}}
        envelope, value = call("koleo_reserve", args)
        self.assertFalse(envelope["isError"])
        payload = FakeClient.last.reserved
        self.assertEqual(payload["place_types"], [{"train_nr": 61100, "place_type_id": 4}])
        self.assertEqual(payload["seats_reservations"][0]["seats"], [{"carriage_nr": "11", "seat_nr": 35, "special_compartment_type_id": None}])
        args["seat_selection"]["seats"].append({"carriage_nr": 11, "seat_nr": 35})
        envelope, value = call("koleo_reserve", args)
        self.assertTrue(envelope["isError"])
        self.assertIsNone(FakeClient.last.reserved)

    @patch("koleo.mcp.KoleoClient", FakeClient)
    def test_invalid_inputs_are_tool_errors(self):
        for args in ({"connection_id": 1, "train_nr": 2, "place_type_id": 3, "limit": 0}, {"connection_id": 1, "train_nr": 2, "place_type_id": 3, "carriage_nr": "missing"}):
            envelope, _ = call("koleo_seats", args)
            self.assertTrue(envelope["isError"])
        self.assertIn("koleo_seats", [tool["name"] for tool in mcp.TOOLS])

if __name__ == "__main__":
    unittest.main()
