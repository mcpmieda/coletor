"""Local operation history of this computer: what happened and when.

Only operational facts are written: event kind, sanitized code, class label and
counts. Never student names, marks, diaries, credentials or server payloads, with one
exception (owner decision 05/11/2026): an incident the Smecel shows out of shape is named
by its student, class, number and reason, so the school can find and fix it in the Smecel.
Never the incident's text. At most MAX_NOTICES per event.

The file keeps 30 days. The newest RECENT_ENTRIES are held in memory: the window asks for them at
every poll, and reading the file again each time cost a whole parse (19/12/2026). Until then the
file itself stopped at 2000 events, which a leading computer filled in under three school days.
"""
import json
import re
import os
from pathlib import Path
import tempfile
import threading
import time

from .local_settings import user_settings_directory

RETENTION_SECONDS = 30 * 24 * 60 * 60
# What the window is given and this program keeps in memory (HISTORY_LIMIT in ui/src/collector.ts).
RECENT_ENTRIES = 2000
RETENTION_COMPACT_SECONDS = 3600  # Facts past the retention leave the disk at most this late.
# The file's own ceiling: 30 school days of a leading computer are under 1 MB, and past this (long
# incident notices at every run) the older half goes.
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_NOTICES = 20
KINDS = {'activated', 'paused', 'resumed', 'collection-started', 'class-sent', 'collection-finished',
         # The classes of a run whose diary was the same, in one fact (sent: how many classes; students:
         # theirs; readMs: all their readings). Until 19/12/2026 each one was a class-sent of its own.
         'classes-unchanged',
         'failure', 'superseded', 'late-start', 'login-retry', 'login-catch-up', 'late-cancelled', 'queue-quarantined', 'queue-expired', 'queue-restored', 'collection-stopped', 'unknown-mark',
         # The school's weekly grid went to the Ecossistema (sent: how many classes changed).
         'schedule-sent',
         # The school year's Smecel incidents were read (sent: how many went to the Ecossistema, the
         # new and the edited ones; unresolved: students not linked in the Centro; unchanged: none had
         # changed since this computer's last send, so nothing went and sent is how many were read).
         'incidents-sent',
         # The computer that had the slot stopped mid-run: this one took the rest of it over.
         'standby-takeover',
         # One class's diary could not be read; the run went on with the others.
         'class-failed',
         # The Smecel's "Relatório de alunos", a run of its own (owner decision 29/10/2026): started,
         # finished (sent: rows; unresolved: rows pending in the Conciliação; conflicts: differences
         # and rows left out; code: what it did when not a clean application) or failed (code).
         'report-started', 'report-finished', 'report-failed',
         # The report alone paused or resumed on this computer (owner request 05/11/2026).
         'report-paused', 'report-resumed'}


def _short_text(value, size):
    return ' '.join(value.split())[:size] if isinstance(value, str) else ''


def _notice_fields(notices):
    """{'notices', 'noticeTotal'} of an incidents-sent entry; empty when no notice has a reason."""
    if not isinstance(notices, list) or not notices:
        return {}
    kept = [{'name': _short_text(n.get('name'), 120), 'classLabel': _short_text(n.get('classLabel'), 80),
             'incident': _short_text(n.get('incident'), 12), 'reason': _short_text(n.get('reason'), 160),
             'sent': n.get('sent') is True}
            for n in notices if isinstance(n, dict) and _short_text(n.get('reason'), 160)]
    if not kept:
        return {}
    return {'notices': kept[:MAX_NOTICES], 'noticeTotal': len(kept)}


class CollectorHistory:
    def __init__(self, directory=None, *, clock=time.time):
        self.path = (Path(directory) if directory is not None else user_settings_directory()) / 'collector-history.jsonl'
        self._clock = clock
        self._lock = threading.Lock()
        self._recent = None  # The newest RECENT_ENTRIES of the file, oldest first; read once, then tracked.
        self._size = 0  # Bytes in the file.
        self._oldest = self._last = None  # Oldest and newest 'at' in the file.
        self._marks = set()  # The unknown Smecel marks the file names (unknown_marks).
        self._compacted = None  # When this opening last rewrote the file.

    def _read(self):
        """(every fact of the file, oldest first; its size in bytes)."""
        try:
            if self.path.is_symlink(): return [], 0
            with self.path.open('rb') as file:
                # Past the ceiling the newest part is the one read: reading the start would show
                # old events as the latest and drop the new ones at the next rewrite.
                size = file.seek(0, 2)
                cut = size > MAX_FILE_BYTES
                file.seek(-MAX_FILE_BYTES if cut else 0, 2 if cut else 0)
                raw = file.read(MAX_FILE_BYTES)
        except OSError: return [], 0
        entries = []
        for line in raw.decode('utf-8', 'ignore').splitlines()[1 if cut else 0:]:  # A cut first line is no event.
            try: value = json.loads(line)
            except ValueError: continue
            if isinstance(value, dict) and value.get('kind') in KINDS and type(value.get('at')) in {int, float}:
                entries.append(value)
        return entries, size

    def _load(self):
        """Called with self._lock held, before the first fact is read or written."""
        if self._recent is not None: return
        entries, self._size = self._read()
        self._recent = entries[-RECENT_ENTRIES:]
        self._oldest = min((e['at'] for e in entries), default=None)
        self._last = max((e['at'] for e in entries), default=None)
        self._marks = {e.get('code') for e in entries if e['kind'] == 'unknown-mark'}

    def record(self, kind, *, code=None, label=None, sent=None, unresolved=None, conflicts=None, students=None,
               read_ms=None, send_ms=None, unchanged=None, notices=None, reason=None):
        """Append one fact; a failure to write never interrupts collection."""
        if kind not in KINDS: return
        entry = {'at': None, 'kind': kind}
        if isinstance(code, str) and code: entry['code'] = code[:60]
        # What exactly failed (owner request 05/11/2026): a short code of manual_session.REASONS.
        if isinstance(reason, str) and re.fullmatch(r'[a-z-]{1,40}', reason): entry['reason'] = reason
        if isinstance(label, str) and label: entry['label'] = ' '.join(label.split())[:120]
        for key, value in (('sent', sent), ('unresolved', unresolved), ('conflicts', conflicts), ('students', students),
                           ('readMs', read_ms), ('sendMs', send_ms)):
            if type(value) is int and value >= 0: entry[key] = value
        # A class's diary was the same as last sent and went by its own short message.
        if unchanged is True: entry['unchanged'] = True
        # Incidents the Smecel shows out of shape (incidents-sent only): who, where, which and why.
        if kind == 'incidents-sent':
            entry.update(_notice_fields(notices))
        self._store(entry)

    def _store(self, entry):
        """Writes the entry with its own 'at'; an error writing is left silent."""
        with self._lock:
            try:
                self._load()
                # Strictly increasing 'at' (1 ms apart at least): the window asks
                # for events after the newest it has, so two facts recorded in
                # the same millisecond must never share a timestamp.
                at = round(self._clock(), 3)
                if self._last is not None and at <= self._last: at = round(self._last + 0.001, 3)
                entry['at'] = at
                line = (json.dumps(entry, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
                cutoff = self._clock() - RETENTION_SECONDS
                # O(1) per event: append one line. The whole file is rewritten only when it holds
                # something older than the retention (old facts leave the disk, not just the view),
                # at most hourly, or when it passed its ceiling.
                stale = self._oldest is not None and self._oldest < cutoff and (
                    self._compacted is None or self._clock() - self._compacted >= RETENTION_COMPACT_SECONDS)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if not stale and self._size + len(line) <= MAX_FILE_BYTES and not self.path.is_symlink():
                    with self.path.open('ab') as file:
                        file.write(line)
                    self._size += len(line)
                else:
                    self._rewrite(cutoff, line)
                self._last = at
                if self._oldest is None: self._oldest = at
                self._recent.append(entry)
                del self._recent[:-RECENT_ENTRIES]
                if entry['kind'] == 'unknown-mark': self._marks.add(entry.get('code'))
            except OSError:
                pass

    def _rewrite(self, cutoff, line):
        """The file again with what is within the retention and under the ceiling, then the new line."""
        kept = [json.dumps(e, ensure_ascii=False, separators=(',', ':')).encode('utf-8') + b'\n'
                for e in self._read()[0] if e['at'] >= cutoff]
        while kept and sum(map(len, kept)) + len(line) > MAX_FILE_BYTES // 2:
            del kept[:max(1, len(kept) // 2)]
        self._compacted = self._clock()
        fd, name = tempfile.mkstemp(prefix='.history-', suffix='.tmp', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'wb') as file:
                file.writelines([*kept, line])
            os.replace(name, self.path)
        finally: Path(name).unlink(missing_ok=True)
        self._size = sum(map(len, kept)) + len(line)
        self._oldest = json.loads(kept[0])['at'] if kept else None

    def recent(self, limit=100, after=None):
        """The newest facts within the retention, newest first; only those after `after` when given."""
        with self._lock:
            self._load()
            cutoff = self._clock() - RETENTION_SECONDS
            entries = [e for e in self._recent if e['at'] >= cutoff and (after is None or e['at'] > after)]
        return list(reversed(entries[-limit:]))

    def unknown_marks(self):
        """The unknown Smecel marks already named in the file: each is logged once."""
        with self._lock:
            self._load()
            return set(self._marks)
