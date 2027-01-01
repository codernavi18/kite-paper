# Kite Paper

| Home | Holdings |
| :---: | :---: |
| ![Home](screenshots/screenshot1.jpg) | ![Holdings](screenshots/screenshot2.jpg) |

| Funds | Progress |
| :---: | :---: |
| ![Funds](screenshots/screenshot3.jpg) | ![Orders](screenshots/screenshot4.jpg) |

A standalone terminal for paper trading NSE/BSE cash equities. Portfolio, cash,
fills, orders, alerts, and history are stored in a local SQLite database. The
market adapter invokes only three **read** commands on a separate, source-built
Kite CLI: `market quote`, `market resolve`, and `historical candles`. This app has
no broker order, GTT, funds, holdings, or account-write code.

## Build and run

You need Python 3.10 or newer and the [Zerodha Kite CLI](https://github.com/zerodha/kite-cli)
for market data. Build or install Kite CLI following its instructions, then
sign in with `kite auth login`. The paper app uses Kite CLI's existing session;
it does not read credentials itself.

```bash
cd kite-paper
bash build.sh
./target/release/kite-paper --help
./target/release/kite-paper ui
```

By default, Kite Paper looks for `kite` on `PATH`. If you built Kite CLI in a
sibling checkout, pass its binary explicitly:

```bash
./target/release/kite-paper --market-cli ../kite-cli/target/release/kite ui
```

You can also use `KITE_PAPER_MARKET_CLI=PATH`. Do **not** point it at the paper
binary. The paper database defaults to `~/.local/share/kite-paper/paper.db`;
`KITE_PAPER_DB` or `--db PATH` overrides it. The database does not contain Kite
credentials. It is created with owner-only file permissions (`0600`).

For a repeatable offline check:

```bash
python3 -m unittest discover -s tests -v
```

## Interactive terminal

The TUI has numbered Overview, Portfolio, Funds, Progress, GTT, Alerts,
History, and Transactions views. The bottom bar shows the relevant actions for
the current view. Press `Ctrl-K` for the full action menu. Each action opens a
labeled popup form; there is no command syntax to remember.

| Key | Action |
| --- | --- |
| `1`–`8`, `Tab`, `←` / `→` | Switch views |
| `d`, `w` | Add or withdraw paper cash |
| `b`, `s` | Simulate an immediate buy or sell |
| `g`, `e` | Create a limit buy or an OCO exit |
| `a` | Create a price alert |
| `x` | Cancel the selected order or alert |
| `Enter` | Expand or collapse a portfolio holding's entry lots |
| `r`, `?`, `q` | Refresh, show help, quit |

In a popup, use `Tab` or `Enter` to move between fields, `Ctrl-S` to submit,
`Ctrl-U` to clear a field, and `Esc` to close. The forms preserve your entries
when validation fails so you can correct them.

## Reset the paper account

Run `./target/release/kite-paper reset` in an interactive terminal, or choose
**Reset all paper account data** from `Ctrl-K` in the TUI. Both paths require
two separate typed confirmations: `RESET`, then `DELETE PAPER ACCOUNT`.
Cancellation, a wrong phrase, or a noninteractive CLI leaves the data intact.
The confirmation shows the local database path and a summary of its contents.

Reset clears paper cash, holdings and lots, fills, orders, alerts, closed-trade
history, transactions, chart points, price marks, instrument cache, and sync
metadata. The local database file and schema remain ready for a new strategy.
The Kite CLI session and real Zerodha account are not changed. Close any other
`kite-paper` instance before resetting; if the database changes while you are
confirming, reset is cancelled.

## Optional shell commands

These commands remain available for scripts and quick checks:

```text
deposit 100000 [--note "starting balance"]
withdraw 5000
buy NSE:INFY 10 [--target 1200 --stop 1000]
sell NSE:INFY 5
order buy NSE:INFY 10 1050 [--target 1200 --stop 1000]
order exit NSE:INFY 10 --target 1200 --stop 1000
order cancel 3
alert add NSE:INFY above 1200
alert cancel 2
sync
portfolio | funds | transactions | progress | gtt | alerts | history
```

The shell commands `buy` and `sell` simulate an immediate fill at the current
last traded price. Pending buy orders reserve paper cash. Exit orders reserve
paper shares. An exit order with both target and stop is one local OCO order:
when either level triggers, the other leg is cancelled. Partial fills, trading
fees, taxes, dividends, splits, and slippage are not modeled.

Quotes refresh every two seconds while Hold or GTT is open, and every ten
seconds on other tabs. Requests are batched and spaced at least 1.25 seconds
apart. Failed quote requests back off; an expired login pauses polling until
you log in and press `r`. Up/Down selects rows; Left/Right switches views.

## Trigger and valuation rules

- On startup or `sync`, the app checks historical candles since its last full
  sync, then checks a current quote. It uses daily candles for older gaps,
  15-minute candles for the last seven days, and minute candles for today.
- A routine valuation snapshot is saved only when every currently held symbol
  has a quote from that sync. If a quote read fails, the TUI shows a warning,
  no routine Chart point is added, and the `sync` command exits nonzero.
  Cash-only portfolios can be valued without a quote. The next successful run
  retries missed historical trigger checks.
- A pending buy fills when a candle's low reaches its limit. An exit target
  fills when the high reaches its target; a stop fills when the low reaches its
  stop. Gaps through a level use the candle open. If both OCO exit levels are
  touched in one bar, the stop wins and the order records the ambiguity.
- A newly filled entry's exit is checked from the next bar because OHLC cannot
  establish the sequence within the entry bar. If historical data is
  unavailable, the app reports it and leaves missed triggers pending for a
  later retry.
- Hold shows the weighted average buy price and latest price for each symbol.
  Its row color follows **net P/L**; a negative day change does not make a
  profitable holding red. The selected row keeps the same profit/loss color.
  Each buy creates a separate lot, even on the same day. Press `Enter` on a
  holding to see every open lot's entry time, original and remaining quantity,
  buy price, latest price, and lot P/L. Display lot numbers start at 1 for each
  symbol's currently open lots; they are row serials, not database IDs. Sales
  reduce lots FIFO. Closed-trade rows represent the portions of those lots
  sold, with realized P/L and maximum drawdown based on observed quotes and
  historical candle closes.
- GTT shows the latest observed price (LTP) beside each active paper order's
  limit, target, and stop. `-` means no price has been observed; `~` before an
  LTP means its last successful observation was more than 30 seconds ago.
- The ledger samples valuations at most once a minute while the app runs and
  records separate snapshots for cash movements and fills. Chart and the
  `progress` command show the latest sample for each IST day, with `D`, `W`, or
  `B` markers for deposits, withdrawals, or both. The daily value is the last
  observed value that day, not necessarily the market close. A stale or missing
  market quote can make a valuation incomplete; the last recorded mark is retained.

All trades, balances, orders, alerts, and P/L shown by Kite Paper are simulated.
