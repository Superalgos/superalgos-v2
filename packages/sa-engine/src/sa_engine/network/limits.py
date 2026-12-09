"""Per-provider spend limits for a follower (SEP-14.1).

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
