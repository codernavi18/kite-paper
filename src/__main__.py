"""Standalone terminal for paper trading with Kite market data."""

import argparse
import curses
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys

from engine import Engine, IST
from ledger import Ledger, paise, rupees
from market import Market, MarketError
from paper_ui import RESET_FINAL, RESET_FIRST, run as paper_ui


DEFAULT_DB = Path(os.environ.get("KITE_PAPER_DB", Path.home() / ".local/share/kite-paper/paper.db"))


class CommandParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def local_day(stamp):
    if not stamp:
        return "-"
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(IST).strftime("%d %b %Y")


def daily_progress(snapshots):
    """Use the latest observed value per IST day; retain cash event counts."""
    days = {}
    for row in snapshots:
        observed = datetime.fromisoformat(row["at"].replace("Z", "+00:00")).astimezone(IST)
        day = observed.date().isoformat()
        if day not in days:
            days[day] = {"day": day, "at": row["at"], "cash": row["cash"],
                         "equity": row["equity"], "deposits": 0, "withdrawals": 0}
        item = days[day]
        item.update(at=row["at"], cash=row["cash"], equity=row["equity"])
        item["deposits"] += row["note"] == "deposit"
        item["withdrawals"] += row["note"] == "withdrawal"
    return list(days.values())


def age(stamp):
    days = max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).days)
    return f"{days // 7}w {days % 7}d"


def pct(numerator, denominator):
    return f"{numerator * 100 / denominator:+.2f}%" if denominator else "-"


def signed_rupees(value):
    return ("+" if value > 0 else "-" if value < 0 else "") + rupees(abs(value))


def reset_from_cli(ledger, read=None):
    read = read or input
    before = ledger.reset_summary()
    version = ledger.data_version()
    print(f"Reset local paper database: {ledger.path}")
    print(f"Cash {rupees(before['cash'])}; shares {before['shares']}; orders {before['orders']}; "
          f"alerts {before['alerts']}; closed trades {before['closed_trades']}; "
          f"cash transactions {before['transactions']}.")
    try:
        if read(f"First confirmation — type {RESET_FIRST}: ") != RESET_FIRST:
            print("Reset cancelled; paper data unchanged.")
            return 1
        if read(f"Final confirmation — type {RESET_FINAL}: ") != RESET_FINAL:
            print("Reset cancelled; paper data unchanged.")
            return 1
    except (EOFError, KeyboardInterrupt):
        print("\nReset cancelled; paper data unchanged.")
        return 1
    if ledger.reset_summary() != before:
        print("Reset cancelled: paper data changed during confirmation.")
        return 1
    ledger.reset(expected_version=version)
    print("Paper account reset: zero cash, no holdings, orders, alerts, or history.")
    return 0


def parser():
    p = CommandParser(prog="kite-paper", description="Local paper trading terminal; broker access is read-only market data")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help="Paper SQLite database")
    p.add_argument("--market-cli", type=Path, help="Source-built Kite CLI used only for market reads")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="command")
    sub.add_parser("ui", help="Open the full-screen terminal")
    sub.add_parser("sync", help="Check missed triggers and refresh quotes")
    sub.add_parser("reset", help="Erase all local paper account data after two confirmations")
    for name in ("portfolio", "funds", "transactions", "progress", "gtt", "alerts", "history"):
        sub.add_parser(name)
    for name in ("deposit", "withdraw"):
        command = sub.add_parser(name)
        command.add_argument("amount")
        command.add_argument("--note", default="")
    for name in ("buy", "sell"):
        command = sub.add_parser(name)
        command.add_argument("symbol")
        command.add_argument("qty", type=int)
        if name == "buy":
            command.add_argument("--target")
            command.add_argument("--stop")
    order = sub.add_parser("order", help="Create/cancel local paper GTT orders")
    orders = order.add_subparsers(dest="order_command", required=True)
    entry = orders.add_parser("buy", help="Pending limit buy with optional exit OCO")
    entry.add_argument("symbol")
    entry.add_argument("qty", type=int)
    entry.add_argument("limit")
    entry.add_argument("--target")
    entry.add_argument("--stop")
    exit_p = orders.add_parser("exit", help="Attach target and/or stop to held shares")
    exit_p.add_argument("symbol")
    exit_p.add_argument("qty", type=int)
    exit_p.add_argument("--target")
    exit_p.add_argument("--stop")
    cancel = orders.add_parser("cancel")
    cancel.add_argument("id", type=int)
    alert = sub.add_parser("alert", help="Local price alerts")
    alerts = alert.add_subparsers(dest="alert_command", required=True)
    add = alerts.add_parser("add")
    add.add_argument("symbol")
    add.add_argument("direction", choices=["above", "below"])
    add.add_argument("price")
    remove = alerts.add_parser("cancel")
    remove.add_argument("id", type=int)
    return p


def view(name, ledger):
    if name == "portfolio":
        return ledger.portfolio()
    if name == "funds":
        cash = ledger.cash()
        invested = sum(p["invested"] for p in ledger.portfolio())
        current = sum(p["qty"] * (p["mark"] or 0) for p in ledger.portfolio())
        return {"paper_cash": cash, "reserved_cash": ledger.reserved_cash(), "available_cash": cash-ledger.reserved_cash(), "invested": invested, "holdings_value": current, "equity": cash+current}
    if name == "transactions":
        return ledger.rows("SELECT * FROM cash_txn ORDER BY id DESC LIMIT 500")
    if name == "progress":
        return daily_progress(ledger.db.execute("SELECT at,cash,equity,note FROM snapshots ORDER BY id"))
    if name == "gtt":
        return ledger.rows("SELECT o.*, m.price AS ltp, m.at AS ltp_at FROM paper_orders o "
                           "LEFT JOIN marks m ON m.symbol=o.symbol "
                           "ORDER BY CASE o.status WHEN 'active' THEN 0 ELSE 1 END,o.id DESC LIMIT 500")
    if name == "alerts":
        return ledger.rows("SELECT * FROM alerts ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,id DESC LIMIT 500")
    if name == "history":
        return ledger.rows("SELECT * FROM closed_trades ORDER BY id DESC LIMIT 500")
    raise ValueError("Unknown view")


def execute(args, ledger, engine):
    command = args.command
    if command == "deposit":
        ledger.transfer("deposit", args.amount, args.note)
        return f"Added {rupees(paise(args.amount))} paper cash"
    if command == "withdraw":
        ledger.transfer("withdrawal", args.amount, args.note)
        return f"Withdrew {rupees(paise(args.amount))} paper cash"
    if command == "buy":
        return engine.manual_buy(args.symbol, args.qty, args.target, args.stop)
    if command == "sell":
        return engine.manual_sell(args.symbol, args.qty)
    if command == "order":
        if args.order_command == "buy":
            return engine.entry_order(args.symbol, args.qty, args.limit, args.target, args.stop)
        if args.order_command == "exit":
            return engine.exit_order(args.symbol, args.qty, args.target, args.stop)
        ledger.cancel_order(args.id)
        return f"Paper order #{args.id} cancelled"
    if command == "alert":
        if args.alert_command == "add":
            return engine.add_alert(args.symbol, args.direction, args.price)
        ledger.cancel_alert(args.id)
        return f"Paper alert #{args.id} cancelled"
    if command == "sync":
        events, warnings = engine.sync(full=True)
        return {"events": events, "warnings": warnings}
    return view(command, ledger)


def table_lines(name, ledger, expanded, available_width=None, styled=False):
    data = view(name.lower(), ledger)
    lines = []
    if name == "Portfolio":
        width = available_width or 160
        if width >= 140:
            header = "SYMBOL        COMPANY                   QTY     AVG BUY         LTP       INVESTED          VALUE      NET P/L      NET%     DAY%     AGE"
        elif width >= 92:
            header = "SYMBOL          QTY     AVG BUY         LTP       INVESTED          VALUE      NET%     DAY%"
        else:
            header = "SYMBOL          QTY     AVG BUY         LTP      NET%     DAY%"
        lines.append((header, None) if styled else header)
        for item in data:
            mark = item["mark"]
            value = item["qty"] * mark if mark is not None else None
            net = value - item["invested"] if value is not None else None
            avg = rupees(round(item["invested"] / item["qty"]))
            ltp = rupees(mark) if mark is not None else "-"
            value_text = rupees(value) if value is not None else "-"
            net_cash = signed_rupees(net) if net is not None else "-"
            net_pct = pct(net, item["invested"]) if net is not None else "-"
            day = pct(mark - item["previous_close"], item["previous_close"]) if mark is not None and item["previous_close"] else "-"
            if width >= 140:
                line = (f"{item['symbol']:<13} {item['name'][:24]:<24} {item['qty']:>5} {avg:>11} {ltp:>11} "
                        f"{rupees(item['invested']):>14} {value_text:>14} {net_cash:>13} {net_pct:>9} {day:>8} {age(item['oldest']):>7}")
            elif width >= 92:
                line = (f"{item['symbol']:<15} {item['qty']:>5} {avg:>11} {ltp:>11} "
                        f"{rupees(item['invested']):>14} {value_text:>14} {net_pct:>9} {day:>8}")
            else:
                line = f"{item['symbol']:<15} {item['qty']:>5} {avg:>11} {ltp:>11} {net_pct:>9} {day:>8}"
            lines.append((line, net) if styled else line)
            if item["symbol"] in expanded:
                open_lots = ledger.rows("SELECT * FROM lots WHERE symbol=? AND qty_open>0 ORDER BY opened_at,id", (item["symbol"],))
                for serial, lot in enumerate(open_lots, start=1):
                    opened = datetime.fromisoformat(lot["opened_at"].replace("Z", "+00:00")).astimezone(IST)
                    cost = lot["qty_open"] * lot["price"]
                    lot_net = lot["qty_open"] * (mark - lot["price"]) if mark is not None else None
                    lot_pct = pct(lot_net, cost) if lot_net is not None else "-"
                    opened_text = opened.strftime("%d %b %Y %H:%M" if width >= 92 else "%d %b %H:%M")
                    line = (f"  lot #{serial} {opened_text}  open {lot['qty_open']}/{lot['qty_initial']}  "
                            f"BUY {rupees(lot['price'])}  LTP {ltp}  {lot_pct}")
                    if width >= 92:
                        line += f"  {signed_rupees(lot_net) if lot_net is not None else '-'}  {age(lot['opened_at'])}"
                    lines.append((line, lot_net) if styled else line)
        if not data:
            line = "No paper holdings. Press d to add cash, then b to buy shares."
            lines.append((line, None) if styled else line)
        return lines
    if name == "Funds":
        for label, key in (("Paper cash", "paper_cash"), ("Reserved for entry orders", "reserved_cash"), ("Available paper cash", "available_cash"), ("Invested cost", "invested"), ("Holdings market value", "holdings_value"), ("Total paper equity", "equity")):
            lines.append(f"{label:<28} {rupees(data[key]):>16}")
        return lines
    if name == "Transactions":
        lines.append("ID    DATE          TYPE            AMOUNT          NOTE")
        lines += [f"{r['id']:<5} {local_day(r['at']):<13} {r['kind']:<12} {rupees(r['amount']):>12}  {r['note'][:40]}" for r in data]
    elif name == "Progress":
        lines.append("Latest paper equity observed each IST day. D=deposit, W=withdrawal, B=both")
        if len(data) > 1:
            width, height = min(60,len(data)), 8
            sampled = []
            for i in range(width):
                first = i*len(data)//width
                last = max(first+1,(i+1)*len(data)//width)
                bucket = data[first:last]
                item = dict(bucket[-1])
                item["deposits"] = sum(row["deposits"] for row in bucket)
                item["withdrawals"] = sum(row["withdrawals"] for row in bucket)
                sampled.append(item)
            values = [x["equity"] for x in sampled]
            bottom, top = min(values), max(values)
            span = max(1, top-bottom)
            grid = [[" " for _ in sampled] for _ in range(height)]
            for x, row in enumerate(sampled):
                y = height-1-round((row["equity"]-bottom)*(height-1)/span)
                grid[y][x] = "B" if row["deposits"] and row["withdrawals"] else "D" if row["deposits"] else "W" if row["withdrawals"] else "*"
            lines += ["".join(row) for row in grid]
            lines.append(f"{local_day(sampled[0]['at'])}  {rupees(bottom)} .. {rupees(top)}  {local_day(sampled[-1]['at'])}")
        elif data:
            lines.append("The daily trend will appear after another day is recorded.")
        lines.append("DAY (IST)     AS OF    CASH            PAPER EQUITY       CASH MOVEMENTS")
        for r in data[-15:]:
            observed = datetime.fromisoformat(r["at"].replace("Z", "+00:00")).astimezone(IST)
            events = ", ".join(f"{label} {r[key]}" for label, key in (("D", "deposits"), ("W", "withdrawals")) if r[key]) or "-"
            lines.append(f"{local_day(r['at']):<13} {observed:%H:%M}  {rupees(r['cash']):>13} {rupees(r['equity']):>17}       {events}")
    elif name == "GTT":
        width = available_width or 160
        if width >= 108:
            lines.append("ID   STATUS      KIND    SYMBOL       QTY          LTP    BUY LIMIT    TARGET       STOP         FILLED")
        elif width >= 72:
            lines.append("ID  S KIND  SYMBOL       QTY        LTP     LIMIT    TARGET      STOP")
        else:
            lines.append("ID  STATUS   SYMBOL        QTY        LTP     TARGET       STOP")
        for r in data:
            money = lambda v: rupees(v) if v is not None else "-"
            ltp = money(r["ltp"]) if r["status"] == "active" else "-"
            if r["status"] == "active" and r["ltp"] is not None and r["ltp_at"]:
                observed = datetime.fromisoformat(r["ltp_at"].replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - observed).total_seconds() > 30:
                    ltp = "~" + ltp
            if width >= 108:
                line = (f"{r['id']:<4} {r['status']:<11} {r['kind']:<7} {r['symbol']:<12} {r['qty']:>4} "
                        f"{ltp:>11} {money(r['entry_limit']):>11} {money(r['target']):>11} "
                        f"{money(r['stop']):>11} {local_day(r['filled_at']):>13}")
            elif width >= 72:
                line = (f"{r['id']:<3} {r['status'][0].upper()} {r['kind']:<5} {r['symbol']:<12} {r['qty']:>3} "
                        f"{ltp:>10} {money(r['entry_limit']):>9} {money(r['target']):>9} {money(r['stop']):>9}")
            else:
                line = (f"{r['id']:<3} {r['status']:<8} {r['symbol']:<13} {r['qty']:>4} "
                        f"{ltp:>10} {money(r['target']):>10} {money(r['stop']):>10}")
            lines.append(line)
    elif name == "Alerts":
        lines.append("ID   STATUS       SYMBOL        DIRECTION    PRICE       TRIGGERED")
        lines += [f"{r['id']:<4} {r['status']:<12} {r['symbol']:<13} {r['direction']:<12} {rupees(r['price']):>11} {local_day(r['triggered_at']):>13}" for r in data]
    elif name == "History":
        lines.append("CLOSED        COMPANY               QTY   INVESTED      CLOSING       AVG IN      AVG OUT      P/L ₹       P/L %   MAX DD")
        for r in data:
            lines.append(f"{local_day(r['closed_at']):<13} {r['name'][:20]:<20} {r['qty']:>4} {rupees(r['invested']):>11} {rupees(r['closing']):>11} {rupees(r['entry_price']):>11} {rupees(r['exit_price']):>11} {rupees(r['closing']-r['invested']):>11} {pct(r['closing']-r['invested'],r['invested']):>9} {r['max_dd_bp']/100:>6.2f}%")
    return lines or ["No records yet."]



def main():
    args = parser().parse_args()
    if args.command == "reset":
        if args.json:
            print("Error: reset cannot be used with --json", file=sys.stderr)
            return 1
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print("Error: reset requires an interactive terminal for two confirmations", file=sys.stderr)
            return 1
        if not args.db.expanduser().exists():
            print(f"Error: paper database does not exist: {args.db.expanduser()}", file=sys.stderr)
            return 1
    try:
        ledger = Ledger(args.db.expanduser())
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"Error: cannot open paper database: {exc}", file=sys.stderr)
        return 1
    try:
        if args.command == "reset":
            return reset_from_cli(ledger)
        if args.command in (None,"ui"):
            engine = Engine(ledger,Market(args.market_cli))
            curses.wrapper(paper_ui,ledger,engine,table_lines)
            return 0
        offline_commands = ("transactions","progress","gtt","alerts","history","deposit","withdraw")
        engine = None if args.command in offline_commands else Engine(ledger,Market(args.market_cli))
        if args.command in ("portfolio","funds"):
            _, warnings = engine.sync(full=False)
            for warning in warnings:
                print(f"Warning: {warning}", file=sys.stderr)
        result = execute(args,ledger,engine)
        if args.json:
            print(json.dumps(result,ensure_ascii=False,indent=2))
        elif isinstance(result,dict):
            for key,value in result.items():
                print(f"{key}: {rupees(value) if isinstance(value,int) else value}")
        elif isinstance(result,list):
            if args.command == "portfolio":
                print("\n".join(table_lines("Portfolio",ledger,set())))
            elif args.command in ("gtt","alerts","history","transactions","progress"):
                print("\n".join(table_lines(args.command.capitalize() if args.command != "gtt" else "GTT",ledger,set())))
        else:
            print(result)
        return 1 if args.command == "sync" and result["warnings"] else 0
    except (ValueError,MarketError) as exc:
        print(f"Error: {exc}",file=sys.stderr)
        return 1
    finally:
        ledger.db.close()


if __name__ == "__main__":
    raise SystemExit(main())
