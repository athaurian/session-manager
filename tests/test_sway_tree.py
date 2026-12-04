"""Tests for the save-side tree serialization (clean_tree)."""

import tempfile
import unittest
import unittest.mock
from pathlib import Path

import session_manager.apps.calibre as calibre_mod
import session_manager.apps.kitty as kitty_mod
import session_manager.apps.zathura as zathura_mod
import session_manager.sway_tree as st_mod
from tests.helpers import make_window


def tree_window(app_id, **extra):
    """A window as it appears in a Sway tree (type 'con')."""
    win = make_window(app_id)
    win["type"] = "con"
    win["floating_nodes"] = []
    win["nodes"] = []
    win.update(extra)
    return win


class FakeCache:
    def __init__(self, cwd="/home/user/proj", nvim_pid=None):
        self.cwd = cwd
        self.nvim_pid = nvim_pid

    def get_terminal_cwd(self, pid):
        return self.cwd

    def get_nvim_pid(self, pid):
        return self.nvim_pid

    def get_zellij_session(self, pid):
        return None

    def is_ssh_or_sudo(self, pid):
        return False, ""


class CleanTreeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patches = [
            unittest.mock.patch.object(
                kitty_mod,
                "get_nvim_snapshot_path",
                lambda cwd, pid, **_kw: Path(self.tmp.name) / f"snap_{pid}.vim",
            ),
            unittest.mock.patch.object(
                kitty_mod,
                "snacks_sidecar_path",
                lambda p: Path(str(p) + ".snacks"),
            ),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])


class TestCleanTreeWindows(CleanTreeTestCase):
    def test_kitty_without_nvim(self):
        node = tree_window("kitty", name="kitty", pid=10)
        result = st_mod.clean_tree(node, FakeCache(cwd="/home/user/proj"))
        self.assertEqual(result["type"], "window")
        self.assertEqual(result["app_id"], "kitty")
        self.assertEqual(result["nvim_type"], "none")
        self.assertEqual(result["cwd"], "/home/user/proj")
        self.assertEqual(result["name"], "kitty")

    def test_kitty_drop_classified_by_title(self):
        node = tree_window("kitty", name="drop_term", pid=10)
        result = st_mod.clean_tree(node, FakeCache())
        self.assertEqual(result["app_id"], "kitty_drop")

    def test_transient_kitty_terminals_skipped(self):
        for title in ("topgrade_term", "clipboard_term"):
            with self.subTest(title=title):
                node = tree_window("kitty", name=title, pid=10)
                self.assertIsNone(st_mod.clean_tree(node, FakeCache()))

    def test_kitty_dashboard_nvim(self):
        with unittest.mock.patch.object(
            kitty_mod,
            "get_terminal_nvim_state",
            return_value=(77, {"buffers": [], "windows": []}),
        ):
            node = tree_window("kitty", name="kitty", pid=10)
            result = st_mod.clean_tree(
                node, FakeCache(cwd="/home/user/proj", nvim_pid=77)
            )
        self.assertEqual(result["nvim_type"], "dashboard")

    def test_kitty_session_nvim(self):
        snap = Path(self.tmp.name) / "snap_77.vim"
        snap.write_text("vim session", encoding="utf-8")
        with (
            unittest.mock.patch.object(
                kitty_mod,
                "get_terminal_nvim_state",
                return_value=(77, {"buffers": [{"name": "/x", "buftype": ""}]}),
            ),
            unittest.mock.patch.object(
                kitty_mod, "create_manager_snapshot", return_value=(True, None)
            ),
        ):
            node = tree_window("kitty", name="kitty", pid=10)
            result = st_mod.clean_tree(
                node, FakeCache(cwd="/home/user/proj", nvim_pid=77)
            )
        self.assertEqual(result["nvim_type"], "session")
        self.assertTrue(result["nvim_snapshot"].endswith("snap_77.vim"))
        self.assertNotIn("nvim_snacks_sidecar", result)

    def test_zathura_window(self):
        with unittest.mock.patch.object(
            zathura_mod, "get_zathura_info", return_value=("/docs/x.pdf", 3)
        ):
            node = tree_window("org.pwmt.zathura", pid=10)
            result = st_mod.clean_tree(node, FakeCache())
        self.assertEqual(result["document_path"], "/docs/x.pdf")
        self.assertEqual(result["page_number"], 3)

    def test_calibre_viewer_window(self):
        with (
            unittest.mock.patch.object(
                calibre_mod,
                "calibre_title_from_window",
                return_value=("My Book", "EPUB"),
            ),
            unittest.mock.patch.object(
                calibre_mod,
                "get_ebook_viewer_document",
                return_value="/books/my.epub",
            ),
        ):
            node = tree_window(
                "calibre-ebook-viewer", name="My Book [EPUB] — E-book viewer"
            )
            result = st_mod.clean_tree(node, FakeCache())
        self.assertEqual(result["document_path"], "/books/my.epub")
        self.assertEqual(result["calibre_format"], "EPUB")

    def test_capture_failure_keeps_the_window(self):
        from session_manager.apps.handlers import AppHandler

        def fail(_source, _pid, _cache, _settings=None):
            raise OSError("nvim disappeared")

        handler = AppHandler(capture=fail)
        with unittest.mock.patch.object(st_mod, "handler_for", return_value=handler):
            result = st_mod.clean_tree(
                tree_window("vesktop", name="Discord"), FakeCache()
            )
        self.assertEqual(result["type"], "window")
        self.assertEqual(result["app_id"], "vesktop")
        self.assertNotIn("cwd", result)

    def test_generic_window_passthrough(self):
        node = tree_window("vesktop", name="Discord", fullscreen_mode=1, marks=["m1"])
        result = st_mod.clean_tree(node, FakeCache())
        self.assertEqual(result["app_id"], "vesktop")
        self.assertEqual(result["fullscreen_mode"], 1)
        self.assertEqual(result["marks"], ["m1"])
        self.assertEqual(result["rect"]["width"], 800)
        self.assertNotIn("cwd", result)


class TestCleanTreeStructure(CleanTreeTestCase):
    def test_empty_con_returns_none(self):
        self.assertIsNone(
            st_mod.clean_tree(
                {"type": "con", "nodes": [], "floating_nodes": []}, FakeCache()
            )
        )

    def test_workspace_keeps_children_and_layout(self):
        win = tree_window("kitty", name="kitty", pid=10)
        ws = {
            "type": "workspace",
            "layout": "tabbed",
            "nodes": [win],
            "floating_nodes": [],
        }
        result = st_mod.clean_tree(ws, FakeCache())
        self.assertEqual(result["type"], "workspace")
        self.assertEqual(result["layout"], "tabbed")
        self.assertEqual(len(result["nodes"]), 1)
        self.assertNotIn("name", result)  # save.py adds the name afterwards

    def test_workspace_filters_empty_children(self):
        ws = {
            "type": "workspace",
            "layout": "splith",
            "nodes": [
                {"type": "con", "nodes": [], "floating_nodes": []},
                tree_window("kitty", name="kitty", pid=10),
            ],
            "floating_nodes": [],
        }
        result = st_mod.clean_tree(ws, FakeCache())
        self.assertEqual(len(result["nodes"]), 1)

    def test_scratchpad_state_preserved(self):
        node = tree_window("kitty", name="kitty", pid=10, scratchpad_state="shown")
        result = st_mod.clean_tree(node, FakeCache())
        self.assertEqual(result["scratchpad_state"], "shown")

    def test_hidden_floating_group_keeps_layout_and_children(self):
        group = {
            "type": "floating_con",
            "layout": "tabbed",
            "nodes": [
                tree_window("vesktop", name="one"),
                tree_window("vesktop", name="two"),
            ],
            "floating_nodes": [],
        }
        result = st_mod.clean_hidden_floating(group, FakeCache())
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["type"], "con")
        self.assertEqual(result[0]["layout"], "tabbed")
        self.assertEqual(len(result[0]["nodes"]), 2)
        self.assertEqual(
            [node["type"] for node in result[0]["nodes"]],
            ["window", "window"],
        )

    def test_hidden_single_floating_window_stays_a_window(self):
        node = tree_window("vesktop", name="one")
        group = {
            "type": "floating_con",
            "layout": "splith",
            "nodes": [node],
            "floating_nodes": [],
        }
        result = st_mod.clean_hidden_floating(group, FakeCache())
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["type"], "window")

    def test_hidden_single_tab_group_keeps_its_container(self):
        """A wrapper with a window identity is still a one-tab group."""
        group = {
            "type": "floating_con",
            "layout": "tabbed",
            "app_id": "vesktop",
            "pid": 10,
            "name": "one tab",
            "nodes": [tree_window("vesktop", name="one", pid=10)],
            "floating_nodes": [],
        }
        result = st_mod.clean_hidden_floating(group, FakeCache())
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["type"], "con")
        self.assertEqual(result[0]["layout"], "tabbed")
        self.assertEqual(len(result[0]["nodes"]), 1)


if __name__ == "__main__":
    unittest.main()
