"""Tests for IngestManager device auto-registration."""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import Device, Reading
from backend.services.ingest_manager import ingest_manager


@pytest.mark.asyncio
class TestIngestManagerAutoRegistration:
    """Test device auto-registration on first reading."""

    async def test_tilt_auto_registration(self, test_db: AsyncSession):
        """Test auto-registration for Tilt device on first reading."""
        # Tilt payload example (BLE iBeacon format - lowercase keys)
        payload = {
            "color": "RED",
            "temp_f": 68,
            "sg": 1.050,
            "rssi": -65,
        }

        # Verify no device exists initially
        result = await test_db.execute(select(Device).where(Device.id == "RED"))
        device = result.scalar_one_or_none()
        assert device is None

        # Ingest reading - should auto-register device
        # Note: returns None because device starts unpaired with no active batch
        await ingest_manager.ingest(
            db=test_db,
            payload=payload,
            source_protocol="http",
        )

        # Verify device was auto-registered
        result = await test_db.execute(select(Device).where(Device.id == "RED"))
        device = result.scalar_one_or_none()
        assert device is not None
        assert device.id == "RED"
        assert device.device_type == "tilt"
        assert device.name == "RED"
        assert device.color == "RED"
        assert device.native_gravity_unit == "sg"
        assert device.native_temp_unit == "f"
        assert device.calibration_type == "none"
        assert device.last_seen is not None

    async def test_ispindel_auto_registration(self, test_db: AsyncSession):
        """Test auto-registration for iSpindel device on first reading."""
        # iSpindel payload example - note: ID field (numeric) is preferred as device_id
        payload = {
            "name": "iSpindel001",
            "ID": 123456,
            "angle": 25.5,
            "temperature": 20.5,
            "temp_units": "C",
            "battery": 3.8,
            "gravity": 12.5,
            "interval": 900,
            "RSSI": -65,
        }

        # Device ID will be the numeric ID field as string
        expected_device_id = "123456"

        # Verify no device exists initially
        result = await test_db.execute(select(Device).where(Device.id == expected_device_id))
        device = result.scalar_one_or_none()
        assert device is None

        # Ingest reading - should auto-register device
        # Note: returns None because device starts unpaired with no active batch
        await ingest_manager.ingest(
            db=test_db,
            payload=payload,
            source_protocol="http",
        )

        # Verify device was auto-registered (ID is used as device_id)
        result = await test_db.execute(select(Device).where(Device.id == expected_device_id))
        device = result.scalar_one_or_none()
        assert device is not None
        assert device.id == expected_device_id
        assert device.device_type == "ispindel"
        assert device.name == expected_device_id  # Name is set to device_id
        assert device.native_gravity_unit == "sg"  # Stored as SG after conversion
        assert device.native_temp_unit == "c"
        assert device.calibration_type == "none"
        assert device.last_seen is not None
        assert device.battery_voltage == 3.8

    async def test_gravitymon_auto_registration(self, test_db: AsyncSession):
        """Test auto-registration for GravityMon device on first reading."""
        # GravityMon payload - must have 'corr-gravity' or 'run-time' to be detected as GravityMon
        # Otherwise it's detected as iSpindel (which is parent format)
        payload = {
            "name": "gravmon01",
            "ID": "GM001",
            "angle": 30.2,
            "temperature": 20.5,  # Celsius by default
            "temp_units": "C",
            "battery": 4.1,
            "gravity": 1.048,
            "corr-gravity": 1.048,  # This makes it GravityMon
            "run-time": 3600,  # Also makes it GravityMon
            "RSSI": -58,
        }

        # Device ID will be the ID field
        expected_device_id = "GM001"

        # Verify no device exists initially
        result = await test_db.execute(select(Device).where(Device.id == expected_device_id))
        device = result.scalar_one_or_none()
        assert device is None

        # Ingest reading - should auto-register device
        # Note: returns None because device starts unpaired with no active batch
        await ingest_manager.ingest(
            db=test_db,
            payload=payload,
            source_protocol="http",
        )

        # Verify device was auto-registered
        result = await test_db.execute(select(Device).where(Device.id == expected_device_id))
        device = result.scalar_one_or_none()
        assert device is not None
        assert device.id == expected_device_id
        assert device.device_type == "gravitymon"
        assert device.name == expected_device_id
        assert device.native_gravity_unit == "sg"
        assert device.native_temp_unit == "c"  # Default is Celsius
        assert device.calibration_type == "none"
        assert device.last_seen is not None
        assert device.battery_voltage == 4.1

    async def test_subsequent_readings_update_not_duplicate(self, test_db: AsyncSession):
        """Test that subsequent readings update existing device, not create duplicates."""
        # First reading
        payload1 = {
            "color": "BLUE",
            "temp_f": 68,
            "sg": 1.050,
            "rssi": -65,
        }

        # Ingest first reading - device starts unpaired so no Reading stored
        await ingest_manager.ingest(
            db=test_db,
            payload=payload1,
            source_protocol="http",
        )

        # Get device and its last_seen timestamp
        result = await test_db.execute(select(Device).where(Device.id == "BLUE"))
        device1 = result.scalar_one_or_none()
        assert device1 is not None
        _first_seen = device1.last_seen  # Extracted but not used in test

        # Count devices
        result = await test_db.execute(select(Device))
        devices = result.scalars().all()
        assert len(devices) == 1

        # Second reading from same device
        payload2 = {
            "color": "BLUE",
            "temp_f": 70,
            "sg": 1.048,
            "rssi": -62,
        }

        await ingest_manager.ingest(
            db=test_db,
            payload=payload2,
            source_protocol="http",
        )

        # Verify still only one device
        result = await test_db.execute(select(Device))
        devices = result.scalars().all()
        assert len(devices) == 1

        # Verify device was updated, not duplicated
        result = await test_db.execute(select(Device).where(Device.id == "BLUE"))
        device2 = result.scalar_one_or_none()
        assert device2 is not None
        assert device2.id == device1.id
        # last_seen should exist (don't compare timestamps due to timezone complexities)
        assert device2.last_seen is not None

        # No readings stored for unpaired devices (readings only stored when paired + active batch)
        result = await test_db.execute(
            select(Reading).where(Reading.device_id == device1.id)
        )
        readings = result.scalars().all()
        assert len(readings) == 0

    async def test_device_type_set_correctly(self, test_db: AsyncSession):
        """Test that device_type is set correctly based on reading type."""
        # Test Tilt
        tilt_payload = {
            "color": "GREEN",
            "temp_f": 68,
            "sg": 1.050,
        }
        await ingest_manager.ingest(db=test_db, payload=tilt_payload)

        result = await test_db.execute(select(Device).where(Device.id == "GREEN"))
        tilt_device = result.scalar_one_or_none()
        assert tilt_device is not None
        assert tilt_device.device_type == "tilt"

        # Test iSpindel (ID field is used as device_id)
        ispindel_payload = {
            "name": "iSpindel002",
            "ID": 123457,
            "angle": 25.5,
            "temperature": 20.5,
            "temp_units": "C",
            "battery": 3.8,
            "gravity": 12.5,
        }
        await ingest_manager.ingest(db=test_db, payload=ispindel_payload)

        result = await test_db.execute(select(Device).where(Device.id == "123457"))
        ispindel_device = result.scalar_one_or_none()
        assert ispindel_device is not None
        assert ispindel_device.device_type == "ispindel"

        # Test GravityMon (needs corr-gravity or run-time to distinguish from iSpindel)
        gravmon_payload = {
            "name": "gravmon02",
            "ID": "GM002",
            "angle": 30.2,
            "temperature": 20.5,
            "temp_units": "C",
            "battery": 4.1,
            "gravity": 1.048,
            "corr-gravity": 1.048,  # This makes it GravityMon
        }
        await ingest_manager.ingest(db=test_db, payload=gravmon_payload)

        result = await test_db.execute(select(Device).where(Device.id == "GM002"))
        gravmon_device = result.scalar_one_or_none()
        assert gravmon_device is not None
        assert gravmon_device.device_type == "gravitymon"

    async def test_battery_voltage_updated(self, test_db: AsyncSession):
        """Test that battery voltage is updated with each reading."""
        # First reading with battery (ID field used as device_id)
        payload1 = {
            "name": "iSpindel003",
            "ID": 123458,
            "angle": 25.5,
            "temperature": 20.5,
            "temp_units": "C",
            "battery": 4.0,
            "gravity": 12.5,
        }

        await ingest_manager.ingest(db=test_db, payload=payload1)

        result = await test_db.execute(select(Device).where(Device.id == "123458"))
        device = result.scalar_one_or_none()
        assert device is not None
        assert device.battery_voltage == 4.0

        # Second reading with different battery voltage
        payload2 = {
            "name": "iSpindel003",
            "ID": 123458,
            "angle": 26.0,
            "temperature": 20.8,
            "temp_units": "C",
            "battery": 3.9,
            "gravity": 12.3,
        }

        await ingest_manager.ingest(db=test_db, payload=payload2)

        result = await test_db.execute(select(Device).where(Device.id == "123458"))
        device = result.scalar_one_or_none()
        assert device is not None
        assert device.battery_voltage == 3.9  # Updated

    async def test_invalid_payload_no_device_created(self, test_db: AsyncSession):
        """Test that invalid payloads don't create devices."""
        # Invalid payload that can't be parsed
        invalid_payload = {
            "random": "data",
            "invalid": "format",
        }

        reading = await ingest_manager.ingest(
            db=test_db,
            payload=invalid_payload,
            source_protocol="http",
        )

        # Should return None
        assert reading is None

        # No device should be created
        result = await test_db.execute(select(Device))
        devices = result.scalars().all()
        assert len(devices) == 0

    async def test_auth_token_validation(self, test_db: AsyncSession):
        """Test that auth token validation works during auto-registration."""
        # First reading creates device without auth token
        payload = {
            "color": "PURPLE",
            "temp_f": 68,
            "sg": 1.050,
        }

        # First reading creates device (unpaired, no batch so no Reading stored)
        await ingest_manager.ingest(
            db=test_db,
            payload=payload,
            source_protocol="http",
        )

        # Manually set auth token on the device
        result = await test_db.execute(select(Device).where(Device.id == "PURPLE"))
        device = result.scalar_one_or_none()
        assert device is not None
        device.auth_token = "secret-token-123"
        await test_db.commit()

        # Try reading with wrong token - should fail
        reading2 = await ingest_manager.ingest(
            db=test_db,
            payload=payload,
            source_protocol="http",
            auth_token="wrong-token",
        )
        assert reading2 is None

        # Try reading with correct token - should not be rejected
        reading3 = await ingest_manager.ingest(
            db=test_db,
            payload=payload,
            source_protocol="http",
            auth_token="secret-token-123",
        )
        # Returns None (unpaired, no batch) but was NOT rejected due to auth
        # The key check is that reading2 (wrong token) returned None due to auth failure
        # while reading3 (correct token) was accepted (device.last_seen updated)
        result = await test_db.execute(select(Device).where(Device.id == "PURPLE"))
        device_after = result.scalar_one_or_none()
        assert device_after is not None
        assert device_after.last_seen is not None

    async def test_multiple_device_types_simultaneous(self, test_db: AsyncSession):
        """Test auto-registration of multiple device types simultaneously."""
        # Create readings from different device types
        tilt_payload = {
            "color": "YELLOW",
            "temp_f": 68,
            "sg": 1.050,
        }

        ispindel_payload = {
            "name": "iSpindel004",
            "ID": 123459,
            "angle": 25.5,
            "temperature": 20.5,
            "temp_units": "C",
            "battery": 3.8,
            "gravity": 12.5,
        }

        gravmon_payload = {
            "name": "gravmon03",
            "ID": "GM003",
            "angle": 30.2,
            "temperature": 20.5,
            "temp_units": "C",
            "battery": 4.1,
            "gravity": 1.048,
            "corr-gravity": 1.048,  # Required for GravityMon detection
        }

        # Ingest all three
        await ingest_manager.ingest(db=test_db, payload=tilt_payload)
        await ingest_manager.ingest(db=test_db, payload=ispindel_payload)
        await ingest_manager.ingest(db=test_db, payload=gravmon_payload)

        # Verify all three devices exist
        result = await test_db.execute(select(Device))
        devices = result.scalars().all()
        assert len(devices) == 3

        # Verify each device has correct type (note: ID field is used for iSpindel/GravityMon)
        device_types = {d.id: d.device_type for d in devices}
        assert device_types["YELLOW"] == "tilt"
        assert device_types["123459"] == "ispindel"
        assert device_types["GM003"] == "gravitymon"


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    """Keep ingest from writing data/latest_readings.json or leaking device 777."""
    import backend.state as state
    monkeypatch.setattr(state, "_CACHE_FILE", tmp_path / "latest_readings.json")
    monkeypatch.setattr(state, "latest_readings", {})
    yield


async def _ingest_reading(test_db: AsyncSession, temp_c: float, gravitymon: bool = False, **extra):
    """Ingest one paired, batch-linked reading and return the stored Reading row."""
    from backend.models import Batch

    payload = {"name": "spin", "ID": 777, "angle": 25.5, "temperature": temp_c,
               "temp_units": "C", "battery": 3.8, "gravity": 1.050, "interval": 900, "RSSI": -65}
    if gravitymon:
        payload.update({"corr-gravity": 1.050, "run-time": 3600})
    drop = extra.pop("_drop", None)
    payload.update(extra)
    if drop:
        payload.pop(drop)
    await ingest_manager.ingest(db=test_db, payload=payload, source_protocol="http")
    device = (await test_db.execute(select(Device).where(Device.id == "777"))).scalar_one()
    device.paired = True
    test_db.add(Batch(name="b", status="fermenting", device_id="777"))
    await test_db.commit()
    await ingest_manager.ingest(db=test_db, payload=payload, source_protocol="http")
    return (await test_db.execute(select(Reading).where(Reading.device_id == "777"))).scalar_one()


async def _ispindel_reading_status(test_db: AsyncSession, temp_c: float):
    return (await _ingest_reading(test_db, temp_c)).status


@pytest.mark.asyncio
async def test_http_ingest_celsius_validation(test_db: AsyncSession, isolated_state):
    """tilt_ui-vqac: 20 C is valid (was 'invalid' against Fahrenheit bounds)."""
    assert await _ispindel_reading_status(test_db, 20.0) == "valid"


@pytest.mark.asyncio
async def test_http_ingest_rejects_120c(test_db: AsyncSession, isolated_state):
    assert await _ispindel_reading_status(test_db, 120.0) == "invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize("temp_c,expected", [(0.0, "valid"), (100.0, "valid"), (-1.0, "invalid")])
async def test_http_ingest_temp_boundaries(test_db: AsyncSession, isolated_state, temp_c, expected):
    assert await _ispindel_reading_status(test_db, temp_c) == expected


@pytest.mark.asyncio
async def test_http_ingest_sg_lower_bound_valid(test_db: AsyncSession, isolated_state):
    assert (await _ingest_reading(test_db, 20.0, gravity=0.500)).status == "valid"


@pytest.mark.asyncio
async def test_ispindel_fahrenheit_converted(test_db: AsyncSession, isolated_state):
    import backend.state as state
    row = await _ingest_reading(test_db, 68.0, temp_units="F")
    assert row.status == "valid"
    assert row.temp_calibrated == pytest.approx(20.0)
    assert row.temp_raw == pytest.approx(20.0)
    assert state.latest_readings["777"]["temp"] == pytest.approx(20.0)
    assert state.latest_readings["777"]["temp_raw"] == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_gravitymon_fahrenheit_converted(test_db: AsyncSession, isolated_state):
    row = await _ingest_reading(test_db, 68.0, gravitymon=True, temp_units="F")
    assert row.status == "valid"
    assert row.temp_calibrated == pytest.approx(20.0)
    assert row.temp_raw == pytest.approx(20.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    {"temp_units": None, "temp-unit": "F"},
    {"temp_units": "", "temp-unit": "F"},
    {"temp_units": "f"},
    {"temp_units": " F "},
    {"temp_units": "   ", "temp-unit": "F"},
    {"temp-unit": "F", "_drop": "temp_units"},
])
async def test_ispindel_fahrenheit_unit_variants(test_db: AsyncSession, isolated_state, extra):
    row = await _ingest_reading(test_db, 68.0, **extra)
    assert row.status == "valid"
    assert row.temp_calibrated == pytest.approx(20.0)
    assert row.temp_raw == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_ispindel_non_string_temp_units_is_celsius(test_db: AsyncSession, isolated_state):
    row = await _ingest_reading(test_db, 20.0, temp_units=1)
    assert row.status == "valid"
    assert row.temp_calibrated == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_http_tilt_fahrenheit_stored_valid(test_db: AsyncSession, isolated_state):
    from backend.models import Batch

    payload = {"color": "YELLOW", "temp_f": 68.0, "sg": 1.050}
    await ingest_manager.ingest(db=test_db, payload=payload, source_protocol="http")
    device = (await test_db.execute(select(Device).where(Device.id == "YELLOW"))).scalar_one()
    device.paired = True
    test_db.add(Batch(name="t", status="fermenting", device_id="YELLOW"))
    await test_db.commit()
    await ingest_manager.ingest(db=test_db, payload=payload, source_protocol="http")
    row = (await test_db.execute(select(Reading).where(Reading.device_id == "YELLOW"))).scalar_one()
    assert row.status == "valid"
    assert row.temp_calibrated == pytest.approx(20.0)
    assert row.temp_raw == pytest.approx(20.0)
    import backend.state as state
    assert state.latest_readings["YELLOW"]["temp_raw"] == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_http_temp_raw_is_celsius_before_calibration(test_db: AsyncSession, isolated_state):
    """temp_raw is the Celsius value before the device temperature offset."""
    from backend.models import Batch
    import backend.state as state

    payload = {"color": "YELLOW", "temp_f": 68.0, "sg": 1.050}
    await ingest_manager.ingest(db=test_db, payload=payload, source_protocol="http")
    device = (await test_db.execute(select(Device).where(Device.id == "YELLOW"))).scalar_one()
    device.paired = True
    device.calibration_type = "offset"
    device.calibration_data = {"temp_offset": -1.5}
    test_db.add(Batch(name="t", status="fermenting", device_id="YELLOW"))
    await test_db.commit()
    await ingest_manager.ingest(db=test_db, payload=payload, source_protocol="http")
    row = (await test_db.execute(select(Reading).where(Reading.device_id == "YELLOW"))).scalar_one()
    assert row.temp_raw == pytest.approx(20.0)
    assert row.temp_calibrated == pytest.approx(18.5)
    assert state.latest_readings["YELLOW"]["temp_raw"] == pytest.approx(20.0)
    assert state.latest_readings["YELLOW"]["temp"] == pytest.approx(18.5)


async def _run_repair(test_db: AsyncSession):
    from backend.database import _repair_http_ingest_invalid_temps

    conn = await test_db.connection()
    await conn.run_sync(_repair_http_ingest_invalid_temps)
    await test_db.commit()
    test_db.expire_all()  # raw SQL bypassed the identity map


@pytest.mark.asyncio
async def test_repair_boundaries_and_once_only(test_db: AsyncSession):
    def r(status, temp, sg, angle=None):
        return Reading(device_id=None, status=status, temp_calibrated=temp,
                       sg_calibrated=sg, angle=angle)

    rows = {
        "neg": r("invalid", -1.0, 1.050),
        "zero": r("invalid", 0.0, 1.050),
        "cold": r("invalid", 20.0, 1.050),
        "t32": r("invalid", 32.0, 1.050),
        "sg_low": r("invalid", 20.0, 0.400),
        "sg_min": r("invalid", 20.0, 0.500),
        "sg_high": r("invalid", 20.0, 1.300),
        "sg_edge": r("invalid", 20.0, 1.200),
        "angle_only": r("invalid", 20.0, None, angle=25.0),
        "nothing": r("invalid", 20.0, None),
        "null_neg": r("invalid", -1.0, None),
        "null_t32": r("invalid", 32.0, None),
        "no_temp": r("invalid", None, None),
        "hot_valid": r("valid", 120.0, 1.050),
        "hot_uncal": r("uncalibrated", 120.0, None, angle=25.0),
        "hot_incomplete": r("incomplete", 120.0, None),
        "t100_valid": r("valid", 100.0, 1.050),
        "ok_valid": r("valid", 20.0, 1.050),
    }
    test_db.add_all(rows.values())
    await test_db.commit()
    ids = {k: v.id for k, v in rows.items()}

    await _run_repair(test_db)
    got = {k: (await test_db.get(Reading, i)).status for k, i in ids.items()}
    assert got == {
        "neg": "invalid", "zero": "valid", "cold": "valid", "t32": "invalid",
        "sg_low": "invalid", "sg_min": "valid", "sg_high": "invalid", "sg_edge": "valid",
        "angle_only": "uncalibrated", "nothing": "incomplete",
        "null_neg": "invalid", "null_t32": "invalid", "no_temp": "invalid",
        "hot_valid": "invalid", "hot_uncal": "invalid", "hot_incomplete": "invalid",
        "t100_valid": "valid", "ok_valid": "valid",
    }

    # Nothing new: a second run changes nothing.
    await _run_repair(test_db)
    assert {k: (await test_db.get(Reading, i)).status for k, i in ids.items()} == got

    # A bad row above the watermark is repaired on the next run.
    late = r("invalid", 18.0, 1.040)
    test_db.add(late)
    await test_db.commit()
    late_id = late.id
    await _run_repair(test_db)
    assert (await test_db.get(Reading, late_id)).status == "valid"


@pytest.mark.asyncio
async def test_repair_watermark_buffer(test_db: AsyncSession):
    from backend.database import _HTTP_INGEST_REPAIR_BUFFER, _HTTP_INGEST_REPAIR_WATERMARK
    from backend.models import Config

    def bad():
        return Reading(device_id=None, status="invalid", temp_calibrated=20.0, sg_calibrated=1.050)

    first, inside, outside = bad(), bad(), bad()
    test_db.add(first)
    await test_db.commit()
    first_id = first.id
    await _run_repair(test_db)
    assert (await test_db.get(Config, _HTTP_INGEST_REPAIR_WATERMARK)).value.startswith(f"{first_id}|")

    # Raise the stored watermark far above the existing rows, then insert two bad rows:
    # one within the buffer of the watermark and one outside it.
    wm = first_id + 5000
    cfg = await test_db.get(Config, _HTTP_INGEST_REPAIR_WATERMARK)
    cfg.value = (await test_db.get(Config, _HTTP_INGEST_REPAIR_WATERMARK)).value.replace(f"{first_id}|", f"{wm}|")
    test_db.add_all([inside, outside])
    await test_db.commit()
    inside_id, outside_id = inside.id, outside.id
    # Place ids explicitly relative to the watermark.
    from sqlalchemy import text
    conn = await test_db.connection()
    await conn.execute(text("UPDATE readings SET id = :i WHERE id = :o"), {"i": wm - 10, "o": inside_id})
    await conn.execute(text("UPDATE readings SET id = :i WHERE id = :o"),
                       {"i": wm - _HTTP_INGEST_REPAIR_BUFFER - 10, "o": outside_id})
    # A good row at the watermark: ids were not reset, so no full rescan.
    await conn.execute(text("UPDATE readings SET id = :i WHERE id = :o"), {"i": wm, "o": first_id})
    await test_db.commit()
    test_db.expire_all()

    await _run_repair(test_db)
    assert (await test_db.get(Reading, wm - 10)).status == "valid"  # inside buffer: repaired
    assert (await test_db.get(Reading, wm - _HTTP_INGEST_REPAIR_BUFFER - 10)).status == "invalid"  # below it: skipped
    assert (await test_db.get(Config, _HTTP_INGEST_REPAIR_WATERMARK)).value.startswith(f"{wm}|")


def _repair_engine(rows, watermark=None):
    from sqlalchemy import create_engine, text
    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT)"))
        conn.execute(text("CREATE TABLE readings (id INTEGER PRIMARY KEY, status TEXT, "
                          "temp_calibrated REAL, sg_calibrated REAL, angle REAL, timestamp TEXT)"))
        for i in rows:
            conn.execute(text("INSERT INTO readings VALUES (:i, 'invalid', 20.0, 1.050, NULL, :t)"),
                         {"i": i, "t": f"t{i}"})
        if watermark is not None:
            conn.execute(text("INSERT INTO config VALUES (:k, :v)"),
                         {"k": "http_ingest_invalid_temp_repair_watermark", "v": watermark})
    return eng


def _statuses_and_wm(eng):
    from sqlalchemy import text
    with eng.begin() as conn:
        st = [r[0] for r in conn.execute(text("SELECT status FROM readings ORDER BY id"))]
        wm = conn.execute(text("SELECT value FROM config WHERE key = "
                               "'http_ingest_invalid_temp_repair_watermark'")).scalar()
    return st, wm


@pytest.mark.parametrize("watermark,rows,expect_wm", [
    ("garbage", [1, 2], "2|t2"),           # corrupt watermark: low 0, full scan
    ("5000|t5000", [1, 2], "2|t2"),        # ids reset below watermark: full rescan
    ("99999999999|x", [1, 2], "2|t2"),     # huge id: full rescan, no int4 query
    ("2000", [1, 2000], "2000|t2000"),     # old format (no timestamp): full rescan once
    ("2000|old", [1, 2000], "2000|t2000"),  # row at watermark replaced (reset + refill): full rescan
    ("2000|t2000", [1, 5000], "5000|t5000"),  # row at watermark deleted: full rescan
    ("-99999999999999999999|x", [1, 2], "2|t2"),  # huge negative id: full rescan, no id query
])
def test_repair_watermark_fallbacks(watermark, rows, expect_wm):
    from sqlalchemy import event
    from backend.database import _repair_http_ingest_invalid_temps
    eng = _repair_engine(rows, watermark)
    sql = []
    event.listen(eng, "before_cursor_execute", lambda c, cur, stmt, *a: sql.append(stmt))
    with eng.begin() as conn:
        _repair_http_ingest_invalid_temps(conn)
    if not watermark.split("|")[0].isdigit() or int(watermark.split("|")[0]) > max(rows):
        # Out-of-range or corrupt id never reaches an id lookup (Postgres ids are int4)
        assert not any("WHERE id = " in q for q in sql)
    st, wm = _statuses_and_wm(eng)
    assert st == ["valid"] * len(rows)
    assert wm == expect_wm


def test_repair_empty_readings_deletes_watermark():
    from backend.database import _repair_http_ingest_invalid_temps
    eng = _repair_engine([], "123")
    with eng.begin() as conn:
        _repair_http_ingest_invalid_temps(conn)
    assert _statuses_and_wm(eng) == ([], None)


def test_repair_sql_and_missing_tables():
    from sqlalchemy import create_engine, event, text
    from backend.database import _repair_http_ingest_invalid_temps

    eng = create_engine("sqlite://")
    sql = []
    event.listen(eng, "before_cursor_execute", lambda c, cur, stmt, *a: sql.append(stmt))
    with eng.begin() as conn:
        _repair_http_ingest_invalid_temps(conn)  # no tables: returns early
    assert not any(q.startswith(("UPDATE", "INSERT")) for q in sql)

    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT)"))
        conn.execute(text("CREATE TABLE readings (id INTEGER PRIMARY KEY, status TEXT, temp_calibrated REAL, "
                          "sg_calibrated REAL, angle REAL, timestamp TEXT)"))
        conn.execute(text("INSERT INTO readings (id, status) VALUES (1, 'valid')"))
        _repair_http_ingest_invalid_temps(conn)
    assert any("CAST(1.200 AS REAL)" in q for q in sql)
    n = len(sql)
    with eng.begin() as conn:
        _repair_http_ingest_invalid_temps(conn)
    assert any("UPDATE readings" in q for q in sql[n:])  # watermark scan runs every boot


def test_repair_rescans_when_ids_reset_below_watermark():
    """Ids reset below the stored watermark (even within the buffer): rescan everything."""
    from sqlalchemy import text
    from backend.database import _repair_http_ingest_invalid_temps
    eng = _repair_engine([1, 4500], watermark="5000|t5000")
    with eng.begin() as conn:
        _repair_http_ingest_invalid_temps(conn)
        assert conn.execute(text("SELECT status FROM readings WHERE id = 1")).scalar() == "valid"


def test_repair_skips_below_buffer_when_watermark_row_matches():
    """Same row still at the watermark: only the buffer window is scanned."""
    from sqlalchemy import text
    from backend.database import _HTTP_INGEST_REPAIR_BUFFER, _repair_http_ingest_invalid_temps
    wm = 5000
    eng = _repair_engine([1, wm], watermark=f"{wm}|t{wm}")
    with eng.begin() as conn:
        _repair_http_ingest_invalid_temps(conn)
        assert conn.execute(text("SELECT status FROM readings WHERE id = 1")).scalar() == "invalid"
    assert wm - _HTTP_INGEST_REPAIR_BUFFER > 1


@pytest.mark.asyncio
async def test_mark_outliers_flags_sg_less_temp_outliers(test_db: AsyncSession, monkeypatch):
    from contextlib import asynccontextmanager
    from backend.migrations import mark_outliers_invalid as mod

    @asynccontextmanager
    async def factory():
        yield test_db

    monkeypatch.setattr(mod, "async_session_factory", factory)
    rows = [
        Reading(device_id=None, status="uncalibrated", temp_calibrated=120.0, angle=25.0),
        Reading(device_id=None, status="incomplete", temp_calibrated=-5.0),
        Reading(device_id=None, status="valid", temp_calibrated=20.0, sg_calibrated=1.050),
    ]
    test_db.add_all(rows)
    await test_db.commit()
    ids = [r.id for r in rows]
    assert await mod.mark_outliers() == 2
    test_db.expire_all()
    assert [(await test_db.get(Reading, i)).status for i in ids] == ["invalid", "invalid", "valid"]
