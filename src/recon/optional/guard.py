"""The guard for SQL that a language model wrote: it may read our tables and nothing else.

############################################################################
#  WARNING: THIS IS A TOY. DO NOT USE IT IN PRODUCTION.                    #
#  IT WAS WRITTEN FOR AN EXERCISE AND HAS HAD NO SECURITY REVIEW.          #
#  BEFORE REAL USE: BUILD IT PROPERLY AND HAVE ITS SECURITY TESTED.        #
############################################################################

Known risks:
- IT IS HOME-MADE. The list of attacks it was tried against is the one in the tests, no more.
- IT DEPENDS ON SQLITE REPORTING EVERYTHING. Before version 3.54 SQLite did not
  (CVE-2026-119377); that case is refused below. There may be others.
- IT SHOWS PERSONAL DATA. loan_position and row_to_investigate hold the rows as received, with
  customer names, and anyone who can ask a question can read all of them.
- IT LIMITS TIME AND ROWS, NOT MEMORY. One statement can still build a very large value.
- IT DOES NOT KNOW WHO IS ASKING. There is no login and no record of questions and statements.
- IT DOES NOT CHECK THE ANSWER. Harmless SQL can still answer the wrong question.

What production needs instead: a database user that can only read a few views, limits set in
the database, a maintained library for checking SQL, a log, and a security review.

The guard does not read the SQL text itself. It asks SQLite: SQLite prepares the statement
without running it and reports every table it would read, every function it would call and
every other action. Anything that is not on the lists below is refused.

This file belongs to the database side: it knows SQLite. With another database it would be
replaced together with database.py.

The examples in this file are tests: `pytest` runs every line that starts with >>>.
"""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

from recon import ReconError, database

MAX_ROWS = 100
MAX_SECONDS = 5
ALLOWED_TABLES = {"recon_result", "recon_run", "loan_position", "row_to_investigate"}
ALLOWED_FUNCTIONS = {
    "count", "sum", "total", "min", "max", "avg", "round", "abs", "coalesce", "ifnull", "nullif",
    "upper", "lower", "length", "substr", "trim", "replace", "instr", "like", "glob",
    "group_concat", "date", "strftime", "json_extract",
}  # fmt: skip


class UnsafeSqlError(ReconError):
    """The statement was refused. The message says why."""


def validate_sql(sql: str) -> str:
    """Return SQL that is safe to run and gives at most 100 rows, or raise UnsafeSqlError.

    The five cases of the brief:

    >>> print(validate_sql("SELECT * FROM recon_result WHERE status = 'MISMATCH'"))
    SELECT * FROM (
    SELECT * FROM recon_result WHERE status = 'MISMATCH'
    ) LIMIT 100
    >>> validate_sql("SELECT * FROM recon_result; DROP TABLE recon_result")
    Traceback (most recent call last):
        ...
    recon.optional.guard.UnsafeSqlError: exactly one statement is allowed
    >>> validate_sql("SELECT * FROM recon_result WHERE status = 'DELETE'").endswith("LIMIT 100")
    True
    >>> validate_sql("DELETE FROM recon_result")
    Traceback (most recent call last):
        ...
    recon.optional.guard.UnsafeSqlError: only reading is allowed
    >>> validate_sql("SELECT * FROM recon_result LIMIT 100000").endswith(") LIMIT 100")
    True

    And some more:

    >>> validate_sql("SELECT * FROM sqlite_master")
    Traceback (most recent call last):
        ...
    recon.optional.guard.UnsafeSqlError: table not allowed: sqlite_master
    >>> validate_sql("WITH t AS (DELETE FROM recon_result RETURNING *) SELECT * FROM t")
    Traceback (most recent call last):
        ...
    recon.optional.guard.UnsafeSqlError: not valid SQL for this database
    >>> validate_sql("SELECT load_extension('x')")
    Traceback (most recent call last):
        ...
    recon.optional.guard.UnsafeSqlError: function not allowed: load_extension
    >>> validate_sql("WITH m AS (SELECT * FROM recon_result) SELECT * FROM m").startswith("SELECT")
    True
    """
    one_statement = sql.strip().removesuffix(";").strip()
    # SQLite before 3.54 does not report every table of a RIGHT or FULL JOIN (CVE-2026-119377).
    # The words are refused anywhere, also inside a text: too strict, but simple and safe.
    if sqlite3.sqlite_version_info < (3, 54) and re.search(r"\b(right|full)\b", sql.lower()):
        raise UnsafeSqlError("RIGHT and FULL JOIN are not allowed with this version of SQLite")
    # The statement becomes a sub-query of a SELECT with the limit. A statement that has its own
    # LIMIT 100000 keeps it, but no more than 100 rows come out. The line breaks keep a "--"
    # comment at the end of the statement from swallowing the limit.
    limited_sql = f"SELECT * FROM (\n{one_statement}\n) LIMIT {MAX_ROWS}"

    empty_database = database.open_database(":memory:")  # same tables, no data
    try:
        # First the statement as it was written, for a clear message. Then the limited form,
        # which is what will run.
        for sql_to_check in (one_statement, limited_sql):
            ask_sqlite_what_the_statement_would_do(empty_database, sql_to_check)
    finally:
        empty_database.close()
    return limited_sql


def ask_sqlite_what_the_statement_would_do(db: sqlite3.Connection, sql: str) -> None:
    """Let SQLite prepare the statement without running it. Raise UnsafeSqlError if it is refused.

    EXPLAIN makes SQLite prepare the statement only. While it prepares, it calls
    allow_only_reading_our_tables for every single thing the statement would do.
    """
    refusals = []
    db.set_authorizer(lambda *action: allow_only_reading_our_tables(refusals, *action))
    try:
        db.execute("EXPLAIN " + sql)
    except (sqlite3.Error, sqlite3.Warning) as error:  # Warning: Python 3.11, two statements
        if refusals:
            raise UnsafeSqlError(refusals[0]) from None
        if "one statement" in str(error):
            raise UnsafeSqlError("exactly one statement is allowed") from None
        raise UnsafeSqlError("not valid SQL for this database") from None
    finally:
        db.set_authorizer(None)


def allow_only_reading_our_tables(refusals: list, action, name_1, name_2, *_) -> int:
    """SQLite calls this for every action of a statement. Return "go on" or "refuse".

    For reading a column, name_1 is the table. For calling a function, name_2 is the function.
    Everything else (delete, insert, pragma, attach, a recursive query, ...) is refused.
    """
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        if name_1 in ALLOWED_TABLES:
            return sqlite3.SQLITE_OK
        refusals.append(f"table not allowed: {name_1}")
    elif action == sqlite3.SQLITE_FUNCTION:
        if name_2 in ALLOWED_FUNCTIONS:
            return sqlite3.SQLITE_OK
        refusals.append(f"function not allowed: {name_2}")
    else:
        refusals.append("only reading is allowed")
    return sqlite3.SQLITE_DENY


def run_select(database_file: Path, sql: str) -> tuple[str, list[str], list[tuple]]:
    """Check the statement, then run it. Return (the SQL that ran, column names, rows).

    Three things protect the database, each on its own:
    - validate_sql refuses the statement before anything runs;
    - the connection is opened for reading only;
    - the same check stays switched on while the statement runs.
    A statement that runs longer than MAX_SECONDS is stopped.
    """
    checked_sql = validate_sql(sql)
    db = database.open_database_for_reading(database_file)
    try:
        refusals = []
        db.set_authorizer(lambda *action: allow_only_reading_our_tables(refusals, *action))
        stop_at = time.monotonic() + MAX_SECONDS
        db.set_progress_handler(lambda: time.monotonic() > stop_at, 10_000)
        try:
            cursor = db.execute(checked_sql)
            rows = [tuple(row) for row in cursor.fetchall()]
        except sqlite3.Error as error:
            raise UnsafeSqlError(f"the statement was stopped: {error}") from None
        return checked_sql, [column[0] for column in cursor.description], rows
    finally:
        db.close()
