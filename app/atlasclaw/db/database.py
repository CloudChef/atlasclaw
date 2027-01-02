# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Database connection management for AtlasClaw.

Supports SQLite (open source), MySQL, and PostgreSQL backends.
"""

from __future__ import annotations

import inspect
import logging
import os
import ssl
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Optional

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

from app.atlasclaw.core.config_schema import (
    DatabaseConfig as SchemaDatabaseConfig,
    format_validation_errors,
    normalize_optional_schema,
    normalize_sslmode,
    resolve_database_path,
)

logger = logging.getLogger(__name__)


def _validate_readable_tls_file(path_str: str, label: str) -> None:
    if not path_str:
        return
    path = Path(path_str)
    if not path.exists():
        raise ValueError(f"{label} file does not exist: {path_str}")
    if not path.is_file():
        raise ValueError(f"{label} path is not a regular file: {path_str}")
    if not os.access(path, os.R_OK):
        raise PermissionError(f"{label} file is not readable: {path_str}")


def _resolve_mysql_tls(config_value: Any = True) -> bool:
    """Resolve MySQL TLS flag: MYSQL_TLS env var takes priority over config file."""
    val = os.environ.get("MYSQL_TLS", config_value)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() not in ("false", "0", "no")
    return bool(val)


def build_mysql_connect_args(tls: bool) -> dict[str, Any]:
    """Build aiomysql connect_args for the given TLS setting."""
    if not tls:
        return {}
    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    return {"ssl": ssl_ctx}


def build_pg_connect_args(
    *,
    sslmode: str,
    schema: Optional[str] = None,
    sslrootcert: str = "",
    sslcert: str = "",
    sslkey: str = "",
) -> dict[str, Any]:
    """Build libpq/psycopg connect_args for PostgreSQL."""
    for val, label in (
        (sslrootcert, "TLS root CA (sslrootcert)"),
        (sslcert, "TLS client certificate (sslcert)"),
        (sslkey, "TLS client key (sslkey)"),
    ):
        _validate_readable_tls_file(val, label)
    args: dict[str, Any] = {"sslmode": sslmode}
    for key, val in (("sslrootcert", sslrootcert), ("sslcert", sslcert), ("sslkey", sslkey)):
        if val:
            args[key] = val
    if schema:
        args["options"] = f'-csearch_path="{schema}"'
    return args


def _assert_active_schema(actual: Any, expected_schema: str) -> str:
    if actual != expected_schema:
        raise RuntimeError(
            f"Target database schema {expected_schema!r} is missing or inaccessible "
            f"(current_schema()={actual!r}); create the schema and grant USAGE/CREATE "
            "before starting AtlasClaw."
        )
    return str(actual)


def verify_active_schema_sync(connection: Any, expected_schema: Optional[str]) -> Optional[str]:
    if not expected_schema:
        return None
    return _assert_active_schema(connection.execute(text("SELECT current_schema()")).scalar_one_or_none(), expected_schema)


async def verify_active_schema(connection: Any, expected_schema: Optional[str]) -> Optional[str]:
    if not expected_schema:
        return None
    res = await connection.execute(text("SELECT current_schema()"))
    return _assert_active_schema(res.scalar_one_or_none(), expected_schema)


def _ensure_aiomysql_ping_compat() -> None:
    """Guard against legacy SQLAlchemy aiomysql ping(self, reconnect) lacking a default."""
    try:
        from sqlalchemy.dialects.mysql.aiomysql import AsyncAdapt_aiomysql_connection
    except Exception:
        return
    orig_ping = getattr(AsyncAdapt_aiomysql_connection, "ping", None)
    if not callable(orig_ping):
        return
    try:
        param = inspect.signature(orig_ping).parameters.get("reconnect")
    except (TypeError, ValueError):
        return
    if param is None or param.default is not inspect.Parameter.empty:
        return
    AsyncAdapt_aiomysql_connection.ping = lambda self, reconnect=False: orig_ping(self, reconnect)  # type: ignore[method-assign]
    logger.info("Applied legacy aiomysql ping(reconnect=False) compatibility wrapper")


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""


class DatabaseConfig:
    """Runtime database configuration shared by app startup, Alembic, and CLIs."""

    def __init__(
        self,
        db_type: str = "sqlite",
        sqlite_path: Optional[str] = None,
        mysql_host: Optional[str] = None,
        mysql_port: int = 3306,
        mysql_database: Optional[str] = None,
        mysql_user: Optional[str] = None,
        mysql_password: Optional[str] = None,
        mysql_charset: str = "utf8mb4",
        mysql_tls: bool = True,
        postgresql_host: Optional[str] = None,
        postgresql_port: int = 5432,
        postgresql_database: Optional[str] = None,
        postgresql_schema: Optional[str] = None,
        postgresql_user: Optional[str] = None,
        postgresql_password: Optional[str] = None,
        postgresql_sslmode: str = "verify-full",
        postgresql_sslrootcert: str = "",
        postgresql_sslcert: str = "",
        postgresql_sslkey: str = "",
        pool_size: int = 5,
        max_overflow: int = 10,
        pool_pre_ping: bool = True,
        pool_recycle: int = 1800,
        echo: bool = False,
    ):
        self.db_type = str(db_type or "sqlite").strip().lower()
        cleaned_sqlite = sqlite_path.strip() if isinstance(sqlite_path, str) else ""
        self.sqlite_path = cleaned_sqlite or "./data/atlasclaw.db"
        self.mysql_host, self.mysql_port, self.mysql_database = mysql_host, int(mysql_port), mysql_database
        self.mysql_user, self.mysql_password = mysql_user, mysql_password
        self.mysql_charset, self.mysql_tls = mysql_charset, mysql_tls

        self.postgresql_host, self.postgresql_port, self.postgresql_database = (
            postgresql_host, int(postgresql_port), postgresql_database
        )
        self.postgresql_schema = normalize_optional_schema(postgresql_schema)
        self.postgresql_user, self.postgresql_password = postgresql_user, postgresql_password
        self.postgresql_sslmode = normalize_sslmode(postgresql_sslmode)
        self.postgresql_sslrootcert = str(postgresql_sslrootcert or "").strip()
        self.postgresql_sslcert = str(postgresql_sslcert or "").strip()
        self.postgresql_sslkey = str(postgresql_sslkey or "").strip()
        if bool(self.postgresql_sslcert) != bool(self.postgresql_sslkey):
            raise ValueError("PostgreSQL sslcert and sslkey must both be set or both be empty")

        self.pool_size, self.max_overflow = int(pool_size), int(max_overflow)
        self.pool_pre_ping, self.echo = bool(pool_pre_ping), bool(echo)
        self.pool_recycle = 1800 if pool_recycle is None else int(pool_recycle)

    @property
    def schema_name(self) -> Optional[str]:
        return self.postgresql_schema if self.db_type == "postgresql" else None

    @classmethod
    def from_config(
        cls,
        config: dict[str, Any],
        *,
        base_dir: Optional[str | Path] = None,
    ) -> "DatabaseConfig":
        """Validate via SchemaDatabaseConfig and resolve relative paths."""
        if not isinstance(config, dict):
            raise ValueError("configuration must be an object")
        raw_db = config.get("database")
        if raw_db is None:
            raw_db = {}
        elif not isinstance(raw_db, dict):
            raise ValueError("database configuration must be an object")
        try:
            parsed = SchemaDatabaseConfig.model_validate(raw_db)
        except ValidationError as exc:
            raise ValueError(f"Database configuration is invalid: {format_validation_errors(exc.errors())}") from None

        sq_path = (parsed.sqlite.path.strip() if parsed.sqlite else "") or "./data/atlasclaw.db"
        if base_dir is not None:
            sq_path = resolve_database_path(sq_path, base_dir)
        my = parsed.mysql
        pg = parsed.postgresql
        pg_root = resolve_database_path(pg.sslrootcert, base_dir) if (pg and base_dir is not None) else (pg.sslrootcert if pg else "")
        pg_cert = resolve_database_path(pg.sslcert, base_dir) if (pg and base_dir is not None) else (pg.sslcert if pg else "")
        pg_key = resolve_database_path(pg.sslkey, base_dir) if (pg and base_dir is not None) else (pg.sslkey if pg else "")
        return cls(
            db_type=parsed.type,
            sqlite_path=sq_path,
            mysql_host=my.host if my else None,
            mysql_port=my.port if my else 3306,
            mysql_database=my.database if my else "atlasclaw",
            mysql_user=my.user if my else None,
            mysql_password=my.password if my else None,
            mysql_charset=my.charset if my else "utf8mb4",
            mysql_tls=_resolve_mysql_tls(my.tls if my else True),
            postgresql_host=pg.host if pg else None,
            postgresql_port=pg.port if pg else 5432,
            postgresql_database=pg.database if pg else "atlasclaw",
            postgresql_schema=pg.schema_ if pg else None,
            postgresql_user=pg.user if pg else None,
            postgresql_password=pg.password if pg else None,
            postgresql_sslmode=pg.sslmode if pg else "verify-full",
            postgresql_sslrootcert=pg_root,
            postgresql_sslcert=pg_cert,
            postgresql_sslkey=pg_key,
            pool_size=parsed.pool_size,
            max_overflow=parsed.max_overflow,
            pool_pre_ping=parsed.pool_pre_ping,
            pool_recycle=parsed.pool_recycle,
            echo=parsed.echo,
        )

    @staticmethod
    def _build_network_url(
        drivername: str,
        label: str,
        host: Optional[str],
        port: int,
        database: Optional[str],
        user: Optional[str],
        password: Optional[str],
        query: Optional[dict[str, str]] = None,
    ) -> URL:
        if not host or not database or not user:
            raise ValueError(f"{label} host, user, and database must be configured")
        return URL.create(
            drivername,
            username=user,
            password=password or "",
            host=host,
            port=port,
            database=database,
            query=query or {},
        )

    def get_engine_url(self) -> URL:
        if self.db_type == "sqlite":
            Path(self.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
            return URL.create("sqlite+aiosqlite", database=self.sqlite_path)
        if self.db_type == "mysql":
            return self._build_network_url(
                "mysql+aiomysql", "MySQL", self.mysql_host, self.mysql_port,
                self.mysql_database, self.mysql_user, self.mysql_password,
                {"charset": self.mysql_charset or "utf8mb4"},
            )
        if self.db_type == "postgresql":
            return self._build_network_url(
                "postgresql+psycopg", "PostgreSQL", self.postgresql_host, self.postgresql_port,
                self.postgresql_database, self.postgresql_user, self.postgresql_password,
            )
        raise ValueError(f"Unsupported database type: {self.db_type}")

    def get_connection_url(self) -> str:
        return self.get_engine_url().render_as_string(hide_password=False)

    def get_redacted_url(self) -> str:
        return self.get_engine_url().render_as_string(hide_password=True)

    def get_connect_args(self) -> dict[str, Any]:
        if self.db_type == "sqlite":
            return {}
        if self.db_type == "mysql":
            return build_mysql_connect_args(self.mysql_tls)
        if self.db_type == "postgresql":
            return build_pg_connect_args(
                sslmode=self.postgresql_sslmode,
                schema=self.postgresql_schema,
                sslrootcert=self.postgresql_sslrootcert,
                sslcert=self.postgresql_sslcert,
                sslkey=self.postgresql_sslkey,
            )
        raise ValueError(f"Unsupported database type: {self.db_type}")


class DatabaseManager:
    """Manages database connections and sessions."""

    _instance: Optional["DatabaseManager"] = None
    _engine: Optional[AsyncEngine] = None
    _session_factory: Optional[async_sessionmaker[AsyncSession]] = None
    _config: Optional[DatabaseConfig] = None

    def __new__(cls) -> "DatabaseManager":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @classmethod
    def get_instance(cls) -> "DatabaseManager":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def initialize(self, config: DatabaseConfig) -> None:
        self._config = config
        url = config.get_engine_url()
        logger.info("Initializing database connection: %s", config.db_type)

        if config.db_type == "sqlite":
            engine = create_async_engine(url, echo=config.echo, poolclass=NullPool)
        elif config.db_type in {"mysql", "postgresql"}:
            if config.db_type == "mysql" and config.pool_pre_ping:
                _ensure_aiomysql_ping_compat()
            engine = create_async_engine(
                url,
                echo=config.echo,
                pool_size=config.pool_size,
                max_overflow=config.max_overflow,
                pool_pre_ping=config.pool_pre_ping,
                pool_recycle=config.pool_recycle,
                connect_args=config.get_connect_args(),
            )
            logger.info(
                "%s pool initialized (schema=%s, pre_ping=%s, pool_recycle=%s)",
                config.db_type.upper(),
                config.schema_name or "<default>",
                config.pool_pre_ping,
                config.pool_recycle,
            )
        else:
            raise ValueError(f"Unsupported database type: {config.db_type}")

        self._engine = engine
        self._session_factory = async_sessionmaker(
            bind=self._engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )

        if config.db_type == "postgresql" and config.schema_name:
            try:
                async with self._engine.connect() as conn:
                    await verify_active_schema(conn, config.schema_name)
            except BaseException:
                await self.close()
                raise

        logger.info("Database connection initialized successfully")

    async def create_tables(self) -> None:
        if self._engine is None:
            raise RuntimeError("Database not initialized")
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        logger.info("Database tables created")

    async def close(self) -> None:
        engine = self._engine
        self._engine = None
        self._session_factory = None
        if engine is not None:
            await engine.dispose()
            logger.info("Database connections closed")

    @asynccontextmanager
    async def get_session(self) -> AsyncGenerator[AsyncSession, None]:
        if self._session_factory is None:
            raise RuntimeError("Database not initialized. Call initialize() first.")
        session = self._session_factory()
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
        finally:
            await session.close()

    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            raise RuntimeError("Database not initialized")
        return self._engine

    @property
    def is_initialized(self) -> bool:
        return self._engine is not None


_db_manager: Optional[DatabaseManager] = None


def get_db_manager() -> DatabaseManager:
    global _db_manager
    if _db_manager is None:
        _db_manager = DatabaseManager.get_instance()
    return _db_manager


async def init_database(config: DatabaseConfig) -> DatabaseManager:
    global _db_manager
    _db_manager = DatabaseManager.get_instance()
    await _db_manager.initialize(config)
    return _db_manager


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    manager = get_db_manager()
    async with manager.get_session() as session:
        yield session


async def get_db_session_dependency() -> AsyncGenerator[AsyncSession, None]:
    manager = get_db_manager()
    if not manager.is_initialized:
        raise RuntimeError("Database not initialized. Call initialize() first.")
    session = manager._session_factory()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
