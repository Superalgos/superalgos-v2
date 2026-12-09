"""The kill switch (SEP-14.4): one action that cancels the follower's open orders and stops all following.

The switch is a file in the follower's home, ``follower/kill.json``, so every surface sets it the same way (the
CLI, the dashboard through the API) and it survives a restart: a running follower acts on it at its next poll,
and ``sa follow`` refuses to start while it is on. Only ``sa kill --clear`` turns it off.

The disaster stop (SEP-14.5) stays resting unless the kill asks to cancel it too: once the follower is gone it is
the open position's only floor.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict

KILL_FILE = "kill.json"


class KillState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at_ms: int  # when the switch was set
    by: str  # where it was set: "cli" or "dashboard"
    cancel_disaster_stop: bool = False
    handled_ms: int | None = None  # when a running follower acted on it
    outcome: str | None = None  # what that follower did


class KillSwitch:
    def __init__(self, path: Path) -> None:
        self.path = path

    def state(self) -> KillState | None:
        """The switch while it is on; None while it is off. A damaged file is one clear line."""
        if not self.path.exists():
            return None
        try:
            return KillState.model_validate_json(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            raise ValueError(
                f"{self.path} is damaged ({first}); following stays stopped: run `sa kill --clear` to turn the"
                " kill switch off, or `sa kill` to set it again"
            ) from exc

    def engage(self, *, by: str, cancel_disaster_stop: bool, now_ms: int) -> KillState:
        state = KillState(at_ms=now_ms, by=by, cancel_disaster_stop=cancel_disaster_stop)
        self._write(state)
        return state

    def handled(self, outcome: str, now_ms: int) -> None:
        state = self.state()
        if state is not None:
            self._write(state.model_copy(update={"handled_ms": now_ms, "outcome": outcome}))

    def clear(self) -> bool:
        """Turn the switch off; False when it was not on."""
        if not self.path.exists():
            return False
        self.path.unlink()
        return True

    def _write(self, state: KillState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(state.model_dump_json(indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)  # a reader never sees half a file
