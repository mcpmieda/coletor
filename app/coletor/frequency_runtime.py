"""Operational V2 collector: server authority, sparse observations and receipts.

Only the private source worker supplies snapshots. The public webview has no
method that accepts collection payloads, identities, HTML or proof material.
"""
from datetime import date, datetime, timezone, timedelta
import copy
import functools
import re
import threading
import time
import uuid
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .device_provider import FrequencyError
from .device_provider import canonical_frequency
import hashlib
import os
from .history import CollectorHistory, MAX_ENTRIES
from .institutional_access import AccessDenied
from .limits import ACADEMIC_YEAR, MAX_STUDENTS
from .local_copy import (content_hash, incident_changes, incident_keys, is_current, payload_hash, schedule_hash,
                         unchanged_payload)
from .manual_session import SessionError, failure_reason
from .protected_storage import ProtectedStorage, StorageError

SAFE_CODES = {'invalid-request', 'not-authorized', 'unavailable', 'revision-conflict', 'lease-busy',
              'lease-fenced', 'paused', 'source-invalid', 'identity-review', 'SOURCE_LOGIN_REQUIRED',
              'SOURCE_CLASS_UNAVAILABLE', 'NO_SELECTED_CLASSES', 'NO_CLASSES_IN_SHIFT',
              'PROTECTED_STORAGE_UNAVAILABLE', 'PROTECTED_STORAGE_LIMIT', 'QUEUE_REQUEST_CONFLICT',
              'ACCESS_REQUIRED', 'ACCESS_UNAVAILABLE', 'CANCELLED', 'SOURCE_LOGIN_FAILED',
              'CLASS_RECONCILIATION_REQUIRED', 'SOURCE_LIST_FILTERED', 'CENTER_CLASSES_REQUIRED', 'CLOCK_OUT_OF_SYNC',
              'PENDING_BATCHES', 'SOURCE_READ_FAILED', 'payload-required'}
# Problems an operator must see even with the window hidden in the tray.
ALERT_CODES = {'SOURCE_LOGIN_REQUIRED', 'SOURCE_LOGIN_FAILED', 'CLASS_RECONCILIATION_REQUIRED', 'SOURCE_LIST_FILTERED',
               'CENTER_CLASSES_REQUIRED', 'NO_SELECTED_CLASSES', 'SOURCE_CLASS_UNAVAILABLE', 'lease-fenced',
               'revision-conflict', 'not-authorized', 'PROTECTED_STORAGE_UNAVAILABLE', 'PROTECTED_STORAGE_LIMIT',
               'PENDING_BATCHES', 'CLOCK_OUT_OF_SYNC',
               # These two stop every later scheduled run until someone acts: never in silence.
               'source-invalid', 'identity-review'}
LEASE_SECONDS = 300
# How often the scheduler asks the Ecossistema while a time of the agenda is near.
CHECK_SECONDS = 30
# The school's zone while no agenda names one (SCHOOL_TIME_ZONE_V1 in the Ecossistema).
DEFAULT_ZONE = 'America/Bahia'
# Same limit as the Ecossistema's frequencyScheduleV2 (recheck included).
MAX_DAILY_TIMES = 48
# Routine waits are not failures: a reserve computer or a school pause.
# NO_CLASSES_IN_SHIFT: a slot of a shift this school (or this PC's choice) has
# no linked class for. Nothing to do, and nothing wrong.
QUIET_CODES = {'lease-busy', 'paused', 'CANCELLED', 'NO_CLASSES_IN_SHIFT'}
# A network or Ecossistema blip (a PC waking up, Wi-Fi dropping) heals by itself
# at the next 30 s check; it reaches the history only if it lasts this long.
TRANSIENT_CODES = {'ACCESS_UNAVAILABLE', 'unavailable'}
TRANSIENT_GRACE_SECONDS = 600
# Diary failures worth a second read in the same run: the Smecel or the network was slow.
RETRIED_REASONS = {'smecel-timeout', 'worker-timeout', 'network'}
# The weekly grid rarely changes: it is read at most this often, at the end of a collection run.
SCHEDULE_READ_SECONDS = 3600
# The student report's server step prepares Portal credentials four at a time: a report with many
# new ones is sent again (same rows) until it is applied, at most this many times per run.
REPORT_SENDS = 10
REPORT_KEYS = {'timezone', 'enabled', 'every', 'from', 'to', 'weekdays'}
# Away from the agenda the collector stays quiet (owner request 14/11/2026, issue #1426, 6B): the 30 s
# check runs only from AGENDA_LEAD_SECONDS before a collection or report time until AGENDA_TAIL_SECONDS
# after it; otherwise the Ecossistema is asked only every QUIET_REFRESH_SECONDS, enough to learn an
# edited agenda or a school pause. The ADM uses the same numbers (attendance/agenda-quiet-v2.ts).
AGENDA_LEAD_SECONDS = 600
AGENDA_TAIL_SECONDS = 300
# An automatic update installs between one collection and the next (owner decision 17/11/2026: with
# a time every 15 minutes the agenda was never "far", and a fix reached the school only at night).
# Closing, replacing the files and reopening took 26 s on 17/11/2026; it never starts with a time
# less than UPDATE_LEAD_SECONDS ahead, nor in the UPDATE_TAIL_SECONDS after one, when its run is
# about to begin (a run in progress is waited for anyway).
UPDATE_LEAD_SECONDS = 180
UPDATE_TAIL_SECONDS = 120
# Shorter than AGENDA_LEAD_SECONDS (ecossistema#1450, finding 1): a time created or moved in the ADM at
# least 10 min ahead is always seen before its near window starts.
QUIET_REFRESH_SECONDS = 540
# A time of the agendas, 'HH:MM' from 00:00 to 23:59.
TIME_PATTERN = r'(?:[01]\d|2[0-3]):[0-5]\d'
# Every sourceVersion sent to the Ecossistema is a SHA-256 digest with this prefix.
SHA256_PREFIX = 'sha256:'


def school_zone(settings, report=False):
    """The zone of the agenda in force: the report's own when asked for, else the frequency's."""
    agenda = (report and settings.get('reportSchedule')) or settings['schedule'] or {'timezone': DEFAULT_ZONE}
    return agenda['timezone']


def year_over(status, now_ts):
    """True once the school year's last school day has passed, as the calendar marked in the
    Ecossistema says (owner decision 19/12/2026). A status without the day (no calendar marked, an
    Ecossistema from before) never ends the year."""
    last = status.get('lastSchoolDay')
    return last is not None and datetime.fromtimestamp(now_ts, ZoneInfo(school_zone(status['settings']))).date().isoformat() > last


def agendas(status, now_ts):
    """(frequency agenda, report agenda) in force. After the school year the frequency (with the
    grid and the incidents) no longer starts by its agenda, only by its button; the student report
    keeps its own, and still sends only what changed."""
    settings = status['settings']
    return (None if year_over(status, now_ts) else settings['schedule']), settings.get('reportSchedule')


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


def validate_schedule(schedule):
    if not isinstance(schedule, dict) or set(schedule) != {'timezone', 'rules'}: raise FrequencyError('invalid-request')
    try: ZoneInfo(schedule['timezone'])
    except (ZoneInfoNotFoundError, ValueError, TypeError): raise FrequencyError('invalid-request') from None
    rules = schedule['rules']
    if not isinstance(rules, list) or len(rules) != 14: raise FrequencyError('invalid-request')
    keys = set()
    for rule in rules:
        _validate_schedule_rule(rule, keys)
    return copy.deepcopy(schedule)


def _validate_schedule_rule(rule, keys):
    """One weekday and shift of the agenda; `keys` holds the (weekday, shift) pairs already seen."""
    if (not isinstance(rule, dict) or set(rule) != {'weekday', 'shift', 'enabled', 'times', 'recheck'}
            or type(rule['weekday']) is not int or not 0 <= rule['weekday'] <= 6
            or rule['shift'] not in {'matutino', 'vespertino'} or type(rule['enabled']) is not bool
            or not isinstance(rule['times'], list) or len(rule['times']) > MAX_DAILY_TIMES): raise FrequencyError('invalid-request')
    key = (rule['weekday'], rule['shift'])
    if key in keys: raise FrequencyError('invalid-request')
    keys.add(key)
    times = rule['times']
    if any(not isinstance(t, str) or not re.fullmatch(TIME_PATTERN, t) for t in times):
        raise FrequencyError('invalid-request')
    if len(set(times)) != len(times): raise FrequencyError('invalid-request')
    recheck = rule['recheck']
    if recheck is not None and (not isinstance(recheck, str) or not re.fullmatch(TIME_PATTERN, recheck)
                                or any(t >= recheck for t in times)): raise FrequencyError('invalid-request')
    if len(times) + (1 if recheck is not None else 0) > MAX_DAILY_TIMES: raise FrequencyError('invalid-request')


def validate_report_schedule(schedule):
    """The student report's agenda (frequencyReportScheduleV2): every `every` minutes (30 or more)
    from `from` to `to` on the chosen weekdays (0 = Sunday)."""
    if (not isinstance(schedule, dict) or set(schedule) != REPORT_KEYS or type(schedule['enabled']) is not bool
            or type(schedule['every']) is not int or not 30 <= schedule['every'] <= 720
            or not all(isinstance(schedule[k], str) and re.fullmatch(TIME_PATTERN, schedule[k]) for k in ('from', 'to'))
            or schedule['from'] > schedule['to'] or not isinstance(schedule['weekdays'], list)
            or any(type(d) is not int or not 0 <= d <= 6 for d in schedule['weekdays'])
            or len(set(schedule['weekdays'])) != len(schedule['weekdays'])):
        raise FrequencyError('invalid-request')
    try: ZoneInfo(schedule['timezone'])
    except (ZoneInfoNotFoundError, ValueError, TypeError): raise FrequencyError('invalid-request') from None
    return copy.deepcopy(schedule)


def report_times(schedule):
    """The report's times of a day, in order ('HH:MM')."""
    if not schedule or not schedule['enabled']: return []
    start = int(schedule['from'][:2]) * 60 + int(schedule['from'][3:])
    end = int(schedule['to'][:2]) * 60 + int(schedule['to'][3:])
    return [f'{m // 60:02d}:{m % 60:02d}' for m in range(start, end + 1, schedule['every'])]


def _rule_times(rule):
    """A rule's collection times, then its recheck when it has one."""
    return [*rule['times'], *([rule['recheck']] if rule['recheck'] else [])]


def _agenda_days(agenda, frequency):
    """{weekday: times} of one agenda: the frequency's rules, or else the report's weekdays."""
    days = {}
    if frequency:
        for r in agenda['rules']:
            if r['enabled']: days.setdefault(r['weekday'], []).extend(_rule_times(r))
    else:
        for d in agenda['weekdays']: days.setdefault(d, []).extend(report_times(agenda))
    return days


def _agenda_times(schedule, report_schedule):
    """(zone, {weekday: times}) of every collection, recheck and report time (0 = Sunday)."""
    for agenda in (schedule, report_schedule):
        if not agenda: continue
        days = _agenda_days(agenda, agenda is schedule)
        yield ZoneInfo(agenda['timezone']), days


def agenda_near(schedule, report_schedule, now_ts, lead=AGENDA_LEAD_SECONDS, tail=AGENDA_TAIL_SECONDS):
    """True from `lead` seconds before a collection or report time until `tail` seconds after it."""
    for zone, days in _agenda_times(schedule, report_schedule):
        today = datetime.fromtimestamp(now_ts, zone).date()
        for offset in (-1, 0, 1):
            day = today + timedelta(days=offset)
            for wall in days.get((day.weekday() + 1) % 7, ()):
                at = datetime(day.year, day.month, day.day, int(wall[:2]), int(wall[3:]), tzinfo=zone).timestamp()
                if -tail <= at - now_ts <= lead: return True
    return False


def missed_new_slots(old_status, old_at, new_status, now_ts):
    """Today's collection times that the newer agenda has, the older one did not, and that already
    passed since the older answer (ecossistema#1450, finding 1): a time created or moved in the ADM
    while this computer was quiet runs once, late, instead of being skipped. Only within one quiet
    refresh: a computer that was asleep or offline never replays."""
    try:
        if old_status is None or old_at is None: return set()
        new, old = new_status['settings']['schedule'], old_status['settings']['schedule']
        if not new or new == old: return set()
        zone = ZoneInfo(new['timezone'])
        now, since = datetime.fromtimestamp(now_ts, zone), datetime.fromtimestamp(old_at, zone)
        if not 0 <= now_ts - old_at <= QUIET_REFRESH_SECONDS + 60 or since.date() != now.date(): return set()
        weekday = (now.weekday() + 1) % 7

        def slots(schedule):
            return {(r['shift'], t) for r in ((schedule or {}).get('rules') or ()) if r['enabled'] and r['weekday'] == weekday
                    for t in [*r['times'], *([r['recheck']] if r['recheck'] else [])]}
        missed = set()
        for shift, wall in slots(new) - slots(old):
            at = now.replace(hour=int(wall[:2]), minute=int(wall[3:]), second=0, microsecond=0)
            if since < at <= now: missed.add((now.date().isoformat(), shift, wall))
        return missed
    except (KeyError, TypeError, ValueError):  # ZoneInfoNotFoundError is a KeyError.
        return set()


def report_hash(rows):
    """studentReportHashV2 in the Ecossistema: the rows without their position in the sheet, each as
    canonical JSON, in order. The Smecel swaps rows that tie in its own order from one export to the
    next (seen 29/10/2026): the same report gives the same hash whatever the order."""
    return payload_hash(sorted(canonical_frequency({k: v for k, v in row.items() if k != 'sourceRow'}).decode('utf-8')
                               for row in rows))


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
            or capture.get('destination') != 'local_memory' or snapshot.get('year') != ACADEMIC_YEAR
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
        reference = {'academicYear': ACADEMIC_YEAR, 'sourceClassId': source_class['class_id'],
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
    version = hashlib.sha256(canonical_frequency({'academicYear': ACADEMIC_YEAR, 'sourceClassId': source_class['class_id'],
        'observedAt': capture['captured_at'], 'htmlSha256': capture['html_sha256'], 'parserVersion': 'smecel-annual-v4'})).hexdigest()
    return {'operation': 'collect', 'academicYear': ACADEMIC_YEAR, 'requestId': request_id, 'fencingToken': fencing,
            'classId': server_class['classId'], 'expectedRevision': server_class['revision'],
            'sourceVersion': SHA256_PREFIX + version, 'sourceClassId': source_class['class_id'],
            'sourceClassLabel': source_class['name'], 'observedAt': capture['captured_at'], 'rosterComplete': False,
            'records': records, 'marks': sorted(marks, key=lambda m: (m['recordKey'], m['date'], m['slot'])),
            'coverage': [{'recordKey': k, 'date': d, 'slots': sorted(slots), 'complete': (k, d) not in unresolved_days,
                          # Only when there is one: a day without FP is sent exactly as before.
                          **({'pending': sorted(pending[(k, d)])} if (k, d) in pending else {})}
                         for (k, d), slots in sorted(coverage.items())]}


class _ClassReads:
    """The classes of a run still to read, and what the diaries that failed left behind
    (FrequencyRuntime._collect_classes)."""

    def __init__(self, pairs):
        self.queue = list(pairs)  # (source, central) still to read, in order.
        self.retried = {}  # class_id: (reason, read_ms) of a first read that is tried again at the end.
        self.failed = []  # Names of the classes whose diary could not be read.
        self.same = []  # (source, central, content hash, read_ms) waiting for the run's single message.
        self.alone = set()  # class_id the Ecossistema did not confirm in that message: sent by itself.
        self.last_failed, self.previous = False, None  # The last read failed, and its class's name.


class FrequencyRuntime:
    def __init__(self, access, provider, source, directory=None, *, storage=None, clock=time.time,
                 on_started=lambda: None, on_finished=lambda failed: None,
                 history=None, on_alert=lambda code: None):
        self._access, self._provider, self._source, self._clock = access, provider, source, clock
        self._storage = storage or ProtectedStorage(directory, clock=clock)
        self._history = history or CollectorHistory(self._storage.directory.parent, clock=clock)
        self._on_alert = on_alert
        self._lock = threading.RLock()
        self._bracket = threading.local()
        self._operation = threading.Lock()
        # One concession request or heartbeat at a time (see _heartbeat).
        self._lease_gate = threading.Lock()
        self._epoch = 0
        self._active, self._paused, self._closed = False, False, False
        self._exiting = False  # An update asked the app to quit: start nothing new.
        self._school_paused = False
        self._state, self._code = 'connect', None
        self._transient = None  # (code, first seen, already in history)
        self._status, self._lease, self._class, self._last_receipt = None, None, None, None
        self._progress = {'completed': 0, 'total': 0, 'classLabel': None}
        # From the start of a run until its classes are known (Smecel login, class list, lease): the
        # window shows the progress bar at once, not after the login (owner request 29/10/2026).
        self._preparing = False
        self._minute = None
        self._fired = set()
        self._pending_slots, self._last_schedule = set(), None
        self._stale = {}  # Fenced, uncommitted batches by source class (see _drain).
        self._schedule_read_at = None  # When the weekly grid was last read (this session).
        self._source_blocked = False
        # Shifts of a run whose Smecel session expired, read again at the next tick with the saved
        # login (owner request 23/10/2026: never wait for the next slot). Once per failed run.
        self._login_retry = None
        self._login_missed = set()  # Slots that passed while waiting for someone to sign in.
        # A scheduled slot another computer took (owner request 29/10/2026): if that computer stops
        # mid-run, its concession lapses and this one collects the rest without waiting for the next
        # slot. {'shifts', 'since', 'day'}; cleared by any run here and at the end of the day.
        self._standby = None
        # The Smecel's "Relatório de alunos" (owner decision 29/10/2026): a run of its own, on its own
        # agenda, never with a frequency run (the same operation lock). A slot that finds a run going
        # on waits for it and runs once, right after.
        self._report = {'running': False, 'preparing': False, 'code': None}
        # The report alone paused on this computer (owner request 05/11/2026); the frequency goes on.
        # The frequency's own pause still stops both.
        self._report_paused = False
        self._report_fired, self._report_pending, self._last_report_schedule = set(), None, None
        self._last_tick = 0
        self._status_at = None  # When the Ecossistema last answered a status (local clock).
        self._check_unanswered = False  # The scheduler's last check got no usable answer (see _fresh).
        self._last_trace = None  # The last internal failure written to the history (see _trace).
        self._thread = None
        self._stop = threading.Event()
        self._on_started, self._on_finished = on_started, on_finished

    def _request(self, payload):
        if getattr(self._bracket, 'active', False):
            return self._provider.frequency_request(payload)
        return self._access.run(lambda: self._provider.frequency_request(payload))

    def _verified(self, work):
        """Run consecutive steps inside ONE access bracket on this thread.

        Every bracket is still opened and closed by a fresh online verification
        with the same identity, as a single access.run. Only the duplicate
        checks between back-to-back steps disappear. Other threads (heartbeat)
        keep their own brackets; transmissions stay outside this one."""
        def bracketed():
            self._bracket.active = True
            try: return work()
            finally: self._bracket.active = False
        return self._access.run(bracketed)

    def _mutation(self, operation, **fields):
        payload = {'operation': operation, 'academicYear': ACADEMIC_YEAR, 'requestId': str(uuid.uuid4()), **fields}
        reply = self._committed(self._request(payload), payload)
        if operation in {'save-settings', 'save-report-settings'} and reply.get('settingsRevision') != fields['expectedRevision'] + 1:
            raise FrequencyError('unavailable')
        return reply

    def _status_request(self, payload):
        # The status only reads: outside a bracket it reuses a recent online check (issue #1426, 6).
        if getattr(self._bracket, 'active', False):
            return self._provider.frequency_request(payload)
        light = getattr(self._access, 'run_light', None)
        if light is None:
            return self._request(payload)
        return light(lambda: self._provider.frequency_request(payload))

    def _fresh(self):
        # A server timestamp is generated after the local request begins. Using
        # this earlier local bound never overstates an existing lease deadline.
        requested_at = self._clock()
        value = self._status_request({'operation': 'status', 'academicYear': ACADEMIC_YEAR})
        try: received_at = self._checked_status(value, requested_at)
        except (KeyError, ValueError, TypeError): raise FrequencyError('unavailable') from None
        # Internal-only metadata; never exposed through the desktop bridge.
        value['_request_started_at'] = requested_at
        # Status is proof-bound to the current generation. An unreceipted
        # queue encrypted for the previous generation must not be silently
        # erased or used as if it belonged to the new one.
        self._bind_storage()
        with self._lock:
            self._pending_slots |= missed_new_slots(self._status, self._status_at, value, received_at)
            self._status = value
            self._status_at = received_at
            self._school_paused = value['settings']['paused']
            if self._state == 'paused' and self._active and not self._paused and not self._school_paused:
                self._state, self._code = 'reserve', None
            # A run's own status checks keep the report's agenda current for a time that comes meanwhile.
            self._last_report_schedule = agendas(value, received_at)[1]
            # The Ecossistema answered: a "no connection" notice left by an earlier attempt (the
            # computer woke up before its network) no longer holds until the next scheduled time.
            if self._code == 'ACCESS_UNAVAILABLE' and self._state == 'reserve':
                self._code = None
                self._transient = None
            # Nor does a check the Ecossistema failed to answer once ('unavailable'): it stayed on
            # the window as an error until the next collection, hours later, with nothing wrong any more.
            elif self._check_unanswered and self._code == 'unavailable' and self._state == 'error':
                self._state, self._code = 'reserve', None
                self._transient = None
            # Its time agrees with this computer's: a clock notice left by an earlier check no
            # longer holds once the Windows clock is fixed, and the collector waits again.
            elif self._code == 'CLOCK_OUT_OF_SYNC':
                self._state, self._code = 'reserve', None
            self._check_unanswered = False
        return value

    def _checked_status(self, value, requested_at):
        """Checks a status answer of the Ecossistema and returns when it arrived (local clock).
        A malformed answer raises KeyError, ValueError or TypeError."""
        if (value['contractVersion'] != 2 or value['state'] != 'ready' or value['academicYear'] != ACADEMIC_YEAR
                or not isinstance(value['classes'], list) or not isinstance(value['settings'], dict)):
            raise ValueError()
        server_time = stamp(value['serverTime'])
        received_at = self._clock()
        # For a synchronized client the server's timestamp must lie
        # between local request start and response reception (allow 5s).
        # This catches both signs of Windows clock drift without treating
        # ordinary network latency as clock drift.
        if server_time < requested_at - 5 or server_time > received_at + 5:
            raise FrequencyError('CLOCK_OUT_OF_SYNC')
        settings = value['settings']
        if type(settings['revision']) is not int or settings['revision'] < 0 or type(settings['paused']) is not bool: raise ValueError()
        if settings['schedule'] is not None: validate_schedule(settings['schedule'])
        # A server before the automatic report has no reportSchedule: no report agenda.
        if settings.get('reportSchedule') is not None: validate_report_schedule(settings['reportSchedule'])
        if value.get('lastSchoolDay') is not None: date.fromisoformat(value['lastSchoolDay'])
        for c in value['classes']:
            if (type(c['classId']) is not int or c['classId'] < 1 or type(c['revision']) is not int
                    or c['revision'] < 0 or not label(c['sourceClassLabel'])): raise ValueError()
        return received_at

    def _committed(self, reply, payload):
        if (not isinstance(reply, dict) or reply.get('contractVersion') != 2 or reply.get('state') != 'committed'
                or reply.get('operation') != payload['operation'] or reply.get('requestId') != payload['requestId']):
            raise FrequencyError('unavailable')
        return reply

    def _check(self, epoch, lease=True):
        with self._lock:
            if self._closed or epoch != self._epoch or self._paused or not self._active: raise FrequencyError('CANCELLED')
            if self._school_paused: raise FrequencyError('paused')
            if lease and (self._lease is None or self._lease['deadline'] <= self._clock()): raise FrequencyError('lease-fenced')

    def activate(self):
        status = self._fresh()
        self._storage.bind(*self._provider.storage_binding())
        remembered = self._storage.enable()
        ready = getattr(self._source, 'ready', None)
        if ready is None or ready():
            self._access.run(lambda: self._source.remember_if_ready(self._storage))
        with self._lock:
            if self._closed: raise FrequencyError('CANCELLED')
            self._active, self._paused = True, False
            self._state, self._code = ('paused' if status['settings']['paused'] else 'reserve'), None
            self._history.record('activated')
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name='collector-scheduler', daemon=True)
                self._thread.start()
        return {**self.public_status(), 'rememberSession': remembered}

    def _loop(self):
        while not self._stop.wait(1):
            now = self._clock()
            elapsed = now - self._last_tick
            # Clock corrections must not suspend collection checks until the
            # old wall-clock time is reached again. _fired still blocks repeats.
            if 0 <= elapsed < CHECK_SECONDS: continue
            if self._quiet(now): continue
            self._last_tick = now
            try: self.tick()
            except Exception as error: self._error(error)

    def _quiet(self, now):
        """No check this time: away from the agenda, with a recent answer and nothing waiting."""
        with self._lock:
            status, answered = self._status, self._status_at
            waiting = (self._pending_slots or self._login_retry is not None or self._login_missed
                       or self._standby is not None or self._report_pending is not None)
        if status is None or answered is None or waiting or self._operation.locked(): return False
        if not 0 <= now - answered < QUIET_REFRESH_SECONDS: return False
        try: return not agenda_near(*agendas(status, now), now)
        except (KeyError, TypeError, ValueError): return False  # ZoneInfoNotFoundError is a KeyError.

    @staticmethod
    def _state_for(code):
        # No network for a moment is a wait, not a fault: the collector retries
        # by itself, so every consumer (tray, window, fox, snapshot) sees 'reserve'.
        if code in {'lease-busy', 'NO_CLASSES_IN_SHIFT', 'ACCESS_UNAVAILABLE'}: return 'reserve'
        if code in {'SOURCE_LOGIN_REQUIRED', 'SOURCE_LOGIN_FAILED'}: return 'login-required'
        if code in {'paused', 'CANCELLED'}: return 'paused'
        return 'error'

    @staticmethod
    def _code_of(error):
        """The sanitized code of a failure, one of SAFE_CODES."""
        code = getattr(error, 'code', 'unavailable')
        if isinstance(error, SessionError):
            # A diary that failed after the list was validated is a read
            # problem, retried at the next time; anything else asks for login.
            code = str(error) if str(error) in {'SOURCE_LOGIN_FAILED', 'SOURCE_READ_FAILED'} else 'SOURCE_LOGIN_REQUIRED'
        return code if code in SAFE_CODES else 'unavailable'

    def _trace(self, error):
        """'TypeError frequency_runtime.py:820' for a failure that is this program's own (not the
        network, the Ecossistema, the Smecel or the Windows protection), else None. The type and the
        place alone, never the message, which could carry data. Until 18/12/2026 such a failure
        looked like a network blip and left no trace anywhere."""
        if isinstance(error, (AccessDenied, SessionError, StorageError)): return None
        import traceback
        own = os.path.dirname(os.path.abspath(__file__))
        frames = [f for f in traceback.extract_tb(error.__traceback__) if os.path.dirname(os.path.abspath(f.filename)) == own]
        place = f' {os.path.basename(frames[-1].filename)}:{frames[-1].lineno}' if frames else ''
        return type(error).__name__ + place

    def _error(self, error, label=None):
        code = self._code_of(error)
        trace = self._trace(error)
        if trace and trace != self._last_trace:
            # Once per place while the program is open: one that repeats at every check is one line.
            self._last_trace = trace
            self._history.record('failure', code=code, label=trace, reason='internal-error')
        # With a saved Smecel login an expired session is retried at the next
        # scheduled time. A refused password or no saved login waits for a person.
        blocks_source = code == 'SOURCE_LOGIN_FAILED' or (
            code == 'SOURCE_LOGIN_REQUIRED' and self._storage.load_credential() is None)
        with self._lock:
            changed = self._code != code
            interrupted_run = self._state == 'collecting'
            self._code = code
            if blocks_source: self._source_blocked = True
            self._state = self._state_for(code)
            if code in {'lease-fenced', 'not-authorized', 'paused'}: self._lease = None
        if code in TRANSIENT_CODES and not interrupted_run: self._note_transient(error, code, changed, label)
        elif code not in QUIET_CODES and changed: self._history.record('failure', code=code, label=label, reason=failure_reason(error))
        if code in ALERT_CODES and changed:
            try: self._on_alert(code)
            except Exception: pass

    def _note_transient(self, error, code, changed, label):
        """A network or Ecossistema blip reaches the history only once it lasted TRANSIENT_GRACE_SECONDS."""
        now = self._clock()
        if changed or self._transient is None or self._transient[0] != code:
            self._transient = (code, now, False)
        if not self._transient[2] and now - self._transient[1] >= TRANSIENT_GRACE_SECONDS:
            self._transient = (code, self._transient[1], True)
            self._history.record('failure', code=code, label=label, reason=failure_reason(error))

    def public_status(self):
        count = getattr(self._source, 'saved_class_count', None)
        try: selected = count() if count else None
        except Exception: selected = None
        with self._lock:
            return {'selectedClasses': selected, 'classesMode': 'all' if selected is None and count else 'chosen',
                    'state': self._state, 'code': self._code, 'active': self._active, 'localPaused': self._paused,
                    'persistent': self._storage.persistent, 'progress': dict(self._progress),
                    'preparing': self._preparing,
                    'credential': self._storage.credential_status(),
                    'lastReceipt': self._last_receipt,
                    'report': dict(self._report, paused=self._report_paused),
                    # What the Ecossistema did with the last report (no student names reach a device).
                    'studentReport': copy.deepcopy(self._status.get('studentReport')) if self._status else None,
                    # After the school year only its button starts the frequency: the window says so.
                    'yearOver': bool(self._status) and year_over(self._status, self._clock()),
                    # Status shown locally contains operational settings only.
                    'settings': copy.deepcopy(self._status['settings']) if self._status else None}

    def refresh(self, force=False):
        # While a run goes on, the run itself keeps the status current. Asking the Ecossistema too
        # queues behind the run's own transaction on the school's row, and a slow one made the run's
        # send time out (29/10/2026, the 8C at 17:19): the window shows what this computer has.
        if self._operation.locked(): return self.public_status()
        # Nor when the scheduler has just asked (it does every CHECK_SECONDS near the agenda): the
        # window's own poll then repeated the same question a moment later. force: after a change
        # this computer made, whose result the window shows at once.
        with self._lock: answered = self._status_at
        if force or answered is None or not 0 <= self._clock() - answered < CHECK_SECONDS: self._fresh()
        return self.public_status()

    def _bind_storage(self):
        # A synthetic/unconfigured access port has no native device provider.
        # It cannot authorize collection; only a real provider supplies a
        # generation against which protected storage can be bound.
        if self._provider is None: return
        try:
            binding = self._provider.storage_binding()
        except AccessDenied:
            return  # Not yet paired; no storage authority is available.
        self._storage.bind(*binding)  # Pending batches and corruption MUST propagate.
        # Bound with the live generation and still undecryptable: an older
        # generation's queue that nothing can receipt. Set aside, kept and logged,
        # so collection continues without anyone discarding it by hand.
        if self._storage.quarantine_unreadable_queue():
            self._history.record('queue-quarantined')
        restored, self._storage.restored = self._storage.restored, 0
        if restored: self._history.record('queue-restored', sent=restored)

    def save_credential(self, email, password):
        self._storage.bind(*self._provider.storage_binding())
        self._storage.save_credential(email, password)
        with self._lock:
            self._source_blocked = False
            if self._state == 'login-required': self._state, self._code = 'reserve', None
        return self.public_status()

    def forget_credential(self):
        self._storage.bind(*self._provider.storage_binding())
        self._storage.clear_credential()
        return self.public_status()

    def saved_credential(self):
        """Python-only: the login reaches the isolated Edge worker, never the window."""
        self._bind_storage()
        return self._storage.load_credential()

    def _acquire(self, status, force=False):
        if status['settings']['paused']: raise FrequencyError('paused')
        if not force and self._lease and self._lease['deadline'] > self._clock(): return
        existing = status.get('lease')
        if not force and existing is not None:
            device_id, _ = self._provider.storage_binding()
            remaining = stamp(existing['expiresAt']) - stamp(status['serverTime'])
            deadline = status['_request_started_at'] + remaining - 2
            if existing.get('deviceId') == device_id and type(existing.get('fencingToken')) is int and deadline > self._clock():
                with self._lock:
                    self._lease = {**existing, 'deadline': deadline}
                return
        # The server's maximum: a slow network (several seconds per request) must
        # not let one class outlive its concession and fence the whole run.
        request = {'operation': 'lease', 'academicYear': ACADEMIC_YEAR, 'requestId': str(uuid.uuid4()), 'durationSeconds': LEASE_SECONDS}
        with self._lease_gate:
            requested_at = self._clock()
            reply = self._committed(self._request(request), request)
        if type(reply.get('fencingToken')) is not int or reply['fencingToken'] < 1: raise FrequencyError('unavailable')
        # The database issues exactly the requested lease *after*
        # this request begins. A deadline based on the request start is a safe
        # lower bound even when the preceding status or network is slow. Do not
        # infer the full lease of freshness from the time the reply arrived.
        if stamp(reply['expiresAt']) <= stamp(status['serverTime']): raise FrequencyError('lease-fenced')
        deadline = requested_at + LEASE_SECONDS - 2
        if deadline <= self._clock(): raise FrequencyError('lease-fenced')
        with self._lock:
            self._lease = {**reply, 'deadline': deadline}
            self._show_lease_taken()

    def _show_lease_taken(self):
        """The state shown once a new concession is held. Called with self._lock held."""
        if self._source_blocked: self._state, self._code = 'login-required', 'SOURCE_LOGIN_REQUIRED'
        elif self._code not in {None, 'lease-busy', 'unavailable', 'CANCELLED', 'paused'}: self._state = 'error'
        # Each class renews the lease: a run in progress stays 'collecting', so the window keeps
        # its progress bar and the heartbeat reports the run (21/10/2026: it showed 'ready').
        elif self._state == 'collecting': self._code = None
        else: self._state, self._code = 'ready', None

    def _has_saved_selection(self):
        # This is only a cheap negative readiness check. A persisted choice is
        # never authorization to collect: operational_catalog revalidates it
        # against the live Smecel class list before any source capture.
        check = getattr(self._source, 'has_saved_class_selection', None)
        return check() if check is not None else True

    def _release_if_ineligible(self, status=None):
        """Yield an owned school lease on a known local blocker or empty agenda.

        Use the server's current token rather than a possibly expired cached
        token. If network access fails, the server TTL remains the safe fallback.
        A foreign device's lease must never be touched.
        """
        try:
            if status is None: status = self._fresh()
            lease = status.get('lease')
            if lease is not None and lease.get('deviceId') == self._provider.storage_binding()[0]:
                self._mutation('release', fencingToken=lease['fencingToken'], code='NOT_READY')
        except Exception:
            pass  # Safe fallback is expiry; never mask the actionable blocker.
        finally:
            with self._lock: self._lease = None

    def _heartbeat(self, epoch):
        self._check(epoch)
        status = self._fresh()
        if status['settings']['paused']: raise FrequencyError('paused')
        # The concession is read and reported with no new one asked for in between. Each class takes
        # a new one: a heartbeat that reached the Ecossistema just after it carried the replaced
        # concession, and every such one became a 'lease-fenced' line in the school's failure list
        # (15 to 35 a school day until 16/11/2026).
        with self._lease_gate:
            with self._lock:
                # The run gave its concession back while this heartbeat asked the status (a failed
                # run): nothing to report, and nothing of the run to cancel.
                if self._lease is None: raise FrequencyError('lease-fenced')
                fencing = self._lease['fencingToken']
                state = self._heartbeat_state()
                class_id = self._class
                code = self._code.replace('-', '_').upper() if self._code and state in {'error', 'login-required'} else None
            request = {'operation': 'heartbeat', 'academicYear': ACADEMIC_YEAR, 'requestId': str(uuid.uuid4()),
                       'fencingToken': fencing, 'status': state, 'classId': class_id, 'code': code}
            reply = self._committed(self._request(request), request)
        if reply.get('fencingToken') != fencing or reply.get('expiresAt') is None: raise FrequencyError('lease-fenced')
        remaining = stamp(reply['expiresAt']) - stamp(status['serverTime'])
        if not 0 < remaining <= LEASE_SECONDS + 5: raise FrequencyError('lease-fenced')
        # Heartbeats report status; the server explicitly does not renew the
        # grant. A delayed heartbeat must never extend our original deadline.
        deadline = status['_request_started_at'] + remaining - 2
        if deadline <= self._clock(): raise FrequencyError('lease-fenced')
        with self._lock:
            if epoch != self._epoch or self._lease is None: raise FrequencyError('CANCELLED')
            if self._lease['fencingToken'] != fencing: return status
            self._lease['deadline'] = min(self._lease['deadline'], deadline)
        return status

    def _heartbeat_state(self):
        """The status a heartbeat reports. Called with self._lock held."""
        if self._state == 'collecting': return 'collecting'
        if self._source_blocked: return 'login-required'
        if self._state == 'error': return 'error'
        return 'ready'

    def tick(self):
        with self._lock:
            if self._closed or self._exiting or not self._active or self._paused: return
        if self._operation.locked():
            self._note_busy_slot()
            self._note_busy_report()
            return
        try: status = self._fresh()
        except Exception:
            # No answer in a collection time's own minute (a blip of the network or the Ecossistema):
            # the time waits and runs once the answer comes, the same day, instead of being lost
            # without a line in the history. A computer asleep makes no check and replays nothing.
            self._note_busy_slot()
            self._note_busy_report()
            self._check_unanswered = True
            raise
        if status['settings']['paused']:
            self.cancel(purge=False, school_pause=True)
            return
        schedule = self._last_schedule = agendas(status, self._clock())[0]
        if self._report_tick(status):
            self._note_busy_slot()  # A frequency time of this same minute: right after the report.
            return
        if self._code == 'CENTER_CLASSES_REQUIRED' and status['classes']:
            with self._lock: self._code, self._state = None, 'reserve'
        if not self._eligible_tick(status, schedule): return
        # A school-wide lease is reserved only by collect(), after verifying
        # real Smecel selections intersect the currently scheduled shifts.
        # Keeping one while idle would starve a PC responsible for another
        # shift, even if this machine has unrelated saved classes.
        self._release_if_ineligible(status)
        now = datetime.fromtimestamp(self._clock(), ZoneInfo(schedule['timezone']))
        if self._take_over(status, now): return
        minute = now.strftime('%Y-%m-%dT%H:%M%z')
        if minute == self._minute: return
        self._minute = minute  # No replay after sleep/offline, including DST.
        shifts, keys, late = self._slots_due(schedule, now)
        if shifts: self._start_scheduled(shifts, keys, late)

    def _eligible_tick(self, status, schedule):
        """False when the tick ends here: no executable agenda, no class to collect, a login retry
        just started or a known blocker."""
        # A device with no executable agenda or a known source blocker must
        # not monopolise the school lease. Eligible leaders still heartbeat
        # every 30 s so that the admin sees connected/standby computers.
        if schedule is None or not any(
            r['enabled'] and (r['times'] or r['recheck']) for r in schedule['rules']
        ):
            self._pending_slots = set()  # An emptied agenda cancels delayed slots.
            self._release_if_ineligible(status)
            return False
        if not status['classes']:
            self._error(FrequencyError('CENTER_CLASSES_REQUIRED'))
            self._release_if_ineligible(status)
            return False
        if not self._has_saved_selection():
            self._error(FrequencyError('NO_SELECTED_CLASSES'))
            self._release_if_ineligible(status)
            return False
        if self._code == 'NO_SELECTED_CLASSES':
            self.source_ready()
        if self._start_login_retry(): return False
        return not self._blocked_tick(status)

    def _start_login_retry(self):
        """Reads again, at once, the shifts of a run that met an expired Smecel session. True when
        the tick is spent."""
        retry, self._login_retry = self._login_retry, None
        if retry is None or self._source_blocked: return False
        # The previous run met an expired Smecel session and a login is saved: read again now.
        if not self._operation.acquire(blocking=False): return True
        self._history.record('login-retry')
        def run_retry():
            try: self.collect(retry['shifts'], _claimed=True, _retry=True)
            finally: self._operation.release()
        threading.Thread(target=run_retry, daemon=True, name='collector-capture').start()
        return True

    def _blocked_tick(self, status):
        """True when a known blocker keeps this computer from collecting (its concession given back)."""
        # An expired session with a saved login is not a blocker: the next slot signs in again.
        blockers = {'SOURCE_LOGIN_FAILED', 'NO_SELECTED_CLASSES',
                    'CENTER_CLASSES_REQUIRED', 'SOURCE_CLASS_UNAVAILABLE',
                    'source-invalid', 'identity-review',
                    'PROTECTED_STORAGE_UNAVAILABLE', 'PROTECTED_STORAGE_LIMIT', 'PENDING_BATCHES'}
        if self._source_blocked or self._code in blockers:
            # Slots missed while waiting for someone to sign in run once, right after the login.
            if self._source_blocked:
                before = set(self._pending_slots)
                self._note_busy_slot()
                self._login_missed |= self._pending_slots - before
            self._release_if_ineligible(status)
            return True
        return False

    def _slots_due(self, schedule, now):
        """(shifts, keys, late) of this minute: its own agenda times plus the delayed slots that
        still exist in the agenda."""
        civil_day, wall_time = now.date().isoformat(), now.strftime('%H:%M')
        oldest = (now.date() - timedelta(days=7)).isoformat()
        self._fired = {key for key in self._fired if key[0] >= oldest}
        shifts = {r['shift'] for r in schedule['rules'] if r['enabled'] and r['weekday'] == (now.weekday() + 1) % 7
                  and wall_time in [*r['times'], r['recheck']] and (civil_day, r['shift'], wall_time) not in self._fired}
        keys = {(civil_day, shift, wall_time) for shift in shifts}
        late = self._late_slots(schedule, now, civil_day)
        if late:
            shifts |= {k[1] for k in late}; keys |= late
            kind = 'login-catch-up' if late & self._login_missed else 'late-start'
            self._history.record(kind, label=', '.join(sorted({k[2] for k in late})))
        # Kept only while still waiting: a slot requeued by _start_scheduled stays a login catch-up
        # next minute (self._pending_slots was just emptied, so intersecting with it lost that label).
        self._login_missed &= late
        return shifts, keys, late

    def _late_slots(self, schedule, now, civil_day):
        """The delayed slots that run now; the ones the agenda no longer has are cancelled."""
        # Slots that came while a long collection was still running run once,
        # coalesced, right after it ends (never in parallel, never after sleep).
        # Each delayed slot must still exist in the agenda as it is now: an
        # edited, removed or disabled time is cancelled, not run.
        today = (now.weekday() + 1) % 7
        live = {(r['shift'], t) for r in schedule['rules'] if r['enabled'] and r['weekday'] == today
                for t in _rule_times(r)}
        pending = {k for k in self._pending_slots if k not in self._fired}
        late = {k for k in pending if k[0] == civil_day and (k[1], k[2]) in live}
        cancelled = pending - late
        self._pending_slots = set()
        if cancelled:
            self._history.record('late-cancelled', label=', '.join(sorted({k[2] for k in cancelled})))
        return late

    def _start_scheduled(self, shifts, keys, late):
        """Starts the run of this minute's slots in its own thread, unless a blocker stands."""
        # lease-fenced and revision-conflict are NOT blockers: a fenced batch
        # waits for a confirmed re-read and the next status carries the new
        # class revision, so the next slot heals them without anyone.
        if self._source_blocked or self._code in {'source-invalid',
               'PROTECTED_STORAGE_UNAVAILABLE', 'PROTECTED_STORAGE_LIMIT', 'SOURCE_CLASS_UNAVAILABLE',
               'identity-review'}: return
        if not self._operation.acquire(blocking=False):
            self._pending_slots |= late
            self._minute = None  # A concurrent command may finish within this minute.
            return
        try:
            self._fired.update(keys)
            self._login_missed -= keys
            # The scheduler owns this lock until the worker finishes. This
            # also releases it for injected test workers and early errors.
            def run_scheduled():
                try: self.collect(shifts, _claimed=True)
                finally: self._operation.release()
            threading.Thread(target=run_scheduled, daemon=True, name='collector-capture').start()
        except Exception:
            self._fired.difference_update(keys)
            self._minute = None
            self._operation.release()
            raise

    def _take_over(self, status, now):
        """The computer that had this slot stopped (owner request 29/10/2026): no live concession
        any more and a class of the slot's shifts with no collection since the slot began. Runs the
        slot once, here, at once; a slot the other computer finished leaves nothing to do."""
        with self._lock: standby = self._standby
        if standby is None: return False
        if now.date() != standby['day']:
            with self._lock: self._standby = None
            return False
        if status.get('lease') is not None: return False
        done = {c['classId'] for c in status.get('collections') or []
                if isinstance(c, dict) and stamp(c.get('receivedAt')) >= standby['since']}
        if all(c['classId'] in done for c in status['classes'] if c['shift'] in standby['shifts']):
            with self._lock: self._standby = None
            return False
        if not self._operation.acquire(blocking=False): return False
        with self._lock: self._standby = None
        self._history.record('standby-takeover')
        def run_takeover():
            try: self.collect(standby['shifts'], _claimed=True)
            finally: self._operation.release()
        threading.Thread(target=run_takeover, daemon=True, name='collector-capture').start()
        return True

    def _report_slot(self, schedule):
        """(civil day, time) when this minute is one of the report's times, else None."""
        if not schedule or not schedule['enabled']: return None
        now = datetime.fromtimestamp(self._clock(), ZoneInfo(schedule['timezone']))
        wall = now.strftime('%H:%M')
        if (now.weekday() + 1) % 7 not in schedule['weekdays'] or wall not in report_times(schedule): return None
        return now.date().isoformat(), wall

    def _note_busy_report(self):
        """A report time that found a run going on: it runs once when the run ends."""
        slot = self._report_slot(self._last_report_schedule)
        if slot is not None and slot not in self._report_fired:
            self._report_fired.add(slot)
            self._report_pending = slot

    def _report_tick(self, status):
        """Starts the report when one of its times comes (or a time that found a run going on), unless
        a frequency slot is waiting too: the frequency goes first. True when the tick is spent."""
        schedule = self._last_report_schedule = agendas(status, self._clock())[1]
        if not schedule or not schedule['enabled'] or self._source_blocked or self._report_paused:
            self._report_pending = None
            return False
        if self._pending_slots: return False
        now = datetime.fromtimestamp(self._clock(), ZoneInfo(schedule['timezone']))
        today = now.date().isoformat()
        self._report_fired = {k for k in self._report_fired if k[0] >= (now.date() - timedelta(days=7)).isoformat()}
        pending, self._report_pending = self._report_pending, None
        # A time removed from the agenda (or of another day) while it waited is not run.
        due = pending if (pending and pending[0] == today and (now.weekday() + 1) % 7 in schedule['weekdays']
                          and pending[1] in report_times(schedule)) else None
        if due is None:
            slot = self._report_slot(schedule)
            if slot is None or slot in self._report_fired: return False
            due = slot
        self._report_fired.add(due)
        if not self._operation.acquire(blocking=False):
            self._report_pending = due
            return True
        def run_report():
            try: self.collect_report(_claimed=True)
            finally: self._operation.release()
        threading.Thread(target=run_report, daemon=True, name='collector-report').start()
        return True

    def collect_report(self, *, _claimed=False):
        """Reads the Smecel's "Relatório de alunos" and sends it (owner decision 29/10/2026).

        The rows go whole when the report changed, or once a day; otherwise only the content's hash
        (the local copy, as for the diaries), and the Ecossistema asks for the whole report when its
        last one is another. The Ecossistema applies it through the Conciliação and lists there what
        it did not apply."""
        if not _claimed and not self._operation.acquire(blocking=False): return self.public_status()
        if self._exiting:
            if not _claimed: self._operation.release()
            return self.public_status()
        self._on_started()
        with self._lock: self._report = {'running': True, 'preparing': True, 'code': None}
        failed = False
        try:
            with self._lock:
                epoch = self._epoch
                if not self._active or self._paused or self._report_paused: raise FrequencyError('CANCELLED')
            self._read_and_send_report(epoch)
        except Exception as error:
            # Another computer reading the report, or a pause, is no failure: the fox beside the
            # clock kept its error face on the reserve computer until the next collection.
            failed = self._code_of(error) not in QUIET_CODES
            self._report_failed(error, epoch)
        finally:
            with self._lock: self._report.update(running=False, preparing=False)
            if not _claimed: self._operation.release()
            self._on_finished(failed)
        return self.public_status()

    def _read_and_send_report(self, epoch):
        """The report run itself, once the report is allowed to start (see collect_report)."""
        status = self._fresh()
        if status['settings']['paused']: raise FrequencyError('paused')
        if self._source_blocked: raise SessionError('SOURCE_LOGIN_REQUIRED')
        # Every computer of the school starts the report at the same times; the concession says
        # which one reads it. Taken before the Smecel (10/11/2026: the other computer read the
        # whole report and threw it away, and its history showed a run "interrupted").
        self._hold_lease(epoch)
        self._history.record('report-started')
        read_started = time.monotonic()
        catalog = self._access.run(lambda: self._source.operational_catalog(self._storage))
        year = catalog['catalog']['scope']['year']
        with self._lock: self._report['preparing'] = False
        def read():
            self._check(epoch, lease=False)
            return self._source.operational_student_report(year)
        rows = self._verified(read)['rows']
        send_started = time.monotonic()
        reply = self._send_report(rows, year, epoch, status)
        self._close_source()
        outcome = reply.get('outcome')
        code = {'review': 'REPORT_REVIEW', 'preparing': 'REPORT_PREPARING',
                'awaiting_relation': 'REPORT_AWAITING_RELATION'}.get(outcome)
        counted = lambda key: reply[key] if type(reply.get(key)) is int and reply[key] >= 0 else 0
        self._history.record('report-finished', sent=len(rows), unresolved=counted('pending'),
                             conflicts=counted('differences') + counted('invalid'), code=code,
                             unchanged=reply.get('changed') is False,
                             read_ms=round((send_started - read_started) * 1000),
                             send_ms=round((time.monotonic() - send_started) * 1000))
        # The window shows the Ecossistema's view of the report at once.
        try: self._fresh()
        except Exception: pass

    def _report_failed(self, error, epoch):
        """A failed report: its code shown and logged, the Smecel session kept or its browser closed."""
        code = self._code_of(error)
        with self._lock: self._report['code'] = code
        # A refused Smecel password blocks the frequency too: one place shows it.
        if code == 'SOURCE_LOGIN_FAILED': self._error(SessionError('SOURCE_LOGIN_FAILED'))
        if code not in QUIET_CODES: self._history.record('report-failed', code=code, reason=failure_reason(error))
        self._preserve_or_close(epoch)

    def _preserve_or_close(self, epoch):
        """After a failed run: the Smecel session saved for the next one, unless the run was stopped
        meanwhile (or saving fails), when its browser is only closed."""
        try:
            self._check(epoch, lease=False)
            self._source.preserve_and_close(self._storage)
        except Exception:
            try: self._source.close()
            except Exception: pass

    def _close_source(self):
        """The Smecel session saved and its browser closed, after a run whose data already went.

        A browser that could not be closed yet (Windows still holds its temporary files) is no
        failed run. It used to be read as an expired Smecel session: the history showed a failure
        after everything was sent and the whole collection ran again at the next check (seven
        times on 16/11/2026). The session keeps that browser and the next run finishes its cleanup
        before opening another (ManualSession.operational_catalog).

        Nor is an online check that got no answer around this local step: everything was sent, so
        the session is saved and the browser closed as after a run that failed (_preserve_or_close),
        instead of the history showing a failure with no "collection finished"."""
        try: self._access.run(lambda: self._source.preserve_and_close(self._storage))
        except SessionError: pass
        except AccessDenied as error:
            if error.code not in TRANSIENT_CODES: raise
            self._preserve_or_close(self._epoch)
        except (StorageError, RuntimeError, OSError):
            # The session could not be saved (the worker or the Windows protection): the next run
            # signs in again. The browser is closed all the same.
            try: self._source.close()
            except Exception: pass

    def _hold_lease(self, epoch):
        """Before a send that is not a class's diary (the grid, the incidents, the report): the
        school not paused and this computer's concession still live, taken again when it lapsed."""
        def lease():
            fresh = self._fresh()
            if fresh['settings']['paused']: raise FrequencyError('paused')
            if self._lease is None or self._lease['deadline'] <= self._clock(): self._acquire(fresh, force=True)
            self._check(epoch)
        self._verified(lease)

    def _receipted_request(self, payload, epoch):
        """One request that is not a diary, retried like one: the receipt first, never a blind repeat."""
        for attempt in range(3):
            self._check(epoch)
            if attempt:
                earlier = self._earlier_reply(payload, attempt)
                if earlier is not None: return earlier
            try: return self._committed(self._request(payload), payload)
            except AccessDenied as error:  # FrequencyError is an AccessDenied too.
                if error.code not in {'unavailable', 'ACCESS_UNAVAILABLE'} or attempt == 2: raise

    def _earlier_reply(self, payload, attempt):
        """Before attempt `attempt` (1 or 2) of such a request: the reply the Ecossistema kept for an
        earlier attempt, else None once the wait before the next one is over."""
        receipt = self._request({'operation': 'receipt', 'academicYear': payload['academicYear'],
                                 'requestId': payload['requestId']})
        if (receipt.get('state') != 'ready' or receipt.get('operation') != 'receipt'
                or receipt.get('requestId') != payload['requestId']): raise FrequencyError('unavailable')
        if receipt.get('result') is not None: return self._committed(receipt['result'], payload)
        if self._stop.wait(2 ** attempt): raise FrequencyError('CANCELLED')
        return None

    def _send_report(self, rows, year, epoch, status):
        digest = report_hash(rows)
        observed = datetime.fromtimestamp(self._clock(), timezone.utc).isoformat()
        version = SHA256_PREFIX + hashlib.sha256(canonical_frequency({'academicYear': year, 'observedAt': observed,
                                                                      'contentHash': digest})).hexdigest()
        today = datetime.fromtimestamp(self._clock(), ZoneInfo(school_zone(status['settings'], report=True))).date().isoformat()
        local = self._load_copy('student-report')
        if isinstance(local, dict) and local.get('contentHash') == digest and local.get('sentOn') == today:
            self._hold_lease(epoch)
            short = {'operation': 'student-report-unchanged', 'academicYear': year, 'requestId': str(uuid.uuid4()),
                     'fencingToken': self._lease['fencingToken'], 'sourceVersion': version, 'observedAt': observed,
                     'rows': len(rows), 'contentHash': digest}
            try: return self._receipted_request(short, epoch)
            except FrequencyError as error:
                if error.code != 'payload-required': raise
        reply = None
        for _ in range(REPORT_SENDS):
            self._hold_lease(epoch)
            payload = {'operation': 'student-report-collect', 'academicYear': year, 'requestId': str(uuid.uuid4()),
                       'fencingToken': self._lease['fencingToken'], 'sourceVersion': version, 'observedAt': observed,
                       'rows': rows}
            reply = self._receipted_request(payload, epoch)
            if reply.get('outcome') != 'preparing': break
        # Only a report the Ecossistema holds as finished may be skipped by the short message.
        if reply.get('outcome') in {'applied', 'review'}:
            self._save_copy('student-report', {'contentHash': digest, 'sentOn': today})
        return reply

    def save_report_settings(self, expected_revision, schedule):
        if schedule is not None: validate_report_schedule(schedule)
        if type(expected_revision) is not int or expected_revision < 0: raise FrequencyError('invalid-request')
        self._mutation('save-report-settings', expectedRevision=expected_revision, reportSchedule=schedule)
        return self.refresh(force=True)

    def _note_unknown_marks(self, preview, class_label):
        """One log entry per unknown Smecel mark, ever: which mark it is and where it was first seen.

        The position is not counted until the collector learns the mark (owner request 20/10/2026);
        the same mark in other classes or later collections is not logged again.
        """
        symbols = sorted({r.get('source_symbol') or 'icon:unrecognized'
                          for r in preview['snapshot']['records'] if r['state'] == 'unknown'})
        if not symbols: return
        seen = {e.get('code') for e in self._history.recent(MAX_ENTRIES) if e['kind'] == 'unknown-mark'}
        for symbol in symbols:
            if symbol not in seen: self._history.record('unknown-mark', code=symbol, label=class_label)

    def _note_busy_slot(self):
        """Remember a scheduled minute that found the previous collection busy."""
        schedule = self._last_schedule
        if not schedule: return
        now = datetime.fromtimestamp(self._clock(), ZoneInfo(schedule['timezone']))
        civil_day, wall_time = now.date().isoformat(), now.strftime('%H:%M')
        for r in schedule['rules']:
            if (r['enabled'] and r['weekday'] == (now.weekday() + 1) % 7 and wall_time in [*r['times'], r['recheck']]
                    and (civil_day, r['shift'], wall_time) not in self._fired):
                self._pending_slots.add((civil_day, r['shift'], wall_time))

    def collect(self, shifts=None, *, _claimed=False, _retry=False):
        # A scheduled invocation already owns the operation lock so its minute
        # cannot be marked fired before a capture is accepted.
        if not _claimed and not self._operation.acquire(blocking=False): return self.public_status()
        if self._exiting:
            # The installer is replacing the program: no capture starts now.
            if not _claimed: self._operation.release()
            return self.public_status()
        self._on_started()
        with self._lock:
            self._preparing = True
            self._standby = None
            self._progress = {'completed': 0, 'total': 0, 'classLabel': None}  # Never the last run's.
        heartbeat_stop = threading.Event()
        heartbeat, started = None, False
        try:
            with self._lock:
                epoch = self._epoch
                if not self._active or self._paused: raise FrequencyError('CANCELLED')
            status, catalog, pairs, unmatched = self._prepare_run(epoch, shifts)
            self._patiently(lambda: self._acquire(status), epoch)
            self._check(epoch)
            self._drain(epoch)
            # The grid (when due) and the incidents are steps of the run like the classes (owner request
            # 29/10/2026): they show in the progress bar and in the history.
            schedule_due = self._schedule_due()
            with self._lock:
                self._state, self._code, self._preparing = 'collecting', None, False
                self._progress = {'completed': 0, 'total': len(pairs) + 1 + schedule_due, 'classLabel': None}
            self._history.record('collection-started', sent=len(pairs))
            started = True
            heartbeat = threading.Thread(target=self._renew, args=(epoch, heartbeat_stop), name='collector-heartbeat',
                                         daemon=True)
            heartbeat.start()
            failed = self._collect_classes(epoch, pairs, school_zone(status['settings']))
            # No concession is needed here: the steps below take it again when they have something to send.
            self._check(epoch, lease=False)
            if schedule_due:
                self._collect_schedule(epoch, catalog, status, school_zone(status['settings']))
            self._collect_incidents(epoch, catalog, status)
            self._close_source()
            self._end_run(catalog, pairs, unmatched, failed)
            return self.public_status()
        except Exception as error:
            self._run_failed(error, epoch, shifts, _retry, started)
            return self.public_status()
        finally:
            with self._lock: self._preparing = False
            heartbeat_stop.set()
            if heartbeat: heartbeat.join(timeout=1)
            if not _claimed: self._operation.release()
            self._on_finished(self.public_status()['state'] == 'error')

    def _prepare_run(self, epoch, shifts):
        """(status, catalog, pairs, unmatched) of a run, known before any concession is taken."""
        status = self._patiently(self._fresh, epoch)
        # Another computer already holds the school's concession: the same refusal the Ecossistema
        # would give after this one had opened its Edge and read the Smecel's class list for nothing.
        if self._held_elsewhere(status): raise FrequencyError('lease-busy')
        self._reconcile_receipts(epoch)
        # Ineligible devices do not take the school-wide lease from a
        # healthy standby collector just to discover a known blocker.
        if not status['classes']: raise FrequencyError('CENTER_CLASSES_REQUIRED')
        if not self._has_saved_selection(): raise FrequencyError('NO_SELECTED_CLASSES')
        if self._source_blocked: raise SessionError('SOURCE_LOGIN_REQUIRED')
        # Discover first. A saved ID without a class of the requested
        # shift must never acquire the school lease from an eligible PC.
        catalog = self._access.run(lambda: self._source.operational_catalog(self._storage))
        self._check(epoch, lease=False)  # No lease is owned until eligibility is confirmed.
        selected = set(catalog['selected_class_ids'])
        sources = [c for c in catalog['catalog']['classes'] if c['class_id'] in selected]
        if catalog['unavailable_class_ids']: raise FrequencyError('SOURCE_CLASS_UNAVAILABLE')
        if not sources: raise FrequencyError('NO_SELECTED_CLASSES')
        pairs, unmatched = self._pair_classes(sources, status['classes'], shifts)
        if not pairs:
            # Zero coverage cannot be a successful scheduled window and
            # must not consume another computer's school leadership. It is
            # not a blocker either: the next slot (other shift) still runs.
            if unmatched:
                error = FrequencyError('CLASS_RECONCILIATION_REQUIRED')
                error.label = ', '.join(unmatched)
                raise error
            raise FrequencyError('NO_CLASSES_IN_SHIFT')
        return status, catalog, pairs, unmatched

    def _held_elsewhere(self, status):
        """The Ecossistema's own answer shows a live concession of another computer."""
        lease = status.get('lease')
        if not isinstance(lease, dict): return False
        try:
            live = stamp(lease.get('expiresAt')) > stamp(status['serverTime'])
            return live and lease.get('deviceId') != self._provider.storage_binding()[0]
        except AccessDenied:  # FrequencyError (a malformed lease) is an AccessDenied too.
            return False

    def _renew(self, epoch, stop):
        """The heartbeat thread of a run: reports this computer's state every 30 s until `stop`."""
        while not stop.wait(30):
            with self._lock:
                lease = self._lease
                if lease is None or lease['deadline'] <= self._clock(): continue
                fencing = lease['fencingToken']
            try: self._heartbeat(epoch)
            except Exception as error:
                # The run ended while this heartbeat was on its way: its failure is nobody's, and
                # must not cancel whatever starts next.
                if stop.is_set(): return
                # A grant that lapsed during a slow capture, or that the
                # capture loop already replaced, is renewed before the next
                # send. Only a fence on the current grant cancels the work.
                with self._lock:
                    lapsed = (self._lease is None or self._lease['fencingToken'] != fencing
                              or self._lease['deadline'] <= self._clock())
                if getattr(error, 'code', None) == 'lease-fenced' and lapsed: continue
                # Heartbeat only reports device state and does not extend
                # a lease. A transient outage cannot cancel the source
                # capture; every transmission still rechecks authority.
                if getattr(error, 'code', None) in {'unavailable', 'ACCESS_UNAVAILABLE'}:
                    continue
                self._error(error)
                self.cancel(purge=False, school_pause=getattr(error, 'code', None) == 'paused')
                return

    def _collect_classes(self, epoch, pairs, zone):
        """Reads each class of the run and sends what changed; returns the names of those whose diary
        could not be read."""
        # Classes whose diary could not be read (owner request 28/10/2026): one slow diary
        # never holds back the others; they go on and it is read again at the next time.
        # A diary the Smecel was slow to serve (it waited 30 s) is read once more at the end of
        # the run (owner request 10/11/2026: one timeout a run, a different class each time); only
        # a second failure reaches the history.
        reads = _ClassReads(pairs)
        while reads.queue:
            source, central = reads.queue.pop(0)
            self._check(epoch, lease=False)
            alone = source['class_id'] in reads.alone
            today = datetime.fromtimestamp(self._clock(), ZoneInfo(zone)).date().isoformat()
            # The source read, its comparison and, for a diary to send, the status and the
            # concession share one verified bracket; the transmission below opens its own.
            read_started = time.monotonic()
            try:
                payload, digest = self._verified(functools.partial(self._read_class, epoch, source, central, zone, today, alone))
            except SessionError as error:
                if str(error) != 'SOURCE_READ_FAILED': raise
                self._read_failed(error, epoch, reads, source, central, read_started)
                continue
            reads.last_failed = False
            send_started = time.monotonic()
            read_ms = round((send_started - read_started) * 1000)
            if payload is None:
                reads.same.append((source, central, digest, read_ms))
            else:
                unchanged = self._deliver(payload, digest, epoch, today)
                self._supersede(source['class_id'])
                with self._lock: receipt = dict(self._last_receipt or {})
                self._history.record('class-sent', label=source['name'], sent=receipt.get('resolvedRecords'),
                                     unresolved=receipt.get('unresolvedRecords'), conflicts=receipt.get('conflicts'),
                                     read_ms=read_ms, send_ms=round((time.monotonic() - send_started) * 1000),
                                     unchanged=unchanged)
            if not alone:
                with self._lock: self._progress['completed'] += 1
            if not reads.queue and reads.same: self._confirm_same(epoch, reads)
        return reads.failed

    def _read_class(self, epoch, source, central, zone, today, alone):
        """One class's diary, read and compared on this computer (owner decision 19/12/2026):
        (payload, content hash). A diary that is the same as the last whole one confirmed today asks
        the Ecossistema nothing here: (None, content hash), and it waits for the run's single message
        (_confirm_same). A diary to send gets the class's status and a new concession first.
        `alone`: the Ecossistema did not confirm the class in that message."""
        self._keep_lease(epoch)
        with self._lock:
            self._class = central['classId']
            self._progress['classLabel'] = source['name']
        try:
            preview = self._source.operational_capture(source['class_id'])
        except SessionError as error:
            # The list was just validated: a failed diary is a read
            # problem (shown as such), not a reason to ask for login.
            raise SessionError('SOURCE_READ_FAILED', failure_reason(error)) from None
        self._check(epoch, lease=False)
        payload = collection_payload(preview, source, central, None, str(uuid.uuid4()), zone)
        self._note_unknown_marks(preview, source['name'])
        del preview
        digest = content_hash(payload)
        copy = self._load_copy('frequency-' + source['class_id'])
        # A class with a student still not recognized keeps asking by itself: only then does a link
        # made in the Centro reach its diary within the same run.
        if not alone and is_current(copy, payload, digest, today) and copy.get('unresolved') == 0:
            return None, digest
        # Every diary to send starts with a new database concession and fencing.
        fresh = self._take_lease(epoch)
        current = next((c for c in fresh['classes'] if c['classId'] == central['classId']
                        and class_key(c['sourceClassLabel']) == class_key(source['name'])), None)
        if current is None: raise FrequencyError('source-invalid')
        payload.update(fencingToken=self._lease['fencingToken'], expectedRevision=current['revision'])
        return payload, digest

    def _take_lease(self, epoch):
        """A new concession for this computer; returns the status it was asked with."""
        fresh = self._patiently(self._fresh, epoch)
        if fresh['settings']['paused']: raise FrequencyError('paused')
        # Heartbeat only reports status; it does not renew.
        self._patiently(lambda: self._acquire(fresh, force=True), epoch)
        self._check(epoch)
        return fresh

    def _keep_lease(self, epoch):
        """A run of unchanged classes asks no concession per class: the run's own is taken again
        once half of it is gone, so the heartbeat keeps reporting the run and no other computer
        takes the slot while the Smecel is slow."""
        with self._lock: lease = self._lease
        if lease is None or lease['deadline'] - self._clock() <= LEASE_SECONDS / 2: self._take_lease(epoch)

    def _confirm_same(self, epoch, reads):
        """The run's single message for the classes whose diary is the same (owner decision
        19/12/2026): each class and its content's hash, no student. The Ecossistema moves the
        freshness of the classes it holds with that content and answers with them; any other (its
        data was restored, another computer sent since, the class left the Centro) goes back to
        the queue, to be read again and sent by itself."""
        same, reads.same = reads.same, []
        self._hold_lease(epoch)
        payload = {'operation': 'classes-unchanged', 'academicYear': ACADEMIC_YEAR, 'requestId': str(uuid.uuid4()),
                   'fencingToken': self._lease['fencingToken'],
                   'observedAt': datetime.fromtimestamp(self._clock(), timezone.utc).isoformat(),
                   'classes': [{'classId': central['classId'], 'contentHash': digest} for _, central, digest, _ in same]}
        try:
            confirmed = self._receipted_request(payload, epoch).get('classes')
        except FrequencyError as error:
            # An Ecossistema from before this message refuses it whole: every class goes by itself.
            if error.code != 'invalid-request': raise
            confirmed = []
        if type(confirmed) is not list: raise FrequencyError('unavailable')
        receipts = {c.get('classId'): c for c in confirmed if type(c) is dict}
        for source, central, _, read_ms in same:
            receipt = receipts.get(central['classId'])
            if receipt is None:
                reads.alone.add(source['class_id'])
                reads.queue.append((source, central))
                continue
            if any(type(receipt.get(k)) is not int or receipt[k] < 0 for k in ('resolvedRecords', 'conflicts')):
                raise FrequencyError('unavailable')
            stamp(receipt['receivedAt'])
            self._supersede(source['class_id'])
            with self._lock:
                self._last_receipt = {'receivedAt': receipt['receivedAt'], 'resolvedRecords': receipt['resolvedRecords'],
                                      'unresolvedRecords': 0, 'conflicts': receipt['conflicts']}
            self._history.record('class-sent', label=source['name'], sent=receipt['resolvedRecords'], unresolved=0,
                                 conflicts=receipt['conflicts'], read_ms=read_ms, unchanged=True)

    def _read_failed(self, error, epoch, reads, source, central, read_started):
        """A diary that could not be read: read again at the end of the run when the Smecel was slow,
        else logged as failed. Two in a row, or a class list that cannot be read again, stop the run."""
        self._check(epoch, lease=False)  # A pause or a stop closed the browser: no failed diary.
        reason = failure_reason(error)
        read_ms = round((time.monotonic() - read_started) * 1000)
        second = source['class_id'] in reads.retried
        if reason in RETRIED_REASONS and not second:
            reads.retried[source['class_id']] = (reason, read_ms)
            reads.queue.append((source, central))
        else:
            reads.failed.append(source['name'])
            self._history.record('class-failed', code='SOURCE_READ_FAILED', label=source['name'], reason=reason,
                                 read_ms=read_ms)
        # Two diaries in a row: the Smecel itself is down, and the run stops as before.
        # The second reads at the end come one after another by design and never count.
        if reads.last_failed and not second: self._two_in_a_row(reads, source)
        if not second: reads.last_failed, reads.previous = True, source['name']
        # A failed diary drops the session's class list (05/11/2026: so the next class
        # always failed in 2 s and every run stopped). The list is read again, as at the
        # start of the run; when even that fails, the Smecel is down and the run stops.
        try:
            self._access.run(lambda: self._source.operational_catalog(self._storage))
        except Exception as reload_error:
            if type(reload_error) is AccessDenied: raise
            stop = SessionError('SOURCE_READ_FAILED', 'list-reload-failed')
            stop.label = source['name']
            raise stop from None

    def _two_in_a_row(self, reads, source):
        """Stops the run: a second diary in a row could not be read. The classes still waiting for
        their second read get their first failure logged before."""
        for waiting, _ in reads.queue:
            if waiting['class_id'] in reads.retried:
                first_reason, first_ms = reads.retried[waiting['class_id']]
                self._history.record('class-failed', code='SOURCE_READ_FAILED', label=waiting['name'],
                                     reason=first_reason, read_ms=first_ms)
        stop = SessionError('SOURCE_READ_FAILED', 'two-in-a-row')
        stop.label = ', '.join([reads.previous, source['name']])
        raise stop from None

    def _end_run(self, catalog, pairs, unmatched, failed):
        """A run that went through all its steps: its outcome shown and its closing fact logged."""
        with self._lock:
            self._state, self._class = 'ready', None
            self._progress['classLabel'] = None
        # The outcome is decided before the closing fact, so the history shows
        # a run with a pending alert as such, never as a clean success.
        closing = self._closing_code(catalog, unmatched, failed)
        self._history.record('collection-finished', sent=len(pairs), code=closing)
        if closing == 'SOURCE_READ_FAILED':
            with self._lock: self._state, self._code = 'error', closing
        elif closing:
            self._error(FrequencyError(closing), label=', '.join(unmatched) if unmatched else None)

    @staticmethod
    def _closing_code(catalog, unmatched, failed):
        """The alert a finished run leaves, or None for a clean success."""
        if unmatched: return 'CLASS_RECONCILIATION_REQUIRED'
        # "Todas" promises the whole school: a filtered or partial
        # Smecel list must not look complete.
        if catalog.get('all_classes') and catalog['catalog'].get('filtered'): return 'SOURCE_LIST_FILTERED'
        # Each unread diary already has its own line in the history.
        return 'SOURCE_READ_FAILED' if failed else None

    def _run_failed(self, error, epoch, shifts, retry, started):
        """A run that stopped: the failure shown and logged, a login retry or a standby noted, the
        concession given back on a known blocker and the Smecel session kept or closed."""
        self._error(error, label=getattr(error, 'label', None))
        code = getattr(error, 'code', None)
        if not retry and self._code == 'SOURCE_LOGIN_REQUIRED' and not self._source_blocked:
            with self._lock: self._login_retry = {'shifts': shifts}
        if code == 'lease-busy' and shifts is not None and self._last_schedule:
            # A class collected within the other computer's concession counts as this slot's.
            now = self._clock()
            day = datetime.fromtimestamp(now, ZoneInfo(self._last_schedule['timezone'])).date()
            with self._lock: self._standby = {'shifts': set(shifts), 'since': now - LEASE_SECONDS, 'day': day}
        if started and code in QUIET_CODES:
            # A run stopped by a pause, a school pause or another PC's lease
            # still gets a closing fact (other codes are recorded as failures),
            # so the history never shows it running forever.
            self._history.record('collection-stopped', code=code)
        if getattr(error, 'code', None) in {
            'NO_SELECTED_CLASSES', 'NO_CLASSES_IN_SHIFT', 'CLASS_RECONCILIATION_REQUIRED',
            'SOURCE_CLASS_UNAVAILABLE',
            'CENTER_CLASSES_REQUIRED', 'SOURCE_LOGIN_REQUIRED', 'SOURCE_LOGIN_FAILED',
            'PROTECTED_STORAGE_UNAVAILABLE', 'PROTECTED_STORAGE_LIMIT', 'PENDING_BATCHES', 'source-invalid',
            'identity-review', 'revision-conflict',
        } or isinstance(error, SessionError):
            self._release_if_ineligible()
        self._preserve_or_close(epoch)

    @staticmethod
    def _pair_classes(sources, classes, shifts):
        """Smecel classes matched to the Centro's Relatório/Relação link."""
        pairs, unmatched = [], []
        for source in sources:
            key = class_key(source['name'])
            matches = {c['classId']: c for c in classes if key and class_key(c['sourceClassLabel']) == key}
            if len(matches) != 1:
                unmatched.append(source['name'])
                continue
            central = next(iter(matches.values()))
            if shifts is None or central['shift'] in shifts: pairs.append((source, central))
        return pairs, unmatched

    def recent_history(self, limit=50):
        return self._history.recent(limit)

    def _patiently(self, work, epoch):
        """A status or concession request asked again after a network or Ecossistema blip
        (10/11/2026: one unanswered status in the middle of a run stopped the whole run)."""
        for attempt in range(3):
            try: return work()
            except AccessDenied as error:  # FrequencyError is an AccessDenied too.
                if getattr(error, 'code', None) not in TRANSIENT_CODES or attempt == 2: raise
            if self._stop.wait(2 ** (attempt + 1)): raise FrequencyError('CANCELLED')
            self._check(epoch, lease=False)

    def _receipt(self, payload):
        reply = self._request({'operation': 'receipt', 'academicYear': ACADEMIC_YEAR, 'requestId': payload['requestId']})
        if reply.get('state') != 'ready' or reply.get('operation') != 'receipt' or reply.get('requestId') != payload['requestId']:
            raise FrequencyError('unavailable')
        if reply.get('result') is not None: return self._collection_receipt(reply['result'], payload)
        return None

    def _collection_receipt(self, result, payload):
        self._committed(result, payload)
        if (result.get('classId') != payload['classId'] or type(result.get('revision')) is not int or result['revision'] < 0
                or any(type(result.get(k)) is not int or result[k] < 0 for k in ('resolvedRecords', 'unresolvedRecords', 'conflicts'))):
            raise FrequencyError('unavailable')
        stamp(result['receivedAt'])
        return result

    def _reconcile_receipts(self, epoch):
        # Reopening with an uncertain queue consults the original receipt
        # BEFORE acquiring a fresh concession or doing any source work.
        entries = self._storage.queue()
        expired = self._storage.take_expired()
        if expired: self._history.record('queue-expired', sent=expired)
        for entry in entries:
            self._check(epoch, lease=False)
            payload = entry['payload']
            result = self._receipt(payload)
            if result is not None: self._storage.acknowledge(payload['requestId'])

    def _deliver(self, payload, digest, epoch, today):
        """Send one class's diary by itself, whole only when it changed (owner decision 22/10/2026).

        The copy of what this computer last sent says whether the diary is the same; then only the
        short message goes (students and the content's hash, every guard of a collection kept). The
        server compares with what it holds and may answer 'payload-required' (its data was restored,
        a student's link changed in the Centro...): then, and whenever there is no usable copy
        (formatted or restored PC, cleared data), the whole diary goes as before, through the
        protected queue. Each class still goes in full once a day. The copy is replaced with what
        the server confirmed: the content's hash, the day and how many students it did not
        recognize (_read_class). Returns True when only the short message went (the history says
        "sem alteração")."""
        key = 'frequency-' + payload['sourceClassId']
        whole = not is_current(self._load_copy(key), payload, digest, today)
        if not whole:
            try:
                self._send(unchanged_payload(payload, digest, str(uuid.uuid4())), epoch, queued=False)
            except FrequencyError as error:
                if error.code != 'payload-required': raise
                whole = True
        if whole:
            with self._lock:
                self._check(epoch)
                self._storage.enqueue(payload)
            self._send(payload, epoch)
        with self._lock: unresolved = self._last_receipt['unresolvedRecords']
        self._save_copy(key, {'classId': payload['classId'], 'sourceClassId': payload['sourceClassId'],
                              'contentHash': digest, 'fullOn': today, 'unresolved': unresolved})
        return not whole

    def _collect_schedule(self, epoch, catalog, status, zone):
        """The school's weekly grid for the Portal's "Horário" (owner decision 22/10/2026).

        Read at most hourly, in the same verified session and under the same lease as the diaries.
        Sent only when a class's grid differs from the local copy, or once a day; the server keeps a
        version per change and only freshness otherwise. Each grid goes with the class's Smecel id
        (the frequency's), matched to the Centro through the class list like the diaries. A failure
        here never fails the frequency run: the grid is tried again at the next run."""
        now = self._clock()
        with self._lock: self._progress['classLabel'] = 'Horário'
        try:
            def read():
                self._check(epoch, lease=False)
                return self._source.operational_schedule()
            # Read and compare first; the lease is taken again only when there is something to send.
            grids = self._verified(read)
            self._schedule_read_at = now
            pairs, _ = self._pair_classes(catalog['catalog']['classes'], status['classes'], None)
            items = [{'classId': central['classId'], 'sourceClassId': source['class_id'],
                      'sourceClassLabel': source['name'], 'lessons': grids[source['class_id']]['lessons']}
                     for source, central in pairs if source['class_id'] in grids]
            if not items: return
            today = datetime.fromtimestamp(now, ZoneInfo(zone)).date().isoformat()
            hashes = {str(item['classId']): schedule_hash(item) for item in items}
            copy = self._load_copy('schedule')
            if isinstance(copy, dict) and copy.get('hashes') == hashes and copy.get('sentOn') == today:
                self._history.record('schedule-sent', sent=0)  # Read and the same: "sem alteração".
                return
            observed = datetime.fromtimestamp(now, timezone.utc).isoformat()
            version = hashlib.sha256(canonical_frequency({'academicYear': ACADEMIC_YEAR, 'observedAt': observed,
                                                          'grids': hashes})).hexdigest()
            self._hold_lease(epoch)
            payload = {'operation': 'schedule-collect', 'academicYear': ACADEMIC_YEAR, 'requestId': str(uuid.uuid4()),
                       'fencingToken': self._lease['fencingToken'], 'sourceVersion': SHA256_PREFIX + version,
                       'observedAt': observed, 'classes': items}
            reply = self._committed(self._request(payload), payload)
            changed = [c for c in reply.get('classes') or [] if isinstance(c, dict) and c.get('changed') is True]
            self._save_copy('schedule', {'hashes': hashes, 'sentOn': today})
            self._history.record('schedule-sent', sent=len(changed))
        except Exception as error:
            self._check(epoch, lease=False)
            # A stop, a pause or a lost authority (the institutional access itself, or the Ecossistema's
            # answer) stops the run as anywhere else; any other problem with the grid is only noted,
            # and the frequency already sent stands. FrequencyError is an AccessDenied too.
            code = getattr(error, 'code', None)
            if type(error) is AccessDenied or code in {'CANCELLED', 'paused', 'lease-fenced', 'not-authorized'}: raise
            self._history.record('failure', code=code if code in SAFE_CODES else 'SOURCE_READ_FAILED', reason=failure_reason(error),
                                 label='Grade de horários')
        finally:
            with self._lock: self._progress['completed'] += 1

    def _schedule_due(self):
        return self._schedule_read_at is None or self._clock() - self._schedule_read_at >= SCHEDULE_READ_SECONDS

    def _collect_incidents(self, epoch, catalog, status):
        """The Smecel "Ocorrências" of the school year for the Portal (owner decision 29/10/2026).

        Read at every run, in the same verified session and under the same lease as the diaries:
        the list of students with incidents, then each one's page. Only the incidents that are new
        or were edited since this computer's last confirmed send go (owner decision 19/12/2026: the
        comparison is made here, the Ecossistema gets only new data); when there is none, nothing
        is sent. The whole year still goes once a day, without a usable copy (another computer, a
        restored or cleared one), while a student waits for a link in the Centro and when an
        incident left the Smecel: see incident_changes.
        Each student goes with the class linked in the Centro among the student's Smecel classes of
        the year (none, or two different ones, leaves the student unlinked; the Ecossistema keeps
        the records and links them later). A failure here never fails the frequency run."""
        with self._lock: self._progress['classLabel'] = 'Ocorrências'
        try:
            year = catalog['catalog']['scope']['year']
            def read():
                self._check(epoch, lease=False)
                return self._source.operational_incidents(year)
            read_started = time.monotonic()
            reading = self._verified(read)
            linked = {class_key(c['sourceClassLabel']): c for c in status['classes']}
            students = []
            for student in reading['students']:
                matches = {linked[class_key(label)]['classId']: label for label in student['classLabels']
                           if class_key(label) in linked}
                class_id, label = next(iter(matches.items())) if len(matches) == 1 else (None, None)
                students.append({'sourceStudentId': student['sourceStudentId'], 'name': student['name'],
                                 'classId': class_id, 'sourceClassLabel': label, 'incidents': student['incidents']})
            send_started = time.monotonic()
            now = self._clock()
            today = datetime.fromtimestamp(now, ZoneInfo(school_zone(status['settings']))).date().isoformat()
            keys, copy = incident_keys(students), self._load_copy('incidents')
            changes = incident_changes(copy, students, keys, reading['complete'], year, today)
            facts = {'code': None if reading['complete'] else 'INCIDENTS_PARTIAL', 'notices': reading.get('notices'),
                     'read_ms': round((send_started - read_started) * 1000)}
            if changes == []:
                # Read and the same as this computer last sent: "sem alteração", nothing goes.
                self._history.record('incidents-sent', sent=len(keys), unchanged=True, **facts)
                return
            whole = changes is None
            going = students if whole else changes
            observed = datetime.fromtimestamp(now, timezone.utc).isoformat()
            version = hashlib.sha256(canonical_frequency({'academicYear': year, 'observedAt': observed,
                                                          'students': going})).hexdigest()
            self._hold_lease(epoch)
            # A part of the year is never `complete`: the Ecossistema marks nothing as removed by it.
            payload = {'operation': 'incident-collect', 'academicYear': year, 'requestId': str(uuid.uuid4()),
                       'fencingToken': self._lease['fencingToken'], 'sourceVersion': SHA256_PREFIX + version,
                       'observedAt': observed, 'complete': whole and reading['complete'], 'students': going}
            reply = self._committed(self._request(payload), payload)
            unresolved = reply.get('unresolvedStudents')
            # An answer without the count of unlinked students confirms nothing: the whole year goes again.
            waiting = unresolved if type(unresolved) is int else None
            self._save_copy('incidents', {'year': year, 'fullOn': today, 'complete': reading['complete'], 'items': keys,
                                          'unresolved': waiting} if whole else
                            {**copy, 'items': {**copy['items'], **keys}, 'unresolved': waiting})
            self._history.record('incidents-sent', sent=reply.get('incidents'), unresolved=unresolved,
                                 unchanged=reply.get('changed') is False,
                                 send_ms=round((time.monotonic() - send_started) * 1000), **facts)
        except Exception as error:
            self._check(epoch, lease=False)
            # As for the grid: a stop or a lost authority stops the run; anything else is only noted.
            code = getattr(error, 'code', None)
            if type(error) is AccessDenied or code in {'CANCELLED', 'paused', 'lease-fenced', 'not-authorized'}: raise
            self._history.record('failure', code=code if code in SAFE_CODES else 'SOURCE_READ_FAILED', reason=failure_reason(error),
                                 label='Ocorrências')
        finally:
            with self._lock: self._progress['completed'] += 1

    def _load_copy(self, key):
        try: return self._storage.load_copy(key)
        except StorageError: return None

    def _save_copy(self, key, value):
        # A copy that cannot be written only costs a whole diary next time; never a failed run.
        try: self._storage.save_copy(key, value)
        except StorageError: pass

    def _send(self, payload, epoch, queued=True):
        # Every attempt has the identical payload/requestId and a new challenge.
        # A timeout is reconciled before a bounded retry, never called success.
        # `queued`: the payload waits in the protected queue (a whole diary); the short message of
        # an unchanged diary does not, since losing it costs nothing but the next run.
        result = None
        for attempt in range(3):
            self._check(epoch)
            if attempt:
                result, skip = self._earlier_receipt(payload, attempt)
                if skip: continue
                if result is not None: break
            self._check(epoch)
            result = self._send_attempt(payload, attempt)
            if result is not None: break
        self._check(epoch)
        if result is None: raise FrequencyError('unavailable')
        self._collection_receipt(result, payload)
        if queued: self._storage.acknowledge(payload['requestId'])
        with self._lock:
            self._last_receipt = {k: result[k] for k in ('receivedAt', 'resolvedRecords', 'unresolvedRecords', 'conflicts')}

    def _earlier_receipt(self, payload, attempt):
        """Before attempt `attempt` (1 or 2) of a send: (receipt, skip). The receipt is the one of an
        earlier attempt, when the Ecossistema has it; `skip` says the Ecossistema did not answer
        either, and the next attempt asks again without sending in this one."""
        # The receipt is asked again at the next attempt when the Ecossistema did not
        # answer it either (10/11/2026: one blip in the middle of a run stopped it).
        try: result = self._receipt(payload)
        except AccessDenied as error:  # FrequencyError is an AccessDenied too.
            if getattr(error, 'code', None) not in TRANSIENT_CODES or attempt == 2: raise
            if self._stop.wait(2 ** attempt): raise FrequencyError('CANCELLED')
            return None, True
        if result is not None: return result, False
        if self._stop.wait(2 ** attempt): raise FrequencyError('CANCELLED')
        return None, False

    def _send_attempt(self, payload, attempt):
        """One transmission of the payload: its committed reply, or None after a blip that the next
        attempt may heal (the last attempt raises it)."""
        try:
            return self._committed(self._request(payload), payload)
        except AccessDenied as error:  # FrequencyError is an AccessDenied too.
            if error.code not in {'unavailable', 'ACCESS_UNAVAILABLE'}: raise
            if attempt == 2: raise
            return None

    def _drain(self, epoch):
        """Send what the current grant can still deliver. A batch from an older
        concession that the server confirms it never committed (no receipt)
        stays protected until a fresh read of the same class is confirmed, so a
        failed re-read never loses the previous observation."""
        self._stale = {}
        for entry in self._storage.queue():
            self._check(epoch)
            payload = entry['payload']
            receipt = self._receipt(payload)
            if receipt is not None:
                self._storage.acknowledge(payload['requestId'])
                continue
            # Never rewritten or re-signed: it is superseded by this run's
            # confirmed re-read (see _supersede), so nobody discards it by hand.
            if payload.get('fencingToken') != self._lease['fencingToken']:
                self._stale.setdefault(payload.get('sourceClassId'), []).append(payload)
                continue
            self._send(payload, epoch)

    def _supersede(self, source_class_id):
        """Drop a stale batch only after a fresh read of the same class has a
        server receipt. Absence from this run (other shift, unselected,
        unmatched or filtered list) proves nothing, so those stay protected."""
        stale = self._stale
        for payload in stale.pop(source_class_id, []):
            self._storage.acknowledge(payload['requestId'])
            self._history.record('superseded', label=payload.get('sourceClassLabel'))

    def save_settings(self, expected_revision, schedule):
        validate_schedule(schedule)
        if type(expected_revision) is not int or expected_revision < 0: raise FrequencyError('invalid-request')
        self._mutation('save-settings', expectedRevision=expected_revision, schedule=schedule)
        return self.refresh(force=True)

    def source_ready(self):
        with self._lock:
            self._source_blocked = False
            if self._code in {'SOURCE_LOGIN_REQUIRED', 'SOURCE_LOGIN_FAILED',
                              'NO_SELECTED_CLASSES', 'SOURCE_CLASS_UNAVAILABLE'}:
                self._state, self._code = 'reserve', None

    def local_pause(self, paused):
        if type(paused) is not bool: raise FrequencyError('invalid-request')
        if paused: self.cancel(purge=False, pause=True)
        else:
            with self._lock:
                self._paused = False
                self._state, self._code = 'reserve', None
        self._history.record('paused' if paused else 'resumed')
        return self.public_status()

    def report_pause(self, paused, *, record=True):
        """Pauses or resumes the report alone on this computer. Its times are skipped while paused,
        and a report already being read finishes. record=False restores the saved choice at opening."""
        if type(paused) is not bool: raise FrequencyError('invalid-request')
        with self._lock:
            changed = self._report_paused != paused
            self._report_paused = paused
            if paused: self._report_pending = None
        if record and changed: self._history.record('report-paused' if paused else 'report-resumed')
        return self.public_status()

    def cancel(self, purge=False, pause=False, school_pause=False):
        with self._lock:
            self._epoch += 1
            lease, self._lease = self._lease, None
            self._class = None
            self._pending_slots = set()  # A pause never leaves a delayed run behind.
            self._state = 'paused' if pause or school_pause else 'connect'
            if pause: self._paused = True
            if school_pause: self._school_paused = True
            if purge:
                self._active = False
                self._status, self._last_receipt = None, None
                self._progress = {'completed': 0, 'total': 0, 'classLabel': None}
                self._fired.clear()
        # Cooperative EOF / Job Object interrupts an in-flight source capture. A browser Windows does
        # not let go of yet (see _close_source) never leaves the pause or the logout half done: the
        # data is cleared and the concession given back all the same, and the session finishes that
        # cleanup before it opens another browser.
        try: self._source.close()
        except SessionError: pass
        finally:
            if purge: self._storage.clear()
            if pause: self._release(lease, 'LOCAL_PAUSE')

    def _release(self, lease, code):
        """Give back a concession this computer still holds. One that already lapsed is the
        Ecossistema's to forget: releasing it was refused and listed as a failure (16/11/2026, each
        time the installer closed the Coletor more than five minutes after a run)."""
        if lease is None or lease['deadline'] <= self._clock(): return
        try: self._mutation('release', fencingToken=lease['fencingToken'], code=code)
        except Exception: pass

    def update_allowed(self, now=None, *, collecting=False):
        """An automatic update may start: nothing running or waiting, and no time of the agenda
        within the next UPDATE_LEAD_SECONDS or the last UPDATE_TAIL_SECONDS.

        collecting: this computer's collection is left active. Then the agenda must be known (an
        Ecossistema answer in this opening) before anything is allowed."""
        now = self._clock() if now is None else now
        with self._lock:
            status, busy = self._status, (self._exiting or self._preparing or self._report['running']
                                          or self._report['preparing'] or self._pending_slots
                                          or self._login_retry is not None or self._standby is not None
                                          or self._report_pending is not None)
        if busy or self._operation.locked(): return False
        if status is None: return not collecting
        try:
            return not agenda_near(*agendas(status, now), now, UPDATE_LEAD_SECONDS, UPDATE_TAIL_SECONDS)
        except (KeyError, TypeError, ValueError): return False  # ZoneInfoNotFoundError is a KeyError.

    def idle(self):
        """No collection or report in progress or starting: an update a person asked for may go."""
        with self._lock:
            busy = self._exiting or self._preparing or self._report['running'] or self._report['preparing']
        return not busy and not self._operation.locked()

    def finish_for_exit(self, timeout):
        """Update request: start no new collection and wait for the one in flight.

        Returns False when it is still running after timeout; the caller then
        quits anyway and shutdown() cancels it cooperatively (lease released).
        """
        with self._lock: self._exiting = True
        if not self._operation.acquire(timeout=timeout): return False
        self._operation.release()
        return True

    def shutdown(self):
        self._stop.set()
        with self._lock:
            self._epoch += 1
            self._closed = True
            lease, self._lease = self._lease, None
        try:
            if self._operation.locked(): self._source.close()
            else: self._source.preserve_and_close(self._storage)
        except Exception:
            self._source.close()
        self._release(lease, 'CLOSED')
        if self._thread: self._thread.join(timeout=1)
