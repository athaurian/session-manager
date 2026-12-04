"""Tests for the save orchestration: focused-workspace capture and the
end-to-end save payload assembly (hermetic)."""

import json
import os
import tempfile
import unittest
import unittest.mock
from contextlib import contextmanager, nullcontext
from pathlib import Path

import session_manager.save as save_mod
from session_manager.ipc import IpcError
from session_manager.model import CURRENT_VERSION
from tests.helpers import make_con, make_settings, make_window, make_workspace


def make_output(nodes):
    return {"type": "output", "nodes": nodes}


class TestFocusedWorkspaceName(unittest.TestCase):
    def _tree(self, ws_nodes):
        return {"nodes": [make_output(ws_nodes)]}

    def test_finds_focused_via_leaf_ancestor(self):
        """Sway marks only the focused LEAF container. The workspace name
        must come from the ancestor walk."""
        ws3 = make_workspace("3", nodes=[make_window("kitty")])
        ws3["nodes"][0]["focused"] = True
        tree = self._tree([make_workspace("1"), ws3])
        self.assertEqual(save_mod._focused_workspace_name(tree), "3")

    def test_focused_workspace_itself(self):
        ws = make_workspace("2", nodes=[], floating=[])
        ws["focused"] = True
        self.assertEqual(save_mod._focused_workspace_name(self._tree([ws])), "2")

    def test_focused_window_in_scratchpad_ignored(self):
        scratch = make_workspace("__i3_scratch", nodes=[], floating=[])
        win = make_window("kitty")
        win["focused"] = True
        scratch["floating_nodes"] = [win]
        tree = self._tree([make_workspace("1"), scratch])
        self.assertIsNone(save_mod._focused_workspace_name(tree))

    def test_focused_restore_staging_workspace_ignored(self):
        staging = make_workspace("_session_restore", nodes=[make_window("kitty")])
        staging["focused"] = True
        self.assertIsNone(save_mod._focused_workspace_name(self._tree([staging])))

    def test_nothing_focused(self):
        tree = self._tree([make_workspace("1")])
        self.assertIsNone(save_mod._focused_workspace_name(tree))


class TestSaveSession(unittest.TestCase):
    _DEFAULT = object()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        self.settings = make_settings(tmp)
        self.state_file = self.settings.paths.state_file
        self.state_dir = self.settings.paths.state_dir
        self.nvim_dir = self.settings.paths.nvim_session_dir
        self.tree = {
            "nodes": [
                make_output(
                    [
                        make_workspace(
                            "1",
                            nodes=[make_window("kitty", name="kitty", pid=10)],
                            floating=[],
                        )
                    ]
                )
            ]
        }
        self.tree["nodes"][0]["nodes"][0]["focused"] = True

        self.patches = [
            unittest.mock.patch.object(save_mod, "get_tree", lambda: self.tree),
            unittest.mock.patch.object(
                save_mod, "operation_lock", lambda _paths: nullcontext()
            ),
            unittest.mock.patch.object(
                save_mod, "detect_background_apps", return_value=[]
            ),
            unittest.mock.patch.object(save_mod, "notify"),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def _fake_snapshot(self):
        cache = unittest.mock.Mock()
        cache.get_terminal_cwd.return_value = "/home/user/proj"
        cache.get_nvim_pid.return_value = None
        return cache

    def _save(self, *, force=False, settings=_DEFAULT):
        with (
            unittest.mock.patch.object(save_mod, "ProcCache") as pc_cls,
            unittest.mock.patch.object(
                save_mod,
                "clean_tree",
                side_effect=lambda node, _cache, _settings=None: dict(node),
            ),
            unittest.mock.patch.object(
                save_mod,
                "clean_hidden_floating",
                side_effect=lambda node, _cache, _settings=None: [dict(node)],
            ),
        ):
            pc_cls.snapshot.return_value = self._fake_snapshot()
            resolved = self.settings if settings is self._DEFAULT else settings
            return save_mod.save_session(
                notify_user=False, force=force, settings=resolved
            )

    def _backup(self, suffix):
        return self.state_file.with_name(f"{self.state_file.name}.{suffix}")

    def _state_dir_entries(self):
        return {
            str(path.relative_to(self.state_dir)) for path in self.state_dir.rglob("*")
        }

    def _populated_payload(self):
        return {
            "version": CURRENT_VERSION,
            "workspaces": [make_workspace("1", nodes=[make_window("kitty", pid=10)])],
            "hidden_scratchpad": [],
            "background_apps": [],
        }

    def test_saves_payload_with_focused_workspace(self):
        cleaned = {
            "type": "workspace",
            "layout": "splith",
            "nodes": [make_window("kitty", name="kitty", pid=10)],
            "floating_nodes": [],
        }
        with (
            unittest.mock.patch.object(save_mod, "ProcCache") as pc_cls,
            unittest.mock.patch.object(
                save_mod, "clean_tree", lambda node, cache, settings=None: dict(cleaned)
            ),
        ):
            pc_cls.snapshot.return_value = self._fake_snapshot()
            save_mod.save_session(notify_user=False, settings=self.settings)

        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], CURRENT_VERSION)
        self.assertEqual(payload["focused_workspace"], "1")
        self.assertEqual(len(payload["workspaces"]), 1)
        self.assertEqual(payload["workspaces"][0]["name"], "1")
        self.assertEqual(len(payload["hidden_scratchpad"]), 0)
        self.assertIsInstance(payload["background_apps"], list)
        self.assertEqual(
            self._state_dir_entries(),
            {"sway_session.json", "nvim", "nvim/manager", "nvim/sessions"},
        )

    def test_background_apps_are_only_in_the_state_file(self):
        """The state file is the only place a save writes app state."""
        sample = [{"app_id": "vesktop"}]
        with unittest.mock.patch.object(
            save_mod, "detect_background_apps", return_value=sample
        ):
            self._save()
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["background_apps"], sample)
        self.assertEqual(
            self._state_dir_entries(),
            {"sway_session.json", "nvim", "nvim/manager", "nvim/sessions"},
        )
        self.assertEqual(
            {path.name for path in self.state_file.parent.iterdir() if path.is_file()},
            {self.state_file.name},
        )

    def test_no_focused_workspace_when_none(self):
        del self.tree["nodes"][0]["nodes"][0]["focused"]
        with unittest.mock.patch.object(save_mod, "ProcCache") as pc_cls:
            pc_cls.snapshot.return_value = self._fake_snapshot()
            save_mod.save_session(notify_user=False, settings=self.settings)
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertIsNone(payload["focused_workspace"])

    def test_fsync_dir_reports_a_failed_sync(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            unittest.mock.patch.object(
                save_mod.os, "fsync", side_effect=OSError("I/O error")
            ),
            self.assertRaises(OSError),
        ):
            save_mod._fsync_dir(Path(tmp))

    def test_atomic_copy_leaves_the_destination_intact_after_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            destination = Path(tmp) / "destination"
            source.write_text("new", encoding="utf-8")
            destination.write_text("old", encoding="utf-8")
            with (
                unittest.mock.patch.object(
                    save_mod.shutil, "copy2", side_effect=OSError("busy")
                ),
                self.assertRaises(OSError),
            ):
                save_mod._copy_atomic(source, destination)
            self.assertEqual(destination.read_text(encoding="utf-8"), "old")
            self.assertEqual(
                {path.name for path in Path(tmp).iterdir()},
                {"destination", "source"},
            )

    def test_hidden_scratchpad_windows_are_saved(self):
        scratch = make_workspace(
            "__i3_scratch",
            nodes=[make_window("kitty")],
            floating=[make_window("kitty")],
        )
        self.tree["nodes"][0]["nodes"].append(scratch)
        self._save()
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(len(payload["hidden_scratchpad"]), 2)

    def test_hidden_scratchpad_group_is_saved_as_a_container(self):
        group = make_con(
            layout="tabbed",
            nodes=[make_window("kitty", pid=11), make_window("kitty", pid=12)],
        )
        scratch = make_workspace("__i3_scratch", nodes=[group])
        self.tree["nodes"][0]["nodes"].append(scratch)
        self._save()
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(len(payload["hidden_scratchpad"]), 1)
        saved_group = payload["hidden_scratchpad"][0]
        self.assertEqual(saved_group["type"], "con")
        self.assertEqual(saved_group["layout"], "tabbed")
        self.assertEqual(len(saved_group["nodes"]), 2)

    def test_workspace_output_is_saved(self):
        self.tree = {
            "nodes": [
                {
                    "type": "output",
                    "name": "DP-2",
                    "active": True,
                    "nodes": [
                        make_workspace(
                            "1",
                            nodes=[make_window("kitty", name="kitty", pid=10)],
                        )
                    ],
                }
            ]
        }
        self._save()
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["workspaces"][0]["output"], "DP-2")

    def test_save_waits_for_the_helium_session_file(self):
        self.tree["nodes"][0]["nodes"][0]["nodes"] = [
            make_window("helium", name="tab", pid=10)
        ]

        def fake_wait(config_dir, *, reference):
            self.assertFalse(self.state_file.exists())
            self.assertEqual(config_dir, self.settings.paths.helium_config_dir)
            return True

        with unittest.mock.patch.object(
            save_mod, "wait_for_helium_session_flush", side_effect=fake_wait
        ) as wait:
            saved = self._save()
        self.assertEqual(saved, save_mod.SaveStatus.SAVED)
        wait.assert_called_once()
        self.assertTrue(self.state_file.exists())

    def test_a_helium_flush_timeout_still_saves_the_session(self):
        self.tree["nodes"][0]["nodes"][0]["nodes"] = [
            make_window("helium", name="tab", pid=10)
        ]
        with (
            unittest.mock.patch.object(
                save_mod, "wait_for_helium_session_flush", return_value=False
            ),
            self.assertLogs("session_manager", level="WARNING") as logs,
        ):
            saved = self._save()
        self.assertEqual(saved, save_mod.SaveStatus.SAVED)
        self.assertTrue(
            any("Helium session files did not flush" in line for line in logs.output),
            logs.output,
        )
        self.assertTrue(self.state_file.exists())

    def test_no_helium_window_does_not_wait(self):
        with unittest.mock.patch.object(
            save_mod, "wait_for_helium_session_flush"
        ) as wait:
            self._save()
        wait.assert_not_called()

    def test_a_hidden_scratchpad_helium_window_waits(self):
        scratch = make_workspace(
            "__i3_scratch",
            nodes=[make_window("helium", name="hidden tab", pid=10)],
        )
        self.tree["nodes"][0]["nodes"].append(scratch)
        with unittest.mock.patch.object(
            save_mod, "wait_for_helium_session_flush", return_value=True
        ) as wait:
            saved = self._save()
        self.assertEqual(saved, save_mod.SaveStatus.SAVED)
        wait.assert_called_once()

    def test_a_stopped_helium_browser_does_not_wait(self):
        self.tree["nodes"][0]["nodes"][0]["nodes"] = [
            make_window("helium", name="tab", pid=10)
        ]
        cache = self._fake_snapshot()
        cache.process_named_running.return_value = False
        with (
            unittest.mock.patch.object(self, "_fake_snapshot", return_value=cache),
            unittest.mock.patch.object(
                save_mod, "wait_for_helium_session_flush"
            ) as wait,
        ):
            self._save()
        wait.assert_not_called()

    def test_the_helium_flush_reference_is_taken_inside_the_lock(self):
        self.tree["nodes"][0]["nodes"][0]["nodes"] = [
            make_window("helium", name="tab", pid=10)
        ]
        events: list[object] = []

        @contextmanager
        def lock(_paths):
            events.append("lock")
            yield
            events.append("unlock")

        def clock():
            events.append("time")
            return 1234.5

        def tree():
            events.append("tree")
            return self.tree

        def wait(config_dir, *, reference):
            self.assertEqual(config_dir, self.settings.paths.helium_config_dir)
            events.append(("wait", reference))
            return True

        with (
            unittest.mock.patch.object(save_mod, "operation_lock", lock),
            unittest.mock.patch.object(save_mod.time, "time", clock),
            unittest.mock.patch.object(save_mod, "get_tree", tree),
            unittest.mock.patch.object(
                save_mod, "wait_for_helium_session_flush", side_effect=wait
            ) as called,
        ):
            self._save()

        self.assertEqual(events[0], "lock")
        time_index = events.index("time")
        self.assertEqual(events[time_index + 1], "tree")
        self.assertLess(time_index, events.index(("wait", 1234.5)))
        self.assertLess(events.index("tree"), events.index(("wait", 1234.5)))
        called.assert_called_once()
        self.assertEqual(called.call_args.kwargs["reference"], 1234.5)

    def test_restore_staging_workspace_is_not_saved(self):
        staging = make_workspace("_session_restore", nodes=[make_window("calibre-gui")])
        self.tree["nodes"][0]["nodes"].append(staging)
        self._save()
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        names = [workspace["name"] for workspace in payload["workspaces"]]
        self.assertEqual(names, ["1"])

    def test_an_empty_save_is_refused_and_keeps_the_old_state(self):
        existing = json.dumps(self._populated_payload(), indent=2)
        self.state_file.write_text(existing, encoding="utf-8")
        self._backup("1").write_text("previous", encoding="utf-8")
        self.tree = {"nodes": []}
        with self.assertLogs("session_manager", level="WARNING") as logs:
            saved = self._save()
        self.assertEqual(saved, save_mod.SaveStatus.EMPTY_SKIPPED)
        self.assertIn("Refusing", "\n".join(logs.output))
        self.assertEqual(self.state_file.read_text(encoding="utf-8"), existing)
        self.assertEqual(self._backup("1").read_text(encoding="utf-8"), "previous")
        self.assertFalse(self._backup("2").exists())
        self.assertEqual(
            list(self.state_file.parent.glob(f".{self.state_file.name}.tmp*")),
            [],
        )

    def test_force_writes_an_empty_session_over_the_old_state(self):
        existing = json.dumps(self._populated_payload(), indent=2)
        self.state_file.write_text(existing, encoding="utf-8")
        self._backup("1").write_text("previous", encoding="utf-8")
        self.tree = {"nodes": []}
        self.assertEqual(self._save(force=True), save_mod.SaveStatus.SAVED)
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["workspaces"], [])
        self.assertEqual(self._backup("1").read_text(encoding="utf-8"), existing)
        self.assertEqual(self._backup("2").read_text(encoding="utf-8"), "previous")

    def test_an_empty_existing_state_does_not_block_an_empty_save(self):
        empty = {
            "version": CURRENT_VERSION,
            "workspaces": [],
            "hidden_scratchpad": [],
            "background_apps": [],
        }
        self.state_file.write_text(json.dumps(empty), encoding="utf-8")
        self.tree = {"nodes": []}
        self.assertEqual(self._save(), save_mod.SaveStatus.SAVED)
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["workspaces"], [])

    def test_previous_saves_are_rotated(self):
        self.state_file.write_text("current", encoding="utf-8")
        for suffix, content in (("1", "one"), ("2", "two"), ("3", "three")):
            self._backup(suffix).write_text(content, encoding="utf-8")
        self._save()
        self.assertEqual(self._backup("1").read_text(encoding="utf-8"), "current")
        self.assertEqual(self._backup("2").read_text(encoding="utf-8"), "one")
        self.assertEqual(self._backup("3").read_text(encoding="utf-8"), "two")

    def test_rotation_failure_does_not_block_the_save(self):
        self.state_file.write_text("current", encoding="utf-8")
        self._backup("1").write_text("previous", encoding="utf-8")
        with unittest.mock.patch.object(
            save_mod.shutil, "copy2", side_effect=OSError("busy")
        ):
            saved = self._save()
        self.assertEqual(saved, save_mod.SaveStatus.SAVED)
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], CURRENT_VERSION)
        # The rotation moved the old backup along before it failed, so no
        # saved session was lost.
        self.assertEqual(self._backup("2").read_text(encoding="utf-8"), "previous")
        self.assertFalse(self._backup("1").exists())

    def test_failed_write_leaves_the_previous_state_in_place(self):
        self.state_file.write_text("current", encoding="utf-8")
        with unittest.mock.patch.object(
            save_mod.os, "replace", side_effect=OSError("disk full")
        ):
            saved = self._save()
        self.assertEqual(saved, save_mod.SaveStatus.FAILED)
        self.assertEqual(self.state_file.read_text(encoding="utf-8"), "current")

    def test_save_follows_xdg_state_home_after_import(self):
        """The command must read the environment when it starts."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "XDG_STATE_HOME": tmp,
                "SESSION_MANAGER_BACKEND": "sway",
            }
            with unittest.mock.patch.dict(os.environ, env):
                saved = self._save(settings=None)
            state_file = Path(tmp) / "sway_session.json"
            self.assertEqual(saved, save_mod.SaveStatus.SAVED)
            self.assertTrue(state_file.exists())

    def test_settings_pin_the_state_file_to_the_backend(self):
        settings = make_settings(self.tmp.name, backend="i3")
        self.assertEqual(self._save(settings=settings), save_mod.SaveStatus.SAVED)
        self.assertTrue(settings.paths.state_file.exists())
        self.assertFalse(self.state_file.exists())


class TestUnreachableCompositor(unittest.TestCase):
    """A dead IPC socket must not produce a traceback."""

    def test_save_reports_the_failure_instead_of_raising(self):
        def dead_tree():
            raise IpcError("cannot connect to /run/i3.sock: no such file")

        with tempfile.TemporaryDirectory() as tmp:
            settings = make_settings(tmp)
            with (
                unittest.mock.patch.object(save_mod, "get_tree", dead_tree),
                unittest.mock.patch.object(
                    save_mod, "operation_lock", lambda _paths: nullcontext()
                ),
                unittest.mock.patch.object(save_mod, "notify") as notify,
            ):
                # No exception escapes: the caller gets a message instead.
                save_mod.save_session(notify_user=True, settings=settings)
            notify.assert_called_once()
            self.assertIn("cannot reach the window manager", notify.call_args.args[0])

    def test_save_writes_no_state_file(self):
        def dead_tree():
            raise IpcError("cannot connect to /run/i3.sock: no such file")

        with tempfile.TemporaryDirectory() as tmp:
            settings = make_settings(tmp)
            state_file = settings.paths.state_file
            with (
                unittest.mock.patch.object(save_mod, "get_tree", dead_tree),
                unittest.mock.patch.object(
                    save_mod, "operation_lock", lambda _paths: nullcontext()
                ),
                unittest.mock.patch.object(save_mod, "notify"),
            ):
                save_mod.save_session(notify_user=False, settings=settings)
            self.assertFalse(state_file.exists())


if __name__ == "__main__":
    unittest.main()
