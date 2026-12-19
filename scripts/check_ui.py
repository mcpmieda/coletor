"""Local Chromium smoke test of the panel. A synthetic bridge only, without external sites."""
import json
import os
import tempfile
from pathlib import Path
from playwright.sync_api import expect, sync_playwright
from built_ui import serve

SCHOOL_TIMEZONE = 'America/Bahia'
EDIT_AGENDA_BUTTON = 'Editar agenda'
AGENDA_HEADING = 'Agenda de coleta'
SAVE_COUNT_JS = 'window.syntheticSaves.length'
DAY_AND_SHIFT_LABEL = 'Dia e turno'
MONDAY_MORNING_OPTION = 'Segunda · Matutino'

server, url = serve()
root = Path(__file__).resolve().parents[1]
out = Path(os.environ.get('QA_OUTPUT') or tempfile.mkdtemp(prefix='smecel-qa-'))
out.mkdir(parents=True, exist_ok=True)
errors = []
atlas_requests = []
try:
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH', p.chromium.executable_path), headless=True, args=['--no-sandbox'])
        prefs = {'schemaVersion':1,'schedule':None,'theme':'light','fox':{'version':1,'show':True,'animate':False},
                 'browser':{'visible':False},'classes':{'mode':'all'},'notifications':{'show':True}}
        page=browser.new_page(viewport={'width':1440,'height':1000},locale='pt-BR',reduced_motion='reduce')
        page.on('pageerror',lambda error: errors.append(str(error)))
        page.on('request', lambda r: atlas_requests.append(r.url) if r.url.endswith('/mascot/atlas.png') else None)
        shared = json.loads((root/'fixtures/agenda-weekdays.json').read_text(encoding='utf-8'))
        assert shared['timezone'] == SCHOOL_TIMEZONE
        # A uniform fixture exercises the simple editor; heterogeneous rules are tested separately below.
        for rule in shared['rules']:
            rule.update(times=['07:00', '07:30', '08:00'] if rule['enabled'] else [], recheck=None)
        collector = {'state': 'connect', 'code': None, 'active': False, 'localPaused': False, 'persistent': False,
                     'progress': {'completed': 0, 'total': 0, 'classLabel': None}, 'lastReceipt': None,
                     'settings': {'revision': 2, 'paused': False, 'schedule': shared}}
        init = 'window.syntheticSettings='+json.dumps(prefs)+';window.syntheticCollector='+json.dumps(collector)+''';
          window.syntheticSaves=[];window.syntheticConflict=true;
          window.pywebview={api:{get_institutional_access_status:async()=>({authenticated:true,authorized:true}),
            open_institutional_login:async()=>({ok:true}),logout_institutional_access:async()=>({ok:true}),
            get_local_recovery_status:async()=>({pending:false,count:0,oldest:null,newest:null,unreadable:false}),
            discard_local_pending_collection:async()=>({ok:true,discarded:false}),
            get_startup_snapshot:async()=>({paired:true,status:window.syntheticCollector,history:[],settings:window.syntheticSettings}),
            get_local_settings:async()=>({settings:window.syntheticSettings}),
            get_collector_status:async()=>window.syntheticCollector,
            get_collector_history:async()=>({entries:[]}),
            get_desktop_status:async()=>({tray_available:true,automatic_collection:true,autostart:true}),
            activate_collector:async()=>window.syntheticCollector,collect_now:async()=>window.syntheticCollector,
            save_shared_schedule:async(revision,schedule)=>{if(window.syntheticConflict)return {error:'Conflito',code:'revision-conflict'};
              if(revision!==window.syntheticCollector.settings.revision)return {error:'Conflito',code:'revision-conflict'};
              window.syntheticSaves.push(schedule);window.syntheticCollector.settings={revision:revision+1,paused:false,schedule};return window.syntheticCollector;}}};'''
        page.add_init_script(init)
        page.goto(url)
        # Desktop shell: four sidebar pages, agenda edited by periods in Tarefas.
        nav = page.get_by_role('navigation', name='Navegação principal')
        for label in ('Histórico', 'Registros', 'Ajustes', 'Tarefas'):
            nav.get_by_role('button', name=label, exact=True).click()
            expect(nav.get_by_role('button', name=label, exact=True)).to_have_attribute('aria-current', 'page')
        assert page.title(), 'Page identity missing'
        assert page.locator('vite-error-overlay').count() == 0
        # The fox is always there, drawn from one image, and stands still when the system asks.
        fox = page.get_by_role('img', name='Raposa vermelha, mascote do coletor')
        fox.wait_for()
        expect(fox).to_have_js_property('complete', True)
        assert fox.evaluate('img => img.complete && img.naturalWidth > 0'), 'Missing fox sprite'
        assert page.locator('.fox-stage').get_attribute('data-motion') == 'off'
        assert page.locator('.fox-button').evaluate('el => getComputedStyle(el).animationName') == 'none'
        page.emulate_media(reduced_motion='no-preference')
        page.locator('.fox-stage[data-motion=on]').wait_for()
        atlas_count = len(atlas_requests)
        page.get_by_role('button',name='Fazer carinho na raposa').click()
        expect(page.locator('.fox-stage')).to_have_attribute('data-pose', 'happy')
        assert len(atlas_requests) == atlas_count, 'Sprite animation fetched another image'
        page.emulate_media(reduced_motion='reduce')
        page.locator('.fox-stage[data-motion=off]').wait_for()
        # The saved theme is painted with the school's own accent.
        assert page.locator('html').get_attribute('data-theme') == 'light'
        assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()") == '#a32743'
        page.screenshot(path=str(out/'tasks-light.png'), full_page=True, animations='disabled')
        page.get_by_role('button', name=EDIT_AGENDA_BUTTON, exact=True).click()
        page.get_by_role('heading', name=AGENDA_HEADING).wait_for()
        page.get_by_label('Quando coletar').click()
        page.get_by_role('option', name='Em horários fixos').click()
        # Fixed times are time fields for the whole day: clear them, then add three.
        remove = page.locator('[role=dialog] button[aria-label^="Remover horário"]')
        while remove.count():
            remove.first.click()
        for _ in range(3):
            page.get_by_role('button', name='Adicionar horário').click()
        expect(remove).to_have_count(3)
        def type_time(target, index, hour, minute):
            field = target.get_by_role('group', name=f'Horário {index}', exact=True)
            segments = field.get_by_role('spinbutton')
            for segment, value in ((segments.nth(0), hour), (segments.nth(1), minute)):
                segment.click(); segment.press_sequentially(value)
        for index, hour, minute in ((1, '08', '15'), (2, '09', '00'), (3, '09', '55')):
            type_time(page, index, hour, minute)
        save = page.get_by_role('button', name='Salvar', exact=True)
        page.get_by_role('group', name='Horário 2', exact=True).get_by_role('spinbutton').first.press('Backspace')
        expect(save).to_be_disabled()
        expect(page.get_by_text('Preencha ou remova o horário incompleto.', exact=True)).to_be_visible()
        assert page.evaluate(SAVE_COUNT_JS) == 0
        type_time(page, 2, '08', '15')
        expect(save).to_be_disabled()
        type_time(page, 2, '08', '18')
        expect(save).to_be_disabled()
        type_time(page, 2, '09', '00')
        if save.is_disabled():
            raise AssertionError('Agenda save blocked: ' + page.get_by_role('dialog', name=AGENDA_HEADING, exact=True).inner_text()[-300:])
        page.get_by_role('button', name='Salvar', exact=True).click()
        expect(page.get_by_text('A agenda mudou em outro computador. Feche e abra de novo para ver a versão atual.', exact=True)).to_be_visible()
        expect(remove).to_have_count(3)  # The draft survives the conflict.
        page.evaluate('window.syntheticConflict=false')
        page.get_by_role('button', name='Salvar', exact=True).click()
        page.get_by_role('heading', name=AGENDA_HEADING).wait_for(state='hidden')
        assert page.evaluate(SAVE_COUNT_JS) == 1
        written = page.evaluate('window.syntheticSaves[0]')
        active = [r for r in written['rules'] if r['enabled']]
        expected_keys = {(r['weekday'], r['shift']) for r in shared['rules'] if r['enabled']}
        assert len(active) == len(expected_keys) > 0
        assert {(r['weekday'], r['shift']) for r in active} == expected_keys
        assert all(r['times'] == ['08:15', '09:00', '09:55'] and r['recheck'] is None for r in active)
        assert written['timezone'] == shared['timezone']
        page.screenshot(path=str(out/'schedule-recovery-after-save.png'),full_page=True,animations='disabled')
        page.get_by_role('button', name=EDIT_AGENDA_BUTTON, exact=True).click()
        page.get_by_role('button', name='Adicionar horário', exact=True).click()
        last_field = page.get_by_role('group', name='Horário 4', exact=True).get_by_role('spinbutton')
        last_field.nth(0).press('Backspace'); last_field.nth(0).press('Backspace')
        last_field.nth(1).press('Backspace'); last_field.nth(1).press('Backspace')
        expect(page.get_by_role('button', name='Salvar', exact=True)).to_be_disabled()
        page.get_by_role('button', name='Cancelar', exact=True).click()
        assert page.evaluate(SAVE_COUNT_JS) == 1
        page.close()
        custom = json.loads((root/'fixtures/agenda-heterogeneous.json').read_text(encoding='utf-8'))
        custom_page = browser.new_page(viewport={'width': 900, 'height': 700}, locale='pt-BR')
        custom_page.on('pageerror', lambda error: errors.append(str(error)))
        custom_page.add_init_script(init + ';window.syntheticConflict=false;window.syntheticCollector.settings.schedule=' + json.dumps(custom) + ';')
        custom_page.goto(url)
        custom_page.get_by_text('Horários por dia e turno — consultar agenda', exact=True).wait_for()
        custom_page.get_by_role('button', name=EDIT_AGENDA_BUTTON, exact=True).click()
        custom_page.get_by_role('button', name='Salvar', exact=True).click()
        custom_page.get_by_role('heading', name=AGENDA_HEADING).wait_for(state='hidden')
        assert custom_page.evaluate(SAVE_COUNT_JS) == 0  # No-op must not write anything.
        custom_page.get_by_role('button', name=EDIT_AGENDA_BUTTON, exact=True).click()
        custom_page.get_by_label(DAY_AND_SHIFT_LABEL, exact=True).click()
        custom_page.get_by_role('option', name=MONDAY_MORNING_OPTION, exact=True).click()
        type_time(custom_page, 1, '08', '15')
        try:
            expect(custom_page.get_by_role('button', name='Salvar', exact=True)).to_be_enabled()
        except AssertionError:
            raise AssertionError('Custom agenda blocked: ' + custom_page.get_by_role('dialog', name=AGENDA_HEADING, exact=True).inner_text()[-500:])
        custom_page.get_by_role('button', name='Salvar', exact=True).click()
        custom_page.get_by_role('heading', name=AGENDA_HEADING).wait_for(state='hidden')
        expected = json.loads(json.dumps(custom))
        expected['rules'][2]['times'][0] = '08:15'
        assert custom_page.evaluate('window.syntheticSaves') == [expected]
        custom_page.get_by_role('button', name=EDIT_AGENDA_BUTTON, exact=True).click()
        custom_page.get_by_label('Fuso horário', exact=True).fill('America/Invalid')
        expect(custom_page.get_by_role('button', name='Salvar', exact=True)).to_be_disabled()
        custom_page.get_by_label('Fuso horário', exact=True).fill('America/Manaus')
        expect(custom_page.get_by_role('button', name='Salvar', exact=True)).to_be_disabled()
        confirmation = custom_page.get_by_role('checkbox', name='Confirmo a alteração do fuso e dos horários de execução.')
        confirmation.focus(); confirmation.press('Space')
        expect(confirmation).to_be_checked()
        custom_page.get_by_role('button', name='Salvar', exact=True).click()
        custom_page.get_by_role('heading', name=AGENDA_HEADING).wait_for(state='hidden')
        expected['timezone'] = 'America/Manaus'
        assert custom_page.evaluate('window.syntheticSaves[1]') == expected
        custom_page.set_viewport_size({'width': 375, 'height': 720})
        custom_page.get_by_role('button', name=EDIT_AGENDA_BUTTON, exact=True).click()
        custom_page.get_by_label(DAY_AND_SHIFT_LABEL, exact=True).click()
        custom_page.get_by_role('option', name=MONDAY_MORNING_OPTION, exact=True).click()
        rows = custom_page.locator('[data-time-row]')
        last_id = rows.nth(2).get_attribute('data-time-row')
        custom_page.get_by_role('button', name='Remover horário 1', exact=True).click()
        expect(rows).to_have_count(2)
        assert rows.nth(1).get_attribute('data-time-row') == last_id
        expect(rows.first.get_by_role('spinbutton').first).to_be_focused()
        assert custom_page.get_by_role('dialog', name=AGENDA_HEADING, exact=True).evaluate('el=>el.scrollWidth<=el.clientWidth+1')
        custom_page.screenshot(path=str(out/'schedule-lossless-mobile.png'), full_page=True, animations='disabled')
        custom_page.get_by_role('button', name='Cancelar', exact=True).click()
        assert custom_page.evaluate(SAVE_COUNT_JS) == 2  # Cancelling removal does not write.
        custom_page.get_by_role('button', name=EDIT_AGENDA_BUTTON, exact=True).click()
        custom_page.get_by_label(DAY_AND_SHIFT_LABEL, exact=True).click()
        custom_page.get_by_role('option', name=MONDAY_MORNING_OPTION, exact=True).click()
        recheck = custom_page.get_by_role('group', name='Conferência do turno (opcional)', exact=True).get_by_role('spinbutton')
        for segment in (recheck.nth(0), recheck.nth(1)):
            segment.press('Backspace'); segment.press('Backspace')
        expect(custom_page.get_by_role('button', name='Salvar', exact=True)).to_be_enabled()
        recheck.nth(0).click(); recheck.nth(0).press_sequentially('12')
        expect(custom_page.get_by_role('button', name='Salvar', exact=True)).to_be_disabled()
        custom_page.get_by_label(DAY_AND_SHIFT_LABEL, exact=True).click()
        custom_page.get_by_role('option', name='Terça · Matutino', exact=True).click()
        expect(custom_page.get_by_role('button', name='Salvar', exact=True)).to_be_enabled()
        assert all(part.get_attribute('data-placeholder') == 'true' for part in recheck.all())
        custom_page.get_by_role('button', name='Cancelar', exact=True).click()
        assert custom_page.evaluate(SAVE_COUNT_JS) == 2
        custom_page.close()
        assert not errors,errors
        print(json.dumps({'passed':True,'checks':['desktop shell navigates its four pages','fox visible','fox pet interaction','one atlas reused without frame fetches','fox reduced-motion','saved theme painted','fixed times agenda','incomplete time blocks saving','agenda conflict keeps the draft and saves once resolved','unchanged agenda writes nothing','heterogeneous agenda saved without loss','timezone change needs confirmation','agenda mobile overflow','no browser exceptions'],'screenshots':str(out)},ensure_ascii=False))
        browser.close()
finally:
    server.shutdown(); server.server_close()
