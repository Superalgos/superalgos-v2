"""Shared fixtures: an isolated key directory, throwaway passphrase, an in-process relay on its own thread."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest

from cli_support import Cli, ThreadedRelay
from sa_cli import cmd_follow
from sa_core.trackrecord import Candle


class CalmMarket:
    """Binance's public data, offline: a flat 1m series up to now (the entry guard lets every entry through)."""

    def market_ms(self, wall_ms: int) -> int:
        return wall_ms

    async def candles(self, instrument: str, start_ms: int, now_ms: int) -> list[Candle]:
        # Counted back from now, so a bar that closed at any instant before now is closed in the data.
        px = Decimal(50_000)
        times = range(now_ms, start_ms - 60_000, -60_000)
        return [Candle(open_time_ms=t, open=px, high=px, low=px, close=px) for t in reversed(times)]

    async def last_price(self, instrument: str, now_ms: int) -> float | None:
        return 50_000.0


@pytest.fixture(autouse=True)
def offline_market(monkeypatch: pytest.MonkeyPatch) -> None:
    """No CLI test reaches Binance for the entry guard's data (SEP-14.6)."""
    monkeypatch.setattr(cmd_follow, "BinanceMarketData", CalmMarket)


@pytest.fixture
def relay() -> Iterator[ThreadedRelay]:
    with ThreadedRelay() as r:
        yield r


@pytest.fixture
def cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Cli:
    return Cli(tmp_path, capsys)


@pytest.fixture
def demo(cli: Cli) -> Cli:
    """A home with a device key and a demo identity holding 1,000 fixture SA."""
    cli.ok("keys", "init")
    cli.ok("identity", "--demo", "--tokens", "1000", "--balances", cli.root / "balances.json")
    return cli
