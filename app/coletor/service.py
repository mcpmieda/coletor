"""Reads one diary page into a snapshot, in memory."""
from pathlib import Path
from .models import plain
from .parser import parse_annual_html
from .limits import MAX_HTML_BYTES

ROOT = Path(__file__).resolve().parents[2]


def read_diary(html: str, class_id: str, year: int) -> dict:
    """The snapshot of one class's diary as plain data: its students, records and issues."""
    if not isinstance(html, str) or len(html.encode("utf-8")) > MAX_HTML_BYTES:
        raise ValueError("Diário inválido ou acima de 24 MiB.")
    if not isinstance(class_id, str) or not class_id.strip() or len(class_id) > 80:
        raise ValueError("Confira o código da turma.")
    if type(year) is not int or not 2000 <= year <= 2100:
        raise ValueError("Informe um ano entre 2000 e 2100.")
    return plain(parse_annual_html(html, class_id.strip(), year))
