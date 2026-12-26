"""The student report's run: the Smecel's "Relatório de alunos" read and sent to the Conciliação.
"""
from datetime import datetime, timezone
import hashlib
import time
import uuid
from zoneinfo import ZoneInfo

from .device_provider import FrequencyError, canonical_frequency
from .local_copy import (payload_hash)
from .manual_session import SessionError, failure_reason
from .agenda import (report_years, school_zone, validate_report_schedule)
from .diary import (SHA256_PREFIX)
from .runtime_core import (QUIET_CODES)

# What stops every year's list at once: another computer has them, a pause, a login to redo.
STOP_CODES = QUIET_CODES | {'SOURCE_LOGIN_FAILED', 'SOURCE_LOGIN_REQUIRED'}


def report_hash(rows):
    """studentReportHashV2 in the Ecossistema: the rows without their position in the sheet, each as
    canonical JSON, in order. The Smecel swaps rows that tie in its own order from one export to the
    next (seen 29/10/2026): the same report gives the same hash whatever the order."""
    return payload_hash(sorted(canonical_frequency({k: v for k, v in row.items() if k != 'sourceRow'}).decode('utf-8')
                               for row in rows))


class ReportRun:
    """The student report's own run (FrequencyRuntime)."""

    def collect_report(self, *, _claimed=False):
        """Reads the Smecel's "Relatório de alunos" and sends it (owner decision 29/10/2026), for each
        year whose list is read now (report_years).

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
            failed = self._read_reports(epoch)
        except Exception as error:
            failed = self._report_failed(error, epoch)
        finally:
            with self._lock: self._report.update(running=False, preparing=False)
            if not _claimed: self._operation.release()
            self._on_finished(failed)
        return self.public_status()

    def _read_reports(self, epoch):
        """Each year's list in turn, in one browser, with its own concession, copy and lines in the
        history. One that fails never holds back the next. True when any failed."""
        status = self._current()
        years, failed = report_years(status), False
        if not years:
            if status['settings']['paused']: raise FrequencyError('paused')
            return False
        if self._source_blocked: raise SessionError('SOURCE_LOGIN_REQUIRED')
        zone = ZoneInfo(school_zone(status['settings'], report=True))
        for year in years:
            try:
                fresh = self._read_and_send_report(year, zone, epoch)
                self._read_new_year_grid(status, fresh, year, epoch)
            except Exception as error:
                failed = self._report_failed(error, epoch, year) or failed
                if self._report['code'] in STOP_CODES: return failed
        self._close_source()
        return failed

    def _read_and_send_report(self, year, zone, epoch):
        """One year's list, once the report is allowed to start (see collect_report). The year's
        status after it, or None without an answer."""
        # Every computer of the school starts the report at the same times; the concession says
        # which one reads it. Taken before the Smecel (10/11/2026: the other computer read the
        # whole report and threw it away, and its history showed a run "interrupted").
        self._hold_lease(epoch, year)
        self._history.record('report-started', label=str(year))
        read_started = time.monotonic()
        # The class list, of the frequency's year whatever the report's, signs in and proves the school.
        self._access.run(lambda: self._source.operational_catalog(self._storage, self._year))
        with self._lock: self._report['preparing'] = False
        def read():
            self._check(epoch, lease=False)
            return self._source.operational_student_report(year)
        rows = self._verified(read)['rows']
        send_started = time.monotonic()
        # Nobody enrolled yet in a year just created: nothing to send, and nothing wrong.
        reply = self._send_report(rows, year, zone, epoch) if rows else {'outcome': 'empty'}
        code = {'review': 'REPORT_REVIEW', 'awaiting_relation': 'REPORT_AWAITING_RELATION',
                'empty': 'REPORT_EMPTY'}.get(reply.get('outcome'))
        counted = lambda key: reply[key] if type(reply.get(key)) is int and reply[key] >= 0 else 0
        self._history.record('report-finished', label=str(year), sent=len(rows), unresolved=counted('pending'),
                             conflicts=counted('differences') + counted('invalid'), code=code,
                             unchanged=reply.get('changed') is False,
                             read_ms=round((send_started - read_started) * 1000),
                             send_ms=round((time.monotonic() - send_started) * 1000))
        # The window shows the Ecossistema's view of the report at once.
        try: return self._fresh(year)
        except Exception: return None

    def _read_new_year_grid(self, status, fresh, year, epoch):
        """The weekly grid of a year already created whose classes did not begin (owner request
        26/12/2026): no frequency run reads it yet, so it goes with the year's student list. The
        Smecel shows it once it turns to that year, known by the classes of the year's own list."""
        reading = next((y['reading'] for y in status.get('years', ()) if y['academicYear'] == year), None)
        if reading != 'closed' or not fresh or not fresh['classes'] or not self._schedule_due(year): return
        def collect():
            def read():
                self._check(epoch, lease=False)
                return self._source.operational_year_classes(year)
            self._collect_schedule(epoch, self._verified(read), fresh, school_zone(fresh['settings'], report=True))
        self._step(epoch, 'Horário', 'Grade de horários', 'schedule-sent', collect)

    def _report_failed(self, error, epoch, year=None):
        """A failed report: its code shown and logged, the Smecel session kept or its browser closed.
        False when it is no failure: another computer reading the report, or a pause (the fox beside
        the clock kept its error face on the reserve computer until the next collection)."""
        code = self._code_of(error)
        with self._lock: self._report['code'] = code
        # A refused Smecel password blocks the frequency too: one place shows it.
        if code == 'SOURCE_LOGIN_FAILED': self._error(SessionError('SOURCE_LOGIN_FAILED'))
        if code not in QUIET_CODES:
            self._history.record('report-failed', code=code, label=year and str(year), reason=failure_reason(error))
        self._preserve_or_close(epoch)
        return code not in QUIET_CODES

    def _send_report(self, rows, year, zone, epoch):
        digest = report_hash(rows)
        observed = datetime.fromtimestamp(self._clock(), timezone.utc).isoformat()
        version = SHA256_PREFIX + hashlib.sha256(canonical_frequency({'academicYear': year, 'observedAt': observed,
                                                                      'contentHash': digest})).hexdigest()
        today = datetime.fromtimestamp(self._clock(), zone).date().isoformat()
        local = self._load_copy('student-report-' + str(year))
        def send(operation, content):
            self._hold_lease(epoch, year)
            return self._receipted_request({'operation': operation, 'academicYear': year, 'requestId': str(uuid.uuid4()),
                                            'fencingToken': self._lease['fencingToken'], 'sourceVersion': version,
                                            'observedAt': observed, **content}, epoch)
        if isinstance(local, dict) and local.get('contentHash') == digest and local.get('sentOn') == today:
            try: return send('student-report-unchanged', {'rows': len(rows), 'contentHash': digest})
            except FrequencyError as error:
                if error.code != 'payload-required': raise
        reply = send('student-report-collect', {'rows': rows})
        # Only a report the Ecossistema holds as finished may be skipped by the short message.
        if reply.get('outcome') in {'applied', 'review'}:
            self._save_copy('student-report-' + str(year), {'contentHash': digest, 'sentOn': today})
        return reply

    def save_report_settings(self, expected_revision, schedule):
        if schedule is not None: validate_report_schedule(schedule)
        if type(expected_revision) is not int or expected_revision < 0: raise FrequencyError('invalid-request')
        self._mutation('save-report-settings', self._year, expectedRevision=expected_revision, reportSchedule=schedule)
        return self.refresh(force=True)
