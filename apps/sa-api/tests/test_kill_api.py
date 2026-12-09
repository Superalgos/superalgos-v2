"""SEP-14.4 on the dashboard API: `POST /api/me/kill` sets the follower's kill switch, only for a session signed in
as that follower; `GET /api/me/kill` shows it. Turning it off is not an API route (`sa kill --clear` only)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from sa_api.app import create_app
from sa_api.config import ApiConfig
from sa_api.service import Service
from sa_core.keys import SAKey
from sa_engine.network.kill import KILL_FILE, KillState, KillSwitch

NOW_S = 1_800_000_000.0
OFF = {
    "on": False,
    "at_ms": None,
    "by": None,
    "cancel_disaster_stop": False,
    "handled_ms": None,
    "outcome": None,
}


@pytest.fixture
def owner() -> SAKey:
    return SAKey.generate()


@pytest.fixture
def home(tmp_path: Path, owner: SAKey) -> Path:
    (tmp_path / "identity.json").write_text(json.dumps({"address": owner.address}))
    return tmp_path


def client_for(me_home: Path | None) -> TestClient:
    cfg = ApiConfig(me_home=me_home)
    return TestClient(create_app(cfg, Service(cfg, clock=lambda: NOW_S)))


@pytest.fixture
def client(home: Path) -> TestClient:
    return client_for(home)


def sign_in(c: TestClient, key: SAKey) -> None:
    message = c.post("/api/auth/nonce", json={"address": key.address}).json()["message"]
    res = c.post(
        "/api/auth/verify", json={"message": message, "signature": key.sign_message(message)}
    )
    assert res.status_code == 200, res.text


def switch(home: Path) -> KillSwitch:
    return KillSwitch(home / "follower" / KILL_FILE)


def test_the_follower_signed_in_sets_the_switch_and_the_follower_reads_it(
    client: TestClient, home: Path, owner: SAKey
) -> None:
    assert client.get("/api/me/kill").json() == OFF
    sign_in(client, owner)
    res = client.post("/api/me/kill", json={"cancel_disaster_stop": True})
    assert res.status_code == 200, res.text
    want = {
        **OFF,
        "on": True,
        "at_ms": int(NOW_S * 1000),
        "by": "dashboard",
        "cancel_disaster_stop": True,
    }
    assert res.json() == want and client.get("/api/me/kill").json() == want
    # the follower reads the very file the API wrote, and what it did shows on the dashboard
    assert switch(home).state() == KillState(
        at_ms=int(NOW_S * 1000), by="dashboard", cancel_disaster_stop=True
    )
    switch(home).handled(
        "cancelled 1 open order(s) (confirmed); disaster stop: cancelled", 1_800_000_005_000
    )
    shown = client.get("/api/me/kill").json()
    assert shown["handled_ms"] == 1_800_000_005_000 and shown["outcome"].startswith(
        "cancelled 1 open order(s)"
    )


def test_keeping_the_disaster_stop_is_a_stated_choice(
    client: TestClient, home: Path, owner: SAKey
) -> None:
    sign_in(client, owner)
    assert (
        client.post("/api/me/kill", json={"cancel_disaster_stop": False}).json()[
            "cancel_disaster_stop"
        ]
        is False
    )
    state = switch(home).state()
    assert state is not None and state.cancel_disaster_stop is False


def test_without_a_session_nothing_is_set(client: TestClient, home: Path) -> None:
    res = client.post("/api/me/kill", json={"cancel_disaster_stop": True})
    assert res.status_code == 401 and "sign in first" in res.json()["error"]
    assert switch(home).state() is None


def test_a_session_for_another_address_can_neither_set_nor_read_it(
    client: TestClient, home: Path
) -> None:
    sign_in(client, SAKey.generate())
    for res in (
        client.post("/api/me/kill", json={"cancel_disaster_stop": True}),
        client.get("/api/me/kill"),
    ):
        assert (
            res.status_code == 403 and "sign in with the follower's wallet" in res.json()["error"]
        )
    assert switch(home).state() is None


@pytest.mark.parametrize(
    ("headers", "raw", "status"),
    [
        ({"content-type": "text/plain"}, '{"cancel_disaster_stop": true}', 415),
        ({"content-type": "application/json"}, "{}", 400),
        (
            {"content-type": "application/json"},
            '{"cancel_disaster_stop": true, "resume": true}',
            400,
        ),
        ({"content-type": "application/json"}, "not json", 400),
    ],
)
def test_a_malformed_body_sets_nothing(
    client: TestClient, home: Path, owner: SAKey, headers: dict[str, str], raw: str, status: int
) -> None:
    sign_in(client, owner)
    res = client.post("/api/me/kill", content=raw, headers=headers)
    assert res.status_code == status and "\n" not in res.json()["error"]
    assert switch(home).state() is None


@settings(
    max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    value=st.one_of(
        st.none(),
        st.integers(),
        st.floats(allow_nan=False, allow_infinity=False),
        st.text(max_size=8),
        st.lists(st.booleans()),
    )
)
def test_only_a_json_boolean_states_the_choice(home: Path, owner: SAKey, value: Any) -> None:
    """`"true"`, `1` or `null` is not a choice about the disaster stop: the kill is refused rather than guessed."""
    c = client_for(home)
    sign_in(c, owner)
    assert c.post("/api/me/kill", json={"cancel_disaster_stop": value}).status_code == 400
    assert switch(home).state() is None


def test_the_api_cannot_turn_it_off(client: TestClient, home: Path, owner: SAKey) -> None:
    sign_in(client, owner)
    client.post("/api/me/kill", json={"cancel_disaster_stop": False})
    for verb in ("put", "patch", "delete"):
        assert getattr(client, verb)("/api/me/kill").status_code == 405
    assert switch(home).state() is not None


def test_a_damaged_switch_file_reads_as_on_and_a_new_kill_replaces_it(
    client: TestClient, home: Path, owner: SAKey
) -> None:
    (home / "follower").mkdir()
    (home / "follower" / KILL_FILE).write_text("{")
    shown = client.get("/api/me/kill").json()
    assert shown["on"] is True and "is damaged" in shown["outcome"]
    sign_in(client, owner)
    assert (
        client.post("/api/me/kill", json={"cancel_disaster_stop": False}).json()["by"]
        == "dashboard"
    )
    assert switch(home).state() is not None


def test_without_a_follower_home_there_is_no_switch(owner: SAKey) -> None:
    c = client_for(None)
    assert c.get("/api/me/kill").status_code == 404
    assert c.post("/api/me/kill", json={"cancel_disaster_stop": True}).status_code == 401
    sign_in(c, owner)
    res = c.post("/api/me/kill", json={"cancel_disaster_stop": True})
    assert res.status_code == 404 and "--me-home" in res.json()["error"]
