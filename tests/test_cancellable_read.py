"""Slow dashboard reads run on a private connection that can be aborted, so
leaving the Summary page doesn't leave the server busy with its queries."""

import sqlite3
import threading
import time

import pytest

_SLOW_SQL = ("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n) "
             "SELECT count(*) FROM n")   # never ends on its own


def test_reader_has_its_own_connection(test_db):
    r = test_db.reader()
    try:
        assert r._con is not test_db._con
        assert r.path == test_db.path
    finally:
        r.close()
    test_db._con.execute("SELECT 1")     # shared connection is still open


def test_interrupt_aborts_running_query(test_db):
    r = test_db.reader()
    threading.Timer(0.2, r.interrupt).start()
    t = time.time()
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        r._con.execute(_SLOW_SQL).fetchone()
    assert time.time() - t < 5
    r.close()
    test_db._con.execute("SELECT 1")     # the shared connection was untouched
