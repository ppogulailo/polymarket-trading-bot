"""Watch a stress scenario play out live in the dashboard.

Runs the same engine, risk manager, strategy and paper exchange as
`pmbot simulate`, but paced in real time so you can see each signal, fill,
risk rejection and kill-switch event as it happens.
"""
from __future__ import annotations

import asyncio
import logging
import random
import signal
from copy import deepcopy

from pmbot.config import Config
from pmbot.engine import TradingEngine
from pmbot.execution.paper import PaperExchange
from pmbot.portfolio import Portfolio
from pmbot.risk.manager import RiskManager
import hashlib
import json

from pmbot.sim.runner import SIM_STRATEGY_PARAMS, T0, TOKENS, run_scenario_async
from pmbot.sim.synthetic import SCENARIOS, SyntheticMarket
from pmbot.strategy import build_strategy
from pmbot.ui.server import start_dashboard
from pmbot.ui.state import Dashboard

log = logging.getLogger(__name__)


async def _noop_sleep(_: float) -> None:
    return None


async def run_replay(cfg: Config, scenario_name: str, seed: int = 42, speed: float = 8.0,
                     host: str = "127.0.0.1", port: int = 8050, loop_forever: bool = False) -> None:
    stop = asyncio.Event()
    aloop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            aloop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    runner = None
    names = list(SCENARIOS) if scenario_name == "all" else [scenario_name]
    while not stop.is_set():
        for name in names:
            if stop.is_set():
                break
            scenario = SCENARIOS[name]()
            limits = deepcopy(cfg.risk)
            limits.max_book_age_seconds = min(limits.max_book_age_seconds, 5.0)
            markets = {tok: SyntheticMarket(tok, random.Random(f"{seed}:{name}:{tok}"), p0)
                       for tok, p0 in zip(TOKENS, (0.55, 0.40))}
            rng = random.Random(f"{seed}:{name}")
            exchange = PaperExchange(fee_rate=cfg.trading.fee_rate, failures=scenario.failures,
                                     rng=random.Random(rng.random()))
            engine = TradingEngine(build_strategy("mean_reversion", SIM_STRATEGY_PARAMS), RiskManager(limits),
                                   exchange, Portfolio(cash=cfg.trading.starting_cash),
                                   order_ttl_seconds=cfg.trading.order_ttl_seconds,
                                   sleep=_noop_sleep, run_id=f"sim{seed}")
            labels = {"SIM-A": "Synthetic market A (starts at 0.55)", "SIM-B": "Synthetic market B (starts at 0.40)"}
            dash = Dashboard(engine, labels, limits, f"SIMULATION · {name} · seed {seed}",
                             lambda: {"connected": True, "label": "Synthetic feed"})
            dash.extra = {"scenario": name, "description": scenario.description, "step": 0,
                          "steps": scenario.steps, "done": False}
            dash.attach()
            if runner is None:
                runner = await start_dashboard(dash, host, port)
            else:
                runner.app["dash_swap"](dash)
            dash.add_event("info", f"Scenario started: {name}", detail=scenario.description)

            for t in range(scenario.steps):
                if stop.is_set():
                    break
                for tok in TOKENS:
                    now = T0 + t + (0.5 if tok == "SIM-B" else 0.0)
                    await engine.on_book(markets[tok].step(t, now, scenario), now)
                dash.extra["step"] = t + 1
                dash.sample()
                await asyncio.sleep(1 / speed)

            if not stop.is_set():
                # Independent verification: the batch runner replays the same seed and checks invariants.
                result = await run_scenario_async(name, seed, cfg)
                passed = sum(i.passed for i in result.invariants)
                mine = _fingerprint(exchange, engine)
                same = mine == result.fingerprint
                dash.extra.update(done=True, passed=result.all_passed and same,
                                  summary=f"{passed} of {len(result.invariants)} safety checks passed. "
                                          f"Fingerprint {mine} "
                                          f"{'matches the batch run, so the result is reproducible.' if same else 'differs from the batch run ' + result.fingerprint + '.'}")
                for inv in result.invariants:
                    dash.add_event("check" if inv.passed else "error",
                                   f"{'Passed' if inv.passed else 'Failed'}: {inv.name.replace('_', ' ')}",
                                   detail=inv.detail)
                await _wait(stop, 6 if (len(names) > 1 or loop_forever) else None)
            dash.detach()
        if not loop_forever:
            break
    if runner is not None:
        await runner.cleanup()


def _fingerprint(exchange: PaperExchange, engine: TradingEngine) -> str:
    fills_blob = json.dumps([(f.client_order_id, f.side.value, round(f.price, 6), round(f.size, 6), f.timestamp)
                             for f in exchange.fills])
    final = json.dumps(engine.portfolio.snapshot(engine.marks), sort_keys=True)
    return hashlib.sha256((fills_blob + final).encode()).hexdigest()[:16]


async def _wait(stop: asyncio.Event, seconds: float | None) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
