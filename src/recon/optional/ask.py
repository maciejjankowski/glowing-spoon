"""Ask the data: a language model writes SQL for a question, the guard checks it, then it runs.

    recon ask "Which EUR loans are mismatched?"             Qwen in a local Ollama
    recon ask --fake "Which EUR loans are mismatched?"      canned answers, no model needed

Before anything runs, the command shows the risks and waits for "yes".
The model sees the question and the table definitions. It never sees the data.
Whatever it writes goes through guard.validate_sql before anything is executed.

The examples in this file are tests: `pytest` runs every line that starts with >>>.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Protocol

from recon import ReconError, database
from recon.optional import guard

MODEL = "qwen4:35b-a3b"
OLLAMA_URL = "http://localhost:11434"

WARNING = """\
WARNING: `recon ask` IS A TOY. DO NOT USE IT IN PRODUCTION OR ON REAL CUSTOMER DATA.
- The SQL is written by a language model. The answer can be wrong: read the SQL before you use it.
- The answer can contain personal data: the tables hold customer names.
- The check that keeps the SQL read-only is home-made and has had no security review.
- A statement can use a lot of memory. Time (5 seconds) and rows (100) are limited, memory is not.
- There is no login and no record of who asked what.
"""

# The questions FakeLLM can answer.
CANNED_ANSWERS = {
    "Which EUR loans are mismatched?": (
        "SELECT r.loan_id, r.mismatched_fields FROM recon_result r "
        "JOIN loan_position p ON p.loan_id = r.loan_id AND p.source = 'core' "
        "WHERE r.run_id = (SELECT MAX(run_id) FROM recon_result) "
        "AND r.status = 'MISMATCH' AND p.currency = 'EUR' ORDER BY r.loan_id"
    ),
    "How many loans are there per status?": (
        "SELECT status, COUNT(*) AS loans FROM recon_result "
        "WHERE run_id = (SELECT MAX(run_id) FROM recon_result) GROUP BY status ORDER BY status"
    ),
}


class LlmError(ReconError):
    """The model could not answer."""


class NotConfirmedError(ReconError):
    """The user did not accept the risks. Nothing was run."""


def warn_and_ask_for_confirmation() -> None:
    """Show the risks, then wait for "yes". Anything else raises NotConfirmedError.

    There is no option to skip this, on purpose: the command is not meant for production.
    The text goes to stderr, so that it does not end up in a file with the answer.
    """
    print(WARNING, file=sys.stderr)
    print("Type yes to continue: ", end="", file=sys.stderr, flush=True)
    try:
        answer = input()
    except EOFError:  # nobody is there to answer, for example in a script
        answer = ""
    if answer.strip().lower() != "yes":
        raise NotConfirmedError("not confirmed, nothing was run")


class SqlWriter(Protocol):
    """The interface every model is used through: it gets a question and returns SQL.

    To use another provider, write a class with this one function.
    """

    def write_sql(self, question: str) -> str: ...


class FakeLLM:
    """Canned answers, so that `recon ask --fake` works without a model or an API key.

    >>> FakeLLM().write_sql("How many loans are there per status?")[:23]
    'SELECT status, COUNT(*)'
    >>> FakeLLM().write_sql("What is the weather?")
    Traceback (most recent call last):
        ...
    recon.optional.ask.LlmError: --fake only knows these questions:
      Which EUR loans are mismatched?
      How many loans are there per status?
    """

    def write_sql(self, question: str) -> str:
        if question not in CANNED_ANSWERS:
            raise LlmError("--fake only knows these questions:\n  " + "\n  ".join(CANNED_ANSWERS))
        return CANNED_ANSWERS[question]


class OllamaLLM:
    """Qwen, running in Ollama on this machine. Nothing leaves the machine."""

    def write_sql(self, question: str) -> str:
        request = urllib.request.Request(
            f"{OLLAMA_URL}/api/generate",
            data=json.dumps(
                {
                    "model": MODEL,
                    "prompt": write_prompt(question),
                    "stream": False,
                    "options": {"temperature": 0},  # the same question gives the same SQL
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                answer = json.load(response)["response"]
        except urllib.error.HTTPError as error:
            raise LlmError(
                f"Ollama refused (HTTP {error.code}). Is the model there? ollama pull {MODEL}"
            ) from None
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as error:
            raise LlmError(
                f"no answer from Ollama at {OLLAMA_URL} ({type(error).__name__}). "
                "Without Ollama: recon ask --fake"
            ) from None
        return answer.strip()


def write_prompt(question: str) -> str:
    """Tell the model which tables exist, so that it does not have to invent them."""
    return (
        "You translate a question into one SQLite SELECT statement.\n"
        "These are the tables:\n\n"
        f"{database.TABLES_FILE.read_text(encoding='utf-8')}\n"
        "recon_result.status is one of MATCH, MISMATCH, MISSING_IN_LEDGER, MISSING_IN_CORE, "
        "DUPLICATE.\n"
        "recon_result.mismatched_fields names the fields that differ, for example "
        "'interest_rate;maturity_date'. Use it for questions about differences.\n"
        "recon_result holds every run: use only the rows with the highest run_id.\n"
        "recon_result has no currency: join loan_position on loan_id and on one source, "
        "otherwise every loan appears twice.\n"
        "principal and interest_rate are TEXT: use CAST(... AS REAL) to sort or add them up.\n"
        "Return pure SQL for SQLite and nothing else: one statement, no Markdown, no code block, "
        "no explanation.\n\n"
        f"Question: {question}\n"
    )


def answer_question(
    database_file: Path, question: str, llm: SqlWriter
) -> tuple[str, list[str], list[tuple]]:
    """Return (the SQL that ran, column names, rows). At most 100 rows."""
    sql_from_the_model = llm.write_sql(question)
    return guard.run_select(database_file, sql_from_the_model)
