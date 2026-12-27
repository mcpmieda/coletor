"""What every run of the Coletor stands on: the answers of the Ecossistema, this computer's concession,
its state shown to the window, the pauses and the end of the program.
"""
import copy
import os
import threading
import time
import uuid

from .device_provider import FrequencyError
from .history import CollectorHistory
from .institutional_access import AccessDenied
from .limits import FIRST_YEAR
from .manual_session import SessionError, failure_reason
from .protected_storage import ProtectedStorage, StorageError
from .agenda import (QUIET_REFRESH_SECONDS, agendas, report_years, work_year, validate_schedule, validate_report_schedule, validate_years,
                     agenda_near, missed_new_slots)
from .diary import (label, stamp)

SAFE_CODES = {'invalid-request', 'not-authorized', 'unavailable', 'revision-conflict', 'lease-busy',
              'lease-fenced', 'paused', 'source-invalid', 'identity-review', 'SOURCE_LOGIN_REQUIRED',
              'SOURCE_CLASS_UNAVAILABLE', 'NO_SELECTED_CLASSES', 'NO_CLASSES_IN_SHIFT',
              'PROTECTED_STORAGE_UNAVAILABLE', 'PROTECTED_STORAGE_LIMIT', 'QUEUE_REQUEST_CONFLICT',
              'ACCESS_REQUIRED', 'ACCESS_UNAVAILABLE', 'CANCELLED', 'SOURCE_LOGIN_FAILED',
              'CLASS_RECONCILIATION_REQUIRED', 'SOURCE_LIST_FILTERED', 'CENTER_CLASSES_REQUIRED', 'CLOCK_OUT_OF_SYNC',
              'PENDING_BATCHES', 'SOURCE_READ_FAILED', 'SOURCE_OTHER_YEAR', 'payload-required', 'year-closed'}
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
# Away from the agenda, how often it asks whether the Centro wants a reading now (_asked).
ASK_SECONDS = 60
# Routine waits are not failures: a reserve computer or a school pause.
# NO_CLASSES_IN_SHIFT: a slot of a shift this school (or this PC's choice) has
# no linked class for. Nothing to do, and nothing wrong. year-closed: the school removed the year, or
# its classes did not begin; the next check asks which one is.
QUIET_CODES = {'lease-busy', 'paused', 'CANCELLED', 'NO_CLASSES_IN_SHIFT', 'year-closed'}
# A network or Ecossistema blip (a PC waking up, Wi-Fi dropping) heals by itself
# at the next 30 s check; it reaches the history only if it lasts this long.
TRANSIENT_CODES = {'ACCESS_UNAVAILABLE', 'unavailable'}
TRANSIENT_GRACE_SECONDS = 600
# An automatic update installs between one collection and the next (owner decision 17/11/2026: with
# a time every 15 minutes the agenda was never "far", and a fix reached the school only at night).
# Closing, replacing the files and reopening took 26 s on 17/11/2026; it never starts with a time
# less than UPDATE_LEAD_SECONDS ahead, nor in the UPDATE_TAIL_SECONDS after one, when its run is
# about to begin (a run in progress is waited for anyway).
UPDATE_LEAD_SECONDS = 180
UPDATE_TAIL_SECONDS = 120


class RuntimeCore:
    """The shared state of the runtime and what talks to the Ecossistema. FrequencyRuntime adds the runs."""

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
        self._year = FIRST_YEAR  # The year the frequency works in (_current).
        self._student_reports = {}  # year: what the Ecossistema did with its last student list.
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
        self._last_tick = self._last_asked = 0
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

    def _mutation(self, operation, year, **fields):
        payload = {'operation': operation, 'academicYear': year, 'requestId': str(uuid.uuid4()), **fields}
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

    def _current(self):
        """The status of the year the frequency works in, asked again when the Ecossistema says that is
        another one. Only what begins asks here: a run never changes year halfway."""
        try: status = self._fresh()
        except FrequencyError as error:
            if error.code != 'year-closed' or self._year == FIRST_YEAR: raise
            self._work_in(FIRST_YEAR)  # The school removed the year.
            status = self._fresh()
        if work_year(status) == self._year: return status
        self._work_in(work_year(status))
        return self._fresh()

    def _work_in(self, year):
        with self._lock:
            self._year, self._lease, self._schedule_read_at = year, None, None
            # A notice left by the other year's classes says nothing of this one's.
            if self._state == 'error': self._state, self._code = 'reserve', None

    def _fresh(self, year=None):
        """The Ecossistema's status now, of the year the frequency works in or of the one given: a
        student list's, which is not what the window and the agenda follow."""
        year = self._year if year is None else year
        # A server timestamp is generated after the local request begins. Using
        # this earlier local bound never overstates an existing lease deadline.
        requested_at = self._clock()
        value = self._status_request({'operation': 'status', 'academicYear': year})
        try: received_at = self._checked_status(value, requested_at, year)
        except (KeyError, ValueError, TypeError): raise FrequencyError('unavailable') from None
        # Internal-only metadata; never exposed through the desktop bridge.
        value['_request_started_at'] = requested_at
        # Status is proof-bound to the current generation. An unreceipted
        # queue encrypted for the previous generation must not be silently
        # erased or used as if it belonged to the new one.
        self._bind_storage()
        with self._lock:
            self._school_paused = value['settings']['paused']  # Of the year being read: each has its own.
            self._student_reports[year] = value.get('studentReport')
            if year != self._year: return value
            self._pending_slots |= missed_new_slots(self._status, self._status_at, value, received_at)
            self._status = value
            self._status_at = received_at
            if self._state == 'paused' and self._active and not self._paused and not self._school_paused:
                self._state, self._code = 'reserve', None
            # A run's own status checks keep the report's agenda current for a time that comes meanwhile.
            self._last_report_schedule = agendas(value)[1]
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

    def _checked_status(self, value, requested_at, year):
        """Checks a status answer of the Ecossistema and returns when it arrived (local clock).
        A malformed answer raises KeyError, ValueError or TypeError."""
        if (value['contractVersion'] != 2 or value['state'] != 'ready' or value['academicYear'] != year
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
        validate_years(value)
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
        status = self._current()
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
            if self._quiet(now) and not self._asked(now): continue
            self._last_tick = now
            try: self.tick()
            except Exception as error: self._error(error)

    def _slots_waiting(self):
        """Times of the agenda about to run. Those kept for when someone signs in to the Smecel are
        not: they wait for a person, maybe for days, and held back the quiet checks and the very
        update that could fix the computer (19/12/2026)."""
        return bool(self._pending_slots or self._login_missed) and not self._source_blocked

    def _quiet(self, now):
        """No check this time: away from the agenda, with a recent answer and nothing waiting."""
        with self._lock:
            status, answered = self._status, self._status_at
            waiting = (self._slots_waiting() or self._login_retry is not None
                       or self._standby is not None or self._report_pending is not None)
        if status is None or answered is None or waiting or self._operation.locked(): return False
        if not 0 <= now - answered < QUIET_REFRESH_SECONDS: return False
        try: return not agenda_near(*agendas(status), now)
        except (KeyError, TypeError, ValueError): return False  # ZoneInfoNotFoundError is a KeyError.

    def _asked(self, now):
        """During the quiet hours, whether someone pressed "Coletar agora" in the Centro. A server
        from before it sends no ticket, and is never asked."""
        with self._lock:
            ticket = self._status.get('noticeTicket') if self._active and not self._paused else None
        if ticket is None or 0 <= now - self._last_asked < ASK_SECONDS: return False
        self._last_asked = now
        return self._provider.collection_waiting(ticket)

    @staticmethod
    def _state_for(code):
        # No network for a moment is a wait, not a fault: the collector retries
        # by itself, so every consumer (tray, window, fox, snapshot) sees 'reserve'.
        if code in {'lease-busy', 'NO_CLASSES_IN_SHIFT', 'ACCESS_UNAVAILABLE', 'year-closed', 'SOURCE_OTHER_YEAR'}: return 'reserve'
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
            # The Smecel turns to a new year when it does: until then its pages are waited for.
            if failure_reason(error) == 'other-year': code = 'SOURCE_OTHER_YEAR'
        return code if code in SAFE_CODES else 'unavailable'

    def _trace(self, error):
        """'TypeError run_frequency.py:120' for a failure that is this program's own (not the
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
        try: selected = count(self._year) if count else None
        except Exception: selected = None
        with self._lock:
            lists = report_years(self._status) if self._status else None
            return {'selectedClasses': selected, 'classesMode': 'all' if selected is None and count else 'chosen',
                    'state': self._state, 'code': self._code, 'active': self._active, 'localPaused': self._paused,
                    'persistent': self._storage.persistent, 'progress': dict(self._progress),
                    'preparing': self._preparing,
                    'credential': self._storage.credential_status(),
                    'lastReceipt': self._last_receipt,
                    'report': dict(self._report, paused=self._report_paused),
                    # The years whose student list is read now, and what the Ecossistema did with the
                    # last report of the newest one (no student names reach a device).
                    'reportYears': lists,
                    'studentReport': copy.deepcopy(self._student_reports.get(max(lists or [self._year]))),
                    # The year of the frequency; after it only the button starts it: the window says so.
                    'year': self._year, 'yearOver': bool(self._status) and self._status.get('reading') == 'button',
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
        if force or answered is None or not 0 <= self._clock() - answered < CHECK_SECONDS: self._current()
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
        year = status['academicYear']  # The concession is of a year, like all it is used for.
        if status['settings']['paused']: raise FrequencyError('paused')
        if not force and self._lease and self._lease['academicYear'] == year and self._lease['deadline'] > self._clock(): return
        existing = status.get('lease')
        if not force and existing is not None:
            device_id, _ = self._provider.storage_binding()
            remaining = stamp(existing['expiresAt']) - stamp(status['serverTime'])
            deadline = status['_request_started_at'] + remaining - 2
            if existing.get('deviceId') == device_id and type(existing.get('fencingToken')) is int and deadline > self._clock():
                with self._lock:
                    self._lease = {**existing, 'academicYear': year, 'deadline': deadline}
                return
        # The server's maximum: a slow network (several seconds per request) must
        # not let one class outlive its concession and fence the whole run.
        request = {'operation': 'lease', 'academicYear': year, 'requestId': str(uuid.uuid4()), 'durationSeconds': LEASE_SECONDS}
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
            self._lease = {**reply, 'academicYear': year, 'deadline': deadline}
            if year == self._year: self._show_lease_taken()  # The state shown is the frequency's.

    def _show_lease_taken(self):
        """The state shown once a new concession is held. Called with self._lock held."""
        if self._source_blocked: self._state, self._code = 'login-required', 'SOURCE_LOGIN_REQUIRED'
        elif self._code is not None and self._code not in QUIET_CODES | {'unavailable', 'SOURCE_OTHER_YEAR'}: self._state = 'error'
        # Each class renews the lease: a run in progress stays 'collecting', so the window keeps
        # its progress bar and the heartbeat reports the run (21/10/2026: it showed 'ready').
        elif self._state == 'collecting': self._code = None
        else: self._state, self._code = 'ready', None

    def _has_saved_selection(self):
        # This is only a cheap negative readiness check. A persisted choice is
        # never authorization to collect: operational_catalog revalidates it
        # against the live Smecel class list before any source capture.
        check = getattr(self._source, 'has_saved_class_selection', None)
        return check(self._year) if check is not None else True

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
                self._mutation('release', status['academicYear'], fencingToken=lease['fencingToken'], code='NOT_READY')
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
                fencing, year = self._lease['fencingToken'], self._lease['academicYear']
                state = self._heartbeat_state()
                class_id = self._class
                code = self._code.replace('-', '_').upper() if self._code and state in {'error', 'login-required'} else None
            request = {'operation': 'heartbeat', 'academicYear': year, 'requestId': str(uuid.uuid4()),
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

    def _hold_lease(self, epoch, year=None):
        """Before a send that is not a class's diary (the grid, the incidents, the report): the
        school not paused and this computer's concession still live, taken again when it lapsed.
        `year`: a student list's; without it, the one the frequency works in."""
        def lease():
            fresh = self._fresh(year)
            if fresh['settings']['paused']: raise FrequencyError('paused')
            if (self._lease is None or self._lease['academicYear'] != fresh['academicYear']
                    or self._lease['deadline'] <= self._clock()): self._acquire(fresh, force=True)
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

    def recent_history(self, limit=50, after=None):
        return self._history.recent(limit, after)

    def _patiently(self, work, epoch):
        """A status or concession request asked again after a network or Ecossistema blip
        (10/11/2026: one unanswered status in the middle of a run stopped the whole run)."""
        for attempt in range(3):
            try: return work()
            except AccessDenied as error:  # FrequencyError is an AccessDenied too.
                if getattr(error, 'code', None) not in TRANSIENT_CODES or attempt == 2: raise
            if self._stop.wait(2 ** (attempt + 1)): raise FrequencyError('CANCELLED')
            self._check(epoch, lease=False)

    def _load_copy(self, key):
        try: return self._storage.load_copy(key)
        except StorageError: return None

    def _save_copy(self, key, value):
        # A copy that cannot be written only costs a whole diary next time; never a failed run.
        try: self._storage.save_copy(key, value)
        except StorageError: pass

    def save_settings(self, expected_revision, schedule):
        validate_schedule(schedule)
        if type(expected_revision) is not int or expected_revision < 0: raise FrequencyError('invalid-request')
        self._mutation('save-settings', self._year, expectedRevision=expected_revision, schedule=schedule)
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
            # A pause never leaves a delayed run behind, of any kind.
            self._pending_slots, self._login_missed = set(), set()
            self._login_retry = self._standby = self._report_pending = None
            self._state = 'paused' if pause or school_pause else 'connect'
            if pause: self._paused = True
            if school_pause: self._school_paused = True
            if purge:
                self._active = False
                self._status, self._last_receipt, self._student_reports = None, None, {}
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
        try: self._mutation('release', lease['academicYear'], fencingToken=lease['fencingToken'], code=code)
        except Exception: pass

    def update_allowed(self, now=None, *, collecting=False):
        """An automatic update may start: nothing running or waiting, and no time of the agenda
        within the next UPDATE_LEAD_SECONDS or the last UPDATE_TAIL_SECONDS.

        collecting: this computer's collection is left active. Then the agenda must be known (an
        Ecossistema answer in this opening) before anything is allowed."""
        now = self._clock() if now is None else now
        with self._lock:
            status, busy = self._status, (self._exiting or self._preparing or self._report['running']
                                          or self._report['preparing'] or self._slots_waiting()
                                          or self._login_retry is not None or self._standby is not None
                                          or self._report_pending is not None)
        if busy or self._operation.locked(): return False
        if status is None: return not collecting
        try:
            return not agenda_near(*agendas(status), now, UPDATE_LEAD_SECONDS, UPDATE_TAIL_SECONDS)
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
