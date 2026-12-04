"""Tests for the CLI entry point.

The CLI is the boundary the user sees, so an unreachable compositor has to
come out as a plain message and a non-zero exit code, not a traceback.
"""

import io
import json
import tempfile
import unittest
import unittest.mock
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

import session_manager.restore as restore_mod
import session_manager.save as save_mod
from session_manager.__main__ import main
from session_manager.ipc import IpcError
from session_manager.restore import restore_session
from tests.helpers import make_settings, make_window, make_workspace


class TestUnreachableCompositor(unittest.TestCase):
    def _run(self, action):
        stderr = io.StringIO()
        with (
            unittest.mock.patch("sys.argv", ["session_manager", action]),
            # The tests must never rewrite the developer's environment.
            unittest.mock.patch.object(restore_mod, "apply_compositor_env"),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            main()
        return raised.exception.code, stderr.getvalue()

    def test_save_reports_the_failure(self):
        with unittest.mock.patch(
            "session_manager.save.save_session",
            side_effect=IpcError("cannot connect to /run/i3.sock: no such file"),
        ):
            code, stderr = self._run("save")
        self.assertEqual(code, 1)
        self.assertIn("Cannot reach the window manager", stderr)

    def test_restore_reports_the_failure(self):
        with unittest.mock.patch(
            "session_manager.restore.restore_session",
            side_effect=IpcError("cannot connect to /run/i3.sock: no such file"),
        ):
            code, stderr = self._run("restore")
        self.assertEqual(code, 1)
        self.assertIn("Cannot reach the window manager", stderr)

    def test_diff_reports_the_failure(self):
        with unittest.mock.patch(
            "session_manager.restore.diff_sessions",
            side_effect=IpcError("cannot connect to /run/i3.sock: no such file"),
        ):
            code, stderr = self._run("diff")
        self.assertEqual(code, 1)
        self.assertIn("Cannot reach the window manager", stderr)

    def test_other_errors_still_propagate(self):
        """Only the unreachable-compositor case is swallowed."""
        with (
            unittest.mock.patch(
                "session_manager.save.save_session",
                side_effect=ValueError("something else went wrong"),
            ),
            self.assertRaises(ValueError),
        ):
            self._run("save")


class TestExitCodes(unittest.TestCase):
    """The exit code follows the result of the real command functions."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name) / "state"
        self.state_dir.mkdir()
        self.settings = make_settings(self.state_dir)
        self.state_file = self.settings.paths.state_file

    def _run(self, action):
        """Run the CLI and return (exit code, stdout, stderr)."""
        stderr = io.StringIO()
        stdout = io.StringIO()
        code = 0
        with (
            unittest.mock.patch("sys.argv", ["session_manager", action]),
            unittest.mock.patch(
                "session_manager.config.Settings.from_environment",
                return_value=self.settings,
            ),
            unittest.mock.patch.object(restore_mod, "apply_compositor_env"),
            # A test run must never pop a desktop notification.
            unittest.mock.patch.object(save_mod, "notify"),
            unittest.mock.patch.object(restore_mod, "notify"),
            redirect_stderr(stderr),
            redirect_stdout(stdout),
        ):
            try:
                main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, stdout.getvalue(), stderr.getvalue()

    def _save_patches(self, *extra):
        """Return the extra patches for a save run."""
        return list(extra)

    def test_save_exits_one_when_the_compositor_is_unreachable(self):
        patches = self._save_patches(
            unittest.mock.patch.object(
                save_mod,
                "get_tree",
                side_effect=IpcError("cannot connect to /run/i3.sock: no such file"),
            )
        )
        for p in patches:
            p.start()
        try:
            code, _stdout, stderr = self._run("save")
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", stderr)

    def test_save_exits_zero_when_the_snapshot_is_written(self):
        patches = self._save_patches(
            unittest.mock.patch.object(
                save_mod, "get_tree", return_value={"nodes": [], "floating_nodes": []}
            ),
            unittest.mock.patch.object(
                save_mod, "detect_background_apps", return_value=[]
            ),
        )
        for p in patches:
            p.start()
        try:
            code, _stdout, _stderr = self._run("save")
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(code, 0)
        self.assertTrue(self.state_file.exists())

    def test_save_exits_three_when_an_empty_session_is_refused(self):
        existing = json.dumps(
            {
                "version": 3,
                "workspaces": [make_workspace("1", nodes=[make_window("kitty")])],
                "hidden_scratchpad": [],
                "background_apps": [],
            }
        )
        self.state_file.write_text(existing, encoding="utf-8")
        patches = self._save_patches(
            unittest.mock.patch.object(
                save_mod,
                "get_tree",
                return_value={"nodes": [], "floating_nodes": []},
            ),
            unittest.mock.patch.object(
                save_mod, "detect_background_apps", return_value=[]
            ),
        )
        for p in patches:
            p.start()
        try:
            with self.assertLogs("session_manager", level="WARNING") as logs:
                code, _stdout, _stderr = self._run("save")
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(code, 3)
        self.assertIn("Refusing", "\n".join(logs.output))
        self.assertEqual(self.state_file.read_text(encoding="utf-8"), existing)

    def test_diff_exits_one_when_the_live_tree_is_unreadable(self):
        self.state_file.write_text(json.dumps({"workspaces": []}), encoding="utf-8")
        with (
            unittest.mock.patch.object(
                restore_mod,
                "get_tree",
                side_effect=IpcError("cannot connect to /run/i3.sock: no such file"),
            ),
        ):
            code, stdout, _stderr = self._run("diff")
        self.assertEqual(code, 1)
        self.assertIn("Cannot read live tree", stdout)

    def test_diff_exits_one_when_the_saved_session_is_unreadable(self):
        self.state_file.write_text("{ not valid json", encoding="utf-8")
        with (
            unittest.mock.patch.object(
                restore_mod,
                "get_tree",
                return_value={"nodes": [], "floating_nodes": []},
            ),
        ):
            code, stdout, _stderr = self._run("diff")
        self.assertEqual(code, 1)
        self.assertIn("Saved session unreadable", stdout)

    def test_diff_exits_zero_when_both_sides_are_readable(self):
        self.state_file.write_text(
            json.dumps(
                {
                    "workspaces": [
                        {
                            "type": "workspace",
                            "name": "1",
                            "layout": "splith",
                            "nodes": [],
                            "floating_nodes": [],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with (
            unittest.mock.patch.object(
                restore_mod,
                "get_tree",
                return_value={"nodes": [], "floating_nodes": []},
            ),
        ):
            code, stdout, _stderr = self._run("diff")
        self.assertEqual(code, 0)
        self.assertIn("Live vs Saved diff", stdout)

    def test_a_timeout_does_not_produce_a_traceback(self):
        self.state_file.write_text(json.dumps({"workspaces": []}), encoding="utf-8")
        with (
            unittest.mock.patch.object(restore_mod, "apply_compositor_env"),
            unittest.mock.patch.object(restore_mod, "notify"),
            unittest.mock.patch.object(
                restore_mod, "get_tree", side_effect=TimeoutError("IPC read timeout")
            ),
        ):
            code, _stdout, stderr = self._run("restore")
        self.assertEqual(code, 1)
        self.assertIn("Cannot reach the window manager", stderr)
        self.assertNotIn("Traceback", stderr)


class TestRestoreFailsFast(unittest.TestCase):
    """A dead compositor must be detected before any window is touched."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = make_settings(Path(self.tmp.name))
        self.settings.paths.state_file.write_text(
            '{"workspaces": []}', encoding="utf-8"
        )
        # The test must never look for the developer's live compositor socket.
        env_patch = unittest.mock.patch.object(restore_mod, "apply_compositor_env")
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_no_window_is_restored_when_the_compositor_is_unreachable(self):
        with (
            unittest.mock.patch(
                "session_manager.restore.get_tree",
                side_effect=IpcError("cannot connect to /run/i3.sock: no such file"),
            ),
            unittest.mock.patch(
                "session_manager.restore._restore_session_locked"
            ) as locked,
            self.assertRaises(IpcError),
        ):
            restore_session(notify_user=False, settings=self.settings)
        locked.assert_not_called()

    def test_the_user_is_told_the_compositor_is_unreachable(self):
        with (
            unittest.mock.patch(
                "session_manager.restore.get_tree",
                side_effect=IpcError("cannot connect to /run/i3.sock: no such file"),
            ),
            unittest.mock.patch("session_manager.restore.notify") as notify,
            self.assertRaises(IpcError),
        ):
            restore_session(notify_user=True, settings=self.settings)
        notify.assert_called_once()
        self.assertIn("cannot reach the window manager", notify.call_args.args[0])


class TestHasSessionExitCodes(unittest.TestCase):
    """The login prompt reads only the exit code of `has-session`.

    These cases run the real `has_restorable_content` against real state
    files, so the command proves the prompt's contract end to end.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name) / "state"
        self.state_dir.mkdir()
        self.settings = make_settings(self.state_dir)
        self.state_file = self.settings.paths.state_file

    def _run(self, action="has-session"):
        stderr = io.StringIO()
        stdout = io.StringIO()
        code = 0
        with (
            unittest.mock.patch("sys.argv", ["session_manager", action]),
            unittest.mock.patch(
                "session_manager.config.Settings.from_environment",
                return_value=self.settings,
            ),
            unittest.mock.patch.object(restore_mod, "apply_compositor_env"),
            unittest.mock.patch.object(restore_mod, "notify"),
            redirect_stderr(stderr),
            redirect_stdout(stdout),
        ):
            try:
                main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, stdout.getvalue(), stderr.getvalue()

    def _write(self, payload):
        self.state_file.write_text(
            payload if isinstance(payload, str) else json.dumps(payload),
            encoding="utf-8",
        )

    def payload(self, workspaces=(), hidden=(), background=None, version=3):
        return {
            "version": version,
            "workspaces": list(workspaces),
            "hidden_scratchpad": list(hidden),
            "background_apps": background,
        }

    @contextmanager
    def _patch_state(self):
        """Keep the state file handling explicit at the call sites."""
        yield

    def test_missing_state_file_exits_one(self):
        with self._patch_state():
            code, stdout, _stderr = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")

    def test_empty_session_exits_one(self):
        """No workspace, no parked window, and no background app."""
        self._write(self.payload())
        with self._patch_state():
            code, _stdout, _stderr = self._run()
        self.assertEqual(code, 1)

    def test_empty_workspace_exits_zero(self):
        """A restore recreates the workspace, so the prompt still asks."""
        self._write(self.payload(workspaces=[make_workspace("1")]))
        with self._patch_state():
            code, _stdout, _stderr = self._run()
        self.assertEqual(code, 0)

    def test_legacy_empty_list_exits_one(self):
        self._write([])
        with self._patch_state():
            code, _stdout, _stderr = self._run()
        self.assertEqual(code, 1)

    def test_parked_drop_terminal_alone_exits_one(self):
        """The dropdown respawns from its keybind, so it is not content."""
        self._write(self.payload(hidden=[make_window("kitty_drop", name="drop_term")]))
        with self._patch_state():
            code, _stdout, _stderr = self._run()
        self.assertEqual(code, 1)

    def test_leftover_staging_workspace_exits_one(self):
        """A state file saved during an interrupted restore holds no content."""
        self._write(self.payload(workspaces=[make_workspace("_session_restore")]))
        with self._patch_state():
            code, _stdout, _stderr = self._run()
        self.assertEqual(code, 1)

    def test_saved_window_exits_zero(self):
        self._write(
            self.payload(workspaces=[make_workspace("1", nodes=[make_window("kitty")])])
        )
        with self._patch_state():
            code, _stdout, _stderr = self._run()
        self.assertEqual(code, 0)

    def test_parked_window_exits_zero(self):
        self._write(self.payload(hidden=[make_window("kitty")]))
        with self._patch_state():
            code, _stdout, _stderr = self._run()
        self.assertEqual(code, 0)

    def test_background_app_alone_exits_zero(self):
        self._write(self.payload(background=[{"app_id": "vesktop"}]))
        with self._patch_state():
            code, _stdout, _stderr = self._run()
        self.assertEqual(code, 0)

    def test_unreadable_state_file_exits_one_with_a_message(self):
        self._write("{ not valid json")
        with (
            self._patch_state(),
            self.assertLogs("session_manager", level="WARNING") as logs,
        ):
            code, _stdout, stderr = self._run()
        self.assertEqual(code, 1)
        self.assertIn("not restorable", "\n".join(logs.output))
        self.assertNotIn("Traceback", stderr)

    def test_a_file_that_is_not_utf8_exits_one(self):
        self.state_file.write_bytes(b'{"workspaces": [\xff]}')
        with (
            self._patch_state(),
            self.assertLogs("session_manager", level="WARNING") as logs,
        ):
            code, _stdout, stderr = self._run()
        self.assertEqual(code, 1)
        self.assertIn("not restorable", "\n".join(logs.output))
        self.assertNotIn("Traceback", stderr)

    def test_unsupported_version_exits_one(self):
        self._write(
            self.payload(
                workspaces=[make_workspace("1", nodes=[make_window("kitty")])],
                version=4,
            )
        )
        with (
            self._patch_state(),
            self.assertLogs("session_manager", level="WARNING") as logs,
        ):
            code, _stdout, _stderr = self._run()
        self.assertEqual(code, 1)
        self.assertIn("not restorable", "\n".join(logs.output))

    def test_diff_of_an_empty_session_exits_zero(self):
        self._write(self.payload())
        with (
            self._patch_state(),
            unittest.mock.patch.object(
                restore_mod,
                "get_tree",
                return_value={"nodes": [], "floating_nodes": []},
            ),
        ):
            code, stdout, _stderr = self._run("diff")
        self.assertEqual(code, 0)
        self.assertIn("Saved session is empty", stdout)

    def test_diff_of_a_parked_session_reports_the_scratchpad(self):
        self._write(self.payload(hidden=[make_window("kitty")]))
        with (
            self._patch_state(),
            unittest.mock.patch.object(
                restore_mod,
                "get_tree",
                return_value={"nodes": [], "floating_nodes": []},
            ),
        ):
            code, stdout, _stderr = self._run("diff")
        self.assertEqual(code, 0)
        self.assertIn("hidden scratchpad: 1 windows saved", stdout)


class TestArgumentWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = make_settings(self.tmp.name)

    def _run(self, argv):
        with (
            unittest.mock.patch("sys.argv", argv),
            unittest.mock.patch(
                "session_manager.config.Settings.from_environment",
                return_value=self.settings,
            ),
        ):
            main()

    def test_has_session_exits_zero_when_content_exists(self):
        with (
            unittest.mock.patch(
                "session_manager.restore.has_restorable_content", return_value=True
            ),
            self.assertRaises(SystemExit) as raised,
        ):
            self._run(["session_manager", "has-session"])
        self.assertEqual(raised.exception.code, 0)

    def test_has_session_exits_one_when_empty(self):
        with (
            unittest.mock.patch(
                "session_manager.restore.has_restorable_content", return_value=False
            ),
            self.assertRaises(SystemExit) as raised,
        ):
            self._run(["session_manager", "has-session"])
        self.assertEqual(raised.exception.code, 1)

    def test_restore_passes_the_workspace_filter(self):
        with unittest.mock.patch("session_manager.restore.restore_session") as restore:
            self._run(["session_manager", "restore", "--quiet", "--workspace", "3"])
        restore.assert_called_once_with(
            notify_user=False, workspace_filter="3", settings=self.settings
        )

    def test_save_quiet_disables_notifications(self):
        with unittest.mock.patch(
            "session_manager.save.save_session",
            return_value=save_mod.SaveStatus.SAVED,
        ) as save:
            self._run(["session_manager", "save", "--quiet"])
        save.assert_called_once_with(
            notify_user=False, force=False, settings=self.settings
        )

    def test_save_quiet_short_alias(self):
        with unittest.mock.patch(
            "session_manager.save.save_session",
            return_value=save_mod.SaveStatus.SAVED,
        ) as save:
            self._run(["session_manager", "save", "-q"])
        save.assert_called_once_with(
            notify_user=False, force=False, settings=self.settings
        )

    def test_save_force_is_passed_through(self):
        with unittest.mock.patch(
            "session_manager.save.save_session",
            return_value=save_mod.SaveStatus.SAVED,
        ) as save:
            self._run(["session_manager", "save", "--force"])
        save.assert_called_once_with(
            notify_user=True, force=True, settings=self.settings
        )

    def test_save_empty_skip_exits_three(self):
        with (
            unittest.mock.patch(
                "session_manager.save.save_session",
                return_value=save_mod.SaveStatus.EMPTY_SKIPPED,
            ),
            self.assertRaises(SystemExit) as raised,
        ):
            self._run(["session_manager", "save"])
        self.assertEqual(raised.exception.code, 3)

    def test_force_is_rejected_outside_save(self):
        for action in ("restore", "has-session", "diff"):
            with self.subTest(action=action):
                stderr = io.StringIO()
                with (
                    unittest.mock.patch(
                        "sys.argv", ["session_manager", action, "--force"]
                    ),
                    redirect_stderr(stderr),
                    self.assertRaises(SystemExit) as raised,
                ):
                    main()
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("--force is only valid with save", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
