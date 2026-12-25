"""Shared Koleo.pl API client, persistence, and domain helpers.

Uses only the Python standard library so both the TUI and MCP server run
with zero external dependencies.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

BASE_URL = "https://api.koleo.pl/v2/main/"
CLIENT_ID = "83a8978d16b584621b9f9b2f7662a441f51ac39133d4441f34f08d0c79ad5042"
TOKEN_FILE = os.path.expanduser("~/.koleo-cli-token.json")
LAST_SEARCH_FILE = os.path.expanduser("~/.koleo-last-search.json")
DEFAULT_TIMEOUT = 20

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
    ),
    "Origin": "https://koleo.pl",
    "Referer": "https://koleo.pl/",
    "x-koleo-client": "Nuxt-2a283bd",
    "x-koleo-version": "2",
    "Accept-EOL-Response-Version": "2",
}

BLIK_RE = re.compile(r"^\d{6}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DATE_PL_RE = re.compile(r"^(\d{2})[-./](\d{2})[-./](\d{4})$")


class ApiError(Exception):
    """Structured error raised for Koleo API or transport failures."""

    def __init__(self, message: str, status: Optional[int] = None, body: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.body = body


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------

def load_token() -> Optional[str]:
    """Load the saved OAuth access token from disk."""
    if not os.path.exists(TOKEN_FILE):
        return None
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        token = data.get("token") or data.get("access_token")
        return token if isinstance(token, str) and token.strip() else None
    except Exception:
        return None


def save_token(
    token: str,
    email: Optional[str] = None,
    refresh_token: Optional[str] = None,
    expires_at: Optional[float] = None,
) -> None:
    """Persist the OAuth access token and session metadata with restrictive permissions."""
    existing = load_token_meta()
    payload: Dict[str, Any] = {"token": token, "updated_at": int(time.time())}
    eff_email = email or existing.get("email")
    if eff_email:
        payload["email"] = eff_email
    eff_refresh = refresh_token if refresh_token is not None else existing.get("refresh_token")
    if eff_refresh:
        payload["refresh_token"] = eff_refresh
    eff_exp = expires_at if expires_at is not None else existing.get("expires_at")
    if eff_exp is not None:
        payload["expires_at"] = eff_exp
    with open(TOKEN_FILE, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass


KEYCHAIN_SERVICE = "koleo-cli"
KEYCHAIN_ACCOUNT = "default"


def _keychain_supported() -> bool:
    return sys.platform == "darwin" and os.path.exists("/usr/bin/security")


def save_keychain_credentials(email: str, password: str) -> bool:
    """Store Koleo credentials in macOS Keychain without exposing password in argv."""
    if not _keychain_supported() or not email or not password:
        return False
    secret = json.dumps({"email": email, "password": password})
    cmd = f"add-generic-password -U -s {KEYCHAIN_SERVICE} -a {KEYCHAIN_ACCOUNT} -w {json.dumps(secret)}\n"
    try:
        proc = subprocess.run(
            ["/usr/bin/security", "-i"],
            input=cmd,
            text=True,
            capture_output=True,
            timeout=5,
        )
        return proc.returncode == 0
    except Exception:
        return False


def load_keychain_credentials() -> Optional[Tuple[str, str]]:
    """Retrieve stored Koleo credentials from macOS Keychain."""
    if not _keychain_supported():
        return None
    try:
        proc = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
            text=True,
            capture_output=True,
            timeout=5,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout.strip())
        email = data.get("email")
        password = data.get("password")
        if isinstance(email, str) and isinstance(password, str) and email and password:
            return email, password
    except Exception:
        pass
    return None


def clear_keychain_credentials() -> bool:
    """Remove stored Koleo credentials from macOS Keychain."""
    if not _keychain_supported():
        return False
    try:
        proc = subprocess.run(
            ["/usr/bin/security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT],
            text=True,
            capture_output=True,
            timeout=5,
        )
        return proc.returncode == 0
    except Exception:
        return False


def load_token_meta() -> Dict[str, Any]:
    """Load the full token JSON metadata (token, optional email)."""
    if not os.path.exists(TOKEN_FILE):
        return {}
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def clear_token() -> bool:
    """Delete the saved token file if it exists. Returns True if removed."""
    if os.path.exists(TOKEN_FILE):
        os.remove(TOKEN_FILE)
        return True
    return False


def save_last_search(connections: List[Dict[str, Any]], meta: Optional[Dict[str, Any]] = None) -> None:
    """Cache the latest search results (and optional query metadata)."""
    try:
        payload = {"meta": meta or {}, "connections": connections}
        with open(LAST_SEARCH_FILE, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, default=str)
    except Exception:
        pass


def load_last_search() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Load cached search results. Handles both legacy list and new dict formats."""
    if not os.path.exists(LAST_SEARCH_FILE):
        return [], {}
    try:
        with open(LAST_SEARCH_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return data, {}
        if isinstance(data, dict):
            conns = data.get("connections", [])
            meta = data.get("meta", {})
            return (conns if isinstance(conns, list) else []), (meta if isinstance(meta, dict) else {})
    except Exception:
        pass
    return [], {}


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def fmt_date_pl(value: Optional[str]) -> str:
    """Format an ISO date or datetime string as 'DD-MM-YYYY'."""
    if not value:
        return "—"
    s = str(value).strip()
    date_part = s.split("T", 1)[0].split(" ", 1)[0]
    m_pl = DATE_PL_RE.match(date_part)
    if m_pl:
        return f"{m_pl.group(1)}-{m_pl.group(2)}-{m_pl.group(3)}"
    if DATE_RE.match(date_part):
        y, m, d = date_part.split("-")
        return f"{d}-{m}-{y}"
    return date_part


def fmt_dt(iso: Optional[str]) -> str:
    """Format an ISO timestamp to 'DD-MM-YYYY HH:MM'."""
    if not iso:
        return "—"
    try:
        s = str(iso).strip()
        d, t = s.split("T", 1) if "T" in s else s.split(" ", 1)
        if "+" in t:
            t = t.split("+", 1)[0]
        if "Z" in t:
            t = t.split("Z", 1)[0]
        return f"{fmt_date_pl(d)} {t[:5]}"
    except Exception:
        return str(iso)[:16]


def arrival_day_offset(departure: Optional[str], arrival: Optional[str]) -> Optional[int]:
    """Return the difference between the timestamps' stated local calendar dates."""
    try:
        start = datetime.date.fromisoformat(str(departure).strip()[:10])
        end = datetime.date.fromisoformat(str(arrival).strip()[:10])
        return (end - start).days
    except (TypeError, ValueError):
        return None


def arrival_day_label(departure: Optional[str], arrival: Optional[str]) -> str:
    """Describe a later arrival date in Polish, without assuming missing dates."""
    days = arrival_day_offset(departure, arrival)
    if days == 1:
        return "następny dzień (+1)"
    if days is not None and days > 1:
        return f"+{days} dni"
    return ""


def fmt_time(iso: Optional[str]) -> str:
    """Format an ISO timestamp to 'HH:MM'."""
    if not iso:
        return "—"
    try:
        _, t = iso.split("T", 1)
        return t[:5]
    except Exception:
        return str(iso)[:5]


def fmt_dur(minutes: Any) -> str:
    """Format duration in minutes to '1h 25m' or '42m'."""
    if minutes is None:
        return "—"
    try:
        m = int(minutes)
    except (TypeError, ValueError):
        return str(minutes)
    if m >= 60:
        h, rem = divmod(m, 60)
        return f"{h}h {rem:02d}m" if rem else f"{h}h"
    return f"{m} min"


def fmt_price(price: Any) -> str:
    """Format a numeric/string price as '12.34 zł'."""
    if price is None or price == "":
        return "—"
    try:
        return f"{float(price):.2f} zł"
    except (TypeError, ValueError):
        return f"{price} zł"


def train_summary(conn: Dict[str, Any]) -> str:
    """Return a concise train name summary across all legs of a connection."""
    legs = conn.get("legs") or []
    names = []
    for leg in legs:
        name = leg.get("train_full_name") or leg.get("train_name") or leg.get("train_nr")
        if name:
            names.append(str(name))
    return " → ".join(names) if names else "—"


def validate_blik(code: str) -> str:
    """Validate and normalize a 6-digit BLIK code."""
    cleaned = re.sub(r"\s+", "", str(code or ""))
    if not BLIK_RE.match(cleaned):
        raise ValueError("Kod BLIK musi składać się z dokładnie 6 cyfr.")
    return cleaned


def parse_date_to_iso(date_str: str) -> str:
    """Parse DD-MM-YYYY (or YYYY-MM-DD) and return validated YYYY-MM-DD."""
    s = str(date_str or "").strip()
    m_pl = DATE_PL_RE.match(s)
    if m_pl:
        day, month, year = int(m_pl.group(1)), int(m_pl.group(2)), int(m_pl.group(3))
        try:
            return datetime.date(year, month, day).isoformat()
        except ValueError:
            raise ValueError(f"Nieprawidłowa data: {s} (oczekiwano DD-MM-YYYY).")
    if DATE_RE.match(s):
        year, month, day = (int(x) for x in s.split("-"))
        try:
            return datetime.date(year, month, day).isoformat()
        except ValueError:
            raise ValueError(f"Nieprawidłowa data: {s} (oczekiwano DD-MM-YYYY).")
    raise ValueError("Data musi być w formacie DD-MM-YYYY (np. 24-12-2026).")


def normalize_date_input(date_str: Optional[str]) -> str:
    """Return a YYYY-MM-DD date string (or ISO datetime) for the API."""
    if not date_str or not str(date_str).strip():
        return datetime.date.today().isoformat()
    s = str(date_str).strip()
    if "T" in s:
        d_part, t_part = s.split("T", 1)
        return f"{parse_date_to_iso(d_part)}T{t_part}"
    return parse_date_to_iso(s)


SUPPORTED_PAYMENT_TYPES = frozenset(("blik", "card", "koleowallet"))


def filter_payment_methods(value: Any) -> Any:
    """Keep only the payment types supported by this client in API responses."""
    if isinstance(value, list):
        return [filter_payment_methods(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key == "payment_methods" and isinstance(item, list):
            result[key] = [filter_payment_methods(method) for method in item if isinstance(method, dict)
                           and (method.get("payment_method_type") in SUPPORTED_PAYMENT_TYPES
                                or ("payment_method_type" not in method and method.get("is_card") is True))]
        else:
            result[key] = filter_payment_methods(item)
    return result


def card_payment_url(order_id: Union[str, int]) -> str:
    """Return Koleo's order summary for the traveler to complete card payment."""
    if not str(order_id).isdigit() or int(order_id) < 1:
        raise ValueError("Identyfikator zamówienia musi być dodatnią liczbą.")
    return f"https://koleo.pl/summary/{order_id}"


def describe_seat(seat: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize only explicitly supplied seat attributes; unknown values remain null."""
    availability = seat.get("availability") or {}
    seat_type = seat.get("seat_type") or {}
    key = str(seat_type.get("key") or "").lower()
    seat_class = seat.get("class") or seat_type.get("class")
    if seat_class is None:
        if "first_class" in key:
            seat_class = 1
        elif "second_class" in key:
            seat_class = 2
    placement = availability.get("placement_name") or seat.get("placement_name")
    placement_obj = availability.get("placement") or seat.get("placement")
    if not placement and isinstance(placement_obj, dict):
        placement = placement_obj.get("name")
    compartment = (availability.get("compartment_number") or availability.get("compartment_nr")
                   or seat.get("compartment_number") or seat.get("compartment_nr"))
    row = (availability.get("row_number") or availability.get("row_nr")
           or seat.get("row_number") or seat.get("row_nr"))
    return {"class": seat_class, "position": placement or None,
            "compartment": compartment, "row": row}


def estimate_fare(base: Any, options: List[Dict[str, Any]], extras: List[Dict[str, Any]], args: Dict[str, Any]) -> Dict[str, Any]:
    """Sum current price components without inventing missing prices."""
    try:
        total = Decimal(str(base))
        components = [{"type": "base", "price": str(total)}]
        seen = set()
        for choice in args.get("place_types") or []:
            if not isinstance(choice, dict) or "train_nr" not in choice or "place_type_id" not in choice:
                raise ValueError("Each place type requires train_nr and place_type_id")
            train = str(choice["train_nr"])
            if train in seen:
                raise ValueError("Only one place type per train may be quoted")
            seen.add(train)
            item = next((o for o in options if str(o.get("train_nr")) == train and o.get("id") == choice["place_type_id"]), None)
            if item is None or item.get("price") is None:
                raise ValueError("Selected train and place type are unavailable or have no price")
            amount = Decimal(str(item["price"]))
            total += amount
            components.append({"type": "place_type", "train_nr": choice["train_nr"], "place_type_id": choice["place_type_id"], "price": str(amount)})
        for kind in ("bikes", "dogs", "luggage"):
            selected = args.get(kind, 0)
            if isinstance(selected, bool) or not isinstance(selected, int) or selected < 0:
                raise ValueError(f"{kind} must be a non-negative integer")
            if not selected:
                continue
            extra = next((x for x in extras if x.get("type") == kind and x.get("is_purchasable")), None)
            value = next((v for v in (extra or {}).get("values", []) if v.get("id") == selected), None)
            if not value or value.get("price") is None:
                raise ValueError(f"{kind} selection is unavailable or has no price")
            amount = Decimal(str(value["price"]))
            total += amount
            components.append({"type": kind, "id": selected, "price": str(amount)})
        if not total.is_finite():
            raise ValueError("Price is invalid")
        return {"estimated_price": str(total),
                "currency": "PLN", "components": components,
                "note": "Estimate based on current API components; confirm the reservation response before paying."}
    except InvalidOperation:
        raise ValueError("An API price could not be calculated")

# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------

class KoleoClient:
    """High-level client for the reverse-engineered Koleo v2 API."""

    def __init__(self, token: Optional[str] = None, timeout: int = DEFAULT_TIMEOUT):
        self.timeout = timeout
        self._retrying_auth = False
        if token is not None:
            self.token: Optional[str] = token
            self.auth_source: Optional[str] = "explicit" if token else None
        else:
            env_token = (os.environ.get("KOLEO_TOKEN") or "").strip()
            if env_token:
                self.token = env_token
                self.auth_source = "env_token"
            else:
                self.token = load_token()
                self.auth_source = "token_file" if self.token else None

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Any] = None,
        params: Optional[Dict[str, Any]] = None,
        auth: bool = True,
        raw: bool = False,
    ) -> Any:
        url = BASE_URL + path.lstrip("/")
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = dict(HEADERS)
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read()
                if raw:
                    return body
                text = body.decode("utf-8")
                return json.loads(text) if text else {}
        except urllib.error.HTTPError as exc:
            if auth and exc.code == 401 and not self._retrying_auth:
                self._retrying_auth = True
                try:
                    if self._try_refresh_or_relogin():
                        return self._request(method, path, payload=payload, params=params, auth=auth, raw=raw)
                finally:
                    self._retrying_auth = False
            body_text = ""
            try:
                body_text = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise ApiError(self._format_http_error(exc.code, body_text), status=exc.code, body=body_text)
        except urllib.error.URLError as exc:
            raise ApiError(f"Błąd połączenia z API: {exc.reason}")
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError(str(exc))

    @staticmethod
    def _format_http_error(status: int, body: str) -> str:
        detail = ""
        if body:
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    detail = (
                        parsed.get("error_description")
                        or parsed.get("error")
                        or parsed.get("message")
                        or parsed.get("errors")
                        or ""
                    )
                    if isinstance(detail, (list, dict)):
                        detail = json.dumps(detail, ensure_ascii=False)
            except Exception:
                detail = body.strip()
        detail = str(detail)[:280]
        return f"HTTP {status}: {detail}" if detail else f"HTTP {status}"

    def _token_expired(self, leeway_sec: int = 60) -> bool:
        if not self.token:
            return True
        if self.auth_source in ("explicit", "env_token"):
            return False
        meta = load_token_meta()
        exp = meta.get("expires_at")
        if isinstance(exp, (int, float)):
            return time.time() >= (float(exp) - leeway_sec)
        return False

    def _store_oauth_response(self, res: Dict[str, Any], email: Optional[str] = None) -> str:
        token = res.get("access_token") or res.get("token")
        if not token:
            raise ApiError("Brak access_token w odpowiedzi logowania.", body=json.dumps(res, ensure_ascii=False))
        refresh = res.get("refresh_token")
        expires_in = res.get("expires_in")
        created_at = res.get("created_at")
        expires_at: Optional[float] = None
        if isinstance(expires_in, (int, float)):
            base = float(created_at) if isinstance(created_at, (int, float)) else time.time()
            expires_at = base + float(expires_in)
        self.token = token
        save_token(token, email=email, refresh_token=refresh, expires_at=expires_at)
        return token

    def refresh_access_token(self) -> bool:
        """Refresh the OAuth access token using the saved refresh_token."""
        meta = load_token_meta()
        rt = meta.get("refresh_token")
        if not rt or not isinstance(rt, str):
            return False
        try:
            res = self._request(
                "POST",
                "oauth/token",
                payload={
                    "grant_type": "refresh_token",
                    "client_id": CLIENT_ID,
                    "refresh_token": rt,
                },
                auth=False,
            )
            self._store_oauth_response(res, email=meta.get("email"))
            self.auth_source = "refresh_token"
            return True
        except Exception:
            return False

    def _try_refresh_or_relogin(self) -> bool:
        """Try refresh_token, then KOLEO_USER/KOLEO_PASS, then macOS Keychain."""
        if self.auth_source == "explicit":
            return False
        if self.refresh_access_token():
            return True
        env_user = (os.environ.get("KOLEO_USER") or "").strip()
        env_pass = os.environ.get("KOLEO_PASS") or ""
        if env_user and env_pass:
            try:
                self.login(env_user, env_pass, remember=False)
                self.auth_source = "env_credentials"
                return True
            except Exception:
                pass
        kc_creds = load_keychain_credentials()
        if kc_creds:
            try:
                self.login(kc_creds[0], kc_creds[1], remember=False)
                self.auth_source = "keychain"
                return True
            except Exception:
                pass
        return False

    def ensure_auth(self) -> bool:
        """Ensure an active, non-expired token is loaded via refresh, env, or Keychain."""
        if self.token and not self._token_expired():
            return True
        return self._try_refresh_or_relogin()

    def require_auth(self) -> None:
        if not self.ensure_auth():
            raise ApiError("Wymagane zalogowanie. Zaloguj się najpierw.", status=401)

    # ── Auth & session ────────────────────────────────────────────────────

    def login(
        self,
        email: str,
        password: str,
        otp_code: Optional[str] = None,
        remember: bool = False,
    ) -> Dict[str, Any]:
        """Authenticate using OAuth password_with_2fa and persist session."""
        email = (email or "").strip()
        if not email or not password:
            raise ValueError("Email i hasło są wymagane.")
        payload: Dict[str, Any] = {
            "grant_type": "password_with_2fa",
            "client_id": CLIENT_ID,
            "username": email,
            "password": password,
        }
        otp = (otp_code or "").strip()
        if otp:
            payload["otp_code"] = otp
        try:
            res = self._request("POST", "oauth/token", payload=payload, auth=False)
        except ApiError as exc:
            body_low = (exc.body or str(exc)).lower()
            if any(k in body_low for k in ("2fa", "otp", "two_factor", "verification_code")):
                raise ApiError(
                    "Wymagany kod 2FA (jednorazowy). Wpisz kod z aplikacji lub e-maila i zaloguj ponownie.",
                    status=exc.status,
                    body=exc.body,
                )
            if exc.status in (400, 401) and "invalid_grant" in body_low:
                raise ApiError("Nieprawidłowy email lub hasło.", status=exc.status, body=exc.body)
            raise
        self._store_oauth_response(res, email=email)
        self.auth_source = "login"
        remembered = save_keychain_credentials(email, password) if remember else False
        meta = load_token_meta()
        return {
            "logged_in": True,
            "email": email,
            "expires_at": meta.get("expires_at"),
            "has_refresh_token": bool(meta.get("refresh_token")),
            "remembered_in_keychain": remembered,
            "token_file": TOKEN_FILE,
        }

    def logout(self, clear_saved_credentials: bool = True) -> Dict[str, Any]:
        """Clear in-memory token, token file, and optionally Keychain credentials."""
        self.token = None
        self.auth_source = None
        removed = clear_token()
        kc_removed = clear_keychain_credentials() if clear_saved_credentials else False
        return {
            "logged_out": True,
            "token_removed": removed,
            "keychain_removed": kc_removed,
        }

    def status(self, verify: bool = True) -> Dict[str, Any]:
        """Return session status, auto-logging in if credentials/refresh are available."""
        self.ensure_auth()
        meta = load_token_meta()
        info: Dict[str, Any] = {
            "logged_in": bool(self.token),
            "email": meta.get("email") or (os.environ.get("KOLEO_USER") or None),
            "auth_source": self.auth_source,
            "expires_at": meta.get("expires_at"),
            "has_refresh_token": bool(meta.get("refresh_token")),
            "has_env_credentials": bool((os.environ.get("KOLEO_USER") or "").strip() and os.environ.get("KOLEO_PASS")),
            "has_keychain_credentials": bool(load_keychain_credentials()),
            "token_file": TOKEN_FILE,
        }
        if not self.token:
            info["valid"] = False
            return info
        if verify:
            try:
                data = self.passengers()
                info["valid"] = True
                info["passenger_count"] = len(data)
            except ApiError as exc:
                info["valid"] = False
                info["error"] = str(exc)
        return info

    # ── Stations & search ─────────────────────────────────────────────────

    def stations(self, query: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Search stations by name using livesearch."""
        q = (query or "").strip()
        if not q:
            return []
        res = self._request("GET", "livesearch", params={"q": q}, auth=False)
        items = res.get("stations", []) if isinstance(res, dict) else []
        return items[:limit]

    def resolve_station(self, value: Union[str, int]) -> Dict[str, Any]:
        """Resolve a station ID or name query into a station dict."""
        if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
            return {"id": int(str(value).strip()), "name": f"Stacja #{str(value).strip()}"}
        matches = self.stations(str(value), limit=1)
        if not matches:
            raise ApiError(f"Nie znaleziono stacji dla '{value}'.", status=404)
        return matches[0]

    def _search_window(
        self,
        origin_id: int,
        dest_id: int,
        departure_after: str,
        only_direct: bool = False,
    ) -> List[Dict[str, Any]]:
        payload = {
            "departure_after": departure_after,
            "start_id": origin_id,
            "end_id": dest_id,
            "only_direct": bool(only_direct),
        }
        res = self._request("POST", "eol_connections/search", payload=payload, auth=False)
        if isinstance(res, list):
            return res
        if isinstance(res, dict):
            return res.get("connections", [])
        return []

    def search_connections(
        self,
        origin: Union[str, int],
        destination: Union[str, int],
        date: Optional[str] = None,
        only_direct: bool = False,
        include_prices: bool = True,
        sort_by: str = "time",
        save_cache: bool = True,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Search connections between two stations.

        If `date` is YYYY-MM-DD (or omitted), sweeps the full day in 3-hour
        windows and deduplicates by UUID. If `date` contains 'T', performs a
        single window search starting at that datetime.
        """
        o_stat = self.resolve_station(origin)
        d_stat = self.resolve_station(destination)
        norm = normalize_date_input(date)

        seen: Dict[str, Dict[str, Any]] = {}
        if "T" in norm:
            dep_str = norm if norm.count(":") >= 2 else f"{norm}:00"
            for c in self._search_window(o_stat["id"], d_stat["id"], dep_str, only_direct=only_direct):
                uid = c.get("uuid")
                if uid and uid not in seen:
                    seen[uid] = c
        else:
            for hour in range(0, 24, 3):
                dep_str = f"{norm}T{hour:02d}:00:00"
                try:
                    window = self._search_window(o_stat["id"], d_stat["id"], dep_str, only_direct=only_direct)
                except ApiError:
                    continue
                for c in window:
                    uid = c.get("uuid")
                    if uid and uid not in seen:
                        seen[uid] = c

        connections = list(seen.values())
        if include_prices and connections:
            self.enrich_prices(connections)

        if sort_by == "price":
            connections.sort(key=lambda c: (float(c.get("_price")) if c.get("_price") is not None else 999999.0, c.get("departure", "")))
        else:
            connections.sort(key=lambda c: c.get("departure", ""))

        meta = {
            "origin": o_stat,
            "destination": d_stat,
            "date": norm,
            "only_direct": bool(only_direct),
            "sort_by": sort_by,
            "count": len(connections),
        }
        if save_cache:
            save_last_search(connections, meta=meta)
        return connections, meta

    def connection_price(self, uuid: str) -> Optional[str]:
        """Fetch the displayed price for an EOL connection UUID."""
        res = self._request("GET", f"eol_connections/{uuid}/price", auth=bool(self.token))
        price = res.get("price") if isinstance(res, dict) else None
        return str(price) if price is not None else None

    def enrich_prices(self, connections: List[Dict[str, Any]], max_workers: int = 8) -> None:
        """Populate `_price` on each connection dict in parallel."""
        def _safe_price(uid: str) -> Optional[str]:
            try:
                return self.connection_price(uid)
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(_safe_price, c["uuid"]): c
                for c in connections
                if c.get("uuid")
            }
            for fut in as_completed(futures):
                conn = futures[fut]
                conn["_price"] = fut.result()

    def resolve_connection_id(self, uuid: str) -> int:
        """Resolve an EOL connection UUID to a concrete connection_id."""
        res = self._request("PUT", f"eol_connections/{uuid}/connection_id", auth=bool(self.token))
        cid = res.get("connection_id") if isinstance(res, dict) else None
        if cid is None:
            raise ApiError("Nie otrzymano connection_id dla podanego połączenia.")
        return int(cid)

    def tariffs(self, connection_id: int) -> List[int]:
        """Fetch default tariff_ids for a connection_id."""
        res = self._request(
            "GET",
            f"connections/{connection_id}/price",
            params={"context": "traveloptions"},
            auth=bool(self.token),
        )
        prices = res.get("prices", []) if isinstance(res, dict) else []
        for entry in prices:
            if entry.get("type") == "main" and entry.get("tariff_ids"):
                return list(entry["tariff_ids"])
        if prices and prices[0].get("tariff_ids"):
            return list(prices[0]["tariff_ids"])
        return [3071]

    def travel_options(self, connection_id: int, tariff_ids: Optional[List[int]] = None) -> Dict[str, Any]:
        """Fetch available extras and their prices for selected tariffs."""
        if tariff_ids is None:
            tariff_ids = self.tariffs(connection_id)
        return self._request("POST", f"connections/{int(connection_id)}/options/tariff_ids",
                             payload={"tariff_ids": list(tariff_ids)}, auth=bool(self.token))

    def seat_types(self, connection_id: int, tariff_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
        """Fetch selectable place/seat types for a connection (InterCity, etc.)."""
        if tariff_ids is None:
            tariff_ids = self.tariffs(connection_id)
        try:
            res = self._request(
                "POST",
                f"nested_train_place_types/{connection_id}",
                payload={"tariff_ids": tariff_ids},
                auth=bool(self.token),
            )
            return res.get("train_place_types", []) if isinstance(res, dict) else []
        except ApiError:
            return []

    def flatten_seat_types(self, seat_types: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Flatten nested seat types into selectable option dicts."""
        options: List[Dict[str, Any]] = []
        def visit(node: Dict[str, Any], train_nr: Any, parents: List[str]) -> None:
            children = node.get("place_types") or []
            if children:
                for child in children:
                    visit(child, train_nr, parents + ([node.get("name", "")] if node.get("name") not in (None, "none") else []))
            elif node.get("id") is not None and node.get("available", True):
                options.append({"id": node["id"], "train_nr": train_nr,
                                "group": " / ".join(parents), "name": node.get("name", "—"),
                                "price": node.get("price"),
                                "seat_map": bool((node.get("reservation_modes") or {}).get("seat_map")),
                                "reservation_modes": node.get("reservation_modes") or {}})
        for item in seat_types or []:
            visit(item.get("place_type") or {}, item.get("train_nr"), [])
        return options

    def seat_map(self, connection_id: int, train_nr: Union[str, int], place_type_id: int) -> Dict[str, Any]:
        """Fetch composition, carriage layouts, and current availability for one train and place type."""
        parts = [str(connection_id), str(train_nr), str(place_type_id)]
        if any(not p.isdigit() for p in parts):
            raise ValueError("Identyfikatory połączenia, pociągu i typu miejsca muszą być liczbami.")
        suffix = "/".join(parts)
        availability = self._request("GET", "seats_availability/" + suffix)
        composition = self._request("GET", "train_composition/" + suffix)
        types = {}
        for carriage in composition.get("carriages", []):
            type_id = carriage.get("carriage_type_id")
            if carriage.get("bookable") and type_id is not None and str(type_id) not in types:
                types[str(type_id)] = self._request("GET", "carriage_types/" + str(int(type_id)))
        return {"connection_id": int(connection_id), "train_nr": train_nr,
                "place_type_id": int(place_type_id), "composition": composition,
                "availability": availability, "carriage_types": types}

    def group_seat_types(self, seat_types: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Group nested seat types by class/category for TUI display."""
        groups: List[Dict[str, Any]] = []
        for item in seat_types or []:
            pt = item.get("place_type", {}) if isinstance(item, dict) else {}
            g_name = pt.get("name") or "Klasa / typ"
            children = pt.get("place_types") or []
            opts = []
            for child in children:
                if child.get("id") is None:
                    continue
                opts.append({
                    "id": child.get("id"),
                    "name": child.get("name", "—"),
                    "price": child.get("price", 0),
                })
            if not opts and pt.get("id") is not None:
                opts.append({
                    "id": pt.get("id"),
                    "name": g_name,
                    "price": pt.get("price", 0),
                })
            if opts:
                groups.append({"name": g_name, "options": opts})
        return groups

    # ── Reservation & payments ────────────────────────────────────────────

    def reserve(
        self,
        uuid: str,
        tariff_ids: Optional[List[int]] = None,
        place_type_ids: Optional[List[int]] = None,
        seats_reservations: Optional[List[Dict[str, Any]]] = None,
        bikes: int = 0,
        dogs: int = 0,
        luggage: int = 0,
        displayed_price: Optional[Union[str, float]] = None,
        place_types: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Create a reservation for an EOL connection UUID."""
        self.require_auth()
        cid = self.resolve_connection_id(uuid)
        chosen_tariffs = list(tariff_ids) if tariff_ids else self.tariffs(cid)
        price = str(displayed_price) if displayed_price is not None else self.connection_price(uuid)
        if price is None:
            raise ApiError("Nie udało się ustalić ceny połączenia.")
        payload = {
            "tariff_ids": chosen_tariffs,
            "displayed_price": str(price),
            "extras": [
                {"id": int(bikes), "type": "bikes"},
                {"id": int(dogs), "type": "dogs"},
                {"id": int(luggage), "type": "luggage"},
            ],
            "place_types": list(place_types) if place_types is not None else [{"place_type_id": int(pid)} for pid in (place_type_ids or [])],
            "seats_reservations": list(seats_reservations or []),
            "alternative": False,
        }
        res = self._request("POST", f"connections/{cid}/reservation", payload=payload, auth=True)
        if isinstance(res, dict):
            res.setdefault("connection_id", cid)
            res.setdefault("displayed_price", str(price))
            res.setdefault("tariff_ids", chosen_tariffs)
        return res

    def payment_status(self, payment_id: Union[str, int]) -> Dict[str, Any]:
        """Fetch current status of a payment."""
        self.require_auth()
        return self._request("GET", f"payments/{payment_id}", auth=True)

    def payment_order(self, payment_id: Union[str, int], order_id: Union[str, int]) -> Dict[str, Any]:
        """Fetch an order's payment preview, including its offered methods and price."""
        self.require_auth()
        if not str(payment_id).isdigit() or not str(order_id).isdigit():
            raise ValueError("Identyfikatory płatności i zamówienia muszą być liczbami.")
        return self._request("GET", f"payments/{payment_id}/payment_orders/{order_id}", auth=True)

    def pay_wallet(self, payment_id: Union[str, int]) -> Dict[str, Any]:
        """Initiate payment from the KOLEO wallet after the traveler approves it."""
        self.require_auth()
        if not str(payment_id).isdigit():
            raise ValueError("Identyfikator płatności musi być liczbą.")
        return self._request("PATCH", f"payments/{payment_id}", auth=True)

    def pay_blik(
        self,
        payment_id: Union[str, int],
        blik_code: str,
    ) -> Dict[str, Any]:
        """Submit a 6-digit BLIK code for a payment."""
        self.require_auth()
        code = validate_blik(blik_code)
        return self._request(
            "POST",
            f"payments/{payment_id}/blik",
            payload={"blik_code": code},
            auth=True,
        )

    def wait_for_payment(
        self,
        payment_id: Union[str, int],
        timeout_sec: int = 120,
        poll_interval: float = 2.0,
        on_tick: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Poll payment status until paid, failed, expired, cancelled, or timeout."""
        self.require_auth()
        end_ts = time.time() + max(5, timeout_sec)
        last: Dict[str, Any] = {}
        while time.time() < end_ts:
            last = self.payment_status(payment_id)
            if on_tick:
                on_tick(last)
            status = str(last.get("status") or "").lower()
            if status in ("paid", "cancelled", "failed", "expired"):
                return last
            time.sleep(poll_interval)
        return last

    # ── Orders & tickets ──────────────────────────────────────────────────

    def orders(self) -> List[Dict[str, Any]]:
        """List active orders (tickets)."""
        self.require_auth()
        res = self._request("GET", "orders/active", auth=True)
        if isinstance(res, dict):
            items = res.get("orders")
            return items if isinstance(items, list) else []
        return res if isinstance(res, list) else []

    def order(self, order_id: Union[str, int]) -> Dict[str, Any]:
        """Fetch details of a single order."""
        self.require_auth()
        return self._request("GET", f"orders/{order_id}", auth=True)

    def download_ticket_pdf(
        self,
        order_id: Union[str, int],
        out_path: Optional[str] = None,
    ) -> str:
        """Download a ticket PDF to disk and return the saved file path."""
        self.require_auth()
        target = os.path.expanduser(out_path or f"~/Desktop/ticket_{order_id}.pdf")
        data = self._request("GET", f"orders/mobile/{order_id}", auth=True, raw=True)
        if not data.startswith(b"%PDF"):
            try:
                decoded = base64.b64decode(data)
            except Exception as exc:
                raise ApiError(f"Odpowiedź nie jest poprawnym plikiem PDF: {exc}")
            if not decoded.startswith(b"%PDF"):
                raise ApiError("Nie udało się odczytać biletu PDF (nieprawidłowy format odpowiedzi).")
            data = decoded
        parent = os.path.dirname(os.path.abspath(target))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(data)
        return target

    # ── Passengers, discounts, payment methods ────────────────────────────

    def passengers(self) -> List[Dict[str, Any]]:
        """Return list of saved passengers."""
        self.require_auth()
        res = self._request("GET", "passengers", auth=True)
        if isinstance(res, dict):
            return res.get("passengers", [])
        return res if isinstance(res, list) else []

    def add_passenger(
        self,
        first_name: str,
        last_name: str,
        birthday: str,
        discount_id: int = 22,
        is_marked_as_child: int = 0,
    ) -> Dict[str, Any]:
        """Create a new passenger on the account."""
        self.require_auth()
        first_name = (first_name or "").strip()
        last_name = (last_name or "").strip()
        birthday = (birthday or "").strip()
        if not first_name or not last_name:
            raise ValueError("Imię i nazwisko są wymagane.")
        birthday_iso = parse_date_to_iso(birthday)
        payload = {
            "first_name": first_name,
            "last_name": last_name,
            "birthday": birthday_iso,
            "discount_id": int(discount_id),
            "is_marked_as_child": int(bool(is_marked_as_child)),
        }
        return self._request("POST", "passengers", payload=payload, auth=True)

    def set_passenger_selected(self, passenger_id: Union[str, int], selected: bool) -> Dict[str, Any]:
        """Select or deselect a passenger for ticket purchase."""
        self.require_auth()
        action = "select" if selected else "deselect"
        return self._request("PATCH", f"passengers/{passenger_id}/{action}", auth=True)

    def discounts(self) -> List[Dict[str, Any]]:
        """List available discounts."""
        self.require_auth()
        res = self._request("GET", "discounts", auth=True)
        if isinstance(res, dict):
            items = res.get("discounts")
            return items if isinstance(items, list) else []
        return res if isinstance(res, list) else []

    def payment_methods(self) -> List[Dict[str, Any]]:
        """List available payment methods / wallet entries."""
        self.require_auth()
        res = self._request("GET", "payment_methods", auth=True)
        items = res.get("payment_methods") if isinstance(res, dict) else res
        return filter_payment_methods({"payment_methods": items if isinstance(items, list) else []})["payment_methods"]
