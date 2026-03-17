#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Entry point for `python -m ksa`
"""
import sys
import os

# Force UTF-8 output on Windows (default is cp1252)
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Add project root to path so both `ksa` package and `ksa.py` are importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ksa as _ksa_entry
_ksa_entry.main()
