"""Two school years beside each other (owner decisions of 22 and 23/12/2026): the Ecossistema says what
to read of each, the frequency works in one and the student list may be of two. All synthetic."""
from datetime import datetime
import threading
import unittest
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from coletor.class_catalog import OtherYear
from coletor.device_provider import FrequencyError
from coletor.manual_session import SessionError
from coletor.run_report import report_hash

import test_frequency_runtime as base
from test_student_report import line, rows_from_workbook, xlsx

CLASSES = {2026: ('13331', 10, '6A 2026 - MATUTINO'), 2027: ('14441', 20, '6A 2027 - MATUTINO')}  # Smecel id, Centro id, name.


class YearsProvider(base.Provider):
    """An Ecossistema with a line, a concession and an agenda per year, as attendance.school_state_v2."""
    def __init__(self):
        super().__init__()
        self.years = {}  # year: [its list is read, how its frequency is].
        self.fences, self.busy, self.paused_years, self.agendas, self.applied, self.outcomes = {}, set(), set(), {}, {}, {}

    def frequency_request(self, payload):
        operation, year = payload['operation'], payload['academicYear']
        if year not in self.years: self.requests.append(payload); raise FrequencyError('year-closed')
        if operation == 'status':
            self.requests.append(payload)
            source_id, class_id, name = CLASSES[year]
            return {'contractVersion': 2, 'state': 'ready', 'academicYear': year, 'serverTime': base.stamp(self.now),
                    'reading': self.years[year][1],
                    'years': [{'academicYear': y, 'report': report and y not in self.paused_years, 'reading': reading}
                              for y, (report, reading) in self.years.items()],
                    'classes': [{'classId': class_id, 'sourceClassLabel': name, 'shift': 'matutino', 'revision': 0}],
                    'settings': {'revision': year, 'paused': year in self.paused_years, 'schedule': self.shared_schedule,
                                 'reportSchedule': self.agendas.get(year)},
                    'studentReport': {'rows': len(self.applied[year])} if year in self.applied else None}
        if operation == 'receipt': return super().frequency_request(payload)
        result = {'contractVersion': 2, 'state': 'committed', 'operation': operation, 'requestId': payload['requestId']}
        if operation == 'lease':
            self.requests.append(payload)
            if year in self.busy: raise FrequencyError('lease-busy')
            self.fences[year] = self.fences.get(year, year * 10) + 1  # One year's never fits the other.
            return {**result, 'fencingToken': self.fences[year], 'expiresAt': base.stamp(self.now + 300)}
        if operation == 'save-report-settings':
            self.requests.append(payload)
            if payload['expectedRevision'] != year: raise FrequencyError('revision-conflict')
            return {**result, 'settingsRevision': year + 1}
        self.requests.append(payload)
        if payload['fencingToken'] != self.fences.get(year): raise FrequencyError('lease-fenced')
        if operation.startswith('student-report'):
            if operation == 'student-report-collect': self.applied[year] = payload['rows']
            elif year not in self.applied: raise FrequencyError('payload-required')
            result.update(changed=operation == 'student-report-collect', outcome=self.outcomes.get(year, 'applied'), rows=1)
        elif operation == 'schedule-collect': result.update(classes=[{'classId': c['classId'], 'changed': True} for c in payload['classes']])
        elif self.years[year][1] == 'closed': raise FrequencyError('year-closed')
        elif operation == 'collect':
            result.update(classId=payload['classId'], revision=1, receivedAt=base.stamp(self.now), resolvedRecords=1,
                          unresolvedRecords=0, conflicts=0)
        elif operation == 'classes-unchanged':
            result.update(classes=[{'classId': c['classId'], 'receivedAt': base.stamp(self.now), 'resolvedRecords': 1, 'conflicts': 0}
                                   for c in payload['classes']])
        elif operation == 'incident-collect': result.update(incidents=0, changed=False, unresolvedStudents=0)
        elif operation in {'heartbeat', 'release'}:
            result.update(fencingToken=payload['fencingToken'], expiresAt=base.stamp(self.now + 100))
        self.results[payload['requestId']] = result
        return result


class YearsSource(base.Source):
    """A Smecel with a class list, a diary and a student report for each year."""
    def __init__(self):
        super().__init__()
        self.catalogs, self.reports, self.on_report = [], [], {}
        self.smecel_year, self.grids, self.grid_reads = 2026, {}, 0  # What grade.php shows.

    def operational_catalog(self, storage, year):
        self.catalogs.append(year)
        source_id, _, name = CLASSES[year]
        return {'selected_class_ids': [source_id], 'unavailable_class_ids': [], 'catalog': {'scope': {'year': year}, 'classes': [
                {'class_id': source_id, 'year': year, 'name': name, 'shift': 'matutino'}]}}

    def operational_capture(self, class_id):
        value = super().operational_capture(class_id)
        year, name = next((y, name) for y, (source_id, _, name) in CLASSES.items() if source_id == class_id)
        value['snapshot'].update(year=year, class_id=class_id, records=[])
        value['snapshot']['students'][0]['original_class'] = name
        return value

    def operational_year_classes(self, year):
        source_id, _, name = CLASSES[year]
        return [{'class_id': source_id, 'year': year, 'name': name, 'shift': 'matutino'}]

    def operational_schedule(self, class_ids):
        self.grid_reads += 1
        if CLASSES[self.smecel_year][0] not in class_ids: raise SessionError('SOURCE_READ_FAILED', OtherYear.reason)
        return self.grids

    def operational_student_report(self, year):
        self.reports.append(year)
        self.on_report.get(year, lambda: None)()
        return {'rows': rows_from_workbook(xlsx([line()] * (year - 2025)))}


class SchoolYearsTests(unittest.TestCase):
    def setUp(self):
        base.RuntimeTests.setUp(self)
        self.provider, self.source = YearsProvider(), YearsSource()
        self.runtime._provider, self.runtime._source = self.provider, self.source
        self.finished = []
        self.runtime._on_finished = self.finished.append
        # January: the frequency of 2026 is over, 2027 was created and its classes did not begin.
        self.provider.years = {2026: [False, 'button'], 2027: [True, 'closed']}

    def asked(self, *operations): return [(r['operation'], r['academicYear']) for r in self.provider.requests if r['operation'] in operations]
    def facts(self, *kinds): return [e for e in reversed(self.runtime.recent_history(100)) if e['kind'] in kinds]

    def agenda_now(self):
        """The report's agenda with a time at this very minute."""
        now = datetime.fromtimestamp(self.provider.now, ZoneInfo('America/Bahia'))
        wall = now.strftime('%H:%M')
        return {'timezone': 'America/Bahia', 'enabled': True, 'every': 30, 'from': wall, 'to': wall, 'weekdays': [(now.weekday() + 1) % 7]}

    # ---- the student lists

    def test_in_december_both_lists_go_in_one_turn_each_with_its_own_year(self):
        self.provider.years[2026][0] = True
        status = self.runtime.collect_report()
        self.assertIsNone(status['report']['code'])
        self.assertEqual(self.asked('lease', 'student-report-collect'),
                         [('lease', 2026), ('student-report-collect', 2026), ('lease', 2027), ('student-report-collect', 2027)])
        self.assertEqual([len(self.provider.applied[y]) for y in (2026, 2027)], [1, 2])
        # The class list is the frequency's year's, and one browser serves both.
        self.assertEqual((self.source.catalogs, self.source.closed), ([2026, 2026], 1))
        self.assertEqual([(e['kind'], e['label']) for e in self.facts('report-started', 'report-finished')],
                         [(kind, year) for year in ('2026', '2027') for kind in ('report-started', 'report-finished')])
        # The same lists again: a copy each, and only the short messages go.
        self.runtime.collect_report()
        self.assertEqual(self.asked('student-report-unchanged'), [('student-report-unchanged', 2026), ('student-report-unchanged', 2027)])
        self.assertEqual(len(self.asked('student-report-collect')), 2)
        self.assertEqual(self.finished, [False, False])

    def test_in_january_only_the_new_year_s_list_goes_and_the_frequency_stays_in_the_old(self):
        self.runtime.collect_report()
        self.assertEqual(self.source.reports, [2027])
        self.assertEqual({r['academicYear'] for r in self.provider.requests if r['operation'] not in {'status'}}, {2027})
        status = self.runtime.public_status()
        self.assertEqual((status['year'], status['yearOver'], status['reportYears'], status['studentReport']), (2026, True, [2027], {'rows': 2}))
        self.assertEqual(status['settings']['revision'], 2026)
        # The button of the frequency reads the year that ended, with a concession of its own.
        self.assertEqual(self.runtime.collect()['state'], 'ready')
        self.assertEqual(self.asked('collect'), [('collect', 2026)])
        self.assertEqual(self.source.catalogs[-1], 2026)

    def test_another_computer_with_the_first_list_has_them_all(self):
        self.provider.years[2026][0] = True
        self.provider.busy = {2026}
        self.assertEqual(self.runtime.collect_report()['report']['code'], 'lease-busy')
        self.assertEqual((self.source.reports, self.source.catalogs, self.asked('lease')), ([], [], [('lease', 2026)]))
        self.assertEqual((self.facts('report-started', 'report-failed'), self.finished), ([], [False]))

    def test_a_list_that_fails_never_holds_back_the_other(self):
        self.provider.years[2026][0] = True
        def broken(): raise SessionError('SOURCE_READ_FAILED', 'smecel-timeout')
        self.source.on_report[2026] = broken
        status = self.runtime.collect_report()
        self.assertEqual(self.asked('student-report-collect'), [('student-report-collect', 2027)])
        self.assertEqual([(e['kind'], e['label']) for e in self.facts('report-failed', 'report-finished')],
                         [('report-failed', '2026'), ('report-finished', '2027')])
        self.assertEqual((status['report']['code'], self.finished), ('SOURCE_READ_FAILED', [True]))
        # A refused password is of the Smecel, not of a list: it is typed once.
        def refused(): raise SessionError('SOURCE_LOGIN_FAILED')
        self.source.on_report[2026] = refused
        self.source.reports.clear()
        self.runtime.collect_report()
        self.assertEqual((self.source.reports, self.runtime.public_status()['state']), ([2026], 'login-required'))

    def test_the_pause_of_one_year_never_stops_the_list_of_the_other(self):
        # Owner decision 23/12/2026: a school paused in the holidays would leave the new year unread.
        self.provider.paused_years = {2026}
        self.provider.agendas[2026] = self.agenda_now()
        started = threading.Event()
        read = self.runtime.collect_report
        self.runtime.collect_report = lambda _claimed=False: (read(_claimed=_claimed), started.set())
        self.runtime.tick()
        self.assertTrue(started.wait(5))
        self.assertEqual(self.asked('student-report-collect'), [('student-report-collect', 2027)])
        self.assertEqual(self.runtime.public_status()['state'], 'paused')  # The window goes on saying so.
        self.assertEqual(self.runtime.collect()['code'], 'paused')
        # Paused both, or the only one with a list: nothing is read.
        self.provider.paused_years = {2026, 2027}
        self.assertEqual(read()['report']['code'], 'paused')
        self.assertEqual(self.source.reports, [2027])

    def test_no_year_has_a_list_and_nothing_is_read(self):
        # January, before the school creates the next year.
        self.provider.years = {2026: [False, 'button']}
        self.provider.agendas[2026] = self.agenda_now()
        self.runtime.collect_report = Mock()
        self.runtime.tick()
        self.runtime.collect_report.assert_not_called()
        self.assertTrue(self.runtime._quiet(self.provider.now))
        del self.runtime.collect_report
        self.assertIsNone(self.runtime.collect_report()['report']['code'])
        self.assertEqual((self.source.catalogs, self.asked('lease'), self.runtime.public_status()['reportYears']), ([], [], []))

    def test_an_agenda_saved_while_the_other_year_s_list_is_read_is_of_the_year_shown(self):
        agenda = self.agenda_now()
        self.runtime._current()
        shown = self.runtime.public_status()['settings']['revision']
        self.source.on_report[2027] = lambda: self.runtime._mutation('save-report-settings', self.runtime._year, expectedRevision=shown,
                                                                     reportSchedule=agenda)
        self.assertIsNone(self.runtime.collect_report()['report']['code'])
        self.assertEqual(self.asked('save-report-settings'), [('save-report-settings', 2026)])
        self.assertEqual(self.runtime.public_status()['settings']['revision'], shown)

    def test_a_year_without_students_yet_sends_nothing_and_is_no_failure(self):
        self.source.operational_student_report = lambda year: {'rows': []}
        self.assertIsNone(self.runtime.collect_report()['report']['code'])
        self.assertEqual(self.asked('student-report-collect', 'student-report-unchanged'), [])
        self.assertEqual([(e['label'], e['code'], e['sent']) for e in self.facts('report-finished')], [('2027', 'REPORT_EMPTY', 0)])
        self.assertEqual(self.finished, [False])

    def test_a_list_waiting_for_the_conciliation_goes_whole_again(self):
        self.provider.outcomes[2027] = 'awaiting_relation'
        for _ in range(2): self.runtime.collect_report()
        self.assertEqual(len(self.asked('student-report-collect')), 2)
        self.assertEqual({e['code'] for e in self.facts('report-finished')}, {'REPORT_AWAITING_RELATION'})
        self.provider.outcomes.clear()
        for _ in range(2): self.runtime.collect_report()  # Applied: then the same one is only its hash.
        self.assertEqual((len(self.asked('student-report-collect')), len(self.asked('student-report-unchanged'))), (3, 1))
        self.assertEqual(self.storage.load_copy('student-report-2027')['contentHash'], report_hash(self.provider.applied[2027]))
        self.assertIsNone(self.storage.load_copy('student-report-2026'))

    # ---- the grid of a year created whose classes did not begin

    def test_the_grid_of_the_new_year_goes_with_its_list_before_the_classes_begin(self):
        sent = lambda: [r for r in self.provider.requests if r['operation'] == 'schedule-collect']
        steps = lambda: [(e['sent'], e['code']) for e in self.facts('schedule-sent')]
        # The Smecel still shows 2026: a wait, said as such, and nothing goes.
        self.assertIsNone(self.runtime.collect_report()['report']['code'])
        self.assertEqual((sent(), steps(), self.facts('failure'), self.finished), ([], [(0, 'SOURCE_OTHER_YEAR')], [], [False]))
        # It turned, and the school made no grid yet: nothing goes.
        self.source.smecel_year = 2027
        self.runtime.collect_report()
        self.assertEqual((sent(), len(steps())), ([], 1))
        # The first grid goes in the year's own concession; read at most once an hour.
        lessons = [{'weekday': 1, 'slot': 1, 'subject': 'DISCIPLINA'}]
        self.source.grids = {'14441': {'title': '6A', 'lessons': lessons}}
        self.runtime.collect_report()
        self.assertEqual(sent(), [])
        self.provider.now += 3600
        self.runtime.collect_report()
        self.assertEqual([(r['academicYear'], r['classes'][0]['classId'], r['classes'][0]['lessons']) for r in sent()], [(2027, 20, lessons)])
        # The same one again is only read; a changed one goes.
        for subject, count in (('DISCIPLINA', 1), ('OUTRA', 2)):
            self.source.grids = {'14441': {'title': '6A', 'lessons': [{**lessons[0], 'subject': subject}]}}
            self.provider.now += 3600
            self.runtime.collect_report()
            self.assertEqual(len(sent()), count)
        self.assertEqual((self.runtime.public_status()['year'], self.facts('failure', 'report-failed')), (2026, []))

    def test_the_grid_of_a_year_read_by_the_frequency_does_not_go_with_the_list(self):
        self.provider.years = {2026: [True, 'agenda']}
        self.runtime.collect_report()
        self.assertEqual((self.source.reports, self.source.grid_reads), ([2026], 0))

    # ---- the year the frequency works in

    def test_the_first_school_day_turns_the_frequency_to_the_new_year_by_itself(self):
        self.runtime._current()
        self.runtime._acquire(self.runtime._fresh())
        self.runtime._schedule_read_at[2026] = self.provider.now
        now = datetime.fromtimestamp(self.provider.now, ZoneInfo('America/Bahia'))
        self.provider.shared_schedule = base.schedule()
        for rule in self.provider.shared_schedule['rules']:
            if rule['weekday'] == (now.weekday() + 1) % 7 and rule['shift'] == 'matutino': rule.update(enabled=True, times=[now.strftime('%H:%M')])
        self.provider.years = {2026: [False, 'button'], 2027: [True, 'agenda']}
        self.provider.requests.clear()
        self.runtime.tick()
        with self.runtime._operation: pass  # The run goes on its own thread: wait for it.
        self.assertEqual(self.asked('collect'), [('collect', 2027)])
        # The year that ended is only asked once more, by the question that told of the new one.
        self.assertEqual([year for _, year in self.asked('status')].count(2026), 1)
        self.assertEqual({r['academicYear'] for r in self.provider.requests if r['operation'] != 'status'}, {2027})
        self.assertEqual(set(self.source.catalogs), {2027})
        status = self.runtime.public_status()
        self.assertEqual((status['year'], status['yearOver'], status['settings']['revision'], status['state']), (2027, False, 2027, 'ready'))
        self.assertNotIn('failure', [e['kind'] for e in self.runtime.recent_history(50)])

    def test_a_run_never_changes_year_halfway(self):
        self.provider.years[2026][1] = 'agenda'
        def turn(): self.provider.years = {2026: [False, 'button'], 2027: [True, 'agenda']}
        self.source.on_capture = turn
        self.assertEqual(self.runtime.collect()['state'], 'ready')
        self.assertEqual({r['academicYear'] for r in self.provider.requests}, {2026})
        self.assertEqual(self.runtime.collect()['year'], 2027)
        self.assertEqual(self.asked('collect'), [('collect', 2026), ('collect', 2027)])

    def test_a_year_the_school_removed_sends_it_back(self):
        self.provider.years = {2026: [False, 'button'], 2027: [True, 'agenda']}
        self.assertEqual(self.runtime._current()['academicYear'], 2027)
        self.provider.years = {2026: [False, 'button']}
        self.assertEqual(self.runtime._current()['academicYear'], 2026)
        # Removed while its list was about to be read: a wait, never a failure.
        self.runtime._current = lambda: {**self.runtime._fresh(), 'years': [{'academicYear': 2027, 'report': True, 'reading': 'closed'}]}
        self.assertEqual(self.runtime.collect_report()['report']['code'], 'year-closed')
        self.assertEqual((self.facts('report-failed', 'failure'), self.finished), ([], [False]))

    def test_a_notice_of_the_year_that_ended_does_not_hold_the_new_one(self):
        self.runtime._error(FrequencyError('source-invalid'))  # It waits for a person.
        self.provider.years = {2026: [False, 'button'], 2027: [True, 'agenda']}
        self.runtime._current()
        self.assertEqual((self.runtime._state, self.runtime._code), ('reserve', None))

    def test_a_batch_left_by_the_other_year_never_goes_in_this_one_s_concession(self):
        self.provider.years = {2026: [False, 'button'], 2027: [True, 'agenda']}
        self.runtime._current()
        self.runtime._acquire(self.runtime._fresh())
        token = self.runtime._lease['fencingToken']
        self.storage.enqueue({'operation': 'collect', 'academicYear': 2026, 'requestId': 'a' * 8, 'fencingToken': token, 'sourceClassId': '13331',
                              'classId': 10})
        self.runtime._drain(self.runtime._epoch)
        self.assertEqual(self.asked('collect', 'receipt'), [('receipt', 2026)])
        self.assertEqual(len(self.storage.queue()), 1)  # Kept until a receipt or the retention.

    # ---- a Smecel that has not turned to the year yet

    def test_a_class_list_of_another_year_is_waited_for(self):
        self.provider.years = {2026: [False, 'button'], 2027: [True, 'agenda']}
        self.storage.enable(); self.storage.save_credential('synthetic@example.invalid', 'synthetic')
        def other(storage, year): raise SessionError('lista', 'other-year')
        self.source.operational_catalog = other
        alerts = []
        self.runtime._on_alert = alerts.append
        status = self.runtime.collect()
        self.assertEqual((status['state'], status['code'], alerts), ('reserve', 'SOURCE_OTHER_YEAR', []))
        self.assertIsNone(self.runtime._login_retry)  # Signing in again brings the same page.
        self.assertEqual([e['code'] for e in self.facts('failure')], ['SOURCE_OTHER_YEAR'])
        self.runtime.collect()
        self.assertEqual(len(self.facts('failure')), 1)  # Said once, not at every time of the agenda.

    def test_a_grid_or_an_incident_list_of_another_year_is_no_failed_step(self):
        def other(year): raise SessionError('SOURCE_READ_FAILED', OtherYear.reason)
        self.source.operational_schedule = self.source.operational_incidents = other
        self.assertEqual(self.runtime.collect()['state'], 'ready')
        self.assertEqual([(e['kind'], e['code'], e['sent']) for e in self.facts('schedule-sent', 'incidents-sent')],
                         [('schedule-sent', 'SOURCE_OTHER_YEAR', 0), ('incidents-sent', 'SOURCE_OTHER_YEAR', 0)])
        self.assertEqual(self.facts('failure'), [])

    def test_a_year_without_incidents_yet_sends_nothing(self):
        self.source.operational_incidents = lambda year: {'none': True, 'complete': False, 'students': [], 'notices': []}
        self.runtime.collect()
        self.assertEqual(self.asked('incident-collect'), [])
        self.assertEqual([(e['sent'], e['unchanged']) for e in self.facts('incidents-sent')], [(0, True)])
        # With incidents of the year already sent, an empty list is a page that changed.
        self.storage.save_copy('incidents', {'year': 2026, 'items': {'9001': 'hash'}})
        self.runtime.collect()
        self.assertEqual([(e['label'], e['reason']) for e in self.facts('failure')], [('Ocorrências', 'unrecognized')])
        self.assertEqual(self.asked('incident-collect'), [])


if __name__ == '__main__':
    unittest.main()
