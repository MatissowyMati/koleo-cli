#!/usr/bin/env python3
"""Koleo MCP server (JSON-RPC 2.0 over stdio) entrypoint."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from koleo.mcp import run


if __name__ == "__main__":
    run()
