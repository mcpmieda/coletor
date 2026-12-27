"""The scheduler: which times of the agendas are due each minute, the ones that waited, and the slot a
reserve computer takes over.
"""
from datetime import datetime, timedelta
import threading
from zoneinfo import ZoneInfo

from .device_provider import FrequencyError
from .institutional_access import AccessDenied
from .agenda import (agendas, report_times, _rule_times)
from .diary import (stamp)

# Between the tries of telling the Centro how a reading it asked for ended.
FINISH_RETRY_SECONDS = 5


class Scheduler:
    """When each run starts (FrequencyRuntime)."""

    def tick(self):
        with self._lock:
            if self._closed or self._exiting or not self._active or self._paused: return
        if self._operation.locked():
            self._note_busy_slot()
            self._note_busy_report()
            return
        try: status = self._current()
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
            # The pause is of its own year: another one's list goes on.
            if not self._requested_tick(status): self._report_tick(status)
            return
        schedule = self._last_schedule = agendas(status)[0]
        if self._requested_tick(status): return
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

    def _requested_tick(self, status):
        """Starts a reading asked for in the Centro ("Coletar agora", owner decision 26/12/2026).
        The Ecossistema gives each request to one computer. True when the tick is spent."""
        if self._source_blocked: return False
        return any(self._take_requested(request, status) for request in status.get('requests') or []
                   if self._can_read(request['kind'], status))

    def _take_requested(self, request, status):
        """Takes one request and starts its reading; False when it is another computer's."""
        if not self._operation.acquire(blocking=False): return False
        started = False
        try:
            # What the agenda has for this same minute runs right after: noted before the take,
            # whose answer may only come in the next minute.
            if not status['settings']['paused']: self._note_busy_slot()
            self._note_busy_report()
            self._mutation('take-collection', self._year, collectionId=request['collectionId'])
            threading.Thread(target=self._run_requested, args=(request,), daemon=True, name='collector-requested').start()
            started = True
        except AccessDenied: pass  # Another computer's, or its turn (lease-busy), or no answer.
        finally:
            if not started: self._operation.release()
        return started

    def _run_requested(self, request):
        """The reading of a request this computer took, and how it ended, told to the Centro."""
        try:
            code = self._read_requested(request['kind'])
            for _attempt in range(3):
                try:
                    self._mutation('finish-collection', self._year, collectionId=request['collectionId'],
                                   code=code and code.replace('-', '_').upper())
                    return
                except Exception:  # Whoever asked is waiting for this: a blip is tried again.
                    if self._stop.wait(FINISH_RETRY_SECONDS): return
        finally: self._operation.release()

    def _can_read(self, kind, status):
        """Whether this computer does what is asked: the others may."""
        if kind == 'report': return not self._report_paused
        return (kind == 'frequency' and not status['settings']['paused'] and bool(status['classes'])
                and self._has_saved_selection())

    def _read_requested(self, kind):
        """The reading as the window's button makes it; an expired Smecel session is tried once more, with
        the saved login, before the person waiting is told. The code it ended with, None when it went through."""
        if kind == 'report':
            self.collect_report(_claimed=True)
            if self._report['code'] == 'SOURCE_LOGIN_REQUIRED' and not self._source_blocked:
                self.collect_report(_claimed=True)
            code = self._report['code']
        else:
            self.collect(_claimed=True)
            retry, self._login_retry = self._login_retry, None
            if retry is not None:
                self._history.record('login-retry')
                self.collect(_claimed=True, _retry=True)
            code = self._code
        # The program is closing (an update): nothing was read, and another computer may do it.
        return 'lease-busy' if self._exiting else code

    def _eligible_tick(self, status, schedule):
        """False when the tick ends here: no executable agenda, no class to collect, a login retry
        just started or a known blocker."""
        # First of all (19/12/2026): the retry a run by the button left is not the agenda's. With no
        # agenda to run (after the school year) it waited for good, and held back the updates.
        if self._start_login_retry(): return False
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
        schedule = self._last_report_schedule = agendas(status)[1]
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
