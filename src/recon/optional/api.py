"""The HTTP API. It only reads what `recon run` stored. It needs the package Flask.

recon serve                                   then, in another terminal:
curl http://127.0.0.1:8000/runs/latest/summary
curl "http://127.0.0.1:8000/runs/1/results?status=MISMATCH"
"""

from __future__ import annotations

from pathlib import Path

from flask import Flask, abort, jsonify, request

from recon import database
from recon.compare import STATUSES, count_loans_per_status

MAX_RESULTS_PER_PAGE = 1000


def create_app(database_file: Path) -> Flask:
    app = Flask("recon")

    def open_for_this_request():
        """Every request gets its own connection, opened for reading only."""
        if not Path(database_file).is_file():
            abort(404, description="There is no database yet. Start with: recon ingest")
        return database.open_database_for_reading(database_file)

    @app.get("/runs/latest/summary")
    def latest_run_summary():
        db = open_for_this_request()
        try:
            run = database.get_run(db)
            if run is None:
                abort(404, description="There is no run yet. Start with: recon run")
            counts = count_loans_per_status(db, run["run_id"])
        finally:
            db.close()
        return jsonify(run | {"counts": counts, "total": sum(counts.values())})

    @app.get("/runs/<int(max=999999999):run_id>/results")
    def results_of_run(run_id: int):
        """?status=MISMATCH  only this status
        ?limit=50          at most this many, 1 to 1000
        ?after=LN-0050     the next page: loans behind this loan id
        """
        status = request.args.get("status")
        if status is not None and status not in STATUSES:
            abort(400, description=f"status must be one of: {', '.join(STATUSES)}")
        limit = request.args.get("limit", str(MAX_RESULTS_PER_PAGE))
        if not limit.isdecimal() or not 1 <= int(limit) <= MAX_RESULTS_PER_PAGE:
            abort(400, description=f"limit must be a number from 1 to {MAX_RESULTS_PER_PAGE}")
        after_loan_id = request.args.get("after", "")

        db = open_for_this_request()
        try:
            if database.get_run(db, run_id) is None:
                abort(404, description=f"There is no run {run_id}")
            results = database.list_results(db, run_id, status, after_loan_id, int(limit))
        finally:
            db.close()
        return jsonify({"run_id": run_id, "results": results})

    @app.errorhandler(400)
    @app.errorhandler(404)
    def error_as_json(error):
        return jsonify({"error": error.description}), error.code

    return app
