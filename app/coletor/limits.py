"""Budgets of one diary read; no diary input is read here."""
MAX_HTML_BYTES = 24 * 1024 * 1024
# One message of the isolated browser's worker: the page twice over (JSON escaping), plus its envelope.
MAX_REQUEST_BYTES = 2 * MAX_HTML_BYTES + 64 * 1024
MAX_STUDENTS = 64
MAX_RECORDS = 130_000
MAX_ISSUES = 1000
MAX_NODES = 200_000

# The year of the first question to the Ecossistema at each opening; its answer says which years there
# are and what to read of each (agenda.py). FIXED VALUE that never changes with a new school year: the
# first one of the Ecossistema, where it stays for good.
FIRST_YEAR = 2026
