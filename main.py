#!/usr/bin/env python3
"""SysPulse launcher — supports --tab and --fullscreen CLI flags.

Examples:
    syspulse                          # normal window, overview tab
    syspulse --tab gpu --fullscreen   # jump straight to the GPU tab
    python3 -m syspulse --tab net     # module form (from repo root)
"""
import os
import sys

# make the package importable when running main.py directly
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from syspulse.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())