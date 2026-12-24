# Koleo — Unified TUI & MCP

Zero-dependency Python 3.9+ client for the reverse-engineered `koleo.pl` v2 API, unified into a single shared package powering both a full-screen curses TUI and a spec-compliant MCP server.

## Structure

- **`koleo/api.py`** — Shared `KoleoClient`, token & last-search persistence, station search, full-day connection search with parallel price fetching, tariffs, seat types, reservations, BLIK payments, orders, ticket PDF downloads, passengers, discounts, and payment methods.
- **`koleo/tui.py`** (`python3 koleo_tui.py`) — Full-screen Polish curses TUI with mouse & keyboard support, live station autocomplete, background API worker threads, reservation & seat selection, BLIK payment polling, orders, PDF download, passengers, discounts, payment methods, and login/logout.
- **`koleo/mcp.py`** (`python3 koleo_mcp.py`) — Spec-compliant MCP server (JSON-RPC 2.0 over stdio, protocol `2024-11-05`) with `initialize`, `ping`, `notifications/initialized`, `tools/list`, and `tools/call`.

## Quick start

```bash
chmod +x koleo_tui.py koleo_mcp.py
python3 koleo_tui.py    # Full-screen TUI (mouse + keyboard)
python3 koleo_mcp.py    # MCP server over stdio
```

Requires only the Python standard library (`urllib`, `curses`, `json`, `threading`).

## TUI shortcuts

- `1`–`7` — Switch tabs: Szukaj, Wyniki, Zamówienia, Pasażerowie, Zniżki, Płatności, Konto
- `↑` / `↓` / `Tab` — Navigate fields and lists
- `Enter` — Edit field, confirm button, or open selected row
- `Space` — Toggle checkboxes (direct only, passenger selection)
- `s` — Toggle sort (time / price) on results
- `r` — Refresh current view
- `Esc` — Cancel editing, close autocomplete, or go back
- `?` — Help overlay
- `q` — Quit (when not editing a text field)
- Mouse — Click tabs, fields, autocomplete items, buttons, and table rows

## MCP tools

- **Auth:** `koleo_status`, `koleo_login`, `koleo_logout`
- **Search:** `koleo_stations`, `koleo_search`, `koleo_price`, `koleo_tariffs`, `koleo_travel_options`, `koleo_quote`, `koleo_seat_types`, `koleo_seats`, `koleo_seat_map`
- **Booking & payment:** `koleo_reserve`, `koleo_payment_options`, `koleo_pay` (BLIK), `koleo_pay_wallet`, `koleo_card_payment_link`, `koleo_payment_status`
- **Orders & Tickets:** `koleo_orders`, `koleo_order`, `koleo_ticket_pdf`
- **Account:** `koleo_passengers`, `koleo_add_passenger`, `koleo_select_passenger`, `koleo_deselect_passenger`, `koleo_discounts`, `koleo_payment_methods`

### Example MCP client configuration

```json
{
  "mcpServers": {
    "koleo": {
      "command": "python3",
      "args": ["/absolute/path/to/koleo-cli/koleo_mcp.py"]
    }
  }
}
```

You can also pass `KOLEO_USER` and `KOLEO_PASS` via `env` for `koleo_login` when no token is saved yet.

## Shared state & limitations

- Token is shared between TUI and MCP at `~/.koleo-cli-token.json` (permissions `0600`).
- Last search cache is stored at `~/.koleo-last-search.json`.
- Unpaid reservations expire after ~15 minutes.
- BLIK requires a 6-digit code from your banking app.
- Seat/place types are only available on supported connections (e.g. InterCity).
- Downloading a ticket PDF requires a paid order.

## Seat maps

In the reservation screen, select a train/place type under **Typ**, then open **Lista miejsc**. Use up/down to move, Enter or Space to select free seats, `w` to switch carriages, and Esc to return. You can select multiple seats across carriages for that train. The list shows class, position and compartment or row when those details are available; missing information is marked unknown. Seats marked blocked or reserved, and seats with missing availability, cannot be selected. Availability is a snapshot and may change before reservation.

For MCP, use the following workflow:

1. Call `koleo_search` to find a connection UUID, then `koleo_seat_types` with that UUID. Its options include the train number, place type ID, supported reservation modes, and preference categories with any conditions supplied by Koleo.
2. Optionally call `koleo_travel_options` for the tariff’s available extras and prices. Call `koleo_seats` with the UUID, `train_nr`, and `place_type_id`. Optionally filter by `carriage_nr` or `free_only`, and use `next_offset` for more results. This returns a timestamped availability snapshot and class, position, row, and compartment where known. Null means unknown; a placement ID is not a readable position label.
3. After the person confirms the trip and seats, call `koleo_reserve` with the UUID and `seat_selection`, for example:

```json
{
  "uuid": "connection-uuid",
  "seat_selection": {
    "train_nr": 61100,
    "place_type_id": 4,
    "seats": [{"carriage_nr": "11", "seat_nr": "35", "special_compartment_type_id": null}]
  }
}
```

Alternatively, use `seat_preference` in `koleo_reserve` with `train_nr`, `place_type_id`, `compartment_type_id` and a `placement_ids` array containing one preference per passenger. Obtain these IDs, restrictions and conditions from `koleo_seat_types`. The capture shows that combinations can be rejected as unavailable; present the API error to the traveler.

Use `koleo_quote` with the UUID, selected `place_types` and extras to estimate the displayed price for the default tariff. Pass the estimate as `displayed_price` to `koleo_reserve` after the traveler reviews it. The quote sums API price components and is not a guaranteed final price; non-default tariffs are not supported by this estimate.

Pass through any special compartment type from `koleo_seats` and check its eligibility conditions. Verify the reservation response, including price and expiry, before payment. Availability can change between listing and reservation. The simplified selection supports one train; multiple-leg seat selections have not been verified. `koleo_seat_map` and the raw reservation fields remain available for advanced clients.

The displayed search price is a base price. Place types and extras may change the final amount; the API may reject a stale or mismatched displayed price. Confirm the price returned by the reservation before paying.

## Payment workflow

In the TUI, the reservation screen estimates the total from the base fare, selected place type and available extras. It refreshes those prices before submitting; if the total changes, review the new amount and confirm again. The reservation response is the authoritative price. On the payment screen, choose BLIK, the KOLEO wallet when offered and funded, or card. Card opens Koleo’s order summary in a browser for the traveler to complete payment.

For MCP, inspect the `price`, expiry and `payment_methods` returned by `koleo_reserve`, or call `koleo_payment_options` with the payment ID and order/reservation ID. After the traveler explicitly approves the amount and method, use `koleo_pay_wallet` for the KOLEO wallet or `koleo_pay` with the BLIK code supplied by the traveler. The traveler confirms BLIK in their bank app. Check `koleo_payment_status` for confirmation and check status before retrying an uncertain payment. For card payment, `koleo_card_payment_link` provides the order summary URL; the traveler enters card details and completes payment on Koleo’s website. The MCP and TUI expose only BLIK, card and KOLEO wallet; Koleo’s website may show additional methods. The wallet request shape comes from Koleo's captured frontend; wallet and BLIK payments have not been verified with a live transaction.

## Tests

Run `python3 -m unittest discover -s tests -v`. Tests use simulated API responses and do not create reservations or make payments. The TUI requires a terminal with curses support.
