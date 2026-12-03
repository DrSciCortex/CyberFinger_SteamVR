# SPDX-FileCopyrightText: 2026 DrSciCortex
#
# SPDX-License-Identifier: GPL-3.0-only

"""The hand tracking override: which hand skeleton each hand follows, picked in the bridge.

The SteamVR driver follows the known hand-tracking devices by itself (its tap_controller_types: Steam Link, Virtual
Desktop, Frame Hands). The override makes a hand follow any other driver's hand skeleton instead, named by its
device's serial: the driver lists the skeletons it sees (CFSL, driver_link.py) and the bridge sends the choice back
(CFSO, VRMode.send_override) every second. While a hand has an override the driver never hands it over to a
controller; turning the override off goes back to automatic, and so does closing the bridge or leaving VR mode (the
driver drops an override it stops hearing after a few seconds).

  choices(sources, hand, current)   the dropdown's entries for one hand
  status_text(packet, wanted)       what each hand follows, for the line under the dropdowns
  OverrideSetting                   the setting, kept in the bridge's config
  OverrideRow                       the Tk row: a checkbox and a dropdown per hand

Shared by the bridges' GUIs; only the Windows bridge's driver sends a source list, so the row stays empty elsewhere.
"""

import tkinter as tk
from tkinter import ttk

from cf_protocol import TRACKING_LEVEL_NAMES

AUTOMATIC = ""                        # the serial that means "no override for this hand"
AUTO_LABEL = "automatic"
HAND_NAMES = ("left", "right")


def describe(source):
    """A source as the dropdown shows it: serial, then its type and tracking level."""
    level = TRACKING_LEVEL_NAMES.get(source.get("level"), f"level {source.get('level')}")
    return f"{source['serial']}  ({source.get('type') or '?'}, {level})"


def choices(sources, hand, current=AUTOMATIC):
    """[(label, serial)] for one hand's dropdown: automatic first, then the skeletons other drivers publish for that
    hand, full tracking first, then by serial. A chosen serial that isn't listed (its device is off) stays, marked."""
    out = [(AUTO_LABEL, AUTOMATIC)]
    mine = sorted((s for s in (sources or []) if s.get("hand") == hand and s.get("serial")),
                  key=lambda s: (-int(s.get("level", 0)), s["serial"].lower()))
    seen = set()
    for s in mine:
        if s["serial"] in seen:
            continue
        seen.add(s["serial"])
        out.append((describe(s), s["serial"]))
    if current and current not in seen:
        out.append((f"{current}  (not seen)", current))
    return out


def status_text(packet, wanted):
    """One line on what each hand follows. packet: the driver's latest source list (None: none heard); wanted: the
    serial per hand the bridge sends ("" = automatic)."""
    if packet is None:
        return "No source list from the SteamVR driver (start the bridge in VR mode, with SteamVR running)"
    parts = []
    for hand in (0, 1):
        followed = next((s for s in packet["sources"] if s["hand"] == hand and s["followed"]), None)
        if wanted[hand]:
            if not packet["override_active"][hand]:
                what = f"override to {wanted[hand]} on its way"
            elif followed is not None and followed["serial"] == wanted[hand]:
                what = f"override: {followed['serial']}" + ("" if followed["updating"] else " (not updating)")
            else:
                what = f"override: {wanted[hand]} not found, no hand tracking"
        else:
            what = f"automatic: {followed['serial']}" if followed is not None else "automatic: no hand tracking"
        parts.append(f"{HAND_NAMES[hand].capitalize()} {what}")
    return "   ·   ".join(parts)


class OverrideSetting:
    """The override as the user set it, kept in the bridge's config dict (keys hand_override, hand_override_left,
    hand_override_right). The dropdown choices are remembered while the override is off."""

    def __init__(self, config):
        self.enabled = bool(config.get("hand_override", False))
        self.serial = [str(config.get("hand_override_left", "") or ""),
                       str(config.get("hand_override_right", "") or "")]

    def wanted(self):
        """The serial per hand to send to the driver ("" = automatic)."""
        return list(self.serial) if self.enabled else [AUTOMATIC, AUTOMATIC]

    def save(self, config):
        config["hand_override"] = self.enabled
        config["hand_override_left"] = self.serial[0]
        config["hand_override_right"] = self.serial[1]


class OverrideRow:
    """The checkbox and the two dropdowns. on_change() runs after the user changed the setting (save it, send it)."""

    def __init__(self, parent, setting, on_change, font=("Consolas", 9), colors=None):
        self.setting = setting
        self._on_change = on_change
        self._choices = [[], []]          # (label, serial) per hand, as shown
        self.frame = ttk.Frame(parent)

        if colors:                        # a dark readonly combobox and its drop-down list
            bg, bg2, bg3, fg = colors
            style = ttk.Style(parent)
            style.configure("Override.TCombobox", fieldbackground=bg2, background=bg3, foreground=fg,
                            arrowcolor=fg, bordercolor=bg3, lightcolor=bg2, darkcolor=bg2)
            style.map("Override.TCombobox", fieldbackground=[("readonly", bg2), ("disabled", bg)],
                      foreground=[("readonly", fg)], selectbackground=[("readonly", bg2)],
                      selectforeground=[("readonly", fg)])
            parent.option_add("*TCombobox*Listbox.background", bg2)
            parent.option_add("*TCombobox*Listbox.foreground", fg)
            parent.option_add("*TCombobox*Listbox.selectBackground", bg3)
            parent.option_add("*TCombobox*Listbox.font", font)

        top = ttk.Frame(self.frame)
        top.pack(fill=tk.X)
        self.enabled_var = tk.BooleanVar(value=setting.enabled)
        self.check = ttk.Checkbutton(top, text="Hand tracking override", variable=self.enabled_var,
                                     command=self._toggled)
        self.check.pack(side=tk.LEFT)

        pick = ttk.Frame(self.frame)
        pick.pack(fill=tk.X, pady=(2, 0))
        self.boxes = []
        for hand in (0, 1):
            cell = ttk.Frame(pick)
            cell.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8) if hand == 0 else (8, 0))
            ttk.Label(cell, text=f"{HAND_NAMES[hand].capitalize()}:", style="Status.TLabel").pack(side=tk.LEFT)
            box = ttk.Combobox(cell, state="readonly", font=font,
                               style="Override.TCombobox" if colors else "TCombobox")
            box.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))
            box.bind("<<ComboboxSelected>>", lambda _e, h=hand: self._picked(h))
            self.boxes.append(box)

        self.status = ttk.Label(self.frame, text="", style="Status.TLabel")
        self.status.pack(fill=tk.X, pady=(2, 0))
        self.widgets = [self.check] + self.boxes
        self.refresh(None)

    def refresh(self, packet):
        """Fill the dropdowns from the driver's latest source list (None: none heard) and update the status line."""
        sources = packet["sources"] if packet else []
        for hand, box in enumerate(self.boxes):
            entries = choices(sources, hand, self.setting.serial[hand])
            if entries != self._choices[hand]:
                self._choices[hand] = entries
                box.configure(values=[label for label, _ in entries])
            label = next(label for label, serial in entries if serial == self.setting.serial[hand])
            if box.get() != label:
                box.set(label)
        self.status.configure(text=status_text(packet, self.setting.wanted()))

    def _toggled(self):
        self.setting.enabled = bool(self.enabled_var.get())
        self._on_change()

    def _picked(self, hand):
        i = self.boxes[hand].current()
        if 0 <= i < len(self._choices[hand]):
            self.setting.serial[hand] = self._choices[hand][i][1]
            self._on_change()
