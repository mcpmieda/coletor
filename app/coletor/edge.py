"""The isolated Edge, driven directly: Chrome DevTools Protocol on a private pipe.

Until 19/12/2026 Playwright did this, and carried a whole Node.js (89 MB of the 135 MB installed)
only to pass these same commands on. Here is just what the Smecel reading uses: one window with one
page, its navigation, scripts, request gate, cookies and nothing else. The pipe is a pair of handles
only the Edge started here inherits: no debugging port any other program could connect to.
"""
import asyncio
import base64
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading

# Edge's own quiet start: no first-run pages, background services, sync, extensions or crash reports.
# Without the first one Edge starts a second copy of itself and ends, and the pipe ends with it.
QUIET = ("--edge-skip-compat-layer-relaunch", "--no-first-run", "--no-default-browser-check", "--disable-background-networking", "--disable-component-update",
         "--disable-sync", "--disable-extensions", "--disable-default-apps", "--disable-breakpad",
         "--disable-client-side-phishing-detection", "--no-service-autorun", "--password-store=basic",
         "--disable-features=Translate,MediaRouter,OptimizationHints")
# The first match one can see, as a person would pick it.
FIRST_VISIBLE = ("selector => [...document.querySelectorAll(selector)].find(e => e.getClientRects().length"
                 " && getComputedStyle(e).visibility === 'visible')")
# A field filled as a person's typing ends: the value, then the events the page listens to.
FILL_JS = """(selector, value) => {
  const field = (FIRST_VISIBLE)(selector);
  if (!field) return false;
  field.focus();
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), 'value').set.call(field, value);
  for (const name of ['input', 'change']) field.dispatchEvent(new Event(name, {bubbles: true}));
  return true;
}""".replace("FIRST_VISIBLE", FIRST_VISIBLE)
CLICK_JS = """selector => { const target = (FIRST_VISIBLE)(selector); if (target) target.click(); return !!target; }""".replace(
    "FIRST_VISIBLE", FIRST_VISIBLE)


class EdgeError(RuntimeError):
    """The Edge refused or lost a command. Its text is Chromium's own code (net::ERR_...), never page content."""


def edge_path():
    for root in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        candidate = Path(os.environ.get(root) or "") / "Microsoft/Edge/Application/msedge.exe"
        if candidate.is_file():
            return candidate
    raise EdgeError("edge_not_found")


class Edge:
    """One Edge process with a profile of its own, thrown away on close, and its single page."""

    def __init__(self):
        self._ids, self._pending, self._listeners = itertools.count(1), {}, []
        self._process = self._profile = self._write = self._loop = None
        self._alive, self._writing, self._tasks = True, threading.Lock(), set()
        self._others = lambda info: False
        self.page = self.version = None
        self.decide = None  # request -> True (go on), False (refuse) or (content type, bytes) answered in its place.
        self._scripts, self._agent = [], None

    @classmethod
    async def launch(cls, proxy, hidden, arguments=(), cookies=()):
        """`proxy`: OriginProxy.configuration. `cookies`: a saved session's, set before any page loads."""
        self = cls()
        self._loop = asyncio.get_running_loop()
        threading.Thread(target=self._read, args=(self._start(proxy, hidden, arguments),), daemon=True, name="edge-pipe").start()
        try:
            self.version = (await self.send("Browser.getVersion"))["product"].split("/", 1)[-1]
            await self.send("Browser.setDownloadBehavior", {"behavior": "deny"})
            if cookies:
                await self.send("Storage.setCookies", {"cookies": [_cookie_in(c) for c in cookies]})
            targets = (await self.send("Target.getTargets"))["targetInfos"]
            target = next(t["targetId"] for t in targets if t["type"] == "page")
            session = (await self.send("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
            self.page = Page(self, session)
            self._listeners.append(self._event)
            # Any other window or tab (a popup, a link in a new tab) is closed as it appears.
            self._others = lambda info: info["type"] == "page" and info["targetId"] != target
            await self.send("Target.setDiscoverTargets", {"discover": True})
            await self.page.start()
            return self
        except BaseException:
            await self.close()
            raise

    def _start(self, proxy, hidden, arguments):
        """Starts the Edge with the two ends of the pipe it alone inherits; returns the end its answers come by."""
        import msvcrt
        self._profile = tempfile.mkdtemp(prefix="coletor-edge-")
        commands, self._write = os.pipe()  # The Edge reads its commands here...
        answers, replies = os.pipe()       # ...and writes its answers here.
        handles = [msvcrt.get_osfhandle(commands), msvcrt.get_osfhandle(replies)]
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        try:
            self._process = subprocess.Popen(
                [str(edge_path()), "--remote-debugging-pipe", f"--remote-debugging-io-pipes={handles[0]},{handles[1]}",
                 f"--user-data-dir={self._profile}", f"--proxy-server={proxy['server']}", f"--proxy-bypass-list={proxy['bypass']}",
                 *QUIET, *(("--headless=new", "--hide-scrollbars", "--mute-audio") if hidden else ()), *arguments, "about:blank"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                startupinfo=subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles}))
        finally:
            os.close(commands)
            os.close(replies)
        return answers

    def _read(self, pipe):
        """The pipe's reader thread: each NUL-ended message goes to the event loop, in order."""
        pieces = []  # Of the message still arriving, joined once when its NUL comes: a diary is megabytes.
        try:
            while block := os.read(pipe, 1 << 16):
                *whole, rest = block.split(b"\0")
                for message in whole:
                    self._loop.call_soon_threadsafe(self._message, b"".join((*pieces, message)))
                    pieces.clear()
                pieces.append(rest)
        except (OSError, RuntimeError):
            pass
        finally:
            os.close(pipe)
            try: self._loop.call_soon_threadsafe(self._closed)
            except RuntimeError: pass  # The loop ended first.

    def _closed(self):
        self._alive, pending, self._pending = False, self._pending, {}
        for waiting in pending.values():
            if not waiting.done(): waiting.set_exception(EdgeError("edge_closed"))

    def _message(self, raw):
        message = json.loads(raw)
        waiting = self._pending.pop(message.get("id"), None)
        if waiting is not None:
            if not waiting.done():
                if "error" in message: waiting.set_exception(EdgeError(str(message["error"].get("message", ""))))
                else: waiting.set_result(message.get("result", {}))
        elif "method" in message:
            for listener in self._listeners:
                listener(message["method"], message.get("params", {}), message.get("sessionId"))

    async def send(self, method, params=None, session=None):
        if not self._alive or self._write is None: raise EdgeError("edge_closed")
        number = next(self._ids)
        waiting = self._pending[number] = self._loop.create_future()
        message = {"id": number, "method": method, "params": params or {}, **({"sessionId": session} if session else {})}
        try: await self._loop.run_in_executor(None, self._put, json.dumps(message).encode("utf-8") + b"\0")
        except OSError: raise EdgeError("edge_closed") from None
        return await waiting

    def _put(self, data):
        with self._writing:  # One whole message at a time, however many parts the pipe takes it in.
            while data: data = data[os.write(self._write, data):]

    def _later(self, work):
        """A command sent from an event, where nothing can be awaited; a target already gone is no error."""
        async def run():
            try: await work
            except EdgeError: pass
        task = self._loop.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _event(self, method, params, session):
        if method == "Target.targetCreated" and self._others(params["targetInfo"]):
            self._later(self.send("Target.closeTarget", {"targetId": params["targetInfo"]["targetId"]}))
        elif method == "Fetch.requestPaused":
            self._later(self._gate(params, session))
        elif method == "Target.attachedToTarget":
            # A frame or worker of the page in a process of its own: the same gate and scripts, then it runs.
            self._later(self._prepare(params["sessionId"], params["targetInfo"]["type"] == "iframe", resume=True))

    async def _prepare(self, session, document, resume=False):
        """What every target gets before it runs: the request gate, and the scripts where there is a document."""
        commands = [("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})] if self.decide is not None else []
        if self._agent:
            commands.append(("Emulation.setUserAgentOverride", {"userAgent": self._agent}))
        if document:
            commands += [("Page.addScriptToEvaluateOnNewDocument", {"source": source}) for source in self._scripts]
        try:
            for method, params in commands:
                try: await self.send(method, params, session)
                except EdgeError:
                    # A worker has no such command; the page itself must take every one.
                    if not resume: raise
        finally:
            # A frame or worker held at its start always runs on, or the page would wait for it for ever.
            if resume: await self.send("Runtime.runIfWaitingForDebugger", session=session)

    async def _gate(self, paused, session):
        request = paused["request"]
        verdict = self.decide(Request(request["url"], request["method"], paused.get("resourceType", "").lower(),
                                      self.page.frames.get(paused.get("frameId"), self.page.url), request.get("postData")))
        if verdict is True:
            await self.send("Fetch.continueRequest", {"requestId": paused["requestId"]}, session)
        elif verdict is False:
            await self.send("Fetch.failRequest", {"requestId": paused["requestId"], "errorReason": "Failed"}, session)
        else:
            kind, body = verdict
            headers = [{"name": "Content-Type", "value": kind}]
            origin = next((value for name, value in request.get("headers", {}).items() if name.lower() == "origin"), None)
            if origin:  # A script asked for across origins (crossorigin, integrity) needs the answer to allow it.
                headers += [{"name": "Access-Control-Allow-Origin", "value": origin}, {"name": "Vary", "value": "Origin"}]
            await self.send("Fetch.fulfillRequest", {"requestId": paused["requestId"], "responseCode": 200,
                                                     "responseHeaders": headers, "body": base64.b64encode(body).decode("ascii")}, session)

    async def configure(self, decide, scripts, agent=None):
        """The request gate, the scripts every document starts with and the user agent, from here on."""
        self.decide, self._scripts, self._agent = decide, list(scripts), agent
        await self._prepare(self.page.session, True)
        await self.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}, self.page.session)

    async def cookies(self):
        """Every cookie of this Edge, in the saved session's own shape."""
        return [_cookie_out(c) for c in (await self.send("Storage.getCookies"))["cookies"]]

    async def close(self):
        process, self._process = self._process, None
        if process is not None:
            try:
                async with asyncio.timeout(3): await self.send("Browser.close")
            except (EdgeError, OSError): pass  # A TimeoutError is an OSError.
            try: await asyncio.to_thread(process.wait, 5)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait, 5)
        write, self._write = self._write, None
        if write is not None: os.close(write)
        if self._profile:
            # The Edge lets go of its files a moment after it ends.
            for _ in range(20):
                shutil.rmtree(self._profile, ignore_errors=True)
                if not os.path.exists(self._profile): break
                await asyncio.sleep(0.1)


class Request:
    def __init__(self, url, method, resource_type, frame_url, post_data=None):
        self.url, self.method, self.resource_type, self.frame_url, self.post_data = url, method, resource_type, frame_url, post_data


def _cookie_out(cookie):
    return {"name": cookie["name"], "value": cookie["value"], "domain": cookie["domain"], "path": cookie["path"],
            "expires": -1 if cookie.get("session") else cookie["expires"], "httpOnly": cookie["httpOnly"],
            "secure": cookie["secure"], "sameSite": cookie.get("sameSite", "Lax")}


def _cookie_in(cookie):
    kept = {key: cookie[key] for key in ("name", "value", "domain", "path", "httpOnly", "secure", "sameSite") if key in cookie}
    if cookie.get("expires", -1) > 0: kept["expires"] = cookie["expires"]
    return kept


class Page:
    """The Edge's one page: where it is, and the few things the reading does to it."""

    def __init__(self, edge, session):
        self._edge, self.session = edge, session
        self.url, self.frames, self._main = "about:blank", {}, None
        self.on_navigated = None  # Called with the page's new address at every navigation of its own.
        self._ready, self._waiting, self._next = {}, {}, None

    async def _send(self, method, params=None):
        return await self._edge.send(method, params, self.session)

    async def start(self):
        self._edge._listeners.append(self._event)
        await self._send("Page.enable")
        await self._send("Page.setLifecycleEventsEnabled", {"enabled": True})
        frame = (await self._send("Page.getFrameTree"))["frameTree"]["frame"]
        self._main, self.url = frame["id"], frame["url"]

    def _event(self, method, params, session):
        if session != self.session: return
        if method == "Page.frameNavigated":
            self._frame(params["frame"])
        elif method == "Page.navigatedWithinDocument" and params["frameId"] == self._main:
            self._moved(params["url"])
        elif method == "Page.lifecycleEvent" and params["frameId"] == self._main and params["name"] == "DOMContentLoaded":
            self._document(params["loaderId"])
        elif method == "Page.javascriptDialogOpening":
            # Nobody answers a dialog here: it is dismissed so the page goes on.
            self._edge._later(self._send("Page.handleJavaScriptDialog", {"accept": False}))

    def _frame(self, frame):
        self.frames[frame["id"]] = frame["url"]
        if frame["id"] == self._main:
            self._moved(frame["url"] + frame.get("urlFragment", ""))
            if self._next is not None and not self._next.done(): self._next.set_result(frame["loaderId"])

    def _document(self, loader):
        if len(self._ready) > 16: self._ready.clear()
        self._ready[loader] = True
        waiting = self._waiting.pop(loader, None)
        if waiting is not None and not waiting.done(): waiting.set_result(None)

    def _moved(self, url):
        self.url = url
        if self.on_navigated is not None: self.on_navigated(url)

    async def _loaded(self, loader):
        if loader not in self._ready:
            await self._waiting.setdefault(loader, self._edge._loop.create_future())

    # None of these waits has a limit of its own: the caller bounds each with asyncio.timeout.

    async def goto(self, url):
        """Loads the address and waits for its document."""
        answer = await self._send("Page.navigate", {"url": url})
        if answer.get("errorText"): raise EdgeError(answer["errorText"])
        if answer.get("loaderId"): await self._loaded(answer["loaderId"])

    async def navigation(self, act):
        """Runs `act` (a click that submits) and waits for the document it leads to."""
        self._next = self._edge._loop.create_future()
        try:
            await act()
            await self._loaded(await self._next)
        finally: self._next = None

    async def set_content(self, html):
        await self._send("Page.setDocumentContent", {"frameId": self._main, "html": html})

    async def evaluate(self, expression):
        """The script's value, waited for when it is a promise. A script that throws says no more than that."""
        answer = await self._send("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True})
        if "exceptionDetails" in answer: raise EdgeError("script_failed")
        return answer["result"].get("value")

    async def call(self, function, *arguments):
        """The function's source called with these values (anything JSON can carry)."""
        return await self.evaluate(f"({function})({', '.join(json.dumps(a) for a in arguments)})")

    async def wait_for(self, function, *arguments):
        """Waits until the function answers something true."""
        while True:
            try:
                if await self.call(function, *arguments): return
            except EdgeError:
                pass  # The page was navigating: asked again.
            await asyncio.sleep(0.1)

    async def count(self, selector):
        return await self.call("selector => document.querySelectorAll(selector).length", selector)

    async def visible(self, selector):
        return await self.call(f"selector => !!({FIRST_VISIBLE})(selector)", selector)

    async def click(self, selector):
        await self.wait_for(CLICK_JS, selector)

    async def fill(self, selector, value):
        await self.wait_for(FILL_JS, selector, value)
