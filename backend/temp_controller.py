"""Background task for temperature control.

Supports multiple control backends via the device control abstraction layer:
- Home Assistant (existing)
- Direct Shelly HTTP (planned - tilt_ui-amh)
- Gateway relay (planned - tilt_ui-123)
"""

import asyncio
import json
import logging
import os
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, update

from .database import async_session_factory
from .models import Batch, ControlEntityState, ControlEvent, AmbientReading, FermentationAlert, Reading, Recipe, serialize_datetime_to_utc
from .routers.config import get_config_value
from .services.alert_service import AlertSeverity, AlertType, _clear_alert, _upsert_alert
from .services.device_control import (
    get_device_router,
    init_device_router,
    RouterConfig,
    DeviceControlRouter,
)
from .websocket import manager as ws_manager

logger = logging.getLogger(__name__)

_controller_task: asyncio.Task | None = None
CONTROL_INTERVAL_SECONDS = 60
MIN_CYCLE_MINUTES = 5  # Minimum time between state changes of one switch (compressor protection)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


# Safety limits (tilt_ui-f50x). Override with environment variables.
# Stale sensor: a Tilt broadcasts every few seconds, so 15 min is ~100+ missed
# readings. Slower devices (RAPT/iSpindel-class, 5-15 min cadence) get 3x.
SENSOR_STALE_MINUTES = _env_float("BREWSIGNAL_SENSOR_STALE_MINUTES", 15)
# Heater adds ~1.1 C/h to the wort, so 4 h continuous is ~4 C of heating: a
# runaway, not a normal run. A fridge legitimately runs for days during a
# cold crash (wort moves only ~0.35 C/h), so the cooler has a progress rule plus
# a long absolute backstop instead.
MAX_HEATER_ON_MINUTES = _env_float("BREWSIGNAL_MAX_HEATER_ON_MINUTES", 240)
MAX_COOLER_ON_MINUTES = _env_float("BREWSIGNAL_MAX_COOLER_ON_MINUTES", 4320)  # 72 h absolute backstop
# Cooler "no progress" rule: a cold crash legitimately runs the cooler for days
# (wort cools ~0.35 C/h), so the cooler trips only when it has been on for this
# long without the wort cooling by at least the minimum progress.
COOLER_NO_PROGRESS_MINUTES = _env_float("BREWSIGNAL_COOLER_NO_PROGRESS_MINUTES", 360)
COOLER_MIN_PROGRESS_C = _env_float("BREWSIGNAL_COOLER_MIN_PROGRESS_C", 0.5)
# After a max-on trip the device may not be turned on again for this long.
MAX_ON_LOCKOUT_MINUTES = _env_float("BREWSIGNAL_MAX_ON_LOCKOUT_MINUTES", 30)
# After a failed 'on' command, wait this long before trying 'on' again.
FAILURE_BACKOFF_MINUTES = _env_float("BREWSIGNAL_FAILURE_BACKOFF_MINUTES", 5)
# Waits (seconds) before each read of a switch after a command: some plugs report late.
READBACK_DELAYS = (0, 1, 2)
READBACK_TIMEOUT_SECONDS = 10  # for all reads together, so a slow answer cannot hold up the next command


# Automatic diacetyl rest (tilt_ui-ml8e): gravity must stay at or below the trigger
# for this long before the rule fires, unless the batch sets its own hold time.
# Krausen and CO2 bubbles make single hydrometer readings unreliable. Not an
# environment setting on purpose: the batch form shows and saves this same
# default, so the two cannot disagree. The per-batch field is the knob.
REST_HOLD_HOURS_DEFAULT = 3.0
# Below this batch target the brewer is cold crashing, not fermenting (lagers
# ferment at 7 C and up). The rest rule must never heat a cold crash.
REST_MIN_ACTIVE_TARGET_C = 5.0
# Finished beer does not go below about 0.990. A lower reading is not beer.
REST_MIN_PLAUSIBLE_SG = 0.980
# How long a stored (anomaly-checked) reading can veto the live gravity. Longer
# than the default 15 min storage interval, so there is always one in the window.
REST_STORED_READING_WINDOW = timedelta(minutes=45)


def _now() -> datetime:
    """Controller clock (monkeypatched in tests)."""
    return datetime.now(timezone.utc)


# Per-ENTITY switch bookkeeping, persisted in control_entity_state:
# {entity_id: {"last_switch", "on_since", "locked_until", "fail_until"}}
# "failed_off": what the switch read after the last OFF, if not "off" (in memory only).
_entity_state: dict[str, dict] = {}

# After an OFF that could not be confirmed (it may have worked), and set by
# release_undriven: no ON for this switch (name without ha://) before this time.
# Apart from the records above, so that a failed DB load or save cannot lose it.
_no_on_until: dict[str, datetime] = {}

# Track per-batch heater states to avoid redundant API calls
# Keys are batch_id, values are {"state": "on"/"off", "last_change": datetime}
_batch_heater_states: dict[int, dict] = {}

# Track per-batch cooler states (same structure as heater states)
_batch_cooler_states: dict[int, dict] = {}

# Track per-batch manual overrides
# Keys are batch_id, values are {"state": "on"/"off", "until": datetime or None}
_batch_overrides: dict[int, dict] = {}

# Track pitch-ready notifications sent (to avoid spamming)
# Keys are batch_id, values are True if notification already sent
_pitch_ready_sent: dict[int, bool] = {}

# Track chamber idle heater/cooler state
_idle_heater_state: dict = {}   # {"state": "on"/"off", "last_change": datetime}
_idle_cooler_state: dict = {}

# Track HA config to detect changes


def cleanup_batch_state(batch_id: int) -> None:
    """Clean up runtime state for a batch (called when batch leaves fermenting/conditioning status)."""
    if batch_id in _batch_heater_states:
        logger.debug(f"Cleaning up heater state for batch {batch_id}")
        del _batch_heater_states[batch_id]
    if batch_id in _batch_cooler_states:
        logger.debug(f"Cleaning up cooler state for batch {batch_id}")
        del _batch_cooler_states[batch_id]
    if batch_id in _batch_overrides:
        logger.debug(f"Cleaning up override for batch {batch_id}")
        del _batch_overrides[batch_id]
_last_ha_url: Optional[str] = None
_last_ha_token: Optional[str] = None

# Event to trigger immediate control check (for override)
_wake_event: asyncio.Event | None = None


async def _wait_or_wake(seconds: float) -> None:
    """Sleep for specified seconds, but wake early if _wake_event is set."""
    global _wake_event
    if _wake_event is None:
        await asyncio.sleep(seconds)
        return

    try:
        await asyncio.wait_for(_wake_event.wait(), timeout=seconds)
        _wake_event.clear()  # Reset for next wait
    except asyncio.TimeoutError:
        pass  # Normal timeout, continue


def _trigger_immediate_check() -> None:
    """Wake the control loop to run immediately."""
    global _wake_event
    if _wake_event is not None:
        _wake_event.set()


async def _send_pitch_ready_notification(batch: Batch, wort_temp: float, target_temp: float) -> None:
    """Send a WebSocket notification that wort has reached pitch temperature.

    This is called when a batch in "planning" status reaches its target temp
    during pre-pitch chilling.
    """
    batch_id = batch.id

    # Check if we already sent notification for this batch
    if _pitch_ready_sent.get(batch_id):
        return

    # Mark as sent to avoid spamming
    _pitch_ready_sent[batch_id] = True

    logger.info(
        f"Batch {batch_id} ({batch.name}): Pitch temperature reached! "
        f"Wort: {wort_temp:.1f}°C, Target: {target_temp:.1f}°C"
    )

    # Broadcast via WebSocket
    try:
        await ws_manager.broadcast({
            "type": "pitch_ready",
            "batch_id": batch_id,
            "batch_name": batch.name,
            "wort_temp": round(wort_temp, 1),
            "target_temp": round(target_temp, 1),
            "message": f"🍺 Ready to pitch! {batch.name} has reached {wort_temp:.1f}°C",
            "timestamp": serialize_datetime_to_utc(datetime.now(timezone.utc)),
        })
    except Exception as e:
        logger.warning(f"Failed to send pitch_ready notification: {e}")


def get_device_temp(device_id: str) -> Optional[float]:
    """Get the latest wort temperature for a specific device.

    Returns temperature in Celsius (calibrated if available).
    """
    from .state import latest_readings

    if not device_id or device_id not in latest_readings:
        return None

    reading = latest_readings[device_id]
    # Calibrated temp, or raw temp if not available (explicit None check: 0.0 C is valid)
    temp = reading.get("temp")
    return temp if temp is not None else reading.get("temp_raw")


def get_latest_tilt_temp() -> Optional[float]:
    """Get the latest wort temperature from any active Tilt.

    Returns temperature in Celsius (calibrated if available).
    """
    # Import here to avoid circular imports
    from .state import latest_readings

    if not latest_readings:
        return None

    # Get the most recently seen Tilt
    latest = None
    latest_time = None

    for reading in latest_readings.values():
        last_seen_str = reading.get("last_seen")
        if last_seen_str:
            try:
                last_seen = datetime.fromisoformat(last_seen_str.replace("Z", "+00:00"))
                if latest_time is None or last_seen > latest_time:
                    latest_time = last_seen
                    latest = reading
            except (ValueError, TypeError):
                continue

    if latest:
        # Return calibrated temp, or raw temp if not available
        return latest.get("temp") or latest.get("temp_raw")

    return None


def get_latest_tilt_id() -> Optional[str]:
    """Get the ID of the most recently active Tilt."""
    from .state import latest_readings

    if not latest_readings:
        return None

    latest_id = None
    latest_time = None

    for tilt_id, reading in latest_readings.items():
        last_seen_str = reading.get("last_seen")
        if last_seen_str:
            try:
                last_seen = datetime.fromisoformat(last_seen_str.replace("Z", "+00:00"))
                if latest_time is None or last_seen > latest_time:
                    latest_time = last_seen
                    latest_id = tilt_id
            except (ValueError, TypeError):
                continue

    return latest_id


async def get_latest_ambient_temp(db) -> Optional[float]:
    """Get the most recent ambient temperature reading."""
    from sqlalchemy import desc

    result = await db.execute(
        select(AmbientReading.temperature)
        .where(AmbientReading.temperature.isnot(None))
        .order_by(desc(AmbientReading.timestamp))
        .limit(1)
    )
    row = result.scalar_one_or_none()
    return row


async def get_latest_chamber_temp(db) -> Optional[float]:
    """Get the most recent chamber temperature reading."""
    from sqlalchemy import desc
    from .models import ChamberReading

    result = await db.execute(
        select(ChamberReading.temperature)
        .where(ChamberReading.temperature.isnot(None))
        .order_by(desc(ChamberReading.timestamp))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def log_control_event(
    db,
    action: str,
    wort_temp: Optional[float],
    ambient_temp: Optional[float],
    target_temp: Optional[float],
    device_id: Optional[str],
    batch_id: Optional[int] = None,
) -> None:
    """Log a control event to the database. Never raises: the next switch command must still go out."""
    event = ControlEvent(
        action=action,
        wort_temp=wort_temp,
        ambient_temp=ambient_temp,
        target_temp=target_temp,
        device_id=device_id,
        batch_id=batch_id,
    )
    try:
        db.add(event)
        await db.commit()
    except Exception as e:
        logger.error(f"Could not log control event {action}: {e}")
        try:
            await db.rollback()
        except Exception:
            pass

    # Broadcast event via WebSocket
    await ws_manager.broadcast_json({
        "type": "control_event",
        "action": action,
        "wort_temp": wort_temp,
        "ambient_temp": ambient_temp,
        "target_temp": target_temp,
        "batch_id": batch_id,
        "timestamp": serialize_datetime_to_utc(datetime.now(timezone.utc))
    })

    batch_info = f", batch_id={batch_id}" if batch_id else ""
    logger.info(f"Control event: {action} (wort={wort_temp}, target={target_temp}{batch_info})")


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    """SQLite hands back naive datetimes; everything here is UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


async def _entity(db, entity_id: str) -> dict:
    """Return the (lazily DB-loaded) switch record for an entity."""
    ent = _entity_state.get(entity_id)
    if ent is None:
        ent = {"last_switch": None, "on_since": None, "locked_until": None, "fail_until": None,
               "ref_temp": None, "ref_at": None, "ref_source": None, "failed_off": None}
        try:
            row = await db.get(ControlEntityState, entity_id)
            if row is not None:
                ent["last_switch"] = _utc(row.last_switch_at)
                ent["on_since"] = _utc(row.on_since)
                ent["locked_until"] = _utc(row.locked_until)
                ent["ref_temp"] = row.progress_ref_temp
                ent["ref_at"] = _utc(row.progress_ref_at)
                ent["ref_source"] = row.progress_ref_source
        except Exception as e:
            # Unknown history: fall back to "never switched". Logged, not fatal.
            logger.error(f"Could not load persisted switch state for {entity_id}: {e}")
        _entity_state[entity_id] = ent
    return ent


async def _persist_entity(db, entity_id: str) -> None:
    """Write the entity's switch record to the DB. Never raises."""
    ent = _entity_state[entity_id]
    try:
        await db.merge(ControlEntityState(
            entity_id=entity_id,
            last_switch_at=ent["last_switch"],
            on_since=ent["on_since"],
            locked_until=ent["locked_until"],
            progress_ref_temp=ent["ref_temp"],
            progress_ref_at=ent["ref_at"],
            progress_ref_source=ent["ref_source"],
        ))
        await db.commit()
    except Exception as e:
        logger.error(f"Could not persist switch state for {entity_id}: {e}")
        try:
            await db.rollback()
        except Exception:
            pass


async def _read_state(router: DeviceControlRouter, entity_id: str) -> Optional[str]:
    """Read actual device state; None on unavailable or error."""
    try:
        state = await router.get_state(entity_id)
    except Exception as e:
        logger.error(f"Failed to read state of {entity_id}: {e}")
        return None
    return state if state in ("on", "off") else None


async def _read_back(router: DeviceControlRouter, entity_id: str, wanted: str) -> Optional[str]:
    """State after a command. Reads again for a few seconds while the wanted state does not show.
    Without it: "on" if any read showed on, else None if any read failed, else "off"."""
    seen = set()
    try:
        async with asyncio.timeout(READBACK_TIMEOUT_SECONDS):
            for delay in READBACK_DELAYS:
                await asyncio.sleep(delay)
                actual = await _read_state(router, entity_id)
                if actual == wanted:
                    return actual
                seen.add(actual)
    except TimeoutError:
        logger.error(f"{entity_id}: reading the state after a command took too long")
        seen.add(None)
    return "on" if "on" in seen else None if None in seen else "off"


async def _set_entity_state(
    router: DeviceControlRouter,
    db,
    entity_id: str,
    kind: str,
    state: str,
    force: bool = False,
) -> bool:
    """Single choke point for every switch command.

    - min-cycle is per ENTITY and persisted (honoured across restarts and when
      two batches share a switch); `force` skips it (overrides, safety-offs)
    - 'on' is refused during a max-on lockout, even when forced
    - after a failed 'on' no further 'on' is attempted for FAILURE_BACKOFF_MINUTES
      ('off' is always allowed: it is the safe direction)
    - 'off' succeeds only when the switch then reads 'off': Home Assistant answers
      OK also when the plug ignores the command, and an answer can get lost (F8)
    """
    ent = await _entity(db, entity_id)
    now = _now()
    name = entity_id.removeprefix("ha://")

    # An OFF that did not work is sent again without the wait
    if not force and not (state == "off" and ent["failed_off"]) and ent["last_switch"] is not None:
        elapsed = now - ent["last_switch"]
        if elapsed < timedelta(minutes=MIN_CYCLE_MINUTES):
            remaining = MIN_CYCLE_MINUTES - elapsed.total_seconds() / 60
            logger.debug(f"{entity_id}: not switching to '{state}' - min cycle ({remaining:.1f} min remaining)")
            return False

    if state == "on":
        if now < _no_on_until.get(name, now):
            logger.warning(f"{entity_id}: not turning on yet - an OFF is not confirmed or an old heater still runs")
            return False
        if ent["locked_until"] is not None and now < ent["locked_until"]:
            logger.warning(f"{entity_id}: refusing 'on' - max-on lockout until {ent['locked_until'].isoformat()}")
            return False
        if ent["fail_until"] is not None and now < ent["fail_until"]:
            logger.debug(f"{entity_id}: not retrying 'on' - backing off after a failed command")
            return False
        ent["failed_off"] = None  # a new run
    else:
        _no_on_until[name] = now + timedelta(minutes=MIN_CYCLE_MINUTES)  # also while the reads below wait

    try:
        success = await router.set_state(entity_id, state)
    except Exception as e:
        logger.error(f"{entity_id}: set_state('{state}') raised: {e}")
        success = False
    actual = None
    if state == "off" or not success:
        actual = await _read_back(router, entity_id, state)
        success = actual == state
    now = _now()  # the switch changed during the awaits above, not before them

    if success:
        # A redundant "on" for a device that is already on is not a transition:
        # keep the original continuous-on start (else repeated "on" requests
        # would postpone the max-on cutoff forever) and the min-cycle clock.
        already_on = state == "on" and ent["on_since"] is not None
        if not already_on:
            ent["last_switch"] = now
        ent["on_since"] = (ent["on_since"] if already_on else now) if state == "on" else None
        ent["fail_until"] = ent["failed_off"] = None
        if state == "off":
            _no_on_until.pop(name, None)  # last_switch protects it now
            ent["ref_temp"] = ent["ref_at"] = ent["ref_source"] = None  # progress reference starts fresh next run
        await _persist_entity(db, entity_id)
    elif state == "off":
        # The record stays open, so the OFF is sent again. It may have worked: protect the compressor
        ent["failed_off"] = actual or "unreadable"
        logger.error(f"{entity_id}: OFF not confirmed, the switch is {ent['failed_off']}")
        _no_on_until[name] = now + timedelta(minutes=MIN_CYCLE_MINUTES)
        if actual == "on" and ent["on_since"] is None:
            ent["on_since"] = now
            await _persist_entity(db, entity_id)
    else:
        ent["fail_until"] = now + timedelta(minutes=FAILURE_BACKOFF_MINUTES)
        if actual is None and ent["on_since"] is None:
            ent["on_since"] = ent["last_switch"] = now  # it may run: an open record gets an OFF later
            await _persist_entity(db, entity_id)
    return success


async def set_heater_state_for_batch(
    router: DeviceControlRouter,
    entity_id: str,
    state: str,
    db,
    batch_id: int,
    wort_temp: float,
    ambient_temp: Optional[float],
    target_temp: float,
    device_id: Optional[str],
    force: bool = False
) -> bool:
    """Turn heater on or off for a specific batch and log the event."""
    last_state = _batch_heater_states.get(batch_id, {}).get("state")
    logger.debug(f"Batch {batch_id}: Attempting to set heater to '{state}' (entity: {entity_id})")

    success = await _set_entity_state(router, db, entity_id, "heater", state, force=force)
    action = "heat_on" if state == "on" else "heat_off"

    if success:
        _batch_heater_states[batch_id] = {
            "state": state,
            "last_change": _now(),
            "entity_id": entity_id,
        }
        logger.info(f"Batch {batch_id}: Heater state changed: {last_state} -> {state}")
        await log_control_event(db, action, wort_temp, ambient_temp, target_temp, device_id, batch_id)
    else:
        logger.error(f"Batch {batch_id}: Heater not set to '{state}' (entity: {entity_id})")

    return success


async def set_cooler_state_for_batch(
    router: DeviceControlRouter,
    entity_id: str,
    state: str,
    db,
    batch_id: int,
    wort_temp: float,
    ambient_temp: Optional[float],
    target_temp: float,
    device_id: Optional[str],
    force: bool = False
) -> bool:
    """Turn cooler on or off for a specific batch and log the event."""
    last_state = _batch_cooler_states.get(batch_id, {}).get("state")
    logger.debug(f"Batch {batch_id}: Attempting to set cooler to '{state}' (entity: {entity_id})")

    success = await _set_entity_state(router, db, entity_id, "cooler", state, force=force)
    action = "cool_on" if state == "on" else "cool_off"

    if success:
        _batch_cooler_states[batch_id] = {
            "state": state,
            "last_change": _now(),
            "entity_id": entity_id,
        }
        logger.info(f"Batch {batch_id}: Cooler state changed: {last_state} -> {state}")
        await log_control_event(db, action, wort_temp, ambient_temp, target_temp, device_id, batch_id)
    else:
        logger.error(f"Batch {batch_id}: Cooler not set to '{state}' (entity: {entity_id})")

    return success


# ---------------------------------------------------------------------------
# Safety helpers (tilt_ui-f50x, tilt_ui-8d49)
# ---------------------------------------------------------------------------

async def _raise_alert(
    db, batch: Batch, alert_type: str, message: str, severity: str = AlertSeverity.CRITICAL,
    context: Optional[str] = None,
) -> None:
    """Persist (upsert) an alert on the batch (critical unless stated). Never raises."""
    try:
        await _upsert_alert(
            db, batch.id, batch.device_id, alert_type, severity,
            message, context, None, _now(),
        )
        await db.commit()
    except Exception as e:
        logger.error(f"Batch {batch.id}: could not persist {alert_type} alert: {e}")
        try:
            await db.rollback()
        except Exception:
            pass


async def _clear_batch_alert(db, batch_id: int, alert_type: str) -> None:
    try:
        if await _clear_alert(db, batch_id, alert_type, _now()):
            await db.commit()
    except Exception as e:
        logger.error(f"Batch {batch_id}: could not clear {alert_type} alert: {e}")
        try:
            await db.rollback()
        except Exception:
            pass


def get_device_reading_time(device_id: str, received: bool = False) -> Optional[datetime]:
    """Timestamp of the cached reading for a device, or None if missing or unparseable.
    With `received`, the time it came in, by our own clock (state.update_reading)."""
    from .state import latest_readings

    reading = latest_readings.get(device_id) if device_id else None
    if not reading:
        return None
    ts = reading.get("received_at") if received else reading.get("last_seen") or reading.get("timestamp")
    if not ts:
        return None
    try:
        return _utc(datetime.fromisoformat(str(ts).replace("Z", "+00:00")))
    except (ValueError, TypeError):
        return None


def get_device_reading_age(device_id: str) -> Optional[timedelta]:
    """Age of the cached reading for a device, or None if it cannot be trusted.

    None (= treat as stale) when the reading or its timestamp is missing or
    unparseable, or is more than 5 min in the FUTURE (a Pi that booted with a
    wrong clock would otherwise see an old cached reading as fresh).
    """
    seen = get_device_reading_time(device_id)
    if seen is None:
        return None
    age = _now() - seen
    if age < timedelta(minutes=-5):
        return None
    return age


def _stale_limit(device_id: str) -> timedelta:
    """Tilt broadcasts every few seconds; RAPT/iSpindel-class devices report
    every 5-15 min, so they get 3x the threshold to avoid false trips."""
    from .state import latest_readings

    dtype = (latest_readings.get(device_id) or {}).get("device_type", "tilt")
    mult = 1 if dtype == "tilt" else 3
    return timedelta(minutes=SENSOR_STALE_MINUTES * mult)


# After Resume the hydrometer needs some time to reach the beer temperature. This also
# covers a reading that was taken before Resume and came in after it.
RESUME_SETTLE = timedelta(minutes=5)


def _pause_hides_reading(batch) -> bool:
    """True if the cached reading may come from a hydrometer out of the beer (F5):
    the readings are paused, or no reading came in since RESUME_SETTLE after Resume.

    Only from fermenting on: a planned batch has no Pause/Resume button, so a flag
    left on it does not count.
    """
    if batch.status not in ACTIVE_STATUSES:
        return False
    if batch.readings_paused:
        return True
    resumed = _utc(batch.readings_pause_changed_at)
    if resumed is None:
        return False
    settled = resumed + RESUME_SETTLE
    if _now() <= settled:
        return True
    if not batch.device_id:
        return False  # no reading will come: do not refuse a manual ON for ever
    seen = get_device_reading_time(batch.device_id)
    received = get_device_reading_time(batch.device_id, received=True) or seen
    # The device clock can be ahead, so both times must be after the wait and not in the future.
    return seen is None or min(seen, received) <= settled or received > _now()


def _max_on_minutes(kind: str) -> float:
    return MAX_HEATER_ON_MINUTES if kind == "heater" else MAX_COOLER_ON_MINUTES


async def _observe_entity(
    router, db, entity_id: str, kind: str, temp: Optional[float] = None,
    source: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Read the real state and track the continuous on-run.

    Returns (state, trip). state is None when unavailable. trip is None, or the
    reason the device must be forced off: "max_on" (heater 4 h; cooler 72 h
    absolute backstop) or "no_progress" (cooler on >= 6 h without the wort
    cooling by 0.5 C; `temp` is the temperature being controlled and `source` identifies where it
    comes from, so a reference from another sensor is discarded).
    A switch found 'on' with no recorded start (manual toggle in HA, or a
    record lost) starts counting now.
    """
    state = await _read_state(router, entity_id)
    ent = await _entity(db, entity_id)
    trip = None
    now = _now()
    if state == "on":
        dirty = False
        if ent["on_since"] is None:
            ent["on_since"] = now
            dirty = True
        elif now - ent["on_since"] > timedelta(minutes=_max_on_minutes(kind)):
            trip = "max_on"
        if kind == "cooler" and temp is not None and trip is None:
            if ent["ref_at"] is None or ent["ref_temp"] is None or ent["ref_source"] != source:
                # no reference, or it came from another sensor (idle chamber air vs
                # a batch's wort, or a different device): start over
                ent["ref_temp"], ent["ref_at"], ent["ref_source"] = temp, now, source
                dirty = True
            elif temp <= ent["ref_temp"] - COOLER_MIN_PROGRESS_C:
                ent["ref_temp"], ent["ref_at"] = temp, now
                dirty = True
            elif now - ent["ref_at"] >= timedelta(minutes=COOLER_NO_PROGRESS_MINUTES):
                trip = "no_progress"
        if dirty:
            await _persist_entity(db, entity_id)
    elif state == "off":
        ent["failed_off"] = None
        if ent["on_since"] is not None or ent["ref_at"] is not None:
            ent["on_since"] = None
            ent["ref_temp"] = ent["ref_at"] = ent["ref_source"] = None
            await _persist_entity(db, entity_id)
    return state, trip


def _trip_message(prefix: str, kind: str, entity: str, trip: str) -> str:
    if trip == "no_progress":
        return (
            f"{prefix}: cooler {entity} ran {COOLER_NO_PROGRESS_MINUTES / 60:g} h without the wort cooling "
            f"by {COOLER_MIN_PROGRESS_C:g} C; forced OFF and locked out for {MAX_ON_LOCKOUT_MINUTES:g} min. "
            f"Check the sensor is in the beer."
        )
    return (
        f"{prefix}: {kind} {entity} has been on continuously for more than "
        f"{_max_on_minutes(kind) / 60:g} h; forced OFF and locked out for {MAX_ON_LOCKOUT_MINUTES:g} min. "
        f"Check the temperature sensor."
    )


async def _start_lockout(db, entity_id: str) -> None:
    ent = await _entity(db, entity_id)
    ent["locked_until"] = _now() + timedelta(minutes=MAX_ON_LOCKOUT_MINUTES)
    await _persist_entity(db, entity_id)


async def _ensure_batch_off(
    router, db, batch_id: int, kind: str, entity_id: str,
    wort_temp: Optional[float], ambient_temp, target_temp, device_id,
) -> bool:
    """Force one entity off (bypasses min-cycle). True if confirmed off."""
    state, _ = await _observe_entity(router, db, entity_id, kind)  # also opens or closes its record
    if state == "off":
        return True
    setter = set_heater_state_for_batch if kind == "heater" else set_cooler_state_for_batch
    return await setter(
        router, entity_id, "off", db, batch_id,
        wort_temp, ambient_temp, target_temp, device_id, force=True,
    )


ACTIVE_STATUSES = ("fermenting", "conditioning")


def find_equipment_conflicts(batches) -> dict[int, dict]:
    """Detect batches that share a heater/cooler switch or a sensor.

    Returns {batch_id: {"messages": [...], "force_off": bool}} for every batch
    that must NOT be driven. A pre-pitch 'planning' batch that collides with
    exactly one fermenting/conditioning batch loses (it is skipped, the active
    batch keeps its equipment). Any other collision blocks all members
    (force_off=True). Either way the caller switches off whatever a loser drives
    that no non-conflicted batch uses.
    """
    groups: dict[tuple[str, str], list] = {}
    for b in batches:
        keys = set()
        heater = None if b.status in ("planning", "brewing") else b.heater_entity_id
        for e in (heater, b.cooler_entity_id):
            if e:
                keys.add(("equipment", e))
        if b.device_id:
            keys.add(("sensor", b.device_id))
        for k in keys:
            groups.setdefault(k, []).append(b)

    result: dict[int, dict] = {}
    for (ns, ident), members in groups.items():
        if len(members) < 2:
            continue
        active = [m for m in members if m.status in ACTIVE_STATUSES]
        if len(active) == 1:
            losers, force_off = [m for m in members if m.status not in ACTIVE_STATUSES], False
        else:
            losers, force_off = members, True
        what = "switch" if ns == "equipment" else "sensor"
        for m in losers:
            info = result.setdefault(m.id, {"messages": [], "force_off": False})
            others = ", ".join(
                f"batch {o.id} ({o.name or 'unnamed'})" for o in members if o.id != m.id
            )
            info["messages"].append(f"{what} '{ident}' is also used by {others}")
            info["force_off"] = info["force_off"] or force_off
    return result


def _driven_roles(b) -> list[tuple[str, str]]:
    """(kind, entity) pairs the controller actually drives for this batch.
    Pre-pitch chilling (planning/brewing) only ever drives the cooler."""
    roles = []
    if b.heater_entity_id and b.status not in ("planning", "brewing"):
        roles.append(("heater", b.heater_entity_id))
    if b.cooler_entity_id:
        roles.append(("cooler", b.cooler_entity_id))
    return roles


async def _handle_conflicted_batch(
    router, db, batch, info: dict, driven_entities: set[str],
) -> None:
    """Do not drive a batch whose equipment/sensor is shared. Alert, and switch
    off whatever it drives unless a non-conflicted batch legitimately uses that
    switch. A conflict loser (e.g. a planning batch already chilling) therefore
    cannot leave its equipment running unsupervised."""
    msg = f"Batch {batch.id} ({batch.name or 'unnamed'}) not controlled: " + "; ".join(info["messages"])
    logger.error(msg)
    await _raise_alert(db, batch, AlertType.EQUIPMENT_CONFLICT, msg)
    for kind, entity in _driven_roles(batch):
        if entity not in driven_entities:
            await _ensure_batch_off(router, db, batch.id, kind, entity, None, None, batch.temp_target, batch.device_id)


_BATCH_FIELDS = (
    "id", "name", "status", "device_id", "heater_entity_id", "cooler_entity_id",
    "temp_target", "temp_hysteresis",
    "recipe_id", "measured_og", "readings_paused", "readings_pause_changed_at", "expected_og", "expected_fg",
    "rest_trigger_percent", "rest_temp_target", "rest_hold_hours",
    "rest_below_since", "rest_confirmed_at", "rest_hold_trigger_sg", "rest_fired_at",
)


def rest_trigger_sg(og: Optional[float], fg: Optional[float], percent: Optional[float]) -> Optional[float]:
    """Gravity at which the diacetyl rest starts: `percent` of the way from OG down to expected FG."""
    if not og or not fg or percent is None or og <= fg:
        return None
    return og - (og - fg) * percent / 100.0


# Everything the rest rule's decision reads from the batch row. Each write the
# rule makes is conditional on these still holding the values this cycle read,
# so an edit through the API always wins and is evaluated on the next cycle.
_REST_DECISION_FIELDS = (
    "status", "device_id", "recipe_id", "measured_og", "readings_paused", "readings_pause_changed_at", "temp_target",
    "expected_og", "expected_fg",
    "rest_trigger_percent", "rest_temp_target", "rest_hold_hours", "rest_fired_at",
)


def _rest_unchanged(batch) -> list:
    conds = [Batch.id == batch.id]
    for name in _REST_DECISION_FIELDS:
        value, col = getattr(batch, name), getattr(Batch, name)
        conds.append(col.is_(None) if value is None else col == value)
    return conds


async def _rest_gravities(db, batch) -> tuple[Optional[float], Optional[float]]:
    """OG (measured, else the batch's expected) and expected FG for the rest rule.

    Fermenting batches read their snapshot; planning/brewing read the recipe live.
    """
    from .services.recipe_stats import batch_expected_fg, batch_expected_og, recipe_with_ingredients_stmt

    recipe = None
    if batch.recipe_id is not None and (batch.status or "planning") in ("planning", "brewing"):
        recipe = (await db.execute(
            recipe_with_ingredients_stmt().where(Recipe.id == batch.recipe_id)
        )).scalar_one_or_none()
    return batch_expected_og(batch, recipe), batch_expected_fg(batch, recipe)


async def controller_running(db) -> bool:
    """True when the control loop actually runs its cycle (and so the rest
    rule): the same switches and HA settings it checks before each cycle."""
    return bool(
        await get_config_value(db, "temp_control_enabled")
        and await get_config_value(db, "ha_enabled")
        and await get_config_value(db, "ha_url")
        and await get_config_value(db, "ha_token")
    )


async def get_rest_rule_status(db, batch, controller_on: bool = True) -> Optional[dict]:
    """Read-only view of the rest rule for the batch page (tilt_ui-og8s). None when
    the rule is off. Uses the same inputs, in the same order, as apply_rest_rule,
    so the page shows what the controller will act on.

    state: started | inactive (the controller does not run the rule now: control
    switched off, batch not fermenting or not driven, or cold crashing) | blocked
    (no OG/FG) | holding (gravity at or below the trigger, hold running) | waiting
    """
    if batch.rest_trigger_percent is None or batch.rest_temp_target is None:
        return None
    og, fg = await _rest_gravities(db, batch)
    trigger = rest_trigger_sg(og, fg, batch.rest_trigger_percent)
    driven = bool(batch.device_id and (batch.heater_entity_id or batch.cooler_entity_id))
    if driven and batch.rest_fired_at is None:
        # A batch in an equipment conflict is not driven, and the rule is not run for it.
        driven = (await db.execute(
            select(FermentationAlert.id).where(
                FermentationAlert.batch_id == batch.id,
                FermentationAlert.alert_type == AlertType.EQUIPMENT_CONFLICT,
                FermentationAlert.cleared_at.is_(None),
            ).limit(1)
        )).first() is None
    if batch.rest_fired_at is not None:
        state = "started"
    elif not controller_on or not driven or batch.status != "fermenting" or batch.temp_target is None:
        state = "inactive"
    elif trigger is None:
        state = "blocked"
    elif batch.temp_target < REST_MIN_ACTIVE_TARGET_C:
        state = "inactive"
    elif batch.rest_below_since is not None:
        state = "holding"
    else:
        state = "waiting"
    return {
        "state": state,
        "trigger_percent": batch.rest_trigger_percent,
        "trigger_sg": trigger,
        "rest_temp": batch.rest_temp_target,
        # The rule only raises: a target already at or above the rest temperature is left alone
        "will_raise": batch.temp_target is not None and batch.temp_target < batch.rest_temp_target,
        "hold_hours": batch.rest_hold_hours if batch.rest_hold_hours is not None else REST_HOLD_HOURS_DEFAULT,
        "below_since": serialize_datetime_to_utc(batch.rest_below_since) if state == "holding" else None,
        "fired_at": serialize_datetime_to_utc(batch.rest_fired_at),
    }


async def _save_rest_hold(
    db, batch, since: Optional[datetime], confirmed: Optional[datetime], trigger: Optional[float],
) -> bool:
    """Persist the rest rule's hold timer. False when the batch was edited through
    the API since this cycle read it: the caller must then stop."""
    result = await db.execute(
        update(Batch).where(*_rest_unchanged(batch)).values(
            rest_below_since=since, rest_confirmed_at=confirmed, rest_hold_trigger_sg=trigger,
            updated_at=Batch.updated_at,  # bookkeeping, not an edit: updated_at orders lists and drives sync
        )
    )
    await db.commit()
    batch.rest_below_since, batch.rest_confirmed_at, batch.rest_hold_trigger_sg = since, confirmed, trigger
    return result.rowcount == 1


async def apply_rest_rule(db, batch, ambient_temp: Optional[float] = None) -> None:
    """Automatic diacetyl rest (tilt_ui-ml8e). Deterministic and one-shot.

    When a fermenting batch's gravity has stayed at or below the trigger for the
    hold time, raise the batch target to rest_temp_target, exactly once. The
    rule can fire late but not early: any cycle without a trustworthy reading at
    or below the trigger restarts the hold, and so does a gap between confirmed
    checks longer than the sensor stale limit (outage, clock step). A short
    restart (a deploy) keeps the hold, because the hold start and the last
    confirmed check are stored on the batch. The rule never lowers a target and
    never acts on a cold-crash target.
    After it fires, the rule is finished: the brewer owns temp_target again.
    """
    if (
        batch.rest_trigger_percent is None
        or batch.rest_temp_target is None
        or batch.rest_fired_at is not None
        or batch.status != "fermenting"
        or batch.temp_target is None  # the API requires a batch target with the rule
    ):
        await _clear_batch_alert(db, batch.id, AlertType.REST_BLOCKED)
        return

    from .state import latest_readings

    # Gravity, its flags, its timestamp and its age are all taken here, with no
    # await in between, so they belong to one broadcast. A broadcast that
    # arrives during the database calls below is judged on the next cycle.
    device_id = batch.device_id
    reading = latest_readings.get(device_id) if device_id else None
    seen = get_device_reading_time(device_id) if device_id else None
    age = get_device_reading_age(device_id) if device_id else None
    sg = None
    if (
        reading
        and not _pause_hides_reading(batch)
        and not reading.get("is_anomaly")
        and age is not None
        and age <= _stale_limit(device_id)
    ):
        sg = reading.get("sg")
        if sg is not None and sg < REST_MIN_PLAUSIBLE_SG:
            sg = None  # hydrometer in air, in sanitiser or not calibrated

    og, fg = await _rest_gravities(db, batch)
    trigger = rest_trigger_sg(og, fg, batch.rest_trigger_percent)
    if trigger is None:
        # Do not fail silently: the brewer expects a rest that will never start.
        await _raise_alert(
            db, batch, AlertType.REST_BLOCKED,
            "Automatic diacetyl rest cannot start: it needs an original gravity and the recipe's expected "
            f"final gravity (OG {og or 'missing'}, FG {fg or 'missing'}). Link a recipe with OG and FG, "
            "or switch the rule off and raise the target by hand.",
            AlertSeverity.WARNING,
        )
    else:
        await _clear_batch_alert(db, batch.id, AlertType.REST_BLOCKED)

    if sg is not None and trigger is not None and sg <= trigger:
        # The live cache only carries the anomaly flag for the one broadcast that
        # was stored (a Tilt broadcasts every few seconds, storage runs every 15
        # min by default). The stored reading keeps its checks, so use it too:
        # a recent stored reading that is an anomaly, invalid, or above the
        # trigger means the live value is not trusted this cycle.
        last = (await db.execute(
            select(Reading.timestamp, Reading.is_anomaly, Reading.status, Reading.sg_calibrated)
            .where(Reading.batch_id == batch.id)
            .order_by(Reading.timestamp.desc())
            .limit(1)
        )).first()
        if (
            last is not None
            and timedelta(0) <= _now() - _utc(last.timestamp) <= REST_STORED_READING_WINDOW
            and (
                last.is_anomaly
                or last.status != "valid"
                or (last.sg_calibrated is not None and last.sg_calibrated > trigger)
            )
        ):
            sg = None

    if (
        sg is None or trigger is None or sg > trigger
        or batch.temp_target < REST_MIN_ACTIVE_TARGET_C  # brewer is cold crashing: do not heat
    ):
        if batch.rest_below_since is not None:
            await _save_rest_hold(db, batch, None, None, None)
        return

    # The hold is timed in reading timestamps, not wall clock: a cached reading
    # that is seen again on later cycles adds no hold time, so the rule needs a
    # reading taken at least hold_hours after the first low one.
    # `seen` is the cache timestamp itself, not rebuilt from the age: a rebuilt
    # value would differ by clock jitter on each cycle for the same reading.
    now = _now()
    since, confirmed = _utc(batch.rest_below_since), _utc(batch.rest_confirmed_at)
    if (
        since is None or confirmed is None
        or not timedelta(0) <= seen - confirmed <= _stale_limit(device_id)  # outage or clock step
        or batch.rest_hold_trigger_sg is None
        or abs(batch.rest_hold_trigger_sg - trigger) > 1e-6  # percent, OG or FG changed: new threshold
    ):
        since = seen
    if seen != confirmed or since != _utc(batch.rest_below_since):
        if not await _save_rest_hold(db, batch, since, seen, trigger):
            return

    hold_hours = batch.rest_hold_hours if batch.rest_hold_hours is not None else REST_HOLD_HOURS_DEFAULT
    if seen - since < timedelta(hours=hold_hours):
        return

    # A rest is a temperature increase. If the batch is already as warm, the rule
    # finishes without touching the target (and cannot lower it later).
    old_target = batch.temp_target
    raise_target = batch.rest_temp_target > old_target
    new_target = batch.rest_temp_target if raise_target else old_target

    # Fire. A no-op if the batch changed through the API since this cycle read
    # it (rule edited or switched off, target changed, readings paused, no longer
    # fermenting). The next cycle then evaluates the new state.
    result = await db.execute(
        update(Batch).where(*_rest_unchanged(batch)).values(
            temp_target=new_target, rest_fired_at=now,
            rest_below_since=None, rest_confirmed_at=None, rest_hold_trigger_sg=None,
        )
    )
    await db.commit()
    if result.rowcount != 1:
        return
    batch.temp_target = new_target
    batch.rest_fired_at = now

    reached = (
        f"gravity {sg:.3f} stayed at or below {trigger:.3f} "
        f"({batch.rest_trigger_percent:.0f}% of the way from {og:.3f} to {fg:.3f}) for {hold_hours:g} h"
    )
    if raise_target:
        await log_control_event(
            db, "rest_start", get_device_temp(device_id), ambient_temp, new_target, device_id, batch.id,
        )
        message = f"Diacetyl rest started: {reached}. Target changed from {old_target:.1f} °C to {new_target:.1f} °C."
    else:
        message = (
            f"Diacetyl rest point reached: {reached}. Target left at {old_target:.1f} °C because it is "
            f"already at or above the rest temperature ({batch.rest_temp_target:.1f} °C)."
        )
    await _raise_alert(db, batch, AlertType.REST_STARTED, message, AlertSeverity.INFO)


async def run_control_cycle(
    router: DeviceControlRouter,
    db,
    batches,
    global_target: float,
    global_hysteresis: float,
    ambient_temp: Optional[float],
) -> None:
    """One pass over all controllable batches.

    Batches are processed sequentially: they share one DB session and, with
    shared equipment, one per-entity switch record. Needed columns are copied
    up front: a rollback in a persistence helper expires ORM instances, and
    reloading them in async code raises MissingGreenlet.
    """
    batches = [SimpleNamespace(**{f: getattr(b, f) for f in _BATCH_FIELDS}) for b in batches]
    conflicts = find_equipment_conflicts(batches)
    driven = set()
    for b in batches:
        if b.id not in conflicts:
            driven.update(e for _, e in _driven_roles(b))

    for batch in batches:
        try:
            if batch.id in conflicts:
                await _handle_conflicted_batch(router, db, batch, conflicts[batch.id], driven)
            else:
                await _clear_batch_alert(db, batch.id, AlertType.EQUIPMENT_CONFLICT)
                try:
                    await apply_rest_rule(db, batch, ambient_temp)
                except Exception as e:  # a rule failure must not stop temperature control
                    logger.error(f"Batch {batch.id}: rest rule error: {e}", exc_info=True)
                    await db.rollback()
                await control_batch_temperature(
                    router, batch, db, global_target, global_hysteresis, ambient_temp
                )
        except Exception as e:
            logger.error(f"Batch {batch.id}: control error: {e}", exc_info=True)


async def control_batch_temperature(
    router: DeviceControlRouter,
    batch: Batch,
    db,
    global_target: float,
    global_hysteresis: float,
    ambient_temp: Optional[float],
) -> None:
    """Control both heating and cooling for a single batch.

    For "planning" or "brewing" status batches (pre-pitch chilling):
    - Only cooling is allowed to bring wort down to pitch temp
    - Heating is disabled to prevent accidentally warming the wort
    - A "pitch_ready" WebSocket notification is sent when target is reached

    Safety (tilt_ui-f50x): stale/missing sensor -> both off + alert; readings
    paused -> both off; max continuous on-time -> off + lockout + alert; a device
    is only turned on when the opposite device is confirmed off.
    """
    batch_id = batch.id
    device_id = batch.device_id
    heater_entity = batch.heater_entity_id
    cooler_entity = batch.cooler_entity_id
    is_chilling_mode = batch.status in ("planning", "brewing")  # Pre-pitch chilling

    # In chilling mode, only cooler is used
    if is_chilling_mode:
        heater_entity = None  # Disable heater during planning

    if not heater_entity and not cooler_entity:
        return

    # Use batch-specific settings or fall back to global
    target_temp = batch.temp_target if batch.temp_target is not None else global_target
    hysteresis = batch.temp_hysteresis if batch.temp_hysteresis is not None else global_hysteresis

    overrides = _batch_overrides.get(batch_id, {})
    for kind, o in list(overrides.items()):
        if o.get("until") and _now() >= o["until"]:
            logger.info(f"Batch {batch_id}: {kind.capitalize()} override expired, returning to auto mode")
            del overrides[kind]
    if not overrides:
        _batch_overrides.pop(batch_id, None)

    # Stale-sensor guard: never act on a missing, old or untrustworthy reading
    # (includes the reading cache reloaded from disk at startup).
    hidden = _pause_hides_reading(batch)
    wort_temp = get_device_temp(device_id) if device_id and not hidden else None
    age = get_device_reading_age(device_id) if device_id and not hidden else None
    if wort_temp is None or age is None or age > _stale_limit(device_id):
        stuck = []
        for kind, entity in (("heater", heater_entity), ("cooler", cooler_entity)):
            if entity:
                failed_before = (await _entity(db, entity))["failed_off"]
                off = await _ensure_batch_off(router, db, batch_id, kind, entity, wort_temp, ambient_temp, target_temp, device_id)
                if failed_before and not off:
                    stuck.append((kind, entity))
        if stuck:
            await _raise_alert(
                db, batch, AlertType.SWITCH_STUCK,
                f"Batch {batch_id}: {' and '.join(' '.join(s) for s in stuck)} must be off now, "
                "but does not confirm it. Check the switch.",
                context=json.dumps([entity for _, entity in stuck]),
            )
        if hidden and (
            batch.readings_paused
            or _now() - _utc(batch.readings_pause_changed_at) <= RESUME_SETTLE + _stale_limit(device_id)
        ):
            # The page shows the pause, and check_offline_sensors reminds of a forgotten one.
            await _clear_batch_alert(db, batch_id, AlertType.SENSOR_STALE)
            return
        age_txt = "missing" if age is None else f"{age.total_seconds() / 60:.0f} min old"
        msg = (
            f"Batch {batch_id}: wort temperature from device {device_id} is {age_txt} "
            f"(limit {_stale_limit(device_id).total_seconds() / 60:.0f} min); heater and cooler forced OFF"
        )
        logger.warning(msg)
        await _raise_alert(db, batch, AlertType.SENSOR_STALE, msg)
        return
    await _clear_batch_alert(db, batch_id, AlertType.SENSOR_STALE)

    # Read real device state, track continuous on-time, enforce max-on.
    # NOTE: the sync updates our cache but never resets last_switch, so external
    # (manual HA) toggles do not bypass the min-cycle protection.
    tripped = set()
    unavailable = set()
    for kind, entity, states in (
        ("heater", heater_entity, _batch_heater_states),
        ("cooler", cooler_entity, _batch_cooler_states),
    ):
        if not entity:
            continue
        actual, exceeded = await _observe_entity(
            router, db, entity, kind, wort_temp, source=f"batch:{batch_id}:{device_id}"
        )
        if actual is None:
            # Keep going: the other device's max-on must still be enforced
            logger.warning(f"Batch {batch_id}: {kind.capitalize()} entity {entity} is unavailable")
            unavailable.add(kind)
            continue
        states.setdefault(batch_id, {})["state"] = actual
        if exceeded:
            tripped.add(kind)
            msg = _trip_message(f"Batch {batch_id}", kind, entity, exceeded)
            logger.error(msg)
            await _start_lockout(db, entity)
            await _ensure_batch_off(router, db, batch_id, kind, entity, wort_temp, ambient_temp, target_temp, device_id)
            await _raise_alert(db, batch, AlertType.MAX_ON_EXCEEDED, msg)
    if not (tripped or unavailable):
        await _clear_batch_alert(db, batch_id, AlertType.MAX_ON_EXCEEDED)

    # Re-read from the cache: a manual switch during the awaits above may have changed
    # it. None = no such device, it cannot be read, or it already got its OFF above.
    def _cached(kind: str, entity: Optional[str], states: dict) -> Optional[str]:
        return states.get(batch_id, {}).get("state") if entity and kind not in tripped | unavailable else None

    current_heater_state = _cached("heater", heater_entity, _batch_heater_states)
    current_cooler_state = _cached("cooler", cooler_entity, _batch_cooler_states)

    async def _turn_off_cooler(force: bool = False) -> None:
        nonlocal current_cooler_state
        if await set_cooler_state_for_batch(
            router, cooler_entity, "off", db, batch_id,
            wort_temp, ambient_temp, target_temp, device_id, force=force,
        ):
            current_cooler_state = "off"

    async def _turn_off_heater(force: bool = False) -> None:
        nonlocal current_heater_state
        if await set_heater_state_for_batch(
            router, heater_entity, "off", db, batch_id,
            wort_temp, ambient_temp, target_temp, device_id, force=force,
        ):
            current_heater_state = "off"

    def _override(kind: str) -> Optional[str]:
        """Override of a device that this batch drives (a planning batch has no heater).
        Looked up again each time: it can change or end during a switch command."""
        o = _batch_overrides.get(batch_id, {}).get(kind)
        if not o or not (heater_entity if kind == "heater" else cooler_entity):
            return None
        return None if o.get("until") and _now() >= o["until"] else o.get("state")

    async def _turn_off_unneeded() -> None:
        """Turn off what runs and is not needed: an override decides, else the target (F7).
        "Runs" is: it reads on, or it cannot be read and its record is open (no OFF confirmed).
        Only a fridge at its target waits for its minimum run (compressor)."""
        for kind, other, entity, state, turn_off, past_target in (
            ("heater", "cooler", heater_entity, current_heater_state, _turn_off_heater,
             wort_temp >= round(target_temp, 1)),
            ("cooler", "heater", cooler_entity, current_cooler_state, _turn_off_cooler,
             wort_temp <= round(target_temp, 1)),
        ):
            manual = _override(kind) == "off" or _override(other) == "on"
            if not manual and (_override(kind) == "on" or not past_target):
                continue
            if state == "on" or (kind in unavailable and (await _entity(db, entity))["on_since"] is not None):
                await turn_off(force=manual or kind == "heater")

    both_run = current_heater_state == current_cooler_state == "on"
    if both_run:
        # Somebody switched one on by hand, or an OFF did not work (F8). If the OFF fails,
        # the needed one keeps running: it holds the temperature against the stuck one.
        logger.error(f"Batch {batch_id}: heater and cooler both run, turning off what is not needed")
    if tripped or unavailable or both_run:
        # Nothing is turned on in this pass
        await _turn_off_unneeded()
        return

    if _override("heater") or _override("cooler"):
        # Automatic control turns nothing on. An "on" override respects the min-cycle and
        # only goes ahead once the opposite device is confirmed off.
        await _turn_off_unneeded()
        kind = next((k for k in ("heater", "cooler") if _override(k) == "on"), None)
        if kind == "heater":
            entity, state, setter = heater_entity, current_heater_state, set_heater_state_for_batch
            other_entity, opposite = cooler_entity, current_cooler_state
        else:
            entity, state, setter = cooler_entity, current_cooler_state, set_cooler_state_for_batch
            other_entity, opposite = heater_entity, current_heater_state
        if kind is None or state == "on":
            return
        if other_entity and opposite != "off":
            logger.error(f"Batch {batch_id}: {kind} override 'on' skipped - the other device is not confirmed off")
            return
        await setter(router, entity, "on", db, batch_id, wort_temp, ambient_temp, target_temp, device_id)
        return

    # Calculate thresholds (asymmetric hysteresis to prevent overshoot)
    # Turn ON at target ± hysteresis, turn OFF at target (not target ± hysteresis)
    heat_on_threshold = round(target_temp - hysteresis, 1)
    heat_off_threshold = round(target_temp, 1)  # Turn OFF at target to prevent overshoot
    cool_on_threshold = round(target_temp + hysteresis, 1)
    cool_off_threshold = round(target_temp, 1)  # Turn OFF at target to prevent undershoot

    logger.debug(
        f"Batch {batch_id}: Control check: wort={wort_temp:.2f}C, target={target_temp:.2f}C, "
        f"hysteresis={hysteresis:.2f}C, heat_on<={heat_on_threshold:.2f}C, heat_off>={heat_off_threshold:.2f}C, "
        f"cool_on>={cool_on_threshold:.2f}C, cool_off<={cool_off_threshold:.2f}C, "
        f"heater={current_heater_state}, cooler={current_cooler_state}"
    )

    # Automatic control logic with mutual exclusion
    # CRITICAL: Turn OFF opposite device FIRST, then turn ON current device,
    # and ONLY if the opposite device is confirmed off. If the off was refused
    # (min-cycle) or failed, the other device stays off this cycle.
    if wort_temp <= heat_on_threshold:
        # Need heating - FIRST ensure cooler is OFF
        if cooler_entity and current_cooler_state == "on":
            logger.info(f"Batch {batch_id}: Turning cooler OFF (heater needs to run)")
            await _turn_off_cooler()

        # THEN turn heater ON (only if cooler is confirmed off)
        if heater_entity and current_heater_state != "on":
            if cooler_entity and current_cooler_state != "off":
                logger.warning(f"Batch {batch_id}: heater ON withheld - cooler not confirmed off")
            else:
                logger.info(f"Batch {batch_id}: Wort temp {wort_temp:.1f}C at/below threshold {heat_on_threshold:.1f}C, turning heater ON")
                await set_heater_state_for_batch(
                    router, heater_entity, "on", db, batch_id,
                    wort_temp, ambient_temp, target_temp, device_id
                )

    elif wort_temp >= cool_on_threshold:
        # Need cooling - FIRST ensure heater is OFF
        if heater_entity and current_heater_state == "on":
            logger.info(f"Batch {batch_id}: Turning heater OFF (cooler needs to run)")
            await _turn_off_heater()

        # THEN turn cooler ON (only if heater is confirmed off)
        if cooler_entity and current_cooler_state != "on":
            if heater_entity and current_heater_state != "off":
                logger.warning(f"Batch {batch_id}: cooler ON withheld - heater not confirmed off")
            else:
                logger.info(f"Batch {batch_id}: Wort temp {wort_temp:.1f}C at/above threshold {cool_on_threshold:.1f}C, turning cooler ON")
                await set_cooler_state_for_batch(
                    router, cooler_entity, "on", db, batch_id,
                    wort_temp, ambient_temp, target_temp, device_id
                )

    else:
        # Within deadband - check if we should turn OFF at target temp
        if wort_temp >= heat_off_threshold and heater_entity and current_heater_state == "on":
            # Reached target temp while heating - turn heater OFF to prevent overshoot
            logger.info(f"Batch {batch_id}: Wort temp {wort_temp:.1f}C reached target {heat_off_threshold:.1f}C, turning heater OFF")
            await _turn_off_heater()
        elif wort_temp <= cool_off_threshold and cooler_entity and current_cooler_state == "on":
            # Reached target temp while cooling - turn cooler OFF to prevent undershoot
            logger.info(f"Batch {batch_id}: Wort temp {wort_temp:.1f}C reached target {cool_off_threshold:.1f}C, turning cooler OFF")
            await _turn_off_cooler()
            # If in chilling mode (planning status), send pitch-ready notification
            if is_chilling_mode:
                await _send_pitch_ready_notification(batch, wort_temp, target_temp)
        elif is_chilling_mode and wort_temp <= target_temp:
            # In chilling mode and at/below target - send pitch-ready notification
            # This catches the case where temp drifted to target without active cooling
            await _send_pitch_ready_notification(batch, wort_temp, target_temp)
        else:
            # Maintain current states
            logger.debug(
                f"Batch {batch_id}: Within hysteresis band ({heat_on_threshold:.1f}C-{cool_on_threshold:.1f}C), "
                f"maintaining states: heater={current_heater_state}, cooler={current_cooler_state}"
            )


async def get_latest_chamber_reading(db) -> tuple[Optional[float], Optional[datetime]]:
    """Most recent chamber (temperature, timestamp)."""
    from sqlalchemy import desc
    from .models import ChamberReading

    result = await db.execute(
        select(ChamberReading.temperature, ChamberReading.timestamp)
        .where(ChamberReading.temperature.isnot(None))
        .order_by(desc(ChamberReading.timestamp))
        .limit(1)
    )
    row = result.first()
    return (row[0], _utc(row[1])) if row else (None, None)


async def get_controlled_batches(db) -> list[SimpleNamespace]:
    """Batches with a target, a device and a switch that the loop can drive.

    Fermenting/conditioning: heater or cooler. Planning: cooler only (pre-pitch
    chilling). Copied: a rollback during the control pass would expire ORM rows.
    """
    result = await db.execute(
        select(Batch).where(
            Batch.deleted_at.is_(None),
            Batch.device_id.isnot(None),
            Batch.temp_target.isnot(None),
            (
                Batch.status.in_(["fermenting", "conditioning"])
                & ((Batch.heater_entity_id != "") | (Batch.cooler_entity_id != ""))
            )
            | ((Batch.status == "planning") & (Batch.cooler_entity_id != "")),
        )
    )
    return [SimpleNamespace(**{f: getattr(b, f) for f in _BATCH_FIELDS}) for b in result.scalars()]


# A reading this close to its age limit counts as too old for the hand-over between
# batch and idle control, so that it cannot run out in the middle of a pass.
HANDOVER_MARGIN = timedelta(minutes=1)


def _chamber_fresh(ts: Optional[datetime], margin: timedelta = timedelta(0)) -> bool:
    return ts is not None and (
        timedelta(minutes=-5) <= _now() - ts <= timedelta(minutes=SENSOR_STALE_MINUTES) - margin
    )


def all_waiting_for_a_reading(batches) -> bool:
    """True when every batch is still planned and its device has no fresh reading.

    Batch control can only turn the fridge off then, so chamber idle mode, if it is
    on and has a fresh chamber reading, keeps the fridge: it must stay cold while
    nothing ferments (F22).
    """
    def waiting(b) -> bool:
        if b.status != "planning":
            return False
        age = get_device_reading_age(b.device_id)
        return (
            age is None
            or age > _stale_limit(b.device_id) - HANDOVER_MARGIN
            or get_device_temp(b.device_id) is None
        )
    return all(waiting(b) for b in batches)


async def _idle_entities(db) -> tuple[Optional[str], Optional[str]]:
    """(heater, cooler) for idle mode, each from the most recent batch that had one.

    With no live batch left, the cooler comes from a deleted one: the fridge must
    stay cold after the last batch is deleted. The heater does not.
    """
    async def latest(col, *where, order=()):
        return (await db.execute(
            select(col).where(col.isnot(None), col != "", *where)
            .order_by(*order, Batch.updated_at.desc()).limit(1)
        )).scalar_one_or_none()

    heater = await latest(Batch.heater_entity_id, Batch.deleted_at.is_(None))
    bare = (heater or "").removeprefix("ha://")
    cooler = await latest(
        Batch.cooler_entity_id, Batch.cooler_entity_id.notin_((bare, f"ha://{bare}")),
        order=(Batch.deleted_at.isnot(None),),
    )
    return heater, cooler


async def release_undriven(router: DeviceControlRouter, db, keep: set[str]) -> None:
    """Turn off every switch the controller turned on that nothing controls now (F1).

    A switch is ours while its control_entity_state record has on_since set. The
    record stays open until the switch reads 'off', so a failed or ignored OFF is
    sent again on the next pass, also after a restart. An OFF can work without a
    readable answer, so that switch gets no ON for the min-cycle time. A switch that
    somebody turns on by hand later has no open record and is left alone.

    While such a switch last read 'on', the switches in `keep` are not turned on
    in this pass: an old heater must not run against the fridge. A switch that
    cannot be read does not hold back the fridge. Never raises.
    """
    hold = False
    try:
        rows = (await db.execute(
            select(ControlEntityState.entity_id).where(ControlEntityState.on_since.isnot(None))
        )).scalars().all()
        # plus records whose DB write failed
        ours = {*rows, *(e for e, ent in _entity_state.items() if ent["on_since"])}
        kept = {e.removeprefix("ha://") for e in keep}
        for entity in ours:
            if entity.removeprefix("ha://") in kept:
                continue
            name = entity.removeprefix("ha://")
            before = state = await _read_state(router, entity)
            if state != "off":
                logger.warning(f"{entity}: no batch or idle mode controls it any more, turning it off")
                _no_on_until[name] = _now() + timedelta(minutes=MIN_CYCLE_MINUTES)  # also while the reads below wait
                try:
                    await router.set_state(entity, "off")
                except Exception as e:
                    logger.error(f"{entity}: set_state('off') raised: {e}")
                state = await _read_back(router, entity, "off")
            if state == "off":
                ent = await _entity(db, entity)
                ent.update(last_switch=_now(), on_since=None, failed_off=None,
                           ref_temp=None, ref_at=None, ref_source=None)
                _no_on_until.pop(name, None)
                await _persist_entity(db, entity)
            else:
                _no_on_until[name] = _now() + timedelta(minutes=MIN_CYCLE_MINUTES)
                if entity in _entity_state:  # not loaded here: a failed load would hide the open record
                    _entity_state[entity]["failed_off"] = state or "unreadable"
            if state != "off" and "on" in (before, state):
                logger.error(f"{entity}: still on after OFF, will try again")
                hold = True

        # A stuck-switch alert ends when each switch it names reads off. Checked here because
        # the batch can be completed, or have another switch, by now.
        for batch_id, context in (await db.execute(
            select(FermentationAlert.batch_id, FermentationAlert.context).where(
                FermentationAlert.alert_type == AlertType.SWITCH_STUCK,
                FermentationAlert.cleared_at.is_(None),
            )
        )).all():
            if all([await _read_state(router, e) == "off" for e in json.loads(context or "[]")]):
                await _clear_batch_alert(db, batch_id, AlertType.SWITCH_STUCK)
    except Exception as e:
        logger.error(f"Release of uncontrolled switches failed: {e}", exc_info=True)
        hold = True
        try:
            await db.rollback()
        except Exception:
            pass
    if hold:
        until = _now() + timedelta(seconds=CONTROL_INTERVAL_SECONDS / 2)
        for entity in keep:
            name = entity.removeprefix("ha://")
            _no_on_until[name] = max(_no_on_until.get(name, until), until)


async def control_chamber_idle(
    router: DeviceControlRouter,
    db,
    target_temp: float,
    hysteresis: float,
    ambient_temp: Optional[float],
) -> None:
    """Control chamber temperature when no batches are actively being controlled.

    Uses the chamber sensor (not wort sensor) to maintain a target temperature
    in the fermentation chamber when idle. This prevents the chamber from
    getting too hot or cold between batches.

    Shares the safety rules of batch control: persisted per-entity min-cycle,
    stale-sensor guard, max-on, and on only when the opposite is confirmed off.
    """
    global _idle_heater_state, _idle_cooler_state

    heater_entity, cooler_entity = await _idle_entities(db)

    if not heater_entity and not cooler_entity:
        logger.debug("Chamber idle: no heater or cooler entity configured")
        return

    # Read chamber temperature
    chamber_temp, chamber_ts = await get_latest_chamber_reading(db)
    if chamber_temp is None:
        logger.debug("Chamber idle: no chamber temperature available")
        return

    async def _idle_set(kind: str, entity: str, state: str, force: bool = False) -> bool:
        states = _idle_heater_state if kind == "heater" else _idle_cooler_state
        old_state = states.get("state")
        success = await _set_entity_state(router, db, entity, kind, state, force=force)
        if success:
            states["state"] = state
            states["last_change"] = _now()
            logger.info(f"Chamber idle: {kind.capitalize()} state changed: {old_state} -> {state}")
            action = ("heat_" if kind == "heater" else "cool_") + state
            await log_control_event(db, action, chamber_temp, ambient_temp, target_temp, None, batch_id=None)
        else:
            logger.error(f"Chamber idle: {kind.capitalize()} not set to '{state}'")
        return success

    # Stale chamber sensor: both off, no further action
    if not _chamber_fresh(chamber_ts):
        logger.warning(f"Chamber idle: chamber reading is stale ({chamber_ts}); heater and cooler forced OFF")
        for kind, entity in (("heater", heater_entity), ("cooler", cooler_entity)):
            if entity and (await _observe_entity(router, db, entity, kind))[0] != "off":
                await _idle_set(kind, entity, "off", force=True)
        return

    # Sync cached idle state with actual device state; enforce max-on for every
    # configured entity before any early return.
    tripped = set()
    unavailable = set()
    reads_on = set()
    for kind, entity, states in (
        ("heater", heater_entity, _idle_heater_state),
        ("cooler", cooler_entity, _idle_cooler_state),
    ):
        if not entity:
            continue
        actual, exceeded = await _observe_entity(router, db, entity, kind, chamber_temp, source="chamber")
        if actual is None:
            logger.warning(f"Chamber idle: {kind.capitalize()} entity {entity} is unavailable")
            unavailable.add(kind)
            states["state"] = None
            continue
        if states.get("state") != actual:
            logger.debug(f"Chamber idle: Syncing {kind} cache: {states.get('state')} -> {actual}")
        states["state"] = actual
        if actual == "on":
            reads_on.add(kind)
        if exceeded:
            tripped.add(kind)
            logger.error(_trip_message("Chamber idle", kind, entity, exceeded))
            await _start_lockout(db, entity)
            await _idle_set(kind, entity, "off", force=True)

    # An unavailable device may still be physically on, so the heater is not turned
    # on with an unconfirmed cooler. A device that reads 'on' is still turned off at
    # the target. The fridge must stay cold while nothing ferments, so an offline
    # heater plug does not stop the fridge from starting (F7). A device that
    # cannot be read gets an OFF at the target if its record says that it was on.
    if tripped or unavailable:
        running = reads_on - tripped  # a tripped device already got its OFF above
        heater_runs = False
        for kind, entity, past_target in (
            ("heater", heater_entity, chamber_temp >= round(target_temp, 1)),
            ("cooler", cooler_entity, chamber_temp <= round(target_temp, 1)),
        ):
            if past_target and kind in running:
                await _idle_set(kind, entity, "off", force=kind == "heater")
            elif past_target and kind in unavailable and (await _entity(db, entity))["on_since"] is not None:
                # again next pass if it fails; the fridge keeps its 5 min minimum run
                await _idle_set(kind, entity, "off", force=kind == "heater")
                # it can be read after all, and it runs: the fridge does not start
                heater_runs |= kind == "heater" and (await _entity(db, entity))["failed_off"] == "on"
        if (
            not tripped and not heater_runs and cooler_entity and "cooler" not in reads_on | unavailable
            and chamber_temp > round(target_temp, 1)
            and chamber_temp >= round(target_temp + hysteresis, 1)
        ):
            await _idle_set("cooler", cooler_entity, "on")
        return

    current_heater = _idle_heater_state.get("state") if heater_entity else None
    current_cooler = _idle_cooler_state.get("state") if cooler_entity else None

    if current_heater == current_cooler == "on":
        # Same rule as in control_batch_temperature (F8): keep what the temperature needs
        logger.error("Chamber idle: heater and cooler both run, turning off what is not needed")
        if chamber_temp >= round(target_temp, 1):
            await _idle_set("heater", heater_entity, "off", force=True)
        if chamber_temp <= round(target_temp, 1):
            await _idle_set("cooler", cooler_entity, "off")
        return

    # Asymmetric hysteresis thresholds (same logic as control_batch_temperature)
    heat_on_threshold = round(target_temp - hysteresis, 1)
    heat_off_threshold = round(target_temp, 1)
    cool_on_threshold = round(target_temp + hysteresis, 1)
    cool_off_threshold = round(target_temp, 1)

    logger.debug(
        f"Chamber idle: chamber={chamber_temp:.1f}C, target={target_temp:.1f}C, "
        f"hysteresis={hysteresis:.1f}C, heater={current_heater}, cooler={current_cooler}"
    )

    async def _set_idle_heater(state: str) -> bool:
        return await _idle_set("heater", heater_entity, state)

    async def _set_idle_cooler(state: str) -> bool:
        return await _idle_set("cooler", cooler_entity, state)

    # Control logic with mutual exclusion (same pattern as control_batch_temperature)
    if chamber_temp <= heat_on_threshold:
        # Need heating - FIRST ensure cooler is OFF
        if cooler_entity and current_cooler == "on":
            logger.info("Chamber idle: Turning cooler OFF (heater needs to run)")
            if await _set_idle_cooler("off"):
                current_cooler = "off"

        # THEN turn heater ON, only if cooler is confirmed off
        if heater_entity and current_heater != "on":
            if cooler_entity and current_cooler != "off":
                logger.warning("Chamber idle: heater ON withheld - cooler not confirmed off")
            else:
                logger.info(f"Chamber idle: Chamber temp {chamber_temp:.1f}C at/below threshold {heat_on_threshold:.1f}C, turning heater ON")
                await _set_idle_heater("on")

    elif chamber_temp >= cool_on_threshold:
        # Need cooling - FIRST ensure heater is OFF
        if heater_entity and current_heater == "on":
            logger.info("Chamber idle: Turning heater OFF (cooler needs to run)")
            if await _set_idle_heater("off"):
                current_heater = "off"

        # THEN turn cooler ON, only if heater is confirmed off
        if cooler_entity and current_cooler != "on":
            if heater_entity and current_heater != "off":
                logger.warning("Chamber idle: cooler ON withheld - heater not confirmed off")
            else:
                logger.info(f"Chamber idle: Chamber temp {chamber_temp:.1f}C at/above threshold {cool_on_threshold:.1f}C, turning cooler ON")
                await _set_idle_cooler("on")

    else:
        # Within deadband - turn off at target to prevent overshoot
        if chamber_temp >= heat_off_threshold and heater_entity and current_heater == "on":
            logger.info(f"Chamber idle: Chamber temp {chamber_temp:.1f}C reached target {heat_off_threshold:.1f}C, turning heater OFF")
            await _set_idle_heater("off")
        elif chamber_temp <= cool_off_threshold and cooler_entity and current_cooler == "on":
            logger.info(f"Chamber idle: Chamber temp {chamber_temp:.1f}C reached target {cool_off_threshold:.1f}C, turning cooler OFF")
            await _set_idle_cooler("off")
        else:
            logger.debug(
                f"Chamber idle: Within hysteresis band ({heat_on_threshold:.1f}C-{cool_on_threshold:.1f}C), "
                f"maintaining states: heater={current_heater}, cooler={current_cooler}"
            )


async def temperature_control_loop() -> None:
    """Main temperature control loop - handles multiple batches with their own heaters."""
    global _last_ha_url, _last_ha_token, _wake_event

    _wake_event = asyncio.Event()

    while True:
        try:
            async with async_session_factory() as db:
                enabled = (
                    await get_config_value(db, "temp_control_enabled")
                    and await get_config_value(db, "ha_enabled")
                )

                # Get HA config - reinitialize router if config changed
                ha_url = await get_config_value(db, "ha_url")
                ha_token = await get_config_value(db, "ha_token")

                if not ha_url or not ha_token:
                    await _wait_or_wake(CONTROL_INTERVAL_SECONDS)
                    continue

                # Reinitialize device router if config changed
                if ha_url != _last_ha_url or ha_token != _last_ha_token:
                    logger.info("Device control config changed, reinitializing router")
                    init_device_router(RouterConfig(
                        ha_enabled=True,
                        ha_url=ha_url,
                        ha_token=ha_token,
                    ))
                    _last_ha_url = ha_url
                    _last_ha_token = ha_token

                router = get_device_router()
                if not router:
                    init_device_router(RouterConfig(
                        ha_enabled=True,
                        ha_url=ha_url,
                        ha_token=ha_token,
                    ))
                    _last_ha_url = ha_url
                    _last_ha_token = ha_token
                    router = get_device_router()

                if not router:
                    await _wait_or_wake(CONTROL_INTERVAL_SECONDS)
                    continue

                if not enabled:
                    await release_undriven(router, db, set())
                    for states in (
                        _batch_heater_states, _batch_cooler_states, _idle_heater_state, _idle_cooler_state,
                    ):
                        states.clear()  # else the status API keeps showing "on"
                    await _wait_or_wake(CONTROL_INTERVAL_SECONDS)
                    continue

                # Get global control parameters (used as defaults)
                global_target = await get_config_value(db, "temp_target") or 20.0
                global_hysteresis = await get_config_value(db, "temp_hysteresis") or 1.0
                ambient_temp = await get_latest_ambient_temp(db)

                batches = await get_controlled_batches(db)
                active_batch_ids = {b.id for b in batches}
                planning_batch_ids = {b.id for b in batches if b.status == "planning"}
                idle_enabled = all_waiting_for_a_reading(batches) and await get_config_value(
                    db, "chamber_idle_enabled"
                )
                if idle_enabled and batches:
                    idle_enabled = _chamber_fresh((await get_latest_chamber_reading(db))[1], HANDOVER_MARGIN)
                if idle_enabled:
                    for b in batches:  # idle has the switches now: drop what the batch said about them
                        _batch_heater_states.pop(b.id, None)
                        _batch_cooler_states.pop(b.id, None)
                        await _clear_batch_alert(db, b.id, AlertType.SENSOR_STALE)
                        await _clear_batch_alert(db, b.id, AlertType.EQUIPMENT_CONFLICT)
                    batches = []

                # Before control, so an old heater is off before a cooler starts
                if batches:
                    keep = {e for b in batches for _, e in _driven_roles(b)}
                elif idle_enabled and (await get_latest_chamber_reading(db))[0] is not None:
                    keep = {e for e in await _idle_entities(db) if e}
                else:
                    keep = set()
                await release_undriven(router, db, keep)

                # Control each batch sequentially (shared DB session, shared per-entity state)
                if batches:
                    await run_control_cycle(
                        router, db, batches, global_target, global_hysteresis, ambient_temp
                    )

                # Chamber idle mode: control when no batches are active
                if not batches:
                    if idle_enabled:
                        idle_target = await get_config_value(db, "chamber_idle_target") or 15.0
                        idle_hysteresis = await get_config_value(db, "chamber_idle_hysteresis") or 2.0
                        await control_chamber_idle(
                            router, db, idle_target, idle_hysteresis, ambient_temp
                        )
                else:
                    # Batches active - clear idle state
                    if _idle_heater_state or _idle_cooler_state:
                        logger.info("Chamber idle: batch control active, clearing idle state")
                        _idle_heater_state.clear()
                        _idle_cooler_state.clear()

                # Cleanup old batch entries from in-memory state dictionaries
                for batch_id in list(_batch_heater_states.keys()):
                    if batch_id not in active_batch_ids:
                        logger.debug(f"Cleaning up heater state for inactive batch {batch_id}")
                        del _batch_heater_states[batch_id]
                for batch_id in list(_batch_cooler_states.keys()):
                    if batch_id not in active_batch_ids:
                        logger.debug(f"Cleaning up cooler state for inactive batch {batch_id}")
                        del _batch_cooler_states[batch_id]
                for batch_id in list(_batch_overrides.keys()):
                    if batch_id not in active_batch_ids:
                        logger.debug(f"Cleaning up override for inactive batch {batch_id}")
                        del _batch_overrides[batch_id]
                # Clean up pitch_ready tracking for batches no longer in planning
                for batch_id in list(_pitch_ready_sent.keys()):
                    if batch_id not in planning_batch_ids:
                        logger.debug(f"Cleaning up pitch_ready flag for batch {batch_id} (no longer planning)")
                        del _pitch_ready_sent[batch_id]

        except Exception as e:
            logger.error(f"Temperature control error: {e}", exc_info=True)

        await _wait_or_wake(CONTROL_INTERVAL_SECONDS)


def get_control_status() -> dict:
    """Get current temperature control status (legacy global status)."""
    wort_temp = get_latest_tilt_temp()

    return {
        "heater_state": None,  # No longer a single global heater
        "override_active": False,
        "override_state": None,
        "override_until": None,
        "wort_temp": wort_temp,
    }


def get_batch_control_status(batch_id: int) -> dict:
    """Get temperature control status for a specific batch.

    Returns state_available=True if runtime state exists for this batch,
    False if state was cleaned up (e.g., batch completed/archived).
    """
    heater_state = _batch_heater_states.get(batch_id)
    cooler_state = _batch_cooler_states.get(batch_id)
    override = _batch_overrides.get(batch_id)

    # state_available indicates whether runtime state exists for this batch
    # False means state was cleaned up (batch no longer fermenting) or never existed
    state_available = heater_state is not None or cooler_state is not None

    # For backward compatibility, keep override_state (deprecated)
    # It will return heater override state if present, otherwise cooler override state
    legacy_override_state = None
    if override:
        if override.get("heater"):
            legacy_override_state = override["heater"].get("state")
        elif override.get("cooler"):
            legacy_override_state = override["cooler"].get("state")

    return {
        "batch_id": batch_id,
        "enabled": True,  # Batch-level control is always enabled if state exists
        "heater_state": heater_state.get("state") if heater_state else None,
        "heater_entity": heater_state.get("entity_id") if heater_state else None,
        "cooler_state": cooler_state.get("state") if cooler_state else None,
        "cooler_entity": cooler_state.get("entity_id") if cooler_state else None,
        "override_active": override is not None,
        "override_state": legacy_override_state,  # Deprecated - kept for backward compat
        "override_until": serialize_datetime_to_utc(override.get("heater", {}).get("until") or override.get("cooler", {}).get("until")) if override else None,
        "target_temp": None,  # Would need to query DB for batch.temp_target
        "hysteresis": None,  # Would need to query DB for batch.temp_hysteresis
        "wort_temp": None,  # Would need to get from latest_readings
        "state_available": state_available,
    }


def get_chamber_idle_status() -> dict:
    """Get current chamber idle control status."""
    return {
        "heater_state": _idle_heater_state.get("state"),
        "cooler_state": _idle_cooler_state.get("state"),
    }


def set_manual_override(
    state: Optional[str],
    duration_minutes: int = 60,
    batch_id: Optional[int] = None,
    device_type: str = "heater"
) -> bool:
    """Set manual override for heater or cooler control.

    Args:
        state: "on", "off", or None to cancel override
        duration_minutes: How long override lasts (default 60 min)
        batch_id: If provided, override for specific batch; otherwise legacy global override
        device_type: "heater" or "cooler" - which device to override

    Returns:
        True if override was set/cleared successfully
    """
    global _batch_overrides

    if batch_id is None:
        # Legacy global override - no longer supported for multi-batch
        logger.warning("Global override not supported in multi-batch mode. Use batch_id parameter.")
        return False

    if device_type not in ("heater", "cooler"):
        logger.error(f"Invalid device_type: {device_type}. Must be 'heater' or 'cooler'.")
        return False

    if state is None:
        # Cancel override for specific device type
        if batch_id in _batch_overrides and device_type in _batch_overrides[batch_id]:
            del _batch_overrides[batch_id][device_type]
            # Clean up batch entry if no overrides remain
            if not _batch_overrides[batch_id]:
                del _batch_overrides[batch_id]
        logger.info(f"Batch {batch_id}: Manual override cancelled for {device_type}, returning to auto mode")
        _trigger_immediate_check()
        return True

    if state not in ("on", "off"):
        return False

    # Initialize nested structure if needed
    if batch_id not in _batch_overrides:
        _batch_overrides[batch_id] = {}

    # Overrides are mutually exclusive: an 'on' replaces an 'on' on the opposite device
    if state == "on":
        other = "cooler" if device_type == "heater" else "heater"
        if _batch_overrides[batch_id].get(other, {}).get("state") == "on":
            logger.warning(f"Batch {batch_id}: {other} 'on' override cleared because {device_type} 'on' was requested")
            del _batch_overrides[batch_id][other]

    _batch_overrides[batch_id][device_type] = {
        "state": state,
        "until": _now() + timedelta(minutes=duration_minutes) if duration_minutes > 0 else None,
    }
    logger.info(f"Batch {batch_id}: Manual override set: {device_type} {state} for {duration_minutes} minutes")
    _trigger_immediate_check()
    return True


def sync_cached_state(state: Optional[str], batch_id: Optional[int] = None, device_type: str = "heater") -> None:
    """Keep the in-memory device state in sync with external changes (e.g., manual HA toggles).

    Args:
        state: "on", "off", or None
        batch_id: The batch ID to sync state for
        device_type: "heater" or "cooler" - which device to sync
    """
    global _batch_heater_states, _batch_cooler_states

    if state in ("on", "off", None) and batch_id is not None:
        if device_type == "heater":
            _batch_heater_states.setdefault(batch_id, {})["state"] = state
        elif device_type == "cooler":
            _batch_cooler_states.setdefault(batch_id, {})["state"] = state


# Backward compatibility alias
def sync_cached_heater_state(state: Optional[str], batch_id: Optional[int] = None) -> None:
    """Legacy function - use sync_cached_state instead."""
    sync_cached_state(state, batch_id, device_type="heater")


async def manual_switch(
    router: DeviceControlRouter,
    db,
    entity_id: str,
    kind: str,
    state: str,
    batch_id: Optional[int] = None,
) -> tuple[bool, str]:
    """Manual on/off through the controller's safe switching (tilt_ui-xrq5.1).

    'off' always goes through. 'on' respects the min-cycle, max-on lockout and
    failure back-off, and only happens once every opposite device paired with
    this one on a live batch is confirmed off.
    """
    if state == "off":
        ok = await _set_entity_state(router, db, entity_id, kind, "off", force=True)
        return ok, "turned off" if ok else "command failed"

    q = select(Batch).where(
        Batch.deleted_at.is_(None)
        & ((Batch.heater_entity_id == entity_id) | (Batch.cooler_entity_id == entity_id))
        | (Batch.id == batch_id)
    )

    async def paused() -> Optional[str]:
        for b in (await db.execute(q.execution_options(populate_existing=True))).scalars():
            if _pause_hides_reading(b):
                return f"refused: the readings of batch {b.id} are paused, or no new one came in after the pause"
        return None

    if refused := await paused():
        return False, refused
    opposites = set()
    for b in (await db.execute(q)).scalars():
        if b.status not in ("fermenting", "conditioning", "planning", "brewing") and b.id != batch_id:
            continue
        other = b.cooler_entity_id if kind == "heater" else b.heater_entity_id
        if other and other != entity_id:
            opposites.add(other)
    for other in opposites:
        other_kind = "cooler" if kind == "heater" else "heater"
        if (await _observe_entity(router, db, other, other_kind))[0] != "off":
            if not await _set_entity_state(router, db, other, other_kind, "off", force=True):
                return False, f"refused: opposite device {other} is not confirmed off"
    if refused := await paused():  # again: somebody can press Pause during the OFF above
        return False, refused
    ok = await _set_entity_state(router, db, entity_id, kind, "on", force=False)
    return ok, "turned on" if ok else "refused: minimum cycle time, max-on lockout or a recent failed command"


def start_temp_controller() -> None:
    """Start the temperature control background task."""
    global _controller_task
    if _controller_task is None or _controller_task.done():
        _controller_task = asyncio.create_task(temperature_control_loop())
        logger.info("Temperature controller started")


def stop_temp_controller() -> None:
    """Stop the temperature control background task."""
    global _controller_task
    if _controller_task and not _controller_task.done():
        _controller_task.cancel()
        logger.info("Temperature controller stopped")
