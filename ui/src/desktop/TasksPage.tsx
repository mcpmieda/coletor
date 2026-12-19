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
const QUIET_CODES = new Set(['lease-busy', 'CANCELLED', 'NO_CLASSES_IN_SHIFT']);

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
  const nextReport = status?.active && !status.localPaused && !status.settings?.paused && !reportPaused ? nextReportRun(reportSchedule, new Date(nowMs)) : null;
  const reportCode = status?.report?.code ?? null;
  const server = status?.studentReport ?? null;
  const credential = status?.credential?.saved === true;
  const classes = status?.classesMode === 'all' ? 'Todas' : (status?.selectedClasses ?? 0);
  const code = status?.code ?? null;

  // The collection runs for minutes inside Python: start it without holding the
  // page busy, so Pause stays available, and show what really happened at the end.
  function collectNow() {
    setStarting(true);
    notify('Coleta iniciada');
    window.setTimeout(() => { void refresh(); }, 1500);
    void call(api => api.collect_now()).then(final => {
      setStatus(final);
      if (final.code && !QUIET_CODES.has(final.code)) notify.danger(COLLECTOR_CODES[final.code] ?? 'A coleta não terminou.');
    }).catch(e => { notify.danger(e instanceof Error ? e.message : 'Não foi possível coletar.'); })
      .finally(() => { setStarting(false); void refresh(); });
  }

  function collectReportNow() {
    setStartingReport(true);
    notify('Leitura do relatório iniciada');
    window.setTimeout(() => { void refresh(); }, 1500);
    void call(api => api.collect_report_now()).then(final => {
      setStatus(final);
      const code = final.report?.code;
      if (code && !QUIET_CODES.has(code)) notify.danger(COLLECTOR_CODES[code] ?? 'O relatório não foi lido.');
    }).catch(e => { notify.danger(e instanceof Error ? e.message : 'Não foi possível ler o relatório.'); })
      .finally(() => { setStartingReport(false); void refresh(); });
  }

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
        {nowStat(status, running)}
        <Stat label="Próxima coleta" value={yearOver ? 'Ano encerrado' : fmtCountdown(next, nowMs)} icon={<CalendarClock size={20} />} />
        <Stat label="Falhas nas últimas 24 h" value={errors24h} icon={<ShieldCheck size={20} />} />
      </div>

      <FrequencyCard status={status} running={running} reportRunning={reportRunning} collecting={collecting} busy={busy} credential={credential}
        classes={classes} schedule={schedule} draft={draft} next={next} nowMs={nowMs} last={last} act={act} onCollect={collectNow} onEdit={() => setEditing(true)} />

      <ReportCard status={status} running={running} reportRunning={reportRunning} busy={busy} credential={credential} reportSchedule={reportSchedule}
        reportPaused={reportPaused} nextReport={nextReport} nowMs={nowMs} lastReport={lastReport} server={server} reportCode={reportCode}
        act={act} onCollect={collectReportNow} onEdit={() => setEditingReport(true)} />

      {/* Mounted only while open: each opening starts from the saved agenda, and a closed editor costs nothing. */}
      {editingReport && <ReportScheduleEditor status={status} history={history} onClose={() => setEditingReport(false)}
        onSaved={saved => { setStatus(saved); setEditingReport(false); void refresh(); }} />}
      {editing && <ScheduleEditor status={status} history={history} onClose={() => setEditing(false)}
        onSaved={saved => { setStatus(saved); setEditing(false); void refresh(); }} />}
    </div>
  );
}

/** When the frequency runs next by its agenda; after the school year, only its button starts it. */
function nextText(status: Status | null, target: Date | null, nowMs: number): string {
  return status?.yearOver ? 'ano letivo encerrado, só pelo botão' : fmtCountdown(target, nowMs);
}

function codeAlertStatus(code: string): 'default' | 'warning' | 'danger' {
  if (code === 'paused') return 'default';
  return code === 'ACCESS_UNAVAILABLE' ? 'warning' : 'danger';
}

function CodeAlert({ code, onOpenSettings }: Readonly<{ code: string; onOpenSettings: () => void }>) {
  return (
    <Alert status={codeAlertStatus(code)}>
      <Alert.Indicator />
      <Alert.Content>
        <Alert.Title>{COLLECTOR_CODES[code] ?? 'A última coleta não terminou. Confira a conexão.'}</Alert.Title>
        <Alert.Description>Os detalhes ficam em Registros. A próxima coleta tenta de novo sozinha.</Alert.Description>
      </Alert.Content>
      {(code === 'SOURCE_LOGIN_FAILED' || code === 'SOURCE_LOGIN_REQUIRED') && (
        <Button size="sm" variant="secondary" className="shrink-0 self-center" onPress={onOpenSettings}>Conferir acesso</Button>
      )}
    </Alert>
  );
}

/** "Coletando agora" only while a run is in progress; otherwise it read as if one were (owner, 21/10/2026). */
function nowStat(status: Status | null, running: boolean) {
  return running
    ? <Stat label="Coletando agora" value={`${status!.progress?.completed ?? 0}/${status!.progress?.total ?? 0}`} icon={<Activity size={20} />} />
    : <Stat label="Agora" value={status?.localPaused || status?.settings?.paused ? 'Pausado' : 'Aguardando'} icon={<Activity size={20} />} />;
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
  } else if (!running && !reportRunning) {
    action = (
      <Button size="sm" variant="primary" isDisabled={status.localPaused || !!status.settings?.paused}
        onPress={onCollect}>
        <RefreshCw size={14} /> Coletar agora
      </Button>
    );
  }
  return (
    <Card className={status?.active && !status.localPaused ? '' : 'opacity-80'}>
      <Card.Content className="flex flex-col gap-3">
        <div className="flex items-start gap-4">
          <div className="mt-0.5 flex size-10 shrink-0 items-center justify-center rounded-xl bg-default text-muted"><LayoutList size={20} /></div>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span className="truncate text-base font-semibold">Frequência do Smecel</span>
              {!status?.active && <Chip size="sm" variant="soft">Desligada</Chip>}
              {status?.localPaused && <Chip size="sm" variant="soft">Pausada neste computador</Chip>}
              {status?.settings?.paused && <Chip size="sm" variant="soft" color="warning">Pausada na escola</Chip>}
              {status?.state === 'reserve' && status.active && <Chip size="sm" variant="soft" color="default">Reserva</Chip>}
            </div>
            <div className="text-xs text-muted">Smecel → Ecossistema · {status?.classesMode === 'chosen' ? `${classes} turma(s) escolhida(s)` : 'todas as turmas da escola'}</div>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            {action}
            <IconButton label="Editar agenda" onPress={onEdit} isDisabled={!status?.settings}><Pencil size={16} /></IconButton>
            {status?.active && (
              <IconButton label={status.localPaused ? 'Retomar neste computador' : 'Pausar neste computador'} isDisabled={busy}
                onPress={() => { void act(api => api.pause_collector(!status.localPaused)); }}>
                {status.localPaused ? <Play size={16} /> : <Pause size={16} />}
              </IconButton>
            )}
          </div>
        </div>
        {running ? frequencyProgress(status, collecting) : (
          <div className="flex flex-wrap items-center gap-x-6 gap-y-1 pl-14 text-xs text-muted">
            <span className="flex items-center gap-1.5"><CalendarDays size={14} /> {schedule ? scheduleText(draft) : 'Agenda ainda não configurada'}</span>
            <span>Próxima: <span className="tabular-nums text-foreground">{nextText(status, next, nowMs)}</span></span>
            <span className="flex min-w-0 items-center gap-2">
              Última: <StatusChip status={last?.status} />
              {last && <span className="truncate" title={runSummary(last)}>{fmtDate(last.started)} · {runSummary(last)}</span>}
            </span>
          </div>
        )}
      </Card.Content>
    </Card>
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
  reportPaused: boolean; nextReport: Date | null; nowMs: number; lastReport: ReportRun | null; server: Status['studentReport']; reportCode: string | null;
  act: Act; onCollect: () => void; onEdit: () => void;
}

function ReportCard({ status, running, reportRunning, busy, credential, reportSchedule, reportPaused, nextReport, nowMs, lastReport, server, reportCode, act, onCollect, onEdit }: Readonly<ReportCardProps>) {
  return (
    <Card className={status?.active && !status.localPaused && !reportPaused && reportSchedule?.enabled ? '' : 'opacity-80'}>
      <Card.Content className="flex flex-col gap-3">
        <div className="flex items-start gap-4">
          <div className="mt-0.5 flex size-10 shrink-0 items-center justify-center rounded-xl bg-default text-muted"><FileSpreadsheet size={20} /></div>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <span className="truncate text-base font-semibold">Relatório de alunos</span>
              {!reportSchedule?.enabled && <Chip size="sm" variant="soft">Desligado</Chip>}
              {(reportPaused || status?.localPaused) && <Chip size="sm" variant="soft">Pausado neste computador</Chip>}
              {status?.settings?.paused && <Chip size="sm" variant="soft" color="warning">Pausado na escola</Chip>}
              {server?.outcome === 'review' && <Chip size="sm" variant="soft" color="warning">Confira na Conciliação</Chip>}
              {server?.outcome === 'awaiting_relation' && <Chip size="sm" variant="soft" color="warning">Aguardando a Relação</Chip>}
            </div>
            <div className="text-xs text-muted">Smecel → Conciliação do Ecossistema · datas de matrícula e de transferência</div>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            {!status?.active || running || reportRunning ? null : (
              <Button size="sm" variant="primary" isDisabled={status.localPaused || reportPaused || !!status.settings?.paused || !credential} onPress={onCollect}>
                <RefreshCw size={14} /> Coletar agora
              </Button>
            )}
            <IconButton label="Editar agenda do relatório" onPress={onEdit} isDisabled={!status?.settings}><Pencil size={16} /></IconButton>
            {status?.active && (
              <IconButton label={reportPaused ? 'Retomar o relatório neste computador' : 'Pausar o relatório neste computador'}
                isDisabled={busy || status.localPaused}
                onPress={() => { void act(api => api.pause_report(!reportPaused), reportPaused ? 'Relatório retomado' : 'Relatório pausado'); }}>
                {reportPaused ? <Play size={16} /> : <Pause size={16} />}
              </IconButton>
            )}
          </div>
        </div>
        {reportRunning ? reportProgress(status) : (
          <div className="flex flex-wrap items-center gap-x-6 gap-y-1 pl-14 text-xs text-muted">
            <span className="flex items-center gap-1.5"><CalendarDays size={14} /> {reportText(reportSchedule)}</span>
            <span>Próxima: <span className="tabular-nums text-foreground">{fmtCountdown(nextReport, nowMs)}</span></span>
            <span className="flex min-w-0 items-center gap-2">
              Última: <StatusChip status={lastReport?.status} />
              {lastReport && <span className="truncate" title={lastReport.detail}>{fmtDate(lastReport.started)} · {lastReport.detail}</span>}
            </span>
            {server && <span>No Ecossistema: lido em {fmtDate(Date.parse(server.observedAt) / 1000)}{server.notes.counts ? ` · ${server.notes.counts.pending} pendente(s)` : ''}</span>}
            {reportCode && !QUIET_CODES.has(reportCode) && <span className="text-danger">{COLLECTOR_CODES[reportCode] ?? 'A última leitura não terminou.'}</span>}
          </div>
        )}
      </Card.Content>
    </Card>
  );
}
