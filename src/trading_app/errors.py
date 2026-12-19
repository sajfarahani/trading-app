"""Exception hierarchy. Every safety failure carries a stable reason code."""

from __future__ import annotations


class TradingAppError(Exception):
    reason_code = "TRADING_APP_ERROR"

    def __init__(self, message: str, *, reason_code: str | None = None) -> None:
        super().__init__(message)
        if reason_code is not None:
            self.reason_code = reason_code


class DataIntegrityError(TradingAppError):
    reason_code = "DATA_INTEGRITY"


class AllocationError(TradingAppError):
    reason_code = "ALLOCATION_INVALID"


class RiskGateError(TradingAppError):
    reason_code = "RISK_GATE"


class KillSwitchEngagedError(RiskGateError):
    reason_code = "KILL_SWITCH_ENGAGED"


class LiveGuardError(RiskGateError):
    reason_code = "LIVE_GUARD_BLOCKED"


class MarketWindowError(RiskGateError):
    reason_code = "OUTSIDE_MARKET_WINDOW"


class BadTickError(RiskGateError):
    reason_code = "BAD_TICK"


class SymbolNotAllowedError(RiskGateError):
    reason_code = "SYMBOL_NOT_ALLOWED"


class ShortSellError(RiskGateError):
    reason_code = "SHORT_SELL_BLOCKED"


class CashLimitError(RiskGateError):
    reason_code = "CASH_LIMIT_EXCEEDED"


class DrawdownBreachError(RiskGateError):
    reason_code = "DRAWDOWN_CIRCUIT_BREAKER"


class OrderCapError(RiskGateError):
    reason_code = "ORDER_CAP_EXCEEDED"


class BrokerError(TradingAppError):
    """Any broker failure that is NOT a confirmed 'not found'."""

    reason_code = "BROKER_ERROR"


class ConfigError(TradingAppError):
    reason_code = "CONFIG_ERROR"
