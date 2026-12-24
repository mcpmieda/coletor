"""The agendas of the frequency and of the student report: their shape, their times, whether one is
near and which school years they read.
"""
from datetime import datetime, timedelta
import copy
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .device_provider import FrequencyError

# The school's zone while no agenda names one (SCHOOL_TIME_ZONE_V1 in the Ecossistema).
DEFAULT_ZONE = 'America/Bahia'
# Same limit as the Ecossistema's frequencyScheduleV2 (recheck included).
MAX_DAILY_TIMES = 48
REPORT_KEYS = {'timezone', 'enabled', 'every', 'from', 'to', 'weekdays'}
# Away from the agenda the collector stays quiet (owner request 14/11/2026, issue #1426, 6B): the 30 s
# check runs only from AGENDA_LEAD_SECONDS before a collection or report time until AGENDA_TAIL_SECONDS
# after it; otherwise the Ecossistema is asked only every QUIET_REFRESH_SECONDS, enough to learn an
# edited agenda or a school pause. The ADM uses the same numbers (attendance/agenda-quiet-v2.ts).
AGENDA_LEAD_SECONDS = 600
AGENDA_TAIL_SECONDS = 300
# Shorter than AGENDA_LEAD_SECONDS (ecossistema#1450, finding 1): a time created or moved in the ADM at
# least 10 min ahead is always seen before its near window starts.
QUIET_REFRESH_SECONDS = 540
# How a year's frequency is read, as the Ecossistema says from the calendar marked in it
# (frequencyReadingV1): not before the classes begin, by the agenda, and by the button alone after them.
READINGS = {'closed', 'agenda', 'button'}
# A time of the agendas, 'HH:MM' from 00:00 to 23:59.
TIME_PATTERN = r'(?:[01]\d|2[0-3]):[0-5]\d'


def school_zone(settings, report=False):
    """The zone of the agenda in force: the report's own when asked for, else the frequency's."""
    agenda = (report and settings.get('reportSchedule')) or settings['schedule'] or {'timezone': DEFAULT_ZONE}
    return agenda['timezone']


def validate_years(status):
    """Refuses an answer that does not say how each year is read. An Ecossistema from before `reading`
    or `years` says neither: the year asked, by its agenda."""
    if status.get('reading', 'agenda') not in READINGS: raise ValueError()
    for y in status.get('years', ()):
        if type(y['academicYear']) is not int or type(y['report']) is not bool or y['reading'] not in READINGS: raise ValueError()


def work_year(status):
    """The year whose frequency is read: the newest whose classes began (owner decision 22/12/2026)."""
    return max((y['academicYear'] for y in status.get('years', ()) if y['reading'] != 'closed'),
               default=status['academicYear'])


def report_years(status):
    """The years whose student list is read now, the oldest first (owner decision 23/12/2026: a year's
    until its 31 December, beside the next one's). An Ecossistema from before `years` has one alone."""
    if 'years' not in status: return [] if status['settings']['paused'] else [status['academicYear']]
    return sorted(y['academicYear'] for y in status['years'] if y['report'])


def agendas(status):
    """(frequency agenda, report agenda) in force. After the school year the frequency (with the grid
    and the incidents) starts only by its button (owner decision 19/12/2026); the student report keeps
    its own while there is a year's list to read."""
    settings = status['settings']
    return (settings['schedule'] if status.get('reading', 'agenda') == 'agenda' else None,
            settings.get('reportSchedule') if report_years(status) else None)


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
    refresh: a computer that was asleep or offline never replays. Nor does another year's agenda."""
    try:
        if old_status is None or old_at is None or old_status['academicYear'] != new_status['academicYear']: return set()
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
