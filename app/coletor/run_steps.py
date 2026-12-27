"""The steps a frequency run ends with: the weekly grid and the year's incidents.
"""
from datetime import datetime, timezone
import hashlib
import time
import uuid
from zoneinfo import ZoneInfo

from .device_provider import canonical_frequency
from .institutional_access import AccessDenied
from .local_copy import (incident_changes, incident_keys, payload_hash)
from .manual_session import SessionError, failure_reason
from .agenda import (school_zone)
from .diary import (SHA256_PREFIX, class_key)
from .runtime_core import (SAFE_CODES)

# The weekly grid rarely changes: it is read at most this often, at the end of a collection run.
SCHEDULE_READ_SECONDS = 3600


class RunSteps:
    """What a frequency run reads besides the diaries (FrequencyRuntime)."""

    def _step(self, epoch, shown, label, fact, work):
        """One step of a frequency run besides its classes. `shown`: its name in the progress bar;
        `label`: the one its failure is logged with; `fact`: the kind it ends with. A failure here
        never fails the run: the frequency already sent stands, and the step is tried again at the
        next run."""
        with self._lock: self._progress['classLabel'] = shown
        try:
            work()
        except Exception as error:
            self._check(epoch, lease=False)
            # A stop, a pause or a lost authority (the institutional access itself, or the Ecossistema's
            # answer) stops the run as anywhere else; any other problem is only noted. FrequencyError is
            # an AccessDenied too.
            code, reason = getattr(error, 'code', None), failure_reason(error)
            if type(error) is AccessDenied or code in {'CANCELLED', 'paused', 'lease-fenced', 'not-authorized'}: raise
            # The Smecel shows this page of another year, the one before or the one after: a wait.
            if reason == 'other-year': self._history.record(fact, sent=0, code='SOURCE_OTHER_YEAR')
            else: self._history.record('failure', code=code if code in SAFE_CODES else 'SOURCE_READ_FAILED', reason=reason, label=label)
        finally:
            with self._lock: self._progress['completed'] += 1

    def run_steps(self, epoch, catalog, status, schedule_due):
        """What a frequency run reads after its classes, each a step of its own."""
        if schedule_due:  # Decided when the run began, with its count of steps.
            self._step(epoch, 'Horário', 'Grade de horários', 'schedule-sent',
                       lambda: self._collect_schedule(epoch, catalog['catalog']['classes'], status, school_zone(status['settings'])))
        self._step(epoch, 'Ocorrências', 'Ocorrências', 'incidents-sent', lambda: self._collect_incidents(epoch, catalog, status))

    def _collect_schedule(self, epoch, sources, status, zone):
        """The school's weekly grid for the Portal's "Horário" (owner decision 22/10/2026) and who
        teaches each subject (22/12/2026), of the year of `status`; `sources`: the Smecel's classes of
        that year.

        Read at most hourly, in the same verified session and under the same lease as the diaries.
        Sent only when a class's grid or teachers differ from the local copy, or once a day; the server keeps a
        version per change and only freshness otherwise. Each grid goes with the class's Smecel id
        (the frequency's), matched to the Centro through the class list like the diaries. A failure
        here never fails the frequency run: the grid is tried again at the next run."""
        now, year = self._clock(), status['academicYear']
        pairs, _ = self._pair_classes(sources, status['classes'], None)
        class_ids = {source['class_id'] for source, _ in pairs}
        def read():
            self._check(epoch, lease=False)
            return self._source.operational_schedule(year, class_ids)
        # Read and compare first; the lease is taken again only when there is something to send.
        grids = self._verified(read)
        self._schedule_read_at[year] = now
        items = [{'classId': central['classId'], 'sourceClassId': source['class_id'],
                  'sourceClassLabel': source['name'], **grids[source['class_id']]}
                 for source, central in pairs if source['class_id'] in grids]
        if not items: return
        today = datetime.fromtimestamp(now, ZoneInfo(zone)).date().isoformat()
        hashes = {str(item['classId']): payload_hash(item) for item in items}
        copy = self._load_copy('schedule')
        if isinstance(copy, dict) and copy.get('hashes') == hashes and copy.get('sentOn') == today:
            self._history.record('schedule-sent', sent=0)  # Read and the same: "sem alteração".
            return
        observed = datetime.fromtimestamp(now, timezone.utc).isoformat()
        version = hashlib.sha256(canonical_frequency({'academicYear': year, 'observedAt': observed,
                                                      'grids': hashes})).hexdigest()
        try:
            self._hold_lease(epoch, year)
            payload = {'operation': 'schedule-collect', 'academicYear': year, 'requestId': str(uuid.uuid4()),
                       'fencingToken': self._lease['fencingToken'], 'sourceVersion': SHA256_PREFIX + version,
                       'observedAt': observed, 'classes': items}
            reply = self._committed(self._request(payload), payload)
        except Exception:
            del self._schedule_read_at[year]  # A grid that did not arrive is tried at the next run, not in an hour.
            raise
        changed = [c for c in reply.get('classes') or [] if isinstance(c, dict) and c.get('changed') is True]
        self._save_copy('schedule', {'hashes': hashes, 'sentOn': today})
        self._history.record('schedule-sent', sent=len(changed))

    def _schedule_due(self, year):
        read_at = self._schedule_read_at.get(year)
        return read_at is None or self._clock() - read_at >= SCHEDULE_READ_SECONDS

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
        year = catalog['catalog']['scope']['year']
        def read():
            self._check(epoch, lease=False)
            return self._source.operational_incidents(year)
        read_started = time.monotonic()
        reading = self._verified(read)
        copy = self._load_copy('incidents')
        if reading.get('none'):
            # A year just begun, or a page that changed: with one sent before in the year it is the
            # second. Nothing goes either way, or the year's incidents would leave the Portal.
            if isinstance(copy, dict) and copy.get('year') == year and copy.get('items'):
                raise SessionError('SOURCE_READ_FAILED', 'unrecognized')
            self._history.record('incidents-sent', sent=0, unchanged=True, read_ms=round((time.monotonic() - read_started) * 1000))
            return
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
        keys = incident_keys(students)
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
