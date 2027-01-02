# -*- coding: utf-8 -*-
# Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.

"""Database-backed cache shared by every node that serves a provider extension.

All state lives in ``extension_cache_entries``. Nodes keep no local cache, so
results and refresh leases are visible cluster-wide on commit, and expiry uses
the database clock. The cache is cluster-global per provider (not tenant-scoped);
providers must cache only actor-independent data.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Literal, Mapping, Optional, TypeVar

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError

from app.atlasclaw.db.database import get_db_manager
from app.atlasclaw.db.models import ExtensionCacheEntryModel as Entry

DEFAULT_LEASE_SECONDS = 60
MAX_LEASE_SECONDS = 3600
MAX_NAMESPACE_LENGTH = 191
_OWNER = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_SUPPORTED_DIALECTS = frozenset({"mysql", "sqlite", "postgresql"})
_RETRYABLE_MYSQL_ERRORS = frozenset({1205, 1213})
_RETRYABLE_PG_SQLSTATES = frozenset({"40P01", "40001", "55P03"})
_T = TypeVar("_T")


class CacheNamespaceError(ValueError):
    """The provider used a cache namespace its manifest does not declare."""


@dataclass(frozen=True)
class CacheEntry:
    """One fresh shared result."""

    key: str
    payload: dict[str, Any]
    checked_at: int
    expires_at: Optional[int]

    @property
    def checked_at_iso(self) -> str:
        return datetime.fromtimestamp(self.checked_at, timezone.utc).isoformat()

    @property
    def expires_at_iso(self) -> Optional[str]:
        return None if self.expires_at is None else datetime.fromtimestamp(self.expires_at, timezone.utc).isoformat()


@dataclass(frozen=True)
class CacheClaim:
    """Outcome of asking to refresh one key (``hit``, ``claimed`` or ``busy``)."""

    status: Literal["hit", "claimed", "busy"]
    entry: Optional[CacheEntry] = None
    cacheable: bool = True


Validator = Callable[[CacheEntry], bool]


def _key_hash(key: str) -> str:
    if not isinstance(key, str) or not key:
        raise ValueError("Cache key must be a nonempty string")
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _owner(owner: str) -> str:
    if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
        raise ValueError("Lease owner must be 1-32 characters of [A-Za-z0-9_-]")
    return owner


def _lease(seconds: int) -> int:
    if type(seconds) is not int or not 1 <= seconds <= MAX_LEASE_SECONDS:
        raise ValueError(f"lease_seconds must be between 1 and {MAX_LEASE_SECONDS}")
    return seconds


def _dialect(db) -> str:
    name = db.get_bind().dialect.name
    if name not in _SUPPORTED_DIALECTS:
        raise RuntimeError(f"Provider cache does not support database dialect {name!r}")
    return name


async def _clock(db) -> int:
    dialect = _dialect(db)
    if dialect == "mysql":
        expr = func.unix_timestamp()
    elif dialect == "postgresql":
        expr = func.floor(func.extract("epoch", func.now()))
    else:
        expr = func.strftime("%s", "now")
    return int(await db.scalar(select(expr)))


def _is_retryable_cache_error(exc: OperationalError) -> bool:
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", (None,))
    if args and args[0] in _RETRYABLE_MYSQL_ERRORS:
        return True
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate in _RETRYABLE_PG_SQLSTATES


def _retry_once(method: Callable[..., Awaitable[_T]]) -> Callable[..., Awaitable[_T]]:
    """Retry a short write transaction once after a transient lock timeout or deadlock."""

    @functools.wraps(method)
    async def wrapper(*args: Any, **kwargs: Any) -> _T:
        try:
            return await method(*args, **kwargs)
        except OperationalError as exc:
            if not _is_retryable_cache_error(exc):
                raise
            await asyncio.sleep(0.05)
            return await method(*args, **kwargs)

    return wrapper


class ProviderCache:
    """Namespace-isolated shared cache exposed to providers as ``host.cache``.

    Namespaces and retention (``default_ttl`` seconds, or ``None`` for no
    time-based expiry) come from ``extensions.cache.namespaces`` in
    ``provider.schema.json``. Core prefixes each namespace with
    ``<provider_type>:`` so providers cannot access each other's entries.
    """

    def __init__(self, provider_type: str, namespaces: Mapping[str, Optional[int]]):
        self._provider_type = str(provider_type or "").strip().lower()
        if not self._provider_type:
            raise ValueError("provider_type is required")
        self._ttls = dict(namespaces or {})
        for local in self._ttls:
            if len(f"{self._provider_type}:{local}") > MAX_NAMESPACE_LENGTH:
                raise ValueError(f"Cache namespace {local!r} is too long for provider {self._provider_type!r}")

    def _resolve(self, namespace: str) -> tuple[str, Optional[int]]:
        local = str(namespace or "").strip().lower()
        if local not in self._ttls:
            raise CacheNamespaceError(
                f"Cache namespace {namespace!r} is not declared by provider {self._provider_type!r}"
            )
        return f"{self._provider_type}:{local}", self._ttls[local]

    @staticmethod
    async def _lock_entry(db, namespace: str, digest: str) -> Entry:
        """Ensure the key row exists and acquire its row lock for this transaction."""
        values = {"namespace": namespace, "key_hash": digest}
        dialect = _dialect(db)
        if dialect == "mysql":
            stmt = mysql_insert(Entry).values(**values).on_duplicate_key_update(key_hash=digest)
        elif dialect == "postgresql":
            stmt = pg_insert(Entry).values(**values).on_conflict_do_nothing(
                index_elements=["namespace", "key_hash"]
            )
        else:
            stmt = sqlite_insert(Entry).values(**values).on_conflict_do_nothing()
        await db.execute(stmt)
        return (await db.execute(
            select(Entry).where(Entry.namespace == namespace, Entry.key_hash == digest).with_for_update()
        )).scalar_one()

    @staticmethod
    def _entry(key: str, row: Optional[Entry], ttl: Optional[int], now: int,
               valid: Optional[Validator]) -> Optional[CacheEntry]:
        if row is None or row.checked_at is None or row.payload is None:
            return None
        if row.checked_at > now or (ttl is not None and row.checked_at <= now - ttl):
            return None
        entry = CacheEntry(key=key, payload=dict(row.payload), checked_at=row.checked_at,
                           expires_at=None if ttl is None else row.checked_at + ttl)
        return entry if valid is None or valid(entry) else None

    async def get_ttl(self, namespace: str) -> Optional[int]:
        """Return the configured retention in seconds, or None for no time-based expiry."""
        return self._resolve(namespace)[1]

    async def lookup(self, namespace: str, keys: list[str], *, valid: Optional[Validator] = None) -> dict[str, CacheEntry]:
        """Return fresh entries for the given keys in one query, without taking locks."""
        full, ttl = self._resolve(namespace)
        hashes = {_key_hash(key): key for key in dict.fromkeys(keys)}
        if not hashes or ttl == 0:
            return {}
        async with get_db_manager().get_session() as db:
            now = await _clock(db)
            rows = (await db.execute(
                select(Entry).where(Entry.namespace == full, Entry.key_hash.in_(list(hashes)))
            )).scalars().all()
        found: dict[str, CacheEntry] = {}
        for row in rows:
            key = hashes[row.key_hash]
            entry = self._entry(key, row, ttl, now, valid)
            if entry is not None:
                found[key] = entry
        return found

    @_retry_once
    async def claim(self, namespace: str, key: str, owner: str, *,
                    lease_seconds: int = DEFAULT_LEASE_SECONDS, valid: Optional[Validator] = None) -> CacheClaim:
        """Atomically return a valid entry or take the refresh lease for one key."""
        full, ttl = self._resolve(namespace)
        digest, owner, lease_seconds = _key_hash(key), _owner(owner), _lease(lease_seconds)
        if ttl == 0:
            return CacheClaim("claimed", cacheable=False)
        async with get_db_manager().get_session() as db:
            row = await self._lock_entry(db, full, digest)
            now = await _clock(db)
            entry = self._entry(key, row, ttl, now, valid)
            if entry is not None:
                return CacheClaim("hit", entry)
            if row.lease_owner and row.lease_owner != owner and (row.lease_until or 0) > now:
                return CacheClaim("busy")
            row.lease_owner, row.lease_until = owner, now + lease_seconds
            return CacheClaim("claimed")

    async def renew(self, namespace: str, key: str, owner: str, *, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> bool:
        """Extend the caller's lease; return False when it no longer owns it."""
        full, _ = self._resolve(namespace)
        digest, owner, lease_seconds = _key_hash(key), _owner(owner), _lease(lease_seconds)
        async with get_db_manager().get_session() as db:
            stmt = (update(Entry)
                    .where(Entry.namespace == full, Entry.key_hash == digest, Entry.lease_owner == owner)
                    .values(lease_until=await _clock(db) + lease_seconds))
            return (await db.execute(stmt)).rowcount == 1

    async def release(self, namespace: str, key: str, owner: str) -> None:
        """Drop an unfinished lease so another node can refresh immediately."""
        full, _ = self._resolve(namespace)
        match = (Entry.namespace == full, Entry.key_hash == _key_hash(key), Entry.lease_owner == _owner(owner))
        async with get_db_manager().get_session() as db:
            await db.execute(delete(Entry).where(*match, Entry.payload.is_(None)))
            await db.execute(update(Entry).where(*match).values(lease_owner=None, lease_until=None))

    @_retry_once
    async def _write(self, namespace: str, key: str, payload: dict[str, Any],
                     owner: Optional[str]) -> Optional[CacheEntry]:
        if not isinstance(payload, dict):
            raise ValueError("Cache payload must be a JSON object")
        full, ttl = self._resolve(namespace)
        if ttl == 0:
            return None
        digest = _key_hash(key)
        checked_owner = None if owner is None else _owner(owner)
        async with get_db_manager().get_session() as db:
            now = await _clock(db)
            if checked_owner is not None:
                row = await db.get(Entry, (full, digest), with_for_update=True)
                if row is None or row.lease_owner != checked_owner:
                    return None
            else:
                row = await self._lock_entry(db, full, digest)
                if row.lease_owner and (row.lease_until or 0) > now:
                    return None
            row.checked_at, row.payload = now, payload
            row.lease_owner = row.lease_until = None
            return CacheEntry(key, dict(payload), now, None if ttl is None else now + ttl)

    async def store(self, namespace: str, key: str, owner: str, payload: dict[str, Any]) -> Optional[CacheEntry]:
        """Publish a result under the caller's lease; returns None if the lease was lost."""
        return await self._write(namespace, key, payload, _owner(owner))

    async def put(self, namespace: str, key: str, payload: dict[str, Any]) -> Optional[CacheEntry]:
        """Write a derived result outside a lease unless another node is refreshing the key."""
        return await self._write(namespace, key, payload, None)

    async def invalidate(self, namespace: str, keys: list[str]) -> int:
        """Delete entries so the next request recomputes them."""
        full, _ = self._resolve(namespace)
        hashes = [_key_hash(key) for key in dict.fromkeys(keys)]
        if not hashes:
            return 0
        async with get_db_manager().get_session() as db:
            result = await db.execute(delete(Entry).where(Entry.namespace == full, Entry.key_hash.in_(hashes)))
            return int(result.rowcount or 0)


def build_provider_cache(definition: Any) -> Optional[ProviderCache]:
    """Return the cache for a provider schema, or None when it declares no namespaces."""
    namespaces = getattr(definition, "cache_namespaces", None) or {}
    provider_type = str(getattr(definition, "provider_type", "") or "")
    return ProviderCache(provider_type, namespaces) if namespaces and provider_type else None
