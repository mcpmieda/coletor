"""A reading asked for in the Centro ("Coletar agora"): who takes it, what it says at the end and the
short question of the quiet hours. Synthetic data only."""
import tempfile
import time
import unittest
from unittest.mock import Mock

from coletor.device_provider import FrequencyError
from coletor.frequency_runtime import FrequencyRuntime
from coletor.manual_session import SessionError
from coletor.protected_storage import ProtectedStorage
from coletor.runtime_core import ASK_SECONDS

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

    def test_a_time_of_the_agenda_met_by_the_request_runs_right_after_it(self):
        provider = self.asked_for('report')
        self.runtime.collect_report = Mock()
        self.runtime._note_busy_slot = Mock()
        self.runtime.tick()
        self.settle()
        self.runtime._note_busy_slot.assert_called_once()
        self.assertEqual(provider.finished, [None])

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
