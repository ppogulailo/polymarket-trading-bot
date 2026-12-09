import logging

import pytest

from pmbot.models import Level, OrderBook

logging.disable(logging.CRITICAL)

NOW = 1_700_000_000.0


def make_book(token="T1", bids=((0.49, 100), (0.48, 100)), asks=((0.51, 100), (0.52, 100)),
              ts=NOW, tick=0.01, min_size=5.0) -> OrderBook:
    book = OrderBook(token_id=token, bids=[Level(p, s) for p, s in bids],
                     asks=[Level(p, s) for p, s in asks], timestamp=ts, tick_size=tick,
                     min_order_size=min_size)
    book.sort()
    return book


@pytest.fixture
def book():
    return make_book()
