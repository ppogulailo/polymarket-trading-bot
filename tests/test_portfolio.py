import pytest

from pmbot.models import Fill, Side
from pmbot.portfolio import Portfolio, PortfolioError


def fill(side, price, size, fee=0.0, token="T1"):
    return Fill("c", token, side, price, size, fee)


def test_buy_then_sell_realizes_pnl():
    p = Portfolio(cash=100)
    p.apply_fill(fill(Side.BUY, 0.40, 50))
    p.apply_fill(fill(Side.BUY, 0.50, 50))
    assert p.qty("T1") == 100 and abs(p.positions["T1"].avg_price - 0.45) < 1e-9
    assert abs(p.cash - 55) < 1e-9
    p.apply_fill(fill(Side.SELL, 0.60, 40))
    assert abs(p.realized_pnl - 6.0) < 1e-9
    assert abs(p.cash - 79) < 1e-9
    assert abs(p.equity({"T1": 0.60}) - (79 + 60 * 0.60)) < 1e-9


def test_fees_reduce_cash_and_pnl():
    p = Portfolio(cash=100)
    p.apply_fill(fill(Side.BUY, 0.5, 10, fee=0.1))
    assert abs(p.cash - 94.9) < 1e-9 and abs(p.realized_pnl + 0.1) < 1e-9


def test_cannot_sell_more_than_held():
    p = Portfolio(cash=100)
    p.apply_fill(fill(Side.BUY, 0.5, 10))
    with pytest.raises(PortfolioError):
        p.apply_fill(fill(Side.SELL, 0.5, 11))


def test_loss_today_uses_marks():
    p = Portfolio(cash=100)
    p.apply_fill(fill(Side.BUY, 0.5, 100))
    assert abs(p.loss_today({"T1": 0.3}) - 20) < 1e-9
    assert p.loss_today({"T1": 0.7}) == 0
