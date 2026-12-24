import unittest
from unittest.mock import Mock, patch
from koleo.api import KoleoClient, estimate_fare
from koleo.tui import KoleoTUI, Field
from koleo import mcp

OPTIONS = [{'id': 4, 'train_nr': 6108, 'price': 270.08}]
EXTRAS = [{'type': 'dogs', 'is_purchasable': True, 'values': [{'id': 0, 'price': '0.0'}, {'id': 2, 'price': '23.8'}]}, {'type': 'luggage', 'is_purchasable': True, 'values': [{'id': 0, 'price': '0.0'}, {'id': 2, 'price': '23.8'}]}]


def make_tui():
    t = KoleoTUI.__new__(KoleoTUI)
    t.client = Mock()
    t.client.token = 'token'
    t.client.resolve_connection_id.return_value = 10
    t.client.tariffs.return_value = [2211]
    t.client.connection_price.return_value = '117.92'
    t.client.seat_types.return_value = []
    t.client.flatten_seat_types.return_value = OPTIONS
    t.client.travel_options.return_value = {'extras': EXTRAS}
    t.client.reserve.return_value = {'payment_id': 123, 'price': '435.60'}
    t.res_conn = {'uuid': 'u'}
    t.screen = 'reserve'
    t.res_loading = False
    t.res_price = '117.92'
    t.res_tariffs = [2211]
    t.res_seats = OPTIONS
    t.res_extras = EXTRAS
    t.res_seat_idx = 0
    t.map_selected, t.map_option = [], None
    t.res_bikes, t.res_dogs, t.res_luggage = 0, 2, 2
    t.pay_blik_field = Field('blik', 'BLIK')
    t.set_status = Mock()
    t.run_bg = lambda label, task, done, on_err=None: done(task())
    return t


class PricingPaymentTests(unittest.TestCase):
    def test_tui_displays_and_submits_full_price(self):
        t = make_tui()
        self.assertEqual(t._reservation_estimate()['estimated_price'], '435.60')
        t.confirm_reserve()
        self.assertEqual(t.client.reserve.call_args.kwargs['displayed_price'], '435.60')
        self.assertEqual(t.screen, 'pay')

    def test_changed_price_requires_second_review(self):
        t = make_tui()
        t.client.connection_price.return_value = '120.00'
        t.confirm_reserve()
        t.client.reserve.assert_not_called()
        self.assertEqual(t._reservation_estimate()['estimated_price'], '437.68')
        self.assertFalse(t.res_loading)
        t.confirm_reserve()
        self.assertEqual(t.client.reserve.call_args.kwargs['displayed_price'], '437.68')

    def test_leaving_reservation_during_refresh_does_not_reserve(self):
        t = make_tui()
        def run_bg(label, task, done, on_err=None):
            value = task()
            t.screen = 'results'
            done(value)
        t.run_bg = run_bg
        t.confirm_reserve()
        t.client.reserve.assert_not_called()
        self.assertFalse(t.res_loading)

    def test_unavailable_extras_are_not_quoted_or_selected(self):
        t = make_tui()
        t._adjust_extra('bikes', wrap=True)
        self.assertEqual(t.res_bikes, 0)
        with self.assertRaises(ValueError):
            estimate_fare('100', OPTIONS, EXTRAS, {'bikes': 1})

    def test_wallet_and_blik_use_captured_request_shapes(self):
        c = KoleoClient(token='test')
        with patch.object(c, '_request', return_value={}) as req:
            c.pay_wallet(123)
            self.assertEqual(req.call_args.args, ('PATCH', 'payments/123'))
            c.pay_blik(123, '123456')
            self.assertEqual(req.call_args.args, ('POST', 'payments/123/blik'))
            self.assertEqual(req.call_args.kwargs['payload'], {'blik_code': '123456'})
            c.payment_order(123, 456)
            self.assertEqual(req.call_args.args, ('GET', 'payments/123/payment_orders/456'))

    def test_wallet_requires_available_funds_in_tui(self):
        t = make_tui()
        t.pay_info = {'price': '435.60', 'payment_methods': [{'payment_method_type': 'koleowallet', 'is_active': True, 'wallet_balance': '435.60', 'service_fee': '0.01'}]}
        self.assertFalse(t._wallet_available())
        t.pay_info['payment_methods'][0]['wallet_balance'] = '435.61'
        self.assertTrue(t._wallet_available())

    def test_mcp_exposes_payment_tools(self):
        tools = {item['name'] for item in mcp.TOOLS}
        self.assertTrue({'koleo_payment_options', 'koleo_pay_wallet', 'koleo_pay', 'koleo_payment_status'} <= tools)

if __name__ == '__main__':
    unittest.main()
