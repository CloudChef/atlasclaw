# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Alembic migration environment configuration."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig
from typing import Any, Optional
from urllib.parse import quote_plus

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection, URL
from sqlalchemy.ext.asyncio import create_async_engine

import app.atlasclaw.core.config as core_config
from app.atlasclaw.db.database import (
    DatabaseConfig,
    _resolve_mysql_tls,
    build_mysql_connect_args,
    verify_active_schema_sync,
)
from app.atlasclaw.db.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _resolve_db_config() -> Optional[DatabaseConfig]:
    """Resolve DatabaseConfig from Alembic attributes or AtlasClaw runtime config."""
    explicit = config.attributes.get("atlasclaw_db_config")
    if isinstance(explicit, DatabaseConfig):
        return explicit
    try:
        atlasclaw_config = core_config.get_config()
    except ValueError:
        raise
    except Exception:
        return None
    db_config = getattr(atlasclaw_config, "database", None) if atlasclaw_config is not None else None
    if db_config is None:
        return None
    try:
        config_path = core_config.get_config_path()
    except Exception:
        config_path = None
    base_dir = config_path.parent if config_path is not None else None
    raw = db_config.model_dump(mode="python", by_alias=True) if hasattr(db_config, "model_dump") else dict(db_config)
    return DatabaseConfig.from_config({"database": raw}, base_dir=base_dir)


def _build_mysql_alembic_url(user: str, password: str, host: str, port: int, database: str, charset: str) -> str:
    if not host or not database or not user:
        raise ValueError("MySQL host, user, and database must be configured in atlasclaw.json")
    return (
        f"mysql+aiomysql://{quote_plus(str(user))}:{quote_plus(str(password or ''))}"
        f"@{host}:{int(port or 3306)}/{quote_plus(str(database))}?charset={quote_plus(str(charset or 'utf8mb4'))}"
    )


def get_url() -> str:
    """Get fallback database URL when DatabaseConfig is not pre-resolved."""
    try:
        db = getattr(core_config.get_config(), "database", None)
    except ValueError:
        raise
    except Exception:
        db = None
    if db is not None:
        get = db.get if hasattr(db, "get") else lambda k, d=None: getattr(db, k, d)
        db_type = get("type", "sqlite")
        if db_type == "sqlite":
            sq = get("sqlite")
            path = (sq.get("path") if hasattr(sq, "get") else getattr(sq, "path", None)) if sq else None
            return f"sqlite+aiosqlite:///{path or './data/atlasclaw.db'}"
        if db_type == "mysql":
            m = get("mysql")
            if m is None:
                raise ValueError("MySQL config section is missing in atlasclaw.json")
            mget = m.get if hasattr(m, "get") else lambda k, d=None: getattr(m, k, d)
            return _build_mysql_alembic_url(
                str(mget("user") or ""), str(mget("password") or ""), str(mget("host") or ""),
                int(mget("port") or 3306), str(mget("database") or ""), str(mget("charset") or "utf8mb4"),
            )
    return config.get_main_option("sqlalchemy.url", "sqlite+aiosqlite:///./data/atlasclaw.db")


def run_migrations_offline() -> None:
    """Run migrations in 'offline' (--sql) mode without emitting credentials."""
    db_config = _resolve_db_config()
    url: Any = db_config.get_redacted_url() if db_config is not None else get_url()
    schema = db_config.schema_name if db_config is not None else None
    kw: dict[str, Any] = {
        "url": url,
        "target_metadata": target_metadata,
        "literal_binds": True,
        "dialect_opts": {"paramstyle": "named"},
    }
    if schema:
        kw["version_table_schema"] = schema
    context.configure(**kw)
    with context.begin_transaction():
        if schema:
            context.execute(f'SET search_path TO "{schema}"')
        context.run_migrations()


def do_run_migrations(connection: Connection, *, target_schema: Optional[str] = None) -> None:
    """Run migrations with an active connection, verifying target schema when configured."""
    if target_schema and getattr(connection.dialect, "name", "") == "postgresql":
        verify_active_schema_sync(connection, target_schema)
        if connection.in_transaction():
            connection.rollback()
    kw: dict[str, Any] = {"connection": connection, "target_metadata": target_metadata}
    if target_schema:
        kw["version_table_schema"] = target_schema
    context.configure(**kw)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async Engine from DatabaseConfig (or ini fallback) and run migrations."""
    db_config = _resolve_db_config()
    if db_config is not None:
        url: str | URL = db_config.get_engine_url()
        connect_args = db_config.get_connect_args()
        target_schema = db_config.schema_name
    else:
        url = get_url()
        connect_args = build_mysql_connect_args(_resolve_mysql_tls()) if isinstance(url, str) and url.startswith("mysql") else {}
        target_schema = None

    connectable = create_async_engine(url, poolclass=pool.NullPool, connect_args=connect_args)
    try:
        async with connectable.connect() as connection:
            await connection.run_sync(lambda sc: do_run_migrations(sc, target_schema=target_schema))
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
