"""The follower's entry guard (SEP-14.6, SEP-14.7): refuse an entry when the market has run away or just spiked.

Bars are the public 1m candles grouped on the signal's own grid (``bar_open_ms + k x timeframe``). A bar counts as
closed once the candles have moved past it; its close is the close of its last candle. With ``n = vol_window``:

* chase (SEP-14.6 a): ``direction x ln(last price / signal bar close) / sigma > max_chase_sigma`` refuses, where
  ``sigma`` is the sample standard deviation of the log returns of the ``n`` closed bars before the signal bar and
  ``direction`` is +1 for a buy, -1 for a sell. ``max_chase_sigma = 0`` turns this rule off.
* spike (SEP-14.6 b): ``|r - mean| / sigma >= 4`` refuses, where ``r`` is the log return of the newest closed bar and
  ``mean`` and ``sigma`` are over the ``n`` bars before it. Always on.

Missing or stale data refuses the entry (SEP-14.7). The guard only ever sees entries: closes, stops and the disaster
stop never reach it (SEP-14.8).
"""

from __future__ import annotations

import asyncio
import itertools
import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import httpx
from sa_core.models import Signal
from sa_core.trackrecord import Candle

from sa_engine.network.replay import MINUTE_MS, PriceFeed, ReplayClock, ReplayError, fetch_rest_candles

VOL_WINDOW = 20
SPIKE_SIGMA = 4.0
DEFAULT_MAX_CHASE_SIGMA = 3.0
MAX_CHASE_SIGMA_LIMIT = 10.0
DATA_MISSING = "guard data missing"


def check_max_chase_sigma(value: float) -> float:
    """``value`` is 0 (chase rule off) or in (0, 10]; anything else is refused."""
    if math.isfinite(value) and 0 <= value <= MAX_CHASE_SIGMA_LIMIT:
        return value
    raise ValueError(
        f"max chase sigma {value!r} is outside [0, {MAX_CHASE_SIGMA_LIMIT:g}]; "
        "use a value such as 3, or 0 to turn the chase check off"
    )


def bar_closes(candles: Sequence[Candle], bar_open_ms: int, timeframe_ms: int) -> dict[int, float]:
    """Open time -> close of every bar on the signal's grid that the candles have moved past."""
    if not candles:
        return {}
    newest = max(c.open_time_ms for c in candles)
    last: dict[int, Candle] = {}
    for c in candles:
        bar = bar_open_ms + (c.open_time_ms - bar_open_ms) // timeframe_ms * timeframe_ms
        if bar + timeframe_ms > newest:
            continue  # no candle after this bar yet: it may still be forming
        if bar not in last or c.open_time_ms > last[bar].open_time_ms:
            last[bar] = c
    return {bar: float(c.close) for bar, c in last.items()}


def _returns(closes: dict[int, float], end: int, n: int, timeframe_ms: int) -> list[float] | None:
    """Log returns of the ``n`` bars ending at ``end`` (needs ``n + 1`` closes), or None if one is missing."""
    opens = [end - k * timeframe_ms for k in range(n, -1, -1)]
    if any(o not in closes for o in opens):
        return None
    return [math.log(closes[b] / closes[a]) for a, b in itertools.pairwise(opens)]


def _sigmas(deviation: float, sigma: float) -> float:
    """``deviation`` in units of ``sigma``; a flat market (sigma 0) makes any move infinitely large."""
    if sigma > 0:
        return deviation / sigma
    return 0.0 if deviation == 0 else math.copysign(math.inf, deviation)


def entry_refusal(
    *,
    side: Literal["buy", "sell"],
    bar_open_ms: int,
    timeframe_s: int,
    candles: Sequence[Candle],
    last_price: float | None,
    now_ms: int,
    max_chase_sigma: float,
    vol_window: int = VOL_WINDOW,
) -> str | None:
    """Why this entry must not be placed, or None. Pure: the same inputs always give the same answer."""
    tf = timeframe_s * 1000
    chase_on = max_chase_sigma > 0
    if chase_on and (last_price is None or not math.isfinite(last_price) or last_price <= 0):
        return f"{DATA_MISSING}: no last trade price"
    candles = [c for c in candles if c.open_time_ms <= now_ms]  # the exchange's clock may run ahead of ours
    seen: set[int] = set()
    for c in candles:
        if c.close <= 0:
            return f"{DATA_MISSING}: a candle with a non-positive close at {c.open_time_ms}"
        if c.open_time_ms in seen:  # two versions of one minute: neither can be trusted over the other
            return f"{DATA_MISSING}: two candles open at {c.open_time_ms}"
        seen.add(c.open_time_ms)
    if not candles:
        return f"{DATA_MISSING}: no candles"
    age_ms = now_ms - max(c.open_time_ms for c in candles)
    if age_ms > tf:
        return f"{DATA_MISSING}: newest candle is {age_ms / 1000:.0f}s old, more than one timeframe ({timeframe_s}s)"
    closes = bar_closes(candles, bar_open_ms, tf)
    if bar_open_ms not in closes:
        return f"{DATA_MISSING}: the signal bar {bar_open_ms} is not closed in the candles"

    def missing(name: str, end: int) -> str:
        have = sum(end - k * tf in closes for k in range(1, vol_window + 2))
        return f"{DATA_MISSING}: {have} of the {vol_window + 1} closed bars before {name}"

    before = _returns(closes, bar_open_ms - tf, vol_window, tf)
    if before is None:
        return missing("the signal bar", bar_open_ms)
    newest = max(closes)
    prev = _returns(closes, newest - tf, vol_window, tf)
    if prev is None:
        return missing("the newest closed bar", newest)

    if chase_on:
        assert last_price is not None
        direction = 1.0 if side == "buy" else -1.0
        chase = _sigmas(direction * math.log(last_price / closes[bar_open_ms]), statistics.stdev(before))
        if chase > max_chase_sigma:
            return (
                f"chase: price moved {chase:.2f} sigma {'up' if side == 'buy' else 'down'} from the signal bar's close "
                f"{closes[bar_open_ms]:g} to {last_price:g}, limit {max_chase_sigma:g} sigma"
            )
    last_return = math.log(closes[newest] / closes[newest - tf])
    spike = abs(_sigmas(last_return - statistics.fmean(prev), statistics.stdev(prev)))
    if spike >= SPIKE_SIGMA:
        return (
            f"spike: the last closed bar's log return is {spike:.2f} sigma from the mean of the previous "
            f"{vol_window} bars, limit {SPIKE_SIGMA:g} sigma"
        )
    return None


# --------------------------------------------------------------------------------------------- market data
class MarketData(Protocol):
    """Public candles and the last trade price for one instrument; empty or None when they cannot be had.
    Its times are on the market's clock; `market_ms` maps the follower's clock onto it."""

    def market_ms(self, wall_ms: int) -> int: ...
    async def candles(self, instrument: str, start_ms: int, now_ms: int) -> list[Candle]: ...
    async def last_price(self, instrument: str, now_ms: int) -> float | None: ...


@dataclass(frozen=True)
class FeedMarketData:
    """A replay's own 1m candles, on the market clock (simulated follower): candles up to now, the current
    candle's open as the last price. A replay runs `speed` times faster than its market, so a signal's bar is found
    by mapping its close back through the replay clock, to the nearest minute (the clock rounds to the millisecond)."""

    instrument: str
    feed: PriceFeed  # market-clock candles
    clock: ReplayClock

    def market_ms(self, wall_ms: int) -> int:
        return round(self.clock.to_hist(wall_ms) / MINUTE_MS) * MINUTE_MS

    async def candles(self, instrument: str, start_ms: int, now_ms: int) -> list[Candle]:
        return self.feed.candles_between(start_ms, now_ms) if instrument == self.instrument else []

    async def last_price(self, instrument: str, now_ms: int) -> float | None:
        return self.feed.price_at(now_ms) if instrument == self.instrument else None


class BinanceMarketData:
    """Binance's public REST endpoints (no key): the 1m klines the track record uses, and the ticker price."""

    def __init__(self, client: httpx.Client | None = None, base_url: str = "https://api.binance.com") -> None:
        # A short timeout: the bot waits for this before the next signal, a close included (SEP-14.8).
        self.client = client or httpx.Client(timeout=5.0)
        self.base_url = base_url

    def market_ms(self, wall_ms: int) -> int:
        return wall_ms  # live: the market runs on the same clock as the follower

    async def candles(self, instrument: str, start_ms: int, now_ms: int) -> list[Candle]:
        symbol = instrument.partition(":")[2]
        try:
            return await asyncio.to_thread(
                fetch_rest_candles, symbol, start_ms, now_ms + 1, client=self.client, base_url=self.base_url
            )
        except ReplayError:
            return []  # the guard reports the missing candles

    async def last_price(self, instrument: str, now_ms: int) -> float | None:
        def get() -> float | None:
            try:
                resp = self.client.get(
                    f"{self.base_url}/api/v3/ticker/price", params={"symbol": instrument.partition(":")[2]}
                )
                resp.raise_for_status()
                return float(resp.json()["price"])
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                return None

        return await asyncio.to_thread(get)


@dataclass(frozen=True)
class EntryGuard:
    """Fetches what :func:`entry_refusal` needs for one signal and asks it."""

    market: MarketData
    max_chase_sigma: float = DEFAULT_MAX_CHASE_SIGMA
    vol_window: int = VOL_WINDOW

    def __post_init__(self) -> None:
        check_max_chase_sigma(self.max_chase_sigma)
        if self.vol_window < 2:
            raise ValueError(f"vol_window {self.vol_window} is too small; a standard deviation needs at least 2 bars")

    async def refusal(self, signal: Signal, now_ms: int) -> str | None:
        tf = signal.timeframe * 1000
        bar_open = self.market.market_ms(signal.bar_open_ms + tf) - tf  # the signal bar, by its close
        now = self.market.market_ms(now_ms)
        candles = await self.market.candles(signal.instrument, bar_open - (self.vol_window + 1) * tf, now)
        last = await self.market.last_price(signal.instrument, now) if self.max_chase_sigma > 0 else None
        return entry_refusal(
            side=signal.side,
            bar_open_ms=bar_open,
            timeframe_s=signal.timeframe,
            candles=candles,
            last_price=last,
            now_ms=now,
            max_chase_sigma=self.max_chase_sigma,
            vol_window=self.vol_window,
        )
