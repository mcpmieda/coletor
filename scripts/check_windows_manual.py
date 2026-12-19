"""Real portable GUI -> private worker -> separate Edge, with synthetic routing."""
import argparse
import asyncio
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qsl, urlsplit

spec = importlib.util.spec_from_file_location('smoke', Path(__file__).with_name('check_windows_portable.py'))
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)
spec = importlib.util.spec_from_file_location('settings_smoke', Path(__file__).with_name('check_windows_settings.py'))
controls = importlib.util.module_from_spec(spec)
spec.loader.exec_module(controls)
HTML = 'text/html; charset=utf-8'
CHECKS = ['bundled_application', 'native_window_visible', 'prepared_without_browser', 'opening_requires_consent',
          'separate_edge_started', 'post_open_synthetic_login_navigation', 'classes_discovered_without_ct', 'selection_persisted_and_revalidated', 'no_student_link_opened',
          'closing_choice_ends_session', 'session_scope_cleared', 'browser_processes_stopped', 'owned_temporaries_removed', 'window_closed']


def _class_listing(year, organization, school):
    # Shape observed on 17/10/2026: titled header, 11 cells, ct + ano link.
    head='<thead><tr><th></th><th>Nº</th><th>CÓD <span>?</span></th><th>TURMA</th><th>ETAPA</th><th>MATRIZ</th><th>TURNO</th><th></th><th>%</th><th>RELATÓRIOS</th><th>OPÇÕES</th></tr></thead>'
    rows=''.join(f'<tr><td></td><td>{i}</td><td><a href="vinculoAlunoExibirTurma.php?ct={10+i}&ano={year}">{10+i}</a></td><td>Turma sintética {label}</td><td>Etapa sintética</td><td>Matriz sintética</td><td>MATUTINO</td><td>0/30</td><td></td><td></td><td></td></tr>' for i,label in [(1,'Alpha'),(2,'Beta')])
    return f'<html><head><meta charset="utf-8"><title>Listar Turmas - Ano Letivo {year}</title></head><body>{organization} / {school}<a role="combobox">ANO LETIVO: {year}</a><input placeholder="Digite o nome ou parte do nome de uma turma"><table id="tabelaTurmas">{head}<tbody id="tbodyTurmas">{rows}</tbody></table></body></html>'


class _SyntheticSmecel:
    """Routes of the separate Edge: synthetic login, class list and diary; captures are slowed down."""

    def __init__(self, progress, raw, module, list_path, organization, school):
        self.progress = progress
        self.raw = raw
        self.module = module
        self.list_path = list_path
        self.organization = organization
        self.school = school
        self.visits = 0
        self.captures = 0
        self.login_received = False

    def answer(self, request):
        """What the synthetic Smecel answers a request the gate let through: (content type, body), or False."""
        if '/qa-only-login' in request.url:
            self.login_received = request.method == 'POST' and request.post_data == 'SYNTHETIC_LOGIN_ONLY'
            return 'text/plain', b'synthetic login done'
        if urlsplit(request.url).path == self.list_path:
            self.visits += 1
            return self._class_list(request)
        if urlsplit(request.url).path.endswith('/diario_frequencia.php'):
            return HTML, self.raw.encode('utf-8')
        if urlsplit(request.url).path == '/favicon.ico':
            return False  # The tab's own icon, asked for by the Edge itself: no link of the page.
        Path(self.progress).with_name('unexpected-student-navigation.json').write_text(
            json.dumps({'unexpected': True, 'path': urlsplit(request.url).path, 'kind': request.resource_type}), encoding='utf-8')
        return False

    def _class_list(self, request):
        if self.visits == 1:
            login = """<html><body><input type=password value=SYNTHETIC_ONLY>
                    <button id=qa-sign-in>Entrar com exemplo</button><script>
                    document.querySelector('#qa-sign-in').onclick=()=>fetch('/qa-only-login', {method:'POST',body:'SYNTHETIC_LOGIN_ONLY'}).then(()=>location.href=location.href);
                    setTimeout(()=>document.querySelector('#qa-sign-in').click(),500);
                    </script></body></html>"""
            return HTML, login.encode('utf-8')
        year=int(dict(parse_qsl(urlsplit(request.url).query)).get('ano','2026'))
        Path(self.progress).write_text(json.dumps({'post_open_navigation': True, 'synthetic_login_received': self.login_received}), encoding='utf-8')
        return HTML, _class_listing(year, self.organization, self.school).encode('utf-8')

    def delay_captures(self, page):
        call = page.call
        async def delayed(script, *arguments):
            if script == self.module.DIARY_JS:
                self.captures += 1
                if self.captures == 2:
                    Path(self.progress).with_name('second-capture-started.json').write_text('{"started":true}', encoding='utf-8')
                await asyncio.sleep(1)
            return await call(script, *arguments)
        page.call = delayed


def synthetic_browser(progress):
    from coletor.demo import build_fixture
    from coletor.origin_proxy import OriginProxy
    import coletor.manual_worker as module
    raw = re.sub(r' data-(?:report|class-id|year|student-count|student-row|report-end)="[^"]*"', '',
                 build_fixture(include_edge_cases=False))
    from coletor.class_catalog import LIST_PATH, ORGANIZATION, SCHOOL
    smecel = _SyntheticSmecel(progress, raw, module, LIST_PATH, ORGANIZATION, SCHOOL)
    gate, source = module.request_verdict, module._SourcePage
    def request_verdict(request):
        # Only what the program's own gate lets through reaches the synthetic Smecel.
        verdict = gate(request)
        return smecel.answer(request) if verdict is True else verdict
    def source_page(edge):
        smecel.delay_captures(edge.page)
        return source(edge)
    def no_network():
        raise OSError('synthetic_upstream_forbidden')
    module.OriginProxy = lambda: OriginProxy(dial=no_network)
    module.request_verdict, module._SourcePage = request_verdict, source_page
    module.main()


LOAD_READY_JS = "[...document.querySelectorAll('button')].some(n=>['Carregar turmas do Smecel','Recarregar turmas'].includes(n.textContent.trim())&&!n.disabled)"


def _load_classes(window, proof_file, wait_for):
    # One click opens Edge and reads the list. The synthetic login
    # happens just after opening; without a saved access the operator
    # signs in and clicks again, exactly as the UI tells them.
    window.evaluate_js("(() => {const n=[...document.querySelectorAll('button')].find(n=>n.textContent.trim()==='Carregar turmas do Smecel');if(n&&!n.disabled)n.click();return true;})()")
    deadline=time.monotonic()+20
    while not proof_file.exists() and time.monotonic()<deadline:time.sleep(0.05)
    smoke.wait_js(window,"!!("+wait_for+") || ("+LOAD_READY_JS+")",50)
    if not window.evaluate_js("!!("+wait_for+")"):
        window.evaluate_js("(() => {const n=[...document.querySelectorAll('button')].find(n=>['Carregar turmas do Smecel','Recarregar turmas'].includes(n.textContent.trim()));if(n&&!n.disabled)n.click();return true;})()")
        smoke.wait_js(window,wait_for,50)


def _run_manual_flow(window, args, report, drivers):
    checks = report['checks']
    checks['native_window_visible'] = bool(window.native.Visible)
    alpha="[...document.querySelectorAll('input')].find(n=>n.getAttribute('aria-label')==='Selecionar Turma sintética Alpha')"
    year_ready="(()=>{const label=[...document.querySelectorAll('label')].find(n=>n.textContent.trim()==='Ano letivo');return document.getElementById(label?.htmlFor)?.disabled===false;})()"
    # Classes are chosen in Ajustes > Turmas > Somente as escolhidas > Escolher turmas.
    nav="document.querySelector('nav[aria-label=\"Navegação principal\"]')"
    smoke.wait_js(window, '!!'+nav)
    window.evaluate_js("(() => {const n=[..."+nav+".querySelectorAll('button')].find(n=>n.textContent.trim()==='Ajustes');n.click();return true;})()")
    smoke.wait_js(window, "[...document.querySelectorAll('h1')].some(n=>n.textContent.trim()==='Ajustes')")
    controls.click(window, 'Somente as escolhidas')
    smoke.wait_js(window, "[...document.querySelectorAll('button')].some(n=>n.textContent.trim()==='Escolher turmas'&&!n.disabled)")
    controls.click(window, 'Escolher turmas')
    smoke.wait_js(window, '!!window.pywebview?.api.prepare_manual_login && '+year_ready)
    checks['prepared_without_browser']=not drivers
    # Opening Edge requires the operator's explicit click on the button.
    checks['opening_requires_consent']=not drivers and window.evaluate_js("[...document.querySelectorAll('button')].some(n=>n.textContent.trim()==='Carregar turmas do Smecel')")
    progress=args.output.parent/'post-open-navigation.json'
    _load_classes(window, progress, alpha)
    checks['separate_edge_started']=len(drivers)==1 and drivers[0]._process is not None
    proof=json.loads(progress.read_text(encoding='utf-8')) if progress.exists() else {}
    checks['post_open_synthetic_login_navigation']=proof=={'post_open_navigation':True,'synthetic_login_received':True}
    if not checks['post_open_synthetic_login_navigation']:smoke.fail('post_open_navigation_blocked_before_capture')
    checks['classes_discovered_without_ct']=not window.evaluate_js("document.body.textContent.includes('Código numérico da turma no Smecel')")
    window.evaluate_js(alpha+".click();true")
    smoke.wait_js(window,"!document.querySelector('fieldset.class-choices').disabled && !!("+alpha+")?.checked")
    controls.click(window,'Fechar o Smecel')
    smoke.wait_js(window,year_ready)
    progress.unlink(missing_ok=True)
    _load_classes(window, progress, alpha+"?.checked")
    if not progress.exists():smoke.fail('second_login_not_completed')
    stored=json.loads((args.output.parent/'settings/class-selection.json').read_text(encoding='utf-8'))
    checks['selection_persisted_and_revalidated']=stored['profiles'][0]['selected_class_ids']==['11'] and set(stored)=={'schemaVersion','localRevision','profiles'}
    checks['no_student_link_opened']=not (args.output.parent/'unexpected-student-navigation.json').exists()
    # Concluir (not "Fechar o Smecel") must end the Edge session it opened.
    controls.click(window, 'Concluir')
    smoke.wait_js(window, "!document.querySelector('[role=dialog]')")
    window.evaluate_js("window.__manualStatus=null;window.pywebview.api.get_manual_session_status().then(r=>window.__manualStatus=r);true")
    smoke.wait_js(window, '!!window.__manualStatus')
    checks['closing_choice_ends_session']=window.evaluate_js("window.__manualStatus.state==='closed'") and all(d._process is None for d in drivers)
    window.evaluate_js("window.__manualStatus=null;window.pywebview.api.get_manual_session_status().then(r=>window.__manualStatus=r);true")
    smoke.wait_js(window, '!!window.__manualStatus')
    checks['session_scope_cleared'] = window.evaluate_js("window.__manualStatus.state==='closed' && window.__manualStatus.scope===null")
    checks['browser_processes_stopped'] = all(d.cleanup and d.cleanup['verified'] for d in drivers)
    checks['owned_temporaries_removed'] = all(d._temporary is None for d in drivers)
    report['status'] = 'passed' if all(checks.values()) else 'failed'


def _record_manual_failure(window, error, report, drivers, lock_module):
    report['failure'] = str(error) if isinstance(error, smoke.SmokeFailure) else 'manual_native_worker_failed'
    report['diagnostic'] = window.evaluate_js("""(() => ({
              prepareDisabled: [...document.querySelectorAll('button')].find(n=>n.textContent.trim()==='Carregar turmas do Smecel')?.disabled ?? null,
              closeVisible: [...document.querySelectorAll('button')].some(n=>n.textContent.trim()==='Fechar o Smecel'),
              errorVisible: !!document.querySelector('.error-message'),
              errorText: (document.querySelector('.error-message')?.textContent ?? '').slice(0, 200),
            }))()""")
    report['driver_diagnostic'] = [{'stopped': d._process is None,
                                  'cleanup_verified': bool(d.cleanup and d.cleanup['verified']),
                                  'temporary_removed': d._temporary is None,
                                  'temporary_error_codes': getattr(d, '_cleanup_errors', [])} for d in drivers]
    report['close_diagnostic'] = window.evaluate_js('window.__closeDiagnosis ?? null')
    report['temporary_lock_diagnostic'] = lock_module.locks(next(
        (d._temp_failed_path for d in drivers if getattr(d, '_temp_failed_path', None)), None))


def worker(args):
    if sys.stdin.readline().strip() != 'RUN':
        return 2
    from coletor.desktop_api import DesktopApi
    from coletor.manual_worker import BrowserWorker
    import coletor.desktop as desktop
    program = args.python.resolve().parent
    report = {'status': 'failed', 'checks': {}}
    checks = report['checks']
    drivers = []
    class FixtureBrowser(BrowserWorker):
        def _command(self):
            return [sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--browser-worker', '--progress', str(args.output.parent / 'post-open-navigation.json')]
    original = DesktopApi.__init__
    def initialize(api, *a, **kw):
        original(api, *a, **kw)
        def factory():
            driver = FixtureBrowser()
            drivers.append(driver)
            return driver
        api._manual_session._factory = factory
    DesktopApi.__init__ = initialize
    lock_spec = importlib.util.spec_from_file_location('qa_locks', Path(__file__).with_name('qa_lock_diagnostic.py'))
    lock_module = importlib.util.module_from_spec(lock_spec)
    lock_spec.loader.exec_module(lock_module)
    def exercise(window):
        try:
            _run_manual_flow(window, args, report, drivers)
        # Any failure in the native callback, even an interrupt, is recorded before the window closes.
        except BaseException as error:  # NOSONAR
            _record_manual_failure(window, error, report, drivers, lock_module)
        finally:
            smoke.close_window(window)
    try:
        checks['bundled_application'] = Path(desktop.__file__).resolve().parents[2] == program
        desktop.run_desktop(callback=exercise, settings_directory=args.output.parent / 'settings', access=smoke.synthetic_institutional_access())
        checks['window_closed'] = True
    # Any exit, even an interrupt, must still leave this worker's report.
    except BaseException:  # NOSONAR
        report['status'] = 'failed'
    # CI test script; the path is this workflow's own argument, not outside input.
    args.output.write_text(json.dumps(report), encoding='utf-8')  # NOSONAR
    return 0 if report['status'] == 'passed' else 1


def main():
    if '--browser-worker' in sys.argv:
        synthetic_browser(sys.argv[sys.argv.index('--progress') + 1])
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument('--python', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--worker', action='store_true')
    args = parser.parse_args()
    if args.worker:
        return worker(args)
    args.python, args.output = args.python.resolve(), args.output.resolve()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    job = smoke.WindowsJob()
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix='coletor-native-manual-') as directory:
            result = Path(directory) / 'result.json'
            command = [str(args.python), '-I', str(Path(__file__).resolve()), '--worker', '--python', str(args.python), '--output', str(result)]
            process = subprocess.Popen(command, cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            job.assign(process.pid)
            process.communicate(b'RUN\n', timeout=130)
            cleanup = job.finish(grace=0 if process.poll() is None else 5)
            report = json.loads(result.read_text(encoding='utf-8')) if result.exists() else {'status': 'failed', 'checks': {}}
            report.update(cleanup=cleanup, real_network=False, real_credentials=False)
            if process.returncode != 0 or not cleanup['verified'] or not all(report['checks'].get(k) is True for k in CHECKS):
                report['status'] = 'failed'
            args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
            print(json.dumps({'status': report['status'], 'evidence': args.output.name}))
            return 0 if report['status'] == 'passed' else 1
    finally:
        job.close()
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(5)


if __name__ == '__main__':
    raise SystemExit(main())
