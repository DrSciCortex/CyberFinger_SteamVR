# SPDX-License-Identifier: GPL-3.0-only
"""Read physical SlimeVR IMUs from the server's SolarXR data feed."""

from __future__ import annotations

import copy
import math
import struct
import threading
import time
import zlib
from collections import Counter
from typing import NamedTuple

import cf_protocol as cf
from cyberfinger_report import BODY1, BODY2, JOINT, IDENTITY, ZERO
from tap_gesture import ACCEL_LSB_PER_G


# SolarXR BodyPart values differ from the tracker firmware's UDP position IDs.
ROLES = ((14, 18), (15, 19))  # left/right × lower arm (wrist)/hand (joint)
SLOTS = {14: "left_wrist", 15: "right_wrist", 18: "left_hand", 19: "right_hand"}
GRAVITY = 9.80665
MAX_AGE = 0.1  # matches ImuFusion's timeout


def subscription():
    """MessageBundle with one StartDataFeed. Only request device trackers, never synthetic poses."""
    import flatbuffers

    b = flatbuffers.Builder(128)

    def vector(item):
        b.StartVector(4, 1, 4)
        b.PrependUOffsetTRelative(item)
        return b.EndVector()

    def wrapper(offset):
        b.StartObject(1)
        b.PrependUOffsetTRelativeSlot(0, offset, 0)
        return b.EndObject()

    b.StartObject(8)  # TrackerDataMask
    for field in (0, 1, 2, 7):  # info, status, raw rotation, linear acceleration
        b.PrependBoolSlot(field, True, False)
    trackers = b.EndObject()
    b.StartObject(2)  # DeviceDataMask
    b.PrependUOffsetTRelativeSlot(0, trackers, 0)
    b.PrependBoolSlot(1, True, False)
    devices = b.EndObject()
    b.StartObject(2)  # DataFeedConfig
    b.PrependUint16Slot(0, 4, 0)  # allow the server's 120 Hz feed
    b.PrependUOffsetTRelativeSlot(1, devices, 0)
    start = wrapper(vector(b.EndObject()))
    b.StartObject(2)  # DataFeedMessageHeader
    b.PrependUint8Slot(0, 2, 0)  # StartDataFeed
    b.PrependUOffsetTRelativeSlot(1, start, 0)
    b.Finish(wrapper(vector(b.EndObject())))
    return bytes(b.Output())


class _Table:
    """Small read-only view of the SolarXR FlatBuffers fields used here (schema field indices)."""

    def __init__(self, data, offset=0):
        self.data = data
        self.pos = self._target(offset)
        self.vtable = self.pos - struct.unpack_from('<i', data, self.pos)[0]
        self.size = struct.unpack_from('<H', data, self.vtable)[0]

    def _target(self, offset):
        return offset + struct.unpack_from('<I', self.data, offset)[0]

    def field(self, index):
        slot = 4 + index * 2
        if slot < self.size:
            delta = struct.unpack_from('<H', self.data, self.vtable + slot)[0]
            if delta:
                return self.pos + delta
        return 0

    def byte(self, index):
        p = self.field(index)
        return self.data[p] if p else 0

    def string(self, index):
        p = self.field(index)
        if not p:
            return ''
        start = self._target(p)
        length = struct.unpack_from('<I', self.data, start)[0]
        return self.data[start+4:start+4+length].decode('utf-8', 'replace')

    def table(self, index):
        p = self.field(index)
        return _Table(self.data, p) if p else None

    def tables(self, index):
        p = self.field(index)
        if p:
            start = self._target(p)
            count = struct.unpack_from('<I', self.data, start)[0]
            for i in range(count):
                yield _Table(self.data, start + 4 + i * 4)


class Sample(NamedTuple):
    name: str
    key: str
    quat: tuple | None  # offline trackers remain selectable
    accel: tuple | None
    role: int = 0       # SolarXR BodyPart, used only to rank the dropdowns

    @property
    def sensor(self):
        return zlib.crc32(self.key.encode()) & 0xffff or 1


def ble_values(rotation, linear):
    """Undo SlimeVR's -90° X world rotation and convert xyzw to the firmware's z-up wxyz.

    SlimeVR sends linear acceleration in the raw rotation's world frame (Y up). Restore
    gravity there, rotate back by the inverse raw quaternion and quantize to ±16 g.
    """
    norm = math.hypot(*rotation)
    if not 0.95 < norm < 1.05:
        return None
    x, y, z, w = (v / norm for v in rotation)
    quat = tuple(v * math.sqrt(0.5) for v in (w-x, w+x, y-z, y+z))
    if not linear or not all(map(math.isfinite, linear)):
        return quat, None
    a, b, c = linear
    b += GRAVITY
    # q^-1 v q = v - w t + q.xyz cross t, t = 2 (q.xyz cross v)
    i, j, k = 2*(y*c-z*b), 2*(z*a-x*c), 2*(x*b-y*a)
    sensor = (a-w*i+y*k-z*j, b-w*j+z*i-x*k, c-w*k+x*j-y*i)
    return quat, tuple(max(-32768, min(32767, round(v * ACCEL_LSB_PER_G / GRAVITY))) for v in sensor)


def decode(data):
    """Return physical IMUs by device key, including unassigned sensors. None means an unrelated message."""
    if not isinstance(data, bytes) or data.startswith(b'{'):
        return None
    for header in _Table(data).tables(0):
        if header.byte(0) != 3:  # DataFeedUpdate
            continue
        update = header.table(1)
        if not update:
            continue
        samples = {}
        for device in update.tables(0):
            address = device.string(1)
            if address.lower().startswith("udp://02:cf:00:00:00:"):
                continue  # our own SlimeVRForwarder
            for tracker in device.tables(4):
                info = tracker.table(1)
                if not info or info.byte(5) or not info.byte(6):  # physical IMU, never a computed pose
                    continue
                name = info.string(7)
                # TrackerId.deviceId is session-local. Use the device address and sensor number
                # so extensions are distinct and renaming a tracker doesn't change its mounting.
                tracker_id = tracker.table(0)
                key = f"{address}/{tracker_id.byte(1)}" if address and tracker_id else name
                if not key:
                    continue
                values = None
                if tracker.byte(2) == 2 and tracker.field(3):  # OK (timed out devices retain their last rotation)
                    rotation = struct.unpack_from('<4f', data, tracker.field(3))
                    linear = struct.unpack_from('<3f', data, tracker.field(8)) if tracker.field(8) else None
                    values = ble_values(rotation, linear)
                samples[key] = Sample(info.string(8) or name or address, key, *(values or (None, None)),
                                      role=info.byte(1))
        return samples


def send_imu(mode, hand, seq, present, quats, accels, received, sensor=0):
    """Same CFIM path for BLE and SolarXR, each stamped at its own arrival."""
    age = (time.perf_counter() - received) * 1e6 if received else 0
    packet = cf.pack_imu(hand, seq, present, quats, accels, age_us=age, sensor=sensor,
                         resync=mode.resync[hand] if sensor else 0)
    try:
        mode.sock.sendto(packet, mode.target)
    except OSError:
        pass


class SlimeInput:
    """One optional subscription for both hands. No BLE report is needed to clock an IMU."""

    def __init__(self, app):
        self.app = app
        saved = app._config.get("slimevr_imu_sources")
        self.selected = {k: v for k, v in saved.items() if isinstance(v, str) and v} if isinstance(saved, dict) else {}
        self.enabled = False
        self.rows = {}
        self.frames = []
        self.latest = (0, {})
        self.seq = 0
        self.tap_sensor = [0, 0]
        self.status = ""
        self._stop = None

    def start(self):
        if self._stop or not self.enabled:
            return
        self._stop = threading.Event()
        self.status = "Connecting to SlimeVR…"
        threading.Thread(target=self._run, args=(self._stop,), daemon=True, name="SlimeVR input").start()

    def stop(self):
        if self._stop:
            self._stop.set()
            self._stop = None
        self.latest = (0, {})
        self.status = ""

    def _run(self, stop):
        try:
            import websocket
            request = subscription()
        except ImportError:
            self.status = "Install websocket-client and flatbuffers for SlimeVR input"
            self.app.log(self.status)
            return
        host = self.app._config.get("slimevr_host", "127.0.0.1")
        port = self.app._config.get("slimevr_api_port", 21110)
        while not stop.is_set():
            try:
                ws = websocket.create_connection(f"ws://{host}:{port}/", timeout=1)
                try:
                    ws.send_binary(request)
                    last = time.perf_counter()
                    while not stop.is_set():
                        data = ws.recv()
                        now = time.perf_counter()
                        if not data or now - last > 1:
                            raise OSError("no tracker feed")
                        samples = decode(data)
                        if samples is not None and not stop.is_set():
                            last = now
                            if self.status != "SlimeVR connected":
                                self.status = "SlimeVR connected"
                                self.app.log("SlimeVR IMU input connected")
                            self.receive(samples, now)
                finally:
                    ws.close(timeout=0.2)
            except (OSError, websocket.WebSocketException, struct.error, IndexError, ValueError) as exc:
                if stop.is_set():
                    return
                self.latest = (0, {})
                if not self.status.startswith("SlimeVR unavailable"):
                    self.status = f"SlimeVR unavailable · retrying ({exc})"
                    self.app.log(self.status)
                stop.wait(2)

    def available(self):
        received, samples = self.latest
        return samples if self.enabled and time.perf_counter() - received <= MAX_AGE else {}

    def live(self, hand):
        samples = self.available()
        picked = (samples.get(self.selected.get(SLOTS[r])) for r in ROLES[hand])
        return tuple(s if s and s.quat else None for s in picked)

    def receive(self, samples, now):
        self.latest = now, samples
        if self.app.active_mode is not self.app.vr_mode:
            return
        self.seq += 1
        for hand in (0, 1):
            wrist, joint = self.live(hand)
            if not (wrist or joint):
                continue
            # CFIM has one acceleration flag for the whole packet. Split a mixed pair rather
            # than claiming zero counts on the sensor without acceleration.
            if wrist and joint and (wrist.accel is None) != (joint.accel is None):
                self._send(hand, now, wrist, None)
                self._send(hand, now, None, joint)
            else:
                self._send(hand, now, wrist, joint)
            if joint and joint.accel is not None:
                self.joint_tap(hand, now, joint.accel, joint.sensor)

    def _send(self, hand, now, wrist, joint):
        present = (BODY1 if wrist else 0) | (JOINT if joint else 0)
        quats = (wrist.quat if wrist else IDENTITY, IDENTITY, joint.quat if joint else IDENTITY)
        accels = (wrist.accel if wrist else ZERO, ZERO, joint.accel if joint else ZERO)
        send_imu(self.app.vr_mode, hand, self.seq, present, quats,
                 accels if None not in accels else None, now, joint.sensor if joint else 0)

    def joint_tap(self, hand, now, accel, sensor=0):
        tap = self.app.triple_tap[hand]
        if sensor != self.tap_sensor[hand]:
            tap.reset()
            self.tap_sensor[hand] = sensor
        if tap.feed(now, accel):
            source = "SlimeVR" if sensor else "CyberFinger"
            self.app._resync_imu(f"{'right' if hand else 'left'} {source} triple tap "
                                 f"({', '.join(f'{g:.1f}' for g in tap.sequence_g)} g)", hand)

    def state(self, hand, state, display=False):
        """Keep the original BLE state intact. Suppress replaced slots on BLE packets and
        overlay the same live samples in the display. Never forward server data back to it."""
        if not self.enabled or not self.selected or (not display and self.app.active_mode is not self.app.vr_mode):
            return state
        wrist, joint = self.live(hand)
        if not (wrist or joint):
            return state
        out = copy.copy(state)
        if wrist:
            out.imu_present &= ~(BODY1 | BODY2)
            out.quat = out.quat_body2 = IDENTITY
            out.accel = out.accel_body2 = ZERO
            if display:
                out.imu_present |= BODY1
                out.quat = wrist.quat
                out.accel = wrist.accel or ZERO
        if joint:
            out.imu_present &= ~JOINT
            out.quat_joint = IDENTITY
            out.accel_joint = ZERO
            if display:
                out.imu_present |= JOINT
                out.quat_joint = joint.quat
                out.accel_joint = joint.accel or ZERO
        return out

    def display_states(self):
        return tuple(self.state(h, state, display=True)
                     for h, state in enumerate((self.app.ble.left, self.app.ble.right)))

    def build_controls(self, panels, ttk, font, tooltip):
        """One pair of selectors per hand card, above the motion display."""
        for hand, panel in enumerate(panels):
            frame = ttk.Frame(panel.frame)
            self.frames.append((frame, panel.canvas))
            wrist, joint = ROLES[hand]
            for role, label, part in ((joint, "Hand", "Hand"), (wrist, "Wrist", "Lower Arm")):
                row = ttk.Frame(frame)
                row.pack(fill="x", pady=2)
                ttk.Label(row, width=17, text=f"{label} IMU source", style="Status.TLabel").pack(side="left")
                box = ttk.Combobox(row, state="readonly", width=12, font=font, style="Override.TCombobox")
                box.pack(side="left", fill="x", expand=True, padx=(2, 0))
                box.bind("<<ComboboxSelected>>", lambda _e, r=role: self._picked(r))
                side = "Right" if hand else "Left"
                tip = ("The hand IMU drives orientation fusion." if role == joint else
                       "The wrist IMU replaces both onboard body sensors for display and capture.")
                tooltip(box, f"Choose any SlimeVR tracker, including unassigned ones. "
                             f"Trackers assigned to {side} {part} appear first. {tip} "
                             "If the tracker goes offline or advanced options are hidden, the bridge "
                             "uses the onboard sensor when available.")
                self.rows[role] = box, []

    def show(self, enabled):
        self.enabled = enabled
        for frame, canvas in self.frames:
            if enabled:
                frame.pack(fill="x", before=canvas, pady=(0, 4))
            else:
                frame.pack_forget()
        if enabled:
            self.refresh()
            self.start()  # enumerate before Start as well, without sending anything
        else:
            self.stop()

    def _picked(self, role):
        box, entries = self.rows[role]
        index = box.current()
        if 0 <= index < len(entries):
            key = entries[index][1]
            if key:
                self.selected[SLOTS[role]] = key
            else:
                self.selected.pop(SLOTS[role], None)
            self.app._config["slimevr_imu_sources"] = self.selected.copy()
            self.app._save_config()
            self.refresh()

    def refresh(self):
        if not self.enabled:
            return
        samples = self.available()
        names = Counter(s.name for s in samples.values())
        for role, (box, previous) in self.rows.items():
            key = self.selected.get(SLOTS[role], "")
            entries = [("Onboard", "")]
            for tracker in sorted(samples.values(), key=lambda s: (s.role != role, s.name.casefold(), s.key)):
                name = tracker.name
                if names[name] > 1 or name == "Onboard":
                    name += f" ({tracker.key[-7:]})"
                entries.append((name if tracker.quat else f"Offline - {name}", tracker.key))
            if key and key not in samples:
                entries.append((f"Offline - {key[-7:]}", key))
            if entries != previous:
                self.rows[role] = box, entries
                box.configure(values=[name for name, _ in entries])
            index = next(i for i, (_, k) in enumerate(entries) if k == key)
            if box.current() != index:
                box.current(index)
