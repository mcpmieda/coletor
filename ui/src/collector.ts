// UI projection of the Ecossistema V2 contract shared by the desktop panel
// (ui/src/desktop). The native transport is the authority.
export interface SharedSchedule {
  timezone: string;
  rules: { weekday: number; shift: 'matutino' | 'vespertino'; enabled: boolean; times: string[]; recheck: string | null }[];
}
/** The student report's own agenda (frequencyReportScheduleV2): weekdays 0 = Sunday. */
export interface ReportSchedule {
  timezone: string; enabled: boolean; every: number; from: string; to: string; weekdays: number[];
}
/** What the Ecossistema did with the last automatic report (no student names reach a device). */
interface StudentReportState {
  observedAt: string; receivedAt: string; changedAt: string;
  outcome: 'applied' | 'awaiting_relation' | 'review'; rows: number;
  notes: { counts: { rows: number; linked: number; pending: number } | null; differences: string[]; invalid: unknown[] };
}
export interface CollectorStatus {
  state: 'connect' | 'ready' | 'reserve' | 'collecting' | 'paused' | 'login-required' | 'error';
  code: string | null; active: boolean; localPaused: boolean; persistent: boolean;
  /** The school year whose frequency is read, and whether it ended: then only its button starts it. */
  year?: number | null; yearOver?: boolean | null;
  /** The years whose student list is read now, oldest first. */
  reportYears?: number[] | null;
  progress: { completed: number; total: number; classLabel: string | null };
  /** A run started and is still signing in / reading the class list: show the bar already. */
  preparing?: boolean;
  lastReceipt: { receivedAt: string; resolvedRecords: number; unresolvedRecords: number; conflicts: number } | null;
  settings: { revision: number; paused: boolean; schedule: SharedSchedule | null; reportSchedule?: ReportSchedule | null } | null;
  /** The student report's own run on this computer (owner decision 29/10/2026). */
  report?: { running: boolean; preparing: boolean; code: string | null; /** Paused alone on this computer. */ paused?: boolean };
  studentReport?: StudentReportState | null;
  /** The saved Smecel login is write-only: only a masked account comes back. */
  credential?: { saved: boolean; account?: string };
  /** Classes saved for this computer (display only; collection revalidates the list). */
  selectedClasses?: number | null;
}
export interface HistoryEntry {
  at: number; kind: string; code?: string; label?: string; sent?: number; unresolved?: number; conflicts?: number;
  /** classes-unchanged: the students of the run's classes whose diary was the same (sent: how many classes). */
  students?: number;
  /** class-sent: the diary was the same as last sent, so no diary went.
   *  incidents-sent: no incident was new or edited, so none went (sent: how many were read). */
  unchanged?: boolean;
  /** incidents-sent: incidents the Smecel shows out of shape (owner decision 05/11/2026), named by
   *  the student so the school can fix them; sent says whether the incident still went. */
  notices?: IncidentNotice[]; noticeTotal?: number;
  /** What exactly failed (owner request 05/11/2026): a short code, see REASON_TEXT in runs.ts. */
  reason?: string; readMs?: number; sendMs?: number;
}
interface IncidentNotice { name: string; classLabel: string; incident: string; reason: string; sent: boolean }
/** How many events the Coletor keeps in its local history (RECENT_ENTRIES in app/coletor/history.py). */
export const HISTORY_LIMIT = 2000;
export const COLLECTOR_CODES: Record<string, string> = {
  'lease-busy': 'Outro computador está coletando. Este fica de reserva.',
  'lease-fenced': 'A coleta foi interrompida no meio (conexão lenta ou outro computador). A próxima continua sozinha.',
  'revision-conflict': 'Os dados mudaram no Ecossistema enquanto a turma era enviada. A próxima coleta lê de novo sozinha.',
  'SOURCE_LOGIN_REQUIRED': 'Entre no Smecel e carregue as turmas.',
  'SOURCE_LOGIN_FAILED': 'O Smecel recusou o e-mail ou a senha salvos. Confira o acesso salvo.',
  'SOURCE_READ_FAILED': 'Não foi possível ler o diário de uma turma no Smecel. A coleta tenta de novo no próximo horário.',
  'SOURCE_CLASS_UNAVAILABLE': 'Há turma escolhida fora da lista do Smecel. Carregue as turmas de novo.',
  'CLASS_RECONCILIATION_REQUIRED': 'As demais turmas foram enviadas. Há turma do Smecel sem ligação no Centro; confira a Importação.',
  'SOURCE_LIST_FILTERED': 'O Smecel mostrou a lista de turmas filtrada. As turmas visíveis foram enviadas; confira se há pesquisa ativa na lista do Smecel.',
  'CENTER_CLASSES_REQUIRED': 'Importe a lista de alunos no Centro de Administração.',
  'NO_SELECTED_CLASSES': 'Entre no Smecel e marque as turmas deste computador.',
  'PROTECTED_STORAGE_UNAVAILABLE': 'O Windows não conseguiu proteger os dados. Tente novamente.',
  'PROTECTED_STORAGE_LIMIT': 'A fila de envio está cheia. Confira a conexão com a internet.',
  'source-invalid': 'O Ecossistema recusou o diário. Confira as Falhas na aba Frequência da Importação.',
  'identity-review': 'A turma precisa de ligação no Centro. Confira a aba Frequência da Importação.',
  'not-authorized': 'Acesso negado. Entre novamente no Ecossistema.',
  CLOCK_OUT_OF_SYNC: 'O relógio do Windows está diferente do horário do Ecossistema. Sincronize data e hora do PC.',
  ACCESS_UNAVAILABLE: 'Sem conexão com o Ecossistema. O Coletor tenta de novo sozinho.',
  NO_CLASSES_IN_SHIFT: 'Nenhuma turma deste turno para coletar.',
  'year-closed': 'O ano letivo ainda não começou no Centro de Administração.',
  SOURCE_OTHER_YEAR: 'O Smecel ainda mostra outro ano letivo. O Coletor tenta de novo no próximo horário.',
  unavailable: 'O Ecossistema respondeu de um jeito inesperado. A coleta tenta de novo no próximo horário; se continuar, veja Registros.',
  paused: 'A coleta foi pausada para a escola.',
};
