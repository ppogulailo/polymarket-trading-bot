"""Deterministic scenario runner + invariant checks + report generation.

Same seed + same config => byte-identical results (checked via a SHA-256
fingerprint of every fill and the final portfolio). Anyone can re-run
`pmbot simulate --seed 42` and compare fingerprints with the published report.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import random
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path

from pmbot.config import Config, RiskLimits
from pmbot.engine import TradingEngine
from pmbot.execution.paper import PaperExchange
from pmbot.portfolio import Portfolio
from pmbot.risk.manager import RiskManager
from pmbot.sim.synthetic import SCENARIOS, Scenario, SyntheticMarket
from pmbot.strategy import build_strategy

T0 = 1_700_000_000.0
TOKENS = ("SIM-A", "SIM-B")

# Strategy is deliberately configured to WANT more risk than the limits allow,
# so the report shows the risk layer doing its job.
SIM_STRATEGY_PARAMS = {"order_size": 30.0, "max_position": 300.0, "entry_threshold": 0.012,
                       "warmup": 20, "cooldown_seconds": 3.0, "aggressive": True}


@dataclass
class InvariantResult:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class ScenarioResult:
    scenario: str
    description: str
    seed: int
    steps: int
    final_equity: float
    pnl: float
    max_drawdown: float
    fills: int
    orders_accepted: int
    signals: int
    risk_rejected: int
    rejections_by_reason: dict
    exchange_retries: int
    ambiguous_recovered: int
    duplicates_absorbed: int
    stale_skips: int
    kill_switch: str | None
    max_position_seen: float
    invariants: list[InvariantResult] = field(default_factory=list)
    fingerprint: str = ""

    @property
    def all_passed(self) -> bool:
        return all(i.passed for i in self.invariants)


async def _noop_sleep(_: float) -> None:
    return None


async def run_scenario_async(name: str, seed: int, cfg: Config | None = None) -> ScenarioResult:
    cfg = cfg or Config()
    limits: RiskLimits = deepcopy(cfg.risk)
    # Synthetic feed ticks every second, so "stale" is judged on that cadence.
    limits.max_book_age_seconds = min(limits.max_book_age_seconds, 5.0)
    scenario: Scenario = SCENARIOS[name]()
    rng = random.Random(f"{seed}:{name}")

    markets = {tok: SyntheticMarket(tok, random.Random(f"{seed}:{name}:{tok}"), p0)
               for tok, p0 in zip(TOKENS, (0.55, 0.40))}
    portfolio = Portfolio(cash=cfg.trading.starting_cash)
    risk = RiskManager(limits)
    exchange = PaperExchange(fee_rate=cfg.trading.fee_rate, failures=scenario.failures,
                             rng=random.Random(rng.random()))
    strategy = build_strategy("mean_reversion", SIM_STRATEGY_PARAMS)
    engine = TradingEngine(strategy, risk, exchange, portfolio,
                           order_ttl_seconds=cfg.trading.order_ttl_seconds,
                           sleep=_noop_sleep, run_id=f"sim{seed}")

    peak = equity = portfolio.cash
    max_dd = 0.0
    max_pos = 0.0
    min_cash = portfolio.cash
    halted_at: float | None = None
    violations: list[str] = []

    for t in range(scenario.steps):
        for tok in TOKENS:
            now = T0 + t + (0.5 if tok == "SIM-B" else 0.0)
            book = markets[tok].step(t, now, scenario)
            await engine.on_book(book, now)
            if risk.halted and halted_at is None:
                halted_at = now

            # invariants checked after EVERY update, not just at the end
            for token, pos in portfolio.positions.items():
                max_pos = max(max_pos, pos.qty)
                if pos.qty > limits.max_position_per_token + 1e-6:
                    violations.append(f"t={t} position {token}={pos.qty}")
                if pos.qty < -1e-9:
                    violations.append(f"t={t} negative position {token}={pos.qty}")
            min_cash = min(min_cash, portfolio.cash)

        equity = portfolio.equity(engine.marks)
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)

    orders_at_exchange = list(exchange.orders.values())
    accepted = engine.stats.orders_placed + engine.stats.ambiguous_recovered
    after_halt = [o for o in orders_at_exchange if halted_at is not None and o.created_at > halted_at]

    invariants = [
        InvariantResult("position_limit_never_exceeded", not violations,
                        "; ".join(violations[:3]) or f"max seen {max_pos:.1f} <= {limits.max_position_per_token}"),
        InvariantResult("cash_never_negative", min_cash >= -1e-9, f"min cash {min_cash:.2f}"),
        InvariantResult("no_duplicate_orders_despite_retries", len(orders_at_exchange) == accepted,
                        f"exchange has {len(orders_at_exchange)} orders, engine accepted {accepted}, "
                        f"place calls {exchange.place_calls}"),
        InvariantResult("no_orders_after_kill_switch", not after_halt,
                        f"{len(after_halt)} orders after halt" if halted_at else "kill switch not tripped"),
        InvariantResult("portfolio_reconciles_with_fills", _reconciles(portfolio, exchange, cfg),
                        "cash/positions recomputed from the raw fill log match"),
    ]
    if halted_at is not None:
        open_after = [o for o in orders_at_exchange if not o.status.is_terminal]
        invariants.append(InvariantResult("open_orders_cancelled_on_halt", not open_after,
                                          f"{len(open_after)} still open"))

    fills_blob = json.dumps([(f.client_order_id, f.side.value, round(f.price, 6), round(f.size, 6),
                              f.timestamp) for f in exchange.fills])
    final = json.dumps(portfolio.snapshot(engine.marks), sort_keys=True)
    fingerprint = hashlib.sha256((fills_blob + final).encode()).hexdigest()[:16]

    return ScenarioResult(
        scenario=name, description=scenario.description, seed=seed, steps=scenario.steps,
        final_equity=round(equity, 4), pnl=round(equity - cfg.trading.starting_cash, 4),
        max_drawdown=round(max_dd, 4), fills=len(exchange.fills), orders_accepted=accepted,
        signals=engine.stats.signals, risk_rejected=engine.stats.risk_rejected,
        rejections_by_reason=dict(sorted(risk.rejections.items())),
        exchange_retries=engine.stats.exchange_retries,
        ambiguous_recovered=engine.stats.ambiguous_recovered,
        duplicates_absorbed=exchange.duplicates_absorbed,
        stale_skips=engine.stats.stale_skips,
        kill_switch=risk.kill_switch_reason, max_position_seen=round(max_pos, 4),
        invariants=invariants, fingerprint=fingerprint,
    )


def _reconciles(portfolio: Portfolio, exchange: PaperExchange, cfg: Config) -> bool:
    """Independently replay the fill log and compare with the live portfolio."""
    replay = Portfolio(cash=cfg.trading.starting_cash)
    for fill in exchange.fills:
        replay.apply_fill(fill)
    same_cash = abs(replay.cash - portfolio.cash) < 1e-6
    same_pos = all(abs(replay.qty(t) - p.qty) < 1e-6 for t, p in portfolio.positions.items())
    return same_cash and same_pos


def run_scenario(name: str, seed: int, cfg: Config | None = None) -> ScenarioResult:
    return asyncio.run(run_scenario_async(name, seed, cfg))


def run_all(seed: int, cfg: Config | None = None, names: list[str] | None = None) -> list[ScenarioResult]:
    return [run_scenario(n, seed, cfg) for n in (names or list(SCENARIOS))]


def write_report(results: list[ScenarioResult], out_dir: str | Path = "reports") -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    seed = results[0].seed if results else 0

    json_path = out / f"simulation_seed{seed}.json"
    json_path.write_text(json.dumps([asdict(r) | {"all_passed": r.all_passed} for r in results],
                                    indent=2), encoding="utf-8")

    lines = [
        f"# Simulation report (seed {seed})",
        "",
        "Synthetic markets, paper exchange, identical engine/risk code as paper/live mode.",
        f"Re-run with `pmbot simulate --seed {seed}` and compare fingerprints: they must match exactly.",
        "",
        "| Scenario | Fills | Orders | Risk rejects | Retries | PnL | Max DD | Kill switch | Invariants | Fingerprint |",
        "|---|---:|---:|---:|---:|---:|---:|---|---|---|",
    ]
    for r in results:
        ok = sum(i.passed for i in r.invariants)
        lines.append(
            f"| {r.scenario} | {r.fills} | {r.orders_accepted} | {r.risk_rejected} | {r.exchange_retries} "
            f"| {r.pnl:+.2f} | {r.max_drawdown:.2f} | {'yes' if r.kill_switch else 'no'} "
            f"| {'PASS' if r.all_passed else 'FAIL'} {ok}/{len(r.invariants)} | `{r.fingerprint}` |")
    lines += ["", "PnL comes from a placeholder strategy and is NOT a performance claim; "
              "the point is that limits, retries and accounting behave correctly under stress.", ""]
    for r in results:
        lines += [f"## {r.scenario}", "", r.description, ""]
        if r.kill_switch:
            lines.append(f"- Kill switch: {r.kill_switch}")
        if r.stale_skips:
            lines.append(f"- Updates skipped because data was stale (working orders pulled): {r.stale_skips}")
        if r.rejections_by_reason:
            reasons = ", ".join(f"{k}: {v}" for k, v in r.rejections_by_reason.items())
            lines.append(f"- Risk rejections by reason: {reasons}")
        if r.exchange_retries:
            lines.append(f"- Placement retries: {r.exchange_retries}; retries of already-accepted orders "
                         f"absorbed by idempotency (no duplicate created): {r.duplicates_absorbed}; "
                         f"orders recovered by post-failure reconciliation: {r.ambiguous_recovered}")
        for inv in r.invariants:
            lines.append(f"- [{'x' if inv.passed else ' '}] {inv.name}: {inv.detail}")
        lines.append("")
    md_path = out / f"simulation_seed{seed}.md"
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return md_path, json_path
