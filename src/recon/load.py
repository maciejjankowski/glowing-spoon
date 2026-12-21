"""Step 1: load one file into the database, chunk by chunk.

This file holds the logic: what the values of each system look like and how they are turned
into the same form, so that step 2 can compare them as plain text.
Reading the file is done by files.py, storing the rows by database.py.

The examples in this file are tests: `pytest` runs every line that starts with >>>.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from recon import COMPARED_FIELDS, SOURCES, ReconError, database, files
from recon.files import UnreadableFileError

log = logging.getLogger("recon")

CHUNK_ROWS = 100_000  # rows stored per transaction; a row needs about 4 KB while it is loaded
MAX_ODD_ROWS_LISTED = 100  # per chunk: if a whole file is written oddly, examples are enough
MAX_NUMBER_LENGTH = 22  # "999 999 999 999 999,99"; Decimal calculates with 28 digits


class BadRowError(ValueError):
    """A row cannot be read. The row is rejected with this message as the reason."""


# ---------------------------------------------------------------- single values


def clean_key(text: str) -> str:
    """Trim and upper-case a loan id.

    >>> clean_key(" ln-0012 ")
    'LN-0012'
    """
    return text.strip().upper()


def clean_text(text: str) -> str | None:
    """Trim and upper-case a text value. Empty text becomes None, which means "missing".

    >>> clean_text(" eur ")
    'EUR'
    >>> clean_text("   ") is None
    True
    """
    return text.strip().upper() or None


def read_number(row: dict, column: str, decimal_separator: str) -> Decimal | None:
    r"""Read a number exactly as written. Empty text becomes None.

    >>> read_number({"principal": "2750000.50"}, "principal", ".")
    Decimal('2750000.50')
    >>> read_number({"Outstanding": "2 750 000,50"}, "Outstanding", ",")
    Decimal('2750000.50')
    >>> read_number({"Rate": ""}, "Rate", ",") is None
    True

    LN-0004 in the ledger has no-break spaces between thousands. They look like spaces and
    are another character; `\s` matches both.

    >>> read_number({"Outstanding": "12\u00a0500\u00a0000,00"}, "Outstanding", ",")
    Decimal('12500000.00')

    Anything written another way is refused, not guessed:

    >>> read_number({"Outstanding": "1.500,00"}, "Outstanding", ",")
    Traceback (most recent call last):
        ...
    recon.load.BadRowError: column Outstanding: not a number in this file's format
    >>> read_number({"principal": "1 500.00"}, "principal", ".")
    Traceback (most recent call last):
        ...
    recon.load.BadRowError: column principal: not a number in this file's format

    Open question: the provided files contain no negative numbers, and the brief does not say
    whether they can occur or which way they would be rounded. Until that is answered, a row
    with a negative number is rejected.

    >>> read_number({"Outstanding": "-1 500,00"}, "Outstanding", ",")
    Traceback (most recent call last):
        ...
    recon.load.BadRowError: column Outstanding: negative number
    """
    text = row[column].strip()
    if text == "":
        return None
    if text.startswith("-"):
        raise BadRowError(f"column {column}: negative number")
    # Only the ledger (decimal comma) may have whitespace between thousands, in groups of three.
    whole_part = r"[0-9]+" if decimal_separator == "." else r"[0-9]{1,3}(?:\s[0-9]{3})+|[0-9]+"
    pattern = rf"(?:{whole_part})(?:{re.escape(decimal_separator)}[0-9]+)?"
    if not re.fullmatch(pattern, text) or len(text) > MAX_NUMBER_LENGTH:
        raise BadRowError(f"column {column}: not a number in this file's format")
    return Decimal(re.sub(r"\s", "", text).replace(decimal_separator, "."))


def round_half_up(number: Decimal | None, decimal_places: int) -> str | None:
    """Round half-up and write as text. None stays None.

    >>> round_half_up(Decimal("0.005"), 2)
    '0.01'
    >>> round_half_up(Decimal("125000.125"), 2)
    '125000.13'
    >>> round_half_up(Decimal("3.875"), 4)
    '3.8750'
    >>> round_half_up(None, 4) is None
    True

    Negative numbers do not get here: read_number refuses them.
    """
    if number is None:
        return None
    smallest_step = Decimal(1).scaleb(-decimal_places)  # 2 places -> 0.01
    rounded = number.quantize(smallest_step, rounding=ROUND_HALF_UP)
    return format(rounded, "f")


def read_date(row: dict, column: str, date_format: str) -> str | None:
    """Read a date in the format of its file and write it as year-month-day.

    >>> read_date({"Maturity": "03.04.2027"}, "Maturity", "%d.%m.%Y")
    '2027-04-03'
    >>> read_date({"maturity_date": "2027-04-03"}, "maturity_date", "%Y-%m-%d")
    '2027-04-03'
    >>> read_date({"Maturity": ""}, "Maturity", "%d.%m.%Y") is None
    True
    >>> read_date({"Maturity": "2027-04-03"}, "Maturity", "%d.%m.%Y")
    Traceback (most recent call last):
        ...
    recon.load.BadRowError: column Maturity: not a date in format %d.%m.%Y
    """
    text = row[column].strip()
    if text == "":
        return None
    try:
        return datetime.strptime(text, date_format).date().isoformat()
    except ValueError:
        raise BadRowError(f"column {column}: not a date in format {date_format}") from None


# ---------------------------------------------------------------- the two files


def make_core_row_comparable(row: dict) -> dict:
    """Core: comma-separated, decimal point, dates as 2027-04-03, rate in percent.

    >>> loan = make_core_row_comparable({
    ...     "loan_id": "LN-0005", "customer_name": "Helsinki Retail Oy", "currency": "EUR",
    ...     "principal": "125000.125", "interest_rate": "2.95",
    ...     "maturity_date": "2027-01-10", "status": "ACTIVE"})
    >>> loan["principal"], loan["interest_rate"], loan["maturity_date"]
    ('125000.13', '2.9500', '2027-01-10')
    """
    return {
        "loan_id": clean_key(row["loan_id"]),
        "currency": clean_text(row["currency"]),
        "principal": round_half_up(read_number(row, "principal", "."), 2),
        "interest_rate": round_half_up(read_number(row, "interest_rate", "."), 4),
        "maturity_date": read_date(row, "maturity_date", "%Y-%m-%d"),
        "status": clean_text(row["status"]),
    }


def make_ledger_row_comparable(row: dict) -> dict:
    """Ledger: semicolons, decimal comma, dates as 03.04.2027, rate as a fraction.

    The same loan as in the example above, as the ledger writes it:

    >>> loan = make_ledger_row_comparable({
    ...     "LoanRef": "LN-0005", "Customer": "Helsinki Retail", "Maturity": "10.01.2027",
    ...     "Ccy": "EUR", "Outstanding": "125 000,13", "Rate": "0,0295", "State": "Active"})
    >>> loan["principal"], loan["interest_rate"], loan["maturity_date"]
    ('125000.13', '2.9500', '2027-01-10')
    >>> loan["loan_id"], loan["currency"], loan["status"]
    ('LN-0005', 'EUR', 'ACTIVE')
    """
    rate_as_fraction = read_number(row, "Rate", ",")  # 0,0325 means 3.25 %
    rate_in_percent = None if rate_as_fraction is None else rate_as_fraction * 100
    return {
        "loan_id": clean_key(row["LoanRef"]),
        "currency": clean_text(row["Ccy"]),
        "principal": round_half_up(read_number(row, "Outstanding", ","), 2),
        "interest_rate": round_half_up(rate_in_percent, 4),
        "maturity_date": read_date(row, "Maturity", "%d.%m.%Y"),
        "status": clean_text(row["State"]),
    }


DELIMITER = {"core": ",", "ledger": ";"}
COLUMNS = {
    "core": ["loan_id", "customer_name", "currency", "principal", "interest_rate",
             "maturity_date", "status"],
    "ledger": ["LoanRef", "Customer", "Maturity", "Ccy", "Outstanding", "Rate", "State"],
}  # fmt: skip
KEY_COLUMN = {"core": "loan_id", "ledger": "LoanRef"}
MAKE_COMPARABLE = {"core": make_core_row_comparable, "ledger": make_ledger_row_comparable}


def calculate_fingerprint(loan: dict) -> str:
    """SHA-256 of the five compared values. The same values give the same result everywhere.

    What is hashed looks like this: [["currency","SEK"],["principal","1500000.00"],...]
    JSON writes a missing value as null, which cannot be mistaken for text, and puts quotes
    around values, so one value cannot run into the next. The loan id is not part of it.

    >>> loan = {"loan_id": "LN-0001", "currency": "SEK", "principal": "1500000.00",
    ...         "interest_rate": "3.2500", "maturity_date": "2027-04-03", "status": "ACTIVE"}
    >>> calculate_fingerprint(loan)
    '749b4b39f15f3149f95ac00e4cd2bff8bd84e6363cead1419a2c229217adf42f'
    >>> calculate_fingerprint(loan | {"loan_id": "OTHER"}) == calculate_fingerprint(loan)
    True
    >>> calculate_fingerprint(loan | {"status": None}) == calculate_fingerprint(loan)
    False
    """
    names_and_values = [[name, loan[name]] for name in COMPARED_FIELDS]
    text_to_hash = json.dumps(names_and_values, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text_to_hash.encode("ascii")).hexdigest()


# ---------------------------------------------------------------- loading a file


def make_row_comparable(source: str, row: dict) -> dict:
    """The comparable values of one row and their fingerprint. Raises BadRowError with the reason.

    source: "core" or "ledger". The reason names the column, never the value.

    >>> row = {"LoanRef": " ln-0012 ", "Customer": "Riga Port", "Maturity": "30.06.2030",
    ...        "Ccy": "eur", "Outstanding": "1 000,00", "Rate": "0,01", "State": "Active"}
    >>> loan = make_row_comparable("ledger", row)
    >>> loan["loan_id"], loan["principal"], len(loan["fingerprint"])
    ('LN-0012', '1000.00', 64)
    >>> make_row_comparable("ledger", row | {"State": None})
    Traceback (most recent call last):
        ...
    recon.load.BadRowError: wrong number of values
    >>> make_row_comparable("ledger", row | {"LoanRef": "  "})
    Traceback (most recent call last):
        ...
    recon.load.BadRowError: empty loan id
    """
    if None in row or None in row.values():
        raise BadRowError("wrong number of values")
    loan = MAKE_COMPARABLE[source](row)
    if loan["loan_id"] == "":
        raise BadRowError("empty loan id")
    loan["fingerprint"] = calculate_fingerprint(loan)
    return loan


def describe_odd_spelling(source: str, row: dict) -> str:
    r"""What looks odd in a row that can be read. Empty text if nothing does.

    The row is compared like any other, but someone should find out why it is written this way.

    >>> row = {"LoanRef": " ln-1 ", "Customer": "Riga Port", "Maturity": "30.06.2030",
    ...        "Ccy": "eur", "Outstanding": "1\u00a0000,00", "Rate": "0,01", "State": "Active"}
    >>> describe_odd_spelling("ledger", row)
    'loan id with spaces or lower case; column Outstanding: no-break space'
    """
    loan_id = row[KEY_COLUMN[source]]
    odd = [] if loan_id == clean_key(loan_id) else ["loan id with spaces or lower case"]
    odd += [f"column {name}: no-break space" for name in COLUMNS[source] if "\u00a0" in row[name]]
    return "; ".join(odd)


def separate_good_and_bad_rows(
    source: str, chunk: list[tuple[int, dict]]
) -> tuple[list[tuple], list[tuple]]:
    """One bad row must not stop the good ones: it is put aside with the reason.

    good rows:           [(line number, row as received, loan), ...]
    rows to investigate: [(line number, row as received, loan id or None, reason, compared), ...]
                         compared is "no" for a bad row, "yes" for a good one that looks odd

    >>> row = {"LoanRef": "LN-1", "Customer": "Riga Port", "Maturity": "30.06.2030",
    ...        "Ccy": "eur", "Outstanding": "1 000,00", "Rate": "0,01", "State": "Active"}
    >>> chunk = [(2, row), (3, row | {"LoanRef": "ln-2"}), (4, row | {"Maturity": "soon"})]
    >>> good_rows, rows_to_investigate = separate_good_and_bad_rows("ledger", chunk)
    >>> [line_no for line_no, _, _ in good_rows]
    [2, 3]
    >>> for line_no, _, loan_id, reason, compared in rows_to_investigate:
    ...     print(line_no, loan_id, reason, compared, sep=" | ")
    3 | LN-2 | loan id with spaces or lower case | yes
    4 | LN-1 | column Maturity: not a date in format %d.%m.%Y | no
    """
    good_rows, rows_to_investigate = [], []
    for line_no, row in chunk:
        try:
            loan = make_row_comparable(source, row)
        except BadRowError as error:
            loan_id = clean_key(row[KEY_COLUMN[source]] or "") or None
            rows_to_investigate.append((line_no, row, loan_id, str(error), "no"))
            continue
        good_rows.append((line_no, row, loan))
        odd = describe_odd_spelling(source, row)
        if odd:
            rows_to_investigate.append((line_no, row, loan["loan_id"], odd, "yes"))
    return good_rows, rows_to_investigate


def shorten_list_of_odd_rows(rows_to_investigate: list[tuple], at_most: int) -> list[tuple]:
    """Keep every row that could not be read, and the first `at_most` of those that only look odd.

    >>> rows = [(2, {}, "A", "odd", "yes"), (3, {}, "B", "odd", "yes"), (4, {}, "C", "bad", "no")]
    >>> [line_no for line_no, *_ in shorten_list_of_odd_rows(rows, at_most=1)]
    [2, 4]
    """
    kept, odd_rows = [], 0
    for row in rows_to_investigate:
        only_looks_odd = row[-1] == "yes"
        odd_rows += only_looks_odd
        if not only_looks_odd or odd_rows <= at_most:
            kept.append(row)
    return kept


def start_over_if_last_load_is_complete(db) -> None:
    """After a complete load, `recon ingest` is a new load: the rows of the old one are removed.

    Without this a changed file, or a changed rule in this module, would have no effect.
    After an interrupted load nothing is removed, so that it can continue. Results of earlier
    runs always stay.
    """
    if all(database.get_load_progress(db, source).finished for source in SOURCES):
        log.info("replacing the rows of the last load")
        database.delete_loaded_rows(db)


def stop_if_lines_have_moved(db, path: Path, source: str, last_stored_line: int) -> None:
    """Continue only if the last stored line is still the same row in the file.

    A line added or removed further up would move all others: one loan would be skipped, or
    stored twice and reported as a duplicate.
    """
    rows = files.read_rows(
        path, DELIMITER[source], COLUMNS[source], after_line=last_stored_line - 1
    )
    line_no, row = next(rows, (None, None))
    if line_no != last_stored_line or not database.is_stored_row(db, source, line_no, row):
        raise ReconError(
            f"{source}, line {last_stored_line}: not the row that was stored before the "
            "interruption. Load the files into a new database: recon --db NEW_FILE ingest ..."
        )


def load_file_into_database(db, path: Path, source: str, chunk_rows: int = CHUNK_ROWS) -> int:
    """Read one file chunk by chunk and store each chunk. Return the number of good rows stored.

    db: what database.open_database returned.
    Rows that cannot be read are put aside in their own table, with the reason.
    The database remembers the last line it stored. If the load is interrupted, running it again
    continues behind that line.

    >>> db = database.open_database(":memory:")
    >>> load_file_into_database(db, Path("data/ledger_loans.csv"), "ledger", chunk_rows=5)
    14
    >>> database.get_load_progress(db, "ledger")
    LoadProgress(last_line=15, finished=True)

    A file that is loaded to its end is not read again:

    >>> load_file_into_database(db, Path("data/ledger_loans.csv"), "ledger")
    14
    """
    last_stored_line, finished = database.get_load_progress(db, source)
    if finished:
        log.info("already loaded, file not read again source=%s", source)
        return database.count_rows(db, source)

    try:
        if last_stored_line > 0:
            log.warning("continuing a load source=%s behind_line=%d", source, last_stored_line)
            stop_if_lines_have_moved(db, path, source, last_stored_line)
        for chunk in files.read_chunks(
            path, DELIMITER[source], COLUMNS[source], chunk_rows, after_line=last_stored_line
        ):
            good_rows, rows_to_investigate = separate_good_and_bad_rows(source, chunk)
            last_line_of_chunk = chunk[-1][0]
            database.save_chunk(
                db,
                source,
                good_rows,
                shorten_list_of_odd_rows(rows_to_investigate, MAX_ODD_ROWS_LISTED),
                last_line_of_chunk,
            )
            log.info(
                "chunk stored source=%s last_line=%d rows=%d",
                source,
                last_line_of_chunk,
                len(chunk),
            )
            if rows_to_investigate:
                log.warning(
                    "rows to investigate source=%s rows=%d first_line=%d",
                    source, len(rows_to_investigate), rows_to_investigate[0][0],
                )  # fmt: skip
    except UnreadableFileError as error:
        raise UnreadableFileError(f"{source}, {error}") from None  # "ledger, line 1: column ..."
    database.mark_fully_loaded(db, source)

    rows_stored = database.count_rows(db, source)
    log.info("file loaded source=%s file=%s rows=%d", source, path.name, rows_stored)
    if rows_stored == 0:
        log.warning("no rows stored source=%s file=%s", source, path.name)
    return rows_stored
