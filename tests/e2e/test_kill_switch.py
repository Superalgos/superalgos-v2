"""SEP-14.4 across real processes: a running `sa follow`, the dashboard API setting the kill switch for a wallet signed
in as that follower, the follower stopping at its next poll, and a restart that comes back stopped until
`sa kill --clear`."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx
import pytest

from e2e_net import PASSPHRASE, free_port, sa, spawn, spawn_sa, wait_for
from e2e_scenario import STRATEGY, last_json_line, make_actor, start_relay, wait_ready
from sa_core.keys import load_sa_key
from sa_engine.network.replay import ReplaySpec

pytestmark = pytest.mark.e2e

WAIT_S = 30  # a flat harness wait: it fires only on a real hang (AGENTS.md)


def test_the_dashboard_kill_stops_the_running_follower_and_a_restart_stays_stopped(
    relay_binary: Path, tsa_config: Path, data_dir: Path, tmp_path: Path
) -> None:
    relay = start_relay(relay_binary, tmp_path, time_scale=1 / 7200)
    procs = []
    try:
        provider = make_actor(tmp_path, "provider", relay.balances, 0)
        me = make_actor(tmp_path, "me", relay.balances, 20_000)
        sa(
            "provider",
            "register",
            STRATEGY,
            "--relay",
            relay.url,
            "--state",
            tmp_path / "state",
            home=provider.home,
        )
        spec = tmp_path / "replay.json"
        ReplaySpec(
            instrument="BINANCE:BTCUSDT", start="2026-09-01", end="2026-09-02", speed=7200,
            wall0_ms=int(time.time() * 1000) + 3_600_000,  # no signal comes: this run is about stopping
        ).save(spec)  # fmt: skip
        follow = ["follow", "--relay", relay.url, "--provider", provider.pubkey, "--replay-spec", spec,
                  "--ledger", tmp_path / "me.sqlite", "--tsa-config", tsa_config, "--data-dir", data_dir]  # fmt: skip

        def start_follower(n: int):  # type: ignore[no-untyped-def]
            ready = tmp_path / f"ready-{n}"
            proc = spawn_sa(f"follow-{n}", *follow, "--ready-file", ready, "--duration", "600", home=me.home,
                            log=tmp_path / f"follow-{n}.log")  # fmt: skip
            procs.append(proc)
            wait_ready(proc.name, ready, proc)
            assert ready.exists(), (
                f"{proc.name} exited before it was ready:\n{proc.output()[-3000:]}"
            )
            return proc

        first = start_follower(1)
        port = free_port()
        cfg = tmp_path / "api.json"
        cfg.write_text(json.dumps({"me_home": str(me.home)}))
        api = spawn("sa-api", [sys.executable, "-m", "sa_api", "--config", str(cfg), "--port", str(port)],
                    tmp_path / "api.log")  # fmt: skip
        procs.append(api)
        base = f"http://127.0.0.1:{port}"

        def answering() -> bool:
            try:
                return httpx.get(f"{base}/api/me/kill", timeout=1).status_code == 200
            except httpx.HTTPError:
                return False

        wait_for(answering, WAIT_S, "sa-api to answer")
        with httpx.Client(base_url=base, timeout=10) as c:
            assert c.post("/api/me/kill", json={"cancel_disaster_stop": False}).status_code == 401
            key = load_sa_key(me.home / "sa.key.json", PASSPHRASE)
            message = c.post("/api/auth/nonce", json={"address": key.address}).json()["message"]
            signed = c.post(
                "/api/auth/verify",
                json={"message": message, "signature": key.sign_message(message)},
            )
            assert signed.status_code == 200, signed.text
            set_ = c.post("/api/me/kill", json={"cancel_disaster_stop": False})
            assert set_.status_code == 200 and set_.json()["by"] == "dashboard", set_.text

            assert first.wait(WAIT_S) == 0, first.output()[
                -3000:
            ]  # stopped by the switch, not by --duration
            killed = last_json_line(first.output())["killed"]
            assert killed == "cancelled 0 open order(s) (confirmed); disaster stop: none"
            shown = c.get("/api/me/kill").json()
            assert (
                shown["on"] and shown["outcome"] == killed and shown["handled_ms"] >= shown["at_ms"]
            )

        again = sa(*follow, "--duration", "1", home=me.home, check=False)
        assert again.returncode == 2, again.stdout + again.stderr
        assert "the kill switch is on" in again.stderr and "from the dashboard" in again.stderr
        assert "`sa kill --clear`" in again.stderr

        assert (
            sa("kill", "--clear", home=me.home).stdout
            == "kill switch off: `sa follow` may start again\n"
        )
        start_follower(2).stop()
    finally:
        for p in procs:
            p.stop()
        relay.stop()
