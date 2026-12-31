"""F1: release switches when nothing controls them anymore.

Drives the real temperature_control_loop() with a fake Home Assistant router
and a controllable clock.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from backend import temp_controller as tc
from backend.models import (
    Batch, ChamberReading, ControlEntityState, Device, FermentationAlert,
)
from backend.routers.config import set_config_value
from backend.services.alert_service import AlertType
from backend.state import latest_readings

T0 = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)
HEATER = "switch.beer_heater"
HEATER_2 = "switch.beer_heater_2"
COOLER = "switch.beer_cooling"


class FakeRouter:
    """Stands in for DeviceControlRouter (Home Assistant)."""

    def __init__(self, states=None):
        self.states = {self._key(k): v for k, v in (states or {}).items()}
        self.calls: list[tuple[str, str]] = []
        self.fail: set[tuple[str, str]] = set()      # (entity, state) -> returns False
        self.raise_on: set[tuple[str, str]] = set()  # (entity, state) -> raises
        self.raise_get: set[str] = set()             # entity -> get_state raises
        self.ignore: set[tuple[str, str]] = set()    # (entity, state) -> returns True without changing state
        self.get_seq: dict[str, list[str | None]] = {}  # queued get_state responses per key

    @staticmethod
    def _key(entity_id: str) -> str:
        return entity_id[5:] if entity_id.lower().startswith("ha://") else entity_id

    async def get_state(self, entity_id):
        key = self._key(entity_id)
        if entity_id in self.raise_get or key in self.raise_get:
            raise ConnectionError("HA unreachable")
        seq = self.get_seq.get(key)
        if seq:
            return seq.pop(0)
        return self.states.get(key)

    async def set_state(self, entity_id, state):
        key = self._key(entity_id)
        self.calls.append((entity_id, state))
        if (entity_id, state) in self.raise_on or (key, state) in self.raise_on:
            raise ConnectionError("HA unreachable")
        if (entity_id, state) in self.fail or (key, state) in self.fail:
            return False
        if (entity_id, state) in self.ignore or (key, state) in self.ignore:
            return True
        self.states[key] = state
        return True

    def offs(self, entity=None):
        return [
            c for c in self.calls
            if c[1] == "off" and (entity is None or self._key(c[0]) == self._key(entity))
        ]


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(tc, "_now", c)
    return c


@pytest.fixture(autouse=True)
def clean_state():
    def wipe():
        tc._entity_state.clear()
        tc._no_on_until.clear()
        tc._batch_heater_states.clear()
        tc._batch_cooler_states.clear()
        tc._batch_overrides.clear()
        tc._pitch_ready_sent.clear()
        tc._idle_heater_state.clear()
        tc._idle_cooler_state.clear()
        tc._last_ha_url = None
        tc._last_ha_token = None
        tc._wake_event = None
        latest_readings.clear()

    wipe()
    yield
    wipe()


def set_reading(clock, temp, age=timedelta(0), device="BLUE", device_type="tilt"):
    latest_readings[device] = {
        "temp": temp,
        "last_seen": (clock() - age).isoformat(),
        "device_type": device_type,
        "sg": 1.020,
    }


async def enable_control(db, **overrides):
    cfg = {
        "temp_control_enabled": True,
        "ha_enabled": True,
        "ha_url": "http://ha.local:8123",
        "ha_token": "test-token",
        "chamber_idle_enabled": False,
        **overrides,
    }
    for k, v in cfg.items():
        await set_config_value(db, k, v)
    await db.commit()


async def make_batch(
    db,
    name="A",
    status="fermenting",
    device="BLUE",
    heater=HEATER,
    cooler=COOLER,
    target=20.0,
    hysteresis=0.5,
):
    if device and await db.get(Device, device) is None:
        db.add(Device(id=device, device_type="tilt", name=device))
    b = Batch(
        name=name,
        status=status,
        device_id=device,
        heater_entity_id=heater,
        cooler_entity_id=cooler,
        temp_target=target,
        temp_hysteresis=hysteresis,
    )
    db.add(b)
    await db.commit()
    await db.refresh(b)
    return b


async def one_loop(monkeypatch, db, router, init_router=None):
    """Run exactly one iteration of temperature_control_loop()."""
    @asynccontextmanager
    async def fac():
        yield db

    class Stop(BaseException):
        pass

    async def stop(_seconds):
        raise Stop

    monkeypatch.setattr(tc, "async_session_factory", fac)
    monkeypatch.setattr(tc, "get_device_router", lambda: router)
    monkeypatch.setattr(
        tc,
        "init_device_router",
        lambda _cfg: init_router if init_router is not None else router,
    )
    monkeypatch.setattr(tc, "_wait_or_wake", stop)
    try:
        await tc.temperature_control_loop()
    except Stop:
        pass


async def heating_batch(db, clock, monkeypatch, **kw):
    """A fermenting batch whose heater the controller has just turned on."""
    b = await make_batch(db, **kw)
    router = FakeRouter({HEATER: "off", HEATER_2: "off", COOLER: "off"})
    set_reading(clock, 15.0)
    await one_loop(monkeypatch, db, router)
    assert router.states[HEATER] == "on"
    clock.advance(minutes=1)
    return b, router


IDLE = {"chamber_idle_enabled": True, "chamber_idle_target": 4.0, "chamber_idle_hysteresis": 1.0}


async def chamber(db, clock, temp):
    db.add(ChamberReading(timestamp=clock(), temperature=temp))
    await db.commit()


async def on_since(db, entity):
    row = await db.get(ControlEntityState, entity, populate_existing=True)
    return row and row.on_since


# --------------------------------------------- the heater goes off (F1 root cause)

@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"status": "completed"}, {"status": "brewing"}, {"deleted_at": T0},
    {"heater_entity_id": HEATER_2}, {"heater_entity_id": ""}, {"temp_target": None},
    {"config": {"temp_control_enabled": False}}, {"config": {"ha_enabled": False}},
], ids=str)
async def test_heater_goes_off_when_nothing_controls_it(test_db, clock, monkeypatch, change):
    await enable_control(test_db)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    if "config" in change:
        await enable_control(test_db, **change["config"])
    else:
        for k, v in change.items():
            setattr(b, k, v)
        await test_db.commit()

    await one_loop(monkeypatch, test_db, router)

    assert router.states[HEATER] == "off"
    assert await on_since(test_db, HEATER) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["fail", "raise_on", "ignore"])
async def test_off_is_repeated_until_the_switch_reads_off_even_after_restart(
    test_db, clock, monkeypatch, trouble
):
    await enable_control(test_db)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    b.status = "completed"
    await test_db.commit()

    getattr(router, trouble).add((HEATER, "off"))
    for _ in range(2):
        await one_loop(monkeypatch, test_db, router)
        assert await on_since(test_db, HEATER) is not None
        tc._entity_state.clear()  # restart
    assert len(router.offs(HEATER)) == 2

    getattr(router, trouble).clear()
    await one_loop(monkeypatch, test_db, router)
    assert router.states[HEATER] == "off"
    assert await on_since(test_db, HEATER) is None


@pytest.mark.asyncio
async def test_switch_turned_on_by_hand_later_is_left_alone(test_db, clock, monkeypatch):
    await enable_control(test_db)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    b.status = "completed"
    await test_db.commit()
    await one_loop(monkeypatch, test_db, router)
    assert router.states[HEATER] == "off"
    assert await on_since(test_db, HEATER) is None

    router.states[HEATER] = "on"
    router.calls.clear()
    await one_loop(monkeypatch, test_db, router)
    assert router.calls == []


@pytest.mark.asyncio
async def test_switch_of_a_running_batch_is_left_alone(test_db, clock, monkeypatch):
    """Also when the record and the batch spell the entity differently."""
    await enable_control(test_db)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    b.heater_entity_id = f"ha://{HEATER}"
    await test_db.commit()
    await one_loop(monkeypatch, test_db, router)
    assert router.offs(HEATER) == []


@pytest.mark.asyncio
async def test_db_failure_in_the_release_does_not_stop_control(test_db, clock, monkeypatch):
    """The rollback expires ORM rows; the live batch is still controlled. The
    open record is repaired later, so a hand toggle after that is left alone."""
    await enable_control(test_db)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    b.heater_entity_id = HEATER_2
    await test_db.commit()

    real = test_db.merge
    async def broken(obj, **kw):
        if getattr(obj, "entity_id", None) == HEATER:
            raise RuntimeError("database is locked")
        return await real(obj, **kw)
    monkeypatch.setattr(test_db, "merge", broken)
    await one_loop(monkeypatch, test_db, router)
    assert router.states == {HEATER: "off", HEATER_2: "on", COOLER: "off"}
    assert await on_since(test_db, HEATER) is not None

    monkeypatch.setattr(test_db, "merge", real)
    await one_loop(monkeypatch, test_db, router)
    assert await on_since(test_db, HEATER) is None


@pytest.mark.asyncio
async def test_ignored_off_keeps_the_on_time_and_holds_the_fridge(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    b.deleted_at = clock()
    await test_db.commit()
    await chamber(test_db, clock, 10.0)
    started = await on_since(test_db, HEATER)

    router.ignore.add((HEATER, "off"))
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"
    assert await on_since(test_db, HEATER) == started

    router.ignore.clear()
    clock.advance(minutes=1)
    await one_loop(monkeypatch, test_db, router)
    assert router.states == {HEATER: "off", HEATER_2: "off", COOLER: "on"}


@pytest.mark.asyncio
async def test_unreadable_old_heater_does_not_hold_the_fridge(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    b.deleted_at = clock()
    await test_db.commit()
    await chamber(test_db, clock, 10.0)
    router.raise_get.add(HEATER)
    await one_loop(monkeypatch, test_db, router)
    assert (HEATER, "off") in router.calls
    assert router.states[COOLER] == "on"


@pytest.mark.asyncio
async def test_released_fridge_waits_five_minutes_before_it_starts_again(test_db, clock, monkeypatch):
    """Also when the OFF works but its answer is lost."""
    await enable_control(test_db)
    b = await make_batch(test_db, target=2.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    b.status = "completed"
    await test_db.commit()
    clock.advance(minutes=10)
    router.states[COOLER] = "off"  # went off, controller was not told
    await one_loop(monkeypatch, test_db, router)

    await enable_control(test_db, **IDLE)
    for minutes, expected in ((1, "off"), (5, "on")):
        clock.advance(minutes=minutes)
        await chamber(test_db, clock, 10.0)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected


@pytest.mark.asyncio
async def test_status_does_not_show_on_after_control_is_turned_off(client, test_db, clock, monkeypatch):
    await enable_control(test_db)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    await enable_control(test_db, ha_enabled=False)
    await one_loop(monkeypatch, test_db, router)
    r = await client.get(f"/api/control/batch/{b.id}/status")
    assert r.status_code == 200 and r.json()["heater_state"] != "on"


@pytest.mark.asyncio
async def test_blank_switch_names_do_not_block_idle(client, test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    await make_batch(test_db, name="blank", heater="", cooler="")
    await chamber(test_db, clock, 10.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"
    assert (await client.get("/api/control/chamber-idle/status")).json()["active"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("heater, cooler", [
    (HEATER, HEATER), (HEATER, f"ha://{HEATER}"), (f"ha://{HEATER}", HEATER),
])
async def test_deleted_fridge_switch_that_is_now_a_heater_is_not_used(test_db, clock, heater, cooler):
    await make_batch(test_db, status="completed", heater=heater, cooler=None)
    old = await make_batch(test_db, name="old", heater=None, cooler=cooler)
    old.deleted_at = clock()
    await test_db.commit()
    assert await tc._idle_entities(test_db) == (heater, None)


# --------------------------------------------- the idle fridge stays cold

@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"status": "completed"}, {"status": "brewing"}, {"deleted_at": T0}], ids=str)
async def test_idle_takes_over_a_running_fridge_without_an_off(test_db, clock, monkeypatch, change):
    await enable_control(test_db, **IDLE)
    b = await make_batch(test_db, target=2.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"

    for k, v in change.items():
        setattr(b, k, v)
    await test_db.commit()
    for _ in range(3):
        clock.advance(minutes=1)
        await chamber(test_db, clock, 6.0)
        await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"
    assert router.offs(COOLER) == []

    # and idle really controls it: off at the target, on again when warm
    clock.advance(minutes=6)
    for temp, expected in ((3.9, "off"), (6.0, "on")):
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected
        clock.advance(minutes=6)


@pytest.mark.asyncio
async def test_idle_cools_after_a_heating_batch_and_the_heater_is_off_first(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    # a newer finished batch had another heater, so idle does not know this one
    await make_batch(test_db, name="old", status="completed", heater=HEATER_2)
    b.deleted_at = clock()
    await test_db.commit()
    await chamber(test_db, clock, 10.0)
    router.calls.clear()

    await one_loop(monkeypatch, test_db, router)
    assert router.calls == [(HEATER, "off"), (COOLER, "on")]


@pytest.mark.asyncio
async def test_idle_fridge_cycles_for_a_day(test_db, clock, monkeypatch):
    """Idle at 4 C: the fridge keeps cycling, is never swept off, and never short-cycles."""
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    await make_batch(test_db, name="no fridge", status="completed", cooler="")
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    temp, temps, switched = 10.0, [], []
    for minute in range(24 * 60):
        clock.advance(minutes=1)
        temp += -0.1 if router.states[COOLER] == "on" else 0.05
        temps.append(temp)
        await chamber(test_db, clock, temp)
        n = len(router.calls)
        await one_loop(monkeypatch, test_db, router)
        switched += [(minute, state) for _, state in router.calls[n:]]

    assert max(temps[120:]) < 5.3 and min(temps[120:]) > 3.7
    assert len(switched) > 20
    assert [s for _, s in switched] == ["on", "off"] * (len(switched) // 2) + ["on"] * (len(switched) % 2)
    assert all(b[0] - a[0] >= 5 for a, b in zip(switched, switched[1:]))


@pytest.mark.asyncio
@pytest.mark.parametrize("idle", [True, False])
async def test_fridge_goes_off_when_idle_is_off_or_has_no_sensor(test_db, clock, monkeypatch, idle):
    await enable_control(test_db, **{**IDLE, "chamber_idle_enabled": idle})
    b = await make_batch(test_db, target=2.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"
    b.status = "completed"
    await test_db.commit()
    if not idle:
        await chamber(test_db, clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"


# --------------------------------------------- planned batch and idle mode (F22)

@pytest.mark.asyncio
@pytest.mark.parametrize("age", [None, timedelta(hours=3)], ids=["no reading", "old reading"])
async def test_planned_batch_without_fresh_reading_leaves_the_fridge_to_idle(
    client, test_db, clock, monkeypatch, age
):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, name="old", status="completed", device=None)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    await chamber(test_db, clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"

    await make_batch(test_db, name="next", status="planning")
    if age:
        set_reading(clock, 21.0, age=age)
    for temp, expected in ((9.0, "on"), (3.9, "off"), (6.0, "on")):
        clock.advance(minutes=6)
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected
    status = (await client.get("/api/control/chamber-idle/status")).json()
    assert status["active"] is True and status["cooler_state"] == "on"


@pytest.mark.asyncio
async def test_planned_batch_with_fresh_reading_drives_the_fridge(client, test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="planning", target=20.0)
    router = FakeRouter({HEATER: "off", COOLER: "on"})
    set_reading(clock, 19.0)  # wort is cold enough, chamber is warmer than idle wants
    await chamber(test_db, clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"
    assert (await client.get("/api/control/chamber-idle/status")).json()["active"] is False


async def stale_alerts(db):
    return (await db.execute(select(FermentationAlert.id).where(
        FermentationAlert.alert_type == AlertType.SENSOR_STALE, FermentationAlert.cleared_at.is_(None),
    ))).scalars().all()


@pytest.mark.asyncio
async def test_planned_batch_gives_the_fridge_to_idle_and_takes_it_back(client, test_db, clock, monkeypatch):
    """The Tilt stops while the batch chills, and comes back later."""
    await enable_control(test_db)
    b = await make_batch(test_db, status="planning", target=18.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 25.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"
    clock.advance(hours=3)
    await one_loop(monkeypatch, test_db, router)  # idle off: fridge off and alert
    assert router.states[COOLER] == "off" and len(await stale_alerts(test_db)) == 1

    tc._batch_overrides[b.id] = {}
    tc._pitch_ready_sent[b.id] = True
    await enable_control(test_db, **IDLE)
    clock.advance(minutes=6)
    await chamber(test_db, clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"
    assert await stale_alerts(test_db) == []
    assert b.id in tc._batch_overrides and tc._pitch_ready_sent[b.id]
    assert (await client.get(f"/api/control/batch/{b.id}/status")).json()["cooler_state"] is None

    clock.advance(minutes=6)
    set_reading(clock, 17.0)  # colder than the batch wants, chamber warmer than idle wants
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"


@pytest.mark.asyncio
async def test_fridge_keeps_running_when_the_tilt_of_a_planned_batch_stops(test_db, clock, monkeypatch):
    """Idle stays on all the time. The conflict alert goes away at the hand-over."""
    await enable_control(test_db, **IDLE)
    b = await make_batch(test_db, status="planning", target=18.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 25.0)
    await chamber(test_db, clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"
    await tc._raise_alert(test_db, b, AlertType.EQUIPMENT_CONFLICT, "old conflict")
    clock.advance(hours=3)
    await chamber(test_db, clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on" and router.offs(COOLER) == []
    assert (await test_db.execute(select(FermentationAlert.id).where(
        FermentationAlert.cleared_at.is_(None)))).scalars().all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("chamber_age", [None, timedelta(hours=3)], ids=["no chamber", "old chamber"])
async def test_planned_batch_keeps_its_safety_rule_when_idle_cannot_see_the_chamber(
    client, test_db, clock, monkeypatch, chamber_age
):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="planning")
    if chamber_age:
        await chamber(test_db, clock, 10.0)
        clock.advance(hours=3)
    router = FakeRouter({HEATER: "off", COOLER: "on"})
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off" and len(await stale_alerts(test_db)) == 1
    assert (await client.get("/api/control/chamber-idle/status")).json()["active"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("statuses", [("planning", "fermenting"), ("fermenting", "planning")])
async def test_fermenting_batch_next_to_a_waiting_one_is_not_handed_to_idle(
    client, test_db, clock, monkeypatch, statuses
):
    await enable_control(test_db, **IDLE)
    for status in statuses:
        await make_batch(
            test_db, name=status, status=status, device=status, target=2.0,
            heater=None, cooler=COOLER if status == "fermenting" else "switch.other_fridge",
        )
    set_reading(clock, 2.0, device="fermenting")  # at its target; idle would cool at 10 C
    await chamber(test_db, clock, 10.0)
    router = FakeRouter({COOLER: "off", "switch.other_fridge": "off"})
    await one_loop(monkeypatch, test_db, router)
    assert "on" not in router.states.values()
    assert (await client.get("/api/control/chamber-idle/status")).json()["active"] is False


@pytest.mark.asyncio
async def test_failed_release_does_not_block_a_later_off(test_db, clock, monkeypatch):
    await enable_control(test_db)
    _, router = await heating_batch(test_db, clock, monkeypatch)
    clock.advance(minutes=10)
    await enable_control(test_db, temp_control_enabled=False)
    router.fail.add((HEATER, "off"))
    router.get_seq[HEATER] = ["on", None, None, None]
    await one_loop(monkeypatch, test_db, router)

    router.fail.clear()
    clock.advance(minutes=1)
    await enable_control(test_db)
    set_reading(clock, 25.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[HEATER] == "off"


@pytest.mark.asyncio
async def test_failed_load_does_not_lose_the_open_record(test_db, clock, monkeypatch):
    await enable_control(test_db)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    b.status = "completed"
    await test_db.commit()
    row = await test_db.get(ControlEntityState, HEATER)
    started = row.on_since
    row.locked_until = locked = (clock() + timedelta(minutes=30)).replace(tzinfo=None)
    await test_db.commit()
    tc._entity_state.clear()  # restart
    router.ignore.add((HEATER, "off"))
    real = test_db.get

    async def broken(model, *a, **kw):
        if model is ControlEntityState:
            raise RuntimeError("database is locked")
        return await real(model, *a, **kw)
    monkeypatch.setattr(test_db, "get", broken)
    await one_loop(monkeypatch, test_db, router)
    monkeypatch.setattr(test_db, "get", real)
    assert await on_since(test_db, HEATER) == started

    b.status = "fermenting"  # control resumes on the running heater
    await test_db.commit()
    set_reading(clock, 15.0)
    await one_loop(monkeypatch, test_db, router)
    assert await on_since(test_db, HEATER) == started

    router.ignore.clear()
    b.status = "completed"
    await test_db.commit()
    await one_loop(monkeypatch, test_db, router)
    assert router.states[HEATER] == "off"
    row = await test_db.get(ControlEntityState, HEATER, populate_existing=True)
    assert row.on_since is None and row.locked_until.replace(tzinfo=None) == locked


@pytest.mark.asyncio
async def test_idle_heater_stops_at_target_when_the_fridge_plug_is_offline(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    await chamber(test_db, clock, 2.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[HEATER] == "on"
    router.raise_get.add(COOLER)
    for temp, expected in ((3.9, "on"), (4.0, "off")):
        clock.advance(minutes=6)
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[HEATER] == expected


@pytest.mark.asyncio
async def test_hold_works_when_the_whole_database_read_fails(test_db, clock, monkeypatch):
    """The record query and the record load both fail during the release only."""
    await enable_control(test_db, **IDLE)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    b.deleted_at = clock()
    await test_db.commit()
    await chamber(test_db, clock, 10.0)
    tc._entity_state.clear()  # restart
    real, release = test_db.execute, tc.release_undriven

    async def broken(*a, **kw):
        raise RuntimeError("database is locked")

    async def release_with_broken_db(*a):
        with monkeypatch.context() as m:
            m.setattr(test_db, "execute", broken)
            m.setattr(test_db, "get", broken)
            await release(*a)
    monkeypatch.setattr(tc, "release_undriven", release_with_broken_db)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[HEATER] == "on" and router.states[COOLER] == "off"


@pytest.mark.asyncio
async def test_idle_fridge_stops_at_target_when_the_heater_plug_is_offline(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    await chamber(test_db, clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"
    router.raise_get.add(HEATER)
    for temp, expected in ((4.5, "on"), (3.9, "off")):
        clock.advance(minutes=6)
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected


@pytest.mark.asyncio
async def test_planned_batch_without_reading_and_idle_off_still_turns_the_fridge_off(test_db, clock, monkeypatch):
    await enable_control(test_db)
    await make_batch(test_db, status="planning")
    await chamber(test_db, clock, 10.0)
    router = FakeRouter({HEATER: "off", COOLER: "on"})
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off" and len(await stale_alerts(test_db)) == 1


@pytest.mark.asyncio
async def test_fermenting_batch_with_old_reading_is_not_handed_to_idle(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "on"})
    set_reading(clock, 25.0, age=timedelta(hours=3))
    await chamber(test_db, clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"


# --------------------------------------------- leftovers of F1

@pytest.mark.asyncio
async def test_fridge_waits_five_minutes_when_the_off_answer_was_lost(test_db, clock, monkeypatch):
    await enable_control(test_db)
    b = await make_batch(test_db, target=2.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    b.status = "completed"
    await test_db.commit()
    clock.advance(minutes=10)
    router.get_seq[COOLER] = ["on", None, None, None]
    await one_loop(monkeypatch, test_db, router)
    assert router.offs(COOLER) and await on_since(test_db, COOLER) is not None

    await enable_control(test_db, **IDLE)
    for minutes, expected in ((1, "off"), (3, "off"), (1, "on")):
        clock.advance(minutes=minutes)
        await chamber(test_db, clock, 10.0)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected


@pytest.mark.asyncio
async def test_old_heater_that_read_on_before_a_lost_answer_holds_the_fridge(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    b.deleted_at = clock()
    await test_db.commit()
    await chamber(test_db, clock, 10.0)
    router.fail.add((HEATER, "off"))
    router.get_seq[HEATER] = ["on", None, None, None]
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"


@pytest.mark.asyncio
async def test_failed_record_query_holds_the_fridge_for_one_pass_only(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    await chamber(test_db, clock, 10.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    real = test_db.execute

    async def broken(stmt, *a, **kw):
        if "control_entity_state.on_since IS NOT NULL" in str(stmt):
            raise RuntimeError("database is locked")
        return await real(stmt, *a, **kw)
    monkeypatch.setattr(test_db, "execute", broken)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"

    monkeypatch.setattr(test_db, "execute", real)
    clock.advance(minutes=1)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh, waiting", [
    ((), True), (("a",), False), (("b",), False), (("a", "b"), False),
])
async def test_all_planned_batches_must_wait_for_a_reading(clock, fresh, waiting):
    for device in fresh:
        set_reading(clock, 20.0, device=device)
    batches = [tc.SimpleNamespace(status="planning", device_id=d) for d in ("a", "b")]
    assert tc.all_waiting_for_a_reading(batches) is waiting


@pytest.mark.asyncio
async def test_reading_near_its_age_limit_cannot_run_out_in_the_middle_of_a_pass(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="planning", target=18.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 25.0)
    await chamber(test_db, clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    clock.advance(minutes=tc.SENSOR_STALE_MINUTES, seconds=-1)
    await chamber(test_db, clock, 10.0)
    release = tc.release_undriven

    async def slow(*a):
        await release(*a)
        clock.advance(seconds=2)
    monkeypatch.setattr(tc, "release_undriven", slow)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on" and router.offs(COOLER) == []


@pytest.mark.asyncio
async def test_idle_status_with_a_heater_only_planned_batch_and_with_ha_off(client, test_db, clock):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="planning", cooler=None)
    set_reading(clock, 20.0)
    await chamber(test_db, clock, 10.0)
    assert (await client.get("/api/control/chamber-idle/status")).json()["active"] is True
    await enable_control(test_db, ha_enabled=False)
    assert (await client.get("/api/control/chamber-idle/status")).json()["active"] is False


# --------------------------------------------- offline or overridden plug (F7)

async def cooling_batch(db, clock, monkeypatch):
    await enable_control(db)
    b = await make_batch(db, target=19.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 21.0)
    await one_loop(monkeypatch, db, router)
    assert router.states[COOLER] == "on"
    clock.advance(minutes=6)
    return b, router


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["offline", "override off", "tripped"])
async def test_fridge_stops_at_the_target_whatever_the_heater_plug_does(test_db, clock, monkeypatch, trouble):
    b, router = await cooling_batch(test_db, clock, monkeypatch)
    if trouble == "offline":
        router.raise_get.add(HEATER)
    elif trouble == "override off":
        tc._batch_overrides[b.id] = {"heater": {"state": "off", "until": None}}
    else:  # both run, and the heater does not go off
        router.states[HEATER] = "on"
        router.fail.add((HEATER, "off"))
        await one_loop(monkeypatch, test_db, router)
        clock.advance(hours=4, minutes=1)
        set_reading(clock, 19.5)
        await one_loop(monkeypatch, test_db, router)
        assert (await tc._entity(test_db, HEATER))["locked_until"] is not None
        offs = len(router.offs(HEATER))
    for temp, expected in ((19.5, "on"), (19.0, "off")):
        set_reading(clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected
        clock.advance(minutes=6)
    if trouble == "tripped":
        assert len(router.offs(HEATER)) == offs + 2  # one for each pass


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["offline", "override off"])
async def test_heater_stops_at_the_target_whatever_the_fridge_plug_does(test_db, clock, monkeypatch, trouble):
    await enable_control(test_db)
    b, router = await heating_batch(test_db, clock, monkeypatch)
    if trouble == "offline":
        router.raise_get.add(COOLER)
    else:
        tc._batch_overrides[b.id] = {"cooler": {"state": "off", "until": None}}
    for temp, expected in ((19.9, "on"), (20.0, "off")):
        clock.advance(minutes=6)
        set_reading(clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[HEATER] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("state, temp, expected", [("on", 18.0, "on"), ("off", 21.0, "off")])
async def test_manual_setting_of_the_fridge_wins_while_the_heater_plug_is_offline(
    test_db, clock, monkeypatch, state, temp, expected
):
    b, router = await cooling_batch(test_db, clock, monkeypatch)
    tc._batch_overrides[b.id] = {"cooler": {"state": state, "until": clock() + timedelta(hours=1)}}
    router.raise_get.add(HEATER)
    set_reading(clock, temp)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == expected

    clock.advance(hours=2)  # the setting has run out: automatic again
    set_reading(clock, 18.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["heater", "cooler"])
@pytest.mark.parametrize("offline", [HEATER, COOLER])
async def test_manual_off_works_at_once_while_a_plug_is_offline(test_db, clock, monkeypatch, kind, offline):
    """One minute after the start, so inside the 5 min wait. Also for the plug that cannot be read."""
    await enable_control(test_db)
    entity, temp = (HEATER, 15.0) if kind == "heater" else (COOLER, 25.0)
    b = await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, temp)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[entity] == "on"
    clock.advance(minutes=1)
    router.raise_get.add(offline)
    tc._batch_overrides[b.id] = {kind: {"state": "off", "until": None}}
    router.fail.add((entity, "off"))
    await one_loop(monkeypatch, test_db, router)
    router.fail.clear()
    await one_loop(monkeypatch, test_db, router)  # sent again
    assert router.states[entity] == "off" and len(router.offs(entity)) == 2
    router.raise_get.discard(entity)
    for _ in range(3):  # reads off: not sent any more
        clock.advance(minutes=1)
        await one_loop(monkeypatch, test_db, router)
    assert len(router.offs(entity)) == 2


@pytest.mark.asyncio
async def test_failed_event_log_does_not_stop_the_other_switch(test_db, clock, monkeypatch):
    await enable_control(test_db)
    b, router = await cooling_batch(test_db, clock, monkeypatch)
    router.states[HEATER] = "on"
    await one_loop(monkeypatch, test_db, router)
    router.states[COOLER] = "on"
    clock.advance(minutes=6)
    router.get_seq[HEATER] = [None, None]  # offline at first, but the OFF is confirmed
    (await tc._entity(test_db, HEATER))["on_since"] = clock()
    tc._batch_overrides[b.id] = {"heater": {"state": "off", "until": None}}
    real, lost = test_db.add, []

    def add(obj):
        if isinstance(obj, tc.ControlEvent):
            lost.append(obj.action)
            raise RuntimeError("database is locked")
        real(obj)
    monkeypatch.setattr(test_db, "add", add)
    set_reading(clock, 18.0)
    await one_loop(monkeypatch, test_db, router)
    assert lost == ["heat_off", "cool_off"]
    assert (router.states[HEATER], router.states[COOLER]) == ("off", "off")


@pytest.mark.asyncio
async def test_manual_heater_start_while_the_alert_is_cleared_holds_back_the_fridge(test_db, clock, monkeypatch):
    await enable_control(test_db)
    b = await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 25.0)
    real = tc._clear_batch_alert

    async def clear(db, batch_id, alert_type):
        if alert_type == tc.AlertType.MAX_ON_EXCEEDED:
            router.states[HEATER] = "on"
            tc.sync_cached_state("on", batch_id=b.id, device_type="heater")
        await real(db, batch_id, alert_type)
    monkeypatch.setattr(tc, "_clear_batch_alert", clear)
    await one_loop(monkeypatch, test_db, router)
    assert not (router.states[HEATER] == "on" and router.states[COOLER] == "on")


@pytest.mark.asyncio
async def test_manual_heater_start_during_the_reads_holds_back_the_fridge(test_db, clock, monkeypatch):
    await enable_control(test_db)
    b = await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 25.0)
    real = router.get_state

    async def get_state(entity):
        if entity == COOLER and router.states[HEATER] == "off":
            router.states[HEATER] = "on"
            tc.sync_cached_state("on", batch_id=b.id, device_type="heater")
        return await real(entity)
    monkeypatch.setattr(router, "get_state", get_state)
    await one_loop(monkeypatch, test_db, router)
    assert not (router.states[HEATER] == "on" and router.states[COOLER] == "on")


@pytest.mark.asyncio
async def test_nothing_starts_for_a_batch_while_a_plug_is_offline(test_db, clock, monkeypatch):
    await enable_control(test_db)
    await make_batch(test_db)
    for offline, temp in ((HEATER, 25.0), (COOLER, 15.0)):
        router = FakeRouter({HEATER: "off", COOLER: "off"})
        router.raise_get.add(offline)
        set_reading(clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert "on" not in router.states.values()


@pytest.mark.asyncio
async def test_idle_fridge_starts_and_cycles_with_an_offline_heater_plug(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    router.raise_get.add(HEATER)
    for temp, expected in ((4.5, "off"), (5.0, "on"), (4.5, "on"), (4.0, "off"), (5.0, "on")):
        clock.advance(minutes=6)
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected
    assert router.calls == [(COOLER, "on"), (COOLER, "off"), (COOLER, "on")]


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["fail", "raise_on"])
async def test_running_idle_heater_that_goes_offline_gets_off_until_it_works(
    client, test_db, clock, monkeypatch, trouble
):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    await chamber(test_db, clock, 2.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[HEATER] == "on"
    router.raise_get.add(HEATER)
    getattr(router, trouble).add((HEATER, "off"))
    for temp, offs in ((3.0, 0), (6.0, 1), (6.0, 2)):
        clock.advance(minutes=1)
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert len(router.offs(HEATER)) == offs
    assert router.states[COOLER] == "on"
    status = (await client.get("/api/control/chamber-idle/status")).json()
    assert (status["heater_state"], status["cooler_state"]) == (None, "on")

    getattr(router, trouble).clear()
    for _ in range(2):  # it works now, and is not sent again when the plug reads off
        clock.advance(minutes=1)
        await chamber(test_db, clock, 6.0)
        await one_loop(monkeypatch, test_db, router)
        router.raise_get.clear()
    assert router.states[HEATER] == "off" and len(router.offs(HEATER)) == 3
    assert await on_since(test_db, HEATER) is None


@pytest.mark.asyncio
async def test_idle_fridge_stops_at_the_target_after_the_heater_trips(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "on", COOLER: "on"})
    router.fail.add((HEATER, "off"))
    await chamber(test_db, clock, 4.5)
    await one_loop(monkeypatch, test_db, router)
    clock.advance(hours=4, minutes=1)
    for temp, expected in ((4.5, "on"), (4.0, "off")):
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected
        assert (await tc._entity(test_db, HEATER))["locked_until"] is not None
        clock.advance(minutes=6)


@pytest.mark.asyncio
async def test_offline_idle_heater_still_gets_off_after_the_fridge_trips(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "on", COOLER: "on"})
    router.fail |= {(HEATER, "off"), (COOLER, "off")}
    await chamber(test_db, clock, 6.0)
    await one_loop(monkeypatch, test_db, router)
    router.raise_get.add(HEATER)
    clock.advance(hours=73)
    await chamber(test_db, clock, 6.0)
    before = len(router.offs(HEATER))
    await one_loop(monkeypatch, test_db, router)
    assert (await tc._entity(test_db, COOLER))["locked_until"] is not None
    assert len(router.offs(HEATER)) == before + 1


@pytest.mark.asyncio
async def test_very_small_idle_band_does_not_start_the_fridge_at_the_target(test_db, clock, monkeypatch):
    await enable_control(test_db, **{**IDLE, "chamber_idle_hysteresis": 0.01})
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    router.raise_get.add(HEATER)
    for temp, expected in ((4.0, "off"), (4.1, "on")):
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected


@pytest.mark.asyncio
async def test_idle_heater_does_not_start_with_an_offline_fridge_plug(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    router.raise_get.add(COOLER)
    await chamber(test_db, clock, 1.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[HEATER] == "off"


# ----------------------------------- heater and cooler never run together (F8)

@pytest.mark.asyncio
async def test_heater_waits_until_an_ignored_fridge_off_works(test_db, clock, monkeypatch):
    """Home Assistant answers OK, but the plug stays on."""
    b, router = await cooling_batch(test_db, clock, monkeypatch)
    router.ignore.add((COOLER, "off"))
    for _ in range(2):
        set_reading(clock, 15.0)
        await one_loop(monkeypatch, test_db, router)
        assert (router.states[HEATER], router.states[COOLER]) == ("off", "on")
        clock.advance(minutes=1)
    assert len(router.offs(COOLER)) == 2 and await on_since(test_db, COOLER) is not None

    router.ignore.clear()
    set_reading(clock, 15.0)
    await one_loop(monkeypatch, test_db, router)
    assert (router.states[HEATER], router.states[COOLER]) == ("on", "off")


@pytest.mark.asyncio
@pytest.mark.parametrize("reads, ok", [
    (["on", "on", "off"], True), ([None, None, "off"], True), (["on", "on", "on"], False),
    ([None, None, None], False), (["on", None, None], False), ([None, None, "on"], False),
])
async def test_off_counts_only_when_the_plug_reads_off(test_db, clock, reads, ok):
    router = FakeRouter({COOLER: "on"})
    router.get_seq[COOLER] = list(reads)
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "off") is ok
    assert router.get_seq[COOLER] == []
    # it still reads on: the record is open, so release_undriven can send the OFF again
    assert (await on_since(test_db, COOLER) is not None) is ("on" in reads and not ok)


@pytest.mark.asyncio
async def test_off_with_a_lost_answer_counts_when_the_plug_reads_off(test_db, clock):
    router = FakeRouter({COOLER: "off"})
    router.raise_on.add((COOLER, "off"))
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "off") is True


@pytest.mark.asyncio
async def test_slow_plug_cannot_hold_up_the_next_command(test_db, clock, monkeypatch):
    monkeypatch.setattr(tc, "READBACK_TIMEOUT_SECONDS", 0.05)
    router = FakeRouter({COOLER: "on"})

    async def slow(entity):
        await tc.asyncio.sleep(5)
        return "off"
    monkeypatch.setattr(router, "get_state", slow)
    async with tc.asyncio.timeout(2):
        assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "off") is False


@pytest.mark.asyncio
async def test_on_that_was_seen_before_a_timeout_counts(clock, monkeypatch):
    monkeypatch.setattr(tc, "READBACK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(tc, "READBACK_DELAYS", (0, 5))
    assert await tc._read_back(FakeRouter({HEATER: "on"}), HEATER, "off") == "on"


@pytest.mark.asyncio
@pytest.mark.parametrize("reads, fridge", [([None, None, "on", None], "off"), (["on", "on", "off"], "on")])
async def test_released_heater_that_read_on_holds_back_the_fridge(test_db, clock, monkeypatch, reads, fridge):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed", heater=None)
    await chamber(test_db, clock, 10.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    router.get_seq[HEATER] = list(reads)
    (await tc._entity(test_db, HEATER))["on_since"] = clock()
    await one_loop(monkeypatch, test_db, router)
    assert router.get_seq[HEATER] == [] and router.states[COOLER] == fridge


@pytest.mark.asyncio
async def test_fridge_waits_5_minutes_after_an_off_without_an_answer(test_db, clock):
    router = FakeRouter({COOLER: "off"})  # the OFF worked, the answer got lost
    router.raise_on.add((COOLER, "off"))
    router.raise_get.add(COOLER)
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "off", force=True) is False
    router.raise_get.clear()
    clock.advance(minutes=4)
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "on") is False
    clock.advance(minutes=2)
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "on") is True


@pytest.mark.asyncio
async def test_on_without_an_answer(test_db, clock):
    router = FakeRouter({HEATER: "on", COOLER: "off"})
    router.raise_on |= {(HEATER, "on"), (COOLER, "on")}
    router.get_seq[COOLER] = ["off", None, None]  # shows the old state, then goes offline
    # it reads on: it worked
    assert await tc._set_entity_state(router, test_db, HEATER, "heater", "on") is True
    # it cannot be read: it may run, so the record is open and an OFF follows later
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "on") is False
    assert await on_since(test_db, COOLER) is not None
    clock.advance(minutes=1)  # it may have started now, so it runs for 5 minutes
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "off") is False
    assert router.offs(COOLER) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["batch", "idle"])
@pytest.mark.parametrize("device, start, past", [(COOLER, 25.0, 1.0), (HEATER, 1.0, 25.0)])
async def test_unreadable_device_gets_off_past_the_target(test_db, clock, monkeypatch, mode, device, start, past):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="fermenting" if mode == "batch" else "completed", target=20.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    router.ignore.add((device, "off"))

    async def at(temp):
        set_reading(clock, temp)
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        clock.advance(minutes=6)
    await at(start)
    assert router.states[device] == "on"
    router.raise_get.add(device)
    await at(past)
    await at(past)
    assert len(router.offs(device)) == 2
    router.raise_get.clear()
    router.ignore.clear()
    await at(past)
    assert router.states[device] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("reads", [[None], [None, "on", None, None], [None, None, None, "on"]])
async def test_idle_fridge_waits_for_an_offline_heater_that_then_reads_on(test_db, clock, monkeypatch, reads):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "on", COOLER: "off"})
    router.ignore.add((HEATER, "off"))
    (await tc._entity(test_db, HEATER))["on_since"] = clock()
    router.get_seq[HEATER] = list(reads)
    await chamber(test_db, clock, 6.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off" and len(router.offs(HEATER)) == 1
    assert (await tc._entity(test_db, HEATER))["on_since"] is not None


@pytest.mark.asyncio
async def test_idle_fridge_stops_at_the_target_also_when_the_heater_ignores_off(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "on", COOLER: "on"})
    router.ignore.add((HEATER, "off"))
    (await tc._entity(test_db, HEATER))["on_since"] = clock()
    router.get_seq[HEATER] = [None]
    await chamber(test_db, clock, 4.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["batch", "idle"])
async def test_unreadable_fridge_still_runs_5_minutes(test_db, clock, monkeypatch, mode):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="fermenting" if mode == "batch" else "completed", target=4.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    for temp, minutes, expected in ((6.0, 1, "on"), (3.5, 3, "on"), (3.5, 2, "on"), (3.5, 1, "off")):
        set_reading(clock, temp)
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert router.states[COOLER] == expected
        router.raise_get.add(COOLER)
        clock.advance(minutes=minutes)


@pytest.mark.asyncio
async def test_heater_override_keeps_sending_the_fridge_off_while_a_plug_is_offline(test_db, clock, monkeypatch):
    b, router = await cooling_batch(test_db, clock, monkeypatch)  # 21 C, target 19 C
    router.ignore.add((COOLER, "off"))
    tc._batch_overrides[b.id] = {"heater": {"state": "on", "until": None}}
    await one_loop(monkeypatch, test_db, router)
    router.raise_get.add(COOLER)
    set_reading(clock, 21.0)
    await one_loop(monkeypatch, test_db, router)
    assert len(router.offs(COOLER)) == 2 and router.states[HEATER] == "off"


@pytest.mark.asyncio
async def test_failed_off_is_sent_again_inside_the_5_minutes(test_db, clock):
    router = FakeRouter({COOLER: "off"})
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "on") is True
    router.ignore.add((COOLER, "off"))
    clock.advance(minutes=1)
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "off", force=True) is False
    router.ignore.clear()
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "off") is True


@pytest.mark.asyncio
async def test_no_on_while_an_off_is_being_checked(test_db, clock, monkeypatch):
    router = FakeRouter({COOLER: "on"})
    answers = []
    real = router.get_state

    async def get_state(entity):
        if not answers:
            answers.append(None)
            answers[0] = await tc._set_entity_state(router, test_db, COOLER, "cooler", "on")
        return await real(entity)
    monkeypatch.setattr(router, "get_state", get_state)
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "off") is True
    assert answers == [False] and router.states[COOLER] == "off"


@pytest.mark.asyncio
async def test_manual_switch_records_a_device_that_ran(test_db, clock):
    """Started by hand, ignores OFF, and then cannot be read: the record stays open."""
    await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "on"})
    router.ignore.add((COOLER, "off"))
    router.get_seq[COOLER] = ["on", None, None, None]
    ok, _ = await tc.manual_switch(router, test_db, HEATER, "heater", "on")
    assert not ok and router.states[HEATER] == "off" and await on_since(test_db, COOLER) is not None


@pytest.mark.asyncio
async def test_stale_sensor_pass_closes_the_record_of_a_device_that_is_off(test_db, clock, monkeypatch):
    b, router = await cooling_batch(test_db, clock, monkeypatch)
    router.states[COOLER] = "off"
    clock.advance(hours=2)
    await one_loop(monkeypatch, test_db, router)
    assert await on_since(test_db, COOLER) is None


@pytest.mark.asyncio
async def test_expired_override_goes_away_while_a_plug_is_offline(test_db, clock, monkeypatch):
    b, router = await cooling_batch(test_db, clock, monkeypatch)
    tc._batch_overrides[b.id] = {"heater": {"state": "off", "until": clock() - timedelta(minutes=1)}}
    router.raise_get.add(HEATER)
    await one_loop(monkeypatch, test_db, router)
    assert not tc._batch_overrides.get(b.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("temp, override, expected", [
    (19.5, None, ("off", "on")),
    (18.5, None, ("on", "off")),
    (19.0, None, ("off", "off")),
    (19.5, "heater", ("on", "off")),
    (18.5, "cooler", ("off", "on")),
    (18.5, "heater off", ("off", "off")),
])
async def test_batch_with_both_running_keeps_only_the_needed_one(
    test_db, clock, monkeypatch, temp, override, expected
):
    await enable_control(test_db)
    b = await make_batch(test_db, target=19.0)
    router = FakeRouter({HEATER: "on", COOLER: "on"})
    if override:
        kind, _, state = override.partition(" ")
        tc._batch_overrides[b.id] = {kind: {"state": state or "on", "until": None}}
    (await tc._entity(test_db, HEATER))["last_switch"] = clock()  # only a fridge has a minimum run
    set_reading(clock, temp)
    await one_loop(monkeypatch, test_db, router)
    assert (router.states[HEATER], router.states[COOLER]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("temp, expected", [
    (4.5, ("off", "on")), (6.0, ("off", "on")), (4.0, ("off", "off")), (3.5, ("on", "off")),
])
async def test_idle_with_both_running_keeps_only_the_needed_one(test_db, clock, monkeypatch, temp, expected):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="completed")
    router = FakeRouter({HEATER: "on", COOLER: "on"})
    (await tc._entity(test_db, HEATER))["last_switch"] = clock()  # only a fridge has a minimum run
    await chamber(test_db, clock, temp)
    await one_loop(monkeypatch, test_db, router)
    assert (router.states[HEATER], router.states[COOLER]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["batch", "idle"])
async def test_stuck_heater_gets_one_off_per_pass_and_the_fridge_keeps_running(test_db, clock, monkeypatch, mode):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="fermenting" if mode == "batch" else "completed", target=4.0)
    router = FakeRouter({HEATER: "on", COOLER: "on"})
    router.ignore.add((HEATER, "off"))
    for n in (1, 2):
        set_reading(clock, 6.0)
        await chamber(test_db, clock, 6.0)
        await one_loop(monkeypatch, test_db, router)
        assert len(router.offs(HEATER)) == n and router.states[COOLER] == "on"
        assert await on_since(test_db, HEATER) is not None
        clock.advance(minutes=1)


@pytest.mark.asyncio
async def test_planned_batch_stops_at_the_target_with_a_heater_override(test_db, clock, monkeypatch):
    """A planning batch does not drive its heater, so that override must not matter."""
    await enable_control(test_db)
    b = await make_batch(test_db, status="planning", target=19.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 21.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"
    tc._batch_overrides[b.id] = {"heater": {"state": "on", "until": None}}
    clock.advance(minutes=6)
    set_reading(clock, 19.0)
    await one_loop(monkeypatch, test_db, router)
    assert (router.states[HEATER], router.states[COOLER]) == ("off", "off")
    # nor for the start of the chilling
    clock.advance(minutes=6)
    set_reading(clock, 21.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["batch", "idle"])
async def test_fridge_that_just_started_runs_5_minutes_next_to_a_manual_heater(test_db, clock, monkeypatch, mode):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="fermenting" if mode == "batch" else "completed", target=4.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    for temp, expected in ((6.0, "on"), (4.0, "on"), (4.0, "off")):
        set_reading(clock, temp)
        await chamber(test_db, clock, temp)
        await one_loop(monkeypatch, test_db, router)
        assert (router.states[HEATER], router.states[COOLER]) == ("off", expected)
        if temp == 6.0:
            router.states[HEATER] = "on"
            clock.advance(minutes=1)
        else:
            clock.advance(minutes=5)


@pytest.mark.asyncio
async def test_failed_override_off_is_sent_once_per_pass(test_db, clock, monkeypatch):
    b, router = await cooling_batch(test_db, clock, monkeypatch)
    router.ignore.add((COOLER, "off"))
    tc._batch_overrides[b.id] = {"cooler": {"state": "off", "until": None}}
    for n in (1, 2):
        await one_loop(monkeypatch, test_db, router)
        assert len(router.offs(COOLER)) == n and await on_since(test_db, COOLER) is not None


@pytest.mark.asyncio
async def test_override_cancelled_while_the_fridge_off_is_checked(test_db, clock, monkeypatch):
    b, router = await cooling_batch(test_db, clock, monkeypatch)
    tc._batch_overrides[b.id] = {"heater": {"state": "on", "until": None}}
    real = router.set_state

    async def set_state(entity, state):
        tc.set_manual_override(None, 0, batch_id=b.id, device_type="heater")
        return await real(entity, state)
    monkeypatch.setattr(router, "set_state", set_state)
    await one_loop(monkeypatch, test_db, router)
    assert (router.states[HEATER], router.states[COOLER]) == ("off", "off")


@pytest.mark.asyncio
async def test_no_manual_on_while_a_released_heater_is_checked(test_db, clock, monkeypatch):
    await enable_control(test_db)
    router = FakeRouter({HEATER: "on", COOLER: "off"})
    (await tc._entity(test_db, HEATER))["on_since"] = clock()
    real, answers = router.set_state, []

    async def set_state(entity, state):
        ok = await real(entity, state)
        if state == "off" and not answers:
            answers.append((await tc.manual_switch(router, test_db, HEATER, "heater", "on"))[0])
        return ok
    monkeypatch.setattr(router, "set_state", set_state)
    await one_loop(monkeypatch, test_db, router)
    assert answers == [False] and router.states[HEATER] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("closed_by", ["observe", "release"])
async def test_failed_off_is_forgotten_when_the_plug_reads_off(test_db, clock, monkeypatch, closed_by):
    """Otherwise the next run could be stopped inside its 5 minutes."""
    await enable_control(test_db)
    router = FakeRouter({COOLER: "on"})
    router.ignore.add((COOLER, "off"))
    assert await tc._set_entity_state(router, test_db, COOLER, "cooler", "off") is False
    router.states[COOLER] = "off"
    if closed_by == "observe":
        await tc._observe_entity(router, test_db, COOLER, "cooler")
    else:
        await one_loop(monkeypatch, test_db, router)
    assert (await tc._entity(test_db, COOLER))["failed_off"] is None


@pytest.mark.asyncio
async def test_off_that_failed_in_a_release_is_sent_again_by_control(test_db, clock, monkeypatch):
    """Control goes off and on again in the first 5 minutes of the fridge."""
    await enable_control(test_db)
    await make_batch(test_db, target=19.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 21.0)
    await one_loop(monkeypatch, test_db, router)
    router.ignore.add((COOLER, "off"))
    await tc.release_undriven(router, test_db, set())
    router.ignore.clear()
    clock.advance(minutes=1)
    set_reading(clock, 19.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["batch", "idle"])
async def test_fridge_that_just_started_is_not_stopped_early_below_the_target(test_db, clock, monkeypatch, mode):
    await enable_control(test_db, **IDLE)
    await make_batch(test_db, status="fermenting" if mode == "batch" else "completed", target=4.0)
    router = FakeRouter({HEATER: "on", COOLER: "on"})
    (await tc._entity(test_db, COOLER))["last_switch"] = clock()
    for minutes, expected in ((0, "on"), (4, "on"), (1, "off")):
        clock.advance(minutes=minutes)
        set_reading(clock, 3.5)
        await chamber(test_db, clock, 3.5)
        await one_loop(monkeypatch, test_db, router)
        assert (router.states[HEATER], router.states[COOLER]) == ("on", expected)


@pytest.mark.asyncio
async def test_override_that_moves_to_the_fridge_while_the_heater_starts(test_db, clock, monkeypatch):
    await enable_control(test_db)
    b = await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    tc.set_manual_override("on", 60, batch_id=b.id, device_type="heater")
    set_reading(clock, 19.0)
    real = router.set_state

    async def set_state(entity, state):
        tc.set_manual_override("on", 60, batch_id=b.id, device_type="cooler")
        return await real(entity, state)
    monkeypatch.setattr(router, "set_state", set_state)
    await one_loop(monkeypatch, test_db, router)
    assert (router.states[HEATER], router.states[COOLER]) == ("on", "off")
    await one_loop(monkeypatch, test_db, router)
    assert (router.states[HEATER], router.states[COOLER]) == ("off", "on")


@pytest.mark.asyncio
async def test_fridge_override_waits_when_the_heater_state_gets_lost(test_db, clock, monkeypatch):
    """A status request during the reads can clear the shown state of the heater."""
    await enable_control(test_db)
    b = await make_batch(test_db)
    router = FakeRouter({HEATER: "on", COOLER: "off"})
    tc.set_manual_override("on", 60, batch_id=b.id, device_type="cooler")
    set_reading(clock, 25.0)
    real = router.get_state

    async def get_state(entity):
        if entity == COOLER:
            tc.sync_cached_state(None, batch_id=b.id, device_type="heater")
        return await real(entity)
    monkeypatch.setattr(router, "get_state", get_state)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["batch completed", "time"])
async def test_override_that_ends_while_the_fridge_off_is_checked(test_db, clock, monkeypatch, ended_by):
    b, router = await cooling_batch(test_db, clock, monkeypatch)
    tc.set_manual_override("on", 1, batch_id=b.id, device_type="heater")
    real = router.set_state

    async def set_state(entity, state):
        if ended_by == "time":
            clock.advance(minutes=2)
        else:
            tc.cleanup_batch_state(b.id)
        return await real(entity, state)
    monkeypatch.setattr(router, "set_state", set_state)
    await one_loop(monkeypatch, test_db, router)
    assert (router.states[HEATER], router.states[COOLER]) == ("off", "off")


@pytest.mark.asyncio
async def test_a_paused_batch_does_not_give_the_fridge_to_idle_mode(client, test_db, clock, monkeypatch):
    """F5: beer ferments, so idle mode must not cool it to 4 C."""
    await enable_control(test_db, **IDLE)
    b = await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 26.0)
    await chamber(test_db, clock, 20.0)
    woken = []
    monkeypatch.setattr(tc, "_trigger_immediate_check", lambda: woken.append(1))
    b.rest_below_since = clock()
    await test_db.commit()
    assert (await client.put(f"/api/batches/{b.id}", json={"readings_paused": True})).status_code == 200
    await test_db.refresh(b)
    assert woken and b.rest_below_since is None  # the hold of the rest rule starts again too
    since = b.readings_pause_changed_at
    assert (await client.put(f"/api/batches/{b.id}", json={"readings_paused": True})).status_code == 200
    await test_db.refresh(b)
    assert b.readings_pause_changed_at == since and len(woken) == 1  # no change, no new pause
    await one_loop(monkeypatch, test_db, router)
    assert ("switch.beer_cooling", "on") not in router.calls and router.states == {HEATER: "off", COOLER: "off"}
