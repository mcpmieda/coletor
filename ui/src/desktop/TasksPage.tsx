import { useMemo, useState, type ReactNode } from 'react';
import { Alert, Button, Card, Chip, ProgressBar } from '@heroui/react';
import { notify } from './foxSay';
import { Activity, CalendarClock, CalendarDays, FileSpreadsheet, KeyRound, LayoutList, Pause, Pencil, Play, RefreshCw, School, Settings, ShieldCheck } from 'lucide-react';
import { COLLECTOR_CODES, type ReportSchedule, type SharedSchedule } from '../collector';
import { useNow } from '../desktop';
import { call, type Status } from './bridge';
import { fromShared, nextSharedRun, scheduleText, type PeriodDraft } from './periods';
import { fmtCountdown, fmtDate, groupReportRuns, groupRuns, runSummary, type Run } from './runs';
import ScheduleEditor from './ScheduleEditor';
import ReportScheduleEditor from './ReportScheduleEditor';
import { nextReportRun, reportText } from './reportPlan';
import { IconButton, Stat, StatusChip } from './ui';
import type { ColetorState } from './useColetor';

// Routine waits, never shown as a problem on this page.
const QUIET_CODES = new Set(['lease-busy', 'CANCELLED', 'NO_CLASSES_IN_SHIFT', 'year-closed']);

type Act = (work: Parameters<typeof call<Status>>[0], message?: string) => Promise<void>;
type ReportRun = ReturnType<typeof groupReportRuns>[number];

export default function TasksPage({ state, errors24h, onOpenSettings }: Readonly<{ state: ColetorState; errors24h: number; onOpenSettings: () => void }>) {
  const { status, history, inProgress, setStatus, refresh } = state;
  const [editing, setEditing] = useState(false), [editingReport, setEditingReport] = useState(false);
  const [startingReport, setStartingReport] = useState(false);
  const [busy, setBusy] = useState(false), [starting, setStarting] = useState(false);
  const nowMs = useNow(1000);

  const runs = useMemo(() => groupRuns(history, inProgress.run), [history, inProgress.run]);
  const last = runs.find(r => r.status !== 'running') ?? null;
  const schedule = status?.settings?.schedule ?? null;
  const draft = useMemo(() => fromShared(schedule), [schedule]);
  // From the agenda exactly as saved: per-day or per-shift times made in the
  // Ecossistema are not collapsed into the editor's summary.
  // After the school year the frequency starts only by its button (owner decision 19/12/2026); the
  // student report keeps its agenda.
  const yearOver = status?.yearOver === true;
  const next = status?.active && !status.localPaused && !status.settings?.paused && !yearOver ? nextSharedRun(schedule, new Date(nowMs)) : null;
  const collecting = status?.state === 'collecting';
  // From the click on (owner request 29/10/2026): the button goes and the bar shows at once, while
  // the Coletor still signs in to the Smecel and reads the class list ("Preparando").
  const running = collecting || starting || status?.preparing === true;
  // The student report is a run of its own and never runs with the frequency (owner decision 29/10/2026).
  const reportRunning = startingReport || status?.report?.running === true;
  const reportSchedule = status?.settings?.reportSchedule ?? null;
  const reportRuns = useMemo(() => groupReportRuns(history, inProgress.report), [history, inProgress.report]);
  const lastReport = reportRuns.find(r => r.status !== 'running') ?? null;
  // The report alone can be paused on this computer (owner request 05/11/2026); the frequency's
  // pause still stops both.
  const reportPaused = status?.report?.paused === true;
  // The school's pause is of the frequency's year: the list of another one goes on (owner decision
  // 23/12/2026). With no year to read (January, before the next is created) the report waits for it.
  const reportHeld = !!status?.settings?.paused && !status.reportYears?.length;
  const noList = !reportHeld && status?.reportYears?.length === 0;
  const nextReport = status?.active && !status.localPaused && !reportHeld && !noList && !reportPaused ? nextReportRun(reportSchedule, new Date(nowMs)) : null;
  const reportCode = status?.report?.code ?? null;
  const server = status?.studentReport ?? null;
  const credential = status?.credential?.saved === true;
  const classes = status?.classesMode === 'all' ? 'Todas' : (status?.selectedClasses ?? 0);
  const code = status?.code ?? null;

  // A run goes on for minutes inside Python: its button starts it without holding the page busy,
  // so Pause stays available, and what really happened is said at the end.
  function startRun(setStarting: (on: boolean) => void, work: Parameters<typeof call<Status>>[0],
    codeOf: (final: Status) => string | null | undefined, unfinished: string, failed: string) {
    setStarting(true);
    window.setTimeout(() => { void refresh(); }, 1500);
    void call(work).then(final => { setStatus(final); said(codeOf(final), unfinished); })
      .catch(e => { notify.danger(e instanceof Error ? e.message : failed); })
      .finally(() => { setStarting(false); void refresh(); });
  }
  const collectNow = () => startRun(setStarting, api => api.collect_now(), final => final.code, 'A coleta não terminou.', 'Não foi possível coletar.');
  const collectReportNow = () => startRun(setStartingReport, api => api.collect_report_now(), final => final.report?.code,
    'O relatório não foi lido.', 'Não foi possível ler o relatório.');

  async function act(work: Parameters<typeof call<Status>>[0], message?: string) {
    if (busy) return;
    setBusy(true);
    try { setStatus(await call(work)); if (message) notify(message); }
    catch (e) { notify.danger(e instanceof Error ? e.message : 'Não foi possível concluir.'); }
    finally { setBusy(false); void refresh(); }
  }

  return (
    <div className="flex flex-col gap-5">
      {status && !credential && (
        <Alert status="warning">
          <Alert.Indicator><KeyRound size={18} /></Alert.Indicator>
          <Alert.Content>
            <Alert.Title>Falta o acesso ao Smecel</Alert.Title>
            <Alert.Description>Salve o e-mail e a senha do Smecel para o Coletor entrar sozinho nos horários.</Alert.Description>
          </Alert.Content>
          <Button size="sm" variant="primary" className="shrink-0 self-center" onPress={onOpenSettings}><Settings size={14} /> Abrir Ajustes</Button>
        </Alert>
      )}
      {code && !collecting && !QUIET_CODES.has(code) && <CodeAlert code={code} onOpenSettings={onOpenSettings} />}

      <div className="grid grid-cols-2 gap-3 @[50rem]:grid-cols-4">
        <Stat label="Turmas coletadas" value={classes} icon={<School size={20} />} />
        {nowStat(status, running, reportRunning)}
        <Stat label="Próxima coleta" value={yearOver ? 'Ano encerrado' : fmtCountdown(next, nowMs)} icon={<CalendarClock size={20} />} />
        <Stat label="Falhas nas últimas 24 h" value={errors24h} icon={<ShieldCheck size={20} />} />
      </div>

      <FrequencyCard status={status} running={running} reportRunning={reportRunning} collecting={collecting} busy={busy} credential={credential}
        classes={classes} schedule={schedule} draft={draft} next={next} nowMs={nowMs} last={last} act={act} onCollect={collectNow} onEdit={() => setEditing(true)} />

      <ReportCard status={status} running={running} reportRunning={reportRunning} busy={busy} credential={credential} reportSchedule={reportSchedule}
        reportPaused={reportPaused} held={reportHeld} noList={noList} nextReport={nextReport} nowMs={nowMs} lastReport={lastReport} server={server} reportCode={reportCode}
        act={act} onCollect={collectReportNow} onEdit={() => setEditingReport(true)} />

      {/* Mounted only while open: each opening starts from the saved agenda, and a closed editor costs nothing. */}
      {editingReport && <ReportScheduleEditor status={status} history={history} onClose={() => setEditingReport(false)}
        onSaved={saved => { setStatus(saved); setEditingReport(false); void refresh(); }} />}
      {editing && <ScheduleEditor status={status} history={history} onClose={() => setEditing(false)}
        onSaved={saved => { setStatus(saved); setEditing(false); void refresh(); }} />}
    </div>
  );
}

/** What a run that ended with a code left, in its own words: a routine wait (another computer is
 *  collecting, a pause) is said too, or the click would seem to have done nothing. */
function said(code: string | null | undefined, fallback: string) {
  if (code) (QUIET_CODES.has(code) ? notify : notify.danger)(COLLECTOR_CODES[code] ?? fallback);
}

/** When the frequency runs next by its agenda; after the school year, only its button starts it. */
function nextText(status: Status | null, target: Date | null, nowMs: number): string {
  return status?.yearOver ? 'ano letivo encerrado, só pelo botão' : fmtCountdown(target, nowMs);
}

function codeAlertStatus(code: string): 'default' | 'warning' | 'danger' {
  if (code === 'paused') return 'default';
  return code === 'ACCESS_UNAVAILABLE' || code === 'SOURCE_OTHER_YEAR' ? 'warning' : 'danger';
}

function CodeAlert({ code, onOpenSettings }: Readonly<{ code: string; onOpenSettings: () => void }>) {
  return (
    <Alert status={codeAlertStatus(code)}>
      <Alert.Indicator />
      <Alert.Content>
        <Alert.Title>{COLLECTOR_CODES[code] ?? 'A última coleta não terminou. Confira a conexão.'}</Alert.Title>
        <Alert.Description>Os detalhes ficam em Registros.</Alert.Description>
      </Alert.Content>
      {(code === 'SOURCE_LOGIN_FAILED' || code === 'SOURCE_LOGIN_REQUIRED') && (
        <Button size="sm" variant="secondary" className="shrink-0 self-center" onPress={onOpenSettings}>Conferir acesso</Button>
      )}
    </Alert>
  );
}

/** "Coletando agora" only while a run is in progress; otherwise it read as if one were (owner, 21/10/2026). */
function nowStat(status: Status | null, running: boolean, reportRunning: boolean) {
  if (running)
    return <Stat label="Coletando agora" value={`${status!.progress?.completed ?? 0}/${status!.progress?.total ?? 0}`} icon={<Activity size={20} />} />;
  let now = 'Aguardando';
  if (reportRunning) now = 'Lendo o relatório';
  else if (status && !status.active) now = 'Desligada';
  else if (status?.localPaused || status?.settings?.paused) now = 'Pausado';
  return <Stat label="Agora" value={now} icon={<Activity size={20} />} />;
}

/** The frequency's bar while a run goes on (or is preparing). */
function frequencyProgress(status: Status | null, collecting: boolean) {
  return (
    <div className="flex flex-col gap-1.5 pl-14">
      <div className="flex justify-between text-xs">
        <span className="truncate">{collecting ? `Coletando ${status!.progress?.classLabel ?? '…'}` : 'Preparando: entrando no Smecel…'}</span>
        {collecting && <span className="text-muted">{status!.progress?.completed ?? 0}/{status!.progress?.total ?? 0}</span>}
      </div>
      <ProgressBar aria-label="Progresso" size="md" value={status!.progress?.total ? Math.round(((status!.progress.completed ?? 0) / status!.progress.total) * 100) : 0}>
        {/* A stripe keeps moving while the run goes on, so the bar shows life from the first
            class on (owner request 21/10/2026): at 0/15 the fill alone is an empty grey track. */}
        <ProgressBar.Track className="collect-track"><ProgressBar.Fill /><span className="collect-sweep" aria-hidden="true" /></ProgressBar.Track>
      </ProgressBar>
    </div>
  );
}

/** A task of the Coletor on the page: what it is, its buttons, and either its bar while it runs or
 *  its agenda, next run and last result. A new task is one more of these. */
function TaskCard({ icon, title, subtitle, chips, dim, actions, progress, agenda, next, last, children }: Readonly<{
  icon: ReactNode; title: string; subtitle: string; chips: ReactNode; dim: boolean; actions: ReactNode;
  /** The bar of a run going on, in place of the line below it. */
  progress: ReactNode; agenda: string; next: string;
  last: { status: string; started: number; summary: string } | null; children?: ReactNode;
}>) {
  return (
    <Card className={dim ? 'opacity-80' : ''}>
      <Card.Content className="flex flex-col gap-3">
        <div className="flex items-start gap-4">
          <div className="mt-0.5 flex size-10 shrink-0 items-center justify-center rounded-xl bg-default text-muted">{icon}</div>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2"><span className="truncate text-base font-semibold">{title}</span>{chips}</div>
            <div className="text-xs text-muted">{subtitle}</div>
          </div>
          <div className="flex shrink-0 items-center gap-1">{actions}</div>
        </div>
        {progress ?? (
          <div className="flex flex-wrap items-center gap-x-6 gap-y-1 pl-14 text-xs text-muted">
            <span className="flex items-center gap-1.5"><CalendarDays size={14} /> {agenda}</span>
            <span>Próxima: <span className="tabular-nums text-foreground">{next}</span></span>
            <span className="flex min-w-0 items-center gap-2">
              Última: <StatusChip status={last?.status} />
              {last && <span className="truncate" title={last.summary}>{fmtDate(last.started)} · {last.summary}</span>}
            </span>
            {children}
          </div>
        )}
      </Card.Content>
    </Card>
  );
}

const collectButton = (isDisabled: boolean, onPress: () => void) => (
  <Button size="sm" variant="primary" isDisabled={isDisabled} onPress={onPress}><RefreshCw size={14} /> Coletar agora</Button>
);

interface FrequencyCardProps {
  status: Status | null; running: boolean; reportRunning: boolean; collecting: boolean; busy: boolean; credential: boolean;
  classes: number | string; schedule: SharedSchedule | null; draft: PeriodDraft; next: Date | null; nowMs: number; last: Run | null;
  act: Act; onCollect: () => void; onEdit: () => void;
}

function FrequencyCard({ status, running, reportRunning, collecting, busy, credential, classes, schedule, draft, next, nowMs, last, act, onCollect, onEdit }: Readonly<FrequencyCardProps>) {
  let action: ReactNode = null;
  if (!status?.active) {
    action = (
      <Button size="sm" variant="primary" isDisabled={busy || !credential} onPress={() => { void act(api => api.activate_collector(), 'Coleta automática ativada'); }}>
        <Play size={14} /> Ativar
      </Button>
    );
  } else if (!running && !reportRunning) action = collectButton(status.localPaused || !!status.settings?.paused, onCollect);
  const scope = status?.classesMode === 'chosen' ? `${classes} turma(s) escolhida(s)` : 'todas as turmas da escola';
  return (
    <TaskCard icon={<LayoutList size={20} />} title="Frequência do Smecel" dim={!status?.active || status.localPaused}
      subtitle={['Smecel → Ecossistema', status?.year && `ano letivo de ${status.year}`, scope].filter(Boolean).join(' · ')}
      chips={<>
        {!status?.active && <Chip size="sm" variant="soft">Desligada</Chip>}
        {status?.localPaused && <Chip size="sm" variant="soft">Pausada neste computador</Chip>}
        {status?.settings?.paused && <Chip size="sm" variant="soft" color="warning">Pausada na escola</Chip>}
        {status?.state === 'reserve' && status.active && <Chip size="sm" variant="soft" color="default">Reserva</Chip>}
      </>}
      actions={<>
        {action}
        <IconButton label="Editar agenda" onPress={onEdit} isDisabled={!status?.settings}><Pencil size={16} /></IconButton>
        {status?.active && (
          <IconButton label={status.localPaused ? 'Retomar neste computador' : 'Pausar neste computador'} isDisabled={busy}
            onPress={() => { void act(api => api.pause_collector(!status.localPaused)); }}>
            {status.localPaused ? <Play size={16} /> : <Pause size={16} />}
          </IconButton>
        )}
      </>}
      progress={running ? frequencyProgress(status, collecting) : null}
      agenda={schedule ? scheduleText(draft) : 'Agenda ainda não configurada'} next={nextText(status, next, nowMs)}
      last={last && { status: last.status, started: last.started, summary: runSummary(last) }} />
  );
}

/** The report's bar while a reading goes on (or is preparing). */
function reportProgress(status: Status | null) {
  return (
    <div className="flex flex-col gap-1.5 pl-14">
      <span className="truncate text-xs">{status?.report?.preparing !== false ? 'Preparando: entrando no Smecel…' : 'Lendo o relatório e enviando à Conciliação…'}</span>
      <ProgressBar aria-label="Progresso do relatório" size="md" isIndeterminate>
        <ProgressBar.Track className="collect-track"><ProgressBar.Fill /><span className="collect-sweep" aria-hidden="true" /></ProgressBar.Track>
      </ProgressBar>
    </div>
  );
}

interface ReportCardProps {
  status: Status | null; running: boolean; reportRunning: boolean; busy: boolean; credential: boolean; reportSchedule: ReportSchedule | null;
  reportPaused: boolean; /** Paused by the school. */ held: boolean; /** No year has a list to read now. */ noList: boolean;
  nextReport: Date | null; nowMs: number; lastReport: ReportRun | null; server: Status['studentReport']; reportCode: string | null;
  act: Act; onCollect: () => void; onEdit: () => void;
}

function ReportCard({ status, running, reportRunning, busy, credential, reportSchedule, reportPaused, held, noList, nextReport, nowMs, lastReport, server, reportCode, act, onCollect, onEdit }: Readonly<ReportCardProps>) {
  const years = status?.reportYears?.join(' e ');
  return (
    <TaskCard icon={<FileSpreadsheet size={20} />} title="Relatório de alunos"
      subtitle={['Smecel → Conciliação do Ecossistema', years && `alunos de ${years}`].filter(Boolean).join(' · ')}
      dim={!status?.active || status.localPaused || reportPaused || !reportSchedule?.enabled}
      chips={<>
        {!reportSchedule?.enabled && <Chip size="sm" variant="soft">Desligado</Chip>}
        {(reportPaused || status?.localPaused) && <Chip size="sm" variant="soft">Pausado neste computador</Chip>}
        {held && <Chip size="sm" variant="soft" color="warning">Pausado na escola</Chip>}
        {server?.outcome === 'review' && <Chip size="sm" variant="soft" color="warning">Confira na Conciliação</Chip>}
        {server?.outcome === 'awaiting_relation' && <Chip size="sm" variant="soft" color="warning">Aguardando a Conciliação</Chip>}
      </>}
      actions={<>
        {!status?.active || running || reportRunning ? null
          : collectButton(status.localPaused || reportPaused || held || noList || !credential, onCollect)}
        <IconButton label="Editar agenda do relatório" onPress={onEdit} isDisabled={!status?.settings}><Pencil size={16} /></IconButton>
        {status?.active && (
          <IconButton label={reportPaused ? 'Retomar o relatório neste computador' : 'Pausar o relatório neste computador'}
            isDisabled={busy || status.localPaused}
            onPress={() => { void act(api => api.pause_report(!reportPaused), reportPaused ? 'Relatório retomado' : 'Relatório pausado'); }}>
            {reportPaused ? <Play size={16} /> : <Pause size={16} />}
          </IconButton>
        )}
      </>}
      progress={reportRunning ? reportProgress(status) : null}
      agenda={reportText(reportSchedule)} next={noList ? 'quando o próximo ano for criado no Centro' : fmtCountdown(nextReport, nowMs)}
      last={lastReport && { status: lastReport.status, started: lastReport.started, summary: lastReport.detail }}>
      {server && <span>No Ecossistema: lido em {fmtDate(Date.parse(server.observedAt) / 1000)}{server.notes.counts ? ` · ${server.notes.counts.pending} pendente(s)` : ''}</span>}
      {reportCode && !QUIET_CODES.has(reportCode) && <span className="text-danger">{COLLECTOR_CODES[reportCode] ?? 'A última leitura não terminou.'}</span>}
    </TaskCard>
  );
}
