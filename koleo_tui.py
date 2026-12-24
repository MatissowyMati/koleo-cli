#!/usr/bin/env python3
"""Koleo full-screen curses TUI entrypoint."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from koleo.tui import run


if __name__ == "__main__":
    run()
