#!/usr/bin/env python3
"""Convenience top-level runner: `python openbill.py serve`."""

from openbill.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
