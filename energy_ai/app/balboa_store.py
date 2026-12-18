"""Read singleton records without acquiring a write lock in normal polling."""
from contextlib import closing
import sqlite3

from .db import connect_db


def read_singleton(select, initialize):
    def read():
        with closing(connect_db(timeout=2)) as db:
            return db.execute(select).fetchone()

    try:
        row = read()
    except sqlite3.OperationalError as exc:
        # A busy database is not a missing table: do not attempt a write.
        if "no such table:" not in str(exc).lower():
            raise
        row = None
    if row is None:
        initialize()
        row = read()
    if row is None:
        raise RuntimeError("Balboa singleton initialization did not produce a row")
    return row
