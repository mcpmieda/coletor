"""A reading asked for in the Centro ("Coletar agora"): who takes it, what it says at the end and the
short question of the quiet hours. Synthetic data only."""
from datetime import datetime
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from coletor import run_scheduler
from coletor.device_provider import FrequencyError
from coletor.frequency_runtime import FrequencyRuntime
from coletor.institutional_access import AccessDenied
from coletor.manual_session import SessionError
from coletor.protected_storage import ProtectedStorage
from coletor.runtime_core import ASK_SECONDS
from coletor.windows_device_key import DeviceKeyError

from test_frequency_runtime import Access, DEVICE, Provider, Source, SyntheticCrypto

REQUEST = '22222222-2222-4222-8222-222222222222'


class AskedProvider(Provider):
    """An Ecossistema where someone pressed the button: one computer takes the request."""
    def __init__(self, kind):
        super().__init__()
        self.kind, self.waiting, self.taken_elsewhere = kind, True, False
        self.finished, self.asked = [], []

    def frequency_request(self, payload):
        reply = super().frequency_request(payload)
        if payload['operation'] == 'status':
            reply.update(noticeTicket='bilhete',
                         requests=[{'collectionId': REQUEST, 'kind': self.kind}] if self.waiting else [])
        if payload['operation'] == 'take-collection':
            if self.taken_elsewhere: raise FrequencyError('lease-busy')
            self.waiting = False
        if payload['operation'] == 'finish-collection':
            self.finished.append(payload['code'])
            self.waiting = payload['code'] == 'LEASE_BUSY'
        return reply

    def collection_waiting(self, ticket):
        self.asked.append(ticket)
        return self.waiting


class RequestedCollectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(); self.addCleanup(self.directory.cleanup)
        self.provider, self.access, self.source = Provider(), Access(), Source()
        self.storage = ProtectedStorage(self.directory.name, crypto=SyntheticCrypto(), consent=lambda: True, clock=lambda: self.provider.now)
        self.storage.bind(DEVICE, 1)
        self.runtime = FrequencyRuntime(self.access, self.provider, self.source, storage=self.storage, clock=lambda: self.provider.now)
        self.runtime._active = True
        self.addCleanup(self.runtime.shutdown)

    def asked_for(self, kind):
        self.provider = self.runtime._provider = AskedProvider(kind)
        return self.provider

    def settle(self):
        deadline = time.monotonic() + 5
        while self.runtime._operation.locked() and time.monotonic() < deadline: time.sleep(.01)
        self.assertFalse(self.runtime._operation.locked())

    def test_the_frequency_asked_for_is_read_once_outside_the_agenda(self):
        provider = self.asked_for('frequency')
        self.runtime.tick()
        self.settle()
        self.assertEqual((self.source.reads, provider.finished), (1, [None]))
        self.runtime.tick()
        self.settle()
        self.assertEqual(self.source.reads, 1)

    def test_the_report_asked_for_runs_the_report_alone(self):
        provider = self.asked_for('report')
        self.runtime.collect_report = Mock()
        self.runtime.tick()
        self.settle()
        self.runtime.collect_report.assert_called_once_with(_claimed=True)
        self.assertEqual((self.source.reads, provider.finished), (0, [None]))

    def test_another_computer_took_it(self):
        provider = self.asked_for('frequency')
        provider.taken_elsewhere = True
        self.runtime.tick()
        self.settle()
        self.assertEqual((self.source.reads, provider.finished), (0, []))
        self.assertNotEqual(self.runtime.public_status()['state'], 'error')

    def test_a_computer_that_cannot_read_leaves_it_to_the_others(self):
        for unable in ('report-paused', 'login-required', 'no-classes-chosen'):
            with self.subTest(unable):
                provider = self.asked_for('report' if unable == 'report-paused' else 'frequency')
                self.runtime._report_paused = unable == 'report-paused'
                self.runtime._source_blocked = unable == 'login-required'
                self.source.has_saved_class_selection = lambda year: unable != 'no-classes-chosen'
                self.runtime.tick()
                self.settle()
                self.assertNotIn('take-collection', [r['operation'] for r in provider.requests])

    def test_a_failure_reaches_whoever_asked(self):
        provider = self.asked_for('frequency')
        self.source.operational_catalog = Mock(side_effect=FrequencyError('source-invalid'))
        self.runtime.tick()
        self.settle()
        self.assertEqual(provider.finished, ['SOURCE_INVALID'])

    def test_a_concession_of_another_computer_puts_it_back(self):
        provider = self.asked_for('frequency')
        provider.fail_lease = True
        self.runtime.tick()
        self.settle()
        self.assertEqual(provider.finished, ['LEASE_BUSY'])
        provider.fail_lease = False
        self.runtime.tick()
        self.settle()
        self.assertEqual(provider.finished, ['LEASE_BUSY', None])

    def test_an_expired_session_with_a_saved_login_is_tried_once_more(self):
        provider = self.asked_for('frequency')
        self.storage.load_credential = lambda: {'email': 'pessoa@exemplo.invalid', 'password': 'senha-sintetica'}
        catalog = self.source.operational_catalog
        answers = [SessionError('SOURCE_LOGIN_REQUIRED'), None]
        def expired_once(storage, year):
            failure = answers.pop(0) if answers else None
            if failure: raise failure
            return catalog(storage, year)
        self.source.operational_catalog = expired_once
        self.runtime.tick()
        self.settle()
        self.assertEqual((self.source.reads, provider.finished), (1, [None]))
        self.assertIsNone(self.runtime._login_retry)

    def test_a_session_expired_twice_is_told_and_not_tried_a_third_time(self):
        provider = self.asked_for('frequency')
        self.storage.load_credential = lambda: {'email': 'pessoa@exemplo.invalid', 'password': 'senha-sintetica'}
        self.source.operational_catalog = Mock(side_effect=SessionError('SOURCE_LOGIN_REQUIRED'))
        self.runtime.tick()
        self.settle()
        self.runtime.tick()
        self.settle()
        self.assertEqual((self.source.operational_catalog.call_count, provider.finished), (2, ['SOURCE_LOGIN_REQUIRED']))

    def agenda_now(self):
        """An agenda whose morning time is this very minute."""
        now = datetime.fromtimestamp(self.provider.now, ZoneInfo('America/Bahia'))
        rule = next(r for r in self.provider.shared_schedule['rules']
                    if r['weekday'] == (now.weekday() + 1) % 7 and r['shift'] == 'matutino')
        rule.update(enabled=True, times=[now.strftime('%H:%M')])

    def test_a_time_of_the_agenda_met_by_the_request_runs_once_right_after_it(self):
        provider = self.asked_for('report')
        self.agenda_now()
        self.runtime.collect_report = Mock()
        self.runtime.tick()
        self.settle()
        self.assertEqual((self.source.reads, provider.finished), (0, [None]))
        provider.now += 60  # The next check, already in another minute.
        for _check in range(3):
            self.runtime.tick()
            self.settle()
        self.assertEqual(self.source.reads, 1)

    def test_a_refusal_that_takes_long_does_not_lose_the_time_of_the_agenda(self):
        provider = self.asked_for('report')
        self.agenda_now()
        provider.taken_elsewhere, answer = True, provider.frequency_request
        def slow(payload):
            if payload['operation'] == 'take-collection': provider.now += 60
            return answer(payload)
        provider.frequency_request = slow
        self.runtime.tick()
        self.settle()
        self.runtime.tick()
        self.settle()
        self.assertEqual(self.source.reads, 1)

    def test_a_failure_of_this_computer_never_holds_the_operation(self):
        # The signature of a request may fail in Windows itself: the agenda, the button and the
        # updates would wait for a restart.
        provider = self.asked_for('frequency')
        answer = provider.frequency_request
        def broken(payload):
            if payload['operation'] == 'take-collection': raise DeviceKeyError('synthetic')
            return answer(payload)
        provider.frequency_request = broken
        with self.assertRaises(DeviceKeyError): self.runtime.tick()
        self.assertFalse(self.runtime._operation.locked())

    def test_a_program_that_is_closing_puts_the_request_back(self):
        for kind in ('frequency', 'report'):
            with self.subTest(kind):
                provider = self.asked_for(kind)
                self.runtime._exiting = False
                answer = provider.frequency_request
                def closing(payload):
                    if payload['operation'] == 'take-collection': self.runtime._exiting = True
                    return answer(payload)
                provider.frequency_request = closing
                self.runtime.tick()
                self.settle()
                self.assertEqual((self.source.reads, provider.finished), (0, ['LEASE_BUSY']))

    def test_the_end_is_told_again_when_the_network_fails(self):
        provider = self.asked_for('frequency')
        answer, failures = provider.frequency_request, [AccessDenied('ACCESS_UNAVAILABLE')]
        def blip(payload):
            if payload['operation'] == 'finish-collection' and failures: raise failures.pop()
            return answer(payload)
        provider.frequency_request = blip
        with patch.object(run_scheduler, 'FINISH_RETRY_SECONDS', 0):
            self.runtime.tick()
            self.settle()
        self.assertEqual(provider.finished, [None])

    def test_the_list_asked_for_goes_on_while_the_year_of_the_frequency_is_paused(self):
        provider = self.asked_for('report')
        provider.paused = True
        self.runtime.collect_report = Mock()
        self.runtime.tick()
        self.settle()
        self.runtime.collect_report.assert_called_once_with(_claimed=True)

    def test_a_loop_whose_question_fails_goes_on(self):
        class TwoCycles:
            calls = 0
            def wait(self, _seconds):
                self.calls += 1
                return self.calls > 2
            def set(self): self.calls = 100
        self.runtime._stop, self.runtime._quiet = TwoCycles(), lambda now: True
        self.runtime._asked, self.runtime.tick = Mock(side_effect=[OSError(), True]), Mock()
        self.runtime._loop()
        self.runtime.tick.assert_called_once()

    def test_the_quiet_hours_ask_once_a_minute_and_only_a_yes_checks(self):
        provider = self.asked_for('frequency')
        provider.waiting = False
        self.runtime._fresh()
        now = provider.now + 1000
        self.assertFalse(self.runtime._asked(now))
        provider.waiting = True
        self.assertFalse(self.runtime._asked(now + ASK_SECONDS - 1))
        self.assertEqual(provider.asked, ['bilhete'])
        self.assertTrue(self.runtime._asked(now + ASK_SECONDS))
        self.runtime._paused = True
        self.assertFalse(self.runtime._asked(now + 5 * ASK_SECONDS))
        self.assertEqual(len(provider.asked), 2)

    def test_a_server_from_before_the_button_is_never_asked(self):
        self.runtime._fresh()  # The base provider: no ticket, no requests, no collection_waiting.
        self.assertFalse(self.runtime._asked(self.provider.now + 1000))
        self.runtime.tick()
        self.assertEqual(self.source.reads, 0)
