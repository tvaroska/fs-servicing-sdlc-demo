"""Dialect-agnostic `StorageBackend` Protocol + SQLAlchemy 2.0 Core & In-Memory backends."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from sqlalchemy import (
    Column,
    MetaData,
    Table,
    and_,
    asc,
    delete,
    desc,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


@runtime_checkable
class StorageBackend(Protocol):
    """Dialect-agnostic async persistence protocol over named relational tables."""

    async def initialize(self) -> None:
        """Create tables and prepare connections."""
        ...

    async def close(self) -> None:
        """Close underlying connections and pools."""
        ...

    async def insert_row(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """Insert a row and return the stored dictionary (including auto-generated PK)."""
        ...

    async def select_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        descending: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Select matching rows ordered by `order_by`."""
        ...

    async def select_one(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Select a single matching row or `None`."""
        ...

    async def update_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
        values: Mapping[str, Any],
    ) -> int:
        """Update matching rows and return the affected row count."""
        ...

    async def delete_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        """Delete matching rows and return the deleted row count."""
        ...

    async def count_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        """Count rows matching `where`."""
        ...


class InMemoryBackend:
    """Async-safe in-memory implementation of `StorageBackend` using `sqlalchemy.Table` specs."""

    def __init__(self, metadata: MetaData) -> None:
        self._metadata = metadata
        self._lock = asyncio.Lock()
        self._tables: dict[str, list[dict[str, Any]]] = {}
        self._counters: dict[str, int] = {}

    async def initialize(self) -> None:
        async with self._lock:
            for name in self._metadata.tables:
                self._tables.setdefault(name, [])
                self._counters.setdefault(name, 0)

    async def close(self) -> None:
        return None

    def _get_table(self, table_name: str) -> Table:
        if table_name not in self._metadata.tables:
            msg = f"Unknown table: {table_name!r}"
            raise KeyError(msg)
        return self._metadata.tables[table_name]

    @staticmethod
    def _matches(row: Mapping[str, Any], where: Mapping[str, Any] | None) -> bool:
        if not where:
            return True
        return all(row.get(k) == v for k, v in where.items())

    async def insert_row(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        table = self._get_table(table_name)
        async with self._lock:
            rows = self._tables.setdefault(table_name, [])
            row: dict[str, Any] = {}
            for col in table.columns:
                if col.name in values and values[col.name] is not None:
                    row[col.name] = values[col.name]
                elif (
                    col.primary_key
                    and col.autoincrement is not False
                    and col.type.python_type is int
                ):
                    self._counters[table_name] = self._counters.get(table_name, 0) + 1
                    row[col.name] = self._counters[table_name]
                elif col.default is not None and col.default.is_scalar:
                    row[col.name] = getattr(col.default, "arg", None)
                else:
                    row[col.name] = values.get(col.name)

                if col.unique and row[col.name] is not None:
                    for existing in rows:
                        if existing.get(col.name) == row[col.name]:
                            msg = (
                                f"Duplicate unique column {table_name}.{col.name}={row[col.name]!r}"
                            )
                            raise ValueError(msg)
                if col.primary_key and row[col.name] is not None:
                    pk_cols = [c.name for c in table.primary_key.columns]
                    if len(pk_cols) == 1:
                        for existing in rows:
                            if existing.get(col.name) == row[col.name]:
                                msg = (
                                    f"Duplicate primary key "
                                    f"{table_name}.{col.name}={row[col.name]!r}"
                                )
                                raise ValueError(msg)

            pk_cols = [c.name for c in table.primary_key.columns]
            if len(pk_cols) > 1:
                for existing in rows:
                    if all(existing.get(k) == row.get(k) for k in pk_cols):
                        msg = f"Duplicate composite primary key on {table_name}: {pk_cols}"
                        raise ValueError(msg)

            rows.append(dict(row))
            return dict(row)

    async def select_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        descending: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        self._get_table(table_name)
        async with self._lock:
            rows = [dict(r) for r in self._tables.get(table_name, []) if self._matches(r, where)]
        if order_by is not None:
            rows.sort(key=lambda r: (r.get(order_by) is None, r.get(order_by)), reverse=descending)
        if limit is not None:
            rows = rows[:limit]
        return rows

    async def select_one(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        rows = await self.select_rows(table_name, where=where, limit=1)
        return rows[0] if rows else None

    async def update_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
        values: Mapping[str, Any],
    ) -> int:
        self._get_table(table_name)
        updated = 0
        async with self._lock:
            for row in self._tables.get(table_name, []):
                if self._matches(row, where):
                    row.update(values)
                    updated += 1
        return updated

    async def delete_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        self._get_table(table_name)
        async with self._lock:
            existing = self._tables.get(table_name, [])
            kept = [r for r in existing if not self._matches(r, where)]
            deleted = len(existing) - len(kept)
            self._tables[table_name] = kept
        return deleted

    async def count_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        rows = await self.select_rows(table_name, where=where)
        return len(rows)


class SqlBackend:
    """SQLAlchemy 2.0 Core async persistence backend (`AsyncEngine` + `AsyncConnection`)."""

    def __init__(
        self, metadata: MetaData, database_url: str = "sqlite+aiosqlite:///:memory:"
    ) -> None:
        self._metadata = metadata
        self._database_url = self._normalize_async_url(database_url)
        self._engine: AsyncEngine = create_async_engine(self._database_url, future=True)

    @staticmethod
    def _normalize_async_url(url: str) -> str:
        if url.startswith("sqlite://") and not url.startswith("sqlite+aiosqlite://"):
            return url.replace("sqlite://", "sqlite+aiosqlite://", 1)
        return url

    def _get_table(self, table_name: str) -> Table:
        if table_name not in self._metadata.tables:
            msg = f"Unknown table: {table_name!r}"
            raise KeyError(msg)
        return self._metadata.tables[table_name]

    @staticmethod
    def _where_clauses(table: Table, where: Mapping[str, Any] | None) -> Sequence[Any]:
        if not where:
            return ()
        clauses = []
        for k, v in where.items():
            col: Column[Any] = table.c[k]
            clauses.append(col == v)
        return clauses

    async def initialize(self) -> None:
        async with self._engine.begin() as conn:
            await conn.run_sync(self._metadata.create_all)

    async def close(self) -> None:
        await self._engine.dispose()

    async def insert_row(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        table = self._get_table(table_name)
        payload = {col.name: values[col.name] for col in table.columns if col.name in values}
        try:
            async with self._engine.begin() as conn:
                result = await conn.execute(insert(table).values(**payload))
                inserted_pk = result.inserted_primary_key
        except Exception as exc:
            msg = f"Insert into {table_name} failed: {exc}"
            raise ValueError(msg) from exc

        pk_cols = [c.name for c in table.primary_key.columns]
        if pk_cols and inserted_pk:
            where_pk = {
                col_name: inserted_pk[idx]
                if inserted_pk[idx] is not None
                else payload.get(col_name)
                for idx, col_name in enumerate(pk_cols)
            }
            fetched = await self.select_one(table_name, where=where_pk)
            if fetched is not None:
                return fetched
        return dict(payload)

    async def select_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        descending: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        table = self._get_table(table_name)
        stmt = select(table)
        clauses = self._where_clauses(table, where)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        if order_by is not None:
            col = table.c[order_by]
            stmt = stmt.order_by(desc(col) if descending else asc(col))
        if limit is not None:
            stmt = stmt.limit(limit)

        async with self._engine.connect() as conn:
            result = await conn.execute(stmt)
            return [dict(row._mapping) for row in result.fetchall()]

    async def select_one(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        rows = await self.select_rows(table_name, where=where, limit=1)
        return rows[0] if rows else None

    async def update_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
        values: Mapping[str, Any],
    ) -> int:
        table = self._get_table(table_name)
        clauses = self._where_clauses(table, where)
        stmt = update(table)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        stmt = stmt.values(**dict(values))
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
            return int(result.rowcount or 0)

    async def delete_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        table = self._get_table(table_name)
        clauses = self._where_clauses(table, where)
        stmt = delete(table)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
            return int(result.rowcount or 0)

    async def count_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        table = self._get_table(table_name)
        stmt = select(func.count()).select_from(table)
        clauses = self._where_clauses(table, where)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        async with self._engine.connect() as conn:
            result = await conn.execute(stmt)
            scalar = result.scalar()
            return int(scalar or 0)
