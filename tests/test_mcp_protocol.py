import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from koleo import mcp

ROOT = Path(__file__).resolve().parents[1]


def request(name, arguments):
    return {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}}


class McpProtocolTests(unittest.TestCase):
    def test_bad_arguments_are_rejected_before_dispatch(self):
        cases = [
            ('koleo_reserve', {'uuid': 'u', 'bikes': -1}),
            ('koleo_reserve', {'uuid': 'u', 'bikes': True}),
            ('koleo_search', {'origin': 'A', 'destination': 'B', 'include_prices': 'false'}),
            ('koleo_stations', {'query': 'A', 'limit': 51}),
            ('koleo_seats', {'train_nr': 1, 'place_type_id': 4, 'limit': 0}),
            ('koleo_reserve', {'uuid': 'u', 'seat_selection': {'train_nr': 1, 'place_type_id': 4, 'seats': []}}),
            ('koleo_reserve', {'uuid': 'u', 'unexpected': 'value'}),
        ]
        with patch('koleo.mcp.dispatch_tool') as dispatch:
            for name, args in cases:
                with self.subTest(name=name, args=args):
                    result = mcp.handle_message(request(name, args))
                    self.assertTrue(result['result']['isError'])
            dispatch.assert_not_called()

    def test_invalid_jsonrpc_and_arguments(self):
        self.assertEqual(mcp.handle_message({'id': 1, 'method': 'ping'})['error']['code'], -32600)
        self.assertEqual(mcp.handle_message(request('koleo_stations', []))['error']['code'], -32602)
        self.assertIsNone(mcp.handle_message({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))

    def test_stdio_recovers_from_invalid_json_and_handles_notifications(self):
        inputs = ['not json', json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}), json.dumps({'jsonrpc': '2.0', 'id': 9, 'method': 'ping'})]
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home)
            result = subprocess.run([sys.executable, str(ROOT / 'koleo_mcp.py')], input='\n'.join(inputs)+'\n', text=True, capture_output=True, env=env, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, '')
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0]['error']['code'], -32700)
        self.assertEqual(replies[1]['result'], {})

if __name__ == '__main__':
    unittest.main()
