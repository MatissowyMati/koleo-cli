"""Spec-compliant MCP server (JSON-RPC 2.0 over stdio) for Koleo.

Implements the Model Context Protocol (2024-11-05):
- initialize
- notifications/initialized (and all JSON-RPC notifications: no response)
- ping
- tools/list (with descriptions and JSON Schema inputSchema)
- tools/call (standard content[] + isError response envelope)

Shares the OAuth token at ~/.koleo-cli-token.json with the Koleo TUI.
"""

from __future__ import annotations

import datetime
import json
import os
import sys
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from .api import ApiError, KoleoClient, arrival_day_offset, card_payment_url, describe_seat, estimate_fare, filter_payment_methods, fmt_dt, fmt_dur, fmt_price, train_summary

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "koleo-mcp"


# ---------------------------------------------------------------------------
# Tool definitions (MCP schema)
# ---------------------------------------------------------------------------

def _tool(name: str, description: str, properties: Optional[Dict[str, Any]] = None, required: Optional[List[str]] = None) -> Dict[str, Any]:
    schema: Dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return {"name": name, "description": description, "inputSchema": schema}


TOOLS: List[Dict[str, Any]] = [
    _tool(
        "koleo_status",
        "Check whether the Koleo account is logged in (auto-refreshing or logging in from KOLEO_TOKEN, KOLEO_USER/KOLEO_PASS, or macOS Keychain if available) and optionally verify the token against the API.",
        {"verify": {"type": "boolean", "description": "Call /passengers to verify token validity (default: true)."}},
    ),
    _tool(
        "koleo_login",
        "Authenticate with koleo.pl (supports 2FA) and save the OAuth session to ~/.koleo-cli-token.json (plus macOS Keychain when remember=true). Falls back to KOLEO_USER and KOLEO_PASS environment variables if omitted.",
        {
            "email": {"type": "string", "description": "Koleo account email (optional if KOLEO_USER is set)."},
            "password": {"type": "string", "description": "Koleo account password (optional if KOLEO_PASS is set)."},
            "otp_code": {"type": "string", "description": "Optional 2FA / one-time verification code."},
            "remember": {"type": "boolean", "description": "Save credentials in macOS Keychain so future MCP sessions stay logged in automatically (default: true)."},
        },
    ),
    _tool("koleo_logout", "Clear the saved Koleo OAuth token from disk."),
    _tool(
        "koleo_stations",
        "Search Polish railway stations by name query via Koleo livesearch.",
        {
            "query": {"type": "string", "description": "Station name query (e.g. 'Opole', 'Warszawa Centralna')."},
            "limit": {"type": "integer", "description": "Maximum number of results (default: 10).", "minimum": 1, "maximum": 50},
        },
        required=["query"],
    ),
    _tool(
        "koleo_search",
        "Search train connections between two stations (accepts station names or numeric station IDs). Sweeps the whole day when only YYYY-MM-DD is given.",
        {
            "origin": {"type": ["string", "integer"], "description": "Origin station name or numeric ID."},
            "destination": {"type": ["string", "integer"], "description": "Destination station name or numeric ID."},
            "date": {"type": "string", "description": "Date (YYYY-MM-DD) or datetime (YYYY-MM-DDTHH:MM). Defaults to today."},
            "only_direct": {"type": "boolean", "description": "Return only direct trains (default: false)."},
            "include_prices": {"type": "boolean", "description": "Fetch prices in parallel (default: true)."},
            "sort_by": {"type": "string", "enum": ["time", "price"], "description": "Sort results by departure time or price (default: time)."},
        },
        required=["origin", "destination"],
    ),
    _tool(
        "koleo_price",
        "Get the current ticket price for a connection UUID.",
        {"uuid": {"type": "string", "description": "Connection UUID returned by koleo_search."}},
        required=["uuid"],
    ),
    _tool(
        "koleo_tariffs",
        "Fetch default tariff IDs for a connection_id (or resolve from connection UUID).",
        {
            "connection_id": {"type": "integer", "description": "Concrete connection_id."},
            "uuid": {"type": "string", "description": "Connection UUID (used if connection_id is omitted)."},
        },
    ),
    _tool(
        "koleo_travel_options",
        "Get available extras and their prices for a connection and selected tariffs; availability and prices may change.",
        {"connection_id": {"type": "integer", "description": "Connection ID; alternatively supply uuid."},
         "uuid": {"type": "string", "description": "Connection UUID."},
         "tariff_ids": {"type": "array", "items": {"type": "integer"}, "description": "Selected tariffs; defaults to the connection's main tariff."}},
    ),
    _tool(
        "koleo_seat_types",
        "Fetch selectable seat / place types (e.g. InterCity) for a connection_id or connection UUID.",
        {
            "connection_id": {"type": "integer", "description": "Concrete connection_id."},
            "uuid": {"type": "string", "description": "Connection UUID (used if connection_id is omitted)."},
        },
    ),
    _tool(
        "koleo_seat_map",
        "Fetch train composition, carriage layouts, and current seat availability for a connection, train and place type.",
        {"connection_id": {"type": "integer"}, "uuid": {"type": "string"},
         "train_nr": {"type": ["integer", "string"]}, "place_type_id": {"type": "integer"}},
        required=["train_nr", "place_type_id"],
    ),
    _tool(
        "koleo_seats",
        "List current seats in human-readable form for one train and place type. First call koleo_seat_types to find train_nr and place_type_id. Null attributes are unknown, not inferred; availability is a snapshot.",
        {"connection_id": {"type": "integer", "description": "Concrete connection ID; alternatively supply uuid."},
         "uuid": {"type": "string", "description": "Connection UUID; used if connection_id is omitted."},
         "train_nr": {"type": ["integer", "string"], "description": "Train number from koleo_seat_types."},
         "place_type_id": {"type": "integer", "description": "Seat-map-enabled option ID from koleo_seat_types."},
         "carriage_nr": {"type": ["integer", "string"], "description": "Optional exact carriage number."},
         "free_only": {"type": "boolean", "description": "Only seats explicitly reported FREE; default false."},
         "offset": {"type": "integer", "minimum": 0, "description": "Pagination offset; default 0."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Maximum seats per page; default 50."}},
        required=["train_nr", "place_type_id"],
    ),
    _tool(
        "koleo_quote",
        "Estimate the displayed price for the default tariffs and selected place types and extras using current API prices. This is not a reservation or guaranteed final price; inspect the reservation response before payment.",
        {"uuid": {"type": "string"}, "tariff_ids": {"type": "array", "items": {"type": "integer"}},
         "place_types": {"type": "array", "items": {"type": "object", "properties": {"train_nr": {"type": ["integer", "string"]}, "place_type_id": {"type": "integer"}}, "required": ["train_nr", "place_type_id"], "additionalProperties": False}},
         "bikes": {"type": "integer", "minimum": 0}, "dogs": {"type": "integer", "minimum": 0}, "luggage": {"type": "integer", "minimum": 0}},
        required=["uuid"],
    ),
    _tool(
        "koleo_reserve",
        "Create a ticket reservation (requires login). This changes the account and may hold seats. Confirm the itinerary, passengers, seats and displayed price with the person first. Inspect the returned price and expiry before payment. Availability may change; reservations can fail. Unpaid reservations expire after approximately 15 minutes.",
        {
            "uuid": {"type": "string", "description": "Connection UUID returned by koleo_search."},
            "tariff_ids": {"type": "array", "items": {"type": "integer"}, "description": "Optional explicit tariff IDs."},
            "place_type_ids": {"type": "array", "items": {"type": "integer"}, "description": "Optional seat/place type IDs."},
            "seat_preference": {"type": "object", "description": "Request a compartment type and one placement preference per passenger for one train. Use IDs and eligibility conditions from koleo_seat_types. Cannot be combined with seat_selection or raw place/seat selections.",
                "properties": {"train_nr": {"type": ["integer", "string"]}, "place_type_id": {"type": "integer"}, "compartment_type_id": {"type": "integer"}, "placement_ids": {"type": "array", "minItems": 1, "items": {"type": "integer"}}},
                "required": ["train_nr", "place_type_id", "compartment_type_id", "placement_ids"], "additionalProperties": False},
            "seat_selection": {"type": "object", "description": "Select specific seats on one train. Use seats from koleo_seats; cannot be combined with place_type_ids, place_types or seats_reservations.",
                "properties": {"train_nr": {"type": ["integer", "string"]}, "place_type_id": {"type": "integer"},
                    "seats": {"type": "array", "minItems": 1, "items": {"type": "object", "properties": {
                        "carriage_nr": {"type": ["string", "integer"]}, "seat_nr": {"type": ["string", "integer"]},
                        "special_compartment_type_id": {"type": ["integer", "null"]}},
                        "required": ["carriage_nr", "seat_nr"], "additionalProperties": False}}},
                "required": ["train_nr", "place_type_id", "seats"], "additionalProperties": False},
            "place_types": {"type": "array", "items": {"type": "object"}, "description": "Advanced: raw per-train place type selections."},
            "seats_reservations": {"type": "array", "items": {"type": "object"}, "description": "Per-train seat map selections with train_nr, seats, preference, and used_reservation_mode."},
            "bikes": {"type": "integer", "minimum": 0, "description": "Number of bikes (default: 0)."},
            "dogs": {"type": "integer", "minimum": 0, "description": "Number of dogs (default: 0)."},
            "luggage": {"type": "integer", "minimum": 0, "description": "Number of extra luggage items (default: 0)."},
            "displayed_price": {"type": ["string", "number"], "description": "Optional displayed price override."},
        },
        required=["uuid"],
    ),
    _tool(
        "koleo_pay",
        "Start a BLIK payment only after the traveler approves the amount and supplies the 6-digit code. The traveler must confirm in their bank app. Check payment status afterward (requires login).",
        {
            "payment_id": {"type": ["string", "integer"], "description": "Payment ID from koleo_reserve or koleo_order."},
            "blik_code": {"type": "string", "description": "6-digit BLIK code from the user's banking app."},
            "wait": {"type": "boolean", "description": "Poll payment status until confirmation or timeout (default: false)."},
            "timeout_sec": {"type": "integer", "minimum": 10, "maximum": 300, "description": "Polling timeout in seconds (default: 120)."},
        },
        required=["payment_id", "blik_code"],
    ),
    _tool(
        "koleo_payment_options",
        "Get a reservation’s current price, fees, deadlines and available BLIK, card and KOLEO wallet methods. Ask the traveler to choose and approve a method before paying.",
        {"payment_id": {"type": ["string", "integer"]}, "order_id": {"type": ["string", "integer"], "description": "Order/reservation ID returned by koleo_reserve."}},
        required=["payment_id", "order_id"],
    ),
    _tool(
        "koleo_pay_wallet",
        "Pay a reservation using KOLEO wallet funds. This spends money: use only after the traveler explicitly approves this payment, its amount and method. Check koleo_payment_options first and payment status afterward.",
        {"payment_id": {"type": ["string", "integer"]}}, required=["payment_id"],
    ),
    _tool(
        "koleo_card_payment_link",
        "Return the Koleo order-summary link for the traveler to enter card details and complete payment in their browser. This does not start or confirm payment. Never collect card details in chat.",
        {"order_id": {"type": ["string", "integer"], "description": "Order/reservation ID returned by koleo_reserve."}},
        required=["order_id"],
    ),
    _tool(
        "koleo_payment_status",
        "Check the current status of a Koleo payment (requires login).",
        {"payment_id": {"type": ["string", "integer"], "description": "Payment ID."}},
        required=["payment_id"],
    ),
    _tool("koleo_orders", "List active orders / tickets on the logged-in account."),
    _tool(
        "koleo_order",
        "Fetch detailed information for a specific order ID (requires login).",
        {"order_id": {"type": ["string", "integer"], "description": "Order ID."}},
        required=["order_id"],
    ),
    _tool(
        "koleo_ticket_pdf",
        "Download a paid ticket as a PDF file (requires login).",
        {
            "order_id": {"type": ["string", "integer"], "description": "Order ID."},
            "path": {"type": "string", "description": "Destination file path (default: ~/Desktop/ticket_<order_id>.pdf)."},
        },
        required=["order_id"],
    ),
    _tool("koleo_passengers", "List saved passengers on the logged-in account."),
    _tool(
        "koleo_add_passenger",
        "Add a new passenger to the logged-in account.",
        {
            "first_name": {"type": "string", "description": "Passenger first name."},
            "last_name": {"type": "string", "description": "Passenger last name."},
            "birthday": {"type": "string", "description": "Birthday in YYYY-MM-DD format."},
            "discount_id": {"type": "integer", "description": "Discount ID (e.g. 22 = normal, 11 = student). Default: 22."},
            "is_marked_as_child": {"type": "boolean", "description": "Mark passenger as child (default: false)."},
        },
        required=["first_name", "last_name", "birthday"],
    ),
    _tool(
        "koleo_select_passenger",
        "Select a passenger for ticket purchases.",
        {"passenger_id": {"type": ["string", "integer"], "description": "Passenger ID."}},
        required=["passenger_id"],
    ),
    _tool(
        "koleo_deselect_passenger",
        "Deselect a passenger from ticket purchases.",
        {"passenger_id": {"type": ["string", "integer"], "description": "Passenger ID."}},
        required=["passenger_id"],
    ),
    _tool("koleo_discounts", "List available passenger discounts (requires login)."),
    _tool("koleo_payment_methods", "List the available card provider entries from Koleo (requires login); use koleo_payment_options for a reservation’s supported methods."),
]


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

def _resolve_cid(client: KoleoClient, args: Dict[str, Any]) -> int:
    if args.get("connection_id") is not None:
        return int(args["connection_id"])
    uuid = args.get("uuid")
    if uuid:
        return client.resolve_connection_id(str(uuid))
    raise ValueError("Provide either 'connection_id' or 'uuid'.")


def _compact_connection(c: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "uuid": c.get("uuid"),
        "departure": c.get("departure"),
        "arrival": c.get("arrival"),
        "departure_formatted": fmt_dt(c.get("departure")),
        "arrival_formatted": fmt_dt(c.get("arrival")),
        "arrival_day_offset": arrival_day_offset(c.get("departure"), c.get("arrival")),
        "duration_min": c.get("duration"),
        "duration": fmt_dur(c.get("duration")),
        "changes": c.get("changes"),
        "train": train_summary(c),
        "price": c.get("_price"),
        "price_formatted": fmt_price(c.get("_price")),
    }


def _seat_list(client: KoleoClient, cid: int, args: Dict[str, Any]) -> Dict[str, Any]:
    offset = args.get("offset", 0)
    limit = args.get("limit", 50)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer from 1 to 200")
    if not isinstance(args.get("free_only", False), bool):
        raise ValueError("free_only must be a boolean")
    data = client.seat_map(cid, args["train_nr"], args["place_type_id"])
    availability = data.get("availability") or {}
    by_carriage: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for item in availability.get("seats", []):
        by_carriage.setdefault(str(item.get("carriage_nr")), {})[str(item.get("seat_nr"))] = item
    wanted = str(args["carriage_nr"]) if args.get("carriage_nr") is not None else None
    carriages = []
    seats = []
    for car in (data.get("composition") or {}).get("carriages", []):
        number = str(car.get("number") or "")
        if not car.get("bookable") or not number or (wanted is not None and number != wanted):
            continue
        layout = (data.get("carriage_types") or {}).get(str(car.get("carriage_type_id"))) or {}
        carriages.append({"carriage_nr": number, "position": car.get("position"), "is_default": car.get("is_default"), "layout_available": bool(layout)})
        types = {str(item.get("id")): item for item in layout.get("seat_types", [])}
        known = set()
        for seat in layout.get("seats", []):
            number_seat = str(seat.get("nr"))
            known.add(number_seat)
            status = by_carriage.get(number, {}).get(number_seat, {})
            enriched = dict(seat, availability=status, seat_type=types.get(str(seat.get("seat_type_id")), {}))
            seats.append(_seat_result(number, number_seat, status, describe_seat(enriched)))
        # Preserve availability entries even if the layout omits them.
        for number_seat, status in by_carriage.get(number, {}).items():
            if number_seat not in known:
                seats.append(_seat_result(number, number_seat, status, describe_seat({"availability": status})))
    if wanted is not None and not carriages:
        raise ValueError("The requested carriage is not bookable or is absent from the composition.")
    if args.get("free_only", False):
        seats = [seat for seat in seats if seat["state"] == "FREE"]
    def natural(value: str) -> Any:
        return (0, int(value)) if value.isdigit() else (1, value)
    seats.sort(key=lambda seat: (natural(seat["carriage_nr"]), natural(seat["seat_nr"])))
    total = len(seats)
    return {"connection_id": cid, "train_nr": args["train_nr"], "place_type_id": args["place_type_id"],
            "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "carriages": carriages, "seats": seats[offset:offset + limit],
            "pagination": {"offset": offset, "limit": limit, "total": total,
                           "next_offset": offset + limit if offset + limit < total else None},
            "special_compartment_types": availability.get("special_compartment_types", []),
            "notes": ["Availability is a snapshot, not a reservation.",
                      "Null class, position, row, or compartment means unknown; do not infer them from seat numbers.",
                      "A seat with a special compartment type may have eligibility conditions; check with the operator."]}


def _seat_result(carriage: str, seat: str, status: Dict[str, Any], details: Dict[str, Any]) -> Dict[str, Any]:
    return {"carriage_nr": carriage, "seat_nr": seat, **details,
            "state": status.get("state"),
            "special_compartment_type_id": status.get("special_compartment_type_id"),
            "placement_id": status.get("placement_id")}


def _prepare_seat_selection(args: Dict[str, Any]) -> Dict[str, Any]:
    selection = args.get("seat_selection")
    if selection is None:
        return {}
    if any(args.get(key) is not None for key in ("place_type_ids", "place_types", "seats_reservations")):
        raise ValueError("seat_selection cannot be combined with raw place or seat selections")
    if not isinstance(selection, dict) or not all(k in selection for k in ("train_nr", "place_type_id", "seats")):
        raise ValueError("seat_selection requires train_nr, place_type_id and seats")
    train, place, seats = selection["train_nr"], selection["place_type_id"], selection["seats"]
    if isinstance(train, bool) or not str(train).isdigit() or isinstance(place, bool) or not isinstance(place, int) or place < 1:
        raise ValueError("train_nr and place_type_id must be positive numeric identifiers")
    if not isinstance(seats, list) or not seats:
        raise ValueError("seat_selection.seats must contain at least one seat")
    prepared = []
    seen = set()
    for seat in seats:
        if not isinstance(seat, dict) or seat.get("carriage_nr") is None or seat.get("seat_nr") is None:
            raise ValueError("Each seat requires carriage_nr and seat_nr")
        carriage, number = str(seat["carriage_nr"]).strip(), str(seat["seat_nr"]).strip()
        if not carriage or not number:
            raise ValueError("carriage_nr and seat_nr cannot be empty")
        if (carriage, number) in seen:
            raise ValueError("The same seat cannot be selected twice")
        seen.add((carriage, number))
        special = seat.get("special_compartment_type_id")
        if special is not None and (isinstance(special, bool) or not isinstance(special, int)):
            raise ValueError("special_compartment_type_id must be an integer or null")
        prepared.append({"carriage_nr": carriage, "seat_nr": int(number) if number.isdigit() else number,
                         "special_compartment_type_id": special})
    return {"place_types": [{"train_nr": int(train), "place_type_id": place}],
            "seats_reservations": [{"train_nr": int(train), "seats": prepared, "preference": {},
                                    "used_reservation_mode": "seat_map"}]}


def _prepare_seat_preference(args: Dict[str, Any]) -> Dict[str, Any]:
    pref = args.get("seat_preference")
    if pref is None:
        return _prepare_seat_selection(args)
    if any(args.get(key) is not None for key in ("seat_selection", "place_type_ids", "place_types", "seats_reservations")):
        raise ValueError("seat_preference cannot be combined with other seat or place selections")
    if not isinstance(pref, dict) or not all(k in pref for k in ("train_nr", "place_type_id", "compartment_type_id", "placement_ids")):
        raise ValueError("seat_preference requires train_nr, place_type_id, compartment_type_id and placement_ids")
    train, place, compartment, placements = (pref[k] for k in ("train_nr", "place_type_id", "compartment_type_id", "placement_ids"))
    if isinstance(train, bool) or not str(train).isdigit() or int(train) < 1:
        raise ValueError("train_nr must be a positive numeric identifier")
    if any(isinstance(x, bool) or not isinstance(x, int) or x < 1 for x in (place, compartment)):
        raise ValueError("place_type_id and compartment_type_id must be positive integers")
    if not isinstance(placements, list) or not placements or any(isinstance(x, bool) or not isinstance(x, int) or x < 1 for x in placements):
        raise ValueError("placement_ids must contain a positive integer for each passenger")
    return {"place_types": [{"train_nr": int(train), "place_type_id": place}],
            "seats_reservations": [{"train_nr": int(train), "seats": [],
                "preference": {"compartment_type_id": compartment, "placement_ids": placements},
                "used_reservation_mode": "preferences"}]}


def _quote(client: KoleoClient, args: Dict[str, Any]) -> Dict[str, Any]:
    uuid = str(args["uuid"])
    cid = client.resolve_connection_id(uuid)
    default_tariffs = client.tariffs(cid)
    tariffs = args.get("tariff_ids") if args.get("tariff_ids") is not None else default_tariffs
    if tariffs != default_tariffs:
        raise ValueError("Cannot estimate a non-default tariff with the connection base-price endpoint")
    base = client.connection_price(uuid)
    if base is None:
        raise ValueError("The base price is unavailable.")
    options = client.flatten_seat_types(client.seat_types(cid, tariffs))
    extras = client.travel_options(cid, tariffs).get("extras", [])
    estimate = estimate_fare(base, options, extras, args)
    return {"uuid": uuid, "connection_id": cid, "tariff_ids": tariffs, **estimate}


def _dispatch_tool(name: str, args: Dict[str, Any]) -> Any:
    client = KoleoClient()

    if name == "koleo_status":
        return client.status(verify=bool(args.get("verify", True)))

    if name == "koleo_login":
        email = args.get("email") or os.environ.get("KOLEO_USER") or ""
        password = args.get("password") or os.environ.get("KOLEO_PASS") or ""
        if not email or not password:
            raise ValueError(
                "Missing credentials. Provide 'email' and 'password' or set KOLEO_USER and KOLEO_PASS environment variables."
            )
        return client.login(
            email,
            password,
            otp_code=args.get("otp_code"),
            remember=bool(args.get("remember", True)),
        )

    if name == "koleo_logout":
        return client.logout()

    if name == "koleo_stations":
        limit = int(args.get("limit", 10))
        return {"stations": client.stations(args["query"], limit=limit)}

    if name == "koleo_search":
        conns, meta = client.search_connections(
            origin=args["origin"],
            destination=args["destination"],
            date=args.get("date"),
            only_direct=bool(args.get("only_direct", False)),
            include_prices=bool(args.get("include_prices", True)),
            sort_by=str(args.get("sort_by", "time")),
        )
        return {
            "meta": meta,
            "connections": [_compact_connection(c) for c in conns],
        }

    if name == "koleo_price":
        price = client.connection_price(args["uuid"])
        return {"uuid": args["uuid"], "price": price, "price_formatted": fmt_price(price)}

    if name == "koleo_tariffs":
        cid = _resolve_cid(client, args)
        return {"connection_id": cid, "tariff_ids": client.tariffs(cid)}

    if name == "koleo_travel_options":
        cid = _resolve_cid(client, args)
        return {"connection_id": cid, "options": client.travel_options(cid, args.get("tariff_ids"))}

    if name == "koleo_seat_types":
        cid = _resolve_cid(client, args)
        raw = client.seat_types(cid)
        return {"connection_id": cid, "options": client.flatten_seat_types(raw), "raw": raw}

    if name == "koleo_seat_map":
        return client.seat_map(_resolve_cid(client, args), args["train_nr"], int(args["place_type_id"]))

    if name == "koleo_seats":
        cid = _resolve_cid(client, args)
        return _seat_list(client, cid, args)

    if name == "koleo_quote":
        return _quote(client, args)

    if name == "koleo_reserve":
        prepared = _prepare_seat_preference(args)
        return client.reserve(
            uuid=str(args["uuid"]),
            tariff_ids=args.get("tariff_ids"),
            place_type_ids=args.get("place_type_ids"),
            place_types=prepared.get("place_types", args.get("place_types")),
            seats_reservations=prepared.get("seats_reservations", args.get("seats_reservations")),
            bikes=int(args.get("bikes", 0)),
            dogs=int(args.get("dogs", 0)),
            luggage=int(args.get("luggage", 0)),
            displayed_price=args.get("displayed_price"),
        )

    if name == "koleo_pay":
        pay_res = client.pay_blik(args["payment_id"], args["blik_code"])
        if args.get("wait"):
            timeout_sec = int(args.get("timeout_sec", 120))
            final_status = client.wait_for_payment(args["payment_id"], timeout_sec=timeout_sec)
            return {"blik_response": pay_res, "payment_status": final_status}
        return {"blik_response": pay_res}

    if name == "koleo_payment_options":
        return client.payment_order(args["payment_id"], args["order_id"])

    if name == "koleo_pay_wallet":
        result = client.pay_wallet(args["payment_id"])
        return {"wallet_response": result, "note": "Payment was initiated; check koleo_payment_status for confirmation."}

    if name == "koleo_card_payment_link":
        return {"url": card_payment_url(args["order_id"]), "payment_started": False,
                "instructions": "Open the order in Koleo, sign in if necessary, select card, and complete payment there. Then check payment status."}

    if name == "koleo_payment_status":
        return client.payment_status(args["payment_id"])

    if name == "koleo_orders":
        return {"orders": client.orders()}

    if name == "koleo_order":
        return client.order(args["order_id"])

    if name == "koleo_ticket_pdf":
        saved = client.download_ticket_pdf(args["order_id"], args.get("path"))
        return {"saved_to": saved}

    if name == "koleo_passengers":
        return {"passengers": client.passengers()}

    if name == "koleo_add_passenger":
        return client.add_passenger(
            first_name=args["first_name"],
            last_name=args["last_name"],
            birthday=args["birthday"],
            discount_id=int(args.get("discount_id", 22)),
            is_marked_as_child=1 if args.get("is_marked_as_child") else 0,
        )

    if name == "koleo_select_passenger":
        return client.set_passenger_selected(args["passenger_id"], True)

    if name == "koleo_deselect_passenger":
        return client.set_passenger_selected(args["passenger_id"], False)

    if name == "koleo_discounts":
        return {"discounts": client.discounts()}

    if name == "koleo_payment_methods":
        return {"payment_methods": client.payment_methods()}

    raise KeyError(f"Unknown tool: {name}")


def dispatch_tool(name: str, args: Dict[str, Any]) -> Any:
    return filter_payment_methods(_dispatch_tool(name, args))


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 stdio transport
# ---------------------------------------------------------------------------

def _rpc_ok(msg_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_err(msg_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _write_msg(msg: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _validate_arguments(value: Any, schema: Dict[str, Any], path: str = "arguments") -> None:
    """Validate the subset of JSON Schema used by the published tool definitions."""
    expected = schema.get("type")
    types = expected if isinstance(expected, list) else [expected]
    def matches(kind: str) -> bool:
        return {
            "object": lambda: isinstance(value, dict),
            "array": lambda: isinstance(value, list),
            "string": lambda: isinstance(value, str),
            "integer": lambda: isinstance(value, int) and not isinstance(value, bool),
            "number": lambda: isinstance(value, (int, float)) and not isinstance(value, bool),
            "boolean": lambda: isinstance(value, bool),
            "null": lambda: value is None,
        }.get(kind, lambda: False)()
    if expected is not None and not any(matches(kind) for kind in types):
        raise ValueError(f"{path} has an invalid type")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} has an unsupported value")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"{path} is below the minimum")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"{path} exceeds the maximum")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise ValueError(f"{path} has too few items")
        for index, item in enumerate(value):
            if "items" in schema:
                _validate_arguments(item, schema["items"], f"{path}[{index}]")
    if isinstance(value, dict):
        for name in schema.get("required", []):
            if name not in value:
                raise ValueError(f"{path}.{name} is required")
        properties = schema.get("properties", {})
        for name, item in value.items():
            if name in properties:
                _validate_arguments(item, properties[name], f"{path}.{name}")
            elif schema.get("additionalProperties") is False:
                raise ValueError(f"{path}.{name} is not supported")


def handle_message(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Handle one JSON-RPC 2.0 message. Returns None for notifications."""
    if not isinstance(req, dict):
        return _rpc_err(None, -32600, "Invalid Request")

    has_id = "id" in req
    msg_id = req.get("id")
    if req.get("jsonrpc") != "2.0":
        return _rpc_err(msg_id, -32600, "Invalid Request: expected JSON-RPC 2.0")
    method = req.get("method")
    params = req.get("params") or {}

    if not isinstance(method, str):
        return _rpc_err(msg_id, -32600, "Invalid Request: missing method") if has_id else None

    # Notifications (no id) must never produce a response.
    if not has_id or method.startswith("notifications/"):
        return None

    if method == "initialize":
        # Proactively ensure this MCP session is logged in via saved token,
        # refresh_token, env credentials, or macOS Keychain.
        try:
            KoleoClient().ensure_auth()
        except Exception:
            pass
        # Offer the version this server implements when the client requests another.
        return _rpc_ok(msg_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
        })

    if method == "ping":
        return _rpc_ok(msg_id, {})

    if method == "tools/list":
        return _rpc_ok(msg_id, {"tools": TOOLS})

    if method == "tools/call":
        if not isinstance(params, dict) or not params.get("name"):
            return _rpc_err(msg_id, -32602, "Invalid params: missing tool name")
        tool_name = params["name"]
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return _rpc_err(msg_id, -32602, "Invalid params: arguments must be an object")
        definition = next((tool for tool in TOOLS if tool["name"] == tool_name), None)
        if definition is None:
            return _rpc_err(msg_id, -32602, "Unknown tool")
        try:
            _validate_arguments(arguments, definition["inputSchema"])
            result = dispatch_tool(tool_name, arguments)
            return _rpc_ok(msg_id, {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                "isError": False,
            })
        except KeyError as exc:
            return _rpc_err(msg_id, -32602, str(exc))
        except (ApiError, ValueError) as exc:
            return _rpc_ok(msg_id, {
                "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                "isError": True,
            })
        except Exception as exc:
            return _rpc_ok(msg_id, {
                "content": [{"type": "text", "text": json.dumps({"error": f"Internal error: {exc}"}, ensure_ascii=False)}],
                "isError": True,
            })

    return _rpc_err(msg_id, -32601, f"Method not found: {method}")


def run() -> None:
    """Run the Koleo MCP server over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _write_msg(_rpc_err(None, -32700, f"Parse error: {exc}"))
            continue
        resp = handle_message(req)
        if resp is not None:
            _write_msg(resp)
