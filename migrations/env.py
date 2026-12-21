"""Only the explicit one-shot Alembic entrypoint may change this schema."""
import asyncio
import os

from alembic import context
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from workshop_api.db import MIGRATION_PROFILE, connection_options
from workshop_api.db_schema import metadata

# Same lock as the old projects bootstrap, not a new independent lock namespace.
_LOCK = 723812641105


def include_name(name, type_, _parents):
    if type_ == "schema":
        return name is None
    if type_ == "table":
        return name in metadata.tables
    return True


def migrate(connection):
    context.configure(
        connection=connection, target_metadata=metadata, compare_type=True,
        compare_server_default=True, version_table_schema="public",
        include_name=include_name,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run():
    url, options = connection_options(
        os.environ["WORKSHOP_MIGRATION_DATABASE_URL"], MIGRATION_PROFILE,
        ca_file=os.getenv("WORKSHOP_DATABASE_CA_FILE"),
        allow_local_plaintext=os.getenv("WORKSHOP_MIGRATION_LOCAL_PLAINTEXT") == "1",
    )
    engine = create_async_engine(url, connect_args=options, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            try:
                # Commit the SELECT transaction, keeping the session-level lock
                # on the same direct connection through Alembic's transaction.
                await connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": _LOCK})
                await connection.commit()
                await connection.run_sync(migrate)
            finally:
                await connection.rollback()
    finally:
        # NullPool closes the physical connection, releasing the advisory lock
        # on success, SQL failure, or cancellation.
        await engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("Offline SQL is unsupported: legacy adoption requires inspecting live PostgreSQL.")
asyncio.run(run())
