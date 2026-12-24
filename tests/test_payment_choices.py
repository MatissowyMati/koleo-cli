import unittest
from unittest.mock import Mock, patch

from koleo import mcp
from koleo.api import KoleoClient, card_payment_url, filter_payment_methods
from koleo.tui import KoleoTUI


class PaymentChoicesTests(unittest.TestCase):
    def test_allowed_methods_filter_nested_responses(self):
        methods = [{'payment_method_type': x} for x in ('blik', 'card', 'koleowallet', 'bank', 'blikoneclick', 'googlepay', 'applepay')]
        filtered = filter_payment_methods({'payment_methods': methods, 'other': {'payment_methods': methods}})
        self.assertEqual([x['payment_method_type'] for x in filtered['payment_methods']], ['blik', 'card', 'koleowallet'])
        self.assertEqual(filtered['other']['payment_methods'], filtered['payment_methods'])
        self.assertEqual(len(methods), 7)

    def test_payment_bank_catalog_returns_only_card_provider(self):
        client = KoleoClient(token='token')
        with patch.object(client, '_request', return_value=[{'id': 1, 'is_card': False}, {'id': 2, 'is_card': True}]):
            self.assertEqual(client.payment_methods(), [{'id': 2, 'is_card': True}])

    def test_mcp_filters_reservation_and_payment_preview(self):
        client = Mock()
        methods = [{'payment_method_type': 'card'}, {'payment_method_type': 'bank'}, {'payment_method_type': 'blik'}]
        client.reserve.return_value = {'payment_methods': methods}
        client.payment_order.return_value = {'payment_methods': methods}
        with patch('koleo.mcp.KoleoClient', return_value=client):
            for result in (mcp.dispatch_tool('koleo_reserve', {'uuid': 'u'}), mcp.dispatch_tool('koleo_payment_options', {'payment_id': 1, 'order_id': 2})):
                self.assertEqual([x['payment_method_type'] for x in result['payment_methods']], ['card', 'blik'])

    def test_card_handoff_is_fixed_koleo_url_without_payment(self):
        self.assertEqual(card_payment_url(42), 'https://koleo.pl/summary/42')
        for value in ('../other', 'https://example.com', 0, True):
            with self.assertRaises(ValueError):
                card_payment_url(value)
        with patch('koleo.mcp.KoleoClient') as client:
            result = mcp.dispatch_tool('koleo_card_payment_link', {'order_id': 42})
            self.assertEqual(result['url'], 'https://koleo.pl/summary/42')
            self.assertFalse(result['payment_started'])
            client.return_value.pay_wallet.assert_not_called()
            client.return_value.pay_blik.assert_not_called()

    def test_tui_card_opens_only_for_offered_unpaid_order(self):
        tui = KoleoTUI.__new__(KoleoTUI)
        tui.pay_polling = False
        tui.pay_info = {'order_id': 42, 'status': 'created', 'payment_methods': [{'payment_method_type': 'card', 'is_active': True}]}
        tui.set_status = Mock()
        with patch('koleo.tui.webbrowser.open', return_value=True) as open_url:
            tui.open_card_payment()
            open_url.assert_called_once_with('https://koleo.pl/summary/42')
            tui.pay_info['status'] = 'paid'
            tui.open_card_payment()
            self.assertEqual(open_url.call_count, 1)

if __name__ == '__main__':
    unittest.main()
