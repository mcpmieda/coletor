"""Operational regressions with synthetic classes and students; no real login."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from coletor.device_provider import FrequencyError
from coletor.local_copy import content_hash
from zoneinfo import ZoneInfo

from coletor import agenda as agenda_rules, runtime_core
from coletor.agenda import validate_schedule
from coletor.diary import collection_payload, lessons_per_day
from coletor.frequency_runtime import FrequencyRuntime
from coletor.institutional_access import AccessDenied
from coletor.protected_storage import Dpapi, ProtectedStorage, StorageError
from coletor.instance_lock import CollectorInstance
from coletor.manual_session import SessionError

NOW = 1791993600
DEVICE = '11111111-1111-4111-8111-111111111111'


def stamp(value): return datetime.fromtimestamp(value, timezone.utc).isoformat()


def schedule():
    return {'timezone': 'America/Bahia', 'rules': [{'weekday': day, 'shift': shift, 'enabled': False,
            'times': [], 'recheck': None} for day in range(7) for shift in ['matutino', 'vespertino']]}


class SyntheticCrypto:
    def protect(self, data, entropy): return entropy + b'\0' + bytes(b ^ 91 for b in data)
    def unprotect(self, data, entropy):
        if not data.startswith(entropy + b'\0'): raise StorageError()
        return bytes(b ^ 91 for b in data[len(entropy) + 1:])


class Access:
    def __init__(self): self.denied = False; self.calls = 0; self.depth = 0
    def run(self, work):
        self.calls += 1
        if self.denied: raise AccessDenied()
        self.depth += 1
        try: result = work()
        finally: self.depth -= 1
        if self.denied: raise AccessDenied()
        return result


class Provider:
    def __init__(self):
        self.now = NOW
        self.requests = []
        self.fence = 0
        self.results = {}
        self.paused = False
        self.shared_schedule = schedule()
        self.fail_after_commit = False
        self.fail_lease = False
        self.revision = 0
        self.held = {}  # classId: the content hash of the class's last whole diary.
        self.forget = False  # As after a restore: nothing it can confirm.
        self.unresolved = 0  # Students of the class it does not recognize.
        self.reading = 'agenda'  # How the year asked is read: 'button' after its last school day.
    def storage_binding(self): return DEVICE, 1
    def frequency_request(self, payload):
        self.requests.append(copy.deepcopy(payload))
        operation = payload['operation']
        if operation == 'status':
            return {'contractVersion': 2, 'state': 'ready', 'academicYear': 2026, 'serverTime': stamp(self.now),
                    'classes': [{'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'shift': 'matutino', 'revision': self.revision}],
                    'settings': {'revision': 0, 'paused': self.paused, 'schedule': self.shared_schedule},
                    'reading': self.reading}
        if operation == 'receipt': return {'contractVersion': 2, 'state': 'ready', 'operation': 'receipt', 'requestId': payload['requestId'], 'result': self.results.get(payload['requestId'])}
        result = {'contractVersion': 2, 'state': 'committed', 'operation': operation, 'requestId': payload['requestId']}
        if operation == 'lease':
            if self.fail_lease: raise FrequencyError('lease-busy')
            self.fence += 1
            result.update(fencingToken=self.fence, expiresAt=stamp(self.now + payload['durationSeconds']), settingsRevision=0)
        elif operation == 'heartbeat': result.update(fencingToken=payload['fencingToken'], expiresAt=stamp(self.now + 100))
        elif operation == 'collect':
            if payload['fencingToken'] != self.fence: raise FrequencyError('lease-fenced')
            if payload['expectedRevision'] != self.revision: raise FrequencyError('revision-conflict')
            result.update(classId=payload['classId'], revision=self.revision + 1, receivedAt=stamp(self.now), resolvedRecords=1,
                          unresolvedRecords=self.unresolved, conflicts=0)
            self.revision += 1
            self.held[payload['classId']] = content_hash(payload)
        elif operation == 'classes-unchanged':
            # Like service-v2's classesUnchanged: the classes it holds with that content, all recognized.
            if payload['fencingToken'] != self.fence: raise FrequencyError('lease-fenced')
            result.update(classes=[{'classId': c['classId'], 'receivedAt': stamp(self.now), 'resolvedRecords': 1, 'conflicts': 0}
                                   for c in payload['classes']
                                   if not self.forget and not self.unresolved and self.held.get(c['classId']) == c['contentHash']])
        elif operation == 'save-settings':
            if payload['expectedRevision'] != 0: raise FrequencyError('revision-conflict')
            self.shared_schedule = payload['schedule']
            result['settingsRevision'] = 1
        elif operation == 'release': result.update(fencingToken=payload['fencingToken'], expiresAt=None)
        elif operation == 'incident-collect':
            result.update(incidents=sum(len(student['incidents']) for student in payload['students']), changed=True,
                          unresolvedStudents=sum(student['classId'] is None for student in payload['students']))
        self.results[payload['requestId']] = copy.deepcopy(result)
        if operation == 'collect' and self.fail_after_commit:
            self.fail_after_commit = False
            raise FrequencyError('unavailable')
        return result


def preview():
    return {'mode': 'manual', 'snapshot': {'source_format': 'smecel-annual-v1',
            'year': 2026, 'class_id': '13331', 'students': [{'source_student_ref': 'row:1', 'display_name': 'ALUNO SINTÉTICO', 'original_class': 'TURMA SINTÉTICA A'}],
            'records': [{'source_student_ref': 'row:1', 'date': '2026-02-23', 'lesson': 6, 'state': 'absent'},
                        {'source_student_ref': 'row:1', 'date': '2026-02-24', 'lesson': 1, 'state': 'excused_absent'},
                        {'source_student_ref': 'row:1', 'date': '2026-02-25', 'lesson': 1, 'state': 'planned_unknown'},
                        {'source_student_ref': 'row:1', 'date': '2026-12-25', 'lesson': 6, 'state': 'absent'}]},
            'capture': {'destination': 'local_memory', 'captured_at': stamp(NOW), 'html_sha256': 'b' * 64}}


class Source:
    def __init__(self): self.closed = 0; self.reads = 0; self.on_capture = lambda: None
    def operational_catalog(self, storage, year):
        return {'selected_class_ids': ['13331'], 'unavailable_class_ids': [], 'catalog': {'scope': {'year': 2026}, 'classes': [
                {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A', 'shift': 'matutino'}]}}
    def operational_capture(self, class_id): self.reads += 1; self.on_capture(); return preview()
    def operational_schedule(self, year, class_ids): return {}  # No weekly grid unless a test gives one.
    def operational_incidents(self, year): return {'complete': True, 'students': []}  # None unless a test gives some.
    def preserve_and_close(self, storage): self.close()
    def remember_if_ready(self, storage): pass
    def close(self): self.closed += 1


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(); self.addCleanup(self.directory.cleanup)
        self.provider, self.access, self.source = Provider(), Access(), Source()
        self.storage = ProtectedStorage(self.directory.name, crypto=SyntheticCrypto(), consent=lambda: True, clock=lambda: self.provider.now)
        self.storage.bind(DEVICE, 1)
        self.runtime = FrequencyRuntime(self.access, self.provider, self.source, storage=self.storage, clock=lambda: self.provider.now)
        # No actual timer thread or native dialog in domain tests.
        self.runtime._active = True
        self.addCleanup(self.runtime.shutdown)

    def test_a_browser_that_could_not_be_closed_after_everything_went_is_no_failed_run(self):
        # 16/11/2026: Windows still held the browser's temporary files; the run was recorded as a
        # failure (an expired Smecel session) and read every class again at the next check.
        def held(storage): raise SessionError('A sessão foi interrompida, mas a limpeza não terminou.')
        self.source.preserve_and_close = held
        status = self.runtime.collect()
        self.assertEqual((status['state'], status['code']), ('ready', None))
        kinds = [e['kind'] for e in self.runtime.recent_history(20)]
        self.assertEqual(kinds[0], 'collection-finished')
        self.assertNotIn('failure', kinds)
        self.assertIsNone(self.runtime._login_retry)
        self.assertEqual(self.source.reads, 1)
        self.runtime.tick()  # Nothing waits to run again.
        self.assertEqual(self.source.reads, 1)

    def test_a_heartbeat_never_carries_a_concession_being_replaced(self):
        # 15 to 35 times a school day: the heartbeat read the concession, the class loop took a new
        # one, and the heartbeat reached the Ecossistema after it ('lease-fenced' in the failure list).
        self.runtime._acquire(self.runtime._fresh())
        answer, sent, go, stale = self.provider.frequency_request, threading.Event(), threading.Event(), []
        def frequency_request(payload):
            if payload['operation'] == 'heartbeat':
                sent.set()
                go.wait(5)  # On its way to the Ecossistema.
                if payload['fencingToken'] != self.provider.fence: stale.append(payload['fencingToken'])
            return answer(payload)
        self.provider.frequency_request = frequency_request
        beat = threading.Thread(target=lambda: self.runtime._heartbeat(self.runtime._epoch))
        beat.start()
        self.assertTrue(sent.wait(5))
        renew = threading.Thread(target=lambda: self.runtime._acquire(self.runtime._fresh(), force=True))
        renew.start()
        renew.join(0.3)  # The next class's concession waits for the heartbeat's answer.
        self.assertEqual(self.provider.fence, 1)
        go.set()
        beat.join(5); renew.join(5)
        self.assertEqual((stale, self.provider.fence, self.runtime._lease['fencingToken']), ([], 2, 2))

    def test_a_lapsed_concession_is_not_released_on_closing_or_pausing(self):
        # 16/11/2026: the installer closed the Coletor long after a run; the release of that run's
        # lapsed concession was refused and listed as a failure.
        for stop in (self.runtime.shutdown, lambda: self.runtime.cancel(pause=True)):
            self.runtime._acquire(self.runtime._fresh(), force=True)
            self.provider.requests.clear()
            self.provider.now += runtime_core.LEASE_SECONDS
            stop()
            self.assertEqual([r['operation'] for r in self.provider.requests], [])
            self.provider.now += 1
        self.runtime._closed = False
        self.runtime._acquire(self.runtime._fresh(), force=True)
        self.runtime.shutdown()  # A live one is still given back.
        self.assertEqual(self.provider.requests[-1]['operation'], 'release')

    def test_real_flow_selected_worker_sparse_sixth_slot_receipt_and_no_uid(self):
        outside, request = [], self.provider.frequency_request
        def bracketed(payload):
            if self.access.depth == 0: outside.append(payload['operation'])
            return request(payload)
        self.provider.frequency_request = bracketed
        captured = []
        self.source.on_capture = lambda: captured.append(self.access.depth)
        result = self.runtime.collect()
        self.assertEqual(result['state'], 'ready', repr(result))
        self.assertEqual(result['lastReceipt']['resolvedRecords'], 1)
        payload = next(r for r in self.provider.requests if r['operation'] == 'collect')
        self.assertEqual([m['mark'] for m in payload['marks']], ['X', 'J'])
        self.assertEqual(payload['marks'][0]['slot'], 6)
        self.assertFalse(payload['rosterComplete'])
        # Lesson days (owner decision 20/10/2026): every lesson position up to the capture, the point
        # of 25/02 included, each day complete; the future 25/12 is never sent.
        self.assertEqual([(c['date'], c['slots'], c['complete']) for c in payload['coverage']],
                         [('2026-02-23', [6], True), ('2026-02-24', [1], True), ('2026-02-25', [1], True)])
        self.assertNotIn('studentUid', json.dumps(payload))
        self.assertEqual(self.storage.queue(), [])
        # Every server request and the source read run inside a verified
        # bracket. Per class: status+lease+read+status share one; send has its own.
        # The weekly grid (read at most hourly, after the diaries) adds one more; the incidents
        # (every run) three: the reading, the lease check and the send.
        self.assertEqual(outside, [])
        self.assertEqual(captured, [1])
        self.assertEqual(self.access.calls, 10)

    def test_uncertain_send_consults_receipt_before_retry_and_never_duplicates(self):
        self.provider.fail_after_commit = True
        result = self.runtime.collect()
        self.assertEqual(result['state'], 'ready')
        operations = [r['operation'] for r in self.provider.requests]
        index = operations.index('collect')
        self.assertEqual(operations[index + 1], 'receipt')
        self.assertEqual(operations.count('collect'), 1)

    def test_lease_busy_reserve_does_not_open_source(self):
        self.provider.fail_lease = True
        self.assertEqual(self.runtime.collect()['state'], 'reserve')
        self.assertEqual(self.source.reads, 0)

    def test_a_reserve_takes_over_the_slot_when_the_collecting_computer_stops(self):
        # Owner request 29/10/2026: no waiting for the next slot when the other computer stops mid-run.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        self.runtime._last_schedule = self.provider.shared_schedule
        self.provider.fail_lease = True
        self.assertEqual(self.runtime.collect({'matutino'})['state'], 'reserve')
        self.provider.fail_lease = False
        now = datetime.fromtimestamp(self.provider.now, ZoneInfo(self.provider.shared_schedule['timezone']))
        status = self.runtime._fresh()
        # The other computer still holds the concession: wait.
        self.assertFalse(self.runtime._take_over({**status, 'lease': {'deviceId': 'other'}}, now))
        # It finished the class of the slot: nothing to do.
        done = {**status, 'collections': [{'classId': 10, 'receivedAt': stamp(self.provider.now)}]}
        self.assertFalse(self.runtime._take_over(done, now))
        # It stopped before the class: this computer runs the slot once, at once.
        self.provider.fail_lease = True; self.runtime.collect({'matutino'}); self.provider.fail_lease = False
        self.assertTrue(self.runtime._take_over(status, now))
        self.runtime._operation.acquire(); self.runtime._operation.release()
        self.assertEqual([p['classId'] for p in self.provider.requests if p['operation'] == 'collect'], [10])
        self.assertIsNone(self.runtime._standby)
        self.assertFalse(self.runtime._take_over(status, now))
        self.assertIn('standby-takeover', [e['kind'] for e in self.runtime.recent_history(50)])

    def test_revoked_gate_and_late_capture_cannot_enqueue_or_send(self):
        self.source.on_capture = lambda: self.runtime.cancel(purge=True)
        self.runtime.collect()
        self.assertFalse(any(p['operation'] == 'collect' for p in self.provider.requests))
        self.assertEqual(self.storage.queue(), [])
        self.assertIsNone(self.runtime._status)
        self.assertEqual(self.runtime.public_status()['progress']['total'], 0)

    def test_capture_identity_changed_gate_blocks_after_command(self):
        self.source.on_capture = lambda: setattr(self.access, 'denied', True)
        self.runtime.collect()
        self.assertFalse(any(p['operation'] == 'collect' for p in self.provider.requests))

    def test_school_pause_and_local_pause_block_source(self):
        self.provider.paused = True
        self.assertEqual(self.runtime.collect()['state'], 'paused')
        self.assertEqual(self.source.reads, 0)

    def test_remote_school_resume_does_not_leave_all_reserves_locally_paused(self):
        self.provider.paused = True
        self.runtime.tick()
        self.assertFalse(self.runtime.public_status()['localPaused'])
        self.provider.paused = False
        self.runtime.tick()
        self.assertFalse(self.runtime._school_paused)
        self.assertIsNone(self.runtime._lease)  # Idle polling never takes school leadership.

    def test_skewed_windows_clock_blocks_capture_with_actionable_code(self):
        self.runtime._clock = lambda: self.provider.now + 11
        with self.assertRaises(FrequencyError) as caught:
            self.runtime._fresh()
        self.assertEqual(caught.exception.code, 'CLOCK_OUT_OF_SYNC')
        self.runtime._clock = lambda: self.provider.now - 11
        with self.assertRaises(FrequencyError) as caught:
            self.runtime._fresh()
        self.assertEqual(caught.exception.code, 'CLOCK_OUT_OF_SYNC')
        self.runtime._clock = lambda: self.provider.now
        self.assertEqual(self.runtime._fresh()['state'], 'ready')

    def test_idle_scheduler_never_holds_lease_between_collection_windows(self):
        current = datetime.fromtimestamp(NOW, timezone.utc).astimezone(
            __import__('zoneinfo').ZoneInfo('America/Bahia'))
        rules = schedule()
        rule = next(r for r in rules['rules'] if r['weekday'] == (current.weekday()+1)%7)
        rule['enabled'] = True
        rule['times'] = ['00:00' if current.strftime('%H:%M') != '00:00' else '00:01']
        self.provider.shared_schedule = rules
        self.runtime.tick()
        operations = [p['operation'] for p in self.provider.requests]
        self.assertNotIn('lease', operations)
        self.assertNotIn('heartbeat', operations)
        self.runtime._source_blocked = True
        self.runtime.tick()
        self.assertNotIn('lease', [p['operation'] for p in self.provider.requests])

    def test_newly_selected_source_clears_no_selection_block(self):
        self.runtime._code, self.runtime._state = 'NO_SELECTED_CLASSES', 'error'
        self.runtime.source_ready()
        self.assertIsNone(self.runtime._code)
        self.assertEqual(self.runtime._state, 'reserve')

    def test_idle_scheduler_and_blocked_source_never_take_school_leadership(self):
        self.runtime.tick()
        self.assertNotIn('lease', [p['operation'] for p in self.provider.requests])
        self.runtime._source_blocked = True
        self.runtime.collect()
        self.assertNotIn('lease', [p['operation'] for p in self.provider.requests])
        self.assertEqual(self.runtime.public_status()['code'], 'SOURCE_LOGIN_REQUIRED')

    def test_two_computers_fail_over_when_selection_is_missing_or_cleared(self):
        # One school lease, two distinct device identities, deterministic clock.
        # Neither the missing persisted choice nor an empty live Smecel catalog
        # is allowed to strand the healthy reserve during the scheduled minute.
        current = datetime.fromtimestamp(NOW, timezone.utc).astimezone(
            __import__('zoneinfo').ZoneInfo('America/Bahia'))
        rules = schedule()
        today = next(r for r in rules['rules']
                     if r['weekday'] == (current.weekday() + 1) % 7 and r['shift'] == 'matutino')
        today['enabled'] = True
        today['times'] = ['00:00' if current.strftime('%H:%M') != '00:00' else '00:01']
        school = {'lease': None, 'fence': 0}

        class SchoolProvider(Provider):
            def __init__(self, device_id):
                super().__init__()
                self.device_id = device_id
                self.shared_schedule = rules

            def storage_binding(self):
                return self.device_id, 1

            def frequency_request(self, payload):
                op = payload['operation']
                if op == 'status':
                    result = super().frequency_request(payload)
                    result['lease'] = copy.deepcopy(school['lease'])
                    return result
                if op in {'lease', 'heartbeat', 'release'}:
                    self.requests.append(copy.deepcopy(payload))
                    existing = school['lease']
                    if op == 'lease':
                        if existing and existing['deviceId'] != self.device_id:
                            raise FrequencyError('lease-busy')
                        school['fence'] += 1
                        school['lease'] = {'deviceId': self.device_id,
                                           'fencingToken': school['fence'],
                                           'expiresAt': stamp(self.now + 120)}
                        existing = school['lease']
                    elif (existing is None or existing['deviceId'] != self.device_id
                          or existing['fencingToken'] != payload['fencingToken']):
                        raise FrequencyError('lease-fenced')
                    if op == 'release':
                        school['lease'] = None
                    return {'contractVersion': 2, 'state': 'committed', 'operation': op,
                            'requestId': payload['requestId'], 'fencingToken': existing['fencingToken'],
                            'expiresAt': None if op == 'release' else existing['expiresAt']}
                if op == 'collect':
                    self.fence = school['fence']
                return super().frequency_request(payload)

        def peer(device_id):
            provider = SchoolProvider(device_id)
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            storage = ProtectedStorage(directory.name, crypto=SyntheticCrypto(),
                                       consent=lambda: True, clock=lambda: provider.now)
            storage.bind(device_id, 1)
            source = Source()
            selected = [True]
            source.has_saved_class_selection = lambda year: selected[0]
            runtime = FrequencyRuntime(Access(), provider, source,
                                       storage=storage, clock=lambda: provider.now)
            runtime._active = True
            self.addCleanup(runtime.shutdown)
            return runtime, provider, source, selected

        primary, provider_a, source_a, selected_a = peer(DEVICE)
        backup, provider_b, source_b, selected_b = peer('22222222-2222-4222-8222-222222222222')
        selected_a[0] = False
        primary.tick()
        self.assertEqual(primary.public_status()['code'], 'NO_SELECTED_CLASSES')
        self.assertNotIn('lease', [r['operation'] for r in provider_a.requests])
        backup.collect()
        self.assertEqual(school['lease']['deviceId'], provider_b.device_id)

        # A selection added while the reserve is collecting must not steal it.
        selected_a[0] = True
        primary.source_ready()
        self.assertEqual(primary.collect()['code'], 'lease-busy')

        # An existing leader that loses its selection yields immediately.
        selected_b[0] = False
        backup.tick()
        self.assertIsNone(school['lease'])
        self.assertIn('release', [r['operation'] for r in provider_b.requests])
        primary.collect()
        self.assertEqual(school['lease']['deviceId'], provider_a.device_id)

        # A saved selection is only a hint: if live discovery finds no
        # selected classes, the error also releases the school's lease.
        source_a.operational_catalog = lambda storage, year: {
            'selected_class_ids': [], 'unavailable_class_ids': [],
            'catalog': {'scope': {'year': 2026}, 'classes': []}}
        primary.collect()
        self.assertEqual(primary.public_status()['code'], 'NO_SELECTED_CLASSES')
        self.assertIsNone(school['lease'])
        selected_b[0] = True
        backup.source_ready()
        backup.collect()
        self.assertEqual(school['lease']['deviceId'], provider_b.device_id)

    def test_two_pcs_with_different_shifts_only_matching_pc_takes_school_lease(self):
        # The matutino PC ticks first, but only the vespertino PC has a
        # class matching today's requested shift. Neither its cached selection
        # nor any prior schedule poll is authority to reserve the shared lease.
        school = {'owner': None, 'fence': 0}
        class SharedProvider(Provider):
            def __init__(self, identity):
                super().__init__()
                self.identity = identity

            def storage_binding(self):
                return self.identity, 1

            def frequency_request(self, payload):
                operation = payload['operation']
                if operation == 'status':
                    status = super().frequency_request(payload)
                    status['classes'].append({'classId': 20, 'sourceClassLabel': 'TURMA SINTÉTICA B',
                                              'shift': 'vespertino', 'revision': self.revision})
                    return status
                if operation == 'lease':
                    self.requests.append(copy.deepcopy(payload))
                    if school['owner'] is not None and school['owner'] != self.identity:
                        raise FrequencyError('lease-busy')
                    school['owner'] = self.identity
                    school['fence'] += 1
                    self.fence = school['fence']
                    return {'contractVersion': 2, 'state': 'committed', 'operation': operation,
                            'requestId': payload['requestId'], 'fencingToken': school['fence'],
                            'expiresAt': stamp(self.now + 120)}
                return super().frequency_request(payload)

        def peer(identity, class_id, name, shift):
            provider = SharedProvider(identity)
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            storage = ProtectedStorage(directory.name, crypto=SyntheticCrypto(),
                                       clock=lambda: provider.now)
            storage.bind(identity, 1)
            source = Source()
            source.operational_catalog = lambda st, year: {
                'selected_class_ids': [class_id], 'unavailable_class_ids': [],
                'catalog': {'scope': {'year': 2026}, 'classes': [{'class_id': class_id, 'year': 2026, 'name': name, 'shift': shift}]}}
            view = preview()
            view['snapshot']['class_id'] = class_id
            for student in view['snapshot']['students']:
                student['original_class'] = name
            source.operational_capture = lambda unused: copy.deepcopy(view)
            runtime = FrequencyRuntime(Access(), provider, source,
                                       storage=storage, clock=lambda: provider.now)
            runtime._active = True
            self.addCleanup(runtime.shutdown)
            return runtime, provider

        morning, morning_provider = peer(DEVICE, '13331', 'TURMA SINTÉTICA A', 'matutino')
        evening, evening_provider = peer('22222222-2222-4222-8222-222222222222',
                                         '13332', 'TURMA SINTÉTICA B', 'vespertino')
        morning.tick()  # Idle polling does not claim the school.
        morning.collect({'vespertino'})
        self.assertNotIn('lease', [p['operation'] for p in morning_provider.requests])
        self.assertIsNone(school['owner'])
        self.assertEqual(evening.collect({'vespertino'})['state'], 'ready')
        self.assertEqual(school['owner'], evening_provider.identity)
        self.assertEqual(sum(p['operation'] == 'collect' for p in morning_provider.requests), 0)
        self.assertEqual(sum(p['operation'] == 'collect' for p in evening_provider.requests), 1)

    def test_server_generation_change_cannot_silently_drop_pending_queue(self):
        self.runtime._storage.enqueue({'requestId': 'unreceipted-synthetic'})
        self.provider.storage_binding = lambda: (DEVICE, 2)
        with self.assertRaises(StorageError) as blocked:
            self.runtime.tick()
        self.assertEqual(blocked.exception.code, 'PENDING_BATCHES')
        self.assertEqual(self.runtime._storage._binding, f'{DEVICE}:1')
        self.assertEqual(self.runtime._storage.queue()[0]['payload']['requestId'],
                         'unreceipted-synthetic')
        self.assertNotIn('lease', [p['operation'] for p in self.provider.requests])
        # Once reconciled under the original binding, a safe rotation is allowed.
        self.runtime._storage.acknowledge('unreceipted-synthetic')
        self.runtime._fresh()
        self.assertEqual(self.runtime._storage._binding, f'{DEVICE}:2')

    def test_heartbeat_temporary_failure_does_not_cancel_a_valid_capture(self):
        class QuickEvent(threading.Event):
            def wait(self, timeout=None):
                return super().wait(None if timeout is None else min(timeout, 0.02))

        original = self.provider.frequency_request
        failures = []

        def transient(payload):
            if payload['operation'] == 'heartbeat':
                failures.append(True)
                raise FrequencyError('unavailable')
            return original(payload)

        self.provider.frequency_request = transient
        self.source.on_capture = lambda: time.sleep(0.12)
        with patch.object(threading, 'Event', QuickEvent):
            result = self.runtime.collect()
        self.assertTrue(failures)
        self.assertEqual(result['state'], 'ready')
        self.assertEqual(result['lastReceipt']['resolvedRecords'], 1)
        self.assertEqual(self.storage.queue(), [])

    def test_activation_declined_persistence_keeps_memory_and_no_source_loop(self):
        self.runtime._active = False
        self.runtime._thread = Mock()  # No actual background timer in this fixture.
        self.storage._consent = Mock(return_value=False)
        self.source.remember_if_ready = Mock()
        result = self.runtime.activate()
        self.assertTrue(result['active'])
        self.assertFalse(result['rememberSession'])
        self.assertFalse(self.storage.directory.exists())
        self.source.remember_if_ready.assert_called_once_with(self.storage)

    def test_blue_x_goes_as_justified_and_days_off_never_become_absences(self):
        # Owner decision 20/10/2026: the blue X is a justified absence, like the yellow icon; the
        # calendar icon (dia não letivo) and every other non-absence state are never sent as marks.
        source = preview()
        source['snapshot']['records'] = [
            {'source_student_ref': 'row:1', 'date': '2026-02-23', 'lesson': 1, 'state': 'excused_absent', 'source_symbol': 'X:ls-color-info'},
            {'source_student_ref': 'row:1', 'date': '2026-02-23', 'lesson': 2, 'state': 'non_school_day'},
            {'source_student_ref': 'row:1', 'date': '2026-02-23', 'lesson': 3, 'state': 'outside_enrollment'},
            {'source_student_ref': 'row:1', 'date': '2026-02-23', 'lesson': 4, 'state': 'planned_unknown'},
            {'source_student_ref': 'row:1', 'date': '2026-02-23', 'lesson': 5, 'state': 'unmarked'},
        ]
        payload = collection_payload(source, {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A'},
                                     {'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'revision': 0}, 99, DEVICE)
        self.assertEqual([(m['slot'], m['mark']) for m in payload['marks']], [(1, 'J')])

    def test_a_local_pause_blocks_the_source(self):
        self.runtime.local_pause(True)
        self.runtime.collect()
        self.assertEqual(self.source.reads, 0)

    def test_expired_capture_gets_new_lease_before_first_attempt(self):
        self.source.on_capture = lambda: setattr(self.provider, 'now', NOW + runtime_core.LEASE_SECONDS + 10)
        self.assertEqual(self.runtime.collect()['state'], 'ready')
        payload = next(p for p in self.provider.requests if p['operation'] == 'collect')
        # The run's concession, then the one of the diary to send (asked after the read since 19/12/2026).
        self.assertEqual(payload['fencingToken'], 2)

    def test_capture_slower_than_lease_is_not_cancelled_by_heartbeat(self):
        class QuickEvent(threading.Event):
            def wait(self, timeout=None): return super().wait(None if timeout is None else min(timeout, 0.02))

        def slow_capture():
            self.provider.now = NOW + runtime_core.LEASE_SECONDS + 10  # The grant lapses mid-capture.
            time.sleep(0.3)                # Heartbeat thread runs several times.
        self.source.on_capture = slow_capture
        with patch.object(threading, 'Event', QuickEvent):
            result = self.runtime.collect()
        self.assertEqual(result['state'], 'ready')
        payload = next(p for p in self.provider.requests if p['operation'] == 'collect')
        self.assertEqual(payload['fencingToken'], self.provider.fence)

    def test_slow_status_and_lease_do_not_fence_a_fresh_grant(self):
        original = self.provider.frequency_request

        def delayed(payload):
            if payload['operation'] == 'status':
                response = original(payload)
                self.provider.now += 8  # Delay after serverTime was sampled.
                return response
            if payload['operation'] == 'lease':
                self.provider.now += 7  # Grant is issued after the request begins.
            return original(payload)

        self.provider.frequency_request = delayed
        status = self.runtime._fresh()
        lease_request_started = self.provider.now
        self.runtime._acquire(status)
        self.assertEqual(self.runtime._lease['fencingToken'], 1)
        self.assertEqual(self.runtime._lease['deadline'], lease_request_started + runtime_core.LEASE_SECONDS - 2)
        self.assertGreater(self.runtime._lease['deadline'], self.provider.now)

    def test_stale_status_must_not_reuse_an_expired_own_lease(self):
        status = self.runtime._fresh()
        status['lease'] = {'deviceId': DEVICE, 'fencingToken': 50,
                           'expiresAt': stamp(self.provider.now + 10)}
        self.provider.now += 20  # Transport delay or delayed consumer.
        self.runtime._acquire(status)
        self.assertEqual(self.runtime._lease['fencingToken'], 1)

    def test_heartbeat_never_extends_lease_when_response_is_delayed(self):
        self.runtime._lease = {'academicYear': 2026, 'fencingToken': 1, 'deadline': NOW + 40}
        old_deadline = self.runtime._lease['deadline']
        original = self.provider.frequency_request

        def delayed(payload):
            response = original(payload)
            if payload['operation'] == 'heartbeat':
                self.provider.now += 5
            return response

        self.provider.frequency_request = delayed
        self.runtime._heartbeat(self.runtime._epoch)
        self.assertLessEqual(self.runtime._lease['deadline'], old_deadline)

    def test_old_uncommitted_fence_is_superseded_by_a_fresh_read_without_anyone(self):
        payload = collection_payload(preview(), {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A'},
                                     {'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'revision': 0}, 500, DEVICE)
        self.storage.enqueue(payload)
        result = self.runtime.collect()
        self.assertEqual(result['state'], 'ready')
        self.assertIsNone(result['code'])
        # The server was asked for a receipt first; nothing re-signed or resent.
        self.assertTrue(any(p['operation'] == 'receipt' and p['requestId'] == payload['requestId'] for p in self.provider.requests))
        self.assertFalse(any(p['operation'] == 'collect' and p['requestId'] == payload['requestId'] for p in self.provider.requests))
        self.assertEqual(self.source.reads, 1)  # The class was read again from Smecel.
        self.assertEqual(self.storage.queue(), [])
        self.assertTrue(any(e['kind'] == 'superseded' for e in self.runtime.recent_history(20)))

    def test_old_uncommitted_fence_of_a_class_not_read_now_is_kept(self):
        other = collection_payload(preview(), {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A'},
                                   {'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'revision': 0}, 500, DEVICE)
        other.update(sourceClassId='99999', sourceClassLabel='TURMA SINTÉTICA B')  # A class not read in this run.
        self.storage.enqueue(other)
        result = self.runtime.collect()  # Only class A is selected in this run.
        self.assertEqual(result['state'], 'ready')
        self.assertEqual([e['payload']['requestId'] for e in self.storage.queue()], [other['requestId']])
        self.assertFalse(any(e['kind'] == 'superseded' for e in self.runtime.recent_history(20)))

    def test_old_uncommitted_fence_survives_a_failed_re_read(self):
        payload = collection_payload(preview(), {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A'},
                                     {'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'revision': 0}, 500, DEVICE)
        self.storage.enqueue(payload)
        self.source.operational_capture = Mock(side_effect=SessionError('expired'))
        result = self.runtime.collect()
        self.assertEqual(result['state'], 'error')
        # Without a confirmed replacement the previous observation stays protected.
        self.assertEqual([e['payload']['requestId'] for e in self.storage.queue()], [payload['requestId']])
        self.assertFalse(any(e['kind'] == 'superseded' for e in self.runtime.recent_history(20)))

    def test_all_classes_with_a_filtered_smecel_list_is_reported_not_called_complete(self):
        self.source.operational_catalog = lambda storage, year: {
            'selected_class_ids': ['13331'], 'unavailable_class_ids': [], 'all_classes': True,
            'catalog': {'scope': {'year': 2026}, 'filtered': True, 'classes': [{'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A', 'shift': 'matutino'}]}}
        result = self.runtime.collect()
        self.assertEqual(self.source.reads, 1)  # The visible class was still sent.
        self.assertEqual(result['code'], 'SOURCE_LIST_FILTERED')

    def test_settings_conflict_preserves_shared_schedule(self):
        before = copy.deepcopy(self.provider.shared_schedule)
        value = schedule()
        with self.assertRaises(FrequencyError): self.runtime.save_settings(99, value)
        self.assertEqual(self.provider.shared_schedule, before)

    def test_fenced_or_conflicting_run_does_not_stop_the_schedule(self):
        for code in ('lease-fenced', 'revision-conflict'):
            self.runtime._code, self.runtime._state = code, 'error'
            zone = __import__('zoneinfo').ZoneInfo('America/Bahia')
            now = datetime.fromtimestamp(self.provider.now, timezone.utc).astimezone(zone)
            value = schedule()
            rule = next(r for r in value['rules'] if r['weekday'] == (now.weekday() + 1) % 7 and r['shift'] == 'matutino')
            rule.update(enabled=True, times=[now.strftime('%H:%M')])
            self.provider.shared_schedule = value
            self.runtime.collect = Mock()
            self.runtime._minute = None
            self.runtime._fired.clear()
            self.runtime.tick()
            import time
            time.sleep(.02)
            self.assertEqual(self.runtime.collect.call_count, 1, code)
            self.provider.now += 3600

    def test_unlinked_class_in_a_shift_alerts_without_blocking(self):
        self.source.operational_catalog = lambda storage, year: {
            'selected_class_ids': ['13331', '99'], 'unavailable_class_ids': [], 'all_classes': True,
            'catalog': {'scope': {'year': 2026}, 'classes': [{'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A', 'shift': 'matutino'},
                                    {'class_id': '99', 'year': 2026, 'name': 'AEE SEM LIGACAO', 'shift': 'vespertino'}]}}
        result = self.runtime.collect({'vespertino'})  # No linked class in this shift.
        self.assertEqual(result['code'], 'CLASS_RECONCILIATION_REQUIRED')
        self.assertEqual(self.source.reads, 0)
        result = self.runtime.collect({'matutino'})  # The next slot still collects.
        self.assertEqual(self.source.reads, 1)

    def test_shift_without_classes_is_a_quiet_wait(self):
        result = self.runtime.collect({'vespertino'})  # The synthetic class is matutino.
        self.assertEqual((result['code'], result['state']), ('NO_CLASSES_IN_SHIFT', 'reserve'))
        self.assertFalse(any(e['kind'] == 'failure' for e in self.runtime.recent_history(20)))

    def test_connection_blip_reaches_history_only_if_it_lasts(self):
        failures = lambda: [e for e in self.runtime.recent_history(20) if e['kind'] == 'failure']
        self.runtime._error(FrequencyError('ACCESS_UNAVAILABLE'))
        self.provider.now += 300
        self.runtime._error(FrequencyError('ACCESS_UNAVAILABLE'))
        self.assertEqual(failures(), [])  # Healed by the next 30 s check: nothing to show.
        self.provider.now += 301
        self.runtime._error(FrequencyError('ACCESS_UNAVAILABLE'))
        self.runtime._error(FrequencyError('ACCESS_UNAVAILABLE'))
        self.assertEqual([e['code'] for e in failures()], ['ACCESS_UNAVAILABLE'])
        self.runtime._state = 'collecting'  # A run cut short is always explained at once.
        self.runtime._error(FrequencyError('unavailable'))
        self.assertEqual([e['code'] for e in failures()], ['unavailable', 'ACCESS_UNAVAILABLE'])

    def test_paused_run_gets_a_closing_fact(self):
        self.source.on_capture = lambda: self.runtime.local_pause(True)
        self.runtime.collect()
        kinds = [e['kind'] for e in self.runtime.recent_history(20)]
        self.assertIn('collection-started', kinds)
        self.assertIn('collection-stopped', kinds)

    def test_expired_source_login_does_not_loop_or_launch(self):
        self.source.operational_catalog = Mock(side_effect=SessionError('expired'))
        result = self.runtime.collect()
        self.assertEqual(result['state'], 'login-required')
        self.source.operational_catalog.assert_called_once()
        self.assertEqual(self.source.reads, 0)
        self.runtime.collect()
        self.source.operational_catalog.assert_called_once()

    def test_failed_diary_read_is_reported_as_read_failure_and_retried(self):
        self.storage.save_credential('operador@example.invalid', 'SYNTHETIC_ONLY')
        self.source.operational_capture = Mock(side_effect=SessionError('A turma não passou pela revalidação'))
        result = self.runtime.collect()
        self.assertEqual(result['code'], 'SOURCE_READ_FAILED')
        self.assertEqual(result['state'], 'error')
        self.assertFalse(self.runtime._source_blocked)

    def several_classes(self, count, failing):
        """A school with `count` synthetic classes; the diaries in `failing` cannot be read."""
        names = [f'TURMA SINTÉTICA {chr(65 + i)}' for i in range(count)]
        request = self.provider.frequency_request
        def with_classes(payload):
            value = request(payload)
            if payload['operation'] == 'status':
                revision = value['classes'][0]['revision']
                value['classes'] = [{'classId': 10 + i, 'sourceClassLabel': name, 'shift': 'matutino', 'revision': revision}
                                    for i, name in enumerate(names)]
            return value
        self.provider.frequency_request = with_classes
        # Like the real session: a failed diary drops its class list until the list is read again.
        session = {'listed': False, 'catalogs': 0}
        self.session = session
        def catalog(storage, year):
            session['listed'] = True
            session['catalogs'] += 1
            return {'selected_class_ids': [str(13331 + i) for i in range(count)], 'unavailable_class_ids': [],
                    'catalog': {'scope': {'year': 2026}, 'classes': [{'class_id': str(13331 + i), 'year': 2026, 'name': name, 'shift': 'matutino'} for i, name in enumerate(names)]}}
        self.source.operational_catalog = catalog
        def capture(class_id):
            self.source.reads += 1
            if not session['listed']: raise SessionError('Carregue as turmas novamente', 'session-reset')
            name = names[int(class_id) - 13331]
            if name in failing:
                session['listed'] = False
                raise SessionError('O Smecel demorou', 'smecel-timeout')
            view = preview()
            view['snapshot']['class_id'] = class_id
            for student in view['snapshot']['students']: student['original_class'] = name
            return view
        self.source.operational_capture = capture
        return names

    def sent_classes(self):
        return [p['classId'] for p in self.provider.requests if p['operation'] == 'collect']

    def test_one_unreadable_diary_does_not_hold_back_the_other_classes(self):
        names = self.several_classes(3, failing={'TURMA SINTÉTICA B'})
        result = self.runtime.collect()
        self.assertEqual(self.sent_classes(), [10, 12])
        history = list(reversed(self.runtime.recent_history(50)))
        failed = [e for e in history if e['kind'] == 'class-failed']
        self.assertEqual([(e['label'], e['code']) for e in failed], [(names[1], 'SOURCE_READ_FAILED')])
        # The run ends normally, as partial: the window shows the problem, no extra failure line.
        finished = next(e for e in history if e['kind'] == 'collection-finished')
        self.assertEqual(finished['code'], 'SOURCE_READ_FAILED')
        self.assertFalse(any(e['kind'] == 'failure' for e in history))
        self.assertEqual((result['state'], result['code']), ('error', 'SOURCE_READ_FAILED'))
        self.assertFalse(self.runtime._source_blocked)
        # A later run reads every class again and, all read, clears the notice.
        self.several_classes(3, failing=set())
        self.provider.now += 24 * 3600  # Whole diaries again (this fake server knows no short message).
        self.assertEqual(self.runtime.collect()['state'], 'ready')

    def test_two_unreadable_diaries_in_a_row_stop_the_run_as_before(self):
        names = self.several_classes(4, failing={'TURMA SINTÉTICA B', 'TURMA SINTÉTICA C'})
        result = self.runtime.collect()
        self.assertEqual(self.sent_classes(), [10])
        self.assertEqual(self.source.reads, 3)  # D is not even tried: the Smecel looks down.
        history = list(reversed(self.runtime.recent_history(50)))
        self.assertEqual([e['label'] for e in history if e['kind'] == 'class-failed'], [names[1], names[2]])
        stop = next(e for e in history if e['kind'] == 'failure')
        self.assertEqual((stop['code'], stop['reason'], stop['label']), ('SOURCE_READ_FAILED', 'two-in-a-row', f'{names[1]}, {names[2]}'))
        self.assertFalse(any(e['kind'] == 'collection-finished' for e in history))
        self.assertEqual((result['state'], result['code']), ('error', 'SOURCE_READ_FAILED'))

    def test_after_a_failed_diary_the_list_is_read_again_and_the_run_goes_on(self):
        # 05/11/2026: the session lost its class list with the failed diary, the next class failed
        # in 2 s and every run stopped there. Each failure now says what happened.
        names = self.several_classes(4, failing={'TURMA SINTÉTICA B'})
        self.runtime.collect()
        self.assertEqual(self.sent_classes(), [10, 12, 13])
        self.assertEqual(self.session['catalogs'], 3)  # The start of the run, after B, after B's second read.
        history = list(reversed(self.runtime.recent_history(50)))
        failed = [e for e in history if e['kind'] == 'class-failed']
        self.assertEqual([(e['label'], e['reason']) for e in failed], [(names[1], 'smecel-timeout')])
        self.assertIn('readMs', failed[0])
        self.assertFalse(any(e['kind'] == 'failure' for e in history))
        self.assertTrue(any(e['kind'] == 'incidents-sent' for e in history))

    def test_a_list_that_cannot_be_read_again_stops_the_run_and_says_so(self):
        names = self.several_classes(3, failing={'TURMA SINTÉTICA B'})
        first = self.source.operational_catalog
        calls = []
        def catalog(storage, year):
            calls.append(1)
            if len(calls) > 1: raise SessionError('SOURCE_READ_FAILED', 'smecel-timeout')
            return first(storage, year)
        self.source.operational_catalog = catalog
        self.runtime.collect()
        self.assertEqual(self.sent_classes(), [10])
        stop = next(e for e in self.runtime.recent_history(50) if e['kind'] == 'failure')
        self.assertEqual((stop['reason'], stop['label']), ('list-reload-failed', names[1]))

    def test_a_slow_diary_is_read_again_at_the_end_of_the_run(self):
        # 10/11/2026: one class a run waited 30 s for the Smecel, a different one each time.
        slow = {'TURMA SINTÉTICA A'}
        self.several_classes(3, failing=slow)
        capture = self.source.operational_capture
        def slow_once(class_id):
            try: return capture(class_id)
            except SessionError:
                slow.clear()  # The Smecel answers the second time.
                raise
        self.source.operational_capture = slow_once
        result = self.runtime.collect()
        self.assertEqual(self.sent_classes(), [11, 12, 10])
        history = self.runtime.recent_history(50)
        self.assertFalse(any(e['kind'] in {'class-failed', 'failure'} for e in history))
        self.assertIsNone(next(e for e in history if e['kind'] == 'collection-finished').get('code'))
        self.assertEqual(result['state'], 'ready')

    def test_a_page_that_changed_is_not_read_again(self):
        names = self.several_classes(3, failing=set())
        capture = self.source.operational_capture
        def changed(class_id):
            if class_id == '13332':
                self.source.reads += 1
                raise SessionError('Página mudou', 'page-changed')
            return capture(class_id)
        self.source.operational_capture = changed
        self.runtime.collect()
        self.assertEqual(self.source.reads, 3)
        self.assertEqual([e['label'] for e in self.runtime.recent_history(50) if e['kind'] == 'class-failed'], [names[1]])

    def test_an_ecossistema_blip_in_the_middle_of_the_run_is_asked_again(self):
        # 10/11/2026 13:19: one unanswered status before the 8C stopped the whole run.
        self.several_classes(3, failing=set())
        waits = []
        self.runtime._stop.wait = lambda seconds: waits.append(seconds) or False
        request, blips = self.provider.frequency_request, {'status': 0, 'receipt': 0}
        def flaky(payload):
            operation = payload['operation']
            if operation in blips and blips[operation] == 0 and (operation == 'receipt' or self.provider.fence == 2):
                blips[operation] += 1
                raise FrequencyError('unavailable')
            return request(payload)
        self.provider.frequency_request = flaky
        self.provider.fail_after_commit = True  # The first send needs its receipt, unanswered once.
        result = self.runtime.collect()
        self.assertEqual(blips, {'status': 1, 'receipt': 1})
        self.assertEqual(self.sent_classes(), [10, 11, 12])
        self.assertEqual(len(set(self.sent_classes())), 3)
        self.assertFalse(any(e['kind'] == 'failure' for e in self.runtime.recent_history(50)))
        self.assertEqual(result['state'], 'ready')
        self.assertTrue(waits)

    def test_a_lasting_outage_still_stops_the_run(self):
        self.several_classes(3, failing=set())
        self.runtime._stop.wait = lambda seconds: False
        request = self.provider.frequency_request
        def down(payload):
            if payload['operation'] == 'status' and self.provider.fence >= 1: raise FrequencyError('unavailable')
            return request(payload)
        self.provider.frequency_request = down
        self.runtime.collect()
        self.assertEqual(self.sent_classes(), [])
        history = self.runtime.recent_history(50)
        self.assertEqual([e['code'] for e in history if e['kind'] == 'failure'], ['unavailable'])
        self.assertFalse(any(e['kind'] == 'collection-finished' for e in history))

    def test_unreadable_diaries_apart_are_each_skipped(self):
        self.several_classes(5, failing={'TURMA SINTÉTICA B', 'TURMA SINTÉTICA D'})
        self.runtime.collect()
        self.assertEqual(self.sent_classes(), [10, 12, 14])
        self.assertEqual(sum(e['kind'] == 'class-failed' for e in self.runtime.recent_history(50)), 2)

    def test_status_reports_how_many_classes_are_saved(self):
        self.source.saved_class_count = Mock(return_value=15)
        self.assertEqual(self.runtime.public_status()['selectedClasses'], 15)
        self.source.saved_class_count = Mock(side_effect=OSError())
        self.assertIsNone(self.runtime.public_status()['selectedClasses'])

    def test_pause_arriving_during_capture_blocks_before_enqueue_or_post(self):
        self.source.on_capture = lambda: setattr(self.provider, 'paused', True)
        result = self.runtime.collect()
        self.assertEqual(result['state'], 'paused')
        self.assertFalse(any(p['operation'] == 'collect' for p in self.provider.requests))
        self.assertEqual(self.storage.queue(), [])

    def test_queue_dpapi_failure_never_reports_collection_success(self):
        self.storage.enable()
        self.storage._crypto.protect = Mock(side_effect=StorageError())
        result = self.runtime.collect()
        self.assertEqual(result['state'], 'error')
        self.assertIsNone(result['lastReceipt'])
        self.assertFalse(any(p['operation'] == 'collect' for p in self.provider.requests))

    def test_lesson_days_from_a_real_shaped_diary(self):
        # Owner decision 20/10/2026, end to end inside the collector: real-shaped HTML -> parser ->
        # payload. Every lesson position goes with its day; days off and blanks never count.
        from test_manual_session import raw_fixture
        from coletor.manual_session import captured_preview, source_url
        html = raw_fixture()
        def put(day, lesson, content):
            nonlocal html
            target = f'data-day="{day}" data-lesson="{lesson}"></div>'
            self.assertIn(target, html)
            html = html.replace(target, f'data-day="{day}" data-lesson="{lesson}">{content}</div>', 1)
        point, red = '•', '<strong><span class="ls-color-danger">X</span></strong>'
        # A blue X with its legend replaces the fixture's first original red X (before any injection).
        html = html.replace(red, '<strong><span class="ls-color-info">X</span></strong>', 1)
        for lesson in (1, 2, 4, 5): put(2, lesson, point)          # 02/02: five lessons...
        put(2, 3, red)                                             # ...one of them an absence
        for lesson in range(1, 7): put(3, lesson, '<span class="ls-ico-calendar"></span>')  # 03/02: day off
        put(4, 1, point); put(4, 2, '?')                           # 04/02: a lesson and an unknown mark
        put(5, 3, '?')                                             # 05/02: nothing but an unknown mark
        html = html.replace('X = falta não justificada; ', 'X = falta não justificada; '
                            '<span class="ls-color-info"><strong>X</strong></span> = falta com motivo informado (não abona); ', 1)
        result = captured_preview({'url': source_url('13331', 2026), 'password_form': False, 'html': html},
                                  '13331', 2026)
        label = result['snapshot']['students'][0]['original_class']
        payload = collection_payload(result, {'class_id': '13331', 'year': 2026, 'name': label},
                                     {'classId': 10, 'sourceClassLabel': label, 'revision': 0}, 1, DEVICE)
        first = sorted({c['recordKey'] for c in payload['coverage']} | {r['recordKey'] for r in payload['records']})
        key = payload['records'][0]['recordKey']
        days = {c['date']: c for c in payload['coverage'] if c['recordKey'] == key}
        self.assertEqual((days['2026-02-02']['slots'], days['2026-02-02']['complete']), ([1, 2, 3, 4, 5], True))
        self.assertNotIn('2026-02-03', days)                       # the calendar icon is never a lesson
        self.assertEqual((days['2026-02-04']['slots'], days['2026-02-04']['complete']), ([1, 2], False))
        # A day the Coletor cannot read is sent as present and incomplete, never left out: a day
        # missing from the reading tells the Ecossistema to remove the absences it held for it.
        self.assertEqual((days['2026-02-05']['slots'], days['2026-02-05']['complete']), ([3], False))
        marks = {(m['recordKey'], m['date'], m['slot']): m['mark'] for m in payload['marks']}
        self.assertEqual(marks[(key, '2026-02-02', 3)], 'X')
        self.assertEqual(sorted(marks.values()), ['J', 'X', 'X'])  # the blue X goes as justified
        # The server rejects a mark outside its day's lessons: none may exist.
        lessons = {(c['recordKey'], c['date']): set(c['slots']) for c in payload['coverage']}
        self.assertTrue(all(slot in lessons[(k, d)] for (k, d, slot) in marks))
        self.assertTrue(first)

    def test_an_unknown_smecel_mark_is_logged_once_with_what_it_is(self):
        # Owner request 20/10/2026: one log entry per unknown mark, naming it, never repeated.
        from test_manual_session import raw_fixture
        from coletor.manual_session import captured_preview, source_url
        html = raw_fixture().replace('<strong><span class="ls-color-danger">X</span></strong>',
                                     '<strong><span class="ls-color-danger">?</span></strong>', 1)
        preview = captured_preview({'url': source_url('13331', 2026), 'password_form': False, 'html': html},
                                   '13331', 2026)
        self.assertIn('? [ls-color-danger]', {r['source_symbol'] for r in preview['snapshot']['records'] if r['state'] == 'unknown'})
        self.runtime._note_unknown_marks(preview, '6A 2026 - MATUTINO')
        self.runtime._note_unknown_marks(preview, '7B 2026 - MATUTINO')   # same mark elsewhere: not again
        logged = [e for e in self.runtime._history.recent(100) if e['kind'] == 'unknown-mark']
        self.assertEqual([(e['code'], e['label']) for e in logged], [('? [ls-color-danger]', '6A 2026 - MATUTINO')])
        other = {'snapshot': {'records': [{'state': 'unknown', 'source_symbol': '[ls-ico-star]'},
                                          {'state': 'absent', 'source_symbol': 'X'}]}}
        self.runtime._note_unknown_marks(other, '8C 2026 - VESPERTINO')
        self.runtime._note_unknown_marks({'snapshot': {'records': []}}, '9A 2026 - VESPERTINO')
        logged = [e['code'] for e in self.runtime._history.recent(100) if e['kind'] == 'unknown-mark']
        self.assertEqual(sorted(logged), ['? [ls-color-danger]', '[ls-ico-star]'])

    def test_unknown_symbols_keep_known_sparse_marks_without_completeness(self):
        from test_manual_session import raw_fixture
        from coletor.manual_session import captured_preview, source_url
        html = raw_fixture().replace('ls-color-danger">X', 'ls-color-danger">?', 1)
        payload = {'url': source_url('13331', 2026), 'password_form': False, 'html': html}
        result = captured_preview(payload, '13331', 2026)
        self.assertTrue(any(i['code'] == 'SOURCE_SYMBOL_UNKNOWN' for i in result['snapshot']['issues']))
        self.assertTrue(any(r['state'] == 'absent' for r in result['snapshot']['records']))
        self.assertFalse(result['capture']['roster_complete_verified'])

    def test_a_grid_that_cannot_be_read_whole_fails_the_class_and_drops_no_day(self):
        # 17/11/2026: the parser skips a cell without its six positions. Tolerated in a collection,
        # that day went missing from the reading, and the Ecossistema removes the absences it held
        # for a day the diary no longer has. The class fails this run instead.
        import re
        from test_manual_session import raw_fixture
        from coletor.manual_session import captured_preview, source_url
        html, removed = re.subn(r'<div[^>]*data-day="2" data-lesson="6"[^>]*></div>', '', raw_fixture(), count=1)
        self.assertEqual(removed, 1)
        payload = {'url': source_url('13331', 2026), 'password_form': False, 'html': html}
        with self.assertRaises(SessionError) as refused:
            captured_preview(payload, '13331', 2026)
        self.assertEqual(refused.exception.reason, 'diary-structure')

    def test_clock_rollback_does_not_freeze_scheduler(self):
        self.runtime._last_tick = NOW + 3600
        self.provider.now = NOW
        self.runtime.tick = Mock()

        class OneCycle:
            def __init__(self): self.calls = 0
            def wait(self, _seconds):
                self.calls += 1
                return self.calls > 1
            def set(self): self.calls = 100

        self.runtime._stop = OneCycle()
        self.runtime._loop()
        self.runtime.tick.assert_called_once()
        self.assertEqual(self.runtime._last_tick, NOW)

    def test_quiet_away_from_the_agenda(self):
        # Issue #1426, 6B: away from the agenda the 30 s check waits for the 15 min refresh.
        agenda = schedule()
        weekday = (datetime.fromtimestamp(NOW, ZoneInfo('America/Bahia')).weekday() + 1) % 7
        wall = datetime.fromtimestamp(NOW + 3 * 3600, ZoneInfo('America/Bahia')).strftime('%H:%M')
        rule = next(r for r in agenda['rules'] if r['weekday'] == weekday and r['shift'] == 'matutino')
        rule.update(enabled=True, times=[wall])
        self.runtime._status = {'academicYear': 2026, 'settings': {'paused': False, 'schedule': agenda, 'reportSchedule': None}}
        self.runtime._status_at = NOW
        self.assertTrue(self.runtime._quiet(NOW + 60))
        # The refresh is due: one check, however far the agenda is.
        self.assertFalse(self.runtime._quiet(NOW + agenda_rules.QUIET_REFRESH_SECONDS))
        # Ten minutes before a time, and five after it, every 30 s again.
        self.runtime._status_at = NOW + 3 * 3600 - 700
        self.assertTrue(self.runtime._quiet(NOW + 3 * 3600 - 610))
        self.assertFalse(self.runtime._quiet(NOW + 3 * 3600 - 590))
        self.assertFalse(self.runtime._quiet(NOW + 3 * 3600 + 290))
        # A report time counts as much as a collection time.
        report = {'timezone': 'America/Bahia', 'enabled': True, 'every': 30, 'from': wall, 'to': wall, 'weekdays': [weekday]}
        self.assertTrue(agenda_rules.agenda_near(None, report, NOW + 3 * 3600 - 60))
        self.assertFalse(agenda_rules.agenda_near(None, report, NOW))
        # Something waiting (a slot that found a run going on) never waits for the refresh.
        self.runtime._status_at = NOW
        self.runtime._pending_slots = {('2026-01-01', 'matutino', wall)}
        self.assertFalse(self.runtime._quiet(NOW + 60))
        self.runtime._pending_slots = set()
        # No answer yet: check at once.
        self.runtime._status = None
        self.assertFalse(self.runtime._quiet(NOW + 60))

    def test_heterogeneous_editor_fixture_preserves_scheduled_shift_scope(self):
        value = json.loads((Path(__file__).resolve().parents[1] / 'fixtures/agenda-heterogeneous.json').read_text())
        self.provider.shared_schedule = validate_schedule(value)
        self.runtime.collect = Mock()
        for instant, expected in [('2026-10-19T10:55:00+00:00', {'matutino'}),
                                  ('2026-10-19T15:15:00+00:00', {'matutino'}),
                                  ('2026-10-19T17:10:00+00:00', {'vespertino'}),
                                  ('2026-10-19T21:30:00+00:00', {'vespertino'}),
                                  ('2026-10-20T10:03:00+00:00', {'matutino'})]:
            with self.subTest(instant=instant):
                self.provider.now = datetime.fromisoformat(instant).timestamp()
                self.runtime.collect.reset_mock()
                self.runtime.tick()
                deadline = time.monotonic() + 2
                while self.runtime._operation.locked() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.runtime.collect.assert_called_once_with(expected, _claimed=True)

    def test_schedule_tick_consumes_only_current_minute_no_replay(self):
        now = datetime.fromtimestamp(NOW, timezone.utc).astimezone(__import__('zoneinfo').ZoneInfo('America/Bahia'))
        value = schedule()
        rule = next(r for r in value['rules'] if r['weekday'] == (now.weekday() + 1) % 7 and r['shift'] == 'matutino')
        rule.update(enabled=True, times=[now.strftime('%H:%M')])
        self.provider.shared_schedule = value
        self.runtime.collect = Mock()
        self.runtime.tick()
        import time
        time.sleep(.02)
        self.runtime.tick()
        self.assertEqual(self.runtime.collect.call_count, 1)
        self.assertFalse(self.runtime._operation.locked())
        self.provider.now += 120
        self.runtime.tick()
        self.assertEqual(self.runtime.collect.call_count, 1)

    def test_the_agenda_starts_nothing_after_the_last_school_day_and_the_button_still_collects(self):
        # Owner decision 19/12/2026: the agenda had no end, and the collection went on 42 times a day
        # after the last school day (15/12/2026). The Ecossistema tells it from the calendar marked in it.
        now = datetime.fromtimestamp(NOW, timezone.utc).astimezone(__import__('zoneinfo').ZoneInfo('America/Bahia'))
        value = schedule()
        for rule in value['rules']:
            if rule['weekday'] == (now.weekday() + 1) % 7: rule.update(enabled=True, times=[now.strftime('%H:%M')])
        self.provider.shared_schedule = value
        self.provider.reading = 'button'
        # The button: a collection by hand goes as on any day.
        self.assertEqual(self.runtime.collect()['state'], 'ready')
        self.assertTrue(any(r['operation'] == 'collect' for r in self.provider.requests))
        self.assertIs(self.runtime.public_status()['yearOver'], True)
        self.assertEqual(self.runtime.public_status()['settings']['schedule'], value)  # Still there to edit.
        manual = self.runtime.collect
        self.runtime.collect = Mock()
        self.runtime.tick()
        self.assertEqual(self.runtime.collect.call_count, 0)
        self.assertFalse(self.runtime._operation.locked())
        # No frequency time is near any more: this computer asks the Ecossistema at the quiet pace.
        self.assertTrue(self.runtime._quiet(self.provider.now))
        # Another calendar, or the next year: the agenda runs again.
        self.provider.reading = 'agenda'
        self.runtime.tick()
        import time
        time.sleep(.02)
        self.assertEqual(self.runtime.collect.call_count, 1)
        self.runtime.collect = manual
        self.assertIs(self.runtime.public_status()['yearOver'], False)

    def test_what_the_ecossistema_says_to_read_of_each_year(self):
        frequency = schedule()
        report = {'timezone': 'America/Bahia', 'enabled': True, 'every': 30, 'from': '08:00', 'to': '09:00', 'weekdays': [1]}
        def said(year, reading, **years):
            lines = [{'academicYear': int(name[1:]), 'report': line[0], 'reading': line[1]} for name, line in years.items()]
            return {'academicYear': year, 'reading': reading, 'years': lines,
                    'settings': {'paused': False, 'schedule': frequency, 'reportSchedule': report}}
        def read(status): return agenda_rules.work_year(status), agenda_rules.report_years(status), agenda_rules.agendas(status)
        # The school year of 2026, and the days after it: the frequency stops, the list goes on.
        self.assertEqual(read(said(2026, 'agenda', y2026=(True, 'agenda'))), (2026, [2026], (frequency, report)))
        self.assertEqual(read(said(2026, 'button', y2026=(True, 'button'))), (2026, [2026], (None, report)))
        # 2027 created still in December: both lists. In January, only the new year's.
        self.assertEqual(read(said(2026, 'button', y2027=(True, 'closed'), y2026=(True, 'button'))), (2026, [2026, 2027], (None, report)))
        self.assertEqual(read(said(2026, 'button', y2026=(False, 'button'), y2027=(True, 'closed'))), (2026, [2027], (None, report)))
        # January without the next year: nothing is read by any agenda.
        self.assertEqual(read(said(2026, 'button', y2026=(False, 'button'))), (2026, [], (None, None)))
        # Its first school day: it is the year to work in, whichever was asked.
        self.assertEqual(agenda_rules.work_year(said(2026, 'button', y2026=(False, 'button'), y2027=(True, 'agenda'))), 2027)
        self.assertEqual(read(said(2027, 'agenda', y2026=(False, 'button'), y2027=(True, 'agenda'))), (2027, [2027], (frequency, report)))
        # An Ecossistema from before the years: its own, as always.
        before = {'academicYear': 2026, 'settings': {'paused': False, 'schedule': frequency, 'reportSchedule': report}}
        self.assertEqual(read(before), (2026, [2026], (frequency, report)))
        self.assertEqual(read({**before, 'settings': {**before['settings'], 'paused': True}}), (2026, [], (frequency, None)))

    def test_a_status_that_does_not_say_how_a_year_is_read_is_no_status(self):
        for change in ({'reading': 'sometimes'}, {'years': None}, {'years': [{'academicYear': 2026, 'report': True}]},
                       {'years': [{'academicYear': '2026', 'report': True, 'reading': 'agenda'}]},
                       {'years': [{'academicYear': 2026, 'report': 1, 'reading': 'agenda'}]}):
            with self.subTest(change), patch.object(Provider, 'frequency_request', autospec=True,
                    side_effect=lambda provider, payload, answer=Provider.frequency_request: {**answer(provider, payload), **change}):
                with self.assertRaises(FrequencyError): self.runtime._fresh()

    def test_slot_reached_during_a_long_collection_runs_once_right_after(self):
        zone = __import__('zoneinfo').ZoneInfo('America/Bahia')
        now = datetime.fromtimestamp(NOW, timezone.utc).astimezone(zone)
        later = datetime.fromtimestamp(NOW + 900, timezone.utc).astimezone(zone)
        value = schedule()
        for r in value['rules']: r.update(enabled=False, times=[], recheck=None)
        rule = next(r for r in value['rules'] if r['weekday'] == (now.weekday() + 1) % 7 and r['shift'] == 'matutino')
        rule.update(enabled=True, times=sorted({now.strftime('%H:%M'), later.strftime('%H:%M')}))
        self.provider.shared_schedule = value
        self.runtime.collect = Mock()
        self.runtime.tick()  # First slot: learns the agenda and starts.
        import time
        time.sleep(.02)
        self.assertEqual(self.runtime.collect.call_count, 1)
        self.provider.now += 900
        self.runtime._operation.acquire()  # The first collection is still running.
        self.runtime.tick()
        self.assertEqual(self.runtime.collect.call_count, 1)  # Never in parallel.
        self.runtime._operation.release()
        self.provider.now += 120  # It ends two minutes later: one coalesced run.
        self.runtime.tick()
        time.sleep(.02)
        self.assertEqual(self.runtime.collect.call_count, 2)
        self.provider.now += 60
        self.runtime.tick()
        time.sleep(.02)
        self.assertEqual(self.runtime.collect.call_count, 2)
        self.assertTrue(any(e['kind'] == 'late-start' for e in self.runtime.recent_history(20)))

    def test_delayed_slot_removed_from_the_agenda_meanwhile_is_cancelled(self):
        zone = __import__('zoneinfo').ZoneInfo('America/Bahia')
        now = datetime.fromtimestamp(NOW, timezone.utc).astimezone(zone)
        later = datetime.fromtimestamp(NOW + 900, timezone.utc).astimezone(zone)
        value = schedule()
        for r in value['rules']: r.update(enabled=False, times=[], recheck=None)
        rule = next(r for r in value['rules'] if r['weekday'] == (now.weekday() + 1) % 7 and r['shift'] == 'matutino')
        rule.update(enabled=True, times=sorted({now.strftime('%H:%M'), later.strftime('%H:%M')}))
        self.provider.shared_schedule = value
        self.runtime.collect = Mock()
        self.runtime.tick()
        import time
        time.sleep(.02)
        self.provider.now += 900
        self.runtime._operation.acquire()
        self.runtime.tick()  # The second slot arrives while busy.
        self.runtime._operation.release()
        rule['times'] = [now.strftime('%H:%M')]  # The school removes it meanwhile.
        self.provider.shared_schedule = copy.deepcopy(value)
        self.provider.now += 120
        self.runtime.tick()
        time.sleep(.02)
        self.assertEqual(self.runtime.collect.call_count, 1)
        self.assertTrue(any(e['kind'] == 'late-cancelled' for e in self.runtime.recent_history(20)))

    def test_same_name_twice_keeps_each_card_key_when_the_page_swaps_them(self):
        # 21/10/2026: one student with two enrolments in 7A/8A; the Smecel swapped the two cards
        # between captures and every collection moved all their days from one key to the other.
        source = {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A'}
        central = {'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'revision': 0}
        old = [('2026-03-02', 'planned_unknown'), ('2026-05-20', 'absent')]   # first enrolment
        new = [('2026-06-22', 'absent'), ('2026-10-20', 'excused_absent')]  # current one
        def capture(first, second):
            value = preview()
            value['snapshot']['students'] = [
                {'source_student_ref': ref, 'display_name': 'ALUNO REPETIDO', 'original_class': 'TURMA SINTÉTICA A'}
                for ref in ('row:1', 'row:2')]
            value['snapshot']['records'] = [
                {'source_student_ref': ref, 'date': date, 'lesson': 1, 'state': state}
                for ref, days in (('row:1', first), ('row:2', second)) for date, state in days]
            # Only the ordinal differs between the two cards: an outside-enrolment position is ignored.
            value['snapshot']['records'].append({'source_student_ref': 'row:1', 'date': '2026-01-05',
                                                 'lesson': 1, 'state': 'outside_enrollment'})
            return collection_payload(value, source, central, 1, DEVICE)
        days = lambda payload: {c['date']: c['recordKey'] for c in payload['coverage']}
        before, after = capture(old, new), capture(new, old)
        self.assertEqual(days(before), days(after))
        self.assertNotEqual(days(before)['2026-03-02'], days(before)['2026-06-22'])
        # 19/12/2026: the cards and their marks went in the page's order, so the same diary was
        # another content at every swap and the class went whole again (the 7A, at every other run).
        self.assertEqual(content_hash(before), content_hash(after))
        self.assertEqual(len(before['marks']), 2)

    def test_preview_or_different_header_cannot_be_promoted(self):
        value = preview(); value['mode'] = 'demo'
        source = {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A'}
        central = {'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'revision': 0}
        with self.assertRaises(FrequencyError): collection_payload(value, source, central, 1, DEVICE)

    def test_source_refs_are_stable_across_reobservation_but_not_identity_authority(self):
        first = preview()
        second = copy.deepcopy(first)
        second['capture']['captured_at'] = stamp(NOW + 60)
        source = {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A'}
        central = {'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'revision': 0}
        one = collection_payload(first, source, central, 1, DEVICE)
        two = collection_payload(second, source, central, 2, DEVICE)
        self.assertEqual(one['records'], two['records'])
        self.assertEqual(one['marks'], two['marks'])
        self.assertNotEqual(one['sourceVersion'], two['sourceVersion'])
        self.assertNotIn('ALUNO', one['records'][0]['recordKey'])
        changed = copy.deepcopy(first)
        changed['snapshot']['students'][0]['display_name'] = 'OUTRO ALUNO SINTÉTICO'
        self.assertNotEqual(one['records'][0]['recordKey'], collection_payload(changed, source, central, 1, DEVICE)['records'][0]['recordKey'])
        value = preview(); value['snapshot']['students'][0]['original_class'] = 'OUTRA TURMA'
        with self.assertRaises(FrequencyError): collection_payload(value, source, central, 1, DEVICE)

    def test_a_run_stays_collecting_after_each_class_lease_for_the_progress_bar(self):
        # 21/10/2026: each class renews the lease and that set 'ready', so the window hid its
        # progress bar for the whole run and the heartbeat reported 'ready'.
        seen = []
        def during_capture():
            seen.append(self.runtime.public_status())
            self.runtime._heartbeat(self.runtime._epoch)
        self.source.on_capture = during_capture
        self.assertEqual(self.runtime.collect()['state'], 'ready')
        self.assertEqual(seen[0]['state'], 'collecting')
        # One class, then the weekly grid (due at the first run) and the incidents (owner request 29/10/2026).
        self.assertEqual(seen[0]['progress']['total'], 3)
        self.assertTrue(seen[0]['progress']['classLabel'])
        beat = next(r for r in self.provider.requests if r['operation'] == 'heartbeat')
        self.assertEqual(beat['status'], 'collecting')

    def test_incidents_go_with_the_student_class_linked_in_the_centro(self):
        # Owner decision 29/10/2026: the year's Smecel incidents, after the classes, in the same run.
        incident = {'sourceIncidentId': '9001', 'kind': 'ADVERTÊNCIA', 'date': '2026-02-23',
                    'sourceClassLabel': 'TURMA SINTÉTICA A', 'leave': None, 'description': 'Descrição sintética.'}
        self.source.operational_incidents = lambda year: {'complete': False, 'students': [
            {'sourceStudentId': '101', 'name': 'ALUNO SINTÉTICO', 'classLabels': ['MULTIFUNCIONAL', 'TURMA SINTÉTICA A'],
             'incidents': [incident]},
            {'sourceStudentId': '102', 'name': 'ALUNO FORA DO CENTRO', 'classLabels': ['MULTIFUNCIONAL'],
             'incidents': [dict(incident, sourceIncidentId='9002')]}]}
        self.assertEqual(self.runtime.collect()['state'], 'ready')
        sent = [r for r in self.provider.requests if r['operation'] == 'incident-collect']
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['academicYear'], 2026)
        self.assertFalse(sent[0]['complete'])
        self.assertEqual([(s['classId'], s['sourceClassLabel']) for s in sent[0]['students']],
                         [(10, 'TURMA SINTÉTICA A'), (None, None)])
        history = self.runtime.recent_history(50)
        self.assertEqual([e.get('code') for e in history if e['kind'] == 'incidents-sent'], ['INCIDENTS_PARTIAL'])
        self.assertFalse(any(e['kind'] == 'failure' for e in history))

    def test_incidents_to_fix_in_the_smecel_are_named_in_the_history(self):
        # Owner decision 05/11/2026: the student, the class, the number and the reason; never the text.
        incident = {'sourceIncidentId': '9001', 'kind': 'SUSPENSÃO', 'date': '2026-09-14',
                    'sourceClassLabel': 'TURMA SINTÉTICA A', 'leave': {'from': '2026-09-14', 'to': None, 'days': 1},
                    'description': 'Descrição sintética.'}
        notice = {'name': 'ALUNO SINTÉTICO', 'classLabel': 'TURMA SINTÉTICA A', 'incident': '9001',
                  'reason': 'data do afastamento em branco no Smecel (aparece como 31/12/1969); enviada sem essa data', 'sent': True}
        self.source.operational_incidents = lambda year: {'complete': True, 'notices': [notice], 'students': [
            {'sourceStudentId': '101', 'name': 'ALUNO SINTÉTICO', 'classLabels': ['TURMA SINTÉTICA A'], 'incidents': [incident]}]}
        self.assertEqual(self.runtime.collect()['state'], 'ready')
        entry = next(e for e in self.runtime.recent_history(50) if e['kind'] == 'incidents-sent')
        self.assertEqual(entry['notices'], [notice])
        self.assertEqual(entry['noticeTotal'], 1)
        self.assertNotIn('code', entry)
        self.assertNotIn('Descrição', json.dumps(entry, ensure_ascii=False))

    def test_the_window_never_asks_the_ecossistema_while_a_run_goes_on(self):
        # 29/10/2026: the window's status every 5 s waited on the run's own transaction and the run's
        # send timed out. During a run the window gets what this computer has.
        seen = []
        def during_capture():
            before = len(self.provider.requests)
            seen.append((self.runtime.refresh()['state'], len(self.provider.requests) - before))
        self.source.on_capture = during_capture
        self.assertEqual(self.runtime.collect()['state'], 'ready')
        self.assertEqual(seen, [('collecting', 0)])
        # Nor a moment after the scheduler (or the run) asked: the same question again.
        before = len(self.provider.requests)
        self.runtime.refresh()
        self.assertEqual(self.provider.requests[before:], [])
        self.runtime.refresh(force=True)  # After a change made here, the answer is always fresh.
        self.provider.now += runtime_core.CHECK_SECONDS
        self.runtime.refresh()
        self.assertEqual([r['operation'] for r in self.provider.requests[before:]], ['status', 'status'])

    def _due_now(self):
        """An agenda whose only time is this very minute, already known to this computer."""
        now = datetime.fromtimestamp(NOW, timezone.utc).astimezone(__import__('zoneinfo').ZoneInfo('America/Bahia'))
        value = schedule()
        rule = next(r for r in value['rules'] if r['weekday'] == (now.weekday() + 1) % 7 and r['shift'] == 'matutino')
        rule.update(enabled=True, times=[now.strftime('%H:%M')])
        self.provider.shared_schedule = self.runtime._last_schedule = value

    def test_a_time_whose_check_got_no_answer_runs_once_the_answer_comes(self):
        # A blip of the network in the time's own minute: the time was lost, with no line anywhere.
        self._due_now()
        answer = self.provider.frequency_request
        def silent(payload): raise FrequencyError('unavailable')
        self.provider.frequency_request = silent
        self.runtime.collect = Mock()
        with self.assertRaises(FrequencyError) as failed: self.runtime.tick()
        self.runtime._error(failed.exception)  # As the scheduler's loop does.
        self.assertEqual(self.runtime.public_status()['state'], 'error')
        self.provider.frequency_request = answer
        self.provider.now += 90  # The minute is over when the Ecossistema answers again.
        self.runtime.tick()
        import time
        time.sleep(.02)
        self.assertEqual(self.runtime.collect.call_count, 1)
        self.assertIn('late-start', [e['kind'] for e in self.runtime.recent_history(20)])
        # And the notice of that one unanswered check does not stay on the window.
        self.assertEqual((self.runtime.public_status()['state'], self.runtime.public_status()['code']), ('reserve', None))
        self.provider.now += 60
        self.runtime.tick()
        time.sleep(.02)
        self.assertEqual(self.runtime.collect.call_count, 1)

    def test_a_browser_that_cannot_be_closed_never_leaves_a_pause_half_done(self):
        self.runtime._acquire(self.runtime._fresh(), force=True)
        def held(): raise SessionError('A sessão foi interrompida, mas a limpeza não terminou.')
        self.source.close = held
        status = self.runtime.local_pause(True)
        self.assertTrue(status['localPaused'])
        self.assertEqual(self.provider.requests[-1]['operation'], 'release')
        self.assertEqual(self.runtime.recent_history(5)[0]['kind'], 'paused')
        self.source.close = lambda: None

    def test_a_heartbeat_that_finds_the_concession_given_back_is_no_internal_failure(self):
        self.runtime._acquire(self.runtime._fresh(), force=True)
        answer = self.provider.frequency_request
        def given_back(payload):
            reply = answer(payload)
            if payload['operation'] == 'status': self.runtime._lease = None  # The run failed meanwhile.
            return reply
        self.provider.frequency_request = given_back
        with self.assertRaises(FrequencyError) as fenced: self.runtime._heartbeat(self.runtime._epoch)
        self.assertEqual(fenced.exception.code, 'lease-fenced')
        self.assertNotIn('heartbeat', [r['operation'] for r in self.provider.requests])

    def test_a_report_another_computer_is_reading_is_no_failure_for_the_fox(self):
        finished = []
        self.runtime._on_finished = finished.append
        self.provider.fail_lease = True
        self.runtime.collect_report()
        self.assertEqual(finished, [False])
        self.assertNotIn('report-failed', [e['kind'] for e in self.runtime.recent_history(20)])

    def test_a_concession_held_by_another_computer_is_seen_before_opening_the_smecel(self):
        answer, catalogs = self.provider.frequency_request, []
        def held(payload):
            reply = answer(payload)
            if payload['operation'] == 'status':
                reply['lease'] = {'deviceId': 'other', 'fencingToken': 7, 'expiresAt': stamp(self.provider.now + 100)}
            return reply
        self.provider.frequency_request = held
        catalog = self.source.operational_catalog
        self.source.operational_catalog = lambda storage, year: catalogs.append(1) or catalog(storage, year)
        self.runtime._last_schedule = self.provider.shared_schedule
        self.assertEqual(self.runtime.collect({'matutino'})['state'], 'reserve')
        self.assertEqual((catalogs, self.source.reads), ([], 0))
        self.assertNotIn('lease', [r['operation'] for r in self.provider.requests])
        self.assertEqual(self.runtime._standby['shifts'], {'matutino'})  # Still takes over if that one stops.
        # A concession that already lapsed, or this computer's own, stops nothing.
        self.provider.frequency_request = answer
        self.assertEqual(self.runtime.collect({'matutino'})['state'], 'ready')

    def test_an_internal_failure_leaves_its_type_and_place_in_the_history_once(self):
        def broken(): return {}['missing']
        for _ in range(3):
            try: broken()
            except KeyError as error: self.runtime._error(error)
        entries = [e for e in self.runtime.recent_history(20) if e.get('reason') == 'internal-error']
        self.assertEqual(len(entries), 1)
        self.assertRegex(entries[0]['label'], r'^KeyError$')  # Not this program's file: the type alone.
        self.runtime._error(FrequencyError('unavailable'))  # The network or the Ecossistema: no trace.
        self.assertEqual(len([e for e in self.runtime.recent_history(20) if e.get('reason') == 'internal-error']), 1)

    def test_a_successful_status_clears_a_stale_no_connection_notice(self):
        # The computer woke up before its network: the notice must not stay until the next time.
        self.runtime._error(AccessDenied('ACCESS_UNAVAILABLE'))
        self.assertEqual(self.runtime.public_status()['code'], 'ACCESS_UNAVAILABLE')
        status = self.runtime.refresh()
        self.assertIsNone(status['code'])
        self.assertEqual(status['state'], 'reserve')

    def test_a_successful_status_clears_the_clock_notice_once_the_clock_is_fixed(self):
        self.runtime._clock = lambda: self.provider.now + 11
        with self.assertRaises(FrequencyError) as caught:
            self.runtime._fresh()
        self.runtime._error(caught.exception)
        self.assertEqual(self.runtime.public_status()['state'], 'error')
        self.runtime._clock = lambda: self.provider.now
        status = self.runtime.refresh()
        self.assertIsNone(status['code'])
        self.assertEqual(status['state'], 'reserve')

    def test_a_successful_status_keeps_other_alerts(self):
        self.runtime._error(FrequencyError('identity-review'))
        self.assertEqual(self.runtime.refresh()['code'], 'identity-review')

    def test_update_exit_waits_for_the_collection_in_flight_and_starts_none(self):
        # The installer asks the app to quit: the running capture ends normally,
        # never cancelled; nothing new starts while the program is replaced.
        self.runtime._operation.acquire()  # A collection is running.
        finished = []
        waiter = threading.Thread(target=lambda: finished.append(self.runtime.finish_for_exit(5)))
        waiter.start()
        time.sleep(.1)
        self.assertEqual(finished, [])
        self.assertEqual(self.runtime._epoch, 0)  # Not cancelled.
        self.runtime._operation.release()  # The collection ends by itself.
        waiter.join(2)
        self.assertEqual(finished, [True])
        self.runtime._on_started = Mock()
        self.runtime.collect()
        self.runtime._on_started.assert_not_called()
        self.assertFalse(self.runtime._operation.locked())
        self.runtime._fresh = Mock()
        self.runtime.tick()
        self.runtime._fresh.assert_not_called()

    def test_update_exit_gives_up_waiting_after_the_timeout(self):
        self.runtime._operation.acquire()
        try: self.assertFalse(self.runtime.finish_for_exit(.05))
        finally: self.runtime._operation.release()


class LessonsPerDayTests(unittest.TestCase):
    """The Smecel's phantom 6th lesson (owner request 21/10/2026): six positions every day, but the
    6th only happens on some weekdays. Evidence: a whole-day absence that stops before it."""

    @staticmethod
    def day(date, marks=None, lessons=6):
        marks = marks or {}
        return [{'source_student_ref': ref, 'date': date, 'lesson': lesson,
                 'state': {'X': 'absent', 'J': 'excused_absent', 'P': 'pending'}.get(marks.get(ref, {}).get(lesson),
                                                                                    'planned_unknown')}
                for ref in ('row:1', 'row:2') for lesson in range(1, lessons + 1)]

    def test_a_day_without_roll_call_is_evidence_too(self):
        # Smecel FP (18/11/2026): only real lessons show FP; the phantom 6th keeps its point.
        fp = {lesson: 'P' for lesson in range(1, 6)}
        records = self.day('2026-11-16', {'row:1': fp, 'row:2': fp}) + self.day('2026-11-23')
        counts = lessons_per_day(records)
        self.assertEqual(counts['2026-11-16'], 5)
        self.assertEqual(counts['2026-11-23'], 5)   # the next quiet Monday follows it
        # A lesson still FP on the 6th position is a real 6th lesson: nothing is cut.
        self.assertIsNone(lessons_per_day(self.day('2026-11-17', {'row:1': {6: 'P'}}))['2026-11-17'])

    def payload_of(self, records, captured_at='2026-11-20T15:00:00+00:00'):
        value = preview()
        value['snapshot']['students'] = [
            {'source_student_ref': ref, 'display_name': name, 'original_class': 'TURMA SINTÉTICA A'}
            for ref, name in (('row:1', 'ALUNO UM'), ('row:2', 'ALUNO DOIS'))]
        value['snapshot']['records'] = records
        value['capture']['captured_at'] = captured_at
        return collection_payload(value, {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A'},
                                  {'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'revision': 0}, 1, DEVICE)

    def test_fp_from_the_change_on_is_pending_and_before_it_counts_as_before(self):
        # Owner decision 19/11/2026: FP from 19/11 on is "a confirmar"; an older FP is a lesson that
        # never had a roll call and stays a lesson without absence, as the Smecel showed it until 18/11.
        records = (self.day('2026-11-17', {'row:1': {3: 'P'}, 'row:2': {1: 'X', 3: 'P'}})
                   + self.day('2026-11-19', {'row:1': {4: 'P', 5: 'P', 6: 'P'}, 'row:2': {1: 'X', 4: 'P', 5: 'P', 6: 'P'}}))
        payload = self.payload_of(records)
        days = {(c['recordKey'], c['date']): c for c in payload['coverage']}
        self.assertTrue(all(c['complete'] for c in payload['coverage']))
        for (key, date), day in days.items():
            self.assertEqual(day['slots'], [1, 2, 3, 4, 5, 6])
            if date == '2026-11-17': self.assertNotIn('pending', day)
            else: self.assertEqual(day['pending'], [4, 5, 6])
        # The X stay absences and never sit on a pending lesson.
        self.assertEqual(sorted((m['date'], m['slot'], m['mark']) for m in payload['marks']),
                         [('2026-11-17', 1, 'X'), ('2026-11-19', 1, 'X')])
        self.assertFalse(any(m['slot'] in days[(m['recordKey'], m['date'])].get('pending', [])
                             for m in payload['marks']))

    def test_fp_after_the_capture_day_is_not_sent(self):
        payload = self.payload_of(self.day('2026-11-20', {'row:1': {1: 'P'}}), captured_at='2026-11-19T15:00:00+00:00')
        self.assertEqual(payload['coverage'], [])

    def records(self):
        five = {lesson: 'X' for lesson in range(1, 6)}
        six = {lesson: 'X' for lesson in range(1, 7)}
        return (self.day('2026-03-02', {'row:1': five})          # Monday, whole day missed: 1..5 only
                + self.day('2026-03-03', {'row:2': six})         # Tuesday, whole day missed: 1..6
                + self.day('2026-03-09')                         # quiet Monday
                + self.day('2026-03-10')                         # quiet Tuesday
                + self.day('2026-03-16', {'row:2': {3: 'J'}})    # Monday, one lesson in the middle
                + self.day('2026-03-14')                         # a school Saturday with no evidence
                + self.day('2026-03-23', {'row:1': {1: 'X', 2: 'X'}}))  # Monday, arrived late

    def test_five_lesson_weekday_loses_only_its_phantom_6th_position(self):
        counts = lessons_per_day(self.records())
        self.assertEqual(counts['2026-03-02'], 5)
        self.assertEqual(counts['2026-03-09'], 5)   # quiet day: its weekday's timetable
        self.assertEqual(counts['2026-03-16'], 5)   # a lone mark on the 3rd never cuts lessons 4 and 5
        self.assertEqual(counts['2026-03-23'], 5)   # missing 1..2 is not a "day ends at 2"
        self.assertIsNone(counts['2026-03-03'])     # Tuesday: the 6th has marks, every position stays
        self.assertIsNone(counts['2026-03-10'])
        self.assertEqual(counts['2026-03-14'], 5)   # no evidence nearby: the class's usual day

    def test_a_mark_on_the_6th_keeps_it_even_on_a_five_lesson_weekday(self):
        records = self.records() + self.day('2026-03-30', {'row:1': {6: 'X'}})
        self.assertIsNone(lessons_per_day(records)['2026-03-30'])

    def test_evidence_is_local_so_a_timetable_change_is_followed(self):
        # Mondays had a 6th lesson in February and stopped in March.
        records = (self.day('2026-02-02', {'row:1': {lesson: 'X' for lesson in range(1, 7)}})
                   + self.day('2026-04-06', {'row:1': {lesson: 'X' for lesson in range(1, 6)}}))
        counts = lessons_per_day(records)
        self.assertIsNone(counts['2026-02-02'])
        self.assertEqual(counts['2026-04-06'], 5)

    def test_a_late_arrival_alone_never_shortens_the_day(self):
        records = self.day('2026-05-04', {'row:1': {1: 'X', 2: 'X'}})
        self.assertIsNone(lessons_per_day(records)['2026-05-04'])

    def test_payload_counts_five_lessons_on_a_quiet_five_lesson_day(self):
        value = preview()
        value['snapshot']['students'] = [
            {'source_student_ref': ref, 'display_name': name, 'original_class': 'TURMA SINTÉTICA A'}
            for ref, name in (('row:1', 'ALUNO UM'), ('row:2', 'ALUNO DOIS'))]
        value['snapshot']['records'] = self.records()
        payload = collection_payload(value, {'class_id': '13331', 'year': 2026, 'name': 'TURMA SINTÉTICA A'},
                                     {'classId': 10, 'sourceClassLabel': 'TURMA SINTÉTICA A', 'revision': 0}, 1, DEVICE)
        slots = {c['date']: c['slots'] for c in payload['coverage']}
        self.assertEqual(slots['2026-03-09'], [1, 2, 3, 4, 5])
        self.assertEqual(slots['2026-03-10'], [1, 2, 3, 4, 5, 6])
        # Every mark still sits on a lesson of its day (the server rejects any other).
        lessons = {(c['recordKey'], c['date']): set(c['slots']) for c in payload['coverage']}
        self.assertTrue(all(m['slot'] in lessons[(m['recordKey'], m['date'])] for m in payload['marks']))


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(); self.addCleanup(self.directory.cleanup)
        self.now = NOW
        self.storage = ProtectedStorage(self.directory.name, crypto=SyntheticCrypto(), consent=lambda: True, clock=lambda: self.now)
        self.storage.bind(DEVICE, 1)

    def test_consent_precedes_persistence_and_data_is_ciphertext(self):
        payload = {'requestId': DEVICE, 'marks': ['ALUNO SINTÉTICO']}
        self.storage.enqueue(payload)
        self.assertFalse(self.storage.directory.exists())
        self.storage.enable(); self.storage.enqueue({'requestId': 'second', 'marks': ['PRIVATE SYNTHETIC']})
        raw = (self.storage.directory / 'queue.dpapi').read_bytes()
        self.assertNotIn(b'PRIVATE SYNTHETIC', raw)
        restored = ProtectedStorage(self.directory.name, crypto=SyntheticCrypto(), clock=lambda: self.now); restored.bind(DEVICE, 1)  # same fixed clock: the real one aged the batches out (21/10/2026)
        self.assertEqual(len(restored.queue()), 2)
        before = (restored.directory / 'queue.dpapi').read_bytes()
        with self.assertRaises(StorageError) as prevented:
            restored.bind(DEVICE, 2)
        self.assertEqual(prevented.exception.code, 'PENDING_BATCHES')
        self.assertEqual((restored.directory / 'queue.dpapi').read_bytes(), before)
        self.assertEqual(len(restored.queue()), 2)
        restored.acknowledge(DEVICE)
        restored.acknowledge('second')
        restored.bind(DEVICE, 2)
        self.assertEqual(restored.queue(), [])

    def test_binding_switch_preserves_unreceipted_memory_queue(self):
        self.storage.enqueue({'requestId': 'pending-in-memory', 'marks': ['X']})
        with self.assertRaises(StorageError) as prevented:
            self.storage.bind('other-device', 2)
        self.assertEqual(prevented.exception.code, 'PENDING_BATCHES')
        self.assertEqual(self.storage._binding, f'{DEVICE}:1')
        self.assertEqual(self.storage.queue()[0]['payload']['requestId'], 'pending-in-memory')
        self.storage.acknowledge('pending-in-memory')
        self.storage.bind('other-device', 2)
        self.assertEqual(self.storage.queue(), [])

    def test_corrupt_old_queue_blocks_generation_switch_without_deleting_blob(self):
        self.storage.enable()
        self.storage.enqueue({'requestId': 'pending-on-disk'})
        path = self.storage.directory / 'queue.dpapi'
        path.write_bytes(b'corrupt')
        with self.assertRaises(StorageError):
            self.storage.bind(DEVICE, 2)
        self.assertEqual(path.read_bytes(), b'corrupt')
        self.assertEqual(self.storage._binding, f'{DEVICE}:1')

    def test_generation_change_ignores_only_expired_queue_without_mutating_it_preflight(self):
        self.storage.enqueue({'requestId':'expired-synthetic'})
        self.now += 7*86400+1
        # Expiry is checked without writing until the binding transaction can
        # clear the former generation. New device can then be activated.
        self.storage.bind(DEVICE,2)
        self.assertEqual(self.storage.queue(),[])

    def test_future_dated_queue_blocks_generation_switch_instead_of_dropping_data(self):
        self.storage.enqueue({'requestId':'clock-skew-synthetic'})
        self.now -= 120
        with self.assertRaises(StorageError):
            self.storage.bind(DEVICE,2)
        self.assertEqual(self.storage._binding,f'{DEVICE}:1')
        self.now += 120
        self.assertEqual(len(self.storage.queue()),1)

    def test_wrong_device_and_corrupt_dpapi_fail_closed(self):
        self.storage.enable(); self.storage.enqueue({'requestId': DEVICE})
        wrong = ProtectedStorage(self.directory.name, crypto=SyntheticCrypto(), clock=lambda: self.now); wrong.bind('another-device', 1)
        with self.assertRaises(StorageError): wrong.queue()
        (self.storage.directory / 'queue.dpapi').write_bytes(b'corrupt')
        with self.assertRaises(StorageError): self.storage.queue()

    def test_expiry_and_clear_touch_only_owned_files(self):
        self.storage.enable(); self.storage.enqueue({'requestId': DEVICE})
        sentinel = Path(self.directory.name) / 'other-app'; sentinel.write_text('preserve')
        self.now += 7 * 86400 + 1
        self.assertEqual(self.storage.queue(), [])
        self.storage.clear()
        self.assertEqual(sentinel.read_text(), 'preserve')

    def test_clock_rollback_preserves_pending_receipts_instead_of_deleting_queue(self):
        self.storage.enqueue({'requestId': DEVICE, 'marks': ['X']})
        self.now -= 3600  # Windows clock corrected backward after collection.
        with self.assertRaises(StorageError):
            self.storage.queue()
        self.now += 3600
        self.assertEqual([v['payload']['requestId'] for v in self.storage.queue()], [DEVICE])

    def test_source_restore_rejects_other_origins_and_no_partial_session(self):
        with self.assertRaises(StorageError): self.storage.save_session({'cookies': [], 'origins': [{'origin': 'https://evil.invalid'}]})

    def test_interprocess_lock_excludes_second_instance_and_releases(self):
        first = CollectorInstance(self.directory.name).acquire()
        try:
            second = CollectorInstance(self.directory.name)
            with self.assertRaises(RuntimeError): second.acquire()
        finally: first.close()
        CollectorInstance(self.directory.name).acquire().close()

    @unittest.skipUnless(__import__('os').name == 'nt', 'Windows DPAPI')
    def test_native_dpapi_user_entropy_roundtrip_no_named_key(self):
        crypto = Dpapi()
        raw = crypto.protect(b'only-synthetic-session', b'collector-native-test')
        self.assertNotIn(b'only-synthetic-session', raw)
        self.assertEqual(crypto.unprotect(raw, b'collector-native-test'), b'only-synthetic-session')
        with self.assertRaises(StorageError): crypto.unprotect(raw, b'other-purpose')

    def test_weekend_timezone_limits_validated_without_localstorage(self):
        self.assertEqual(validate_schedule(schedule())['timezone'], 'America/Bahia')
        invalid = schedule(); invalid['timezone'] = 'invalid/zone'
        with self.assertRaises(FrequencyError): validate_schedule(invalid)
        invalid = schedule(); invalid['rules'][0]['times'] = ['08:00'] * 17
        with self.assertRaises(FrequencyError): validate_schedule(invalid)
        every_quarter = [f'{7 + i // 4:02d}:{i % 4 * 15:02d}' for i in range(48)]
        full = schedule(); full['rules'][0]['times'] = every_quarter
        self.assertEqual(len(validate_schedule(full)['rules'][0]['times']), 48)
        invalid = schedule(); invalid['rules'][0]['times'] = every_quarter[:48]; invalid['rules'][0]['recheck'] = '23:30'
        with self.assertRaises(FrequencyError): validate_schedule(invalid)
