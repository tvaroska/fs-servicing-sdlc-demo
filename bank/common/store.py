"""Dialect-agnostic `StorageBackend` Protocol + SQLAlchemy 2.0 Core & In-Memory backends."""

from __future__ import annotations

import asyncio
import contextvars
import copy
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from sqlalchemy import (
    Column,
    MetaData,
    Table,
    UniqueConstraint,
    and_,
    asc,
    delete,
    desc,
    event,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine


@runtime_checkable
class StorageTransaction(Protocol):
    """Transactional table operations bound to an open atomic unit of work."""

    in_transaction: Literal[True]

    async def insert_row(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """Insert a row inside the active transaction."""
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
        """Select matching rows inside the active transaction."""
        ...

    async def select_one(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Select a single matching row inside the active transaction."""
        ...

    async def update_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
        values: Mapping[str, Any],
    ) -> int:
        """Update matching rows inside the active transaction."""
        ...

    async def delete_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        """Delete matching rows inside the active transaction."""
        ...

    async def count_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        """Count matching rows inside the active transaction."""
        ...


@runtime_checkable
class StorageBackend(Protocol):
    """Dialect-agnostic async persistence protocol over named relational tables."""

    async def initialize(self) -> None:
        """Create tables and prepare connections."""
        ...

    async def close(self) -> None:
        """Close underlying connections and pools."""
        ...

    def transaction(self) -> AbstractAsyncContextManager[StorageTransaction]:
        """Open an atomic read-modify-write transaction that rolls back on error."""
        ...

    async def insert_row(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """Insert a row in a standalone atomic operation."""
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
        """Select matching rows."""
        ...

    async def select_one(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Select a single matching row."""
        ...

    async def update_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
        values: Mapping[str, Any],
    ) -> int:
        """Update matching rows in a standalone atomic operation."""
        ...

    async def delete_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        """Delete matching rows in a standalone atomic operation."""
        ...

    async def count_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        """Count matching rows."""
        ...


class _InMemoryTransaction:
    """Unlocked transactional view over an `InMemoryBackend` holding `self._lock`."""

    in_transaction: Literal[True] = True

    def __init__(self, backend: InMemoryBackend) -> None:
        self._backend = backend

    async def insert_row(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return self._backend._insert_row_unlocked(table_name, values)

    async def select_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        descending: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        return self._backend._select_rows_unlocked(
            table_name,
            where=where,
            order_by=order_by,
            descending=descending,
            limit=limit,
        )

    async def select_one(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        rows = self._backend._select_rows_unlocked(table_name, where=where, limit=1)
        return rows[0] if rows else None

    async def update_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
        values: Mapping[str, Any],
    ) -> int:
        return self._backend._update_rows_unlocked(table_name, where=where, values=values)

    async def delete_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        return self._backend._delete_rows_unlocked(table_name, where=where)

    async def count_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        return len(self._backend._select_rows_unlocked(table_name, where=where))


class InMemoryBackend:
    """Async-safe in-memory implementation of `StorageBackend` using `sqlalchemy.Table` specs."""

    def __init__(self, metadata: MetaData) -> None:
        self._metadata = metadata
        self._lock = asyncio.Lock()
        self._in_tx: contextvars.ContextVar[bool] = contextvars.ContextVar(
            f"in_memory_tx_{id(self)}", default=False
        )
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
    def _validate_where(table: Table, where: Mapping[str, Any] | None) -> None:
        if not where:
            return
        for k in where:
            if k not in table.c:
                raise KeyError(k)

    @staticmethod
    def _matches(row: Mapping[str, Any], where: Mapping[str, Any] | None) -> bool:
        if not where:
            return True
        return all(row.get(k) == v for k, v in where.items())

    @staticmethod
    def _check_unique_constraints(
        table: Table,
        rows: list[dict[str, Any]],
        candidate: Mapping[str, Any],
        *,
        ignore_row: Mapping[str, Any] | None = None,
    ) -> None:
        table_name = table.name
        for col in table.columns:
            val = candidate.get(col.name)
            if col.unique and val is not None:
                for existing in rows:
                    if existing is ignore_row:
                        continue
                    if existing.get(col.name) == val:
                        msg = f"Duplicate unique column {table_name}.{col.name}={val!r}"
                        raise ValueError(msg)
            if col.primary_key and val is not None:
                pk_cols = [c.name for c in table.primary_key.columns]
                if len(pk_cols) == 1:
                    for existing in rows:
                        if existing is ignore_row:
                            continue
                        if existing.get(col.name) == val:
                            msg = f"Duplicate primary key {table_name}.{col.name}={val!r}"
                            raise ValueError(msg)

        pk_cols = [c.name for c in table.primary_key.columns]
        if len(pk_cols) > 1:
            for existing in rows:
                if existing is ignore_row:
                    continue
                if all(existing.get(k) == candidate.get(k) for k in pk_cols):
                    msg = f"Duplicate composite primary key on {table_name}: {pk_cols}"
                    raise ValueError(msg)

        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint):
                u_cols = [c.name for c in constraint.columns]
                if u_cols and all(candidate.get(k) is not None for k in u_cols):
                    for existing in rows:
                        if existing is ignore_row:
                            continue
                        if all(existing.get(k) == candidate.get(k) for k in u_cols):
                            msg = f"Duplicate unique constraint on {table_name}: {u_cols}"
                            raise ValueError(msg)

    def _insert_row_unlocked(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        table = self._get_table(table_name)
        rows = self._tables.setdefault(table_name, [])
        row: dict[str, Any] = {}
        for col in table.columns:
            is_auto_pk = (
                col.primary_key
                and col.autoincrement is not False
                and col.type.python_type is int
            )
            if col.name in values:
                val = values[col.name]
                if val is None and is_auto_pk:
                    self._counters[table_name] = self._counters.get(table_name, 0) + 1
                    row[col.name] = self._counters[table_name]
                elif val is None and not col.nullable:
                    msg = f"Column {table_name}.{col.name} cannot be NULL"
                    raise ValueError(msg)
                else:
                    if is_auto_pk and isinstance(val, int) and not isinstance(val, bool):
                        self._counters[table_name] = max(self._counters.get(table_name, 0), val)
                    row[col.name] = copy.deepcopy(val)
            elif is_auto_pk:
                self._counters[table_name] = self._counters.get(table_name, 0) + 1
                row[col.name] = self._counters[table_name]
            elif col.default is not None and col.default.is_scalar:
                row[col.name] = copy.deepcopy(getattr(col.default, "arg", None))
            elif col.default is not None and col.default.is_callable:
                default_fn = getattr(col.default, "arg", None)
                row[col.name] = copy.deepcopy(default_fn(None)) if callable(default_fn) else None
            elif not col.nullable:
                msg = f"Missing required non-nullable column {table_name}.{col.name}"
                raise ValueError(msg)
            else:
                row[col.name] = None

        self._check_unique_constraints(table, rows, row)
        rows.append(copy.deepcopy(row))
        return copy.deepcopy(row)

    def _select_rows_unlocked(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        descending: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        table = self._get_table(table_name)
        self._validate_where(table, where)
        rows = [
            copy.deepcopy(r) for r in self._tables.get(table_name, []) if self._matches(r, where)
        ]
        if order_by is not None:
            if order_by not in table.c:
                raise KeyError(order_by)
            null_rows = [r for r in rows if r.get(order_by) is None]
            non_null_rows = [r for r in rows if r.get(order_by) is not None]
            non_null_rows.sort(key=lambda r: r[order_by], reverse=descending)
            rows = (non_null_rows + null_rows) if descending else (null_rows + non_null_rows)
        if limit is not None:
            rows = rows[:limit]
        return rows

    def _update_rows_unlocked(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
        values: Mapping[str, Any],
    ) -> int:
        table = self._get_table(table_name)
        self._validate_where(table, where)
        for k, v in values.items():
            if k not in table.c:
                raise KeyError(k)
            if v is None and not table.c[k].nullable:
                msg = f"Column {table_name}.{k} cannot be NULL"
                raise ValueError(msg)
        rows = self._tables.get(table_name, [])
        updated = 0
        for row in rows:
            if self._matches(row, where):
                candidate = {**row, **copy.deepcopy(dict(values))}
                self._check_unique_constraints(table, rows, candidate, ignore_row=row)
                row.update(copy.deepcopy(dict(values)))
                updated += 1
        return updated

    def _delete_rows_unlocked(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        table = self._get_table(table_name)
        self._validate_where(table, where)
        existing = self._tables.get(table_name, [])
        kept = [r for r in existing if not self._matches(r, where)]
        deleted = len(existing) - len(kept)
        self._tables[table_name] = kept
        return deleted

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[StorageTransaction]:
        if self._in_tx.get():
            msg = "Nested transactions are not supported"
            raise RuntimeError(msg)
        token = self._in_tx.set(True)
        try:
            async with self._lock:
                snap_tables = copy.deepcopy(self._tables)
                snap_counters = dict(self._counters)
                tx = _InMemoryTransaction(self)
                try:
                    yield tx
                except BaseException:
                    self._tables = snap_tables
                    self._counters = snap_counters
                    raise
        finally:
            self._in_tx.reset(token)

    async def insert_row(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        async with self._lock:
            return self._insert_row_unlocked(table_name, values)

    async def select_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        descending: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            return self._select_rows_unlocked(
                table_name,
                where=where,
                order_by=order_by,
                descending=descending,
                limit=limit,
            )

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
        async with self._lock:
            return self._update_rows_unlocked(table_name, where=where, values=values)

    async def delete_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        async with self._lock:
            return self._delete_rows_unlocked(table_name, where=where)

    async def count_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        rows = await self.select_rows(table_name, where=where)
        return len(rows)


class _SqlTransaction:
    """SQLAlchemy 2.0 Core transactional view bound to a single `AsyncConnection`."""

    in_transaction: Literal[True] = True

    def __init__(self, backend: SqlBackend, conn: AsyncConnection) -> None:
        self._backend = backend
        self._conn = conn

    async def insert_row(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return await self._backend._insert_row_on_conn(self._conn, table_name, values)

    async def select_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        descending: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        return await self._backend._select_rows_on_conn(
            self._conn,
            table_name,
            where=where,
            order_by=order_by,
            descending=descending,
            limit=limit,
        )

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
        return await self._backend._update_rows_on_conn(
            self._conn, table_name, where=where, values=values
        )

    async def delete_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        return await self._backend._delete_rows_on_conn(self._conn, table_name, where=where)

    async def count_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        return await self._backend._count_rows_on_conn(self._conn, table_name, where=where)


class SqlBackend:
    """SQLAlchemy 2.0 Core async persistence backend (`AsyncEngine` + `AsyncConnection`)."""

    def __init__(
        self, metadata: MetaData, database_url: str = "sqlite+aiosqlite:///:memory:"
    ) -> None:
        self._metadata = metadata
        self._database_url = self._normalize_async_url(database_url)
        connect_args: dict[str, Any] = (
            {"timeout": 30.0} if self._database_url.startswith("sqlite") else {}
        )
        self._engine: AsyncEngine = create_async_engine(
            self._database_url, future=True, connect_args=connect_args
        )
        if self._database_url.startswith("sqlite"):
            self._configure_sqlite_engine()
        self._tx_lock = asyncio.Lock()
        self._in_tx: contextvars.ContextVar[bool] = contextvars.ContextVar(
            f"sql_tx_{id(self)}", default=False
        )

    def _configure_sqlite_engine(self) -> None:
        is_file_db = ":memory:" not in self._database_url

        @event.listens_for(self._engine.sync_engine, "connect")
        def _do_connect(dbapi_connection: Any, _connection_record: Any) -> None:
            dbapi_connection.isolation_level = None
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA busy_timeout = 30000")
            if is_file_db:
                cursor.execute("PRAGMA journal_mode = WAL")
            cursor.close()

        @event.listens_for(self._engine.sync_engine, "begin")
        def _do_begin(conn: Any) -> None:
            conn.exec_driver_sql("BEGIN IMMEDIATE")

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
        if self._database_url.startswith("sqlite"):
            url_obj = make_url(self._database_url)
            if url_obj.database and url_obj.database != ":memory:":
                Path(url_obj.database).parent.mkdir(parents=True, exist_ok=True)
        async with self._tx_lock, self._engine.begin() as conn:
            await conn.run_sync(self._metadata.create_all)

    async def close(self) -> None:
        await self._engine.dispose()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[StorageTransaction]:
        if self._in_tx.get():
            msg = "Nested transactions are not supported"
            raise RuntimeError(msg)
        token = self._in_tx.set(True)
        try:
            async with self._tx_lock, self._engine.begin() as conn:
                yield _SqlTransaction(self, conn)
        finally:
            self._in_tx.reset(token)

    async def _insert_row_on_conn(
        self,
        conn: AsyncConnection,
        table_name: str,
        values: Mapping[str, Any],
    ) -> dict[str, Any]:
        table = self._get_table(table_name)
        payload = {col.name: values[col.name] for col in table.columns if col.name in values}
        try:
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
            rows = await self._select_rows_on_conn(conn, table_name, where=where_pk, limit=1)
            if rows:
                return rows[0]
        return dict(payload)

    async def _select_rows_on_conn(
        self,
        conn: AsyncConnection,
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
        result = await conn.execute(stmt)
        return [dict(row._mapping) for row in result.fetchall()]

    async def _update_rows_on_conn(
        self,
        conn: AsyncConnection,
        table_name: str,
        *,
        where: Mapping[str, Any],
        values: Mapping[str, Any],
    ) -> int:
        table = self._get_table(table_name)
        clauses = self._where_clauses(table, where)
        for k in values:
            if k not in table.c:
                raise KeyError(k)
        if not values:
            return await self._count_rows_on_conn(conn, table_name, where=where)
        stmt = update(table)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        stmt = stmt.values(**dict(values))
        try:
            result = await conn.execute(stmt)
        except Exception as exc:
            msg = f"Update on {table_name} failed: {exc}"
            raise ValueError(msg) from exc
        return int(result.rowcount or 0)

    async def _delete_rows_on_conn(
        self,
        conn: AsyncConnection,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        table = self._get_table(table_name)
        clauses = self._where_clauses(table, where)
        stmt = delete(table)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        result = await conn.execute(stmt)
        return int(result.rowcount or 0)

    async def _count_rows_on_conn(
        self,
        conn: AsyncConnection,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        table = self._get_table(table_name)
        stmt = select(func.count()).select_from(table)
        clauses = self._where_clauses(table, where)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        result = await conn.execute(stmt)
        scalar = result.scalar()
        return int(scalar or 0)

    async def insert_row(self, table_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        async with self._tx_lock, self._engine.begin() as conn:
            return await self._insert_row_on_conn(conn, table_name, values)

    async def select_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        descending: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        async with self._engine.connect() as conn:
            return await self._select_rows_on_conn(
                conn,
                table_name,
                where=where,
                order_by=order_by,
                descending=descending,
                limit=limit,
            )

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
        async with self._tx_lock, self._engine.begin() as conn:
            return await self._update_rows_on_conn(conn, table_name, where=where, values=values)

    async def delete_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any],
    ) -> int:
        async with self._tx_lock, self._engine.begin() as conn:
            return await self._delete_rows_on_conn(conn, table_name, where=where)

    async def count_rows(
        self,
        table_name: str,
        *,
        where: Mapping[str, Any] | None = None,
    ) -> int:
        async with self._engine.connect() as conn:
            return await self._count_rows_on_conn(conn, table_name, where=where)
