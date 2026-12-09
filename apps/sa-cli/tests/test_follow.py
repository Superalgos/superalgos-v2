"""sa follow: signal files (off-grid), relay mode against an in-process relay, error messages."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cli_support import Cli, ThreadedRelay
from sa_cli import cmd_follow
from sa_cli.main import main
from sa_core.models import Signal
from sa_core.power import DEFAULT_TIERS, ruleset_event, sign_ruleset
from sa_core.signals import build_signal_event
from sa_core.trackrecord import Candle
from sa_engine.network.kill import KILL_FILE, KillState
from sa_engine.network.ledger import Ledger
from sa_engine.network.limits import (
    DAILY_LOSS_FILE,
    PAUSED_FILE,
    DailyLossState,
    PausedState,
    ProviderErrors,
)
from sa_engine.network.replay import ReplaySpec


def candles(spec: ReplaySpec) -> list[Candle]:
    """Flat 1m candles on the market clock, from a day before the replay starts (the entry guard's bars, SEP-14.6)
    to ten minutes into it. The spec runs at speed 1 from now, so now is the replay's start."""
    start = spec.clock.hist0_ms
    return [
        Candle(
            open_time_ms=t,
            open=Decimal(50_000),
            high=Decimal(50_100),
            low=Decimal(49_900),
            close=Decimal(50_000),
        )
        for t in range(start - 86_400_000, start + 600_000, 60_000)
    ]


@pytest.fixture
def spec_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "replay.json"
    ReplaySpec(
        instrument="BINANCE:BTCUSDT",
        start="2026-09-01",
        end="2026-09-02",
        speed=1,
        wall0_ms=int(time.time() * 1000),
    ).save(path)
    monkeypatch.setattr(cmd_follow, "load_replay_history", lambda spec, **kw: candles(spec))
    return path


def provider_signal(demo: Cli, seq: int = 1, prev: str | None = None, **kw: Any) -> tuple[str, str]:
    """A signal event signed by this home's keys (the home doubles as provider), as JSON."""
    h = demo.home()
    device, delegation = h.load_device(), h.load_delegation(h.load_device())
    base: dict[str, Any] = {
        "strategy_id": "s", "seq": seq, "prev": prev, "instrument": "BINANCE:BTCUSDT", "side": "buy", "action": "open",
        "size_fraction": 0.5, "order_type": "market", "timeframe": 3600, "created_ms": int(time.time() * 1000),
    }  # fmt: skip
    merged = {**base, **kw}
    merged.setdefault("bar_open_ms", merged["created_ms"] - merged["timeframe"] * 1000)
    ev = build_signal_event(device, Signal.model_validate(merged), delegation)
    return ev.model_dump_json(), device.pubkey_hex


def test_a_signal_file_is_verified_and_executed(demo: Cli, spec_file: Path, tmp_path: Path) -> None:
    text, provider = provider_signal(demo)
    file = tmp_path / "signal.json"
    file.write_text(text)
    out = demo.ok(
        "follow",
        "--signal-file",
        file,
        "--provider",
        provider,
        "--replay-spec",
        spec_file,
        "--ledger",
        tmp_path / "l.sqlite",
    )
    assert "seq 1: accepted, 0.1 @" in out
    row = Ledger(tmp_path / "l.sqlite").rows()[0]
    assert row.source == "file" and row.filled and row.qty == "0.1"


def test_follow_applies_the_profile_spend_limits(
    demo: Cli, spec_file: Path, tmp_path: Path
) -> None:
    """SEP-14.1 end to end: a provider limited to 20% of equity sends a 50% entry; it is accepted, not placed."""
    text, provider = provider_signal(demo)
    demo.ok("profile", "limit", provider, "--spend-cap", "20")
    file = tmp_path / "signal.json"
    file.write_text(text)
    out = demo.ok(
        "follow", "--signal-file", file, "--provider", provider, "--replay-spec", spec_file,
        "--ledger", tmp_path / "l.sqlite",
    )  # fmt: skip
    assert "seq 1: accepted, not placed: spend limit: spend cap: this provider would have" in out
    row = Ledger(tmp_path / "l.sqlite").rows()[0]
    assert row.status == "accepted" and not row.placed and "cap 20% of equity" in row.exec_reason


def test_tampered_or_foreign_signal_files_are_rejected_with_exit_1(
    demo: Cli, spec_file: Path, tmp_path: Path
) -> None:
    text, provider = provider_signal(demo)
    bad = tmp_path / "bad.json"
    bad.write_text(text.replace("0.5", "0.9"))
    code, out, _ = demo.run(
        "follow",
        "--signal-file",
        bad,
        "--provider",
        provider,
        "--replay-spec",
        spec_file,
        "--ledger",
        tmp_path / "l.sqlite",
    )
    assert code == 1 and "rejected: verification failed" in out
    foreign = tmp_path / "foreign.json"
    foreign.write_text(text)
    err = demo.fail(
        "follow",
        "--signal-file",
        foreign,
        "--provider",
        "ab" * 32,
        "--replay-spec",
        spec_file,
        "--ledger",
        tmp_path / "l2.sqlite",
    )
    assert "pinned provider" in err
    junk = tmp_path / "junk.json"
    junk.write_text("hello")
    assert "not a Nostr event" in demo.fail(
        "follow",
        "--signal-file",
        junk,
        "--replay-spec",
        spec_file,
        "--ledger",
        tmp_path / "l3.sqlite",
    )
    assert "cannot read signal file" in demo.fail(
        "follow",
        "--signal-file",
        tmp_path / "none.json",
        "--replay-spec",
        spec_file,
        "--ledger",
        tmp_path / "l4.sqlite",
    )


def test_a_rule_set_file_enforces_the_timeframe(demo: Cli, spec_file: Path, tmp_path: Path) -> None:
    text, provider = provider_signal(demo)
    h = demo.home()
    rules = sign_ruleset(h.load_sa(), provider, 900, tiers=DEFAULT_TIERS)
    rfile = tmp_path / "rules.json"
    rfile.write_text(rules.model_dump_json())
    file = tmp_path / "signal.json"
    file.write_text(text)
    code, out, _ = demo.run(
        "follow",
        "--signal-file",
        file,
        "--ruleset",
        rfile,
        "--replay-spec",
        spec_file,
        "--ledger",
        tmp_path / "l.sqlite",
    )
    assert code == 1 and "timeframe" in out
    rfile.write_text("nope")
    assert "cannot read the rule set" in demo.fail(
        "follow",
        "--signal-file",
        file,
        "--ruleset",
        rfile,
        "--replay-spec",
        spec_file,
        "--ledger",
        tmp_path / "l2.sqlite",
    )


def test_follow_needs_somebody_to_follow_and_a_relay(demo: Cli, spec_file: Path) -> None:
    assert "name at least one provider" in demo.fail("follow", "--replay-spec", spec_file)
    assert "--relay URL is required" in demo.fail(
        "follow", "--provider", "ab" * 32, "--replay-spec", spec_file
    )
    assert "64-character hex" in demo.fail(
        "follow", "--provider", "xyz", "--relay", "ws://x", "--replay-spec", spec_file
    )
    assert "needs --replay-spec" in demo.fail(
        "follow", "--provider", "ab" * 32, "--relay", "ws://x", "--executor", "sim"
    )


def test_follow_over_the_relay_executes_and_keeps_a_ledger(
    demo: Cli, spec_file: Path, relay: ThreadedRelay, tmp_path: Path
) -> None:
    h = demo.home()
    device, delegation = h.load_device(), h.load_delegation(h.load_device())
    sa = h.load_sa()
    relay.inject(
        ruleset_event(
            device, sign_ruleset(sa, device.pubkey_hex, 3600, tiers=DEFAULT_TIERS), delegation
        )
    )
    ready = tmp_path / "ready"

    def publish_later() -> None:
        deadline = time.time() + 10
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.05)
        text, _ = provider_signal(demo)
        relay.inject(
            build_signal_event(
                device, Signal.model_validate_json(json.loads(text)["content"]), delegation
            )
        )

    t = threading.Thread(target=publish_later)
    t.start()
    out = demo.ok("follow", "--relay", relay.url, "--provider", device.pubkey_hex, "--replay-spec", spec_file, "--ledger", tmp_path / "l.sqlite",
                  "--ready-file", ready, "--duration", "3", "--reorder-wait", "0")  # fmt: skip
    t.join()
    assert (
        "ready: following 1 provider(s)" in out and '"accepted": 1' in out and '"filled": 1' in out
    )
    assert Ledger(tmp_path / "l.sqlite").rows()[0].status == "accepted"


def test_follow_reports_a_provider_without_a_rule_set(
    demo: Cli, spec_file: Path, relay: ThreadedRelay, tmp_path: Path
) -> None:
    err = demo.fail(
        "follow",
        "--relay",
        relay.url,
        "--provider",
        "ab" * 32,
        "--replay-spec",
        spec_file,
        "--ledger",
        tmp_path / "l.sqlite",
        "--duration",
        "2",
    )
    assert "has no rule set" in err


def test_the_home_can_be_missing_its_delegation(cli: Cli) -> None:
    cli.ok("keys", "init")
    assert "no delegation" in cli.fail("follow", "--provider", "ab" * 32, "--relay", "ws://x")


# ---------------------------------------------------------------- SEP-14.2: daily loss limit


def _stopped_today(demo: Cli) -> Path:
    path = demo.home().root / "follower" / DAILY_LOSS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    today = datetime.now(UTC).date().isoformat()
    state = DailyLossState(
        day=today, open_equity=10_000.0, stopped="lost 600.00 since today, limit 500.00"
    )
    path.write_text(state.model_dump_json())
    return path


def test_follow_opens_nothing_while_the_day_is_stopped_and_resume_lifts_it(
    demo: Cli, spec_file: Path, tmp_path: Path
) -> None:
    demo.ok("profile", "set", "daily-loss-pct", "5")
    path = _stopped_today(demo)
    text, provider = provider_signal(demo)
    file = tmp_path / "signal.json"
    file.write_text(text)
    args = ("follow", "--signal-file", file, "--provider", provider, "--replay-spec", spec_file)
    out = demo.ok(*args, "--ledger", tmp_path / "a.sqlite")
    assert "seq 1: accepted, not placed: daily loss limit: lost 600.00 since today" in out
    assert demo.ok("resume") == "resumed: the day's loss is counted again from now\n"
    assert DailyLossState.model_validate_json(path.read_text()).rebase
    out = demo.ok(*args, "--ledger", tmp_path / "b.sqlite")
    assert "seq 1: accepted, 0.1 @" in out  # counted again from the account's equity now


def test_resume_with_nothing_stopped_says_so(demo: Cli) -> None:
    assert demo.ok("resume") == "nothing to resume: entries are not stopped\n"


def test_a_damaged_daily_loss_file_is_one_line_for_follow_and_resume(
    demo: Cli, spec_file: Path, tmp_path: Path
) -> None:
    demo.ok("profile", "set", "daily-loss-abs", "100")
    path = demo.home().root / "follower" / DAILY_LOSS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    for err in (
        demo.fail("resume"),
        demo.fail("follow", "--signal-file", tmp_path / "x.json", "--replay-spec", spec_file),
    ):
        assert err.count("\n") == 1 and "is damaged" in err and "delete it" in err


# ---------------------------------------------------------------- SEP-14.3: pause after execution errors


def _paused(demo: Cli, provider: str) -> Path:
    path = demo.home().root / "follower" / PAUSED_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    why = f"3 execution errors in a row, the last: rejected; entries resume after `sa resume {provider}`"
    path.write_text(
        PausedState(providers={provider: ProviderErrors(in_a_row=3, paused=why)}).model_dump_json()
    )
    return path


def test_follow_opens_nothing_for_a_paused_provider_until_resume_names_it(
    demo: Cli, spec_file: Path, tmp_path: Path
) -> None:
    text, provider = provider_signal(demo)
    path = _paused(demo, provider)
    file = tmp_path / "signal.json"
    file.write_text(text)
    args = ("follow", "--signal-file", file, "--provider", provider, "--replay-spec", spec_file)
    out = demo.ok(*args, "--ledger", tmp_path / "a.sqlite")
    assert "seq 1: accepted, not placed: paused: 3 execution errors in a row" in out
    assert (
        demo.ok("resume", "cd" * 32) == "nothing to resume: entries are not stopped\n"
    )  # another provider
    assert demo.ok("resume", provider.upper()) == (
        f"resumed provider {provider[:12]}..: its execution errors are counted again from zero\n"
    )
    assert PausedState.model_validate_json(path.read_text()).providers[provider] == ProviderErrors()
    assert "seq 1: accepted, 0.1 @" in demo.ok(*args, "--ledger", tmp_path / "b.sqlite")


def test_resume_without_a_provider_lifts_the_day_and_every_pause(demo: Cli) -> None:
    demo.ok("profile", "set", "daily-loss-pct", "5")
    _stopped_today(demo)
    _paused(demo, "ab" * 32)
    assert demo.ok("resume").splitlines() == [
        "resumed: the day's loss is counted again from now",
        "resumed provider abababababab..: its execution errors are counted again from zero",
    ]


def test_a_damaged_pause_file_is_one_line_for_follow_and_resume(
    demo: Cli, spec_file: Path, tmp_path: Path
) -> None:
    path = demo.home().root / "follower" / PAUSED_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[1, 2")
    for err in (
        demo.fail("resume"),
        demo.fail("follow", "--signal-file", tmp_path / "x.json", "--replay-spec", spec_file),
    ):
        assert (
            err.count("\n") == 1 and "is damaged" in err and "delete it to clear every pause" in err
        )


# ---------------------------------------------------------------- SEP-14.4: kill switch


def test_kill_stops_the_running_follower_and_it_comes_back_stopped(
    demo: Cli, spec_file: Path, relay: ThreadedRelay, tmp_path: Path
) -> None:
    h = demo.home()
    device, delegation = h.load_device(), h.load_delegation(h.load_device())
    relay.inject(
        ruleset_event(
            device,
            sign_ruleset(h.load_sa(), device.pubkey_hex, 3600, tiers=DEFAULT_TIERS),
            delegation,
        )
    )
    ready = tmp_path / "ready"
    args = ["follow", "--relay", relay.url, "--provider", device.pubkey_hex, "--replay-spec", spec_file,
            "--ledger", tmp_path / "l.sqlite", "--reorder-wait", "0"]  # fmt: skip
    codes: list[int] = []
    t = threading.Thread(
        target=lambda: codes.append(
            main([str(a) for a in [*args, "--ready-file", ready, "--duration", "60"]], home=h)
        )
    )
    t.start()
    deadline = time.time() + 30
    while not ready.exists() and time.time() < deadline:
        time.sleep(0.05)
    started = time.time()
    out = demo.ok("kill", "--wait", "30")
    t.join(30)
    out += demo.capsys.readouterr().out
    assert (
        codes == [0] and time.time() - started < 30
    )  # stopped by the switch, long before --duration
    assert "disaster stop: kept resting at the exchange" in out
    assert "the running follower cancelled 0 open order(s) (confirmed); disaster stop: none" in out
    assert '"killed": "cancelled 0 open order(s) (confirmed); disaster stop: none"' in out
    err = demo.fail(*args, "--duration", "1")  # a restart comes back stopped
    assert "the kill switch is on" in err and "from the cli" in err and "`sa kill --clear`" in err
    assert demo.ok("kill", "--clear") == "kill switch off: `sa follow` may start again\n"
    assert "ready: following 1 provider(s)" in demo.ok(*args, "--duration", "1")


def test_kill_with_no_follower_running_says_so_and_keeps_the_switch_on(
    demo: Cli, spec_file: Path, tmp_path: Path
) -> None:
    out = demo.ok("kill", "--cancel-disaster-stop", "--wait", "0")
    assert (
        "disaster stop: cancelled too" in out and "no running follower answered within 0 s" in out
    )
    state = KillState.model_validate_json((demo.home().root / "follower" / KILL_FILE).read_text())
    assert state.cancel_disaster_stop and state.by == "cli" and state.handled_ms is None
    err = demo.fail("follow", "--signal-file", tmp_path / "x.json", "--replay-spec", spec_file)
    assert "the kill switch is on" in err
    assert (
        demo.ok("kill", "--clear") and demo.ok("kill", "--clear") == "the kill switch was not on\n"
    )


def test_a_damaged_kill_file_keeps_follow_stopped_with_one_line(
    demo: Cli, spec_file: Path, tmp_path: Path
) -> None:
    path = demo.home().root / "follower" / KILL_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{")
    err = demo.fail("follow", "--signal-file", tmp_path / "x.json", "--replay-spec", spec_file)
    assert err.count("\n") == 1 and "is damaged" in err and "`sa kill --clear`" in err
    assert demo.ok("kill", "--clear").startswith("kill switch off")
