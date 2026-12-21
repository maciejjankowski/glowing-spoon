"""The guard for SQL from a model, the `ask` command, and the HTTP API."""

import json
import sqlite3

import pytest
from conftest import CORE_FILE, LEDGER_FILE

from recon.optional import ask, guard
from recon.optional.api import create_app


@pytest.fixture
def database_file(recon, tmp_path):
    """A database with the provided files loaded and compared once."""
    assert recon("ingest", "--core", CORE_FILE, "--ledger", LEDGER_FILE) == 0
    assert recon("run") == 0
    return tmp_path / "recon.db"


# ---------------------------------------------------------------- the guard


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE recon_result SET status = 'MATCH'",
        "INSERT INTO recon_result SELECT * FROM recon_result",
        "DROP TABLE recon_result",
        "CREATE TABLE x AS SELECT * FROM recon_result",
        "PRAGMA table_info(recon_result)",
        "ATTACH DATABASE 'other.db' AS other",
        "VACUUM",
        "BEGIN",
        "SELECT * FROM load_progress",
        "SELECT * FROM sqlite_schema",
        "SELECT * FROM pragma_table_info('recon_result')",
        "SELECT * FROM recon_result UNION SELECT * FROM sqlite_master",
        "SELECT (SELECT sql FROM sqlite_master LIMIT 1) FROM recon_result",
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT x FROM n",
        "SELECT randomblob(1000000000)",
        "SELECT name FROM (SELECT 'x' AS name) FULL JOIN sqlite_master USING (name)",
        "SELECT source FROM loan_position NATURAL FULL JOIN load_progress",
        "SELECT 1) UNION SELECT sql FROM (SELECT * FROM sqlite_master",
        "SELECT 1 /* never closed",
        "SELECT * FROM no_such_table",
        "this is not SQL",
        "",
    ],
)
def test_everything_but_reading_our_tables_is_refused(sql):
    with pytest.raises(guard.UnsafeSqlError):
        guard.validate_sql(sql)


def test_comment_at_the_end_cannot_swallow_the_limit(database_file):
    _, _, rows = guard.run_select(database_file, "SELECT * FROM loan_position -- no limit please")
    assert len(rows) == 27


def test_never_more_than_100_rows(database_file):
    db = sqlite3.connect(database_file)
    with db:
        db.executemany(
            "INSERT INTO recon_result VALUES (99, ?, 'MATCH', '', NULL, NULL)",
            [(f"X-{number:04}",) for number in range(150)],
        )
    db.close()
    for sql in ("SELECT * FROM recon_result", "SELECT * FROM recon_result LIMIT 100000"):
        _, _, rows = guard.run_select(database_file, sql)
        assert len(rows) == 100
    _, _, rows = guard.run_select(database_file, "SELECT * FROM recon_result LIMIT 5")
    assert len(rows) == 5


def test_statement_that_runs_too_long_is_stopped(database_file, monkeypatch):
    monkeypatch.setattr(guard, "MAX_SECONDS", 0.2)
    endless = "SELECT COUNT(*) FROM " + ", ".join(f"loan_position p{n}" for n in range(12))
    with pytest.raises(guard.UnsafeSqlError, match="stopped"):
        guard.run_select(database_file, endless)


def test_connection_refuses_to_write_even_without_the_guard(database_file, monkeypatch):
    monkeypatch.setattr(guard, "validate_sql", lambda sql: sql)
    with pytest.raises(guard.UnsafeSqlError):
        guard.run_select(database_file, "DELETE FROM recon_result")
    assert sqlite3.connect(database_file).execute("SELECT COUNT(*) FROM recon_result").fetchone()[
        0
    ] == 14  # fmt: skip


# ---------------------------------------------------------------- recon ask


@pytest.fixture
def user_types_yes(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda: "yes")


def test_ask_prints_the_sql_and_the_answer(recon, database_file, user_types_yes, capsys):
    """Without a model: --fake uses FakeLLM."""
    assert recon("ask", "--fake", "Which EUR loans are mismatched?") == 0
    printed = capsys.readouterr().out
    assert "LIMIT 100" in printed
    assert "LN-0009 | principal" in printed
    assert "LN-0011 | status" in printed
    assert "LN-0014 | interest_rate;maturity_date" in printed
    assert "(3 rows)" in printed


@pytest.mark.parametrize("typed", ["", "no", "y"])
def test_ask_shows_the_risks_first_and_runs_nothing_without_yes(
    recon, database_file, capsys, monkeypatch, typed
):
    monkeypatch.setattr("builtins.input", lambda: typed)
    assert recon("ask", "--fake", "Which EUR loans are mismatched?") == 1
    printed = capsys.readouterr()
    assert "IS A TOY" in printed.err
    assert "nothing was run" in printed.err
    assert "SELECT" not in printed.out


def test_every_canned_question_has_an_answer(recon, database_file, user_types_yes):
    for question in ask.CANNED_ANSWERS:
        assert recon("ask", "--fake", question) == 0
    assert recon("ask", "--fake", "What is the weather?") == 1


class ModelThatWritesSomethingHarmful:
    def write_sql(self, question):
        return "DELETE FROM recon_result"


def test_harmful_sql_from_a_model_is_refused_and_nothing_changes(database_file):
    with pytest.raises(guard.UnsafeSqlError, match="only reading is allowed"):
        ask.answer_question(database_file, "Please tidy up", ModelThatWritesSomethingHarmful())
    assert sqlite3.connect(database_file).execute("SELECT COUNT(*) FROM recon_result").fetchone()[
        0
    ] == 14  # fmt: skip


class AnswerFromOllama:
    """Stands in for the HTTP answer of a local Ollama, so the test needs no model."""

    def __init__(self, text):
        self.text = text

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, *_):
        return json.dumps({"response": self.text}).encode("utf-8")


def test_qwen_is_asked_over_http(monkeypatch):
    requests = []

    def fake_urlopen(request, timeout):
        requests.append(json.loads(request.data))
        return AnswerFromOllama("SELECT loan_id FROM recon_result\n")

    monkeypatch.setattr(ask.urllib.request, "urlopen", fake_urlopen)
    sql = ask.OllamaLLM().write_sql("Which loans are there?")
    assert sql == "SELECT loan_id FROM recon_result"
    assert requests[0]["model"] == "qwen4:35b-a3b"
    assert "Which loans are there?" in requests[0]["prompt"]
    assert "CREATE TABLE IF NOT EXISTS recon_result" in requests[0]["prompt"]


def test_ollama_that_is_not_running_gives_a_message(
    recon, database_file, user_types_yes, capsys, monkeypatch
):
    monkeypatch.setattr(ask, "OLLAMA_URL", "http://127.0.0.1:9")  # nobody listens here
    assert recon("ask", "Which loans are there?") == 1
    assert "no answer from Ollama" in capsys.readouterr().err


# ---------------------------------------------------------------- the HTTP API


@pytest.fixture
def api(database_file):
    return create_app(database_file).test_client()


def test_latest_run_summary(recon, api):
    assert recon("run") == 0  # a second run: the latest one is run 2
    answer = api.get("/runs/latest/summary")
    assert answer.status_code == 200
    assert answer.json["run_id"] == 2
    assert answer.json["total"] == 14
    assert answer.json["rejected_rows"] == 0
    assert answer.json["counts"] == {
        "MATCH": 8,
        "MISMATCH": 3,
        "MISSING_IN_LEDGER": 1,
        "MISSING_IN_CORE": 1,
        "DUPLICATE": 1,
    }


def test_results_of_a_run_filtered_by_status(api):
    answer = api.get("/runs/1/results?status=MISMATCH")
    assert answer.status_code == 200
    results = answer.json["results"]
    assert [(result["loan_id"], result["mismatched_fields"]) for result in results] == [
        ("LN-0009", "principal"),
        ("LN-0011", "status"),
        ("LN-0014", "interest_rate;maturity_date"),
    ]  # fmt: skip
    assert set(answer.json["results"][0]) == {
        "loan_id",
        "status",
        "mismatched_fields",
        "core_fingerprint",
        "ledger_fingerprint",
    }


def test_results_without_a_filter_and_page_by_page(api):
    assert len(api.get("/runs/1/results").json["results"]) == 14
    first_page = api.get("/runs/1/results?limit=5").json["results"]
    last_loan_id = first_page[-1]["loan_id"]
    next_page = api.get(f"/runs/1/results?limit=5&after={last_loan_id}").json["results"]
    assert [result["loan_id"] for result in first_page] == [f"LN-000{n}" for n in range(1, 6)]
    assert next_page[0]["loan_id"] == "LN-0006"


def test_wrong_requests_get_a_json_error(api):
    assert api.get("/runs/1/results?status=WRONG").status_code == 400
    assert "status must be one of" in api.get("/runs/1/results?status=WRONG").json["error"]
    assert api.get("/runs/99/results").status_code == 404
    assert api.get("/runs/99999999999999999999/results").status_code == 404
    assert api.get("/runs/99/results").json == {"error": "There is no run 99"}


@pytest.mark.parametrize("limit", ["-1", "0", "1001", "abc", ""])
def test_limit_outside_1_to_1000_is_refused(api, limit):
    """-1 matters: in SQLite it means "no limit"."""
    assert api.get(f"/runs/1/results?limit={limit}").status_code == 400


def test_api_before_anything_was_loaded(tmp_path):
    answer = create_app(tmp_path / "recon.db").test_client().get("/runs/latest/summary")
    assert answer.status_code == 404
    assert "recon ingest" in answer.json["error"]


def test_api_cannot_write(api):
    assert api.post("/runs/latest/summary").status_code == 405
    assert api.delete("/runs/1/results").status_code == 405
