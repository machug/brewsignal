"""tilt_ui-xrq5.1: manual heater toggle goes through the controller's safe switching."""

import pytest

from backend import temp_controller as tc
from backend.routers import control as control_router
from backend.tests.test_temp_controller_safety import (  # noqa: F401
    COOLER, HEATER, FakeRouter, clean_state, clock, make_batch, set_reading,
)


@pytest.mark.asyncio
async def test_manual_on_requires_opposite_off(test_db, clock):
    await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "on"})
    ok, msg = await tc.manual_switch(router, test_db, HEATER, "heater", "on")
    assert ok and router.states == {HEATER: "on", COOLER: "off"}
    assert router.calls.index((COOLER, "off")) < router.calls.index((HEATER, "on"))


@pytest.mark.asyncio
async def test_manual_on_refused_when_opposite_off_fails(test_db, clock):
    await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "on"})
    router.fail.add((COOLER, "off"))
    ok, msg = await tc.manual_switch(router, test_db, HEATER, "heater", "on")
    assert not ok and router.ons() == []


@pytest.mark.asyncio
async def test_manual_on_respects_min_cycle_and_off_does_not(test_db, clock):
    await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    assert (await tc.manual_switch(router, test_db, HEATER, "heater", "on"))[0]
    ok, _ = await tc.manual_switch(router, test_db, HEATER, "heater", "off")
    assert ok  # off always allowed
    clock.advance(minutes=1)
    ok, msg = await tc.manual_switch(router, test_db, HEATER, "heater", "on")
    assert not ok and "minimum cycle" in msg
    clock.advance(minutes=5)
    assert (await tc.manual_switch(router, test_db, HEATER, "heater", "on"))[0]


@pytest.mark.asyncio
async def test_toggle_endpoint_uses_safe_path(client, test_db, clock, monkeypatch):
    b = await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "on"})
    router.fail.add((COOLER, "off"))
    monkeypatch.setattr(control_router, "get_device_router", lambda: router)

    async def cfg(db, key):
        return True
    monkeypatch.setattr(control_router, "get_config_value", cfg)

    r = await client.post("/api/control/heater", json={"state": "on", "batch_id": b.id})
    assert r.json()["success"] is False
    assert router.ons() == []

    router.fail.clear()
    r = await client.post("/api/control/heater", json={"state": "on", "batch_id": b.id})
    assert r.json()["success"] is True
    assert router.states == {HEATER: "on", COOLER: "off"}


@pytest.mark.asyncio
async def test_redundant_manual_on_keeps_max_on_clock(test_db, clock):
    """Codex P1: repeating 'on' while already on must not restart the max-on timer."""
    await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    assert (await tc.manual_switch(router, test_db, HEATER, "heater", "on"))[0]
    started = tc._entity_state[HEATER]["on_since"]
    clock.advance(minutes=180)
    await tc.manual_switch(router, test_db, HEATER, "heater", "on")
    assert tc._entity_state[HEATER]["on_since"] == started


@pytest.mark.asyncio
async def test_nothing_turns_on_by_hand_while_readings_are_paused(test_db, clock, client):
    b = await make_batch(test_db)
    b.readings_paused = True
    await test_db.commit()
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    old = await make_batch(test_db, name="old", status="completed")
    for batch_id in (None, b.id, old.id):
        ok, msg = await tc.manual_switch(router, test_db, HEATER, "heater", "on", batch_id=batch_id)
        assert not ok and "paused" in msg and router.ons() == []

    from backend.tests.test_release_switches import enable_control
    await enable_control(test_db)
    body = {"batch_id": b.id, "device_type": "cooler", "state": "on"}
    r = (await client.post("/api/control/override", json=body)).json()
    assert not r["success"] and "Resume" in r["message"]
    assert (await client.post("/api/control/override", json={**body, "state": "off"})).json()["success"]

    # Pause during the OFF of the other device
    b.readings_paused = False
    await test_db.commit()
    router.states[COOLER] = "on"
    real = router.set_state

    async def pause_meanwhile(entity, state):
        b.readings_paused = True
        await test_db.commit()
        return await real(entity, state)

    router.set_state = pause_meanwhile
    ok, msg = await tc.manual_switch(router, test_db, HEATER, "heater", "on")
    assert not ok and "paused" in msg and router.states == {HEATER: "off", COOLER: "off"}
    router.set_state = real

    b.readings_paused, b.readings_pause_changed_at = False, clock()
    await test_db.commit()
    set_reading(clock, 26.0)  # from before Resume
    assert not (await tc.manual_switch(router, test_db, HEATER, "heater", "on"))[0]
    clock.advance(minutes=6)
    set_reading(clock, 15.0)
    assert (await tc.manual_switch(router, test_db, HEATER, "heater", "on"))[0]


@pytest.mark.asyncio
async def test_manual_on_after_a_pause_without_a_hydrometer(test_db, clock):
    """No reading will come, so only the 5 minutes count."""
    b = await make_batch(test_db, device=None)
    b.readings_pause_changed_at = clock()
    await test_db.commit()
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    clock.advance(minutes=5)
    assert not (await tc.manual_switch(router, test_db, HEATER, "heater", "on"))[0]
    clock.advance(seconds=1)
    assert (await tc.manual_switch(router, test_db, HEATER, "heater", "on"))[0]
