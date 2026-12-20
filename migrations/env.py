# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Alembic migration environment configuration."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig
from urllib.parse import quote_plus

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Import models to ensure they are registered with Base.metadata
from app.atlasclaw.db.models import Base
import app.atlasclaw.core.config as core_config
from app.atlasclaw.db.database import build_mysql_connect_args, _resolve_mysql_tls

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Alembic logging without disabling the
# application loggers that were configured by uvicorn before startup migrations.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# add your model's MetaData object here for 'autogenerate' support
target_metadata = Base.metadata


def _build_mysql_alembic_url(user: str, password: str, host: str, port: int, database: str, charset: str) -> str:
    if not host or not database or not user:
        raise ValueError("MySQL host, user, and database must be configured in atlasclaw.json")
    enc_user = quote_plus(str(user))
    enc_pwd = quote_plus(str(password or ""))
    enc_db = quote_plus(str(database))
    enc_charset = quote_plus(str(charset or "utf8mb4"))
    return f"mysql+aiomysql://{enc_user}:{enc_pwd}@{host}:{int(port or 3306)}/{enc_db}?charset={enc_charset}"


def get_url() -> str:
    """Get database URL from configuration."""
    try:
        atlasclaw_config = core_config.get_config()
    except Exception:
        atlasclaw_config = None

    if atlasclaw_config is not None:
        db_config = getattr(atlasclaw_config, "database", None)
        if db_config is not None:
            if hasattr(db_config, "get"):
                db_type = db_config.get("type", "sqlite")
                if db_type == "sqlite":
                    path = db_config.get("sqlite", {}).get("path", "./data/atlasclaw.db")
                    return f"sqlite+aiosqlite:///{path}"
                if db_type == "mysql":
                    mysql = db_config.get("mysql") or {}
                    return _build_mysql_alembic_url(
                        user=str(mysql.get("user") or ""),
                        password=str(mysql.get("password") or ""),
                        host=str(mysql.get("host") or ""),
                        port=int(mysql.get("port") or 3306),
                        database=str(mysql.get("database") or ""),
                        charset=str(mysql.get("charset") or "utf8mb4"),
                    )
            else:
                db_type = getattr(db_config, "type", "sqlite")
                if db_type == "sqlite":
                    sqlite_cfg = getattr(db_config, "sqlite", None)
                    path = getattr(sqlite_cfg, "path", "./data/atlasclaw.db") if sqlite_cfg else "./data/atlasclaw.db"
                    return f"sqlite+aiosqlite:///{path}"
                if db_type == "mysql":
                    mysql_cfg = getattr(db_config, "mysql", None)
                    if mysql_cfg is None:
                        raise ValueError("MySQL config section is missing in atlasclaw.json")
                    return _build_mysql_alembic_url(
                        user=str(mysql_cfg.user or ""),
                        password=str(mysql_cfg.password or ""),
                        host=str(mysql_cfg.host or ""),
                        port=int(mysql_cfg.port or 3306),
                        database=str(mysql_cfg.database or ""),
                        charset=str(mysql_cfg.charset or "utf8mb4"),
                    )

    # Fallback to alembic.ini setting only when runtime config is absent
    return config.get_main_option("sqlalchemy.url", "sqlite+aiosqlite:///./data/atlasclaw.db")


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.
    """
    url = get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run migrations with connection."""
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.
    """
    url = get_url()
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = url

    # Apply TLS connect_args for MySQL connections
    connect_args: dict = {}
    if url.startswith("mysql"):
        connect_args = build_mysql_connect_args(_resolve_mysql_tls())

    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
