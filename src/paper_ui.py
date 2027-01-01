"""Interactive, paper-only curses workspace with menus and modal forms."""

import curses
import time

from ledger import paise, rupees
from market import MarketError


TABS = ("Overview", "Portfolio", "Funds", "Progress", "GTT", "Alerts", "History", "Transactions")
TAB_LABELS = ("Home", "Hold", "Funds", "Chart", "GTT", "Alerts", "History", "Cash")
RESET_FIRST = "RESET"
RESET_FINAL = "DELETE PAPER ACCOUNT"
ACTION_LABELS = (
    ("deposit", "Add paper cash", "d"),
    ("withdraw", "Withdraw paper cash", "w"),
    ("buy", "Buy shares at current quote", "b"),
    ("sell", "Sell held shares at current quote", "s"),
    ("entry", "Place limit buy with optional OCO", "g"),
    ("exit", "Attach target / stop to holdings", "e"),
    ("alert", "Create price alert", "a"),
    ("cancel_order", "Cancel paper order", "x"),
    ("cancel_alert", "Cancel price alert", "x"),
    ("reset", "Reset all paper account data", ""),
)

FORM_FIELDS = {
    "deposit": (("Amount (₹)", "amount", "text"), ("Note (optional)", "note", "text")),
    "withdraw": (("Amount (₹)", "amount", "text"), ("Note (optional)", "note", "text")),
    "buy": (("Symbol", "symbol", "text"), ("Shares", "qty", "text"), ("Target sell (optional)", "target", "text"), ("Stop loss (optional)", "stop", "text")),
    "sell": (("Symbol", "symbol", "text"), ("Shares", "qty", "text")),
    "entry": (("Symbol", "symbol", "text"), ("Shares", "qty", "text"), ("Buy limit (₹)", "limit", "text"), ("Target sell (optional)", "target", "text"), ("Stop loss (optional)", "stop", "text")),
    "exit": (("Symbol", "symbol", "text"), ("Shares", "qty", "text"), ("Target sell (optional)", "target", "text"), ("Stop loss (optional)", "stop", "text")),
    "alert": (("Symbol", "symbol", "text"), ("Trigger when price is", "direction", "choice"), ("Price (₹)", "price", "text")),
    "cancel_order": (("Paper order ID", "id", "text"),),
    "cancel_alert": (("Alert ID", "id", "text"),),
}

FORM_HINTS = {
    "deposit": "Adds simulated cash to the paper ledger.",
    "withdraw": "Removes simulated cash; active buy orders reserve cash.",
    "buy": "Simulated immediate fill at the latest Kite quote.",
    "sell": "Simulated immediate sale of unreserved paper shares.",
    "entry": "A local buy trigger. Target and stop become an OCO exit after fill.",
    "exit": "A local OCO exit for shares already held on paper.",
    "alert": "Checked while open and at next startup using historical candles.",
    "cancel_order": "Cancels an active local paper order only.",
    "cancel_alert": "Cancels an active local paper alert only.",
}

FOOTERS = {
    "Overview": "←/→ tabs   d cash   b buy   g limit   a alert   Ctrl-K actions   ? help   q quit",
    "Portfolio": "←/→ tabs   b buy   s sell   e OCO exit   Enter lots   Ctrl-K actions   q quit",
    "Funds": "←/→ tabs   d add cash   w withdraw   Ctrl-K actions   r sync   q quit",
    "Progress": "←/→ tabs   d add cash   w withdraw   Ctrl-K actions   r sync   q quit",
    "GTT": "←/→ tabs   g limit buy   e OCO exit   x cancel   Ctrl-K actions   q quit",
    "Alerts": "←/→ tabs   a new alert   x cancel   Ctrl-K actions   r sync   q quit",
    "History": "←/→ tabs   b buy   Ctrl-K actions   r sync   q quit",
    "Transactions": "←/→ tabs   d add cash   w withdraw   Ctrl-K actions   r sync   q quit",
}

HELP = (
    "Press 1-8 to open a view, or ←/→ or Tab / Shift+Tab to cycle views.",
    "Press Ctrl-K to choose an action from the on-screen menu.",
    "d add cash   w withdraw   b buy   s sell   g limit buy",
    "e target/stop exit   a alert   x cancel selected order or alert",
    "Up/Down select rows. Left/Right switch tabs.",
    "Enter on a portfolio holding expands or hides its entry lots.",
    "r checks missed triggers. q exits. Esc closes a popup.",
    "",
    "Every balance, holding, trade, order, and alert here is PAPER ONLY.",
    "Forms never send broker orders. Market data comes from read calls.",
    "When one candle crosses both OCO levels, the stop wins.",
    "Reset account: Ctrl-K actions; two typed confirmations are required.",
)


def theme():
    if not curses.has_colors():
        return
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    for number, foreground, background in (
        (1, curses.COLOR_CYAN, bg),
        (2, curses.COLOR_GREEN, bg),
        (3, curses.COLOR_RED, bg),
        (4, curses.COLOR_YELLOW, bg),
        (5, curses.COLOR_WHITE, bg),
        (6, curses.COLOR_BLACK, curses.COLOR_CYAN),
        (7, curses.COLOR_BLACK, curses.COLOR_WHITE),
        (8, curses.COLOR_MAGENTA, bg),
        (9, curses.COLOR_BLACK, curses.COLOR_GREEN),
        (10, curses.COLOR_WHITE, curses.COLOR_RED),
    ):
        curses.init_pair(number, foreground, background)


def color(number):
    return curses.color_pair(number) if curses.has_colors() else 0


def put(win, y, x, value, limit=None, attr=0):
    height, width = win.getmaxyx()
    if y < 0 or y >= height or x < 0 or x >= width:
        return
    text = str(value)
    count = min(width - x - 1, len(text)) if limit is None else min(limit, width - x - 1)
    if count <= 0:
        return
    try:
        win.addnstr(y, x, text, count, attr)
    except curses.error:
        pass


def panel(win, y, x, height, width, title, active=False):
    if height < 3 or width < 4:
        return
    try:
        win.attron(color(1) if active else color(5))
        win.addch(y, x, curses.ACS_ULCORNER)
        win.hline(y, x + 1, curses.ACS_HLINE, width - 2)
        win.addch(y, x + width - 1, curses.ACS_URCORNER)
        win.vline(y + 1, x, curses.ACS_VLINE, height - 2)
        win.vline(y + 1, x + width - 1, curses.ACS_VLINE, height - 2)
        win.addch(y + height - 1, x, curses.ACS_LLCORNER)
        win.hline(y + height - 1, x + 1, curses.ACS_HLINE, width - 2)
        win.addch(y + height - 1, x + width - 1, curses.ACS_LRCORNER)
        win.attroff(color(1) if active else color(5))
    except curses.error:
        return
    put(win, y, x + 2, f" {title} ", width - 4, color(1) | curses.A_BOLD)


def signed_color(value):
    return color(2) if value > 0 else color(3) if value < 0 else color(5)


def row_color(net, selected=False):
    if net is not None and net > 0:
        return 9 if selected else 2
    if net is not None and net < 0:
        return 10 if selected else 3
    return 7 if selected else 5


def metric(win, y, x, height, width, title, value, detail="", tone=0):
    panel(win, y, x, height, width, title)
    put(win, y + 2, x + 2, value, width - 4, (tone or color(5)) | curses.A_BOLD)
    if detail and height > 4:
        put(win, y + 3, x + 2, detail, width - 4, curses.A_DIM)


def summary(ledger):
    holdings = ledger.portfolio()
    invested = sum(row["invested"] for row in holdings)
    value = sum(row["qty"] * (row["mark"] or 0) for row in holdings)
    day = sum(row["qty"] * ((row["mark"] or 0) - (row["previous_close"] or row["mark"] or 0)) for row in holdings)
    cash = ledger.cash()
    return holdings, cash, value, invested, day


def table(win, y, x, height, width, title, rows, offset=0, cursor=1, selectable=False):
    panel(win, y, x, height, width, title, active=selectable)
    capacity = max(0, height - 2)
    for index, row in enumerate(rows[offset:offset + capacity]):
        row_index = offset + index
        text, net = row if isinstance(row, tuple) else (row, None)
        selected = selectable and row_index == cursor and row_index > 0
        attr = color(1) | curses.A_BOLD if row_index == 0 else color(row_color(net, selected))
        if selected:
            attr |= curses.A_BOLD
        put(win, y + index + 1, x + 2, text, width - 4, attr)
    if len(rows) > capacity and capacity > 1:
        put(win, y + height - 2, x + width - 13, f"{min(len(rows),offset+capacity)}/{len(rows)}", 10, color(4))


def screen(stdscr, tab, ledger, table_lines, expanded, offsets, cursors, status):
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    if width < 72 or height < 20:
        put(stdscr, 0, 0, "Kite Paper needs a terminal of at least 72x20.", width - 1, color(4))
        stdscr.refresh()
        return 0
    put(stdscr, 0, 0, " kite paper ", 14, color(1) | curses.A_BOLD)
    put(stdscr, 0, max(15, width - 16), " PAPER ONLY ", 14, color(2) | curses.A_BOLD)
    x = 1
    for i, label in enumerate(TAB_LABELS):
        text = f" {i + 1} {label} "
        if x + len(text) >= width - 1:
            break
        put(stdscr, 1, x, text, len(text), color(6) | curses.A_BOLD if i == tab else color(5) | curses.A_DIM)
        x += len(text) + 1
    holdings, cash, value, invested, day = summary(ledger)
    open_orders = ledger.one("SELECT COUNT(*) n FROM paper_orders WHERE status='active'")["n"]
    put(stdscr, 2, 2, f"Equity {rupees(cash + value)}   Cash {rupees(cash)}   Holdings {len(holdings)}   Open GTT {open_orders}", width - 3, color(5))
    current = TABS[tab]
    body_y, body_h = 4, height - 7
    rows = []
    if current == "Overview":
        gap = 1
        card_w = (width - 5) // 4
        values = (
            ("Paper equity", rupees(cash + value), f"{len(holdings)} holdings", color(1)),
            ("Holdings", rupees(value), f"invested {rupees(invested)}", color(5)),
            ("Day P/L", rupees(day), "from previous close", signed_color(day)),
            ("Cash ready", rupees(cash - ledger.reserved_cash()), f"{rupees(ledger.reserved_cash())} reserved", color(2)),
        )
        for i, (title, amount, detail, tone) in enumerate(values):
            card_x = 1 + i * (card_w + gap)
            actual_w = width - card_x - 1 if i == 3 else card_w
            metric(stdscr, body_y, card_x, 5, actual_w, title, amount, detail, tone)
        lower_y, lower_h = body_y + 6, body_h - 6
        left_w = max(36, (width * 3) // 5)
        preview = ["SYMBOL          QTY       VALUE       P/L%"]
        for item in holdings:
            worth = item["qty"] * (item["mark"] or 0)
            net = worth - item["invested"] if item["mark"] is not None else None
            change = f"{net*100/item['invested']:+.2f}%" if net is not None else "-"
            preview.append((f"{item['symbol']:<14} {item['qty']:>5} {rupees(worth) if net is not None else '-':>12} {change:>8}", net))
        if len(preview) == 1:
            preview.append("No paper holdings yet. Press d to add cash, then b to buy.")
        table(stdscr, lower_y, 1, lower_h, left_w, "Portfolio", preview)
        activity = ["OPEN PAPER ORDERS"]
        for item in ledger.rows("SELECT id,kind,symbol,qty FROM paper_orders WHERE status='active' ORDER BY id DESC LIMIT 6"):
            activity.append(f"#{item['id']} {item['kind']:<5} {item['symbol']:<12} x{item['qty']}")
        activity.append("PRICE ALERTS")
        for item in ledger.rows("SELECT id,symbol,direction,price FROM alerts WHERE status='active' ORDER BY id DESC LIMIT 5"):
            activity.append(f"#{item['id']} {item['symbol']} {item['direction']} {rupees(item['price'])}")
        if len(activity) == 2:
            activity.append("No active orders or alerts.")
        table(stdscr, lower_y, left_w + 2, lower_h, width - left_w - 3, "Activity", activity)
    elif current == "Funds":
        left_w = max(46, width // 2)
        values = (
            ("Paper cash", cash),
            ("Reserved for buy orders", ledger.reserved_cash()),
            ("Available paper cash", cash - ledger.reserved_cash()),
            ("Invested cost", invested),
            ("Holdings value", value),
            ("Total paper equity", cash + value),
        )
        panel(stdscr, body_y, 1, body_h, left_w, "Funds | simulated rupees")
        step = 2 if body_h >= 16 else 1
        for index, (label, amount) in enumerate(values):
            row_y = body_y + 2 + index * step
            if row_y >= body_y + body_h - 1:
                break
            put(stdscr, row_y, 3, label, left_w - 21, color(1) if index in (2, 5) else color(5))
            put(stdscr, row_y, left_w - 17, rupees(amount), 16, color(2) if index in (2, 5) else color(5))
        recent = table_lines("Transactions", ledger, set())[:max(2, body_h - 2)]
        table(stdscr, body_y, left_w + 2, body_h, width - left_w - 3, "Cash movements", recent)
    else:
        label = "Cash movements" if current == "Transactions" else current
        rows = table_lines(current, ledger, expanded, width - 6, current == "Portfolio")
        selectable = current in ("Portfolio", "GTT", "Alerts")
        table(stdscr, body_y, 1, body_h, width - 2, label, rows, offsets[tab], cursors[tab], selectable)
    footer = FOOTERS[current]
    put(stdscr, height - 2, 0, " " * (width - 1), width - 1, curses.A_REVERSE)
    put(stdscr, height - 2, 1, footer, width - 3, color(6) | curses.A_BOLD)
    status_tone = color(3) if status.startswith(("Error", "Offline", "Warning")) else color(4)
    put(stdscr, height - 1, 1, status or "Paper workspace ready", width - 3, status_tone)
    stdscr.refresh()
    return len(rows)


def center_box(stdscr, title, height, width):
    screen_h, screen_w = stdscr.getmaxyx()
    width = min(width, screen_w - 4)
    height = min(height, screen_h - 4)
    if width < 40 or height < 7:
        return None
    top, left = (screen_h - height) // 2, (screen_w - width) // 2
    window = stdscr.derwin(height, width, top, left)
    window.erase()
    window.bkgd(" ", color(5))
    window.box()
    put(window, 0, 2, f" {title} ", width - 4, color(1) | curses.A_BOLD)
    return window


def help_popup(stdscr):
    stdscr.timeout(-1)
    try:
        window = center_box(stdscr, "Paper terminal | keyboard guide", len(HELP) + 5, 78)
        if window is None:
            return
        for i, line in enumerate(HELP):
            put(window, i + 2, 2, line, window.getmaxyx()[1] - 4, color(2) if "PAPER ONLY" in line else color(5))
        put(window, window.getmaxyx()[0] - 2, 2, "Press any key to close", 28, color(1))
        window.refresh()
        stdscr.getch()
    finally:
        stdscr.timeout(1000)


def action_palette(stdscr):
    selected = 0
    stdscr.timeout(-1)
    try:
        while True:
            window = center_box(stdscr, "Actions | select with arrows and Enter", len(ACTION_LABELS) + 6, 64)
            if window is None:
                return None
            put(window, 1, 2, "Every action changes only the local paper ledger.", 58, color(4))
            for i, (_, label, hotkey) in enumerate(ACTION_LABELS):
                tone = color(7) | curses.A_BOLD if i == selected else color(5)
                put(window, i + 3, 3, f"{hotkey:<3} {label}".ljust(54), 54, tone)
            put(window, window.getmaxyx()[0] - 2, 2, "Enter open form   Esc close", 55, color(1))
            window.refresh()
            key = stdscr.getch()
            if key in (27, ord("q")):
                return None
            if key in (curses.KEY_UP, ord("k")):
                selected = (selected - 1) % len(ACTION_LABELS)
            elif key in (curses.KEY_DOWN, ord("j")):
                selected = (selected + 1) % len(ACTION_LABELS)
            elif key in (10, 13, curses.KEY_ENTER):
                return ACTION_LABELS[selected][0]
    finally:
        stdscr.timeout(1000)


def confirmation(stdscr, message):
    stdscr.timeout(-1)
    try:
        window = center_box(stdscr, "Confirm paper cancellation", 8, 62)
        if window is None:
            return False
        put(window, 2, 2, message, 56, color(4))
        put(window, 4, 2, "Press y to cancel this paper item, any other key to keep it.", 56, color(5))
        window.refresh()
        return stdscr.getch() in (ord("y"), ord("Y"))
    finally:
        stdscr.timeout(1000)


def reset_phrase(stdscr, ledger, step, phrase, summary):
    typed = ""
    stdscr.timeout(-1)
    try:
        while True:
            window = center_box(stdscr, f"PAPER RESET | confirmation {step} of 2", 11, 72)
            if window is None:
                return False
            width = window.getmaxyx()[1]
            path = str(ledger.path)
            max_path = width - len("Database: ") - 4
            if len(path) > max_path:
                path = "..." + path[-(max_path - 3):]
            put(window, 2, 2, f"Database: {path}", width - 4, color(5))
            put(window, 3, 2, summary, width - 4, color(4))
            put(window, 5, 2, f"Type {phrase} exactly, then press Enter:", width - 4, color(3))
            put(window, 6, 2, (" " + typed).ljust(width - 5), width - 4, color(7))
            put(window, 8, 2, "Esc cancels. This clears only the local paper account.", width - 4, color(5))
            window.refresh()
            key = stdscr.get_wch()
            if key in ("\x1b", 27):
                return False
            if key in ("\n", "\r", curses.KEY_ENTER):
                return typed == phrase
            if key in ("\x15", 21):
                typed = ""
            elif key in (curses.KEY_BACKSPACE, "\x7f", "\b", 127, 8):
                typed = typed[:-1]
            elif isinstance(key, str) and key.isprintable() and len(typed) < len(phrase):
                typed += key
    finally:
        stdscr.timeout(1000)


def reset_dialog(stdscr, ledger):
    before = ledger.reset_summary()
    version = ledger.data_version()
    summary = (f"Cash {rupees(before['cash'])} | shares {before['shares']} | "
               f"orders {before['orders']} | alerts {before['alerts']}")
    if not reset_phrase(stdscr, ledger, 1, RESET_FIRST, summary):
        return "Reset cancelled; paper data unchanged."
    if not reset_phrase(stdscr, ledger, 2, RESET_FINAL, "Final confirmation: all paper history will be removed."):
        return "Reset cancelled; paper data unchanged."
    if ledger.reset_summary() != before:
        return "Reset cancelled: paper data changed during confirmation."
    try:
        ledger.reset(expected_version=version)
    except ValueError as exc:
        return f"Error: {exc}"
    return "Paper account reset: zero cash, no holdings, orders, alerts, or history."


def apply_action(action, values, ledger, engine):
    optional = lambda key: values.get(key, "").strip() or None
    if action == "deposit":
        ledger.transfer("deposit", values["amount"], values.get("note", ""))
        return f"Added {rupees(paise(values['amount']))} paper cash"
    if action == "withdraw":
        ledger.transfer("withdrawal", values["amount"], values.get("note", ""))
        return f"Withdrew {rupees(paise(values['amount']))} paper cash"
    if action == "buy":
        return engine.manual_buy(values["symbol"], int(values["qty"]), optional("target"), optional("stop"))
    if action == "sell":
        return engine.manual_sell(values["symbol"], int(values["qty"]))
    if action == "entry":
        return engine.entry_order(values["symbol"], int(values["qty"]), values["limit"], optional("target"), optional("stop"))
    if action == "exit":
        return engine.exit_order(values["symbol"], int(values["qty"]), optional("target"), optional("stop"))
    if action == "alert":
        return engine.add_alert(values["symbol"], values["direction"], values["price"])
    if action == "cancel_order":
        ledger.cancel_order(int(values["id"]))
        return f"Paper order #{values['id']} cancelled"
    if action == "cancel_alert":
        ledger.cancel_alert(int(values["id"]))
        return f"Paper alert #{values['id']} cancelled"
    raise ValueError("Unknown paper action")


def action_form(stdscr, action, defaults, ledger, engine):
    spec = FORM_FIELDS[action]
    title = next(label for key, label, _ in ACTION_LABELS if key == action)
    values = {key: str(defaults.get(key, "")) for _, key, _ in spec}
    if action == "alert" and not values["direction"]:
        values["direction"] = "above"
    selected, error = 0, ""
    stdscr.timeout(-1)
    try:
        while True:
            window = center_box(stdscr, f"PAPER | {title}", len(spec) + 8, 72)
            if window is None or window.getmaxyx()[0] < len(spec) + 7:
                return "Error: enlarge terminal to use forms"
            width = window.getmaxyx()[1]
            put(window, 1, 2, FORM_HINTS[action], width - 4, color(4))
            for i, (label, key, kind) in enumerate(spec):
                y = 3 + i
                put(window, y, 3, label, 28, color(1) if i == selected else color(5))
                value = values[key]
                if kind == "choice":
                    value = "< " + value.upper() + " >"
                put(window, y, 32, (" " + value).ljust(width - 35), width - 35, color(7) if i == selected else color(5))
            put(window, window.getmaxyx()[0] - 3, 3, error[:width - 7], width - 7, color(3))
            put(window, window.getmaxyx()[0] - 2, 3, "Tab next  Enter next/save  Ctrl-S save  Ctrl-U clear  Esc cancel", width - 7, color(1))
            window.refresh()
            key = stdscr.get_wch()
            if key in ("\x1b", 27):
                return "Cancelled"
            if key in ("\t", 9):
                selected = (selected + 1) % len(spec)
                continue
            if key == curses.KEY_BTAB:
                selected = (selected - 1) % len(spec)
                continue
            if key in ("\n", "\r", curses.KEY_ENTER, "\x13", 19):
                if selected < len(spec) - 1 and key not in ("\x13", 19):
                    selected += 1
                    continue
                try:
                    if action in ("cancel_order", "cancel_alert"):
                        if not confirmation(stdscr, f"Cancel local paper item #{values['id']}?"):
                            return "Cancellation kept"
                        stdscr.timeout(-1)
                    result = apply_action(action, values, ledger, engine)
                    return result
                except (ValueError, MarketError, KeyError) as exc:
                    error = str(exc)
                    continue
            _, field, kind = spec[selected]
            if kind == "choice":
                if key in (curses.KEY_LEFT, curses.KEY_RIGHT, " "):
                    values[field] = "below" if values[field] == "above" else "above"
                continue
            if key in ("\x15", 21):
                values[field] = ""
            elif key in (curses.KEY_BACKSPACE, "\x7f", "\b", 127, 8):
                values[field] = values[field][:-1]
            elif isinstance(key, str) and key.isprintable() and len(values[field]) < 80:
                values[field] += key
    finally:
        stdscr.timeout(1000)


def selected_defaults(tab, ledger, table_lines, expanded, cursor):
    defaults = {}
    current = TABS[tab]
    if current == "Portfolio":
        lines = table_lines("Portfolio", ledger, expanded)
        if 0 <= cursor < len(lines):
            symbol = lines[cursor].split()[0]
            if symbol.startswith(("NSE:", "BSE:")):
                defaults["symbol"] = symbol
                position = next((row for row in ledger.portfolio() if row["symbol"] == symbol), None)
                if position:
                    defaults["qty"] = str(position["qty"] - ledger.reserved_qty(symbol))
    elif current in ("GTT", "Alerts"):
        lines = table_lines(current, ledger, expanded)
        if 0 < cursor < len(lines):
            item = lines[cursor].split()[0]
            if item.isdigit():
                defaults["id"] = item
    return defaults


def sync_status(events, warnings, fallback):
    detail = "; ".join((events + warnings)[-3:])
    return ("Warning: " if warnings else "") + detail if detail else fallback


class QuotePoller:
    """Keep the interactive quote cadence below a request per second."""

    def __init__(self):
        self.last_at = time.monotonic()
        self.failures = 0
        self.paused = False
        self.delay = 0

    def defer(self):
        self.last_at = time.monotonic()

    def due(self, tab, now=None):
        now = time.monotonic() if now is None else now
        interval = 2 if TABS[tab] in ("Portfolio", "GTT") else 10
        return not self.paused and now - self.last_at >= max(interval, self.delay)

    def record(self, warnings):
        self.defer()
        quote_errors = [str(w).lower() for w in warnings if "quote" in str(w).lower()]
        if not quote_errors:
            self.failures = 0
            self.delay = 0
            self.paused = False
            return
        detail = " ".join(quote_errors)
        if any(word in detail for word in ("session expired", "token expired", "invalid access token", "invalid api_key", "tokenexception", "not authenticated", "login required", "authentication required", "invalid token", "unauthorized", "401")):
            self.paused = True
            return
        self.paused = False
        self.failures += 1
        base = 30 if any(word in detail for word in ("429", "too many requests", "rate limit", "throttle", "403", "forbidden")) else 10
        self.delay = min(120, base * (2 ** min(self.failures - 1, 4)))


def run(stdscr, ledger, engine, table_lines):
    theme()
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.keypad(True)
    stdscr.timeout(1000)
    tab, expanded = 0, set()
    offsets, cursors = [0] * len(TABS), [1] * len(TABS)
    poller = QuotePoller()
    status = "Checking missed paper triggers and live quotes..."
    screen(stdscr, tab, ledger, table_lines, expanded, offsets, cursors, status)
    try:
        events, warnings = engine.sync(full=True)
        status = sync_status(events, warnings, "Ready. Everything in this workspace is simulated.")
        poller.record(warnings)
        if poller.paused:
            status += " Log in with kite auth login, then press r."
    except (ValueError, MarketError) as exc:
        status = f"Offline: {exc}"
        poller.record([f"Live quotes unavailable: {exc}"])
        if poller.paused:
            status += " Log in with kite auth login, then press r."
    while True:
        count = screen(stdscr, tab, ledger, table_lines, expanded, offsets, cursors, status)
        key = stdscr.getch()
        if key in (ord("q"),):
            return
        if ord("1") <= key <= ord("8"):
            tab = key - ord("1")
        elif key in (9, curses.KEY_BTAB):
            tab = (tab + (-1 if key == curses.KEY_BTAB else 1)) % len(TABS)
        elif key in (curses.KEY_DOWN, ord("j")):
            cursors[tab] = min(max(1,count-1), cursors[tab] + 1)
            visible = max(1, stdscr.getmaxyx()[0] - 9)
            offsets[tab] = max(offsets[tab], cursors[tab] - visible + 1)
        elif key in (curses.KEY_UP, ord("k")):
            cursors[tab] = max(1, cursors[tab] - 1)
            offsets[tab] = min(offsets[tab], cursors[tab])
        elif key in (curses.KEY_RIGHT, curses.KEY_LEFT):
            tab = (tab + (1 if key == curses.KEY_RIGHT else -1)) % len(TABS)
        elif key in (10, 13, curses.KEY_ENTER) and TABS[tab] == "Portfolio":
            defaults = selected_defaults(tab, ledger, table_lines, expanded, cursors[tab])
            if defaults.get("symbol"):
                expanded.symmetric_difference_update({defaults["symbol"]})
        elif key == ord("?"):
            help_popup(stdscr)
        elif key == 11:  # Ctrl-K
            action = action_palette(stdscr)
            if action:
                if action == "reset":
                    status = reset_dialog(stdscr, ledger)
                    if status.startswith("Paper account reset:"):
                        tab, expanded = 0, set()
                        offsets, cursors = [0] * len(TABS), [1] * len(TABS)
                        poller = QuotePoller()
                else:
                    defaults = selected_defaults(tab, ledger, table_lines, expanded, cursors[tab])
                    status = action_form(stdscr, action, defaults, ledger, engine)
                poller.defer()
        elif key in map(ord, "dwbsgea"):
            action = {"d":"deposit", "w":"withdraw", "b":"buy", "s":"sell", "g":"entry", "e":"exit", "a":"alert"}[chr(key)]
            defaults = selected_defaults(tab, ledger, table_lines, expanded, cursors[tab])
            status = action_form(stdscr, action, defaults, ledger, engine)
            poller.defer()
        elif key == ord("x"):
            action = "cancel_order" if TABS[tab] == "GTT" else "cancel_alert" if TABS[tab] == "Alerts" else None
            if action:
                defaults = selected_defaults(tab, ledger, table_lines, expanded, cursors[tab])
                status = action_form(stdscr, action, defaults, ledger, engine)
            else:
                status = "Select an order or alert, then press x."
            poller.defer()
        elif key == ord("r"):
            try:
                events, warnings = engine.sync(full=True)
                status = sync_status(events, warnings, "Synced paper orders and quotes.")
                poller.record(warnings)
                if poller.paused:
                    status += " Log in with kite auth login, then press r."
            except (ValueError, MarketError) as exc:
                status = f"Error: {exc}"
                poller.record([f"Live quotes unavailable: {exc}"])
                if poller.paused:
                    status += " Log in with kite auth login, then press r."
        if poller.due(tab):
            try:
                events, warnings = engine.sync(full=False)
                status = sync_status(events, warnings, "Quotes refreshed.")
                poller.record(warnings)
                if poller.paused:
                    status += " Log in with kite auth login, then press r."
            except (ValueError, MarketError) as exc:
                status = f"Warning: quote refresh failed: {exc}"
                poller.record([f"Live quotes unavailable: {exc}"])
                if poller.paused:
                    status += " Log in with kite auth login, then press r."
