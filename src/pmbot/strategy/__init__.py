from pmbot.strategy.base import Strategy, StrategyContext
from pmbot.strategy.mean_reversion import MeanReversionStrategy

REGISTRY: dict[str, type[Strategy]] = {
    MeanReversionStrategy.name: MeanReversionStrategy,
}


def build_strategy(name: str, params: dict | None = None) -> Strategy:
    if name not in REGISTRY:
        raise ValueError(f"Unknown strategy '{name}'. Available: {sorted(REGISTRY)}")
    return REGISTRY[name](**(params or {}))


__all__ = ["Strategy", "StrategyContext", "MeanReversionStrategy", "build_strategy", "REGISTRY"]
