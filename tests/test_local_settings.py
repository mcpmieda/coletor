from synthetic_access import SyntheticAccess
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from coletor.desktop_api import DesktopApi
from coletor.local_settings import LocalSettings, default_settings, user_settings_directory

class LocalSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.directory = self.root / "ColetorFrequenciaSmecel"
        self.store = LocalSettings(self.directory)

    def test_read_defaults_does_not_create_files(self):
        self.assertEqual(self.store.read()["settings"], default_settings())
        self.assertFalse(self.directory.exists())

    def test_restart_preserves_only_allowed_settings(self):
        self.store.update("theme", "dark")
        self.store.update("fox", {"version": 1, "show": False, "animate": False})
        actual = LocalSettings(self.directory).read()["settings"]
        self.assertEqual(actual["theme"], "dark")
        self.assertEqual(actual["fox"], {"version": 1, "show": False, "animate": False})
        self.assertEqual(set(p.name for p in self.directory.iterdir()), {"settings.json", "settings.lock"})
        self.assertEqual(set(actual), {"schemaVersion", "schedule", "theme", "fox", "browser", "classes", "notifications"})

    def test_invalid_payload_never_replaces_previous_settings(self):
        self.store.update("theme", "dark")
        before = (self.directory / "settings.json").read_bytes()
        for field, value in [("html", "DO_NOT_STORE"), ("theme", "DO_NOT_STORE"), ("schedule", {"rules": "DO_NOT_STORE"}),
                             ("fox", {"version":1, "show":True, "animate":True, "password":"DO_NOT_STORE"})]:
            with self.subTest(field=field):
                with self.assertRaises(ValueError): self.store.update(field, value)
                self.assertEqual((self.directory / "settings.json").read_bytes(), before)
        self.assertNotIn(b"DO_NOT_STORE", before)

    def test_the_local_agenda_of_an_old_version_is_dropped_and_its_key_stays_for_those_versions(self):
        # Before 0.4.420 the file could hold a local agenda nothing read; those versions also refuse
        # a file without the "schedule" key (and then collect every class, whatever was chosen).
        self.directory.mkdir()
        path = self.directory / "settings.json"
        old = {"schemaVersion": 1, "theme": "dark", "fox": {"version": 1, "show": True, "animate": True},
               "browser": {"visible": True}, "classes": {"mode": "chosen"}, "notifications": {"show": False},
               "schedule": {"schemaVersion": 1, "scope": "school", "storageMode": "local-preview", "localRevision": 3,
                            "sharedRevision": None, "timezone": "America/Bahia", "rules": []}}
        path.write_text(json.dumps(old), encoding="utf-8")
        read = self.store.read()
        self.assertEqual(read["notice"], "")
        self.assertEqual(read["settings"], {**old, "schedule": None})
        self.store.update("theme", "light")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {**old, "schedule": None, "theme": "light"})

    def test_bad_file_recovers_without_backing_up_arbitrary_content(self):
        self.directory.mkdir()
        path = self.directory / "settings.json"
        for raw in (b"{broken", b"\xff", b"x" * 16001, b'{"password":"DO_NOT_ECHO"}', b"[]"):
            with self.subTest(raw_size=len(raw)):
                path.write_bytes(raw)
                result = self.store.read()
                self.assertEqual(result["settings"], default_settings())
                self.assertTrue(result["notice"])
                self.assertNotIn("DO_NOT_ECHO", result["notice"])
                self.assertEqual(path.read_bytes(), raw)
                self.store.update("theme", "light")
                self.assertEqual(LocalSettings(self.directory).read()["settings"]["theme"], "light")
                self.assertEqual(sorted(p.name for p in self.directory.iterdir()), ["settings.json", "settings.lock"])

    def test_atomic_replace_failure_keeps_original_and_cleans_temp(self):
        self.store.update("theme", "dark")
        path = self.directory / "settings.json"
        before = path.read_bytes()
        with patch("coletor.local_settings.os.replace", side_effect=OSError("DO_NOT_ECHO")):
            with self.assertRaises(OSError): self.store.update("theme", "light")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()), ["settings.json", "settings.lock"])

    def test_other_application_files_remain_unchanged(self):
        other = self.root / "Atualizador de Planilhas"
        other.mkdir()
        sentinel = other / "settings.json"
        sentinel.write_text("UNRELATED_APP_SENTINEL", encoding="utf-8")
        self.store.update("theme", "dark")
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "UNRELATED_APP_SENTINEL")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["Atualizador de Planilhas", "ColetorFrequenciaSmecel"])

    def test_profile_directory_is_dedicated_and_not_created(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            self.assertEqual(user_settings_directory(), self.root / "ColetorFrequenciaSmecel")
        self.assertFalse((self.root / "ColetorFrequenciaSmecel").exists())

    def test_the_report_paused_alone_stays_paused_at_the_next_opening(self):
        # Owner request 05/11/2026: the report's own pause, on this computer.
        api = DesktopApi(self.directory, access=SyntheticAccess())
        self.assertTrue(api.pause_report(True)['report']['paused'])
        reopened = DesktopApi(self.directory, access=SyntheticAccess())
        self.assertTrue(reopened._collector.public_status()['report']['paused'])
        self.assertFalse(reopened._collector.public_status()['localPaused'])
        self.assertFalse(reopened.pause_report(False)['report']['paused'])
        self.assertFalse(DesktopApi(self.directory, access=SyntheticAccess())._collector.public_status()['report']['paused'])

    def test_bridge_has_only_its_named_methods(self):
        api = DesktopApi(self.directory, access=SyntheticAccess())
        self.assertEqual([n for n in dir(api) if not n.startswith("_")],
                         ["activate_collector", "check_for_update", "close_manual_session", "collect_now", "collect_report_now", "discard_local_pending_collection", "discover_manual_classes", "forget_source_credential", "get_collector_history", "get_collector_status", "get_desktop_status", "get_institutional_access_status", "get_local_recovery_status", "get_local_settings", "get_manual_class_selection_preferences", "get_manual_session_status", "get_startup_snapshot", "hide_window", "logout_institutional_access", "open_institutional_login", "open_manual_session", "pause_collector", "pause_report", "prepare_manual_login", "save_browser_preference", "save_classes_mode", "save_manual_class_selection", "save_notifications", "save_report_schedule", "save_shared_schedule", "save_source_credential", "save_theme", "set_tray_context"])
        self.assertEqual(api.get_local_settings()["settings"], default_settings())
        self.assertFalse(self.directory.exists())
        self.assertIn("error", api.save_theme("DO_NOT_STORE"))

    def test_bridge_errors_do_not_echo_paths_or_inputs(self):
        api = DesktopApi(self.directory, access=SyntheticAccess())
        with patch.object(api._settings, "update", side_effect=OSError("secret/path/DO_NOT_ECHO")):
            result = api.save_theme("dark")
        self.assertNotIn("DO_NOT_ECHO", json.dumps(result))
        self.assertIn("error", result)
        with patch.object(api._settings, "read", side_effect=OSError("secret/path/DO_NOT_ECHO")):
            result = api.get_local_settings()
        self.assertEqual(result["settings"], default_settings())
        self.assertNotIn("DO_NOT_ECHO", json.dumps(result))

class NewPreferenceTests(unittest.TestCase):
    def test_older_files_get_minimal_intervention_defaults(self):
        from coletor.local_settings import validate_settings
        old = {"schemaVersion": 1, "schedule": None, "theme": "dark", "fox": {"version": 1, "show": True, "animate": True}}
        clean = validate_settings(old)
        self.assertEqual(clean["browser"], {"visible": False})
        self.assertEqual(clean["classes"], {"mode": "all"})
        self.assertEqual(clean["theme"], "dark")

    def test_browser_and_class_preferences_are_strict(self):
        import tempfile
        from coletor.local_settings import LocalSettings
        with tempfile.TemporaryDirectory() as directory:
            settings = LocalSettings(directory)
            self.assertEqual(settings.update("browser", {"visible": True})["browser"], {"visible": True})
            self.assertEqual(settings.update("classes", {"mode": "chosen"})["classes"], {"mode": "chosen"})
            for field, value in (("browser", {"visible": "yes"}), ("classes", {"mode": "some"}), ("browser", {})):
                with self.assertRaises(ValueError): settings.update(field, value)
            self.assertEqual(settings.read()["settings"]["browser"], {"visible": True})


if __name__ == "__main__":
    unittest.main()



class UpgradeKeepsChosenClassesTests(unittest.TestCase):
    def test_install_that_chose_classes_keeps_its_choice_after_the_upgrade(self):
        import json, tempfile
        from coletor.local_settings import LocalSettings
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "settings.json").write_text(json.dumps(
                {"schemaVersion": 1, "schedule": None, "theme": "dark", "fox": {"version": 1, "show": True, "animate": True}}), encoding="utf-8")
            (folder / "class-selection.json").write_text(json.dumps(
                {"schemaVersion": 2, "localRevision": 1, "profiles": [{"selected_class_ids": ["11"], "scope": {"origin": "https://www.smecel.com.br", "list_path": "/sistema/escola/turmaListar.php", "year": 2026, "context_key": "synthetic"}}]}), encoding="utf-8")
            self.assertEqual(LocalSettings(folder).read()["settings"]["classes"], {"mode": "chosen"})

    def test_real_v1_selection_file_keeps_its_choice(self):
        import json, tempfile
        from coletor.class_selection import validate_selection
        from coletor.local_settings import LocalSettings
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "settings.json").write_text(json.dumps(
                {"schemaVersion": 1, "schedule": None, "theme": "system", "fox": {"version": 1, "show": True, "animate": True}}), encoding="utf-8")
            v1 = validate_selection({"schemaVersion": 1, "localRevision": 3, "selected_class_ids": ["11", "12"],
                "scope": {"origin": "https://www.smecel.com.br", "list_path": "/sistema/escola/turmaListar.php",
                          "year": 2026, "context_key": "synthetic"}})
            (folder / "class-selection.json").write_text(json.dumps(v1), encoding="utf-8")
            self.assertEqual(LocalSettings(folder).read()["settings"]["classes"], {"mode": "chosen"})

    def test_unreadable_selection_file_never_widens_to_every_class(self):
        import tempfile
        from coletor.local_settings import LocalSettings
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "class-selection.json").write_text("{broken", encoding="utf-8")
            self.assertEqual(LocalSettings(directory).read()["settings"]["classes"], {"mode": "chosen"})

    def test_new_install_defaults_to_every_class(self):
        import tempfile
        from coletor.local_settings import LocalSettings
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(LocalSettings(directory).read()["settings"]["classes"], {"mode": "all"})

    def test_cached_read_follows_saves(self):
        import tempfile
        from coletor.local_settings import LocalSettings
        with tempfile.TemporaryDirectory() as directory:
            settings = LocalSettings(directory)
            self.assertEqual(settings.read()["settings"]["theme"], "system")
            settings.update("theme", "dark")
            self.assertEqual(settings.read()["settings"]["theme"], "dark")
            settings.read()["settings"]["fox"]["show"] = False  # Callers get a copy.
            self.assertTrue(settings.read()["settings"]["fox"]["show"])
