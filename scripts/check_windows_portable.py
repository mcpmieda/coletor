#!/usr/bin/env python3
"""Exercise the *real* portable Windows window; never substitutes a browser test.

Run on a Windows desktop-capable CI runner with WebView2 already present::

    python scripts/check_windows_portable.py --package-root dist/Coletor \
        --output-dir artifacts/windows-smoke --timeout 150

The orchestrator launches programa/python.exe, from an unrelated directory, then
calls the bundled desktop.run_desktop(callback). The callback uses pywebview's
public evaluate_js/destroy/native APIs and clicks the real demo button. An OS job
contains the worker and WebView2 descendants, including if GUI calls deadlock.
No runtime installation, login, source diary, database or collection is involved.
Evidence contains only fixed labels, synthetic counts, versions and booleans.

API references:
https://pywebview.flowrl.com/api/
https://learn.microsoft.com/microsoft-edge/webview2/concepts/distribution
https://learn.microsoft.com/windows/win32/procthread/job-objects
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
from importlib.metadata import version
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import NoReturn
from urllib.parse import urlparse

SCHEMA = 1
PYTHON_EXE = "python.exe"


def synthetic_institutional_access(authorized=True, shared_fixture=None):
    """Python QA fixture, outside the package. No runtime flag/JS bypass exists.

    Exercises the actual strict receipt validation with a synthetic transport;
    does not prove Microsoft login or production backend authorization.
    """
    from coletor.institutional_access import AccessDenied, InstitutionalAccess, OnlineResponse, PROPOSED_ACCESS_URL

    class Provider:
        active = authorized
        revision = 0

        def frequency_request(self, payload):
            # Server-shaped operational settings fixture, never local app
            # preferences promoted into a shared revision or production request.
            preset = json.loads((Path(__file__).resolve().parents[1] / 'ui/src/schedule-presets.json').read_text(encoding='utf-8'))
            state = {'revision': 0, 'paused': False, 'schedule': {'timezone': 'America/Bahia', 'rules': [
                {'weekday': r['weekday'] % 7, 'shift': r['shift'], 'enabled': r['selected'], 'times': r['times'], 'recheck': r['reconciliation'] or None} for r in preset['rules']]}}
            if shared_fixture is not None and Path(shared_fixture).is_file():
                state = json.loads(Path(shared_fixture).read_text(encoding='utf-8'))
            if payload['operation'] == 'status':
                return {'contractVersion': 2, 'state': 'ready', 'academicYear': 2026, 'serverTime': datetime.now(timezone.utc).isoformat(),
                        'settings': state, 'classes': [], 'devices': [], 'collections': [], 'conflicts': [], 'lease': None}
            if payload['operation'] in {'save-settings', 'set-paused'}:
                if payload['expectedRevision'] != state['revision']:
                    from coletor.device_provider import FrequencyError
                    raise FrequencyError('revision-conflict')
                if payload['operation'] == 'save-settings': state['schedule'] = payload['schedule']
                else: state['paused'] = payload['paused']
                state['revision'] += 1
                if shared_fixture is not None: Path(shared_fixture).write_text(json.dumps(state), encoding='utf-8')
                return {'contractVersion': 2, 'state': 'committed', 'operation': payload['operation'], 'requestId': payload['requestId'], 'settingsRevision': state['revision']}
            raise RuntimeError('fixture-operation-unavailable')

        def storage_binding(self): return '11111111-1111-4111-8111-111111111111', 1

        def verify_online(self):
            if not self.active:
                raise AccessDenied("ACCESS_REQUIRED")
            now = datetime.now(timezone.utc)
            from datetime import timedelta
            body = {"contractVersion": 2, "authenticated": True, "authorized": True,
                    "capability": "frequency.collector.use", "identityKey": "synthetic-native-fixture",
                    "checkedAt": now.isoformat(), "expiresAt": (now + timedelta(minutes=5)).isoformat(),
                    "directoryCheckedAt": now.isoformat(), "directoryValidUntil": (now + timedelta(minutes=5)).isoformat(),
                    "revocationChecked": True}
            return OnlineResponse(200, PROPOSED_ACCESS_URL, json.dumps(body).encode("utf-8"))

        def open_official_login(self):
            raise RuntimeError("synthetic-fixture-does-not-login")

        def close(self):
            return None

    provider = Provider()
    access = InstitutionalAccess(provider)
    access._synthetic_enable = lambda: setattr(provider, "active", True)
    return access
WEBVIEW2_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
EXPECTED_NAMES = [f"Aluno sintético {number:03}" for number in range(1, 4)]
LABELS = ["Coleta da frequência", "Prévia da turma",
          "Alunos no diário", "Este exemplo usa alunos fictícios.",
          "Nenhum dado foi enviado", "• não confirma presença", "Envio desativado"]
REQUIRED_CHECKS = ["bundled_interpreter", "bundled_application", "bundled_pywebview",
                   "institutional_entry_visible", "native_denial_before_work", "fixture_authorized_only_python",
                   "native_window_visible", "native_window_centered", "edgechromium_control", "loopback_ui",
                   "dom_and_bridge_ready", "no_demo_in_native_window", "four_pages_navigated",
                   "bridge_status_verified", "window_closed"]
PAGES = ["Tarefas", "Histórico", "Registros", "Ajustes"]


class SmokeFailure(RuntimeError):
    """Only fixed, non-sensitive error codes may be stored in evidence."""


def fail(code: str) -> NoReturn:
    raise SmokeFailure(code)


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # CI test script; the path is this workflow's own argument, not outside input.
    temporary.replace(path)  # NOSONAR


def numeric_version(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+){1,3}", value) and any(int(n) for n in value.split(".")):
        return value
    return None


def probe_webview2(registry=None) -> dict:
    """Read the official Evergreen Runtime registry keys, never install it."""
    if registry is None:
        import winreg as registry
    candidates = []
    key = rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}"
    # Explicit registry views also cover a 32-bit orchestrator on 64-bit Windows.
    for hive_name in ("HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER"):
        for view in (registry.KEY_WOW64_32KEY, registry.KEY_WOW64_64KEY):
            try:
                with registry.OpenKey(getattr(registry, hive_name), key, 0, registry.KEY_READ | view) as handle:
                    value, value_type = registry.QueryValueEx(handle, "pv")
                parsed = numeric_version(value) if value_type == registry.REG_SZ else None
                if parsed:
                    candidates.append(parsed)
            except OSError:
                continue
    return {"installed": bool(candidates), "version": max(candidates, key=lambda item: tuple(map(int, item.split(".")))) if candidates else None,
            "method": "evergreen_registry_read_only", "installation_attempted": False}


def validate_package(root: Path) -> Path:
    program = root / "programa"
    for relative in (PYTHON_EXE, "pythonw.exe", "app/coletor/desktop.py", "ui/dist/index.html"):
        if not (program / relative).is_file():
            fail("portable_package_incomplete")
    return program


class WindowsJob:
    """Kill only this smoke's process tree, not unrelated Python/Edge processes."""

    def __init__(self):
        from ctypes import wintypes as w

        class BasicLimits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        class Accounting(ctypes.Structure):
            _fields_ = [(name, ctypes.c_int64) for name in ("TotalUserTime", "TotalKernelTime", "ThisPeriodTotalUserTime", "ThisPeriodTotalKernelTime")] + [
                (name, w.DWORD) for name in ("TotalPageFaultCount", "TotalProcesses", "ActiveProcesses", "TotalTerminatedProcesses")]

        self._accounting_type = Accounting
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, w.LPCWSTR], w.HANDLE),
            "SetInformationJobObject": ([w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD], w.BOOL),
            "OpenProcess": ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            "AssignProcessToJobObject": ([w.HANDLE, w.HANDLE], w.BOOL),
            "QueryInformationJobObject": ([w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p], w.BOOL),
            "TerminateJobObject": ([w.HANDLE, w.UINT], w.BOOL),
            "CloseHandle": ([w.HANDLE], w.BOOL),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self._kernel, name)
            function.argtypes, function.restype = arguments, result
        self._handle = self._kernel.CreateJobObjectW(None, None)
        if not self._handle:
            fail("process_job_create_failed")
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._kernel.SetInformationJobObject(self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            fail("process_job_limits_failed")

    def assign(self, pid: int) -> None:
        process = self._kernel.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
        if not process:
            fail("process_job_open_failed")
        try:
            if not self._kernel.AssignProcessToJobObject(self._handle, process):
                fail("process_job_assign_failed")
        finally:
            self._kernel.CloseHandle(process)

    def active_count(self) -> int:
        info = self._accounting_type()
        if not self._kernel.QueryInformationJobObject(self._handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
            fail("process_job_query_failed")
        return int(info.ActiveProcesses)

    def finish(self, grace: float = 5.0) -> dict:
        deadline = time.monotonic() + grace
        while self.active_count() and time.monotonic() < deadline:
            time.sleep(0.1)
        forced = self.active_count() != 0
        if forced and not self._kernel.TerminateJobObject(self._handle, 1):
            fail("process_job_terminate_failed")
        deadline = time.monotonic() + 10
        while self.active_count() and time.monotonic() < deadline:
            time.sleep(0.1)
        remaining = self.active_count()
        return {"method": "windows_job_object", "forced_descendant_cleanup": forced,
                "remaining_processes": remaining, "verified": remaining == 0}

    def close(self) -> None:
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


def wait_js(window, script: str, timeout: float = 35) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = window.evaluate_js(script)
        if result:
            return result
        time.sleep(0.1)
    fail("javascript_condition_timeout")


def click_button(window, label: str) -> None:
    script = """(() => {
      const button = [...document.querySelectorAll('button')].find(node => node.textContent.trim() === %s);
      if (!button || button.disabled) return false;
      button.click(); return true;
    })()""" % json.dumps(label)
    if not window.evaluate_js(script):
        fail("expected_button_unavailable")


INSTALL_OBSERVER_JS = """(() => {
  const api = window.pywebview?.api;
  if (!api || typeof api.load_demo !== 'function' || window.__portableSmoke) return false;
  const state = window.__portableSmoke = {calls: 0, completed: 0, valid: false, apiFetches: 0};
  const realLoadDemo = api.load_demo;
  api.load_demo = function(...args) {
    state.calls += 1;
    return realLoadDemo.apply(this, args).then(result => {
      state.completed += 1;
      const names = (result?.snapshot?.students || []).map(student => student.display_name).sort();
      state.valid = result?.mode === 'demo' && result?.validation?.allowed === false &&
        JSON.stringify(names) === JSON.stringify(%s);
      return result;
    });
  };
  const realFetch = window.fetch;
  window.fetch = function(input, ...args) {
    const target = typeof input === 'string' ? input : input?.url || '';
    if (target.includes('/api/')) state.apiFetches += 1;
    return realFetch.call(this, input, ...args);
  };
  return true;
})()""" % json.dumps(EXPECTED_NAMES)


def rendered_js(expected_calls: int) -> str:
    return """(() => {
      const state = window.__portableSmoke;
      const summary = [...document.querySelectorAll('.summary-grid > div')];
      const values = Object.fromEntries(summary.map(node => [node.querySelector('span')?.textContent.trim(), node.querySelector('strong')?.textContent.trim()]));
      const text = document.body.innerText;
      return state?.calls === %d && state.completed === %d && state.valid && state.apiFetches === 0 &&
        values['Alunos no diário'] === '3' && values['Dados enviados'] === '0' &&
        document.querySelectorAll('tbody tr').length === 24 &&
        %s.every(label => text.includes(label));
    })()""" % (expected_calls, expected_calls, json.dumps(LABELS))


def native_info(window) -> tuple[dict, int]:
    """Inspect the public native control on its own WinForms UI thread."""
    from System import Action
    info = {"visible": False, "centered": False, "edgechromium": False, "runtime_version": None}
    handle = []

    def inspect():
        form = window.native
        info["visible"] = bool(form.Visible) and not bool(form.IsDisposed)
        from System.Windows.Forms import Screen
        usable = Screen.PrimaryScreen.WorkingArea
        center_x = float(usable.Left) + float(usable.Width) / 2
        center_y = float(usable.Top) + float(usable.Height) / 2
        form_x = float(form.Left) + float(form.Width) / 2
        form_y = float(form.Top) + float(form.Height) / 2
        info["centered"] = abs(center_x - form_x) <= 40 and abs(center_y - form_y) <= 40
        handle.append(int(form.Handle.ToInt64()))
        pending = list(form.Controls)
        while pending:
            control = pending.pop()
            if str(control.GetType().FullName) == "Microsoft.Web.WebView2.WinForms.WebView2":
                info["edgechromium"] = True
                info["runtime_version"] = numeric_version(str(control.CoreWebView2.Environment.BrowserVersionString))
            pending.extend(list(control.Controls))

    window.native.Invoke(Action(inspect))
    return info, handle[0]


def capture_window(hwnd: int, destination: Path) -> dict:
    """Capture only the real app window; no page re-render or whole-desktop grab.

    GPU-backed PrintWindow can be unsupported on a headless CI desktop. A capture
    is supplementary, never a replacement for the mandatory native/bridge checks.
    """
    from ctypes import wintypes as w
    from System.Drawing import Bitmap, Graphics
    from System.Drawing.Imaging import ImageFormat
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
    user32.GetWindowRect.restype = w.BOOL
    user32.PrintWindow.argtypes = [w.HWND, w.HDC, w.UINT]
    user32.PrintWindow.restype = w.BOOL
    rectangle = w.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rectangle)):
        return {"status": "unavailable", "reason": "window_rectangle_unavailable"}
    width, height = rectangle.right - rectangle.left, rectangle.bottom - rectangle.top
    if not (1 <= width <= 8192 and 1 <= height <= 8192):
        return {"status": "unavailable", "reason": "window_dimensions_invalid"}
    bitmap = Bitmap(width, height)
    graphics = Graphics.FromImage(bitmap)
    try:
        context = graphics.GetHdc()
        try:
            captured = user32.PrintWindow(hwnd, int(context.ToInt64()), 2)  # PW_RENDERFULLCONTENT
        finally:
            graphics.ReleaseHdc(context)
        if not captured:
            return {"status": "unavailable", "reason": "printwindow_unsupported"}
        # Reject uniform/black browser areas rather than presenting them as proof.
        colors = {int(bitmap.GetPixel(x, y).ToArgb()) for x in range(width // 3, width - 20, max(1, width // 20))
                  for y in range(height // 4, height - 20, max(1, height // 20))}
        if len(colors) < 5:
            return {"status": "unavailable", "reason": "capture_has_insufficient_content"}
        bitmap.Save(str(destination), ImageFormat.Png)
        return {"status": "captured", "file": destination.name, "method": "win32_printwindow",
                "width": width, "height": height}
    finally:
        graphics.Dispose()
        bitmap.Dispose()


def _navigate_pages(window) -> None:
    for label in PAGES[1:] + PAGES[:1]:
        if not window.evaluate_js("""(() => {
              const nav = document.querySelector('nav[aria-label="Navegação principal"]');
              const button = [...(nav?.querySelectorAll('button') || [])].find(node => node.textContent.trim().startsWith(%s));
              if (!button) return false;
              button.click(); return true;
            })()""" % json.dumps(label)):
            fail("navigation_button_unavailable")
        wait_js(window, "[...document.querySelectorAll('h1')].some(n => n.textContent.trim() === %s)" % json.dumps(label))


def exercise_window(window, evidence: dict, screenshot: Path) -> None:
    checks = evidence["checks"]
    try:
        evidence["stage"] = "dom_and_bridge"
        wait_js(window, "document.readyState === 'complete' && !!document.querySelector('nav[aria-label=\"Navegação principal\"]') && typeof window.pywebview?.api?.get_collector_status === 'function'")
        checks["dom_and_bridge_ready"] = True
        info, handle = native_info(window)
        checks["native_window_visible"] = info["visible"]
        checks["native_window_centered"] = info["centered"]
        checks["edgechromium_control"] = info["edgechromium"]
        evidence["webview2_runtime_version"] = info["runtime_version"]
        if not info["visible"] or not info["edgechromium"]:
            fail("real_edgechromium_window_required")
        if not info["centered"]:
            fail("real_native_window_not_centered")
        location = urlparse(window.get_current_url() or "")
        checks["loopback_ui"] = location.scheme == "http" and location.hostname in ("127.0.0.1", "localhost", "::1")
        if not checks["loopback_ui"]:
            fail("trusted_local_ui_required")
        # The demo diary is a browser-preview feature; the native window opens the panel.
        checks["no_demo_in_native_window"] = not window.evaluate_js("[...document.querySelectorAll('button')].some(n=>n.textContent.trim()==='Usar dados de exemplo')")
        if not checks["no_demo_in_native_window"]:
            fail("demo_visible_in_native_window")
        evidence["stage"] = "navigate_pages"
        _navigate_pages(window)
        checks["four_pages_navigated"] = True
        evidence["pages_verified"] = PAGES
        evidence["stage"] = "bridge_status"
        window.evaluate_js("window.__statusProbe=null;window.pywebview.api.get_collector_status().then(r=>window.__statusProbe=r);true")
        wait_js(window, "!!window.__statusProbe")
        probe = window.evaluate_js("window.__statusProbe")
        checks["bridge_status_verified"] = isinstance(probe, dict) and "state" in probe and "error" not in probe
        if not checks["bridge_status_verified"]:
            fail("bridge_status_unavailable")
        evidence["stage"] = "screenshot"
        try:
            evidence["screenshot"] = capture_window(handle, screenshot)
        except Exception as error:
            evidence["screenshot"] = {"status": "unavailable", "reason": "capture_failed", "error_type": type(error).__name__}
        evidence["status"] = "passed"
    except Exception as error:
        evidence["status"] = "failed"
        evidence["failure"] = str(error) if isinstance(error, SmokeFailure) else "window_check_failed"
        evidence["error_type"] = type(error).__name__
        evidence["failure_stage"] = evidence["stage"]
    finally:
        write_json(Path(evidence.pop("_worker_output")), evidence)
        close_window(window)


def close_window(window):
    """QA must request explicit exit: the ordinary X now only hides the panel."""
    tray = getattr(window, "_coletor_tray", None)
    if tray is not None and not tray._disposed:
        tray._invoke(tray._quit)
    else:
        window.destroy()


def _check_institutional_entry(window, evidence: dict, access, output_dir: Path) -> None:
    try:
        wait_js(window, "!!window.pywebview?.api?.get_institutional_access_status && [...document.querySelectorAll('h1')].some(n=>n.textContent==='Entrar no Ecossistema')")
        evidence["checks"]["institutional_entry_visible"] = True
        window.evaluate_js("window.__deniedNativeDemo=null;window.pywebview.api.load_demo().then(r=>window.__deniedNativeDemo=r);true")
        wait_js(window, "!!window.__deniedNativeDemo")
        denied = window.evaluate_js("window.__deniedNativeDemo")
        if denied.get("code") != "ACCESS_REQUIRED" or "snapshot" in denied:
            fail("native_command_not_denied")
        evidence["checks"]["native_denial_before_work"] = True
        access._synthetic_enable()
        evidence["checks"]["fixture_authorized_only_python"] = True
        window.evaluate_js("window.dispatchEvent(new Event('coletoraccesschanged'));true")
        exercise_window(window, evidence, output_dir / "windows-portable.png")
    except Exception as error:
        evidence["failure"] = str(error) if isinstance(error, SmokeFailure) else "institutional_entry_check_failed"
        evidence["error_type"] = type(error).__name__
        evidence["status"] = "failed"
        close_window(window)


def run_worker(args) -> int:
    # Gate prevents all GUI/browser descendants until the parent assigns its job.
    if sys.stdin.readline() != "RUN\n":
        return 2
    evidence = {"status": "failed", "stage": "worker_start", "checks": {},
                "_worker_output": str(args.worker_output)}
    try:
        program = validate_package(args.package_root)
        evidence["checks"]["bundled_interpreter"] = Path(sys.executable).resolve() == (program / PYTHON_EXE).resolve()
        if not evidence["checks"]["bundled_interpreter"]:
            fail("bundled_interpreter_required")
        import coletor.desktop as desktop
        import webview
        evidence["checks"]["bundled_application"] = Path(desktop.__file__).resolve().is_relative_to(program.resolve())
        evidence["checks"]["bundled_pywebview"] = Path(webview.__file__).resolve().is_relative_to(program.resolve())
        if not evidence["checks"]["bundled_application"] or not evidence["checks"]["bundled_pywebview"]:
            fail("package_import_escaped")
        evidence["python_version"] = ".".join(map(str, sys.version_info[:3]))
        evidence["pywebview_version"] = version("pywebview")
        if evidence["pywebview_version"] != "6.1":
            fail("unexpected_pywebview_version")
        evidence["stage"] = "launch_native_window"
        write_json(args.worker_output, {key: value for key, value in evidence.items() if not key.startswith("_")})
        access = synthetic_institutional_access(authorized=False)

        def institutional_entry(window):
            _check_institutional_entry(window, evidence, access, args.output_dir)

        desktop.run_desktop(callback=institutional_entry,
                            settings_directory=args.output_dir / "isolated-settings", access=access)
        evidence["checks"]["window_closed"] = True
        evidence["stage"] = "window_closed"
        if evidence["status"] != "passed" or not all(evidence["checks"].get(key) is True for key in REQUIRED_CHECKS):
            fail("required_window_check_failed")
        return_code = 0
    # Any exit, even an interrupt, must still leave this worker's evidence.
    except BaseException as error:  # NOSONAR
        evidence["status"] = "failed"
        evidence.setdefault("failure", str(error) if isinstance(error, SmokeFailure) else "worker_failed")
        evidence.setdefault("error_type", type(error).__name__)
        return_code = 1
    evidence.pop("_worker_output", None)
    write_json(args.worker_output, evidence)
    return return_code


def _wait_for_worker(process, job, timeout: float, worker_output: Path, evidence: dict) -> None:
    try:
        process.communicate(input=b"RUN\n", timeout=timeout)
    except subprocess.TimeoutExpired:
        evidence["failure"] = "native_window_timeout"
    finally:
        evidence["cleanup"] = job.finish(grace=0 if process.poll() is None else 5)
        process.wait(timeout=10)
        evidence["worker_exit_code"] = process.returncode
        if worker_output.is_file():
            evidence["worker"] = json.loads(worker_output.read_text(encoding="utf-8"))


def _judge_worker(process, evidence: dict) -> None:
    worker = evidence.get("worker", {})
    passed = process.returncode == 0 and worker.get("status") == "passed" and all(
        worker.get("checks", {}).get(key) is True for key in REQUIRED_CHECKS)
    if "failure" not in evidence and passed and evidence["cleanup"]["verified"]:
        evidence["status"] = "passed"
        evidence["stage"] = "complete"
    else:
        evidence.setdefault("failure", "native_window_smoke_failed")


def _stop_if_running(process) -> None:
    if process is not None and process.poll() is None:
        process.kill()
        process.wait(timeout=10)


def _close_leftover_job(job, evidence: dict) -> None:
    if job is not None:
        try:
            if "cleanup" not in evidence:
                evidence["cleanup"] = job.finish(grace=0)
        except Exception:
            evidence["cleanup"] = {"verified": False, "method": "windows_job_object"}
        job.close()


def run_orchestrator(args) -> int:
    started = time.monotonic()
    evidence = {"schema_version": SCHEMA, "status": "failed", "test": "portable_windows_edgechromium_window",
                "started_at": datetime.now(timezone.utc).isoformat(), "stage": "preflight",
                "synthetic_data_only": True, "window_test": True, "headless_substitute": False,
                "timeout_seconds": args.timeout}
    process = job = None
    args.output_dir.mkdir(parents=True, exist_ok=True)
    evidence_path = args.output_dir / "windows-portable-smoke.json"
    try:
        if sys.platform != "win32":
            fail("windows_runner_required")
        program = validate_package(args.package_root)
        evidence["webview2_prerequisite"] = probe_webview2()
        if not evidence["webview2_prerequisite"]["installed"]:
            fail("webview2_prerequisite_missing_no_install_attempted")
        with tempfile.TemporaryDirectory(prefix="coletor-window-smoke-") as temporary:
            worker_output = Path(temporary) / "worker-evidence.json"
            command = [str(program / PYTHON_EXE), "-I", str(Path(__file__).resolve()),
                       "--worker", "--package-root", str(args.package_root), "--output-dir", str(args.output_dir),
                       "--worker-output", str(worker_output)]
            job = WindowsJob()
            try:
                evidence["stage"] = "spawn_bundled_runtime"
                process = subprocess.Popen(command, cwd=temporary, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, close_fds=True)
                job.assign(process.pid)
                evidence["stage"] = "native_window_test"
                _wait_for_worker(process, job, args.timeout, worker_output, evidence)
                _judge_worker(process, evidence)
            finally:
                # Release the worker's current-directory handle before deleting
                # its temporary directory, including failures at the stdin gate.
                if job is not None:
                    try:
                        if "cleanup" not in evidence:
                            evidence["cleanup"] = job.finish(grace=0)
                    finally:
                        job.close()
                        job = None
                _stop_if_running(process)
    # Any exit, even an interrupt, must still stop the worker and leave the evidence file.
    except BaseException as error:  # NOSONAR
        evidence["failure"] = str(error) if isinstance(error, SmokeFailure) else "orchestrator_failed"
        evidence["error_type"] = type(error).__name__
    finally:
        # A failed assignment leaves a worker at the stdin gate, with no GUI.
        _close_leftover_job(job, evidence)
        _stop_if_running(process)
        evidence["elapsed_seconds"] = round(time.monotonic() - started, 2)
        write_json(evidence_path, evidence)
    print(json.dumps({"status": evidence["status"], "evidence": evidence_path.name,
                      "failure": evidence.get("failure")}, ensure_ascii=False))
    return 0 if evidence["status"] == "passed" else 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    package = parser.add_mutually_exclusive_group(required=True)
    package.add_argument("--package-root", type=Path)
    package.add_argument("--python", type=Path, dest="python_executable", help="Bundled programa/python.exe to test")
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/windows-smoke"))
    parser.add_argument("--timeout", type=float, default=150)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker-output", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not 10 <= args.timeout <= 600:
        parser.error("--timeout must be between 10 and 600 seconds")
    if args.worker and args.worker_output is None:
        parser.error("internal worker requires --worker-output")
    if args.python_executable is not None:
        if args.python_executable.name.lower() != PYTHON_EXE:
            parser.error("--python must name the bundled python.exe")
        args.package_root = args.python_executable.resolve().parent.parent
    args.package_root = args.package_root.resolve()
    args.output_dir = args.output_dir.resolve()
    return args


if __name__ == "__main__":
    options = parse_args()
    raise SystemExit(run_worker(options) if options.worker else run_orchestrator(options))

