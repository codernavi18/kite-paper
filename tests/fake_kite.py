#!/usr/bin/env python3
"""Local fixture for the read-only market adapter; never calls Kite."""

import json
import os
import sys

args = sys.argv[1:]
if args[:1] == ["--json"]:
    args = args[1:]
if args[:2] == ["market", "resolve"]:
    print(json.dumps({"matches": [{"exchange": "NSE", "tradingsymbol": "INFY", "name": "INFOSYS", "instrument_type": "EQ", "instrument_token": 408065}]}))
elif args[:2] == ["market", "quote"]:
    price = float(os.environ.get("FAKE_PRICE", "100"))
    print(json.dumps({"NSE:INFY": {"last_price": price, "ohlc": {"close": 95.0}, "instrument_token": 408065}}))
elif args[:2] == ["historical", "candles"]:
    print(json.dumps({"candles": []}))
else:
    print(json.dumps({"error": {"message": "unexpected command"}}))
    raise SystemExit(2)
