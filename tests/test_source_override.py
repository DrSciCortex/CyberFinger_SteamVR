# SPDX-FileCopyrightText: 2026 DrSciCortex
#
# SPDX-License-Identifier: GPL-3.0-only

"""Tests for bridge/source_override.py: the hand tracking override's choices, status line, setting and Tk row."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bridge"))
import source_override as so  # noqa: E402

FRAME = {"serial": "FrameHands-Left", "type": "framehands_hand", "hand": 0, "level": 2, "updating": True,
         "followed": True, "known_hand": True, "age_ms": 10}
INDEX = {"serial": "LHR-1234ABCD", "type": "knuckles", "hand": 0, "level": 1, "updating": True,
         "followed": False, "known_hand": False, "age_ms": 10}
GLOVE = {"serial": "Glove-R", "type": "glove", "hand": 1, "level": 2, "updating": False,
         "followed": False, "known_hand": False, "age_ms": 5000}


def packet(sources, override_active=(False, False)):
    return {"seq": 1, "override_active": list(override_active), "sources": sources}


class ChoicesTest(unittest.TestCase):
    def test_automatic_first_then_full_tracking_first(self):
        c = so.choices([INDEX, GLOVE, FRAME], 0)
        self.assertEqual([serial for _, serial in c], ["", "FrameHands-Left", "LHR-1234ABCD"])
        self.assertEqual(c[0][0], so.AUTO_LABEL)
        self.assertIn("framehands_hand, full", c[1][0])
        self.assertIn("knuckles, partial", c[2][0])

    def test_only_that_hand(self):
        self.assertEqual([serial for _, serial in so.choices([INDEX, GLOVE, FRAME], 1)], ["", "Glove-R"])

    def test_a_chosen_device_that_is_off_stays(self):
        c = so.choices([FRAME], 0, current="Gone-1")
        self.assertEqual(c[-1], ("Gone-1  (not seen)", "Gone-1"))
        self.assertEqual(len({label for label, _ in c}), len(c))     # labels identify the entries

    def test_duplicates_listed_once(self):
        self.assertEqual(len(so.choices([FRAME, dict(FRAME)], 0)), 2)


class StatusTest(unittest.TestCase):
    def test_no_driver(self):
        self.assertIn("No source list", so.status_text(None, ["", ""]))

    def test_automatic(self):
        t = so.status_text(packet([FRAME, INDEX]), ["", ""])
        self.assertIn("Left automatic: FrameHands-Left", t)
        self.assertIn("Right automatic: no hand tracking", t)

    def test_override_applied_pending_and_missing(self):
        followed_index = dict(INDEX, followed=True)
        self.assertIn("Left override: LHR-1234ABCD",
                      so.status_text(packet([FRAME, followed_index], (True, False)), ["LHR-1234ABCD", ""]))
        self.assertIn("on its way", so.status_text(packet([FRAME]), ["LHR-1234ABCD", ""]))
        self.assertIn("Right override: Gone not found", so.status_text(packet([FRAME], (False, True)), ["", "Gone"]))
        self.assertIn("(not updating)", so.status_text(packet([dict(GLOVE, followed=True)], (False, True)),
                                                         ["", "Glove-R"]))


class SettingTest(unittest.TestCase):
    def test_defaults_and_round_trip(self):
        s = so.OverrideSetting({})
        self.assertFalse(s.enabled)
        self.assertEqual(s.wanted(), ["", ""])
        s.serial = ["LHR-1234ABCD", ""]
        self.assertEqual(s.wanted(), ["", ""])               # picks are kept but not sent while off
        s.enabled = True
        self.assertEqual(s.wanted(), ["LHR-1234ABCD", ""])
        cfg = {}
        s.save(cfg)
        again = so.OverrideSetting(cfg)
        self.assertTrue(again.enabled)
        self.assertEqual(again.serial, ["LHR-1234ABCD", ""])


class RowTest(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter as tk
            self.root = tk.Tk()
        except Exception as e:  # no display
            self.skipTest(f"no Tk display: {e}")
        self.root.withdraw()

    def tearDown(self):
        self.root.destroy()

    def test_pick_and_toggle(self):
        changes = []
        setting = so.OverrideSetting({})
        row = so.OverrideRow(self.root, setting, lambda: changes.append(setting.wanted()),
                             colors=("#000000", "#111111", "#222222", "#eeeeee"))
        row.refresh(packet([FRAME, INDEX]))
        self.assertEqual(row.boxes[0].get(), so.AUTO_LABEL)
        self.assertEqual(len(row.boxes[0].cget("values")), 3)
        row.boxes[0].current(2)                              # LHR-1234ABCD
        row._picked(0)
        self.assertEqual(setting.serial, ["LHR-1234ABCD", ""])
        self.assertEqual(changes[-1], ["", ""])              # still off
        row.enabled_var.set(True)
        row._toggled()
        self.assertEqual(changes[-1], ["LHR-1234ABCD", ""])
        # The device goes away: the pick stays, marked, and the status says so.
        row.refresh(packet([FRAME], (True, False)))
        self.assertIn("not seen", row.boxes[0].get())
        self.assertIn("not found", row.status.cget("text"))


if __name__ == "__main__":
    unittest.main()
