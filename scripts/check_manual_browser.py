"""Private Windows Edge QA: every request is synthetic or aborted, no login."""
import argparse
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CHECKS = ["external_edge", "no_privileged_bridge", "exact_scope", "password_form_rejected",
          "credentials_removed", "outside_origin_blocked", "popup_closed", "read_claims_no_identity",
          "ephemeral_context_closed", "owned_processes_stopped", "get_redirect_destination_uncontacted",
          "post307_destination_uncontacted", "post308_destination_uncontacted", "authorized_redirect_preserved", "http2_disabled", "proxy_self_test", "webrtc_disabled", 'dpapi_source_session_restored',
          'diary_read_without_opening']


async def open_pages(edge):
    """How many windows and tabs the Edge has."""
    return sum(target["type"] == "page" for target in (await edge.send("Target.getTargets"))["targetInfos"])


# The deadline answers False instead of raising, and callers and tests pass timeout=.
async def wait_for_popup_shutdown(pages, timeout=5.0):  # NOSONAR
    """Allow the Edge's asynchronous target events to close a popup. `pages` answers how many are open.

    Check for the entire bounded window, not at one arbitrary 300 ms instant.
    A popup that survives the deadline remains an explicit security QA failure.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    await asyncio.sleep(0.1)  # Deliver the first target events even on fast Edge.
    while await pages() != 1:
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(min(0.05, max(0.0, deadline - loop.time())))
    return True


async def exercise_browser(output):
    from coletor.demo import build_fixture
    from coletor.edge import Edge
    from coletor.manual_session import captured_preview, source_url
    from coletor.manual_worker import CLEAN_JS, DIARY_JS, EDGE_ARGUMENTS, PAGE_SCRIPTS, request_verdict, stored_items_script
    # QA only: the cleaning the collection applies to the diary's text, here on the open page, where
    # scripts ran and a field can be typed into. The program itself never reads an open page.
    CAPTURE_JS = "() => (" + CLEAN_JS + ")(document, location.href)"
    from coletor.origin_proxy import OriginProxy, verify_proxy
    spec = importlib.util.spec_from_file_location('qa_https', Path(__file__).with_name('qa_https.py'))
    qa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qa)
    raw = re.sub(r' data-(?:report|class-id|year|student-count|student-row|report-end)="[^"]*"', '',
                 build_fixture(include_edge_cases=False))
    # All markers are INSIDE the captured report container, including dynamic
    # fields. This fails if serialization merely excludes outside elements.
    attack = """<form data-secret="QA_ATTRIBUTE_SECRET"><input value="QA_FIELD_SECRET"></form>
    <textarea>QA_TEXTAREA_SECRET</textarea><input type=hidden value="QA_HIDDEN_SECRET">
    <script>window.qaScript='QA_SCRIPT_SECRET';setTimeout(()=>document.querySelector('.container-fluid').insertAdjacentHTML('beforeend','<input class=qa-dynamic-field value=QA_DYNAMIC_SECRET>'),50)</script>
    <span data-secret="QA_ATTRIBUTE_SECRET" onclick="QA_EVENT_SECRET()" style="background:url(QA_STYLE_SECRET)"></span>"""
    raw = raw.replace('<div class="container-fluid">', '<div class="container-fluid">' + attack, 1)
    # One student with a sixth field after the five known ones, as a transferred student has.
    enrolled = 'Data da matrícula: <strong>[não coletado]</strong>'
    raw = raw.replace(enrolled, enrolled + '<br>Situação: <strong>TRANSFERIDO</strong>', 1)
    url = source_url("13331", 2026)
    checks = {}
    # QA ONLY: local self-signed TLS fixture; production never disables TLS validation.
    arguments = (*EDGE_ARGUMENTS, "--ignore-certificate-errors")
    with qa.SyntheticHttps(raw) as source, OriginProxy(dial=source.dial) as proxy:
        edge = await Edge.launch(proxy.configuration, False, arguments)
        try:
            page = edge.page
            await verify_proxy(page, proxy)
            checks["proxy_self_test"] = True
            await edge.configure(request_verdict, [*PAGE_SCRIPTS, stored_items_script(None)])
            async with asyncio.timeout(45):
                await page.goto(url)
                await page.wait_for("() => !!document.querySelector('.qa-dynamic-field')")
            await page.evaluate("""for (const small of document.querySelectorAll('.ls-box1 small')) {
              const fields=small.querySelectorAll('strong');
              fields[1].textContent='QA_BIRTH_SECRET';fields[2].textContent='QA_PARENT_SECRET';fields[4].textContent='QA_ENROLLMENT_SECRET';
            }""")
            checks["external_edge"] = True
            checks["webrtc_disabled"] = await page.evaluate("typeof RTCPeerConnection === 'undefined'")
            checks["no_privileged_bridge"] = await page.evaluate("!window.pywebview && !window.chrome?.webview")
            payload = await page.call(CAPTURE_JS)
            checks["exact_scope"] = payload["url"] == url
            markers = ['QA_ATTRIBUTE_SECRET', 'QA_FIELD_SECRET', 'QA_TEXTAREA_SECRET', 'QA_HIDDEN_SECRET',
                       'QA_SCRIPT_SECRET', 'QA_DYNAMIC_SECRET', 'QA_EVENT_SECRET', 'QA_STYLE_SECRET',
                       'QA_BIRTH_SECRET', 'QA_PARENT_SECRET', 'QA_ENROLLMENT_SECRET']
            checks["credentials_removed"] = all(marker not in json.dumps(payload) for marker in markers) and '<script' not in payload['html']
            # A collection reads the diary without opening it: the same capture, to the byte, from
            # a document that ran none of the page's scripts; and never from a login page.
            read = await page.call(DIARY_JS, url)
            moved = await page.call(DIARY_JS, '/qa-allowed-redirect')
            checks['diary_read_without_opening'] = (read == payload and bool(payload['html'])
                                                    and moved.get('html') == '' and moved.get('url') != url)
            result = captured_preview(payload, "13331", 2026)
            checks["read_claims_no_identity"] = (not result["capture"]["identity_verified"]
                                                 and not result["capture"]["roster_complete_verified"])
            await page.evaluate("document.querySelector('.container-fluid').insertAdjacentHTML('beforeend','<input type=password value=QA_PASSWORD_SECRET>')")
            login = await page.call(CAPTURE_JS)
            checks["password_form_rejected"] = login["password_form"] and login["html"] == '' and 'QA_PASSWORD_SECRET' not in json.dumps(login)
            outside = await page.evaluate("fetch('https://unapproved.invalid/blocked').then(()=>false,()=>true)")
            checks["outside_origin_blocked"] = outside and source.contacts == 0
            # As a person's click on a link that opens a new tab: Edge lets it open, and it is closed.
            await edge.send("Runtime.evaluate", {"expression": "window.open('https://unapproved.invalid/popup')", "userGesture": True}, page.session)
            checks["popup_closed"] = await wait_for_popup_shutdown(lambda: open_pages(edge))
            for path, method, name in [('/qa-redirect-get', 'GET', 'get_redirect_destination_uncontacted'),
                                       ('/qa-post307', 'POST', 'post307_destination_uncontacted'),
                                       ('/qa-post308', 'POST', 'post308_destination_uncontacted')]:
                failed = await page.call("""async ([path, method]) => {
                    try { await fetch(path, {method, ...(method==='POST' ? {body:'SYNTHETIC_CREDENTIAL_FIXTURE_ONLY'} : {})}); return false; }
                    catch { return true; }
                }""", [path, method])
                # The gate sees a redirect's destination too and refuses it before the Edge asks the proxy
                # for a connection (Playwright let redirects pass its routes, and the proxy refused them).
                checks[name] = failed and source.contacts == 0
            checks['authorized_redirect_preserved'] = await page.evaluate("fetch('/qa-allowed-redirect').then(r=>r.text()).then(t=>t==='synthetic redirect arrived')")
            checks['post307_destination_uncontacted'] &= source.post_checks == [True, True]
            checks['post308_destination_uncontacted'] &= source.post_checks == [True, True]
            checks['http2_disabled'] = bool(source.alpns) and 'h2' not in source.alpns
            cookies = await edge.cookies()
            synthetic_cookie_exists = any(cookie['name'] == 'coletor_synthetic_qa' for cookie in cookies)
            from coletor.protected_storage import ProtectedStorage
            with tempfile.TemporaryDirectory(prefix='coletor-dpapi-browser-fixture-') as protected_directory:
                protected = ProtectedStorage(protected_directory, consent=lambda: True)
                protected.bind('11111111-1111-4111-8111-111111111111', 1)
                protected.enable()  # Synthetic consent; no production dialog/key/account.
                protected.save_session({'cookies': cookies, 'origins': []})
                raw = (protected.directory / 'session.dpapi').read_bytes()
                restored = await Edge.launch(proxy.configuration, False, arguments, protected.load_session()['cookies'])
                try:
                    checks['dpapi_source_session_restored'] = (b'coletor_synthetic_qa' not in raw and
                        any(c['name'] == 'coletor_synthetic_qa' for c in await restored.cookies()))
                finally:
                    await restored.close()
                protected.clear()
        finally:
            profile = edge._profile
            await edge.close()
        # The session's Edge is gone with its whole profile, and another one starts with nothing of it.
        fresh = await Edge.launch(proxy.configuration, False, arguments)
        try:
            checks["ephemeral_context_closed"] = synthetic_cookie_exists and not os.path.exists(profile) and await fresh.cookies() == []
        finally:
            await fresh.close()
    # CI test script; the path is this workflow's own argument, not outside input.
    Path(output).write_text(json.dumps({"checks": checks, 'denied_destination_contacts': source.contacts}), encoding="utf-8")  # NOSONAR


def worker(output):
    if sys.stdin.readline().strip() != "RUN":
        return
    asyncio.run(exercise_browser(output))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--python', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--worker', action='store_true')
    args = parser.parse_args()
    if args.worker:
        worker(args.output)
        return
    spec = importlib.util.spec_from_file_location('portable_smoke', Path(__file__).with_name('check_windows_portable.py'))
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    job = smoke.WindowsJob()
    with tempfile.TemporaryDirectory(prefix='manual-browser-qa-') as directory:
        evidence = Path(directory) / 'result.json'
        env = os.environ.copy()
        env.update(TMP=directory, TEMP=directory)
        # CI test script; argument list, no shell, interpreter chosen by this workflow.
        process = subprocess.Popen([str(args.python), '-I', str(Path(__file__).resolve()), '--worker', '--output', str(evidence)],  # NOSONAR
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   text=True, env=env, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            job.assign(process.pid)
            process.communicate('RUN\n', timeout=90)
            worker_report = json.loads(evidence.read_text(encoding='utf-8')) if evidence.exists() else {}
            checks = worker_report.get('checks', {})
            cleanup = job.finish()
            checks['owned_processes_stopped'] = cleanup['verified']
            report = {'status': 'passed' if process.returncode == 0 and all(checks.get(k) is True for k in CHECKS) else 'failed',
                      'checks': checks, 'cleanup': cleanup, 'real_network': False, 'real_credentials': False,
                      'denied_destination_contacts': worker_report.get('denied_destination_contacts'),
                      'denied_destination_body_bytes': 0 if worker_report.get('denied_destination_contacts') == 0 else None}
            # CI test script; the path is this workflow's own argument, not outside input.
            args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')  # NOSONAR
            if report['status'] != 'passed':
                raise SystemExit('manual_browser_qa_failed')
        finally:
            job.close()
            if process.poll() is None:
                process.kill()
                process.wait(5)


if __name__ == '__main__':
    main()
