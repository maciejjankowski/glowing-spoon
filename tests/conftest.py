from pathlib import Path

import pytest

from recon.main import main

DATA = Path(__file__).parent.parent / "data"
CORE_FILE = DATA / "core_loans.csv"
LEDGER_FILE = DATA / "ledger_loans.csv"
EXPECTED_RESULTS = Path(__file__).with_name("expected_results.csv")


@pytest.fixture
def recon(tmp_path, monkeypatch):
    """Run the command line in an empty folder: recon("run") -> exit code."""
    monkeypatch.chdir(tmp_path)
    return lambda *arguments: main([str(argument) for argument in arguments])
