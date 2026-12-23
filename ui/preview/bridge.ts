// A synthetic Coletor behind the window, for the preview alone: invented classes, runs and
// settings, kept in memory. Nothing here reaches the Smecel, the Ecossistema or the disk, and no
// real answer of the program may ever be copied into it.
import type { HistoryEntry, ReportSchedule, SharedSchedule } from '../src/collector';
import type { InstitutionalBridge } from '../src/components/InstitutionalAccess';
import type { ManualBridge } from '../src/components/ManualSource';
import type { TrayBridge } from '../src/desktop';
import type { Native, Preferences, Status } from '../src/desktop/bridge';

export const SCENES = {
  pronto: 'Pronto',
  coletando: 'Coletando',
  'ano-encerrado': 'Ano letivo encerrado',
  janeiro: 'Janeiro: só a lista do ano novo',
  reserva: 'Reserva (outro computador coleta)',
  erro: 'Smecel recusou o login',
  'primeira-vez': 'Primeira vez neste computador',
  entrar: 'Entrar no Ecossistema',
} as const;
export type Scene = keyof typeof SCENES;

const YEAR = new Date().getFullYear();
const ZONE = 'America/Bahia';
const CLASSES = ['6A', '6B', '6C', '6D', '7A', '7B', '7C', '7D', '8A', '8B', '8C', '8D', '9A', '9B', '9C']
  .map((name, index) => ({ class_id: String(13331 + index), year: YEAR, name: `${name} ${YEAR} - ${index % 2 ? 'VESPERTINO' : 'MATUTINO'}`,
    stage: `${name[0]}º ano`, matrix: 'Ensino Fundamental', shift: index % 2 ? 'VESPERTINO' : 'MATUTINO', students: 18 + ((index * 7) % 17) }));
const now = () => Date.now() / 1000;
const iso = (seconds: number) => new Date(seconds * 1000).toISOString();
const copy = <T>(value: T): T => structuredClone(value);

function times(from: number, to: number, every: number): string[] {
  const all = [];
  for (let minute = from; minute <= to; minute += every) all.push(`${String(Math.floor(minute / 60)).padStart(2, '0')}:${String(minute % 60).padStart(2, '0')}`);
  return all;
}
const schedule: SharedSchedule = { timezone: ZONE, rules: [0, 1, 2, 3, 4, 5, 6].flatMap(weekday => (['matutino', 'vespertino'] as const).map(shift => (
  { weekday, shift, enabled: weekday >= 1 && weekday <= 5, times: weekday >= 1 && weekday <= 5 ? times(7 * 60, 17 * 60 + 15, 15) : [], recheck: weekday >= 1 && weekday <= 5 ? '17:40' : null }))) };
const reportSchedule: ReportSchedule = { timezone: ZONE, enabled: true, every: 30, from: '07:07', to: '17:07', weekdays: [1, 2, 3, 4, 5] };

/** One finished run, newest fact first, as the program's history keeps it. */
function pastRun(started: number, changed: number[]): HistoryEntry[] {
  const facts: HistoryEntry[] = [{ at: started, kind: 'collection-started', sent: CLASSES.length }];
  const same = CLASSES.filter((_item, index) => !changed.includes(index));
  CLASSES.forEach((item, index) => { if (changed.includes(index)) facts.push({ at: started + 4 + index * 4, kind: 'class-sent', label: item.name, sent: item.students,
    unresolved: 0, conflicts: 0, readMs: 2800 + index * 90, sendMs: 1400 }); });
  const end = started + 6 + CLASSES.length * 4;
  facts.push({ at: end - 1, kind: 'classes-unchanged', sent: same.length, students: same.reduce((sum, item) => sum + item.students, 0), conflicts: 0, readMs: same.length * 3000 });
  facts.push({ at: end, kind: 'schedule-sent', sent: 0 }, { at: end + 9, kind: 'incidents-sent', sent: 42, unchanged: true, readMs: 8600 },
    { at: end + 10, kind: 'collection-finished', sent: CLASSES.length });
  return facts.reverse();
}

/** One year's student list, read and found the same, newest fact first. */
const pastList = (finished: number, year: number): HistoryEntry[] => [
  { at: finished, kind: 'report-finished', label: String(year), sent: 391, unchanged: true }, { at: finished - 20, kind: 'report-started', label: String(year) }];

function world(scene: Scene) {
  const start = now();
  const history: HistoryEntry[] = [
    ...pastRun(start - 15 * 60, []), ...pastList(start - 22 * 60, YEAR),
    ...pastRun(start - 30 * 60, [4]), ...pastRun(start - 45 * 60, [1, 9]), { at: start - 3 * 3600, kind: 'activated' },
  ];
  const prefs: Preferences = { theme: 'system', fox: { version: 1, show: true, animate: true }, browser: { visible: false }, classes: { mode: 'all' }, notifications: { show: true } };
  const status: Status = {
    state: 'ready', code: null, active: true, localPaused: false, persistent: true, year: YEAR, yearOver: false, reportYears: [YEAR], preparing: false,
    progress: { completed: 0, total: 0, classLabel: null },
    lastReceipt: { receivedAt: iso(start - 14 * 60), resolvedRecords: CLASSES.at(-1)!.students, unresolvedRecords: 0, conflicts: 0 },
    settings: { revision: 3, paused: false, schedule, reportSchedule },
    report: { running: false, preparing: false, code: null, paused: false },
    studentReport: { observedAt: iso(start - 22 * 60), receivedAt: iso(start - 22 * 60), changedAt: iso(start - 26 * 3600), outcome: 'applied', rows: 391,
      notes: { counts: { rows: 391, linked: 391, pending: 0 }, differences: [], invalid: [] } },
    credential: { saved: true, account: 's•••••@escola.example' }, selectedClasses: null, classesMode: 'all',
  };
  const access = { authenticated: scene !== 'entrar', authorized: scene !== 'entrar' };
  if (scene === 'ano-encerrado') status.yearOver = true;
  if (scene === 'janeiro') {
    Object.assign(status, { yearOver: true, reportYears: [YEAR + 1] });
    history.unshift(...pastList(start - 5 * 60, YEAR + 1));
  }
  if (scene === 'reserva') Object.assign(status, { state: 'reserve', code: 'lease-busy' });
  if (scene === 'erro') {
    Object.assign(status, { state: 'login-required', code: 'SOURCE_LOGIN_FAILED' });
    history.unshift({ at: start - 60, kind: 'failure', code: 'SOURCE_LOGIN_FAILED' });
  }
  if (scene === 'primeira-vez') {
    Object.assign(status, { state: 'connect', active: false, lastReceipt: null, credential: { saved: false }, studentReport: null });
    history.length = 0;
  }
  return { status, history, prefs, access };
}

export function install(scene: Scene): void {
  const { status, history, prefs, access } = world(scene);
  let timer = 0;
  const fact = (entry: Omit<HistoryEntry, 'at'>) => history.unshift({ at: now(), ...entry });
  const settings = () => ({ settings: copy(prefs) });
  const live = () => copy(status);

  /** "Coletar agora": a run that goes by itself, one class at a time. */
  function collect(): Status {
    if (status.state === 'collecting' || status.report?.running) return live();
    Object.assign(status, { state: 'collecting', code: null, preparing: true, progress: { completed: 0, total: 0, classLabel: null } });
    let index = -1;
    timer = window.setInterval(() => {
      if (index < 0) {
        status.preparing = false;
        status.progress = { completed: 0, total: CLASSES.length + 1, classLabel: CLASSES[0].name };
        fact({ kind: 'collection-started', sent: CLASSES.length });
      } else if (index < CLASSES.length) {
        const item = CLASSES[index];
        // One class changed; the others are the same and end the run as one fact, as the program records them.
        if (index === 6) fact({ kind: 'class-sent', label: item.name, sent: item.students, unresolved: 0, conflicts: 0, readMs: 3100, sendMs: 1300 });
        status.lastReceipt = { receivedAt: iso(now()), resolvedRecords: item.students, unresolvedRecords: 0, conflicts: 0 };
        status.progress = { completed: index + 1, total: CLASSES.length + 1, classLabel: CLASSES[index + 1]?.name ?? 'Ocorrências' };
      } else {
        const same = CLASSES.filter((_item, position) => position !== 6);
        fact({ kind: 'classes-unchanged', sent: same.length, students: same.reduce((sum, item) => sum + item.students, 0), conflicts: 0, readMs: same.length * 3100 });
        fact({ kind: 'incidents-sent', sent: 42, unchanged: true, readMs: 8200 });
        fact({ kind: 'collection-finished', sent: CLASSES.length });
        Object.assign(status, { state: 'ready', progress: { completed: 0, total: 0, classLabel: null } });
        window.clearInterval(timer);
      }
      index += 1;
    }, 900);
    return live();
  }

  function report(): Status {
    if (status.state === 'collecting' || status.report?.running) return live();
    status.report = { ...status.report!, running: true };
    const label = String(status.reportYears!.at(-1));
    fact({ kind: 'report-started', label });
    window.setTimeout(() => {
      status.report = { ...status.report!, running: false };
      status.studentReport = { ...status.studentReport!, observedAt: iso(now()), receivedAt: iso(now()) };
      fact({ kind: 'report-finished', label, sent: 391, unchanged: true });
    }, 4000);
    return live();
  }

  // The class list of the Smecel, as "Carregar turmas" brings it.
  type Session = Awaited<ReturnType<ManualBridge['get_manual_session_status']>>;
  const session: Session = { generation: 1, state: 'closed', scope: null, identity_verified: false, transmission_enabled: false, notice: '' };
  const chosen = { ids: CLASSES.map(item => item.class_id), revision: 1 };
  const catalog = () => copy({ session, selected_class_ids: chosen.ids, unavailable_class_ids: [], selection_revision: chosen.revision, notice: '',
    catalog: { classes: CLASSES.map(({ students: _students, ...item }) => item), context_label: 'Escola sintética', filtered: false, list_complete_verified: false as const } });
  const opened = (state: string) => { Object.assign(session, { state, scope: { year: YEAR, url: 'https://smecel.example/turmas' } }); return copy(session); };

  const api: Native & InstitutionalBridge & TrayBridge & ManualBridge = {
    get_startup_snapshot: async () => ({ paired: access.authorized, status: live(), history: copy(history), settings: copy(prefs), version: 'preview' }),
    get_collector_status: async () => live(),
    get_collector_history: async after => ({ entries: copy(after === undefined ? history : history.filter(entry => entry.at > after)) }),
    get_local_settings: async () => settings(),
    activate_collector: async () => { Object.assign(status, { active: true, state: 'ready' }); fact({ kind: 'activated' }); return live(); },
    collect_now: async () => collect(),
    collect_report_now: async () => report(),
    save_shared_schedule: async (revision, saved) => {
      if (revision !== status.settings!.revision) return { error: 'A agenda mudou em outro computador.', code: 'revision-conflict' };
      status.settings = { ...status.settings!, revision: revision + 1, schedule: saved };
      return live();
    },
    save_report_schedule: async (revision, saved) => {
      if (revision !== status.settings!.revision) return { error: 'A agenda mudou em outro computador.', code: 'revision-conflict' };
      status.settings = { ...status.settings!, revision: revision + 1, reportSchedule: saved };
      return live();
    },
    pause_collector: async paused => { Object.assign(status, { localPaused: paused, state: paused ? 'paused' : 'ready' }); return live(); },
    pause_report: async paused => { status.report = { ...status.report!, paused }; return live(); },
    // The password is never kept: only that a login is saved, and its masked account.
    save_source_credential: async email => { status.credential = { saved: true, account: `${email[0] ?? ''}•••••@${email.split('@')[1] ?? ''}` }; return live(); },
    forget_source_credential: async () => { status.credential = { saved: false }; return live(); },
    save_browser_preference: async visible => { prefs.browser = { visible }; return settings(); },
    save_classes_mode: async mode => { prefs.classes = { mode }; status.classesMode = mode; return settings(); },
    save_notifications: async show => { prefs.notifications = { show }; return settings(); },
    save_theme: async theme => { prefs.theme = theme; return settings(); },
    check_for_update: async () => ({ state: 'current', version: 'preview' }),

    get_institutional_access_status: async () => copy(access),
    open_institutional_login: async () => { Object.assign(access, { authenticated: true, authorized: true }); return { ok: true }; },
    logout_institutional_access: async () => { Object.assign(access, { authenticated: false, authorized: false }); return { ok: true }; },
    get_local_recovery_status: async () => ({ pending: false, count: 0, oldest: null, newest: null, unreadable: false }),
    discard_local_pending_collection: async () => ({ ok: true, discarded: false }),

    get_desktop_status: async () => ({ tray_available: true, automatic_collection: status.active, autostart: true }),
    hide_window: async () => ({ hidden: true }),
    set_tray_context: async () => ({ ok: true }),

    get_manual_class_selection_preferences: async () => ({ year: YEAR, last_year: YEAR, revalidation_required: true, notice: '' }),
    prepare_manual_login: async () => opened('login'),
    open_manual_session: async () => opened('ready'),
    discover_manual_classes: async () => { opened('ready'); return catalog(); },
    save_manual_class_selection: async (_generation, ids) => { Object.assign(chosen, { ids, revision: chosen.revision + 1 }); return catalog(); },
    close_manual_session: async () => { Object.assign(session, { state: 'closed', scope: null, generation: session.generation + 1 }); return copy(session); },
    get_manual_session_status: async () => copy(session),
  };
  window.pywebview = { api };
  if (scene === 'coletando') collect();
}
