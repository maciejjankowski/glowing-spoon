"""The whole tool on the provided files, and what happens when a load is interrupted."""

import json
import sqlite3

import pytest
from conftest import CORE_FILE, EXPECTED_RESULTS, LEDGER_FILE

from recon import database

FILES = ("--core", CORE_FILE, "--ledger", LEDGER_FILE)


def query(tmp_path, sql):
    with sqlite3.connect(tmp_path / "recon.db") as db:
        return db.execute(sql).fetchall()


def results_are_the_expected_ones(tmp_path):
    written = (tmp_path / "results.csv").read_bytes()
    return written == EXPECTED_RESULTS.read_bytes().replace(b"\r\n", b"\n")


# ---------------------------------------------------------------- the provided files


def test_results_csv_is_exactly_the_expected_answer(recon, tmp_path):
    assert recon("ingest", *FILES) == 0
    assert recon("run") == 0
    assert results_are_the_expected_ones(tmp_path)


def test_summary_prints_the_count_per_status(recon, capsys):
    recon("ingest", *FILES)
    recon("run")
    printed = [line.split() for line in capsys.readouterr().out.splitlines()]
    for expected in (
        ["MATCH", "8"],
        ["MISMATCH", "3"],
        ["MISSING_IN_LEDGER", "1"],
        ["MISSING_IN_CORE", "1"],
        ["DUPLICATE", "1"],
        ["total", "14"],
    ):
        assert expected in printed


def test_result_table_has_the_required_columns(recon, tmp_path):
    recon("ingest", *FILES)
    recon("run")
    assert query(
        tmp_path,
        "SELECT run_id, loan_id, status, mismatched_fields, "
        "core_fingerprint IS NOT NULL, ledger_fingerprint IS NOT NULL "
        "FROM recon_result WHERE loan_id IN ('LN-0007', 'LN-0014') ORDER BY loan_id",
    ) == [
        (1, "LN-0007", "DUPLICATE", "", 1, 0),  # two ledger rows: no single ledger fingerprint
        (1, "LN-0014", "MISMATCH", "interest_rate;maturity_date", 1, 1),
    ]


def test_rows_are_kept_as_received_and_both_rows_of_the_duplicate_are_there(recon, tmp_path):
    recon("ingest", *FILES)
    [(as_received,)] = query(
        tmp_path, "SELECT as_received FROM loan_position WHERE source = 'core' AND line_no = 3"
    )
    assert json.loads(as_received)["customer_name"] == "Åkesson Fastigheter AB"
    assert query(
        tmp_path,
        "SELECT line_no, principal FROM loan_position "
        "WHERE source = 'ledger' AND loan_id = 'LN-0007' ORDER BY line_no",
    ) == [(8, "300000.00"), (9, "310000.00")]


def test_every_run_is_kept(recon, tmp_path):
    recon("ingest", *FILES)
    assert recon("run") == 0
    assert recon("run") == 0
    assert query(tmp_path, "SELECT run_id, COUNT(*) FROM recon_result GROUP BY run_id") == [
        (1, 14),
        (2, 14),
    ]


def test_run_before_ingest_gives_a_clear_error(recon, tmp_path, capsys):
    assert recon("run") == 1
    assert "Start with: recon ingest" in capsys.readouterr().err
    assert not (tmp_path / "recon.db").exists()


# ---------------------------------------------------------------- chunks and starting again


@pytest.mark.parametrize("chunk_rows", [1, 3, 14, 100_000])
def test_result_does_not_depend_on_the_chunk_size(recon, tmp_path, chunk_rows):
    """With one row per chunk the two LN-0007 rows are stored in different chunks.

    The duplicate is still found: nothing is compared while loading. Comparing happens
    afterwards, over all rows sorted by loan id.
    """
    assert recon("ingest", *FILES, "--chunk-rows", chunk_rows) == 0
    assert recon("run") == 0
    assert results_are_the_expected_ones(tmp_path)


def let_the_power_go_out_at_ledger_chunk(number, recon, files, monkeypatch):
    """Run `ingest` and let the process die while this chunk of the ledger is being stored."""
    save_chunk = database.save_chunk
    ledger_chunks = []

    def save_chunk_until_the_power_goes_out(db, source, *rest):
        if source == "ledger":
            ledger_chunks.append(rest)
            if len(ledger_chunks) == number:
                raise KeyboardInterrupt
        save_chunk(db, source, *rest)

    with monkeypatch.context() as patched:
        patched.setattr(database, "save_chunk", save_chunk_until_the_power_goes_out)
        with pytest.raises(KeyboardInterrupt):
            recon("ingest", *files, "--chunk-rows", 4)


def test_interrupted_load_continues_behind_the_last_stored_line(
    recon, tmp_path, capsys, monkeypatch
):
    let_the_power_go_out_at_ledger_chunk(3, recon, FILES, monkeypatch)

    # the database says where it stopped: two chunks of four rows, lines 2 to 9
    assert query(tmp_path, "SELECT source, last_line, finished FROM load_progress ORDER BY 1") == [
        ("core", 14, 1),
        ("ledger", 9, 0),
    ]
    assert recon("run") == 1  # half an export is never compared
    assert "ledger is loaded up to line 9 only" in capsys.readouterr().err

    assert recon("ingest", *FILES, "--chunk-rows", 4) == 0  # the same command again
    assert query(
        tmp_path, "SELECT source, COUNT(*), COUNT(DISTINCT line_no) FROM loan_position GROUP BY 1"
    ) == [("core", 13, 13), ("ledger", 14, 14)]  # every line once, none twice
    assert recon("run") == 0
    assert results_are_the_expected_ones(tmp_path)


def test_load_does_not_continue_if_lines_were_added_further_up(
    recon, tmp_path, capsys, monkeypatch
):
    """A new line 2 moves all others by one. Continuing would skip a loan or store one twice."""
    ledger = tmp_path / "ledger.csv"
    header, *lines = LEDGER_FILE.read_text(encoding="utf-8").splitlines(keepends=True)
    files = ("--core", CORE_FILE, "--ledger", ledger)
    ledger.write_text("".join([header, *lines]), encoding="utf-8")
    let_the_power_go_out_at_ledger_chunk(3, recon, files, monkeypatch)

    new_line = "LN-0099;NEW LOAN;01.01.2030;SEK;1,00;0,01;Active\n"
    ledger.write_text("".join([header, new_line, *lines]), encoding="utf-8")
    assert recon("ingest", *files) == 1
    assert "ledger, line 9: not the row that was stored" in capsys.readouterr().err
    assert recon("run") == 1  # still not fully loaded, so nothing is compared


def test_database_refuses_to_store_the_same_line_twice(recon, tmp_path):
    """Even if the restart were wrong, the key (source, line number) would stop a duplicate."""
    recon("ingest", *FILES)
    with sqlite3.connect(tmp_path / "recon.db") as db, pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO loan_position SELECT * FROM loan_position WHERE line_no = 2")


def test_ingest_after_a_complete_load_reads_the_files_again(recon, tmp_path):
    """A corrected file must change the result. The results of the earlier run stay."""
    core = tmp_path / "core.csv"
    core.write_bytes(CORE_FILE.read_bytes())
    files = ("--core", core, "--ledger", LEDGER_FILE)
    status_of_ln_0001 = "SELECT run_id, status FROM recon_result WHERE loan_id = 'LN-0001'"
    recon("ingest", *files)
    recon("run")

    core.write_bytes(CORE_FILE.read_bytes().replace(b"1500000.00", b"1500000.01"))
    assert recon("ingest", *files) == 0
    assert recon("run") == 0
    assert query(tmp_path, status_of_ln_0001) == [(1, "MATCH"), (2, "MISMATCH")]
    assert query(tmp_path, "SELECT COUNT(*) FROM loan_position") == [(27,)]


def test_mistyped_file_name_removes_nothing(recon, tmp_path, capsys):
    recon("ingest", *FILES)
    assert recon("ingest", "--core", CORE_FILE, "--ledger", "no_such_file.csv") == 1
    assert "There is no file no_such_file.csv" in capsys.readouterr().err
    assert query(tmp_path, "SELECT COUNT(*) FROM loan_position") == [(27,)]


@pytest.mark.parametrize("chunk_rows", ["0", "-5", "many"])
def test_chunk_size_below_one_is_refused(recon, chunk_rows):
    with pytest.raises(SystemExit) as stopped:
        recon("ingest", *FILES, "--chunk-rows", chunk_rows)
    assert stopped.value.code == 2


# ---------------------------------------------------------------- files that are not as expected


def test_bad_row_is_put_aside_and_all_other_loans_are_compared(recon, tmp_path, capsys):
    """LN-0009 has an unreadable date in the ledger.

    It must not be reported as MISSING_IN_LEDGER: it is there, only unreadable.
    """
    ledger = tmp_path / "ledger.csv"
    good_text = LEDGER_FILE.read_text(encoding="utf-8")
    ledger.write_text(good_text.replace("12.08.2027", "soon"), encoding="utf-8")
    files = ("--core", CORE_FILE, "--ledger", ledger)
    all_but_ln_0009 = [
        line for line in EXPECTED_RESULTS.read_text().splitlines() if "LN-0009" not in line
    ]

    assert recon("ingest", *files) == 0
    for options in ([], ["--sql"]):
        assert recon("run", *options) == 0
        assert (tmp_path / "results.csv").read_text().splitlines() == all_but_ln_0009
    to_investigate = (tmp_path / "rows_to_investigate.csv").read_text()
    assert "ledger,10,LN-0009,column Maturity: not a date in format %d.%m.%Y,no\n" in to_investigate
    printed = capsys.readouterr()
    assert "ledger: 13 rows stored, 1 rejected" in printed.out
    assert "1 rows could not be read. Their loans were not compared." in printed.out
    assert "soon" not in printed.out + printed.err  # a message never repeats a value

    ledger.write_text(good_text, encoding="utf-8")  # the date is corrected in the file
    assert recon("ingest", *files) == 0
    assert recon("run") == 0
    assert results_are_the_expected_ones(tmp_path)
    assert "LN-0009" not in (tmp_path / "rows_to_investigate.csv").read_text()


@pytest.mark.parametrize(
    ("bad_line", "loan_id", "reason"),
    [
        ("LN-9;X;30.06.2030", "LN-9", "wrong number of values"),
        ("LN-9;X;30.06.2030;SEK;1,00;0,01;Active;one too many", "LN-9", "wrong number of values"),
        (" ;X;30.06.2030;SEK;1,00;0,01;Active", None, "empty loan id"),
        ("LN-9;X;30.06.2030;SEK;1.500,00;0,01;Active", "LN-9", "not a number"),
        ("LN-9;X;30.06.2030;SEK;-1,00;0,01;Active", "LN-9", "negative number"),
        ("LN-9;X;30.06.2030;SEK;" + 29 * "9" + ";0,01;Active", "LN-9", "not a number"),
    ],
)
def test_reasons_for_rejecting_a_row(recon, tmp_path, bad_line, loan_id, reason):
    ledger = tmp_path / "ledger.csv"
    ledger.write_text(LEDGER_FILE.read_text(encoding="utf-8") + bad_line + "\n", encoding="utf-8")
    assert recon("ingest", "--core", CORE_FILE, "--ledger", ledger) == 0
    [(line_no, stored_loan_id, stored_reason)] = query(
        tmp_path, "SELECT line_no, loan_id, reason FROM row_to_investigate WHERE compared = 'no'"
    )
    assert (line_no, stored_loan_id) == (16, loan_id)
    assert reason in stored_reason


def test_missing_column_stops_the_load(recon, tmp_path, capsys):
    ledger = tmp_path / "ledger.csv"
    text = LEDGER_FILE.read_text(encoding="utf-8")
    ledger.write_text(text.replace("Outstanding", "Balance"), encoding="utf-8")
    assert recon("ingest", "--core", CORE_FILE, "--ledger", ledger) == 1
    assert "ledger, line 1: column Outstanding is missing" in capsys.readouterr().err


def test_odd_rows_of_the_provided_files_match_but_are_listed_for_investigation(recon, tmp_path):
    recon("ingest", *FILES)
    recon("run")
    assert (tmp_path / "rows_to_investigate.csv").read_text().splitlines() == [
        "source,line_no,loan_id,reason,compared",
        "ledger,5,LN-0004,column Outstanding: no-break space,yes",
        "ledger,13,LN-0012,loan id with spaces or lower case,yes",
    ]


def test_file_written_oddly_throughout_does_not_fill_the_list(recon, tmp_path, caplog):
    """Every amount has a no-break space, as Excel may write it: 100 examples are listed."""
    header = LEDGER_FILE.read_text(encoding="utf-8").splitlines()[0]
    line = "LN-{};X;30.06.2030;SEK;1\u00a0000,00;0,01;Active"
    ledger = tmp_path / "ledger.csv"
    ledger.write_text("\n".join([header, *map(line.format, range(150))]), encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert recon("ingest", "--core", CORE_FILE, "--ledger", ledger) == 0
    assert query(tmp_path, "SELECT COUNT(*) FROM row_to_investigate") == [(100,)]
    assert query(tmp_path, "SELECT COUNT(*) FROM loan_position WHERE source = 'ledger'") == [(150,)]
    assert "rows to investigate source=ledger rows=150 first_line=2" in caplog.text


def test_rows_emptied_in_excel_are_skipped(recon, tmp_path):
    ledger = tmp_path / "ledger.csv"
    ledger.write_text(
        LEDGER_FILE.read_text(encoding="utf-8") + ";;;;;;\n;;;;;;\n", encoding="utf-8"
    )
    assert recon("ingest", "--core", CORE_FILE, "--ledger", ledger) == 0
    assert recon("run") == 0
    assert results_are_the_expected_ones(tmp_path)


# ---------------------------------------------------------------- comparing with compare.sql


def test_sql_comparison_gives_the_same_results_csv(recon, tmp_path):
    assert recon("ingest", *FILES) == 0
    assert recon("run", "--sql") == 0
    assert results_are_the_expected_ones(tmp_path)


def test_sql_and_python_agree_also_on_cases_the_provided_files_do_not_have(recon, tmp_path):
    """Duplicates in core, identical ones, one without a partner, all five fields different."""
    core = (
        "loan_id,customer_name,currency,principal,interest_rate,maturity_date,status\n"
        "A,x,EUR,1.00,1,2030-01-01,ACTIVE\n"
        "A,x,EUR,1.00,1,2030-01-01,ACTIVE\n"
        "B,x,EUR,1.00,1,2030-01-01,ACTIVE\n"
        "B,x,EUR,2.00,1,2030-01-01,ACTIVE\n"
        "C,x,EUR,1.00,1,2030-01-01,ACTIVE\n"
        "D,x,,,,,\n"
    )
    ledger = (
        "LoanRef;Customer;Maturity;Ccy;Outstanding;Rate;State\n"
        "A;x;01.01.2030;EUR;1,00;0,01;Active\n"
        "C;x;02.02.2031;SEK;2,00;0,02;Closed\n"
        "D;x;;;;;\n"
        "E;x;01.01.2030;EUR;1,00;0,01;Active\n"
        "E;x;01.01.2030;EUR;1,00;0,01;Active\n"
    )
    (tmp_path / "core.csv").write_text(core, encoding="utf-8")
    (tmp_path / "ledger.csv").write_text(ledger, encoding="utf-8")
    assert recon("ingest", "--core", "core.csv", "--ledger", "ledger.csv") == 0
    assert recon("run", "--output", "python.csv") == 0
    assert recon("run", "--sql", "--output", "sql.csv") == 0

    decided_in_python = (tmp_path / "python.csv").read_text(encoding="utf-8")
    assert decided_in_python == (tmp_path / "sql.csv").read_text(encoding="utf-8")
    assert decided_in_python.splitlines()[1:] == [
        "A,DUPLICATE,",
        "B,DUPLICATE,",
        "C,MISMATCH,currency;principal;interest_rate;maturity_date;status",
        "D,MATCH,",
        "E,DUPLICATE,",
    ]
    columns = "loan_id, status, mismatched_fields, core_fingerprint, ledger_fingerprint"
    runs = [
        query(tmp_path, f"SELECT {columns} FROM recon_result WHERE run_id = {run_id} ORDER BY 1")
        for run_id in (1, 2)
    ]
    assert runs[0] == runs[1]
