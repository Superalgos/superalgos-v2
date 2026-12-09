"""``sa profile show`` / ``set`` / ``limit``: the follower's own settings (SEP-14.1 to SEP-14.3, SEP-14.5, SEP-14.6).

The profile is ``<home>/profile.json``: plain JSON, a closed schema, no secrets. A missing file means the defaults.
"""

from __future__ import annotations

import argparse
import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from sa_cli.home import CliError, Home
from sa_engine.network.guard import DEFAULT_MAX_CHASE_SIGMA, check_max_chase_sigma
from sa_engine.network.limits import (
    DEFAULT_MAX_EXEC_ERRORS,
    ProviderLimits,
    check_daily_loss_abs,
    check_daily_loss_pct,
    check_max_exec_errors,
)
from sa_engine.protection import check_disaster_stop_pct

DEFAULT_DISASTER_STOP_PCT = 10.0
SETTINGS = {
    "disaster-stop-pct": "disaster_stop_pct",
    "max-chase-sigma": "max_chase_sigma",
    "daily-loss-pct": "daily_loss_pct",
    "daily-loss-abs": "daily_loss_abs",
    "max-exec-errors": "max_exec_errors",
}  # CLI name -> profile field
_PUBKEY = re.compile(r"^[0-9a-f]{64}$")


class FollowerProfile(BaseModel):
    """What this follower does by itself, whoever it follows. Unknown fields are refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    disaster_stop_pct: float = Field(
        default=DEFAULT_DISASTER_STOP_PCT,
        description="percent below the average entry where one stop-limit rests at the exchange; 0 = off",
    )

    max_chase_sigma: float = Field(
        default=DEFAULT_MAX_CHASE_SIGMA,
        description="refuse an entry when the price has run this many standard deviations past the signal; 0 = off",
    )

    daily_loss_pct: float = Field(
        default=0.0,
        description="stop entries for the UTC day after equity falls this percent; 0 = off",
    )

    daily_loss_abs: float = Field(
        default=0.0,
        description="stop entries for the UTC day after equity falls this much (USDT); 0 = off",
    )

    max_exec_errors: int = Field(
        default=DEFAULT_MAX_EXEC_ERRORS,
        description="pause a provider's entries after this many execution errors in a row; 0 = off",
    )

    providers: dict[str, ProviderLimits] = Field(
        default_factory=dict,
        description="spend limits per followed provider, by public key (SEP-14.1)",
    )

    @field_validator("providers")
    @classmethod
    def _pubkeys(cls, value: dict[str, ProviderLimits]) -> dict[str, ProviderLimits]:
        for key in value:
            if not _PUBKEY.match(key):
                raise ValueError(
                    f"provider {key!r} must be a 64-character lowercase hex public key"
                )
        return value

    @field_validator("daily_loss_pct")
    @classmethod
    def _daily_pct(cls, value: float) -> float:
        return check_daily_loss_pct(value)

    @field_validator("daily_loss_abs")
    @classmethod
    def _daily_abs(cls, value: float) -> float:
        return check_daily_loss_abs(value)

    @field_validator("max_exec_errors")
    @classmethod
    def _exec_errors(cls, value: int) -> int:
        return check_max_exec_errors(value)

    @field_validator("disaster_stop_pct")
    @classmethod
    def _in_range(cls, value: float) -> float:
        return check_disaster_stop_pct(value)

    @field_validator("max_chase_sigma")
    @classmethod
    def _chase_in_range(cls, value: float) -> float:
        return check_max_chase_sigma(value)


def load_profile(home: Home) -> FollowerProfile:
    path = home.profile_path
    if not path.exists():
        return FollowerProfile()
    try:
        return FollowerProfile.model_validate_json(path.read_text(encoding="utf-8"))
    except (ValidationError, OSError) as exc:
        raise CliError(
            f"{path} is not a valid follower profile ({_first_line(exc)}); fix it or delete it to use the defaults"
        ) from exc


def save_profile(home: Home, profile: FollowerProfile) -> None:
    home.root.mkdir(parents=True, exist_ok=True)
    home.profile_path.write_text(profile.model_dump_json(indent=2) + "\n", encoding="utf-8")


def _first_line(exc: Exception) -> str:
    """One line for the first problem pydantic found, without its documentation link."""
    if isinstance(exc, ValidationError) and exc.errors():
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        return f"{where}: {first['msg']}" if where else str(first["msg"])
    return str(exc).splitlines()[0] if str(exc) else type(exc).__name__


def _describe(profile: FollowerProfile, home: Home) -> list[str]:
    pct = profile.disaster_stop_pct
    source = "profile" if home.profile_path.exists() else "default"
    meaning = (
        "off: no stop rests at the exchange while you are offline"
        if pct == 0
        else f"one stop-limit rests {pct:g}% below your average entry"
    )
    sigma = profile.max_chase_sigma
    chase = (
        "off: an entry is not checked for a price that ran past the signal (the spike check stays on)"
        if sigma == 0
        else f"an entry is refused when the price ran more than {sigma:g} standard deviations past the signal"
    )
    lines = [
        f"disaster-stop-pct {pct:g} ({source}): {meaning}",
        f"max-chase-sigma {sigma:g} ({source}): {chase}",
        f"daily-loss-pct {profile.daily_loss_pct:g} ({source}): {_daily_text(profile.daily_loss_pct, '%')}",
        f"daily-loss-abs {profile.daily_loss_abs:g} ({source}): {_daily_text(profile.daily_loss_abs, ' USDT')}",
        f"max-exec-errors {profile.max_exec_errors} ({source}): {_errors_text(profile.max_exec_errors)}",
    ]
    if not profile.providers:
        return [
            *lines,
            "provider limits: none, each provider may spend all of your equity (set with `sa profile limit`)",
        ]
    return lines + [
        f"limit {key[:12]}..: {_limits_text(lim)}" for key, lim in sorted(profile.providers.items())
    ]


def _daily_text(value: float, unit: str) -> str:
    if value == 0:
        return "off"
    return f"no new entries for the rest of the UTC day once equity is {value:g}{unit} below the day's start"


def _errors_text(value: int) -> str:
    if value == 0:
        return "off: execution errors never pause a provider"
    return f"a provider's entries pause after {value} execution errors in a row, until `sa resume`"


def _limits_text(lim: ProviderLimits) -> str:
    top = "none" if lim.max_balance is None else f"{lim.max_balance:g}"
    return f"spend cap {lim.spend_cap_pct:g}% of equity, min balance {lim.min_balance:g}, max balance {top}"


def show(args: argparse.Namespace, home: Home) -> int:
    for line in _describe(load_profile(home), home):
        print(line)
    return 0


def set_value(args: argparse.Namespace, home: Home) -> int:
    field = SETTINGS.get(args.setting)
    if field is None:
        raise CliError(f"unknown setting {args.setting!r}; the settings are: {', '.join(SETTINGS)}")
    try:
        number = float(args.value)
    except ValueError:
        raise CliError(
            f"{args.setting} {args.value!r} is not a number; use a number such as 10, or 0 to turn it off"
        ) from None
    try:
        # validate what is about to be written
        profile = FollowerProfile.model_validate({**load_profile(home).model_dump(), field: number})
    except ValidationError as exc:
        raise CliError(f"{args.setting} {args.value}: {_first_line(exc)}") from None
    save_profile(home, profile)
    for line in _describe(profile, home):
        print(line)
    return 0


def set_limit(args: argparse.Namespace, home: Home) -> int:
    """Set, change or clear one provider's spend limits (SEP-14.1); options left out keep their value."""
    key = args.provider.lower()
    if not _PUBKEY.match(key):
        raise CliError(f"provider {args.provider!r} must be a 64-character hex public key")
    profile = load_profile(home)
    providers = dict(profile.providers)
    if args.clear:
        providers.pop(key, None)
    else:
        changes: dict[str, float | None] = {}
        if args.spend_cap is not None:
            changes["spend_cap_pct"] = args.spend_cap
        if args.min_balance is not None:
            changes["min_balance"] = args.min_balance
        if args.max_balance is not None:
            changes["max_balance"] = args.max_balance or None  # 0 removes the maximum
        if not changes:
            raise CliError(
                "name a limit to set: --spend-cap PCT, --min-balance N or --max-balance N (or --clear)"
            )
        current = providers.get(key, ProviderLimits())
        try:
            providers[key] = ProviderLimits.model_validate({**current.model_dump(), **changes})
        except ValidationError as exc:
            raise CliError(f"limit {key[:12]}..: {_first_line(exc)}") from None
    profile = profile.model_copy(update={"providers": providers})
    save_profile(home, profile)
    for line in _describe(profile, home):
        print(line)
    return 0
