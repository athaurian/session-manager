"""Tests for the helium group restore logic: guard semantics and the
event-driven title assignment loop.
"""

import tempfile
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

import session_manager.apps.helium as helium_mod
from session_manager.state import RestoreContext
from tests.helpers import make_window


class TestHeliumSessionFlush(unittest.TestCase):
    """The save wait uses a session-file mtime and a bounded deadline."""

    def _fake_clock(self):
        clock = [0.0]
        fake = SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda interval: clock.__setitem__(0, clock[0] + interval),
        )
        return clock, fake

    def test_a_new_session_file_ends_the_wait(self):
        clock, fake = self._fake_clock()
        with (
            unittest.mock.patch.object(helium_mod, "time", fake),
            unittest.mock.patch.object(
                helium_mod,
                "newest_helium_session_mtime",
                side_effect=[99.0, 100.0],
            ),
        ):
            result = helium_mod.wait_for_helium_session_flush(
                Path("/nonexistent"),
                reference=100.0,
                timeout=1.0,
                poll_interval=0.05,
            )
        self.assertTrue(result)
        self.assertEqual(clock[0], 0.05)

    def test_the_wait_stops_at_the_deadline(self):
        clock, fake = self._fake_clock()
        with (
            unittest.mock.patch.object(helium_mod, "time", fake),
            unittest.mock.patch.object(
                helium_mod, "newest_helium_session_mtime", return_value=99.0
            ),
        ):
            result = helium_mod.wait_for_helium_session_flush(
                Path("/nonexistent"),
                reference=100.0,
                timeout=0.2,
                poll_interval=0.05,
            )
        self.assertFalse(result)
        self.assertEqual(clock[0], 0.2)

    def test_session_files_are_found_in_both_profile_shapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "Default"
            sessions = profile / "Sessions"
            sessions.mkdir(parents=True)
            (sessions / "Session_1").write_text("", encoding="utf-8")
            (profile / "Current Session").write_text("", encoding="utf-8")
            names = {path.name for path in helium_mod.helium_session_files(Path(tmp))}
        self.assertEqual(names, {"Session_1", "Current Session"})


class FakePopen:
    pid = 4242
    on_launch = None

    def __init__(self, *args, **kwargs):
        self.args = args
        FakePopen.instances.append(self)
        if FakePopen.on_launch is not None:
            FakePopen.on_launch()

    def poll(self):
        return None


class ScriptedWatcher:
    """WindowEventWatcher stand-in returning scripted events.

    When an empty poll is given a fake clock, the clock advances by the
    timeout so a deadline test does not wait in real time.
    """

    def __init__(self, events, clock=None):
        self.events = list(events)
        self.clock = clock

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, timeout):
        if self.events:
            return self.events.pop(0)
        if self.clock is not None:
            self.clock[0] += timeout
        return None


def ev(change, cid, app_id="helium", name=""):
    return SimpleNamespace(
        change=change,
        container={"id": cid, "app_id": app_id, "name": name, "type": "con"},
    )


def helium_node(cid, name):
    return {
        "id": cid,
        "type": "con",
        "app_id": "helium",
        "name": name,
    }


class HeliumTestCase(unittest.TestCase):
    def setUp(self):
        self.tree_windows: list[dict] = []
        FakePopen.instances = []
        FakePopen.on_launch = None
        self.watcher_events: list = []
        self.patches = [
            unittest.mock.patch.object(helium_mod, "get_tree", self._fake_get_tree),
            unittest.mock.patch.object(
                helium_mod, "WindowEventWatcher", self._fake_watcher_cls
            ),
            unittest.mock.patch.object(helium_mod.subprocess, "Popen", FakePopen),
            unittest.mock.patch.object(helium_mod, "_suppress_helium_crash_prompt"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        FakePopen.on_launch = None
        for p in self.patches:
            p.stop()

    def _fake_get_tree(self):
        return {"nodes": [{"type": "output", "nodes": self.tree_windows}]}

    def _fake_watcher_cls(self, sock_path=None):
        return ScriptedWatcher(self.watcher_events)

    def run_group(self, saved_nodes):
        ctx = RestoreContext()
        for node in saved_nodes:
            ctx.helium_saved_nodes.append(node)
            ctx.helium_saved_index[id(node)] = len(ctx.helium_saved_index)
            ctx.helium_restored_ids.append(None)
        return ctx, helium_mod.restore_helium_group(ctx)


class TestHeliumGuard(HeliumTestCase):
    def test_starts_and_launches_with_saved_nodes(self):
        self.watcher_events = [ev("new", 71, name="tab a")]
        ctx, _ = self.run_group([make_window("helium", name="tab a")])
        self.assertTrue(ctx.helium_restore_started)
        self.assertEqual(len(FakePopen.instances), 1)

    def test_sets_started_without_saved_nodes(self):
        ctx = RestoreContext()
        helium_mod.restore_helium_group(ctx)
        self.assertTrue(ctx.helium_restore_started)
        self.assertEqual(len(FakePopen.instances), 0)

    def test_second_call_is_noop(self):
        self.watcher_events = [ev("new", 72, name="tab a")]
        ctx, _ = self.run_group([make_window("helium", name="tab a")])
        launches = len(FakePopen.instances)
        helium_mod.restore_helium_group(ctx)
        self.assertEqual(len(FakePopen.instances), launches)


class TestHeliumAssignment(HeliumTestCase):
    def _populate_on_launch(self, windows):
        """Populate the fake tree only when the browser process launches."""
        FakePopen.on_launch = lambda: self.tree_windows.extend(windows)

    def test_exact_title_match_from_events(self):
        saved = [
            make_window("helium", name="Tab A"),
            make_window("helium", name="Tab B"),
        ]
        self.watcher_events = [
            ev("new", 11, name=""),
            ev("new", 12, name=""),
            ev("title", 11, name="Tab A"),
            ev("title", 12, name="Tab B"),
        ]
        self._populate_on_launch([helium_node(11, ""), helium_node(12, "")])

        ctx, _ = self.run_group(saved)
        self.assertEqual(ctx.helium_restored_ids, [11, 12])

    def test_event_driven_matching_without_sleep(self):
        saved = [make_window("helium", name=f"Tab {i}") for i in range(3)]
        self._populate_on_launch([helium_node(cid, "") for cid in (21, 22, 23)])
        self.watcher_events = [
            ev("new", 21, name=""),
            ev("new", 22, name=""),
            ev("new", 23, name=""),
            ev("title", 21, name="Tab 0"),
            ev("title", 22, name="Tab 1"),
            ev("title", 23, name="Tab 2"),
        ]

        ctx, _ = self.run_group(saved)
        self.assertEqual(sorted(ctx.helium_restored_ids), [21, 22, 23])

    def test_tree_scan_fallback_matches_titles(self):
        """If title events are missed, the periodic tree scan still assigns."""
        saved = [
            make_window("helium", name="Tab A"),
            make_window("helium", name="Tab B"),
        ]
        # Only the first window reports a title event; the second is never
        # announced, so its title comes from the periodic tree scan.
        self.watcher_events = [ev("new", 11, name="Tab A")]
        # The live tree lists both windows in the opposite order, so a
        # positional assignment would swap them.
        self._populate_on_launch([helium_node(12, "Tab B"), helium_node(11, "Tab A")])

        profile = helium_mod.APP_PROFILES["helium"]
        # The scan fires 0.25 s after the launch; a deadline just past it
        # lets the scan run while the test stays fast.
        with unittest.mock.patch.dict(profile, {"timeout": 0.3}):
            ctx, _ = self.run_group(saved)
        self.assertEqual(ctx.helium_restored_ids, [11, 12])

    def test_close_event_drops_unassigned_window(self):
        saved = [make_window("helium", name="Tab A")]
        self.watcher_events = [
            ev("new", 41, name=""),
            ev("close", 41, name=""),
        ]

        ctx, _ = self.run_group(saved)
        self.assertIsNone(ctx.helium_restored_ids[0])

    def test_fallback_positional_assignment_after_deadline(self):
        """Unmatched titles degrade to positional assignment at deadline."""
        saved = [make_window("helium", name="Wanted Title")]
        self.watcher_events = [ev("new", 51, name="Something Else")]
        self._populate_on_launch([helium_node(51, "Something Else")])

        profile = helium_mod.APP_PROFILES["helium"]
        with unittest.mock.patch.dict(profile, {"timeout": 0.05}):
            ctx, _ = self.run_group(saved)
        self.assertEqual(ctx.helium_restored_ids, [51])


class TestHeliumFallbackLaunch(HeliumTestCase):
    """The --new-window fallback waits for a window, not for a fixed delay."""

    def setUp(self):
        super().setUp()
        self.clock = [0.0]
        fake_time = SimpleNamespace(
            monotonic=lambda: self.clock[0],
            sleep=unittest.mock.Mock(side_effect=AssertionError("fixed sleep")),
        )
        patch = unittest.mock.patch.object(helium_mod, "time", fake_time)
        patch.start()
        self.addCleanup(patch.stop)

    def _fake_watcher_cls(self, sock_path=None):
        return ScriptedWatcher(self.watcher_events, clock=self.clock)

    def test_wait_ends_when_the_new_window_appears(self):
        saved = [make_window("helium", name="Tab A")]

        def on_launch():
            args = FakePopen.instances[-1].args[0]
            if "--new-window" in args:
                self.tree_windows.append(helium_node(71, "Tab A"))
                self.watcher_events.append(ev("new", 71, name="Tab A"))

        FakePopen.on_launch = on_launch
        profile = helium_mod.APP_PROFILES["helium"]
        with unittest.mock.patch.dict(profile, {"timeout": 0.05}):
            ctx, _ = self.run_group(saved)

        commands = [inst.args[0] for inst in FakePopen.instances]
        self.assertEqual(
            commands[-1], ["helium-browser", "--new-window", "about:blank"]
        )
        self.assertEqual(ctx.helium_restored_ids, [71])

    def test_a_tree_only_window_is_used_from_the_returned_id(self):
        saved = [make_window("helium", name="Tab A")]

        def on_launch():
            args = FakePopen.instances[-1].args[0]
            if "--new-window" in args:
                self.tree_windows.append(helium_node(72, "Tab A"))

        FakePopen.on_launch = on_launch
        profile = helium_mod.APP_PROFILES["helium"]
        with unittest.mock.patch.dict(profile, {"timeout": 0.05}):
            ctx, _ = self.run_group(saved)

        self.assertEqual(ctx.helium_restored_ids, [72])

    def test_wait_ends_at_the_deadline_without_a_window(self):
        saved = [make_window("helium", name="Tab A")]
        profile = helium_mod.APP_PROFILES["helium"]
        with unittest.mock.patch.dict(profile, {"timeout": 0.05}):
            ctx, _ = self.run_group(saved)

        self.assertGreaterEqual(self.clock[0], 0.05)
        self.assertIsNone(ctx.helium_restored_ids[0])
        self.assertEqual(len(FakePopen.instances), 2)


class TestHeliumWaitForNewWindow(unittest.TestCase):
    def test_stops_when_the_launch_process_exits(self):
        clock = [0.0]
        fake_time = SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda interval: clock.__setitem__(0, clock[0] + interval),
        )
        polls = {"count": 0}

        def poll():
            polls["count"] += 1
            return 1

        proc = SimpleNamespace(poll=poll)
        with (
            unittest.mock.patch.object(helium_mod, "time", fake_time),
            unittest.mock.patch.object(
                helium_mod, "_live_new_helium_windows", return_value={}
            ),
        ):
            window_id = helium_mod._wait_for_new_window(
                ScriptedWatcher([]), set(), set(), 30.0, proc=proc
            )

        self.assertIsNone(window_id)
        self.assertGreaterEqual(polls["count"], 1)
        self.assertEqual(clock[0], 0.0)


class TestHeliumEarlyReuse(HeliumTestCase):
    def test_reuses_existing_windows_without_launch(self):
        saved = [
            make_window("helium", name="Tab A"),
            make_window("helium", name="Tab B"),
        ]
        # Baseline already has 2 helium windows with matching titles
        self.tree_windows = [helium_node(91, "Tab A"), helium_node(92, "Tab B")]

        mock_cache = unittest.mock.Mock()
        mock_cache.process_named_running.return_value = True

        with unittest.mock.patch.object(
            helium_mod.ProcCache, "snapshot", return_value=mock_cache
        ):
            ctx = RestoreContext()
            for node in saved:
                ctx.helium_saved_nodes.append(node)
                ctx.helium_saved_index[id(node)] = len(ctx.helium_saved_index)
                ctx.helium_restored_ids.append(None)
            helium_mod.restore_helium_group(ctx)

        self.assertEqual(len(FakePopen.instances), 0)
        self.assertEqual(sorted(ctx.helium_restored_ids), [91, 92])

    def test_normalised_title_match_in_early_reuse(self):
        saved = [make_window("helium", name="Tab  A")]
        self.tree_windows = [helium_node(93, "tab a")]

        mock_cache = unittest.mock.Mock()
        mock_cache.process_named_running.return_value = True

        with unittest.mock.patch.object(
            helium_mod.ProcCache, "snapshot", return_value=mock_cache
        ):
            ctx = RestoreContext()
            ctx.helium_saved_nodes.append(saved[0])
            ctx.helium_saved_index[id(saved[0])] = 0
            ctx.helium_restored_ids.append(None)
            helium_mod.restore_helium_group(ctx)

        self.assertEqual(ctx.helium_restored_ids, [93])


class TestHeliumScopedRestore(HeliumTestCase):
    """A scoped restore opens one window per saved window, not the session."""

    def _run_scoped(self, saved_nodes):
        ctx = RestoreContext()
        ctx.helium_restore_last_session = False
        for node in saved_nodes:
            ctx.helium_saved_nodes.append(node)
            ctx.helium_saved_index[id(node)] = len(ctx.helium_saved_index)
            ctx.helium_restored_ids.append(None)
        helium_mod.restore_helium_group(ctx)
        return ctx

    def test_does_not_replay_the_browser_session(self):
        FakePopen.on_launch = lambda: self.tree_windows.append(helium_node(81, ""))
        self.watcher_events = [ev("new", 81, name="")]
        self._run_scoped([make_window("helium", name="Tab A")])
        commands = [inst.args[0] for inst in FakePopen.instances]
        self.assertEqual(commands, [["helium-browser", "--new-window", "about:blank"]])

    def test_opens_one_window_per_saved_window(self):
        windows = [helium_node(82, ""), helium_node(83, "")]
        FakePopen.on_launch = lambda: self.tree_windows.append(windows.pop(0))
        self.watcher_events = [ev("new", 82, name=""), ev("new", 83, name="")]
        saved = [
            make_window("helium", name="Tab A"),
            make_window("helium", name="Tab B"),
        ]
        ctx = self._run_scoped(saved)
        self.assertEqual(len(FakePopen.instances), 2)
        self.assertEqual(ctx.helium_restored_ids, [82, 83])

    def test_reuses_a_live_window_with_a_matching_title(self):
        self.tree_windows = [helium_node(84, "Tab A")]
        ctx = self._run_scoped([make_window("helium", name="Tab A")])
        self.assertEqual(ctx.helium_restored_ids, [84])
        self.assertEqual(len(FakePopen.instances), 0)


class TestHeliumResolve(HeliumTestCase):
    def test_get_restored_id_uses_saved_index(self):
        node = make_window("helium", name="Tab A")
        self.watcher_events = [ev("new", 61, name="Tab A")]
        ctx = RestoreContext()
        ctx.helium_saved_nodes.append(node)
        ctx.helium_saved_index[id(node)] = 0
        ctx.helium_restored_ids.append(None)

        rid = helium_mod.get_helium_restored_id(node, ctx)
        self.assertEqual(rid, 61)

    def test_unknown_node_returns_none(self):
        ctx = RestoreContext()
        self.assertIsNone(helium_mod.get_helium_restored_id({}, ctx))


if __name__ == "__main__":
    unittest.main()
