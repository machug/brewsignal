import ssl
from pathlib import Path
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncAttrs, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

from .config import settings

# Get database URL from config (supports SQLite for local, PostgreSQL for cloud)
DATABASE_URL = settings.get_database_url()

# Configure engine based on database type
engine_kwargs = {"echo": False}

# PostgreSQL needs connection pooling handled differently for async
if DATABASE_URL.startswith("postgresql"):
    # Use NullPool for serverless/cloud deployments to avoid connection issues
    engine_kwargs["poolclass"] = NullPool
    # asyncpg requires SSL via connect_args, not URL parameters
    # Create SSL context that doesn't verify certificates (Supabase uses self-signed)
    ssl_context = ssl.create_default_context()
    ssl_context.check_hostname = False
    ssl_context.verify_mode = ssl.CERT_NONE
    # Disable prepared statements for PgBouncer/Supabase pooler compatibility
    # Need BOTH cache settings per https://github.com/orgs/supabase/discussions/20775
    engine_kwargs["connect_args"] = {
        "ssl": ssl_context,
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
    }

engine = create_async_engine(DATABASE_URL, **engine_kwargs)

if DATABASE_URL.startswith("sqlite"):
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        # Rollback-journal mode let a reader or a big chat-history write lock out the
        # scanner's commit, dropping Tilt readings ("database is locked"). WAL lets
        # readers and one writer run together; busy_timeout makes writers wait, not fail
        # (tilt_ui-en7s).
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()
async_session_factory = async_sessionmaker(engine, expire_on_commit=False)


class Base(AsyncAttrs, DeclarativeBase):
    pass


def _migrate_add_batch_id_to_readings(conn):
    """Add batch_id column to readings table if not present."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "readings" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("readings")]
    if "batch_id" not in columns:
        conn.execute(text("ALTER TABLE readings ADD COLUMN batch_id INTEGER REFERENCES batches(id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_batch_id ON readings(batch_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_batch_timestamp ON readings(batch_id, timestamp)"))
        print("Migration: Added batch_id column to readings table")


def _migrate_add_ml_columns(conn):
    """Add ML output columns to readings table."""
    from sqlalchemy import inspect, text
    import logging
    inspector = inspect(conn)

    if "readings" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("readings")]

    if "sg_filtered" in columns:
        logging.info("ML columns already exist, skipping migration")
        return

    logging.info("Adding ML output columns to readings table")

    # Add ML columns
    conn.execute(text("""
        ALTER TABLE readings ADD COLUMN sg_filtered REAL
    """))
    conn.execute(text("""
        ALTER TABLE readings ADD COLUMN temp_filtered REAL
    """))
    conn.execute(text("""
        ALTER TABLE readings ADD COLUMN confidence REAL
    """))
    conn.execute(text("""
        ALTER TABLE readings ADD COLUMN sg_rate REAL
    """))
    conn.execute(text("""
        ALTER TABLE readings ADD COLUMN temp_rate REAL
    """))
    conn.execute(text("""
        ALTER TABLE readings ADD COLUMN is_anomaly INTEGER DEFAULT 0
    """))
    conn.execute(text("""
        ALTER TABLE readings ADD COLUMN anomaly_score REAL
    """))
    conn.execute(text("""
        ALTER TABLE readings ADD COLUMN anomaly_reasons TEXT
    """))

    logging.info("ML columns added successfully")


def _migrate_misc_null_unit_to_grams(conn) -> None:
    """Give legacy unitless misc rows an explicit unit once (tilt_ui-qfiy).

    Rows from before amount_unit existed hold kg (weight) or L. The editor
    shows a NULL unit as 'g', so a re-save would read 0.001 kg as 0.001 g.
    Convert to g/ml so every reader agrees.
    """
    from sqlalchemy import inspect, text

    # ponytail: assumes every NULL-unit row is legacy kg/L; true when run
    # because the editor never saved NULL before this marker existed on the Pi.
    marker = "misc_unit_backfill_v1"
    insp = inspect(conn)
    if not (insp.has_table("config") and insp.has_table("recipe_miscs")):
        return
    if conn.execute(text("SELECT 1 FROM config WHERE key = :k"), {"k": marker}).fetchone():
        return
    conn.execute(text(
        "UPDATE recipe_miscs SET amount_kg = amount_kg * 1000, "
        "amount_unit = CASE WHEN amount_is_weight = false THEN 'ml' ELSE 'g' END "
        "WHERE amount_unit IS NULL AND amount_kg IS NOT NULL"
    ))
    conn.execute(text("INSERT INTO config (key, value) VALUES (:k, 'true')"), {"k": marker})


def _migrate_global_control_config_to_celsius(conn) -> None:
    """Convert the global temp_target/temp_hysteresis config to Celsius once (tilt_ui-xrq5.6).

    Until this change the System page always saved these two keys in
    Fahrenheit (the v1 F->C migration converted batch columns, not config),
    so /api/control/status returned 66.2. Any stored value is Fahrenheit
    until the marker is set - including targets below 50 F (cold crash).
    """
    import json
    from sqlalchemy import text

    from sqlalchemy import inspect

    marker = "control_config_celsius_v1"
    if not inspect(conn).has_table("config"):  # SQLite and PostgreSQL
        return
    if conn.execute(text("SELECT 1 FROM config WHERE key = :k"), {"k": marker}).fetchone():
        return
    rows = dict(conn.execute(text(
        "SELECT key, value FROM config WHERE key IN ('temp_target', 'temp_hysteresis')"
    )).fetchall())
    updates = {}
    try:
        updates["temp_target"] = round((float(json.loads(rows["temp_target"])) - 32) * 5 / 9, 1)
    except (KeyError, TypeError, ValueError):
        pass
    try:
        updates["temp_hysteresis"] = round(float(json.loads(rows["temp_hysteresis"])) / 1.8, 2)
    except (KeyError, TypeError, ValueError):
        pass
    for key, value in updates.items():
        conn.execute(text("UPDATE config SET value = :v WHERE key = :k"), {"v": json.dumps(value), "k": key})
    conn.execute(text("INSERT INTO config (key, value) VALUES (:k, 'true')"), {"k": marker})
    if updates:
        print(f"Migration: global control config F->C {updates}")


def _migrate_reset_anthropic_provider(conn) -> None:
    """Move a saved ai_provider "anthropic" to OpenRouter (tilt_ui-dv0f).

    Direct Anthropic was dropped with LiteLLM. An Anthropic key is not valid on
    OpenRouter, so the stored key and model are cleared. Idempotent.
    """
    import json
    import logging
    from sqlalchemy import inspect, text

    if not inspect(conn).has_table("config"):
        return
    row = conn.execute(text("SELECT value FROM config WHERE key = 'ai_provider'")).fetchone()
    if row is None:
        return
    try:
        provider = json.loads(row[0])
    except (TypeError, ValueError):
        provider = row[0]  # unquoted value, as get_llm_config tolerates
    if provider != "anthropic":
        return
    for key, value in (("ai_provider", "openrouter"), ("ai_model", ""), ("ai_api_key", "")):
        updated = conn.execute(text("UPDATE config SET value = :v WHERE key = :k"), {"v": json.dumps(value), "k": key})
        if not updated.rowcount:
            conn.execute(text("INSERT INTO config (key, value) VALUES (:k, :v)"), {"k": key, "v": json.dumps(value)})
    logging.getLogger(__name__).warning(
        "AI provider 'anthropic' is no longer supported; switched to OpenRouter. Re-enter an OpenRouter API key."
    )


async def _migrate_temps_fahrenheit_to_celsius(engine):
    """Convert all temperature data from Fahrenheit to Celsius.

    Uses explicit migration tracking via config table to prevent double-migration.
    """
    from sqlalchemy import text
    import logging

    async with engine.begin() as conn:
        # Check if config table exists
        result = await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='config'"
        ))
        if not result.fetchone():
            logging.info("Config table doesn't exist yet, skipping temperature migration")
            return

        # Check if migration already completed via explicit flag
        result = await conn.execute(text(
            "SELECT value FROM config WHERE key = 'temp_migration_v1_complete'"
        ))
        if result.fetchone():
            logging.info("Temperature migration already completed (tracked via config)")
            return

        # Check if readings table exists using SQLite-specific query
        result = await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='readings'"
        ))
        if not result.fetchone():
            logging.info("Readings table doesn't exist yet, skipping temperature migration")
            return

        # Check if migration already applied by sampling a reading (legacy heuristic)
        result = await conn.execute(text(
            "SELECT temp_raw FROM readings WHERE temp_raw IS NOT NULL LIMIT 1"
        ))
        row = result.fetchone()

        if not row:
            logging.info("No readings with temperature data, skipping migration")
            # Mark as complete even if no data to prevent future attempts
            await conn.execute(text(
                "INSERT OR REPLACE INTO config (key, value) VALUES ('temp_migration_v1_complete', 'true')"
            ))
            return

        if row[0] < 50:  # Already in Celsius (fermentation temps are 0-40°C)
            logging.info("Temperatures already in Celsius (heuristic check)")
            # Mark as complete to prevent future heuristic checks
            await conn.execute(text(
                "INSERT OR REPLACE INTO config (key, value) VALUES ('temp_migration_v1_complete', 'true')"
            ))
            return

        logging.info("Converting temperatures from Fahrenheit to Celsius")

        # Convert readings table
        await conn.execute(text("""
            UPDATE readings
            SET
                temp_raw = (temp_raw - 32) * 5.0 / 9.0,
                temp_calibrated = (temp_calibrated - 32) * 5.0 / 9.0
            WHERE temp_raw IS NOT NULL OR temp_calibrated IS NOT NULL
        """))

        # Convert calibration points (only if table exists)
        result = await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='calibration_points'"
        ))
        if result.fetchone():
            await conn.execute(text("""
                UPDATE calibration_points
                SET
                    raw_value = (raw_value - 32) * 5.0 / 9.0,
                    actual_value = (actual_value - 32) * 5.0 / 9.0
                WHERE type = 'temp'
            """))

        # Convert batch temperature fields (only if table exists)
        result = await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='batches'"
        ))
        if result.fetchone():
            # Check if any batch has temperature values that need conversion
            # Detect Fahrenheit: temp_target >= 50 OR temp_hysteresis > 10
            # (50°F = 10°C is the boundary - lagers can ferment at 50°F)
            # (Hysteresis >10 must be Fahrenheit since typical values are 0.5-5°C / 1-9°F)
            result = await conn.execute(text("""
                SELECT COUNT(*) FROM batches
                WHERE (temp_target IS NOT NULL AND temp_target >= 50)
                   OR (temp_hysteresis IS NOT NULL AND temp_hysteresis > 10)
            """))
            count = result.scalar()

            if count > 0:
                logging.info(f"Converting {count} batch temperature fields from Fahrenheit to Celsius")
                # Convert temp_target (absolute temperature): (F - 32) * 5/9
                # Convert temp_hysteresis (temperature delta): F * 5/9 (no -32 offset)
                await conn.execute(text("""
                    UPDATE batches
                    SET
                        temp_target = CASE
                            WHEN temp_target IS NOT NULL AND temp_target >= 50
                            THEN (temp_target - 32) * 5.0 / 9.0
                            ELSE temp_target
                        END,
                        temp_hysteresis = CASE
                            WHEN temp_hysteresis IS NOT NULL AND temp_hysteresis > 10
                            THEN temp_hysteresis * 5.0 / 9.0
                            ELSE temp_hysteresis
                        END
                    WHERE (temp_target IS NOT NULL AND temp_target >= 50)
                       OR (temp_hysteresis IS NOT NULL AND temp_hysteresis > 10)
                """))

        # NOTE: ambient_readings table is NOT converted - Home Assistant already sends Celsius

        # Mark migration as complete
        await conn.execute(text(
            "INSERT OR REPLACE INTO config (key, value) VALUES ('temp_migration_v1_complete', 'true')"
        ))

        logging.info("Temperature conversion complete and tracked in config")


async def _migrate_populate_recipe_cultures(engine):
    """Populate recipe_cultures from recipe yeast fields for BeerJSON compliance.

    This ensures all recipes have their yeast info in the cultures table,
    not just stored in legacy fields on the Recipe model.
    """
    import logging
    from sqlalchemy import text

    async with engine.begin() as conn:
        # Check if migration already ran
        result = await conn.execute(text(
            "SELECT value FROM config WHERE key = 'recipe_cultures_migration_complete'"
        ))
        row = result.fetchone()
        if row and row[0] == 'true':
            return  # Already migrated

        # Find recipes with yeast info but no cultures
        result = await conn.execute(text("""
            SELECT r.id, r.yeast_name, r.yeast_lab, r.yeast_product_id,
                   r.yeast_temp_min, r.yeast_temp_max, r.yeast_attenuation
            FROM recipes r
            LEFT JOIN recipe_cultures c ON r.id = c.recipe_id
            WHERE r.yeast_name IS NOT NULL
              AND c.id IS NULL
        """))
        recipes = result.fetchall()

        if recipes:
            logging.info(f"Migrating {len(recipes)} recipes to have cultures")
            for recipe in recipes:
                await conn.execute(text("""
                    INSERT INTO recipe_cultures (
                        recipe_id, name, producer, product_id,
                        temp_min_c, temp_max_c,
                        attenuation_min_percent, attenuation_max_percent
                    ) VALUES (
                        :recipe_id, :name, :producer, :product_id,
                        :temp_min, :temp_max,
                        :attenuation, :attenuation
                    )
                """), {
                    "recipe_id": recipe[0],
                    "name": recipe[1],
                    "producer": recipe[2],
                    "product_id": recipe[3],
                    "temp_min": recipe[4],
                    "temp_max": recipe[5],
                    "attenuation": recipe[6],
                })

            logging.info(f"Created {len(recipes)} recipe_cultures records")

        # Mark migration as complete
        await conn.execute(text(
            "INSERT OR REPLACE INTO config (key, value) VALUES ('recipe_cultures_migration_complete', 'true')"
        ))


def _migrate_extend_tasting_notes(conn):
    """Add extended fields to tasting_notes table."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "tasting_notes" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("tasting_notes")]

    new_columns = [
        ("user_id", "VARCHAR(36)"),
        ("days_since_packaging", "INTEGER"),
        ("serving_temp_c", "REAL"),
        ("glassware", "VARCHAR(50)"),
        ("total_score", "INTEGER"),
        ("to_style", "BOOLEAN"),
        ("style_deviation_notes", "TEXT"),
        ("ai_suggestions", "TEXT"),
        ("interview_transcript", "TEXT"),
    ]

    for col_name, col_type in new_columns:
        if col_name not in columns:
            try:
                conn.execute(text(f"ALTER TABLE tasting_notes ADD COLUMN {col_name} {col_type}"))
                print(f"Migration: Added {col_name} column to tasting_notes table")
            except Exception as e:
                print(f"Migration: Skipping {col_name} on tasting_notes - {e}")

    if "user_id" not in columns:
        try:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasting_notes_user_id ON tasting_notes(user_id)"))
        except Exception:
            pass


def _migrate_add_bjcp_scoring(conn):
    """Add BJCP 50-point subcategory scoring columns to tasting_notes table."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "tasting_notes" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("tasting_notes")]

    new_columns = [
        # Scoring version: 1=legacy 1-5, 2=BJCP 50-point
        ("scoring_version", "INTEGER DEFAULT 1"),
        # Aroma subcategories (0-3 each, max 12)
        ("aroma_malt", "INTEGER"),
        ("aroma_hops", "INTEGER"),
        ("aroma_fermentation", "INTEGER"),
        ("aroma_other", "INTEGER"),
        # Appearance subcategories (0-1 each, max 3)
        ("appearance_color", "INTEGER"),
        ("appearance_clarity", "INTEGER"),
        ("appearance_head", "INTEGER"),
        # Flavor subcategories (varying, max 20)
        ("flavor_malt", "INTEGER"),
        ("flavor_hops", "INTEGER"),
        ("flavor_bitterness", "INTEGER"),
        ("flavor_fermentation", "INTEGER"),
        ("flavor_balance", "INTEGER"),
        ("flavor_finish", "INTEGER"),
        # Mouthfeel subcategories (varying, max 5)
        ("mouthfeel_body", "INTEGER"),
        ("mouthfeel_carbonation", "INTEGER"),
        ("mouthfeel_warmth", "INTEGER"),
    ]

    for col_name, col_type in new_columns:
        if col_name not in columns:
            try:
                conn.execute(text(f"ALTER TABLE tasting_notes ADD COLUMN {col_name} {col_type}"))
                print(f"Migration: Added {col_name} column to tasting_notes table")
            except Exception as e:
                print(f"Migration: Skipping {col_name} on tasting_notes - {e}")


def _column_default_sql(col):
    """Render a SQL DEFAULT literal for a column's model default, or None.

    Used so reconciled columns that the model/API treat as non-optional with a
    default (e.g. recipe_hops.is_extract = False) carry that default at the DB
    level. Postgres ADD COLUMN ... DEFAULT backfills existing rows, so a
    populated table doesn't end up with NULLs the API can't serialize.

    Handles server-side defaults and scalar Python defaults (bool/int/float/str)
    only. Callable defaults (e.g. datetime.now) and complex SQL are left to the
    ORM at insert time — returns None so no DEFAULT clause is emitted.
    """
    sd = col.server_default
    if sd is not None:
        arg = getattr(sd, "arg", None)
        text = getattr(arg, "text", None)
        if text is not None:
            return text
        if isinstance(arg, str):
            return arg
        # Expression server_default (e.g. false()) we can't cheaply render —
        # fall through to the scalar Python default rather than dropping it
        # (Device.paired has server_default=false() AND default=False).

    d = col.default
    if d is not None and getattr(d, "is_scalar", False):
        val = d.arg
        if isinstance(val, bool):
            return "true" if val else "false"
        if isinstance(val, (int, float)):
            return str(val)
        if isinstance(val, str):
            return "'" + val.replace("'", "''") + "'"
    return None


def _plan_column_additions(table, existing_cols, dialect):
    """Return [(column_name, compiled_pg_type, default_sql_or_None)] for columns
    in `table` missing from `existing_cols`. Pure (no DB I/O) so it's unit-testable.

    Columns are emitted WITHOUT a NOT NULL constraint regardless of the model's
    nullability, so `ADD COLUMN` is safe on a populated table — existing rows
    get NULL (or the rendered DEFAULT, when the model declares a scalar/server
    default). The ORM still enforces required-ness on writes and the canonical
    SQLite store is untouched; the goal is column existence so full-model
    SELECTs stop hitting UndefinedColumnError (tilt_ui-xf8). That keeps the
    reconcile total (no residual gaps) with no row-count probing.
    """
    return [
        (col.name, col.type.compile(dialect=dialect), _column_default_sql(col))
        for col in table.columns
        if col.name not in existing_cols
    ]


async def _reconcile_postgres_columns():
    """Cloud-only: add ORM columns missing from the live Postgres schema.

    Supabase owns the Postgres schema out-of-band and its migrations are applied
    by hand, so columns added to the models (through the SQLite migration path)
    routinely never reach Postgres. Any SELECT of the full model then fails with
    UndefinedColumnError (tilt_ui-xf8). create_all already closes the gap for
    missing *tables*; this closes it for missing *columns*.

    Strictly additive and idempotent: ADD COLUMN IF NOT EXISTS only, never drops
    or alters. Types and DB defaults are taken from the model (see
    _plan_column_additions / _column_default_sql) so a defaulted column backfills
    existing rows instead of going NULL.

    LIMITATION: this does not migrate *renamed* columns. If a live table carries
    a legacy name (e.g. recipe_hops.amount_kg now modelled as amount_grams), the
    new column is added empty and the old data is not copied — a rename can't be
    inferred safely and needs a targeted migration. In this deployment the
    affected relationship tables (recipe_hops/_fermentables/_mash_steps/…) are
    empty (ingredients live in recipes.format_extensions), so there is no data to
    carry; revisit if those tables are ever populated on cloud.
    """
    import logging

    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.dialects import postgresql

    # Ensure every model is registered on Base.metadata before we read
    # sorted_tables — importing only backend.database leaves it empty.
    from backend import models  # noqa: F401

    logger = logging.getLogger(__name__)
    dialect = postgresql.dialect()

    async with engine.begin() as conn:
        def _existing(sync_conn):
            insp = sa_inspect(sync_conn)
            names = set(insp.get_table_names(schema="public"))
            return {
                t: {c["name"] for c in insp.get_columns(t, schema="public")}
                for t in names
            }

        existing = await conn.run_sync(_existing)

        added = 0
        for table in Base.metadata.sorted_tables:
            if table.name not in existing:
                continue  # create_all owns missing tables
            for name, coltype, default_sql in _plan_column_additions(
                table, existing[table.name], dialect
            ):
                ddl = (
                    f'ALTER TABLE "public"."{table.name}" '
                    f'ADD COLUMN IF NOT EXISTS "{name}" {coltype}'
                )
                if default_sql is not None:
                    ddl += f" DEFAULT {default_sql}"
                await conn.exec_driver_sql(ddl)
                added += 1
                logger.info(
                    "Schema reconcile: added %s.%s (%s%s)",
                    table.name, name, coltype,
                    f" DEFAULT {default_sql}" if default_sql else "",
                )
        if added:
            logger.info("Schema reconcile: added %d missing column(s)", added)


def _enable_rls_on_app_tables(conn):
    """Hosted: RLS on every app table, so a table create_all makes before its migration is
    applied is never open through the Supabase Data API (anon/authenticated). The app
    connects as the table owner and is unaffected; the frontend never uses the Data API
    for tables. ENABLE is idempotent (codex on tilt_ui-de6v)."""
    from sqlalchemy import text

    for table in Base.metadata.sorted_tables:
        schema = table.schema or "public"
        conn.execute(text(f'ALTER TABLE "{schema}"."{table.name}" ENABLE ROW LEVEL SECURITY'))


_REMOVED_LOCAL_MODELS = (
    "smollm2:360m", "smollm2:135m", "smollm2:1.7b", "gemma2:2b", "phi3:mini", "llama3:8b",
)


def _migrate_reset_removed_local_ai_model(conn) -> None:
    """Reset a saved local Ollama model that cannot call tools to the default (tilt_ui-4qa0).

    Idempotent: only touches ai_model when ai_provider is local and the
    model is one of the removed ids; "" selects DEFAULT_MODELS[LOCAL].
    """
    import json
    import logging
    from sqlalchemy import inspect, text

    from .services.llm.config import DEFAULT_MODELS, LLMProvider

    if not inspect(conn).has_table("config"):
        return
    rows = dict(conn.execute(text(
        "SELECT key, value FROM config WHERE key IN ('ai_provider', 'ai_model')"
    )).fetchall())

    def val(key):
        try:
            return json.loads(rows[key])
        except (KeyError, TypeError, ValueError):
            return rows.get(key)

    # same fallback as get_llm_config(): missing, null or unknown provider means local
    provider = val("ai_provider")
    if not isinstance(provider, str) or provider not in {p.value for p in LLMProvider}:
        provider = "local"
    model = val("ai_model")
    if provider == "local" and isinstance(model, str) and model.strip() in _REMOVED_LOCAL_MODELS:
        conn.execute(text("UPDATE config SET value = :v WHERE key = 'ai_model'"), {"v": json.dumps("")})
        logging.getLogger(__name__).warning(
            "Local AI model %r cannot call tools; reset to the default %s. Run: ollama pull %s",
            model.strip(), DEFAULT_MODELS[LLMProvider.LOCAL], DEFAULT_MODELS[LLMProvider.LOCAL],
        )


async def init_db():
    """Initialize database with migrations.

    Order matters:
    1. Run migrations first (for existing DBs with data)
    2. Then create_all (for new tables/columns in fresh DBs)
    3. Then data migrations (copy tilts to devices)

    IMPORTANT: This function is not thread-safe. Run with a single worker
    during startup to avoid migration race conditions. After initial startup,
    multiple workers can safely access the database for read/write operations.

    CLOUD MODE: When running against PostgreSQL (cloud deployment), most SQLite-specific
    migrations are skipped since the schema is managed by Supabase migrations.
    """
    import logging
    logger = logging.getLogger(__name__)

    # Check if we're in cloud mode (PostgreSQL)
    is_postgres = DATABASE_URL.startswith("postgresql")

    if is_postgres:
        # Cloud mode: PostgreSQL schema is managed by Supabase migrations
        # Only run seeding - skip SQLite-specific migrations
        logger.info("Cloud mode detected - running seeding only")
        async with engine.begin() as conn:
            # Create any tables that might be missing from Supabase schema
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(_enable_rls_on_app_tables)
            await conn.run_sync(_migrate_legacy_chat_threads)
            await conn.run_sync(_migrate_global_control_config_to_celsius)
            await conn.run_sync(_migrate_reset_anthropic_provider)
            await conn.run_sync(_migrate_reset_removed_local_ai_model)
        # create_all adds missing TABLES but not missing COLUMNS. Supabase's
        # schema drifts behind the models because its migrations are applied by
        # hand; reconcile additive column drift so full-model SELECTs don't hit
        # UndefinedColumnError (tilt_ui-xf8). This stays ON the critical path
        # (before the app serves) so a drifted column never reaches live traffic
        # — reflecting all 32 tables over the pooler costs ~15s, which the 120s
        # healthcheckTimeout absorbs (tilt_ui-7ba).
        await _reconcile_postgres_columns()
        async with engine.begin() as conn:
            await conn.run_sync(_migrate_misc_null_unit_to_grams)  # needs amount_unit column
        # Seed reference data (yeast strains, hop varieties, fermentables, styles)
        await _seed_reference_data()
        # NOTE: the recipe style_id backfill is NOT run here. It
        # sweeps every recipe and can exceed the platform healthcheck window on
        # a cold boot. They run off the critical path via run_deferred_backfills()
        # after the app is serving (tilt_ui-h0j). Seeding above is their only
        # prerequisite and is complete.
        return

    # Local mode: Run full SQLite migrations
    async with engine.begin() as conn:
        # Step 1: Schema migrations for existing DBs
        await conn.run_sync(_migrate_add_original_gravity)
        await conn.run_sync(_migrate_create_devices_table)
        await conn.run_sync(_migrate_add_reading_columns)
        await conn.run_sync(_migrate_readings_nullable_tilt_id)
        await conn.run_sync(_migrate_add_ml_columns)

        # BeerJSON support migration (must run before create_all)
        from backend.migrations.add_beerjson_support import migrate_add_beerjson_support
        await migrate_add_beerjson_support(conn)

        # Step 2: Create any missing tables (includes new Style, Recipe, Batch, ChamberReading tables)
        await conn.run_sync(Base.metadata.create_all)

        # Step 3: Migrations that depend on new tables existing
        await conn.run_sync(_migrate_create_recipe_fermentables_table)  # Create recipe_fermentables table
        await conn.run_sync(_migrate_create_recipe_hops_table)  # Create recipe_hops table
        await conn.run_sync(_migrate_create_recipe_yeasts_table)  # Create recipe_yeasts table
        await conn.run_sync(_migrate_create_recipe_miscs_table)  # Create recipe_miscs table
        await conn.run_sync(_migrate_add_recipe_expanded_fields)  # Add expanded BeerXML fields to recipes

        # Enhance ingredient tables with BeerJSON timing support
        from backend.migrations.enhance_ingredient_tables import migrate_enhance_ingredient_tables
        await migrate_enhance_ingredient_tables(conn)

        # Create water chemistry and procedure tables
        from backend.migrations.create_water_and_procedure_tables import migrate_create_water_and_procedure_tables
        await migrate_create_water_and_procedure_tables(conn)

        await conn.run_sync(_migrate_add_batch_id_to_readings)  # Add this line (after batches table exists)
        await conn.run_sync(_migrate_add_batch_heater_columns)  # Add heater control columns to batches
        await conn.run_sync(_migrate_add_batch_id_to_control_events)  # Add batch_id to control_events
        await conn.run_sync(_migrate_add_paired_to_tilts_and_devices)  # Add paired field
        await conn.run_sync(_migrate_add_deleted_at)  # Add soft delete support to batches
        await conn.run_sync(_migrate_add_deleted_at_index)  # Add index on deleted_at column
        await conn.run_sync(_migrate_create_yeast_strains_table)  # Create yeast strain reference table
        await conn.run_sync(_migrate_add_yeast_strain_to_batches)  # Add yeast override to batches
        await conn.run_sync(_migrate_add_batch_phase_timestamps)  # Add phase lifecycle timestamps
        await conn.run_sync(_migrate_add_brew_day_observations)  # Add brew day observation columns
        await conn.run_sync(_migrate_add_packaging_columns)  # Add packaging info columns
        await conn.run_sync(_migrate_create_tasting_notes_table)  # Create tasting notes table
        await conn.run_sync(_migrate_extend_tasting_notes)  # Extend tasting notes with context/AI fields
        await conn.run_sync(_migrate_add_bjcp_scoring)  # Add BJCP 50-point subcategory scoring columns
        await conn.run_sync(_migrate_add_batch_timer_columns)  # Add brew day timer state columns
        await conn.run_sync(_migrate_add_rest_rule_columns)  # Automatic diacetyl rest rule (tilt_ui-ml8e)
        await conn.run_sync(_migrate_add_dry_hop_columns)  # Dry hop reminder (tilt_ui-n1w7)
        await conn.run_sync(_migrate_add_batch_expected_columns)  # tilt_ui-4x2f.3
        await conn.run_sync(_migrate_reset_anthropic_provider)  # tilt_ui-dv0f

        # Add readings_paused column to batches
        from backend.migrations.add_readings_paused import migrate_add_readings_paused
        await migrate_add_readings_paused(conn)

        # Add target_* stat columns to recipes (imported brewer-declared values)
        from backend.migrations.add_recipe_target_stats import migrate_add_recipe_target_stats
        await migrate_add_recipe_target_stats(conn)

        # Retag pre-2.13.0 zero-minute boil hops as whirlpool (data hygiene
        # for recipes imported before the Whirlpool mapping fix in
        # tilt_ui-53n)
        from backend.migrations.backfill_zero_min_boil_to_whirlpool import (
            migrate_backfill_zero_min_boil_to_whirlpool,
        )
        await migrate_backfill_zero_min_boil_to_whirlpool(conn)

        # Add user_id columns for multi-tenant support
        await conn.run_sync(_migrate_add_user_id_columns)

        # Add user_id columns to inventory tables for multi-tenant support
        await conn.run_sync(_migrate_add_inventory_user_id_columns)

    # Convert temperatures F→C (runs outside conn.begin() context since it has its own)
    await _migrate_temps_fahrenheit_to_celsius(engine)
    async with engine.begin() as conn:
        await conn.run_sync(_migrate_global_control_config_to_celsius)
        await conn.run_sync(_migrate_misc_null_unit_to_grams)
        await conn.run_sync(_migrate_reset_removed_local_ai_model)

    async with engine.begin() as conn:
        # Step 4: Data migrations
        await conn.run_sync(_migrate_tilts_to_devices)
        await conn.run_sync(_migrate_mark_outliers_invalid)  # Mark historical outliers
        await conn.run_sync(_migrate_fix_temp_outlier_detection)  # Fix F→C temp check bug
        await conn.run_sync(_migrate_tilts_to_devices_final)  # Final migration: drop tilts table
        await conn.run_sync(_migrate_control_events_tilt_id_to_device_id)  # Migrate control_events to use device_id

    # Add cooler support (runs outside conn.begin() context since it has its own)
    await _migrate_add_cooler_entity()

    # Populate recipe_cultures from recipe yeast fields (BeerJSON compliance)
    await _migrate_populate_recipe_cultures(engine)

    # Migrate yeast_strains table for alcohol_tolerance type change (REAL -> TEXT)
    # Must run separately and then call create_all() again to recreate the table
    reseed_styles = False
    async with engine.begin() as conn:
        await conn.run_sync(_migrate_yeast_strains_alcohol_tolerance)
        # Add comments column to styles for alias searching (NEIPA -> Hazy IPA)
        reseed_styles = await conn.run_sync(_migrate_add_style_comments_column)
        # Add is_extract + amount_ml columns to recipe_hops and relax
        # alpha_acid_percent NOT NULL for Abstrax hop extracts (tilt_ui-0l5)
        await conn.run_sync(_migrate_add_extract_columns)
        # Add title_locked column to ag_ui_threads
        await conn.run_sync(_migrate_add_ag_ui_thread_title_locked)
        # Add user_id column to ag_ui_threads for multi-tenant isolation
        await conn.run_sync(_migrate_add_ag_ui_thread_user_id)
        # Add tool_call_id column to ag_ui_messages for tool history persistence
        await conn.run_sync(_migrate_add_tool_call_id_to_ag_ui_messages)
        # Create inventory_deductions table for brew-day deduction tracking
        await conn.run_sync(_migrate_create_inventory_deductions_table)
        # Recreate the table with correct schema
        await conn.run_sync(Base.metadata.create_all)
        # One set of equipment per controlled batch (needs batches table + all columns)
        await conn.run_sync(_migrate_active_equipment_unique_indexes)
        await conn.run_sync(_migrate_add_control_progress_columns)
        # Import ag_ui threads into the server-held chat history (tilt_ui-qzk0.1)
        await conn.run_sync(_migrate_legacy_chat_threads)

        # Last in the schema block, after target_* exist and every recipe/ingredient
        # column is in place: copies uncalculable stats into target_*, then drops
        # recipes.og/fg/abv/ibu/color_srm (tilt_ui-4x2f.5).
        from backend.migrations.drop_recipe_stat_columns import migrate_drop_recipe_stat_columns
        await migrate_drop_recipe_stat_columns(conn)

    # Seed reference data
    await _seed_reference_data(force_reseed_styles=reseed_styles)

    # NOTE: the recipe style_id backfill runs off the startup critical
    # path via run_deferred_backfills() — see init_db's cloud-mode branch and
    # tilt_ui-h0j. Seeding above is their only prerequisite and is complete.


async def run_deferred_backfills():
    """Run one-time historical recipe backfills off the startup critical path.

    The sweep loads every recipe, so on a cold boot it
    can take long enough to blow a platform healthcheck window (Railway's is
    30s) if run inside init_db before the lifespan yields. They are idempotent
    and config-flag gated, and their only prerequisite (reference-data seeding,
    plus the cloud column reconcile) is done by init_db — so they are safe to
    run after the app is already serving. The lifespan spawns this as a
    background task (tilt_ui-h0j).

    Unlike the schema reconcile (which stays on the critical path so columns
    exist before serving), these are data repairs that don't affect serving
    correctness and can grow with recipe count, so they belong off-path.

    Errors are logged, not raised: a failed backfill must never take the app
    down. Each migration sets its own completion flag only on success, so a
    failure simply retries on the next boot.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        # Backfill NULL recipe.style_id from the free-text type field. Resolves
        # against the seeded BJCP table; gated on a config flag (tilt_ui-ru9).
        from backend.migrations.backfill_recipe_style_id import (
            migrate_backfill_recipe_style_id,
        )
        await migrate_backfill_recipe_style_id(engine)
    except Exception:
        logger.exception(
            "Deferred recipe backfills failed; will retry on next boot"
        )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(_repair_http_ingest_invalid_temps)
    except Exception:
        logger.exception("HTTP ingest temp repair failed; will retry on next boot")


async def _seed_reference_data(force_reseed_styles: bool = False):
    """Seed reference data (yeast strains, hop varieties, fermentables, styles).

    This uses standard SQL that works with both SQLite and PostgreSQL.
    """
    # Seed yeast strains from JSON file
    from .services.yeast_seeder import seed_yeast_strains
    async with async_session_factory() as session:
        result = await seed_yeast_strains(session)
        if result.get("action") == "seeded":
            print(f"Seeded {result.get('count', 0)} yeast strains")

    # Seed hop varieties from JSON file
    from .services.hop_seeder import seed_hop_varieties
    async with async_session_factory() as session:
        result = await seed_hop_varieties(session)
        if result.get("action") == "seeded":
            print(f"Seeded {result.get('count', 0)} hop varieties")

    # Seed fermentables from JSON file
    from .services.fermentable_seeder import seed_fermentables
    async with async_session_factory() as session:
        result = await seed_fermentables(session)
        if result.get("action") == "seeded":
            print(f"Seeded {result.get('count', 0)} fermentables")

    # Seed BJCP styles from JSON file (force re-seed if comments column was just added)
    from .services.style_seeder import seed_styles
    async with async_session_factory() as session:
        result = await seed_styles(session, force=force_reseed_styles)
        if result.get("action") == "seeded":
            print(f"Seeded {result.get('count', 0)} BJCP styles")


def _migrate_add_original_gravity(conn):
    """Add original_gravity column to tilts table if not present."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    # Check if tilts table exists
    if "tilts" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("tilts")]
    if "original_gravity" not in columns:
        conn.execute(text("ALTER TABLE tilts ADD COLUMN original_gravity REAL"))
        print("Migration: Added original_gravity column to tilts table")


def _migrate_create_devices_table(conn):
    """Create devices table if it doesn't exist (without SQLAlchemy metadata)."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "devices" in inspector.get_table_names():
        return  # Table exists, will check data migration separately

    # Create devices table manually (not via create_all)
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS devices (
            id TEXT PRIMARY KEY,
            device_type TEXT NOT NULL DEFAULT 'tilt',
            name TEXT NOT NULL,
            display_name TEXT,
            beer_name TEXT,
            original_gravity REAL,
            native_gravity_unit TEXT DEFAULT 'sg',
            native_temp_unit TEXT DEFAULT 'f',
            calibration_type TEXT DEFAULT 'none',
            calibration_data TEXT,
            auth_token TEXT,
            last_seen TIMESTAMP,
            battery_voltage REAL,
            firmware_version TEXT,
            color TEXT,
            mac TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """))
    print("Migration: Created devices table")


def _migrate_tilts_to_devices(conn):
    """Migrate existing tilts to devices table, preserving calibration offsets."""
    from sqlalchemy import text
    import json

    # Check if tilts table exists and has data
    try:
        result = conn.execute(text("SELECT COUNT(*) FROM tilts"))
        tilt_count = result.scalar()
    except Exception:
        # tilts table doesn't exist (fresh install)
        return

    if tilt_count == 0:
        return  # No tilts to migrate

    # Check if these tilts are already in devices
    result = conn.execute(text("""
        SELECT COUNT(*) FROM devices d
        WHERE EXISTS (SELECT 1 FROM tilts t WHERE t.id = d.id)
    """))
    migrated_count = result.scalar()

    if migrated_count >= tilt_count:
        print(f"Migration: Tilts already migrated ({migrated_count} devices)")
        return

    # Get tilts that need migration
    tilts_to_migrate = conn.execute(text("""
        SELECT id, color, mac, beer_name, original_gravity, last_seen
        FROM tilts
        WHERE id NOT IN (SELECT id FROM devices)
    """)).fetchall()

    # Check if calibration_points table exists
    try:
        has_calibration = conn.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='calibration_points'"
        )).scalar() is not None
    except Exception:
        has_calibration = False

    for tilt in tilts_to_migrate:
        tilt_id = tilt[0]
        color = tilt[1]
        mac = tilt[2]
        beer_name = tilt[3]
        original_gravity = tilt[4]
        last_seen = tilt[5]

        # Calculate calibration offsets from CalibrationPoint table
        sg_offset = 0.0
        temp_offset = 0.0
        calibration_type = "none"

        if has_calibration:
            # Get SG calibration points for this tilt
            sg_points = conn.execute(text("""
                SELECT raw_value, actual_value FROM calibration_points
                WHERE tilt_id = :tilt_id AND type = 'sg'
                ORDER BY raw_value
            """), {"tilt_id": tilt_id}).fetchall()

            # Get temp calibration points for this tilt
            temp_points = conn.execute(text("""
                SELECT raw_value, actual_value FROM calibration_points
                WHERE tilt_id = :tilt_id AND type = 'temp'
                ORDER BY raw_value
            """), {"tilt_id": tilt_id}).fetchall()

            # Determine calibration type based on number of points
            # Use linear interpolation if 2+ points exist for either SG or temp
            has_multi_point = (len(sg_points) >= 2 or len(temp_points) >= 2)

            if has_multi_point:
                calibration_type = "linear"
            elif sg_points or temp_points:
                # Single point: calculate offset
                calibration_type = "offset"
                if sg_points:
                    sg_offset = sg_points[0][1] - sg_points[0][0]
                if temp_points:
                    temp_offset = temp_points[0][1] - temp_points[0][0]

        calibration_data = json.dumps({
            "sg_offset": round(sg_offset, 4),
            "temp_offset": round(temp_offset, 2),
            # Store full calibration points for linear interpolation
            "sg_points": [[p[0], p[1]] for p in sg_points] if has_calibration and sg_points else [],
            "temp_points": [[p[0], p[1]] for p in temp_points] if has_calibration and temp_points else [],
        })

        conn.execute(text("""
            INSERT INTO devices (
                id, device_type, name, color, mac, beer_name,
                original_gravity, calibration_type, calibration_data,
                last_seen, created_at
            ) VALUES (
                :id, 'tilt', :name, :color, :mac, :beer_name,
                :original_gravity, :calibration_type, :calibration_data,
                :last_seen, CURRENT_TIMESTAMP
            )
        """), {
            "id": tilt_id,
            "name": color or tilt_id,
            "color": color,
            "mac": mac,
            "beer_name": beer_name,
            "original_gravity": original_gravity,
            "calibration_type": calibration_type,
            "calibration_data": calibration_data,
            "last_seen": last_seen,
        })

    print(f"Migration: Migrated {len(tilts_to_migrate)} tilts to devices table (with calibration data)")


def _migrate_add_reading_columns(conn):
    """Add new columns to readings table for multi-hydrometer support."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    # Check if readings table exists
    if "readings" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("readings")]

    new_columns = [
        ("device_id", "TEXT REFERENCES devices(id)"),
        ("device_type", "TEXT DEFAULT 'tilt'"),
        ("angle", "REAL"),
        ("battery_voltage", "REAL"),
        ("battery_percent", "INTEGER"),
        ("source_protocol", "TEXT DEFAULT 'ble'"),
        ("status", "TEXT DEFAULT 'valid'"),
        ("is_pre_filtered", "INTEGER DEFAULT 0"),
    ]

    for col_name, col_def in new_columns:
        if col_name not in columns:
            try:
                conn.execute(text(f"ALTER TABLE readings ADD COLUMN {col_name} {col_def}"))
                print(f"Migration: Added {col_name} column to readings table")
            except Exception as e:
                # Column might already exist in some edge cases
                print(f"Migration: Skipping {col_name} - {e}")

    # Create indexes if they don't exist
    try:
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_device_id ON readings(device_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_status ON readings(status)"))
    except Exception:
        pass  # Indexes might already exist


def _migrate_readings_nullable_tilt_id(conn):
    """Make tilt_id nullable in readings table for non-Tilt devices.

    SQLite doesn't support ALTER COLUMN, so we need to recreate the table.
    This migration checks if tilt_id is NOT NULL and recreates the table
    with tilt_id as nullable.
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "readings" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    # Check if tilt_id is currently NOT NULL by looking at table info
    result = conn.execute(text("PRAGMA table_info(readings)"))
    columns_info = result.fetchall()

    # Find tilt_id column and check if it's NOT NULL (notnull=1)
    tilt_id_info = None
    for col in columns_info:
        if col[1] == "tilt_id":  # col[1] is column name
            tilt_id_info = col
            break

    if tilt_id_info is None:
        return  # No tilt_id column, nothing to migrate

    # col[3] is notnull flag (1 = NOT NULL, 0 = nullable)
    if tilt_id_info[3] == 0:
        print("Migration: tilt_id already nullable, skipping")
        return  # Already nullable

    print("Migration: Recreating readings table with nullable tilt_id...")

    # Step 1: Create new table with correct schema
    conn.execute(text("""
        CREATE TABLE readings_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tilt_id VARCHAR(50) REFERENCES tilts(id),
            device_id VARCHAR(100) REFERENCES devices(id),
            device_type VARCHAR(20) DEFAULT 'tilt',
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            sg_raw REAL,
            sg_calibrated REAL,
            temp_raw REAL,
            temp_calibrated REAL,
            rssi INTEGER,
            battery_voltage REAL,
            battery_percent INTEGER,
            angle REAL,
            source_protocol VARCHAR(20) DEFAULT 'ble',
            status VARCHAR(20) DEFAULT 'valid',
            is_pre_filtered INTEGER DEFAULT 0
        )
    """))

    # Step 2: Copy data from old table
    conn.execute(text("""
        INSERT INTO readings_new (
            id, tilt_id, device_id, device_type, timestamp,
            sg_raw, sg_calibrated, temp_raw, temp_calibrated, rssi,
            battery_voltage, battery_percent, angle,
            source_protocol, status, is_pre_filtered
        )
        SELECT
            id, tilt_id, device_id, device_type, timestamp,
            sg_raw, sg_calibrated, temp_raw, temp_calibrated, rssi,
            battery_voltage, battery_percent, angle,
            source_protocol, status, is_pre_filtered
        FROM readings
    """))

    # Step 3: Drop old table
    conn.execute(text("DROP TABLE readings"))

    # Step 4: Rename new table
    conn.execute(text("ALTER TABLE readings_new RENAME TO readings"))

    # Step 5: Recreate indexes
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_tilt_timestamp ON readings(tilt_id, timestamp)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_device_timestamp ON readings(device_id, timestamp)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_timestamp ON readings(timestamp)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_tilt_id ON readings(tilt_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_device_id ON readings(device_id)"))

    print("Migration: Readings table recreated with nullable tilt_id")


def _migrate_add_batch_heater_columns(conn):
    """Add heater control columns to batches table if not present."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "batches" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("batches")]

    new_columns = [
        ("heater_entity_id", "VARCHAR(100)"),
        ("temp_target", "REAL"),
        ("temp_hysteresis", "REAL"),
    ]

    for col_name, col_def in new_columns:
        if col_name not in columns:
            try:
                conn.execute(text(f"ALTER TABLE batches ADD COLUMN {col_name} {col_def}"))
                print(f"Migration: Added {col_name} column to batches table")
            except Exception as e:
                print(f"Migration: Skipping {col_name} - {e}")

    # Add composite index for efficient querying of fermenting batches with heaters
    indexes = [idx["name"] for idx in inspector.get_indexes("batches")]
    if "ix_batch_fermenting_heater" not in indexes:
        try:
            conn.execute(text(
                "CREATE INDEX ix_batch_fermenting_heater ON batches (status, heater_entity_id)"
            ))
            print("Migration: Added ix_batch_fermenting_heater index to batches table")
        except Exception as e:
            print(f"Migration: Skipping index creation - {e}")

    # Add partial unique index to prevent heater conflicts at database level
    if "idx_fermenting_heater_unique" not in indexes:
        try:
            conn.execute(text(
                "CREATE UNIQUE INDEX idx_fermenting_heater_unique "
                "ON batches (heater_entity_id) "
                "WHERE status = 'fermenting' AND heater_entity_id IS NOT NULL"
            ))
            print("Migration: Added unique constraint for fermenting batch heaters")
        except Exception as e:
            print(f"Migration: Skipping unique heater index creation - {e}")

    # Add partial unique index to prevent device conflicts at database level
    if "idx_fermenting_device_unique" not in indexes:
        try:
            conn.execute(text(
                "CREATE UNIQUE INDEX idx_fermenting_device_unique "
                "ON batches (device_id) "
                "WHERE status = 'fermenting' AND device_id IS NOT NULL"
            ))
            print("Migration: Added unique constraint for fermenting batch devices")
        except Exception as e:
            print(f"Migration: Skipping unique device index creation - {e}")


# Statuses in which the temperature controller drives equipment. The controller also
# drives 'planning' batches (cooler only, pre-pitch chilling); those are NOT in the
# unique indexes (a planning batch may be set up before the previous batch ends) and are
# guarded at run time by temp_controller.find_equipment_conflicts instead.
CONTROLLED_STATUSES = ("fermenting", "conditioning")

_ACTIVE_EQUIPMENT_INDEXES = (
    ("idx_active_heater_unique", "heater_entity_id"),
    ("idx_active_cooler_unique", "cooler_entity_id"),
    ("idx_active_device_unique", "device_id"),
)


def _migrate_active_equipment_unique_indexes(conn) -> list[str]:
    """Make heater/cooler/sensor uniqueness cover every controlled status (tilt_ui-8d49).

    The legacy idx_fermenting_*_unique indexes only cover status='fermenting', but the
    controller also drives 'conditioning' batches, so a conditioning and a fermenting batch
    could share equipment (2026-06-10 incident). For each column, if two live active batches
    already collide the stricter index is NOT created (it would fail and, on the Pi, block
    startup): the conflict is logged and the legacy index is left in place. The controller
    independently refuses to drive shared equipment. Never raises.

    Returns the names of conflicted columns (empty when all indexes exist/were created).
    """
    import logging
    from sqlalchemy import text
    logger = logging.getLogger(__name__)

    columns = {row[1] for row in conn.execute(text("PRAGMA table_info(batches)"))}
    if not {"status", "deleted_at", "heater_entity_id", "cooler_entity_id", "device_id"} <= columns:
        return []
    existing = {row[0] for row in conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='batches'"
    ))}
    status_list = ", ".join(f"'{s}'" for s in CONTROLLED_STATUSES)
    predicate = f"status IN ({status_list}) AND deleted_at IS NULL"

    conflicted = []
    for index_name, column in _ACTIVE_EQUIPMENT_INDEXES:
        if index_name in existing:
            continue
        try:
            rows = conn.execute(text(
                f"SELECT {column}, group_concat(id) FROM batches "
                f"WHERE {predicate} AND {column} IS NOT NULL "
                f"GROUP BY {column} HAVING count(*) > 1"
            )).fetchall()
            if rows:
                conflicted.append(column)
                for value, ids in rows:
                    msg = (
                        f"Migration: NOT creating {index_name}: active batches [{ids}] share "
                        f"{column}='{value}'. Fix the assignments; the controller will not drive "
                        f"this equipment until then."
                    )
                    logger.error(msg)
                    print(msg)
                continue
            conn.execute(text(
                f"CREATE UNIQUE INDEX {index_name} ON batches ({column}) "
                f"WHERE {predicate} AND {column} IS NOT NULL"
            ))
            print(f"Migration: Added {index_name} (fermenting + conditioning)")
        except Exception as e:
            logger.error(f"Migration: could not create {index_name}: {e}")
            print(f"Migration: Skipping {index_name} - {e}")
    return conflicted


def _migrate_add_rest_rule_columns(conn) -> None:
    """Add the automatic diacetyl rest rule columns to batches (tilt_ui-ml8e)."""
    from sqlalchemy import text
    columns = {row[1] for row in conn.execute(text("PRAGMA table_info(batches)"))}
    if not columns:
        return  # table missing: create_all makes it with the columns
    for name, ddl in (
        ("rest_trigger_percent", "FLOAT"), ("rest_temp_target", "FLOAT"), ("rest_hold_hours", "FLOAT"),
        ("rest_below_since", "DATETIME"), ("rest_confirmed_at", "DATETIME"),
        ("rest_hold_trigger_sg", "FLOAT"), ("rest_fired_at", "DATETIME"),
    ):
        if name not in columns:
            conn.execute(text(f"ALTER TABLE batches ADD COLUMN {name} {ddl}"))
            print(f"Migration: Added {name} column to batches")


def _migrate_add_dry_hop_columns(conn) -> None:
    """Add the dry hop reminder columns to batches (tilt_ui-n1w7)."""
    from sqlalchemy import text
    columns = {row[1] for row in conn.execute(text("PRAGMA table_info(batches)"))}
    if not columns:
        return  # table missing: create_all makes it with the columns
    for name, ddl in (("dry_hop_trigger_sg", "FLOAT"), ("dry_hop_done_at", "DATETIME")):
        if name not in columns:
            conn.execute(text(f"ALTER TABLE batches ADD COLUMN {name} {ddl}"))
            print(f"Migration: Added {name} column to batches")


_EXPECTED_COLUMNS = (("expected_og", "og"), ("expected_fg", "fg"), ("expected_abv", "abv"),
                     ("expected_ibu", "ibu"), ("expected_srm", "srm"))


def _migrate_add_batch_expected_columns(conn) -> None:
    """Add batches.expected_* (tilt_ui-4x2f.3). Not filled on boot: a snapshot is
    taken only when a batch starts fermenting (D6), and an all-null one stays null."""
    from sqlalchemy import text
    columns = {row[1] for row in conn.execute(text("PRAGMA table_info(batches)"))}
    if not columns:
        return  # table missing: create_all makes it with the columns
    for name, _ in _EXPECTED_COLUMNS:
        if name not in columns:
            conn.execute(text(f"ALTER TABLE batches ADD COLUMN {name} FLOAT"))
            print(f"Migration: Added {name} column to batches")


def _migrate_add_control_progress_columns(conn) -> None:
    """Add the cooler no-progress reference columns to control_entity_state (tilt_ui-xrq5.4)."""
    from sqlalchemy import text
    columns = {row[1] for row in conn.execute(text("PRAGMA table_info(control_entity_state)"))}
    if not columns:
        return  # table missing: create_all makes it with the columns
    for name, ddl in (("progress_ref_temp", "FLOAT"), ("progress_ref_at", "DATETIME"), ("progress_ref_source", "VARCHAR(100)")):
        if name not in columns:
            conn.execute(text(f"ALTER TABLE control_entity_state ADD COLUMN {name} {ddl}"))
            print(f"Migration: Added {name} column to control_entity_state")
    # 'x' and 'ha://x' are one switch, and records are kept without ha:// (tilt_ui-l9an.6)
    conn.execute(text(
        "UPDATE OR IGNORE control_entity_state SET entity_id = substr(entity_id, 6) WHERE entity_id LIKE 'ha://%'"
    ))
    conn.execute(text("DELETE FROM control_entity_state WHERE entity_id LIKE 'ha://%'"))


async def _migrate_add_cooler_entity():
    """Add cooler_entity_id column to batches table."""
    from sqlalchemy import text
    async with engine.begin() as conn:
        # Check if batches table exists
        result = await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='batches'"
        ))
        if not result.fetchone():
            return  # Fresh install, create_all will handle it

        # Check if column exists
        result = await conn.execute(text("PRAGMA table_info(batches)"))
        columns = {row[1] for row in result}

        if "cooler_entity_id" not in columns:
            await conn.execute(text(
                "ALTER TABLE batches ADD COLUMN cooler_entity_id VARCHAR(100)"
            ))
            print("Migration: Added cooler_entity_id column to batches table")


def _migrate_add_batch_id_to_control_events(conn):
    """Add batch_id column to control_events table if not present."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "control_events" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("control_events")]

    if "batch_id" not in columns:
        try:
            conn.execute(text("ALTER TABLE control_events ADD COLUMN batch_id INTEGER"))
            print("Migration: Added batch_id column to control_events table")
        except Exception as e:
            print(f"Migration: Skipping batch_id column - {e}")


def _migrate_add_paired_to_tilts_and_devices(conn):
    """Add paired boolean field and paired_at timestamp to tilts and devices tables."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    # Migrate tilts table
    if "tilts" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("tilts")]
        if "paired" not in columns:
            conn.execute(text("ALTER TABLE tilts ADD COLUMN paired INTEGER DEFAULT 0"))
            print("Migration: Added paired column to tilts table")
        if "paired_at" not in columns:
            conn.execute(text("ALTER TABLE tilts ADD COLUMN paired_at TIMESTAMP"))
            print("Migration: Added paired_at column to tilts table")

        # Create index on paired field
        indexes = [idx["name"] for idx in inspector.get_indexes("tilts")]
        if "ix_tilts_paired" not in indexes:
            conn.execute(text("CREATE INDEX ix_tilts_paired ON tilts (paired)"))
            print("Migration: Added index on tilts.paired")

    # Migrate devices table
    if "devices" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("devices")]
        if "paired" not in columns:
            conn.execute(text("ALTER TABLE devices ADD COLUMN paired INTEGER DEFAULT 0"))
            print("Migration: Added paired column to devices table")
        if "paired_at" not in columns:
            conn.execute(text("ALTER TABLE devices ADD COLUMN paired_at TIMESTAMP"))
            print("Migration: Added paired_at column to devices table")

        # Create index on paired field
        indexes = [idx["name"] for idx in inspector.get_indexes("devices")]
        if "ix_devices_paired" not in indexes:
            conn.execute(text("CREATE INDEX ix_devices_paired ON devices (paired)"))
            print("Migration: Added index on devices.paired")


def _migrate_create_recipe_fermentables_table(conn):
    """Create recipe_fermentables table if it doesn't exist."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "recipe_fermentables" in inspector.get_table_names():
        return  # Table exists

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS recipe_fermentables (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            name VARCHAR(100) NOT NULL,
            type VARCHAR(50),
            amount_kg REAL,
            yield_percent REAL,
            color_lovibond REAL,
            origin VARCHAR(50),
            supplier VARCHAR(100),
            notes TEXT,
            add_after_boil INTEGER DEFAULT 0,
            coarse_fine_diff REAL,
            moisture REAL,
            diastatic_power REAL,
            protein REAL,
            max_in_batch REAL,
            recommend_mash INTEGER
        )
    """))

    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_fermentables_recipe ON recipe_fermentables(recipe_id)"))
    print("Migration: Created recipe_fermentables table")


def _migrate_create_recipe_hops_table(conn):
    """Create recipe_hops table if it doesn't exist."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "recipe_hops" in inspector.get_table_names():
        return

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS recipe_hops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            name VARCHAR(100) NOT NULL,
            alpha_percent REAL,
            amount_kg REAL NOT NULL,
            use VARCHAR(20) NOT NULL,
            time_min REAL,
            form VARCHAR(20),
            type VARCHAR(20),
            origin VARCHAR(50),
            substitutes VARCHAR(200),
            beta_percent REAL,
            hsi REAL,
            humulene REAL,
            caryophyllene REAL,
            cohumulone REAL,
            myrcene REAL,
            notes TEXT
        )
    """))

    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hops_recipe ON recipe_hops(recipe_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hops_use ON recipe_hops(use)"))  # For dry hop queries
    print("Migration: Created recipe_hops table")


def _migrate_create_recipe_yeasts_table(conn):
    """Create recipe_yeasts table if it doesn't exist."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "recipe_yeasts" in inspector.get_table_names():
        return

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS recipe_yeasts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            name VARCHAR(100) NOT NULL,
            lab VARCHAR(100),
            product_id VARCHAR(50),
            type VARCHAR(20),
            form VARCHAR(20),
            attenuation_percent REAL,
            temp_min_c REAL,
            temp_max_c REAL,
            flocculation VARCHAR(20),
            amount_l REAL,
            amount_kg REAL,
            add_to_secondary INTEGER DEFAULT 0,
            best_for TEXT,
            times_cultured INTEGER,
            max_reuse INTEGER,
            notes TEXT
        )
    """))

    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_yeasts_recipe ON recipe_yeasts(recipe_id)"))
    print("Migration: Created recipe_yeasts table")


def _migrate_create_recipe_miscs_table(conn):
    """Create recipe_miscs table if it doesn't exist."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "recipe_miscs" in inspector.get_table_names():
        return

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS recipe_miscs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            name VARCHAR(100) NOT NULL,
            type VARCHAR(50) NOT NULL,
            use VARCHAR(20) NOT NULL,
            time_min REAL,
            amount_kg REAL,
            amount_is_weight INTEGER DEFAULT 1,
            use_for TEXT,
            notes TEXT
        )
    """))

    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_miscs_recipe ON recipe_miscs(recipe_id)"))
    print("Migration: Created recipe_miscs table")


def _migrate_add_recipe_expanded_fields(conn):
    """Add expanded BeerXML fields to recipes table."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "recipes" not in inspector.get_table_names():
        return

    columns = [c["name"] for c in inspector.get_columns("recipes")]

    new_columns = [
        ("brewer", "VARCHAR(100)"),
        ("asst_brewer", "VARCHAR(100)"),
        ("boil_size_l", "REAL"),
        ("boil_time_min", "INTEGER"),
        ("efficiency_percent", "REAL"),
        ("primary_age_days", "INTEGER"),
        ("primary_temp_c", "REAL"),
        ("secondary_age_days", "INTEGER"),
        ("secondary_temp_c", "REAL"),
        ("tertiary_age_days", "INTEGER"),
        ("tertiary_temp_c", "REAL"),
        ("age_days", "INTEGER"),
        ("age_temp_c", "REAL"),
        ("carbonation_vols", "REAL"),
        ("forced_carbonation", "INTEGER"),
        ("priming_sugar_name", "VARCHAR(50)"),
        ("priming_sugar_amount_kg", "REAL"),
        ("taste_notes", "TEXT"),
        ("taste_rating", "REAL"),
        ("date", "VARCHAR(50)"),
    ]

    for col_name, col_def in new_columns:
        if col_name not in columns:
            conn.execute(text(f"ALTER TABLE recipes ADD COLUMN {col_name} {col_def}"))

    print("Migration: Added expanded BeerXML fields to recipes table")


def _migrate_mark_outliers_invalid(conn):
    """Mark historical outlier readings as invalid.

    This migration finds existing readings with physically impossible values
    and marks them as invalid so they're filtered from charts.

    Valid ranges:
    - SG: 0.500-1.200 (beer is typically 1.000-1.120)
    - Temp: 0-100°C (freezing to boiling)
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "readings" not in inspector.get_table_names():
        return

    columns = [c["name"] for c in inspector.get_columns("readings")]
    if "status" not in columns:
        return  # Status column doesn't exist yet, skip

    # Mark SG outliers
    result = conn.execute(text("""
        UPDATE readings
        SET status = 'invalid'
        WHERE status = 'valid'
        AND (sg_calibrated < 0.500 OR sg_calibrated > 1.200)
    """))
    sg_count = result.rowcount

    # Mark temperature outliers (Celsius range: 0-100°C)
    result = conn.execute(text("""
        UPDATE readings
        SET status = 'invalid'
        WHERE status = 'valid'
        AND (temp_calibrated < 0.0 OR temp_calibrated > 100.0)
    """))
    temp_count = result.rowcount

    total = sg_count + temp_count
    if total > 0:
        print(f"Migration: Marked {total} outlier readings as invalid ({sg_count} SG, {temp_count} temp)")


def _migrate_fix_temp_outlier_detection(conn):
    """Fix readings incorrectly marked invalid by Fahrenheit temp check.

    After the F→C migration, the outlier detection was still using Fahrenheit
    ranges (32-212°F) against Celsius data, incorrectly marking valid readings
    as invalid. This migration restores readings that have valid Celsius temps
    (0-100°C) and valid SG (0.5-1.2).
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "readings" not in inspector.get_table_names():
        return

    columns = [c["name"] for c in inspector.get_columns("readings")]
    if "status" not in columns:
        return

    # Fix readings that are invalid but have valid Celsius temps and valid SG
    result = conn.execute(text("""
        UPDATE readings
        SET status = 'valid'
        WHERE status = 'invalid'
        AND temp_calibrated >= 0.0 AND temp_calibrated <= 100.0
        AND sg_calibrated >= 0.500 AND sg_calibrated <= 1.200
    """))
    fixed_count = result.rowcount

    if fixed_count > 0:
        print(f"Migration: Fixed {fixed_count} readings incorrectly marked invalid by F→C temp check")


_HTTP_INGEST_REPAIR_WATERMARK = "http_ingest_invalid_temp_repair_watermark"
# Re-scan this many ids below the stored watermark: in-flight inserts can commit
# out of id order, and an old container may still write bad rows during a rolling deploy.
_HTTP_INGEST_REPAIR_BUFFER = 1000


def _repair_http_ingest_invalid_temps(conn) -> None:
    """Repair HTTP ingest readings wrongly judged by Fahrenheit bounds (tilt_ui-vqac).

    IngestManager checked Celsius temps against 32-212, so iSpindel/GravityMon
    readings under 32 C were stored 'invalid' and readings of 100-212 C passed.
    Status carries no reason, so re-check the rule.

    Watermark, not a one-shot flag: config stores the max readings.id covered,
    with that row's timestamp so a reset or reloaded table is detected.
    Each boot repairs only ids above (watermark - buffer), through the primary key
    index, then stores the new max id. So rows written by an old container during a
    rolling deploy or after a rollback are fixed on the next boot. First run (no
    watermark) covers every row. Idempotent: repaired rows no longer match.

    The BLE and gateway paths only mark 'invalid' for out-of-range values, so a
    0-32 C row with in-range SG is never legitimately invalid. Limit: invalid
    rows carry no reason, so that rule is the only one that can be re-derived.
    """
    from sqlalchemy import inspect, text

    insp = inspect(conn)
    if not (insp.has_table("readings") and insp.has_table("config")):
        return
    stored = conn.execute(
        text("SELECT value FROM config WHERE key = :k"), {"k": _HTTP_INGEST_REPAIR_WATERMARK}
    ).scalar()
    top = conn.execute(text("SELECT id, timestamp FROM readings ORDER BY id DESC LIMIT 1")).first()
    if top is None:
        # Empty table: nothing to cover; drop any stale watermark
        conn.execute(text("DELETE FROM config WHERE key = :k"), {"k": _HTTP_INGEST_REPAIR_WATERMARK})
        return
    # Watermark is "<id>|<timestamp of that row>". If that row is gone or changed, the
    # table was reset or reloaded: rescan everything. Corrupt or old-format values also rescan.
    stored_id, sep, stored_ts = (stored or "").partition("|")
    try:
        stored_id = int(stored_id) if sep else 0
    except ValueError:
        stored_id = 0
    if stored_id <= 0 or stored_id > top.id:
        stored_id = 0  # out of range (also keeps a huge value out of an int4 query)
    if stored_id:
        ts = conn.execute(text("SELECT timestamp FROM readings WHERE id = :i"), {"i": stored_id}).scalar()
        if ts is None or str(ts) != stored_ts:
            stored_id = 0
    low = max(stored_id - _HTTP_INGEST_REPAIR_BUFFER, 0)
    # CAST AS REAL: Postgres float4 stores 1.2 slightly above the double 1.200.
    # SG-less rows take the adapters' statuses: angle only -> uncalibrated, else incomplete.
    conn.execute(text(
        "UPDATE readings SET status = CASE "
        "WHEN status <> 'invalid' THEN 'invalid' "
        "WHEN sg_calibrated IS NOT NULL THEN 'valid' "
        "WHEN angle IS NOT NULL THEN 'uncalibrated' "
        "ELSE 'incomplete' END "
        "WHERE id > :low AND ((status IN ('valid', 'uncalibrated', 'incomplete') AND temp_calibrated > 100.0) "
        "OR (status = 'invalid' AND temp_calibrated >= 0.0 AND temp_calibrated < 32.0 "
        "AND (sg_calibrated IS NULL OR (sg_calibrated >= CAST(0.500 AS REAL) "
        "AND sg_calibrated <= CAST(1.200 AS REAL)))))"
    ), {"low": low})
    conn.execute(
        text("INSERT INTO config (key, value) VALUES (:k, :v) "
             "ON CONFLICT (key) DO UPDATE SET value = excluded.value"),
        {"k": _HTTP_INGEST_REPAIR_WATERMARK, "v": f"{top.id}|{top.timestamp}"},
    )


def _migrate_add_deleted_at(conn):
    """Add deleted_at column to batches table and migrate archived status."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "batches" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("batches")]

    if "deleted_at" not in columns:
        print("Migration: Adding deleted_at column to batches table")
        conn.execute(text("ALTER TABLE batches ADD COLUMN deleted_at TIMESTAMP"))

        # Migrate any 'archived' status to 'completed'
        result = conn.execute(
            text("UPDATE batches SET status = 'completed' WHERE status = 'archived'")
        )
        updated = result.rowcount
        if updated > 0:
            print(f"Migration: Migrated {updated} batches from 'archived' to 'completed' status")

        print("Migration: deleted_at column added successfully")
    else:
        print("Migration: deleted_at column already exists, skipping")


def _migrate_add_deleted_at_index(conn):
    """Add index on deleted_at column for better query performance."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "batches" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    # Check if index already exists
    indexes = inspector.get_indexes("batches")
    index_names = [idx["name"] for idx in indexes]

    if "ix_batches_deleted_at" not in index_names:
        print("Migration: Adding index on deleted_at column")
        conn.execute(text("CREATE INDEX ix_batches_deleted_at ON batches (deleted_at)"))
        print("Migration: deleted_at index added successfully")
    else:
        print("Migration: deleted_at index already exists, skipping")


def _migrate_tilts_to_devices_final(conn):
    """Final migration: Consolidate Tilt table into Device table.

    This migration:
    1. Copies all Tilt records to Device table (if not already there)
    2. Updates foreign keys: tilt_id -> device_id in readings and calibration_points
    3. Drops the legacy tilts table

    Idempotent: Can run multiple times safely.

    Error handling: This function is called within engine.begin() transaction context,
    so any exception will automatically trigger a rollback, leaving the database
    in its pre-migration state.
    """
    from sqlalchemy import inspect, text
    import logging
    logger = logging.getLogger(__name__)

    inspector = inspect(conn)

    # Check if tilts table exists
    if "tilts" not in inspector.get_table_names():
        print("Migration: tilts table already migrated")
        return

    print("Migration: Starting Tilt -> Device consolidation")

    try:

        # Step 1: Migrate Tilt data to Device table
        # Uses INSERT OR IGNORE to handle devices that already exist (from PR #73)
        result = conn.execute(text("""
            INSERT OR IGNORE INTO devices (
                id, device_type, name, display_name, beer_name, original_gravity,
                native_gravity_unit, native_temp_unit, calibration_type, calibration_data,
                mac, color, last_seen, paired, paired_at, created_at
            )
            SELECT
                id,
                'tilt' as device_type,
                color as name,
                NULL as display_name,
                beer_name,
                original_gravity,
                'sg' as native_gravity_unit,
                'c' as native_temp_unit,
                'linear' as calibration_type,
                '{"sg_offset": 0.0, "temp_offset": 0.0, "sg_points": [], "temp_points": []}' as calibration_data,
                mac,
                color,
                last_seen,
                paired,
                paired_at,
                CURRENT_TIMESTAMP as created_at
            FROM tilts
        """))
        migrated_count = result.rowcount
        print(f"Migration: Copied {migrated_count} Tilt records to Device table")

        # Step 2: Update foreign keys in readings table
        # Check if column needs renaming or migrating
        readings_columns = [c["name"] for c in inspector.get_columns("readings")]
        if "tilt_id" in readings_columns:
            if "device_id" in readings_columns:
                # Both columns exist - copy tilt_id to device_id where device_id is NULL
                print("Migration: Copying tilt_id to device_id in readings table")
                conn.execute(text("""
                    UPDATE readings
                    SET device_id = tilt_id
                    WHERE device_id IS NULL AND tilt_id IS NOT NULL
                """))
                # Now drop the tilt_id column by recreating the table
                print("Migration: Dropping tilt_id column from readings table")
                # Get all columns except tilt_id
                all_columns = [c["name"] for c in inspector.get_columns("readings")]
                columns_to_keep = [c for c in all_columns if c != "tilt_id"]
                columns_str = ", ".join(columns_to_keep)

                # Recreate table without tilt_id - match exact column order from original table
                conn.execute(text("""
                    CREATE TABLE readings_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id VARCHAR(100),
                        batch_id INTEGER,
                        device_type VARCHAR(20) DEFAULT 'tilt',
                        timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                        sg_raw FLOAT,
                        sg_calibrated FLOAT,
                        temp_raw FLOAT,
                        temp_calibrated FLOAT,
                        rssi INTEGER,
                        battery_voltage FLOAT,
                        battery_percent INTEGER,
                        angle FLOAT,
                        source_protocol VARCHAR(20) DEFAULT 'ble',
                        status VARCHAR(20) DEFAULT 'valid',
                        is_pre_filtered INTEGER DEFAULT 0,
                        sg_filtered FLOAT,
                        temp_filtered FLOAT,
                        confidence FLOAT,
                        sg_rate FLOAT,
                        temp_rate FLOAT,
                        is_anomaly INTEGER DEFAULT 0,
                        anomaly_score FLOAT,
                        anomaly_reasons TEXT,
                        FOREIGN KEY(device_id) REFERENCES devices(id),
                        FOREIGN KEY(batch_id) REFERENCES batches(id)
                    )
                """))
                # Use explicit column list in same order
                conn.execute(text(f"INSERT INTO readings_new ({columns_str}) SELECT {columns_str} FROM readings"))
                conn.execute(text("DROP TABLE readings"))
                conn.execute(text("ALTER TABLE readings_new RENAME TO readings"))
                # Recreate indexes
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_device_id ON readings(device_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_timestamp ON readings(timestamp)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_batch_id ON readings(batch_id)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_batch_timestamp ON readings(batch_id, timestamp)"))
                print("Migration: Dropped tilt_id column from readings table")
            else:
                # Only tilt_id exists - rename it to device_id
                version_result = conn.execute(text("SELECT sqlite_version()"))
                sqlite_version = version_result.scalar()
                major, minor, _ = sqlite_version.split('.')

                if int(major) >= 3 and int(minor) >= 25:
                    # SQLite 3.25+ supports ALTER TABLE RENAME COLUMN
                    conn.execute(text("ALTER TABLE readings RENAME COLUMN tilt_id TO device_id"))
                    print("Migration: Renamed readings.tilt_id to device_id")
                else:
                    # Older SQLite: recreate table
                    print("Migration: Recreating readings table with device_id column")
                    conn.execute(text("""
                        CREATE TABLE readings_new (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            device_id VARCHAR(100),
                            batch_id INTEGER,
                            device_type VARCHAR(20) DEFAULT 'tilt',
                            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                            sg_raw FLOAT,
                            sg_calibrated FLOAT,
                            temp_raw FLOAT,
                            temp_calibrated FLOAT,
                            rssi INTEGER,
                            battery_voltage FLOAT,
                            battery_percent INTEGER,
                            angle FLOAT,
                            source_protocol VARCHAR(20) DEFAULT 'ble',
                            status VARCHAR(20) DEFAULT 'valid',
                            is_pre_filtered INTEGER DEFAULT 0,
                            sg_filtered FLOAT,
                            temp_filtered FLOAT,
                            confidence FLOAT,
                            sg_rate FLOAT,
                            temp_rate FLOAT,
                            is_anomaly INTEGER DEFAULT 0,
                            anomaly_score FLOAT,
                            anomaly_reasons TEXT,
                            FOREIGN KEY(device_id) REFERENCES devices(id),
                            FOREIGN KEY(batch_id) REFERENCES batches(id)
                        )
                    """))
                    conn.execute(text("INSERT INTO readings_new SELECT * FROM readings"))
                    conn.execute(text("DROP TABLE readings"))
                    conn.execute(text("ALTER TABLE readings_new RENAME TO readings"))
                    # Recreate indexes
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_device_id ON readings(device_id)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_timestamp ON readings(timestamp)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_batch_id ON readings(batch_id)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_readings_batch_timestamp ON readings(batch_id, timestamp)"))
                    print("Migration: Recreated readings table with device_id")

        # Step 3: Update foreign keys in calibration_points table
        calibration_columns = [c["name"] for c in inspector.get_columns("calibration_points")]
        if "tilt_id" in calibration_columns:
            if "device_id" in calibration_columns:
                # Both columns exist - copy tilt_id to device_id where device_id is NULL
                print("Migration: Copying tilt_id to device_id in calibration_points table")
                conn.execute(text("""
                    UPDATE calibration_points
                    SET device_id = tilt_id
                    WHERE device_id IS NULL AND tilt_id IS NOT NULL
                """))
                # Now drop the tilt_id column by recreating the table
                print("Migration: Dropping tilt_id column from calibration_points table")
                # Get all columns except tilt_id
                all_columns = [c["name"] for c in inspector.get_columns("calibration_points")]
                columns_to_keep = [c for c in all_columns if c != "tilt_id"]
                columns_str = ", ".join(columns_to_keep)

                # Recreate table without tilt_id
                conn.execute(text("""
                    CREATE TABLE calibration_points_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id VARCHAR(100) NOT NULL,
                        type VARCHAR(20) NOT NULL,
                        raw_value FLOAT NOT NULL,
                        actual_value FLOAT NOT NULL,
                        created_at DATETIME NOT NULL,
                        FOREIGN KEY(device_id) REFERENCES devices(id) ON DELETE CASCADE
                    )
                """))
                conn.execute(text(f"INSERT INTO calibration_points_new SELECT {columns_str} FROM calibration_points"))
                conn.execute(text("DROP TABLE calibration_points"))
                conn.execute(text("ALTER TABLE calibration_points_new RENAME TO calibration_points"))
                # Recreate indexes
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_calibration_points_device_id ON calibration_points(device_id)"))
                print("Migration: Dropped tilt_id column from calibration_points table")
            else:
                # Only tilt_id exists - rename it to device_id
                version_result = conn.execute(text("SELECT sqlite_version()"))
                sqlite_version = version_result.scalar()
                major, minor, _ = sqlite_version.split('.')

                if int(major) >= 3 and int(minor) >= 25:
                    conn.execute(text("ALTER TABLE calibration_points RENAME COLUMN tilt_id TO device_id"))
                    # Drop old index and create new one with correct name
                    conn.execute(text("DROP INDEX IF EXISTS ix_calibration_points_tilt_id"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_calibration_points_device_id ON calibration_points(device_id)"))
                    print("Migration: Renamed calibration_points.tilt_id to device_id")
                else:
                    print("Migration: Recreating calibration_points table with device_id column")
                    conn.execute(text("""
                        CREATE TABLE calibration_points_new (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            device_id VARCHAR(100) NOT NULL,
                            type VARCHAR(20) NOT NULL,
                            raw_value FLOAT NOT NULL,
                            actual_value FLOAT NOT NULL,
                            created_at DATETIME NOT NULL,
                            FOREIGN KEY(device_id) REFERENCES devices(id) ON DELETE CASCADE
                        )
                    """))
                    conn.execute(text("INSERT INTO calibration_points_new SELECT * FROM calibration_points"))
                    conn.execute(text("DROP TABLE calibration_points"))
                    conn.execute(text("ALTER TABLE calibration_points_new RENAME TO calibration_points"))
                    # Recreate indexes
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_calibration_points_device_id ON calibration_points(device_id)"))
                    print("Migration: Recreated calibration_points table with device_id")

        # Step 4: Drop tilts table
        conn.execute(text("DROP TABLE tilts"))
        print("Migration: Dropped tilts table - migration complete!")

    except Exception as e:
        # Log the error - transaction will automatically rollback
        logger.error(f"Migration failed during Tilt->Device consolidation: {e}")
        logger.error("Transaction will be rolled back. Database remains in pre-migration state.")
        raise  # Re-raise to trigger rollback


def _migrate_control_events_tilt_id_to_device_id(conn):
    """Rename tilt_id column to device_id in control_events table."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "control_events" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("control_events")]

    if "tilt_id" not in columns:
        return  # Already migrated or fresh install

    print("Migration: Renaming control_events.tilt_id to device_id")

    # Check SQLite version for RENAME COLUMN support
    version_result = conn.execute(text("SELECT sqlite_version()"))
    sqlite_version = version_result.scalar()
    major, minor, _ = sqlite_version.split('.')

    if int(major) >= 3 and int(minor) >= 25:
        # SQLite 3.25+ supports ALTER TABLE RENAME COLUMN
        conn.execute(text("ALTER TABLE control_events RENAME COLUMN tilt_id TO device_id"))
        print("Migration: Renamed control_events.tilt_id to device_id")
    else:
        # Older SQLite - recreate table
        print("Migration: Recreating control_events table with device_id column")
        conn.execute(text("""
            CREATE TABLE control_events_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                device_id VARCHAR(100),
                batch_id INTEGER,
                action VARCHAR(20),
                wort_temp FLOAT,
                ambient_temp FLOAT,
                target_temp FLOAT,
                FOREIGN KEY(device_id) REFERENCES devices(id),
                FOREIGN KEY(batch_id) REFERENCES batches(id)
            )
        """))
        conn.execute(text("""
            INSERT INTO control_events_new (id, timestamp, device_id, batch_id, action, wort_temp, ambient_temp, target_temp)
            SELECT id, timestamp, tilt_id, batch_id, action, wort_temp, ambient_temp, target_temp FROM control_events
        """))
        conn.execute(text("DROP TABLE control_events"))
        conn.execute(text("ALTER TABLE control_events_new RENAME TO control_events"))
        # Recreate index
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_control_timestamp ON control_events(timestamp)"))
        print("Migration: Recreated control_events table with device_id")


def _migrate_create_yeast_strains_table(conn):
    """Create yeast_strains table if it doesn't exist."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "yeast_strains" in inspector.get_table_names():
        return  # Table exists

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS yeast_strains (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(200) NOT NULL,
            producer VARCHAR(100),
            product_id VARCHAR(50),
            type VARCHAR(20),
            form VARCHAR(20),
            attenuation_low REAL,
            attenuation_high REAL,
            temp_low REAL,
            temp_high REAL,
            alcohol_tolerance REAL,
            flocculation VARCHAR(20),
            description TEXT,
            source VARCHAR(50) DEFAULT 'custom',
            is_custom INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_yeast_strains_producer_product ON yeast_strains(producer, product_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_yeast_strains_type ON yeast_strains(type)"))
    print("Migration: Created yeast_strains table")


def _migrate_add_yeast_strain_to_batches(conn):
    """Add yeast_strain_id column to batches table."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "batches" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("batches")]
    if "yeast_strain_id" not in columns:
        conn.execute(text("ALTER TABLE batches ADD COLUMN yeast_strain_id INTEGER REFERENCES yeast_strains(id)"))
        print("Migration: Added yeast_strain_id column to batches table")


def _migrate_yeast_strains_alcohol_tolerance(conn):
    """Migrate alcohol_tolerance column from REAL to TEXT.

    SQLite doesn't support ALTER COLUMN, so we drop and recreate the table.
    All data will be re-seeded from the JSON file anyway.
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "yeast_strains" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    # Check if alcohol_tolerance column type needs migration
    columns = {c["name"]: c for c in inspector.get_columns("yeast_strains")}
    if "alcohol_tolerance" not in columns:
        return  # Column doesn't exist, create_all will handle it

    # Check the column type - if it's REAL, we need to migrate
    col_type = str(columns["alcohol_tolerance"]["type"]).upper()
    if "REAL" in col_type or "FLOAT" in col_type or "NUMERIC" in col_type:
        # Clear yeast_strain_id references on batches before dropping
        # (IDs will change after re-seeding, so old references would be wrong)
        if "batches" in inspector.get_table_names():
            batch_cols = [c["name"] for c in inspector.get_columns("batches")]
            if "yeast_strain_id" in batch_cols:
                conn.execute(text("UPDATE batches SET yeast_strain_id = NULL"))
                print("Migration: Cleared yeast_strain_id references on batches")

        # Drop the table - it will be recreated by create_all() with correct schema
        # and then re-seeded from the JSON file
        conn.execute(text("DROP TABLE yeast_strains"))
        print("Migration: Dropped yeast_strains table for schema update (alcohol_tolerance REAL -> TEXT)")


def _migrate_add_style_comments_column(conn):
    """Add comments column to styles table for alias searching (e.g., NEIPA -> Hazy IPA)."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "styles" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("styles")]
    if "comments" not in columns:
        conn.execute(text("ALTER TABLE styles ADD COLUMN comments TEXT"))
        print("Migration: Added comments column to styles table")
        # Return True to signal that styles need re-seeding
        return True
    return False


def _migrate_add_extract_columns(conn) -> bool:
    """Add is_extract + amount_ml to recipe_hops; relax alpha NOT NULL.

    SQLite cannot drop NOT NULL in place — recreate the table to relax
    alpha_acid_percent. Returns True on first run, False on subsequent
    runs (idempotent).

    Crash-recovery contract: a leftover ``recipe_hops_old_alpha`` table
    indicates a previous attempt died mid-flight. Possible mid-states:
      a) live missing entirely (crash between RENAME and CREATE) —
         orphan is the only copy of the data. Rename it back and fall
         through to the normal path.
      b) live exists in new shape but rows didn't reach it (crash between
         CREATE and INSERT-SELECT) — copy via INSERT OR IGNORE, then drop.
      c) live exists in some partially-migrated shape — treat the orphan
         as authoritative, drop the partial live, rename orphan back.
    Every non-short-circuit exit ensures ``ix_hops_recipe`` exists.
    """
    from sqlalchemy import text
    info = conn.execute(text("PRAGMA table_info(recipe_hops)")).fetchall()
    cols = {r[1]: {"type": r[2], "notnull": r[3]} for r in info}
    live_exists = bool(cols)

    # Detect leftover from a crashed prior attempt. If present, fall through
    # to the cleanup path even when the live schema already looks migrated —
    # otherwise the orphan table strands data forever.
    has_orphan = bool(conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='recipe_hops_old_alpha'"
    )).fetchone())

    fully_migrated = (
        live_exists
        and "is_extract" in cols
        and "amount_ml" in cols
        and cols.get("alpha_acid_percent", {}).get("notnull") == 0
    )

    # Happy-path short-circuit: already migrated, no leftover to recover.
    # Still ensure the index exists — covers a crash right before the
    # CREATE INDEX in a prior run.
    if fully_migrated and not has_orphan:
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hops_recipe ON recipe_hops(recipe_id)"))
        return False

    # Crash-recovery (a): post-RENAME-pre-CREATE crash. The orphan is the
    # only table holding the data; recipe_hops does not exist. Rename the
    # orphan back so the normal migration flow can run safely from a
    # known starting state.
    if has_orphan and not live_exists:
        conn.execute(text("ALTER TABLE recipe_hops_old_alpha RENAME TO recipe_hops"))
        info = conn.execute(text("PRAGMA table_info(recipe_hops)")).fetchall()
        cols = {r[1]: {"type": r[2], "notnull": r[3]} for r in info}
        has_orphan = False

    # Crash-recovery (b): new-shape live exists but the orphan still has
    # rows that didn't reach it (post-RENAME-post-CREATE-pre-INSERT crash).
    # INSERT OR IGNORE on the PRIMARY KEY id makes this idempotent if some
    # rows already made it.
    if has_orphan and fully_migrated:
        conn.execute(text(
            """
            INSERT OR IGNORE INTO recipe_hops
                (id, recipe_id, name, origin, form,
                 alpha_acid_percent, beta_acid_percent, amount_grams,
                 amount_ml, is_extract, timing, format_extensions)
            SELECT id, recipe_id, name, origin, form,
                   alpha_acid_percent, beta_acid_percent, amount_grams,
                   NULL, 0, timing, format_extensions
            FROM recipe_hops_old_alpha
            """
        ))
        conn.execute(text("DROP TABLE recipe_hops_old_alpha"))
        # Index might be missing if the original crash happened pre-CREATE-INDEX.
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hops_recipe ON recipe_hops(recipe_id)"))
        return True

    # Crash-recovery (c): orphan exists AND live exists AND live is NOT
    # fully migrated — some weird mid-state. Treat the orphan as
    # authoritative: drop the partially migrated live, rename orphan back,
    # fall through to the normal migration path.
    if has_orphan:
        conn.execute(text("DROP TABLE recipe_hops"))
        conn.execute(text("ALTER TABLE recipe_hops_old_alpha RENAME TO recipe_hops"))
        info = conn.execute(text("PRAGMA table_info(recipe_hops)")).fetchall()
        cols = {r[1]: {"type": r[2], "notnull": r[3]} for r in info}

    # Additive column adds (idempotent; ALTER TABLE on existing columns is
    # safe to skip via the membership check).
    if "is_extract" not in cols:
        conn.execute(text("ALTER TABLE recipe_hops ADD COLUMN is_extract BOOLEAN NOT NULL DEFAULT 0"))
    if "amount_ml" not in cols:
        conn.execute(text("ALTER TABLE recipe_hops ADD COLUMN amount_ml REAL"))

    # Relax alpha_acid_percent NOT NULL via SQLite table-recreate.
    if cols.get("alpha_acid_percent", {}).get("notnull") == 1:
        # No DROP IF EXISTS guard needed for the orphan here — we already
        # handled it above. If we reach this branch, no orphan exists.
        conn.execute(text("ALTER TABLE recipe_hops RENAME TO recipe_hops_old_alpha"))
        conn.execute(text("""
            CREATE TABLE recipe_hops (
                id INTEGER PRIMARY KEY,
                recipe_id INTEGER NOT NULL,
                name VARCHAR(100) NOT NULL,
                origin VARCHAR(50),
                form VARCHAR(20),
                alpha_acid_percent REAL,
                beta_acid_percent REAL,
                amount_grams REAL NOT NULL,
                amount_ml REAL,
                is_extract BOOLEAN NOT NULL DEFAULT 0,
                timing JSON,
                format_extensions JSON,
                FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE
            )
        """))
        conn.execute(text("""
            INSERT INTO recipe_hops (id, recipe_id, name, origin, form,
                alpha_acid_percent, beta_acid_percent, amount_grams, amount_ml,
                is_extract, timing, format_extensions)
            SELECT id, recipe_id, name, origin, form,
                alpha_acid_percent, beta_acid_percent, amount_grams, NULL,
                0, timing, format_extensions
            FROM recipe_hops_old_alpha
        """))
        conn.execute(text("DROP TABLE IF EXISTS recipe_hops_old_alpha"))

    # Ensure the index exists on every non-short-circuit exit. Covers
    # both the additive-only path and any crash that happened before the
    # original CREATE INDEX in a prior attempt.
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_hops_recipe ON recipe_hops(recipe_id)"))
    return True


def _migrate_add_ag_ui_thread_title_locked(conn):
    """Add title_locked column to ag_ui_threads table to prevent auto-summarization overwrites."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "ag_ui_threads" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("ag_ui_threads")]
    if "title_locked" not in columns:
        conn.execute(text("ALTER TABLE ag_ui_threads ADD COLUMN title_locked INTEGER DEFAULT 0"))
        print("Migration: Added title_locked column to ag_ui_threads table")


def _migrate_add_ag_ui_thread_user_id(conn):
    """Add user_id column to ag_ui_threads for multi-tenant isolation."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "ag_ui_threads" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("ag_ui_threads")]
    if "user_id" not in columns:
        conn.execute(text("ALTER TABLE ag_ui_threads ADD COLUMN user_id VARCHAR(36)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ag_ui_threads_user_id ON ag_ui_threads(user_id)"))
        print("Migration: Added user_id column to ag_ui_threads table")


def _migrate_add_batch_phase_timestamps(conn):
    """Add phase timestamp columns to batches table for lifecycle tracking.

    These columns track when each phase of the brewing lifecycle started:
    - brewing_started_at: When brew day began
    - fermenting_started_at: When fermentation started (distinct from legacy start_time)
    - conditioning_started_at: When conditioning/aging began
    - completed_at: When the batch was marked complete
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "batches" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("batches")]

    new_columns = [
        ("brewing_started_at", "TIMESTAMP"),
        ("fermenting_started_at", "TIMESTAMP"),
        ("conditioning_started_at", "TIMESTAMP"),
        ("completed_at", "TIMESTAMP"),
    ]

    added = []
    for col_name, col_def in new_columns:
        if col_name not in columns:
            try:
                conn.execute(text(f"ALTER TABLE batches ADD COLUMN {col_name} {col_def}"))
                added.append(col_name)
            except Exception as e:
                print(f"Migration: Skipping {col_name} - {e}")

    if added:
        print(f"Migration: Added batch phase columns: {', '.join(added)}")


def _migrate_add_brew_day_observations(conn):
    """Add brew day observation columns to batches table.

    These columns track actual measurements during brew day:
    - actual_mash_temp: Actual mash temperature achieved (Celsius)
    - actual_mash_ph: Mash pH reading
    - strike_water_volume: Strike water volume (Liters)
    - pre_boil_gravity: Gravity before boil (SG)
    - pre_boil_volume: Volume before boil (Liters)
    - post_boil_volume: Volume after boil (Liters)
    - actual_efficiency: Calculated brewhouse efficiency (%)
    - brew_day_notes: Specific brew day notes
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "batches" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("batches")]

    new_columns = [
        ("actual_mash_temp", "REAL"),
        ("actual_mash_ph", "REAL"),
        ("strike_water_volume", "REAL"),
        ("pre_boil_gravity", "REAL"),
        ("pre_boil_volume", "REAL"),
        ("post_boil_volume", "REAL"),
        ("actual_efficiency", "REAL"),
        ("brew_day_notes", "TEXT"),
    ]

    added = []
    for col_name, col_def in new_columns:
        if col_name not in columns:
            try:
                conn.execute(text(f"ALTER TABLE batches ADD COLUMN {col_name} {col_def}"))
                added.append(col_name)
            except Exception as e:
                print(f"Migration: Skipping {col_name} - {e}")

    if added:
        print(f"Migration: Added brew day observation columns: {', '.join(added)}")


def _migrate_add_packaging_columns(conn):
    """Add packaging info columns to batches table.

    These columns track packaging details for completed batches:
    - packaged_at: When the batch was packaged
    - packaging_type: Type of packaging (bottles, keg, cans)
    - packaging_volume: Total volume packaged (Liters)
    - carbonation_method: How carbonation is achieved
    - priming_sugar_type: Type of priming sugar used
    - priming_sugar_amount: Amount of priming sugar (grams)
    - packaging_notes: Additional packaging notes
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "batches" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("batches")]

    new_columns = [
        ("packaged_at", "TIMESTAMP"),
        ("packaging_type", "VARCHAR(20)"),
        ("packaging_volume", "REAL"),
        ("carbonation_method", "VARCHAR(30)"),
        ("priming_sugar_type", "VARCHAR(50)"),
        ("priming_sugar_amount", "REAL"),
        ("packaging_notes", "TEXT"),
    ]

    added = []
    for col_name, col_def in new_columns:
        if col_name not in columns:
            try:
                conn.execute(text(f"ALTER TABLE batches ADD COLUMN {col_name} {col_def}"))
                added.append(col_name)
            except Exception as e:
                print(f"Migration: Skipping {col_name} - {e}")

    if added:
        print(f"Migration: Added packaging columns: {', '.join(added)}")


def _migrate_create_tasting_notes_table(conn):
    """Create tasting_notes table for storing multiple tasting entries per batch."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "tasting_notes" in inspector.get_table_names():
        return  # Table already exists

    conn.execute(text("""
        CREATE TABLE tasting_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
            tasted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            appearance_score INTEGER,
            appearance_notes TEXT,
            aroma_score INTEGER,
            aroma_notes TEXT,
            flavor_score INTEGER,
            flavor_notes TEXT,
            mouthfeel_score INTEGER,
            mouthfeel_notes TEXT,
            overall_score INTEGER,
            overall_notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """))
    print("Migration: Created tasting_notes table")


def _migrate_add_user_id_columns(conn):
    """Add user_id column to devices, recipes, and batches tables for multi-tenant support.

    This enables:
    - Local RPi: Single user owns all data after login
    - Cloud SaaS: Strict user isolation with RLS
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    tables_to_migrate = ["devices", "recipes", "batches"]

    for table_name in tables_to_migrate:
        if table_name not in inspector.get_table_names():
            continue  # Fresh install, create_all will handle it

        columns = [c["name"] for c in inspector.get_columns(table_name)]

        if "user_id" not in columns:
            try:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN user_id VARCHAR(36)"))
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table_name}_user_id ON {table_name}(user_id)"))
                print(f"Migration: Added user_id column to {table_name} table")
            except Exception as e:
                print(f"Migration: Skipping user_id on {table_name} - {e}")


def _migrate_add_inventory_user_id_columns(conn):
    """Add user_id column to inventory tables for multi-tenant support.

    This enables user isolation for:
    - Equipment (fermenters, kettles, etc.)
    - HopInventory (hop stock tracking)
    - YeastInventory (yeast stock tracking)
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    tables_to_migrate = ["equipment", "hop_inventory", "yeast_inventory"]

    for table_name in tables_to_migrate:
        if table_name not in inspector.get_table_names():
            continue  # Fresh install, create_all will handle it

        columns = [c["name"] for c in inspector.get_columns(table_name)]

        if "user_id" not in columns:
            try:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN user_id VARCHAR(36)"))
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table_name}_user_id ON {table_name}(user_id)"))
                print(f"Migration: Added user_id column to {table_name} table")
            except Exception as e:
                print(f"Migration: Skipping user_id on {table_name} - {e}")


async def get_unclaimed_data_stats() -> dict:
    """Get counts of unclaimed data (user_id IS NULL) per table.

    Returns:
        Dictionary with counts of unclaimed records per table
    """
    from sqlalchemy import text

    results = {}

    async with engine.begin() as conn:
        for table_name in ["devices", "recipes", "batches"]:
            result = await conn.execute(text(f"""
                SELECT COUNT(*) FROM {table_name} WHERE user_id IS NULL
            """))
            results[table_name] = result.scalar() or 0

    return results


async def claim_unclaimed_data_for_user(user_id: str) -> dict:
    """Claim all unclaimed data (user_id IS NULL) for the given user.

    This is used when a user first logs into a local RPi installation.
    All existing data without a user_id gets assigned to them.

    Returns:
        Dictionary with counts of claimed records per table
    """
    from sqlalchemy import text

    results = {}

    async with engine.begin() as conn:
        for table_name in ["devices", "recipes", "batches"]:
            result = await conn.execute(text(f"""
                UPDATE {table_name}
                SET user_id = :user_id
                WHERE user_id IS NULL
            """), {"user_id": user_id})
            results[table_name] = result.rowcount

    return results


def _migrate_add_batch_timer_columns(conn):
    """Add brew day timer state columns to batches table.

    These columns persist timer state for multi-device sync:
    - timer_phase: Current timer phase (idle, mash, boil, complete)
    - timer_started_at: When the current timer was started
    - timer_duration_seconds: Total duration for the current phase
    - timer_paused_at: When the timer was paused (null if running)
    """
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "batches" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("batches")]

    new_columns = [
        ("timer_phase", "VARCHAR(20)"),
        ("timer_started_at", "TIMESTAMP"),
        ("timer_duration_seconds", "INTEGER"),
        ("timer_paused_at", "TIMESTAMP"),
    ]

    added = []
    for col_name, col_type in new_columns:
        if col_name not in columns:
            try:
                conn.execute(text(f"ALTER TABLE batches ADD COLUMN {col_name} {col_type}"))
                added.append(col_name)
            except Exception as e:
                print(f"Migration: Skipping {col_name} - {e}")

    if added:
        print(f"Migration: Added batch timer columns: {', '.join(added)}")


def _migrate_legacy_chat_threads(conn):
    """Copy ag_ui threads into chat_histories so old chats open in /api/chat."""
    from backend.services.chat_store import migrate_legacy_threads
    try:
        with conn.begin_nested():  # savepoint: a failure must not poison the startup transaction
            migrate_legacy_threads(conn)
    except Exception as e:  # never block startup on a best-effort import
        print(f"Migration: legacy chat import skipped - {e}")


def _migrate_add_tool_call_id_to_ag_ui_messages(conn):
    """Add tool_call_id column to ag_ui_messages for linking tool results to their calls."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "ag_ui_messages" not in inspector.get_table_names():
        return  # Fresh install, create_all will handle it

    columns = [c["name"] for c in inspector.get_columns("ag_ui_messages")]
    if "tool_call_id" not in columns:
        conn.execute(text("ALTER TABLE ag_ui_messages ADD COLUMN tool_call_id VARCHAR(100)"))
        print("Migration: Added tool_call_id column to ag_ui_messages table")


def _migrate_create_inventory_deductions_table(conn):
    """Create inventory_deductions table for tracking brew-day inventory deductions."""
    from sqlalchemy import inspect, text
    inspector = inspect(conn)

    if "inventory_deductions" in inspector.get_table_names():
        return  # Table already exists

    conn.execute(text("""
        CREATE TABLE inventory_deductions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
            ingredient_type VARCHAR(20) NOT NULL,
            inventory_item_id INTEGER NOT NULL,
            ingredient_name VARCHAR(100) NOT NULL,
            amount_deducted REAL NOT NULL,
            amount_unit VARCHAR(10) NOT NULL,
            reversed BOOLEAN NOT NULL DEFAULT 0,
            created_at DATETIME DEFAULT (datetime('now'))
        )
    """))
    conn.execute(text("CREATE INDEX ix_inventory_deductions_batch_id ON inventory_deductions(batch_id)"))
    print("Migration: Created inventory_deductions table")


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as session:
        yield session
