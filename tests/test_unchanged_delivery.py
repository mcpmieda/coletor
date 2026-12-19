"""A class's diary goes whole only when it changed (owner decision 22/10/2026), and of the year's
incidents only the new and the edited ones go (owner decision 19/12/2026)."""
import copy
import json
import tempfile
import unittest

from coletor.device_provider import FrequencyError
from coletor.frequency_runtime import FrequencyRuntime
from coletor.local_copy import content_hash
from coletor.protected_storage import ProtectedStorage

from test_frequency_runtime import DEVICE, Access, Provider, Source, SyntheticCrypto, preview


class CopyProvider(Provider):
    """The fake Ecossistema also answers the short message, like service-v2's collectUnchanged."""
    def __init__(self):
        super().__init__()
        self.held = None  # The content hash of the class's last whole diary.
        self.forget = False  # As after a restore: nothing it can confirm.

    def frequency_request(self, payload):
        if payload['operation'] == 'collect':
            result = super().frequency_request(payload)
            self.held = content_hash(payload)
            return result
        if payload['operation'] != 'collect-unchanged':
            return super().frequency_request(payload)
        self.requests.append(copy.deepcopy(payload))
        if payload['fencingToken'] != self.fence: raise FrequencyError('lease-fenced')
        if payload['expectedRevision'] != self.revision: raise FrequencyError('revision-conflict')
        if self.forget or payload['contentHash'] != self.held: raise FrequencyError('payload-required')
        self.revision += 1
        result = {'contractVersion': 2, 'state': 'committed', 'operation': 'collect-unchanged',
                  'requestId': payload['requestId'], 'classId': payload['classId'], 'revision': self.revision,
                  'receivedAt': payload['observedAt'], 'resolvedRecords': 1, 'unresolvedRecords': 0, 'conflicts': 0}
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
        return [r['operation'] for r in self.provider.requests[start:] if r['operation'].startswith('collect')]

    def test_first_send_is_whole_and_an_unchanged_diary_then_sends_only_the_short_message(self):
        self.assertEqual(self.run_once(), ['collect'])
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['collect-unchanged'])
        brief = next(r for r in reversed(self.provider.requests) if r['operation'] == 'collect-unchanged')
        self.assertNotIn('coverage', brief)
        self.assertNotIn('marks', brief)
        self.assertEqual(brief['records'][0]['originalName'], 'ALUNO SINTÉTICO')
        # The copy is what tells an unchanged diary: its hash and day, never the diary itself.
        self.assertEqual(set(self.storage.load_copy('frequency-13331')), {'classId', 'sourceClassId', 'contentHash', 'fullOn'})
        # Nothing waits in the protected queue, and the receipt still shows on the window.
        self.assertEqual(self.storage.queue(), [])
        self.assertEqual(self.runtime.public_status()['lastReceipt']['resolvedRecords'], 1)

    def test_the_history_tells_a_short_message_from_a_whole_diary(self):
        # Newest first.
        sent = lambda: [e for e in self.runtime.recent_history(50) if e['kind'] == 'class-sent']
        self.run_once()
        self.assertNotIn('unchanged', sent()[0])
        self.provider.now += 3600
        self.run_once()
        self.assertIs(sent()[0]['unchanged'], True)
        # The server could not confirm it, so the whole diary went: not "sem alteração".
        self.provider.now += 3600
        self.provider.forget = True
        self.run_once()
        self.assertNotIn('unchanged', sent()[0])

    def test_what_the_server_cannot_confirm_goes_whole_in_the_same_run(self):
        self.run_once()
        self.provider.now += 3600
        self.provider.forget = True
        self.assertEqual(self.run_once(), ['collect-unchanged', 'collect'])
        self.assertEqual(self.storage.queue(), [])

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
        self.assertEqual(self.run_once(), ['collect-unchanged'])

    def test_a_lost_or_unreadable_copy_means_a_whole_diary_and_a_new_copy(self):
        self.run_once()
        path = self.storage.directory / 'copy-frequency-13331.dpapi'
        self.assertTrue(path.exists())
        # The copy is encrypted: no student name or mark on disk.
        self.assertNotIn('ALUNO'.encode(), path.read_bytes())
        path.write_bytes(b'CFV2\0garbage')  # As after a restore or another Windows user.
        self.provider.now += 3600
        self.assertEqual(self.run_once(), ['collect'])
        self.assertEqual(self.storage.load_copy('frequency-13331')['contentHash'], self.provider.held)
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
