"""A wait of the scheduler always ends: one that nothing can consume held back the quiet checks and
the automatic update of a computer that was waiting for a person (19/12/2026)."""
from datetime import datetime, timedelta
import unittest
from zoneinfo import ZoneInfo

from coletor.manual_session import SessionError

import test_frequency_runtime as base


class WaitsEndTests(unittest.TestCase):
    setUp = base.RuntimeTests.setUp

    def agenda_now(self):
        """An agenda with a time at this very minute."""
        now = datetime.fromtimestamp(self.provider.now, ZoneInfo('America/Bahia'))
        agenda = base.schedule()
        for rule in agenda['rules']:
            if rule['weekday'] == (now.weekday() + 1) % 7 and rule['shift'] == 'matutino':
                rule.update(enabled=True, times=[now.strftime('%H:%M')])
        self.provider.shared_schedule = agenda
        return now

    def test_a_retry_left_by_the_button_runs_after_the_school_year(self):
        self.storage.enable()
        self.storage.save_credential('synthetic@example.invalid', 'synthetic')
        now = self.agenda_now()
        self.provider.last_school_day = (now.date() - timedelta(days=1)).isoformat()
        catalog = self.source.operational_catalog
        def expired(storage): raise SessionError('SOURCE_LOGIN_REQUIRED')
        self.source.operational_catalog = expired
        self.runtime.collect()  # The button, with the Smecel session expired.
        self.assertIsNotNone(self.runtime._login_retry)
        self.source.operational_catalog = catalog
        self.provider.now += 30
        self.runtime.tick()
        with self.runtime._operation: pass  # The retry runs on its own thread: wait for it.
        self.assertIsNone(self.runtime._login_retry)
        self.assertIn('login-retry', [entry['kind'] for entry in self.runtime.recent_history(20)])

    def test_a_computer_waiting_for_a_login_stays_quiet_and_may_update(self):
        self.agenda_now()
        self.runtime._error(SessionError('SOURCE_LOGIN_FAILED'))  # The Smecel refused the saved password.
        self.runtime.tick()  # The time's own minute: kept for after the login.
        self.assertTrue(self.runtime._pending_slots)
        self.provider.now += 2 * 3600
        self.runtime._fresh()
        self.assertTrue(self.runtime._quiet(self.provider.now))
        self.assertTrue(self.runtime.update_allowed())
        # The time is still kept: it runs once someone signs in.
        self.runtime.source_ready()
        self.assertFalse(self.runtime._quiet(self.provider.now))

    def test_a_pause_leaves_no_wait_behind(self):
        self.runtime._login_retry = {'shifts': None}
        self.runtime._standby = {'shifts': {'matutino'}, 'since': self.provider.now, 'day': None}
        self.runtime._login_missed, self.runtime._report_pending = {'slot'}, 'slot'
        self.runtime.local_pause(True)
        self.assertEqual((self.runtime._login_retry, self.runtime._standby, self.runtime._login_missed, self.runtime._report_pending),
                         (None, None, set(), None))


if __name__ == '__main__':
    unittest.main()
