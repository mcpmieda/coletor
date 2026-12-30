"""Observed weekly-grid adapter (Smecel "Grade de horários", owner decision 22/10/2026).

Each class's grid is a table of Monday to Friday by lesson position, with the teachers of the class
listed under it (owner decision 22/12/2026). The subject's full name is kept exactly as the Smecel
stores it ("LINGUA PORTUGUESA", no accent added), and its teacher by the code each lesson carries; a
free position ("VAGA") is left out. Anything that does not match the recognized structure rejects the
whole reading.

grade.php proves the session and the school, but only shows the year the Smecel is in. It asks for each
class's table by itself, by class and year (ajax/grade_turma.php), and so does this reading: the grid of
a year still to begin is read as soon as the school publishes it (seen 27/12/2026).
"""
import re
from urllib.parse import parse_qsl, urlsplit

from .class_catalog import CONTEXT_JS, ORGANIZATION, SCHOOL
from .class_selection import ORIGIN

GRADE_PATH = "/sistema/escola/grade.php"
WEEKDAYS = ("SEGUNDA", "TERÇA", "QUARTA", "QUINTA", "SEXTA")
MAX_SUBJECT, MAX_TEACHER = 120, 200

# Two classes at a time, as the page itself asks: each table costs the Smecel a query per lesson.
SCHEDULE_JS = """async ({year, classIds}) => {
  const norm=s=>(s||'').normalize('NFC').replace(/\\s+/g,' ').trim();
  const text=norm(document.body.innerText);
  const page={url:location.href,password_form:!!document.querySelector('input[type=password]'),CONTEXT_JS,classes:{}};
  // textContent, not innerText: this document is never laid out.
  const read=html=>{
    const block=new DOMParser().parseFromString(html,'text/html'),tables=block.querySelectorAll('table'),table=tables[0];
    return {tables:tables.length,
      days:table?[...table.querySelectorAll('thead th')].slice(1).map(th=>norm(th.querySelector('span.ls-display-none-xs')?.textContent)):[],
      rows:table?[...table.querySelectorAll('tbody tr')].map(tr=>[...tr.cells].map((td,i)=>i===0?{position:norm(td.textContent)}:{
        free:!!td.querySelector('.ls-color-warning')&&norm(td.textContent)==='VAGA',
        names:[...td.querySelectorAll('span.ls-display-none-xs')].map(s=>norm(s.textContent)),
        codes:[...td.querySelectorAll('b')].map(b=>norm(b.textContent))})):[],
      teachers:[...block.querySelectorAll('.grade-turma__professores-lista li')].map(li=>{
        const code=li.querySelector('strong');
        const written=norm(code?.textContent);
        code?.remove();
        return {code:written,name:norm(li.textContent)};})};
  };
  const waiting=[...classIds];
  let failed=null;
  const next=async()=>{
    while(waiting.length&&!failed){
      const id=waiting.shift();
      try{
        const response=await fetch('ajax/grade_turma.php?turma='+id+'&ano='+year,{credentials:'same-origin',cache:'no-store'});
        if(response.redirected)failed='schedule_unavailable';
        else if(!response.ok)failed='network';
        else page.classes[id]=read(await response.text());
      }catch(error){failed='network';}
    }
  };
  await Promise.all([next(),next()]);
  return failed?{error:failed}:page;
}""".replace("CONTEXT_JS", CONTEXT_JS)


def grade_url():
    return f"{ORIGIN}{GRADE_PATH}"


def matches_grade(url):
    from .manual_session import allowed_request
    if not isinstance(url, str) or not allowed_request(url):
        return False
    parts = urlsplit(url)
    return parts.path == GRADE_PATH and not parts.fragment and not parse_qsl(parts.query, keep_blank_values=True)


def schedule_from_observation(value, class_ids):
    """{class_id: {'lessons': [{'weekday' 1-5, 'slot' 1-6, 'subject'}], 'teachers': [{'subject',
    'sourceId', 'name'}]}} for every class asked whose grid was already made: in a new year the school
    makes them one at a time, and one without a lesson is left out."""
    if (type(value) is not dict or not matches_grade(value.get("url")) or value.get("password_form")
            or value.get("context_organization") is not True or value.get("context_school") is not True):
        raise ValueError(f"A grade não corresponde à escola reconhecida ({ORGANIZATION} / {SCHOOL}).")
    classes = value.get("classes")
    if type(classes) is not dict or set(classes) != set(class_ids):
        raise ValueError("A grade não trouxe as turmas pedidas.")
    grids = {}
    for class_id, block in classes.items():
        if type(block) is not dict or block.get("tables") not in (0, 1):
            raise ValueError("Uma turma da grade não corresponde à estrutura reconhecida.")
        lessons, teachers = _block_lessons(block) if block["tables"] else ([], [])
        if lessons:
            grids[class_id] = {"lessons": lessons, "teachers": teachers}
    return grids


def _block_lessons(block):
    """The lessons of one class's table, free positions left out, and who teaches each subject."""
    if block.get("days") != list(WEEKDAYS):
        raise ValueError("Os dias da grade não são segunda a sexta.")
    rows = block.get("rows")
    if type(rows) is not list or not 1 <= len(rows) <= 6:
        raise ValueError("As aulas da grade não estão entre a 1ª e a 6ª.")
    names, lessons, taught = _teacher_names(block), [], set()
    for slot, row in enumerate(rows, start=1):
        if (type(row) is not list or len(row) != 6 or type(row[0]) is not dict
                or row[0].get("position") != str(slot)):
            raise ValueError("Uma linha da grade não corresponde à estrutura reconhecida.")
        for weekday, cell in enumerate(row[1:], start=1):
            subject = _cell_subject(cell)
            if subject is not None:
                lessons.append({"weekday": weekday, "slot": slot, "subject": subject})
                taught.update((subject, code) for code in _cell_codes(cell, names))
    return lessons, [{"subject": subject, "sourceId": code, "name": names[code]} for subject, code in sorted(taught)]


def _teacher_names(block):
    """{code: name} of the teachers listed under the table."""
    listed = block.get("teachers")
    names = {t["code"]: t["name"] for t in listed} if type(listed) is list else None
    if (names is None or len(names) != len(listed)
            or not all(re.fullmatch(r"[1-9]\d{0,9}", code, re.ASCII) and 1 <= len(name) <= MAX_TEACHER
                       for code, name in names.items())):
        raise ValueError("Os professores da grade não correspondem à estrutura reconhecida.")
    return names


def _cell_codes(cell, names):
    """The codes of who teaches the lesson; none while the subject has no teacher."""
    codes = cell.get("codes")
    if type(codes) is not list or not set(codes) <= set(names):
        raise ValueError("Uma aula da grade tem um professor que a turma não lista.")
    return codes


def _cell_subject(cell):
    """The lesson's subject; None for a free position ("VAGA")."""
    if type(cell) is not dict or type(cell.get("names")) is not list:
        raise ValueError("Uma aula da grade não corresponde à estrutura reconhecida.")
    if cell.get("free") is True and not cell["names"]:
        return None
    if (cell.get("free") is not False or len(cell["names"]) != 1 or type(cell["names"][0]) is not str
            or not 1 <= len(cell["names"][0]) <= MAX_SUBJECT):
        raise ValueError("Uma aula da grade não tem uma única disciplina reconhecida.")
    return cell["names"][0]
