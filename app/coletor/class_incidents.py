"""Observed incidents adapter (Smecel "Ocorrências", owner decision 29/10/2026).

The list page (ocorrencias.php, filtered by the school year) names every student with an incident
in that year, 30 per page, with how many each one has; the eye opens the student's page
(ocorrencias_aluno.php), which already holds every incident in full: no click is needed. Both are
read with the session's own requests, the pages in turn and the students a few at a time, in the
page the worker loaded itself. The list repeats a "ranking" table on every page: only the second
table (the list) is read.

A student with two enrolments of the year (AEE, atividade complementar, a second one in the same
class) has each incident shown twice on the student's page, with the same Smecel id: one record per
id is kept. The reading is complete only when every page and every student was read and each
student's incidents match the count of the list, and only a complete reading may make the
Ecossistema mark a record as removed.

One incident the Smecel shows out of shape never refuses the whole reading (05/11/2026: two
suspensions with "14/09/2026 até 31/12/1969" stopped every incident for three days). That incident
alone is left out, the reading is not complete, and a notice names the student, the class, the
incident's number and the reason, so the school can fix it in the Smecel (owner decision
05/11/2026: the school finds an incident by the student, not by its number). Only what puts the
whole reading in doubt still refuses it: another year or school, a login page, the list's shape.
"""
import re
from datetime import date
from urllib.parse import parse_qsl, urlsplit

from .class_catalog import CONTEXT_JS, ORGANIZATION, SCHOOL, OtherYear
from .class_selection import ORIGIN

LIST_PATH = "/sistema/escola/ocorrencias.php"
STUDENT_PATH = "/sistema/escola/ocorrencias_aluno.php"
MAX_STUDENTS = 5000
MAX_INCIDENTS = 500
MAX_DESCRIPTION = 8000
SMECEL_ID = re.compile(r"[1-9]\d{0,11}", re.ASCII)
MAX_NOTICES = 50
# The Smecel shows an empty date as the Unix epoch in its own time zone (31/12/1969, seen on
# 05/11/2026 as a suspension's end): the same as the blank it means, with a notice.
EMPTY_DATES = {"31/12/1969", "01/01/1970"}
BLANK_LEAVE = "data do afastamento em branco no Smecel (aparece como 31/12/1969); enviada sem essa data"


class RecordSkipped(ValueError):
    """One incident that cannot be read whole: left out, with the reason shown to the school."""

# Runs in the list page the worker loaded. The number of pages comes from the page itself
# ("171 alunos e turmas no filtro atual, 30 por página"), never from this code.
# `seconds`: the reading's own limit. A page the Smecel has not served by then counts as one that
# failed, and the reading is an incomplete one that still sends what it has; without it a slow
# Smecel ran into the worker's limit, which closes the browser with everything read (19/12/2026).
INCIDENTS_JS = """async ({year, seconds}) => {
  const norm=s=>(s||'').normalize('NFC').replace(/\\s+/g,' ').trim();
  const parse=html=>new DOMParser().parseFromString(html,'text/html');
  const signal=AbortSignal.timeout(seconds*1000);
  const get=async url=>{const r=await fetch(url,{credentials:'same-origin',redirect:'manual',signal});
    if(r.status!==200)throw new Error('status');return parse(await r.text());};
  const text=norm(document.body.innerText);
  const scope={url:location.href,password_form:!!document.querySelector('input[type=password]'),
    CONTEXT_JS,
    year_selected:document.querySelector('select[name=ano]')?.value??null};
  const counter=text.match(/(\\d+) alunos e turmas no filtro atual, (\\d+) por página/);
  if(!Number(counter?.[1])&&!document.querySelector('a[href*="ocorrencias_aluno.php"]'))return {...scope,total:0,rows:[],students:{}};
  if(!counter)return {...scope,error:'incidents_counter_missing'};
  const total=Number(counter[1]),perPage=Number(counter[2]);
  const pages=Math.max(1,Math.ceil(total/perPage));
  // Each column by its title, never by its position: the ranking table above has a "#" first, the
  // list does not, and reading the 2nd column sent the class as the student's name (29/10/2026).
  const columns=(table,titles)=>{const heads=[...(table?.querySelectorAll('thead th')??[])].map(th=>norm(th.textContent).toUpperCase());
    const found=titles.map(title=>heads.indexOf(title));return found.every(i=>i>=0)?found:null;};
  const rowsOf=doc=>{const table=doc.querySelectorAll('table')[1];const at=columns(table,['ALUNO','TURMA']);
    return at?[...table.querySelectorAll('tbody tr')].map(tr=>{const a=tr.querySelector('a[href*="ocorrencias_aluno.php"]');
      return {href:a?.getAttribute('href')??null,name:norm(tr.cells[at[0]]?.textContent),class_label:norm(tr.cells[at[1]]?.textContent),
        count:Number(norm(tr.querySelector('strong')?.textContent))};}):null;};
  const rows=[],failedPages=[];
  for(let page=1;page<=pages;page++){
    try{const found=rowsOf(page===1?document:await get(`ocorrencias.php?ano=${year}&turma=&aluno=&origem=&aba=lista&pagina=${page}`));
      if(found===null)failedPages.push(page);else rows.push(...found);}
    catch{failedPages.push(page);}
  }
  const field=(box,label)=>{const strong=[...box.querySelectorAll('strong')].find(s=>norm(s.textContent)===label+':');
    if(!strong)return null;let value='';for(let n=strong.nextSibling;n&&n.nodeName!=='BR'&&n.nodeName!=='STRONG';n=n.nextSibling)value+=n.textContent;
    return norm(value);};
  const student=async href=>{const doc=await get(href);
    const table=doc.querySelector('table'),at=columns(table,['ANO LETIVO','TURMA']);
    if(!at)throw new Error('enrolments');
    const enrolments=[...table.querySelectorAll('tbody tr')].map(tr=>({year:norm(tr.cells[at[0]]?.textContent),label:norm(tr.cells[at[1]]?.textContent)}));
    const records=[...doc.querySelectorAll('.ls-box')].map(box=>{const print=box.querySelector('a[href*="print_ocorrencia.php?ocorrencia="]');
      if(!print)return null;const title=box.querySelector('h5');
      return {id:new URL(print.getAttribute('href'),location.href).searchParams.get('ocorrencia'),
        kind:norm(title?.childNodes[0]?.textContent),heading:norm(title?.querySelector('small')?.textContent),
        type:field(box,'TIPO'),date:field(box,'DATA'),year:field(box,'ANO LETIVO'),
        leave:field(box,'PERÍODO DE AFASTAMENTO'),leave_days:field(box,'TOTAL DE DIAS EM AFASTAMENTO'),
        description:norm(box.querySelector('i')?.textContent)};}).filter(Boolean);
    return {enrolments,records};};
  const hrefs=[...new Set(rows.map(r=>r.href).filter(Boolean))];
  const students={},failedStudents=[];
  for(let i=0;i<hrefs.length;i+=8)
    await Promise.all(hrefs.slice(i,i+8).map(async href=>{try{students[href]=await student(href);}catch{failedStudents.push(href);}}));
  return {...scope,total,per_page:perPage,pages,failed_pages:failedPages,rows,students,failed_students:failedStudents};
}""".replace("CONTEXT_JS", CONTEXT_JS)


def list_url(year):
    return f"{ORIGIN}{LIST_PATH}?ano={year}&aba=lista"


def matches_list(url, year):
    from .manual_session import allowed_request
    if not isinstance(url, str) or not allowed_request(url):
        return False
    parts = urlsplit(url)
    return (parts.path == LIST_PATH and not parts.fragment
            and sorted(parse_qsl(parts.query, keep_blank_values=True)) == [("aba", "lista"), ("ano", str(year))])


def _student_id(href, year):
    parts = urlsplit(href) if isinstance(href, str) else None
    query = dict(parse_qsl(parts.query, keep_blank_values=True)) if parts else {}
    if (parts is None or parts.path.rsplit("/", 1)[-1] != STUDENT_PATH.rsplit("/", 1)[-1]
            or set(query) != {"aluno", "ano_letivo"} or query["ano_letivo"] != str(year)
            or not SMECEL_ID.fullmatch(query["aluno"])):
        raise ValueError("Link de aluno das ocorrências não reconhecido.")
    return query["aluno"]


def _date(value, reason="data da ocorrência não reconhecida"):
    match = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", value or "")
    try:
        if not match:
            raise ValueError
        return date(int(match[3]), int(match[2]), int(match[1])).isoformat()
    except ValueError:
        raise RecordSkipped(reason) from None


def _leave(period, days):
    """A suspension's leave. The Smecel leaves its start, its end or its days blank at times
    ("até 24/11/2026", "14/09/2026 até", "até" with no days, seen on 29/10/2026): a blank part is
    None, never guessed; a leave with nothing at all is no leave. A part shown as 31/12/1969 is a
    blank too: (leave, True) says so, for the notice."""
    reason = "período de afastamento não reconhecido"
    # Each part holds only what a date can (digits and "/"): a part with anything else is refused
    # by _date with this same reason anyway, and the regular expression never backtracks.
    match = re.fullmatch(r"([\d/]*) ?até ?([\d/]*)", period) if isinstance(period, str) else None
    if not match or not isinstance(days, str) or not re.fullmatch(r"\d{0,3}", days):
        raise RecordSkipped(reason)
    shown_blank = match[1] in EMPTY_DATES or match[2] in EMPTY_DATES
    start, end = (_date(part, reason) if part and part not in EMPTY_DATES else None for part in (match[1], match[2]))
    leave = {"from": start, "to": end, "days": int(days) if days else None}
    if (leave["from"] and leave["to"] and leave["from"] > leave["to"]) or (leave["days"] or 0) > 366:
        raise RecordSkipped(reason)
    return (leave if any(value is not None for value in leave.values()) else None), shown_blank


def _record(record, year):
    """(incident as the Ecossistema contract takes it, notice or None); (None, None) when its text
    cannot be read whole. RecordSkipped when it is out of the recognized shape."""
    if type(record) is not dict or not isinstance(record.get("id"), str) or not SMECEL_ID.fullmatch(record["id"]):
        raise RecordSkipped("ocorrência sem número do Smecel")
    kind, heading, description = record.get("type"), record.get("heading"), record.get("description")
    prefix = f"({year} - "
    if (not isinstance(kind, str) or not 1 <= len(kind) <= 80 or record.get("kind") != kind
            or record.get("year") != str(year) or not isinstance(heading, str)
            or not heading.startswith(prefix) or not heading.endswith(")")):
        raise RecordSkipped("tipo, ano letivo ou turma da ocorrência fora do formato reconhecido")
    label = heading[len(prefix):-1].strip()
    if not isinstance(description, str) or not 1 <= len(description) <= MAX_DESCRIPTION or not 1 <= len(label) <= 300:
        return None, None  # Not refused: the reading is just not complete.
    occurred = _date(record.get("date"))
    leave, shown_blank = (None, False) if record.get("leave") is None else _leave(record["leave"], record.get("leave_days"))
    return ({"sourceIncidentId": record["id"], "kind": kind, "date": occurred, "sourceClassLabel": label,
             "leave": leave, "description": description}, BLANK_LEAVE if shown_blank else None)


def _listed_students(rows, year):
    """({student: incident count}, {student: name}, {student: class label}) of the list's rows."""
    counts, names, classes = {}, {}, {}
    for row in rows:
        if (type(row) is not dict or not isinstance(row.get("name"), str) or type(row.get("count")) is not int
                or not isinstance(row.get("class_label"), str)):
            raise ValueError("Uma linha da lista de ocorrências não corresponde à estrutura reconhecida.")
        # The class read as the student's name linked no student at all (29/10/2026): never again.
        if " ".join(row["name"].split()).upper() == " ".join(row["class_label"].split()).upper():
            raise ValueError("A lista de ocorrências trouxe a turma no lugar do nome do aluno.")
        student = _student_id(row.get("href"), year)
        # A student listed in two classes shows the same total in each row.
        counts[student] = max(counts.get(student, 0), row["count"])
        names.setdefault(student, row["name"])
        classes.setdefault(student, row["class_label"])
    return counts, names, classes


class _Notices:
    """The reading's notices: one per student, incident and reason."""

    def __init__(self, names, classes):
        self._names, self._classes = names, classes
        self._noticed = set()
        self.items = []

    def add(self, student, raw, reason, sent):
        number = raw.get("id") if type(raw) is dict and isinstance(raw.get("id"), str) and SMECEL_ID.fullmatch(raw["id"]) else None
        if (student, number, reason) in self._noticed:
            return  # The same incident under a second enrolment of the student.
        self._noticed.add((student, number, reason))
        self.items.append({"name": self._names.get(student, ""), "classLabel": self._classes.get(student, ""),
                           "incident": number, "reason": reason, "sent": sent})


def _student_incidents(page, year, student, notices):
    """({Smecel id: incident} of one student's page, whether any of its incidents was left out)."""
    if type(page) is not dict or type(page.get("records")) is not list or type(page.get("enrolments")) is not list:
        raise ValueError("A página de ocorrências do aluno não corresponde à estrutura reconhecida.")
    incidents, unreadable, conflicting = {}, False, set()
    for raw in page["records"]:
        try:
            record, warning = _record(raw, year)
        except RecordSkipped as skipped:
            unreadable = True
            notices.add(student, raw, f"{skipped}; não enviada", False)
            continue
        if record is None:
            unreadable = True
            continue
        number = record["sourceIncidentId"]
        if number in conflicting:
            continue
        if incidents.setdefault(number, record) != record:
            # The same id with two different contents is never merged silently: neither goes.
            del incidents[number]
            conflicting.add(number)
            unreadable = True
            notices.add(student, raw, "a mesma ocorrência aparece com conteúdos diferentes; não enviada", False)
            continue
        if warning:
            notices.add(student, raw, warning, True)
    return incidents, unreadable


def _year_labels(enrolments, year):
    return sorted({e["label"] for e in enrolments
                   if type(e) is dict and e.get("year") == str(year) and isinstance(e.get("label"), str) and e["label"]})


def _recognized_list(value, year):
    """The rows and the students' pages of the list, once it is known to be the school's and the year's."""
    if (type(value) is not dict or "error" in value or not matches_list(value.get("url"), year)
            or value.get("password_form") or value.get("context_organization") is not True
            or value.get("context_school") is not True or not re.fullmatch(r"\d{4}", value.get("year_selected") or "", re.ASCII)):
        raise ValueError(f"As ocorrências não correspondem à escola reconhecida ({ORGANIZATION} / {SCHOOL}).")
    if value["year_selected"] != str(year):
        raise OtherYear("As ocorrências são de outro ano letivo.")
    rows, observed = value.get("rows"), value.get("students")
    if type(rows) is not list or type(observed) is not dict or type(value.get("total")) is not int:
        raise ValueError("A lista de ocorrências não corresponde à estrutura reconhecida.")
    return rows, observed


def incidents_from_observation(value, year):
    """{'complete': bool, 'students': [{'sourceStudentId', 'name', 'classLabels', 'incidents'}],
    'notices': [{'name', 'classLabel', 'incident', 'reason', 'sent'}]} (sent: the incident went).
    'none': the list names no student, which is never taken for a complete reading of the year."""
    rows, observed = _recognized_list(value, year)
    if value["total"] == 0 and not rows:
        return {"none": True, "complete": False, "students": [], "notices": []}
    complete = not value.get("failed_pages") and not value.get("failed_students") and len(rows) == value["total"]
    counts, names, classes = _listed_students(rows, year)
    students, notices = [], _Notices(names, classes)
    for href, page in observed.items():
        student = _student_id(href, year)
        incidents, unreadable = _student_incidents(page, year, student, notices)
        if unreadable or len(incidents) != counts.get(student) or len(incidents) > MAX_INCIDENTS:
            complete = False
        labels = _year_labels(page["enrolments"], year)
        if incidents and 1 <= len(names.get(student, "")) <= 300:
            students.append({"sourceStudentId": student, "name": names[student], "classLabels": labels,
                             "incidents": sorted(incidents.values(), key=lambda i: int(i["sourceIncidentId"]))[:MAX_INCIDENTS]})
    if len(students) > MAX_STUDENTS:
        raise ValueError("Ocorrências acima do limite.")
    return {"complete": complete and len(students) == len(counts), "students": students,
            "notices": notices.items[:MAX_NOTICES]}
