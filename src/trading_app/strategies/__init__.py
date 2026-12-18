"""Strategy registry."""

from __future__ import annotations

from trading_app.config import Settings
from trading_app.strategies.base import Strategy
from trading_app.strategies.dual_momentum_gem import DualMomentumGem
from trading_app.strategies.haa_balanced import HaaBalanced

__all__ = ["DualMomentumGem", "HaaBalanced", "Strategy", "build_strategy", "strategy_from_settings"]


def build_strategy(strategy_id: str, tbill_symbol: str = "BIL") -> Strategy:
    if strategy_id == "haa":
        return HaaBalanced(tbill_symbol=tbill_symbol)
    if strategy_id == "gem":
        return DualMomentumGem(tbill_symbol=tbill_symbol)
    raise ValueError(f"unknown strategy {strategy_id!r}")


def strategy_from_settings(settings: Settings) -> Strategy:
    return build_strategy(settings.strategy_id, settings.tbill_symbol)
