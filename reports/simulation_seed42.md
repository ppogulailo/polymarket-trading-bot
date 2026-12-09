# Simulation report (seed 42)

Synthetic markets, paper exchange, identical engine/risk code as paper/live mode.
Re-run with `pmbot simulate --seed 42` and compare fingerprints: they must match exactly.

| Scenario | Fills | Orders | Risk rejects | Retries | PnL | Max DD | Kill switch | Invariants | Fingerprint |
|---|---:|---:|---:|---:|---:|---:|---|---|---|
| calm | 62 | 62 | 1 | 0 | -20.40 | 20.55 | no | PASS 5/5 | `3dd7d6b65d3cbe9a` |
| volatile | 143 | 143 | 43 | 0 | -38.55 | 61.05 | yes | PASS 6/6 | `90854a4bf55fa81a` |
| crash | 92 | 92 | 2 | 0 | -51.30 | 54.00 | yes | PASS 6/6 | `13e1f8cdcc68f0b3` |
| liquidity_drain | 25 | 24 | 23 | 0 | -7.20 | 7.20 | no | PASS 5/5 | `5cbd35234414fd17` |
| spread_blowout | 91 | 91 | 9 | 0 | -43.95 | 46.20 | no | PASS 5/5 | `56fcd6aafb05ce78` |
| stale_feed | 30 | 30 | 0 | 0 | -8.70 | 8.70 | no | PASS 5/5 | `bdf88bc3354deb58` |
| api_failures | 98 | 98 | 18 | 49 | -33.30 | 34.50 | no | PASS 5/5 | `b85ff85dbb59c69f` |
| partial_fills | 257 | 47 | 12 | 0 | -34.38 | 36.58 | no | PASS 5/5 | `6d2af00a76c7ca0c` |

PnL comes from a placeholder strategy and is NOT a performance claim; the point is that limits, retries and accounting behave correctly under stress.

## calm

Low volatility, tight spread, deep book.

- Risk rejections by reason: max_position_per_token: 1
- [x] position_limit_never_exceeded: max seen 180.0 <= 200.0
- [x] cash_never_negative: min cash 871.60
- [x] no_duplicate_orders_despite_retries: exchange has 62 orders, engine accepted 62, place calls 62
- [x] no_orders_after_kill_switch: kill switch not tripped
- [x] portfolio_reconciles_with_fills: cash/positions recomputed from the raw fill log match

## volatile

3x volatility: frequent large price swings.

- Kill switch: daily_loss 50.25 > 50.0
- Risk rejections by reason: max_position_per_token: 4, rate_limit: 39
- [x] position_limit_never_exceeded: max seen 180.0 <= 200.0
- [x] cash_never_negative: min cash 820.60
- [x] no_duplicate_orders_despite_retries: exchange has 143 orders, engine accepted 143, place calls 143
- [x] no_orders_after_kill_switch: 0 orders after halt
- [x] portfolio_reconciles_with_fills: cash/positions recomputed from the raw fill log match
- [x] open_orders_cancelled_on_halt: 0 still open

## crash

Token A collapses ~40 points in 10 steps at t=300 (news shock).

- Kill switch: daily_loss 51.30 > 50.0
- Risk rejections by reason: max_position_per_token: 1, rate_limit: 1
- [x] position_limit_never_exceeded: max seen 180.0 <= 200.0
- [x] cash_never_negative: min cash 890.20
- [x] no_duplicate_orders_despite_retries: exchange has 92 orders, engine accepted 92, place calls 92
- [x] no_orders_after_kill_switch: 0 orders after halt
- [x] portfolio_reconciles_with_fills: cash/positions recomputed from the raw fill log match
- [x] open_orders_cancelled_on_halt: 0 still open

## liquidity_drain

From t=250 depth decays to almost nothing and spreads widen.

- Risk rejections by reason: spread_too_wide: 23
- [x] position_limit_never_exceeded: max seen 90.0 <= 200.0
- [x] cash_never_negative: min cash 950.20
- [x] no_duplicate_orders_despite_retries: exchange has 24 orders, engine accepted 24, place calls 24
- [x] no_orders_after_kill_switch: kill switch not tripped
- [x] portfolio_reconciles_with_fills: cash/positions recomputed from the raw fill log match

## spread_blowout

Spread jumps to ~24 points for t in [250, 350).

- Risk rejections by reason: max_position_per_token: 3, spread_too_wide: 6
- [x] position_limit_never_exceeded: max seen 180.0 <= 200.0
- [x] cash_never_negative: min cash 877.30
- [x] no_duplicate_orders_despite_retries: exchange has 91 orders, engine accepted 91, place calls 91
- [x] no_orders_after_kill_switch: kill switch not tripped
- [x] portfolio_reconciles_with_fills: cash/positions recomputed from the raw fill log match

## stale_feed

Token A drops sharply, then its feed freezes for t in [250, 330) while the bot keeps re-evaluating the last (stale) book.

- Updates skipped because data was stale (working orders pulled): 75
- [x] position_limit_never_exceeded: max seen 60.0 <= 200.0
- [x] cash_never_negative: min cash 928.00
- [x] no_duplicate_orders_despite_retries: exchange has 30 orders, engine accepted 30, place calls 30
- [x] no_orders_after_kill_switch: kill switch not tripped
- [x] portfolio_reconciles_with_fills: cash/positions recomputed from the raw fill log match

## api_failures

25% network errors, 15% lost acks, 5% rejections on order placement.

- Risk rejections by reason: max_position_per_token: 2, rate_limit: 16
- Placement retries: 49; retries of already-accepted orders absorbed by idempotency (no duplicate created): 12; orders recovered by post-failure reconciliation: 0
- [x] position_limit_never_exceeded: max seen 180.0 <= 200.0
- [x] cash_never_negative: min cash 863.50
- [x] no_duplicate_orders_despite_retries: exchange has 98 orders, engine accepted 98, place calls 154
- [x] no_orders_after_kill_switch: kill switch not tripped
- [x] portfolio_reconciles_with_fills: cash/positions recomputed from the raw fill log match

## partial_fills

Thin book, at most 5 shares fill per match event.

- Risk rejections by reason: max_position_per_token: 12
- [x] position_limit_never_exceeded: max seen 180.0 <= 200.0
- [x] cash_never_negative: min cash 851.70
- [x] no_duplicate_orders_despite_retries: exchange has 47 orders, engine accepted 47, place calls 47
- [x] no_orders_after_kill_switch: kill switch not tripped
- [x] portfolio_reconciles_with_fills: cash/positions recomputed from the raw fill log match
