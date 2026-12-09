# pmbot: risk-first trading framework for Polymarket

A modular Python framework for automated trading on Polymarket's Central Limit
Order Book (CLOB). It connects to live market data, runs a pluggable strategy,
pushes every order through a pre-trade risk layer, and executes against a paper
exchange. A seeded simulator stress-tests the whole stack and produces reports
that anyone can reproduce bit for bit.

![Dashboard](docs/dashboard.png)

**Status:** simulation and paper trading on live data, with a local web dashboard. Live order execution is
deliberately gated off (see [Going live](#going-live)).

> The bundled strategy is a placeholder used to exercise the pipeline. Nothing
> here is a profitability claim. The point of this repository is correctness:
> limits that hold, retries that never duplicate orders, and accounting that
> reconciles.

## Architecture

```mermaid
flowchart LR
    subgraph Data
      G[Gamma API<br/>market discovery] --> S
      R[CLOB REST<br/>book snapshots] --> S
      W[CLOB WebSocket<br/>book / price_change<br/>PING-PONG, reconnect] --> S[BookStore]
    end
    S --> E[TradingEngine]
    E --> ST[Strategy<br/>pure logic, no I/O]
    ST -- Signal --> E
    E -- OrderRequest --> RM{RiskManager<br/>pre-trade checks}
    RM -- approved --> X[Exchange<br/>Paper / Live]
    RM -- rejected + reason --> L[(JSON logs)]
    X -- fills --> P[Portfolio<br/>cash, positions, P&L]
    P --> RM
```

| Module | Responsibility |
|---|---|
| `data/clients.py` | Gamma market discovery and CLOB REST book snapshots. Retries with backoff on 5xx/429/network errors, fails fast on other 4xx. |
| `data/ws_feed.py` | Market WebSocket: subscribe, `PING` every 10s, auto-reconnect with exponential backoff, handles `book`, `price_change`, `tick_size_change`, `last_trade_price`. Message handling is pure and unit-tested. |
| `data/book_store.py` | Local L2 books kept in sync from snapshots and level updates. |
| `strategy/` | Strategy interface. A strategy only returns `Signal`s; it never sees keys or places orders. |
| `risk/manager.py` | Every pre-trade rule (table below). Sticky kill switch. |
| `execution/paper.py` | Conservative matching against real or synthetic books, idempotent on `client_order_id`, failure injection. |
| `execution/live.py` | Live adapter, intentionally disabled, with the integration plan documented. |
| `engine.py` | One code path for simulation, paper and (later) live: fills → P&L → kill switch → TTL cancels → stale guard → strategy → risk → execution. |
| `portfolio.py` | Cash, positions, average cost, realized/unrealized P&L, no shorting. |
| `sim/` | Seeded synthetic markets, eight stress scenarios, invariant checks, Markdown and JSON reports. |

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

pytest -q                          # full test suite (unit + scenario + live-pipeline integration)
pmbot simulate --seed 42           # stress scenarios -> reports/simulation_seed42.md
pmbot markets --limit 10           # most liquid live markets and their token IDs
pmbot book <TOKEN_ID>              # live order book
pmbot --config config/demo.yaml paper   # paper trade on live data + dashboard at http://localhost:8050
pmbot replay --scenario crash           # watch a stress scenario play out live in the dashboard
```

## Dashboard

`pmbot paper` and `pmbot replay` serve a dashboard at http://localhost:8050 (opens automatically):
equity curve, P&L, every market's live bid/ask with a price sparkline, positions, working
orders, risk-limit usage, rejections by rule, and an activity feed of signals, orders, fills,
risk decisions, reconnects and kill-switch events. The feed is built from the bot's own
structured log records, so the UI and the logs can never disagree.

The **Kill switch** button halts trading and cancels working orders; **Resume** restarts it
(the daily-loss baseline is rebased, since the operator has acknowledged the loss). The
server binds to localhost only, because its control endpoints have no authentication.

`pmbot replay` runs a simulation scenario in real time (`--speed` steps per second,
`--scenario all --loop` to cycle through every scenario). At the end it re-runs the same
seed through the batch simulator and shows whether the fingerprints match.

With Docker:

```bash
docker compose run --rm test       # tests
docker compose run --rm simulate   # reproducible simulation report in ./reports
docker compose up paper            # paper trading on live data, dashboard on http://localhost:8050
```

Reading market data needs no API key. Polymarket restricts trading in some
jurisdictions; check that it is available where you run this.

## Configuration

`config/config.example.yaml` documents every setting. Copy it to
`config/config.yaml`. Environment overrides: `PMBOT_CONFIG`, `PMBOT_MODE`,
`PMBOT_TOKEN_IDS`, `PMBOT_LOG_LEVEL`. Secrets (private keys) are only ever read
from the environment, never from the YAML file.

## Risk controls

Every order passes all of these before it can reach the exchange. Rejections
are logged with a machine-readable reason and counted in reports.

| Rule | What it prevents |
|---|---|
| Kill switch (manual, `KILL` file, or daily loss limit) | Any new order once tripped; working orders are cancelled. Sticky until an operator resets it. |
| Duplicate `client_order_id` | The same order being submitted twice. |
| Stale book / one-sided book | Trading blind. The engine also pulls working orders on a stale token. |
| Max spread, min depth (buys only) | Taking new risk in broken or thin markets. Exits stay allowed. |
| Tick alignment, price bounds, min order size | Orders the exchange would reject anyway, and buying near-resolved markets. |
| Price collar around the midpoint | Fat-finger prices. |
| Max order size and notional | Oversized single orders. |
| Position held minus working sells | Selling shares you don't have (Polymarket has no shorting). |
| Cash minus working buys | Over-committing capital. |
| Max position per token (incl. working buys) | Concentration. |
| Max total exposure | Total capital at risk across all markets. |
| Max open orders, max orders per minute | Runaway loops and API bans. |
| Daily loss limit | Trips the kill switch on realized + unrealized loss. |

## Reliability

- **Idempotent placement.** Each order gets a deterministic `client_order_id`;
  retries reuse it, so a lost acknowledgement can never create a second order.
  After retries are exhausted the engine reconciles with exchange state instead
  of guessing.
- **Self-healing data.** WebSocket reconnects with jittered exponential
  backoff; the server re-sends full snapshots on resubscribe. `PONG` confirms
  the feed is alive, so quiet markets don't look stale.
- **Book integrity.** After every update the local top of book is checked
  against the server-reported best bid/ask. Stale levels (seen on live data when
  an order matches through the complementary outcome) are trimmed on the spot;
  anything else triggers a REST resnapshot. Updates for the complementary outcome
  are filtered out.
- **Graceful shutdown.** SIGINT/SIGTERM cancel all working orders and write a
  session report to `reports/`.
- **Structured logs.** JSON lines in `logs/pmbot.jsonl` (readable console
  output by default; `--json-logs` for JSON on the console too).

## Testing and verification

```bash
pytest -q
pmbot simulate --seed 42
```

The simulator runs the real engine, risk manager and strategy against seeded
synthetic markets:

| Scenario | Stress |
|---|---|
| `calm` | Baseline. |
| `volatile` | 3x volatility. |
| `crash` | A 40-point collapse in 10 steps. |
| `liquidity_drain` | Depth decays to almost nothing, spreads widen. |
| `spread_blowout` | Spread jumps to ~24 points. |
| `stale_feed` | Feed freezes after a sharp move. |
| `api_failures` | 25% network errors, 15% lost acks, 5% rejections. |
| `partial_fills` | Thin book, small partial fills. |

After every single book update it checks that the position limit is never
exceeded and cash never goes negative. At the end of each run it checks that no
duplicate orders were created despite retries, that no orders were placed after
the kill switch, that open orders were cancelled on halt, and that the portfolio
matches an independent replay of the raw fill log.

Each result carries a SHA-256 **fingerprint** of all fills and the final
portfolio. Same seed, same code: same fingerprint. That makes results
independently verifiable. The test suite runs every scenario with three seeds
and asserts determinism. CI (`.github/workflows/ci.yml`) runs tests and
publishes the simulation report as a build artifact.

There is also an integration test that runs the live paper-trading loop against
a local WebSocket server speaking Polymarket's protocol, including a forced
disconnect.

## Plugging in an existing strategy

Wrap the existing logic in a class implementing `Strategy.on_book`, register it
in `strategy/__init__.py`, and select it in the config. The strategy's code and
parameters are not modified. Risk limits live in config, separate from strategy
logic.

```python
class ClientStrategy(Strategy):
    name = "client_v1"

    def on_book(self, book, ctx):
        # call the existing code unchanged and translate its output into Signals
        ...
```

## Going live

Live execution requires all of the following:

1. Simulation and paper trading results reviewed and approved.
2. `trading.mode: live` **and** `PMBOT_LIVE_TRADING_CONFIRMED=I_UNDERSTAND_THE_RISKS`.
3. The live adapter implemented with the official `py-clob-client` (plan in
   `execution/live.py`): signed GTC orders, re-posting the same signed order
   on retry for idempotency, the authenticated `user` channel for fills, and a
   REST reconciliation after every reconnect.
4. A small-capital rollout with tight limits first.

## Known limitations

- Paper fills are an approximation: queue position is unknown, so resting
  orders fill only when the market reaches them.
- Prices use floats with tick-aligned rounding. Production accounting would
  move to `Decimal`.
- The daily loss limit reacts after the loss is observed, so the realized loss
  can slightly exceed the limit in a gap (visible in the `crash` scenario).
- Single process, in-memory state. Persistence and restart recovery come with
  the live adapter.
