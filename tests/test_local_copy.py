"""The hashes shared with the Ecossistema and the short message for an unchanged diary."""
import unittest

from coletor.local_copy import (content_hash, incident_changes, incident_keys, is_current, schedule_hash,
                                unchanged_payload)

# The same reference values as tests/attendance/content-hash-v2.test.ts in the Ecossistema: if one
# side changes alone, every collection goes in full (safe, but the saving is lost).
CONTENT = {
    'classId': 7, 'sourceClassId': '13331', 'sourceClassLabel': '6A 2026 - MATUTINO', 'rosterComplete': True,
    'records': [{'recordKey': 'source:a', 'originalName': 'JOÃO DA CONCEIÇÃO', 'originalClass': '6A 2026 - MATUTINO'},
                {'recordKey': 'source:b', 'originalName': 'ÁGATA ÑANDU', 'originalClass': '6A 2026 - MATUTINO'}],
    'coverage': [{'recordKey': 'source:a', 'date': '2026-10-20', 'slots': [1, 2, 3, 4, 5, 6], 'complete': True},
                 {'recordKey': 'source:b', 'date': '2026-10-20', 'slots': [1, 2, 3, 4, 5, 6], 'complete': False}],
    'marks': [{'recordKey': 'source:a', 'date': '2026-10-20', 'slot': 2, 'mark': 'X'}],
}
SCHEDULE = {'classId': 7, 'sourceClassId': '13331', 'sourceClassLabel': '6A 2026 - MATUTINO',
            'lessons': [{'weekday': 2, 'slot': 1, 'subject': 'CIENCIAS'},
                        {'weekday': 1, 'slot': 1, 'subject': 'ATIVIDADE DE VIDA DIÁRIA / PRÁTICA'}]}


class LocalCopyTests(unittest.TestCase):
    def test_content_hash_matches_the_ecossistema(self):
        payload = {'operation': 'collect', 'requestId': 'x', 'fencingToken': 3, 'observedAt': 'now', **CONTENT}
        # Only the diary counts: when or by whom it was read never changes the hash.
        self.assertEqual(content_hash(payload), 'ejvrOzgythGCyeAvblqIQp41cxV93nD11YHa99P6I6U')

    def test_schedule_hash_matches_the_ecossistema_in_any_order(self):
        self.assertEqual(schedule_hash(SCHEDULE), 'gvV54qYzWAbdp_6ZJk6hsRABYj-Vzb2dYc0XiRmTD6k')
        reversed_lessons = {**SCHEDULE, 'lessons': list(reversed(SCHEDULE['lessons']))}
        self.assertEqual(schedule_hash(reversed_lessons), 'gvV54qYzWAbdp_6ZJk6hsRABYj-Vzb2dYc0XiRmTD6k')

    def test_unchanged_payload_keeps_every_guard_and_drops_coverage_and_marks(self):
        payload = {'operation': 'collect', 'academicYear': 2026, 'requestId': 'old', 'fencingToken': 3,
                   'expectedRevision': 5, 'sourceVersion': 'sha256:' + 'a' * 64, 'observedAt': '2026-10-22T10:00:00Z',
                   **CONTENT}
        brief = unchanged_payload(payload, 'h' * 43, 'new')
        self.assertEqual(brief['operation'], 'collect-unchanged')
        self.assertEqual(brief['requestId'], 'new')
        self.assertEqual(brief['contentHash'], 'h' * 43)
        self.assertNotIn('coverage', brief)
        self.assertNotIn('marks', brief)
        for field in ('fencingToken', 'expectedRevision', 'sourceVersion', 'observedAt', 'records', 'classId'):
            self.assertEqual(brief[field], payload[field])

    def test_a_copy_is_current_only_for_the_same_class_content_and_day(self):
        payload = {'classId': 7, 'sourceClassId': '13331'}
        copy = {'classId': 7, 'sourceClassId': '13331', 'contentHash': 'h', 'fullOn': '2026-10-22'}
        self.assertTrue(is_current(copy, payload, 'h', '2026-10-22'))
        self.assertFalse(is_current(copy, payload, 'other', '2026-10-22'))
        self.assertFalse(is_current(copy, payload, 'h', '2026-10-23'))  # A new day goes in full once.
        self.assertFalse(is_current({**copy, 'classId': 8}, payload, 'h', '2026-10-22'))
        self.assertFalse(is_current(None, payload, 'h', '2026-10-22'))  # No copy (formatted PC): in full.


if __name__ == '__main__':
    unittest.main()


def incident_student(student='101', class_id=7, name='ÁGATA ÑANDU', **incidents):
    return {'sourceStudentId': student, 'name': name, 'classId': class_id,
            'sourceClassLabel': None if class_id is None else '6A 2026 - MATUTINO',
            'incidents': [{'sourceIncidentId': number[1:], 'kind': 'ADVERTÊNCIA', 'date': '2026-02-23',
                           'sourceClassLabel': '6A 2026 - MATUTINO', 'leave': None, 'description': text}
                          for number, text in incidents.items()]}


class IncidentCopyTests(unittest.TestCase):
    """Owner decision 19/12/2026: only the incidents that entered or were corrected go."""

    def setUp(self):
        self.students = [incident_student(n9001='Primeira.', n9002='Segunda.'), incident_student('102', n9003='Terceira.')]
        self.keys = incident_keys(self.students)
        self.copy = {'year': 2026, 'fullOn': '2026-12-19', 'complete': True, 'items': dict(self.keys), 'unresolved': 0}

    def changes(self, students=None, read_whole=True, **copy):
        students = self.students if students is None else students
        return incident_changes({**self.copy, **copy}, students, incident_keys(students), read_whole, 2026, '2026-12-19')

    def test_one_key_per_incident_that_follows_its_content_and_its_student(self):
        self.assertEqual(sorted(self.keys), ['9001', '9002', '9003'])
        self.assertEqual(len(set(self.keys.values())), 3)
        edited = incident_keys([incident_student(n9001='Primeira.', n9002='Segunda, corrigida.')])
        self.assertEqual(edited['9001'], self.keys['9001'])
        self.assertNotEqual(edited['9002'], self.keys['9002'])
        # The Ecossistema links each incident through the student's name and class: a change sends it again.
        for other in (incident_student(name='AGATA NANDU', n9001='Primeira.'), incident_student(class_id=None, n9001='Primeira.')):
            self.assertNotEqual(incident_keys([other])['9001'], self.keys['9001'])

    def test_nothing_goes_when_nothing_changed(self):
        self.assertEqual(self.changes(), [])

    def test_only_the_new_and_the_edited_incidents_of_each_student_go(self):
        students = [incident_student(n9001='Primeira.', n9002='Segunda, corrigida.'), incident_student('102', n9003='Terceira.'),
                    incident_student('103', n9004='Quarta.')]
        self.assertEqual([(s['sourceStudentId'], [i['sourceIncidentId'] for i in s['incidents']]) for s in self.changes(students)],
                         [('101', ['9002']), ('103', ['9004'])])

    def test_the_whole_year_goes_without_a_copy_of_today_and_of_this_year(self):
        for copy in ({'fullOn': '2026-12-18'}, {'year': 2025}, {'items': None}, {'unresolved': 1}, {'unresolved': None}):
            self.assertIsNone(self.changes(**copy), copy)
        self.assertIsNone(incident_changes(None, self.students, self.keys, True, 2026, '2026-12-19'))

    def test_an_incident_gone_sends_the_whole_year_only_from_a_complete_reading(self):
        fewer = self.students[:1]
        self.assertIsNone(self.changes(fewer))
        self.assertEqual(self.changes(fewer, read_whole=False), [])
        # The last whole year was incomplete: a complete reading sends it again, an incomplete one compares.
        self.assertIsNone(self.changes(complete=False))
        self.assertEqual(self.changes(read_whole=False, complete=False), [])
