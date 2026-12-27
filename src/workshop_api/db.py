"""Opt-in PostgreSQL connection manager for the new repository layer."""

import asyncio
import os
import ssl
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

PHASE1_REVISION = "0002_workshop_expand"  # Retired, unreleased compatibility stage.
V23_REVISION = "0013_workbench_team_members"
V23_SCHEMA_TABLES = frozenset(
    {
        "team_workspaces",
        "user_roles",
        "generation_jobs",
        "job_execute_log",
        "job_runtime_config",
        "assets",
        "asset_write_ops",
        "common_configs",
        "robot_library_assets",
        "surface_cut_intents",
        "prompt_check_conversations",
    }
)


@dataclass(frozen=True)
class DatabaseProfile:
    pool_size: int
    max_overflow: int
    pool_timeout: float = 3
    connect_timeout: float = 5
    statement_timeout_ms: int = 15_000
    lock_timeout_ms: int = 3_000
    idle_in_tx_timeout_ms: int = 20_000
    pool_recycle_seconds: int = 900

    def __post_init__(self):
        if not (
            1 <= self.pool_size <= 100
            and 0 <= self.max_overflow <= 100
            and 0 < self.pool_timeout <= 60
            and 0 < self.connect_timeout <= 60
            and 0 < self.lock_timeout_ms <= self.statement_timeout_ms <= 120_000
            and 0 < self.idle_in_tx_timeout_ms <= 120_000
            and 1 <= self.pool_recycle_seconds <= 86_400
        ):
            raise ValueError("PostgreSQL connection settings are outside safe bounds.")

    @property
    def command_timeout(self):
        # Prefer PostgreSQL's explicit statement/lock timeout; bound the driver
        # independently when the server is no longer responding at all.
        return self.statement_timeout_ms / 1000 + 2

    @property
    def transaction_timeout(self):
        # A total budget independent of individual commands/pool retries.
        return self.pool_timeout + self.connect_timeout + 2 * self.command_timeout + 2


API_PROFILE = DatabaseProfile(pool_size=4, max_overflow=1)
WORKER_PROFILE = DatabaseProfile(pool_size=2, max_overflow=0)
# Production sizing: 4 Pods × (API 4+2 + image worker 2+1 + text worker 2+1)
# = 48 maximum SQL sessions, with a one-Pod rolling surge = 60. Leave DB headroom.
V23_API_PROFILE = DatabaseProfile(
    pool_size=4,
    max_overflow=2,
    pool_timeout=5,
    lock_timeout_ms=2_000,
    idle_in_tx_timeout_ms=30_000,
)
V23_WORKER_PROFILE = DatabaseProfile(
    pool_size=2,
    max_overflow=1,
    pool_timeout=5,
    lock_timeout_ms=2_000,
    idle_in_tx_timeout_ms=30_000,
)
MIGRATION_PROFILE = DatabaseProfile(
    pool_size=1,
    max_overflow=0,
    statement_timeout_ms=120_000,
    lock_timeout_ms=60_000,
)


def configured_database_profile(*, worker: bool = False) -> DatabaseProfile:
    """Read process-local pool limits once. Defaults remain role-specific."""
    base = V23_WORKER_PROFILE if worker else V23_API_PROFILE

    def read_limit(name: str, default: int, minimum: int) -> int:
        raw = os.getenv(name)
        if raw is None:
            return default
        if (
            not raw.isascii()
            or not raw.isdecimal()
            or len(raw) > 3
            or (len(raw) > 1 and raw.startswith("0"))
            or not minimum <= int(raw) <= 100
        ):
            raise ValueError(f"{name} must be an integer from {minimum} to 100.")
        return int(raw)

    return replace(
        base,
        pool_size=read_limit("WORKSHOP_PG_POOL_SIZE", base.pool_size, 1),
        max_overflow=read_limit("WORKSHOP_PG_MAX_OVERFLOW", base.max_overflow, 0),
    )


def connection_options(
    dsn: str,
    profile: DatabaseProfile,
    *,
    ca_file: str | None = None,
    allow_local_plaintext: bool = False,
    allow_compose_local: bool = False,
) -> tuple[URL, dict]:
    try:
        url = make_url(dsn)
    except ArgumentError:
        raise ValueError("Invalid PostgreSQL connection URL.") from None
    if url.drivername not in {"postgresql", "postgresql+asyncpg"}:
        raise ValueError("Expected a PostgreSQL connection URL.")
    if url.query or not url.host or not url.database:
        raise ValueError(
            "Use an explicit PostgreSQL host and database, without DSN query options."
        )
    if allow_compose_local:
        if (
            ca_file
            or url.host != "postgres"
            or url.port not in (None, 5432)
            or url.database != "robotic-3d-workbench"
        ):
            raise ValueError(
                "Compose plaintext is restricted to its isolated local PostgreSQL."
            )
        tls = False
    elif allow_local_plaintext:
        if ca_file or url.host not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("Plain PostgreSQL connections are restricted to local tests.")
        tls = False
    else:
        tls = ssl.create_default_context(cafile=ca_file)
    return url.set(drivername="postgresql+asyncpg"), {
        "timeout": profile.connect_timeout,
        "command_timeout": profile.command_timeout,
        "ssl": tls,
        "server_settings": {
            "timezone": "UTC",
            "search_path": "public",
            "statement_timeout": str(profile.statement_timeout_ms),
            "lock_timeout": str(profile.lock_timeout_ms),
            "idle_in_transaction_session_timeout": str(profile.idle_in_tx_timeout_ms),
        },
    }


class AsyncDatabase:
    """Create once per API/Worker process, dispose on shutdown; no schema writes."""

    def __init__(
        self,
        dsn: str,
        profile: DatabaseProfile = API_PROFILE,
        *,
        ca_file: str | None = None,
        allow_local_plaintext: bool = False,
        allow_compose_local: bool = False,
    ):
        url, options = connection_options(
            dsn,
            profile,
            ca_file=ca_file,
            allow_local_plaintext=allow_local_plaintext,
            allow_compose_local=allow_compose_local,
        )
        self.engine = create_async_engine(
            url,
            connect_args=options,
            pool_pre_ping=True,
            hide_parameters=True,
            echo=False,
            pool_size=profile.pool_size,
            max_overflow=profile.max_overflow,
            pool_timeout=profile.pool_timeout,
            pool_recycle=profile.pool_recycle_seconds,
        )
        self._profile = profile
        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(self):
        """A new, bounded AsyncSession and transaction for one DB operation."""
        async with asyncio.timeout(self._profile.transaction_timeout):
            async with self._sessions.begin() as session:
                yield session

    async def check_schema(self):
        """Readiness only; mismatch blocks callers, never initializes the database."""
        async with self.transaction() as session:
            revisions = set(
                (
                    await session.scalars(
                        text(
                            "SELECT version_num FROM public.alembic_version",
                        )
                    )
                ).all()
            )
            if revisions != {PHASE1_REVISION}:
                raise RuntimeError("Workshop PostgreSQL schema revision is incompatible.")

    async def dispose(self):
        async with asyncio.timeout(
            self._profile.connect_timeout + self._profile.command_timeout + 2
        ):
            await self.engine.dispose()


class V23Database(AsyncDatabase):
    """Production schema connection pool; schema creation is migration-only.

    Keep public as the connection default to avoid accidentally shadowing
    legacy projects. Every v2.3 operation explicitly names workbench.*.
    """

    def __init__(
        self,
        dsn: str,
        profile: DatabaseProfile = V23_API_PROFILE,
        *,
        ca_file: str | None = None,
        allow_local_plaintext: bool = False,
        allow_compose_local: bool = False,
    ):
        super().__init__(
            dsn,
            profile,
            ca_file=ca_file,
            allow_local_plaintext=allow_local_plaintext,
            allow_compose_local=allow_compose_local,
        )

    async def probe_ready(self, expected_protocols):
        """Cheap current migration/protocol check using the existing connection pool.

        Full schema and legacy inventory remain mandatory startup checks.
        """
        async with asyncio.timeout(3):
            async with self.transaction() as session:
                revisions = set((await session.scalars(text(
                    "SELECT version_num FROM public.alembic_version"
                ))).all())
                if revisions != {V23_REVISION}:
                    raise RuntimeError("Workbench database migration is incompatible.")
                rows = (await session.execute(text("""SELECT scope,provider_protocol
                    FROM workbench.job_runtime_config
                    WHERE scope IN ('image_video','text')"""))).all()
                protocols = dict(rows)
                if any(protocols.get(scope) != wanted for scope, wanted in expected_protocols.items()):
                    raise RuntimeError("Workbench generation protocol is incompatible.")

    async def check_schema(self):
        async with self.transaction() as session:
            revisions = set(
                (
                    await session.scalars(
                        text(
                            "SELECT version_num FROM public.alembic_version",
                        )
                    )
                ).all()
            )
            if revisions != {V23_REVISION}:
                raise RuntimeError("Workshop v2.3 PostgreSQL schema revision is incompatible.")
            names = set(
                (
                    await session.scalars(
                        text(
                            "SELECT c.relname FROM pg_catalog.pg_class c "
                            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                            "WHERE n.nspname='workbench' AND c.relkind IN ('r','p')"
                        )
                    )
                ).all()
            )
            if names != V23_SCHEMA_TABLES:
                raise RuntimeError("Workshop v2.3 PostgreSQL business tables are incomplete.")
            role_columns = set((await session.scalars(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='workbench' AND table_name='user_roles'"
            ))).all())
            if role_columns != {"nt","role","update_nt","create_time","update_time"}:
                raise RuntimeError("Workbench local role table is incompatible.")
            team_columns = set((await session.scalars(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='workbench' AND table_name='team_workspaces'"
            ))).all())
            if team_columns != {"id","official_team_id","team_name","members","read_only",
                                "create_time","update_time","update_nt"}:
                raise RuntimeError("Workbench team roster table is incompatible.")
            scopes = set(
                (
                    await session.scalars(
                        text(
                            "SELECT scope FROM workbench.job_runtime_config",
                        )
                    )
                ).all()
            )
            if scopes != {"global", "image_video", "text"}:
                raise RuntimeError("Workshop v2.3 runtime configuration is incomplete.")
            guard = (
                await session.execute(
                    text(
                        "SELECT p.prosecdef,p.proconfig,"
                        "has_function_privilege(current_user,p.oid,'EXECUTE') AS allowed "
                        "FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n "
                        "ON n.oid=p.pronamespace WHERE n.nspname='workbench' "
                        "AND p.proname='legacy_source_counts' AND p.pronargs=0"
                    )
                )
            ).one_or_none()
            if (
                guard is None
                or not guard.prosecdef
                or guard.proconfig != ["search_path=pg_catalog"]
                or not guard.allowed
            ):
                raise RuntimeError("Workshop legacy count guard or EXECUTE grant is missing.")
