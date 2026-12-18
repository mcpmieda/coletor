"""Local operation history of this computer: what happened and when.

Only operational facts are written: event kind, sanitized code, class label and
counts. Never student names, marks, diaries, credentials or server payloads, with one
exception (owner decision 05/11/2026): an incident the Smecel shows out of shape is named
by its student, class, number and reason, so the school can find and fix it in the Smecel.
Never the incident's text. At most MAX_NOTICES per event.
Entries older than 30 days, and anything beyond the last 2000, are dropped.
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
MAX_ENTRIES = 2000
COMPACT_SLACK = 500  # Appended lines tolerated before rewriting the file.
RETENTION_COMPACT_SECONDS = 3600  # Facts past the retention leave the disk at most this late.
MAX_READ_BYTES = 2 * 1024 * 1024
MAX_NOTICES = 20
KINDS = {'activated', 'paused', 'resumed', 'collection-started', 'class-sent', 'collection-finished',
         'failure', 'smecel-login', 'smecel-login-failed', 'access-required', 'started', 'superseded', 'late-start', 'login-retry', 'login-catch-up', 'late-cancelled', 'queue-quarantined', 'queue-expired', 'queue-restored', 'collection-stopped', 'unknown-mark',
         # The school's weekly grid went to the Ecossistema (sent: how many classes changed).
         'schedule-sent',
         # The school year's Smecel incidents went to the Ecossistema (sent: how many; unresolved:
         # students not linked in the Centro; unchanged: the Ecossistema already had them all).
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
        self._lines = None  # Lines in the file, counted once, then tracked.
        self._oldest = self._last = None  # Oldest and newest 'at' in the file.
        self._compacted = None  # When this opening last rewrote the file.

    def _read(self):
        try:
            if self.path.is_symlink(): return []
            with self.path.open('rb') as file:
                # Past the limit (long incident notices), the newest part is the one read: reading the
                # start would show old events as the latest and drop the new ones at the next rewrite.
                cut = file.seek(0, 2) > MAX_READ_BYTES
                file.seek(-MAX_READ_BYTES if cut else 0, 2 if cut else 0)
                raw = file.read(MAX_READ_BYTES)
        except OSError: return []
        entries = []
        for line in raw.decode('utf-8', 'ignore').splitlines()[1 if cut else 0:]:  # A cut first line is no event.
            try: value = json.loads(line)
            except ValueError: continue
            if isinstance(value, dict) and value.get('kind') in KINDS and type(value.get('at')) in {int, float}:
                entries.append(value)
        return entries

    def record(self, kind, *, code=None, label=None, sent=None, unresolved=None, conflicts=None,
               read_ms=None, send_ms=None, unchanged=None, notices=None, reason=None):
        """Append one fact; a failure to write never interrupts collection."""
        if kind not in KINDS: return
        entry = {'at': None, 'kind': kind}
        if isinstance(code, str) and code: entry['code'] = code[:60]
        # What exactly failed (owner request 05/11/2026): a short code of manual_session.REASONS.
        if isinstance(reason, str) and re.fullmatch(r'[a-z-]{1,40}', reason): entry['reason'] = reason
        if isinstance(label, str) and label: entry['label'] = ' '.join(label.split())[:120]
        for key, value in (('sent', sent), ('unresolved', unresolved), ('conflicts', conflicts),
                           ('readMs', read_ms), ('sendMs', send_ms)):
            if type(value) is int and value >= 0: entry[key] = value
        # A class's diary was the same as last sent: only the short message went.
        if unchanged is True: entry['unchanged'] = True
        # Incidents the Smecel shows out of shape (incidents-sent only): who, where, which and why.
        if kind == 'incidents-sent':
            entry.update(_notice_fields(notices))
        self._store(entry)

    def _store(self, entry):
        """Writes the entry with its own 'at'; an error writing is left silent."""
        with self._lock:
            try:
                # O(1) per event: append one line. The whole file is rewritten
                # only when it has grown well past the limit (compaction).
                if self._lines is None:
                    existing = self._read()
                    self._lines = len(existing)
                    self._oldest = min((e['at'] for e in existing), default=None)
                    self._last = max((e['at'] for e in existing), default=None)
                # Strictly increasing 'at' (1 ms apart at least): the window asks
                # for events after the newest it has, so two facts recorded in
                # the same millisecond must never share a timestamp.
                at = round(self._clock(), 3)
                if self._last is not None and at <= self._last: at = round(self._last + 0.001, 3)
                entry['at'] = self._last = at
                if self._oldest is None: self._oldest = at
                cutoff = self._clock() - RETENTION_SECONDS
                # Compact when the file grew past the limit OR holds anything
                # older than the retention: old facts leave the disk, not just the view.
                stale = self._oldest < cutoff and (self._compacted is None
                                                   or self._clock() - self._compacted >= RETENTION_COMPACT_SECONDS)
                if self._lines < MAX_ENTRIES + COMPACT_SLACK and not stale and not self.path.is_symlink():
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.path.open('a', encoding='utf-8', newline='\n') as file:
                        file.write(json.dumps(entry, ensure_ascii=False, separators=(',', ':')) + '\n')
                    self._lines += 1
                    return
                kept = [e for e in self._read() if e['at'] >= cutoff][-(MAX_ENTRIES - 1):]
                kept.append(entry)
                self._compacted = self._clock()
                self._lines = len(kept)
                self._oldest = kept[0]['at']
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd, name = tempfile.mkstemp(prefix='.history-', suffix='.tmp', dir=self.path.parent)
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as file:
                        file.writelines(json.dumps(e, ensure_ascii=False, separators=(',', ':')) + '\n' for e in kept)
                    os.replace(name, self.path)
                finally: Path(name).unlink(missing_ok=True)
            except OSError:
                pass

    def recent(self, limit=100):
        with self._lock:
            cutoff = self._clock() - RETENTION_SECONDS
            entries = [e for e in self._read() if e['at'] >= cutoff]
        return list(reversed(entries[-limit:]))

    def clear(self):
        with self._lock:
            self.path.unlink(missing_ok=True)
            self._lines = 0
