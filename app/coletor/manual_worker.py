"""External Edge worker without the desktop bridge. Private, transient IPC."""
import asyncio
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from .limits import MAX_HTML_BYTES, MAX_REQUEST_BYTES, MAX_NODES
from .origin_proxy import OriginProxy, verify_proxy

# Since 10/2026 Smecel renders the class list with jQuery from code.jquery.com.
# The isolated Edge never contacts that CDN: this exact URL is answered from a
# bundled copy whose SHA-256 equals the official SRI (sha256-8WqyJLuW...).
# Every other third-party request stays blocked.
VENDORED_SCRIPTS = {
    "https://code.jquery.com/jquery-2.1.4.min.js": (
        "jquery-2.1.4.min.js", "f16ab224bb962910558715c82f58c10c3ed20f153ddfaa199029f141b5b0255c"),
}
VENDOR_DIR = Path(__file__).resolve().parents[1] / "assets" / "vendor"


def vendored_script(url):
    """Bytes for an approved CDN script, or None. A mismatching file is refused."""
    entry = VENDORED_SCRIPTS.get(url)
    if entry is None:
        return None
    import hashlib
    try:
        body = (VENDOR_DIR / entry[0]).read_bytes()
    except OSError:
        return None
    return body if hashlib.sha256(body).hexdigest() == entry[1] else None


class WorkerError(RuntimeError):
    """A failed request to the isolated Edge. str() keeps the old code; reason says what happened
    (owner request 05/11/2026: every failure says what it was), from REASONS only."""
    def __init__(self, code, reason=None):
        super().__init__(code)
        self.reason = reason


# What the worker reports (its "error" field), as the reason shown in Registros.
WORKER_REASONS = {
    "smecel-timeout": "smecel-timeout", "network": "network", "class-not-listed": "class-not-listed",
    "login-page": "login-page", "page_changed": "page-changed", "report_too_large": "too-large",
    "transport_limit": "too-large", "schedule_unavailable": "login-page", "incidents_unavailable": "login-page",
    "report_unavailable": "login-page", "schedule_incomplete": "unrecognized", "other-year": "other-year",
}


def failure_kind(error):
    """The worker's own reading of an exception: a short code, never its message."""
    text = str(error)
    if type(error).__name__ == "TimeoutError":
        return "smecel-timeout"  # The Edge waited its whole limit for the Smecel page.
    if "net::ERR_" in text:
        return "network"
    if isinstance(error, ValueError) and text == "selected_class_unavailable":
        return "class-not-listed"
    if isinstance(error, ValueError) and text == "listing_changed":
        return "login-page"  # The list redirected: the Smecel session ended.
    if getattr(error, "reason", None) == "other-year":
        return "other-year"  # class_catalog.OtherYear.
    return "source_unavailable"


NO_PRINT_JS ="""Object.defineProperty(globalThis, 'print', {configurable: false, writable: false, value: () => undefined});"""

# The list is rendered once a row carries a class link; the placeholder rows
# shown while it loads have none. Independent of column count or order. Stop
# waiting as soon as the outcome is known: rows, or a login form that will never
# render them (an expired session used to wait the full 20 s timeout).
LIST_SETTLED_JS = """() => !!document.querySelector('#tbodyTurmas tr a[href*="vinculoAlunoExibirTurma.php"], input[type="password"]')"""

# Reading pages need no pictures, fonts or media. Aborting them keeps the six
# HTTP/1.1 connections free for the list request and the diary itself. This
# only refuses more: the allowed origin and every other block stay unchanged.
READ_PATHS = ("/sistema/escola/turmaListar.php", "/sistema/escola/diario_frequencia.php", "/sistema/escola/grade.php",
              "/sistema/escola/ocorrencias.php")
READ_SKIPPED_TYPES = {"image", "font", "media"}
# A list validated in this session is reused for the following diaries while
# the worker alone navigated the window, and for at most this many seconds.
CATALOG_REUSE_SECONDS = 300
LIST_PAGE_REUSE_SECONDS = 60
# One command line of the private pipe after the first. The longest is the login: a 254-character
# e-mail and a 256-character password, each character up to 12 in JSON ("\ud83d\ude00").
MAX_COMMAND_CHARS = 8192


def reading_page_asset(request):
    if request.resource_type not in READ_SKIPPED_TYPES:
        return False
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(request.frame_url)
    except Exception:
        return False
    return parts.scheme == "https" and parts.hostname == "www.smecel.com.br" and parts.path in READ_PATHS

# Clone only the documented report container; never serialize login inputs. `document` is the one
# the browser parsed from the diary's own text (DIARY_JS); `url` is where it came from.
CLEAN_JS = """(document, url) => {
  const password_form = !!document.querySelector('input[type="password"]');
  const containers = document.querySelectorAll('div.container-fluid');
  if (password_form || containers.length !== 1 || document.querySelectorAll('*').length > NODE_LIMIT) return {url, password_form, html: ''};
  const clone = containers[0].cloneNode(true);
  // Birth date, filiation and enrolment date are never captured. A student with one more field
  // after the five known ones (a transfer, two to four per class) kept all three until 17/11/2026.
  for (const small of clone.querySelectorAll('.ls-box1 small')) {
    const fields = small.querySelectorAll('strong');
    if (fields.length >= 5) for (const index of [1, 2, 4]) fields[index].textContent = '[não capturado]';
  }
  clone.querySelectorAll('script,style,form,input,textarea,select,button,iframe,object,embed,link,meta,video,audio,img').forEach(n => n.remove());
  for (const n of [clone, ...clone.querySelectorAll('*')]) {
    for (const a of [...n.attributes]) if (!['class','style','colspan','rowspan'].includes(a.name)) n.removeAttribute(a.name);
    if (n.hasAttribute('style')) {
      const pageBreak = n.style.pageBreakAfter;
      n.removeAttribute('style');
      if (pageBreak === 'always') n.setAttribute('style', 'page-break-after:always');
    }
  }
  const html = '<html><body>' + clone.outerHTML + '</body></html>';
  if (new TextEncoder().encode(html).length > HTML_LIMIT) return {error: 'report_too_large'};
  return {url, password_form, html};
}""".replace("NODE_LIMIT", str(MAX_NODES)).replace("HTML_LIMIT", str(MAX_HTML_BYTES))
# How long the Smecel may take to serve a page: a navigation's limit and a diary request's.
PAGE_TIMEOUT_MS = 30000
# How long the class list may take to show its rows once its page is loaded.
LIST_SETTLE_MS = 20000
# How long the program waits for the worker's answer before taking it for hung and closing the
# browser: the worker's own limits for that command and a margin. They were 40 s for both, less
# than the worker's worst case (the list read again, 50 s, and then the diary, 30 s): a slow Smecel
# then cost the browser and a new login instead of one "o Smecel demorou" (17/11/2026).
ANSWER_MARGIN_SECONDS = 10
LIST_ANSWER_SECONDS = (PAGE_TIMEOUT_MS + LIST_SETTLE_MS) // 1000 + ANSWER_MARGIN_SECONDS
DIARY_ANSWER_SECONDS = LIST_ANSWER_SECONDS + PAGE_TIMEOUT_MS // 1000
# How long one action on a page (a click, a field filled) may take.
ACTION_TIMEOUT_MS = 15000
# The same rule for the two commands that still had a limit shorter than the worker's own: opening
# (the worker, its driver and Edge start, the proxy is checked, the first page loads) and signing in
# (the login page, three actions, the page after the form).
START_SECONDS = 20
OPEN_ANSWER_SECONDS = START_SECONDS + PAGE_TIMEOUT_MS // 1000 + ANSWER_MARGIN_SECONDS
# The read of a page besides the diaries ends by itself, in the worker, before the answer's own
# limit: past that limit the worker is closed with its browser and everything it read. Fixed, from
# what each takes at this school with room for a slow Smecel: the grid waits for every class's
# table, the incidents are some 170 student pages (15 s on a good day), the report is one export.
SCHEDULE_READ_SECONDS, INCIDENTS_READ_SECONDS, REPORT_READ_SECONDS = 50, 140, 80
READ_GRACE_SECONDS = 5  # For the incidents' script to hand over what it read by its own limit.
def _answer_seconds(read):
    """How long the answer to a page read is waited for: its load, the read and the margin."""
    return PAGE_TIMEOUT_MS // 1000 + read + ANSWER_MARGIN_SECONDS
LOGIN_ANSWER_SECONDS = (2 * PAGE_TIMEOUT_MS + 3 * ACTION_TIMEOUT_MS) // 1000 + ANSWER_MARGIN_SECONDS
# A class's diary of the list's session, read without opening it: the same request (same origin,
# same session), its text parsed by the browser into a document that runs no script, loads nothing
# and is never laid out, then cleaned (CLEAN_JS). Opening the page made the
# browser build and render 90 thousand nodes and run the page's scripts for every class (3.4 s
# against 1.8 s on 17/11/2026, with the same captured HTML to the byte). `url` is where the answer
# came from: the login page when the Smecel session ended.
DIARY_JS = ("""async target => {
  const control = new AbortController();
  const timer = setTimeout(() => control.abort(), PAGE_TIMEOUT);
  let response, text;
  try {
    response = await fetch(target, {credentials: 'same-origin', cache: 'no-store', signal: control.signal});
    text = await response.text();
  } catch (error) {
    return {error: control.signal.aborted ? 'smecel-timeout' : 'network'};
  } finally {
    clearTimeout(timer);
  }
  return (CLEAN)(new DOMParser().parseFromString(text, 'text/html'), response.url);
}""".replace("PAGE_TIMEOUT", str(PAGE_TIMEOUT_MS)).replace("CLEAN", CLEAN_JS))


# Observed public form of https://www.smecel.com.br/index.php: e-mail #usuario,
# password #senha and submit button[name=logar]. No CAPTCHA is solved or bypassed.
LOGIN_URL = "https://www.smecel.com.br/index.php"
LOGIN_FIELDS = ("#usuario", "#senha", 'button[type="submit"][name="logar"]')
LOGIN_OPENER = 'button[onclick="abrirModal()"]'  # The one in view: a click takes the first it can see.


async def sign_in(page, email, password, *, reload=True):
    """Fill the Smecel form inside the isolated Edge only. The credential stays
    in this private worker; it is never logged, echoed or written to disk.

    reload=False is passed only when an expired session redirected the list
    to this exact login page seconds ago: loading it again repeats the same
    document. An older form is always reloaded before a password is typed."""
    if reload or page.url != LOGIN_URL:
        async with asyncio.timeout(PAGE_TIMEOUT_MS / 1000):
            await page.goto(LOGIN_URL)
    if await page.count('input[type="password"]') == 0:
        return {"logged_in": True}
    user, secret, submit = LOGIN_FIELDS
    # Each step waits for its field or button to be in view, for at most the time of one action.
    async with asyncio.timeout(3 * ACTION_TIMEOUT_MS / 1000):
        if not await page.visible(user):
            await page.click(LOGIN_OPENER)
        await page.fill(user, email)
        await page.fill(secret, password)
    async with asyncio.timeout(PAGE_TIMEOUT_MS / 1000):
        await page.navigation(lambda: page.click(submit))
    return {"logged_in": await page.count('input[type="password"]') == 0}


# HTTP/1.1 tunnels cannot coalesce an approved TLS connection across origins; QUIC and non-proxied
# WebRTC UDP must not bypass the gate. Hidden or shown, the Edge starts with the same ones.
# The window is as wide as a desktop's: narrower, the Smecel hides the button that opens its login.
EDGE_ARGUMENTS = ("--disable-http2", "--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                  "--window-size=1280,800")


def visible_identity(version, hidden):
    """Hidden Edge announces itself as headless; the user agent a visible Edge of this exact
    version sends (Chromium reduced format), or None when the window is shown."""
    if not hidden: return None
    major = version.split(".", 1)[0]
    return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36 Edg/{major}.0.0.0")


STALE_SESSION_SECONDS = 24 * 3600  # Fixed: no session of the reader lasts a day.


def session_folder():
    """The temporary folder of one reader session (its Edge profile goes inside), in a parent that is
    the Coletor's own, where what a session cut short left is removed first: a run interrupted by a
    shutdown left its folder loose in %TEMP% for good. Only what is a day old goes: another Coletor
    of this Windows account (a check, a second data folder) may have a session open right now."""
    parent = Path(tempfile.gettempdir()) / "coletor-sessions"
    try:
        parent.mkdir(exist_ok=True)
        if parent.is_symlink() or parent.is_junction(): raise OSError()  # Never somebody else's folder.
        limit = time.time() - STALE_SESSION_SECONDS
        for left in parent.iterdir():
            if left.lstat().st_mtime < limit: shutil.rmtree(left, ignore_errors=True)
    except OSError:
        return tempfile.TemporaryDirectory(prefix="coletor-session-")
    return tempfile.TemporaryDirectory(dir=parent)


def worker_environment(temporary):
    # Do not pass shell/cloud tokens or debug settings into the source browser.
    # Only OS discovery and our own module path remain.
    keys = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "LOCALAPPDATA", "APPDATA",
            "USERPROFILE", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "SYSTEMDRIVE",
            "HOMEDRIVE", "HOMEPATH", "USERNAME", "USERDOMAIN", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"}
    environment = {key: value for key, value in os.environ.items() if key.upper() in keys}
    environment.update(TMP=temporary, TEMP=temporary, PYTHONNOUSERSITE="1",
                       PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    return environment


# What every document of the isolated Edge starts with. No WebRTC, and no socket or service worker
# either: neither passes the request gate, so the page gets one that is already closed. The Smecel
# diary calls window.print() on load, which opened a print dialog over every class: reading never prints.
PAGE_SCRIPTS = ("""for (const name of ['RTCPeerConnection', 'webkitRTCPeerConnection']) {
  Object.defineProperty(globalThis, name, {configurable: false, get: () => undefined});
}""", NO_PRINT_JS, """globalThis.WebSocket = class extends EventTarget {
  static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
  constructor(url) { super(); this.url = String(url); this.readyState = 3;
    queueMicrotask(() => { this.dispatchEvent(new Event('error')); this.dispatchEvent(new CloseEvent('close', {code: 1006})); }); }
  send() {} close() {}
};
if (navigator.serviceWorker) navigator.serviceWorker.register = () => Promise.reject(new DOMException('blocked', 'SecurityError'));""")


def request_verdict(request):
    """What the Edge does with a request: the bundled script in place of the one approved CDN address,
    True for the Smecel's own (reading pages without pictures, fonts or media), False for anything else."""
    from .manual_session import allowed_request
    script = vendored_script(request.url) if request.method == "GET" else None
    if script is not None:
        return "application/javascript; charset=utf-8", script
    return allowed_request(request.url) and not reading_page_asset(request)


def stored_items_script(origins):
    """A saved session's localStorage, put back when a document of that origin starts without it."""
    items = {o["origin"]: [[i["name"], i["value"]] for i in o.get("localStorage", [])] for o in origins or ()}
    return ("for (const [name, value] of (" + json.dumps(items) + ")[location.origin] ?? [])"
            " if (localStorage.getItem(name) === null) localStorage.setItem(name, value);")


class BrowserWorker:
    def __init__(self, storage_state=None, hidden=False):
        self._storage_state = storage_state
        self.hidden = hidden
        self._process = None
        self._job = None
        self._temporary = None
        self._rpc_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self.cleanup = None
        self._closed = False
        self._cleanup_errors = []

    def _command(self):
        executable = Path(sys.executable)
        # The portable GUI uses pythonw.exe, which has no usable stdio. The
        # private pipe worker must use its sibling python.exe, without a console.
        if executable.name.lower() == "pythonw.exe":
            executable = executable.with_name("python.exe")
        return [str(executable), "-B", "-m", "coletor.manual_worker"]

    def _rpc(self, command, timeout=40):
        with self._rpc_lock:
            process = self._process
            if process is None or process.poll() is not None:
                raise WorkerError("session_closed", "browser-closed")
            process.stdin.write(json.dumps(command) + "\n")
            process.stdin.flush()
            messages = queue.Queue(maxsize=1)

            def read():
                try:
                    messages.put(process.stdout.readline(MAX_REQUEST_BYTES + 1))
                except (OSError, ValueError):
                    messages.put("")
            threading.Thread(target=read, daemon=True).start()
            try:
                line = messages.get(timeout=timeout)
            except queue.Empty:
                self.close()
                raise WorkerError("session_timeout", "worker-timeout") from None
            if not line or len(line.encode("utf-8")) > MAX_REQUEST_BYTES or not line.endswith("\n"):
                self.close()
                raise WorkerError("invalid_worker_response", "browser-closed")
            body = json.loads(line)
            if not isinstance(body, dict) or "error" in body:
                kind = body.get("error") if isinstance(body, dict) else None
                raise WorkerError("source_unavailable", WORKER_REASONS.get(kind))
            return body

    def open(self, url):
        if sys.platform != "win32":
            raise RuntimeError("windows_required")
        from .process_scope import WindowsJob
        with self._close_lock:
            if self._closed:
                raise RuntimeError("session_closed")
            self._temporary = session_folder()
            environment = worker_environment(self._temporary.name)
            self._job = WindowsJob()
            root = Path(__file__).resolve().parents[2]
            self._process = subprocess.Popen(self._command(), cwd=root,
                                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                             text=True, encoding="utf-8", env=environment,
                                             creationflags=subprocess.CREATE_NO_WINDOW)
            # Child waits on stdin: containment is established before any Edge/Node child.
            self._job.assign(self._process.pid)
        initial = {"command": "open", "url": url, "hidden": self.hidden is True}
        if self._storage_state is not None: initial['storage_state'] = self._storage_state
        self._rpc(initial, timeout=OPEN_ANSWER_SECONDS)
        self._storage_state = None

    def discover(self, year):
        return self._rpc({"command": "list", "year": year}, timeout=LIST_ANSWER_SECONDS)

    def capture_selected(self, class_id, year, context_key):
        # The worker may read the class list again before the diary (its list is five minutes old).
        return self._rpc({"command": "capture", "class_id": class_id, "year": year, "context_key": context_key},
                         timeout=DIARY_ANSWER_SECONDS)

    def schedule(self):
        # The school's weekly grid (owner decision 22/10/2026): one page, every class.
        # Loading the page, bringing every class into view and waiting for its table takes longer
        # than a capture (up to 30 s of waiting on top of the page itself).
        return self._rpc({"command": "schedule"}, timeout=_answer_seconds(SCHEDULE_READ_SECONDS))

    def incidents(self, year):
        # The school year's incidents (owner decision 29/10/2026): the list's pages, then every
        # student's page, about 15 s for 170 students; the margin covers a slow Smecel.
        return self._rpc({"command": "incidents", "year": year}, timeout=_answer_seconds(INCIDENTS_READ_SECONDS))

    def student_report(self, year):
        # The Smecel's "Relatório de alunos" (owner decision 29/10/2026): its export link, read in
        # memory; the Smecel takes a few seconds to build it for the whole school.
        return self._rpc({"command": "student-report", "year": year}, timeout=_answer_seconds(REPORT_READ_SECONDS))

    def login(self, email, password):
        # Same private pipe as captures; the reply carries only a boolean.
        return self._rpc({"command": "login", "email": email, "password": password},
                         timeout=LOGIN_ANSWER_SECONDS).get("logged_in") is True

    def export_state(self):
        # This private pipe is never the privileged webview bridge.
        return self._rpc({"command": "state"})['storage_state']

    def close(self):
        with self._close_lock:
            self._closed = True
            self._storage_state = None
            process, self._process = self._process, None
            if process is not None:
                _end_input(process)
            if self._job is not None:
                try:
                    self.cleanup = self._job.finish(grace=1)
                finally:
                    self._job.close()
                    self._job = None
            if process is not None:
                _reap(process)
            if self._temporary is not None:
                self._remove_temporary()
                self._temporary = None

    def _remove_temporary(self):
        for attempt in range(9):
            try:
                self._temporary.cleanup()
                return
            except OSError as error:
                self._cleanup_errors.append(getattr(error, "winerror", None))
                self._temp_failed_path = getattr(error, "filename", None)
                # Windows can briefly return ERROR_ACCESS_DENIED (5)
                # as well as ERROR_SHARING_VIOLATION (32) while Edge's
                # closed process tree releases file-system handles.
                # Retry 5 only AFTER the owned Windows Job confirmed
                # zero surviving processes; do not change permissions,
                # bypass ACLs, remove outside paths or suppress errors.
                code = getattr(error, "winerror", None)
                finished = bool(self.cleanup and self.cleanup.get("verified"))
                if (code != 32 and not (code == 5 and finished)) or attempt == 8:
                    raise
                time.sleep(0.05 * 2 ** attempt)


def _end_input(process):
    """End the worker's private pipe (EOF), then give it a moment to close Edge by itself."""
    try:
        process.stdin.close()
    except (OSError, ValueError):
        pass
    # EOF cancels the in-flight browser task. Let the SDK close
    # Edge and its mapped metrics/artifact files before using the
    # Job Object fallback; killing it mid-close caused WinError 32.
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _reap(process):
    """Wait for the worker to exit, killing it if it does not."""
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)
    process.stdout.close()


def _reply(payload):
    encoded = json.dumps(payload, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > MAX_REQUEST_BYTES:
        encoded = '{"error":"transport_limit"}'
    print(encoded, flush=True)


class _SourcePage:
    """The isolated Edge page of one worker session: the page it loaded itself, the class lists
    it validated, and the answer to each command of the private pipe."""

    def __init__(self, edge):
        self.edge, self.page = edge, edge.page
        # Navigation ownership. Only a page this worker loaded itself,
        # with no navigation since (user click, script redirect, login,
        # history change), may be reused; anything else forgets both
        # the loaded page and the validated list.
        self.owned = {"url": None, "at": 0.0, "expected": None, "redirected_at": None}
        self.catalogs = {}
        self.page.on_navigated = self.navigated

    def forget(self):
        self.owned["url"] = None
        self.catalogs.clear()

    def navigated(self, url):
        if url != self.owned["expected"]:
            self.forget()
            self.owned["redirected_at"] = time.monotonic()

    async def load(self, target):
        owned = self.owned
        owned["url"] = None
        owned["expected"] = target
        try:
            async with asyncio.timeout(PAGE_TIMEOUT_MS / 1000):
                await self.page.goto(target)
        finally:
            owned["expected"] = None
        if self.page.url == target:
            owned["url"], owned["at"] = target, time.monotonic()

    async def read_catalog(self, year):
        from .class_catalog import list_url, matches_list, catalog_from_observation, CATALOG_JS
        page, owned = self.page, self.owned
        target = list_url(year)
        if not (owned["url"] == target == page.url
                and time.monotonic() - owned["at"] <= LIST_PAGE_REUSE_SECONDS):
            await self.load(target)
        before = page.url
        if not matches_list(before, year):
            raise ValueError("listing_changed")  # Login redirect: no rows will come.
        try:
            async with asyncio.timeout(LIST_SETTLE_MS / 1000):
                await page.wait_for(LIST_SETTLED_JS)
        except Exception:
            pass  # Empty list: the observation below rejects it.
        observation = await page.call(CATALOG_JS)
        if page.url != before or observation.get("url") != before:
            raise ValueError("listing_changed")
        catalog = catalog_from_observation(observation, year)
        # The rendered page is consumed: a later read loads it again.
        owned["url"] = None
        self.catalogs[year] = (catalog, time.monotonic())
        return catalog

    async def validated_catalog(self, year):
        cached = self.catalogs.get(year)
        if cached is not None and time.monotonic() - cached[1] <= CATALOG_REUSE_SECONDS:
            return cached[0]
        return await self.read_catalog(year)

    async def read_page(self, target, matches, read, unavailable, seconds=PAGE_TIMEOUT_MS // 1000):
        """Another page of the class list's session (the operational one), read as
        structured fields, never as HTML. `unavailable`: the page redirected (login).
        `seconds`: the read's own limit, after which the Smecel was slow and the browser stays."""
        await self.load(target)
        page = self.page
        before = page.url
        if not matches(before):
            payload = {"error": unavailable}
        else:
            async with asyncio.timeout(seconds): payload = await read()
            # page.url is live: the awaited read can navigate the page away from `before`.
            if page.url != before or payload.get("url", before) != before:  # NOSONAR
                payload = {"error": "page_changed"}
        self.owned["url"] = None  # The list is loaded again when needed.
        _reply(payload)

    async def read_schedule(self):
        from .class_schedule import SCHEDULE_JS, SCHEDULE_LOAD_JS
        # Each class's table arrives only once it is in view: bring every one in and
        # wait; a page still loading is never read.
        loaded = await self.page.call(SCHEDULE_LOAD_JS)
        if not isinstance(loaded, dict) or loaded.get("pending") != 0:
            return {"error": "schedule_incomplete"}
        return await self.page.call(SCHEDULE_JS)

    async def answer(self, command):
        try:
            await self._answer(command)
        except Exception as error:
            self.forget()
            print(json.dumps({"error": failure_kind(error)}), flush=True)

    async def _answer(self, command):
        if command['command'] == 'state':
            await self._send_state()
            return
        if command["command"] == "login":
            await self._sign_in(command)
            return
        if command["command"] == "list":
            payload = await self.read_catalog(command["year"])
            print(json.dumps(payload, ensure_ascii=False), flush=True)
            return
        year = command.get("year")
        if command["command"] == "schedule":
            from .class_schedule import grade_url, matches_grade
            await self.read_page(grade_url(), matches_grade, self.read_schedule, "schedule_unavailable", SCHEDULE_READ_SECONDS)
            return
        if command["command"] == "incidents":
            from .class_incidents import INCIDENTS_JS, list_url as incidents_url, matches_list as matches_incidents
            # The list's counts and each student's records.
            await self.read_page(incidents_url(year), lambda url: matches_incidents(url, year),
                                 lambda: self.page.call(INCIDENTS_JS, {"year": year, "seconds": INCIDENTS_READ_SECONDS}),
                                 "incidents_unavailable", INCIDENTS_READ_SECONDS + READ_GRACE_SECONDS)
            return
        if command["command"] == "student-report":
            from .student_report import REPORT_JS, export_query, form_url as report_url, matches_form as matches_report
            # The export is fetched by the form page itself and comes back as bytes,
            # never a file.
            await self.read_page(report_url(year), lambda url: matches_report(url, year),
                                 lambda: self.page.call(REPORT_JS, {"year": year, "query": export_query()}),
                                 "report_unavailable", REPORT_READ_SECONDS)
            return
        await self._capture(command)

    async def _send_state(self):
        origin = 'https://www.smecel.com.br'
        # The Smecel's own cookies and, when the page is on it, what it keeps in localStorage.
        kept = await self.page.evaluate("Object.entries(localStorage)") if self.page.url.startswith(origin + '/') else []
        state = {'cookies': [c for c in await self.edge.cookies() if c['domain'] in {'www.smecel.com.br', '.smecel.com.br', 'smecel.com.br'}],
                 'origins': [{'origin': origin, 'localStorage': [{'name': n, 'value': v} for n, v in kept]}] if kept else []}
        encoded = json.dumps({'storage_state': state}, ensure_ascii=False)
        if len(encoded.encode('utf-8')) > 1024 * 1024: raise ValueError('state_limit')
        print(encoded, flush=True)

    async def _sign_in(self, command):
        redirected = self.owned["redirected_at"]
        fresh_form = (self.page.url == LOGIN_URL and redirected is not None
                      and time.monotonic() - redirected <= 30)
        self.forget()
        payload = await sign_in(self.page, str(command.get("email", "")), str(command.get("password", "")),
                                reload=not fresh_form)
        print(json.dumps(payload), flush=True)

    async def _capture(self, command):
        payload = await self._listed_diary(command)
        if len(payload.get("html", "").encode("utf-8")) > MAX_HTML_BYTES:
            payload = {"error": "report_too_large"}
        _reply(payload)

    async def _listed_diary(self, command):
        """A class's diary, read in the class list's session once that list still shows the class."""
        from .manual_session import allowed_request, source_url
        page = self.page
        class_id, year = command.get("class_id"), command.get("year")
        catalog = await self.validated_catalog(year)
        if (catalog["scope"]["context_key"] != command.get("context_key")
                or class_id not in {c["class_id"] for c in catalog["classes"]}):
            raise ValueError("selected_class_unavailable")
        # The diary is asked for from the page the worker is on (the list or
        # another Smecel page it loaded itself), which stays where it is.
        before = page.url
        if not allowed_request(before):
            raise ValueError("listing_changed")
        target = source_url(class_id, year)
        payload = await page.call(DIARY_JS, target)
        if page.url != before:
            return {"error": "page_changed"}
        if "error" not in payload and payload.get("url") != target:
            # The answer came from another address: the Smecel session ended.
            self.forget()
            return {"url": "", "password_form": False, "html": ""}
        return payload


def _read_line():
    """The next line of the private pipe, read in a thread so the event loop keeps running."""
    return asyncio.create_task(asyncio.to_thread(sys.stdin.readline, MAX_COMMAND_CHARS))


def _next_command(line):
    """The command on one line of the private pipe; None ends the session (EOF or another command)."""
    if not line:
        return None
    command = json.loads(line)
    if command.get("command") not in {"capture", "list", "state", "login", "schedule", "incidents", "student-report"}:
        return None
    return command


async def _serve(source):
    reader = _read_line()
    capture = None
    try:
        while True:
            pending = {task for task in (reader, capture) if task is not None}
            ready, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if capture is not None and capture in ready:
                await capture
                capture = None
            if reader in ready:
                command = _next_command(reader.result())
                if command is None:
                    break
                if capture is not None:
                    raise RuntimeError("overlapping_capture")
                capture = asyncio.create_task(source.answer(command))
                # Continue listening while capture runs: EOF must
                # interrupt it immediately, rather than wait for it.
                reader = _read_line()
    finally:
        if capture is not None:
            capture.cancel()
            await asyncio.gather(capture, return_exceptions=True)
        reader.cancel()


async def browser_session(initial):
    from .class_catalog import matches_list
    from .edge import Edge
    from urllib.parse import parse_qsl, urlsplit
    url = initial.get("url", "")
    # The only page a session opens on: the class list of one school year.
    if initial.get("command") != "open" or not matches_list(url, dict(parse_qsl(urlsplit(url).query)).get("ano")):
        raise ValueError("invalid_scope")
    hidden, saved = initial.get("hidden") is True, initial.get('storage_state') or {}
    with OriginProxy() as proxy:
        edge = await Edge.launch(proxy.configuration, hidden, EDGE_ARGUMENTS, saved.get('cookies', ()))
        try:
            await verify_proxy(edge.page, proxy)
            await edge.configure(request_verdict, [*PAGE_SCRIPTS, stored_items_script(saved.get('origins'))],
                                 visible_identity(edge.version, hidden))
            source = _SourcePage(edge)
            try:
                await source.load(url)
            except Exception:
                pass
            print(json.dumps({"opened": True}), flush=True)
            await _serve(source)
        finally:
            await edge.close()


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    # Before browser creation this blocking read is the Job Object handshake.
    initial_line = sys.stdin.readline(1024 * 1024 + 2048)
    if not initial_line.endswith('\n'): raise ValueError('invalid_initial')
    initial = json.loads(initial_line)
    asyncio.run(browser_session(initial))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print('{"error":"session_unavailable"}', flush=True)
