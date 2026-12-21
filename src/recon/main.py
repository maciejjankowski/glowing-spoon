"""The command line. It ties the two steps together: load.py first, compare.py second.

The logic is in load.py and compare.py. They use two modules that can be replaced:
files.py (everything that touches files) and database.py (everything that touches the database).

    recon ingest --core data/core_loans.csv --ledger data/ledger_loans.csv
    recon run

Exit code 0: the command did its job (differences between the systems are a result, not a
failure). 1: it could not. 2: wrong arguments.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from recon import SOURCES, ReconError
from recon.compare import (
    compare_all_loans,
    count_loans_per_status,
    write_results_csv,
    write_rows_to_investigate_csv,
)
from recon.database import DatabaseError, count_rejected_rows, get_run, open_database
from recon.load import (
    CHUNK_ROWS,
    load_file_into_database,
    start_over_if_last_load_is_complete,
)


def ingest(database_file: Path, core_file: Path, ledger_file: Path, chunk_rows: int) -> None:
    """Step 1: load both files into the database, chunk by chunk.

    After an interrupted load it continues. After a complete one it starts again.
    """
    for path in (core_file, ledger_file):  # before anything is replaced in the database
        if not path.is_file():
            raise ReconError(f"There is no file {path}")
    db = open_database(database_file)
    try:
        start_over_if_last_load_is_complete(db)
        for source, path in zip(SOURCES, (core_file, ledger_file), strict=True):
            rows_stored = load_file_into_database(db, path, source, chunk_rows)
            print(
                f"{source}: {rows_stored} rows stored, {count_rejected_rows(db, source)} rejected"
            )
    finally:
        db.close()
    print(f"Stored in {database_file}. Next: recon run")


def stop_if_there_is_no_database(database_file: Path) -> None:
    if not database_file.is_file():
        raise ReconError(f"There is no database {database_file} yet. Start with: recon ingest")


def run(database_file: Path, results_file: Path, use_sql: bool) -> None:
    """Step 2: compare what was loaded, store the results, write results.csv and, next to it,
    rows_to_investigate.csv.

    use_sql: decide with the one statement in compare.sql and not in Python. Same results.
    """
    stop_if_there_is_no_database(database_file)
    investigate_file = results_file.with_name("rows_to_investigate.csv")
    db = open_database(database_file)
    try:
        run_id = compare_all_loans(db, use_sql)
        write_results_csv(db, run_id, results_file)
        write_rows_to_investigate_csv(db, investigate_file)
        counts = count_loans_per_status(db, run_id)
        rejected_rows = get_run(db, run_id)["rejected_rows"]
    finally:
        db.close()
    print(f"Run {run_id}")
    for status, loans in counts.items():
        print(f"  {status:<18}{loans:>9}")
    print(f"  {'total':<18}{sum(counts.values()):>9}")
    print(f"Written: {results_file}")
    print(f"Written: {investigate_file}")
    if rejected_rows > 0:
        print(f"{rejected_rows} rows could not be read. Their loans were not compared.")


def ask(database_file: Path, question: str, use_fake: bool) -> None:
    """Answer a question about the results. The SQL is printed too, so it can be checked."""
    from recon.optional.ask import (
        FakeLLM,
        OllamaLLM,
        answer_question,
        warn_and_ask_for_confirmation,
    )

    stop_if_there_is_no_database(database_file)
    warn_and_ask_for_confirmation()
    sql, columns, rows = answer_question(
        database_file, question, FakeLLM() if use_fake else OllamaLLM()
    )
    print(sql)
    print()
    print(" | ".join(columns))
    for row in rows:
        print(" | ".join("" if value is None else str(value) for value in row))
    print(f"({len(rows)} rows)")


def serve(database_file: Path, host: str, port: int) -> None:
    """Start the HTTP API. Only this command needs Flask."""
    from recon.optional.api import create_app

    create_app(database_file).run(host=host, port=port)


def at_least_one(text: str) -> int:
    number = int(text)
    if number < 1:
        raise ValueError
    return number


def read_command_line(argv: list[str] | None) -> argparse.Namespace:
    """`recon ingest --core A --ledger B` -> args.command == "ingest", args.core == Path("A")"""
    parser = argparse.ArgumentParser(prog="recon", description="Loan reconciliation")
    parser.add_argument("--db", type=Path, default=Path("recon.db"), help="SQLite file")
    commands = parser.add_subparsers(dest="command", required=True)

    ingest_command = commands.add_parser("ingest", help="load both files into the database")
    ingest_command.add_argument("--core", type=Path, required=True)
    ingest_command.add_argument("--ledger", type=Path, required=True)
    ingest_command.add_argument("--chunk-rows", type=at_least_one, default=CHUNK_ROWS)

    run_command = commands.add_parser("run", help="compare the loaded files")
    run_command.add_argument("--output", type=Path, default=Path("results.csv"))
    run_command.add_argument(
        "--sql", action="store_true", help="compare with the one statement in compare.sql"
    )

    ask_command = commands.add_parser("ask", help="answer a question about the results")
    ask_command.add_argument("question")
    ask_command.add_argument("--fake", action="store_true", help="canned answers, no model")

    serve_command = commands.add_parser("serve", help="start the HTTP API (needs Flask)")
    serve_command.add_argument("--host", default="127.0.0.1", help="0.0.0.0 in a container")
    serve_command.add_argument("--port", type=int, default=8000)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = read_command_line(argv)
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        if args.command == "ingest":
            ingest(args.db, args.core, args.ledger, args.chunk_rows)
        if args.command == "run":
            run(args.db, args.output, use_sql=args.sql)
        if args.command == "ask":
            ask(args.db, args.question, use_fake=args.fake)
        if args.command == "serve":
            serve(args.db, args.host, args.port)
    except (ReconError, OSError, DatabaseError, ImportError) as error:
        logging.getLogger("recon").error("failed error=%s", type(error).__name__)
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
