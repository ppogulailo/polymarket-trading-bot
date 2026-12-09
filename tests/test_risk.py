import pytest

from pmbot.config import RiskLimits
from pmbot.models import Fill, Order, OrderRequest, OrderStatus, Side
from pmbot.portfolio import Portfolio
from pmbot.risk.manager import RiskManager

from conftest import NOW, make_book

_ids = iter(range(1, 10_000))


def req(side=Side.BUY, price=0.51, size=10, token="T1", cid=None):
    return OrderRequest(cid or f"c{next(_ids)}", token, side, price, size)


def check(rm, r, book=None, pf=None, open_orders=(), marks=None, now=NOW):
    book = book if book is not None else make_book()
    pf = pf or Portfolio(cash=1000)
    return rm.check(r, book, pf, list(open_orders), marks or {"T1": book.mid}, now)


@pytest.fixture
def rm():
    return RiskManager(RiskLimits())


def test_happy_path(rm):
    assert check(rm, req()).approved


def test_kill_switch_blocks_everything(rm):
    rm.trip("manual")
    d = check(rm, req())
    assert not d.approved and d.reason.startswith("kill_switch")
    rm.reset_kill_switch()
    assert check(rm, req()).approved


def test_duplicate_client_order_id(rm):
    assert check(rm, req(cid="same")).approved
    assert check(rm, req(cid="same")).reason == "duplicate_client_order_id"


@pytest.mark.parametrize("book,reason", [
    (None, "no_book"),
    (make_book(ts=NOW - 60), "stale_book"),
    (make_book(asks=()), "one_sided_book"),
    (make_book(bids=((0.30, 100),), asks=((0.60, 100),)), "spread_too_wide"),
    (make_book(asks=((0.51, 3),)), "insufficient_liquidity"),
])
def test_market_quality_guards(rm, book, reason):
    pf = Portfolio(cash=1000)
    d = rm.check(req(), book, pf, [], {}, NOW)
    assert not d.approved and d.reason.startswith(reason)


@pytest.mark.parametrize("r,reason", [
    (req(price=0.515), "price_not_on_tick"),
    (req(price=0.60), "price_collar"),
    (req(size=2), "below_min_order_size"),
    (req(size=60), "max_order_size"),
    (req(price=0.51, size=49.5), "max_order_notional"),
    (req(price=0.0), "non_positive_order"),
])
def test_order_sanity(rm, r, reason):
    d = check(rm, r)
    assert not d.approved and d.reason.startswith(reason), d.reason


def test_buy_price_bounds():
    rm = RiskManager(RiskLimits(price_collar=1.0))
    b = make_book(bids=((0.98, 100),), asks=((0.99, 100),))
    d = check(rm, req(price=0.99), book=b, marks={"T1": b.mid})
    assert d.reason.startswith("price_out_of_bounds")


def test_cannot_sell_what_you_do_not_hold(rm):
    pf = Portfolio(cash=1000)
    assert check(rm, req(Side.SELL, 0.49, 10), pf=pf).reason.startswith("insufficient_position")
    pf.apply_fill(Fill("x", "T1", Side.BUY, 0.5, 10))
    assert check(rm, req(Side.SELL, 0.49, 10), pf=pf).approved


def test_sell_reservations_prevent_double_selling(rm):
    pf = Portfolio(cash=1000)
    pf.apply_fill(Fill("x", "T1", Side.BUY, 0.5, 10))
    working = Order(req(Side.SELL, 0.49, 10), OrderStatus.OPEN)
    assert not check(rm, req(Side.SELL, 0.49, 5), pf=pf, open_orders=[working]).approved


def test_exits_allowed_when_spread_blows_out(rm):
    pf = Portfolio(cash=1000)
    pf.apply_fill(Fill("x", "T1", Side.BUY, 0.5, 10))
    wide = make_book(bids=((0.30, 100),), asks=((0.60, 100),))
    assert not check(rm, req(Side.BUY, 0.45, 10), book=wide, pf=pf).approved
    assert check(rm, req(Side.SELL, 0.30, 10), book=wide, pf=pf).approved


def test_insufficient_cash(rm):
    assert check(rm, req(), pf=Portfolio(cash=3)).reason == "insufficient_cash"


def test_position_limit_counts_working_buys():
    rm = RiskManager(RiskLimits(max_position_per_token=25))
    working = Order(req(size=20), OrderStatus.OPEN)
    d = check(rm, req(size=10), open_orders=[working])
    assert d.reason.startswith("max_position_per_token")


def test_total_exposure():
    rm = RiskManager(RiskLimits(max_total_exposure=20))
    pf = Portfolio(cash=1000)
    pf.apply_fill(Fill("x", "T2", Side.BUY, 0.5, 30))  # 15 USDC in another token
    d = check(rm, req(size=20), pf=pf, marks={"T1": 0.5, "T2": 0.5})
    assert d.reason.startswith("max_total_exposure")


def test_open_order_cap_and_rate_limit():
    rm = RiskManager(RiskLimits(max_open_orders=2, max_orders_per_minute=3))
    working = [Order(req(), OrderStatus.OPEN), Order(req(), OrderStatus.OPEN)]
    assert check(rm, req(), open_orders=working).reason == "max_open_orders"
    for i in range(3):
        assert check(rm, req(), now=NOW + i).approved
    assert check(rm, req(), now=NOW + 3).reason == "rate_limit"
    assert check(rm, req(), book=make_book(ts=NOW + 61), now=NOW + 61).approved  # window rolled


def test_daily_loss_trips_kill_switch():
    rm = RiskManager(RiskLimits(max_daily_loss=10))
    pf = Portfolio(cash=100)
    pf.apply_fill(Fill("x", "T1", Side.BUY, 0.5, 100))
    rm.update_pnl(pf, {"T1": 0.45})
    assert not rm.halted
    rm.update_pnl(pf, {"T1": 0.39})
    assert rm.halted and "daily_loss" in rm.kill_switch_reason
    rm.update_pnl(pf, {"T1": 0.9})
    assert rm.halted  # sticky until an operator resets it
