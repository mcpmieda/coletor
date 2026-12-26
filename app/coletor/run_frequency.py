"""The frequency run: each class's diary read, compared on this computer and sent when it changed.
"""
from datetime import datetime, timezone
import contextlib
import functools
import threading
import time
import uuid
from zoneinfo import ZoneInfo

from .device_provider import FrequencyError
from .institutional_access import AccessDenied
from .local_copy import (content_hash, is_current, unchanged_payload)
from .manual_session import SessionError, failure_reason
from .agenda import (school_zone)
from .diary import (class_key, stamp, collection_payload)
from .runtime_core import (LEASE_SECONDS, QUIET_CODES, TRANSIENT_CODES)

# Diary failures worth a second read in the same run: the Smecel or the network was slow.
RETRIED_REASONS = {'smecel-timeout', 'worker-timeout', 'network'}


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


class FrequencyRun:
    """The run of the classes (FrequencyRuntime)."""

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
            schedule_due = self._schedule_due(self._year)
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
            self.run_steps(epoch, catalog, status, schedule_due)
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
        status = self._patiently(self._current, epoch)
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
        catalog = self._access.run(lambda: self._source.operational_catalog(self._storage, self._year))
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
                if self._heartbeat_ends(error, fencing, stop): return

    def _heartbeat_ends(self, error, fencing, stop):
        """What a heartbeat that failed means: True when its thread ends here."""
        # The run ended while this heartbeat was on its way: its failure is nobody's, and
        # must not cancel whatever starts next.
        if stop.is_set(): return True
        # A grant that lapsed during a slow capture, or that the
        # capture loop already replaced, is renewed before the next
        # send. Only a fence on the current grant cancels the work.
        with self._lock:
            lapsed = (self._lease is None or self._lease['fencingToken'] != fencing
                      or self._lease['deadline'] <= self._clock())
        code = getattr(error, 'code', None)
        if code == 'lease-fenced' and lapsed: return False
        # Heartbeat only reports device state and does not extend
        # a lease. A transient outage cannot cancel the source
        # capture; every transmission still rechecks authority.
        if code in {'unavailable', 'ACCESS_UNAVAILABLE'}: return False
        self._error(error)
        self.cancel(purge=False, school_pause=code == 'paused')
        return True

    def _collect_classes(self, epoch, pairs, zone):
        """Reads each class of the run and sends what changed; returns the names of those whose diary
        could not be read."""
        # Classes whose diary could not be read (owner request 28/10/2026): one slow diary
        # never holds back the others; they go on and it is read again at the next time.
        # A diary the Smecel was slow to serve (it waited 30 s) is read once more at the end of
        # the run (owner request 10/11/2026: one timeout a run, a different class each time); only
        # a second failure reaches the history.
        reads = _ClassReads(pairs)
        try:
            self._read_classes(epoch, reads, zone)
        except SessionError:
            # The Smecel stopped the run: the classes already read and the same are still said, or
            # the server would take the whole run as not made and the reserve would collect it again.
            with contextlib.suppress(Exception): self._confirm_same(epoch, reads)
            raise
        return reads.failed

    def _read_classes(self, epoch, reads, zone):
        # The single message goes when no class waits to be read, whatever happened to the last one
        # (19/12/2026: a last diary that failed skipped it); what it does not confirm is queued again.
        while reads.queue or reads.same:
            if not reads.queue:
                self._confirm_same(epoch, reads)
                continue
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

    def _confirm_same(self, epoch, reads):
        """The run's single message for the classes whose diary is the same (owner decision
        19/12/2026): each class and its content's hash, no student. The Ecossistema moves the
        freshness of the classes it holds with that content and answers with them; any other (its
        data was restored, another computer sent since, the class left the Centro) goes back to
        the queue, to be read again and sent by itself."""
        same, reads.same = reads.same, []
        if not same: return
        self._hold_lease(epoch)
        payload = {'operation': 'classes-unchanged', 'academicYear': self._lease['academicYear'], 'requestId': str(uuid.uuid4()),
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
        classes = students = conflicts = reading = 0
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
            classes, students = classes + 1, students + receipt['resolvedRecords']
            conflicts, reading = conflicts + receipt['conflicts'], reading + read_ms
        # One fact for them all: a line a class at every run filled the history in under three days.
        if classes:
            self._history.record('classes-unchanged', sent=classes, students=students, conflicts=conflicts, read_ms=reading)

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
            self._access.run(lambda: self._source.operational_catalog(self._storage, self._year))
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
        """Smecel classes matched to the Centro's."""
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

    def _note_unknown_marks(self, preview, class_label):
        """One log entry per unknown Smecel mark, ever: which mark it is and where it was first seen.

        The position is not counted until the collector learns the mark (owner request 20/10/2026);
        the same mark in other classes or later collections is not logged again.
        """
        symbols = sorted({r.get('source_symbol') or 'icon:unrecognized'
                          for r in preview['snapshot']['records'] if r['state'] == 'unknown'})
        if not symbols: return
        seen = self._history.unknown_marks()
        for symbol in symbols:
            if symbol not in seen: self._history.record('unknown-mark', code=symbol, label=class_label)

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

    def _receipt(self, payload):
        reply = self._request({'operation': 'receipt', 'academicYear': payload['academicYear'], 'requestId': payload['requestId']})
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
            if any(payload.get(k) != self._lease[k] for k in ('academicYear', 'fencingToken')):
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
