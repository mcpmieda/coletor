"""A class's diary goes whole only when it changed (owner decision 22/10/2026), and of the year's
incidents only the new and the edited ones go (owner decision 19/12/2026)."""
import copy
import json
import tempfile
import unittest

from coletor.device_provider import FrequencyError
from coletor.manual_session import SessionError
from coletor.frequency_runtime import FrequencyRuntime
from coletor.runtime_core import LEASE_SECONDS
from coletor.protected_storage import ProtectedStorage

from test_frequency_runtime import DEVICE, Access, Provider, Source, SyntheticCrypto, preview


class CopyProvider(Provider):
    """The fake Ecossistema also answers the short message, like service-v2's collectUnchanged."""
    def frequency_request(self, payload):
        if payload['operation'] != 'collect-unchanged':
            return super().frequency_request(payload)
        self.requests.append(copy.deepcopy(payload))
        if payload['fencingToken'] != self.fence: raise FrequencyError('lease-fenced')
        if payload['expectedRevision'] != self.revision: raise FrequencyError('revision-conflict')
        if self.forget or payload['contentHash'] != self.held.get(payload['classId']): raise FrequencyError('payload-required')
        self.revision += 1
        result = {'contractVersion': 2, 'state': 'committed', 'operation': 'collect-unchanged',
                  'requestId': payload['requestId'], 'classId': payload['classId'], 'revision': self.revision,
                  'receivedAt': payload['observedAt'], 'resolvedRecords': 1, 'unresolvedRecords': self.unresolved,
                  'conflicts': 0}
        self.results[payload['requestId']] = copy.deepcopy(result)
        return result


class UnchangedDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(); self.addCleanup(self.directory.cleanup)
        self.provider, self.access, self.source = CopyProvider(), Access(), Source()
        self.storage = ProtectedStorage(self.directory.name, crypto=SyntheticCrypto(), consent=lambda: True,
                                        clock=lambda: self.provider.now)
        self.storage.bind(DEVICE, 1)
        self.storage.enable()
        self.runtime = FrequencyRuntime(self.access, self.provider, self.source, storage=self.storage,
                                        clock=lambda: self.provider.now)
        self.runtime._active = True
        self.addCleanup(self.runtime.shutdown)

    def run_once(self):
        start = len(self.provider.requests)
        result = self.runtime.collect()
        self.assertEqual(result['state'], 'ready', repr(result))
        return [r['operation'] for r in self.provider.requests[start:] if r['operation'].startswith(('collect', 'classes'))]

    def test_first_send_is_whole_and_an_unchanged_diary_then_asks_nothing_for_the_class(self):
        # Owner decision 19/12/2026: the comparison is made on this computer. Until then each
        # unchanged class asked the status, a concession, the status again and sent its students.
        self.assertEqual(self.run_once(), ['collect'])
        self.provider.now += 3600
        start = len(self.provider.requests)
        self.assertEqual(self.run_once(), ['classes-unchanged'])
        # The run's own status and concession, then the single message under a checked concession.
        self.assertEqual([r['operation'] for r in self.provider.requests[start:]],
                         ['status', 'lease', 'status', 'classes-unchanged'])
        message = self.provider.requests[-1]
        self.assertEqual(message['classes'], [{'classId': 10, 'contentHash': self.provider.held[10]}])
        self.assertNotIn('ALUNO', json.dumps(message, ensure_ascii=False))
        self.assertEqual(self.source.reads, 2)
        # The copy is what tells an unchanged diary: its hash, its day and whether the Ecossistema
        # recognized every student, never the diary itself.
        self.assertEqual(set(self.storage.load_copy('frequency-13331')),
                         {'classId', 'sourceClassId', 'contentHash', 'fullOn', 'unresolved'})
        # Nothing waits in the protected queue, and the receipt still shows on the window.
        self.assertEqual(self.storage.queue(), [])
        self.assertEqual(self.runtime.public_status()['lastReceipt']['resolvedRecords'], 1)

    def test_the_history_tells_a_short_message_from_a_whole_diary(self):
        # Newest first.
        sent = lambda: [e for e in self.runtime.recent_history(50) if e['kind'] in ('class-sent', 'classes-unchanged')]
        self.run_once()
        self.assertNotIn('unchanged', sent()[0])
        self.provider.now += 3600
        self.run_once()
        # The run's unchanged classes are one fact: how many, their students and the reading time.
        self.assertEqual((sent()[0]['kind'], sent()[0]['sent'], sent()[0]['students']), ('classes-unchanged', 1, 1))
        # The server could not confirm it, so the whole diary went: not "sem alteração".
        self.provider.now += 3600
        self.provider.forget = True
        self.run_once()
        self.assertNotIn('unchanged', sent()[0])

    def test_what_the_server_cannot_confirm_goes_whole_in_the_same_run(self):
        self.run_once()
        self.provider.now += 3600
        self.provider.forget = True
        # Left out of the single message, the class is read again and goes by itself.
        self.assertEqual(self.run_once(), ['classes-unchanged', 'collect-unchanged', 'collect'])
        self.assertEqual(self.storage.queue(), [])
        self.assertEqual(self.source.reads, 3)
        progress = self.runtime.public_status()['progress']
        self.assertEqual(progress['completed'], progress['total'])

    def test_a_class_with_a_student_not_recognized_keeps_asking_by_itself(self):
        # Only then does a link made in the Centro reach the class's diary at the next run.
        self.provider.unresolved = 1
        self.assertEqual(self.run_once(), ['collect'])
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['collect-unchanged'])
        self.provider.unresolved = 0  # Linked in the Centro: the evidence changed, the whole diary goes.
        self.provider.forget = True
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['collect-unchanged', 'collect'])
        self.provider.forget = False
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['classes-unchanged'])

    def test_a_copy_from_before_the_single_message_asks_by_itself_once(self):
        self.run_once()
        copy = self.storage.load_copy('frequency-13331')
        del copy['unresolved']
        self.storage.save_copy('frequency-13331', copy)
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['collect-unchanged'])
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['classes-unchanged'])

    def test_an_ecossistema_from_before_the_single_message_gets_each_class_by_itself(self):
        self.run_once()
        answer = self.provider.frequency_request
        def older(payload):
            if payload['operation'] == 'classes-unchanged':
                self.provider.requests.append(payload)
                raise FrequencyError('invalid-request')
            return answer(payload)
        self.provider.frequency_request = older
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['classes-unchanged', 'collect-unchanged'])

    def test_a_long_run_of_unchanged_classes_keeps_its_concession(self):
        # No class asks one any more: the run's own is taken again once half of it is gone.
        self.run_once()
        self.provider.now += 3600
        drain = self.runtime._drain
        def slow_start(epoch):  # After the run's concession was taken, before its first class.
            self.provider.now += LEASE_SECONDS / 2 + 1
            return drain(epoch)
        self.runtime._drain = slow_start
        start = len(self.provider.requests)
        self.assertEqual(self.run_once(), ['classes-unchanged'])
        self.assertEqual([r['operation'] for r in self.provider.requests[start:]],
                         ['status', 'lease', 'status', 'lease', 'status', 'classes-unchanged'])

    def test_a_changed_diary_goes_whole(self):
        self.run_once()
        self.provider.now += 3600
        changed = preview()
        changed['snapshot']['records'][2]['state'] = 'absent'
        self.source.operational_capture = lambda class_id: changed
        self.assertEqual(self.run_once(), ['collect'])

    def test_each_class_still_goes_whole_once_a_day(self):
        self.run_once()
        self.provider.now += 24 * 3600
        self.assertEqual(self.run_once(), ['collect'])
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['classes-unchanged'])

    def test_a_lost_or_unreadable_copy_means_a_whole_diary_and_a_new_copy(self):
        self.run_once()
        path = self.storage.directory / 'copy-frequency-13331.dpapi'
        self.assertTrue(path.exists())
        # The copy is encrypted: no student name or mark on disk.
        self.assertNotIn('ALUNO'.encode(), path.read_bytes())
        path.write_bytes(b'CFV2\0garbage')  # As after a restore or another Windows user.
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['collect'])
        self.assertEqual(self.storage.load_copy('frequency-13331')['contentHash'], self.provider.held[10])
        path.unlink()  # As after formatting the computer.
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['collect'])
        self.assertTrue(path.exists())

    def test_logout_or_a_new_device_generation_forgets_the_copies(self):
        self.run_once()
        self.storage.clear()
        self.assertFalse(any(self.storage.directory.glob('copy-*.dpapi')))
        self.storage.bind(DEVICE, 1)
        self.storage.enable()
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['collect'])



class TwoClassProvider(CopyProvider):
    def frequency_request(self, payload):
        value = super().frequency_request(payload)
        if payload['operation'] == 'status':
            value['classes'] = [{'classId': 10 + n, 'sourceClassLabel': f'TURMA SINTÉTICA {letter}', 'shift': 'matutino',
                                 'revision': self.revision} for n, letter in enumerate('AB')]
        return value


class TwoClassSource(Source):
    failing = None  # The reason the second class's diary cannot be read.
    failed = False
    down = False  # The Smecel went down with that diary: the class list cannot be read again.

    def operational_catalog(self, storage, year):
        if self.down and self.failed: raise SessionError('SOURCE_READ_FAILED', 'network')
        classes = [{'class_id': f'1333{n}', 'year': 2026, 'name': f'TURMA SINTÉTICA {letter}', 'shift': 'matutino'} for n, letter in enumerate('AB', 1)]
        return {'selected_class_ids': [c['class_id'] for c in classes], 'unavailable_class_ids': [],
                'catalog': {'scope': {'year': 2026}, 'classes': classes}}

    def operational_capture(self, class_id):
        self.reads += 1
        if self.failing and class_id == '13332':
            self.failed = True
            raise SessionError('SOURCE_READ_FAILED', self.failing)
        value = preview()
        value['snapshot']['class_id'] = class_id
        if class_id == '13332':
            for student in value['snapshot']['students']: student['original_class'] = 'TURMA SINTÉTICA B'
        return value


class LastClassFailsTests(unittest.TestCase):
    """The run's single message does not depend on what happens to the last class (19/12/2026)."""
    run_once = UnchangedDeliveryTests.run_once

    def setUp(self):
        UnchangedDeliveryTests.setUp(self)
        self.provider.__class__, self.source.__class__ = TwoClassProvider, TwoClassSource

    def said(self, reason):
        self.run_once()
        self.provider.now += 3600
        self.source.failing = reason
        start, before = len(self.provider.requests), len(self.runtime.recent_history(500))
        result = self.runtime.collect()
        history = self.runtime.recent_history(500)
        return (result['code'], [r['operation'] for r in self.provider.requests[start:] if r['operation'].startswith(('collect', 'classes'))],
                [e['kind'] for e in history[:len(history) - before]])

    def test_a_last_diary_that_cannot_be_read_leaves_the_other_classes_confirmed(self):
        code, sent, kinds = self.said('diary-structure')
        self.assertEqual((code, sent), ('SOURCE_READ_FAILED', ['classes-unchanged']))
        self.assertIn('classes-unchanged', kinds)
        self.assertIn('class-failed', kinds)

    def test_a_smecel_that_goes_down_mid_run_leaves_the_classes_already_read_confirmed(self):
        self.source.down = True
        _, sent, kinds = self.said('diary-structure')
        self.assertEqual(sent, ['classes-unchanged'])
        self.assertIn('classes-unchanged', kinds)

    def test_a_last_diary_slow_twice_leaves_the_other_classes_confirmed(self):
        code, sent, kinds = self.said('smecel-timeout')
        self.assertEqual((code, sent), ('SOURCE_READ_FAILED', ['classes-unchanged']))
        self.assertEqual(self.source.reads, 2 + 3)  # The slow diary was read again at the end of the run.
        self.assertIn('classes-unchanged', kinds)


class IncidentDeliveryTests(unittest.TestCase):
    setUp = UnchangedDeliveryTests.setUp

    def _incident_runs(self, *readings):
        """Each reading in its own run: (the incident-collect of the run or None, its history entry)."""
        runs = []
        for reading in readings:
            self.source.operational_incidents = lambda year, reading=reading: reading
            self.provider.requests.clear()
            self.assertEqual(self.runtime.collect()['state'], 'ready')
            sent = [r for r in self.provider.requests if r['operation'] == 'incident-collect']
            self.assertLessEqual(len(sent), 1)
            runs.append((sent[0] if sent else None,
                         next(e for e in self.runtime.recent_history(50) if e['kind'] == 'incidents-sent')))
            self.provider.now += 900
        return runs

    @staticmethod
    def _incident_reading(*students, complete=True):
        """students: (Smecel id, {incident id: description}), every one in the class linked in the Centro."""
        return {'complete': complete, 'students': [
            {'sourceStudentId': student, 'name': 'ALUNO SINTÉTICO ' + student, 'classLabels': ['TURMA SINTÉTICA A'],
             'incidents': [{'sourceIncidentId': number, 'kind': 'ADVERTÊNCIA', 'date': '2026-02-23',
                            'sourceClassLabel': 'TURMA SINTÉTICA A', 'leave': None, 'description': text}
                           for number, text in incidents.items()]}
            for student, incidents in students]}

    @staticmethod
    def _incidents_gone(request):
        return [(s['sourceStudentId'], [i['sourceIncidentId'] for i in s['incidents']]) for s in request['students']]

    def test_only_the_new_and_the_edited_incidents_go_after_the_whole_year(self):
        # Owner decision 19/12/2026: the comparison is made on this computer; the Ecossistema gets
        # only what entered or was corrected. 434 incidents went whole at every run until then.
        reading = self._incident_reading
        first = reading(('101', {'9001': 'Primeira.', '9002': 'Segunda.'}), ('102', {'9003': 'Terceira.'}))
        edited = reading(('101', {'9001': 'Primeira.', '9002': 'Segunda, corrigida.'}), ('102', {'9003': 'Terceira.'}),
                         ('103', {'9004': 'Quarta.'}))
        whole, same, part, again = self._incident_runs(first, first, edited, edited)
        self.assertEqual((whole[0]['complete'], self._incidents_gone(whole[0])), (True, [('101', ['9001', '9002']), ('102', ['9003'])]))
        self.assertNotIn('unchanged', whole[1])
        # The same reading: nothing goes, and the history says how many were read.
        self.assertIsNone(same[0])
        self.assertEqual((same[1]['sent'], same[1]['unchanged']), (3, True))
        # A part of the year never lets the Ecossistema mark a record as removed.
        self.assertEqual((part[0]['complete'], self._incidents_gone(part[0])), (False, [('101', ['9002']), ('103', ['9004'])]))
        self.assertEqual(part[1]['sent'], 2)
        self.assertIsNone(again[0])
        self.assertEqual(again[1]['sent'], 4)
        self.assertNotIn('Segunda', json.dumps(self.storage.load_copy('incidents'), ensure_ascii=False))

    def test_an_incident_gone_from_the_smecel_sends_the_whole_year(self):
        reading = self._incident_reading
        first = reading(('101', {'9001': 'Primeira.', '9002': 'Segunda.'}))
        without = reading(('101', {'9001': 'Primeira.'}))
        # An incomplete reading says nothing about what it does not show: the incident stays known.
        runs = self._incident_runs(first, {**without, 'complete': False}, first, without, without)
        self.assertEqual([run[0] and (run[0]['complete'], self._incidents_gone(run[0])) for run in runs],
                         [(True, [('101', ['9001', '9002'])]), None, None, (True, [('101', ['9001'])]), None])
        self.assertEqual(runs[1][1]['code'], 'INCIDENTS_PARTIAL')

    def test_the_whole_year_goes_again_on_another_day_and_without_the_copy(self):
        reading = self._incident_reading(('101', {'9001': 'Primeira.'}))
        self.assertIsNone(self._incident_runs(reading, reading)[1][0])
        self.provider.now += 86400
        self.assertTrue(self._incident_runs(reading)[0][0]['complete'])
        # A cleared or restored computer, or another authorization: no copy opens.
        self.storage.save_copy('incidents', {'year': 2026})
        self.assertTrue(self._incident_runs(reading)[0][0]['complete'])
        self.assertIsNone(self._incident_runs(reading)[0][0])

    def test_the_whole_year_goes_while_a_student_waits_for_a_link(self):
        # Only a whole year gives the Ecossistema the chance to link the student, as before.
        reading = self._incident_reading(('101', {'9001': 'Primeira.'}))
        reading['students'].append({**reading['students'][0], 'sourceStudentId': '102', 'classLabels': ['MULTIFUNCIONAL'],
                                    'incidents': [dict(reading['students'][0]['incidents'][0], sourceIncidentId='9002')]})
        runs = self._incident_runs(reading, reading)
        self.assertEqual([len(run[0]['students']) for run in runs], [2, 2])
        self.assertEqual([run[1]['unresolved'] for run in runs], [1, 1])

    def test_an_incomplete_whole_year_is_followed_by_a_complete_one(self):
        # What the incomplete one could not mark as removed is settled by the first complete reading.
        reading = self._incident_reading(('101', {'9001': 'Primeira.'}))
        runs = self._incident_runs({**reading, 'complete': False}, {**reading, 'complete': False}, reading, reading)
        self.assertEqual([run[0] and run[0]['complete'] for run in runs], [False, None, True, None])


if __name__ == '__main__':
    unittest.main()
