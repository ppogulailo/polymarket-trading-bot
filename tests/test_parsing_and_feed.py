import json

from pmbot.data.book_store import BookStore
from pmbot.data.parsing import parse_book, parse_market
from pmbot.data.ws_feed import MarketFeedHandler

GAMMA_MARKET = {
    "conditionId": "0xabc",
    "question": "Will it rain tomorrow?",
    "slug": "rain-tomorrow",
    "outcomes": "[\"Yes\", \"No\"]",
    "clobTokenIds": "[\"111\", \"222\"]",
    "liquidityNum": 12345.6,
    "volumeNum": 999.0,
    "endDate": "2027-01-01T00:00:00Z",
    "active": True,
    "closed": False,
    "acceptingOrders": True,
}

REST_BOOK = {
    "market": "0xabc", "asset_id": "111", "timestamp": "1700000000000", "hash": "h",
    "min_order_size": "5", "tick_size": "0.01", "neg_risk": False,
    # deliberately unsorted: the API does not document level ordering
    "bids": [{"price": "0.40", "size": "10"}, {"price": "0.45", "size": "20"}, {"price": "0.42", "size": "5"}],
    "asks": [{"price": "0.60", "size": "10"}, {"price": "0.55", "size": "30"}],
}


def test_parse_market_handles_stringified_arrays():
    m = parse_market(GAMMA_MARKET)
    assert m.outcomes == ["Yes", "No"]
    assert m.token_ids == ["111", "222"]
    assert m.liquidity == 12345.6 and m.active and m.accepting_orders


def test_parse_book_sorts_best_first():
    b = parse_book(REST_BOOK, received_at=1.0)
    assert [l.price for l in b.bids] == [0.45, 0.42, 0.40]
    assert [l.price for l in b.asks] == [0.55, 0.60]
    assert b.best_bid == 0.45 and b.best_ask == 0.55
    assert abs(b.mid - 0.50) < 1e-9 and abs(b.spread - 0.10) < 1e-9
    assert b.tick_size == 0.01 and b.min_order_size == 5


def test_parse_book_drops_invalid_levels():
    raw = dict(REST_BOOK, bids=[{"price": "1.5", "size": "1"}, {"price": "x", "size": "1"},
                                {"price": "0.3", "size": "2"}])
    assert [l.price for l in parse_book(raw).bids] == [0.3]


def test_ws_book_then_price_change_updates_levels():
    store = BookStore()
    updated = []
    h = MarketFeedHandler(store, on_update=updated.append)
    h.handle_raw(json.dumps([dict(REST_BOOK, event_type="book")]))  # server may batch events in a list
    h.handle_raw(json.dumps({
        "event_type": "price_change", "market": "0xabc", "timestamp": "1",
        "price_changes": [
            {"asset_id": "111", "price": "0.46", "size": "50", "side": "BUY"},   # new best bid
            {"asset_id": "111", "price": "0.55", "size": "0", "side": "SELL"},   # level removed
        ],
    }))
    b = store.get("111")
    assert b.best_bid == 0.46 and b.best_ask == 0.60
    assert h.stats["book"] == 1 and h.stats["price_change"] == 1
    assert updated == ["111", "111"]


def test_price_change_without_snapshot_is_counted_not_applied():
    store = BookStore()
    h = MarketFeedHandler(store)
    h.handle_raw(json.dumps({"event_type": "price_change", "price_changes": [
        {"asset_id": "999", "price": "0.5", "size": "1", "side": "BUY"}]}))
    assert store.get("999") is None and h.stats["missing_snapshot"] == 1


def test_pong_marks_all_books_fresh_and_garbage_is_ignored():
    store = BookStore()
    h = MarketFeedHandler(store)
    h.handle_raw(json.dumps(dict(REST_BOOK, event_type="book")))
    store.get("111").timestamp = 0.0
    h.handle_raw("PONG")
    assert store.get("111").timestamp > 0
    h.handle_raw("not json {")          # must not raise
    h.handle_raw(json.dumps({"event_type": "something_new"}))
    assert h.stats["unknown"] == 1


def test_tick_size_change():
    store = BookStore()
    h = MarketFeedHandler(store)
    h.handle_raw(json.dumps(dict(REST_BOOK, event_type="book")))
    h.handle_raw(json.dumps({"event_type": "tick_size_change", "asset_id": "111",
                             "old_tick_size": "0.01", "new_tick_size": "0.001"}))
    assert store.get("111").tick_size == 0.001


def test_other_outcome_ignored_and_desync_detected():
    store = BookStore()
    h = MarketFeedHandler(store, tracked={"111"})
    h.handle_raw(json.dumps(dict(REST_BOOK, event_type="book")))
    h.handle_raw(json.dumps({"event_type": "price_change", "price_changes": [
        {"asset_id": "222", "price": "0.5", "size": "1", "side": "BUY"},          # complementary token
        {"asset_id": "111", "price": "0.41", "size": "3", "side": "BUY",
         "best_bid": "0.45", "best_ask": "0.55"},                                  # consistent
    ]}))
    assert h.stats["other_outcome"] == 1 and h.stats["desync"] == 0 and not h.needs_resync
    h.handle_raw(json.dumps({"event_type": "price_change", "price_changes": [
        {"asset_id": "111", "price": "0.30", "size": "3", "side": "BUY",
         "best_bid": "0.47", "best_ask": "0.55"}]}))                               # 0.47 unknown locally
    assert h.stats["desync"] == 1 and h.needs_resync == {"111"}


def test_stale_level_better_than_server_top_is_trimmed():
    store = BookStore()
    h = MarketFeedHandler(store, tracked={"111"})
    h.handle_raw(json.dumps(dict(REST_BOOK, event_type="book")))   # bids 0.45/0.42/0.40, asks 0.55/0.60
    # server says best bid is now 0.42: our 0.45 level is stale (removed via the other outcome)
    h.handle_raw(json.dumps({"event_type": "price_change", "price_changes": [
        {"asset_id": "111", "price": "0.40", "size": "11", "side": "BUY", "best_bid": "0.42", "best_ask": "0.55"}]}))
    b = store.get("111")
    assert b.best_bid == 0.42 and h.stats["trimmed"] == 1 and h.stats["desync"] == 0 and not h.needs_resync
