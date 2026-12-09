import asyncio
import random

import pytest

from pmbot.execution.base import ExchangeError
from pmbot.execution.paper import FailureModel, PaperExchange
from pmbot.models import OrderRequest, OrderStatus, Side

from conftest import NOW, make_book


def run(coro):
    return asyncio.run(coro)


def ex_with_book(book=None, **kw):
    ex = PaperExchange(**kw)
    run(ex.on_book(book or make_book(), NOW))
    return ex


def test_marketable_buy_walks_the_book():
    ex = ex_with_book(make_book(asks=((0.51, 10), (0.52, 10), (0.53, 10))))
    o = run(ex.place_order(OrderRequest("a", "T1", Side.BUY, 0.52, 25), NOW))
    fills = ex.drain_fills()
    assert [(f.price, f.size) for f in fills] == [(0.51, 10), (0.52, 10)]
    assert o.status == OrderStatus.PARTIALLY_FILLED and o.remaining == 5
    assert abs(o.avg_fill_price - 0.515) < 1e-9


def test_resting_buy_fills_only_when_asks_reach_it():
    ex = ex_with_book()
    o = run(ex.place_order(OrderRequest("a", "T1", Side.BUY, 0.50, 10), NOW))
    assert o.status == OrderStatus.OPEN and not ex.drain_fills()
    # another bid joins at our price: not a fill (queue position unknown)
    assert run(ex.on_book(make_book(bids=((0.50, 100),), asks=((0.51, 100),)), NOW + 1)) == []
    # market moves down, ask now at 0.49: we are filled at OUR price 0.50
    fills = run(ex.on_book(make_book(bids=((0.48, 100),), asks=((0.49, 100),)), NOW + 2))
    assert [(f.price, f.size) for f in fills] == [(0.50, 10)]
    assert o.status == OrderStatus.FILLED


def test_resting_sell_fills_at_limit_when_bid_trades_through():
    ex = ex_with_book()
    o = run(ex.place_order(OrderRequest("s", "T1", Side.SELL, 0.55, 10), NOW))
    assert o.status == OrderStatus.OPEN
    fills = run(ex.on_book(make_book(bids=((0.57, 100),), asks=((0.58, 100),)), NOW + 1))
    assert [(f.price, f.size) for f in fills] == [(0.55, 10)]  # filled at OUR limit


def test_same_liquidity_cannot_be_consumed_twice():
    book = make_book(asks=((0.51, 10),))
    ex = ex_with_book(book)
    run(ex.place_order(OrderRequest("a", "T1", Side.BUY, 0.51, 10), NOW))
    o2 = run(ex.place_order(OrderRequest("b", "T1", Side.BUY, 0.51, 10), NOW))
    assert o2.filled_size == 0
    run(ex.on_book(book, NOW + 1))   # identical book re-published: still consumed
    assert o2.filled_size == 0
    run(ex.on_book(make_book(asks=((0.51, 12),)), NOW + 2))  # level refreshed
    assert o2.filled_size == 10


def test_place_is_idempotent_on_client_order_id():
    ex = ex_with_book()
    r = OrderRequest("same", "T1", Side.BUY, 0.50, 10)
    o1 = run(ex.place_order(r, NOW))
    o2 = run(ex.place_order(r, NOW))
    assert o1 is o2 and len(ex.orders) == 1 and ex.duplicates_absorbed == 1


def test_lost_ack_still_creates_exactly_one_order():
    ex = ex_with_book(failures=FailureModel(lost_ack_rate=1.0), rng=random.Random(1))
    r = OrderRequest("x", "T1", Side.BUY, 0.50, 10)
    with pytest.raises(ExchangeError):
        run(ex.place_order(r, NOW))
    assert ex.get_order("x") is not None and len(ex.orders) == 1


def test_cancel_and_partial_fill_cap():
    ex = ex_with_book(failures=FailureModel(max_fill_per_match=3))
    o = run(ex.place_order(OrderRequest("p", "T1", Side.BUY, 0.51, 10), NOW))
    assert o.filled_size == 3 and o.status == OrderStatus.PARTIALLY_FILLED
    run(ex.cancel_order("p", NOW))
    assert o.status == OrderStatus.CANCELLED
    run(ex.on_book(make_book(asks=((0.50, 100),)), NOW + 1))
    assert o.filled_size == 3  # cancelled orders never fill
