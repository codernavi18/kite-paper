"""Read-only adapter to the source-built Kite CLI."""

import json
import os
from pathlib import Path
from shutil import which
import subprocess
import time


class MarketError(RuntimeError):
    pass


class Market:
    def __init__(self, binary=None):
        selected = binary or os.environ.get("KITE_PAPER_MARKET_CLI") or which("kite")
        if not selected:
            raise MarketError("Kite CLI not found; put kite on PATH or set --market-cli PATH")
        self.binary = Path(selected).expanduser()
        self._last_quote_request = None
        if not self.binary.is_file():
            raise MarketError(f"Market CLI not found: {self.binary}")
        if not os.access(self.binary, os.X_OK):
            raise MarketError(f"Market CLI is not executable: {self.binary}")

    def _read(self, *args):
        # This is the entire broker-facing command allowlist. No arbitrary command
        # strings, shell, order, account, GTT, or raw request API is reachable.
        if args[:2] not in (("market", "quote"), ("market", "resolve"), ("historical", "candles")):
            raise MarketError("Disallowed market command")
        if args[:2] == ("market", "quote"):
            if self._last_quote_request is not None:
                time.sleep(max(0, 1.25 - (time.monotonic() - self._last_quote_request)))
            self._last_quote_request = time.monotonic()
        try:
            result = subprocess.run(
                [str(self.binary), "--json", *map(str, args)],
                capture_output=True, text=True, timeout=25, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MarketError(f"Market CLI unavailable ({type(exc).__name__})") from None
        if result.returncode:
            try:
                error = json.loads(result.stdout).get("error", {}).get("message", "request failed")
            except (ValueError, AttributeError):
                error = "request failed"
            raise MarketError(str(error)[:220])
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise MarketError("Market CLI returned invalid JSON") from None

    def resolve(self, symbol):
        result = self._read("market", "resolve", symbol, "--exact", "--limit", "1")
        matches = result.get("matches", []) if isinstance(result, dict) else []
        if not matches:
            raise MarketError(f"Instrument not found: {symbol}")
        item = matches[0]
        if item.get("instrument_type") != "EQ" or item.get("exchange") not in {"NSE", "BSE"}:
            raise MarketError("Only NSE/BSE cash equities are supported")
        return item

    def quotes(self, symbols):
        if not symbols:
            return {}
        data = self._read("market", "quote", *sorted(set(symbols)))
        if not isinstance(data, dict):
            raise MarketError("Unexpected quote response")
        return {symbol: value for symbol, value in data.items() if isinstance(value, dict)}

    def candles(self, token, interval, start, end):
        data = self._read(
            "historical", "candles", "--instrument-token", token,
            "--interval", interval, "--from", start, "--to", end,
        )
        rows = data.get("candles", []) if isinstance(data, dict) else []
        if not isinstance(rows, list):
            raise MarketError("Unexpected candle response")
        return rows
