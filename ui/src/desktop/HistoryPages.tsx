import { memo, useMemo, useState, type ReactNode } from 'react';
import { Alert, Button, Modal, ToggleButton, ToggleButtonGroup } from '@heroui/react';
import { AlertTriangle, Info, RefreshCw, XCircle } from 'lucide-react';
import { HISTORY_LIMIT, type HistoryEntry } from '../collector';
import { classesDone, fmtDate, fmtDuration, groupReportRuns, groupRuns, logEvents, runSummary, type Level, type Run } from './runs';
import { StatusChip } from './ui';
import type { ColetorState } from './useColetor';

const seconds = (ms?: number) => (ms === undefined ? '—' : `${(ms / 1000).toFixed(1).replace('.', ',')} s`);
function stepStatus(step: Run['steps'][number]): string {
  if (step.failed) return 'error';
  return step.review ? 'review' : 'ok';
}

/** The runs of one task, newest first: when each began, how long it took, how it ended and what it
 *  did. onOpen: a row opens the run's details, by the mouse anywhere on it or by the keyboard on its
 *  first cell. A plain table: nothing here is sorted, selected or edited. */
function RunsTable({ label, rows, onOpen }: Readonly<{
  label: string; onOpen?: (id: string) => void;
  rows: readonly { id: string; started: number; finished: number | null; status: string; summary: string }[];
}>) {
  return (
    <div className="runs">
      <table aria-label={label}>
        <thead><tr><th scope="col">Início</th><th scope="col">Duração</th><th scope="col">Status</th><th scope="col">Resumo</th></tr></thead>
        <tbody>
          {rows.map(r => (
            <tr key={r.id} className={onOpen && 'cursor-pointer'} onClick={onOpen && (() => onOpen(r.id))}>
              <td>{onOpen ? <button type="button" aria-label={`Abrir a coleta de ${fmtDate(r.started)}`}>{fmtDate(r.started)}</button> : fmtDate(r.started)}</td>
              <td className="text-muted">{fmtDuration(r.started, r.finished)}</td>
              <td><StatusChip status={r.status} /></td>
              <td className="whitespace-normal text-muted">{r.summary}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// Both pages are memoised: the window renders again at every status poll (each 5 s while
// collecting) and their lists, Registros with every event kept, only change with the history.
// ------------------------------------------------------------------ Histórico
export const HistoryPage = memo(function HistoryPage({ history, inProgress }: Readonly<Pick<ColetorState, 'history' | 'inProgress'>>) {
  const runs = useMemo(() => groupRuns(history, inProgress.run), [history, inProgress.run]);
  const reports = useMemo(() => groupReportRuns(history, inProgress.report), [history, inProgress.report]);
  // The id, not the run: the details of a run still going follow it as its classes arrive.
  const [openId, setOpenId] = useState<string | null>(null);
  const open = runs.find(r => r.id === openId) ?? null;
  if (!runs.length && !reports.length) return <p className="py-16 text-center text-muted">Nenhuma coleta ainda.</p>;
  const last = runs.find(r => r.status !== 'running');
  return (
    <div className="flex flex-col gap-4">
      {(last?.unresolved ?? 0) > 0 && (
        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>{last!.unresolved} aluno(s) não reconhecido(s) na última coleta</Alert.Title>
            <Alert.Description>O nome no Smecel não foi ligado a um único aluno no Ecossistema (aguarda revisão, combina com mais de um, ou com nenhum). As faltas deles entram sozinhas assim que forem resolvidos na Conciliação do Centro de Administração.</Alert.Description>
          </Alert.Content>
        </Alert>
      )}
      <RunsTable label="Coletas" onOpen={setOpenId}
        rows={runs.map(r => ({ id: r.id, started: r.started, finished: r.finished, status: r.status, summary: runSummary(r) }))} />
      {reports.length > 0 && <>
        <h3 className="pt-2 text-sm font-semibold">Relatório de alunos</h3>
        <RunsTable label="Leituras do relatório de alunos"
          rows={reports.slice(0, 50).map(r => ({ id: r.id, started: r.started, finished: r.finished, status: r.status, summary: r.detail }))} />
      </>}
      <Modal.Backdrop isOpen={!!open} onOpenChange={v => !v && setOpenId(null)} variant="blur">
        <Modal.Container size="lg" scroll="inside">
          <Modal.Dialog className="max-h-[85vh]">
            <Modal.Header>
              <Modal.Heading>Coleta de {open && fmtDate(open.started)}</Modal.Heading>
              <p className="text-sm text-muted">{open && `${fmtDuration(open.started, open.finished)} · ${runSummary(open)}`}</p>
            </Modal.Header>
            <Modal.Body className="flex flex-col gap-1">
              {(open?.classes ?? []).map((c, i) => (
                <div key={`${c.label}-${i}`} className="flex items-center gap-3 rounded-lg px-2 py-2 hover:bg-default">
                  <StatusChip status={c.unresolved || c.conflicts ? 'review' : 'ok'} />
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-sm font-medium">{c.label}</div>
                    <div className="text-xs text-muted">
                      {c.sent} aluno(s){c.unresolved ? ` · ${c.unresolved} não reconhecido(s)` : ''}{c.conflicts ? ` · ${c.conflicts} conflito(s)` : ''}
                    </div>
                  </div>
                  <span className="text-xs tabular-nums text-muted" title="Leitura no Smecel · envio ao Ecossistema">{seconds(c.readMs)} · {seconds(c.sendMs)}</span>
                </div>
              ))}
              {(open?.steps ?? []).map((s, i) => (
                <div key={`${s.label}-${i}`} className="flex items-center gap-3 rounded-lg px-2 py-2 hover:bg-default">
                  <StatusChip status={stepStatus(s)} />
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-sm font-medium">{s.label}</div>
                    <div className="text-xs text-muted">{s.detail}</div>
                  </div>
                  {s.readMs !== undefined && <span className="text-xs tabular-nums text-muted" title="Leitura no Smecel · envio ao Ecossistema">{seconds(s.readMs)} · {seconds(s.sendMs)}</span>}
                </div>
              ))}
              {open?.problem && <p className="px-2 pt-2 text-sm text-danger">{open.problem}</p>}
              {!!open && !classesDone(open) && !open.problem && <p className="py-6 text-center text-muted">Nenhuma turma enviada nesta coleta.</p>}
            </Modal.Body>
            <Modal.Footer><Button variant="tertiary" onPress={() => setOpenId(null)}>Fechar</Button></Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>
    </div>
  );
});

// ------------------------------------------------------------------ Registros
const LEVEL_ICON: Record<Level, ReactNode> = {
  info: <Info size={15} className="text-muted" />,
  warn: <AlertTriangle size={15} className="text-warning" />,
  error: <XCircle size={15} className="text-danger" />,
};

export const LogsPage = memo(function LogsPage({ history, error, onRetry }: Readonly<{ history: HistoryEntry[]; error?: string; onRetry?: () => void }>) {
  const [level, setLevel] = useState<'all' | 'warn' | 'error'>('all');
  const events = useMemo(() => logEvents(history).filter(e => level === 'all' || (level === 'warn' ? e.level !== 'info' : e.level === 'error')), [history, level]);
  return (
    <div className="flex h-full flex-col gap-4">
      {error && (
        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>Não deu para confirmar o estado da coleta agora</Alert.Title>
            <Alert.Description>O painel mostra a última verificação; o Coletor tenta de novo sozinho. Detalhe: {error}</Alert.Description>
          </Alert.Content>
          {onRetry && <Button size="sm" variant="secondary" className="shrink-0 self-center" onPress={onRetry}><RefreshCw size={14} /> Tentar de novo</Button>}
        </Alert>
      )}
      <div className="flex items-center justify-between">
        <ToggleButtonGroup aria-label="Mostrar" size="sm" selectionMode="single" disallowEmptySelection selectedKeys={[level]} onSelectionChange={k => setLevel(String([...k][0]) as typeof level)}>
          <ToggleButton id="all">Todos</ToggleButton>
          <ToggleButton id="warn">Avisos</ToggleButton>
          <ToggleButton id="error">Erros</ToggleButton>
        </ToggleButtonGroup>
        <span className="text-xs text-muted">Até {HISTORY_LIMIT.toLocaleString('pt-BR')} eventos recentes deste computador (no máximo 30 dias)</span>
      </div>
      {events.length === 0 ? <p className="py-16 text-center text-muted">Nada por aqui.</p> : (
        <div className="flex flex-col divide-y divide-separator rounded-xl border border-separator bg-surface">
          {events.map(e => (
            <div key={e.id} className="flex items-start gap-3 px-4 py-2.5 text-sm">
              <span className="mt-0.5">{LEVEL_ICON[e.level]}</span>
              <span className="w-28 shrink-0 text-xs leading-5 text-muted">{fmtDate(e.at)}</span>
              <div className="min-w-0 flex-1">
                <div className="break-words">{e.message}</div>
                {/* Several lines (incidents to fix in the Smecel) are shown whole, one per line. */}
                {e.detail && <div className={e.wrap ?'whitespace-pre-line break-words text-xs text-muted' : 'truncate text-xs text-muted'}>{e.detail}</div>}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
});
