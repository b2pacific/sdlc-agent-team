from __future__ import annotations

import logging
import queue
import sqlite3
from contextlib import contextmanager

logger = logging.getLogger(__name__)


class PoolTimeout(RuntimeError):
    """Raised when acquire() cannot get a connection within the timeout."""


class ConnectionPool:
    """
    Fixed-size pool of SQLite connections.

    All connections are created eagerly at construction time and configured
    identically:
        PRAGMA journal_mode = WAL
        PRAGMA foreign_keys = ON
        PRAGMA busy_timeout = 10000  (10 s before raising OperationalError)
        isolation_level = None       (autocommit; callers manage transactions)

    Thread safety is provided by queue.Queue — no additional locking needed.
    Connections are returned to the pool after use, never closed while the
    pool is alive.
    """

    def __init__(
        self,
        db_path: str,
        pool_size: int = 8,
        acquire_timeout: float = 30.0,
    ) -> None:
        if pool_size < 1:
            raise ValueError(f"pool_size must be >= 1, got {pool_size}")
        self._db_path = db_path
        self._pool_size = pool_size
        self._acquire_timeout = acquire_timeout
        self._free: queue.Queue[sqlite3.Connection] = queue.Queue(maxsize=pool_size)
        self._all_conns: list[sqlite3.Connection] = []

        for _ in range(pool_size):
            conn = self._make_connection()
            self._all_conns.append(conn)
            self._free.put_nowait(conn)

        logger.info("ConnectionPool: %d connections to %s", pool_size, db_path)

    # ------------------------------------------------------------------
    # Public context managers
    # ------------------------------------------------------------------

    @contextmanager
    def acquire(self):
        """Check out a connection, yield it, then return it to the pool."""
        conn = self._checkout()
        try:
            yield conn
        finally:
            self._checkin(conn)

    @contextmanager
    def transact(self):
        """
        Check out a connection, begin an IMMEDIATE transaction, yield the
        connection, then COMMIT on clean exit or ROLLBACK on any exception.

        BEGIN IMMEDIATE acquires a RESERVED lock right away, preventing the
        "busy on upgrade" problem that occurs with DEFERRED when a second
        writer tries to promote its lock.

        Not reentrant — callers must not nest transact() calls.
        """
        conn = self._checkout()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            self._checkin(conn)

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    @property
    def free_count(self) -> int:
        """Approximate number of connections currently available."""
        return self._free.qsize()

    def close_all(self) -> None:
        """Close every connection. Call only at process shutdown."""
        for conn in self._all_conns:
            try:
                conn.close()
            except Exception:
                pass
        self._all_conns.clear()
        logger.info("ConnectionPool closed all connections to %s", self._db_path)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _make_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._db_path,
            check_same_thread=False,
            isolation_level=None,   # autocommit; we control transactions explicitly
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _checkout(self) -> sqlite3.Connection:
        try:
            return self._free.get(timeout=self._acquire_timeout)
        except queue.Empty:
            raise PoolTimeout(
                f"No DB connection available within {self._acquire_timeout}s "
                f"(pool_size={self._pool_size})"
            )

    def _checkin(self, conn: sqlite3.Connection) -> None:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conn = self._make_connection()
        self._free.put_nowait(conn)
