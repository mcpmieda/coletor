import { expect, test } from 'vitest';
import { failures24h, fmtCountdown, fmtDate, fmtDuration, groupReportRuns, groupRuns, logEvents, runSummary } from './runs';
import type { HistoryEntry } from '../collector';
import manualSession from '../../../app/coletor/manual_session.py?raw';

const history: HistoryEntry[] = [
  { at: 100, kind: 'collection-started', sent: 3 },
  { at: 110, kind: 'class-sent', label: '6A', sent: 30, unresolved: 0, conflicts: 0 },
  { at: 120, kind: 'failure', code: 'lease-fenced' },
  { at: 200, kind: 'collection-started', sent: 2 },
  { at: 210, kind: 'class-sent', label: '6A', sent: 30, unresolved: 1, conflicts: 0 },
  { at: 220, kind: 'class-sent', label: '6B', sent: 25, unresolved: 0, conflicts: 2 },
  { at: 230, kind: 'collection-finished', sent: 2 },
  { at: 300, kind: 'collection-started', sent: 15 },
  { at: 305, kind: 'class-sent', label: '6A', sent: 30, unresolved: 0, conflicts: 0 },
];

test('history becomes runs, newest first, with partial and running states', () => {
  const runs = groupRuns([...history].reverse());
  expect(runs.map(r => r.status)).toEqual(['running', 'review', 'partial']);
  expect(runs[1]).toMatchObject({ resolved: 55, unresolved: 1, conflicts: 2, finished: 230 });
  expect(runSummary(runs[1])).toBe('2 de 2 turma(s) · 55 aluno(s) · 1 não reconhecido(s) · 2 conflito(s)');
  expect(runSummary(runs[2])).toContain('1 de 3 turma(s)');
  expect(runSummary(runs[0])).toBe('Coletando · 1 de 15 turma(s)');
});

test('log lines are plain and leveled', () => {
  const events = logEvents(history);
  expect(events[0].message).toBe('6A enviada · 30 aluno(s)');
  const fenced = events.find(e => e.detail?.includes('Outro computador assumiu'));
  expect(fenced?.level).toBe('error');
  expect(fenced?.detail).not.toContain('lease-fenced');
  expect(events.find(e => e.message.startsWith('6B'))?.level).toBe('warn');
});

test('durations and countdowns', () => {
  expect(fmtDuration(0, 314)).toBe('5 min 14 s');
  expect(fmtDuration(0, null)).toBe('—');
  expect(fmtCountdown(new Date(90_000), 0)).toBe('1:30');
  expect(fmtCountdown(new Date(3_900_000), 0)).toBe('1 h 05 min');
  expect(fmtCountdown(null)).toBe('—');
  // A day or more away: the weekday and the time, in the computer's own zone.
  const monday = new Date(3 * 86_400_000 + 7 * 3_600_000);
  expect(fmtCountdown(monday, 0)).toBe(monday.toLocaleString('pt-BR', { weekday: 'short', hour: '2-digit', minute: '2-digit' }));
  expect(fmtCountdown(monday, 0)).toMatch(/^\D+\d{2}:\d{2}$/);
});

test('a paused run is closed as stopped and is not a failure', () => {
  const entries: HistoryEntry[] = [
    { at: 100, kind: 'collection-started', sent: 3 },
    { at: 110, kind: 'class-sent', label: '6A', sent: 30, unresolved: 0, conflicts: 0 },
    { at: 120, kind: 'collection-stopped', code: 'paused' },
    { at: 130, kind: 'late-cancelled', label: '07:15' },
  ];
  expect(groupRuns(entries)[0].status).toBe('stopped');
  expect(failures24h(entries, 200_000)).toBe(0);
  expect(logEvents(entries).find(e => e.message.includes('cancelado'))).toBeTruthy();
});

test('one 24 h failure count for the badge and the tile, including failures outside a run', () => {
  const entries: HistoryEntry[] = [
    { at: 1000, kind: 'failure', code: 'SOURCE_LOGIN_FAILED' },
    { at: 1100, kind: 'failure', code: 'ACCESS_UNAVAILABLE' },
    { at: 1200, kind: 'failure', code: 'lease-busy' },
  ];
  expect(failures24h(entries, 2_000_000)).toBe(1);
});

test('an unknown Smecel mark is one warning that names it and is not a failure', () => {
  const entries: HistoryEntry[] = [{ at: 200, kind: 'unknown-mark', code: 'X [ls-color-info]', label: '6A 2026 - MATUTINO' }];
  const [event] = logEvents(entries);
  expect(event).toMatchObject({ level: 'warn', message: 'Marcação desconhecida no Smecel: X [ls-color-info]' });
  expect(event!.detail).toContain('Vista primeiro em 6A 2026 - MATUTINO');
  expect(failures24h(entries, 201_000)).toBe(0);
});

test('a diary that went as the short message reads "sem alteração" (owner request 28/10/2026)', () => {
  const entries: HistoryEntry[] = [
    { at: 100, kind: 'class-sent', label: '7C', sent: 22, unresolved: 0, conflicts: 0 },
    { at: 200, kind: 'class-sent', label: '7C', sent: 22, unresolved: 0, conflicts: 0, unchanged: true },
  ];
  expect(logEvents(entries).map(e => e.message)).toEqual(['7C sem alteração · 22 aluno(s)', '7C enviada · 22 aluno(s)']);
});

test('an unread diary is one failure of its class, and the run goes on as partial', () => {
  const entries: HistoryEntry[] = [
    { at: 100, kind: 'collection-started', sent: 3 },
    { at: 110, kind: 'class-sent', label: '7C', sent: 22, unresolved: 0, conflicts: 0 },
    { at: 120, kind: 'class-failed', code: 'SOURCE_READ_FAILED', label: '7D' },
    { at: 130, kind: 'class-sent', label: '8A', sent: 32, unresolved: 0, conflicts: 0 },
    { at: 140, kind: 'collection-finished', sent: 3, code: 'SOURCE_READ_FAILED' },
  ];
  const [run] = groupRuns(entries);
  expect(run).toMatchObject({ status: 'partial', resolved: 54, finished: 140 });
  expect(runSummary(run!)).toContain('2 de 3 turma(s)');
  const failed = logEvents(entries).find(e => e.message.startsWith('7D'));
  expect(failed).toMatchObject({ level: 'error', detail: 'O Smecel demorou ou falhou ao abrir um diário.' });
  expect(failed!.message).toContain('As outras turmas seguiram');
  expect(failures24h(entries, 200_000)).toBe(1);
});

test('the weekly grid line says whether anything changed', () => {
  const entries: HistoryEntry[] = [
    { at: 100, kind: 'schedule-sent', sent: 0 },
    { at: 200, kind: 'schedule-sent', sent: 2 },
  ];
  expect(logEvents(entries).map(e => e.message)).toEqual(['Grade de horários enviada · 2 turma(s) com mudança', 'Grade de horários conferida · sem alteração']);
});

test('the grid and the incidents are steps of the run and lines of the log (29/10/2026)', () => {
  const entries: HistoryEntry[] = [
    { at: 400, kind: 'collection-started', sent: 1 },
    { at: 410, kind: 'class-sent', label: '6A', sent: 30, unresolved: 0, conflicts: 0 },
    { at: 420, kind: 'schedule-sent', sent: 0 },
    { at: 430, kind: 'incidents-sent', sent: 370, unresolved: 2, unchanged: true },
    { at: 440, kind: 'collection-finished', sent: 1 },
  ];
  const [run] = groupRuns(entries);
  expect(run.status).toBe('ok');
  expect(run.steps).toEqual([
    { label: 'Horário', detail: 'sem alteração', review: false },
    { label: 'Ocorrências', detail: '370 ocorrência(s) · sem alteração · 2 aluno(s) sem par na lista de alunos', review: true,
      readMs: undefined, sendMs: undefined },
  ]);
  const line = logEvents(entries).find(e => e.message.startsWith('Ocorrências'));
  expect(line).toMatchObject({ level: 'warn', message: 'Ocorrências conferidas · 370 ocorrência(s) · sem alteração · 2 aluno(s) sem par na lista de alunos' });
});

test('each student list says its year, and a year with nobody enrolled yet is no problem', () => {
  const entries: HistoryEntry[] = [
    { at: 100, kind: 'report-started' }, { at: 110, kind: 'report-finished', sent: 390 },
    { at: 200, kind: 'report-started', label: '2026' }, { at: 210, kind: 'report-failed', code: 'SOURCE_READ_FAILED', label: '2026', reason: 'smecel-timeout' },
    { at: 220, kind: 'report-started', label: '2027' }, { at: 230, kind: 'report-finished', label: '2027', sent: 360, code: 'REPORT_AWAITING_RELATION' },
    { at: 300, kind: 'report-started', label: '2028' }, { at: 310, kind: 'report-finished', label: '2028', sent: 0, code: 'REPORT_EMPTY' },
  ];
  expect(groupReportRuns(entries).map(r => [r.status, r.detail])).toEqual([
    ['ok', '2028 · nenhum aluno neste ano no Smecel'],
    ['review', '2027 · 360 linha(s) · enviado · aguardando a Conciliação'],
    ['error', '2026 · Não foi possível ler o diário de uma turma no Smecel. A coleta tenta de novo no próximo horário.'],
    ['ok', '390 linha(s) · enviado'],
  ]);
  const lines = logEvents(entries).map(e => [e.level, e.message]);
  expect(lines[0]).toEqual(['info', 'Relatório de alunos de 2028 conferido · nenhum aluno neste ano no Smecel']);
  expect(lines[3]).toEqual(['info', 'Relatório de alunos de 2027: leitura iniciada.']);
  expect(lines[4][1]).toContain('Relatório de alunos de 2026 não lido');
  expect(lines[7]).toEqual(['info', 'Relatório de alunos: leitura iniciada.']);
});

test('a Smecel that did not turn to the year yet is a wait, never a failure of the run', () => {
  const entries: HistoryEntry[] = [
    { at: 400, kind: 'collection-started', sent: 1 }, { at: 410, kind: 'class-sent', label: '6A', sent: 30 },
    { at: 420, kind: 'schedule-sent', sent: 0, code: 'SOURCE_OTHER_YEAR' }, { at: 430, kind: 'incidents-sent', sent: 0, code: 'SOURCE_OTHER_YEAR' },
    { at: 440, kind: 'collection-finished', sent: 1 }, { at: 500, kind: 'failure', code: 'SOURCE_OTHER_YEAR', reason: 'other-year' },
  ];
  const [run] = groupRuns(entries);
  expect([run.status, ...run.steps.map(s => s.detail)]).toEqual(['ok', 'o Smecel ainda mostra outro ano letivo', 'o Smecel ainda mostra outro ano letivo']);
  expect(failures24h(entries, 600_000)).toBe(0);
  expect(logEvents(entries).map(e => e.message)).toContain('Grade de horários conferida · o Smecel ainda mostra outro ano letivo');
});

test('incidents to fix in the Smecel are a warning naming the student, one per line', () => {
  // Owner decision 05/11/2026: the school finds an incident by the student, not by its number.
  const [event] = logEvents([{ at: 500, kind: 'incidents-sent', sent: 374, noticeTotal: 2, notices: [
    { name: 'ALUNO SINTÉTICO UM', classLabel: '6D 2026 - VESPERTINO', incident: '12288', sent: true,
      reason: 'data do afastamento em branco no Smecel (aparece como 31/12/1969); enviada sem essa data' },
    { name: 'ALUNO SINTÉTICO DOIS', classLabel: '6D 2026 - VESPERTINO', incident: '12289', sent: false,
      reason: 'data da ocorrência não reconhecida; não enviada' },
  ] }]);
  expect(event.level).toBe('warn');
  expect(event.wrap).toBe(true);
  expect(event.message).toContain('2 ocorrência(s) para conferir no Smecel');
  expect(event.detail?.split('\n')).toEqual([
    'ALUNO SINTÉTICO UM · 6D 2026 - VESPERTINO · ocorrência nº 12288 · data do afastamento em branco no Smecel (aparece como 31/12/1969); enviada sem essa data',
    'ALUNO SINTÉTICO DOIS · 6D 2026 - VESPERTINO · ocorrência nº 12289 · data da ocorrência não reconhecida; não enviada',
  ]);
  const [plain] = logEvents([{ at: 600, kind: 'incidents-sent', sent: 374 }]);
  expect(plain).toMatchObject({ level: 'info', detail: undefined, wrap: false });
});

test('each failure says what exactly happened (owner request 05/11/2026)', () => {
  const events = logEvents([
    { at: 700, kind: 'class-failed', code: 'SOURCE_READ_FAILED', label: '7A 2026 - MATUTINO', reason: 'smecel-timeout', readMs: 32400 },
    { at: 701, kind: 'failure', code: 'SOURCE_READ_FAILED', label: '7A 2026 - MATUTINO, 7B 2026 - MATUTINO', reason: 'two-in-a-row' },
    { at: 702, kind: 'failure', code: 'SOURCE_READ_FAILED', label: 'Ocorrências', reason: 'login-page' },
    { at: 703, kind: 'class-failed', code: 'SOURCE_READ_FAILED', label: '6A' },
  ]);
  const at = (t: number) => events.find(e => e.at === t)!;
  expect(at(700).detail).toBe('O Smecel não abriu a página no tempo limite (30 s). Costuma ser lentidão do Smecel. Esperou 32 s.');
  expect(at(701).message).toContain('Coleta interrompida');
  expect(at(701).detail).toBe('Falhou em 7A 2026 - MATUTINO, 7B 2026 - MATUTINO · Dois diários seguidos não abriram: o Smecel parece fora do ar.');
  expect(at(702).detail).toBe('Ocorrências · O Smecel pediu para entrar de novo (a sessão expirou).');
  // Older entries without a reason keep the general cause.
  expect(at(703).detail).toBe('O Smecel demorou ou falhou ao abrir um diário.');
});

test('every reason the Coletor can give has its own words, the browser still closing included', () => {
  const detail = (reason: string) => logEvents([{ at: 1, kind: 'class-failed', code: 'SOURCE_READ_FAILED', label: '6A', reason }])[0].detail;
  expect(detail('browser-closing')).toBe('O navegador da coleta anterior ainda estava fechando; a leitura é tentada de novo no próximo horário.');
  // The list is the backend's own (REASONS in manual_session.py): a new one never falls to the general cause unnoticed.
  const reasons = [.../REASONS = \{([^}]+)\}/.exec(manualSession)![1].matchAll(/"([a-z-]+)"/g)].map(match => match[1]);
  expect(reasons).toContain('browser-closing');
  expect(reasons.length).toBeGreaterThan(10);
  for (const reason of reasons) expect(detail(reason), reason).not.toBe('O Smecel demorou ou falhou ao abrir um diário.');
});

test('a grid or incidents failure is a failed step, and the run goes on to its own end', () => {
  // The Coletor only notes these (the frequency already sent stands) and records the closing fact later.
  const entries: HistoryEntry[] = [
    { at: 1000, kind: 'collection-started', sent: 2 },
    { at: 1060, kind: 'class-sent', label: '6A', sent: 30, unresolved: 0, conflicts: 0 },
    { at: 1120, kind: 'class-sent', label: '6B', sent: 28, unresolved: 0, conflicts: 0 },
    { at: 1130, kind: 'failure', code: 'SOURCE_READ_FAILED', label: 'Grade de horários', reason: 'smecel-timeout' },
    { at: 1500, kind: 'incidents-sent', sent: 370, unchanged: true },
    { at: 1501, kind: 'collection-finished', sent: 2 },
  ];
  const [run] = groupRuns(entries);
  expect(run).toMatchObject({ status: 'partial', finished: 1501, problem: null, resolved: 58 });
  expect(run.steps.map(s => [s.label, !!s.failed])).toEqual([['Horário', true], ['Ocorrências', false]]);
  expect(run.steps[0].detail).toContain('tempo limite');
  expect(runSummary(run)).toBe('2 de 2 turma(s) · 58 aluno(s)');
  // A failure that stops the run still closes it there.
  const [stopped] = groupRuns([...entries.slice(0, 2), { at: 1070, kind: 'failure', code: 'SOURCE_READ_FAILED', label: '6B', reason: 'two-in-a-row' }]);
  expect(stopped).toMatchObject({ status: 'partial', finished: 1070 });
});

test('a run with no closing fact is still going only while the Coletor says so', () => {
  const entries: HistoryEntry[] = [
    { at: 100, kind: 'collection-started', sent: 15 },
    { at: 160, kind: 'class-sent', label: '6A', sent: 30, unresolved: 0, conflicts: 0 },
  ];
  expect(groupRuns(entries, true)[0].status).toBe('running');
  // Cut by a shutdown: nothing is collecting any more.
  const [cut] = groupRuns(entries, false);
  expect(cut).toMatchObject({ status: 'error', finished: null, problem: 'Interrompida antes de terminar.' });
  expect(runSummary(cut)).toBe('1 de 15 turma(s) · 30 aluno(s) · Interrompida antes de terminar.');
  expect(groupRuns([], false)).toEqual([]);
});

test('a log line keeps its key when newer facts arrive, and dates never break the page', () => {
  const older: HistoryEntry[] = [{ at: 100.001, kind: 'class-sent', label: '6A', sent: 30 }, { at: 100.002, kind: 'class-sent', label: '6B', sent: 28 }];
  const ids = logEvents(older).map(e => e.id);
  expect(new Set(ids).size).toBe(2);
  expect(logEvents([{ at: 101, kind: 'collection-finished' }, ...older]).map(e => e.id).slice(1)).toEqual(ids);
  expect(fmtDate(1_700_000_000)).toMatch(/^\d{2}\/\d{2}\/\d{4},? \d{2}:\d{2}$/);
  expect(fmtDate(NaN)).toBe('—');
});

test('counts the classes that were the same from their one fact (19/12/2026)', () => {
  const entries: HistoryEntry[] = [
    { at: 100, kind: 'collection-started', sent: 15 },
    { at: 110, kind: 'class-sent', label: '7A', sent: 34, unresolved: 0, conflicts: 0 },
    { at: 150, kind: 'classes-unchanged', sent: 14, students: 359, conflicts: 0, readMs: 42_000 },
    { at: 160, kind: 'incidents-sent', sent: 434, unchanged: true },
    { at: 161, kind: 'collection-finished', sent: 15 },
  ];
  const [run] = groupRuns(entries, false);
  expect(run.status).toBe('ok');
  expect(runSummary(run)).toBe('15 de 15 turma(s) · 393 aluno(s)');
  expect(run.steps[0]).toMatchObject({ label: 'Turmas sem alteração', detail: '14 turma(s) · 359 aluno(s)', review: false });
  expect(logEvents(entries).find(e => e.message.startsWith('Turmas sem'))?.message).toBe('Turmas sem alteração · 14 turma(s) · 359 aluno(s)');
  // A run stopped before its last classes is still partial: the same ones count, the missing do not.
  const [cut] = groupRuns([...entries.slice(0, 2), { at: 150, kind: 'classes-unchanged', sent: 10, students: 250 }, entries[4]], false);
  expect(cut.status).toBe('partial');
});
