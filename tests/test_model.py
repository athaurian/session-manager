"""Tests for the versioned session snapshot contract."""

import unittest

from session_manager.model import (
    CURRENT_VERSION,
    Snapshot,
    StateValidationError,
)
from tests.helpers import make_con, make_window, make_workspace


class TestSnapshotParsing(unittest.TestCase):
    def test_legacy_list_is_version_one(self):
        ws = make_workspace("1")
        snapshot = Snapshot.from_payload([ws])
        self.assertEqual(snapshot.version, 1)
        self.assertEqual(snapshot.workspaces, [ws])

    def test_version_two_is_accepted_and_written_as_current(self):
        ws = make_workspace("1")
        snapshot = Snapshot.from_payload({"version": 2, "workspaces": [ws]})
        self.assertEqual(snapshot.version, 2)
        self.assertEqual(snapshot.to_payload()["version"], CURRENT_VERSION)

    def test_unsupported_version_is_refused(self):
        with self.assertRaises(StateValidationError):
            Snapshot.from_payload({"version": 99, "workspaces": []})

    def test_non_object_payload_is_refused(self):
        with self.assertRaises(StateValidationError):
            Snapshot.from_payload("not a payload")

    def test_round_trip_preserves_the_session(self):
        win = make_window("kitty", cwd="/tmp")
        ws = make_workspace("1", nodes=[win])
        ws["output"] = "DP-2"
        original = Snapshot(
            workspaces=[ws],
            hidden_scratchpad=[],
            background_apps=[{"app_id": "vesktop"}],
            focused_workspace="1",
        )
        parsed = Snapshot.from_payload(original.to_payload())
        self.assertEqual(parsed.workspaces, [ws])
        self.assertEqual(parsed.background_apps, [{"app_id": "vesktop"}])
        self.assertEqual(parsed.focused_workspace, "1")

    def test_a_workspace_output_is_optional(self):
        ws = make_workspace("1")
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertNotIn("output", snapshot.workspaces[0])
        self.assertEqual(snapshot.issues, [])

    def test_an_invalid_workspace_output_is_dropped(self):
        for output in (42, "", None):
            with self.subTest(output=output):
                ws = make_workspace("1")
                ws["output"] = output
                snapshot = Snapshot.from_payload({"workspaces": [ws]})
                self.assertNotIn("output", snapshot.workspaces[0])
                self.assertTrue(
                    any("output" in issue for issue in snapshot.issues),
                    snapshot.issues,
                )


class TestSnapshotRepair(unittest.TestCase):
    def test_bad_node_is_dropped_but_good_node_survives(self):
        good = make_workspace("1", nodes=[make_window("kitty")])
        bad = {"type": "workspace", "name": ""}
        snapshot = Snapshot.from_payload({"workspaces": [bad, good]})
        self.assertEqual([ws["name"] for ws in snapshot.workspaces], ["1"])
        self.assertTrue(snapshot.issues)

    def test_bad_child_is_dropped_but_its_sibling_survives(self):
        """Repair is per node, not per workspace or per session."""
        good = make_window("kitty")
        bad = {"type": "not-a-node"}
        ws = make_workspace("1", nodes=[good, bad])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertEqual(len(snapshot.workspaces), 1)
        self.assertEqual(
            [node.get("app_id") for node in snapshot.workspaces[0]["nodes"]],
            ["kitty"],
        )
        self.assertTrue(
            any("workspaces[0].nodes[1]" in issue for issue in snapshot.issues)
        )

    def test_hidden_scratchpad_container_is_accepted(self):
        group = make_con(nodes=[make_window("kitty"), make_window("kitty")])
        snapshot = Snapshot.from_payload(
            {"workspaces": [], "hidden_scratchpad": [group]}
        )
        self.assertEqual(len(snapshot.hidden_scratchpad), 1)
        self.assertEqual(snapshot.hidden_scratchpad[0]["type"], "con")

    def test_invalid_rect_member_is_dropped(self):
        win = make_window(
            "kitty", rect={"x": 0, "y": 0, "width": "800; exec id", "height": 600}
        )
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        rect = snapshot.workspaces[0]["nodes"][0]["rect"]
        self.assertNotIn("width", rect)
        self.assertEqual(rect["height"], 600)

    def test_a_non_finite_rect_member_is_dropped(self):
        """A saved rect can never put infinity into a compositor command."""
        win = make_window(
            "kitty", rect={"x": 0, "y": 0, "width": float("inf"), "height": 600}
        )
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertNotIn("width", snapshot.workspaces[0]["nodes"][0]["rect"])

    def test_a_null_rect_member_is_dropped(self):
        win = make_window(
            "kitty", rect={"x": None, "y": 0, "width": 800, "height": 600}
        )
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertNotIn("x", snapshot.workspaces[0]["nodes"][0]["rect"])

    def test_invalid_marks_are_dropped(self):
        win = make_window("kitty", marks=[42, "keep"])
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertEqual(snapshot.workspaces[0]["nodes"][0]["marks"], ["keep"])
        self.assertTrue(snapshot.issues)

    def test_a_non_finite_percent_is_dropped(self):
        win = make_window("kitty", percent=float("nan"))
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertNotIn("percent", snapshot.workspaces[0]["nodes"][0])
        self.assertTrue(snapshot.issues)

    def test_missing_layout_defaults_to_splith(self):
        ws = make_workspace("1")
        del ws["layout"]
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertEqual(snapshot.workspaces[0]["layout"], "splith")

    def test_invalid_background_app_is_dropped(self):
        snapshot = Snapshot.from_payload(
            {
                "workspaces": [],
                "background_apps": [{"app_id": "vesktop"}, {"app_id": 42}, 7],
            }
        )
        self.assertEqual(snapshot.background_apps, [{"app_id": "vesktop"}])
        self.assertTrue(snapshot.issues)

    def test_empty_background_app_is_dropped(self):
        snapshot = Snapshot.from_payload(
            {
                "workspaces": [],
                "background_apps": [{"app_id": "vesktop"}, {"app_id": ""}, {}],
            }
        )
        self.assertEqual(snapshot.background_apps, [{"app_id": "vesktop"}])
        self.assertTrue(snapshot.issues)

    def test_a_non_integer_pid_is_dropped(self):
        win = make_window("kitty", pid="not-an-int")
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertNotIn("pid", snapshot.workspaces[0]["nodes"][0])
        self.assertTrue(
            any("pid must be an integer" in issue for issue in snapshot.issues),
            snapshot.issues,
        )

    def test_a_non_integer_page_number_is_dropped(self):
        win = make_window("zathura", page_number="nope")
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertNotIn("page_number", snapshot.workspaces[0]["nodes"][0])
        self.assertTrue(
            any("page_number must be an integer" in issue for issue in snapshot.issues),
            snapshot.issues,
        )

    def test_a_window_cannot_carry_container_children(self):
        win = make_window("kitty", nodes=[make_window("kitty")])
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        saved = snapshot.workspaces[0]["nodes"][0]
        self.assertNotIn("nodes", saved)
        self.assertNotIn("floating_nodes", saved)

    def test_invalid_focused_workspace_is_dropped(self):
        snapshot = Snapshot.from_payload({"workspaces": [], "focused_workspace": 42})
        self.assertIsNone(snapshot.focused_workspace)
        self.assertTrue(snapshot.issues)

    def test_a_non_string_scratchpad_state_is_dropped(self):
        win = make_window("kitty", scratchpad_state=7)
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertNotIn("scratchpad_state", snapshot.workspaces[0]["nodes"][0])
        self.assertTrue(snapshot.issues)

    def test_an_empty_scratchpad_state_becomes_none(self):
        win = make_window("kitty", scratchpad_state="")
        ws = make_workspace("1", nodes=[win])
        snapshot = Snapshot.from_payload({"workspaces": [ws]})
        self.assertEqual(snapshot.workspaces[0]["nodes"][0]["scratchpad_state"], "none")

    def test_the_scratchpad_workspace_is_dropped(self):
        """The compositor owns that workspace; it is never a user's one."""
        scratch = make_workspace("__i3_scratch", nodes=[make_window("kitty")])
        good = make_workspace("1", nodes=[make_window("kitty")])
        snapshot = Snapshot.from_payload({"workspaces": [scratch, good]})
        self.assertEqual([ws["name"] for ws in snapshot.workspaces], ["1"])
        self.assertTrue(snapshot.issues)

    def test_a_reserved_focused_workspace_is_dropped(self):
        snapshot = Snapshot.from_payload(
            {"workspaces": [], "focused_workspace": "__i3_scratch"}
        )
        self.assertIsNone(snapshot.focused_workspace)
        self.assertTrue(snapshot.issues)


if __name__ == "__main__":
    unittest.main()
