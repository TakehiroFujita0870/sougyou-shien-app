"""Shared bounded Postgres transaction handling for the private Worker."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from pg8000 import dbapi


OWNER_ID = "owner-mvp"
CONNECT_TIMEOUT_SECONDS = 10
STATEMENT_TIMEOUT = "5000ms"
_DB_LOCK = asyncio.Lock()
dbapi.paramstyle = "pyformat"


class DatabaseUnavailable(RuntimeError):
    """A safe connection or commit failure without driver details."""


@asynccontextmanager
async def cursor_transaction(env: Any, *, write: bool = False) -> AsyncIterator[Any]:
    """Yield one cursor in a bounded owner transaction and commit only on success."""
    async with _DB_LOCK:
        connection = None
        cursor = None
        try:
            try:
                binding = getattr(env, "HYPERDRIVE_WRITE" if write else "HYPERDRIVE", None)
                values = tuple(getattr(binding, key, None) for key in ("host", "port", "user", "password", "database"))
                if binding is None or any(value is None for value in values):
                    raise DatabaseUnavailable()
                host, port, user, password, database = values
                connection = dbapi.connect(
                    host=host,
                    port=int(port),
                    user=user,
                    password=password,
                    database=database,
                    timeout=CONNECT_TIMEOUT_SECONDS,
                )
                cursor = connection.cursor()
                access = "READ WRITE" if write else "READ ONLY"
                isolation = "READ COMMITTED" if write else "REPEATABLE READ"
                cursor.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation} {access}")
                cursor.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
            except Exception:
                try:
                    if connection is not None:
                        connection.rollback()
                except Exception:
                    pass
                raise DatabaseUnavailable() from None

            try:
                yield cursor
            except BaseException:
                try:
                    connection.rollback()
                except Exception:
                    pass
                raise
            try:
                connection.commit()
            except Exception:
                try:
                    connection.rollback()
                except Exception:
                    pass
                raise DatabaseUnavailable() from None
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
