"""History grows by appending one line per event, keeps 30 days in its file and the newest facts in memory."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from coletor import history as module
from coletor.history import CollectorHistory


class HistoryAppendTests(unittest.TestCase):
    def test_a_month_stays_in_the_file_and_the_newest_facts_in_memory(self):
        # 19/12/2026: the file stopped at 2000 facts, under three school days of a leading computer.
        with tempfile.TemporaryDirectory() as directory:
            now = [1_800_000_000.0]
            log = CollectorHistory(directory, clock=lambda: now[0])
            total = module.RECENT_ENTRIES + 700
            for i in range(total):
                now[0] += 60; log.record('class-sent', label=f'T{i}', sent=1)
            self.assertEqual(log.path.read_text(encoding='utf-8').count('\n'), total)  # Appended only, nothing dropped.
            newest = log.recent(module.RECENT_ENTRIES)
            self.assertEqual((len(newest), newest[0]['label'], newest[-1]['label']), (module.RECENT_ENTRIES, f'T{total - 1}', 'T700'))
            # The window asks only for what came after the newest it has.
            self.assertEqual([e['label'] for e in log.recent(module.RECENT_ENTRIES, newest[2]['at'])], [f'T{total - 1}', f'T{total - 2}'])
            # A new opening reads the file once and holds the same newest facts.
            again = CollectorHistory(directory, clock=lambda: now[0])
            self.assertEqual(again.recent(module.RECENT_ENTRIES), newest)
            reads, read = [], again._read
            again._read = lambda: (reads.append(1), read())[1]
            now[0] += 60; again.record('collection-finished'); again.recent(5); again.recent(5)
            self.assertEqual(reads, [])  # Neither a new fact nor the window's polls read the file again.

    def test_a_file_past_its_ceiling_keeps_the_newest_facts(self):
        # Long incident notices at every run: the older half goes, never the newest.
        with tempfile.TemporaryDirectory() as directory:
            now = [1_800_000_000.0]
            log = CollectorHistory(directory, clock=lambda: now[0])
            self.addCleanup(setattr, module, 'MAX_FILE_BYTES', module.MAX_FILE_BYTES)
            module.MAX_FILE_BYTES = 256 * 1024
            notices = [{'name': 'ALUNA SINTETICA ' + 'X' * 100, 'classLabel': '6A', 'incident': '1',
                        'reason': 'motivo sintetico ' + 'y' * 140, 'sent': False}] * module.MAX_NOTICES
            lines, largest = 0, 0
            while lines < 200:
                now[0] += 1; lines += 1
                log.record('incidents-sent', sent=lines, notices=notices)
                largest = max(largest, log.path.stat().st_size)
            self.assertLessEqual(largest, module.MAX_FILE_BYTES)
            self.assertLess(log.path.read_text(encoding='utf-8').count('\n'), lines)  # The older ones went.
            now[0] += 1; log.record('collection-finished')
            newest = log.recent(3)
            self.assertEqual([e['kind'] for e in newest], ['collection-finished', 'incidents-sent', 'incidents-sent'])
            self.assertEqual(newest[1]['sent'], lines)
            # A new opening goes on appending after the newest.
            again = CollectorHistory(directory, clock=lambda: now[0])
            now[0] += 1; again.record('activated')
            self.assertEqual([e['kind'] for e in again.recent(2)], ['activated', 'collection-finished'])

    def test_an_unknown_mark_is_known_from_the_whole_file(self):
        with tempfile.TemporaryDirectory() as directory:
            now = [1_800_000_000.0]
            log = CollectorHistory(directory, clock=lambda: now[0])
            log.record('unknown-mark', code='Z', label='TURMA SINTETICA')
            for i in range(module.RECENT_ENTRIES + 5):
                now[0] += 60; log.record('class-sent', label='TURMA SINTETICA', sent=1)
            self.assertEqual(log.unknown_marks(), {'Z'})  # Past what memory holds, still in the file.
            self.assertEqual(CollectorHistory(directory, clock=lambda: now[0]).unknown_marks(), {'Z'})

    def test_survives_a_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            CollectorHistory(directory).record('resumed')
            log = CollectorHistory(directory)
            log.record('activated')
            self.assertEqual([e['kind'] for e in log.recent(5)], ['activated', 'resumed'])


if __name__ == '__main__':
    unittest.main()


class HistoryCursorAndRetentionTests(unittest.TestCase):
    def test_same_millisecond_events_get_distinct_increasing_times(self):
        with tempfile.TemporaryDirectory() as directory:
            log = CollectorHistory(directory, clock=lambda: 1_800_000_000.0)
            log.record('collection-started')
            newest = log.recent(1)[0]['at']
            log.record('collection-finished')  # Same millisecond.
            after = [e for e in log.recent(10) if e['at'] > newest]
            self.assertEqual([e['kind'] for e in after], ['collection-finished'])

    def test_retention_rewrites_the_file_at_most_hourly_not_at_every_event(self):
        # With 30 days in the file each new event pushed an old one past the retention and rewrote
        # the whole file: 59 rewrites for the 60 events of a day.
        with tempfile.TemporaryDirectory() as directory:
            now = [1_800_000_000.0]
            log = CollectorHistory(directory, clock=lambda: now[0])
            for hour in range(30 * 24):
                now[0] += 3600; log.record('class-sent', label='TURMA SINTETICA', sent=1)
            rewrites, replace = [], module.os.replace
            self.addCleanup(setattr, module.os, 'replace', replace)
            module.os.replace = lambda source, target: (rewrites.append(1), replace(source, target))[1]
            for _ in range(60):  # One run: an event a minute.
                now[0] += 60; log.record('class-sent', label='TURMA SINTETICA', sent=1)
            self.assertLessEqual(len(rewrites), 2)
            self.assertEqual(log.recent(1)[0]['kind'], 'class-sent')
            # What the window lists never includes a fact past the retention, rewritten or not.
            self.assertTrue(all(entry['at'] >= now[0] - module.RETENTION_SECONDS for entry in log.recent(module.RECENT_ENTRIES)))

    def test_facts_older_than_30_days_leave_the_file_itself(self):
        with tempfile.TemporaryDirectory() as directory:
            now = [1_800_000_000.0]
            log = CollectorHistory(directory, clock=lambda: now[0])
            for kind in ('paused', 'activated', 'collection-started'):
                log.record(kind)
            now[0] += module.RETENTION_SECONDS + 86_400
            CollectorHistory(directory, clock=lambda: now[0]).record('resumed')  # After a restart.
            physical = log.path.read_text(encoding='utf-8')
            self.assertNotIn('collection-started', physical)
            self.assertIn('resumed', physical)
