"""A follower's risk limits: per-provider spend limits (SEP-14.1), the daily loss limit (SEP-14.2) and the pause
after execution errors (SEP-14.3).

For each followed provider the follower may set:

* a spend cap: what that provider's entries have open may not exceed this percent of equity;
* a minimum balance: an entry may not leave the account's quote cash (USDT) below this amount;
* a maximum balance: an entry may not push the value of the position above this amount.

Buy orders still resting count as spent: their cost leaves the cash and joins the position.

Only entries (open, adjust-buy) are checked; exits are never refused (SEP-14.8). An entry's cost is
``size_fraction x equity``, the sizing contract every executor follows, before fees.

A provider's exposure is the cost of the entries it had placed. A close or adjust-sell, from any provider, sells
that fraction of the one position all providers share, so it shrinks every provider's exposure by the same
fraction. Exposure starts at zero with each run: a position left open by an earlier run counts against no
provider's cap, but still against the minimum and maximum balance, which read the account itself.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, field_validator

from sa_engine.intent import OrderIntent
from sa_engine.sizing import uses_capital_basis


class ProviderLimits(BaseModel):
    """One provider's limits. The defaults limit nothing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    spend_cap_pct: float = 100.0
    min_balance: float = 0.0
    max_balance: float | None = None  # None = no maximum

    @field_validator("spend_cap_pct")
    @classmethod
    def _cap(cls, value: float) -> float:
        if not 0 < value <= 100:  # NaN fails every comparison, so it lands here too
            raise ValueError(f"the spend cap must be a percent in (0, 100], got {value}")
        return value

    @field_validator("min_balance")
    @classmethod
    def _min(cls, value: float) -> float:
        if not 0 <= value < math.inf:
            raise ValueError(f"the minimum balance must be 0 or more, got {value}")
        return value

    @field_validator("max_balance")
    @classmethod
    def _max(cls, value: float | None) -> float | None:
        if value is not None and not 0 < value < math.inf:
            raise ValueError(f"the maximum balance must be more than 0, got {value}")
        return value


@dataclass(frozen=True)
class Account:
    """What the account holds now, in the quote currency."""

    equity: float
    position_value: float  # the position marked at the last price
    reserved: float = 0.0  # cost of buy orders resting, not filled yet

    @property
    def cash(self) -> float:
        """Quote cash an entry can still spend: what is neither in the position nor promised to a resting buy."""
        return self.equity - self.position_value - self.reserved


class SpendBook:
    """Decides whether a provider's entry fits its limits, and keeps each provider's exposure."""

    def __init__(self, limits: Mapping[str, ProviderLimits]) -> None:
        self.limits = dict(limits)
        self.exposure: dict[str, float] = {}

    def refusal(self, provider: str, intent: OrderIntent, account: Account | None) -> str | None:
        """Which limit the entry would breach, with the value and the limit; None when it fits or is an exit."""
        limits = self.limits.get(provider)
        if limits is None or not uses_capital_basis(intent):
            return None
        if account is None or account.equity <= 0:
            return "account balance not known yet"  # fail closed: a limit we cannot check is not met
        cost = intent.size_fraction * account.equity
        open_ = self.exposure.get(provider, 0.0) + cost
        cap = limits.spend_cap_pct / 100 * account.equity
        if open_ > cap:
            pct = limits.spend_cap_pct
            return f"spend cap: this provider would have {open_:.2f} open, cap {pct:g}% of equity = {cap:.2f}"
        cash = account.cash - cost
        if cash < limits.min_balance:
            return f"min balance: cash would fall to {cash:.2f}, minimum {limits.min_balance:g}"
        position = account.position_value + account.reserved + cost
        if limits.max_balance is not None and position > limits.max_balance:
            return f"max balance: the position would reach {position:.2f}, maximum {limits.max_balance:g}"
        return None

    def placed(self, provider: str, intent: OrderIntent, account: Account | None) -> None:
        """Record an order the executor took: an entry adds its cost, an exit shrinks every provider's exposure."""
        if uses_capital_basis(intent):
            if account is not None:
                self.exposure[provider] = self.exposure.get(provider, 0.0) + intent.size_fraction * account.equity
            return
        keep = 1.0 - intent.size_fraction  # size_fraction is in (0, 1]
        self.exposure = {p: v * keep for p, v in self.exposure.items()}


# ------------------------------------------------------------------------------------------ SEP-14.2: daily loss
DAILY_LOSS_FILE = "daily-loss.json"


class DailyLossState(BaseModel):
    """What the follower remembers about the current UTC day, so a restart keeps the stop."""

    model_config = ConfigDict(extra="forbid")

    day: str  # YYYY-MM-DD, UTC
    open_equity: float  # equity at the first check of the day (or at the last resume)
    stopped: str | None = None  # why entries stopped, while they are stopped
    rebase: bool = False  # set by a manual resume: the next check starts the day's count again


def check_daily_loss_pct(value: float) -> float:
    if not 0 <= value <= 100:  # NaN fails every comparison
        raise ValueError(f"daily-loss-pct must be in [0, 100], got {value}; use 0 to turn it off")
    return value


def check_daily_loss_abs(value: float) -> float:
    if not 0 <= value < math.inf:
        raise ValueError(f"daily-loss-abs must be 0 or more, got {value}; use 0 to turn it off")
    return value


class DailyLoss:
    """Stops new entries for the rest of the UTC day once equity has fallen ``pct`` percent or ``abs_`` (quote
    currency) below where the day started, whichever comes first. Open positions count: equity is marked at the
    last price. Exits still go out (SEP-14.8). A manual resume (:func:`resume_daily_loss`) starts the day's count
    again from the equity at that moment.
    """

    def __init__(self, *, pct: float = 0.0, abs_: float = 0.0, path: Path | None = None) -> None:
        self.pct, self.abs_ = check_daily_loss_pct(pct), check_daily_loss_abs(abs_)
        self.path = path
        self.state: DailyLossState | None = None

    @property
    def active(self) -> bool:
        return self.pct > 0 or self.abs_ > 0

    def limit(self, open_equity: float) -> float:
        """The loss that stops entries today, in the quote currency: the smaller of the two that are set."""
        return min(v for v in (self.pct / 100 * open_equity, self.abs_) if v > 0)

    def refusal(self, account: Account | None, now_ms: int) -> str | None:
        """Why no entry may open now; None while the day's loss is under the limit."""
        if not self.active:
            return None
        if account is None or account.equity <= 0:
            return "account balance not known yet"
        state = self._load()
        day = datetime.fromtimestamp(now_ms / 1000, UTC).date().isoformat()
        if state is None or state.day != day or state.rebase:
            state = DailyLossState(day=day, open_equity=account.equity)  # a new day, or a resume
        if state.stopped is None:
            loss, limit = state.open_equity - account.equity, self.limit(state.open_equity)
            if loss >= limit:
                why = (
                    f"lost {loss:.2f} since {day} 00:00 UTC (equity {state.open_equity:.2f} -> {account.equity:.2f}),"
                    f" limit {limit:.2f}; entries resume tomorrow (UTC) or after `sa resume`"
                )
                state = state.model_copy(update={"stopped": why})
        self._save(state)
        return state.stopped

    def status(self) -> dict[str, object]:
        """For the follower's summary: the limits in force and whether entries are stopped."""
        state = self._load()
        return {"pct": self.pct, "abs": self.abs_, "day": state and state.day, "stopped": state and state.stopped}

    def _load(self) -> DailyLossState | None:
        if self.path is None or not self.path.exists():
            return self.state
        try:
            return DailyLossState.model_validate_json(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            raise ValueError(f"{self.path} is damaged ({first}); delete it to start the day's count again") from exc

    def _save(self, state: DailyLossState) -> None:
        self.state = state
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(state.model_dump_json(indent=2) + "\n", encoding="utf-8")


def resume_daily_loss(path: Path) -> bool:
    """Lift today's stop: the next check starts counting the day's loss again. False when nothing was stopped."""
    if not path.exists():
        return False
    state = DailyLossState.model_validate_json(path.read_text(encoding="utf-8"))
    if state.stopped is None:
        return False
    resumed = state.model_copy(update={"stopped": None, "rebase": True})
    path.write_text(resumed.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return True


# ------------------------------------------------------------------------------------------ SEP-14.3: errors
PAUSED_FILE = "paused.json"
DEFAULT_MAX_EXEC_ERRORS = 3


class ProviderErrors(BaseModel):
    model_config = ConfigDict(extra="forbid")

    in_a_row: int = 0  # execution errors since this provider's last fill (or resume)
    paused: str | None = None  # why its entries stopped, while they are stopped


class PausedState(BaseModel):
    """Per provider: its run of execution errors and whether its entries are paused. Kept so a restart keeps it."""

    model_config = ConfigDict(extra="forbid")

    providers: dict[str, ProviderErrors] = {}


def check_max_exec_errors(value: int) -> int:
    if not 0 <= value <= 100:
        raise ValueError(f"max-exec-errors must be a whole number in [0, 100], got {value}; use 0 to turn it off")
    return value


class ErrorBreaker:
    """Pauses a provider's entries after ``max_errors`` execution errors in a row (SEP-14.3).

    An execution error is an order the exchange refused, an executor that failed, or an exit that could not be
    matched to the position it was meant to close. A fill ends the run of errors; only a resume lifts a pause.
    One signal counts once, however many reports its order produces. Exits of a paused provider still go out.
    """

    def __init__(self, max_errors: int = DEFAULT_MAX_EXEC_ERRORS, path: Path | None = None) -> None:
        self.max_errors = check_max_exec_errors(max_errors)
        self.path = path
        self.state = PausedState()
        self._counted: set[str] = set()

    def record(self, provider: str, ref: str, *, error: bool, filled: bool, reason: str) -> None:
        """Note one execution report for ``provider``'s signal ``ref``."""
        if not (error or filled):
            return
        state = self._load()
        mine = state.providers.get(provider, ProviderErrors())
        if filled:
            mine = mine.model_copy(update={"in_a_row": 0})
        elif ref not in self._counted:
            self._counted.add(ref)
            mine = mine.model_copy(update={"in_a_row": mine.in_a_row + 1})
            if self.max_errors and mine.paused is None and mine.in_a_row >= self.max_errors:
                why = (
                    f"{mine.in_a_row} execution errors in a row, the last: {reason}; "
                    f"entries resume after `sa resume {provider}`"
                )
                mine = mine.model_copy(update={"paused": why})
        self._save(state.model_copy(update={"providers": {**state.providers, provider: mine}}))

    def refusal(self, provider: str) -> str | None:
        mine = self._load().providers.get(provider)
        return None if mine is None else mine.paused

    def status(self) -> dict[str, str]:
        """The paused providers and why, for the follower's summary."""
        return {p: e.paused for p, e in self._load().providers.items() if e.paused is not None}

    def _load(self) -> PausedState:
        if self.path is None or not self.path.exists():
            return self.state
        try:
            return PausedState.model_validate_json(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            raise ValueError(f"{self.path} is damaged ({first}); delete it to clear every pause") from exc

    def _save(self, state: PausedState) -> None:
        self.state = state
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(state.model_dump_json(indent=2) + "\n", encoding="utf-8")


def resume_providers(path: Path, provider: str | None = None) -> list[str]:
    """Lift the pause of ``provider`` (every provider when None) and start its error count again; the lifted ones."""
    if not path.exists():
        return []
    state = PausedState.model_validate_json(path.read_text(encoding="utf-8"))
    lifted = [p for p, e in state.providers.items() if e.paused is not None and provider in (None, p)]
    if lifted:
        fresh = {p: (ProviderErrors() if p in lifted else e) for p, e in state.providers.items()}
        path.write_text(PausedState(providers=fresh).model_dump_json(indent=2) + "\n", encoding="utf-8")
    return lifted
