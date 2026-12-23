"""A class's diary as the Ecossistema takes it: each student's key, the lesson days and the absences.
"""
from datetime import datetime, timedelta
import hashlib
import re
import unicodedata
from zoneinfo import ZoneInfo

from .device_provider import FrequencyError, canonical_frequency
from .limits import MAX_STUDENTS
from .agenda import (DEFAULT_ZONE)

# Every sourceVersion sent to the Ecossistema is a SHA-256 digest with this prefix.
SHA256_PREFIX = 'sha256:'
# Positions of the Smecel diary that had a lesson: a point ("aula prevista/presença", given up to the
# capture), an absence (red X), a justified absence (yellow icon or blue X) or an FP ("frequência
# pendente", since 18/11/2026: a lesson the teacher has not marked yet). The calendar icon, "fora do
# período de matrícula" and blank positions never count as a lesson.
LESSON_STATES = frozenset({'planned_unknown', 'pending', 'absent', 'excused_absent'})
# Owner decision 19/11/2026. On 18/11/2026 the Smecel stopped giving presence by itself: the teacher
# marks each lesson present (the point) or absent (X), and a lesson not marked yet shows FP. From this
# school day on, an FP goes to the Ecossistema as `pending`, the raw fact: there it is "a confirmar"
# on its own day and a lesson without absence once the day is over (pendingTodayV2). Before it, the Smecel itself had given every one of those lessons presence
# (the diary showed the point there until 18/11): such an FP, a lesson that never had a roll call,
# still counts as it did, a lesson without absence, so the Portal shows the past as before.
PENDING_FROM = '2026-11-19'
# How far around a day the class's marks still tell how many lessons that weekday has.
LESSON_EVIDENCE_DAYS = 28
# A whole-day absence covers at least this many lessons (school days have five or six).
WHOLE_DAY_MIN_LESSONS = 4


def label(value):
    return ' '.join(value.split()) if isinstance(value, str) else ''


def class_key(value):
    """Same rule as the Centro (frequencyClassKeyV2): accents, case, spacing and
    punctuation never distinguish classes, e.g. "8D 2026 -VESPERTINO"."""
    text = unicodedata.normalize('NFD', value if isinstance(value, str) else '')
    text = ''.join(c for c in text if not '\u0300' <= c <= '\u036f').upper()
    return re.sub(r'[^A-Z0-9]', '', text)


def stamp(value):
    if not isinstance(value, str): raise FrequencyError('unavailable')
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None: raise ValueError()
        return result.timestamp()
    except (ValueError, OverflowError): raise FrequencyError('unavailable') from None


def lessons_per_day(records):
    """How many lessons each school day really had, from the whole class's diary.

    The Smecel shows six positions with a point on every school day, but a day of five lessons has
    no sixth lesson: in 2026 every class had its 6th lesson only on Tuesdays and Thursdays, and not
    one mark ever fell on a Monday, Wednesday or Friday 6th position (owner request 21/10/2026).

    Only direct evidence drops a position: on that day, or on the same weekday within four weeks
    either side, a student missed every lesson before it (from the first) but has no mark in it,
    and no student of the class has a mark in it. That is the whole-day absence of a five-lesson
    day ("XXXXX."). An FP marks a real lesson too (the Smecel shows it only on lessons that exist,
    never on the phantom 6th): a day without any roll call ("PPPPP.") is the same evidence. A
    position with any mark always counts. A day whose weekday has no mark at all
    nearby takes the class's most common answer; otherwise every position stays (None).
    """
    days, marked = set(), {}
    for record in records:
        if record['state'] in LESSON_STATES:
            days.add(record['date'])
        if record['state'] in ('absent', 'excused_absent', 'pending'):
            marked.setdefault((record['date'], record['source_student_ref']), set()).add(record['lesson'])
    by_weekday = {}
    for (date, _), slots in marked.items():
        by_weekday.setdefault(datetime.fromisoformat(date).weekday(), []).append((date, slots))
    window = timedelta(days=LESSON_EVIDENCE_DAYS)
    counts, evidence = {}, {}
    for date in days:
        day = datetime.fromisoformat(date)
        near = [slots for other, slots in by_weekday.get(day.weekday(), ())
                if abs(datetime.fromisoformat(other) - day) <= window]
        evidence[date] = bool(near)
        used = set().union(*near) if near else set()
        # A student missed lessons 1..k and nothing else: lesson k+1, if nobody ever has a mark in
        # it there, did not happen.
        # At least four lessons missed: a late arrival (missed only 1..2) is never read as the day.
        phantom = [max(slots) + 1 for slots in near
                   if len(slots) >= WHOLE_DAY_MIN_LESSONS and slots == set(range(1, max(slots) + 1))
                   and max(slots) < 6 and max(slots) + 1 not in used]
        counts[date] = min(phantom) - 1 if phantom else None
    known = [n for n in counts.values() if n is not None]
    typical = max(sorted(set(known)), key=known.count) if known else None
    return {date: (n if n is not None or evidence[date] else typical) for date, n in counts.items()}


def _captured_students(preview, source_class, server_class):
    """The students of a manual Smecel reading of this very class, the one the Centro links to it."""
    snapshot, capture = preview['snapshot'], preview['capture']
    if (preview.get('mode') != 'manual' or snapshot.get('source_format') != 'smecel-annual-v1'
            or capture.get('destination') != 'local_memory' or snapshot.get('year') != source_class['year']
            or snapshot.get('class_id') != source_class['class_id']): raise FrequencyError('source-invalid')
    expected = class_key(source_class['name'])
    if not expected or class_key(server_class['sourceClassLabel']) != expected: raise FrequencyError('source-invalid')
    students = snapshot['students']
    if not 1 <= len(students) <= MAX_STUDENTS: raise FrequencyError('source-invalid')
    if any(class_key(s.get('original_class')) != expected for s in students): raise FrequencyError('source-invalid')
    if len({s['source_student_ref'] for s in students}) != len(students): raise FrequencyError('source-invalid')
    return students


def _student_keys(records, students, source_class):
    """{source_student_ref: recordKey} of the class's students."""
    keys, duplicates = {}, {}
    # The same name twice in a class (two enrolments of one student) is told apart by its ordinal.
    # The Smecel page may swap the two cards between captures, so the ordinal follows each card's
    # lesson period (first, then last lesson date), not its position on the page; the position only
    # breaks a tie. Otherwise every capture moved all their days from one card to the other
    # (owner request 21/10/2026).
    period = {}
    for record in records:
        if record['state'] in LESSON_STATES:
            first, last = period.get(record['source_student_ref'], (record['date'], record['date']))
            period[record['source_student_ref']] = (min(first, record['date']), max(last, record['date']))
    order = {s['source_student_ref']: index for index, s in enumerate(students)}
    def stable(student):
        first, last = period.get(student['source_student_ref'], ('9999-12-31', '9999-12-31'))
        return (first, last, order[student['source_student_ref']])
    for student in sorted(students, key=stable):
        normalized_name = unicodedata.normalize('NFC', label(student['display_name'])).casefold()
        normalized_class = unicodedata.normalize('NFC', label(student['original_class'])).casefold()
        signature = (normalized_name, normalized_class)
        duplicates[signature] = duplicates.get(signature, 0) + 1
        # An opaque source reference is not identity authority. The backend
        # resolves originalName+originalClass centrally on every observation.
        reference = {'academicYear': source_class['year'], 'sourceClassId': source_class['class_id'],
                     'originalName': normalized_name, 'originalClass': normalized_class,
                     'duplicateOrdinal': duplicates[signature]}
        keys[student['source_student_ref']] = 'source:' + hashlib.sha256(canonical_frequency(reference)).hexdigest()
    return keys


def _record_state(record, cutoff):
    """The state a diary position is sent with, or None when it is not sent (after the capture, or
    no lesson at all)."""
    if record['date'] > cutoff: return None
    state = record['state']
    # An FP before the Smecel's change is a lesson that never had a roll call: as before.
    if state == 'pending' and record['date'] < PENDING_FROM: state = 'planned_unknown'
    if state not in LESSON_STATES and state != 'unknown': return None
    return state


def _student_key(record, keys):
    """The recordKey of a position's student: one the class does not list, or a lesson out of 1 to 6,
    invalidates the whole reading."""
    if record['source_student_ref'] not in keys or not 1 <= record['lesson'] <= 6: raise FrequencyError('source-invalid')
    return keys[record['source_student_ref']]


def _absence_mark(key, record, state):
    """An absence ('X') or a justified absence ('J') of the diary, as sent."""
    return {'recordKey': key, 'date': record['date'], 'slot': record['lesson'],
            'mark': 'X' if state == 'absent' else 'J'}


def _diary_positions(records, keys, cutoff, day_lessons):
    """(marks, coverage, unresolved days, pending) of the diary's positions up to the capture."""
    marks, coverage, unresolved_days, pending = [], {}, set(), {}
    for record in records:
        state = _record_state(record, cutoff)
        if state is None: continue
        key = _student_key(record, keys)
        # A point past the day's last real lesson (the "6th lesson" of a five-lesson day) is no lesson.
        last = day_lessons.get(record['date'])
        if state == 'planned_unknown' and last is not None and record['lesson'] > last: continue
        if state == 'unknown':
            # A position without a confirmed meaning: its day is sent, but never as complete. The
            # position is listed with the day's lessons, so a day made only of such positions still
            # reaches the Ecossistema. A day missing from the reading says the diary no longer has
            # it, and the Ecossistema then removes the absences it held for that day (17/11/2026).
            unresolved_days.add((key, record['date']))
            coverage.setdefault((key, record['date']), set()).add(record['lesson'])
            continue
        # Lesson days (owner decision 20/10/2026): every position of the Smecel diary with a lesson
        # (a point, an X or a justified mark) up to the capture, so 5- or 6-lesson days, weekends,
        # holidays (calendar icon) and days outside the enrolment need no configuration.
        coverage.setdefault((key, record['date']), set()).add(record['lesson'])
        if state == 'pending':
            # A lesson the teacher has not marked yet: "a confirmar" until a point or an X replaces it.
            pending.setdefault((key, record['date']), set()).add(record['lesson'])
        if state in ('absent', 'excused_absent'):
            marks.append(_absence_mark(key, record, state))
    return marks, coverage, unresolved_days, pending


def collection_payload(preview, source_class, server_class, fencing, request_id, timezone_name=DEFAULT_ZONE):
    """Input is a Python worker result, never a bridged/user imported preview."""
    snapshot, capture = preview['snapshot'], preview['capture']
    students = _captured_students(preview, source_class, server_class)
    keys = _student_keys(snapshot['records'], students, source_class)
    # The Smecel may swap the two cards of one name between captures (_student_keys): they go in the
    # order of their keys, at the place of the first one, and the marks in the keys' order, so the
    # same diary is always the same content (19/12/2026: such a class went whole at every other run).
    place = {}
    for index, student in enumerate(students):
        place.setdefault((student['display_name'], student['original_class']), index)
    students = sorted(students, key=lambda s: (place[(s['display_name'], s['original_class'])], keys[s['source_student_ref']]))
    records = [{'recordKey': keys[s['source_student_ref']], 'originalName': s['display_name'],
                'originalClass': s['original_class']} for s in students]
    cutoff = datetime.fromtimestamp(stamp(capture['captured_at']), ZoneInfo(timezone_name)).date().isoformat()
    day_lessons = lessons_per_day(snapshot['records'])
    marks, coverage, unresolved_days, pending = _diary_positions(snapshot['records'], keys, cutoff, day_lessons)
    version = hashlib.sha256(canonical_frequency({'academicYear': source_class['year'], 'sourceClassId': source_class['class_id'],
        'observedAt': capture['captured_at'], 'htmlSha256': capture['html_sha256'], 'parserVersion': 'smecel-annual-v4'})).hexdigest()
    return {'operation': 'collect', 'academicYear': source_class['year'], 'requestId': request_id, 'fencingToken': fencing,
            'classId': server_class['classId'], 'expectedRevision': server_class['revision'],
            'sourceVersion': SHA256_PREFIX + version, 'sourceClassId': source_class['class_id'],
            'sourceClassLabel': source_class['name'], 'observedAt': capture['captured_at'], 'rosterComplete': False,
            'records': records, 'marks': sorted(marks, key=lambda m: (m['recordKey'], m['date'], m['slot'])),
            'coverage': [{'recordKey': k, 'date': d, 'slots': sorted(slots), 'complete': (k, d) not in unresolved_days,
                          # Only when there is one: a day without FP is sent exactly as before.
                          **({'pending': sorted(pending[(k, d)])} if (k, d) in pending else {})}
                         for (k, d), slots in sorted(coverage.items())]}
