"""Two real processes using the same synthetic preference file."""
import multiprocessing
import tempfile
import unittest
from coletor.local_settings import LocalSettings


def save_competing(directory, gate, output, field, value):
    gate.wait(10)
    LocalSettings(directory).update(field, value)
    output.put('saved')


class SettingsConcurrencyTests(unittest.TestCase):
    def test_two_processes_saving_different_preferences_keep_both(self):
        # Each save reads the file and writes it whole: without the lock between processes, the
        # second one would put back what it read before the first wrote.
        changes = [('theme', 'dark'), ('browser', {'visible': True})]
        with tempfile.TemporaryDirectory() as directory:
            ctx = multiprocessing.get_context('spawn')
            gate, output = ctx.Event(), ctx.Queue()
            processes = [ctx.Process(target=save_competing, args=(directory, gate, output, *change)) for change in changes]
            try:
                for process in processes: process.start()
                gate.set()
                self.assertEqual([output.get(timeout=20) for _ in processes], ['saved', 'saved'])
                for process in processes:
                    process.join(20)
                    self.assertEqual(process.exitcode, 0)
                saved = LocalSettings(directory).read()['settings']
                self.assertEqual((saved['theme'], saved['browser']), ('dark', {'visible': True}))
            finally:
                for process in processes:
                    if process.is_alive(): process.terminate(); process.join(5)
                output.close()
