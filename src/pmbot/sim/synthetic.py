"""Synthetic, seeded order book generator with stress scenarios.

The "true" probability follows a bounded random walk. Each step we build an
L2 book around it. Scenarios bend the parameters over time to reproduce
conditions that break naive bots: crashes, liquidity drain, spread blowouts,
frozen feeds, flaky APIs, thin books.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

from pmbot.execution.paper import FailureModel
from pmbot.models import Level, OrderBook


@dataclass
class MarketState:
    p: float = 0.5
    vol: float = 0.004
    half_spread: float = 0.01
    depth: float = 150.0
    frozen: bool = False      # feed stalls: no fresh book published
    shock: float = 0.0        # deterministic drift added this step


@dataclass
class Scenario:
    name: str
    description: str
    steps: int = 600
    failures: FailureModel = field(default_factory=FailureModel)

    def modify(self, token: str, t: int, s: MarketState) -> None:
        """Mutate market state for step t. Default: nothing special."""


class Calm(Scenario):
    def __init__(self):
        super().__init__("calm", "Low volatility, tight spread, deep book.")


class Volatile(Scenario):
    def __init__(self):
        super().__init__("volatile", "3x volatility: frequent large price swings.")

    def modify(self, token, t, s):
        s.vol = 0.012


class Crash(Scenario):
    def __init__(self):
        super().__init__("crash", "Token A collapses ~40 points in 10 steps at t=300 (news shock).")

    def modify(self, token, t, s):
        s.shock = -0.04 if token == "SIM-A" and 300 <= t < 310 else 0.0
        if token == "SIM-A" and 300 <= t < 330:
            s.half_spread = 0.04


class LiquidityDrain(Scenario):
    def __init__(self):
        super().__init__("liquidity_drain", "From t=250 depth decays to almost nothing and spreads widen.")

    def modify(self, token, t, s):
        if t >= 250:
            s.depth = max(2.0, s.depth * 0.97)
            s.half_spread = min(0.06, s.half_spread + 0.0005)


class SpreadBlowout(Scenario):
    def __init__(self):
        super().__init__("spread_blowout", "Spread jumps to ~24 points for t in [250, 350).")

    def modify(self, token, t, s):
        s.half_spread = 0.12 if 250 <= t < 350 else 0.01


class StaleFeed(Scenario):
    def __init__(self):
        super().__init__("stale_feed", "Token A drops sharply, then its feed freezes for t in [250, 330) "
                                       "while the bot keeps re-evaluating the last (stale) book.")

    def modify(self, token, t, s):
        s.shock = -0.02 if token == "SIM-A" and 246 <= t < 250 else 0.0
        s.frozen = token == "SIM-A" and 250 <= t < 330


class ApiFailures(Scenario):
    def __init__(self):
        super().__init__("api_failures", "25% network errors, 15% lost acks, 5% rejections on order placement.",
                         failures=FailureModel(place_error_rate=0.25, lost_ack_rate=0.15, reject_rate=0.05))


class PartialFills(Scenario):
    def __init__(self):
        super().__init__("partial_fills", "Thin book, at most 5 shares fill per match event.",
                         failures=FailureModel(max_fill_per_match=5.0))

    def modify(self, token, t, s):
        s.depth = 40.0


SCENARIOS: dict[str, type[Scenario]] = {
    cls().name: cls for cls in
    (Calm, Volatile, Crash, LiquidityDrain, SpreadBlowout, StaleFeed, ApiFailures, PartialFills)
}


def build_book(token: str, s: MarketState, rng: random.Random, ts: float,
               tick: float = 0.01, levels: int = 5) -> OrderBook:
    p = min(1 - tick, max(tick, s.p))
    bid0 = math.floor((p - s.half_spread) / tick + 1e-9) * tick
    ask0 = math.ceil((p + s.half_spread) / tick - 1e-9) * tick
    bid0 = min(max(tick, bid0), 1 - 2 * tick)
    ask0 = max(min(1 - tick, ask0), bid0 + tick)
    bids = [Level(round(bid0 - i * tick, 4), round(s.depth * rng.uniform(0.5, 1.5), 1))
            for i in range(levels) if bid0 - i * tick >= tick - 1e-9]
    asks = [Level(round(ask0 + i * tick, 4), round(s.depth * rng.uniform(0.5, 1.5), 1))
            for i in range(levels) if ask0 + i * tick <= 1 - tick + 1e-9]
    book = OrderBook(token_id=token, bids=bids, asks=asks, timestamp=ts, tick_size=tick, min_order_size=5.0)
    book.sort()
    return book


class SyntheticMarket:
    def __init__(self, token: str, rng: random.Random, p0: float = 0.5):
        self.token = token
        self.rng = rng
        self.base = MarketState(p=p0)
        self.state = MarketState(p=p0)
        self.last_book: OrderBook | None = None

    def step(self, t: int, ts: float, scenario: Scenario) -> OrderBook:
        s = self.state
        # reset per-step knobs to baseline, then let the scenario bend them
        s.vol, s.frozen, s.shock = self.base.vol, False, 0.0
        if not isinstance(scenario, (LiquidityDrain,)):
            s.depth, s.half_spread = self.base.depth, self.base.half_spread
        scenario.modify(self.token, t, s)

        # Always advance the RNG the same way so scenarios stay comparable.
        noise = self.rng.gauss(0, s.vol)
        s.p = min(0.97, max(0.03, s.p + noise + s.shock))
        book = build_book(self.token, s, self.rng, ts)
        if s.frozen and self.last_book is not None:
            return self.last_book          # same object, same (old) timestamp
        self.last_book = book
        return book
