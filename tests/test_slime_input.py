# SPDX-License-Identifier: GPL-3.0-only
"""SlimeVR IMU selection and CFIM delivery without a headset, BLE, or a running server."""

import json
import math
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bridge"))
import cf_protocol as cf
import slime_input as si
import tap_gesture


def feed(role=18, status=2, address="udp://test", imu=True):
    """A SolarXR DataFeedUpdate containing one physical tracker at rest, firmware orientation identity."""
    import flatbuffers
    b = flatbuffers.Builder(512)

    def table(field, offset):
        b.StartObject(field + 1)
        b.PrependUOffsetTRelativeSlot(field, offset, 0)
        return b.EndObject()

    def vector(offset):
        b.StartVector(4, 1, 4)
        b.PrependUOffsetTRelative(offset)
        return b.EndVector()

    def floats(field, *values):
        for value in reversed(values):
            b.PrependFloat32(value)
        b.PrependStructSlot(field, b.Offset(), 0)

    name = b.CreateString("Hand tracker")
    device = b.CreateString(address)
    b.StartObject(9)
    b.PrependByteSlot(1, role, 0)
    b.PrependBoolSlot(6, imu, False)
    b.PrependUOffsetTRelativeSlot(8, name, 0)
    info = b.EndObject()
    b.StartObject(2)
    b.PrependByteSlot(1, 1, 0)
    tracker_id = b.EndObject()
    b.StartObject(9)
    b.PrependUOffsetTRelativeSlot(0, tracker_id, 0)
    b.PrependUOffsetTRelativeSlot(1, info, 0)
    b.PrependByteSlot(2, status, 0)
    floats(3, -math.sqrt(.5), 0, 0, math.sqrt(.5))
    floats(8, 0, 0, 0)
    trackers = vector(b.EndObject())
    b.StartObject(5)
    b.PrependUOffsetTRelativeSlot(1, device, 0)
    b.PrependUOffsetTRelativeSlot(4, trackers, 0)
    update = table(0, vector(b.EndObject()))
    b.StartObject(2)
    b.PrependByteSlot(0, 3, 0)
    b.PrependUOffsetTRelativeSlot(1, update, 0)
    b.Finish(table(0, vector(b.EndObject())))
    return bytes(b.Output())


class SlimeInputTest(unittest.TestCase):
    def setUp(self):
        self.mode = SimpleNamespace(sock=Mock(), target=("127.0.0.1", 1), resync=[4, 5])
        self.app = SimpleNamespace(_config={}, _save_config=Mock(), active_mode=self.mode, vr_mode=self.mode,
                                   triple_tap=[tap_gesture.TripleTap(), tap_gesture.TripleTap()])
        self.source = si.SlimeInput(self.app)
        self.source.enabled = True
        self.ble = SimpleNamespace(imu_present=7, buttons=17, quat=(0, 1, 0, 0), quat_body2=(0, 0, 1, 0),
                                   quat_joint=(0, 0, 0, 1), accel=(1, 2, 3), accel_body2=(4, 5, 6),
                                   accel_joint=(7, 8, 9))

    def packet(self):
        return cf.unpack_imu(self.mode.sock.sendto.call_args[0][0])

    def test_firmware_axes_and_acceleration(self):
        # Identity in SlimeVR's Y-up frame is a +90 degree X turn in the BLE convention.
        q, a = si.ble_values((0, 0, 0, 1), (si.GRAVITY / 2, 0, -si.GRAVITY))
        self.assertEqual(q, (math.sqrt(.5), math.sqrt(.5), 0, 0))
        self.assertEqual(a, (1024, 2048, -2048))
        self.assertIsNone(si.ble_values((0, 0, 0, 0), None))
        self.assertIsNone(si.ble_values((math.nan, 0, 0, 1), None))
        self.assertIsNone(si.ble_values((0, 0, 0, 1), None)[1])

    def test_enumeration_and_saved_selection(self):
        self.assertIsNone(si.decode('{"type":"config"}'))
        self.assertEqual(si.decode(feed(imu=False)), {})
        self.assertEqual(si.decode(feed(address="udp://02:CF:00:00:00:01")), {})
        samples = si.decode(feed())
        self.source.receive(samples, time.perf_counter())
        self.mode.sock.sendto.assert_not_called()
        box = Mock()
        self.source.rows = {18: (box, [])}
        self.source.refresh()
        box.configure.assert_called_with(values=["Onboard", "Hand tracker"])
        box.current.return_value = 1
        self.source._picked(18)
        self.app._save_config.assert_called_once()
        self.source = si.SlimeInput(self.app)
        self.source.enabled = True
        self.source.receive(samples, time.perf_counter())
        packet = self.packet()
        self.assertEqual(packet["header"]["hand"], 0)
        self.assertNotEqual(packet["header"]["flags"], 0)
        self.assertEqual(packet["resync"], 4)
        self.assertEqual(packet["present"], cf.IMU_JOINT)
        self.assertEqual(packet["quats"][2], si.IDENTITY)
        self.assertEqual(packet["accels"][2], (0, 0, 2048))
        self.assertEqual(self.source.state(0, self.ble).imu_present, 3)
        self.assertEqual(self.source.state(0, self.ble, display=True).quat_joint, si.IDENTITY)
        self.assertIs(self.source.state(1, self.ble), self.ble)
        self.assertEqual(self.ble.imu_present, 7)

    def test_all_dropdowns_rank_matches_and_keep_picks_across_restart(self):
        samples = {}
        for role in (0, 14, 15, 16, 18, 19):
            key = f"udp://tracker{role}/1"
            tracker = si.decode(feed(role=role, address=f"udp://tracker{role}"))[key]
            samples[key] = tracker._replace(name=f"Tracker {role}")
        self.source.rows = {role: (Mock(), []) for role in si.SLOTS}
        self.source.receive(samples, time.perf_counter())
        self.source.refresh()
        picks = {18: 0, 14: 16, 19: 14, 15: 18}
        for role, picked in picks.items():
            box, entries = self.source.rows[role]
            self.assertEqual(entries[0], ("Onboard", ""))
            self.assertEqual(entries[1][1], f"udp://tracker{role}/1")
            self.assertCountEqual([key for _, key in entries[1:]], samples)
            box.current.return_value = next(i for i, (_, k) in enumerate(entries) if k == f"udp://tracker{picked}/1")
            self.source._picked(role)
        self.assertEqual(self.app._save_config.call_count, 4)

        # Reload with the server offline. The saved device IDs must survive until the feed arrives.
        self.app._config = json.loads(json.dumps(self.app._config))
        restored = si.SlimeInput(self.app)
        restored.enabled = True
        restored.rows = {role: (Mock(), []) for role in si.SLOTS}
        restored.refresh()
        for role, (_, entries) in restored.rows.items():
            self.assertEqual(entries[1][1], f"udp://tracker{picks[role]}/1")
            self.assertTrue(entries[1][0].startswith("Offline"))
        self.assertEqual(restored.live(0), (None, None))
        # Change all assignments, names and enumeration order.
        restored.receive({k: t._replace(role=0, name="Same name") for k, t in reversed(list(samples.items()))},
                         time.perf_counter())
        restored.refresh()
        for hand, roles in enumerate(si.ROLES):
            for role, sample in zip(roles, restored.live(hand)):
                self.assertEqual(sample.key, f"udp://tracker{picks[role]}/1")
                box, entries = restored.rows[role]
                self.assertEqual(entries[box.current.call_args.args[0]][1], sample.key)
                self.assertEqual(len({name for name, _ in entries}), len(entries))
        restored.rows[18][0].current.return_value = 0
        restored._picked(18)
        self.assertNotIn("left_hand", si.SlimeInput(self.app).selected)

    def test_stale_offline_and_hidden_fall_back(self):
        self.source.selected["left_hand"] = "udp://test/1"
        for data in (feed(status=6), feed(address="udp://other")):
            self.source.receive(si.decode(data), time.perf_counter())
            self.assertIs(self.source.state(0, self.ble), self.ble)
        self.source.receive(si.decode(feed()), time.perf_counter() - 0.5)
        self.mode.sock.sendto.assert_not_called()
        self.assertIs(self.source.state(0, self.ble), self.ble)
        self.source.receive(si.decode(feed()), time.perf_counter())
        self.mode.sock.sendto.assert_called_once()
        self.source.show(False)
        self.assertIs(self.source.state(0, self.ble), self.ble)

    def test_right_wrist_replaces_both_body_slots(self):
        self.source.selected["right_wrist"] = "udp://test/1"
        self.source.receive(si.decode(feed(role=15)), time.perf_counter())
        self.assertEqual(self.packet()["header"]["hand"], 1)
        self.assertEqual(self.packet()["present"], cf.IMU_BODY1)
        out = self.source.state(1, self.ble)
        self.assertEqual(out.imu_present, cf.IMU_JOINT)
        self.assertEqual(out.buttons, self.ble.buttons)
        self.assertEqual(out.quat_joint, self.ble.quat_joint)
        self.assertEqual(self.source.state(1, self.ble, display=True).imu_present, 5)
        self.app.active_mode = None
        self.source.receive(si.decode(feed(role=15)), time.perf_counter())
        self.mode.sock.sendto.assert_called_once()

    def test_both_selected_and_only_one_tracker_has_acceleration(self):
        self.source.selected.update(left_wrist="w", left_hand="h")
        wrist = si.Sample("Wrist", "w", si.IDENTITY, None)
        hand = si.Sample("Hand", "h", (0, 0, 1, 0), (1, 2, 3))
        self.source.receive({"w": wrist, "h": hand}, time.perf_counter())
        a, b = [cf.unpack_imu(call.args[0]) for call in self.mode.sock.sendto.call_args_list]
        self.assertEqual((a["present"], a["has_accel"]), (cf.IMU_BODY1, False))
        self.assertEqual((b["present"], b["accels"][2]), (cf.IMU_JOINT, hand.accel))
        self.assertEqual(self.source.state(0, self.ble).imu_present, 0)
