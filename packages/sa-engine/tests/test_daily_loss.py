"""SEP-14.2: once the day's loss reaches the daily loss limit, the follower opens nothing until the next UTC day or
a manual resume, says so in its status, and still sends every exit (SEP-14.8)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sa_core.models import Signal
from sa_core.signals import build_signal_event
from sa_core.trackrecord import Candle

from sa_engine.network.executor import SimulatedPaperExecutor
from sa_engine.network.follower import FollowerBot
from sa_engine.network.ledger import Ledger
from sa_engine.network.limits import Account, DailyLoss, DailyLossState, resume_daily_loss
from sa_engine.network.replay import PriceFeed
from tests.net_helpers import Identity

DAY_MS = 86_400_000
DAY0 = 1_800_000_000_000 - 1_800_000_000_000 % DAY_MS  # a UTC midnight
NOON = DAY0 + DAY_MS // 2
TF_S = 60


def at(equity: float) -> Account:
    return Account(equity=equity, position_value=0.0)


# ------------------------------------------------------------------------------------------ the rule
def test_off_by_default_and_never_refuses() -> None:
    off = DailyLoss()
    assert not off.active and off.refusal(None, NOON) is None and off.refusal(at(1.0), NOON) is None


def test_the_smaller_of_the_two_limits_stops_first() -> None:
    assert DailyLoss(pct=5).limit(10_000) == 500
    assert DailyLoss(abs_=300).limit(10_000) == 300
    assert DailyLoss(pct=5, abs_=300).limit(10_000) == 300
    assert DailyLoss(pct=2, abs_=300).limit(10_000) == 200


def test_entries_stop_at_the_limit_and_stay_stopped_for_the_day() -> None:
    d = DailyLoss(pct=5)
    assert d.refusal(at(10_000), DAY0 + 1) is None  # the day opens at 10000
    assert d.refusal(at(9_501), NOON) is None  # 499 lost: under the limit
    why = d.refusal(at(9_500), NOON)  # exactly the limit
    assert why is not None and why.startswith(f"lost 500.00 since {_day(DAY0)} 00:00 UTC")
    assert "limit 500.00" in why and "`sa resume`" in why
    assert d.refusal(at(11_000), NOON + 1) == why  # a recovery the same day does not lift it
    assert d.status()["stopped"] == why


def test_the_next_utc_day_starts_again_from_that_days_equity() -> None:
    d = DailyLoss(abs_=100)
    d.refusal(at(1_000), DAY0)
    assert d.refusal(at(900), NOON) is not None
    assert d.refusal(at(900), DAY0 + DAY_MS) is None  # midnight UTC: the day opens at 900
    assert d.refusal(at(801), DAY0 + DAY_MS + 1) is None
    assert d.refusal(at(800), DAY0 + DAY_MS + 2) is not None


def test_an_unknown_account_refuses_while_the_limit_is_on() -> None:
    assert DailyLoss(pct=5).refusal(None, NOON) == "account balance not known yet"
    assert DailyLoss(pct=5).refusal(at(0.0), NOON) == "account balance not known yet"


@pytest.mark.parametrize(("kw", "message"), [({"pct": -1}, r"\[0, 100\]"), ({"pct": 101}, r"\[0, 100\]"),
                                             ({"pct": float("nan")}, r"\[0, 100\]"), ({"abs_": -1}, "0 or more"),
                                             ({"abs_": float("inf")}, "0 or more")])  # fmt: skip
def test_limits_outside_their_range_are_refused(kw: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        DailyLoss(**kw)


# ------------------------------------------------------------------------------------------ the state file
def test_a_restart_the_same_day_keeps_the_stop_and_the_opening_equity(tmp_path: Path) -> None:
    path = tmp_path / "daily.json"
    DailyLoss(pct=5, path=path).refusal(at(10_000), DAY0)
    assert DailyLoss(pct=5, path=path).refusal(at(9_600), NOON) is None  # still measured from 10000
    stopped = DailyLoss(pct=5, path=path).refusal(at(9_400), NOON)
    assert stopped is not None
    assert DailyLoss(pct=5, path=path).refusal(at(10_500), NOON + 1) == stopped  # a restart keeps it


def test_a_manual_resume_lifts_the_stop_and_counts_again_from_then(tmp_path: Path) -> None:
    path = tmp_path / "daily.json"
    d = DailyLoss(pct=5, path=path)
    d.refusal(at(10_000), DAY0)
    assert d.refusal(at(9_000), NOON) is not None
    assert resume_daily_loss(path) is True
    assert d.refusal(at(9_000), NOON + 1) is None  # the day now opens at 9000
    assert d.refusal(at(8_551), NOON + 2) is None
    assert d.refusal(at(8_550), NOON + 3) is not None  # 5% of 9000


def test_resume_with_nothing_stopped_changes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "daily.json"
    assert resume_daily_loss(path) is False and not path.exists()
    DailyLoss(pct=5, path=path).refusal(at(10_000), DAY0)
    before = path.read_text()
    assert resume_daily_loss(path) is False and path.read_text() == before


def test_a_damaged_state_file_is_one_clear_line(tmp_path: Path) -> None:
    path = tmp_path / "daily.json"
    path.write_text('{"day": "2027-01-15", "open_equity": "lots"}')
    with pytest.raises(ValueError, match="is damaged") as err:
        DailyLoss(pct=5, path=path).refusal(at(1.0), NOON)
    assert "\n" not in str(err.value) and "delete it" in str(err.value)


def test_the_state_schema_is_closed() -> None:
    with pytest.raises(ValueError, match="Extra inputs"):
        DailyLossState.model_validate({"day": "2027-01-15", "open_equity": 1.0, "surprise": 1})


# ------------------------------------------------------------------------------------------ through the bot
class Clock:
    def __init__(self, ms: int) -> None:
        self.ms = ms

    def __call__(self) -> float:
        return self.ms / 1000


def priced(points: list[tuple[int, float]]) -> PriceFeed:
    return PriceFeed(
        [
            Candle(open_time_ms=t, open=Decimal(repr(p)), high=Decimal(repr(p)), low=Decimal(repr(p)),
                   close=Decimal(repr(p)), volume=Decimal(1))
            for t, p in points
        ]
    )  # fmt: skip


def sig(seq: int, prev: str | None, created_ms: int, action: str = "open", fraction: float = 0.5) -> Signal:
    side = "sell" if action == "close" else "buy"
    return Signal.model_validate(
        {
            "strategy_id": "s", "seq": seq, "prev": prev, "instrument": "BINANCE:BTCUSDT", "side": side,
            "action": action, "size_fraction": fraction, "order_type": "market", "timeframe": TF_S,
            "created_ms": created_ms, "bar_open_ms": created_ms - created_ms % (TF_S * 1000) - TF_S * 1000,
        }
    )  # fmt: skip


async def test_a_loss_stops_entries_lets_the_close_out_and_the_next_day_trades(tmp_path: Path) -> None:
    # 50000 at the day's open, 40000 at noon, back at 50000 the next day
    feed = priced([(DAY0, 50_000.0), (NOON, 40_000.0), (DAY0 + DAY_MS, 50_000.0)])
    ex = SimulatedPaperExecutor("BINANCE:BTCUSDT", 10_000.0, feed, fee_rate=Decimal(0))
    p, me, clock = Identity(), Identity(), Clock(DAY0 + 60_000)
    b = FollowerBot(
        device=me.device, delegation=me.delegation, relay_url="ws://127.0.0.1:1", providers=[p.pubkey], executor=ex,
        ledger=Ledger(tmp_path / "l.sqlite"), guard=None, daily=DailyLoss(pct=5, path=tmp_path / "daily.json"),
        rules={p.pubkey: p.rules(timeframe=TF_S)}, clock=clock, reorder_wait_s=0.0, max_age_s=1e12,
    )  # fmt: skip
    prev: str | None = None
    rows = []
    for seq, (ms, action, fraction) in enumerate(
        [
            (DAY0 + 60_000, "open", 0.5),
            (NOON + 60_000, "open", 0.2),
            (NOON + 120_000, "close", 1.0),
            (DAY0 + DAY_MS + 60_000, "open", 0.2),
        ],
        start=1,
    ):
        clock.ms = ms
        ev = build_signal_event(p.device, sig(seq, prev, ms, action, fraction), p.delegation)
        rows.append(await b.ingest(ev))
        prev = ev.id
        if seq == 2:
            stopped = b.summary()["daily_loss"]
    opened, refused, closed, next_day = rows
    assert opened is not None and opened.filled  # 0.1 BTC at 50000
    assert refused is not None and refused.status == "accepted" and not refused.placed
    assert refused.exec_reason.startswith("daily loss limit: lost 1000.00 since")  # 0.1 BTC x 10000
    assert isinstance(stopped, dict) and str(stopped["stopped"]).startswith("lost 1000.00")
    assert closed is not None and closed.filled  # the exit goes out while entries are stopped
    assert next_day is not None and next_day.filled  # a new UTC day
    assert b.summary()["daily_loss"] == {"pct": 5.0, "abs": 0.0, "day": _day(DAY0 + DAY_MS), "stopped": None}


# ------------------------------------------------------------------------------------------ property
@settings(deadline=None, max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    pct=st.sampled_from([0.0, 1.0, 5.0, 20.0]),
    abs_=st.sampled_from([0.0, 50.0, 400.0]),
    path=st.lists(
        st.tuples(st.integers(0, 30 * 3_600_000), st.floats(5_000, 15_000), st.booleans()), min_size=1, max_size=25
    ),
)
def test_property_entries_stop_exactly_when_the_days_loss_has_reached_the_limit(
    pct: float, abs_: float, path: list[tuple[int, float, bool]]
) -> None:
    """An independent tally per UTC day (opening equity, sticky stop, resume rebases) predicts every refusal."""
    d = DailyLoss(pct=pct, abs_=abs_)
    now, day, open_eq, stopped = DAY0, None, 0.0, False
    for step_ms, equity, resume in path:
        now += step_ms
        if resume and d.state is not None and d.state.stopped:
            d.state = d.state.model_copy(update={"stopped": None, "rebase": True})
            day = None  # the next check opens a fresh count
        today = now // DAY_MS
        if today != day:
            day, open_eq, stopped = today, equity, False
        limits = [v for v in (pct / 100 * open_eq, abs_) if v > 0]
        if limits and open_eq - equity >= min(limits):
            stopped = True
        refused = d.refusal(at(equity), now) is not None
        assert refused == (stopped and bool(limits)), (now, equity, open_eq, d.state)


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).date().isoformat()
