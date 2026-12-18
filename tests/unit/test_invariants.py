"""Repository-wide invariants from CLAUDE.md."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
PRODUCTION = [ROOT / "src", ROOT / "infra"]
BANNED = re.compile(
    r"^\s*(?:import|from)\s+(yfinance|bs4|selenium|requests_html|scrapy|pandas_datareader)\b", re.M
)


def _py_files() -> list[Path]:
    return [p for base in PRODUCTION if base.exists() for p in base.rglob("*.py") if "cdk.out" not in p.parts]


def test_no_scrapers_in_production_code() -> None:
    offenders = [str(p) for p in _py_files() if BANNED.search(p.read_text())]
    assert offenders == []


def test_no_vpc_or_legacy_event_rules_in_infra() -> None:
    for path in _py_files():
        if "infra" in path.parts:
            text = path.read_text()
            assert "ec2.Vpc(" not in text
            assert "NatGateway" not in text
            assert "events.Rule(" not in text
