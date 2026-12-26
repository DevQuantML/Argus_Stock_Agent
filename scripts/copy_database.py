#!/usr/bin/env python
"""
copy_database.py — copy everything ARGUS stores from one Postgres to another.

For moving to another host. docs/DATABASE.md has the whole move, step by step.

    export OLD_DATABASE_URL=...      # where the data is now
    export NEW_DATABASE_URL=...      # an empty database
    python scripts/copy_database.py

The old database is only read. The new one must be empty. Everything is written
in one transaction and compared with the original before it is kept, so a copy
that fails, or differs in a single value, leaves nothing behind.

Exit: 0 copied and compared, 1 nothing was copied
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg2  # noqa: E402
from psycopg2 import sql  # noqa: E402

import accounts  # noqa: E402
import store_postgres  # noqa: E402


class Refused(Exception):
    """Nothing was copied, and the message says why."""


def connect(name: str):
    url = os.getenv(name)
    if not url:
        raise Refused(f"{name} is not set.")
    try:
        conn = psycopg2.connect(url, connect_timeout=15)
    except psycopg2.ProgrammingError:       # its message quotes the password
        raise Refused(f"{name} is not a valid address. It should start with postgresql:// "
                      "and have no quotes inside it.") from None
    except psycopg2.Error as exc:
        raise Refused(f"could not open the database in {name}: {exc}") from None
    conn.set_client_encoding("UTF8")
    return conn


def tables(cur) -> dict[str, list[str]]:
    """{table: its columns, in order}"""
    cur.execute("SELECT c.table_name, c.column_name FROM information_schema.columns c "
                "JOIN information_schema.tables t USING (table_schema, table_name) "
                "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
                "ORDER BY c.table_name, c.ordinal_position")
    found: dict[str, list[str]] = {}
    for table, column in cur.fetchall():
        found.setdefault(table, []).append(column)
    return found


def fingerprint(cur, table: str, columns: list[str]) -> tuple[int, str]:
    """(rows, a checksum of every value in them), whatever order they are in."""
    cur.execute(sql.SQL(
        "SELECT count(*), md5(coalesce(string_agg(h, '' ORDER BY h COLLATE \"C\"), '')) "
        "FROM (SELECT md5(ROW({})::text) AS h FROM {}) hashed"
    ).format(sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(table)))
    return cur.fetchone()


def copy_rows(old, new, table: str, columns: list[str]) -> None:
    target = sql.SQL("{} ({})").format(
        sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns)))
    with tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024) as rows:
        old.copy_expert(sql.SQL("COPY {} TO STDOUT").format(target), rows)
        rows.seek(0)
        new.copy_expert(sql.SQL("COPY {} FROM STDIN").format(target), rows)


def copy_counters(old, new, table: str, columns: list[str]) -> None:
    """Carry on numbering where the old database stopped, not after the highest
    id still there: a deleted guest key's number must not be given out again."""
    for column in columns:
        counters = []
        for cur in (old, new):
            cur.execute("SELECT pg_get_serial_sequence(quote_ident(%s), %s)", (table, column))
            counters.append(cur.fetchone()[0])
        if all(counters):
            old.execute(f"SELECT last_value, is_called FROM {counters[0]}")
            new.execute("SELECT setval(%s, %s, %s)", (counters[1], *old.fetchone()))


def copy(old, new) -> int:
    source = tables(old)
    if "positions" not in source:
        raise Refused("the database in OLD_DATABASE_URL has no ARGUS data in it.")

    for table, columns in tables(new).items():
        if fingerprint(new, table, columns)[0]:
            raise Refused(f"the database in NEW_DATABASE_URL is not empty: {table} has rows. "
                          "Make a new, empty one and use its address.")

    new.execute(store_postgres._SCHEMA + accounts.SCHEMA)
    known = tables(new)
    for table, columns in source.items():
        extra = set(columns) - set(known.get(table, []))
        if extra:
            raise Refused(f"the old database has something this version of ARGUS does not know: "
                          f"{table} ({', '.join(sorted(extra))}).")

    total = 0
    for table in sorted(source, key=lambda t: (t != "users", t)):   # others refer to users
        columns = source[table]
        copy_rows(old, new, table, columns)
        copy_counters(old, new, table, columns)
        wanted, got = fingerprint(old, table, columns), fingerprint(new, table, columns)
        if wanted != got:
            raise Refused(f"the copy of {table} does not match the original "
                          f"({wanted[0]} rows there, {got[0]} here).")
        print(f"  {table:<20} {got[0]:>6} rows, identical")
        total += got[0]
    return total


def main() -> int:
    old = new = None
    try:
        old, new = connect("OLD_DATABASE_URL"), connect("NEW_DATABASE_URL")
        # One frozen view of the old data for the whole copy, and no way to write to it.
        old.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with old.cursor() as reading, new.cursor() as writing:
            total = copy(reading, writing)
        new.commit()
    except (Refused, psycopg2.Error) as exc:
        print(f"\nNothing was copied: {str(exc).strip()}", file=sys.stderr)
        return 1
    finally:
        for conn in (old, new):
            if conn is not None:
                conn.close()        # discards whatever was not committed
    print(f"\nDone. {total} rows copied, and every table matches the original.")
    print("The old database was not changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
