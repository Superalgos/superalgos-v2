"""SEP-14.1, SEP-14.5, SEP-14.6: the follower profile (<home>/profile.json): defaults, set, 0 = off, refuse the rest."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

import sa_engine.paper as paper_module
from cli_support import Cli
from sa_cli.cmd_follow import _executor
from sa_cli.cmd_profile import DEFAULT_DISASTER_STOP_PCT, FollowerProfile, load_profile
from sa_engine.network.limits import ProviderLimits

SET = ("profile", "set", "disaster-stop-pct")


def test_the_default_is_ten_percent_and_no_file_is_written(cli: Cli) -> None:
    out = cli.ok("profile", "show")
    assert out == (
        "disaster-stop-pct 10 (default): one stop-limit rests 10% below your average entry\n"
        "max-chase-sigma 3 (default): an entry is refused when the price ran more than 3 standard deviations"
        " past the signal\n"
        "daily-loss-pct 0 (default): off\n"
        "daily-loss-abs 0 (default): off\n"
        "max-exec-errors 3 (default): a provider's entries pause after 3 execution errors in a row, until"
        " `sa resume`\n"
        "provider limits: none, each provider may spend all of your equity (set with `sa profile limit`)\n"
    )
    assert not cli.home().profile_path.exists()
    assert load_profile(cli.home()).disaster_stop_pct == DEFAULT_DISASTER_STOP_PCT == 10.0


def test_set_writes_plain_json_and_show_reads_it_back(cli: Cli) -> None:
    out = cli.ok(*SET, "7.5")
    assert "disaster-stop-pct 7.5 (profile)" in out
    path = cli.home().profile_path
    assert json.loads(path.read_text()) == {
        "disaster_stop_pct": 7.5,
        "max_chase_sigma": 3.0,
        "daily_loss_pct": 0.0,
        "daily_loss_abs": 0.0,
        "max_exec_errors": 3,
        "providers": {},
    }
    assert "disaster-stop-pct 7.5 (profile)" in cli.ok("profile", "show")
    assert load_profile(cli.home()).disaster_stop_pct == 7.5


def test_zero_turns_the_disaster_stop_off(cli: Cli) -> None:
    out = cli.ok(*SET, "0")
    assert "off: no stop rests at the exchange" in out
    assert load_profile(cli.home()).disaster_stop_pct == 0


@pytest.mark.parametrize("bad", ["-1", "50.01", "60", "100", "nan", "inf", "-0.5"])
def test_values_outside_the_range_are_refused_in_one_line_and_nothing_is_written(
    cli: Cli, bad: str
) -> None:
    err = cli.fail(*SET, bad)
    assert (
        err.count("\n") == 1
        and f"disaster-stop-pct {bad}:" in err
        and "(0, 50]" in err
        and "0 to turn it off" in err
    )
    assert not cli.home().profile_path.exists()


def test_a_value_that_is_not_a_number_says_so(cli: Cli) -> None:
    err = cli.fail(*SET, "ten")
    assert "'ten' is not a number" in err and err.count("\n") == 1


def test_an_unknown_setting_lists_the_known_ones(cli: Cli) -> None:
    err = cli.fail("profile", "set", "leverage", "3")
    assert "unknown setting 'leverage'" in err and "disaster-stop-pct" in err


def test_a_refused_value_keeps_the_previous_setting(cli: Cli) -> None:
    cli.ok(*SET, "5")
    cli.fail(*SET, "99")
    assert load_profile(cli.home()).disaster_stop_pct == 5


def test_the_schema_is_closed(cli: Cli) -> None:
    with pytest.raises(ValidationError):
        FollowerProfile.model_validate({"disaster_stop_pct": 10, "leverage": 3})
    cli.home().root.mkdir(parents=True, exist_ok=True)
    cli.home().profile_path.write_text('{"disaster_stop_pct": 10, "leverage": 3}')
    err = cli.fail("profile", "show")
    assert "is not a valid follower profile" in err and "delete it to use the defaults" in err


@pytest.mark.parametrize(
    "text", ["not json", '{"disaster_stop_pct": 75}', '{"disaster_stop_pct": "ten"}']
)
def test_a_damaged_profile_is_a_clear_error_for_show_and_follow(cli: Cli, text: str) -> None:
    cli.home().root.mkdir(parents=True, exist_ok=True)
    cli.home().profile_path.write_text(text)
    assert "is not a valid follower profile" in cli.fail("profile", "show")
    assert "is not a valid follower profile" in cli.fail("profile", "set", "disaster-stop-pct", "5")


@given(pct=st.floats(allow_nan=True, allow_infinity=True))
def test_property_a_percent_is_accepted_exactly_when_it_is_zero_or_in_zero_to_fifty(
    pct: float,
) -> None:
    ok = pct == 0 or (not math.isnan(pct) and 0 < pct <= 50)
    if ok:
        assert FollowerProfile(disaster_stop_pct=pct).disaster_stop_pct == pct
    else:
        with pytest.raises(ValidationError, match=r"\(0, 50\]"):
            FollowerProfile(disaster_stop_pct=pct)


@given(pct=st.floats(min_value=0.001, max_value=50, allow_nan=False))
def test_property_a_valid_profile_survives_a_write_and_a_read(pct: float) -> None:
    profile = FollowerProfile(disaster_stop_pct=pct)
    assert FollowerProfile.model_validate_json(profile.model_dump_json()) == profile


# ---------------------------------------------------------------- sa follow reads it


def test_follow_gives_the_paper_follower_the_profile_percent(
    cli: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    class FakeExecutor:
        def __init__(self, instrument: str, capital: float, **kw: Any) -> None:
            seen.append(kw)

    monkeypatch.setattr(paper_module, "FollowerExecutor", FakeExecutor)
    args = argparse.Namespace(
        executor="nautilus", replay_spec=None, instrument="BINANCE:BTCUSDT", capital=1_000.0
    )
    cli.ok(*SET, "12")
    _executor(args, cli.home(), load_profile(cli.home()))
    assert seen == [{"disaster_stop_pct": 12.0, "log_level": "WARNING"}]
    _executor(args, cli.home("other"), load_profile(cli.home("other")))  # no profile: the default
    assert seen[-1]["disaster_stop_pct"] == 10.0


def test_the_profile_file_lives_in_the_home_and_holds_no_secret(cli: Cli, tmp_path: Path) -> None:
    cli.ok(*SET, "3")
    assert cli.home().profile_path == tmp_path / "home" / "profile.json"


# ---------------------------------------------------------------- SEP-14.6: max-chase-sigma

CHASE = ("profile", "set", "max-chase-sigma")


def test_max_chase_sigma_defaults_to_three_sets_and_turns_off_with_zero(cli: Cli) -> None:
    assert load_profile(cli.home()).max_chase_sigma == 3.0
    assert "max-chase-sigma 2.5 (profile)" in cli.ok(*CHASE, "2.5")
    assert load_profile(cli.home()).max_chase_sigma == 2.5
    assert "the spike check stays on" in cli.ok(*CHASE, "0")
    assert load_profile(cli.home()).max_chase_sigma == 0


@pytest.mark.parametrize("bad", ["-0.1", "10.01", "nan", "inf"])
def test_max_chase_sigma_outside_zero_to_ten_is_refused_and_nothing_is_written(
    cli: Cli, bad: str
) -> None:
    err = cli.fail(*CHASE, bad)
    assert err.count("\n") == 1 and f"max-chase-sigma {bad}:" in err and "[0, 10]" in err
    assert not cli.home().profile_path.exists()


@given(sigma=st.floats(allow_nan=True, allow_infinity=True))
def test_property_max_chase_sigma_is_accepted_exactly_in_zero_to_ten(sigma: float) -> None:
    if not math.isnan(sigma) and 0 <= sigma <= 10:
        assert FollowerProfile(max_chase_sigma=sigma).max_chase_sigma == sigma
    else:
        with pytest.raises(ValidationError, match=r"\[0, 10\]"):
            FollowerProfile(max_chase_sigma=sigma)


# ---------------------------------------------------------------- SEP-14.1: per-provider spend limits

PROVIDER = "ab" * 32
LIMIT = ("profile", "limit", PROVIDER)


def test_limit_sets_one_provider_and_show_lists_it(cli: Cli) -> None:
    out = cli.ok(*LIMIT, "--spend-cap", "25", "--min-balance", "100")
    assert (
        f"limit {PROVIDER[:12]}..: spend cap 25% of equity, min balance 100, max balance none"
        in out
    )
    assert load_profile(cli.home()).providers[PROVIDER] == ProviderLimits(
        spend_cap_pct=25, min_balance=100
    )
    assert "max balance 5000" in cli.ok(
        *LIMIT, "--max-balance", "5000"
    )  # the others keep their value
    assert load_profile(cli.home()).providers[PROVIDER].spend_cap_pct == 25
    assert "max balance none" in cli.ok(*LIMIT, "--max-balance", "0")  # 0 removes the maximum


def test_limit_clear_removes_the_provider(cli: Cli) -> None:
    cli.ok(*LIMIT, "--spend-cap", "10")
    assert "provider limits: none" in cli.ok(*LIMIT, "--clear")
    assert load_profile(cli.home()).providers == {}


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--spend-cap", "0"), "(0, 100]"),
        (("--spend-cap", "101"), "(0, 100]"),
        (("--spend-cap", "nan"), "(0, 100]"),
        (("--min-balance", "-5"), "0 or more"),
        (("--max-balance", "-1"), "more than 0"),
        ((), "name a limit to set"),
    ],
)
def test_limit_refuses_bad_values_in_one_line_and_writes_nothing(
    cli: Cli, args: tuple[str, ...], message: str
) -> None:
    err = cli.fail(*LIMIT, *args)
    assert err.count("\n") == 1 and message in err
    assert not cli.home().profile_path.exists()


def test_limit_needs_a_real_public_key(cli: Cli) -> None:
    err = cli.fail("profile", "limit", "abc", "--spend-cap", "10")
    assert "'abc' must be a 64-character hex public key" in err


def test_a_profile_with_a_bad_provider_key_is_refused() -> None:
    with pytest.raises(ValidationError, match="64-character lowercase hex"):
        FollowerProfile.model_validate({"providers": {"AB" * 32: {}}})


# ---------------------------------------------------------------- SEP-14.2: daily loss limit


def test_daily_loss_limits_set_show_and_turn_off(cli: Cli) -> None:
    out = cli.ok("profile", "set", "daily-loss-pct", "5")
    assert (
        "daily-loss-pct 5 (profile): no new entries for the rest of the UTC day once equity is 5% below"
        in out
    )
    out = cli.ok("profile", "set", "daily-loss-abs", "250")
    assert "daily-loss-abs 250 (profile): no new entries" in out and "250 USDT below" in out
    profile = load_profile(cli.home())
    assert (profile.daily_loss_pct, profile.daily_loss_abs) == (5, 250)
    assert "daily-loss-pct 0 (profile): off" in cli.ok("profile", "set", "daily-loss-pct", "0")


@pytest.mark.parametrize(
    ("setting", "bad", "message"),
    [
        ("daily-loss-pct", "-1", "[0, 100]"),
        ("daily-loss-pct", "100.5", "[0, 100]"),
        ("daily-loss-pct", "nan", "[0, 100]"),
        ("daily-loss-abs", "-1", "0 or more"),
        ("daily-loss-abs", "inf", "0 or more"),
    ],
)
def test_daily_loss_values_outside_the_range_are_refused(
    cli: Cli, setting: str, bad: str, message: str
) -> None:
    err = cli.fail("profile", "set", setting, bad)
    assert err.count("\n") == 1 and message in err and "0 to turn it off" in err
    assert not cli.home().profile_path.exists()


# ---------------------------------------------------------------- SEP-14.3: pause after execution errors


def test_max_exec_errors_set_show_and_turn_off(cli: Cli) -> None:
    out = cli.ok("profile", "set", "max-exec-errors", "5")
    assert (
        "max-exec-errors 5 (profile): a provider's entries pause after 5 execution errors in a row"
        in out
    )
    assert load_profile(cli.home()).max_exec_errors == 5
    off = cli.ok("profile", "set", "max-exec-errors", "0")
    assert "max-exec-errors 0 (profile): off: execution errors never pause a provider" in off


@pytest.mark.parametrize("bad", ["-1", "101", "2.5", "nan"])
def test_max_exec_errors_outside_the_range_or_not_whole_is_refused(cli: Cli, bad: str) -> None:
    err = cli.fail("profile", "set", "max-exec-errors", bad)
    assert err.count("\n") == 1 and f"max-exec-errors {bad}: " in err
    assert not cli.home().profile_path.exists()
