"""Only the explicit one-shot Alembic entrypoint may change this schema."""
import asyncio
import os

from alembic import context
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from workshop_api.db import MIGRATION_PROFILE, connection_options

# Same lock as the old projects bootstrap, not a new independent lock namespace.
_LOCK = 723812641105


def migrate(connection):
    # Frozen, reviewed SQL revisions are authoritative; do not autogenerate a
    # migration from retired phase-1 metadata or a live database reflection.
    context.configure(
        connection=connection, target_metadata=None, version_table_schema="public",
        include_schemas=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run():
    url, options = connection_options(
        os.environ["WORKSHOP_MIGRATION_DATABASE_URL"], MIGRATION_PROFILE,
        ca_file=os.getenv("WORKSHOP_DATABASE_CA_FILE"),
        allow_local_plaintext=os.getenv("WORKSHOP_MIGRATION_LOCAL_PLAINTEXT") == "1",
        allow_compose_local=os.getenv("WORKSHOP_COMPOSE_LOCAL_STORAGE") == "1",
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
