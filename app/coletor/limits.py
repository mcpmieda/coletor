"""Budgets of one diary read; no diary input is read here."""
MAX_HTML_BYTES = 24 * 1024 * 1024
# One message of the isolated browser's worker: the page twice over (JSON escaping), plus its envelope.
MAX_REQUEST_BYTES = 2 * MAX_HTML_BYTES + 64 * 1024
MAX_STUDENTS = 64
MAX_RECORDS = 130_000
MAX_ISSUES = 1000
MAX_NODES = 200_000

# The school year of every request to the Ecossistema and of every Smecel page read. FIXED VALUE, in
# this one place on purpose: the Ecossistema refuses any other year (server/attendance/service-v2.ts
# checks the same number), so a new school year changes this line and the server together.
ACADEMIC_YEAR = 2026
