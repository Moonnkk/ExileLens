""" "I'm wearing this": remember the item the player hovers as worn gear and make every check compare with it.

One press of the shortcut runs the same owned capture as Item Check (one Ctrl+C to the game, one clipboard read) and
hands the text to ``GearMemory``. A change is published for the build loader (``exilelens.equipped_gear``) and followed by
a normal reload of the loaded build, so everything that is measured afterwards uses the worn item.

A forgotten "I'm wearing this" must not outlive newer information: nothing is kept after a restart, another build,
loadout or item set starts without remembered items, and a slot whose item changed in the saved build is forgotten.

The load itself finds out which items PoB accepts (``exilelens.app.worn_gear_load``). A refused item that was just
scanned is taken back and the player is told. One remembered earlier (an off-hand that does not go with the weapon worn
now) stays remembered and is tried again by every later load of this build.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any, Protocol

from PySide6.QtCore import QObject, QTimer, Signal

from exilelens.app.build_state import BUILD_LOAD_SUPERSEDED
from exilelens.app.price_check_capture import PriceCheckCaptureCoordinator
from exilelens.app.price_check_hotkey import PriceCheckHotkeyController
from exilelens.build_sources import gear_in_revision
from exilelens.equipped_gear import (
    SLOTS,
    EquippedGear,
    GearError,
    GearMemory,
    RememberResult,
    accept_used_gear,
    item_name,
    publication,
    publish_gear,
    published_gear,
    saved_item_changed,
    saved_items,
    slot_label,
    worn_slots,
)
from exilelens.items.raw_input import RawItemInput
from exilelens.platform.windows.hotkey_binding import hotkey_display
from exilelens.platform.windows.low_level_keyboard import hook_modifier_snapshot

logger = logging.getLogger(__name__)

COLLISION_MESSAGE = "This shortcut is already used by another ExileLens shortcut. Choose a different one."
#: The Item Check hook can see the last key come up a moment after this shortcut's own hook did.
_RELEASE_RETRY_MS = 10
_RELEASE_RETRIES = 20


class GearHost(Protocol):
    """What this feature needs from the controller."""

    build_info: Any
    baseline_state: Any

    @property
    def build_load_pending(self) -> bool: ...

    @property
    def latest_request_id(self) -> int: ...

    def reload_with_worn_gear(self) -> bool: ...

    def show_capture_notice(self, capture_id: int | None, title: str, message: str) -> int: ...


@dataclass(frozen=True)
class _PendingChange:
    """A gear change whose reload has not finished: what was remembered before, and the slots scanned since (also when
    the item in them is the same)."""

    previous: EquippedGear
    capture_id: int | None
    slots: frozenset[str]


class EquippedGearFeature(QObject):
    """Owns the remembered gear and the "I'm wearing this" shortcut."""

    gear_changed = Signal()

    def __init__(
        self,
        *,
        settings: Any,
        host: GearHost,
        capture: PriceCheckCaptureCoordinator,
        hotkey: PriceCheckHotkeyController,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._host = host
        self._capture = capture
        self.hotkey = hotkey
        self._memory = GearMemory()
        #: The build file the memory belongs to, and what it held in each remembered slot when it was last loaded.
        self._build_path = ""
        self._saved: dict[str, dict[str, tuple[str, ...]]] = {}
        self._enabled = False
        self._running = False
        self._capture_id: int | None = None
        self._pending: _PendingChange | None = None
        self._notice_id = -1
        #: Why the shortcut is off, and why the last item could not be used or was forgotten (both shown in Settings).
        self.error = ""
        self.last_problem = ""
        hotkey.capture_requested.connect(self._on_hotkey)

    # --- Lifecycle ---------------------------------------------------------------------------------------------------

    def start(self) -> bool:
        ok = self._start()
        self.gear_changed.emit()  # Settings shows why the shortcut is off
        return ok

    def _start(self) -> bool:
        self._enabled = self._running = True
        chord = str(self._settings.equipped_item_hotkey or "")
        if not chord or chord in {self._settings.price_check_hotkey, self._settings.copied_item_hotkey}:
            self.error = COLLISION_MESSAGE
            logger.warning("equipped_item_hotkey_not_started reason=collision hotkey=%s", chord)
            return False
        ok = self.hotkey.start()
        self.error = "" if ok else (self.hotkey.hook.install_error or "The shortcut could not be started.")
        return ok

    def stop(self) -> None:
        self._running = False
        self.hotkey.stop()

    def reconfigure(self, chord: str) -> bool:
        """Use a new shortcut (already checked and stored by the caller)."""
        self.hotkey.stop()
        self.hotkey.reconfigure(chord)
        return self.start() if self._running else True

    # --- One key press -----------------------------------------------------------------------------------------------

    def owns_capture(self, capture_id: int) -> bool:
        return self._capture_id is not None and capture_id == self._capture_id

    def _on_hotkey(self, capture_id: int, anchor: object) -> None:
        self._begin_capture(int(capture_id), anchor if isinstance(anchor, tuple) else (0, 0), _RELEASE_RETRIES)

    def _begin_capture(self, capture_id: int, anchor: tuple[int, int], retries: int) -> None:
        if not self.hotkey.active:
            return
        held = hook_modifier_snapshot() or {}
        if retries > 0 and any(held.get(name) for name in ("shift", "alt", "win")):
            QTimer.singleShot(_RELEASE_RETRY_MS, self, lambda: self._begin_capture(capture_id, anchor, retries - 1))
            return
        # Before the capture starts: the game can answer while begin_capture is still running.
        self._capture_id = capture_id
        self._capture.begin_capture(anchor, request_id=capture_id)

    def on_capture_ready(self, capture_id: int, text: str, _anchor: object, _sequence: object) -> None:
        self._capture_id = None
        previous = self._memory.snapshot()
        try:
            result = self._memory.remember(RawItemInput.from_text(text).raw_text, now=time.monotonic())
        except GearError as exc:
            self._show(capture_id, "Not remembered", str(exc))
            return
        label = slot_label(result.slot)
        self.last_problem = ""
        # Not used although remembered: PoB refused it before. Pressing again tries it again and says so.
        retry = not self._host.build_load_pending and result.slot in self.unused_slots
        if not result.changed and not retry:
            self._show(
                capture_id, f"Already remembered: {label}", f"{result.name}\nItem Check compares with this item."
            )
            return
        logger.info("equipped_gear_remembered slot=%s moved=%s", result.slot, result.moved)
        self._commit(previous, capture_id, result.slot)
        self._show(capture_id, f"Remembered: {label}", self._remembered_text(result))

    def _remembered_text(self, result: RememberResult) -> str:
        lines = [result.name]
        if self._host.build_info.path:
            lines.append("Item Check now compares with this item.")
        else:
            lines.append("Item Check compares with it once a build is loaded.")
        if result.other_slot:
            lines.append(
                f"Do you wear it as {slot_label(result.other_slot)}? "
                f"Press {hotkey_display(self._settings.equipped_item_hotkey)} on it again."
            )
        return "\n".join(lines)

    # --- Applying a change -------------------------------------------------------------------------------------------

    def _commit(self, previous: EquippedGear, capture_id: int | None, slot: str) -> None:
        """Publish the memory and reload the build with it."""
        gear, slots = self._memory.snapshot(), {slot}
        if self._pending is not None:
            # Several quick presses replace each other's reload: go back to the gear the build last loaded with.
            previous, slots = self._pending.previous, slots | self._pending.slots
        changed = {name for name in SLOTS if previous.get(name) != gear.get(name)}
        slots |= changed
        for name in changed | {slot}:
            # The player just said what they wear, so only a save after the next load is newer than that.
            self._saved.pop(name, None)
        publish_gear(gear, previous)
        self._pending = None
        loading = self._host.reload_with_worn_gear()
        # The load may have read a newer save and forgotten other slots (before_build_load).
        dropped = [name for name in gear.slots if name not in self._memory.items]
        self._pending = (
            _PendingChange(previous.without(dropped), capture_id, frozenset(slots).difference(dropped))
            if loading else None
        )
        self.gear_changed.emit()

    def on_build_load_finished(self, ok: bool, _path: str, reason: str) -> None:
        """A build that does not load says nothing about the gear (it was tried without any, too): nothing is taken back.
        One that was rolled back to its last good version is loaded, with gear that fits."""
        if reason == BUILD_LOAD_SUPERSEDED or self._host.build_load_pending:
            return
        pending, self._pending = self._pending, None
        if pending is not None:
            if ok or self._host.build_info.is_ready:
                self._settle(pending)
            # The change is decided: from now on an item PoB refuses is left out, not swapped for the one before it.
            accept_used_gear(self._memory.snapshot())
        self.gear_changed.emit()

    def _settle(self, pending: _PendingChange) -> None:
        used, items = published_gear(), dict(self._memory.items)
        refused = [slot for slot in SLOTS if slot in pending.slots and slot in items and used.get(slot) != items[slot]]
        if not refused:
            revision = str(getattr(self._host.baseline_state, "source_revision", "") or "")
            if used and not gear_in_revision(revision):
                # This build has no place for remembered gear at all. Another one may, so it is kept.
                self._tell(
                    pending.capture_id,
                    "Saved build gear is used",
                    "The remembered items could not be put into this build. "
                    "Item Check compares with the gear saved in it.",
                )
            return
        lines = [f"{slot_label(slot)}: {item_name(items[slot])}" for slot in refused]
        kept = [slot for slot in refused if pending.previous.get(slot) == items[slot]]
        self._go_back(pending.previous, [slot for slot in refused if slot not in kept])
        self._tell(
            pending.capture_id,
            "Cannot be used in this build" if len(kept) == len(refused) else "Not remembered",
            "Path of Building could not equip this item. If it is an off-hand item, remember your main-hand weapon "
            "first.\n" + "\n".join(lines),
        )

    def _go_back(self, previous: EquippedGear, slots: list[str]) -> None:
        """Remember in ``slots`` what was remembered before. What the build is loaded with stays."""
        if not slots:
            return
        items = {name: raw for name, raw in self._memory.items.items() if name not in slots}
        items.update({name: raw for name, raw in previous.items if name in slots})
        self._memory.replace_all(EquippedGear.from_mapping(items))

    def on_worker_died_loading(self) -> None:
        """The PoB worker died while it loaded a change: the new worker must not get the same item again."""
        pending, self._pending = self._pending, None
        if pending is None:
            return
        self._memory.replace_all(pending.previous)
        publish_gear(pending.previous)
        self.gear_changed.emit()
        self._tell(
            pending.capture_id,
            "Not remembered",
            "Path of Building stopped while loading your build with this item, so the previous gear is used again.",
        )

    def _tell(self, capture_id: int | None, title: str, message: str) -> None:
        """Show an outcome that arrives after the confirmation, but never in place of a newer Item Check."""
        self.last_problem = f"{title}: {message}"
        if self._host.latest_request_id == self._notice_id:
            self._show(capture_id, title, message)

    def _show(self, capture_id: int | None, title: str, message: str) -> None:
        self._notice_id = self._host.show_capture_notice(capture_id, title, message)

    # --- Forgetting --------------------------------------------------------------------------------------------------

    def forget_all(self) -> None:
        """The player: compare with the gear saved in the build again."""
        self.forget(SLOTS)

    def forget(self, slots: Iterable[str]) -> None:
        """The player: compare with the saved item in these slots again."""
        published = publication()
        dropped = self._drop(slots)
        if not dropped:
            return
        self.last_problem = ""
        # An item the loaded build does not use needs no reload, unless a load that would try it is on the way.
        if self._host.build_load_pending or any(published.used.get(slot) for slot in dropped):
            if not self._host.reload_with_worn_gear():
                self._pending = None
        self.gear_changed.emit()

    def before_build_load(self, path: str, data: bytes) -> None:
        """A build file was read and is loaded next (UI thread): forget what it makes out of date."""
        if path != self._build_path:
            if self._build_path:
                self.before_build_switch()
            self._build_path = path
        if not self._memory.items:
            return
        saved = saved_items(data)
        changed = [
            slot for slot in self._memory.items
            if slot in self._saved and slot in saved and saved_item_changed(self._saved[slot], saved[slot])
        ]
        if changed:
            self._drop(changed)
            self.last_problem = "Forgotten, because your saved build has another item there now: " + ", ".join(
                slot_label(slot) for slot in changed
            )
        self._saved.update({slot: saved[slot] for slot in self._memory.items if slot in saved})
        self.gear_changed.emit()

    def before_build_switch(self) -> None:
        """Another build, loadout or item set is loaded next: it starts with its own gear."""
        if self._drop(SLOTS):
            self.last_problem = "Worn gear was forgotten, because another build, loadout or item set was selected."
            self.gear_changed.emit()

    def _drop(self, slots: Iterable[str]) -> list[str]:
        """Forget and publish, without a load. Returns the slots that were remembered."""
        dropped = [slot for slot in slots if slot in self._memory.items]
        if not dropped:
            return []
        for slot in dropped:
            self._memory.forget(slot)
            self._saved.pop(slot, None)
        # A change that is still loading must not bring the item back, nor the one before it.
        before = publication().before
        publish_gear(self._memory.snapshot(), before.without(dropped) if before is not None else None)
        if self._pending is not None:
            self._pending = replace(
                self._pending,
                previous=self._pending.previous.without(dropped),
                slots=self._pending.slots.difference(dropped),
            )
        logger.info("equipped_gear_forgotten slots=%s", ",".join(dropped))
        return dropped

    # --- For the overlay and Settings --------------------------------------------------------------------------------

    @property
    def unused_slots(self) -> tuple[str, ...]:
        """Remembered slots whose item the loaded build cannot use."""
        used = published_gear()
        return tuple(slot for slot, raw in self._memory.snapshot().items if used.get(slot) != raw)

    def worn_slots(self) -> tuple[str, ...]:
        """Slots in which the loaded build really holds the remembered item."""
        equipped = getattr(self._host.baseline_state, "equipped_items", None) or {}
        return worn_slots(published_gear(), equipped.get("raw") if isinstance(equipped, dict) else None)

    def overlay_info(self) -> dict[str, Any] | None:
        """Which compared items are really worn, for one Item Check result. None while the feature is not in use."""
        if not self._enabled:
            return None
        return {
            "slots": list(self.worn_slots()),
            "hotkey": hotkey_display(str(self._settings.equipped_item_hotkey or "")),
        }

    @property
    def remembered(self) -> EquippedGear:
        return self._memory.snapshot()
