# ruff: noqa: F401,F821
import pytest
from threading import Thread

from envoxy.postgresql.client import Client, SemaphoreThreadedConnectionPool
from envoxy.db.exceptions import DatabaseException


class DummyCursor:
    def __init__(self):
        self._closed = False
        self._data = [{"id": 1}]
        self.rowcount = 1
        self.last_query = None
        self.last_params = None

    def execute(self, *args, **kwargs):
        if args and args[0] == "SELECT 1":
            return
        if "RAISE_ERROR" in str(args[0]):
            raise Exception("cursor execution error")

        # Simulate RETURNING behavior
        # store last executed (for tests)
        try:
            self.last_query = args[0]
            self.last_params = kwargs.get("params") or (
                args[1] if len(args) > 1 else None
            )
        except Exception:
            pass

        if isinstance(args[0], str) and "RETURNING" in args[0].upper():
            # set rowcount and data for fetchone/fetchall
            self.rowcount = 1
            self._data = [{"id": 123}]

    def fetchall(self):
        return self._data

    def fetchone(self):
        if not self._data:
            return None
        # return tuple of values
        return tuple(self._data[0].values())

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class DummyConn:
    def __init__(self, healthy=True):
        self._healthy = healthy
        self.autocommit = True
        self._cursor = DummyCursor()

    def cursor(self, *args, **kwargs):
        return self._cursor

    def close(self):
        self._healthy = False


class DummyPool:
    def __init__(self, conn):
        self._conn = conn
        self.put_called = False

    def getconn(self, *args, **kwargs):
        return self._conn

    def putconn(self, conn, close=False):
        self.put_called = True
        if close:
            try:
                conn.close()
            except Exception:
                pass


@pytest.fixture
def client_instance(tmp_path, monkeypatch):
    conf = {
        "pg": {
            "host": "localhost",
            "port": 5432,
            "db": "test",
            "user": "u",
            "passwd": "p",
        }
    }

    c = Client(conf)

    # monkeypatch the actual pool with a dummy one
    dummy_conn = DummyConn(healthy=True)
    c._instances["pg"]["conn_pool"] = DummyPool(dummy_conn)

    return c


def test_transaction_rollback_and_autocommit_restored(client_instance):
    c = client_instance

    # make pool return a connection that will raise inside the transaction
    conn = DummyConn(healthy=True)

    c._instances["pg"]["conn_pool"]._conn = conn

    with pytest.raises(Exception):
        with c.transaction("pg"):
            # simulate a query that raises
            raise Exception("boom")

    # After exception, connection should have autocommit restored to True
    assert conn.autocommit is True


def test_release_conn_for_broken_connection(client_instance):
    c = client_instance
    conn = DummyConn(healthy=False)
    pool = DummyPool(conn)
    c._instances["pg"]["conn_pool"] = pool

    # Releasing a broken connection should call putconn with close=True
    c.release_conn("pg", conn)
    assert pool.put_called


def test_insert_is_disabled(client_instance):
    c = client_instance
    with pytest.raises(DatabaseException):
        with c.transaction("pg"):
            c.insert("my_table", {"a": 1, "b": 2}, returning="id")


def test_update_and_delete_returning(client_instance):
    c = client_instance

    conn = DummyConn(healthy=True)
    c._instances["pg"]["conn_pool"]._conn = conn

    try:
        with c.transaction("pg"):
            updated = c.update("my_table", {"a": 2}, {"id": 1}, returning="id")
            assert updated == 123

            deleted = c.delete("my_table", {"id": 1}, returning="id")
            assert deleted == 123
    finally:
        try:
            delattr(c._thread_local_data, "conn")
        except Exception:
            pass


def test_create_table_and_trigger(client_instance):
    c = client_instance

    conn = DummyConn(healthy=True)
    c._instances["pg"]["conn_pool"]._conn = conn

    try:
        with c.transaction("pg"):
            # create table with extra columns
            c.create_table("my_new_table", extra_columns={"name": "VARCHAR(255)"})
            # verify last executed create statement contains id and href
            assert (
                "id" in str(conn._cursor.last_query).lower()
                or "create table" in str(conn._cursor.last_query).lower()
            )
    finally:
        try:
            delattr(c._thread_local_data, "conn")
        except Exception:
            pass


# --- query() returns psycopg2 native temporal types (backward compatible with <=0.6.21)

def _temporal_row():
    from datetime import date, datetime, timezone
    from decimal import Decimal

    return {
        "d": date(2026, 11, 26),
        "ts": datetime(2026, 11, 26, 10, 0, 0, 123000),  # TIMESTAMP (naive)
        "tstz": datetime(2026, 8, 26, 16, 1, 56, 76000, tzinfo=timezone.utc),  # TIMESTAMPTZ
        "amount": Decimal("75.50"),
        "name": "x",
    }


def test_query_keeps_native_date_and_datetime(client_instance):
    from datetime import date, datetime

    from dateutil.relativedelta import relativedelta

    cursor = client_instance._instances["pg"]["conn_pool"]._conn._cursor
    cursor._data = [_temporal_row()]

    rows = client_instance.query("pg", "SELECT d, ts, tstz, amount, name FROM t")

    assert rows == [_temporal_row()]
    row = rows[0]
    assert type(row["d"]) is date
    assert type(row["ts"]) is datetime
    assert type(row["tstz"]) is datetime
    # Callers written for <=0.6.21 rely on date arithmetic and comparisons.
    assert row["d"] + relativedelta(months=1) == date(2026, 12, 26)
    assert row["ts"] < datetime(2026, 12, 1)


def test_query_rows_serialize_to_platform_format():
    import json

    from envoxy.utils.encoders import EnvoxyJsonEncoder, envoxy_json_dumps

    expected = {
        "d": "2026-11-26",
        "ts": "2026-11-26T10:00:00.123+0000",
        "tstz": "2026-08-26T16:01:56.076+0000",
        "amount": 75.5,
        "name": "x",
    }

    assert json.loads(envoxy_json_dumps(_temporal_row())) == expected
    assert json.loads(json.dumps(_temporal_row(), cls=EnvoxyJsonEncoder)) == expected


def test_query_rows_serialize_aware_non_utc_datetime_to_utc():
    import json
    from datetime import datetime, timedelta, timezone

    from envoxy.utils.encoders import envoxy_json_dumps

    lisbon_summer = timezone(timedelta(hours=1))
    row = {"ts": datetime(2026, 8, 26, 17, 1, 56, 76000, tzinfo=lisbon_summer)}

    assert json.loads(envoxy_json_dumps(row)) == {"ts": "2026-08-26T16:01:56.076+0000"}
