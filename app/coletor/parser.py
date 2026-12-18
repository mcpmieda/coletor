"""Conservative, deterministic HTML reader for annual attendance reports.

Only recognized structure is parsed; missing/ambiguous information is reported,
never guessed. This module does not open pages, follow links, or perform I/O.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date
from html import unescape
from html.parser import HTMLParser
import re
import unicodedata

from .models import AnnualSnapshot, AttendanceRecord, Issue, SnapshotSummary, Student
from .validation import canonical_snapshot_id

from .limits import MAX_HTML_BYTES, MAX_STUDENTS, MAX_RECORDS, MAX_ISSUES, MAX_NODES


class _VolumeExceeded(ValueError):
    def __init__(self, issues=None):
        self.issues = list(issues or [])[:20]
        super().__init__("REPORT_VOLUME_EXCEEDED")

MONTHS = {"FEV": 2, "MAR": 3, "ABR": 4, "MAI": 5, "JUN": 6,
          "JUL": 7, "AGO": 8, "SET": 9, "OUT": 10, "NOV": 11, "DEZ": 12}
MONTH_NUMBERS = tuple(MONTHS.values())
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


@dataclass(slots=True)
class _Node:
    tag: str
    attrs: dict[str, str]
    children: list["_Node | str"] = field(default_factory=list)

    def text(self) -> str:
        return "".join(child if isinstance(child, str) else child.text() for child in self.children)

    def walk(self, tag: str | None = None):
        """Every descendant in document order. One loop over a stack: a generator per level made a
        whole diary (100,000 nodes, read five times) cost over a second."""
        pending = [iter(self.children)]
        while pending:
            for child in pending[-1]:
                if isinstance(child, _Node):
                    if tag is None or child.tag == tag:
                        yield child
                    pending.append(iter(child.children))
                    break
            else:
                pending.pop()


class _TreeReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {})
        self.stack = [self.root]
        self.malformed = False
        self.closed_tags: set[str] = set()
        self.node_count = 0

    def handle_starttag(self, tag, attrs):
        self.node_count += 1
        if self.node_count > MAX_NODES or len(self.stack) > 256:
            raise ValueError("HTML_LIMIT_EXCEEDED")
        attributes = {key: value or "" for key, value in attrs}
        if len(attributes) != len(attrs):
            self.malformed = True
        node = _Node(tag, attributes)
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        if len(self.stack) == 1 or self.stack[-1].tag != tag:
            # Browser recovery is not evidence that an annual export is whole.
            self.malformed = True
            for index in range(len(self.stack) - 1, 0, -1):
                if self.stack[index].tag == tag:
                    self.stack = self.stack[:index]
                    self.closed_tags.add(tag)
                    break
            return
        self.stack.pop()
        self.closed_tags.add(tag)

    def handle_data(self, data):
        self.stack[-1].children.append(data)


# The diary as the browser itself writes it (outerHTML of the report, as the worker captures it):
# plain elements, double-quoted attributes, text and plain comments (the Smecel's diary has one).
# Read with one regular expression, it gives the tree the same events html.parser would, several
# times faster (a class's diary has 200,000 tags). Anything else in the document (a doctype, a
# script, another quoting, a stray "<", a comment with "--" inside) is not read this way at all:
# the whole document goes through html.parser, as before.
_SERIALIZED = re.compile(r'<(/?)([A-Za-z][A-Za-z0-9]*)((?: [A-Za-z][A-Za-z0-9-]*="[^"<>]*")*)>|([^<]+)'
                         r'|(<!--(?!-?>)(?:(?!--)[\s\S])*-->)')
_ATTRIBUTE = re.compile(r' ([A-Za-z][A-Za-z0-9-]*)="([^"<>]*)"')
# Elements whose content html.parser reads as markup like any other (never script, style, title,
# textarea and the like, which it reads as raw text).
_PLAIN_ELEMENTS = frozenset((
    "html body div p span small strong b i em u br hr table thead tbody tfoot tr td th "
    "h1 h2 h3 h4 h5 h6 a ul ol li footer header section article main nav label center font sup sub").split())


def _feed_serialized(tree: "_TreeReader", html: str) -> bool:
    """Feeds a browser-serialized document to the tree; False (tree to be discarded) when the
    document is anything else."""
    position = 0
    for match in _SERIALIZED.finditer(html):
        if match.start() != position:
            return False
        position = match.end()
        closing, name, attributes, text, comment = match.groups()
        if comment is not None:
            continue  # html.parser reads it and gives the tree nothing.
        if text is not None:
            tree.handle_data(unescape(text))
        elif not _feed_tag(tree, closing, name, attributes):
            return False
    return position == len(html)


def _feed_tag(tree: "_TreeReader", closing: str, name: str, attributes: str) -> bool:
    """Feeds one start or end tag of a plain element to the tree; False when it is anything else."""
    tag = name.lower()
    # An entity inside an attribute follows html.parser's own rules ("&ltx" stays as written
    # there, and is "<x" in a text): a diary's class, style, colspan and rowspan never have one.
    if tag not in _PLAIN_ELEMENTS or (attributes and (closing or '&' in attributes)):
        return False
    if closing:
        tree.handle_endtag(tag)
    else:
        tree.handle_starttag(tag, [(key.lower(), value) for key, value in _ATTRIBUTE.findall(attributes)]
                             if attributes else [])
    return True


def _read_tree(html: str) -> "_TreeReader":
    tree = _TreeReader()
    if not _feed_serialized(tree, html):
        tree = _TreeReader()
        tree.feed(html)
        tree.close()
    return tree


def _normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()) if value else ""


# Student card header, located by label rather than by field count: since
# 10/2026 some cards carry an extra trailing value (e.g. a situation badge).
HEADER_LABELS = ("Aluno(a):", "Nascimento:", "Filiação:", "Turma:", "Data da matrícula:")
MAX_EXTRA_HEADER_FIELDS = 3


def _labeled_fields(small: "_Node") -> list[tuple[str, str]]:
    """(label, value) for each <strong>, label = the text right before it."""
    pairs, pending = [], []

    def visit(node):
        for child in node.children:
            if isinstance(child, str):
                pending.append(child)
            elif child.tag == "strong":
                pairs.append((_normalized("".join(pending)), _normalized(child.text())))
                pending.clear()
            else:
                visit(child)
    visit(small)
    return pairs


def _student_header(small: "_Node") -> dict[str, str] | None:
    """Values of the five known labels in their order; trailing extras allowed."""
    pairs = _labeled_fields(small)
    if not len(HEADER_LABELS) <= len(pairs) <= len(HEADER_LABELS) + MAX_EXTRA_HEADER_FIELDS:
        return None
    if [label for label, _ in pairs[:len(HEADER_LABELS)]] != list(HEADER_LABELS):
        return None
    if any(label in HEADER_LABELS for label, _ in pairs[len(HEADER_LABELS):]):
        return None
    return dict(pairs[:len(HEADER_LABELS)])


def _finish(class_id, year, complete, source_format, students, records, issues, identify=True):
    students.sort(key=lambda student: student.source_student_ref)
    records.sort(key=lambda record: (record.source_student_ref, record.date, record.lesson))
    issues.sort(key=lambda issue: (issue.code, issue.source_student_ref or "", issue.date or "", issue.lesson or 0))
    snapshot = AnnualSnapshot(
        schema_version="1.0", snapshot_id="", class_id=str(class_id), year=year,
        source_format=source_format, source_document_complete=complete,
        source_student_refs_durable=False, students=students, records=records, issues=issues,
        summary=SnapshotSummary(len(students), len(records), dict(sorted(Counter(r.state for r in records).items())),
                                sum(i.severity == "error" for i in issues)),
    )
    return replace(snapshot, snapshot_id=canonical_snapshot_id(snapshot)) if identify else snapshot


def parse_annual_html(html: str, class_id: str, year: int, identify: bool = True) -> AnnualSnapshot:
    """Parse one fully captured annual report; return blockers instead of logging.

    ``class_id`` and ``year`` are expected values and must agree with the report.
    A snapshot can be useful for preview while still blocked for transmission.
    No name-to-identity lookup occurs. Empty slots are never interpreted absent.
    """
    issues: list[Issue] = []
    students: list[Student] = []
    records: list[AttendanceRecord] = []

    def issue(code, message, ref=None, when=None, lesson=None, severity="error"):
        if len(issues) >= MAX_ISSUES:
            raise _VolumeExceeded(issues)
        issues.append(Issue(code, severity, message, ref, when, lesson))

    if not isinstance(class_id, str) or not class_id.strip() or type(year) is not int or not 1 <= year <= 9999:
        issue("EXPECTED_SCOPE_INVALID", "Informe turma e ano válidos para a coleta.")
        return _finish(str(class_id or ""), year if type(year) is int else 0, False, "unrecognized", students, records, issues)
    unreadable = _unreadable_document(html)
    if unreadable:
        issue(*unreadable)
        return _finish(class_id, year, False, "unrecognized", students, records, issues)
    try:
        tree = _read_tree(html)
    except (ValueError, RecursionError):
        issue("DOCUMENT_MALFORMED", "O documento HTML não pôde ser lido com segurança.")
        return _finish(class_id, year, False, "unrecognized", students, records, issues)
    structurally_closed = (not tree.malformed and len(tree.stack) == 1
                           and {"html", "body"}.issubset(tree.closed_tags))
    if not structurally_closed:
        issue("DOCUMENT_MALFORMED", "O HTML está incompleto ou sua estrutura não é suportada.")
    login, containers = _login_and_containers(tree)
    if login:
        issue("LOGIN_PAGE", "A captura contém uma página de autenticação.")
        return _finish(class_id, year, False, "login", students, records, issues)

    if containers:
        return _grid_snapshot(containers, class_id, year, structurally_closed, issues, identify)

    issue("REPORT_STRUCTURE_UNSUPPORTED", "O documento não corresponde a uma estrutura anual reconhecida.")
    return _finish(class_id, year, False, "unrecognized", students, records, issues)


def _unreadable_document(html) -> tuple[str, str] | None:
    """(code, message) when the document is empty or above the safe size; None otherwise."""
    if not isinstance(html, str) or not html.strip():
        return "DOCUMENT_EMPTY", "O documento HTML está vazio."
    if len(html.encode("utf-8")) > MAX_HTML_BYTES:
        return "DOCUMENT_TOO_LARGE", "O documento excede o limite seguro de leitura."
    return None


def _login_and_containers(tree: "_TreeReader") -> tuple[bool, list["_Node"]]:
    """Whether the page asks for a password, and its report containers."""
    login, containers = False, []
    for node in tree.root.walk():  # One pass over the document for both questions.
        if node.tag == "input" and node.attrs.get("type", "").lower() == "password":
            login = True
        elif node.tag == "div" and _has_class(node, "container-fluid"):
            containers.append(node)
    return login, containers


def _grid_snapshot(containers, class_id, year, structurally_closed, issues, identify):
    """The grid's snapshot; past the safe volume, the issues alone and no partial preview."""
    try:
        return _parse_smecel_grid(containers, class_id, year, structurally_closed, issues, identify)
    except _VolumeExceeded as error:
        issues.extend(error.issues)
        issues.append(Issue("REPORT_VOLUME_EXCEEDED", "error", "O relatório excede o volume seguro de uma turma; nenhuma prévia parcial foi mantida."))
        return _finish(class_id, year, False, "unrecognized", [], [], issues)


def _direct(node: _Node, tag: str | None = None) -> list[_Node]:
    return [child for child in node.children if isinstance(child, _Node) and (tag is None or child.tag == tag)]


def _has_class(node: _Node, value: str) -> bool:
    return value in node.attrs.get("class", "").split()


def _parse_smecel_grid(containers, class_id, year, structurally_closed, initial_issues, identify=True):
    """Read the observed annual grid. Its visual row position is not identity.

    Evidence for the adapter is a sanitized structural inspection. Raw source
    HTML contains neither structured MAT nor a verified roster-count manifest.
    Reading the grid consequently does NOT certify safe transmission.
    """
    grid = _GridReading(class_id, year, initial_issues)
    if len(containers) != 1:
        grid.issue("REPORT_STRUCTURE_UNSUPPORTED", "A estrutura do relatório anual não pôde ser identificada de forma única.")
        return _finish(class_id, year, False, "unrecognized", grid.students, grid.records, grid.issues)
    report = containers[0]
    grid.synthetic = report.attrs.get("data-report") == "synthetic-smecel-annual-v1"
    source_format = "synthetic-smecel-annual-v1" if grid.synthetic else "smecel-annual-v1"
    cards = grid.report_cards(report)
    for ordinal, card in enumerate(cards, 1):
        grid.read_card(ordinal, card)
    complete = structurally_closed and bool(cards) and not any(i.severity == "error" for i in grid.issues)
    return _finish(class_id, year, complete, source_format, grid.students, grid.records, grid.issues, identify)


def _grid_date(year: int, month: int, day: int) -> str | None:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None  # 30 February: the grid has the position, the calendar has no such day.


class _GridReading:
    """One reading of the annual grid: the students and records read so far, and its issues.
    The cards are read in order, each one whole before the next."""

    def __init__(self, class_id, year, initial_issues):
        self.class_id = class_id
        self.year = year
        self.synthetic = False
        self.issues = list(initial_issues)
        self.students = []
        self.records = []
        self.reported_issue_keys = set()
        self.seen_card_signatures = set()
        self.seen_refs = set()
        self.seen_keys = set()

    def issue(self, code, message, ref=None, when=None, lesson=None, severity="error"):
        # Repeated marks are records, not thousands of duplicate diagnostics.
        # Keep the first location per code/card; full states remain in records.
        key = (code, ref)
        if key in self.reported_issue_keys:
            return
        self.reported_issue_keys.add(key)
        if len(self.issues) >= MAX_ISSUES:
            raise _VolumeExceeded(self.issues)
        self.issues.append(Issue(code, severity, message, ref, when, lesson))

    def report_cards(self, report):
        """The report's student cards, once what the report says of itself is checked."""
        if self.synthetic:
            self.issue("SYNTHETIC_DATA", "Documento demonstrativo com alunos explicitamente sintéticos.", severity="warning")
        cards = [node for node in _direct(report, "div") if any(_has_class(child, "ls-box1") for child in node.walk("div"))]
        if len(cards) > MAX_STUDENTS:
            raise _VolumeExceeded(self.issues)
        if not cards:
            self.issue("ROSTER_EMPTY", "Não foram encontradas fichas anuais na estrutura esperada.")
        if self.synthetic:
            self._check_synthetic_scope(report, len(cards))
        else:
            self.issue("ROSTER_COMPLETENESS_UNVERIFIED", "O HTML não declara o total esperado de fichas; uma captura parcial não pode ser descartada.")
            self.issue("CLASS_ID_UNVERIFIED", "O relatório não fornece vínculo estruturado entre o rótulo da turma e o identificador solicitado.")
        return cards

    def _check_synthetic_scope(self, report, card_count):
        expected_count = report.attrs.get("data-student-count", "")
        if not expected_count.isdigit() or int(expected_count) != card_count:
            self.issue("ROSTER_INCOMPLETE", "A quantidade de fichas não corresponde ao total declarado.")
        if report.attrs.get("data-class-id") != self.class_id:
            self.issue("CLASS_MISMATCH", "A turma do documento difere da turma solicitada.")
        if report.attrs.get("data-year") != str(self.year):
            self.issue("YEAR_MISMATCH", "O ano do documento difere do ano solicitado.")
        if len([node for node in report.walk() if node.attrs.get("data-report-end") == "complete"]) != 1:
            self.issue("REPORT_END_MISSING", "O término do relatório não pôde ser confirmado.")

    def read_card(self, ordinal, card):
        """One student's card: its header, its annual grid and every lesson position in it."""
        ref = self._card_ref(ordinal, card)
        name, class_label = self._card_student(card, ref)
        titles = [node for node in _direct(card, "p") if _has_class(node, "ls-txt-center")]
        expected_title = f"FREQUENCIA ESCOLAR {self.year}"
        if len(titles) != 1 or _normalized(titles[0].text()) != expected_title:
            self.issue("YEAR_MISMATCH", "O título anual está ausente ou apresenta outro ano.", ref)
        rows = self._annual_rows(card, ref)
        if rows is None or not self._grid_headers_readable(rows, ref):
            return
        self._check_lesson_header(rows[1], ref)
        day_rows = self._day_rows(rows, ref)
        legend = self._card_legend(card, ref)
        card_symbols = []
        for cells in day_rows:
            self._read_day(cells, ref, legend, card_symbols)
        signature = (name, class_label, tuple(card_symbols))
        if signature in self.seen_card_signatures:
            self.issue("DUPLICATE_CARD_CONTENT", "Duas fichas possuem conteúdo repetido; confirme a captura antes de continuar.", ref)
        self.seen_card_signatures.add(signature)

    def _card_ref(self, ordinal, card):
        row = card.attrs.get("data-student-row", str(ordinal)) if self.synthetic else str(ordinal)
        ref = "row:" + (row if row.isdigit() else str(ordinal))
        if not row.isdigit() or ref in self.seen_refs:
            self.issue("DUPLICATE_STUDENT_ROW" if ref in self.seen_refs else "STUDENT_ROW_INVALID", "A referência local de uma ficha é inválida ou duplicada.", ref)
        self.seen_refs.add(ref)
        return ref

    def _card_student(self, card, ref):
        """The card's (display name, class label); its student enters the result here."""
        boxes = [node for node in card.walk("div") if _has_class(node, "ls-box1")]
        smalls = list(boxes[0].walk("small")) if len(boxes) == 1 else []
        header = _student_header(smalls[0]) if len(smalls) == 1 else None
        if header is None:
            self.issue("STUDENT_HEADER_INVALID", "O cabeçalho de uma ficha não corresponde à estrutura esperada.", ref)
            name, class_label = "", ""
        else:
            name = header["Aluno(a):"]
            class_label = header["Turma:"]
        if len(name) > 200:
            name = name[:200]
            self.issue("STUDENT_NAME_TOO_LONG", "Um cabeçalho contém texto além do limite seguro.", ref)
        if not name:
            self.issue("STUDENT_NAME_MISSING", "O nome de exibição da ficha não foi encontrado.", ref)
        # Only display_name is kept. Birth dates, parents and enrollment dates
        # deliberately never enter the result, payload or diagnostics.
        self.students.append(Student(ref, name, None, class_label))
        if self.synthetic and class_label != self.class_id:
            self.issue("CLASS_MISMATCH", "O rótulo da turma de uma ficha difere da turma solicitada.", ref)
        return name, class_label

    def _annual_rows(self, card, ref):
        """The rows of the card's annual table (first cell "Meses"); None unless there is exactly one."""
        tables = [node for node in _direct(card, "table") if _has_class(node, "bordasimples")]
        annual_tables = []
        for table in tables:
            tbodies = _direct(table, "tbody")
            rows = _direct(tbodies[0], "tr") if len(tbodies) == 1 else _direct(table, "tr")
            if rows and _direct(rows[0], "td") and _normalized(_direct(rows[0], "td")[0].text()) == "Meses":
                annual_tables.append(rows)
        if len(annual_tables) != 1:
            self.issue("ANNUAL_TABLE_INVALID", "A grade anual não foi identificada de forma única na ficha.", ref)
            return None
        return annual_tables[0]

    def _grid_headers_readable(self, rows, ref):
        """Checks the grid's size and its months; False when its headers cannot be read at all."""
        if len(rows) != 34:
            self.issue("GRID_COVERAGE_INVALID", "A grade anual precisa conter cabeçalhos, 31 dias e o total de faltas.", ref)
        header = _direct(rows[0], "td")
        observed_months = [_normalized(cell.text()) for cell in header[1:]]
        expected_months = [f"{month}/{self.year}" for month in MONTHS]
        if observed_months != expected_months:
            self.issue("MONTH_COVERAGE_INVALID", "As colunas anuais precisam conter FEV a DEZ, na ordem e no ano esperados.", ref)
        if len(header) != 12 or len(rows) < 2:
            self.issue("GRID_COVERAGE_INVALID", "Os cabeçalhos da grade anual estão incompletos.", ref)
            return False
        return True

    def _check_lesson_header(self, lesson_row, ref):
        lesson_cells = _direct(lesson_row, "td")
        if len(lesson_cells) != 12 or _normalized(lesson_cells[0].text()) != "Aulas":
            self.issue("LESSON_HEADER_INVALID", "O cabeçalho de posições de aula está incompleto.", ref)
            return
        for cell in lesson_cells[1:]:
            wrappers = _direct(cell, "div")
            positions = _direct(wrappers[0], "div") if len(wrappers) == 1 else []
            if [_normalized(node.text()) for node in positions] != [str(i) for i in range(1, 7)]:
                self.issue("LESSON_HEADER_INVALID", "As posições de aula precisam ser de 1 a 6 na ordem original.", ref)
                break

    def _day_rows(self, rows, ref):
        """The cells of each day row, once those rows and the final totals row are checked."""
        day_rows = []
        totals = []
        for row_node in rows[2:]:
            cells = _direct(row_node, "td")
            if cells and _normalized(cells[0].text()) == "FALTAS":
                totals.append(cells)
            else:
                day_rows.append(cells)
        if len(totals) != 1 or len(totals[0]) != 12:
            self.issue("TOTALS_ROW_INVALID", "A linha final de totais mensais está ausente ou incompleta.", ref)
        if [(_normalized(cells[0].text()) if cells else "") for cells in day_rows] != [str(i) for i in range(1, 32)]:
            self.issue("GRID_COVERAGE_INVALID", "As linhas de dias precisam conter 1 a 31, sem repetição e na ordem original.", ref)
        return day_rows

    def _card_legend(self, card, ref):
        legend_nodes = list(card.walk("i"))
        # "aula prevista / presença" and "aula prevista/presença" are the same legend entry.
        legend = _plain(" ".join(node.text() for node in legend_nodes)).replace(" / ", "/")
        if not legend or "aula prevista/presenca" not in legend:
            self.issue("LEGEND_UNVERIFIED", "A legenda de frequência está ausente ou não foi reconhecida.", ref)
        return legend

    def _read_day(self, cells, ref, legend, card_symbols):
        """One day row: the day's lesson positions in each of the eleven months."""
        day_text = _normalized(cells[0].text()) if cells else ""
        if len(cells) != 12 or not day_text.isdigit() or not 1 <= int(day_text) <= 31:
            self.issue("GRID_COVERAGE_INVALID", "Uma linha de dias não contém as onze colunas mensais esperadas.", ref)
            return
        day = int(day_text)
        for month, cell in zip(MONTH_NUMBERS, cells[1:]):
            when = _grid_date(self.year, month, day)
            slots = self._month_slots(cell, ref)
            if slots is None:
                continue
            for lesson, slot in enumerate(slots, 1):
                state, symbol = self._slot_state(slot, ref, legend)
                card_symbols.append((month, day, lesson, symbol, state))
                self._record_slot(ref, when, lesson, state, symbol)

    def _month_slots(self, cell, ref):
        """The six lesson positions of one month's cell; None when it holds another count."""
        slots = _direct(cell, "div")
        if not slots and not _normalized(cell.text()) and not _direct(cell):
            # Observed empty monthly cells retain six unmarked slots.
            slots = [_Node("div", {}) for _ in range(6)]
        elif len(slots) != 6:
            self.issue("GRID_COVERAGE_INVALID", "Uma célula mensal não contém as seis posições de aula esperadas.", ref)
            return None
        return slots

    def _slot_state(self, slot, ref, legend):
        symbol = _normalized(slot.text())
        if len(symbol) > 32:
            symbol = symbol[:32]
            self.issue("SOURCE_SYMBOL_TOO_LONG", "Uma posição de aula contém conteúdo inesperado.", ref)
        return _source_state(symbol, slot, legend)

    def _record_slot(self, ref, when, lesson, state, symbol):
        """The lesson position as a record, or the issue that keeps it out."""
        if when is None:
            if state not in {"unmarked", "non_school_day", "outside_enrollment"}:
                self.issue("INVALID_DATE_MARKED", "Existe marcação em um dia que não existe no calendário.", ref, None, lesson)
            return
        if state == "unknown":
            self.issue("SOURCE_SYMBOL_UNKNOWN", "Uma marcação de frequência não possui significado confirmado.", ref, when, lesson)
        elif state == "planned_unknown":
            self.issue("SOURCE_SYMBOL_AMBIGUOUS", "A marcação pode indicar aula prevista; não confirma presença.", ref, when, lesson, "warning")
        key = (ref, when, lesson)
        if key in self.seen_keys:
            self.issue("DUPLICATE_RECORD", "A mesma ficha, data e posição de aula aparece mais de uma vez.", ref, when, lesson)
            return
        self.seen_keys.add(key)
        if len(self.records) >= MAX_RECORDS:
            raise _VolumeExceeded(self.issues)
        self.records.append(AttendanceRecord(ref, when, lesson, state, symbol))


def _plain(value: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", _normalized(value).lower()) if not unicodedata.combining(ch))


def _source_state(symbol, slot, legend):
    """Require the observed symbol, shape and legend together; never color alone.
    legend: the card's, plain and with " / " as "/" (see the caller)."""
    direct = _direct(slot) if slot.children else ()
    if not symbol and not direct:
        return "unmarked", ""
    if symbol == "•" and not direct and "aula prevista/presenca" in legend:
        return "planned_unknown", symbol
    if len(direct) == 1:
        state = _single_mark_state(symbol, direct[0], legend)
        if state is not None:
            return state
    # Empty unsupported markup must not silently disappear as an empty cell. The description says
    # what the mark shows (its text and visual classes, never anything personal), so the collector's
    # log can name it: "X [ls-color-info]" or "[ls-ico-star]".
    return "unknown", _describe_unknown(symbol, slot)


def _single_mark_state(symbol, mark, legend):
    """(state, symbol) of a position holding one element (a <strong> or an icon <span>); None when
    that element is not a recognized mark."""
    if mark.tag == "strong":
        spans = _direct(mark, "span")
        return _strong_mark_state(symbol, spans[0], legend) if len(spans) == 1 else None
    if mark.tag == "span" and not symbol:
        return _icon_state(mark, legend)
    return None


def _strong_mark_state(symbol, span, legend):
    if symbol == "X" and _has_class(span, "ls-color-danger") and "falta nao justificada" in legend:
        return "absent", "X"
    # FP, "frequência pendente" (Smecel, 18/11/2026): the diary no longer gives presence by
    # itself; a lesson the teacher has not marked yet (present or absent) shows FP.
    if symbol == "FP" and _has_class(span, "freq-grade-fp") and "frequencia pendente" in legend:
        return "pending", "FP"
    if not symbol and _has_class(span, "ls-color-warning") and _has_class(span, "ls-ico-info") and "falta justificada" in legend:
        return "excused_absent", "icon:ls-color-warning.ls-ico-info"
    # Blue X, "falta com motivo informado" (owner decision 20/10/2026): for the school it is
    # a justified absence, like the yellow icon. Matched by its shape and the start of its
    # legend only, never by "(nao abona)": if Smecel ever changes whether it excuses the
    # absence, our own classification and counts stay the same.
    if symbol == "X" and _has_class(span, "ls-color-info") and "falta com motivo informado" in legend:
        return "excused_absent", "X:ls-color-info"
    return None


def _icon_state(span, legend):
    if _has_class(span, "ls-ico-calendar") and "dia nao letivo" in legend:
        return "non_school_day", "icon:ls-ico-calendar"
    if _has_class(span, "ls-ico-minus") and "fora do periodo de matricula" in legend:
        return "outside_enrollment", "icon:ls-ico-minus"
    return None


def _describe_unknown(symbol: str, slot: "_Node") -> str:
    classes = []
    for node in slot.walk():
        for name in node.attrs.get("class", "").split():
            if name not in classes and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
                classes.append(name)
    description = " ".join(part for part in (symbol, f"[{' '.join(classes)}]" if classes else "") if part)
    return description[:32] or "icon:unrecognized"
