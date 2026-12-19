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
from .agenda import (school_zone, validate_report_schedule)
from .diary import (SHA256_PREFIX)
from .runtime_core import (QUIET_CODES)

# The student report's server step prepares Portal credentials four at a time: a report with many
# new ones is sent again (same rows) until it is applied, at most this many times per run.
REPORT_SENDS = 10


def report_hash(rows):
    """studentReportHashV2 in the Ecossistema: the rows without their position in the sheet, each as
    canonical JSON, in order. The Smecel swaps rows that tie in its own order from one export to the
    next (seen 29/10/2026): the same report gives the same hash whatever the order."""
    return payload_hash(sorted(canonical_frequency({k: v for k, v in row.items() if k != 'sourceRow'}).decode('utf-8')
                               for row in rows))


class ReportRun:
    """The student report's own run (FrequencyRuntime)."""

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
