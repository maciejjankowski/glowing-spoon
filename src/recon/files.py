"""Everything that touches files: reading a CSV file chunk by chunk, writing a CSV file.

This module knows nothing about loans. To read from something other than CSV files, replace
it with a module that has the same functions.

The examples in this file are tests: `pytest` runs every line that starts with >>>.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Iterator
from pathlib import Path

from recon import ReconError


class UnreadableFileError(ReconError):
    """The file as a whole cannot be read, for example because a column is missing."""


def read_rows(
    path: Path, delimiter: str, expected_columns: list[str], after_line: int = 0
) -> Iterator[tuple[int, dict]]:
    """Hand over the rows of a CSV file, one at a time: (line number, row as received).

    Rows up to `after_line` are skipped. Rows without any value are skipped too: Excel leaves
    emptied rows behind as ";;;;;;". Columns are found by name, so their order does not matter.
    A row with too few values has None for the missing ones; the surplus ones of a row with too
    many are under the key None.

    Line 13 of the provided ledger has a padded, lower-case key:

    >>> columns = ["LoanRef", "Customer", "Maturity", "Ccy", "Outstanding", "Rate", "State"]
    >>> rows = list(read_rows(Path("data/ledger_loans.csv"), ";", columns))
    >>> rows[11][0], rows[11][1]["LoanRef"]
    (13, ' ln-0012 ')
    >>> len(list(read_rows(Path("data/ledger_loans.csv"), ";", columns, after_line=10)))
    5

    The core file starts with a byte order mark and has a comma inside a quoted name:

    >>> columns = ["loan_id", "customer_name"]
    >>> rows = list(read_rows(Path("data/core_loans.csv"), ",", columns))
    >>> rows[0][1]["loan_id"], rows[3][1]["customer_name"]
    ('LN-0001', 'Fjord Energy, ASA')

    >>> list(read_rows(Path("data/core_loans.csv"), ",", ["loan_id", "Outstanding"]))
    Traceback (most recent call last):
        ...
    recon.files.UnreadableFileError: line 1: column Outstanding is missing
    """
    # "utf-8-sig" drops the invisible byte order mark at the start of the core file.
    # Without that the first column would be called "\ufeffloan_id" and not be found.
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = csv.DictReader(file, delimiter=delimiter)
        try:
            missing = [name for name in expected_columns if name not in (rows.fieldnames or [])]
            if missing:
                raise UnreadableFileError(f"line 1: column {', '.join(missing)} is missing")
            for row in rows:
                line_no = rows.line_num
                if line_no <= after_line:
                    continue
                if not any(str(value or "").strip() for value in row.values()):
                    continue
                yield line_no, row
        except (UnicodeDecodeError, csv.Error):
            raise UnreadableFileError(f"near line {rows.line_num}: not readable") from None


def read_chunks(
    path: Path, delimiter: str, expected_columns: list[str], chunk_rows: int, after_line: int = 0
) -> Iterator[list[tuple[int, dict]]]:
    """Hand over the file in pieces of `chunk_rows` rows. The last piece may be smaller.

    Only one piece is in memory at a time, so the size of the file does not matter.
    The provided ledger has 14 rows:

    >>> chunks = read_chunks(Path("data/ledger_loans.csv"), ";", ["LoanRef"], chunk_rows=5)
    >>> [len(chunk) for chunk in chunks]
    [5, 5, 4]
    """
    chunk = []
    for row in read_rows(path, delimiter, expected_columns, after_line):
        chunk.append(row)
        if len(chunk) == chunk_rows:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def write_csv(path: Path, header: list[str], rows: Iterable) -> None:
    """Write a CSV file. The lines go to a temporary file that then takes the place of the
    old one, so nobody ever reads half a file.
    """
    temporary_path = path.with_name(path.name + ".tmp")
    with temporary_path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
    temporary_path.replace(path)
