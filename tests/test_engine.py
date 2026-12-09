import asyncio
import random

from pmbot.config import RiskLimits
from pmbot.engine import TradingEngine
from pmbot.execution.paper import FailureModel, PaperExchange
from pmbot.models import OrderStatus, Side, Signal
from pmbot.portfolio import Portfolio
from pmbot.risk.manager import RiskManager
from pmbot.strategy.base import Strategy, StrategyContext

from conftest import NOW, make_book


class Scripted(Strategy):
    """Emits a predefined list of signals, one per book update."""
    name = "scripted"

    def __init__(self, signals):
        self.queue = list(signals)
        self.calls = 0

    def on_book(self, book, ctx: StrategyContext):
        self.calls += 1
        return [self.queue.pop(0)] if self.queue else []


async def _no_sleep(_):
    return None


def make_engine(signals, failures=None, limits=None, cash=1000, seed=0):
    ex = PaperExchange(failures=failures, rng=random.Random(seed))
    eng = TradingEngine(Scripted(signals), RiskManager(limits or RiskLimits()), ex,
                        Portfolio(cash=cash), order_ttl_seconds=30, sleep=_no_sleep, run_id="t")
    return eng, ex


def test_signal_flows_through_risk_to_fill():
    eng, ex = make_engine([Signal("T1", Side.BUY, 0.51, 10)])
    asyncio.run(eng.on_book(make_book(), NOW))
    assert eng.portfolio.qty("T1") == 10 and eng.stats.fills == 1


def test_risk_rejection_never_reaches_exchange():
    eng, ex = make_engine([Signal("T1", Side.SELL, 0.49, 10)])  # nothing to sell
    asyncio.run(eng.on_book(make_book(), NOW))
    assert ex.place_calls == 0 and eng.stats.risk_rejected == 1


def test_network_errors_are_retried_with_same_client_id():
    eng, ex = make_engine([Signal("T1", Side.BUY, 0.51, 10)],
                          failures=FailureModel(place_error_rate=0.6), seed=3)
    asyncio.run(eng.on_book(make_book(), NOW))
    assert ex.place_calls >= 2
    assert len(ex.orders) == 1 and eng.portfolio.qty("T1") == 10


def test_lost_acks_never_duplicate_orders():
    # every ack is lost: the engine retries, the exchange absorbs the duplicates
    eng, ex = make_engine([Signal("T1", Side.BUY, 0.51, 10)], failures=FailureModel(lost_ack_rate=1.0))
    asyncio.run(eng.on_book(make_book(), NOW))
    assert len(ex.orders) == 1 and ex.duplicates_absorbed >= 1
    assert eng.stats.exchange_retries == 1 and eng.stats.orders_placed == 1
    assert eng.portfolio.qty("T1") == 10                # filled exactly once


def test_kill_switch_cancels_working_orders_and_stops_strategy():
    eng, ex = make_engine([Signal("T1", Side.BUY, 0.50, 10)])  # rests (best ask is 0.51)
    asyncio.run(eng.on_book(make_book(), NOW))
    assert len(eng.open_orders()) == 1
    eng.risk.trip("manual")
    calls = eng.strategy.calls
    asyncio.run(eng.on_book(make_book(), NOW + 1))
    assert not eng.open_orders() and eng.strategy.calls == calls


def test_stale_data_pulls_orders_and_skips_strategy():
    eng, ex = make_engine([Signal("T1", Side.BUY, 0.50, 10)])
    asyncio.run(eng.on_book(make_book(), NOW))
    order = next(iter(ex.orders.values()))
    calls = eng.strategy.calls
    asyncio.run(eng.on_book(make_book(ts=NOW), NOW + 20))   # same old data, 20s later
    assert order.status == OrderStatus.CANCELLED and eng.stats.stale_skips == 1
    assert eng.strategy.calls == calls


def test_orders_expire_after_ttl():
    eng, ex = make_engine([Signal("T1", Side.BUY, 0.50, 10)])
    asyncio.run(eng.on_book(make_book(), NOW))
    asyncio.run(eng.on_book(make_book(ts=NOW + 31), NOW + 31))
    assert next(iter(ex.orders.values())).status == OrderStatus.CANCELLED


class AlwaysLostAck(PaperExchange):
    """Accepts the order, then every call (including retries) times out."""

    async def place_order(self, req, now):
        if req.client_order_id not in self.orders:
            await super().place_order(req, now)
        raise __import__("pmbot.execution.base", fromlist=["ExchangeError"]).ExchangeError("timeout")


def test_ambiguous_failure_is_reconciled_with_exchange_state():
    ex = AlwaysLostAck(rng=random.Random(0))
    eng = TradingEngine(Scripted([Signal("T1", Side.BUY, 0.50, 10)]), RiskManager(RiskLimits()), ex,
                        Portfolio(cash=1000), sleep=_no_sleep, run_id="t")
    asyncio.run(eng.on_book(make_book(), NOW))
    assert eng.stats.ambiguous_recovered == 1 and eng.stats.place_failed == 0
    assert len(eng.open_orders()) == 1   # engine knows the order is working: no blind re-submit
