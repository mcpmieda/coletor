import { useMemo, useState } from 'react';
import { Button, Chip, Spinner } from '@heroui/react';
import { History, LayoutList, Minimize2, ScrollText, Settings } from 'lucide-react';
import { useDesktopTray, useNow } from '../desktop';
import { usePaintedTheme } from '../theme';
import FoxPet from './FoxPet';
import type { FoxMood } from './foxPhrases';
import { notify } from './foxSay';
import { HistoryPage, LogsPage } from './HistoryPages';
import { failures24h, groupRuns, type Run } from './runs';
import SettingsPage from './SettingsPage';
import TasksPage from './TasksPage';
import { useColetor, type ColetorState } from './useColetor';

type Page = 'tasks' | 'history' | 'logs' | 'settings';
const NAV: { id: Page; label: string; icon: typeof LayoutList }[] = [
  { id: 'tasks', label: 'Tarefas', icon: LayoutList },
  { id: 'history', label: 'Histórico', icon: History },
  { id: 'logs', label: 'Registros', icon: ScrollText },
  { id: 'settings', label: 'Ajustes', icon: Settings },
];

function foxMood(state: ColetorState, runs: Run[]): FoxMood {
  const s = state.status;
  if (s?.state === 'collecting') return 'running';
  if (s?.localPaused || s?.settings?.paused) return 'paused';
  const last = runs.find(r => r.status !== 'running');
  if (last && Date.now() / 1000 - (last.finished ?? last.started) < 90) return lastRunMood(last.status);
  if (s?.state === 'error' || s?.state === 'login-required') return 'error';
  return 'idle';
}

// Only a clean run is celebrated; partial or failed runs are a problem, a run
// with students to reconcile or a stopped one just leaves the fox calm.
function lastRunMood(status: Run['status']): FoxMood {
  if (status === 'ok') return 'ok';
  return status === 'error' || status === 'partial' ? 'error' : 'idle';
}

/** The dot color and the words of the line under the fox. */
export function serviceState(s: ColetorState['status']): [string, string] {
  if (!s) return ['bg-default', 'Abrindo…'];
  if (!s.active) return ['bg-danger', 'Coleta desligada'];
  if (s.localPaused || s.settings?.paused) return ['bg-warning', 'Pausada'];
  if (s.state === 'collecting' || s.preparing || s.report?.running) return ['bg-accent', 'Coletando agora'];
  if (s.code === 'ACCESS_UNAVAILABLE') return ['bg-warning', 'Sem conexão, tentando de novo'];
  // Where someone has to act, or nothing starts by itself, the line never says all is well.
  if (s.state === 'login-required') return ['bg-danger', 'Falta entrar no Smecel'];
  if (s.yearOver) return ['bg-default', 'Ano letivo encerrado'];
  return ['bg-success', 'Coleta automática ativa'];
}

function ServiceLine({ state }: Readonly<{ state: ColetorState }>) {
  const s = state.status;
  const [color, text] = serviceState(s);
  return (
    <div className="mt-2 flex items-center gap-2 px-2 text-xs text-muted">
      <span className={`size-2 rounded-full ${color}`} />
      {text}
      {state.cached && s && <span className="ml-auto flex items-center gap-1"><Spinner size="sm" /> verificando</span>}
      {!state.cached && state.error && <span className="ml-auto text-warning" title="Veja Registros">não confirmado</span>}
    </div>
  );
}

export default function DesktopApp() {
  const state = useColetor();
  const [page, setPage] = useState<Page>('tasks');
  const tray = useDesktopTray(state.status?.state === 'collecting' ? 'reading' : 'idle');
  usePaintedTheme(state.prefs?.theme);
  // Recounted every minute: a failure leaves the 24 h count even when nothing new happens.
  const now = useNow(60_000);
  const errors24h = useMemo(() => failures24h(state.history, now), [state.history, now]);
  const runs = useMemo(() => groupRuns(state.history, state.inProgress.run), [state.history, state.inProgress.run]);
  const title = NAV.find(n => n.id === page)!.label;

  return (
    <div className="flex min-h-0 flex-1">
      <aside className="flex w-64 shrink-0 flex-col border-r border-separator bg-background-secondary px-3 py-4">
        <div className="mb-6 flex items-center gap-2.5 px-2">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-accent">
            <img src="./mascot/head.png" alt="" width={28} height={28} style={{ imageRendering: 'pixelated' }} />
          </div>
          <div className="flex flex-col leading-tight">
            <span className="text-sm font-semibold">Coletor</span>
            <span className="text-xs text-muted">Ecossistema Escolar</span>
          </div>
        </div>
        <nav className="flex flex-col gap-1" aria-label="Navegação principal">
          {NAV.map(({ id, label, icon: Icon }) => (
            <button key={id} onClick={() => setPage(id)} aria-current={page === id ? 'page' : undefined}
              className={`flex items-center gap-3 rounded-lg px-3 py-2 text-sm transition ${page === id ? 'bg-accent-soft font-medium text-accent-soft-foreground' : 'text-muted hover:bg-default hover:text-foreground'}`}>
              <Icon size={17} />
              {label}
              {id === 'logs' && errors24h > 0 && <Chip size="sm" color="danger" variant="soft" className="ml-auto">{errors24h}</Chip>}
            </button>
          ))}
        </nav>
        <div className="mt-auto shrink-0"><FoxPet mood={foxMood(state, runs)} /></div>
        <ServiceLine state={state} />
        <div className="mt-3 px-2 text-[11px] leading-snug text-muted">
          <div>© 2026 Guilherme Pereira da Silva</div>
          {state.version && <div className="mt-1">Versão {state.version}</div>}
        </div>
      </aside>

      <main className="flex min-w-0 flex-1 flex-col">
        <header className="flex items-center justify-between px-8 pb-4 pt-6">
          <h1 className="text-2xl font-semibold">{title}</h1>
          {/* A refusal is told by the fox: the window stayed open and nothing else would say why. */}
          {tray.available && <Button size="sm" variant="secondary" onPress={() => { void tray.hide().then(problem => { if (problem) notify.danger(problem); }); }}><Minimize2 size={14} /> Ocultar na bandeja</Button>}
        </header>
        {/* The pages lay themselves out by this width, not the window's: the sidebar takes its share. */}
        <div className="@container min-h-0 flex-1 overflow-y-auto px-8 pb-8">
          {page === 'tasks' && <TasksPage state={state} errors24h={errors24h} onOpenSettings={() => setPage('settings')} />}
          {page === 'history' && <HistoryPage history={state.history} inProgress={state.inProgress} />}
          {page === 'logs' && <LogsPage history={state.history} error={state.error} onRetry={state.refresh} />}
          {page === 'settings' && <SettingsPage state={state} tray={tray} />}
        </div>
      </main>
    </div>
  );
}
