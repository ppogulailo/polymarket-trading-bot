"""Live Polymarket exchange adapter: INTENTIONALLY DISABLED in this repository.

Going live requires two independent switches (config `trading.mode: live` AND
env `PMBOT_LIVE_TRADING_CONFIRMED=I_UNDERSTAND_THE_RISKS`) plus a wallet key
supplied only via environment variables. Even then, this adapter refuses to
start until it is implemented and reviewed with the client.

Integration plan (official `py-clob-client`):
- auth:      ClobClient(host, key=PRIVATE_KEY, chain_id=137, signature_type, funder)
             -> create_or_derive_api_creds() -> set_api_creds()
- place:     create_order(OrderArgs(token_id, price, size, side)) -> post_order(signed, OrderType.GTC)
             Idempotency: keep the signed order (its salt) per client_order_id and re-post the
             SAME signed order on retry; it hashes identically, so it cannot create a duplicate.
- cancel:    cancel(order_id) / cancel_all() for the kill switch
- fills:     authenticated `user` WebSocket channel (trade + order events), with a REST
             reconciliation pass (get_orders / get_trades) after every reconnect.
- tick size & neg-risk flags come from the book/market metadata and must be passed through.
"""
from __future__ import annotations

from pmbot.config import Config
from pmbot.execution.base import Exchange


class LiveTradingDisabled(RuntimeError):
    pass


class LiveExchange(Exchange):
    def __init__(self, cfg: Config):
        if not cfg.live_trading_enabled:
            raise LiveTradingDisabled(
                "Live trading is disabled. It requires trading.mode=live AND "
                "PMBOT_LIVE_TRADING_CONFIRMED=I_UNDERSTAND_THE_RISKS, and explicit client approval.")
        raise LiveTradingDisabled(
            "Live adapter is not enabled in this build. Validate in simulation and paper "
            "trading first; live execution is implemented only after written approval.")

    async def place_order(self, req, now):  # pragma: no cover
        raise NotImplementedError

    async def cancel_order(self, client_order_id, now):  # pragma: no cover
        raise NotImplementedError

    async def on_book(self, book, now):  # pragma: no cover
        raise NotImplementedError

    def drain_fills(self):  # pragma: no cover
        raise NotImplementedError

    def get_order(self, client_order_id):  # pragma: no cover
        raise NotImplementedError
