# Loan reconciliation

Compares the loan export of the Core Loan System with the General Ledger and reports where they
disagree. Covers R1 to R4 and O1 to O4.

## Result for the provided files

| Status | Loans | |
|---|---|---|
| MATCH | 8 | |
| MISMATCH | 3 | LN-0009 principal, LN-0011 status, LN-0014 interest_rate and maturity_date |
| MISSING_IN_LEDGER | 1 | LN-0008 |
| MISSING_IN_CORE | 1 | LN-0013 |
| DUPLICATE | 1 | LN-0007, twice in the ledger with different amounts |

`tests/expected_results.csv` holds this result. It was worked out from the two files, not with the
tool. A test compares the tool's output with it.

## Install, run, test

Python 3.11 or newer. Loading, comparing and `recon ask` use only the standard library. Flask is
needed for the HTTP API, `pytest` for the tests.

```bash
python -m venv .venv
source .venv/bin/activate                # Windows: .venv\Scripts\activate
pip install -r requirements.txt          # flask, pytest
pip install --no-deps -e .               # adds the `recon` command

pytest                                   # from the repository root

recon ingest --core data/core_loans.csv --ledger data/ledger_loans.csv
recon run
```

Without installing: set `PYTHONPATH=src` and use `python -m recon` in place of `recon`.
With uv: `uv sync`, then `uv run recon ...`.

The tests of the rules are the examples in the docstrings of the source files
(doctest); `pytest` runs them. `tests/` holds the cases that need a broken file, an interrupted
load, a model or the HTTP API.

`recon run` stores the results in `recon.db`, writes `results.csv` and prints the count per
status. It also writes `rows_to_investigate.csv`, see below. To look into the database: `sqlite3 recon.db`, or from Python 3.12 on
`python -m sqlite3 recon.db "SELECT * FROM recon_result"`.

| Table | Holds |
|---|---|
| `recon_result` | `run_id`, `loan_id`, `status`, `mismatched_fields`, `core_fingerprint`, `ledger_fingerprint` |
| `recon_run` | one row per reconciliation |
| `loan_position` | every readable row of both exports: source, line number, the row as received, the five comparable values, the fingerprint |
| `row_to_investigate` | rows that could not be read, and rows that look odd: source, line number, loan id, reason |
| `load_progress` | per export: the last line stored, and whether the load finished |

## Code

| File | Does |
|---|---|
| `src/recon/main.py` | the command line: runs step 1 (`ingest`), then step 2 (`run`) |
| `src/recon/load.py` | logic of step 1: the formats of the two systems, rounding, fingerprint |
| `src/recon/compare.py` | logic of step 2: the rule that gives every loan one status |
| `src/recon/files.py` | everything that touches files: reads CSV in chunks, writes CSV |
| `src/recon/database.py` | everything that touches the database; with `tables.sql` and `compare.sql` it holds all SQL of the two steps |
| `src/recon/optional/api.py` | the HTTP API (O1) |
| `src/recon/optional/ask.py` | ask the data (O3): question, model, SQL |
| `src/recon/optional/guard.py` | checks SQL from the model before it runs |

`load.py` and `compare.py` contain no SQL and no file handling. To read from something other
than CSV files, replace `files.py`. To use another database, replace `database.py` and the
two `.sql` files. In both cases the functions keep their names and what they return.

`load.py` turns the values of both exports into the same form (`make_core_row_comparable`,
`make_ledger_row_comparable`) and stores a fingerprint with every row: the SHA-256 of

```
[["currency","SEK"],["principal","1500000.00"],["interest_rate","3.2500"],["maturity_date","2027-04-03"],["status","ACTIVE"]]
```

`compare.py` reads the rows of both systems sorted by loan id and decides in `decide_status`:

```
several rows in one system   -> DUPLICATE
no row in the ledger         -> MISSING_IN_LEDGER
no row in core               -> MISSING_IN_CORE
fingerprints are equal       -> MATCH
otherwise                    -> MISMATCH, with the fields that differ
```

`recon run --sql` decides the same with the one statement in `compare.sql`. The tests check
that both ways store the same results.

## HTTP API (O1)

```bash
recon serve                              # http://127.0.0.1:8000
curl http://127.0.0.1:8000/runs/latest/summary
curl "http://127.0.0.1:8000/runs/1/results?status=MISMATCH"
```

It only reads. `limit` (1 to 1000) and `after=<loan id>` give the results page by page. There is no
login, and it runs on Flask's development server.

## Container (O2)

```bash
docker compose run --rm tests            # the tests
docker compose up api                    # load, compare, then serve port 8000
```

## Ask the data (O3)

```bash
recon ask --fake "Which EUR loans are mismatched?"      # canned answers, needs no model

ollama pull qwen4:35b-a3b                               # once, 35 GB
recon ask "Which EUR loans are mismatched?"
```

The command always shows the risks first and runs only after `yes` is typed. There is no option to
skip this: it is not meant for production.

`--fake` knows two questions and lists them when asked anything else. Without it the command uses
one model, Qwen (`qwen4:35b-a3b`), in a local [Ollama](https://ollama.com). The
model gets the question and the table definitions, not the data, and is told to return pure SQL
for SQLite. The SQL is printed above the answer.

Both sit behind the interface `SqlWriter`, a class with one function: `OllamaLLM` and `FakeLLM`.
The tests need neither Ollama nor an API key.

`validate_sql` lets SQLite prepare the statement without running it. SQLite reports every table,
function and action the statement would use, and anything that is not on a list of allowed ones is
refused. The statement then runs on a read-only connection, for at most 5 seconds, and returns at
most 100 rows.

WARNING: `guard.py` IS A TOY FOR THIS EXERCISE. DO NOT USE IT IN PRODUCTION. It has had no security
review. The top of the file lists the known risks; production note 12 says what is needed instead.

## What the provided files contain

| In the files | Handling |
|---|---|
| The core file starts with a byte order mark | read as `utf-8-sig` |
| `12 500 000,00` (LN-0004) uses no-break spaces between thousands | any whitespace is accepted, in groups of three |
| `125000.125` (LN-0005) against `125 000,13` | `Decimal` read from the text, rounded half-up |
| Rate `3.25` in core, `0,0325` in the ledger | the ledger rate is multiplied by 100, then rounded |
| Key ` ln-0012 ` | trimmed and upper-cased; the row as received is kept |
| LN-0007 twice in the ledger | DUPLICATE, not compared, both rows kept |
| LN-0010 has no rate in either file | missing equals missing |
| LN-0011 has no status in the ledger | missing against present is a difference |
| `"Fjord Energy, ASA"` contains a comma | read with the `csv` module |
| Column names and order differ | columns are found by name |

## Large files and restarts

`ingest` stores the rows in chunks of 100,000 (`--chunk-rows`). With every chunk it saves the
number of the last stored line, in the same transaction as the rows.

- If a load is interrupted, the same command continues behind the last stored line.
- A line cannot be stored twice: (source, line number) is the key of the table.
- Nothing is compared while loading, so a duplicate whose rows are in different chunks is found
  like any other.
- Before it continues, `ingest` checks that the last stored line is still the same row in the file.
  If lines were added or removed further up, it stops. A changed value further up is not noticed.
- After a complete load, `ingest` starts again: it replaces the stored rows, so a changed file or a
  changed rule takes effect. The results of earlier runs stay.

Measured on a laptop with 2,000,000 generated loans per system: 49 s to load, 8 s to compare,
380 MB of memory while loading. The generator is not in this repository. I have not measured beyond
that.

## Rows to investigate

One bad row does not stop the others. `rows_to_investigate.csv` lists source, line, loan id and
reason. The column `compared` tells two kinds apart:

- `no`: the row could not be read, for example because of an invalid date. Its loan is left out of
  `results.csv`; otherwise it would be reported as missing. The summary says how many such rows
  there are. If such a row has no loan id, its loan can still appear as missing.
- `yes`: the row was compared, but is written in an unusual way. In the provided files these are
  LN-0004 (no-break spaces in the amount) and LN-0012 (key ` ln-0012 `). Both match by the rules;
  why they are written differently is a question for the ledger. At most 100 such rows are listed
  per chunk, in case a whole file is written that way; the log has the full count.

After a file is corrected, run `recon ingest` and `recon run` again. A file with a missing column
or an unknown encoding cannot be read at all and stops the load.

## Assumptions and open questions

- A key that appears more than once in one system is a DUPLICATE, also when the rows are
  identical, when one of them would match, or when the other system has no row.
- The files carry no business date and no totals, so the tool cannot tell whether a file is
  complete or from the same cutoff as the other. Every "missing" result assumes they are.
- LN-0003 is ACTIVE after its maturity date and LN-0006 is CLOSED with 450 000 outstanding, in
  both systems. They match, so they are reported as MATCH. I do not know whether that is
  expected.
- The provided files contain no negative numbers, and the brief does not say whether they can
  occur or how they would be rounded. A row with a negative principal or rate
  is not compared and is listed for investigation. I do not know whether a negative rate can
  occur in practice.
- R1 shows a comma-separated header and says "fields separated by `;`". `results.csv` uses
  commas between columns and semicolons inside `mismatched_fields`.
- "50M rows/day" is read as per system.
- Status and currency are compared as text and not checked against a list of valid codes.
- The loan id in `results.csv` is trimmed and upper-cased.
- The fingerprint covers the five compared fields, not the loan id. A system with no row for a
  loan, or with several, has no fingerprint in the result.
- One database file holds the rows of one pair of exports. To keep the rows of several days, use
  one file per day: `recon --db 2026-12-21.db ingest ...`, `recon --db 2026-12-21.db run`.
- Exit code 0 means the command ran; differences between the systems are not an error.

## Logging (R3)

To stderr, as `key=value`. Values from the files (names, amounts) are not logged.

- INFO: each chunk stored (last line), each export loaded (rows), each run (count per status).
- WARNING: rows to investigate (count, first line), an interrupted load continued, an empty export, a run without any match.
- ERROR: a command that failed, with the kind of error. The reason follows as `error: ...`.

## Production notes (R4)

1. Scheduling: an orchestrator starts the run when both files for a business date have arrived, and alerts when one is late.
2. Storage: exports are kept unchanged in object storage, then loaded into raw tables partitioned by business date. Amounts as exact decimals.
3. Scale: at 50M rows the comparison is a grouping by loan id and belongs in the warehouse as SQL. `compare.sql` is that statement for SQLite; it would need adapting to the warehouse's SQL. Parsing the regional formats happens before that, in the processing pipeline.
4. The Python rules stay as the reference; a test runs both implementations on the same data, as it does here.
5. Reruns: a run is identified by business date, file checksums and rule version, and replaces its own partition.
6. Completeness: rows read must equal rows stored plus rows rejected, and there must be one result per distinct key, before a result is published.
7. Bad rows go to a separate table with the reason, as here. The run stops if more than an agreed share is bad.
8. Monitoring: row counts per source, share of rejected rows, match rate, duplicates, age of the last successful run; alerts on change against previous days.
9. Access: customer names are personal data. Restricted columns, retention rules, audit log.
10. Secrets: none in code or configuration; workload identity or a secret manager.
11. CI/CD: lint, tests and a run on sample data for every pull request; one artifact promoted from test to production.
12. SQL from a model: not with the home-made `guard.py`. The assistant gets its own database user that can only read a few views, with a time and cost limit set in the database. The SQL is checked by a maintained library (for example `sql-data-guard` or a parser such as `sqlglot`; I have not evaluated them), and every question and statement is logged. A security review comes before the first real use.

## Not included

- Loading in parallel, a tolerance for amounts, valid-value lists for status and currency.

## Use of AI

Built with an AI coding assistant, as the brief allows.
