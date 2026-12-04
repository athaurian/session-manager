"""Tests for path and environment configuration helpers."""

import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import session_manager.config as cfg_mod


class TestEscapeCwd(unittest.TestCase):
    def test_replaces_separators(self):
        self.assertEqual(cfg_mod.escape_cwd("/home/user/proj"), "%home%user%proj")

    def test_collapses_repeated_separators(self):
        self.assertEqual(cfg_mod.escape_cwd("C:\\Windows\\a:b/c"), "C%Windows%a%b%c")

    def test_escapes_percent_before_separators(self):
        self.assertEqual(cfg_mod.escape_cwd("/a%b/c"), "%a%25b%c")

    def test_paths_with_percent_do_not_collide(self):
        self.assertNotEqual(cfg_mod.escape_cwd("/a/b/c"), cfg_mod.escape_cwd("/a%b/c"))


class TestXdgDir(unittest.TestCase):
    def test_uses_environment_value(self):
        with unittest.mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/tmp/xdg_state"}):
            self.assertEqual(
                cfg_mod._xdg_dir("XDG_STATE_HOME", Path("/fallback")),
                Path("/tmp/xdg_state"),
            )

    def test_falls_back_when_unset(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                cfg_mod._xdg_dir("XDG_STATE_HOME", Path("/fallback")),
                Path("/fallback"),
            )


class TestFloatEnv(unittest.TestCase):
    def test_reads_a_valid_value(self):
        with unittest.mock.patch.dict(os.environ, {"SM_TEST_TIMEOUT": "2.5"}):
            self.assertEqual(cfg_mod._float_env("SM_TEST_TIMEOUT", 1.0), 2.5)

    def test_falls_back_on_invalid_input(self):
        with unittest.mock.patch.dict(os.environ, {"SM_TEST_TIMEOUT": "soon"}):
            self.assertEqual(cfg_mod._float_env("SM_TEST_TIMEOUT", 1.0), 1.0)

    def test_rejects_a_value_that_is_not_finite(self):
        for value in ("nan", "inf", "-inf"):
            with (
                self.subTest(value=value),
                unittest.mock.patch.dict(os.environ, {"SM_TEST_TIMEOUT": value}),
            ):
                self.assertEqual(cfg_mod._float_env("SM_TEST_TIMEOUT", 1.0), 1.0)

    def test_rejects_a_negative_value(self):
        """A negative deadline would fire immediately."""
        with unittest.mock.patch.dict(os.environ, {"SM_TEST_TIMEOUT": "-1"}):
            self.assertEqual(cfg_mod._float_env("SM_TEST_TIMEOUT", 1.0), 1.0)


class TestSessionSettings(unittest.TestCase):
    def test_paths_are_read_when_the_settings_are_built(self):
        """Changing the environment after import must change the paths."""
        with (
            tempfile.TemporaryDirectory() as first,
            tempfile.TemporaryDirectory() as second,
        ):
            with unittest.mock.patch.dict(
                os.environ,
                {"XDG_STATE_HOME": first, "SESSION_MANAGER_BACKEND": "sway"},
            ):
                first_settings = cfg_mod.Settings.from_environment()
            with unittest.mock.patch.dict(
                os.environ,
                {"XDG_STATE_HOME": second, "SESSION_MANAGER_BACKEND": "sway"},
            ):
                second_settings = cfg_mod.Settings.from_environment()
        self.assertEqual(first_settings.paths.state_dir, Path(first))
        self.assertEqual(second_settings.paths.state_dir, Path(second))
        self.assertNotEqual(first_settings, second_settings)

    def test_settings_pin_the_backend(self):
        paths = cfg_mod.SessionPaths.from_environment(
            "i3", state_dir=Path("/tmp/state")
        )
        settings = cfg_mod.Settings(backend="i3", paths=paths)
        self.assertEqual(settings.backend, "i3")
        self.assertEqual(settings.paths.state_file.name, "i3_session.json")
        self.assertEqual(settings.paths.lock_file_name, "i3_session.lock")

    def test_paths_follow_the_xdg_environment(self):
        with (
            tempfile.TemporaryDirectory() as state,
            tempfile.TemporaryDirectory() as config,
            unittest.mock.patch.dict(
                os.environ,
                {"XDG_STATE_HOME": state, "XDG_CONFIG_HOME": config},
            ),
        ):
            paths = cfg_mod.SessionPaths.from_environment("sway")
        self.assertEqual(paths.state_file, Path(state) / "sway_session.json")
        self.assertEqual(paths.nvim_session_dir, Path(state) / "nvim" / "sessions")
        self.assertEqual(paths.helium_config_dir, Path(config) / "net.imput.helium")
        self.assertEqual(
            paths.calibre_config, Path(config) / "calibre" / "viewer-webengine.json"
        )

    def test_environment_pin_names_both_the_state_and_lock_files(self):
        """A pinned i3 command must use the i3 state and lock files."""
        with (
            tempfile.TemporaryDirectory() as state,
            unittest.mock.patch.dict(
                os.environ,
                {
                    "SESSION_MANAGER_BACKEND": "i3",
                    "XDG_STATE_HOME": state,
                },
            ),
        ):
            settings = cfg_mod.Settings.from_environment()
        self.assertEqual(settings.backend, "i3")
        self.assertEqual(settings.paths.state_file.name, "i3_session.json")
        self.assertEqual(settings.paths.lock_file_name, "i3_session.lock")
        self.assertEqual(settings.paths.state_dir, Path(state))


if __name__ == "__main__":
    unittest.main()
