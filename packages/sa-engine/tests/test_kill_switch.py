"""SEP-14.4: the kill switch cancels the follower's open orders and stops all following, and stays on across a
restart. The disaster stop (SEP-14.5) stays resting unless the kill asks to cancel it too."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import pytest
from sa_core.signals import build_signal_event

from sa_engine.network.executor import KILL_TIMEOUT_S, KillReport, SimulatedPaperExecutor
from sa_engine.network.follower import FollowerBot
from sa_engine.network.kill import KillState, KillSwitch
from sa_engine.network.ledger import Ledger
from tests.net_helpers import Identity
from tests.stop_rig import Action, Rig, intent, path, run_rig, send
from tests.test_daily_loss import DAY0, TF_S, Clock, priced, sig

ENTRY = intent()
RESTING_BUY = intent(order_type="limit", limit_price=40_000.0)  # far below the price: it rests
STOP = intent(side="sell", action="close", order_type="stop", stop_price=45_000.0, size_fraction=1.0)
HELD = path((50_000, 12))


# ------------------------------------------------------------------------------------------ the switch
def test_the_switch_is_off_until_set_and_keeps_what_the_follower_did(tmp_path: Path) -> None:
    switch = KillSwitch(tmp_path / "follower" / "kill.json")
    assert switch.state() is None and switch.clear() is False
    switch.engage(by="cli", cancel_disaster_stop=True, now_ms=5)
    assert switch.state() == KillState(at_ms=5, by="cli", cancel_disaster_stop=True)
    switch.handled("cancelled 2 open order(s)", 9)
    state = KillSwitch(switch.path).state()  # a restart reads the same file
    assert state is not None and (state.handled_ms, state.outcome) == (9, "cancelled 2 open order(s)")
    assert switch.clear() is True and switch.state() is None


def test_a_damaged_switch_file_is_one_line_that_says_how_to_recover(tmp_path: Path) -> None:
    path_ = tmp_path / "kill.json"
    path_.write_text('{"at_ms": "soon"')
    with pytest.raises(ValueError, match="is damaged") as caught:
        KillSwitch(path_).state()
    assert "\n" not in str(caught.value) and "`sa kill --clear`" in str(caught.value)


def test_the_report_says_when_the_exchange_did_not_confirm() -> None:
    assert KillReport(2, "kept", True).text() == "cancelled 2 open order(s) (confirmed); disaster stop: kept"
    assert f"NOT all confirmed within {KILL_TIMEOUT_S:g} s" in KillReport(1, "none", False).text()


async def test_the_simulated_account_cancels_its_working_orders() -> None:
    ex = SimulatedPaperExecutor("BINANCE:BTCUSDT", 10_000.0, priced([(DAY0, 50_000.0)]), fee_rate=Decimal(0))
    await ex.execute("a", RESTING_BUY, DAY0)
    await ex.execute("b", intent(order_type="limit", limit_price=41_000.0), DAY0)
    assert await ex.kill(False) == KillReport(2, "none", True)
    assert ex.working == [] and ex.account(DAY0).reserved == 0


# ------------------------------------------------------------------------------------------ on the exchange
def kill(keep: bool, out: list[tuple[int, str]]) -> Action:
    def go(s: Rig) -> None:
        out.append(s.kill(cancel_disaster_stop=not keep))

    return go


def test_a_kill_cancels_every_order_but_keeps_the_disaster_stop() -> None:
    did: list[tuple[int, str]] = []
    r = run_rig(
        {3: [send(ENTRY, "entry")], 4: [send(STOP, "stop")], 5: [send(RESTING_BUY, "buy")], 7: [kill(True, did)]},
        HELD,
        pct=10,
    )
    assert did == [(2, "kept")]  # the resting buy and the emulated stop
    assert r.kill_settled.is_set()
    assert r.end_resting == 1 and r.end_working == 1  # only the disaster stop is left, at the exchange
    assert r.end_position > 0  # the kill cancels orders; it does not sell
    assert not r.by_ref("stop")[-1].filled


def test_a_kill_that_cancels_the_disaster_stop_leaves_nothing_and_never_places_a_new_one() -> None:
    did: list[tuple[int, str]] = []
    r = run_rig({3: [send(ENTRY, "entry")], 5: [send(RESTING_BUY, "buy")], 7: [kill(False, did)]}, HELD, pct=10)
    assert did == [(2, "cancelled")]
    assert r.kill_settled.is_set()
    assert r.end_working == 0 and r.end_resting == 0 and r.end_position > 0
    assert r.disaster_stops()[-1].state == "cancelled"


def test_nothing_is_sent_after_a_kill() -> None:
    did: list[tuple[int, str]] = []
    r = run_rig({3: [kill(True, did)], 4: [send(ENTRY, "late")]}, HELD, pct=10)
    assert did == [(0, "none")] and r.kill_settled.is_set()
    (late,) = r.by_ref("late")
    assert not late.placed and late.reason == "the kill switch is on; nothing is sent"
    assert r.end_position == 0 and r.end_working == 0


def test_a_close_waiting_for_its_entry_is_dropped_by_the_kill() -> None:
    did: list[tuple[int, str]] = []
    resting_entry = intent(order_type="limit", limit_price=40_000.0)
    r = run_rig({3: [send(resting_entry, "entry"), send(STOP, "stop"), kill(True, did)]}, HELD, pct=10)
    (dropped,) = r.by_ref("stop")
    assert not dropped.placed and "kill switch" in dropped.reason and not dropped.error
    assert r.kill_settled.is_set() and r.end_working == 0


# ------------------------------------------------------------------------------------------ through the bot
def bot_with(tmp_path: Path, ex: SimulatedPaperExecutor, clock: Clock) -> tuple[FollowerBot, Identity, KillSwitch]:
    p, me = Identity(), Identity()
    switch = KillSwitch(tmp_path / "kill.json")
    bot = FollowerBot(
        device=me.device, delegation=me.delegation, relay_url="ws://127.0.0.1:1", providers=[p.pubkey], executor=ex,
        ledger=Ledger(tmp_path / "l.sqlite"), guard=None, kill=switch, rules={p.pubkey: p.rules(timeframe=TF_S)},
        clock=clock, reorder_wait_s=0.0, max_age_s=1e12, poll_s=0.01,
    )  # fmt: skip
    return bot, p, switch


async def test_the_bot_cancels_and_stops_at_its_next_poll_and_sends_nothing_after(tmp_path: Path) -> None:
    ex = SimulatedPaperExecutor("BINANCE:BTCUSDT", 10_000.0, priced([(DAY0, 50_000.0)]), fee_rate=Decimal(0))
    clock = Clock(DAY0 + 60_000)
    bot, p, switch = bot_with(tmp_path, ex, clock)
    ev1 = build_signal_event(p.device, sig(1, None, clock.ms, "open", 0.1), p.delegation)
    assert (await bot.ingest(ev1)).filled  # type: ignore[union-attr]
    await ex.execute("resting", RESTING_BUY, clock.ms)
    switch.engage(by="dashboard", cancel_disaster_stop=False, now_ms=clock.ms)
    stop = asyncio.Event()
    await asyncio.wait_for(bot._poll_loop(stop), 30)  # returns once the kill is done
    assert stop.is_set() and ex.working == []
    assert bot.summary()["killed"] == "cancelled 1 open order(s) (confirmed); disaster stop: none"
    state = switch.state()
    assert state is not None and state.handled_ms == clock.ms and state.outcome == bot.killed
    clock.ms += 60_000
    ev2 = build_signal_event(p.device, sig(2, ev1.id, clock.ms, "close", 1.0), p.delegation)
    row = await bot.ingest(ev2)
    assert row is not None and row.status == "accepted" and not row.placed  # the chain moves on, nothing is sent
    assert row.exec_reason == "kill switch: following is stopped"
    assert ex.qty > 0  # the close never reached the account


async def test_a_damaged_switch_file_stops_following_too(tmp_path: Path) -> None:
    ex = SimulatedPaperExecutor("BINANCE:BTCUSDT", 10_000.0, priced([(DAY0, 50_000.0)]), fee_rate=Decimal(0))
    clock = Clock(DAY0 + 60_000)
    bot, p, switch = bot_with(tmp_path, ex, clock)
    switch.path.write_text("{")
    row = await bot.ingest(build_signal_event(p.device, sig(1, None, clock.ms, "open", 0.1), p.delegation))
    assert row is not None and row.exec_reason == "kill switch: following is stopped" and ex.qty == 0
