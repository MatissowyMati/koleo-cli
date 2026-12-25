#!/usr/bin/env python3
"""Koleo full-screen curses TUI entrypoint (with optional --login helper)."""

import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from koleo.api import ApiError, KoleoClient
from koleo.tui import run


def _cli_login() -> int:
    email = input("Email koleo.pl: ").strip()
    password = getpass.getpass("Hasło: ")
    otp = input("Kod 2FA (Enter jeśli brak): ").strip() or None
    client = KoleoClient(token="")
    try:
        res = client.login(email, password, otp_code=otp, remember=True)
    except (ApiError, ValueError) as exc:
        print(f"Błąd logowania: {exc}", file=sys.stderr)
        return 1
    print(f"Zalogowano jako {res.get('email')}. Sesja zapisana (TUI + MCP).")
    if res.get("remembered_in_keychain"):
        print("Dane logowania zapisane bezpiecznie w macOS Keychain.")
    return 0


if __name__ == "__main__":
    if "--login" in sys.argv[1:]:
        raise SystemExit(_cli_login())
    run()
