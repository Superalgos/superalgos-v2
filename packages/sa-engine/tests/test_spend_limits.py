"""SEP-14.1: per-provider spend cap, minimum and maximum balance. An entry that would breach one is not placed and
the ledger names the limit; exits are never refused (SEP-14.8)."""

from __future__ import annotations

import asyncio
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from sa_core.models import Signal
from sa_core.signals import build_signal_event
from sa_core.trackrecord import Candle

from sa_engine.intent import OrderIntent
from sa_engine.network.executor import Execution, KillReport, SimulatedPaperExecutor
from sa_engine.network.follower import FollowerBot
from sa_engine.network.ledger import Ledger
from sa_engine.network.limits import Account, ProviderLimits, SpendBook
from sa_engine.network.replay import PriceFeed
from tests.net_helpers import Identity

NOW = 1_800_000_000.0
NOW_MS = int(NOW * 1000)
TF_S = 60
PRICE = 50_000.0
A, B = "a" * 64, "b" * 64


def intent(side: str, action: str, fraction: float) -> OrderIntent:
    return OrderIntent.model_validate(
        {
            "instrument": "BINANCE:BTCUSDT", "side": side, "action": action, "size_fraction": fraction,
            "order_type": "market", "timeframe": 60, "ts": 1,
        }
    )  # fmt: skip


def entry(fraction: float = 0.1) -> OrderIntent:
    return intent("buy", "open", fraction)


def exit_(fraction: float = 1.0, action: str = "close") -> OrderIntent:
    return intent("sell", action, fraction)


FLAT = Account(equity=10_000.0, position_value=0.0)  # all cash


# ------------------------------------------------------------------------------------------ the rules
def test_no_limits_for_a_provider_means_nothing_is_refused() -> None:
    assert SpendBook({}).refusal(A, entry(1.0), None) is None


def test_the_spend_cap_refuses_past_it_and_allows_exactly_it() -> None:
    book = SpendBook({A: ProviderLimits(spend_cap_pct=25)})
    assert book.refusal(A, entry(0.25), FLAT) is None  # exactly the cap
    why = book.refusal(A, entry(0.26), FLAT)
    assert why == "spend cap: this provider would have 2600.00 open, cap 25% of equity = 2500.00"


def test_the_spend_cap_counts_what_the_provider_already_has_open() -> None:
    book = SpendBook({A: ProviderLimits(spend_cap_pct=25)})
    book.placed(A, entry(0.2), FLAT)
    after = Account(equity=10_000.0, position_value=2_000.0)
    assert book.refusal(A, entry(0.05), after) is None
    assert (book.refusal(A, entry(0.06), after) or "").startswith("spend cap: this provider would have 2600.00 open")


def test_one_providers_exposure_does_not_count_against_another() -> None:
    book = SpendBook({A: ProviderLimits(spend_cap_pct=25), B: ProviderLimits(spend_cap_pct=25)})
    book.placed(A, entry(0.25), FLAT)
    after = Account(equity=10_000.0, position_value=2_500.0)
    assert book.refusal(B, entry(0.25), after) is None
    assert book.refusal(A, entry(0.01), after) is not None


def test_the_minimum_balance_keeps_cash_back() -> None:
    book = SpendBook({A: ProviderLimits(min_balance=8_000)})
    assert book.refusal(A, entry(0.2), FLAT) is None  # leaves exactly 8000
    assert book.refusal(A, entry(0.21), FLAT) == "min balance: cash would fall to 7900.00, minimum 8000"


def test_the_maximum_balance_caps_the_position_value() -> None:
    book = SpendBook({A: ProviderLimits(max_balance=3_000)})
    held = Account(equity=10_000.0, position_value=2_000.0)  # from any provider, or an earlier run
    assert book.refusal(A, entry(0.1), held) is None  # reaches exactly 3000
    assert book.refusal(A, entry(0.11), held) == "max balance: the position would reach 3100.00, maximum 3000"


def test_an_unknown_account_refuses_an_entry_of_a_limited_provider() -> None:
    book = SpendBook({A: ProviderLimits(spend_cap_pct=50)})
    assert book.refusal(A, entry(), None) == "account balance not known yet"
    assert book.refusal(A, entry(), Account(equity=0.0, position_value=0.0)) == "account balance not known yet"


@pytest.mark.parametrize("intent", [exit_(1.0), exit_(0.5, "adjust")])
def test_an_exit_is_never_refused(intent: OrderIntent) -> None:
    """SEP-14.8: every limit breached at once, and the exit still passes."""
    book = SpendBook({A: ProviderLimits(spend_cap_pct=1, min_balance=1e9, max_balance=1)})
    assert book.refusal(A, intent, None) is None
    assert book.refusal(A, intent, Account(equity=10.0, position_value=10.0)) is None


def test_an_exit_shrinks_every_providers_exposure_by_the_fraction_it_sells() -> None:
    book = SpendBook({})
    book.placed(A, entry(0.2), FLAT)
    book.placed(B, entry(0.1), FLAT)
    book.placed(B, exit_(0.5, "adjust"), FLAT)
    assert book.exposure == pytest.approx({A: 1_000.0, B: 500.0})
    book.placed(A, exit_(1.0), FLAT)
    assert book.exposure == {A: 0.0, B: 0.0}


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"spend_cap_pct": 0}, "(0, 100]"),
        ({"spend_cap_pct": 100.01}, "(0, 100]"),
        ({"spend_cap_pct": math.nan}, "(0, 100]"),
        ({"min_balance": -1}, "0 or more"),
        ({"min_balance": math.inf}, "0 or more"),
        ({"max_balance": 0}, "more than 0"),
        ({"max_balance": math.nan}, "more than 0"),
        ({"surprise": 1}, "Extra inputs are not permitted"),
    ],
)
def test_limits_outside_their_range_are_refused(kw: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message.replace("(", r"\(").replace("]", r"\]")):
        ProviderLimits(**kw)


# ------------------------------------------------------------------------------------------ through the bot
def account_on(capital: float = 10_000.0) -> SimulatedPaperExecutor:
    px = Decimal(repr(PRICE))
    feed = PriceFeed([Candle(open_time_ms=0, open=px, high=px, low=px, close=px, volume=Decimal(1))])
    return SimulatedPaperExecutor("BINANCE:BTCUSDT", capital, feed, fee_rate=Decimal(0))


def follower(tmp: Path, providers: list[Identity], ex: SimulatedPaperExecutor, limits: dict[str, Any]) -> FollowerBot:
    me = Identity()
    return FollowerBot(
        device=me.device, delegation=me.delegation, relay_url="ws://127.0.0.1:1",
        providers=[p.pubkey for p in providers], executor=ex, ledger=Ledger(tmp / "ledger.sqlite"), guard=None,
        spend=SpendBook(limits), rules={p.pubkey: p.rules(timeframe=TF_S) for p in providers}, clock=lambda: NOW,
        reorder_wait_s=0.0,
    )  # fmt: skip


def sig(seq: int, prev: str | None, action: str = "open", side: str = "buy", fraction: float = 0.1) -> Signal:
    return Signal.model_validate(
        {
            "strategy_id": "s", "seq": seq, "prev": prev, "instrument": "BINANCE:BTCUSDT", "side": side,
            "action": action, "size_fraction": fraction, "order_type": "market", "timeframe": TF_S,
            "created_ms": NOW_MS, "bar_open_ms": NOW_MS - NOW_MS % (TF_S * 1000) - TF_S * 1000,
        }
    )  # fmt: skip


async def test_an_entry_past_the_cap_is_not_placed_and_the_ledger_names_the_limit(tmp_path: Path) -> None:
    p, ex = Identity(), account_on()
    b = follower(tmp_path, [p], ex, {p.pubkey: ProviderLimits(spend_cap_pct=30)})
    e1 = build_signal_event(p.device, sig(1, None, fraction=0.2), p.delegation)
    e2 = build_signal_event(p.device, sig(2, e1.id, fraction=0.2), p.delegation)
    e3 = build_signal_event(p.device, sig(3, e2.id, "close", "sell", 1.0), p.delegation)
    r1, r2, r3 = await b.ingest(e1), await b.ingest(e2), await b.ingest(e3)
    assert r1 is not None and r1.filled
    assert r2 is not None and r2.status == "accepted" and not r2.placed and not r2.queued
    assert (
        r2.exec_reason == "spend limit: spend cap: this provider would have 4000.00 open, cap 30% of equity = 3000.00"
    )
    assert r3 is not None and r3.filled  # seq 3 follows the refused seq 2: no false gap; the close goes out
    assert len(ex.fills) == 2 and ex.qty == 0


async def test_each_provider_has_its_own_cap_on_one_shared_account(tmp_path: Path) -> None:
    p, q, ex = Identity(), Identity(), account_on()
    b = follower(tmp_path, [p, q], ex, {p.pubkey: ProviderLimits(spend_cap_pct=20)})  # q has no limits
    rp = await b.ingest(build_signal_event(p.device, sig(1, None, fraction=0.2), p.delegation))
    rq = await b.ingest(build_signal_event(q.device, sig(1, None, fraction=0.5), q.delegation))
    rp2 = await b.ingest(build_signal_event(p.device, sig(2, rp.ref if rp else None, fraction=0.01), p.delegation))
    assert rp is not None and rp.filled and rq is not None and rq.filled
    assert rp2 is not None and not rp2.placed and "spend cap" in rp2.exec_reason


async def test_the_minimum_and_maximum_balance_read_the_real_account(tmp_path: Path) -> None:
    p, ex = Identity(), account_on()
    b = follower(tmp_path, [p], ex, {p.pubkey: ProviderLimits(min_balance=9_500, max_balance=400)})
    r1 = await b.ingest(build_signal_event(p.device, sig(1, None, fraction=0.04), p.delegation))
    r2 = await b.ingest(build_signal_event(p.device, sig(2, r1.ref if r1 else None, fraction=0.04), p.delegation))
    assert r1 is not None and r1.filled  # 400 spent: cash 9600, position 400
    assert r2 is not None and not r2.placed
    assert r2.exec_reason == "spend limit: min balance: cash would fall to 9200.00, minimum 9500"


# ------------------------------------------------------------------------------------------ property
PROVIDER = st.sampled_from([0, 1])
STEP = st.tuples(
    PROVIDER,
    st.sampled_from([("open", "buy"), ("adjust", "buy"), ("close", "sell"), ("adjust", "sell")]),
    st.sampled_from([0.05, 0.1, 0.2, 0.3, 0.5, 1.0]),
)
LIMITS = st.builds(
    ProviderLimits,
    spend_cap_pct=st.sampled_from([10.0, 25.0, 50.0, 100.0]),
    min_balance=st.sampled_from([0.0, 2_000.0, 6_000.0]),
    max_balance=st.sampled_from([None, 1_500.0, 5_000.0]),
)


@settings(deadline=None, max_examples=60, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(steps=st.lists(STEP, min_size=1, max_size=10), limits=st.tuples(LIMITS, LIMITS))
def test_property_an_entry_is_refused_exactly_when_it_would_breach_a_limit(
    tmp_path_factory: pytest.TempPathFactory,
    steps: list[tuple[int, tuple[str, str], float]],
    limits: tuple[ProviderLimits, ProviderLimits],
) -> None:
    """An independent tally of each provider's open spend predicts every refusal; no exit is ever refused, and
    after every placed entry the account holds the minimum and the position stays under the maximum."""
    ids, ex = [Identity(), Identity()], account_on()
    b = follower(tmp_path_factory.mktemp("limits"), ids, ex, {ids[i].pubkey: limits[i] for i in (0, 1)})
    open_spend = [0.0, 0.0]
    prev: list[str | None] = [None, None]
    seq = [0, 0]

    async def run() -> None:
        for who, (action, side), fraction in steps:
            p, lim = ids[who], limits[who]
            seq[who] += 1
            equity = ex.equity(NOW_MS)
            position = float(ex.qty) * PRICE
            ev = build_signal_event(p.device, sig(seq[who], prev[who], action, side, fraction), p.delegation)
            prev[who] = ev.id
            row = await b.ingest(ev)
            assert row is not None and row.status == "accepted"
            refused = row.exec_reason.startswith("spend limit:")
            if side == "sell":
                assert not refused  # SEP-14.8
                if row.placed:
                    open_spend[:] = [v * max(0.0, 1 - fraction) for v in open_spend]
                continue
            cost = fraction * equity
            breach = (
                open_spend[who] + cost > lim.spend_cap_pct / 100 * equity
                or (equity - position) - cost < lim.min_balance
                or (lim.max_balance is not None and position + cost > lim.max_balance)
            )
            assert refused == breach, (row.exec_reason, open_spend, cost, equity, position, lim)
            if row.placed:
                open_spend[who] += cost
                assert float(ex.cash) >= lim.min_balance - 1e-6
                if lim.max_balance is not None:
                    assert float(ex.qty) * PRICE <= lim.max_balance + 1e-6

    asyncio.run(run())


# ------------------------------------------------------------------------------------------ found in validation
class Unplaced:
    """An account that never places an order (the exchange refuses, or the node is down)."""

    def __init__(self) -> None:
        self.seen = 0

    async def execute(self, ref: str, intent: OrderIntent, now_ms: int) -> Execution:
        self.seen += 1
        return Execution(ref, False, reason="refused by the venue")

    async def poll(self, now_ms: int) -> list[Execution]:
        return []

    def snapshot(self, now_ms: int) -> dict[str, Any]:
        return {}

    def account(self, now_ms: int) -> Account:
        return FLAT

    async def kill(self, cancel_disaster_stop: bool) -> KillReport:
        return KillReport(0, "none", True)


async def test_an_entry_the_executor_did_not_place_spends_nothing(tmp_path: Path) -> None:
    p, ex = Identity(), Unplaced()
    me = Identity()
    b = FollowerBot(
        device=me.device, delegation=me.delegation, relay_url="ws://127.0.0.1:1", providers=[p.pubkey], executor=ex,
        ledger=Ledger(tmp_path / "l.sqlite"), guard=None, spend=SpendBook({p.pubkey: ProviderLimits(spend_cap_pct=30)}),
        rules={p.pubkey: p.rules(timeframe=TF_S)}, clock=lambda: NOW, reorder_wait_s=0.0,
    )  # fmt: skip
    prev = None
    for seq in (1, 2, 3):
        ev = build_signal_event(p.device, sig(seq, prev, fraction=0.2), p.delegation)
        row = await b.ingest(ev)
        assert row is not None and row.exec_reason == "refused by the venue"  # never "spend limit"
        prev = ev.id
    assert ex.seen == 3 and b.spend.exposure == {}


def test_resting_buys_count_as_spent_for_both_balances() -> None:
    resting = Account(equity=10_000.0, position_value=1_000.0, reserved=3_000.0)
    assert resting.cash == 6_000.0
    assert SpendBook({A: ProviderLimits(min_balance=5_000)}).refusal(A, entry(0.1), resting) is None
    assert SpendBook({A: ProviderLimits(min_balance=5_001)}).refusal(A, entry(0.1), resting) == (
        "min balance: cash would fall to 5000.00, minimum 5001"
    )
    assert SpendBook({A: ProviderLimits(max_balance=4_999)}).refusal(A, entry(0.1), resting) == (
        "max balance: the position would reach 5000.00, maximum 4999"
    )


async def test_a_resting_limit_buy_holds_its_cash_in_the_simulated_account(tmp_path: Path) -> None:
    p, ex = Identity(), account_on()
    b = follower(tmp_path, [p], ex, {p.pubkey: ProviderLimits(min_balance=5_000)})
    low = sig(1, None, fraction=0.3).model_copy(update={"order_type": "limit", "limit_price": 40_000.0})
    e1 = build_signal_event(p.device, low, p.delegation)
    r1 = await b.ingest(e1)
    assert r1 is not None and r1.placed and not r1.filled and ex.account(NOW_MS).reserved == pytest.approx(3_000)
    r2 = await b.ingest(build_signal_event(p.device, sig(2, e1.id, fraction=0.3), p.delegation))
    assert r2 is not None and not r2.placed
    assert r2.exec_reason == "spend limit: min balance: cash would fall to 4000.00, minimum 5000"
