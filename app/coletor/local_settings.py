"""Local, non-secret desktop settings; never browser profiles or diary storage."""
from copy import deepcopy
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import threading

MAX_BYTES = 16_000
RECOVERY_NOTICE = "Não foi possível ler as configurações salvas. Mostramos as sugestões; salve para guardar novamente."


def default_settings():
    # "schedule" is always None: the agenda is the school's and lives in the Ecossistema. The key
    # stays in the file because the versions before 0.4.420 refuse a settings file without it (and
    # then collect every class, whatever was chosen here).
    return {"schemaVersion": 1, "schedule": None, "theme": "system", "fox": {"version": 1, "show": True, "animate": True},
            # Minimal intervention: collect every class of the school (new ones
            # included) with the isolated Edge hidden, unless the operator opts out.
            "browser": {"visible": False}, "classes": {"mode": "all"},
            # Balloons beside the clock for problems that need a person.
            "notifications": {"show": True}}


def default_settings_without_classes():
    value = default_settings()
    del value["classes"]
    return value


def exact_fields(value, fields):
    if type(value) is not dict or set(value) != fields:
        raise ValueError("Invalid settings schema")


def validate_fox(value):
    exact_fields(value, {"version", "show", "animate"})
    if type(value["version"]) is not int or value["version"] != 1 or type(value["show"]) is not bool or type(value["animate"]) is not bool:
        raise ValueError("Invalid fox preferences")
    return dict(value)


def validate_browser(value):
    exact_fields(value, {"visible"})
    if type(value["visible"]) is not bool:
        raise ValueError("Invalid browser preference")
    return dict(value)


def validate_classes(value):
    exact_fields(value, {"mode"})
    if value["mode"] not in ("all", "chosen"):
        raise ValueError("Invalid class preference")
    return dict(value)


def validate_notifications(value):
    exact_fields(value, {"show"})
    if type(value["show"]) is not bool:
        raise ValueError("Invalid notification preference")
    return dict(value)


def validate_settings(value):
    # Files written before browser/classes/notifications existed stay valid with the defaults.
    if type(value) is dict and {"schemaVersion", "schedule", "theme", "fox"} <= set(value):
        value = {**default_settings(), **value}
    exact_fields(value, {"schemaVersion", "schedule", "theme", "fox", "browser", "classes", "notifications"})
    if type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1 or value["theme"] not in ("system", "light", "dark"):
        raise ValueError("Invalid preferences")
    # Whatever an old version kept under "schedule" (its own local agenda) is not carried on.
    return {"schemaVersion": 1, "schedule": None, "theme": value["theme"], "fox": validate_fox(value["fox"]),
            "browser": validate_browser(value["browser"]), "classes": validate_classes(value["classes"]),
            "notifications": validate_notifications(value["notifications"])}


def user_settings_directory():
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise OSError("Local user settings directory unavailable")
    return Path(base) / "ColetorFrequenciaSmecel"


class LocalSettings:
    """Fixed preference JSON and lock sidecar; construction performs no IO."""
    def __init__(self, directory=None):
        self._directory = Path(directory) if directory is not None else user_settings_directory()
        self._path = self._directory / "settings.json"
        self._lock = threading.RLock()
        self._cached, self._cached_stamp = None, None

    @contextmanager
    def _process_lock(self):
        # Persistent sidecar: removing a lock file would create an inode race.
        # The OS releases the byte/flock lock on process exit, including crashes.
        self._directory.mkdir(parents=True, exist_ok=True)
        with (self._directory / "settings.lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt
                if lock.tell() == 0:
                    lock.write(b"\0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _had_chosen_classes(self):
        """Installations from before 'Todas as turmas' chose classes by hand:
        an upgrade keeps that choice instead of silently collecting every class.
        Uses the selection store's own reader (V1 and V2 files). A selection file
        that exists but cannot be read keeps 'chosen' too: never widen by error."""
        if not (self._directory / "class-selection.json").exists():
            return False
        from .class_selection import ClassSelectionStore  # Imports this module.
        data, notice = ClassSelectionStore(self._directory)._read()
        if notice or data is None:
            return True
        return any(profile["selected_class_ids"] for profile in data["profiles"])

    def _upgrade(self, value):
        if isinstance(value, dict) and "classes" not in value and self._had_chosen_classes():
            value = {**value, "classes": {"mode": "chosen"}}
        return value

    def _read(self):
        try:
            with self._path.open("rb") as file:
                raw = file.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return validate_settings(self._upgrade(default_settings_without_classes())), ""
        try:
            if len(raw) > MAX_BYTES:
                raise ValueError("Settings too large")
            return validate_settings(self._upgrade(json.loads(raw.decode("utf-8")))), ""
        except (ValueError, RecursionError, TypeError):
            # No invalid-content backup or input echo. Replace only after a valid
            # explicit save; never copy arbitrary material from a damaged file.
            return default_settings(), RECOVERY_NOTICE

    def read(self):
        """Parsed once per file version: the tray and status calls read this
        every few seconds, so an unchanged file is not parsed again."""
        with self._lock:
            try:
                stat = self._path.stat()
                stamp = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                stamp = None
            if stamp is None or stamp != self._cached_stamp:
                self._cached = self._read()
                self._cached_stamp = stamp
            settings, notice = self._cached
            return {"settings": deepcopy(settings), "notice": notice}

    def update(self, field, value):
        if field not in {"theme", "fox", "browser", "classes", "notifications"}:
            raise ValueError("Unknown preference")
        with self._lock, self._process_lock():
            settings, _ = self._read()  # Preserve unrelated allowed preferences.
            settings[field] = value
            clean = validate_settings(settings)
            payload = (json.dumps(clean, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            if len(payload) > MAX_BYTES:
                raise ValueError("Settings too large")
            self._directory.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=self._directory)
            try:
                with os.fdopen(descriptor, "wb") as file:
                    file.write(payload)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, self._path)
            finally:
                Path(temporary).unlink(missing_ok=True)
            self._cached_stamp = None  # Same-second writes keep the size: never trust the cache here.
            return deepcopy(clean)

