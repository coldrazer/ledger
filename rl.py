#!/usr/bin/env python3
"""Run Receipt Ledger from its folder without installing it:  python rl.py serve --open"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from receipt_ledger.__main__ import main  # noqa: E402

main()
