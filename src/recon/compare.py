"""Step 2: compare the two systems and give every loan exactly one status.

This file holds the logic: the rule that decides the status. It works on what step 1 stored;
the rows come from database.py, and results.csv is written by files.py.

The examples in this file are tests: `pytest` runs every line that starts with >>>.
"""

from __future__ import annotations

import itertools
import logging
from collections.abc import Iterable, Iterator
from pathlib import Path

from recon import COMPARED_FIELDS, SOURCES, ReconError, database, files

log = logging.getLogger("recon")

STATUSES = ("MATCH", "MISMATCH", "MISSING_IN_LEDGER", "MISSING_IN_CORE", "DUPLICATE")


def decide_status(core_rows: list, ledger_rows: list) -> tuple[str, list[str]]:
    """Return the status of one loan and the fields that differ.

    core_rows and ledger_rows are the rows this loan has in each system. The rules are checked
    in this order and the first one that fits wins:

    1. several rows in one system  -> DUPLICATE, even if the other system has no row
    2. no row in the ledger        -> MISSING_IN_LEDGER
    3. no row in core              -> MISSING_IN_CORE
    4. fingerprints are equal      -> MATCH
    5. otherwise                   -> MISMATCH, with the fields that differ

    >>> core = {"currency": "SEK", "principal": "300000.00", "interest_rate": "4.5000",
    ...         "maturity_date": "2029-09-09", "status": "ACTIVE", "fingerprint": "aaa"}
    >>> same = dict(core)
    >>> other_amount = core | {"principal": "310000.00", "fingerprint": "bbb"}
    >>> no_rate = core | {"interest_rate": None, "fingerprint": "ccc"}

    >>> decide_status([core], [same])
    ('MATCH', [])
    >>> decide_status([core], [other_amount])
    ('MISMATCH', ['principal'])
    >>> decide_status([core], [])
    ('MISSING_IN_LEDGER', [])
    >>> decide_status([], [same])
    ('MISSING_IN_CORE', [])

    A value missing on both sides is equal; missing on one side is a difference:

    >>> decide_status([no_rate], [dict(no_rate)])
    ('MATCH', [])
    >>> decide_status([core], [no_rate])
    ('MISMATCH', ['interest_rate'])

    A duplicate is never compared, even if one of its rows would match (LN-0007): there is
    no way to know which row is the right one.

    >>> decide_status([core], [same, other_amount])
    ('DUPLICATE', [])
    >>> decide_status([core, same], [])
    ('DUPLICATE', [])
    """
    if len(core_rows) > 1 or len(ledger_rows) > 1:
        return "DUPLICATE", []
    if len(ledger_rows) == 0:
        return "MISSING_IN_LEDGER", []
    if len(core_rows) == 0:
        return "MISSING_IN_CORE", []

    core, ledger = core_rows[0], ledger_rows[0]
    if core["fingerprint"] == ledger["fingerprint"]:
        return "MATCH", []
    # Two missing values are both None and count as equal; None against a value differs.
    return "MISMATCH", [name for name in COMPARED_FIELDS if core[name] != ledger[name]]


def decide_all_loans(rows_sorted_by_loan_id: Iterable) -> Iterator[tuple]:
    """Go through the loans one by one, ask decide_status, hand over one result per loan.

    The rows must be sorted by loan id, so that all rows of one loan are next to each other.
    Only the rows of one loan are in memory at a time.
    A result is (loan_id, status, mismatched_fields, core_fingerprint, ledger_fingerprint).

    >>> rows = [
    ...     {"loan_id": "A", "source": "core", "fingerprint": "aaa", "currency": "SEK",
    ...      "principal": "1.00", "interest_rate": None, "maturity_date": None, "status": None},
    ...     {"loan_id": "A", "source": "ledger", "fingerprint": "bbb", "currency": "SEK",
    ...      "principal": "2.00", "interest_rate": None, "maturity_date": None, "status": None},
    ...     {"loan_id": "B", "source": "core", "fingerprint": "ccc", "currency": "EUR",
    ...      "principal": "5.00", "interest_rate": None, "maturity_date": None, "status": None},
    ... ]
    >>> for result in decide_all_loans(rows):
    ...     print(result)
    ('A', 'MISMATCH', 'principal', 'aaa', 'bbb')
    ('B', 'MISSING_IN_LEDGER', '', 'ccc', None)
    """
    for loan_id, rows_of_this_loan in itertools.groupby(
        rows_sorted_by_loan_id, key=lambda row: row["loan_id"]
    ):
        rows_of_this_loan = list(rows_of_this_loan)
        core_rows = [row for row in rows_of_this_loan if row["source"] == "core"]
        ledger_rows = [row for row in rows_of_this_loan if row["source"] == "ledger"]
        status, mismatched_fields = decide_status(core_rows, ledger_rows)
        yield (
            loan_id,
            status,
            ";".join(mismatched_fields),
            # a system with no row, or with several, has no single fingerprint
            core_rows[0]["fingerprint"] if len(core_rows) == 1 else None,
            ledger_rows[0]["fingerprint"] if len(ledger_rows) == 1 else None,
        )


def compare_all_loans(db, use_sql: bool = False) -> int:
    """Compare everything that was loaded and store one result per loan. Return the run id.

    db: what database.open_database returned.
    There are two ways to decide, and they give the same results:
    - in Python, with decide_status (the default);
    - with use_sql=True, as the one statement in compare.sql.
    All results of a run are stored in one transaction: completely or not at all.

    The provided files:

    >>> from recon.load import load_file_into_database
    >>> db = database.open_database(":memory:")
    >>> load_file_into_database(db, Path("data/core_loans.csv"), "core")
    13
    >>> load_file_into_database(db, Path("data/ledger_loans.csv"), "ledger")
    14
    >>> run_id = compare_all_loans(db)
    >>> count_loans_per_status(db, run_id)
    {'MATCH': 8, 'MISMATCH': 3, 'MISSING_IN_LEDGER': 1, 'MISSING_IN_CORE': 1, 'DUPLICATE': 1}
    >>> for result in database.iterate_results(db, run_id):
    ...     if result["status"] != "MATCH":
    ...         print(tuple(result))
    ('LN-0007', 'DUPLICATE', '')
    ('LN-0008', 'MISSING_IN_LEDGER', '')
    ('LN-0009', 'MISMATCH', 'principal')
    ('LN-0011', 'MISMATCH', 'status')
    ('LN-0013', 'MISSING_IN_CORE', '')
    ('LN-0014', 'MISMATCH', 'interest_rate;maturity_date')

    The same comparison as one SQL statement gives the same results:

    >>> sql_run_id = compare_all_loans(db, use_sql=True)
    >>> python_results = [tuple(result) for result in database.iterate_results(db, run_id)]
    >>> python_results == [tuple(result) for result in database.iterate_results(db, sql_run_id)]
    True
    """
    stop_if_not_fully_loaded(db)
    if use_sql:
        run_id = database.save_run_decided_in_sql(db)
    else:
        rows = database.iterate_rows_sorted_by_loan_id(db)
        run_id = database.save_run(db, decide_all_loans(rows))

    counts = count_loans_per_status(db, run_id)
    log.info("run stored run_id=%d %s", run_id, " ".join(f"{s}={n}" for s, n in counts.items()))
    if sum(counts.values()) > 0 and counts["MATCH"] == 0:
        log.warning("no loan matches: wrong file, or a changed format? run_id=%d", run_id)
    return run_id


def stop_if_not_fully_loaded(db) -> None:
    """Half a file must never be compared: every loan behind the break would look missing.

    >>> stop_if_not_fully_loaded(database.open_database(":memory:"))
    Traceback (most recent call last):
        ...
    recon.ReconError: core has not been loaded yet. Start with: recon ingest
    """
    for source in SOURCES:
        last_stored_line, finished = database.get_load_progress(db, source)
        if finished:
            continue
        if last_stored_line == 0:
            raise ReconError(f"{source} has not been loaded yet. Start with: recon ingest")
        raise ReconError(
            f"{source} is loaded up to line {last_stored_line} only. "
            "Run `recon ingest` again with the same files; it continues behind that line."
        )


def count_loans_per_status(db, run_id: int) -> dict[str, int]:
    """{'MATCH': 8, 'MISMATCH': 3, 'MISSING_IN_LEDGER': 1, 'MISSING_IN_CORE': 1, 'DUPLICATE': 1}"""
    found = database.count_results_per_status(db, run_id)
    return {status: found.get(status, 0) for status in STATUSES}


def write_results_csv(db, run_id: int, path: Path) -> None:
    """Write loan_id,status,mismatched_fields for one run, sorted by loan id."""
    header = ["loan_id", "status", "mismatched_fields"]
    files.write_csv(path, header, database.iterate_results(db, run_id))


def write_rows_to_investigate_csv(db, path: Path) -> None:
    """Write source,line_no,loan_id,reason,compared for every row someone should look at."""
    header = ["source", "line_no", "loan_id", "reason", "compared"]
    files.write_csv(path, header, database.iterate_rows_to_investigate(db))
