"""Configuration: YAML file + environment variable overrides.

Secrets (private keys, API creds) are only ever read from the environment,
never from the YAML file, so the config file is safe to commit.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml


@dataclass
class RiskLimits:
    max_order_size: float = 50.0             # shares per order
    max_order_notional: float = 25.0         # USDC per order
    max_position_per_token: float = 200.0    # shares held in one outcome token
    max_total_exposure: float = 250.0        # USDC across all open positions + open orders
    max_daily_loss: float = 50.0             # USDC (realized + unrealized) before kill switch trips
    max_open_orders: int = 10
    max_orders_per_minute: int = 20
    max_spread: float = 0.10                 # do not trade books wider than this
    min_top_depth: float = 20.0              # shares on the opposite side's top 5 levels
    max_book_age_seconds: float = 15.0       # stale data guard
    min_price: float = 0.02                  # avoid near-resolved extremes
    max_price: float = 0.98
    price_collar: float = 0.05               # fat-finger guard: limit price must be within this of mid


@dataclass
class ApiConfig:
    gamma_url: str = "https://gamma-api.polymarket.com"
    clob_url: str = "https://clob.polymarket.com"
    ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    request_timeout: float = 10.0
    max_retries: int = 5
    ws_ping_interval: float = 10.0


@dataclass
class TradingConfig:
    mode: str = "paper"                      # paper | live (live is disabled by default)
    starting_cash: float = 1000.0
    fee_rate: float = 0.0                    # fraction of notional, for paper fills
    token_ids: list[str] = field(default_factory=list)  # explicit tokens; empty = auto-discover
    auto_discover_markets: int = 3           # pick top-N liquid markets if token_ids empty
    order_ttl_seconds: float = 60.0          # cancel resting orders older than this
    loop_interval_seconds: float = 1.0
    kill_switch_file: str = "KILL"           # create this file to halt trading


@dataclass
class StrategyConfig:
    name: str = "mean_reversion"
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class Config:
    api: ApiConfig = field(default_factory=ApiConfig)
    risk: RiskLimits = field(default_factory=RiskLimits)
    trading: TradingConfig = field(default_factory=TradingConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    log_level: str = "INFO"
    log_file: str | None = "logs/pmbot.jsonl"

    @property
    def live_trading_enabled(self) -> bool:
        # Two independent switches must both be set to go live.
        return (
            self.trading.mode == "live"
            and os.environ.get("PMBOT_LIVE_TRADING_CONFIRMED") == "I_UNDERSTAND_THE_RISKS"
        )


def _merge(dc: Any, data: dict[str, Any]) -> Any:
    names = {f.name for f in fields(dc)}
    for key, value in (data or {}).items():
        if key not in names:
            raise ValueError(f"Unknown config key: {type(dc).__name__}.{key}")
        current = getattr(dc, key)
        if hasattr(current, "__dataclass_fields__") and isinstance(value, dict):
            _merge(current, value)
        else:
            setattr(dc, key, value)
    return dc


def load_config(path: str | Path | None = None) -> Config:
    cfg = Config()
    path = path or os.environ.get("PMBOT_CONFIG")
    if path and Path(path).exists():
        with open(path, encoding="utf-8") as fh:
            _merge(cfg, yaml.safe_load(fh) or {})

    # A few common overrides from the environment.
    if mode := os.environ.get("PMBOT_MODE"):
        cfg.trading.mode = mode
    if tokens := os.environ.get("PMBOT_TOKEN_IDS"):
        cfg.trading.token_ids = [t.strip() for t in tokens.split(",") if t.strip()]
    if level := os.environ.get("PMBOT_LOG_LEVEL"):
        cfg.log_level = level
    return cfg
