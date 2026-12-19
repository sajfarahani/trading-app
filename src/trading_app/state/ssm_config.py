"""SSM Parameter Store access for credentials and safety flags.

Paths (``{env}`` is ``paper`` or ``live``):

* ``/{env}/trading-app/alpaca/api_key``     SecureString
* ``/{env}/trading-app/alpaca/api_secret``  SecureString
* ``/{env}/trading-app/config/kill_switch`` String, ``OFF`` or ``HALT``
* ``/{env}/trading-app/config/armed``       String, ``YES`` to arm live trading

Fail-closed: a missing or unreadable kill switch reads as ``HALT`` and a
missing ``armed`` flag reads as ``NO``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError

from trading_app.config import KILL_SWITCH_HALT, KILL_SWITCH_OFF
from trading_app.errors import ConfigError

if TYPE_CHECKING:
    from mypy_boto3_ssm import SSMClient

logger = logging.getLogger(__name__)
VALID_KILL_SWITCH = frozenset({KILL_SWITCH_OFF, KILL_SWITCH_HALT})


@dataclass(frozen=True)
class AlpacaCredentials:
    api_key: str
    secret_key: str

    def __repr__(self) -> str:
        return "AlpacaCredentials(api_key=***, secret_key=***)"


class SsmConfig:
    def __init__(self, client: SSMClient, prefix: str) -> None:
        self._ssm = client
        self._prefix = prefix.rstrip("/")

    @property
    def kill_switch_name(self) -> str:
        return f"{self._prefix}/config/kill_switch"

    @property
    def armed_name(self) -> str:
        return f"{self._prefix}/config/armed"

    def _get(self, name: str, *, decrypt: bool = False) -> str | None:
        try:
            resp = self._ssm.get_parameter(Name=name, WithDecryption=decrypt)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ParameterNotFound":
                return None
            raise ConfigError(f"SSM read failed for {name}") from None
        except BotoCoreError:
            raise ConfigError(f"SSM read failed for {name}") from None
        return resp["Parameter"].get("Value")

    def get_kill_switch(self) -> str:
        try:
            value = self._get(self.kill_switch_name)
        except ConfigError:
            logger.error("kill switch unreadable; failing closed")
            return KILL_SWITCH_HALT
        if value is None:
            logger.error("kill switch parameter missing; failing closed")
            return KILL_SWITCH_HALT
        return value.strip().upper()

    def set_kill_switch(self, value: str) -> None:
        value = value.strip().upper()
        if value not in VALID_KILL_SWITCH:
            raise ConfigError(f"kill switch must be one of {sorted(VALID_KILL_SWITCH)}")
        self._ssm.put_parameter(Name=self.kill_switch_name, Value=value, Type="String", Overwrite=True)

    def get_armed(self) -> str:
        try:
            value = self._get(self.armed_name)
        except ConfigError:
            return "NO"
        return (value or "NO").strip().upper()

    def get_alpaca_credentials(self) -> AlpacaCredentials:
        key = self._get(f"{self._prefix}/alpaca/api_key", decrypt=True)
        secret = self._get(f"{self._prefix}/alpaca/api_secret", decrypt=True)
        if not key or not secret:
            raise ConfigError(f"Alpaca credentials missing under {self._prefix}/alpaca/")
        return AlpacaCredentials(api_key=key, secret_key=secret)
