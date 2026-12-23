import { COLLECTOR_CODES, type HistoryEntry } from '../collector';

interface ClassResult { label: string; sent: number; unresolved: number; conflicts: number; readMs?: number; sendMs?: number }
/** A step of the run besides the classes (owner request 29/10/2026): the weekly grid, the incidents.
 *  failed: the step was not read; the run went on without it. */
interface StepResult { label: string; detail: string; review: boolean; failed?: boolean; readMs?: number; sendMs?: number }
export interface Run {
  id: string; started: number; finished: number | null; status: 'ok' | 'review' | 'partial' | 'stopped' | 'error' | 'running';
  total: number; classes: ClassResult[]; steps: StepResult[]; resolved: number; unresolved: number; conflicts: number; problem: string | null;
  /** Classes whose diary was the same as last sent: one fact for them all, none listed by name. */
  same: number;
}
/** The classes a run went through: the ones listed and the ones that were the same. */
export const classesDone = (run: Run) => run.classes.length + run.same;

const INTERRUPTED = 'Interrompida antes de terminar.';
/** The Coletor's label of a failure it only notes, and the step it belongs to: the frequency
 *  already sent stands and the run goes on to its own closing fact. */
const STEP_OF_FAILURE: Record<string, string> = { 'Grade de horários': 'Horário', 'Ocorrências': 'Ocorrências' };
export const isStepFailure = (e: HistoryEntry) => e.kind === 'failure' && !!e.label && Object.hasOwn(STEP_OF_FAILURE, e.label);

/** Collections (start → classes → finish/failure) from the local history, newest first.
 *  running: whether the Coletor says a collection is going on now. A run cut by a shutdown has no
 *  closing fact, and without it would read as still collecting. */
export function groupRuns(entries: readonly HistoryEntry[], running = true): Run[] {
  const runs: Run[] = [];
  let current: Run | null = null;
  for (const e of [...entries].sort((a, b) => a.at - b.at)) current = takeFact(runs, current, e);
  if (current) runs.push(running ? current : closeRun(current, null, 'error', INTERRUPTED));
  return runs.reverse();
}

/** Takes one fact of the history (oldest first) into the runs; returns the run still going on after it. */
function takeFact(runs: Run[], current: Run | null, e: HistoryEntry): Run | null {
  if (e.kind === 'collection-started') {
    if (current) runs.push(closeRun(current, e.at, 'error', INTERRUPTED));
    return { id: String(e.at), started: e.at, finished: null, status: 'running', total: e.sent ?? 0, classes: [], steps: [], resolved: 0, unresolved: 0, conflicts: 0, problem: null, same: 0 };
  }
  if (isStepFailure(e)) {
    current?.steps.push({ label: STEP_OF_FAILURE[e.label!], detail: failureCause(e) ?? problemText(e.code), review: true, failed: true });
    return current;
  }
  if (!current || addPart(current, e)) return current;
  const end = runEnd(current, e);
  if (!end) return current;
  runs.push(closeRun(current, e.at, end[0], end[1]));
  return null;
}

/** Adds a class or a step to the run going on; false when the fact is neither. */
function addPart(run: Run, e: HistoryEntry): boolean {
  if (e.kind === 'class-sent') {
    const item = { label: e.label ?? 'Turma', sent: e.sent ?? 0, unresolved: e.unresolved ?? 0, conflicts: e.conflicts ?? 0, readMs: e.readMs, sendMs: e.sendMs };
    run.classes.push(item); run.resolved += item.sent; run.unresolved += item.unresolved; run.conflicts += item.conflicts;
    return true;
  }
  if (e.kind === 'classes-unchanged') {
    run.same += e.sent ?? 0; run.resolved += e.students ?? 0; run.conflicts += e.conflicts ?? 0;
    run.steps.push(stepResult(e));
    return true;
  }
  if (e.kind === 'schedule-sent' || e.kind === 'incidents-sent') {
    run.steps.push(stepResult(e));
    return true;
  }
  return false;
}

/** The status and problem a closing fact ends the run going on with; null for any other fact. */
function runEnd(run: Run, e: HistoryEntry): [Run['status'], string | null] | null {
  if (e.kind === 'collection-finished') return e.code ? ['review', problemText(e.code)] : ['ok', null];
  if (e.kind === 'failure') return [classesDone(run) ? 'partial' : 'error', problemText(e.code)];
  // Paused (here or by the school) or taken over by another PC: not a failure.
  if (e.kind === 'collection-stopped') return ['stopped', problemText(e.code)];
  return null;
}

function closeRun(run: Run, finished: number | null, status: Run['status'], problem: string | null): Run {
  run.finished = finished; run.problem = problem;
  run.status = closedStatus(run, status);
  return run;
}

// A class or a step that did not go is partial; sent but with students to reconcile is not the same as clean.
function closedStatus(run: Run, status: Run['status']): Run['status'] {
  if ((status === 'ok' || status === 'review') && (classesDone(run) < run.total || run.steps.some(s => s.failed))) return 'partial';
  return status === 'ok' && (run.unresolved || run.conflicts) ? 'review' : status;
}

function sameText(e: HistoryEntry): string {
  return [`${e.sent ?? 0} turma(s)`, `${e.students ?? 0} aluno(s)`, e.conflicts ? `${e.conflicts} conflito(s)` : ''].filter(Boolean).join(' · ');
}

function stepResult(e: HistoryEntry): StepResult {
  if (e.kind === 'classes-unchanged')
    return { label: 'Turmas sem alteração', detail: sameText(e), review: !!e.conflicts, readMs: e.readMs };
  const other = e.code === 'SOURCE_OTHER_YEAR';
  if (e.kind === 'schedule-sent')
    return { label: 'Horário', detail: scheduleText(e), review: other };
  return { label: 'Ocorrências', detail: incidentsText(e), review: other || !!e.unresolved || e.code === 'INCIDENTS_PARTIAL' || !!e.noticeTotal,
    readMs: e.readMs, sendMs: e.sendMs };
}

/** The Smecel turns to a new year when it does: until then the Coletor waits for its pages. */
const OTHER_YEAR = 'o Smecel ainda mostra outro ano letivo';

function scheduleText(e: HistoryEntry): string {
  if (e.code === 'SOURCE_OTHER_YEAR') return OTHER_YEAR;
  return e.sent ? `${e.sent} turma(s) com mudança` : 'sem alteração';
}

function incidentsText(e: HistoryEntry): string {
  if (e.code === 'SOURCE_OTHER_YEAR') return OTHER_YEAR;
  return [`${e.sent ?? 0} ocorrência(s)${e.unchanged ? ' · sem alteração' : ''}`,
    e.unresolved ? `${e.unresolved} aluno(s) sem par na lista de alunos` : '',
    e.noticeTotal ? `${e.noticeTotal} ocorrência(s) para conferir no Smecel` : '',
    e.code === 'INCIDENTS_PARTIAL' ? 'leitura incompleta: nada é dado como apagado' : ''].filter(Boolean).join(' · ');
}

/** One line per incident to fix in the Smecel: the student first, the school finds it that way. */
function incidentNotices(e: HistoryEntry): string | undefined {
  if (!e.notices?.length) return undefined;
  const lines = e.notices.map(n => [n.name || 'Aluno sem nome na lista', n.classLabel, n.incident ? `ocorrência nº ${n.incident}` : '', n.reason]
    .filter(Boolean).join(' · '));
  const more = (e.noticeTotal ?? 0) - e.notices.length;
  if (more > 0) lines.push(`e mais ${more} ocorrência(s)`);
  return lines.join('\n');
}

function problemText(code?: string): string {
  return (code && COLLECTOR_CODES[code]) || 'Confira a conexão e tente novamente.';
}

export function runSummary(run: Run): string {
  if (run.status === 'running') return `Coletando · ${classesDone(run)} de ${run.total} turma(s)`;
  const parts = [`${classesDone(run)} de ${run.total} turma(s)`, `${run.resolved} aluno(s)`];
  if (run.unresolved) parts.push(`${run.unresolved} não reconhecido(s)`);
  if (run.conflicts) parts.push(`${run.conflicts} conflito(s)`);
  return parts.join(' · ') + (run.problem && run.status !== 'ok' ? ` · ${run.problem}` : '');
}

/** One run of the Smecel "Relatório de alunos" (owner decision 29/10/2026), its own history. */
interface ReportRun {
  id: string; started: number; finished: number | null; status: Run['status'];
  rows: number; pending: number; issues: number; unchanged: boolean; detail: string; readMs?: number; sendMs?: number;
}
const REPORT_OUTCOME: Record<string, string> = {
  REPORT_REVIEW: 'nada aplicado: confira na Conciliação',
  REPORT_AWAITING_RELATION: 'aguardando a Conciliação',
};
/** The year of a student list ('' in a fact from before there could be two). */
const ofYear = (e: HistoryEntry) => (e.label ? ` de ${e.label}` : '');
const withYear = (e: HistoryEntry, text: string) => (e.label ? `${e.label} · ${text}` : text);
/** What a finished list left to see: a year with nobody enrolled yet is no news. */
const reportNeedsLook = (e: HistoryEntry) => (!!e.code && e.code !== 'REPORT_EMPTY') || !!e.conflicts;

/** Report runs (started → finished/failed) from the local history, newest first; running as in groupRuns. */
export function groupReportRuns(entries: readonly HistoryEntry[], running = true): ReportRun[] {
  const runs: ReportRun[] = [];
  let current: ReportRun | null = null;
  for (const e of [...entries].sort((a, b) => a.at - b.at)) {
    if (e.kind === 'report-started') {
      if (current) runs.push({ ...current, status: 'error', finished: e.at, detail: INTERRUPTED });
      current = { id: `r${e.at}`, started: e.at, finished: null, status: 'running', rows: 0, pending: 0, issues: 0, unchanged: false, detail: withYear(e, 'lendo o relatório') };
    } else if (e.kind === 'report-finished' && current) {
      runs.push(finishedReport(current, e));
      current = null;
    } else if (e.kind === 'report-failed' && current) {
      runs.push({ ...current, finished: e.at, status: 'error', detail: withYear(e, problemText(e.code)) });
      current = null;
    }
  }
  if (current) runs.push(running ? current : { ...current, status: 'error', detail: INTERRUPTED });
  return runs.reverse();
}

function finishedReport(run: ReportRun, e: HistoryEntry): ReportRun {
  const issues = e.conflicts ?? 0, pending = e.unresolved ?? 0;
  return { ...run, finished: e.at, rows: e.sent ?? 0, pending, issues, unchanged: !!e.unchanged,
    status: reportNeedsLook(e) || pending ? 'review' : 'ok', readMs: e.readMs, sendMs: e.sendMs,
    detail: withYear(e, reportDetail(e)) };
}

function reportDetail(e: HistoryEntry): string {
  if (e.code === 'REPORT_EMPTY') return 'nenhum aluno neste ano no Smecel';
  return [`${e.sent ?? 0} linha(s)${e.unchanged ? ' · sem alteração' : ' · enviado'}`,
    e.unresolved ? `${e.unresolved} pendente(s) na Conciliação` : '',
    e.conflicts ? `${e.conflicts} diferença(s) listada(s) na Conciliação` : '',
    e.code ? REPORT_OUTCOME[e.code] ?? '' : ''].filter(Boolean).join(' · ');
}

export type Level = 'info' | 'warn' | 'error';
/** wrap: the detail is shown whole, one line per item, instead of cut to one line. */
interface LogEvent { id: string; at: number; level: Level; message: string; detail?: string; wrap?: boolean }

const EVENT_TEXT: Record<string, [Level, string]> = {
  activated: ['info', 'Coleta automática ativada neste computador.'],
  paused: ['warn', 'Coleta pausada neste computador.'],
  resumed: ['info', 'Coleta retomada neste computador.'],
  'report-paused': ['warn', 'Relatório de alunos pausado neste computador. A frequência continua.'],
  'report-resumed': ['info', 'Relatório de alunos retomado neste computador.'],
  'collection-started': ['info', 'Coleta iniciada.'],
  'collection-finished': ['info', 'Coleta concluída.'],
  superseded: ['warn', 'Lote interrompido substituído por uma nova leitura.'],
  'queue-quarantined': ['warn', 'Fila cifrada de um acesso anterior separada; ela não podia mais ser lida nem conferida.'],
  'queue-restored': ['info', 'Lote(s) separado(s) voltaram a ser lidos e foram devolvidos à fila para conferência.'],
  'queue-expired': ['warn', 'Lote(s) sem recibo com mais de 7 dias descartado(s) da fila local.'],
  'late-cancelled': ['info', 'Horário atrasado cancelado: ele saiu da agenda enquanto a coleta anterior rodava.'],
  'collection-stopped': ['info', 'Coleta interrompida (pausa ou outro computador assumiu).'],
  'late-start': ['info', 'Horário que chegou durante a coleta anterior: coletado logo depois, uma vez só.'],
  'login-retry': ['info', 'A sessão do Smecel expirou: o Coletor entrou de novo e leu na hora.'],
  'login-catch-up': ['info', 'Horário(s) perdido(s) esperando a entrada no Smecel: coletado logo depois, uma vez só.'],
  'standby-takeover': ['warn', 'O computador que coletava parou no meio: este assumiu e coletou o que faltava.'],
};
const QUIET = new Set(['lease-busy', 'paused', 'CANCELLED', 'NO_CLASSES_IN_SHIFT', 'year-closed']);
/** Short, plain cause of each failure (Registros detail), instead of the technical code. */
const FAILURE_CAUSE: Record<string, string> = {
  ACCESS_UNAVAILABLE: 'Internet ou Ecossistema fora do ar por um tempo.',
  unavailable: 'Resposta estranha do Ecossistema. Se repetir, avise o suporte.',
  'lease-fenced': 'Outro computador assumiu ou a conexão caiu no envio.',
  'revision-conflict': 'Alguém mudou dados no Ecossistema durante o envio.',
  'not-authorized': 'O acesso deste computador expirou ou foi retirado.',
  ACCESS_REQUIRED: 'Este computador precisa entrar no Ecossistema de novo.',
  SOURCE_LOGIN_REQUIRED: 'A sessão do Smecel expirou.',
  SOURCE_LOGIN_FAILED: 'E-mail ou senha do Smecel não aceitos.',
  SOURCE_READ_FAILED: 'O Smecel demorou ou falhou ao abrir um diário.',
  CLOCK_OUT_OF_SYNC: 'Data ou hora do computador erradas.',
  PROTECTED_STORAGE_UNAVAILABLE: 'O Windows não conseguiu guardar os dados com segurança.',
};
/** What exactly failed, from the collector's reason code (owner request 05/11/2026). */
const REASON_TEXT: Record<string, string> = {
  'smecel-timeout': 'O Smecel não abriu a página no tempo limite (30 s). Costuma ser lentidão do Smecel.',
  'worker-timeout': 'O navegador do Coletor não respondeu a tempo e foi reiniciado.',
  network: 'A conexão com o Smecel caiu ou foi recusada. Confira a internet deste computador.',
  'login-page': 'O Smecel pediu para entrar de novo (a sessão expirou).',
  'class-not-listed': 'A turma não aparece mais na lista de turmas do Smecel.',
  'diary-structure': 'O diário abriu, mas veio num formato que o Coletor não reconhece.',
  'page-changed': 'A página do Smecel mudou durante a leitura.',
  'too-large': 'A página do Smecel veio maior que o limite de leitura.',
  'browser-closed': 'O navegador do Coletor fechou durante a leitura.',
  unrecognized: 'A página do Smecel veio num formato que o Coletor não reconhece.',
  'session-reset': 'A lista de turmas da sessão foi perdida depois de uma falha anterior.',
  'list-reload-failed': 'Depois da falha, a lista de turmas do Smecel também não abriu: o Smecel parece fora do ar.',
  'two-in-a-row': 'Dois diários seguidos não abriram: o Smecel parece fora do ar.',
  'browser-closing': 'O navegador da coleta anterior ainda estava fechando; a leitura é tentada de novo no próximo horário.',
  'other-year': 'A página do Smecel veio com outro ano letivo.',
  'internal-error': 'Erro interno do Coletor. Informe ao suporte o local indicado.',
};

/** The specific cause when the collector knows it, else the general one of the code. */
function failureCause(e: HistoryEntry): string | undefined {
  const waited = typeof e.readMs === 'number' && e.readMs >= 1000 ? ` Esperou ${Math.round(e.readMs / 1000)} s.` : '';
  const specific = e.reason ? REASON_TEXT[e.reason] : undefined;
  if (specific) return specific + waited;
  return e.code ? FAILURE_CAUSE[e.code] : undefined;
}

// The collector retries these by itself: worth seeing, not counted as failures.
const TEMPORARY = new Set(['ACCESS_UNAVAILABLE', 'SOURCE_OTHER_YEAR']);

/** One readable line per history fact, newest first (Registros). */
export function logEvents(entries: readonly HistoryEntry[]): LogEvent[] {
  return [...entries].sort((a, b) => b.at - a.at).map(e => logEvent(e));
}

function logEvent(e: HistoryEntry): LogEvent {
  // The Coletor never gives two facts the same 'at': the key stays the same as new facts arrive.
  const id = `${e.at}:${e.kind}`;
  switch (e.kind) {
    case 'class-sent': return classSentEvent(id, e);
    case 'classes-unchanged': return { id, at: e.at, level: e.conflicts ? 'warn' : 'info', message: `Turmas sem alteração · ${sameText(e)}` };
    case 'schedule-sent':
      return { id, at: e.at, level: 'info', message: `Grade de horários ${e.sent ? 'enviada' : 'conferida'} · ${scheduleText(e)}` };
    case 'incidents-sent': return incidentsEvent(id, e);
    case 'report-started': return { id, at: e.at, level: 'info', message: `Relatório de alunos${ofYear(e)}: leitura iniciada.` };
    case 'report-finished': return reportFinishedEvent(id, e);
    case 'report-failed': return reportFailedEvent(id, e);
    case 'class-failed':
      // The run went on with the other classes (owner request 28/10/2026).
      return { id, at: e.at, level: 'error', message: `${e.label ?? 'Turma'}: diário não lido. As outras turmas seguiram; esta é lida de novo no próximo horário.`,
        detail: failureCause(e) };
    case 'unknown-mark':
      // Logged once per mark (owner request 20/10/2026): the mark itself and where it first appeared.
      return { id, at: e.at, level: 'warn', message: `Marcação desconhecida no Smecel: ${e.code ?? '?'}`,
        detail: [e.label ? `Vista primeiro em ${e.label}` : '', 'Essa posição não entra nas contas até o coletor ser atualizado'].filter(Boolean).join(' · ') };
    case 'failure': return failureEvent(id, e);
    default: {
      const [level, message] = EVENT_TEXT[e.kind] ?? ['info', e.kind];
      return { id, at: e.at, level, message, detail: e.label };
    }
  }
}

function classSentEvent(id: string, e: HistoryEntry): LogEvent {
  const extra = [
    e.unresolved ? `${e.unresolved} não reconhecido(s): nome sem par na lista de alunos` : '',
    e.conflicts ? `${e.conflicts} conflito(s): marcação mudou no Smecel, decida no Centro` : '',
  ].filter(Boolean).join(' · ');
  // The same diary as last sent is not sent again (owner request 28/10/2026: say so).
  const sent = e.unchanged ? 'sem alteração' : 'enviada';
  return { id, at: e.at, level: e.unresolved || e.conflicts ? 'warn' : 'info', message: `${e.label ?? 'Turma'} ${sent} · ${e.sent ?? 0} aluno(s)`, detail: extra || undefined };
}

function incidentsEvent(id: string, e: HistoryEntry): LogEvent {
  return { id, at: e.at, level: e.unresolved || e.code === 'INCIDENTS_PARTIAL' || e.noticeTotal ? 'warn' : 'info',
    message: `Ocorrências ${e.unchanged || e.code === 'SOURCE_OTHER_YEAR' ? 'conferidas' : 'enviadas'} · ${incidentsText(e)}`,
    detail: incidentNotices(e), wrap: !!e.notices?.length };
}

function reportFinishedEvent(id: string, e: HistoryEntry): LogEvent {
  return { id, at: e.at, level: reportNeedsLook(e) ? 'warn' : 'info',
    message: `Relatório de alunos${ofYear(e)} ${e.unchanged || e.code === 'REPORT_EMPTY' ? 'conferido' : 'enviado'} · ${reportDetail(e)}` };
}

function reportFailedEvent(id: string, e: HistoryEntry): LogEvent {
  const level: Level = TEMPORARY.has(e.code ?? '') ? 'warn' : 'error';
  const cause = e.code === 'SOURCE_READ_FAILED' ? 'o Smecel demorou ou falhou ao gerar o relatório. A próxima leitura tenta de novo.' : problemText(e.code);
  return { id, at: e.at, level, message: `Relatório de alunos${ofYear(e)} não lido: ${cause}`, detail: failureCause(e) };
}

function failureLevel(code?: string): Level {
  if (QUIET.has(code ?? '')) return 'info';
  return TEMPORARY.has(code ?? '') ? 'warn' : 'error';
}

function failureEvent(id: string, e: HistoryEntry): LogEvent {
  const level = failureLevel(e.code);
  // The run stopped before the remaining classes (05/11/2026): say so, and which classes failed.
  if (e.reason === 'two-in-a-row' || e.reason === 'list-reload-failed')
    return { id, at: e.at, level, message: 'Coleta interrompida: as turmas que faltavam e as Ocorrências ficam para o próximo horário.',
      detail: [e.label ? `Falhou em ${e.label}` : '', failureCause(e)].filter(Boolean).join(' · ') };
  return { id, at: e.at, level, message: problemText(e.code), detail: [e.label, failureCause(e)].filter(Boolean).join(' · ') || undefined };
}

/** Failures in the last 24 h: one rule for the Registros badge and the Tarefas tile. */
export function failures24h(entries: readonly HistoryEntry[], nowMs = Date.now()): number {
  return logEvents(entries).filter(e => e.level === 'error' && nowMs / 1000 - e.at < 86_400).length;
}

// One formatter for every date on screen: Registros alone shows up to 2000 of them.
const DATE_TIME = new Intl.DateTimeFormat('pt-BR', { dateStyle: 'short', timeStyle: 'short' });
export const fmtDate = (s: number) => (Number.isFinite(s) ? DATE_TIME.format(s * 1000) : '—');
export function fmtDuration(start: number, end: number | null): string {
  if (end === null) return '—';
  const seconds = Math.max(0, Math.round(end - start));
  return seconds < 60 ? `${seconds} s` : `${Math.floor(seconds / 60)} min ${String(seconds % 60).padStart(2, '0')} s`;
}
// Built once: over a weekend both countdowns of Tarefas show a day and ask for it every second.
const WEEKDAY_TIME = new Intl.DateTimeFormat('pt-BR', { weekday: 'short', hour: '2-digit', minute: '2-digit' });
export function fmtCountdown(target: Date | null, nowMs = Date.now()): string {
  if (!target) return '—';
  const s = Math.max(0, Math.round((target.getTime() - nowMs) / 1000));
  if (s >= 3600 * 24) return WEEKDAY_TIME.format(target);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h} h ${String(m).padStart(2, '0')} min` : `${m}:${String(sec).padStart(2, '0')}`;
}
