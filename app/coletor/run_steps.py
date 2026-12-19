"""The steps a frequency run ends with: the weekly grid and the year's incidents.
"""
from datetime import datetime, timezone
import hashlib
import time
import uuid
from zoneinfo import ZoneInfo

from .device_provider import canonical_frequency
from .institutional_access import AccessDenied
from .limits import ACADEMIC_YEAR
from .local_copy import (incident_changes, incident_keys, schedule_hash)
from .manual_session import failure_reason
from .agenda import (school_zone)
from .diary import (SHA256_PREFIX, class_key)
from .runtime_core import (SAFE_CODES)

# The weekly grid rarely changes: it is read at most this often, at the end of a collection run.
SCHEDULE_READ_SECONDS = 3600


class RunSteps:
    """What a frequency run reads besides the diaries (FrequencyRuntime)."""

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
