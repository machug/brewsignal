"""F1: release switches when nothing controls them anymore.

Drives the real temperature_control_loop() with a fake Home Assistant router
and a controllable clock.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest

from backend import temp_controller as tc
from backend.models import (
    Batch, ChamberReading, ControlEntityState, Device,
)
from backend.routers.config import set_config_value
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
async def test_release_failure_does_not_stop_control(test_db, clock, monkeypatch):
    """A rollback in the release step must not break control of a live batch."""
    await enable_control(test_db)
    await make_batch(test_db)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 15.0)

    real = tc._entity_state

    class Broken(dict):
        def items(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(tc, "_entity_state", Broken())
    await one_loop(monkeypatch, test_db, router)
    monkeypatch.setattr(tc, "_entity_state", real)
    assert router.states[HEATER] == "on"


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
async def test_fridge_goes_off_when_idle_is_off_or_has_no_sensor(test_db, clock, monkeypatch):
    await enable_control(test_db, **IDLE)  # idle on, but no chamber reading at all
    b = await make_batch(test_db, target=2.0)
    router = FakeRouter({HEATER: "off", COOLER: "off"})
    set_reading(clock, 10.0)
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "on"
    b.status = "completed"
    await test_db.commit()
    await one_loop(monkeypatch, test_db, router)
    assert router.states[COOLER] == "off"
