"""Paper trigger evaluation from historical candles and current quotes."""

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import re
import time as clock

from ledger import now, paise
from market import MarketError


IST = ZoneInfo("Asia/Kolkata")


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def local_stamp(value):
    return instant(value).astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")


def candle_parts(row):
    if not isinstance(row, list) or len(row) < 5:
        raise MarketError("Malformed historical candle")
    when = instant(row[0])
    return when, paise(row[1]), paise(row[2]), paise(row[3]), paise(row[4])


class Engine:
    def __init__(self, ledger, market):
        self.ledger = ledger
        self.market = market

    def register(self, symbol):
        symbol = symbol.upper()
        if ":" not in symbol:
            symbol = "NSE:" + symbol
        if not re.fullmatch(r"(?:NSE|BSE):[A-Z0-9&._+\-]{1,40}", symbol):
            raise ValueError("Use an NSE/BSE cash equity symbol, such as NSE:INFY")
        item = self.ledger.one("SELECT * FROM instruments WHERE symbol=?", (symbol,))
        if not item:
            resolved = self.market.resolve(symbol)
            self.ledger.register(symbol, resolved.get("name") or resolved["tradingsymbol"], int(resolved["instrument_token"]))
        return symbol

    def current_price(self, symbol):
        quotes = self.market.quotes([symbol])
        quote = quotes.get(symbol)
        if not quote or not quote.get("last_price"):
            raise MarketError(f"No current quote for {symbol}")
        self.ledger.observe(symbol, quote["last_price"], quote.get("ohlc", {}).get("close"))
        return quote["last_price"]

    def manual_buy(self, symbol, amount_qty, target=None, stop=None):
        symbol = self.register(symbol)
        price = self.current_price(symbol)
        self.ledger.buy(symbol, amount_qty, price, target=target, stop=stop)
        return f"Paper bought {amount_qty} {symbol} at ₹{price:,.2f}"

    def manual_sell(self, symbol, amount_qty):
        symbol = self.register(symbol)
        price = self.current_price(symbol)
        self.ledger.sell(symbol, amount_qty, price)
        return f"Paper sold {amount_qty} {symbol} at ₹{price:,.2f}"

    def entry_order(self, symbol, amount_qty, limit, target=None, stop=None):
        symbol = self.register(symbol)
        number = self.ledger.entry_order(symbol, amount_qty, limit, target, stop)
        return f"Paper entry order #{number} created"

    def exit_order(self, symbol, amount_qty, target=None, stop=None):
        symbol = self.register(symbol)
        number = self.ledger.exit_order(symbol, amount_qty, target, stop)
        return f"Paper exit order #{number} created"

    def add_alert(self, symbol, direction, price):
        symbol = self.register(symbol)
        number = self.ledger.add_alert(symbol, direction, price)
        return f"Paper alert #{number} created"

    def _eligible(self, created_at, when, interval):
        created = instant(created_at)
        if interval == "minute":
            return when >= created
        day = when.astimezone(IST).date()
        created_local = created.astimezone(IST)
        return day > created_local.date() or (day == created_local.date() and created_local.time() <= time(9, 15))

    def _bar(self, symbol, when, opening, high, low, close, source, interval):
        stamp = when.astimezone(timezone.utc).isoformat(timespec="seconds")
        events = []
        self.ledger.observe(symbol, opening / 100, at=stamp)

        # Existing exits first, so an entry and exit are never inferred from the
        # same historical bar when their intrabar ordering is unknown.
        for order in self.ledger.rows("SELECT * FROM paper_orders WHERE symbol=? AND kind='exit' AND status='active' ORDER BY id", (symbol,)):
            if not self._eligible(order["created_at"], when, interval):
                continue
            target_hit = order["target"] is not None and high >= order["target"]
            stop_hit = order["stop"] is not None and low <= order["stop"]
            if not (target_hit or stop_hit):
                continue
            ambiguous = target_hit and stop_hit
            if stop_hit:
                price = min(order["stop"], opening) if opening <= order["stop"] else order["stop"]
                reason = "stop (both touched; conservative)" if ambiguous else "stop"
            else:
                price = max(order["target"], opening) if opening >= order["target"] else order["target"]
                reason = "target"
            self.ledger.sell(symbol, order["qty"], price / 100, source=f"{source}:{reason}", order_id=order["id"], at=stamp)
            with self.ledger.db:
                self.ledger.db.execute("UPDATE paper_orders SET status='filled',filled_at=?,fill_price=?,source=?,note=? WHERE id=?", (stamp,price,source,reason,order["id"]))
            events.append(f"Exit #{order['id']} {symbol} {reason} at ₹{price/100:,.2f}")

        for order in self.ledger.rows("SELECT * FROM paper_orders WHERE symbol=? AND kind='entry' AND status='active' ORDER BY id", (symbol,)):
            if not self._eligible(order["created_at"], when, interval) or low > order["entry_limit"]:
                continue
            price = min(order["entry_limit"], opening) if opening <= order["entry_limit"] else order["entry_limit"]
            try:
                self.ledger.buy(symbol, order["qty"], price / 100, source=source, order_id=order["id"], target=order["target"] / 100 if order["target"] else None, stop=order["stop"] / 100 if order["stop"] else None, at=stamp)
            except ValueError as exc:
                events.append(f"Entry #{order['id']} skipped: {exc}")
                continue
            with self.ledger.db:
                self.ledger.db.execute("UPDATE paper_orders SET status='filled',filled_at=?,fill_price=?,source=? WHERE id=?", (stamp,price,source,order["id"]))
            events.append(f"Entry #{order['id']} {symbol} at ₹{price/100:,.2f}")

        for alert in self.ledger.rows("SELECT * FROM alerts WHERE symbol=? AND status='active' ORDER BY id", (symbol,)):
            if not self._eligible(alert["created_at"], when, interval):
                continue
            hit = high >= alert["price"] if alert["direction"] == "above" else low <= alert["price"]
            if hit:
                with self.ledger.db:
                    self.ledger.db.execute("UPDATE alerts SET status='triggered',triggered_at=?,source=? WHERE id=?", (stamp,source,alert["id"]))
                events.append(f"Alert #{alert['id']} {symbol} triggered")
        self.ledger.observe(symbol, close / 100, at=stamp)
        return events

    def _historical(self, symbols):
        events, warnings = [], []
        last = self.ledger.get_meta("last_full_sync")
        now_ist = datetime.now(IST)
        for symbol in symbols:
            item = self.ledger.one("SELECT token FROM instruments WHERE symbol=?", (symbol,))
            if not item:
                continue
            created = self.ledger.one("SELECT MIN(created_at) at FROM paper_orders WHERE symbol=? AND status='active'", (symbol,))
            alert = self.ledger.one("SELECT MIN(created_at) at FROM alerts WHERE symbol=? AND status='active'", (symbol,))
            lot = self.ledger.one("SELECT MIN(opened_at) at FROM lots WHERE symbol=? AND qty_open>0", (symbol,))
            dates = [v for v in (created["at"], alert["at"], lot["at"]) if v]
            if last:
                dates = [last]
            if not dates:
                continue
            start = min(instant(v) for v in dates).astimezone(IST)
            try:
                recent_day = now_ist.date() - timedelta(days=7)
                if start.date() < recent_day:
                    rows = self.market.candles(item["token"], "day", start.strftime("%Y-%m-%d 00:00:00"), recent_day.strftime("%Y-%m-%d 00:00:00"))
                    for row in rows:
                        when, opening, high, low, close = candle_parts(row)
                        if when.astimezone(IST).date() < recent_day:
                            events += self._bar(symbol,when,opening,high,low,close,"history:day","day")
                    clock.sleep(0.36)
                recent_start = max(start, datetime.combine(recent_day, time(9,15), IST))
                if recent_start.date() < now_ist.date():
                    rows = self.market.candles(item["token"], "15minute", recent_start.strftime("%Y-%m-%d %H:%M:%S"), now_ist.strftime("%Y-%m-%d 00:00:00"))
                    for row in rows:
                        when, opening, high, low, close = candle_parts(row)
                        if when.astimezone(IST).date() < now_ist.date():
                            events += self._bar(symbol,when,opening,high,low,close,"history:15minute","minute")
                    clock.sleep(0.36)
                minute_start = max(start, datetime.combine(now_ist.date(), time(9,15), IST))
                if minute_start < now_ist:
                    rows = self.market.candles(item["token"], "minute", minute_start.strftime("%Y-%m-%d %H:%M:%S"), now_ist.strftime("%Y-%m-%d %H:%M:%S"))
                    for row in rows:
                        when, opening, high, low, close = candle_parts(row)
                        events += self._bar(symbol,when,opening,high,low,close,"history:minute","minute")
                    clock.sleep(0.36)
            except MarketError as exc:
                warnings.append(f"{symbol}: historical check failed ({exc})")
        if not warnings:
            self.ledger.set_meta("last_full_sync", now())
        return events, warnings

    def sync(self, full=True):
        symbols = self.ledger.active_symbols()
        events, warnings = self._historical(symbols) if full else ([], [])
        quoted = set()
        if symbols:
            try:
                quotes = self.market.quotes(symbols)
                when = datetime.now(timezone.utc)
                for symbol in symbols:
                    quote = quotes.get(symbol)
                    if not quote or not quote.get("last_price"):
                        warnings.append(f"{symbol}: quote unavailable")
                        continue
                    price = paise(quote["last_price"])
                    close = quote.get("ohlc", {}).get("close")
                    self.ledger.observe(symbol, quote["last_price"], close)
                    events += self._bar(symbol,when,price,price,price,price,"quote","minute")
                    quoted.add(symbol)
            except MarketError as exc:
                warnings.append(f"Live quotes unavailable: {exc}")
        held = {row["symbol"] for row in self.ledger.rows("SELECT DISTINCT symbol FROM lots WHERE qty_open>0")}
        missing = sorted(held - quoted)
        if missing:
            warnings.append(f"Valuation snapshot skipped: no quote for {', '.join(missing)}")
        else:
            with self.ledger.db:
                self.ledger.snapshot()
        return events, warnings
