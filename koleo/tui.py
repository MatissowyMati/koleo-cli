"""Polished full-screen curses TUI for Koleo (Polish UI, keyboard + mouse).

Designed for standard macOS Terminal (80x24+) and larger windows:
- Adaptive clickable tab bar (compact labels automatically on narrow terminals)
- Contextual footer hints (different when editing text vs navigating)
- Debounced live station autocomplete rendered cleanly below input fields
- Quick date buttons (Dziś / Jutro / +2d) and origin⇄destination swap
- Scrollable results table with time/price sorting and color-coded prices
- Reservation screen showing selected passengers, price, tariffs, seat types,
  and extras with dynamic keyboard focus and loading guards
- BLIK payment screen with 6-digit validation, live polling timer, and double-submit guard
- Orders list with color-coded statuses, full order-detail keyboard navigation
  (Pobierz PDF / Zapłać BLIK / Wróć)
- Passengers selection toggle & add-passenger form with properly aligned labels
- Real discounts, payment methods, login/logout/session check, and contextual Help
"""

from __future__ import annotations

import curses
import datetime
import locale
import os
import queue
import threading
import time
import webbrowser
from typing import Any, Callable, Dict, List, Optional, Tuple

from .api import (
    ApiError,
    KoleoClient,
    arrival_day_label,
    card_payment_url,
    describe_seat,
    estimate_fare,
    fmt_date_pl,
    fmt_dt,
    fmt_dur,
    fmt_price,
    fmt_time,
    load_last_search,
    load_token_meta,
    parse_date_to_iso,
    train_summary,
    validate_blik,
)

# ---------------------------------------------------------------------------
# Color palette
# ---------------------------------------------------------------------------

class C:
    NORMAL = 1
    HEADER = 2
    TAB = 3
    TAB_ACTIVE = 4
    FOOTER = 5
    OK = 6
    ERR = 7
    WARN = 8
    ACCENT = 9
    BUTTON = 10
    BUTTON_SEL = 11
    ROW_SEL = 12
    DIM = 13
    INPUT = 14
    INPUT_ACTIVE = 15
    BADGE_ON = 16
    BADGE_OFF = 17
    TITLE = 18
    BTN_DISABLED = 19
    SEAT_FREE = 20
    SEAT_OCCUPIED = 21
    SEAT_UNKNOWN = 22
    SEAT_SELECTED = 23
    SEAT_CURSOR = 24
    AISLE = 25


COLOR_DEFS = [
    (C.NORMAL, curses.COLOR_WHITE, -1),
    (C.HEADER, curses.COLOR_WHITE, curses.COLOR_BLUE),
    (C.TAB, curses.COLOR_WHITE, -1),
    (C.TAB_ACTIVE, curses.COLOR_BLACK, curses.COLOR_CYAN),
    (C.FOOTER, curses.COLOR_BLACK, curses.COLOR_WHITE),
    (C.OK, curses.COLOR_GREEN, -1),
    (C.ERR, curses.COLOR_RED, -1),
    (C.WARN, curses.COLOR_YELLOW, -1),
    (C.ACCENT, curses.COLOR_CYAN, -1),
    (C.BUTTON, curses.COLOR_WHITE, curses.COLOR_BLUE),
    (C.BUTTON_SEL, curses.COLOR_BLACK, curses.COLOR_GREEN),
    (C.ROW_SEL, curses.COLOR_BLACK, curses.COLOR_CYAN),
    (C.DIM, curses.COLOR_WHITE, -1),
    (C.INPUT, curses.COLOR_WHITE, -1),
    (C.INPUT_ACTIVE, curses.COLOR_BLACK, curses.COLOR_YELLOW),
    (C.BADGE_ON, curses.COLOR_BLACK, curses.COLOR_GREEN),
    (C.BADGE_OFF, curses.COLOR_WHITE, curses.COLOR_RED),
    (C.TITLE, curses.COLOR_CYAN, -1),
    (C.BTN_DISABLED, curses.COLOR_WHITE, -1),
    (C.SEAT_FREE, curses.COLOR_CYAN, -1),
    (C.SEAT_OCCUPIED, curses.COLOR_RED, -1),
    (C.SEAT_UNKNOWN, curses.COLOR_YELLOW, -1),
    (C.SEAT_SELECTED, curses.COLOR_BLACK, curses.COLOR_GREEN),
    (C.SEAT_CURSOR, curses.COLOR_BLACK, curses.COLOR_CYAN),
    (C.AISLE, curses.COLOR_BLUE, -1),
]

# (screen_key, shortcut_num, full_label, compact_label)
TABS: List[Tuple[str, str, str, str]] = [
    ("search", "1", "Szukaj", "Szuk"),
    ("results", "2", "Wyniki", "Wyn."),
    ("orders", "3", "Zamówienia", "Bilety"),
    ("passengers", "4", "Pasażerowie", "Osoby"),
    ("discounts", "5", "Zniżki", "Ulgi"),
    ("wallet", "6", "Płatności", "Płatn."),
    ("account", "7", "Konto", "Konto"),
]

SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]


def init_colors() -> None:
    if not curses.has_colors():
        return
    curses.start_color()
    curses.use_default_colors()
    for pair_id, fg, bg in COLOR_DEFS:
        try:
            curses.init_pair(pair_id, fg, bg)
        except curses.error:
            pass


def cp(pair_id: int, extra: int = 0) -> int:
    if not curses.has_colors():
        return extra
    return curses.color_pair(pair_id) | extra


def trunc(text: Any, width: int) -> str:
    s = str(text if text is not None else "")
    if width <= 0:
        return ""
    if len(s) <= width:
        return s
    if width == 1:
        return "…"
    return s[: width - 1] + "…"


class Zone:
    """Clickable rectangular screen region."""

    def __init__(self, y: int, x0: int, x1: int, action: str, payload: Any = None):
        self.y = y
        self.x0 = x0
        self.x1 = x1
        self.action = action
        self.payload = payload

    def hit(self, y: int, x: int) -> bool:
        return self.y == y and self.x0 <= x <= self.x1


class Field:
    """Editable text input state."""

    def __init__(
        self,
        key: str,
        label: str,
        value: str = "",
        secret: bool = False,
        numeric: bool = False,
        max_len: int = 120,
    ):
        self.key = key
        self.label = label
        self.value = value
        self.secret = secret
        self.numeric = numeric
        self.max_len = max_len

    def display(self) -> str:
        return ("*" * len(self.value)) if self.secret else self.value


# ---------------------------------------------------------------------------
# Main TUI Application
# ---------------------------------------------------------------------------

class KoleoTUI:
    def __init__(self, scr: Any):
        self.scr = scr
        self.h, self.w = scr.getmaxyx()
        self.running = True
        self.client = KoleoClient()
        self.zones: List[Zone] = []
        self.events: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.busy_count = 0
        self.busy_label = ""
        self.spinner_idx = 0

        # Navigation state
        self.screen = "search"
        self.prev_screen = "search"
        self.status_msg = "Wpisz trasę i naciśnij Szukaj (Enter = edytuj pole, ? = pomoc)"
        self.status_kind = "info"
        self.editing = False
        self.scroll = 0
        self.selected_idx = 0

        # Cached search
        cached_conns, cached_meta = load_last_search()
        self.results: List[Dict[str, Any]] = cached_conns
        self.search_meta: Dict[str, Any] = cached_meta

        # Search form (always start empty — no default stations)
        default_date = fmt_date_pl(datetime.date.today().isoformat())
        self.search_fields: List[Field] = [
            Field("origin", "Skąd", ""),
            Field("dest", "Dokąd", ""),
            Field("date", "Data (DD-MM-YYYY)", default_date, max_len=16),
        ]
        self.search_direct = False
        self.search_sort = "time"
        self.search_focus = 0  # 0..2 fields, 3 direct, 4 sort, 5 search btn
        self.suggestions: List[Dict[str, Any]] = []
        self.suggestion_for: Optional[str] = None
        self.suggestion_idx = 0
        self._suggest_seq = 0
        self._suggest_pending: Optional[Tuple[str, str, float]] = None  # (field_key, query, due_ts)
        self.resolved_origin: Optional[Dict[str, Any]] = None
        self.resolved_dest: Optional[Dict[str, Any]] = None

        # Reservation & seat map state
        self.res_conn: Optional[Dict[str, Any]] = None
        self.res_cid: Optional[int] = None
        self.res_price: Optional[str] = None
        self.res_tariffs: List[int] = []
        self.res_seats: List[Dict[str, Any]] = []
        self.res_seat_idx: Optional[int] = None
        self.res_extras: Optional[List[Dict[str, Any]]] = None
        self.map_data = None
        self.map_car_index = 0
        self.map_cursor = 0
        self.map_selected = []
        self.map_option = None
        self.res_class: int = 2  # legacy display state
        self.res_pref: str = "Dowolne"  # Dowolne / Okno / Korytarz / Środek
        self.res_car: int = 1
        self.res_selected_seat: Optional[int] = None
        self.seat_cursor_row: int = 0
        self.seat_cursor_col: int = 0
        self.res_bikes = 0
        self.res_dogs = 0
        self.res_luggage = 0
        self.res_loading = False
        self.res_focus_key = "confirm"

        # Payment screen state
        self.pay_id: Optional[str] = None
        self.pay_info: Dict[str, Any] = {}
        self.pay_blik_field = Field("blik", "Kod BLIK (6 cyfr)", "", numeric=True, max_len=6)
        self.pay_focus = 0  # 0 blik, 1 submit, 2 refresh, 3 back
        self.pay_polling = False
        self.pay_poll_started = 0.0

        # Orders screen state
        self.orders: List[Dict[str, Any]] = []
        self.orders_loaded = False
        self.order_detail: Optional[Dict[str, Any]] = None
        self.order_detail_focus = 0

        # Passengers screen state
        self.passengers: List[Dict[str, Any]] = []
        self.passengers_loaded = False
        self.pass_adding = False
        self.pass_form = [
            Field("first_name", "Imię", ""),
            Field("last_name", "Nazwisko", ""),
            Field("birthday", "Data ur. (DD-MM-YYYY)", "", max_len=10),
        ]
        self.pass_discount_id: int = 22
        self.pass_dropdown_open = False
        self.pass_dropdown_idx = 0
        self.pass_dropdown_scroll = 0
        self.pass_form_focus = 0

        # Discounts & payment methods / wallet
        self.discounts: List[Dict[str, Any]] = []
        self.discounts_loaded = False
        self.payment_methods: List[Dict[str, Any]] = []
        self.wallet_loaded = False
        self.wallet_focus = 0  # unpaid orders index

        # Account / login form
        meta = load_token_meta()
        self.login_fields = [
            Field("email", "Email", meta.get("email") or ""),
            Field("password", "Hasło", "", secret=True),
            Field("otp", "Kod 2FA (opcj.)", "", max_len=16),
        ]
        self.login_remember = True
        self.login_focus = 0
        self.account_status: Optional[Dict[str, Any]] = None

    # ── Status & background tasks ──────────────────────────────────────────

    def set_status(self, msg: str, kind: str = "info") -> None:
        self.status_msg = msg
        self.status_kind = kind

    def run_bg(
        self,
        label: str,
        fn: Callable[[], Any],
        on_done: Callable[[Any], None],
        on_err: Optional[Callable[[Exception], None]] = None,
    ) -> None:
        self.busy_count += 1
        self.busy_label = label

        def _worker() -> None:
            try:
                result = fn()
                self.events.put(("ok", (on_done, result)))
            except Exception as exc:
                self.events.put(("err", (on_err, exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def drain_events(self) -> None:
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            self.busy_count = max(0, self.busy_count - 1)
            if self.busy_count == 0:
                self.busy_label = ""
            if kind == "ok":
                on_done, result = payload
                try:
                    on_done(result)
                except Exception as exc:
                    self.set_status(str(exc), "err")
            elif kind == "err":
                on_err, exc = payload
                if on_err:
                    on_err(exc)
                else:
                    self.set_status(str(exc), "err")

    def tick_debounce(self) -> None:
        """Fire debounced autocomplete request once idle for 220ms."""
        if not self._suggest_pending:
            return
        field_key, query, due_ts = self._suggest_pending
        if time.monotonic() < due_ts:
            return
        self._suggest_pending = None
        self._suggest_seq += 1
        seq = self._suggest_seq

        def _done(items: List[Dict[str, Any]]) -> None:
            if seq != self._suggest_seq:
                return
            self.suggestions = items
            self.suggestion_for = field_key if items else None
            self.suggestion_idx = 0

        self.run_bg("Stacje…", lambda: self.client.stations(query, limit=6), _done, on_err=lambda _e: None)

    # ── Safe drawing primitives ────────────────────────────────────────────

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        if y < 0 or y >= self.h or x >= self.w:
            return
        if x < 0:
            text = text[-x:]
            x = 0
        max_len = self.w - x
        if y == self.h - 1:
            max_len -= 1
        if max_len <= 0:
            return
        try:
            self.scr.addstr(y, x, trunc(text, max_len), attr)
        except curses.error:
            pass

    def fill_line(self, y: int, attr: int) -> None:
        if y < 0 or y >= self.h:
            return
        width = self.w - (1 if y == self.h - 1 else 0)
        if width <= 0:
            return
        try:
            self.scr.addstr(y, 0, " " * width, attr)
        except curses.error:
            pass

    def add_zone(self, y: int, x0: int, x1: int, action: str, payload: Any = None) -> None:
        if 0 <= y < self.h and x1 >= x0:
            self.zones.append(Zone(y, max(0, x0), min(self.w - 1, x1), action, payload))

    def button(
        self,
        y: int,
        x: int,
        label: str,
        action: str,
        payload: Any = None,
        selected: bool = False,
        disabled: bool = False,
    ) -> int:
        text = f" {label} "
        if disabled:
            attr = cp(C.BTN_DISABLED, curses.A_DIM)
        elif selected:
            attr = cp(C.BUTTON_SEL, curses.A_BOLD)
        else:
            attr = cp(C.BUTTON, curses.A_BOLD)
        self.put(y, x, text, attr)
        if not disabled:
            self.add_zone(y, x, x + len(text) - 1, action, payload)
        return x + len(text)

    def draw_input(
        self,
        y: int,
        x: int,
        label_col_w: int,
        box_w: int,
        field: Field,
        focused: bool,
        editing: bool,
        action: str,
        payload: Any = None,
    ) -> int:
        lbl = f"{field.label}:"
        self.put(y, x, trunc(lbl, label_col_w - 1), cp(C.ACCENT if focused else C.NORMAL, curses.A_BOLD if focused else 0))
        box_x = x + label_col_w
        eff_w = max(10, min(box_w, self.w - box_x - 3))
        raw = field.display()
        if editing and focused:
            raw = raw + "▌"
        text = raw[-eff_w:] if len(raw) > eff_w else raw.ljust(eff_w)
        if focused and editing:
            attr = cp(C.INPUT_ACTIVE, curses.A_BOLD)
        elif focused:
            attr = cp(C.ROW_SEL, curses.A_BOLD)
        else:
            attr = cp(C.INPUT, curses.A_UNDERLINE)
        self.put(y, box_x, text, attr)
        self.add_zone(y, x, box_x + eff_w - 1, action, payload)
        return box_x + eff_w

    # ── Chrome (header, tabs, footer) ──────────────────────────────────────

    def draw_header(self) -> None:
        self.fill_line(0, cp(C.HEADER, curses.A_BOLD))
        title = " ◆ KOLEO "
        self.put(0, 0, title, cp(C.HEADER, curses.A_BOLD))

        if self.busy_count > 0:
            spin = SPINNER_FRAMES[self.spinner_idx % len(SPINNER_FRAMES)]
            busy_txt = f" {spin} {self.busy_label or 'Ładowanie…'}"
            self.put(0, len(title), busy_txt, cp(C.HEADER, curses.A_BOLD))

        if self.client.token:
            badge = " ● ZALOGOWANY "
            badge_attr = cp(C.BADGE_ON, curses.A_BOLD)
        else:
            badge = " ○ GOŚĆ "
            badge_attr = cp(C.BADGE_OFF, curses.A_BOLD)
        bx = max(len(title) + 2, self.w - len(badge) - 1)
        self.put(0, bx, badge, badge_attr)
        self.add_zone(0, bx, bx + len(badge) - 1, "switch_screen", "account")

        # Adaptive tab bar on row 1 (fits cleanly in 80-col Terminal.app)
        self.fill_line(1, cp(C.NORMAL))
        use_compact = self.w < 98
        tx = 1
        for key, num, full_lbl, short_lbl in TABS:
            active = self.screen == key or (self.screen in ("reserve", "pay") and key == "results") or (self.screen == "order_detail" and key == "orders")
            label = short_lbl if use_compact else full_lbl
            text = f" {num}:{label} "
            if tx + len(text) >= self.w - 4:
                break
            attr = cp(C.TAB_ACTIVE, curses.A_BOLD) if active else cp(C.TAB, curses.A_DIM)
            self.put(1, tx, text, attr)
            self.add_zone(1, tx, tx + len(text) - 1, "switch_screen", key)
            tx += len(text) + (0 if use_compact else 1)

        help_txt = " ? " if use_compact else " ?:Pomoc "
        hx = max(tx + 1, self.w - len(help_txt) - 1)
        if hx > tx:
            attr = cp(C.TAB_ACTIVE, curses.A_BOLD) if self.screen == "help" else cp(C.TAB, curses.A_DIM)
            self.put(1, hx, help_txt, attr)
            self.add_zone(1, hx, hx + len(help_txt) - 1, "switch_screen", "help")

        self.put(2, 0, "─" * max(0, self.w), cp(C.DIM, curses.A_DIM))

    def draw_footer(self) -> None:
        fy = self.h - 2
        self.put(fy, 0, "─" * max(0, self.w), cp(C.DIM, curses.A_DIM))
        self.fill_line(self.h - 1, cp(C.FOOTER))
        color = {
            "ok": C.OK,
            "err": C.ERR,
            "warn": C.WARN,
        }.get(self.status_kind, C.FOOTER)
        msg = f" {self.status_msg}"

        if self.editing:
            hints = " [Enter] OK  [Esc] Anuluj  [Tab] Dalej "
        elif self.screen == "search":
            hints = " [Enter] Edytuj/Wybierz  [Tab] Dalej  [q] Wyjdź "
        elif self.screen == "results":
            hints = " [Enter] Rezerwuj  [s] Sortuj  [r] Odśwież  [q] Wyjdź "
        else:
            hints = " [1-7] Zakładki  [Enter] Wybierz  [Esc] Wróć  [q] Wyjdź "

        if self.w > len(hints) + 28:
            self.put(
                self.h - 1,
                0,
                trunc(msg, self.w - len(hints) - 2),
                cp(color, curses.A_BOLD if self.status_kind in ("ok", "err") else 0),
            )
            self.put(self.h - 1, self.w - len(hints) - 1, hints, cp(C.FOOTER, curses.A_DIM))
        else:
            self.put(self.h - 1, 0, msg, cp(color, curses.A_BOLD if self.status_kind in ("ok", "err") else 0))

    # ── Main draw router ───────────────────────────────────────────────────

    def refresh(self) -> None:
        self.h, self.w = self.scr.getmaxyx()
        self.zones = []
        self.scr.erase()

        if self.h < 12 or self.w < 48:
            self.put(0, 0, "Terminal za mały (min. 48×12).", cp(C.ERR, curses.A_BOLD))
            self.put(1, 0, f"Obecnie: {self.w}×{self.h}", cp(C.DIM))
            self.scr.refresh()
            return

        self.draw_header()
        drawer = {
            "search": self.draw_search,
            "results": self.draw_results,
            "reserve": self.draw_reserve,
            "seat_map": self.draw_seat_map,
            "pay": self.draw_pay,
            "orders": self.draw_orders,
            "order_detail": self.draw_order_detail,
            "passengers": self.draw_passengers,
            "discounts": self.draw_discounts,
            "wallet": self.draw_wallet,
            "account": self.draw_account,
            "help": self.draw_help,
        }.get(self.screen, self.draw_search)
        drawer()
        self.draw_footer()
        self.scr.refresh()

    # ── Screen: Search ─────────────────────────────────────────────────────

    def draw_search(self) -> None:
        y = 3
        self.put(y, 2, "Wyszukiwanie połączeń kolejowych", cp(C.TITLE, curses.A_BOLD))
        y += 2

        label_w = 19  # fits "Data (DD-MM-YYYY):" cleanly
        box_w = max(18, min(38, self.w - 4 - label_w - 14))

        for i, field in enumerate(self.search_fields):
            focused = self.search_focus == i
            end_x = self.draw_input(y, 4, label_w, box_w, field, focused, self.editing, "focus_search_field", i)
            if i == 0 and end_x + 12 < self.w:
                self.button(y, end_x + 2, "⇄ Zamień", "swap_stations")
            elif i == 2 and end_x + 20 < self.w:
                nx = self.button(y, end_x + 2, "Dziś", "set_date_offset", 0)
                nx = self.button(y, nx + 1, "Jutro", "set_date_offset", 1)
                if nx + 6 < self.w:
                    self.button(y, nx + 1, "+2d", "set_date_offset", 2)
            y += 2

        # Inline autocomplete area (never overlaps other fields!)
        if self.suggestions and self.suggestion_for in ("origin", "dest"):
            lbl_for = "Skąd" if self.suggestion_for == "origin" else "Dokąd"
            self.put(y, 4, f"Podpowiedzi dla „{lbl_for}” (↑/↓ Enter, klik, Esc zamknij):", cp(C.ACCENT, curses.A_BOLD))
            y += 1
            s_w = max(24, min(52, self.w - 8))
            for i, st in enumerate(self.suggestions[:6]):
                if y >= self.h - 4:
                    break
                name = st.get("name", "?")
                sel = i == self.suggestion_idx
                prefix = "▸ " if sel else "  "
                line = f"{prefix}{trunc(name, s_w - 3)}".ljust(s_w)
                self.put(y, 4, line, cp(C.ROW_SEL if sel else C.NORMAL, curses.A_BOLD if sel else 0))
                self.add_zone(y, 4, 4 + s_w - 1, "pick_suggestion", i)
                y += 1
            y += 1

        # Options row
        if y < self.h - 4:
            direct_lbl = f"[{'x' if self.search_direct else ' '}] Tylko bezpośrednie"
            self.put(
                y,
                4,
                direct_lbl,
                cp(C.ROW_SEL if self.search_focus == 3 else C.NORMAL, curses.A_BOLD if self.search_focus == 3 else 0),
            )
            self.add_zone(y, 4, 4 + len(direct_lbl) - 1, "toggle_direct")

            sort_lbl = f" Sortuj: {'cena' if self.search_sort == 'price' else 'czas'} "
            sx = min(self.w - len(sort_lbl) - 2, 31)
            if sx > 26:
                self.put(
                    y,
                    sx,
                    sort_lbl,
                    cp(C.ROW_SEL if self.search_focus == 4 else C.ACCENT, curses.A_BOLD if self.search_focus == 4 else 0),
                )
                self.add_zone(y, sx, sx + len(sort_lbl) - 1, "toggle_sort")
            y += 2

        if y < self.h - 3:
            nx = self.button(y, 4, "Szukaj połączeń", "do_search", selected=(self.search_focus == 5))
            if self.results and nx + 24 < self.w:
                self.button(y, nx + 2, f"Wyniki ({len(self.results)})", "switch_screen", "results")
            y += 2

        if self.search_meta and y < self.h - 2:
            o = (self.search_meta.get("origin") or {}).get("name", "—")
            d = (self.search_meta.get("destination") or {}).get("name", "—")
            dt = fmt_date_pl(self.search_meta.get("date"))
            self.put(y, 4, f"Ostatnie: {o} → {d} | {dt} | {len(self.results)} połączeń", cp(C.DIM, curses.A_DIM))

    # ── Screen: Results ────────────────────────────────────────────────────

    def draw_results(self) -> None:
        y = 3
        o = (self.search_meta.get("origin") or {}).get("name", "—")
        d = (self.search_meta.get("destination") or {}).get("name", "—")
        dt = fmt_date_pl(self.search_meta.get("date"))
        sort_btn = f"Sort: {'cena' if self.search_sort == 'price' else 'czas'} [s]"
        title_max = max(20, self.w - len(sort_btn) - 8)
        title = f"Wyniki: {o} → {d} ({dt}) — {len(self.results)}"
        self.put(y, 2, trunc(title, title_max), cp(C.TITLE, curses.A_BOLD))
        bx = self.w - len(sort_btn) - 4
        if bx > 24:
            self.button(y, bx, sort_btn, "toggle_sort_results")

        y += 2
        if not self.results:
            self.put(y, 4, "Brak wyników. Wyszukaj połączenie w zakładce 1:Szukaj.", cp(C.WARN))
            self.button(y + 2, 4, "Przejdź do wyszukiwania", "switch_screen", "search", selected=True)
            return

        self.put(y, 2, "    ODJAZD                 PRZYJAZD", cp(C.ACCENT, curses.A_BOLD))
        y += 1
        self.put(y, 2, "─" * max(0, self.w - 4), cp(C.DIM, curses.A_DIM))
        y += 1

        max_rows = max(1, (self.h - y - 3) // 2)
        self.selected_idx = max(0, min(self.selected_idx, len(self.results) - 1))
        if self.selected_idx < self.scroll:
            self.scroll = self.selected_idx
        elif self.selected_idx >= self.scroll + max_rows:
            self.scroll = self.selected_idx - max_rows + 1

        for idx in range(self.scroll, min(len(self.results), self.scroll + max_rows)):
            c = self.results[idx]
            dep = fmt_dt(c.get("departure"))
            arr = fmt_dt(c.get("arrival"))
            day_label = arrival_day_label(c.get("departure"), c.get("arrival"))
            line = f"{idx + 1:>3}  {dep} → {arr}"
            sel = idx == self.selected_idx
            attr = cp(C.ROW_SEL, curses.A_BOLD) if sel else cp(C.NORMAL if idx % 2 == 0 else C.DIM)
            self.put(y, 2, trunc(line, self.w - 4), attr)
            self.add_zone(y, 2, self.w - 3, "open_reserve", idx)
            y += 1
            if y >= self.h - 3:
                break
            day_part = f"{day_label} · " if day_label else ""
            price = fmt_price(c.get("_price"))
            info = f"     {day_part}{fmt_dur(c.get('duration'))} · {train_summary(c)} · {price}"
            self.put(y, 2, trunc(info, self.w - 4), attr)
            self.add_zone(y, 2, self.w - 3, "open_reserve", idx)
            y += 1

        self.put(
            self.h - 3,
            2,
            trunc(f"Pozycje {self.scroll + 1}–{min(len(self.results), self.scroll + max_rows)} z {len(self.results)} · Enter/klik = szczegóły", self.w - 4),
            cp(C.DIM, curses.A_DIM),
        )

    # ── Screen: Reserve ────────────────────────────────────────────────────

    def _reserve_focus_items(self) -> List[str]:
        if not self.client.token:
            return ["login", "back"]
        items: List[str] = []
        if not self.res_loading:
            items.append("seat_map")
            if self.res_seats:
                items.append("seat")
            items.extend(["bikes", "dogs", "luggage", "confirm"])
        items.append("back")
        return items

    def _ensure_res_focus(self) -> str:
        items = self._reserve_focus_items()
        if self.res_focus_key not in items:
            self.res_focus_key = items[0]
        return self.res_focus_key

    def draw_reserve(self) -> None:
        y = 3
        self.put(y, 2, "Rezerwacja połączenia", cp(C.TITLE, curses.A_BOLD))
        y += 2
        if not self.res_conn:
            self.put(y, 4, "Nie wybrano połączenia.", cp(C.WARN))
            self.button(y + 2, 4, "Wróć do wyników", "switch_screen", "results", selected=True)
            return

        c = self.res_conn
        dep = fmt_dt(c.get("departure"))
        arr = fmt_dt(c.get("arrival"))
        day_label = arrival_day_label(c.get("departure"), c.get("arrival"))
        self.put(y, 4, f"Odjazd:   {dep}", cp(C.NORMAL, curses.A_BOLD))
        y += 1
        short_day = "+1 dzień" if day_label == "następny dzień (+1)" else day_label
        self.put(y, 4, f"Przyjazd: {arr}" + (f"  ·  {short_day}" if short_day else ""), cp(C.NORMAL, curses.A_BOLD))
        y += 1
        self.put(y, 4, f"Pociąg:   {train_summary(c)}  ·  {fmt_dur(c.get('duration'))}  ·  przesiadek: {c.get('changes', '—')}")
        y += 2

        focus = self._ensure_res_focus()

        if self.res_loading:
            spin = SPINNER_FRAMES[self.spinner_idx % len(SPINNER_FRAMES)]
            self.put(y, 4, f"{spin} Pobieranie ceny i dostępnych miejsc…", cp(C.WARN, curses.A_BOLD))
            y += 2
        else:
            try:
                estimate = self._reservation_estimate()
                self.put(y, 4, f"Cena:     {fmt_price(estimate['estimated_price'])} (szacowana)", cp(C.OK, curses.A_BOLD))
            except ValueError:
                self.put(y, 4, "Cena:     niedostępna — sprawdź opcje lub odśwież ofertę", cp(C.WARN, curses.A_BOLD))
            y += 1
            if self.client.token:
                sel_p = [f"{p.get('first_name', '')} {p.get('last_name', '')}".strip() for p in self.passengers if p.get("is_selected")]
                if sel_p:
                    p_txt = ", ".join(sel_p)
                    self.put(y, 4, f"Pasażer:  {p_txt}", cp(C.ACCENT))
                elif self.passengers_loaded:
                    self.put(y, 4, "Pasażer:  (brak zaznaczonego — ustaw w 4:Osoby)", cp(C.WARN))
                else:
                    self.put(y, 4, "Pasażer:  (wg ustawień konta — 4:Osoby)", cp(C.DIM))
            y += 2

            # Seat map uses the selected train and place type.
            seat_sum = f"wybrano {len(self.map_selected)}" if self.map_selected else "automatycznie"
            self.button(y, 4, f"Lista miejsc ({seat_sum})", "open_seat_map", selected=(focus == "seat_map"))
            y += 2

            # API seat / place type preference if available
            if self.res_seats:
                if self.res_seat_idx is None:
                    seat_label = "bez wyboru preferencji"
                else:
                    s = self.res_seats[self.res_seat_idx]
                    grp = f"{s['group']} / " if s.get("group") else ""
                    seat_label = f"{grp}{s['name']} ({fmt_price(s.get('price'))})"
                attr = cp(C.ROW_SEL if focus == "seat" else C.ACCENT, curses.A_BOLD if focus == "seat" else 0)
                self.put(y, 4, f"Typ:      < {seat_label} >", attr)
                self.add_zone(y, 4, min(self.w - 3, 72), "cycle_seat")
                y += 2

            # Extras (0..3 cycle on click/Enter, ←/→ adjust)
            ex = 4
            for key, label, val, act in [
                ("bikes", "Rowery", self.res_bikes, "inc_bikes"),
                ("dogs", "Psy", self.res_dogs, "inc_dogs"),
                ("luggage", "Bagaż", self.res_luggage, "inc_luggage"),
            ]:
                foc = focus == key
                txt = f" {label}: {val} "
                self.put(y, ex, txt, cp(C.ROW_SEL if foc else C.NORMAL, curses.A_BOLD if foc else 0))
                self.add_zone(y, ex, ex + len(txt) - 1, act)
                ex += len(txt) + 3
            y += 2

        if not self.client.token:
            self.put(y, 4, "Musisz się zalogować, aby utworzyć rezerwację.", cp(C.ERR, curses.A_BOLD))
            y += 2
            nx = self.button(y, 4, "Zaloguj się", "switch_screen", "account", selected=(focus == "login"))
            self.button(y, nx + 2, "Wróć", "switch_screen", "results", selected=(focus == "back"))
            return

        nx = self.button(
            y,
            4,
            "Potwierdź rezerwację",
            "confirm_reserve",
            selected=(focus == "confirm"),
            disabled=self.res_loading,
        )
        nx = self.button(y, nx + 2, "Wróć", "switch_screen", "results", selected=(focus == "back"))
        if not self.res_loading and nx + 18 < self.w:
            self.button(y, nx + 2, "Pasażerowie", "switch_screen", "passengers")

    # ── Screen: Seat map ───────────────────────────────────────────────────

    def _map_carriages(self) -> List[Dict[str, Any]]:
        return [c for c in (self.map_data or {}).get("composition", {}).get("carriages", []) if c.get("bookable") and c.get("number")]

    def _map_seats(self) -> List[Dict[str, Any]]:
        cars = self._map_carriages()
        if not cars:
            return []
        car = cars[self.map_car_index % len(cars)]
        layout = (self.map_data or {}).get("carriage_types", {}).get(str(car.get("carriage_type_id")), {})
        available = {str(s.get("seat_nr")): s for s in self.map_data.get("availability", {}).get("seats", []) if str(s.get("carriage_nr")) == str(car["number"])}
        seat_types = {str(item.get("id")): item for item in layout.get("seat_types", [])}
        seats = [dict(seat, availability=available.get(str(seat.get("nr")), {}),
                      seat_type=seat_types.get(str(seat.get("seat_type_id")), {}))
                 for seat in layout.get("seats", [])]
        def number_key(seat: Dict[str, Any]) -> Tuple[int, Any]:
            value = str(seat.get("nr", ""))
            return (0, int(value)) if value.isdigit() else (1, value)
        return sorted(seats, key=number_key)

    def open_seat_map(self) -> None:
        if self.res_seat_idx is None or not self.res_seats:
            self.set_status("Wybierz najpierw typ miejsca z listy Typ.", "warn")
            return
        option = self.res_seats[self.res_seat_idx]
        if not option.get("seat_map") or option.get("train_nr") is None:
            self.set_status("Lista miejsc nie jest dostępna dla tego typu.", "warn")
            return
        cid = self.res_cid
        if cid is None:
            return
        self.screen = "seat_map"
        self.map_data = None
        if self.map_option != option:
            self.map_selected = []
        self.map_option = dict(option)
        self.map_cursor = 0
        self.map_car_index = 0
        def done(data: Dict[str, Any]) -> None:
            if self.map_option == option and self.res_cid == cid:
                self.map_data = data
                self.set_status("Wybierz wolne miejsca; dostępność może się zmienić.", "info")
        def error(exc: Exception) -> None:
            self.set_status(f"Nie udało się pobrać miejsc: {exc}", "err")
        self.run_bg("Pobieranie miejsc…", lambda: self.client.seat_map(cid, option["train_nr"], option["id"]), done, on_err=error)

    def _pick_map_seat(self, index: int) -> None:
        seats, cars = self._map_seats(), self._map_carriages()
        if not seats or not cars or not 0 <= index < len(seats):
            return
        self.map_cursor = index
        seat = seats[index]
        avail = seat["availability"]
        if avail.get("state") != "FREE":
            self.set_status("To miejsce nie jest dostępne.", "warn")
            return
        item = {"carriage_nr": str(cars[self.map_car_index]["number"]), "seat_nr": seat["nr"], "special_compartment_type_id": avail.get("special_compartment_type_id")}
        if item in self.map_selected:
            self.map_selected.remove(item)
        else:
            self.map_selected.append(item)
        self.map_cursor = index

    @staticmethod
    def _seat_description(seat: Dict[str, Any]) -> Tuple[str, str, str]:
        """Use explicit seat attributes; never infer a compartment from the seat number."""
        details = describe_seat(seat)
        seat_class = details["class"]
        location = details["compartment"] if details["compartment"] is not None else details["row"]
        return (f"Klasa {seat_class}" if seat_class is not None else "Nieznana",
                str(details["position"] or "Nieznane"), str(location if location is not None else "Nieznany"))

    def draw_seat_map(self) -> None:
        self.put(3, 2, "LISTA MIEJSC", cp(C.TITLE, curses.A_BOLD))
        cars = self._map_carriages()
        if not cars:
            self.put(5, 2, "Brak listy wagonów lub trwa pobieranie.", cp(C.WARN))
            return
        self.map_car_index %= len(cars)
        car = cars[self.map_car_index]
        seats = self._map_seats()
        self.map_cursor = min(self.map_cursor, max(0, len(seats) - 1))
        self.put(5, 2, trunc(f"Pociąg {self.map_option['train_nr']}  ·  Wagon {car['number']}  ·  {self.map_option['name']}  ·  [w] zmień wagon", self.w - 4), cp(C.ACCENT, curses.A_BOLD))
        if not seats:
            self.put(7, 2, "Brak miejsc dla tego wagonu.", cp(C.WARN))
            return
        # On narrow terminals each seat gets two lines, keeping all fields readable.
        wide = self.w >= 95
        row_height = 1 if wide else 2
        list_top = 8
        footer = self.h - (2 if self.h < 16 else 4)
        capacity = max(1, (footer - list_top) // row_height)
        start = (self.map_cursor // capacity) * capacity
        if wide:
            self.put(7, 2, "    MIEJSCE    KLASA         POŁOŻENIE       PRZEDZIAŁ/RZĄD   DOSTĘPNOŚĆ", cp(C.DIM, curses.A_BOLD))
        else:
            self.put(7, 2, "    MIEJSCE · KLASA · DOSTĘPNOŚĆ", cp(C.DIM, curses.A_BOLD))
        for idx in range(start, min(start + capacity, len(seats))):
            seat = seats[idx]
            state = (seat.get("availability") or {}).get("state")
            chosen = any(str(item["carriage_nr"]) == str(car["number"]) and str(item["seat_nr"]) == str(seat["nr"]) for item in self.map_selected)
            seat_class, placement, compartment = self._seat_description(seat)
            status = {"FREE": "Wolne", "RESERVED": "Zajęte", "BLOCKED": "Zablokowane"}.get(state, "Brak danych")
            mark = "✓" if chosen else " "
            y = list_top + (idx - start) * row_height
            if wide:
                line = f" {mark}  {str(seat['nr']):<10} {trunc(seat_class, 13):<13} {trunc(placement, 16):<16} {trunc(compartment, 15):<15} {status}"
            else:
                line = f" {mark}  {seat['nr']}  ·  {seat_class}  ·  {status}"
            attr = cp(C.ROW_SEL if idx == self.map_cursor else (C.OK if chosen else (C.NORMAL if state == "FREE" else C.DIM)), curses.A_BOLD if idx == self.map_cursor else 0)
            self.put(y, 2, trunc(line, self.w - 4), attr)
            self.add_zone(y, 2, self.w - 3, "pick_map_seat", idx)
            if not wide and y + 1 < footer:
                detail = f"     Położenie: {placement}  ·  Przedział/rząd: {compartment}"
                self.put(y + 1, 2, trunc(detail, self.w - 4), cp(C.DIM))
                self.add_zone(y + 1, 2, self.w - 3, "pick_map_seat", idx)
        if self.h >= 16:
            self.put(self.h - 4, 2, trunc(f"{self.map_cursor + 1}/{len(seats)}  ·  Wybrano: {len(self.map_selected)}  ·  Dostępność może się zmienić", self.w - 4), cp(C.DIM))
            self.put(self.h - 3, 2, trunc("↑/↓ ruch  ·  Enter/Spacja wybierz  ·  w wagon  ·  Esc wróć", self.w - 4), cp(C.DIM))

    # ── Screen: Pay (BLIK) ─────────────────────────────────────────────────

    def draw_pay(self) -> None:
        y = 3
        self.put(y, 2, "Płatność", cp(C.TITLE, curses.A_BOLD))
        y += 2
        if not self.pay_id:
            self.put(y, 4, "Brak aktywnej płatności.", cp(C.WARN))
            self.button(y + 2, 4, "Zamówienia", "switch_screen", "orders", selected=True)
            return

        info = self.pay_info or {}
        st = str(info.get("status", "—")).lower()
        st_color = C.OK if st == "paid" else (C.ERR if st in ("failed", "cancelled", "expired") else C.WARN)
        self.put(y, 4, f"Status:      {st}", cp(st_color, curses.A_BOLD))
        y += 1
        amt = info.get("price") or info.get("sum") or info.get("displayed_price")
        if amt is not None:
            self.put(y, 4, f"Kwota:       {fmt_price(amt)}")
            y += 1
        dl = info.get("payment_deadline")
        if dl:
            self.put(y, 4, f"Termin:      {fmt_dt(dl)}")
            y += 1
        if info.get("summary_info"):
            self.put(y, 4, f"Info:        {info['summary_info']}", cp(C.DIM))
            y += 1
        if info.get("can_be_paid") is False and st != "paid":
            self.put(y, 4, "Uwaga:       Ta płatność nie może być już opłacona (wygasła lub anulowana).", cp(C.ERR))
            y += 1
        y += 1

        if st == "paid":
            self.put(y, 4, "✓ Płatność potwierdzona! Bilet znajdziesz w zakładce Zamówienia.", cp(C.OK, curses.A_BOLD))
            y += 2
            self.button(y, 4, "Otwórz zamówienia", "switch_screen", "orders", selected=True)
            return

        if self.pay_polling:
            spin = SPINNER_FRAMES[self.spinner_idx % len(SPINNER_FRAMES)]
            elapsed = int(max(0, time.monotonic() - self.pay_poll_started)) if self.pay_poll_started else 0
            self.put(y, 4, f"{spin} Oczekiwanie na potwierdzenie w aplikacji bankowej… ({elapsed}s)", cp(C.WARN, curses.A_BOLD))
            y += 2

        self.draw_input(y, 4, 20, 14, self.pay_blik_field, self.pay_focus == 0, self.editing, "focus_pay_blik")
        y += 2
        nx = self.button(y, 4, "Zapłać BLIK", "submit_blik", selected=(self.pay_focus == 1), disabled=self.pay_polling)
        nx = self.button(y, nx + 2, "Odśwież status", "refresh_payment", selected=(self.pay_focus == 2))
        self.button(y, nx + 2, "Zamówienia", "switch_screen", "orders", selected=(self.pay_focus == 3))
        y += 2
        wallet = self._wallet_method()
        balance = wallet.get("wallet_balance") if wallet else None
        self.put(y, 4, f"Konto KOLEO: {fmt_price(balance)}" if balance is not None else "Konto KOLEO: dane niedostępne", cp(C.DIM))
        y += 1
        nx = self.button(y, 4, "Zapłać kontem KOLEO", "submit_wallet", selected=(self.pay_focus == 4), disabled=self.pay_polling or not self._wallet_available())
        if nx + 22 < self.w:
            self.button(y, nx + 2, "Karta w przeglądarce", "open_card_payment", selected=(self.pay_focus == 5), disabled=self.pay_polling or not self._card_available())
        else:
            y += 1
            self.button(y, 4, "Karta w przeglądarce", "open_card_payment", selected=(self.pay_focus == 5), disabled=self.pay_polling or not self._card_available())

    # ── Screen: Orders ─────────────────────────────────────────────────────

    def draw_orders(self) -> None:
        y = 3
        self.put(y, 2, "Aktywne zamówienia i bilety", cp(C.TITLE, curses.A_BOLD))
        self.button(y, max(32, self.w - 13), "Odśwież", "reload_orders")
        y += 2
        if not self.client.token:
            self.put(y, 4, "Zaloguj się, aby zobaczyć swoje zamówienia.", cp(C.WARN))
            self.button(y + 2, 4, "Przejdź do logowania", "switch_screen", "account", selected=True)
            return
        if not self.orders:
            msg = "Ładowanie zamówień…" if self.busy_count else "Brak aktywnych zamówień."
            self.put(y, 4, msg, cp(C.DIM if self.busy_count else C.WARN))
            return

        max_rows = max(1, self.h - y - 3)
        self.selected_idx = max(0, min(self.selected_idx, len(self.orders) - 1))
        if self.selected_idx < self.scroll:
            self.scroll = self.selected_idx
        elif self.selected_idx >= self.scroll + max_rows:
            self.scroll = self.selected_idx - max_rows + 1

        # Fixed: st(16)+2 + status(9)+2 + price(9)+margins(4) = 42
        name_w = max(14, self.w - 42)
        for idx in range(self.scroll, min(len(self.orders), self.scroll + max_rows)):
            o = self.orders[idx]
            name = trunc(o.get("name", "Bez nazwy"), name_w)
            st_dt = fmt_dt(o.get("start_datetime"))
            status = str(o.get("status", "?"))
            price = fmt_price(o.get("price"))
            line = f"{name:<{name_w}}  {st_dt:<16}  {trunc(status, 9):<9}  {price:>9}"
            sel = idx == self.selected_idx
            st_low = status.lower()
            if sel:
                attr = cp(C.ROW_SEL, curses.A_BOLD)
            elif st_low in ("paid", "completed", "active"):
                attr = cp(C.OK)
            elif st_low in ("cancelled", "expired", "failed"):
                attr = cp(C.ERR)
            else:
                attr = cp(C.WARN if st_low in ("unpaid", "created", "pending") else C.NORMAL)
            self.put(y, 2, line, attr)
            self.add_zone(y, 2, self.w - 3, "open_order_detail", idx)
            y += 1
        self.put(self.h - 3, 2, "Enter/klik = szczegóły zamówienia, płatność BLIK lub PDF", cp(C.DIM, curses.A_DIM))

    def _order_detail_actions(self) -> List[str]:
        o = self.order_detail
        if not o:
            return ["back"]
        acts = ["pdf"]
        if o.get("payment_id") and str(o.get("status", "")).lower() not in ("paid", "used", "cancelled"):
            acts.insert(0, "pay")
        acts.append("back")
        return acts

    def draw_order_detail(self) -> None:
        y = 3
        self.put(y, 2, "Szczegóły zamówienia", cp(C.TITLE, curses.A_BOLD))
        y += 2
        o = self.order_detail
        if not o:
            self.put(y, 4, "Ładowanie szczegółów…", cp(C.DIM))
            return
        self.put(y, 4, f"Nazwa:       {o.get('name', '—')}", cp(C.NORMAL, curses.A_BOLD))
        y += 1
        self.put(y, 4, f"Status:      {o.get('status', '—')}")
        y += 1
        self.put(y, 4, f"Cena:        {fmt_price(o.get('price'))}")
        y += 2

        owners = o.get("ticket_owners") or []
        if owners and y < self.h - 5:
            self.put(y, 4, "Pasażerowie:", cp(C.ACCENT, curses.A_BOLD))
            y += 1
            for p in owners:
                if y >= self.h - 5:
                    break
                self.put(y, 6, f"- {p.get('first_name', '')} {p.get('last_name', '')}".strip())
                y += 1
            y += 1

        legs = (o.get("travel_summary") or {}).get("legs") or []
        if legs and y < self.h - 5:
            self.put(y, 4, "Trasy:", cp(C.ACCENT, curses.A_BOLD))
            y += 1
            for leg in legs:
                if y >= self.h - 5:
                    break
                line = f"- {leg.get('train_nr', '')} ({leg.get('train_name', '')}) {leg.get('start_station', '')} → {leg.get('end_station', '')} ({fmt_dur(leg.get('duration'))})"
                self.put(y, 6, line)
                y += 1
            y += 1

        acts = self._order_detail_actions()
        self.order_detail_focus = self.order_detail_focus % len(acts)
        foc_act = acts[self.order_detail_focus]
        bx = 4
        for act in acts:
            if act == "pay":
                bx = self.button(y, bx, "Zapłać BLIK", "open_pay_for_order", o, selected=(foc_act == "pay")) + 2
            elif act == "pdf":
                bx = self.button(y, bx, "Pobierz PDF", "download_pdf", o.get("id"), selected=(foc_act == "pdf")) + 2
            elif act == "back":
                bx = self.button(y, bx, "Wróć", "switch_screen", "orders", selected=(foc_act == "back")) + 2

    # ── Screen: Passengers ─────────────────────────────────────────────────

    def _discount_label(self, discount_id: Any) -> str:
        """Return human-readable label for a discount without raw IDs."""
        for d in self.discounts:
            if str(d.get("id")) == str(discount_id):
                pct = d.get("display_passenger_percentage", 0)
                return f"{d.get('name', '—')} ({pct}%)"
        return "Normalny (0%)" if str(discount_id) == "22" else "Ulga"

    def _discount_choices(self) -> List[Dict[str, Any]]:
        if self.discounts:
            return self.discounts
        # Fallback entries while API list loads
        return [
            {"id": 22, "name": "Normalny (brak ulgi)", "display_passenger_percentage": 0},
            {"id": 11, "name": "Uczeń / Student", "display_passenger_percentage": 37},
        ]

    def draw_passengers(self) -> None:
        y = 3
        self.put(y, 2, "Pasażerowie", cp(C.TITLE, curses.A_BOLD))
        if self.client.token:
            nx = self.button(y, max(20, self.w - 24), "+ Dodaj", "toggle_add_passenger")
            self.button(y, nx + 2, "Odśwież", "reload_passengers")
        y += 2

        if not self.client.token:
            self.put(y, 4, "Zaloguj się, aby zarządzać pasażerami.", cp(C.WARN))
            self.button(y + 2, 4, "Zaloguj się", "switch_screen", "account", selected=True)
            return

        if self.pass_adding:
            self.put(y, 4, "Nowy pasażer:", cp(C.ACCENT, curses.A_BOLD))
            y += 2
            label_w = 23  # fits "Data ur. (DD-MM-YYYY):" cleanly
            box_w = max(16, min(36, self.w - 4 - label_w - 3))
            for i, f in enumerate(self.pass_form):
                self.draw_input(y, 4, label_w, box_w, f, self.pass_form_focus == i, self.editing, "focus_pass_field", i)
                y += 2

            # Discount dropdown field (focus == 3)
            disc_focused = self.pass_form_focus == 3
            self.put(y, 4, "Ulga:", cp(C.ACCENT if disc_focused else C.NORMAL, curses.A_BOLD if disc_focused else 0))
            dd_x = 4 + label_w
            dd_w = max(20, min(42, self.w - dd_x - 3))
            arrow = "▲" if self.pass_dropdown_open else "▾"
            cur_lbl = self._discount_label(self.pass_discount_id)
            dd_text = f" {trunc(cur_lbl, dd_w - 4)} ".ljust(dd_w - 2) + f"{arrow} "
            dd_attr = cp(C.INPUT_ACTIVE if self.pass_dropdown_open else (C.ROW_SEL if disc_focused else C.INPUT), curses.A_BOLD if (disc_focused or self.pass_dropdown_open) else 0)
            self.put(y, dd_x, dd_text, dd_attr)
            self.add_zone(y, 4, dd_x + len(dd_text) - 1, "toggle_discount_dropdown")
            y += 1

            if self.pass_dropdown_open:
                choices = self._discount_choices()
                max_vis = max(3, min(7, self.h - y - 5))
                self.pass_dropdown_idx = max(0, min(self.pass_dropdown_idx, len(choices) - 1))
                if self.pass_dropdown_idx < self.pass_dropdown_scroll:
                    self.pass_dropdown_scroll = self.pass_dropdown_idx
                elif self.pass_dropdown_idx >= self.pass_dropdown_scroll + max_vis:
                    self.pass_dropdown_scroll = self.pass_dropdown_idx - max_vis + 1

                for idx in range(self.pass_dropdown_scroll, min(len(choices), self.pass_dropdown_scroll + max_vis)):
                    d = choices[idx]
                    pct = d.get("display_passenger_percentage", 0)
                    row_lbl = f"{d.get('name', '—')} ({pct}%)"
                    sel = idx == self.pass_dropdown_idx
                    prefix = "▸ " if sel else "  "
                    line = f"{prefix}{trunc(row_lbl, dd_w - 3)}".ljust(dd_w)
                    self.put(y, dd_x, line, cp(C.ROW_SEL if sel else C.NORMAL, curses.A_BOLD if sel else 0))
                    self.add_zone(y, dd_x, dd_x + dd_w - 1, "pick_discount", idx)
                    y += 1
                if len(choices) > max_vis:
                    self.put(y, dd_x, f"({self.pass_dropdown_scroll + 1}–{min(len(choices), self.pass_dropdown_scroll + max_vis)}/{len(choices)}, ↑/↓ Enter, Esc)", cp(C.DIM, curses.A_DIM))
                    y += 1
            y += 1

            nx = self.button(y, 4, "Zapisz pasażera", "save_passenger", selected=(self.pass_form_focus == 4))
            self.button(y, nx + 2, "Anuluj", "toggle_add_passenger", selected=(self.pass_form_focus == 5))
            return

        if not self.passengers:
            msg = "Ładowanie pasażerów…" if self.busy_count else "Brak zapisanych pasażerów."
            self.put(y, 4, msg, cp(C.DIM if self.busy_count else C.WARN))
            return

        self.selected_idx = max(0, min(self.selected_idx, len(self.passengers) - 1))
        for idx, p in enumerate(self.passengers):
            if y >= self.h - 3:
                break
            mark = "✓" if p.get("is_selected") else " "
            main_tag = " (główny)" if p.get("is_main") else ""
            name = f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
            disc_txt = self._discount_label(p.get("discount_id", "—"))
            line = f"[{mark}] {name}{main_tag} — {disc_txt}"
            sel = idx == self.selected_idx
            attr = cp(C.ROW_SEL, curses.A_BOLD) if sel else (cp(C.OK) if p.get("is_selected") else cp(C.NORMAL))
            self.put(y, 4, line, attr)
            self.add_zone(y, 4, min(self.w - 3, 78), "toggle_passenger", idx)
            y += 1
        self.put(self.h - 3, 2, "Spacja/Enter/klik = zaznacz/odznacz · [+] Dodaj · [r] Odśwież", cp(C.DIM, curses.A_DIM))

    # ── Screen: Discounts ──────────────────────────────────────────────────

    def draw_discounts(self) -> None:
        y = 3
        self.put(y, 2, "Dostępne zniżki", cp(C.TITLE, curses.A_BOLD))
        if self.client.token:
            self.button(y, max(24, self.w - 13), "Odśwież", "reload_discounts")
        y += 2
        if not self.client.token:
            self.put(y, 4, "Zaloguj się, aby pobrać listę zniżek z API.", cp(C.WARN))
            self.button(y + 2, 4, "Zaloguj się", "switch_screen", "account", selected=True)
            return
        if not self.discounts:
            self.put(y, 4, "Ładowanie…" if self.busy_count else "Brak danych.", cp(C.DIM))
            return
        max_rows = max(1, self.h - y - 3)
        self.selected_idx = max(0, min(self.selected_idx, len(self.discounts) - 1))
        if self.selected_idx < self.scroll:
            self.scroll = self.selected_idx
        elif self.selected_idx >= self.scroll + max_rows:
            self.scroll = self.selected_idx - max_rows + 1
        name_w = max(20, self.w - 16)
        for idx in range(self.scroll, min(len(self.discounts), self.scroll + max_rows)):
            d = self.discounts[idx]
            pct = d.get("display_passenger_percentage", 0)
            line = f"{trunc(d.get('name', '—'), name_w):<{name_w}}  {pct:>3}%"
            sel = idx == self.selected_idx
            self.put(y, 4, line, cp(C.ROW_SEL, curses.A_BOLD) if sel else cp(C.NORMAL if idx % 2 == 0 else C.DIM))
            y += 1

    # ── Screen: Wallet / Payments hub ──────────────────────────────────────

    def _unpaid_orders(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for o in self.orders:
            st = str(o.get("status", "")).lower()
            if o.get("payment_id") and st in ("unpaid", "created", "pending", "awaiting_payment", "new"):
                out.append(o)
        return out

    def draw_wallet(self) -> None:
        y = 3
        self.put(y, 2, "Płatności i BLIK", cp(C.TITLE, curses.A_BOLD))
        if self.client.token:
            self.button(y, max(24, self.w - 13), "Odśwież", "reload_wallet")
        y += 2
        if not self.client.token:
            self.put(y, 4, "Zaloguj się, aby opłacać rezerwacje i zobaczyć metody płatności.", cp(C.WARN))
            self.button(y + 2, 4, "Zaloguj się", "switch_screen", "account", selected=True)
            return

        # 1) Unpaid orders quick-pay
        unpaid = self._unpaid_orders()
        self.put(y, 4, f"Do opłacenia ({len(unpaid)}):", cp(C.WARN if unpaid else C.DIM, curses.A_BOLD))
        y += 1
        if unpaid:
            name_w = max(16, self.w - 38)
            for idx, o in enumerate(unpaid[:8]):
                if y >= self.h - 5:
                    break
                foc = self.wallet_focus == idx
                line = f"{trunc(o.get('name', '—'), name_w):<{name_w}}  {fmt_price(o.get('price')):>9}  [Zapłać]"
                self.put(y, 6, line, cp(C.ROW_SEL if foc else C.WARN, curses.A_BOLD if foc else 0))
                self.add_zone(y, 6, min(self.w - 3, 76), "open_pay_for_order", o)
                y += 1
        else:
            self.put(y, 6, "Brak nieopłaconych rezerwacji.", cp(C.DIM, curses.A_DIM))
            y += 1
        y += 1

        # 2) Saved payment methods
        if y < self.h - 3:
            self.put(y, 4, "Dostępne metody kartowe:", cp(C.ACCENT, curses.A_BOLD))
            y += 1
            if not self.payment_methods:
                msg = "Ładowanie…" if self.busy_count else "Brak dostępnej metody kartowej."
                self.put(y, 6, msg, cp(C.DIM))
            else:
                for m in self.payment_methods:
                    if y >= self.h - 3:
                        break
                    kind = "karta"
                    self.put(y, 6, f"• {m.get('name', '—')}  [{kind}]")
                    y += 1
        self.put(self.h - 3, 2, "Enter/klik = otwórz płatność · [r] Odśwież", cp(C.DIM, curses.A_DIM))

    # ── Screen: Account / Login ────────────────────────────────────────────

    def draw_account(self) -> None:
        y = 3
        self.put(y, 2, "Konto Koleo", cp(C.TITLE, curses.A_BOLD))
        y += 2
        if self.client.token:
            meta = load_token_meta()
            self.put(y, 4, "Status:  Zalogowany", cp(C.OK, curses.A_BOLD))
            y += 1
            email = meta.get("email") or (self.account_status or {}).get("email")
            if email:
                self.put(y, 4, f"Email:   {email}")
                y += 1
            src = self.client.auth_source or (self.account_status or {}).get("auth_source") or "token"
            self.put(y, 4, f"Sesja:   {src}", cp(C.DIM))
            y += 1
            exp = meta.get("expires_at")
            if isinstance(exp, (int, float)):
                exp_str = datetime.datetime.fromtimestamp(exp).strftime("%d-%m-%Y %H:%M")
                self.put(y, 4, f"Ważna:   do {exp_str}", cp(C.DIM))
                y += 1
            y += 1
            if self.account_status:
                valid = self.account_status.get("valid")
                msg = (
                    f"Sesja ważna (pasażerów: {self.account_status.get('passenger_count', '?')})"
                    if valid
                    else f"Sesja nieprawidłowa: {self.account_status.get('error', '')}"
                )
                self.put(y, 4, msg, cp(C.OK if valid else C.ERR, curses.A_BOLD))
                y += 2
            nx = self.button(y, 4, "Sprawdź sesję", "check_session", selected=(self.login_focus == 0))
            self.button(y, nx + 2, "Wyloguj", "do_logout", selected=(self.login_focus == 1))
            return

        self.put(y, 4, "Zaloguj się kontem koleo.pl (sesja współdzielona z MCP)", cp(C.DIM))
        y += 2
        for i, f in enumerate(self.login_fields):
            self.draw_input(y, 4, 17, 36, f, self.login_focus == i, self.editing, "focus_login_field", i)
            y += 2
        rem_lbl = f"[{'x' if self.login_remember else ' '}] Zapamiętaj logowanie (Keychain / auto-odświeżanie)"
        self.put(y, 4, rem_lbl, cp(C.ROW_SEL if self.login_focus == 3 else C.NORMAL, curses.A_BOLD if self.login_focus == 3 else 0))
        self.add_zone(y, 4, 4 + len(rem_lbl) - 1, "toggle_login_remember")
        y += 2
        self.button(y, 4, "Zaloguj", "do_login", selected=(self.login_focus == 4))

    # ── Screen: Help ───────────────────────────────────────────────────────

    def draw_help(self) -> None:
        y = 3
        self.put(y, 2, "Pomoc — skróty klawiszowe i mysz", cp(C.TITLE, curses.A_BOLD))
        y += 2
        rows = [
            ("1–7", "Przełącz zakładkę (Szukaj, Wyniki, Zamówienia, Pasażerowie, Zniżki, Płatności, Konto)"),
            ("Tab / S-Tab", "Następne / poprzednie pole lub przycisk"),
            ("↑ / ↓", "Poruszanie się po polach, podpowiedziach i listach"),
            ("← / →", "Zmiana wartości dodatków (rowery / psy / bagaż) na ekranie rezerwacji"),
            ("Enter", "Edytuj pole, zatwierdź przycisk lub otwórz zaznaczony wiersz"),
            ("Spacja", "Przełącz checkbox (bezpośrednie, sortowanie, wybór pasażera)"),
            ("Esc", "Zakończ edycję, zamknij podpowiedzi lub cofnij ekran"),
            ("s", "Na liście wyników: przełącz sortowanie (czas / cena)"),
            ("r", "Odśwież bieżący widok"),
            ("Mysz", "Kliknij zakładkę, pole, przycisk, podpowiedź lub wiersz tabeli"),
            ("?", "Ta pomoc (Esc wraca do poprzedniego ekranu)"),
            ("q", "Wyjdź z aplikacji (gdy nie edytujesz pola)"),
        ]
        for key, desc in rows:
            if y >= self.h - 3:
                break
            self.put(y, 4, f"{key:<12}", cp(C.ACCENT, curses.A_BOLD))
            self.put(y, 17, desc, cp(C.NORMAL))
            y += 1

    # ── Actions ────────────────────────────────────────────────────────────

    def switch_screen(self, screen: str) -> None:
        self.editing = False
        self.suggestions = []
        self.suggestion_for = None
        self._suggest_pending = None
        if screen != self.screen:
            if self.screen != "help":
                self.prev_screen = self.screen
            self.screen = screen
        self.scroll = 0
        self.selected_idx = 0

        if screen == "orders" and self.client.token and not self.orders_loaded:
            self.reload_orders()
        elif screen == "passengers" and self.client.token:
            if not self.passengers_loaded:
                self.reload_passengers()
            if not self.discounts_loaded:
                self.reload_discounts()
        elif screen == "discounts" and self.client.token and not self.discounts_loaded:
            self.reload_discounts()
        elif screen == "wallet" and self.client.token:
            if not self.wallet_loaded:
                self.reload_wallet()
            elif not self.orders_loaded:
                self.reload_orders()

    def queue_autocomplete(self, field_key: str) -> None:
        field = self.search_fields[0 if field_key == "origin" else 1]
        q = field.value.strip()
        if len(q) < 2:
            self._suggest_pending = None
            self.suggestions = []
            self.suggestion_for = None
            return
        self._suggest_pending = (field_key, q, time.monotonic() + 0.22)

    def swap_stations(self) -> None:
        self.search_fields[0].value, self.search_fields[1].value = (
            self.search_fields[1].value,
            self.search_fields[0].value,
        )
        self.resolved_origin, self.resolved_dest = self.resolved_dest, self.resolved_origin
        self.suggestions = []
        self.suggestion_for = None
        self._suggest_pending = None
        self.set_status("Zamieniono stację początkową i docelową.", "info")

    def set_date_offset(self, days: int) -> None:
        self.search_fields[2].value = (datetime.date.today() + datetime.timedelta(days=days)).strftime("%d-%m-%Y")

    def do_search(self) -> None:
        o_text = self.search_fields[0].value.strip()
        d_text = self.search_fields[1].value.strip()
        origin_val: Any = (
            self.resolved_origin["id"]
            if (self.resolved_origin and self.resolved_origin.get("name") == o_text)
            else o_text
        )
        dest_val: Any = (
            self.resolved_dest["id"]
            if (self.resolved_dest and self.resolved_dest.get("name") == d_text)
            else d_text
        )
        raw_date = self.search_fields[2].value.strip() or datetime.date.today().strftime("%d-%m-%Y")
        try:
            date_val = parse_date_to_iso(raw_date)
        except ValueError as exc:
            self.set_status(str(exc), "err")
            return
        self.search_fields[2].value = fmt_date_pl(date_val)
        if not o_text or not d_text:
            self.set_status("Podaj stację początkową i docelową.", "warn")
            return
        self.editing = False
        self.suggestions = []
        self.suggestion_for = None
        self._suggest_pending = None
        self.set_status(f"Szukam połączeń ({fmt_date_pl(date_val)})…", "info")

        def _done(res: Tuple[List[Dict[str, Any]], Dict[str, Any]]) -> None:
            conns, meta = res
            orig = dict(meta.get("origin") or {})
            dest = dict(meta.get("destination") or {})
            if str(orig.get("name", "")).startswith("Stacja #") and o_text:
                orig["name"] = o_text
            if str(dest.get("name", "")).startswith("Stacja #") and d_text:
                dest["name"] = d_text
            meta["origin"] = orig
            meta["destination"] = dest
            self.results = conns
            self.search_meta = meta
            self.resolved_origin = orig
            self.resolved_dest = dest
            self.selected_idx = 0
            self.scroll = 0
            if conns:
                self.screen = "results"
                self.set_status(f"Znaleziono {len(conns)} połączeń.", "ok")
            else:
                self.set_status("Brak połączeń dla podanych kryteriów.", "warn")

        self.run_bg(
            "Szukam połączeń…",
            lambda: self.client.search_connections(
                origin_val,
                dest_val,
                date=date_val,
                only_direct=self.search_direct,
                include_prices=True,
                sort_by=self.search_sort,
            ),
            _done,
        )

    def sort_results(self) -> None:
        if self.search_sort == "price":
            self.results.sort(
                key=lambda c: (
                    float(c.get("_price")) if c.get("_price") is not None else 999999.0,
                    c.get("departure", ""),
                )
            )
        else:
            self.results.sort(key=lambda c: c.get("departure", ""))

    def open_reserve(self, idx: int) -> None:
        if not (0 <= idx < len(self.results)):
            return
        conn = self.results[idx]
        self.res_conn = conn
        self.res_cid = None
        self.res_price = conn.get("_price")
        self.res_tariffs = []
        self.res_seats = []
        self.res_seat_idx = None
        self.res_extras = None
        self.map_data = None
        self.map_selected = []
        self.map_option = None
        self.res_bikes = 0
        self.res_dogs = 0
        self.res_luggage = 0
        self.res_focus_key = "confirm" if self.client.token else "login"
        self.res_loading = True
        self.screen = "reserve"
        uuid = conn.get("uuid")

        if self.client.token and not self.passengers_loaded:
            self.reload_passengers()

        def _fetch() -> Dict[str, Any]:
            cid = self.client.resolve_connection_id(uuid)
            tariffs = self.client.tariffs(cid)
            price = self.client.connection_price(uuid)
            seats = self.client.flatten_seat_types(self.client.seat_types(cid, tariffs))
            extras = self.client.travel_options(cid, tariffs).get("extras", [])
            return {"cid": cid, "tariffs": tariffs, "price": price, "seats": seats, "extras": extras}

        def _done(data: Dict[str, Any]) -> None:
            self.res_cid = data["cid"]
            self.res_tariffs = data["tariffs"]
            self.res_price = data["price"] or self.res_price
            self.res_seats = data["seats"]
            self.res_extras = data["extras"]
            self.res_loading = False
            self.set_status("Sprawdź szczegóły i potwierdź rezerwację.", "info")

        def _err(exc: Exception) -> None:
            self.res_loading = False
            self.set_status(f"Błąd pobierania oferty: {exc}", "err")

        self.run_bg("Oferta…", _fetch, _done, on_err=_err)

    def _reservation_estimate(self) -> Dict[str, Any]:
        if self.res_price is None or self.res_extras is None:
            raise ValueError("Nie udało się pobrać ceny i opcji.")
        choices = []
        if self.res_seat_idx is not None:
            seat = self.res_seats[self.res_seat_idx]
            if seat.get("train_nr") is None:
                raise ValueError("Brak numeru pociągu dla wybranego miejsca.")
            choices.append({"train_nr": seat["train_nr"], "place_type_id": seat["id"]})
        return estimate_fare(self.res_price, self.res_seats, self.res_extras,
                             {"place_types": choices, "bikes": self.res_bikes,
                              "dogs": self.res_dogs, "luggage": self.res_luggage})

    def _adjust_extra(self, kind: str, step: int = 1, wrap: bool = False) -> None:
        extra = next((e for e in (self.res_extras or []) if e.get("type") == kind and e.get("is_purchasable")), None)
        values = [v.get("id") for v in (extra or {}).get("values", []) if isinstance(v.get("id"), int)]
        if not values:
            self.set_status("Ta opcja jest niedostępna.", "warn")
            return
        attr = "res_" + kind
        current = getattr(self, attr)
        idx = values.index(current) if current in values else 0
        idx = (idx + step) % len(values) if wrap else max(0, min(len(values) - 1, idx + step))
        setattr(self, attr, values[idx])

    def confirm_reserve(self) -> None:
        if self.res_loading:
            self.set_status("Poczekaj na załadowanie oferty…", "warn")
            return
        if not self.client.token:
            self.switch_screen("account")
            self.set_status("Najpierw zaloguj się.", "warn")
            return
        if not self.res_conn:
            return
        uuid = self.res_conn.get("uuid")
        place_ids = [self.res_seats[self.res_seat_idx]["id"]] if (self.res_seat_idx is not None and self.res_seats) else []
        seats_res = []
        selected_place_types = None
        if self.res_seat_idx is not None and self.res_seats:
            chosen = self.res_seats[self.res_seat_idx]
            if chosen.get("train_nr") is not None:
                selected_place_types = [{"train_nr": chosen["train_nr"], "place_type_id": chosen["id"]}]
        if self.map_selected and self.map_option:
            seats_res = [{"train_nr": self.map_option["train_nr"], "seats": list(self.map_selected), "preference": {}, "used_reservation_mode": "seat_map"}]
            selected_place_types = [{"train_nr": self.map_option["train_nr"], "place_type_id": self.map_option["id"]}]


        try:
            expected = self._reservation_estimate()["estimated_price"]
        except ValueError as exc:
            self.set_status(f"Nie można obliczyć ceny: {exc}", "err")
            return
        bikes, dogs, luggage = self.res_bikes, self.res_dogs, self.res_luggage
        tariffs = list(self.res_tariffs)
        selected_idx = self.res_seat_idx
        selected_option = self.res_seats[selected_idx] if selected_idx is not None else None
        self.res_loading = True

        def _fetch_fresh() -> Dict[str, Any]:
            cid = self.client.resolve_connection_id(uuid)
            current_tariffs = self.client.tariffs(cid)
            if current_tariffs != tariffs:
                raise ValueError("Zmieniła się taryfa. Wróć do wyników i otwórz ofertę ponownie.")
            base = self.client.connection_price(uuid)
            if base is None:
                raise ValueError("Cena bazowa jest niedostępna.")
            options = self.client.flatten_seat_types(self.client.seat_types(cid, current_tariffs))
            extras = self.client.travel_options(cid, current_tariffs).get("extras", [])
            choices = [{"train_nr": selected_option["train_nr"], "place_type_id": selected_option["id"]}] if selected_option else []
            price = estimate_fare(base, options, extras, {"place_types": choices, "bikes": bikes, "dogs": dogs, "luggage": luggage})["estimated_price"]
            return {"price": price, "base": base, "options": options, "extras": extras}

        def _verified(data: Dict[str, Any]) -> None:
            if self.screen != "reserve" or not self.res_conn or self.res_conn.get("uuid") != uuid:
                self.res_loading = False
                return
            from decimal import Decimal
            if Decimal(data["price"]) != Decimal(expected):
                self.res_price = data["base"]
                self.res_extras = data["extras"]
                if selected_option is not None:
                    self.res_seat_idx = next((i for i, item in enumerate(data["options"]) if item.get("id") == selected_option.get("id") and item.get("train_nr") == selected_option.get("train_nr")), None)
                self.res_seats = data["options"]
                self.res_loading = False
                self.set_status("Cena się zmieniła. Sprawdź ją i potwierdź ponownie.", "warn")
                return
            def _done(res: Dict[str, Any]) -> None:
                self.res_loading = False
                self.pay_id = str(res.get("payment_id", ""))
                self.pay_info = res
                self.pay_blik_field.value = ""
                self.pay_focus = 0
                self.pay_polling = False
                self.orders_loaded = False
                self.screen = "pay"
                self.set_status("Rezerwacja utworzona! Sprawdź cenę przed płatnością.", "ok")
            def _failed(exc: Exception) -> None:
                self.res_loading = False
                self.set_status(f"Błąd rezerwacji: {exc}", "err")
            self.run_bg("Rezerwuję…", lambda: self.client.reserve(
                uuid, tariff_ids=tariffs or None, place_type_ids=place_ids,
                place_types=selected_place_types, seats_reservations=seats_res,
                bikes=bikes, dogs=dogs, luggage=luggage, displayed_price=data["price"]), _done, on_err=_failed)

        def _failed(exc: Exception) -> None:
            self.res_loading = False
            self.set_status(f"Nie udało się sprawdzić ceny: {exc}", "err")
        self.run_bg("Sprawdzam aktualną cenę…", _fetch_fresh, _verified, on_err=_failed)

    def _card_available(self) -> bool:
        info = self.pay_info or {}
        order_id = info.get("order_id") or info.get("reservation_id") or info.get("id")
        method = next((m for m in info.get("payment_methods", []) if m.get("payment_method_type") == "card"), None)
        return bool(order_id and method and method.get("is_active") and info.get("can_be_paid") is not False
                    and str(info.get("status", "")).lower() not in ("paid", "failed", "cancelled", "expired"))

    def open_card_payment(self) -> None:
        if not self._card_available() or self.pay_polling:
            self.set_status("Płatność kartą jest niedostępna dla tego zamówienia.", "warn")
            return
        info = self.pay_info
        try:
            url = card_payment_url(info.get("order_id") or info.get("reservation_id") or info.get("id"))
            if webbrowser.open(url):
                self.set_status("Wybierz kartę na stronie KOLEO i sprawdź status po płatności.", "info")
            else:
                self.set_status(f"Otwórz: {url}", "warn")
        except (ValueError, webbrowser.Error) as exc:
            self.set_status(f"Nie można otworzyć płatności kartą: {exc}", "err")

    def _wallet_method(self) -> Dict[str, Any]:
        return next((m for m in (self.pay_info or {}).get("payment_methods", []) if m.get("payment_method_type") == "koleowallet"), {})

    def _wallet_available(self) -> bool:
        from decimal import Decimal, InvalidOperation
        wallet = self._wallet_method()
        info = self.pay_info or {}
        amount = info.get("price") or info.get("sum") or info.get("displayed_price")
        if (str(info.get("status", "")).lower() in ("paid", "failed", "cancelled", "expired")
                or info.get("can_be_paid") is False or not wallet.get("is_active")
                or amount is None or wallet.get("wallet_balance") is None):
            return False
        try:
            return Decimal(str(wallet["wallet_balance"])) >= Decimal(str(amount)) + Decimal(str(wallet.get("service_fee") or 0))
        except InvalidOperation:
            return False

    def submit_wallet(self) -> None:
        if not self.pay_id or self.pay_polling:
            return
        if not self._wallet_available():
            self.set_status("Płatność kontem KOLEO jest niedostępna lub brak środków.", "warn")
            return
        self.pay_polling = True
        self.pay_poll_started = time.monotonic()
        def pay() -> Dict[str, Any]:
            self.client.pay_wallet(self.pay_id)
            return self.client.wait_for_payment(self.pay_id, timeout_sec=120, poll_interval=2.0)
        def done(data: Dict[str, Any]) -> None:
            self.pay_polling = False
            self.pay_info.update(data or {})
            if str(self.pay_info.get("status", "")).lower() == "paid":
                self.orders_loaded = False
                self.set_status("Płatność potwierdzona.", "ok")
            else:
                self.set_status("Sprawdź status płatności przed ponowną próbą.", "warn")
        def error(exc: Exception) -> None:
            self.pay_polling = False
            self.set_status(f"Błąd płatności: {exc}. Sprawdź status przed ponowną próbą.", "err")
        self.run_bg("Płatność kontem KOLEO…", pay, done, on_err=error)

    def submit_blik(self) -> None:
        if not self.pay_id or self.pay_polling:
            return
        try:
            code = validate_blik(self.pay_blik_field.value)
        except ValueError as exc:
            self.set_status(str(exc), "err")
            return
        self.editing = False
        self.pay_blik_field.value = ""
        self.pay_polling = True
        self.pay_poll_started = time.monotonic()
        self.set_status("Wysyłam kod BLIK…", "info")

        def _pay_and_poll() -> Dict[str, Any]:
            self.client.pay_blik(self.pay_id, code)
            return self.client.wait_for_payment(self.pay_id, timeout_sec=120, poll_interval=2.0)

        def _done(status_data: Dict[str, Any]) -> None:
            self.pay_polling = False
            self.pay_info.update(status_data or {})
            st = str(self.pay_info.get("status", "")).lower()
            if st == "paid":
                self.orders_loaded = False
                self.set_status("✓ Płatność potwierdzona!", "ok")
            elif st in ("failed", "cancelled", "expired"):
                self.set_status(f"Płatność zakończona statusem: {st}", "err")
            else:
                self.set_status("Czas oczekiwania minął — kliknij Odśwież status.", "warn")

        def _err(exc: Exception) -> None:
            self.pay_polling = False
            self.set_status(f"Błąd BLIK: {exc}", "err")

        self.run_bg("BLIK…", _pay_and_poll, _done, on_err=_err)

    def refresh_payment(self) -> None:
        if not self.pay_id:
            return

        def _done(data: Dict[str, Any]) -> None:
            self.pay_info.update(data or {})
            st = data.get("status", "?")
            self.set_status(f"Status płatności: {st}", "ok" if st == "paid" else "info")

        def _fetch() -> Dict[str, Any]:
            status = self.client.payment_status(self.pay_id)
            order_id = self.pay_info.get("order_id") or self.pay_info.get("reservation_id") or self.pay_info.get("id")
            if order_id:
                try:
                    preview = self.client.payment_order(self.pay_id, order_id)
                    return {**preview, **status}
                except (ApiError, ValueError):
                    pass
            return status
        self.run_bg("Sprawdzam…", _fetch, _done)

    def reload_orders(self) -> None:
        if not self.client.token:
            return

        def _done(items: List[Dict[str, Any]]) -> None:
            self.orders = items
            self.orders_loaded = True
            self.set_status(f"Załadowano {len(items)} zamówień.", "ok")

        self.run_bg("Zamówienia…", self.client.orders, _done)

    def open_order_detail(self, idx: int) -> None:
        if not (0 <= idx < len(self.orders)):
            return
        oid = self.orders[idx].get("id")
        self.order_detail = None
        self.order_detail_focus = 0
        self.screen = "order_detail"

        def _done(data: Dict[str, Any]) -> None:
            self.order_detail = data
            self.order_detail_focus = 0

        self.run_bg("Szczegóły…", lambda: self.client.order(oid), _done)

    def download_pdf(self, oid: Any) -> None:
        def _done(path: str) -> None:
            self.set_status(f"Zapisano PDF: {path}", "ok")

        self.run_bg("PDF…", lambda: self.client.download_ticket_pdf(oid), _done)

    def reload_passengers(self) -> None:
        if not self.client.token:
            return

        def _done(items: List[Dict[str, Any]]) -> None:
            self.passengers = items
            self.passengers_loaded = True
            if self.screen == "passengers":
                self.set_status(f"Załadowano {len(items)} pasażerów.", "ok")

        self.run_bg("Pasażerowie…", self.client.passengers, _done)

    def toggle_passenger(self, idx: int) -> None:
        if not (0 <= idx < len(self.passengers)):
            return
        p = self.passengers[idx]
        target = not bool(p.get("is_selected"))
        pid = p.get("id")

        def _done(_res: Any) -> None:
            p["is_selected"] = target
            pname = f"{p.get('first_name', '')} {p.get('last_name', '')}".strip() or "Pasażer"
            self.set_status(f"{pname}: {'zaznaczony' if target else 'odznaczony'}.", "ok")

        self.run_bg("Aktualizuję…", lambda: self.client.set_passenger_selected(pid, target), _done)

    def save_passenger(self) -> None:
        vals = {f.key: f.value.strip() for f in self.pass_form}
        did = int(self.pass_discount_id)

        def _done(p: Dict[str, Any]) -> None:
            self.pass_adding = False
            self.pass_dropdown_open = False
            self.editing = False
            self.pass_form[0].value = ""
            self.pass_form[1].value = ""
            self.pass_form[2].value = ""
            self.set_status(f"Dodano pasażera: {p.get('first_name', '')} {p.get('last_name', '')}", "ok")
            self.reload_passengers()

        self.run_bg(
            "Dodaję…",
            lambda: self.client.add_passenger(vals["first_name"], vals["last_name"], vals["birthday"], did),
            _done,
        )

    def reload_discounts(self) -> None:
        if not self.client.token:
            return

        def _done(items: List[Dict[str, Any]]) -> None:
            self.discounts = items
            self.discounts_loaded = True
            if self.screen == "discounts":
                self.set_status(f"Załadowano {len(items)} zniżek.", "ok")

        self.run_bg("Zniżki…", self.client.discounts, _done)

    def reload_wallet(self) -> None:
        if not self.client.token:
            return

        def _done(items: List[Dict[str, Any]]) -> None:
            self.payment_methods = items
            self.wallet_loaded = True
            if self.screen == "wallet":
                self.set_status(f"Odświeżono płatności ({len(items)} metod).", "ok")

        self.run_bg("Płatności…", self.client.payment_methods, _done)
        self.reload_orders()

    def do_login(self) -> None:
        email = self.login_fields[0].value.strip()
        pw = self.login_fields[1].value
        otp = self.login_fields[2].value.strip() or None
        if not email or not pw:
            self.set_status("Podaj email i hasło.", "warn")
            return
        self.editing = False

        def _done(res: Dict[str, Any]) -> None:
            self.login_fields[1].value = ""
            self.login_fields[2].value = ""
            self.account_status = None
            self.orders_loaded = False
            self.passengers_loaded = False
            self.discounts_loaded = False
            self.wallet_loaded = False
            self.login_focus = 0
            extra = " (zapamiętano)" if res.get("remembered_in_keychain") else ""
            self.set_status(f"Zalogowano pomyślnie{extra}!", "ok")

        def _err(exc: Exception) -> None:
            msg = str(exc)
            if "2FA" in msg or "otp" in msg.lower():
                self.login_focus = 2
                self.editing = True
            self.set_status(msg, "err")

        self.run_bg(
            "Loguję…",
            lambda: self.client.login(email, pw, otp_code=otp, remember=self.login_remember),
            _done,
            on_err=_err,
        )

    def do_logout(self) -> None:
        self.client.logout()
        self.account_status = None
        self.orders = []
        self.passengers = []
        self.discounts = []
        self.payment_methods = []
        self.orders_loaded = False
        self.passengers_loaded = False
        self.discounts_loaded = False
        self.wallet_loaded = False
        self.login_focus = 0
        self.set_status("Wylogowano.", "ok")

    def check_session(self) -> None:
        def _done(info: Dict[str, Any]) -> None:
            self.account_status = info
            if info.get("valid"):
                self.set_status("Sesja jest ważna.", "ok")
            else:
                self.set_status("Sesja wygasła lub nieprawidłowa.", "err")

        self.run_bg("Sprawdzam…", lambda: self.client.status(verify=True), _done)

    # ── Mouse dispatch ─────────────────────────────────────────────────────

    def handle_click(self, my: int, mx: int) -> None:
        for z in reversed(self.zones):
            if not z.hit(my, mx):
                continue
            act, p = z.action, z.payload
            if act == "switch_screen":
                self.switch_screen(p)
            elif act == "focus_search_field":
                self.search_focus = p
                self.editing = True
                if p != (0 if self.suggestion_for == "origin" else 1):
                    self.suggestions = []
                    self.suggestion_for = None
            elif act == "swap_stations":
                self.swap_stations()
            elif act == "set_date_offset":
                self.set_date_offset(p)
            elif act == "pick_suggestion":
                self._apply_suggestion(p)
            elif act == "toggle_direct":
                self.search_direct = not self.search_direct
            elif act == "toggle_sort":
                self.search_sort = "price" if self.search_sort == "time" else "time"
            elif act == "toggle_sort_results":
                self.search_sort = "price" if self.search_sort == "time" else "time"
                self.sort_results()
                self.set_status(f"Posortowano wg: {'ceny' if self.search_sort == 'price' else 'czasu'}.", "info")
            elif act == "do_search":
                self.do_search()
            elif act == "open_reserve":
                self.selected_idx = p
                self.open_reserve(p)
            elif act == "open_seat_map":
                self.open_seat_map()
            elif act == "pick_map_seat":
                self._pick_map_seat(p)
            elif act == "cycle_seat":
                self._cycle_seat()
            elif act in ("inc_bikes", "inc_dogs", "inc_luggage"):
                self._adjust_extra(act[4:], wrap=True)
            elif act == "confirm_reserve":
                self.confirm_reserve()
            elif act == "focus_pay_blik":
                self.pay_focus = 0
                self.editing = True
            elif act == "submit_blik":
                self.submit_blik()
            elif act == "submit_wallet":
                self.submit_wallet()
            elif act == "open_card_payment":
                self.open_card_payment()
            elif act == "refresh_payment":
                self.refresh_payment()
            elif act == "reload_orders":
                self.reload_orders()
            elif act == "open_order_detail":
                self.selected_idx = p
                self.open_order_detail(p)
            elif act == "download_pdf":
                self.download_pdf(p)
            elif act == "open_pay_for_order":
                self.pay_id = str(p.get("payment_id"))
                self.pay_info = {"status": p.get("status", "unpaid"), "sum": p.get("price"), "order_id": p.get("order_id") or p.get("id") or p.get("reservation_id")}
                self.pay_blik_field.value = ""
                self.pay_focus = 0
                self.screen = "pay"
                self.refresh_payment()
            elif act == "toggle_add_passenger":
                self.pass_adding = not self.pass_adding
                self.pass_dropdown_open = False
                self.pass_form_focus = 0
                self.editing = False
                if self.pass_adding and self.client.token and not self.discounts_loaded:
                    self.reload_discounts()
            elif act == "toggle_discount_dropdown":
                self.editing = False
                self.pass_form_focus = 3
                self.pass_dropdown_open = not self.pass_dropdown_open
                if self.pass_dropdown_open:
                    choices = self._discount_choices()
                    self.pass_dropdown_idx = next(
                        (i for i, d in enumerate(choices) if str(d.get("id")) == str(self.pass_discount_id)),
                        0,
                    )
                    if self.client.token and not self.discounts_loaded:
                        self.reload_discounts()
            elif act == "pick_discount":
                choices = self._discount_choices()
                if 0 <= p < len(choices):
                    self.pass_discount_id = int(choices[p].get("id", 22))
                self.pass_dropdown_open = False
                self.pass_form_focus = 4
            elif act == "reload_passengers":
                self.reload_passengers()
            elif act == "focus_pass_field":
                self.pass_form_focus = p
                self.pass_dropdown_open = False
                self.editing = True
            elif act == "save_passenger":
                self.save_passenger()
            elif act == "toggle_passenger":
                self.selected_idx = p
                self.toggle_passenger(p)
            elif act == "reload_discounts":
                self.reload_discounts()
            elif act == "reload_wallet":
                self.reload_wallet()
            elif act == "focus_login_field":
                self.login_focus = p
                self.editing = True
            elif act == "toggle_login_remember":
                self.login_remember = not self.login_remember
                self.login_focus = 3
            elif act == "do_login":
                self.do_login()
            elif act == "do_logout":
                self.do_logout()
            elif act == "check_session":
                self.check_session()
            return

    def _apply_suggestion(self, idx: int) -> None:
        if not (0 <= idx < len(self.suggestions)):
            return
        st = self.suggestions[idx]
        if self.suggestion_for == "origin":
            self.search_fields[0].value = st.get("name", "")
            self.resolved_origin = st
            self.search_focus = 1
        elif self.suggestion_for == "dest":
            self.search_fields[1].value = st.get("name", "")
            self.resolved_dest = st
            self.search_focus = 2
        self.suggestions = []
        self.suggestion_for = None
        self._suggest_pending = None
        self.editing = False

    def _cycle_seat(self) -> None:
        self.map_selected = []
        self.map_option = None
        if not self.res_seats:
            return
        if self.res_seat_idx is None:
            self.res_seat_idx = 0
        elif self.res_seat_idx + 1 < len(self.res_seats):
            self.res_seat_idx += 1
        else:
            self.res_seat_idx = None

    # ── Keyboard dispatch ──────────────────────────────────────────────────

    def _active_field(self) -> Optional[Field]:
        if self.screen == "search" and 0 <= self.search_focus < 3:
            return self.search_fields[self.search_focus]
        if self.screen == "pay" and self.pay_focus == 0:
            return self.pay_blik_field
        if self.screen == "account" and not self.client.token and 0 <= self.login_focus < len(self.login_fields):
            return self.login_fields[self.login_focus]
        if self.screen == "passengers" and self.pass_adding and 0 <= self.pass_form_focus < len(self.pass_form):
            return self.pass_form[self.pass_form_focus]
        return None

    def handle_editing_key(self, ch: Any) -> None:
        field = self._active_field()
        if field is None:
            self.editing = False
            return

        if isinstance(ch, int):
            if ch == 27:
                self.editing = False
                self.suggestions = []
                self.suggestion_for = None
                self._suggest_pending = None
                return
            if ch in (10, 13, curses.KEY_ENTER):
                if self.suggestions and self.suggestion_for in ("origin", "dest"):
                    self._apply_suggestion(self.suggestion_idx)
                    return
                self.editing = False
                if self.screen == "search" and self.search_focus < 2:
                    self.search_focus += 1
                elif self.screen == "search" and self.search_focus == 2:
                    self.search_focus = 5  # jump straight to Search button
                elif self.screen == "pay":
                    self.pay_focus = 1
                elif self.screen == "account":
                    if self.login_focus == 1:
                        self.login_focus = 4  # jump from password straight to Zaloguj
                    else:
                        self.login_focus = min(4, self.login_focus + 1)
                elif self.screen == "passengers" and self.pass_adding:
                    self.pass_form_focus = min(3, self.pass_form_focus + 1)
                return
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                field.value = field.value[:-1]
                if self.screen == "search" and field.key in ("origin", "dest"):
                    self.queue_autocomplete(field.key)
                return
            if ch == curses.KEY_DOWN and self.suggestions:
                self.suggestion_idx = (self.suggestion_idx + 1) % len(self.suggestions)
                return
            if ch == curses.KEY_UP and self.suggestions:
                self.suggestion_idx = (self.suggestion_idx - 1) % len(self.suggestions)
                return
            if ch in (9, curses.KEY_BTAB):
                self.editing = False
                self.suggestions = []
                self.suggestion_for = None
                self._suggest_pending = None
                self.handle_key(ch)
                return
            return

        if isinstance(ch, str):
            if ch == "\x1b":
                self.handle_editing_key(27)
            elif ch in ("\n", "\r"):
                self.handle_editing_key(10)
            elif ch == "\t":
                self.handle_editing_key(9)
            elif ch in ("\x7f", "\b"):
                self.handle_editing_key(curses.KEY_BACKSPACE)
            elif ch.isprintable() and len(field.value) < field.max_len:
                if field.numeric and not ch.isdigit():
                    return
                field.value += ch
                if self.screen == "search" and field.key in ("origin", "dest"):
                    self.queue_autocomplete(field.key)

    def handle_key(self, ch: Any) -> None:
        if ch == curses.KEY_RESIZE:
            return
        if ch == curses.KEY_MOUSE:
            try:
                _, mx, my, _, _ = curses.getmouse()
                self.handle_click(my, mx)
            except curses.error:
                pass
            return

        if self.editing:
            self.handle_editing_key(ch)
            return

        key_str = ch if isinstance(ch, str) else ""
        key_int = ch if isinstance(ch, int) else (ord(ch) if len(ch) == 1 else -1)
        is_enter = key_int in (10, 13, curses.KEY_ENTER) or key_str in ("\n", "\r")
        is_tab = key_int == 9 or key_str == "\t"
        is_btab = key_int == curses.KEY_BTAB

        if key_str == "q":
            self.running = False
            return
        if key_str == "?":
            self.switch_screen("help")
            return
        if key_str in ("1", "2", "3", "4", "5", "6", "7"):
            self.switch_screen(TABS[int(key_str) - 1][0])
            return
        if key_int == 27 or key_str == "\x1b":
            if self.suggestions:
                self.suggestions = []
                self.suggestion_for = None
                self._suggest_pending = None
            elif self.screen == "passengers" and self.pass_adding and self.pass_dropdown_open:
                self.pass_dropdown_open = False
            elif self.screen == "seat_map":
                self.screen = "reserve"
            elif self.screen in ("reserve", "pay"):
                self.switch_screen("results")
            elif self.screen == "order_detail":
                self.switch_screen("orders")
            elif self.screen == "passengers" and self.pass_adding:
                self.pass_adding = False
            elif self.screen == "help":
                self.switch_screen(self.prev_screen)
            return

        if self.screen == "search":
            if key_int == curses.KEY_DOWN or is_tab:
                self.search_focus = (self.search_focus + 1) % 6
            elif key_int == curses.KEY_UP or is_btab:
                self.search_focus = (self.search_focus - 1) % 6
            elif key_str == " " and self.search_focus == 3:
                self.search_direct = not self.search_direct
            elif key_str == " " and self.search_focus == 4:
                self.search_sort = "price" if self.search_sort == "time" else "time"
            elif is_enter:
                if self.search_focus < 3:
                    self.editing = True
                elif self.search_focus == 3:
                    self.search_direct = not self.search_direct
                elif self.search_focus == 4:
                    self.search_sort = "price" if self.search_sort == "time" else "time"
                else:
                    self.do_search()
        elif self.screen == "results":
            if not self.results:
                if is_enter:
                    self.switch_screen("search")
                return
            if key_int == curses.KEY_DOWN:
                self.selected_idx = min(len(self.results) - 1, self.selected_idx + 1)
            elif key_int == curses.KEY_UP:
                self.selected_idx = max(0, self.selected_idx - 1)
            elif key_int == curses.KEY_NPAGE:
                self.selected_idx = min(len(self.results) - 1, self.selected_idx + 10)
            elif key_int == curses.KEY_PPAGE:
                self.selected_idx = max(0, self.selected_idx - 10)
            elif key_str == "s":
                self.search_sort = "price" if self.search_sort == "time" else "time"
                self.sort_results()
            elif key_str == "r":
                self.do_search()
            elif is_enter:
                self.open_reserve(self.selected_idx)
        elif self.screen == "reserve":
            items = self._reserve_focus_items()
            cur = self._ensure_res_focus()
            idx = items.index(cur)
            if key_int == curses.KEY_DOWN or is_tab:
                self.res_focus_key = items[(idx + 1) % len(items)]
            elif key_int == curses.KEY_UP or is_btab:
                self.res_focus_key = items[(idx - 1) % len(items)]
            elif key_int in (curses.KEY_LEFT, curses.KEY_RIGHT):
                delta = -1 if key_int == curses.KEY_LEFT else 1
                if cur in ("bikes", "dogs", "luggage"):
                    self._adjust_extra(cur, delta)
                elif cur == "seat" and self.res_seats:
                    if delta > 0:
                        self._cycle_seat()
                    else:
                        self.map_selected = []
                        self.map_option = None
                        self.res_seat_idx = len(self.res_seats) - 1 if self.res_seat_idx is None else (None if self.res_seat_idx == 0 else self.res_seat_idx - 1)
            elif is_enter or key_str == " ":
                if cur == "login":
                    self.switch_screen("account")
                elif cur == "seat_map":
                    self.open_seat_map()
                elif cur == "confirm":
                    self.confirm_reserve()
                elif cur == "back":
                    self.switch_screen("results")
                elif cur == "seat":
                    self._cycle_seat()
                elif cur in ("bikes", "dogs", "luggage"):
                    self._adjust_extra(cur, wrap=True)
        elif self.screen == "seat_map":
            seats = self._map_seats()
            cars = self._map_carriages()
            if key_int == curses.KEY_DOWN and seats:
                self.map_cursor = min(len(seats) - 1, self.map_cursor + 1)
            elif key_int == curses.KEY_UP and seats:
                self.map_cursor = max(0, self.map_cursor - 1)
            elif key_int == curses.KEY_NPAGE and seats:
                self.map_cursor = min(len(seats) - 1, self.map_cursor + max(1, (self.h - 12) // (1 if self.w >= 95 else 2)))
            elif key_int == curses.KEY_PPAGE and seats:
                self.map_cursor = max(0, self.map_cursor - max(1, (self.h - 12) // (1 if self.w >= 95 else 2)))
            elif key_str == "w" and cars:
                self.map_car_index = (self.map_car_index + 1) % len(cars)
                self.map_cursor = 0
            elif is_enter or key_str == " ":
                self._pick_map_seat(self.map_cursor)

        elif self.screen == "pay":
            if key_int == curses.KEY_DOWN or is_tab:
                self.pay_focus = (self.pay_focus + 1) % 6
            elif key_int == curses.KEY_UP or is_btab:
                self.pay_focus = (self.pay_focus - 1) % 6
            elif is_enter:
                if str((self.pay_info or {}).get("status", "")).lower() == "paid":
                    self.switch_screen("orders")
                elif self.pay_focus == 0:
                    self.editing = True
                elif self.pay_focus == 1:
                    self.submit_blik()
                elif self.pay_focus == 2:
                    self.refresh_payment()
                elif self.pay_focus == 3:
                    self.switch_screen("orders")
                elif self.pay_focus == 4:
                    self.submit_wallet()
                elif self.pay_focus == 5:
                    self.open_card_payment()

        elif self.screen == "orders":
            if not self.client.token:
                if is_enter:
                    self.switch_screen("account")
                return
            if key_int == curses.KEY_DOWN and self.orders:
                self.selected_idx = min(len(self.orders) - 1, self.selected_idx + 1)
            elif key_int == curses.KEY_UP and self.orders:
                self.selected_idx = max(0, self.selected_idx - 1)
            elif key_str == "r":
                self.reload_orders()
            elif is_enter and self.orders:
                self.open_order_detail(self.selected_idx)

        elif self.screen == "order_detail":
            acts = self._order_detail_actions()
            if key_int in (curses.KEY_RIGHT, curses.KEY_DOWN) or is_tab:
                self.order_detail_focus = (self.order_detail_focus + 1) % len(acts)
            elif key_int in (curses.KEY_LEFT, curses.KEY_UP) or is_btab:
                self.order_detail_focus = (self.order_detail_focus - 1) % len(acts)
            elif is_enter and self.order_detail:
                act = acts[self.order_detail_focus % len(acts)]
                if act == "pay":
                    self.pay_id = str(self.order_detail.get("payment_id"))
                    self.pay_info = {"status": self.order_detail.get("status", "unpaid"), "sum": self.order_detail.get("price"), "order_id": self.order_detail.get("order_id") or self.order_detail.get("id") or self.order_detail.get("reservation_id")}
                    self.pay_blik_field.value = ""
                    self.pay_focus = 0
                    self.screen = "pay"
                    self.refresh_payment()
                elif act == "pdf":
                    self.download_pdf(self.order_detail.get("id"))
                elif act == "back":
                    self.switch_screen("orders")

        elif self.screen == "passengers":
            if not self.client.token:
                if is_enter:
                    self.switch_screen("account")
                return
            if self.pass_adding:
                if self.pass_dropdown_open:
                    choices = self._discount_choices()
                    if key_int == curses.KEY_DOWN and choices:
                        self.pass_dropdown_idx = (self.pass_dropdown_idx + 1) % len(choices)
                    elif key_int == curses.KEY_UP and choices:
                        self.pass_dropdown_idx = (self.pass_dropdown_idx - 1) % len(choices)
                    elif key_int == curses.KEY_NPAGE and choices:
                        self.pass_dropdown_idx = min(len(choices) - 1, self.pass_dropdown_idx + 6)
                    elif key_int == curses.KEY_PPAGE and choices:
                        self.pass_dropdown_idx = max(0, self.pass_dropdown_idx - 6)
                    elif (is_enter or key_str == " ") and choices:
                        self.pass_discount_id = int(choices[self.pass_dropdown_idx].get("id", 22))
                        self.pass_dropdown_open = False
                        self.pass_form_focus = 4
                    return
                if key_int == curses.KEY_DOWN or is_tab:
                    self.pass_form_focus = (self.pass_form_focus + 1) % 6
                elif key_int == curses.KEY_UP or is_btab:
                    self.pass_form_focus = (self.pass_form_focus - 1) % 6
                elif is_enter or (key_str == " " and self.pass_form_focus == 3):
                    if self.pass_form_focus < 3:
                        self.editing = True
                    elif self.pass_form_focus == 3:
                        choices = self._discount_choices()
                        self.pass_dropdown_idx = next(
                            (i for i, d in enumerate(choices) if str(d.get("id")) == str(self.pass_discount_id)),
                            0,
                        )
                        self.pass_dropdown_open = True
                    elif self.pass_form_focus == 4:
                        self.save_passenger()
                    else:
                        self.pass_adding = False
            else:
                if key_int == curses.KEY_DOWN and self.passengers:
                    self.selected_idx = min(len(self.passengers) - 1, self.selected_idx + 1)
                elif key_int == curses.KEY_UP and self.passengers:
                    self.selected_idx = max(0, self.selected_idx - 1)
                elif key_str == "r":
                    self.reload_passengers()
                elif key_str in ("+", "a"):
                    self.pass_adding = True
                    self.pass_dropdown_open = False
                    self.pass_form_focus = 0
                    if not self.discounts_loaded:
                        self.reload_discounts()
                elif (is_enter or key_str == " ") and self.passengers:
                    self.toggle_passenger(self.selected_idx)

        elif self.screen == "discounts":
            if not self.client.token:
                if is_enter:
                    self.switch_screen("account")
                return
            if key_int == curses.KEY_DOWN and self.discounts:
                self.selected_idx = min(len(self.discounts) - 1, self.selected_idx + 1)
            elif key_int == curses.KEY_UP and self.discounts:
                self.selected_idx = max(0, self.selected_idx - 1)
            elif key_str == "r":
                self.reload_discounts()

        elif self.screen == "wallet":
            if not self.client.token:
                if is_enter:
                    self.switch_screen("account")
                return
            unpaid = self._unpaid_orders()[:8]
            if key_int == curses.KEY_DOWN or is_tab:
                if unpaid:
                    self.wallet_focus = (self.wallet_focus + 1) % len(unpaid)
            elif key_int == curses.KEY_UP or is_btab:
                if unpaid:
                    self.wallet_focus = (self.wallet_focus - 1) % len(unpaid)
            elif key_str == "r":
                self.reload_wallet()
            elif is_enter and unpaid:
                o = unpaid[self.wallet_focus % len(unpaid)]
                self.pay_id = str(o.get("payment_id"))
                self.pay_info = {"status": o.get("status", "unpaid"), "sum": o.get("price"), "order_id": o.get("order_id") or o.get("id") or o.get("reservation_id")}
                self.pay_blik_field.value = ""
                self.pay_focus = 0
                self.screen = "pay"
                self.refresh_payment()

        elif self.screen == "account":
            if self.client.token:
                if key_int in (curses.KEY_DOWN, curses.KEY_UP, curses.KEY_LEFT, curses.KEY_RIGHT) or is_tab or is_btab:
                    self.login_focus = 1 - (self.login_focus % 2)
                elif key_str == "r":
                    self.check_session()
                elif is_enter:
                    if self.login_focus % 2 == 0:
                        self.check_session()
                    else:
                        self.do_logout()
            else:
                if key_int == curses.KEY_DOWN or is_tab:
                    self.login_focus = (self.login_focus + 1) % 5
                elif key_int == curses.KEY_UP or is_btab:
                    self.login_focus = (self.login_focus - 1) % 5
                elif key_str == " " and self.login_focus == 3:
                    self.login_remember = not self.login_remember
                elif is_enter:
                    if self.login_focus < 3:
                        self.editing = True
                    elif self.login_focus == 3:
                        self.login_remember = not self.login_remember
                    else:
                        self.do_login()

    # ── Main loop ──────────────────────────────────────────────────────────

    def run(self) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.scr.keypad(True)
        self.scr.timeout(100)
        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        except curses.error:
            pass

        while self.running:
            self.tick_debounce()
            self.drain_events()
            if self.busy_count > 0 or self.pay_polling:
                self.spinner_idx = (self.spinner_idx + 1) % len(SPINNER_FRAMES)
            self.refresh()
            try:
                ch = self.scr.get_wch()
            except curses.error:
                continue
            self.handle_key(ch)


def _main(scr: Any) -> None:
    init_colors()
    KoleoTUI(scr).run()


def run() -> None:
    """Entrypoint for the Koleo curses TUI."""
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    os.environ.setdefault("ESCDELAY", "25")
    curses.wrapper(_main)
