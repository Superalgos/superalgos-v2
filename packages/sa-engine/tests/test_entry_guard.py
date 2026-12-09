"""SEP-14.6-14.8: the entry guard refuses entries into a market that ran away or spiked, fails closed on missing
data, and never touches an exit."""

from __future__ import annotations

import asyncio
import math
import statistics
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import httpx
import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sa_core.models import Signal
from sa_core.signals import build_signal_event
from sa_core.trackrecord import Candle

from sa_engine.intent import OrderIntent
from sa_engine.network.executor import Execution, KillReport
from sa_engine.network.follower import FollowerBot
from sa_engine.network.guard import (
    DATA_MISSING,
    BinanceMarketData,
    EntryGuard,
    FeedMarketData,
    bar_closes,
    check_max_chase_sigma,
    entry_refusal,
)
from sa_engine.network.ledger import Ledger
from sa_engine.network.replay import PriceFeed, ReplayClock
from tests.net_helpers import Identity

NOW = 1_800_000_000.0
NOW_MS = int(NOW * 1000)
TF_S = 3600
TF = TF_S * 1000
BAR = NOW_MS - TF  # the signal bar: the newest closed bar at NOW
CALM = [0.01 if i % 2 else -0.01 for i in range(20)]  # 20 returns before the signal bar: mean 0, sigma ~0.01026


def candles(returns: list[float], *, start: float = 50_000.0, end_ms: int = BAR) -> list[Candle]:
    """One candle per bar, the last one at ``end_ms``, plus the forming bar after it (so ``end_ms`` is closed)."""
    closes = [start]
    for r in returns:
        closes.append(closes[-1] * math.exp(r))
    first = end_ms - (len(closes) - 1) * TF
    out = [_candle(first + i * TF, c) for i, c in enumerate(closes)]
    return [*out, _candle(end_ms + TF, closes[-1])]


def _candle(open_ms: int, close: float) -> Candle:
    px = Decimal(repr(close))
    return Candle(open_time_ms=open_ms, open=px, high=px, low=px, close=px, volume=Decimal(1))


def refusal(
    cs: list[Candle], last: float | None, *, side: Literal["buy", "sell"] = "buy", limit: float = 3.0
) -> str | None:
    return entry_refusal(
        side=side, bar_open_ms=BAR, timeframe_s=TF_S, candles=cs, last_price=last, now_ms=NOW_MS, max_chase_sigma=limit
    )


def sigma(returns: list[float]) -> float:
    return float(np.std(returns, ddof=1))


# ------------------------------------------------------------------------------------------ SEP-14.6 rules
def test_a_buy_is_refused_once_the_price_ran_past_the_limit_and_the_reason_names_rule_value_and_limit() -> None:
    cs, close = candles([*CALM, 0.0]), 50_000.0
    s = sigma(CALM)
    assert refusal(cs, close * math.exp(2.9 * s)) is None
    assert refusal(cs, close * math.exp(3 * s * (1 - 1e-9))) is None  # at the limit: not more than it
    why = refusal(cs, close * math.exp(3.4 * s))
    assert why is not None and why.startswith("chase: price moved 3.40 sigma up") and "limit 3 sigma" in why


def test_a_move_against_the_signal_is_not_a_chase_and_a_sell_is_mirrored() -> None:
    cs, close, s = candles([*CALM, 0.0]), 50_000.0, sigma(CALM)
    assert refusal(cs, close * math.exp(-8 * s)) is None  # a buy after a fall
    assert refusal(cs, close * math.exp(8 * s), side="sell") is None
    why = refusal(cs, close * math.exp(-3.5 * s), side="sell")
    assert why is not None and "sigma down" in why


def test_zero_turns_the_chase_rule_off_but_not_the_spike_rule() -> None:
    assert refusal(candles([*CALM, 0.0]), 1_000_000.0, limit=0) is None
    assert refusal(candles([*CALM, 0.0]), None, limit=0) is None  # no last price needed when nothing uses it
    why = refusal(candles([0.0, *CALM[:-1], 0.2]), None, limit=0)
    assert why is not None and why.startswith("spike:")


def test_a_spike_bar_of_four_sigma_or_more_is_refused() -> None:
    # The signal bar is the newest closed bar: 0.06 is ~5.8 sigma from the mean (0) of the 20 bars before it.
    big = candles([*CALM, 0.06])
    why = refusal(big, float(big[-1].close))
    assert why is not None and why.startswith("spike: the last closed bar's log return is 5.8")
    assert "previous 20 bars, limit 4 sigma" in why
    calm = candles([*CALM, 0.02])  # ~1.9 sigma
    assert refusal(calm, float(calm[-1].close)) is None


def test_a_flat_market_refuses_any_move_and_allows_none() -> None:
    flat = candles([0.0] * 21)
    assert refusal(flat, 50_000.0) is None
    assert (refusal(flat, 50_001.0) or "").startswith("chase:")


def test_bars_group_minute_candles_on_the_signals_grid_and_the_forming_bar_is_left_out() -> None:
    minutes = [_candle(BAR - TF + i * 60_000, 100.0 + i) for i in range(120)]  # two hourly bars of 1m candles
    assert bar_closes(minutes, BAR, TF) == {BAR - TF: 159.0}  # nothing after the second bar yet: still forming
    assert bar_closes([*minutes, _candle(BAR + TF, 1.0)], BAR, TF) == {BAR - TF: 159.0, BAR: 219.0}
    assert bar_closes([], BAR, TF) == {}


def test_a_spike_of_exactly_four_sigma_is_refused() -> None:
    edge = candles([*CALM, statistics.fmean(CALM) + 4.0 * statistics.stdev(CALM)])
    assert (refusal(edge, float(edge[-2].close)) or "").startswith("spike: the last closed bar's log return is 4.00")


def test_a_smaller_vol_window_needs_only_that_many_bars() -> None:
    cs = candles([*CALM[-5:], 0.0])  # 6 closed bars before the signal bar, not 21
    assert refusal(cs, 50_000.0) is not None
    window_of_five = entry_refusal(
        side="buy",
        bar_open_ms=BAR,
        timeframe_s=TF_S,
        candles=cs,
        last_price=50_000.0,
        now_ms=NOW_MS,
        max_chase_sigma=3.0,
        vol_window=5,
    )
    assert window_of_five is None


@pytest.mark.parametrize("bad", [0.0, -5.0])
def test_a_non_positive_close_is_missing_data_not_a_crash(bad: float) -> None:
    cs = candles([*CALM, 0.0])
    cs[3] = _candle(cs[3].open_time_ms, bad)
    assert (refusal(cs, 50_000.0) or "").startswith(f"{DATA_MISSING}: a candle with a non-positive close")


def test_two_candles_at_the_same_time_are_missing_data_whatever_their_order() -> None:
    base, dup = candles([*CALM, 0.0]), _candle(BAR, 999.0)
    for cs in ([dup, *base], [*base, dup]):
        assert (refusal(cs, 50_000.0) or "").startswith(f"{DATA_MISSING}: two candles open at {BAR}")


def test_a_candle_stamped_after_now_is_ignored() -> None:
    """The exchange's clock may run slightly ahead: a candle from after now says nothing about the past."""
    base = candles([*CALM, 0.0])
    ahead = [_candle(NOW_MS + k * 60_000, 1.0) for k in range(1, 120)]
    assert refusal([*base, *ahead], 50_000.0) == refusal(base, 50_000.0) is None


@pytest.mark.parametrize("value", [-0.01, 10.01, math.nan, math.inf])
def test_max_chase_sigma_outside_zero_to_ten_is_refused(value: float) -> None:
    with pytest.raises(ValueError, match=r"\[0, 10\]"):
        check_max_chase_sigma(value)


def test_the_guard_needs_two_bars_for_a_standard_deviation() -> None:
    with pytest.raises(ValueError, match="at least 2 bars"):
        EntryGuard(Market([], None), vol_window=1)


@settings(deadline=None, max_examples=300)
@given(
    returns=st.lists(st.floats(-0.05, 0.05), min_size=21, max_size=21),
    move=st.floats(-0.1, 0.1),
    side=st.sampled_from(["buy", "sell"]),
    limit=st.floats(0, 10),
)
def test_property_a_refusal_happens_exactly_when_the_formula_exceeds_its_limit(
    returns: list[float], move: float, side: Literal["buy", "sell"], limit: float
) -> None:
    cs = candles(returns)
    close = float(cs[-2].close)
    last = close * math.exp(move)
    # The formula, written again here with numpy, from the closes the candles hold.
    closes = np.array([float(c.close) for c in cs[:-1]])
    rets = np.diff(np.log(closes))
    before, sd = rets[:-1], float(np.std(rets[:-1], ddof=1))
    d = 1 if side == "buy" else -1
    chase = d * math.log(last / close) / sd if sd > 0 else (math.inf if d * math.log(last / close) > 0 else 0.0)
    dev = abs(rets[-1] - float(np.mean(before)))
    spike = dev / sd if sd > 0 else (math.inf if dev > 0 else 0.0)
    expected = "chase" if limit > 0 and chase > limit else ("spike" if spike >= 4 else None)
    got = refusal(cs, last, side=side, limit=limit)
    assert (got.split(":")[0] if got else None) == expected


# ------------------------------------------------------------------------------------------ SEP-14.7 data
@pytest.mark.parametrize(
    ("cs", "last", "missing"),
    [
        (candles([*CALM, 0.0]), None, "no last trade price"),
        ([], 50_000.0, "no candles"),
        (candles([*CALM, 0.0], end_ms=BAR - 2 * TF), 50_000.0, "more than one timeframe"),
        (candles(CALM[:10]), 50_000.0, "10 of the 21 closed bars before the signal bar"),
        (candles([*CALM, 0.0])[:-1], 50_000.0, "the signal bar"),  # no candle after it: not closed
        ([c for i, c in enumerate(candles([*CALM, 0.0])) if i != 5], 50_000.0, "20 of the 21 closed bars"),
    ],
)
def test_missing_or_stale_data_refuses_the_entry_and_names_the_input(
    cs: list[Candle], last: float | None, missing: str
) -> None:
    why = refusal(cs, last)
    assert why is not None and why.startswith(DATA_MISSING) and missing in why


# ------------------------------------------------------------------------------------------ through the bot
@dataclass
class Market:
    data: list[Candle]
    price: float | None

    def market_ms(self, wall_ms: int) -> int:
        return wall_ms

    async def candles(self, instrument: str, start_ms: int, now_ms: int) -> list[Candle]:
        return [c for c in self.data if start_ms <= c.open_time_ms <= now_ms]

    async def last_price(self, instrument: str, now_ms: int) -> float | None:
        return self.price


@dataclass
class Recorder:
    """An executor that only records what reaches it."""

    seen: list[tuple[str, OrderIntent]] = field(default_factory=list)

    async def execute(self, ref: str, intent: OrderIntent, now_ms: int) -> Execution:
        self.seen.append((ref, intent))
        return Execution(ref, True, True)

    async def poll(self, now_ms: int) -> list[Execution]:
        return []

    def snapshot(self, now_ms: int) -> dict[str, Any]:
        return {}

    def account(self, now_ms: int) -> None:
        return None

    async def kill(self, cancel_disaster_stop: bool) -> KillReport:
        return KillReport(0, "none", True)


def bot(tmp: Path, p: Identity, market: Market, executor: Recorder) -> FollowerBot:
    me = Identity()
    return FollowerBot(
        device=me.device, delegation=me.delegation, relay_url="ws://127.0.0.1:1", providers=[p.pubkey],
        executor=executor, ledger=Ledger(tmp / "ledger.sqlite"), guard=EntryGuard(market),
        rules={p.pubkey: p.rules()}, clock=lambda: NOW, reorder_wait_s=0.0,
    )  # fmt: skip


def sig(seq: int, prev: str | None, **kw: Any) -> Signal:
    base: dict[str, Any] = {
        "strategy_id": "s", "seq": seq, "prev": prev, "instrument": "BINANCE:BTCUSDT", "side": "buy", "action": "open",
        "size_fraction": 0.5, "order_type": "market", "timeframe": TF_S, "created_ms": NOW_MS, "bar_open_ms": BAR,
    }  # fmt: skip
    return Signal.model_validate({**base, **kw})


async def test_a_refused_entry_never_reaches_the_executor_yet_the_chain_moves_on(tmp_path: Path) -> None:
    p, ex = Identity(), Recorder()
    b = bot(tmp_path, p, Market(candles([*CALM, 0.0]), 60_000.0), ex)  # +18% from the close: far past 3 sigma
    e1 = build_signal_event(p.device, sig(1, None), p.delegation)
    e2 = build_signal_event(p.device, sig(2, e1.id, action="close", side="sell", size_fraction=1.0), p.delegation)
    r1, r2 = await b.ingest(e1), await b.ingest(e2)
    assert r1 is not None and r1.status == "accepted" and not r1.placed and not r1.queued
    assert r1.exec_reason.startswith("entry guard: chase:") and "limit 3 sigma" in r1.exec_reason
    assert r2 is not None and r2.status == "accepted"  # seq 2 follows seq 1: no false gap
    assert [ref for ref, _ in ex.seen] == [e2.id]  # only the close reached the executor


async def test_an_entry_in_a_calm_market_is_placed(tmp_path: Path) -> None:
    p, ex = Identity(), Recorder()
    b = bot(tmp_path, p, Market(candles([*CALM, 0.0]), 50_010.0), ex)
    row = await b.ingest(build_signal_event(p.device, sig(1, None), p.delegation))
    assert row is not None and row.placed and len(ex.seen) == 1


@pytest.mark.parametrize("market", [Market([], 50_000.0), Market(candles([*CALM, 0.0]), None)])
async def test_missing_data_refuses_through_the_bot_and_is_not_queued(tmp_path: Path, market: Market) -> None:
    p, ex = Identity(), Recorder()
    row = await bot(tmp_path, p, market, ex).ingest(build_signal_event(p.device, sig(1, None), p.delegation))
    assert row is not None and not row.placed and not row.queued
    assert row.exec_reason.startswith(f"entry guard: {DATA_MISSING}") and ex.seen == []


# ------------------------------------------------------------------------------------------ SEP-14.8 exits
STEP = st.sampled_from([("open", "buy"), ("adjust", "buy"), ("close", "sell"), ("adjust", "sell")])


@settings(deadline=None, max_examples=40, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(steps=st.lists(STEP, min_size=1, max_size=8), dead=st.booleans())
def test_property_with_the_veto_true_at_every_step_only_entries_are_refused(
    tmp_path_factory: pytest.TempPathFactory, steps: list[tuple[str, str]], dead: bool
) -> None:
    # dead: no data at all (SEP-14.7); otherwise a runaway price (SEP-14.6). Either way every entry is vetoed.
    market = Market([], None) if dead else Market(candles([*CALM, 0.3]), 1e9)
    p, ex = Identity(), Recorder()
    b = bot(tmp_path_factory.mktemp("veto"), p, market, ex)
    sent: list[tuple[str, Signal]] = []

    async def run() -> None:
        prev: str | None = None
        for i, (action, side) in enumerate(steps, start=1):
            s = sig(i, prev, action=action, side=side, size_fraction=1.0 if action == "close" else 0.5)
            ev = build_signal_event(p.device, s, p.delegation)
            await b.ingest(ev)
            sent.append((ev.id, s))
            prev = ev.id

    asyncio.run(run())
    exits = [(ref, s) for ref, s in sent if s.action == "close" or (s.action == "adjust" and s.side == "sell")]
    assert [ref for ref, _ in ex.seen] == [ref for ref, _ in exits]
    for (_, intent), (_, s) in zip(ex.seen, exits, strict=True):  # unchanged: the signal's own order
        assert (intent.side, intent.action, intent.size_fraction, intent.order_type) == (
            s.side,
            s.action,
            s.size_fraction,
            s.order_type,
        )


# ------------------------------------------------------------------------------------------ market data sources
async def test_the_replay_feed_gives_candles_up_to_now_and_the_current_open() -> None:
    feed = PriceFeed([_candle(t, float(t)) for t in (1_000, 2_000, 3_000)])
    m = FeedMarketData("BINANCE:BTCUSDT", feed, ReplayClock(hist0_ms=0, wall0_ms=0, speed=1))
    assert [c.open_time_ms for c in await m.candles("BINANCE:BTCUSDT", 1_500, 2_500)] == [2_000]
    assert await m.last_price("BINANCE:BTCUSDT", 2_500) == 2_000.0
    assert await m.candles("BINANCE:ETHUSDT", 0, 9_000) == [] and await m.last_price("BINANCE:ETHUSDT", 0) is None


async def test_binance_public_data_is_read_and_an_outage_becomes_missing_data() -> None:
    def ok(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v3/ticker/price":
            assert req.url.params["symbol"] == "BTCUSDT"
            return httpx.Response(200, json={"symbol": "BTCUSDT", "price": "50123.5"})
        start = int(req.url.params["startTime"])
        rows = [[start, "1", "1", "1", "1", "1"]] if start == 0 else []
        return httpx.Response(200, json=rows)

    m = BinanceMarketData(httpx.Client(transport=httpx.MockTransport(ok)), base_url="https://x")
    assert await m.last_price("BINANCE:BTCUSDT", 0) == 50123.5
    assert [c.open_time_ms for c in await m.candles("BINANCE:BTCUSDT", 0, 60_000)] == [0]

    down = BinanceMarketData(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))), "https://x")
    assert await down.last_price("BINANCE:BTCUSDT", 0) is None
    assert await down.candles("BINANCE:BTCUSDT", 0, 60_000) == []


# ------------------------------------------------------------------------------------------ a fast replay
SPEED = 7200.0  # a market hour is half a second of wall time
CLOCK = ReplayClock(hist0_ms=BAR - 30 * TF, wall0_ms=1_900_000_000_000, speed=SPEED)


def replayed_signal(returns_last: float) -> tuple[Signal, int, FeedMarketData]:
    """A signal as a replaying provider makes it: its bar close mapped onto the wall clock, the timeframe unscaled."""
    market_candles = candles([*CALM, returns_last])
    close_wall = CLOCK.to_wall(BAR + TF)
    s = sig(1, None, created_ms=close_wall, bar_open_ms=close_wall - TF)
    return s, close_wall + 40, FeedMarketData("BINANCE:BTCUSDT", PriceFeed(market_candles), CLOCK)


async def test_a_fast_replay_is_judged_on_the_market_clock() -> None:
    """At 7,200x, 21 market hours last 10 s of wall time: grouping wall candles into wall hours finds no bars."""
    calm, now, market = replayed_signal(0.0)
    assert await EntryGuard(market).refusal(calm, now) is None
    spike, now, market = replayed_signal(0.06)
    assert ((await EntryGuard(market).refusal(spike, now)) or "").startswith("spike:")


async def test_market_ms_maps_a_replayed_close_back_to_its_minute() -> None:
    market = FeedMarketData("BINANCE:BTCUSDT", PriceFeed([_candle(BAR, 1.0)]), CLOCK)
    assert all(market.market_ms(CLOCK.to_wall(BAR + k * 60_000)) == BAR + k * 60_000 for k in range(-90, 90))
