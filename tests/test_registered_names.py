"""A new area of collection brings a history fact and a local copy of its own. Each has a list its
name must be on, and a name left out fails silently: the fact is never written (history.record) and
the copy is never saved, so the area is sent whole at every run (runtime_core._save_copy)."""
from pathlib import Path
import re
import unittest

from coletor.history import KINDS
from coletor.protected_storage import COPY_PREFIX, COPY_PURPOSE

SOURCES = '\n'.join(path.read_text(encoding='utf-8') for path in (Path(__file__).parents[1] / 'app' / 'coletor').glob('*.py'))


class RegisteredNamesTests(unittest.TestCase):
    def test_every_fact_the_code_records_is_a_known_kind(self):
        recorded = set(re.findall(r"_history\.record\('([a-z-]+)'", SOURCES))
        self.assertGreater(len(recorded), 15)
        self.assertEqual(recorded - KINDS, set())

    def test_every_local_copy_the_code_keeps_has_an_accepted_name(self):
        kept = set(re.findall(r"_(?:save|load)_copy\('([a-z-]+)'", SOURCES))
        self.assertGreater(len(kept), 3)
        # A class's copy carries its Smecel id after the dash, and a student list's its year.
        refused = {name for name in kept if not COPY_PURPOSE.fullmatch(COPY_PREFIX + name + ('1' if name.endswith('-') else ''))}
        self.assertEqual(refused, set())


if __name__ == '__main__':
    unittest.main()
