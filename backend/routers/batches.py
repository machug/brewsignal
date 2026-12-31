"""Batch API endpoints."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..auth import AuthUser, require_auth
from ..config import get_settings
from ..database import CONTROLLED_STATUSES, get_db

logger = logging.getLogger(__name__)
from ..models import (
    Batch,
    BatchCreate,
    BatchPredictionsResponse,
    BatchProgressResponse,
    BatchResponse,
    BatchUpdate,
    ControlEvent,
    ControlEventResponse,
    FermentationAlert,
    FermentationAlertResponse,
    HopInventory,
    InventoryDeduction,
    InventoryDeductionResponse,
    Reading,
    ReadingResponse,
    Recipe,
    TastingNote,
    TastingNoteCreate,
    TastingNoteUpdate,
    TastingNoteResponse,
    YeastInventory,
    YeastStrain,
)
from ..services.inventory import check_inventory_availability, deduct_inventory_for_batch, reverse_inventory_deductions
from ..services.recipe_stats import (
    LIVE_STATUSES,
    batch_expected_abv,
    batch_expected_fg,
    batch_recipe_og,
    batch_with_recipe_options,
    recipe_with_ingredients_stmt,
    snapshot_expected,
)
from ..state import latest_readings
from ..mqtt_manager import publish_batch_discovery, mark_batch_unavailable

router = APIRouter(prefix="/api/batches", tags=["batches"])


def user_owns_batch(user: AuthUser):
    """Create a SQLAlchemy condition for batch ownership.

    In LOCAL deployment mode, includes:
    - Batches explicitly owned by the user
    - Batches owned by the dummy "local" user (pre-auth data)
    - Unclaimed batches (user_id IS NULL) for backward compatibility
    This allows authenticated users to see all local data before claiming it.

    In CLOUD deployment mode, strictly filters by user_id.
    """
    settings = get_settings()
    if settings.is_local:
        # LOCAL mode: single-user Pi, no ownership filtering needed
        return True
    # Cloud mode: strict user isolation
    return Batch.user_id == user.user_id


async def get_user_batch(batch_id: int, user: AuthUser, db: AsyncSession) -> Batch:
    """Fetch a batch with user ownership verification.

    Raises 404 if batch not found or not owned by user.
    """
    result = await db.execute(
        select(Batch).where(Batch.id == batch_id, user_owns_batch(user))
    )
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    return batch


async def commit_or_409(db: AsyncSession) -> None:
    """Commit; a unique-index violation (a race, or equipment shared across
    users that the per-user check cannot see) becomes a 409, not a 500."""
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        if "unique" not in str(e.orig).lower():
            raise
        raise HTTPException(
            status_code=409,
            detail="A heater, cooler or Tilt on this batch is already in use by another "
                   "fermenting or conditioning batch.",
        )


async def ensure_equipment_free(
    db: AsyncSession,
    user: AuthUser,
    *,
    status: Optional[str],
    heater: Optional[str],
    cooler: Optional[str],
    device_id: Optional[str],
    exclude_batch_id: Optional[int] = None,
) -> None:
    """Raise 409 if another controlled batch already uses this heater/cooler/sensor.

    One set of equipment per controlled (fermenting/conditioning) batch (tilt_ui-8d49).
    A switch counts as shared whether it is the other batch's heater or cooler.
    """
    if heater and cooler and heater == cooler:
        raise HTTPException(
            status_code=409,
            detail=f"'{heater}' cannot be both the heater and the cooler of one batch.",
        )
    if status not in CONTROLLED_STATUSES:
        return

    base = [
        user_owns_batch(user),
        Batch.status.in_(CONTROLLED_STATUSES),
        Batch.deleted_at.is_(None),
    ]
    if exclude_batch_id is not None:
        base.append(Batch.id != exclude_batch_id)

    checks = []
    for entity, label in ((heater, "Heater"), (cooler, "Cooler")):
        if entity:
            checks.append((
                or_(Batch.heater_entity_id == entity, Batch.cooler_entity_id == entity),
                f"{label} entity '{entity}'",
            ))
    if device_id:
        checks.append((Batch.device_id == device_id, f"Device (Tilt) '{device_id}'"))

    for condition, what in checks:
        result = await db.execute(select(Batch).where(*base, condition).limit(1))
        other = result.scalars().first()
        if other:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{what} is already in use by {other.status} batch "
                    f"'{other.name or 'Batch #' + str(other.batch_number)}' (ID: {other.id}). "
                    f"Each heater, cooler and Tilt can only be used by one fermenting or "
                    f"conditioning batch at a time."
                ),
            )


def _require_target_with_equipment(heater: Optional[str], cooler: Optional[str], target: Optional[float]) -> None:
    """The temperature controller only drives batches that have their own
    temp_target. Without one, a heater or cooler would be assigned but never
    switched, with no warning (tilt_ui-okkc)."""
    if (heater or cooler) and target is None:
        raise HTTPException(
            status_code=422,
            detail="temp_target is required when a heater or cooler is set",
        )


def _require_complete_rest_rule(batch: Batch) -> None:
    """The rule needs a rest temperature, and a batch target: the controller only
    drives batches that have their own temp_target."""
    if batch.rest_trigger_percent is None:
        return
    if batch.rest_temp_target is None:
        raise HTTPException(status_code=422, detail="rest_temp_target is required when rest_trigger_percent is set")
    if batch.temp_target is None:
        raise HTTPException(status_code=422, detail="temp_target is required when rest_trigger_percent is set")


def _rest_rule_changed(old: tuple, new: tuple) -> bool:
    """True when trigger percent or rest temperature really changed. The batch form
    shows Fahrenheit to 1 decimal, so an untouched value comes back up to 0.05 F
    (0.028 C) off, while the smallest real edit (0.1 F) is 0.056 C."""
    return any(
        (a is None) != (b is None) or (a is not None and abs(a - b) > 0.03)
        for a, b in zip(old, new)
    )


@router.get("", response_model=list[BatchResponse])
async def list_batches(
    status: Optional[str] = Query(None, description="Filter by status"),
    device_id: Optional[str] = Query(None, description="Filter by device"),
    include_deleted: bool = Query(False, description="Include soft-deleted batches"),
    deleted_only: bool = Query(False, description="Show only deleted batches (for maintenance)"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """List batches with optional filters. By default excludes deleted batches."""
    query = (
        select(Batch)
        .options(*batch_with_recipe_options(), selectinload(Batch.yeast_strain), selectinload(Batch.tasting_notes), selectinload(Batch.reflections))
        .where(user_owns_batch(user))  # User isolation (LOCAL mode includes unclaimed)
        .order_by(Batch.created_at.desc())
    )

    # Soft delete filter (default: hide deleted)
    if deleted_only:
        query = query.where(Batch.deleted_at.is_not(None))
    elif not include_deleted:
        query = query.where(Batch.deleted_at.is_(None))

    if status:
        query = query.where(Batch.status == status)
    if device_id:
        query = query.where(Batch.device_id == device_id)

    query = query.offset(offset).limit(limit)
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/active", response_model=list[BatchResponse])
async def list_active_batches(
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Active batches: planning, brewing, or fermenting status, not deleted."""
    query = (
        select(Batch)
        .options(*batch_with_recipe_options(), selectinload(Batch.yeast_strain), selectinload(Batch.tasting_notes), selectinload(Batch.reflections))
        .where(
            user_owns_batch(user),  # User isolation (LOCAL mode includes unclaimed)
            Batch.deleted_at.is_(None),
            Batch.status.in_(["planning", "brewing", "fermenting"])
        )
        .order_by(Batch.created_at.desc())
    )
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/completed", response_model=list[BatchResponse])
async def list_completed_batches(
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Historical batches: completed or conditioning, not deleted."""
    query = (
        select(Batch)
        .options(*batch_with_recipe_options(), selectinload(Batch.yeast_strain), selectinload(Batch.tasting_notes), selectinload(Batch.reflections))
        .where(
            user_owns_batch(user),  # User isolation (LOCAL mode includes unclaimed)
            Batch.deleted_at.is_(None),
            Batch.status.in_(["completed", "conditioning"])
        )
        .order_by(Batch.updated_at.desc())
    )
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/{batch_id}", response_model=BatchResponse)
async def get_batch(
    batch_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Get a specific batch by ID."""
    query = (
        select(Batch)
        .options(
            *batch_with_recipe_options(),
            selectinload(Batch.yeast_strain),
            selectinload(Batch.tasting_notes),
            selectinload(Batch.reflections),
        )
        .where(Batch.id == batch_id, user_owns_batch(user))  # User isolation
    )
    result = await db.execute(query)
    batch = result.scalar_one_or_none()

    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    return batch


@router.post("", response_model=BatchResponse, status_code=201)
async def create_batch(
    batch: BatchCreate,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Create a new batch."""
    _require_target_with_equipment(batch.heater_entity_id, batch.cooler_entity_id, batch.temp_target)
    # One set of equipment per controlled batch (409 if heater/cooler/Tilt is taken)
    await ensure_equipment_free(
        db, user,
        status=batch.status,
        heater=batch.heater_entity_id,
        cooler=batch.cooler_entity_id,
        device_id=batch.device_id,
    )

    # Get next batch number
    result = await db.execute(select(func.max(Batch.batch_number)))
    max_num = result.scalar() or 0

    # Get recipe for batch name default and yeast info
    batch_name = batch.name
    yeast_strain_id = batch.yeast_strain_id
    recipe = None
    if batch.recipe_id:
        recipe = (await db.execute(
            recipe_with_ingredients_stmt().where(Recipe.id == batch.recipe_id)
        )).scalar_one_or_none()
        if recipe:
            if not batch_name:
                batch_name = recipe.name
            # Auto-populate yeast_strain_id from recipe's yeast info if not provided
            if not yeast_strain_id and recipe.yeast_name:
                # Try to find matching yeast strain by name
                yeast_result = await db.execute(
                    select(YeastStrain).where(
                        YeastStrain.name.ilike(f"%{recipe.yeast_name}%")
                    ).limit(1)
                )
                yeast_strain = yeast_result.scalar_one_or_none()
                if yeast_strain:
                    yeast_strain_id = yeast_strain.id

    db_batch = Batch(
        user_id=user.user_id,  # Set owner
        recipe_id=batch.recipe_id,
        device_id=batch.device_id,
        yeast_strain_id=yeast_strain_id,
        batch_number=max_num + 1,
        name=batch_name,
        status=batch.status,
        brew_date=batch.brew_date,
        measured_og=batch.measured_og,
        notes=batch.notes,
        heater_entity_id=batch.heater_entity_id,
        cooler_entity_id=batch.cooler_entity_id,
        temp_target=batch.temp_target,
        temp_hysteresis=batch.temp_hysteresis,
        rest_trigger_percent=batch.rest_trigger_percent,
        rest_temp_target=batch.rest_temp_target,
        rest_hold_hours=batch.rest_hold_hours,
        dry_hop_trigger_sg=batch.dry_hop_trigger_sg,
    )
    _require_complete_rest_rule(db_batch)

    # Auto-set start_time if status is fermenting
    if batch.status == "fermenting":
        db_batch.start_time = datetime.now(timezone.utc)
    if db_batch.status not in LIVE_STATUSES:
        snapshot_expected(db_batch, recipe)

    db.add(db_batch)
    await commit_or_409(db)
    await db.refresh(db_batch)

    # Publish MQTT discovery if batch starts in fermenting status
    if batch.status == "fermenting":
        await publish_batch_discovery(
            batch_name=db_batch.name or f"Batch #{db_batch.batch_number}",
        )

    # Always load relationships for response (tasting_notes, reflections need eager load)
    query = (
        select(Batch)
        .options(
            *batch_with_recipe_options(),
            selectinload(Batch.yeast_strain),
            selectinload(Batch.tasting_notes),
            selectinload(Batch.reflections),
        )
        .where(Batch.id == db_batch.id)
    )
    result = await db.execute(query)
    db_batch = result.scalar_one()

    return db_batch


@router.put("/{batch_id}", response_model=BatchResponse)
async def update_batch(
    batch_id: int,
    update: BatchUpdate,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Update a batch."""
    # Fetch batch with user isolation
    result = await db.execute(
        select(Batch).where(Batch.id == batch_id, user_owns_batch(user))
    )
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    # One set of equipment per controlled batch (409 if heater/cooler/Tilt is taken).
    # Only checked when the batch enters a controlled status or its equipment changes,
    # so unrelated edits to a legacy (already conflicting) batch are not blocked.
    new_status = update.status if update.status is not None else batch.status
    new_heater = update.heater_entity_id if update.heater_entity_id is not None else batch.heater_entity_id
    new_cooler = update.cooler_entity_id if update.cooler_entity_id is not None else batch.cooler_entity_id
    new_device_id = update.device_id if update.device_id is not None else batch.device_id
    entering_controlled = new_status in CONTROLLED_STATUSES and batch.status not in CONTROLLED_STATUSES
    equipment_changed = (
        new_heater != batch.heater_entity_id
        or new_cooler != batch.cooler_entity_id
        or new_device_id != batch.device_id
    )
    if entering_controlled or new_heater != batch.heater_entity_id or new_cooler != batch.cooler_entity_id:
        # Not on other edits (notes, a new Tilt): a legacy batch that already has
        # equipment and no target must stay editable.
        _require_target_with_equipment(
            new_heater, new_cooler,
            update.temp_target if update.temp_target is not None else batch.temp_target,
        )
    if entering_controlled or equipment_changed:
        await ensure_equipment_free(
            db, user,
            status=new_status,
            heater=new_heater,
            cooler=new_cooler,
            device_id=new_device_id,
            exclude_batch_id=batch_id,
        )

    # Expected stats snapshot (D6): taken on leaving planning/brewing, and again
    # when the recipe is reassigned or unlinked at/after fermenting. Loaded before
    # any field changes so the query cannot flush half an update.
    recipe_field_set = "recipe_id" in update.model_fields_set  # explicit null unlinks
    new_recipe_id = update.recipe_id if recipe_field_set else batch.recipe_id
    recipe_changed = new_recipe_id != batch.recipe_id
    was_live = (batch.status or "planning") in LIVE_STATUSES
    resnapshot = (new_status not in LIVE_STATUSES) and (was_live or recipe_changed)
    snapshot_recipe = None
    if resnapshot and new_recipe_id is not None:
        snapshot_recipe = (await db.execute(
            recipe_with_ingredients_stmt().where(Recipe.id == new_recipe_id)
        )).scalar_one_or_none()

    # Update fields if provided
    if recipe_field_set:
        batch.recipe_id = update.recipe_id
    if update.name is not None:
        batch.name = update.name
    if update.status is not None:
        old_status = batch.status
        batch.status = update.status
        # Auto-deduct inventory when entering brewing status
        if update.status == "brewing" and old_status != "brewing":
            batch.brewing_started_at = datetime.now(timezone.utc)
            if batch.recipe_id:
                # Load recipe with ingredients
                recipe_result = await db.execute(
                    select(Recipe)
                    .options(
                        selectinload(Recipe.hops),
                        selectinload(Recipe.cultures),
                    )
                    .where(Recipe.id == batch.recipe_id)
                )
                recipe = recipe_result.scalar_one_or_none()
                if recipe:
                    deduction_report = await deduct_inventory_for_batch(
                        db, batch_id, recipe, user_id=getattr(user, 'user_id', None)
                    )
                    if deduction_report:
                        logger.info(
                            "Batch %d: deducted %d inventory items",
                            batch_id, len(deduction_report),
                        )
        # Reverse inventory deductions if batch moves back to planning
        elif update.status == "planning" and old_status == "brewing":
            restored = await reverse_inventory_deductions(db, batch_id)
            if restored:
                logger.info(
                    "Batch %d: reversed %d inventory deductions",
                    batch_id, len(restored),
                )
        # Auto-set timestamps on status change
        if update.status == "fermenting" and old_status != "fermenting":
            batch.start_time = datetime.now(timezone.utc)
        elif update.status in ["conditioning", "completed"] and old_status == "fermenting":
            batch.end_time = datetime.now(timezone.utc)

        # Clean up runtime state when batch leaves fermenting status
        if old_status == "fermenting" and update.status != "fermenting":
            from ..temp_controller import cleanup_batch_state
            cleanup_batch_state(batch_id)

        # MQTT: Publish discovery when entering fermenting status
        if update.status == "fermenting" and old_status != "fermenting":
            await publish_batch_discovery(
                batch_name=batch.name or f"Batch #{batch.batch_number}",
            )
        # MQTT: Mark unavailable when completing/archiving batch
        elif update.status in ["completed", "archived"]:
            await mark_batch_unavailable()

        if update.measured_og is not None:
            batch.measured_og = update.measured_og  # before the FG below, for ABV
        # Auto-populate measured_fg when completing (if not already set). An up
        # ready-to-crash notice holds the warm, settled FG; the last reading may
        # come from cold, crashed beer, which reads high (tilt_ui-r1hq).
        from ..services.alert_service import crash_ready_held_sg, set_measured_fg
        if update.status == "completed" and batch.measured_fg is None:
            with db.no_autoflush:  # a flush here would turn a 409 conflict into a 500
                held_fg = await crash_ready_held_sg(db, batch_id)
            if held_fg is not None:
                set_measured_fg(batch, held_fg)
        if update.status == "completed" and batch.measured_fg is None and batch.measured_og:
            with db.no_autoflush:
                # Get the last reading for this batch to capture final gravity
                last_reading_query = (
                    select(Reading)
                    .where(Reading.batch_id == batch_id)
                    .order_by(Reading.timestamp.desc())
                    .limit(1)
                )
                last_reading_result = await db.execute(last_reading_query)
                last_reading = last_reading_result.scalar_one_or_none()
                if last_reading:
                    # Use filtered SG if available, otherwise calibrated
                    final_sg = last_reading.sg_filtered or last_reading.sg_calibrated
                    if final_sg:
                        set_measured_fg(batch, final_sg)

        # Release device when batch is completed or archived
        if update.status in ["completed", "archived"]:
            batch.device_id = None
    if update.device_id is not None:
        batch.device_id = update.device_id
    if update.yeast_strain_id is not None:
        batch.yeast_strain_id = update.yeast_strain_id
    if update.brew_date is not None:
        batch.brew_date = update.brew_date
    if update.start_time is not None:
        batch.start_time = update.start_time
    if update.end_time is not None:
        batch.end_time = update.end_time
    if update.measured_og is not None:
        batch.measured_og = update.measured_og
        if update.measured_fg is None and batch.measured_fg is not None:
            from ..services.alert_service import set_measured_fg
            set_measured_fg(batch, batch.measured_fg)  # ABV and attenuation follow the new OG
    if update.measured_fg is not None:
        from ..services.alert_service import set_measured_fg
        set_measured_fg(batch, update.measured_fg)  # also ABV and attenuation
    if update.notes is not None:
        batch.notes = update.notes
    # Temperature control fields
    if update.heater_entity_id is not None:
        batch.heater_entity_id = update.heater_entity_id
    if update.cooler_entity_id is not None:
        batch.cooler_entity_id = update.cooler_entity_id
    if update.temp_target is not None:
        batch.temp_target = update.temp_target
    if update.temp_hysteresis is not None:
        batch.temp_hysteresis = update.temp_hysteresis
    # Automatic diacetyl rest rule (tilt_ui-ml8e). Unlike the fields above, an
    # explicit null is meaningful here: it switches the rule off (percent) or
    # returns to the default hold time.
    old_rule = (batch.rest_trigger_percent, batch.rest_temp_target)
    if "rest_trigger_percent" in update.model_fields_set:
        batch.rest_trigger_percent = update.rest_trigger_percent
    if update.rest_temp_target is not None:
        batch.rest_temp_target = update.rest_temp_target
    if "rest_hold_hours" in update.model_fields_set:
        batch.rest_hold_hours = update.rest_hold_hours
    if "dry_hop_trigger_sg" in update.model_fields_set:  # null = back to the default
        batch.dry_hop_trigger_sg = update.dry_hop_trigger_sg
    if resnapshot:
        old_gravities = (batch.expected_og, batch.expected_fg)
        snapshot_expected(batch, snapshot_recipe)
        if old_gravities != (batch.expected_og, batch.expected_fg):
            # The rest hold was timed against the old gravities; rest_fired_at stays.
            batch.rest_below_since = batch.rest_confirmed_at = batch.rest_hold_trigger_sg = None
    elif new_status in LIVE_STATUSES and not was_live:
        snapshot_expected(batch, None)  # back to planning/brewing: read the recipe live again
    _require_complete_rest_rule(batch)
    if _rest_rule_changed(old_rule, (batch.rest_trigger_percent, batch.rest_temp_target)):
        # A changed rule is a new rule: re-arm it. An unchanged rule that already
        # fired stays fired, so re-saving the batch cannot undo a later cold crash.
        batch.rest_fired_at = batch.rest_below_since = batch.rest_confirmed_at = batch.rest_hold_trigger_sg = None
    # Reading control
    pause_changed = update.readings_paused is not None and update.readings_paused != batch.readings_paused
    if pause_changed:
        batch.readings_paused = update.readings_paused
        batch.readings_pause_changed_at = datetime.now(timezone.utc)
        # The rest rule needs an unbroken hold
        batch.rest_below_since = batch.rest_confirmed_at = batch.rest_hold_trigger_sg = None
    # Timer state
    if update.timer_phase is not None:
        batch.timer_phase = update.timer_phase
    if update.timer_started_at is not None:
        batch.timer_started_at = update.timer_started_at
    if update.timer_duration_seconds is not None:
        batch.timer_duration_seconds = update.timer_duration_seconds
    if update.timer_paused_at is not None:
        batch.timer_paused_at = update.timer_paused_at
    # Brew day observation fields
    if update.actual_mash_temp is not None:
        batch.actual_mash_temp = update.actual_mash_temp
    if update.actual_mash_ph is not None:
        batch.actual_mash_ph = update.actual_mash_ph
    if update.strike_water_volume is not None:
        batch.strike_water_volume = update.strike_water_volume
    if update.pre_boil_gravity is not None:
        batch.pre_boil_gravity = update.pre_boil_gravity
    if update.pre_boil_volume is not None:
        batch.pre_boil_volume = update.pre_boil_volume
    if update.post_boil_volume is not None:
        batch.post_boil_volume = update.post_boil_volume
    if update.actual_efficiency is not None:
        batch.actual_efficiency = update.actual_efficiency
    if update.brew_day_notes is not None:
        batch.brew_day_notes = update.brew_day_notes
    # Packaging info
    if update.packaged_at is not None:
        batch.packaged_at = update.packaged_at
    if update.packaging_type is not None:
        batch.packaging_type = update.packaging_type
    if update.packaging_volume is not None:
        batch.packaging_volume = update.packaging_volume
    if update.carbonation_method is not None:
        batch.carbonation_method = update.carbonation_method
    if update.priming_sugar_type is not None:
        batch.priming_sugar_type = update.priming_sugar_type
    if update.priming_sugar_amount is not None:
        batch.priming_sugar_amount = update.priming_sugar_amount
    if update.packaging_notes is not None:
        batch.packaging_notes = update.packaging_notes

    await commit_or_409(db)
    # After the commit above: a query here would flush early and turn an
    # equipment conflict into a 500.
    from ..services.alert_service import AlertType, _clear_alert, end_crash_ready
    from ..temp_controller import REST_MIN_ACTIVE_TARGET_C, _trigger_immediate_check
    if pause_changed:
        _trigger_immediate_check()  # first: nothing below may keep the switches on
    now = datetime.now(timezone.utc)
    cleared = False
    if pause_changed:
        # Both are judged again from now on; a forgotten pause gets its own reminder.
        for alert_type in (AlertType.SENSOR_STALE, AlertType.SENSOR_OFFLINE):
            cleared = await _clear_alert(db, batch_id, alert_type, now) or cleared
    if batch.rest_trigger_percent is None or batch.status != "fermenting":
        # The controller only clears this warning for batches it still drives.
        cleared = await _clear_alert(db, batch_id, AlertType.REST_BLOCKED, now) or cleared
    if batch.status != "fermenting" or (
        batch.temp_target is not None and batch.temp_target < REST_MIN_ACTIVE_TARGET_C
    ):
        # Ingest stops for these batches (or may be paused), so clear it here too.
        cleared = await end_crash_ready(db, batch_id, now) or cleared
    if cleared:
        await db.commit()
    await db.refresh(batch)

    # Always reload batch with eager loading to avoid MissingGreenlet errors
    # Load recipe relationship for response with eager loading of nested style
    stmt = select(Batch).where(Batch.id == batch_id).options(
        *batch_with_recipe_options(),
        selectinload(Batch.yeast_strain),
        selectinload(Batch.tasting_notes),
        selectinload(Batch.reflections),
    )
    result = await db.execute(stmt)
    batch = result.scalar_one()

    return batch


@router.post("/{batch_id}/dry-hop-done", response_model=BatchResponse)
async def mark_dry_hop_done(
    batch_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Mark the dry hop as added (tilt_ui-n1w7): stops the reminder."""
    batch = await get_user_batch(batch_id, user, db)
    if batch.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Batch not found")
    from ..services.alert_service import AlertType, _clear_alert, rearm_crash_ready
    now = datetime.now(timezone.utc)
    batch.dry_hop_done_at = now
    await _clear_alert(db, batch_id, AlertType.DRY_HOP_DUE, now)
    await _clear_alert(db, batch_id, AlertType.CRASH_WAIT_DRY_HOP, now)
    await rearm_crash_ready(db, batch_id, now)  # hop creep may follow: not ready yet
    await db.commit()
    return await get_batch(batch_id, user, db)


@router.post("/{batch_id}/crash-ready/not-yet", response_model=BatchResponse)
async def crash_ready_not_yet(
    batch_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """The brewer is not crashing yet (tilt_ui-ifmj), e.g. a forced diacetyl
    test smelled of butter: take the ready notice down. It comes back once
    gravity has held for another 48 h, unlike a dismissal, which is final."""
    batch = await get_user_batch(batch_id, user, db)
    if batch.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Batch not found")
    from ..services.alert_service import rearm_crash_ready
    await rearm_crash_ready(db, batch_id, datetime.now(timezone.utc))
    await db.commit()
    return await get_batch(batch_id, user, db)


@router.get("/{batch_id}/inventory-check")
async def check_batch_inventory(
    batch_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Check if inventory has sufficient ingredients for this batch's recipe."""
    # Fetch batch
    result = await db.execute(
        select(Batch).where(Batch.id == batch_id, user_owns_batch(user))
    )
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    if not batch.recipe_id:
        return {"hops": [], "yeast": [], "all_sufficient": True, "message": "No recipe linked"}

    # Load recipe with ingredients
    recipe_result = await db.execute(
        select(Recipe)
        .options(selectinload(Recipe.hops), selectinload(Recipe.cultures))
        .where(Recipe.id == batch.recipe_id)
    )
    recipe = recipe_result.scalar_one_or_none()
    if not recipe:
        return {"hops": [], "yeast": [], "all_sufficient": True, "message": "Recipe not found"}

    # Load user's inventory
    settings = get_settings()
    hop_query = select(HopInventory).where(HopInventory.amount_grams > 0)
    yeast_query = select(YeastInventory).options(selectinload(YeastInventory.yeast_strain)).where(YeastInventory.quantity > 0)

    if not settings.is_local:
        hop_query = hop_query.where(HopInventory.user_id == user.user_id)
        yeast_query = yeast_query.where(YeastInventory.user_id == user.user_id)

    hop_result = await db.execute(hop_query)
    yeast_result = await db.execute(yeast_query)

    return check_inventory_availability(
        recipe.hops,
        recipe.cultures,
        hop_result.scalars().all(),
        yeast_result.scalars().all(),
    )


@router.get("/{batch_id}/inventory-deductions", response_model=list[InventoryDeductionResponse])
async def get_batch_deductions(
    batch_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Get inventory deductions for a batch."""
    # Verify batch ownership
    batch_result = await db.execute(
        select(Batch).where(Batch.id == batch_id, user_owns_batch(user))
    )
    if not batch_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Batch not found")

    result = await db.execute(
        select(InventoryDeduction)
        .where(InventoryDeduction.batch_id == batch_id)
        .order_by(InventoryDeduction.created_at)
    )
    return result.scalars().all()


@router.post("/{batch_id}/delete")
async def soft_delete_batch(
    batch_id: int,
    hard_delete: bool = Query(False, description="Cascade delete readings"),
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Soft delete or hard delete a batch.

    - Soft delete (default): Sets deleted_at timestamp, preserves all data
    - Hard delete: Cascade removes all readings via relationship
    """
    batch = await get_user_batch(batch_id, user, db)

    # Mark MQTT entities unavailable before deleting
    await mark_batch_unavailable()

    if hard_delete:
        # Hard delete: cascade removes readings via relationship
        await db.delete(batch)
        await db.commit()
        return {"status": "deleted", "type": "hard", "batch_id": batch_id}
    else:
        # Soft delete: set timestamp
        batch.deleted_at = datetime.now(timezone.utc)
        await db.commit()
        return {"status": "deleted", "type": "soft", "batch_id": batch_id}


@router.post("/{batch_id}/restore")
async def restore_batch(
    batch_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Restore a soft-deleted batch."""
    batch = await get_user_batch(batch_id, user, db)
    if not batch.deleted_at:
        raise HTTPException(status_code=400, detail="Batch is not deleted")

    batch.deleted_at = None
    await db.commit()
    return {"status": "restored", "batch_id": batch_id}


@router.get("/{batch_id}/progress", response_model=BatchProgressResponse)
async def get_batch_progress(
    batch_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Get fermentation progress for a batch."""
    # Get batch with recipe and user isolation
    query = (
        select(Batch)
        .options(*batch_with_recipe_options(), selectinload(Batch.yeast_strain), selectinload(Batch.tasting_notes), selectinload(Batch.reflections))
        .where(Batch.id == batch_id, user_owns_batch(user))
    )
    result = await db.execute(query)
    batch = result.scalar_one_or_none()

    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    # Get current SG and temperature from latest reading
    # Temperature is in Celsius (converted from Tilt's Fahrenheit broadcast on ingestion)
    # Frontend will convert based on user preference
    current_sg = None
    current_temp = None
    if batch.device_id and batch.device_id in latest_readings:
        reading = latest_readings[batch.device_id]
        current_sg = reading.get("sg")
        current_temp = reading.get("temp")

    # For completed batches, use measured_fg or last reading as the final gravity
    if batch.status == "completed":
        if batch.measured_fg:
            current_sg = batch.measured_fg
        elif current_sg is None:
            # Get last reading from database if measured_fg not set
            last_reading_query = (
                select(Reading)
                .where(Reading.batch_id == batch_id)
                .order_by(Reading.timestamp.desc())
                .limit(1)
            )
            last_reading_result = await db.execute(last_reading_query)
            last_reading = last_reading_result.scalar_one_or_none()
            if last_reading:
                current_sg = last_reading.sg_filtered or last_reading.sg_calibrated

    # Targets: the batch's expected numbers (live while planning/brewing, snapshot after).
    # A snapshot outlives its recipe, so this does not depend on batch.recipe.
    exp_og, exp_fg, exp_abv = batch_recipe_og(batch), batch_expected_fg(batch), batch_expected_abv(batch)
    targets = {}
    if any(v is not None for v in (exp_og, exp_fg, exp_abv)):
        targets = {"og": exp_og, "fg": exp_fg, "attenuation": None, "abv": exp_abv}
        if exp_og and exp_fg:
            targets["attenuation"] = round(((exp_og - exp_fg) / (exp_og - 1.0)) * 100, 1)

    # Calculate measured values
    measured = {
        "og": batch.measured_og,
        "current_sg": current_sg,
        "attenuation": None,
        "abv": None,
        # For completed batches, use measured_fg if available, otherwise current_sg (last reading)
        "fg": batch.measured_fg if batch.measured_fg else (current_sg if batch.status == "completed" else None),
    }
    # For completed batches with stored values, use those
    if batch.status == "completed" and batch.measured_abv is not None:
        measured["abv"] = round(batch.measured_abv, 1)
        measured["attenuation"] = round(batch.measured_attenuation, 1) if batch.measured_attenuation else None
    elif batch.measured_og and current_sg:
        measured["attenuation"] = round(
            ((batch.measured_og - current_sg) / (batch.measured_og - 1.0)) * 100, 1
        )
        measured["abv"] = round((batch.measured_og - current_sg) * 131.25, 1)

    # Calculate progress
    progress = {
        "percent_complete": None,
        "sg_remaining": None,
        "estimated_days_remaining": None,
    }
    og = batch.measured_og or (targets.get("og") if targets else None)
    fg = targets.get("fg") if targets else None
    if og and fg and current_sg:
        total_drop = og - fg
        current_drop = og - current_sg
        if total_drop > 0:
            # Clamp to 0-100% (negative when current SG > OG at fermentation start)
            progress["percent_complete"] = round(max(0, min(100, (current_drop / total_drop) * 100)), 1)
            progress["sg_remaining"] = round(max(0, current_sg - fg), 4)

    # Temperature status
    temperature = {
        "current": current_temp,
        "yeast_min": batch.recipe.yeast_temp_min if batch.recipe else None,
        "yeast_max": batch.recipe.yeast_temp_max if batch.recipe else None,
        "status": "unknown",
    }
    if current_temp and batch.recipe:
        ymin = batch.recipe.yeast_temp_min
        ymax = batch.recipe.yeast_temp_max
        if ymin and ymax:
            if ymin <= current_temp <= ymax:
                temperature["status"] = "in_range"
            elif current_temp < ymin:
                temperature["status"] = "too_cold"
            else:
                temperature["status"] = "too_hot"

    return BatchProgressResponse(
        batch_id=batch.id,
        recipe_name=batch.recipe.name if batch.recipe else batch.name,
        status=batch.status,
        targets=targets,
        measured=measured,
        progress=progress,
        temperature=temperature,
    )


@router.get("/{batch_id}/predictions", response_model=BatchPredictionsResponse)
async def get_batch_predictions(
    batch_id: int,
    model: str = Query("auto", description="Prediction model: exponential, gompertz, logistic, or auto (best fit)"),
    db: AsyncSession = Depends(get_db),
):
    """Get ML predictions for a batch.

    Args:
        batch_id: The batch ID to get predictions for
        model: Model type to use for predictions:
            - "auto": Try all models, return best R² (default)
            - "exponential": Simple exponential decay
            - "gompertz": S-curve with lag phase
            - "logistic": Symmetric S-curve

    Returns:
        Dictionary containing:
        - available (bool): Whether predictions are available
        - predicted_fg (float): Predicted final gravity
        - predicted_og (float): Predicted original gravity
        - estimated_completion (str): ISO timestamp of predicted completion
        - hours_to_completion (float): Hours until fermentation completes
        - model_type (str): Type of model used ("exponential", "gompertz", "logistic")
        - r_squared (float): Model fit quality (0.0-1.0)
        - num_readings (int): Number of readings used for prediction
        - error (str): Error message if available=False
        - reason (str): Reason why predictions unavailable
    """
    from ..main import get_ml_manager

    # Get batch with recipe eagerly loaded
    result = await db.execute(
        select(Batch)
        .options(*batch_with_recipe_options())
        .where(Batch.id == batch_id, Batch.deleted_at.is_(None))
    )
    batch = result.scalar_one_or_none()

    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    ml_mgr = get_ml_manager()
    if not ml_mgr:
        return {"available": False}
    return await ml_mgr.predict_batch(db, batch, model)


@router.post("/{batch_id}/reload-predictions")
async def reload_batch_predictions(batch_id: int, db: AsyncSession = Depends(get_db)):
    """Reload ML predictions from database history.

    Forces the ML pipeline to recalculate predictions based on current
    database state. Useful after:
    - Data corrections in the database
    - Calibration changes
    - Suspecting stale predictions

    Returns:
        Dictionary with reload status and metrics
    """
    from ..main import get_ml_manager

    # Get batch
    result = await db.execute(
        select(Batch).where(Batch.id == batch_id, Batch.deleted_at.is_(None))
    )
    batch = result.scalar_one_or_none()

    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    # Completed/archived batches use a synthetic ID so a reload never takes
    # over the device's live pipeline (tilt_ui-89af)
    device_id = batch.device_id
    if batch.status in ["completed", "archived"]:
        device_id = f"batch-{batch_id}"
    elif not device_id:
        raise HTTPException(status_code=400, detail="Batch has no device linked")

    # Get ML manager
    ml_mgr = get_ml_manager()
    if not ml_mgr:
        raise HTTPException(status_code=503, detail="ML manager not available")

    # Reload from database
    reload_result = await ml_mgr.reload_from_database(
        device_id=device_id,
        batch_id=batch_id,
        db_session=db
    )

    if not reload_result["success"]:
        raise HTTPException(
            status_code=400,
            detail=reload_result.get("error", "Failed to reload predictions")
        )

    return {
        "success": True,
        "readings_loaded": reload_result["readings_loaded"],
        "message": f"Successfully reloaded {reload_result['readings_loaded']} readings"
    }


@router.get("/{batch_id}/control-events", response_model=list[ControlEventResponse])
async def get_batch_control_events(
    batch_id: int,
    hours: int = Query(24, ge=1, le=720, description="Hours of history to retrieve (max 30 days)"),
    db: AsyncSession = Depends(get_db),
):
    """Get control event history for a batch.

    Returns heating/cooling control events (heat_on, heat_off, cool_on, cool_off)
    for visualization on the fermentation chart.

    Args:
        batch_id: The batch ID to retrieve events for
        hours: Number of hours of history (default 24, max 720 for 30 days)

    Returns:
        List of control events ordered chronologically (oldest first)
    """
    # Verify batch exists
    batch = await db.get(Batch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    # Calculate time range
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)

    # Query control events for this batch
    query = (
        select(ControlEvent)
        .where(
            ControlEvent.batch_id == batch_id,
            ControlEvent.timestamp >= cutoff_time
        )
        .order_by(ControlEvent.timestamp.asc())  # Chronological order (oldest first)
    )

    result = await db.execute(query)
    events = result.scalars().all()

    return events


# ============================================================================
# Fermentation Alerts Endpoints
# ============================================================================

@router.get("/{batch_id}/alerts", response_model=list[FermentationAlertResponse])
async def get_batch_alerts(
    batch_id: int,
    include_cleared: bool = Query(False, description="Include cleared/resolved alerts"),
    db: AsyncSession = Depends(get_db),
):
    """Get fermentation alerts for a batch.

    By default returns only active alerts (cleared_at is null).
    Set include_cleared=true to also return historical/resolved alerts.

    Returns:
        List of fermentation alerts ordered by severity (critical first) then by detection time (newest first)
    """
    # Verify batch exists
    batch = await db.get(Batch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    # Build query
    query = select(FermentationAlert).where(FermentationAlert.batch_id == batch_id)

    # Filter by active status unless include_cleared
    if not include_cleared:
        query = query.where(FermentationAlert.cleared_at.is_(None))

    # Order by severity (critical > warning > info) then by newest first
    # SQLite doesn't have CASE, so we order by last_seen_at descending for now
    query = query.order_by(FermentationAlert.last_seen_at.desc())

    result = await db.execute(query)
    alerts = result.scalars().all()

    return alerts


@router.post("/{batch_id}/alerts/{alert_id}/dismiss")
async def dismiss_alert(
    batch_id: int,
    alert_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Dismiss/clear an active alert.

    Sets cleared_at timestamp to mark the alert as resolved.
    The alert will no longer appear in active alerts list.

    Returns:
        Success status with alert details
    """
    # Get alert and verify it belongs to the batch
    alert = await db.get(FermentationAlert, alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")

    if alert.batch_id != batch_id:
        raise HTTPException(status_code=400, detail="Alert does not belong to this batch")

    if alert.cleared_at is not None:
        raise HTTPException(status_code=400, detail="Alert is already cleared")

    # Clear the alert
    alert.cleared_at = datetime.now(timezone.utc)
    await db.commit()

    return {
        "status": "dismissed",
        "alert_id": alert_id,
        "alert_type": alert.alert_type,
        "cleared_at": alert.cleared_at.isoformat()
    }


@router.post("/{batch_id}/alerts/dismiss-all")
async def dismiss_all_alerts(
    batch_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Dismiss all active alerts for a batch.

    Sets cleared_at timestamp on all active alerts for the batch.

    Returns:
        Count of alerts dismissed
    """
    # Verify batch exists
    batch = await db.get(Batch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    from ..services.alert_service import AlertType

    # Get all active alerts for this batch
    query = select(FermentationAlert).where(
        FermentationAlert.batch_id == batch_id,
        FermentationAlert.cleared_at.is_(None),
        # The dry hop reminders clear only when marked done (tilt_ui-n1w7, tilt_ui-8ih3)
        FermentationAlert.alert_type.not_in((AlertType.DRY_HOP_DUE, AlertType.CRASH_WAIT_DRY_HOP)),
    )
    result = await db.execute(query)
    alerts = result.scalars().all()

    if not alerts:
        return {"status": "no_alerts", "count": 0}

    # Clear all alerts
    now = datetime.now(timezone.utc)
    for alert in alerts:
        alert.cleared_at = now

    await db.commit()

    return {
        "status": "dismissed",
        "count": len(alerts),
        "cleared_at": now.isoformat()
    }


@router.get("/{batch_id}/readings", response_model=list[ReadingResponse])
async def get_batch_readings(
    batch_id: int,
    hours: Optional[int] = Query(default=None, description="Time window in hours"),
    limit: int = Query(default=5000, le=10000, description="Maximum readings to return"),
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Get ALL readings for a batch, regardless of which device took them.

    This allows viewing historical data even after switching devices mid-ferment.
    Readings are returned in chronological order (oldest first).
    """
    # Verify batch exists and user owns it
    batch = await get_user_batch(batch_id, user, db)

    # Build query for all readings linked to this batch
    query = select(Reading).where(Reading.batch_id == batch_id)

    # Apply time window filter if specified
    if hours:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        query = query.where(Reading.timestamp >= cutoff)

    # Order by timestamp and apply limit
    query = query.order_by(Reading.timestamp.asc()).limit(limit)

    result = await db.execute(query)
    readings = result.scalars().all()

    return [ReadingResponse.model_validate(r) for r in readings]


# ==============================================================================
# Tasting Notes Endpoints
# ==============================================================================


async def _store_tasting_memory(
    db: AsyncSession,
    note: TastingNote,
    batch: Batch,
    user_id: str,
) -> None:
    """Store tasting note as a memory in mem0 (non-blocking, graceful failure)."""
    try:
        from backend.services.memory import add_memory
        from backend.routers.assistant import get_llm_config

        # Only store if there's meaningful content
        has_notable_content = (
            note.overall_notes
            or note.ai_suggestions
            or (note.to_style is False and note.style_deviation_notes)
        )
        if not has_notable_content:
            return

        llm_config = await get_llm_config(db)
        if not llm_config.is_configured():
            logger.debug("LLM not configured, skipping memory storage for tasting note")
            return

        days_str = f"day {note.days_since_packaging}" if note.days_since_packaging else "unknown days"
        messages = [
            {
                "role": "user",
                "content": f"I just tasted batch '{batch.name}' ({days_str} since packaging). Total score: {note.total_score}/25."
            },
            {"role": "assistant", "content": "What are your observations?"},
            {
                "role": "user",
                "content": f"""Overall: {note.overall_notes or 'N/A'}
To style: {'Yes' if note.to_style else 'No - ' + (note.style_deviation_notes or 'No notes')}"""
            }
        ]
        await add_memory(
            messages=messages,
            user_id=user_id,
            llm_config=llm_config,
            metadata={
                "type": "tasting",
                "batch_id": batch.id,
                "batch_name": batch.name,
                "total_score": note.total_score,
                "days_since_packaging": note.days_since_packaging,
            }
        )
        logger.info(f"Stored tasting memory for batch {batch.id}")
    except Exception as e:
        # Non-blocking: log and continue, don't fail the request
        logger.warning(f"Failed to store tasting memory: {e}")


@router.get("/{batch_id}/tasting-notes", response_model=list[TastingNoteResponse])
async def list_tasting_notes(
    batch_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Get all tasting notes for a batch, ordered by tasting date (newest first)."""
    # Verify batch exists and user owns it
    await get_user_batch(batch_id, user, db)

    query = (
        select(TastingNote)
        .where(TastingNote.batch_id == batch_id)
        .order_by(TastingNote.tasted_at.desc())
    )
    result = await db.execute(query)
    return result.scalars().all()


@router.post("/{batch_id}/tasting-notes", response_model=TastingNoteResponse, status_code=201)
async def create_tasting_note(
    batch_id: int,
    note: TastingNoteCreate,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Create a new tasting note for a batch."""
    # Verify batch exists and user owns it
    batch = await get_user_batch(batch_id, user, db)

    # Calculate total score based on scoring version
    scoring_version = note.scoring_version or 1
    if scoring_version == 2:
        # BJCP: sum of all subcategory scores + overall (max 50)
        total = sum(filter(None, [
            note.aroma_malt, note.aroma_hops,
            note.aroma_fermentation, note.aroma_other,
            note.appearance_color, note.appearance_clarity,
            note.appearance_head,
            note.flavor_malt, note.flavor_hops,
            note.flavor_bitterness, note.flavor_fermentation,
            note.flavor_balance, note.flavor_finish,
            note.mouthfeel_body, note.mouthfeel_carbonation,
            note.mouthfeel_warmth,
            note.overall_score,
        ]))
    else:
        # Legacy: sum of 5 category scores (max 25)
        scores = [note.appearance_score, note.aroma_score, note.flavor_score,
                  note.mouthfeel_score, note.overall_score]
        total = sum(s for s in scores if s is not None) if any(s is not None for s in scores) else None

    db_note = TastingNote(
        batch_id=batch_id,
        user_id=user.user_id,
        tasted_at=note.tasted_at or datetime.now(timezone.utc),
        days_since_packaging=note.days_since_packaging,
        serving_temp_c=note.serving_temp_c,
        glassware=note.glassware,
        appearance_score=note.appearance_score,
        appearance_notes=note.appearance_notes,
        aroma_score=note.aroma_score,
        aroma_notes=note.aroma_notes,
        flavor_score=note.flavor_score,
        flavor_notes=note.flavor_notes,
        mouthfeel_score=note.mouthfeel_score,
        mouthfeel_notes=note.mouthfeel_notes,
        overall_score=note.overall_score,
        overall_notes=note.overall_notes,
        total_score=total,
        scoring_version=scoring_version,
        to_style=note.to_style,
        style_deviation_notes=note.style_deviation_notes,
        # BJCP v2 subcategory scores
        aroma_malt=note.aroma_malt,
        aroma_hops=note.aroma_hops,
        aroma_fermentation=note.aroma_fermentation,
        aroma_other=note.aroma_other,
        appearance_color=note.appearance_color,
        appearance_clarity=note.appearance_clarity,
        appearance_head=note.appearance_head,
        flavor_malt=note.flavor_malt,
        flavor_hops=note.flavor_hops,
        flavor_bitterness=note.flavor_bitterness,
        flavor_fermentation=note.flavor_fermentation,
        flavor_balance=note.flavor_balance,
        flavor_finish=note.flavor_finish,
        mouthfeel_body=note.mouthfeel_body,
        mouthfeel_carbonation=note.mouthfeel_carbonation,
        mouthfeel_warmth=note.mouthfeel_warmth,
    )
    db.add(db_note)
    await db.commit()
    await db.refresh(db_note)

    # Store memory in background (non-blocking)
    asyncio.create_task(_store_tasting_memory(db, db_note, batch, user.user_id))

    return db_note


@router.get("/{batch_id}/tasting-notes/{note_id}", response_model=TastingNoteResponse)
async def get_tasting_note(
    batch_id: int,
    note_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Get a specific tasting note."""
    # Verify batch exists and user owns it
    await get_user_batch(batch_id, user, db)

    query = select(TastingNote).where(
        TastingNote.id == note_id,
        TastingNote.batch_id == batch_id
    )
    result = await db.execute(query)
    note = result.scalar_one_or_none()

    if not note:
        raise HTTPException(status_code=404, detail="Tasting note not found")
    return note


@router.put("/{batch_id}/tasting-notes/{note_id}", response_model=TastingNoteResponse)
async def update_tasting_note(
    batch_id: int,
    note_id: int,
    update: TastingNoteUpdate,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Update a tasting note."""
    # Verify batch exists and user owns it
    await get_user_batch(batch_id, user, db)

    query = select(TastingNote).where(
        TastingNote.id == note_id,
        TastingNote.batch_id == batch_id
    )
    result = await db.execute(query)
    note = result.scalar_one_or_none()

    if not note:
        raise HTTPException(status_code=404, detail="Tasting note not found")

    # Update fields
    update_data = update.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(note, key, value)

    # Recalculate total_score based on scoring version (including any updates)
    scoring_version = note.scoring_version or 1
    if scoring_version == 2:
        # BJCP: sum of all subcategory scores + overall (max 50)
        note.total_score = sum(filter(None, [
            note.aroma_malt, note.aroma_hops,
            note.aroma_fermentation, note.aroma_other,
            note.appearance_color, note.appearance_clarity,
            note.appearance_head,
            note.flavor_malt, note.flavor_hops,
            note.flavor_bitterness, note.flavor_fermentation,
            note.flavor_balance, note.flavor_finish,
            note.mouthfeel_body, note.mouthfeel_carbonation,
            note.mouthfeel_warmth,
            note.overall_score,
        ]))
    else:
        # Legacy: sum of 5 category scores (max 25)
        scores = [note.appearance_score, note.aroma_score, note.flavor_score,
                  note.mouthfeel_score, note.overall_score]
        note.total_score = sum(s for s in scores if s is not None) if any(s is not None for s in scores) else None

    await db.commit()
    await db.refresh(note)
    return note


@router.delete("/{batch_id}/tasting-notes/{note_id}", status_code=204)
async def delete_tasting_note(
    batch_id: int,
    note_id: int,
    user: AuthUser = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    """Delete a tasting note."""
    # Verify batch exists and user owns it
    await get_user_batch(batch_id, user, db)

    query = select(TastingNote).where(
        TastingNote.id == note_id,
        TastingNote.batch_id == batch_id
    )
    result = await db.execute(query)
    note = result.scalar_one_or_none()

    if not note:
        raise HTTPException(status_code=404, detail="Tasting note not found")

    await db.delete(note)
    await db.commit()
