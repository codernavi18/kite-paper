import os
import json
import curses
import io
import runpy
import sqlite3
from contextlib import redirect_stdout
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from engine import Engine
from ledger import Ledger, PAPER_TABLES
from market import Market, MarketError
from paper_ui import ACTION_LABELS, FORM_FIELDS, RESET_FINAL, RESET_FIRST, QuotePoller, apply_action, reset_dialog, row_color, run as paper_ui_run, table as paper_table


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self.tmp.name) / "paper.db")
        self.assertEqual(stat.S_IMODE((Path(self.tmp.name) / "paper.db").stat().st_mode), 0o600)
        self.fake = Path(__file__).parent / "fake_kite.py"
        self.fake.chmod(0o755)
        self.engine = Engine(self.ledger, Market(self.fake))
        os.environ["FAKE_PRICE"] = "100"

    def tearDown(self):
        self.ledger.db.close()
        self.tmp.cleanup()
        os.environ.pop("FAKE_PRICE", None)

    def test_cash_lots_and_target_exit_are_paper_only(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.manual_buy("NSE:INFY", 2, target="120", stop="90")
        self.assertEqual(self.ledger.cash(), 80000)
        self.assertEqual(self.ledger.open_qty("NSE:INFY"), 2)
        self.assertEqual(self.ledger.reserved_qty("NSE:INFY"), 2)
        os.environ["FAKE_PRICE"] = "130"
        events, warnings = self.engine.sync(full=False)
        self.assertFalse(warnings)
        self.assertEqual(self.ledger.one("SELECT previous_close FROM marks WHERE symbol='NSE:INFY'")["previous_close"], 9500)
        self.assertTrue(any("target" in event for event in events))
        self.assertEqual(self.ledger.open_qty("NSE:INFY"), 0)
        self.assertEqual(self.ledger.cash(), 106000)
        self.assertEqual(self.ledger.one("SELECT closing-invested v FROM closed_trades")["v"], 6000)

    def test_both_oco_legs_on_a_bar_choose_stop(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.manual_buy("NSE:INFY", 1, target="120", stop="90")
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
        events = self.engine._bar("NSE:INFY", tomorrow, 10000, 12500, 8500, 11000, "history:day", "day")
        self.assertTrue(any("both touched" in event for event in events))
        trade = self.ledger.one("SELECT * FROM closed_trades")
        self.assertEqual(trade["exit_price"], 9000)
        self.assertEqual(self.ledger.one("SELECT note FROM paper_orders WHERE kind='exit'")["note"], "stop (both touched; conservative)")

    def test_pending_entry_reserves_cash_and_cancel_releases_it(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.entry_order("NSE:INFY", 5, "100")
        self.assertEqual(self.ledger.reserved_cash(), 50000)
        with self.assertRaises(ValueError):
            self.ledger.transfer("withdrawal", "600")
        self.ledger.cancel_order(1)
        self.assertEqual(self.ledger.reserved_cash(), 0)
        self.ledger.transfer("withdrawal", "600")
        self.assertEqual(self.ledger.cash(), 40000)

    def test_pending_orders_show_latest_ltp_and_keep_price_levels(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.entry_order("NSE:INFY", 2, "90", target="120", stop="80")
        module = runpy.run_path(str(Path(__file__).resolve().parents[1] / "src" / "__main__.py"))
        rows = module["table_lines"]("GTT", self.ledger, set(), 74)
        self.assertIn("LTP", rows[0])
        self.assertIn("-", rows[1])
        self.ledger.observe("NSE:INFY", "100")
        rows = module["table_lines"]("GTT", self.ledger, set(), 74)
        for price in ("₹100.00", "₹90.00", "₹120.00", "₹80.00"):
            self.assertIn(price, rows[1])
        self.assertEqual(module["view"]("gtt", self.ledger)[0]["ltp"], 10000)
        with self.ledger.db:
            self.ledger.db.execute("UPDATE marks SET at='2000-01-01T00:00:00+00:00' WHERE symbol='NSE:INFY'")
        self.assertIn("~₹100.00", module["table_lines"]("GTT", self.ledger, set(), 74)[1])
        self.ledger.cancel_order(1)
        self.assertNotIn("₹100.00", module["table_lines"]("GTT", self.ledger, set(), 74)[1])

    def test_quote_adapter_spaces_consecutive_requests(self):
        market = Market(self.fake)
        with patch("market.time.sleep") as sleep:
            market.quotes(["NSE:INFY"])
            market.quotes(["NSE:INFY"])
        sleep.assert_called_once()
        self.assertGreater(sleep.call_args.args[0], 0)

    def test_market_cli_is_found_on_path_or_configured_explicitly(self):
        with patch.dict(os.environ, {"KITE_PAPER_MARKET_CLI": ""}), patch("market.which", return_value=str(self.fake)):
            self.assertEqual(Market().binary, self.fake)
        with patch.dict(os.environ, {"KITE_PAPER_MARKET_CLI": str(self.fake)}), patch("market.which", return_value=None):
            self.assertEqual(Market().binary, self.fake)
        with patch.dict(os.environ, {"KITE_PAPER_MARKET_CLI": ""}), patch("market.which", return_value=None):
            with self.assertRaisesRegex(MarketError, "put kite on PATH"):
                Market()

    def test_quote_poller_fast_tabs_backoff_and_auth_pause(self):
        poller = QuotePoller()
        start = poller.last_at
        self.assertFalse(poller.due(1, start + 1.9))
        self.assertTrue(poller.due(1, start + 2))  # Hold
        self.assertTrue(poller.due(4, start + 2))  # GTT
        self.assertFalse(poller.due(0, start + 2))
        self.assertTrue(poller.due(0, start + 10))
        poller.record(["Live quotes unavailable: 429 Too Many Requests"])
        self.assertEqual(poller.delay, 30)
        self.assertFalse(poller.due(4, poller.last_at + 29))
        self.assertTrue(poller.due(4, poller.last_at + 30))
        poller.record(["Live quotes unavailable: session expired"])
        self.assertFalse(poller.due(1, poller.last_at + 1000))
        poller.record([])  # An explicit refresh can resume polling after login.
        self.assertTrue(poller.due(1, poller.last_at + 2))

    def test_averaged_holding_and_partial_fifo_exit(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.register("NSE:INFY")
        self.ledger.observe("NSE:INFY", "100")
        self.ledger.buy("NSE:INFY", 2, "100")
        self.ledger.buy("NSE:INFY", 2, "150")
        self.ledger.sell("NSE:INFY", 3, "200")
        closed = self.ledger.rows("SELECT * FROM closed_trades")
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["qty"], 3)
        self.assertEqual(closed[0]["invested"], 35000)
        self.assertEqual(closed[0]["closing"], 60000)
        self.assertEqual(self.ledger.open_qty("NSE:INFY"), 1)
        self.assertEqual(self.ledger.portfolio()[0]["invested"], 15000)

    def test_entry_fill_attaches_exit_and_alert_triggers(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.entry_order("NSE:INFY", 2, "90", target="110", stop="80")
        self.engine.add_alert("NSE:INFY", "above", "105")
        os.environ["FAKE_PRICE"] = "85"
        self.engine.sync(full=False)
        self.assertEqual(self.ledger.open_qty("NSE:INFY"), 2)
        self.assertEqual(self.ledger.one("SELECT status FROM paper_orders WHERE kind='entry'")["status"], "filled")
        self.assertEqual(self.ledger.reserved_qty("NSE:INFY"), 2)
        os.environ["FAKE_PRICE"] = "115"
        self.engine.sync(full=False)
        self.assertEqual(self.ledger.open_qty("NSE:INFY"), 0)
        self.assertEqual(self.ledger.one("SELECT status FROM alerts")["status"], "triggered")

    def test_gap_below_entry_limit_keeps_attached_stop(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.entry_order("NSE:INFY", 1, "100", target="110", stop="90")
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
        self.engine._bar("NSE:INFY", tomorrow, 8000, 10000, 7900, 9000, "history:day", "day")
        self.assertEqual(self.ledger.open_qty("NSE:INFY"), 1)
        self.assertEqual(self.ledger.one("SELECT price FROM lots")["price"], 8000)
        self.assertEqual(self.ledger.reserved_qty("NSE:INFY"), 1)

    def test_popup_actions_cover_paper_writes(self):
        self.assertEqual({item[0] for item in ACTION_LABELS if item[0] != "reset"}, set(FORM_FIELDS))
        apply_action("deposit", {"amount": "1000", "note": "practice"}, self.ledger, self.engine)
        apply_action("entry", {"symbol": "NSE:INFY", "qty": "2", "limit": "90", "target": "110", "stop": "80"}, self.ledger, self.engine)
        self.assertEqual(self.ledger.reserved_cash(), 18000)
        apply_action("cancel_order", {"id": "1"}, self.ledger, self.engine)
        self.assertEqual(self.ledger.reserved_cash(), 0)
        apply_action("alert", {"symbol": "NSE:INFY", "direction": "above", "price": "120"}, self.ledger, self.engine)
        self.assertEqual(self.ledger.one("SELECT status FROM alerts")["status"], "active")

    def test_progress_groups_snapshots_by_ist_day_and_keeps_cash_events(self):
        records = (
            ("2027-01-01T18:28:00+00:00", 0, 0, ""),
            ("2027-01-01T18:29:00+00:00", 100000, 100000, "deposit"),
            ("2027-01-01T18:31:00+00:00", 100000, 100000, ""),
            ("2027-01-01T18:32:00+00:00", 90000, 90000, "withdrawal"),
        )
        with self.ledger.db:
            self.ledger.db.executemany(
                "INSERT INTO snapshots(at,cash,equity,note) VALUES (?,?,?,?)", records
            )
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "src" / "__main__.py"),
             "--db", str(Path(self.tmp.name) / "paper.db"), "--json", "progress"],
            capture_output=True, text=True, check=True,
        )
        days = json.loads(result.stdout)
        self.assertEqual([row["day"] for row in days], ["2027-01-01", "2027-01-02"])
        self.assertEqual([row["equity"] for row in days], [100000, 90000])
        self.assertEqual([(row["deposits"], row["withdrawals"]) for row in days], [(1, 0), (0, 1)])

    def test_left_and_right_arrows_switch_tabs(self):
        terminal = Mock()
        terminal.getch.side_effect = [curses.KEY_RIGHT, curses.KEY_LEFT, ord("q")]
        shown = []
        with patch("paper_ui.theme"), patch("paper_ui.curses.curs_set"), patch(
            "paper_ui.screen", side_effect=lambda _screen, tab, *_args: shown.append(tab) or 0
        ):
            paper_ui_run(terminal, self.ledger, self.engine, lambda *_args: [])
        self.assertEqual(shown, [0, 0, 1, 0])

    def test_holdings_show_average_current_price_and_distinct_lots(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.register("NSE:INFY")
        self.ledger.buy("NSE:INFY", 2, "100", at="2027-01-01T04:30:00+00:00")
        self.ledger.buy("NSE:INFY", 1, "110", at="2027-01-01T05:30:00+00:00")
        self.ledger.buy("NSE:INFY", 1, "150", at="2027-01-02T04:30:00+00:00")
        self.ledger.observe("NSE:INFY", "120", "130")
        table_lines = runpy.run_path(str(Path(__file__).resolve().parents[1] / "src" / "__main__.py"))["table_lines"]
        rows = table_lines("Portfolio", self.ledger, {"NSE:INFY"}, 160, True)
        self.assertEqual(len(rows), 5)
        self.assertIn("AVG BUY", rows[0][0])
        self.assertIn("₹115.00", rows[1][0])
        self.assertIn("₹120.00", rows[1][0])
        self.assertIn("-7.69%", rows[1][0])  # Day loss, despite a net profit.
        self.assertEqual([row[1] for row in rows[1:]], [2000, 4000, 1000, -3000])
        self.assertIn("lot #1 01 Jan 2027 10:00", rows[2][0])
        self.assertIn("lot #2 01 Jan 2027 11:00", rows[3][0])
        self.assertIn("lot #3 02 Jan 2027 10:00", rows[4][0])
        narrow = table_lines("Portfolio", self.ledger, set(), 74, True)
        self.assertIn("₹115.00", narrow[1][0])
        self.assertIn("₹120.00", narrow[1][0])
        self.assertEqual(row_color(rows[1][1]), 2)
        self.assertEqual(row_color(rows[1][1], selected=True), 9)
        self.assertEqual(row_color(rows[4][1]), 3)
        self.assertEqual(row_color(rows[4][1], selected=True), 10)
        with patch("paper_ui.panel"), patch("paper_ui.color", side_effect=lambda pair: pair), patch("paper_ui.put") as put:
            paper_table(Mock(), 0, 0, 8, 160, "Hold", rows, cursor=1, selectable=True)
        self.assertEqual(put.call_args_list[1].args[-1], 9 | curses.A_BOLD)
        self.assertEqual(put.call_args_list[4].args[-1], 3)

    def test_display_lot_numbers_are_per_symbol_open_row_serials(self):
        self.ledger.transfer("deposit", "1000")
        self.ledger.register("NSE:INFY", "INFOSYS", 408065)
        self.ledger.register("NSE:POLYCAB", "POLYCAB INDIA", 542845)
        self.ledger.buy("NSE:INFY", 1, "100")       # Internal lot ID 1.
        self.ledger.buy("NSE:POLYCAB", 1, "200")    # Internal lot ID 2.
        self.ledger.buy("NSE:INFY", 1, "110")       # Internal lot ID 3.
        table_lines = runpy.run_path(str(Path(__file__).resolve().parents[1] / "src" / "__main__.py"))["table_lines"]
        rows = table_lines("Portfolio", self.ledger, {"NSE:INFY", "NSE:POLYCAB"})
        infy_lots = [line for line in rows if line.strip().startswith("lot #") and "BUY ₹1" in line]
        poly_lots = [line for line in rows if line.strip().startswith("lot #") and "BUY ₹200.00" in line]
        self.assertEqual([line.split()[1] for line in infy_lots], ["#1", "#2"])
        self.assertEqual([line.split()[1] for line in poly_lots], ["#1"])
        self.ledger.sell("NSE:INFY", 1, "120")
        rows = table_lines("Portfolio", self.ledger, {"NSE:INFY"})
        remaining = [line for line in rows if line.strip().startswith("lot #")]
        self.assertEqual(len(remaining), 1)
        self.assertIn("lot #1", remaining[0])
        self.assertIn("BUY ₹110.00", remaining[0])

    def test_sync_skips_stale_valuation_until_held_quote_succeeds(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.register("NSE:INFY")
        self.ledger.observe("NSE:INFY", "100")
        self.ledger.buy("NSE:INFY", 1, "100")
        with self.ledger.db:
            self.ledger.db.execute("UPDATE snapshots SET at='2000-01-01T00:00:00+00:00' WHERE id=(SELECT MAX(id) FROM snapshots)")
        before = self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"]
        with patch.object(self.engine.market, "quotes", side_effect=MarketError("session expired")):
            _, warnings = self.engine.sync(full=False)
        self.assertTrue(any("Valuation snapshot skipped" in warning for warning in warnings))
        self.assertEqual(self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"], before)
        _, warnings = self.engine.sync(full=False)
        self.assertFalse(warnings)
        self.assertEqual(self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"], before + 1)

    def test_partial_quotes_do_not_create_a_mixed_age_valuation(self):
        self.ledger.transfer("deposit", "1000")
        self.ledger.register("NSE:INFY", "INFOSYS", 408065)
        self.ledger.register("NSE:POLYCAB", "POLYCAB INDIA", 542845)
        self.ledger.observe("NSE:INFY", "100")
        self.ledger.observe("NSE:POLYCAB", "200")
        self.ledger.buy("NSE:INFY", 1, "100")
        self.ledger.buy("NSE:POLYCAB", 1, "200")
        with self.ledger.db:
            self.ledger.db.execute("UPDATE snapshots SET at='2000-01-01T00:00:00+00:00' WHERE id=(SELECT MAX(id) FROM snapshots)")
        before = self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"]
        _, warnings = self.engine.sync(full=False)  # Fake market returns only INFY.
        self.assertTrue(any("NSE:POLYCAB: quote unavailable" in warning for warning in warnings))
        self.assertTrue(any("Valuation snapshot skipped" in warning for warning in warnings))
        self.assertEqual(self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"], before)

    def test_cash_only_sync_can_record_without_market_quotes(self):
        self.ledger.transfer("deposit", "1000")
        with self.ledger.db:
            self.ledger.db.execute("UPDATE snapshots SET at='2000-01-01T00:00:00+00:00'")
        before = self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"]
        _, warnings = self.engine.sync(full=False)
        self.assertFalse(warnings)
        self.assertEqual(self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"], before + 1)

    def test_cli_sync_reports_failed_quote_with_nonzero_exit(self):
        self.ledger.transfer("deposit", "1000")
        self.ledger.register("NSE:INFY", "INFOSYS", 408065)
        self.ledger.observe("NSE:INFY", "100")
        self.ledger.buy("NSE:INFY", 1, "100")
        before = self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"]
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "src" / "__main__.py"),
             "--db", str(Path(self.tmp.name) / "paper.db"), "--market-cli", "/usr/bin/false", "--json", "sync"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertTrue(any("Valuation snapshot skipped" in warning for warning in json.loads(result.stdout)["warnings"]))
        self.assertEqual(self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"], before)

    def test_reset_clears_every_paper_table_and_starts_clean(self):
        self.ledger.transfer("deposit", "1000")
        self.engine.register("NSE:INFY")
        self.ledger.observe("NSE:INFY", "100")
        self.ledger.buy("NSE:INFY", 2, "100")
        self.ledger.sell("NSE:INFY", 1, "110")
        self.ledger.entry_order("NSE:INFY", 1, "90")
        self.ledger.exit_order("NSE:INFY", 1, target="120")
        self.ledger.add_alert("NSE:INFY", "above", "120")
        self.ledger.set_meta("last_full_sync", "2027-01-01T00:00:00+00:00")
        tables = {row["name"] for row in self.ledger.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(tables, set(PAPER_TABLES))
        self.ledger.reset()
        for table in PAPER_TABLES:
            self.assertEqual(self.ledger.one(f"SELECT COUNT(*) n FROM {table}")["n"], 0, table)
        self.assertEqual(self.ledger.cash(), 0)
        self.assertEqual(self.ledger.portfolio(), [])
        self.engine.sync(full=False)
        self.assertEqual(self.ledger.one("SELECT COUNT(*) n FROM snapshots")["n"], 0)
        self.ledger.transfer("deposit", "25")
        self.assertEqual(self.ledger.one("SELECT id FROM cash_txn")["id"], 1)

    def test_cli_reset_requires_both_phrases_and_rejects_piped_input(self):
        self.ledger.transfer("deposit", "1000")
        reset_from_cli = runpy.run_path(str(Path(__file__).resolve().parents[1] / "src" / "__main__.py"))["reset_from_cli"]
        for responses in (("WRONG",), (RESET_FIRST, "WRONG")):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(reset_from_cli(self.ledger, read=Mock(side_effect=responses)), 1)
            self.assertEqual(self.ledger.cash(), 100000)
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "src" / "__main__.py"),
             "--db", str(self.ledger.path), "--market-cli", "/missing/kite", "reset"],
            input=f"{RESET_FIRST}\n{RESET_FINAL}\n", capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("interactive terminal", result.stderr)
        self.assertEqual(self.ledger.cash(), 100000)
        reader = Mock(side_effect=(RESET_FIRST, RESET_FINAL))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(reset_from_cli(self.ledger, read=reader), 0)
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(self.ledger.cash(), 0)

    def test_tui_reset_requires_both_confirmations(self):
        self.ledger.transfer("deposit", "1000")
        with patch("paper_ui.reset_phrase", side_effect=(True, False)) as prompt:
            self.assertIn("cancelled", reset_dialog(Mock(), self.ledger))
        self.assertEqual(prompt.call_count, 2)
        self.assertEqual(self.ledger.cash(), 100000)
        with patch("paper_ui.reset_phrase", side_effect=(True, True)) as prompt:
            self.assertIn("Paper account reset", reset_dialog(Mock(), self.ledger))
        self.assertEqual([call.args[3] for call in prompt.call_args_list], [RESET_FIRST, RESET_FINAL])
        self.assertEqual(self.ledger.cash(), 0)

    def test_reset_aborts_if_another_connection_changes_the_database(self):
        version = self.ledger.data_version()
        with sqlite3.connect(self.ledger.path) as other:
            other.execute("INSERT INTO marks(symbol,price,at) VALUES ('NSE:INFY',10000,'2027-01-01T00:00:00+00:00')")
        with self.assertRaisesRegex(ValueError, "changed during confirmation"):
            self.ledger.reset(expected_version=version)
        self.assertEqual(self.ledger.one("SELECT COUNT(*) n FROM marks")["n"], 1)

    def test_reset_rolls_back_every_table_if_a_delete_fails(self):
        self.ledger.transfer("deposit", "1000")
        self.ledger.register("NSE:INFY", "INFOSYS", 408065)
        self.ledger.buy("NSE:INFY", 1, "100")
        with self.ledger.db:
            self.ledger.db.execute("CREATE TRIGGER reject_lot_delete BEFORE DELETE ON lots BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        with self.assertRaisesRegex(ValueError, "Paper reset failed"):
            self.ledger.reset()
        self.assertEqual(self.ledger.cash(), 90000)
        self.assertEqual(self.ledger.open_qty("NSE:INFY"), 1)
        self.assertEqual(self.ledger.one("SELECT COUNT(*) n FROM cash_txn")["n"], 1)
        self.assertEqual(self.ledger.one("SELECT COUNT(*) n FROM instruments")["n"], 1)


if __name__ == "__main__":
    unittest.main()
