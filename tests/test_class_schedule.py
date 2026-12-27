"""The weekly-grid adapter with synthetic classes (owner decision 22/10/2026); no real page."""
import unittest

from coletor.class_schedule import grade_url, matches_grade, schedule_from_observation

CLASSES = {'13331', '13332'}
DAYS = ['SEGUNDA', 'TERÇA', 'QUARTA', 'QUINTA', 'SEXTA']


def cell(name=None, *codes): return {'free': name is None, 'names': [] if name is None else [name], 'codes': list(codes)}
def row(slot, *cells): return [{'position': str(slot)}, *cells]


def page():
    return {'url': grade_url(), 'password_form': False, 'context_organization': True, 'context_school': True,
            'classes': {
        '13331': {'tables': 1, 'days': list(DAYS), 'rows': [
            row(1, cell('DISCIPLINA UM', '900'), cell('DISCIPLINA DOIS', '901'), cell('DISCIPLINA UM', '900'),
                cell('DISCIPLINA TRES', '900'), cell('DISCIPLINA UM', '900')),
            row(2, cell(), cell('DISCIPLINA DOIS', '901'), cell('PRÁTICA SINTÉTICA'), cell(), cell('DISCIPLINA TRES', '900'))],
            'teachers': [{'code': '901', 'name': 'PESSOA DOIS'}, {'code': '900', 'name': 'PESSOA UM'}]},
        '13332': {'tables': 1, 'days': list(DAYS), 'rows': [row(1, *[cell('DISCIPLINA UM', '900')] * 5)],
                  'teachers': [{'code': '900', 'name': 'PESSOA UM'}]}}}


class ClassScheduleTests(unittest.TestCase):
    def test_every_class_keeps_its_smecel_id_and_the_subject_exactly_as_stored(self):
        grids = schedule_from_observation(page(), CLASSES)
        self.assertEqual(set(grids), CLASSES)
        lessons = grids['13331']['lessons']
        # A free position ("VAGA") is left out: 10 positions, 2 free.
        self.assertEqual(len(lessons), 8)
        self.assertEqual(lessons[0], {'weekday': 1, 'slot': 1, 'subject': 'DISCIPLINA UM'})
        self.assertNotIn((1, 2), {(l['weekday'], l['slot']) for l in lessons})
        # The accent is the Smecel's own; nothing is added or taken away.
        self.assertIn({'weekday': 3, 'slot': 2, 'subject': 'PRÁTICA SINTÉTICA'}, lessons)
        self.assertEqual(len(grids['13332']['lessons']), 5)

    def test_each_subject_goes_once_with_its_teacher_in_one_order(self):
        value = page()
        teachers = schedule_from_observation(value, CLASSES)['13331']['teachers']
        # The subject without a teacher is in the grid and not here.
        self.assertEqual(teachers, [{'subject': 'DISCIPLINA DOIS', 'sourceId': '901', 'name': 'PESSOA DOIS'},
                                    {'subject': 'DISCIPLINA TRES', 'sourceId': '900', 'name': 'PESSOA UM'},
                                    {'subject': 'DISCIPLINA UM', 'sourceId': '900', 'name': 'PESSOA UM'}])
        value['classes']['13331']['teachers'].reverse()
        self.assertEqual(schedule_from_observation(value, CLASSES)['13331']['teachers'], teachers)
        # Two teachers of the same subject are two entries.
        value['classes']['13332']['rows'][0][1] = cell('DISCIPLINA UM', '902')
        value['classes']['13332']['teachers'].append({'code': '902', 'name': 'PESSOA TRES'})
        self.assertEqual([t['sourceId'] for t in schedule_from_observation(value, CLASSES)['13332']['teachers']], ['900', '902'])

    def test_a_class_whose_grid_was_not_made_yet_is_left_out_and_the_others_go(self):
        # In a new year the school makes them one by one: no table, or one with every position free.
        value = page()
        empty = {'tables': 0, 'days': [], 'rows': [], 'teachers': []}
        value['classes']['13332'] = empty
        self.assertEqual(set(schedule_from_observation(value, CLASSES)), {'13331'})
        value['classes']['13331'] = {'tables': 1, 'days': list(DAYS), 'teachers': [],
                                     'rows': [row(n, *[cell()] * 5) for n in range(1, 7)]}
        self.assertEqual(schedule_from_observation(value, CLASSES), {})

    def test_only_the_grid_page_itself_is_recognized(self):
        self.assertTrue(matches_grade(grade_url()))
        for url in (grade_url() + '?turma=1', grade_url() + '#x', 'https://example.com/sistema/escola/grade.php',
                    grade_url().replace('grade.php', 'turmaListar.php'), None):
            self.assertFalse(matches_grade(url), url)

    def test_anything_outside_the_recognized_structure_rejects_the_whole_reading(self):
        block = lambda v: v['classes']['13331']
        cases = {
            'another page': lambda v: v.update(url=grade_url() + '?ano=2025'),
            'login form': lambda v: v.update(password_form=True),
            'another school': lambda v: v.update(context_school=False),
            'another organization': lambda v: v.update(context_organization=False),
            'a class missing': lambda v: v['classes'].pop('13331'),
            'a class not asked for': lambda v: v['classes'].update({'99': block(v)}),
            'two tables': lambda v: block(v).update(tables=2),
            'weekend': lambda v: block(v).update(days=DAYS + ['SÁBADO']),
            'days out of order': lambda v: block(v).update(days=list(reversed(DAYS))),
            'no lessons': lambda v: block(v).update(rows=[]),
            'seventh lesson': lambda v: block(v).update(rows=[row(n, *[cell('X')] * 5) for n in range(1, 8)]),
            'position out of order': lambda v: block(v)['rows'][1][0].update(position='3'),
            'short row': lambda v: block(v)['rows'][0].pop(),
            'two subjects in one lesson': lambda v: block(v)['rows'][0][1].update(names=['A', 'B']),
            'free with a subject': lambda v: block(v)['rows'][0][1].update(free=True),
            'empty subject': lambda v: block(v)['rows'][0][1].update(names=['']),
            'subject too long': lambda v: block(v)['rows'][0][1].update(names=['A' * 121]),
            'not free and empty': lambda v: block(v)['rows'][1][1].update(free=False),
            'a teacher not listed': lambda v: block(v)['rows'][0][1].update(codes=['999']),
            'no codes': lambda v: block(v)['rows'][0][1].pop('codes'),
            'no teachers list': lambda v: block(v).pop('teachers'),
            'a teacher twice': lambda v: block(v)['teachers'].append({'code': '900', 'name': 'OUTRA PESSOA'}),
            'odd code': lambda v: block(v)['teachers'].append({'code': 'x', 'name': 'PESSOA'}),
            'no name': lambda v: block(v)['teachers'][0].update(name=''),
        }
        for name, change in cases.items():
            with self.subTest(name):
                observation = page()
                change(observation)
                with self.assertRaises(ValueError):
                    schedule_from_observation(observation, CLASSES)
        for value in (None, [], 'grade', {'error': 'page_changed'}):
            with self.subTest(value), self.assertRaises(ValueError):
                schedule_from_observation(value, CLASSES)


if __name__ == '__main__':
    unittest.main()
