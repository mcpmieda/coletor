"""Synthetic source scope, consent, cancellation and privacy regressions."""
import json
from pathlib import Path
import asyncio
import re
import sys
import threading
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from test_class_catalog import observed
from coletor.class_catalog import catalog_from_observation, list_url
from coletor.demo import build_fixture
from coletor.manual_session import ManualSession, SessionError, allowed_request, captured_preview, matches_source, source_url
from coletor.manual_worker import BrowserWorker, WorkerError, worker_environment


def raw_fixture():
    return re.sub(r' data-(?:report|class-id|year|student-count|student-row|report-end)="[^"]*"', '',
                  build_fixture(include_edge_cases=False))


class Driver:
    def __init__(self):
        self.opened = False
        self.closed = False
        self.payload = {"url": source_url("11", 2026), "html": raw_fixture(), "password_form": False}

    def open(self, url):
        self.opened = True

    def discover(self, year):
        return catalog_from_observation(observed(year), year)

    def capture_selected(self, class_id, year, context_key):
        return self.payload

    def close(self):
        self.closed = True


class ManualSessionTests(unittest.TestCase):
    def setUp(self):
        self.driver = Driver()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.session = ManualSession(lambda: self.driver, self.directory.name)

    def opened(self):
        prepared = self.session.prepare_login(2026)
        self.session.open(prepared["generation"], True)
        return prepared["generation"]

    def listed(self):
        generation = self.opened()
        self.session.discover(generation, True)
        return generation

    def test_scope_is_numeric_and_exact_without_guessing_login_endpoint(self):
        for ct in ("TESTE-A", "01", "1&token=SECRET", "", 1, "1/other"):
            with self.subTest(ct=ct), self.assertRaises(SessionError):
                source_url(ct, 2026)
        for year in (True, "2026", 1999, 2101):
            with self.assertRaises(SessionError):
                source_url("13331", year)
        url = source_url("13331", 2026)
        self.assertTrue(matches_source(url, "13331", 2026))
        for bad in (url.replace("https:", "http:"), url.replace("www.smecel.com.br", "www.smecel.com.br.evil.test"),
                    url + "&ct=13331", url + "&token=SECRET", url + "#SECRET", url.replace("13331", "13332"),
                    url.replace("2026", "2025"), url.replace("www.", "SECRET@www.")):
            with self.subTest(url=bad):
                self.assertFalse(matches_source(bad, "13331", 2026))
        self.assertFalse(allowed_request("https://www.smecel.com.br:444/x"))
        self.assertFalse(allowed_request("https://www.smecel.com.br:notaport/x"))
        self.assertFalse(allowed_request("data:text/html,SECRET"))

    def test_prepare_and_invalid_consent_do_not_open_or_read(self):
        prepared = self.session.prepare_login(2026)
        self.assertFalse(self.driver.opened)
        for confirmation in (False, 1, "true", None):
            with self.assertRaises(SessionError):
                self.session.open(prepared["generation"], confirmation)
        self.assertFalse(self.driver.opened)
        self.session.open(prepared["generation"], True)
        with self.assertRaises(SessionError):
            self.session.discover(prepared["generation"], False)
        self.session.discover(prepared["generation"], True)
        with self.assertRaises(SessionError):
            self.session.capture_selected(prepared["generation"], "11", False)

    def test_a_read_diary_never_claims_identity_or_completeness_and_keeps_no_page(self):
        generation = self.listed()
        result = self.session.capture_selected(generation, "11", True)
        output = result["preview"]
        self.assertEqual(set(output), {"snapshot", "mode", "capture"})
        self.assertEqual(output["mode"], "manual")
        self.assertEqual(len(output["snapshot"]["students"]), 3)
        self.assertFalse(output["capture"]["identity_verified"])
        self.assertFalse(output["capture"]["roster_complete_verified"])
        self.assertEqual(output["capture"]["destination"], "local_memory")
        encoded = json.dumps(output)
        self.assertNotIn("Nascimento", encoded)
        self.assertNotIn("Filiação", encoded)
        self.assertNotIn("cookies", encoded)

    def test_login_wrong_scope_incomplete_and_synthetic_source_discard_result(self):
        generation = self.opened()
        for payload in ({**self.driver.payload, "password_form": True},
                        {**self.driver.payload, "url": source_url("12", 2026)},
                        {**self.driver.payload, "html": raw_fixture()[:1000]},
                        {**self.driver.payload, "html": build_fixture()},
                        {**self.driver.payload, "html": "<html>SECRET</html>"}):
            self.driver.payload = payload
            self.session.discover(generation, True)
            with self.assertRaises(SessionError) as caught:
                self.session.capture_selected(generation, "11", True)
            self.assertNotIn("SECRET", str(caught.exception))
            # The class list of the session is read again before the next diary.
            self.assertEqual(self.session.status()["state"], "awaiting_user")

    def test_replaced_generation_cannot_open_or_read(self):
        old = self.listed()
        new = self.session.prepare_login(2026)
        self.assertTrue(self.driver.closed)
        self.assertGreater(new["generation"], old)
        with self.assertRaises(SessionError):
            self.session.open(old, True)
        with self.assertRaises(SessionError):
            self.session.capture_selected(old, "11", True)

    def test_cancel_during_capture_rejects_late_result_and_closes_only_owned_driver(self):
        generation = self.listed()
        started, finish = threading.Event(), threading.Event()
        def delayed(class_id, year, context_key):
            started.set()
            finish.wait(5)
            return self.driver.payload
        self.driver.capture_selected = delayed
        results = []
        def read():
            try:
                results.append(self.session.capture_selected(generation, "11", True))
            except SessionError:
                results.append("discarded")
        thread = threading.Thread(target=read)
        thread.start()
        self.assertTrue(started.wait(5))
        self.session.close()
        finish.set()
        thread.join(5)
        self.assertEqual(results, ["discarded"])
        self.assertEqual(self.session.status()["state"], "closed")
        self.assertIsNone(self.session.status()["scope"])
        self.assertTrue(self.driver.closed)

    def test_a_session_folder_left_by_a_cut_run_is_removed_a_day_later(self):
        import os, time
        import coletor.manual_worker as worker
        parent = Path(self.directory.name) / "coletor-sessions"
        old, recent = parent / "old", parent / "recent"
        for folder in (old, recent): (folder / "profile").mkdir(parents=True)
        stale = time.time() - worker.STALE_SESSION_SECONDS - 60
        os.utime(old, (stale, stale))
        with patch("tempfile.tempdir", self.directory.name):
            with worker.session_folder() as made:
                # Another Coletor's session of now stays; the new one is the Coletor's own too.
                self.assertEqual((old.exists(), recent.exists(), Path(made).parent), (False, True, parent))

    def test_a_page_read_ends_by_itself_before_the_answer_s_limit(self):
        import contextlib, io
        import coletor.manual_worker as worker
        # The limit that closes the browser comes after the read's own, for each page read.
        for read in (worker.SCHEDULE_READ_SECONDS, worker.INCIDENTS_READ_SECONDS + worker.READ_GRACE_SECONDS, worker.REPORT_READ_SECONDS):
            self.assertLess(worker.PAGE_TIMEOUT_MS // 1000 + read, worker._answer_seconds(read))
        class Page:
            url = "https://www.smecel.com.br/sistema/escola/ocorrencias.php?ano=2026"
            async def goto(self, target): pass
        class Edge: page = Page()
        source = worker._SourcePage(Edge())
        async def never(): await asyncio.sleep(60)
        said = io.StringIO()
        async def read():
            # As the worker's own loop: a slow Smecel is an answer, and the browser stays.
            source._answer = lambda command: source.read_page(Page.url, lambda url: True, never, "incidents_unavailable", 0.05)
            with contextlib.redirect_stdout(said): await source.answer({})
        asyncio.run(read())
        self.assertEqual(json.loads(said.getvalue()), {"error": "smecel-timeout"})

    def test_a_worker_that_closed_itself_is_replaced_at_the_next_read(self):
        made = []
        class Dying(Driver):
            """As BrowserWorker: the answer to a diary times out, the worker closes itself and every
            later command finds it closed."""
            def __init__(self): super().__init__(); self.dead = False; made.append(self)
            def discover(self, year):
                if self.dead: raise WorkerError("session_closed", "browser-closed")
                return super().discover(year)
            def capture_selected(self, class_id, year, context_key):
                if len(made) > 1: return self.payload
                self.dead = True
                raise WorkerError("session_timeout", "worker-timeout")
            def login(self, email, password): return True
        class Storage:
            def load_credential(self): return {"email": "synthetic@example.invalid", "password": "synthetic"}
            def load_session(self): return None
        session = ManualSession(Dying, self.directory.name)
        catalog = session.operational_catalog(Storage(), 2026)
        with self.assertRaises(SessionError) as failed:
            session.operational_capture(catalog["selected_class_ids"][0])
        self.assertEqual(failed.exception.reason, "worker-timeout")
        self.assertTrue(made[0].closed)
        # What the run does next (FrequencyRun._read_failed): the list again, in a new browser.
        self.assertEqual(session.operational_catalog(Storage(), 2026)["selected_class_ids"], catalog["selected_class_ids"])
        self.assertEqual(len(made), 2)

    def test_cancel_before_browser_launch_prevents_network(self):
        worker = BrowserWorker()
        worker.close()
        with self.assertRaises(RuntimeError):
            worker.open(list_url(2026))
        self.assertIsNone(worker._process)
        self.assertIsNone(worker._temporary)

    def test_gui_launcher_uses_pipe_capable_sibling_interpreter_without_console(self):
        with patch('coletor.manual_worker.sys.executable', str(Path('portable') / 'pythonw.exe')):
            command = BrowserWorker()._command()
        self.assertEqual(Path(command[0]).name, 'python.exe')
        self.assertEqual(command[1:], ['-B', '-m', 'coletor.manual_worker'])

    def test_worker_does_not_inherit_cloud_secrets_or_debug_executable_overrides(self):
        with patch.dict('coletor.manual_worker.os.environ', {'GH_TOKEN': 'SYNTHETIC_ONLY',
                        'SONAR_TOKEN': 'SYNTHETIC_ONLY', 'NODE_OPTIONS': '--inspect',
                        'PLAYWRIGHT_NODEJS_PATH': 'untrusted', 'PYTHONPATH': 'untrusted'}, clear=True):
            environment = worker_environment('owned-temporary')
        self.assertFalse(any(key in environment for key in ('GH_TOKEN', 'SONAR_TOKEN', 'NODE_OPTIONS', 'PLAYWRIGHT_NODEJS_PATH')))
        self.assertEqual(environment['TMP'], 'owned-temporary')
        self.assertNotEqual(environment['PYTHONPATH'], 'untrusted')

    def test_verified_windows_job_retries_transient_access_denied_cleanup(self):
        """WinError 5 may linger briefly after a verified Edge process shutdown."""
        class Temporary:
            def __init__(self):
                self.calls = 0
                self.cleaned = False

            def cleanup(self):
                self.calls += 1
                if self.calls <= 2:
                    error = PermissionError("synthetic temporary handle still releasing")
                    error.winerror = 5
                    raise error
                self.cleaned = True

        worker = BrowserWorker()
        temporary = Temporary()
        worker._temporary = temporary
        worker.cleanup = {"verified": True, "remaining_processes": 0}
        with patch("coletor.manual_worker.time.sleep") as sleeper:
            worker.close()
        self.assertTrue(temporary.cleaned)
        self.assertIsNone(worker._temporary)
        self.assertEqual(worker._cleanup_errors, [5, 5])
        self.assertEqual(sleeper.call_count, 2)

    def test_unverified_windows_job_never_suppresses_access_denied(self):
        class Temporary:
            def __init__(self):
                self.calls = 0

            def cleanup(self):
                self.calls += 1
                error = PermissionError("synthetic access denied")
                error.winerror = 5
                raise error

        worker = BrowserWorker()
        temporary = Temporary()
        worker._temporary = temporary
        worker.cleanup = {"verified": False, "remaining_processes": 1}
        with patch("coletor.manual_worker.time.sleep") as sleeper:
            with self.assertRaises(PermissionError):
                worker.close()
        self.assertIs(worker._temporary, temporary)
        self.assertEqual(temporary.calls, 1)
        sleeper.assert_not_called()

    def test_persistent_access_denied_keeps_owned_temporary_for_retry(self):
        class Temporary:
            def __init__(self):
                self.calls = 0

            def cleanup(self):
                self.calls += 1
                error = PermissionError("synthetic persistent access denied")
                error.winerror = 5
                raise error

        worker = BrowserWorker()
        temporary = Temporary()
        worker._temporary = temporary
        worker.cleanup = {"verified": True, "remaining_processes": 0}
        with patch("coletor.manual_worker.time.sleep") as sleeper:
            with self.assertRaises(PermissionError):
                worker.close()
        self.assertIs(worker._temporary, temporary)
        self.assertEqual(temporary.calls, 9)
        self.assertEqual(worker._cleanup_errors, [5] * 9)
        self.assertEqual(sleeper.call_count, 8)

    def test_operational_failure_is_redacted_and_session_closed(self):
        def failed(_url):
            raise OSError("SECRET PASSWORD PATH")
        self.driver.open = failed
        generation = self.session.prepare_login(2026)["generation"]
        with self.assertRaises(SessionError) as caught:
            self.session.open(generation, True)
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertTrue(self.driver.closed)
        self.assertEqual(self.session.status()["state"], "closed")

    def test_failed_cleanup_retains_owned_driver_and_cannot_open_a_replacement(self):
        self.opened()
        def failure():
            raise OSError('SYNTHETIC_PRIVATE_PATH_DO_NOT_ECHO')
        self.driver.close = failure
        with self.assertRaises(SessionError) as caught:
            self.session.close()
        self.assertNotIn('SYNTHETIC_PRIVATE_PATH', str(caught.exception))
        self.assertTrue(self.session.status()['cleanup_pending'])
        with self.assertRaises(SessionError):
            self.session.prepare_login(2026)
        self.driver.close = lambda: None
        result = self.session.prepare_login(2026)
        self.assertFalse(result['cleanup_pending'])
        self.assertEqual(result['state'], 'prepared')


class PopupShutdownQaTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_delayed_close_and_fails_if_popup_remains(self):
        from scripts.check_manual_browser import wait_for_popup_shutdown

        class Context:
            pages = [object(), object()]

        context = Context()

        async def close_delayed_popup():
            await asyncio.sleep(0.2)
            context.pages.pop()

        async def pages(): return len(context.pages)
        closing = asyncio.create_task(close_delayed_popup())
        self.assertTrue(await wait_for_popup_shutdown(pages, timeout=1))
        await closing
        context.pages.append(object())
        self.assertFalse(await wait_for_popup_shutdown(pages, timeout=0.25))


if __name__ == "__main__":
    unittest.main()


class FailureReasonTests(unittest.TestCase):
    """Owner request 05/11/2026: every failure says what it was, never with page data."""

    def test_the_worker_has_longer_than_its_own_limits_before_being_taken_for_hung(self):
        # 40 s for both was less than the worker's worst case: a slow Smecel then cost the browser
        # and a new login ("worker-timeout") instead of one diary that "o Smecel demorou".
        import coletor.manual_worker as worker
        asked = {}
        driver = BrowserWorker()
        driver._rpc = lambda command, timeout=40: asked.update({command["command"]: timeout}) or {}
        driver.discover(2026)
        driver.capture_selected("13331", 2026, "context")
        list_limit = worker.PAGE_TIMEOUT_MS + worker.LIST_SETTLE_MS
        self.assertGreater(asked["list"] * 1000, list_limit)
        self.assertGreater(asked["capture"] * 1000, list_limit + worker.PAGE_TIMEOUT_MS)  # The list again, then the diary.
        # The diary request gives up by itself at the page limit, so the worker answers within it.
        self.assertIn(f"control.abort(), {worker.PAGE_TIMEOUT_MS})", worker.DIARY_JS)

    def test_the_worker_names_each_failure_by_a_short_code(self):
        from coletor.class_catalog import OtherYear
        from coletor.manual_worker import WORKER_REASONS, failure_kind
        class TimeoutError(Exception): pass  # The name Playwright gives its own.
        self.assertEqual(failure_kind(TimeoutError("Timeout 30000ms exceeded. SECRET")), "smecel-timeout")
        self.assertEqual(failure_kind(OSError("net::ERR_CONNECTION_RESET at https://x")), "network")
        self.assertEqual(failure_kind(ValueError("selected_class_unavailable")), "class-not-listed")
        self.assertEqual(failure_kind(ValueError("listing_changed")), "login-page")
        self.assertEqual(WORKER_REASONS[failure_kind(OtherYear("A lista é de outro ano."))], "other-year")
        self.assertEqual(failure_kind(RuntimeError("anything else")), "source_unavailable")

    def test_the_pipe_carries_the_reason_and_keeps_the_old_code(self):
        from coletor.manual_worker import WorkerError, WORKER_REASONS
        error = WorkerError("source_unavailable", WORKER_REASONS.get("smecel-timeout"))
        self.assertEqual((str(error), error.reason), ("source_unavailable", "smecel-timeout"))
        self.assertIsNone(WORKER_REASONS.get("not-a-code"))

    def test_a_login_page_or_a_strange_diary_say_so(self):
        url = source_url("13331", 2026)
        with self.assertRaises(SessionError) as caught:
            captured_preview({"url": "", "password_form": False, "html": ""}, "13331", 2026)
        self.assertEqual(caught.exception.reason, "login-page")
        with self.assertRaises(SessionError) as caught:
            captured_preview({"url": url, "password_form": True, "html": ""}, "13331", 2026)
        self.assertEqual(caught.exception.reason, "login-page")
        with self.assertRaises(SessionError) as caught:
            captured_preview({"url": url, "password_form": False, "html": "<html><body>outra página</body></html>"}, "13331", 2026)
        self.assertEqual(caught.exception.reason, "diary-structure")

    def test_an_unknown_reason_is_dropped(self):
        self.assertIsNone(SessionError("x", "SECRET TEXT").reason)
