"""Shared thread-safe Neon/PostgreSQL connection pool across HTTP request threads."""

from contextlib import contextmanager
import logging
from queue import Empty, Full, LifoQueue
from threading import Lock
import time

try:
    import psycopg
except ImportError:
    psycopg = None

from config import DATABASE_TIMEOUT_SECONDS

LOGGER = logging.getLogger(__name__)


class PostgresConnectionPool:
    """Thread-safe bounded pool of reusable psycopg connections per database URL."""

    def __init__(self, database_url: str, max_size: int = 8, max_idle_age_seconds: float = 240.0):
        self.database_url = database_url
        self.max_size = max(1, int(max_size))
        self.max_idle_age_seconds = max_idle_age_seconds
        self._idle: LifoQueue[tuple[object, float]] = LifoQueue(maxsize=self.max_size)

    def _open_conn(self):
        if psycopg is None:
            raise RuntimeError("psycopg is not installed")
        return psycopg.connect(
            self.database_url,
            connect_timeout=DATABASE_TIMEOUT_SECONDS,
            autocommit=True,
        )

    @staticmethod
    def _close_quietly(conn) -> None:
        if conn is None:
            return
        try:
            conn.close()
        except Exception:
            pass

    @staticmethod
    def _is_usable(conn, returned_at: float, max_idle_age_seconds: float) -> bool:
        if conn is None:
            return False
        if getattr(conn, "closed", False) or getattr(conn, "broken", False):
            return False
        return (time.monotonic() - returned_at) < max_idle_age_seconds

    def acquire(self):
        """Borrow an existing warm connection or open a new one."""
        while True:
            try:
                conn, returned_at = self._idle.get_nowait()
            except Empty:
                return self._open_conn()
            if self._is_usable(conn, returned_at, self.max_idle_age_seconds):
                return conn
            self._close_quietly(conn)

    def release(self, conn) -> None:
        """Return a healthy connection back to the pool, or close it if full/broken."""
        if conn is None:
            return
        if getattr(conn, "closed", False) or getattr(conn, "broken", False):
            self._close_quietly(conn)
            return
        try:
            # Ensure autocommit is clean before returning connection to another thread.
            if not getattr(conn, "autocommit", True):
                conn.autocommit = True
            self._idle.put_nowait((conn, time.monotonic()))
        except Full:
            self._close_quietly(conn)

    @contextmanager
    def connection(self):
        conn = self.acquire()
        discard = False
        try:
            yield conn
        except Exception as error:
            if psycopg is not None and isinstance(error, psycopg.OperationalError):
                discard = True
            raise
        finally:
            if discard:
                self._close_quietly(conn)
            else:
                self.release(conn)

    def run_with_conn(self, operation):
        """Execute operation(conn) using a pooled connection with one reconnect retry."""
        last_error = None
        for attempt in range(2):
            try:
                with self.connection() as conn:
                    return operation(conn)
            except Exception as error:
                if psycopg is not None and isinstance(error, psycopg.OperationalError):
                    last_error = error
                    if attempt == 0:
                        continue
                raise
        raise last_error  # pragma: no cover

    def warm(self) -> bool:
        """Pre-establish one warm TLS/TCP connection in the pool."""
        try:
            conn = self.acquire()
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            self.release(conn)
            return True
        except Exception as error:
            LOGGER.debug("Postgres pool warmup skipped: %s", error)
            return False


_POOLS_LOCK = Lock()
_POOLS: dict[str, PostgresConnectionPool] = {}


def get_postgres_pool(database_url: str, max_size: int = 8) -> PostgresConnectionPool:
    """Return the process-wide connection pool for the given database URL."""
    with _POOLS_LOCK:
        pool = _POOLS.get(database_url)
        if pool is None:
            pool = PostgresConnectionPool(database_url, max_size=max_size)
            _POOLS[database_url] = pool
        return pool
