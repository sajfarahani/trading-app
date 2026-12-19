"""Application settings, safety constants and the immutable symbol whitelist.

Every default here is the *safe* default: paper trading, dry-run, kill switch
assumed engaged when it cannot be read. Live trading needs the triple lock
described in SPEC.md section 4.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Final, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# --- Universe -----------------------------------------------------------------

HAA_CANARY: Final = "TIP"
HAA_OFFENSIVE: Final[tuple[str, ...]] = ("SPY", "IWM", "VEA", "VWO", "VNQ", "DBC", "IEF", "TLT")
HAA_DEFENSIVE: Final[tuple[str, ...]] = ("BIL", "IEF")
HAA_UNIVERSE: Final[frozenset[str]] = frozenset({HAA_CANARY, *HAA_OFFENSIVE, *HAA_DEFENSIVE})
OPTIONAL_SYMBOLS: Final[frozenset[str]] = frozenset({"SGOV", "ACWX", "AGG"})

#: Hard whitelist. Any order or target outside this set is rejected.
ALLOWED_SYMBOLS: Final[frozenset[str]] = HAA_UNIVERSE | OPTIONAL_SYMBOLS

# --- Safety constants (SPEC.md sections 3.2 and 4) ----------------------------

CASH_BUFFER: Final = Decimal("0.995")
MAX_DRAWDOWN_PCT: Final = Decimal("0.15")
BAD_TICK_THRESHOLD: Final = Decimal("0.25")
MAX_ORDERS_PER_RUN: Final = 16
MAX_TURNOVER_MULTIPLE: Final = Decimal("1.05")
DRIFT_BAND: Final = Decimal("0.02")
MIN_DRIFT_NOTIONAL: Final = Decimal("100.00")
MIN_ORDER_NOTIONAL: Final = Decimal("10.00")
SELL_COLLAR: Final = Decimal("0.997")
BUY_COLLAR: Final = Decimal("1.003")
SIGNAL_DELAY_MINUTES: Final = 20
ORDER_POLL_INTERVAL_SECONDS: Final = 5.0
ORDER_POLL_TIMEOUT_SECONDS: Final = 120.0
QTY_DECIMALS: Final = Decimal("0.0001")
CENT: Final = Decimal("0.01")

LIVE_TRADING_BASE_URL: Final = "https://api.alpaca.markets"
PAPER_TRADING_BASE_URL: Final = "https://paper-api.alpaca.markets"

KILL_SWITCH_OFF: Final = "OFF"
KILL_SWITCH_HALT: Final = "HALT"
ARMED_YES: Final = "YES"


class Environment(StrEnum):
    PAPER = "paper"
    LIVE = "live"


class Settings(BaseSettings):
    """Runtime settings read from environment variables (never from code)."""

    model_config = SettingsConfigDict(env_prefix="", extra="ignore", frozen=True)

    trading_env: Environment = Field(default=Environment.PAPER, alias="TRADING_ENV")
    trading_mode: Literal["paper", "live"] = Field(default="paper", alias="TRADING_MODE")
    dry_run: bool = Field(default=True, alias="DRY_RUN")
    aws_region: str = Field(default="us-east-1", alias="AWS_REGION")
    table_name: str = Field(default="trading-app-paper-state", alias="TABLE_NAME")
    bucket_name: str = Field(default="trading-app-paper-audit", alias="BUCKET_NAME")
    sns_topic_arn: str = Field(default="", alias="SNS_TOPIC_ARN")
    strategy_id: Literal["haa", "gem"] = Field(default="haa", alias="STRATEGY_ID")
    tbill_symbol: Literal["BIL", "SGOV"] = Field(default="BIL", alias="TBILL_SYMBOL")
    #: Real-time quote feed for order collars. The free Alpaca plan only
    #: permits real-time IEX quotes; SIP real-time needs a paid subscription.
    quote_feed: Literal["iex", "sip"] = Field(default="iex", alias="QUOTE_FEED")
    #: Credentials for local CLI use only. Lambda reads them from SSM.
    alpaca_api_key: SecretStr | None = Field(default=None, alias="APCA_API_KEY_ID")
    alpaca_api_secret: SecretStr | None = Field(default=None, alias="APCA_API_SECRET_KEY")

    @field_validator("trading_mode", mode="before")
    @classmethod
    def _normalise_mode(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @property
    def ssm_prefix(self) -> str:
        return f"/{self.trading_env.value}/trading-app"

    @property
    def wants_live(self) -> bool:
        return self.trading_env is Environment.LIVE
