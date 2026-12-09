"""SEP-14.3: after a configurable count of execution errors in a row, a provider's entries pause until an explicit
resume. A fill ends the run of errors; one signal counts once; exits still go out; other providers trade on."""

from __future__ import annotations

import asyncio
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sa_core.signals import build_signal_event

from sa_engine.intent import OrderIntent
from sa_engine.network.executor import Execution, KillReport, SimulatedPaperExecutor
from sa_engine.network.follower import FollowerBot
from sa_engine.network.ledger import Ledger, LedgerRow
from sa_engine.network.limits import Account, ErrorBreaker, PausedState, resume_providers
from tests.net_helpers import Identity
from tests.test_daily_loss import DAY0, TF_S, Clock, priced, sig

P, Q = "a" * 64, "b" * 64


def err(b: ErrorBreaker, ref: str, provider: str = P) -> None:
    b.record(provider, ref, error=True, filled=False, reason=f"rejected {ref}")


def fill(b: ErrorBreaker, ref: str, provider: str = P) -> None:
    b.record(provider, ref, error=False, filled=True, reason="filled")


# ------------------------------------------------------------------------------------------ the rule
def test_the_third_error_in_a_row_pauses_and_says_why() -> None:
    b = ErrorBreaker(3)
    err(b, "e1")
    err(b, "e2")
    assert b.refusal(P) is None
    err(b, "e3")
    why = b.refusal(P)
    assert why is not None and why.startswith("3 execution errors in a row, the last: rejected e3")
    assert f"`sa resume {P}`" in why and b.status() == {P: why}
    assert b.refusal(Q) is None  # another provider is not touched


def test_a_fill_ends_the_run_but_never_lifts_a_pause() -> None:
    b = ErrorBreaker(3)
    err(b, "e1")
    err(b, "e2")
    fill(b, "f1")
    err(b, "e3")
    err(b, "e4")
    assert b.refusal(P) is None  # 2 in a row since the fill
    err(b, "e5")
    paused = b.refusal(P)
    assert paused is not None
    fill(b, "f2")  # an exit that still fills
    assert b.refusal(P) == paused


def test_one_signal_counts_once_however_many_reports_it_gets() -> None:
    b = ErrorBreaker(2)
    err(b, "e1")
    err(b, "e1")  # the testnet reports a refused order twice: the end, then the result
    assert b.refusal(P) is None
    err(b, "e2")
    assert b.refusal(P) is not None


def test_reports_that_are_neither_error_nor_fill_change_nothing() -> None:
    b = ErrorBreaker(1)
    b.record(P, "x", error=False, filled=False, reason="accepted by the exchange")
    assert b.state == PausedState()


def test_zero_turns_the_pause_off() -> None:
    b = ErrorBreaker(0)
    for i in range(50):
        err(b, f"e{i}")
    assert b.refusal(P) is None and b.status() == {}


@pytest.mark.parametrize("bad", [-1, 101])
def test_counts_outside_their_range_are_refused(bad: int) -> None:
    with pytest.raises(ValueError, match=r"\[0, 100\]"):
        ErrorBreaker(bad)


# ------------------------------------------------------------------------------------------ the state file
def test_a_restart_keeps_the_pause_and_the_run(tmp_path: Path) -> None:
    path = tmp_path / "paused.json"
    err(ErrorBreaker(3, path), "e1")
    err(ErrorBreaker(3, path), "e2")
    later = ErrorBreaker(3, path)
    assert later.refusal(P) is None
    err(later, "e3")
    assert ErrorBreaker(3, path).refusal(P) is not None


def test_resume_lifts_one_provider_or_every_one(tmp_path: Path) -> None:
    path = tmp_path / "paused.json"
    b = ErrorBreaker(1, path)
    err(b, "e1", P)
    err(b, "e2", Q)
    assert resume_providers(path, Q) == [Q]
    assert b.refusal(Q) is None and b.refusal(P) is not None
    err(b, "e3", Q)  # counted again from zero: the first new error pauses again at 1
    assert resume_providers(path) == [P, Q]
    assert b.status() == {}
    assert resume_providers(path) == [] and resume_providers(tmp_path / "none.json") == []


def test_a_damaged_state_file_is_one_clear_line(tmp_path: Path) -> None:
    path = tmp_path / "paused.json"
    path.write_text('{"providers": {"x": {"in_a_row": "many"}}}')
    with pytest.raises(ValueError, match="is damaged") as caught:
        ErrorBreaker(3, path).refusal(P)
    assert "\n" not in str(caught.value) and "delete it" in str(caught.value)


# ------------------------------------------------------------------------------------------ through the bot
class Flaky:
    """The simulated account, except that while ``mode`` is set every order fails the way ``mode`` names."""

    def __init__(self, inner: SimulatedPaperExecutor) -> None:
        self.inner = inner
        self.mode: str | None = None
        self.calls: list[tuple[str, str]] = []
        self.later: list[Execution] = []  # reports the exchange sends after the order (testnet)

    async def execute(self, ref: str, intent: OrderIntent, now_ms: int) -> Execution:
        self.calls.append((ref, intent.action))
        if self.mode == "raise":
            raise RuntimeError("no price for BTCUSDT")
        if self.mode == "reject":
            return Execution(ref, False, reason="rejected: PRICE_FILTER", error=True)
        if self.mode == "reject-later":
            self.later.append(Execution(ref, False, reason="rejected: insufficient balance", error=True))
            return Execution(ref, True, reason="submitted; waiting for the exchange")
        return await self.inner.execute(ref, intent, now_ms)

    async def poll(self, now_ms: int) -> list[Execution]:
        out, self.later = self.later, []
        return out

    def snapshot(self, now_ms: int) -> dict[str, Any]:
        return self.inner.snapshot(now_ms)

    def account(self, now_ms: int) -> Account:
        return self.inner.account(now_ms)

    async def kill(self, cancel_disaster_stop: bool) -> KillReport:
        return await self.inner.kill(cancel_disaster_stop)


class Rig:
    def __init__(self, tmp_path: Path, max_errors: int = 3) -> None:
        feed = priced([(DAY0, 50_000.0)])
        self.ex = Flaky(SimulatedPaperExecutor("BINANCE:BTCUSDT", 10_000.0, feed, fee_rate=Decimal(0)))
        self.p, self.q, me = Identity(), Identity(), Identity()
        self.clock = Clock(DAY0 + 60_000)
        self.path = tmp_path / "paused.json"
        self.bot = FollowerBot(
            device=me.device, delegation=me.delegation, relay_url="ws://127.0.0.1:1",
            providers=[self.p.pubkey, self.q.pubkey], executor=self.ex, ledger=Ledger(tmp_path / "l.sqlite"),
            guard=None, breaker=ErrorBreaker(max_errors, self.path),
            rules={i.pubkey: i.rules(timeframe=TF_S) for i in (self.p, self.q)}, clock=self.clock,
            reorder_wait_s=0.0, max_age_s=1e12, poll_s=0.01,
        )  # fmt: skip
        self.prev: dict[str, str | None] = {}
        self.seq: dict[str, int] = {}

    async def send(self, who: Identity, action: str = "open", fraction: float = 0.01) -> LedgerRow:
        self.clock.ms += 60_000
        seq = self.seq.get(who.pubkey, 0) + 1
        ev = build_signal_event(
            who.device, sig(seq, self.prev.get(who.pubkey), self.clock.ms, action, fraction), who.delegation
        )
        self.seq[who.pubkey], self.prev[who.pubkey] = seq, ev.id
        row = await self.bot.ingest(ev)
        assert row is not None
        return row


async def test_errors_in_a_row_pause_entries_but_the_exit_and_the_other_provider_go_out(tmp_path: Path) -> None:
    r = Rig(tmp_path)
    assert (await r.send(r.p)).filled  # a position to close later
    r.ex.mode = "raise"
    for _ in range(3):
        row = await r.send(r.p)
        assert row.status == "accepted" and not row.placed
        assert row.exec_reason == "executor error: no price for BTCUSDT"
    r.ex.mode = None
    calls = len(r.ex.calls)
    refused = await r.send(r.p)
    assert not refused.placed and refused.exec_reason.startswith("paused: 3 execution errors in a row, the last:")
    assert len(r.ex.calls) == calls  # the paused entry never reached the executor
    assert (await r.send(r.p, "close", 1.0)).filled  # exits still go out
    assert (await r.send(r.q)).filled  # the other provider trades on
    assert list(r.bot.summary()["paused"]) == [r.p.pubkey]  # type: ignore[call-overload]
    assert resume_providers(r.path, r.p.pubkey) == [r.p.pubkey]
    assert (await r.send(r.p)).filled and r.bot.summary()["paused"] == {}


async def test_refusals_from_the_exchange_count_the_same(tmp_path: Path) -> None:
    r = Rig(tmp_path, max_errors=2)
    r.ex.mode = "reject"
    await r.send(r.p)
    await r.send(r.p)
    r.ex.mode = None
    assert (await r.send(r.p)).exec_reason.startswith("paused: 2 execution errors in a row, the last: rejected")


async def test_a_refusal_that_arrives_after_the_order_counts_against_its_provider(tmp_path: Path) -> None:
    r = Rig(tmp_path, max_errors=2)
    r.ex.mode = "reject-later"
    await r.send(r.q)
    await r.send(r.q)
    stop = asyncio.Event()
    poller = asyncio.create_task(r.bot._poll_loop(stop))

    async def paused() -> None:
        while r.bot.breaker.refusal(r.q.pubkey) is None:
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(paused(), 30)  # a flat harness wait: it fires only on a real hang
    finally:
        stop.set()
        await poller
    r.ex.mode = None
    assert r.bot.breaker.refusal(r.p.pubkey) is None
    row = await r.send(r.q)
    assert row.exec_reason.startswith("paused: 2 execution errors in a row, the last: rejected: insufficient")


async def test_a_fill_between_errors_keeps_the_provider_trading(tmp_path: Path) -> None:
    r = Rig(tmp_path, max_errors=2)
    for mode in ("reject", None, "reject", None, "reject"):
        r.ex.mode = mode
        await r.send(r.p)
    r.ex.mode = None
    assert (await r.send(r.p)).filled


# ------------------------------------------------------------------------------------------ property
@settings(deadline=None, max_examples=300)
@given(
    limit=st.integers(0, 4),
    steps=st.lists(
        st.tuples(st.sampled_from([P, Q]), st.sampled_from(["error", "fill", "other", "resume"]), st.integers(0, 6)),
        max_size=40,
    ),
)
def test_property_a_provider_is_paused_exactly_when_an_independent_tally_says_so(
    limit: int, steps: list[tuple[str, str, int]]
) -> None:
    """Per provider: distinct errored refs since the last fill or resume; paused once that reaches the limit."""
    with tempfile.TemporaryDirectory() as tmp:
        _tally(limit, steps, Path(tmp) / "paused.json")


def _tally(limit: int, steps: list[tuple[str, str, int]], path: Path) -> None:
    b = ErrorBreaker(limit, path)
    run: dict[str, int] = {}
    paused: dict[str, bool] = {}
    seen: set[str] = set()
    for provider, kind, n in steps:
        ref = f"{provider[0]}{n}"
        if kind == "resume":
            resume_providers(path, provider)
            if paused.get(provider):
                run[provider], paused[provider] = 0, False
        elif kind == "fill":
            fill(b, ref, provider)
            run[provider] = 0
        elif kind == "error":
            err(b, ref, provider)
            if ref not in seen:
                seen.add(ref)
                run[provider] = run.get(provider, 0) + 1
                if limit and run[provider] >= limit:
                    paused[provider] = True
        else:
            b.record(provider, ref, error=False, filled=False, reason="accepted")
        for who in (P, Q):
            assert (b.refusal(who) is not None) == paused.get(who, False), (who, steps)
