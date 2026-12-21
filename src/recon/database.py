"""Everything that touches the database. All SQL of the tool is here, in tables.sql and in
compare.sql.

This module knows nothing about the rules. To use another database, replace this file and the
two .sql files with ones that have the same functions.

The examples in this file are tests: `pytest` runs every line that starts with >>>.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

TABLES_FILE = Path(__file__).with_name("tables.sql")
COMPARE_FILE = Path(__file__).with_name("compare.sql")

# Other modules catch this name, so they do not have to know that the database is SQLite.
DatabaseError = sqlite3.Error


class LoadProgress(NamedTuple):
    last_line: int  # the last line of the file that is stored
    finished: bool  # the file was loaded to its end


def open_database(path: Path | str) -> sqlite3.Connection:
    """Open the SQLite file and create the tables of tables.sql if they are not there yet.

    >>> db = open_database(":memory:")
    >>> for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY 1"):
    ...     print(row["name"])
    load_progress
    loan_position
    recon_result
    recon_run
    row_to_investigate
    sqlite_sequence
    """
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row  # lets the code write row["loan_id"]
    db.executescript(TABLES_FILE.read_text(encoding="utf-8"))
    return db


# ---------------------------------------------------------------- step 1: loading


def save_chunk(
    db: sqlite3.Connection, source: str, good_rows: list, rows_to_investigate: list, last_line: int
) -> None:
    """Store all rows of one chunk and the number of its last line together, or none of it.

    good_rows: [(line number, row as received, loan), ...]
    rows_to_investigate: [(line number, row as received, loan id or None, reason, compared), ...]
    `with db` is one transaction. If the process dies in the middle, SQLite undoes all of it,
    so the saved line number never points past rows that are not there. And the table's key
    (source, line number) makes it impossible to store the same line twice.
    """
    rows_to_insert = [
        (
            source,
            line_no,
            _row_to_text(row_as_received),
            loan["loan_id"],
            loan["currency"],
            loan["principal"],
            loan["interest_rate"],
            loan["maturity_date"],
            loan["status"],
            loan["fingerprint"],
        )
        for line_no, row_as_received, loan in good_rows
    ]
    with db:
        db.executemany(
            "INSERT INTO loan_position (source, line_no, as_received, loan_id, currency, "
            "principal, interest_rate, maturity_date, status, fingerprint) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows_to_insert,
        )
        db.executemany(
            "INSERT INTO row_to_investigate "
            "(source, line_no, as_received, loan_id, reason, compared) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (source, line_no, _row_to_text(row_as_received), loan_id, reason, compared)
                for line_no, row_as_received, loan_id, reason, compared in rows_to_investigate
            ],
        )
        db.execute(
            "INSERT OR REPLACE INTO load_progress (source, last_line, finished) VALUES (?, ?, 0)",
            (source, last_line),
        )


def get_load_progress(db: sqlite3.Connection, source: str) -> LoadProgress:
    """How far one file is loaded.

    >>> get_load_progress(open_database(":memory:"), "core")
    LoadProgress(last_line=0, finished=False)
    """
    row = db.execute(
        "SELECT last_line, finished FROM load_progress WHERE source = ?", (source,)
    ).fetchone()
    if row is None:
        return LoadProgress(last_line=0, finished=False)
    return LoadProgress(last_line=row["last_line"], finished=bool(row["finished"]))


def is_stored_row(db: sqlite3.Connection, source: str, line_no: int, row: dict) -> bool:
    """Is this row stored under this line number, as a good one or as a bad one?"""
    found = db.execute(
        "SELECT as_received FROM loan_position WHERE source = :source AND line_no = :line_no "
        "UNION ALL "
        "SELECT as_received FROM row_to_investigate WHERE source = :source AND line_no = :line_no",
        {"source": source, "line_no": line_no},
    ).fetchone()
    return found is not None and found["as_received"] == _row_to_text(row)


def _row_to_text(row_as_received: dict) -> str:
    return json.dumps(row_as_received, ensure_ascii=False)


def delete_loaded_rows(db: sqlite3.Connection) -> None:
    """Remove the rows of both files. The results of earlier runs stay."""
    with db:
        db.execute("DELETE FROM loan_position")
        db.execute("DELETE FROM row_to_investigate")
        db.execute("DELETE FROM load_progress")


def mark_fully_loaded(db: sqlite3.Connection, source: str) -> None:
    last_stored_line, _ = get_load_progress(db, source)
    with db:
        db.execute(
            "INSERT OR REPLACE INTO load_progress (source, last_line, finished) VALUES (?, ?, 1)",
            (source, last_stored_line),
        )


def count_rows(db: sqlite3.Connection, source: str) -> int:
    count = db.execute("SELECT COUNT(*) FROM loan_position WHERE source = ?", (source,))
    return count.fetchone()[0]


def count_rejected_rows(db: sqlite3.Connection, source: str) -> int:
    count = db.execute(
        "SELECT COUNT(*) FROM row_to_investigate WHERE source = ? AND compared = 'no'", (source,)
    )
    return count.fetchone()[0]


def iterate_rows_to_investigate(db: sqlite3.Connection) -> Iterator[sqlite3.Row]:
    """(source, line_no, loan_id, reason, compared), in the order of the files."""
    return db.execute(
        "SELECT source, line_no, loan_id, reason, compared FROM row_to_investigate "
        "ORDER BY source, line_no"
    )


# ---------------------------------------------------------------- step 2: comparing


def iterate_rows_sorted_by_loan_id(db: sqlite3.Connection) -> Iterator[sqlite3.Row]:
    """Hand over the rows of both systems, one at a time, sorted by loan id.

    Sorted, all rows of one loan arrive next to each other, wherever they were in the files.
    The index on loan_position already has this order, so nothing is sorted in memory.

    A loan with a row that could not be read is left out: without that row it would look missing.
    """
    return db.execute(
        "SELECT * FROM loan_position "
        "WHERE loan_id NOT IN (SELECT loan_id FROM row_to_investigate "
        "WHERE compared = 'no' AND loan_id IS NOT NULL) "
        "ORDER BY loan_id, source, line_no"
    )


def save_run(db: sqlite3.Connection, results: Iterable[tuple]) -> int:
    """Store a new run with all its results in one transaction. Return the run id.

    results: (loan_id, status, mismatched_fields, core_fingerprint, ledger_fingerprint), ...
    They are taken one at a time, so they do not have to fit in memory.
    """
    with db:
        run_id = _insert_run(db)
        db.executemany(
            "INSERT INTO recon_result (run_id, loan_id, status, mismatched_fields, "
            "core_fingerprint, ledger_fingerprint) VALUES (?, ?, ?, ?, ?, ?)",
            ((run_id, *result) for result in results),
        )
    return run_id


def save_run_decided_in_sql(db: sqlite3.Connection) -> int:
    """Store a new run whose results are decided by the one statement in compare.sql."""
    with db:
        run_id = _insert_run(db)
        db.execute(COMPARE_FILE.read_text(encoding="utf-8"), {"run_id": run_id})
    return run_id


def _insert_run(db: sqlite3.Connection) -> int:
    created_at = datetime.now(UTC).isoformat(timespec="seconds")
    return db.execute(
        "INSERT INTO recon_run (created_at, rejected_rows) "
        "SELECT ?, COUNT(*) FROM row_to_investigate WHERE compared = 'no'",
        (created_at,),
    ).lastrowid


def iterate_results(db: sqlite3.Connection, run_id: int) -> Iterator[sqlite3.Row]:
    """(loan_id, status, mismatched_fields) of one run, sorted by loan id."""
    return db.execute(
        "SELECT loan_id, status, mismatched_fields FROM recon_result "
        "WHERE run_id = ? ORDER BY loan_id",
        (run_id,),
    )


def count_results_per_status(db: sqlite3.Connection, run_id: int) -> dict[str, int]:
    """{'MATCH': 8, 'MISMATCH': 3, ...}. A status without any loan is not in it."""
    rows = db.execute(
        "SELECT status, COUNT(*) FROM recon_result WHERE run_id = ? GROUP BY status", (run_id,)
    )
    return dict(rows.fetchall())


# ---------------------------------------------------------------- reading only (optional/)


def open_database_for_reading(path: Path) -> sqlite3.Connection:
    """Open the SQLite file so that nothing can be written through this connection."""
    db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def get_run(db: sqlite3.Connection, run_id: int | None = None) -> dict | None:
    """{'run_id': 2, 'created_at': '2026-12-21T09:00:00+00:00', 'rejected_rows': 0}, or None.

    Without a run_id: the latest run.
    """
    if run_id is None:
        row = db.execute("SELECT * FROM recon_run ORDER BY run_id DESC LIMIT 1").fetchone()
    else:
        row = db.execute("SELECT * FROM recon_run WHERE run_id = ?", (run_id,)).fetchone()
    return None if row is None else dict(row)


def list_results(
    db: sqlite3.Connection,
    run_id: int,
    status: str | None = None,
    after_loan_id: str = "",
    limit: int = 1000,
) -> list[dict]:
    """The results of one run as a list of dicts, sorted by loan id, at most `limit` of them.

    status: only results with this status. after_loan_id: only loans behind this one, which
    is how the next page is asked for.
    """
    rows = db.execute(
        "SELECT loan_id, status, mismatched_fields, core_fingerprint, ledger_fingerprint "
        "FROM recon_result "
        "WHERE run_id = ? AND loan_id > ? AND (? IS NULL OR status = ?) "
        "ORDER BY loan_id LIMIT ?",
        (run_id, after_loan_id, status, status, limit),
    )
    return [dict(row) for row in rows]
