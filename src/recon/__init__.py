"""Loan reconciliation: core loan system against the general ledger."""

# The two systems that are compared.
SOURCES = ("core", "ledger")

# The compared fields, in the order in which differences are reported.
# Changing a name or the order changes every fingerprint.
COMPARED_FIELDS = ("currency", "principal", "interest_rate", "maturity_date", "status")


class ReconError(Exception):
    """Something the user can fix. The command line shows the message without a traceback."""
