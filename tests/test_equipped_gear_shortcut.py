""""I'm wearing this": one key press, one copy, and the loaded build compares with the worn item afterwards."""

from __future__ import annotations

import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

import exilelens.app.controller as controller_module
import exilelens.app.controller_gear as controller_gear
import exilelens.tree.mutations as tree_mutations
from exilelens.app.build_cache import BuildCache
from exilelens.app.build_state import BuildState
from exilelens.app.controller import EvaluationController
from exilelens.app.settings import AppSettings, load_settings, save_settings
from exilelens.equipped_gear import EquippedGear, publish_gear, published_gear
from exilelens.items.compact_tooltip import worn_gear_note
from exilelens.platform.windows import low_level_keyboard
from exilelens.platform.windows.hotkey_binding import HotkeyBinding
from exilelens.platform.windows.low_level_keyboard import LowLevelKeyboardHook
from tests.fake_engine import FakeEngine
from tests.test_equipped_gear import item
from tests.test_perf01_async_build_load import _minimal_snapshot, _pump

pytestmark = pytest.mark.itemcheck

BUILD = """<PathOfBuilding2><Build level="80"/><Items activeItemSet="1">
<Item id="1">
Rarity: RARE
Saved Helmet
Iron Hat
</Item>
<ItemSet id="1"><Slot name="Helmet" itemId="1"/></ItemSet></Items></PathOfBuilding2>"""


class GearEngine(FakeEngine):
    """Reports the equipment that is in the bytes it was given, except slots PoB refuses."""

    def __init__(self) -> None:
        super().__init__()
        self.refused: set[str] = set()
        self.data = b""
        self.fail_when_worn = False
        self.refused_text = "\0"
        self.broken_text = b"\0"

    def load_prepared_input(self, engine_input, context="MAP"):
        if self.broken_text in engine_input.data or self.fail_when_worn and b"Grim Mark" in engine_input.data:
            self.load_error = RuntimeError("PoB failed")
        try:
            result = super().load_prepared_input(engine_input, context=context)
        finally:
            self.load_error = None
        self.data = engine_input.data
        return result

    def get_equipment(self):
        root = ET.fromstring(self.data)
        items = {node.get("id"): node.text for node in root.iter("Item")}
        rows = [{"slot": "Charm 1", "raw": None}]
        for slot in root.iter("Slot"):
            raw = items.get(slot.get("itemId")) or ""
            refused = slot.get("name") in self.refused or self.refused_text in raw
            rows.append({"slot": slot.get("name"), "raw": None if refused else raw})
        return {"equipment": rows, "slots": []}


class Shell:
    def __init__(self, controller: EvaluationController, engine: GearEngine, build: Path) -> None:
        self.controller, self.engine, self.build = controller, engine, build
        self.gear = controller.equipped_gear
        self.notices: list[tuple[str, str]] = []
        self.checks: list[str] = []
        self.finished: list[tuple[bool, str, str]] = []
        controller.evaluation_notice.connect(lambda _id, title, text: self.notices.append((title, text)))
        controller.build_load_finished.connect(lambda *row: self.finished.append(row))

    def settle(self) -> None:
        idle = lambda: (  # noqa: E731
            self.controller.build_info.state in {BuildState.READY, BuildState.FAILED}
            and not self.controller.build_load_pending and self.gear._pending is None
        )
        assert _pump(idle)
        for _ in range(5):
            QApplication.instance().processEvents()
            time.sleep(0.002)
        assert _pump(idle)

    def load(self, path: Path | None = None) -> None:
        self.controller.load_build_async(str(path or self.build))
        self.settle()

    def save(self, *replacements: tuple[str, str]) -> None:
        """The player saves the build in PoB, and it is loaded again."""
        text = self.build.read_text(encoding="utf-8")
        for old, new in replacements:
            assert old in text
            text = text.replace(old, new)
        self.build.write_text(text, encoding="utf-8")
        self.load()

    def scan(self, text: str, capture_id: int = 7) -> None:
        self.gear._capture_id = capture_id
        self.controller.price_check_capture.capture_ready.emit(capture_id, text, (5, 6), 100)


@pytest.fixture
def shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    QApplication.instance() or QApplication([])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "app-data"))
    monkeypatch.setattr(tree_mutations, "load_tree_snapshot", _minimal_snapshot)
    build = tmp_path / "build.xml"
    build.write_text(BUILD, encoding="utf-8")
    controller = EvaluationController(
        AppSettings(context="MAP", pob_path=str(tmp_path / "pob")), build_cache=BuildCache(tmp_path / "cache")
    )
    engine = GearEngine()
    controller.lane.engine = engine  # type: ignore[assignment]
    controller.equipped_gear._enabled = True
    monkeypatch.setattr(
        controller.price, "on_capture_ready", lambda _id, text, _anchor, _seq: result.checks.append(text)
    )
    result = Shell(controller, engine, build)
    try:
        yield result
    finally:
        controller.shutdown()
        publish_gear(EquippedGear())


def test_a_scanned_item_is_loaded_and_shown_as_worn(shell: Shell) -> None:
    shell.load()
    assert shell.gear.overlay_info() == {"slots": [], "hotkey": "Alt + E"}
    helmet = item("Helmets")
    shell.scan(helmet.replace("\n", "\r\n"))
    assert shell.notices[0][0] == "Remembered: Helmet"
    assert shell.controller.build_info.state is BuildState.RELOADING  # at once: a check pressed now waits for it
    shell.settle()
    assert shell.checks == [] and b"Grim Mark" in shell.engine.data
    assert shell.gear.worn_slots() == ("Helmet",)
    assert shell.gear.remembered.get("Helmet") == helmet
    assert shell.build.read_text(encoding="utf-8") == BUILD
    assert len(shell.notices) == 1


def test_an_item_check_capture_still_goes_to_item_check(shell: Shell) -> None:
    shell.gear._capture_id = 3
    shell.controller.price_check_capture.capture_ready.emit(4, item("Helmets"), (5, 6), 100)
    assert len(shell.checks) == 1 and shell.notices == [] and not published_gear()


def test_scanning_the_same_item_again_loads_nothing(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Helmets"))
    shell.settle()
    loads = len(shell.engine.load_calls)
    shell.scan(item("Helmets"))
    assert shell.notices[-1][0] == "Already remembered: Helmet" and len(shell.engine.load_calls) == loads


def test_a_jewel_is_refused(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Jewels"))
    assert shell.notices[-1][0] == "Not remembered" and not published_gear()


def test_an_item_pob_does_not_equip_is_forgotten_and_the_player_is_told(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Helmets"))
    shell.settle()
    shell.engine.refused = {"Weapon 2"}
    shell.scan(item("Shields", "Odd Shield"))
    shell.settle()
    assert "Odd Shield" in shell.notices[-1][1] and shell.notices[-1][0] == "Not remembered"
    assert published_gear().slots == shell.gear.remembered.slots == shell.gear.worn_slots() == ("Helmet",)
    assert b"Odd Shield" not in shell.engine.data


def test_a_build_that_no_longer_loads_goes_back_to_the_previous_gear(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Boots", "Fine Boots"))
    shell.settle()
    shell.engine.fail_when_worn = True
    shell.scan(item("Helmets"))
    shell.settle()
    assert shell.notices[-1][0] == "Not remembered"
    assert published_gear().slots == shell.gear.remembered.slots == ("Boots",)
    assert shell.controller.build_info.state is BuildState.READY and shell.gear.worn_slots() == ("Boots",)


def test_a_refused_first_item_does_not_empty_the_saved_slot(shell: Shell) -> None:
    shell.load()
    shell.engine.refused = {"Weapon 2"}
    shell.scan(item("Shields", "Odd Shield"))
    shell.settle()
    assert shell.notices[-1][0] == "Not remembered"
    assert not published_gear() and not shell.gear.remembered and b"Odd Shield" not in shell.engine.data


def test_a_refused_item_gives_the_slot_back_to_the_one_before(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Helmets", "Good Helmet"))
    shell.settle()
    shell.engine.refused_text = "Odd Helmet"
    shell.scan(item("Helmets", "Odd Helmet"))
    shell.settle()
    assert shell.notices[-1][0] == "Not remembered" and shell.gear.worn_slots() == ("Helmet",)
    assert "Good Helmet" in shell.gear.remembered.get("Helmet")


def test_an_older_item_the_build_cannot_use_is_kept_but_left_out(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Shields", "Odd Shield"))
    shell.settle()
    shell.engine.refused = {"Weapon 2"}
    shell.scan(item("Helmets"))
    shell.settle()
    assert shell.notices[-1][0] == "Remembered: Helmet"
    assert shell.gear.unused_slots == ("Weapon 2",) and published_gear().slots == ("Helmet",)
    assert shell.gear.remembered.slots == ("Weapon 2", "Helmet")
    shell.scan(item("Shields", "Odd Shield"))  # tried again on request, and refused again
    shell.settle()
    assert shell.notices[-1][0] == "Cannot be used in this build" and published_gear().slots == ("Helmet",)
    assert "Weapon 2" in shell.gear.remembered.slots
    shell.engine.refused = set()
    shell.load()  # this build can use it now
    assert set(shell.gear.worn_slots()) == {"Weapon 2", "Helmet"} and shell.gear.unused_slots == ()


def test_items_refused_one_after_the_other_end_the_load(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Shields", "Odd Shield"))
    shell.settle()
    shell.scan(item("Boots"))
    shell.settle()
    shell.engine.refused = {"Weapon 2", "Boots", "Helmet"}
    before = len(shell.engine.load_calls)
    shell.scan(item("Helmets"))
    shell.settle()
    assert len(shell.engine.load_calls) - before <= 4 and len(shell.finished) == 4
    assert set(shell.gear.unused_slots) == {"Weapon 2", "Boots"} and not published_gear()


def test_scanning_on_a_build_that_does_not_load_keeps_the_item(shell: Shell) -> None:
    shell.load()
    shell.engine.broken_text = b"PathOfBuilding2"
    shell.scan(item("Helmets"))
    shell.settle()
    assert shell.gear.remembered.slots == ("Helmet",) and "Not remembered" not in [row[0] for row in shell.notices]
    shell.engine.broken_text = b"\0"
    shell.load()
    assert shell.gear.worn_slots() == ("Helmet",)


def test_an_outcome_never_replaces_a_newer_item_check(shell: Shell) -> None:
    shell.load()
    shell.engine.refused = {"Helmet"}
    shell.engine.hold = threading.Event()
    shell.scan(item("Helmets"))
    before = len(shell.finished)
    check = shell.controller.submit_clipboard_text(item("Boots"))
    shell.engine.hold.set()
    shell.settle()
    assert len(shell.finished) == before + 1  # one load: nothing after it could drop the waiting check
    assert check == shell.controller.latest_request_id
    assert [row[0] for row in shell.notices] == ["Remembered: Helmet"]
    assert "Not remembered" in shell.gear.last_problem and not shell.gear.remembered.slots


def test_an_item_from_before_does_not_come_back_after_the_change_is_settled(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Helmets", "Old Helmet"))
    shell.settle()
    shell.scan(item("Helmets", "New Helmet"))
    shell.settle()
    shell.engine.refused_text = "New Helmet"
    shell.load()
    assert not published_gear() and "New Helmet" in shell.gear.remembered.get("Helmet")


def test_a_dead_worker_is_restored_with_the_gear_from_before(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Boots"))
    shell.settle()
    shell.engine.hold = threading.Event()
    shell.scan(item("Helmets"))
    shell.gear.on_worker_died_loading()
    assert published_gear().slots == shell.gear.remembered.slots == ("Boots",)
    assert shell.notices[-1][0] == "Not remembered"
    shell.engine.hold.set()


def test_scanning_while_the_engine_is_down_does_not_fail_the_build(shell: Shell) -> None:
    shell.load()
    shell.controller.lane.engine = None
    shell.scan(item("Helmets"))
    assert shell.controller.build_info.state is BuildState.READY and published_gear().slots == ("Helmet",)
    shell.controller.lane.engine = shell.engine


def test_the_confirmation_shows_copied_markup_as_text(shell: Shell) -> None:
    from PySide6.QtCore import Qt

    from exilelens.ui.overlay_presentation import ItemOverlayPanel

    panel = ItemOverlayPanel()
    panel.show_notice("<b>x</b>", "<img src='y'>")
    assert panel._error.textFormat() == panel._name.textFormat() == Qt.TextFormat.PlainText
    panel.close()


def test_quick_presses_keep_every_item(shell: Shell) -> None:
    shell.load()
    shell.engine.hold = threading.Event()
    for number, (cls, _slot) in enumerate([("Helmets", ""), ("Boots", ""), ("Gloves", ""), ("Belts", "")]):
        shell.scan(item(cls), capture_id=20 + number)
    shell.engine.hold.set()
    shell.settle()
    assert shell.gear.worn_slots() == ("Helmet", "Gloves", "Boots", "Belt")


def test_a_build_without_item_sets_keeps_the_memory_and_says_what_is_compared(shell: Shell) -> None:
    shell.build.write_text("<PathOfBuilding2><Items/></PathOfBuilding2>", encoding="utf-8")
    shell.load()
    shell.scan(item("Helmets"))
    shell.settle()
    assert shell.notices[-1][0] == "Saved build gear is used"
    assert shell.gear.remembered.slots == ("Helmet",) and shell.gear.worn_slots() == ()


def test_gear_can_be_scanned_before_a_build_is_loaded_and_forgotten_again(shell: Shell) -> None:
    shell.scan(item("Helmets"))
    assert "once a build is loaded" in shell.notices[-1][1]
    shell.load()
    assert shell.gear.worn_slots() == ("Helmet",)
    shell.gear.forget_all()
    shell.settle()
    assert shell.gear.worn_slots() == () and b"Grim Mark" not in shell.engine.data and not shell.gear.remembered


# --- forgetting ---------------------------------------------------------------------------------------------------------


def test_a_restart_starts_with_the_saved_gear(shell: Shell, tmp_path: Path) -> None:
    shell.load()
    shell.scan(item("Helmets"))
    shell.settle()
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert not [path for path in files if b"Grim Mark" in path.read_bytes()]  # nothing a later start could read
    again = EvaluationController(shell.controller.settings, build_cache=BuildCache(tmp_path / "cache2"))
    assert not again.equipped_gear.remembered
    again.shutdown()


def test_another_build_starts_with_its_own_gear(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Helmets"))
    shell.settle()
    other = shell.build.with_name("other.xml")
    other.write_text(BUILD, encoding="utf-8")
    loads = len(shell.engine.load_calls)
    shell.load(other)
    assert not shell.gear.remembered and not published_gear() and b"Grim Mark" not in shell.engine.data
    assert len(shell.engine.load_calls) == loads + 1 and "another build" in shell.gear.last_problem
    shell.load()  # and it does not come back with the first one
    assert not shell.gear.remembered


@pytest.mark.parametrize("switch", ["loadout", "item set"])
def test_another_loadout_or_item_set_starts_with_its_own_gear(shell: Shell, switch: str) -> None:
    shell.load()
    shell.scan(item("Helmets"))
    shell.settle()
    if switch == "loadout":
        shell.controller.set_active_loadout("Second")
    else:
        shell.controller.set_active_item_set("2", follow_loadout=False)
    assert not published_gear()
    shell.settle()
    assert not shell.gear.remembered and shell.gear.worn_slots() == () and b"Grim Mark" not in shell.engine.data


def test_loading_the_same_build_again_keeps_the_gear(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Helmets"))
    shell.settle()
    shell.load()
    shell.controller.set_context("BOSS")
    shell.settle()
    shell.save(('level="80"', 'level="81"'))
    assert shell.gear.worn_slots() == ("Helmet",) and shell.gear.last_problem == ""


def test_a_newer_saved_item_replaces_the_worn_one_in_its_slot_only(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Helmets"))
    shell.settle()
    shell.scan(item("Boots", "Fine Boots"))
    shell.settle()
    loads = len(shell.engine.load_calls)
    shell.save(("Saved Helmet", "Newer Helmet"))
    assert shell.gear.remembered.slots == shell.gear.worn_slots() == ("Boots",)
    assert b"Newer Helmet" in shell.engine.data and b"Grim Mark" not in shell.engine.data
    assert len(shell.engine.load_calls) == loads + 1  # never loaded with the old item first
    assert "Helmet" in shell.gear.last_problem and "Boots" not in shell.gear.last_problem


def test_a_save_from_before_the_key_press_does_not_forget_the_item(shell: Shell) -> None:
    shell.load()
    shell.build.write_text(BUILD.replace("Saved Helmet", "Newer Helmet"), encoding="utf-8")  # not loaded yet
    shell.scan(item("Helmets"))
    shell.settle()
    assert shell.gear.worn_slots() == ("Helmet",)
    shell.save(("Newer Helmet", "Newest Helmet"))
    assert not shell.gear.remembered


def test_a_save_read_by_a_key_press_forgets_the_other_slot(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Helmets"))
    shell.settle()
    shell.build.write_text(BUILD.replace("Saved Helmet", "Newer Helmet"), encoding="utf-8")
    shell.engine.refused = {"Boots"}
    shell.scan(item("Boots"))
    shell.settle()
    assert not shell.gear.remembered and b"Newer Helmet" in shell.engine.data and b"Grim Mark" not in shell.engine.data


def test_a_forgotten_item_does_not_come_back_when_its_replacement_kills_the_worker(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Helmets", "First Helmet"))
    shell.settle()
    shell.engine.hold = threading.Event()
    shell.scan(item("Boots"))
    shell.gear.forget(("Helmet",))
    shell.gear.on_worker_died_loading()
    assert not shell.gear.remembered and not published_gear()
    shell.engine.hold.set()


def test_an_item_marked_after_pob_was_updated_is_used_on_the_new_worker(
    shell: Shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The load for the item finds an updated PoB: the worker is replaced, and the app loads the build on the new one."""
    controller, new = shell.controller, GearEngine()
    monkeypatch.setattr(controller_module, "validate_pob_path", lambda _config: None)
    monkeypatch.setattr(controller_module, "Engine", lambda *_args, **_kwargs: new)
    controller.engine_ready.connect(lambda: controller.load_build_async(controller.settings.build_path))
    shell.load()
    shell.scan(item("Boots", "Fine Boots"))
    shell.settle()
    shell.build.write_text(BUILD.replace("Saved Helmet", "Newer Helmet"), encoding="utf-8")
    shell.engine.kill = lambda: None  # type: ignore[attr-defined]
    shell.engine.pob_updated_on_disk = lambda: True  # type: ignore[attr-defined]
    shell.scan(item("Helmets"))
    shell.settle()
    assert controller.lane.engine is new and b"Grim Mark" in new.data and b"Fine Boots" in new.data
    assert set(shell.gear.worn_slots()) == {"Helmet", "Boots"} and shell.gear.last_problem == ""


def test_one_item_can_be_forgotten(shell: Shell) -> None:
    shell.load()
    for cls in ("Helmets", "Boots"):
        shell.scan(item(cls, f"Worn {cls}"))
        shell.settle()
    shell.gear.forget(("Helmet",))
    shell.settle()
    assert shell.gear.remembered.slots == shell.gear.worn_slots() == ("Boots",)
    assert b"Worn Helmets" not in shell.engine.data and b"Worn Boots" in shell.engine.data
    loads = len(shell.engine.load_calls)
    shell.gear.forget(("Helmet",))
    assert len(shell.engine.load_calls) == loads


def test_settings_names_each_item_and_forgets_it(shell: Shell) -> None:
    from PySide6.QtWidgets import QLabel, QPushButton

    from exilelens.ui.dashboard_pages import SettingsPage

    page = SettingsPage(shell.controller.settings, shell.controller)
    try:
        def rows() -> list[str]:
            host = page._worn_items_layout
            return [host.itemAt(index).widget().findChild(QLabel).text() for index in range(host.count())]

        assert rows() == [] and not page._forget_gear_btn.isEnabled()
        shell.load()
        shell.scan(item("Helmets", "<b>Grim</b>"))
        shell.scan(item("Boots", "Fine Boots"))
        shell.settle()
        assert rows() == ["Helmet: <b>Grim</b>, Iron Thing", "Boots: Fine Boots, Iron Thing"]
        page._worn_items_layout.itemAt(0).widget().findChild(QPushButton, "forgetWornItem").click()
        shell.settle()
        assert rows() == ["Boots: Fine Boots, Iron Thing"] and shell.gear.worn_slots() == ("Boots",)
        page._forget_gear_btn.click()
        shell.settle()
        assert rows() == [] and not shell.gear.remembered and "Nothing remembered" in page._equipped_status.text()
    finally:
        page.deleteLater()


# --- the shortcut itself ------------------------------------------------------------------------------------------------


def test_one_press_starts_one_capture_and_waits_until_the_keys_are_up(shell: Shell, monkeypatch) -> None:
    started: list[tuple[tuple[int, int], int]] = []
    monkeypatch.setattr(
        shell.controller.price_check_capture, "begin_capture",
        lambda anchor, *, request_id: started.append((anchor, request_id)) or request_id,
    )
    held = [{"alt": True}, {"alt": True}, {"alt": False}]
    monkeypatch.setattr(controller_gear, "hook_modifier_snapshot", lambda: held.pop(0) if held else {})
    shell.gear.hotkey._active = True
    shell.gear.hotkey.capture_requested.emit(12, (3, 4))
    assert started == []
    assert _pump(lambda: bool(started), timeout=3)
    assert started == [((3, 4), 12)] and shell.gear.owns_capture(12) and not shell.gear.owns_capture(11)
    shell.gear.hotkey._active = False
    shell.gear.hotkey.capture_requested.emit(13, (3, 4))
    assert len(started) == 1


def test_both_shortcuts_number_their_captures_together(shell: Shell) -> None:
    first, second = shell.controller.price_check_hotkey, shell.gear.hotkey
    ids = [first._next_capture_id(), second._next_capture_id(), first._next_capture_id()]
    assert len(set(ids)) == 3


def test_the_shortcut_does_not_start_on_a_chord_that_is_taken(shell: Shell, monkeypatch) -> None:
    starts: list[bool] = []
    monkeypatch.setattr(shell.gear.hotkey, "start", lambda: starts.append(True) or True)
    shell.controller.settings.equipped_item_hotkey = shell.controller.settings.price_check_hotkey
    assert shell.gear.start() is False and shell.gear.error == controller_gear.COLLISION_MESSAGE and not starts
    shell.controller.settings.equipped_item_hotkey = "alt+f6"
    assert shell.gear.reconfigure("alt+f6") is True and starts == [True] and shell.gear.error == ""


def test_a_second_hook_leaves_the_item_check_state_alone(monkeypatch) -> None:
    monkeypatch.setattr(low_level_keyboard, "user32", None)
    marker = object()
    monkeypatch.setattr(low_level_keyboard, "_ACTIVE_CHORD_TRACKER", marker)
    notes: list[str] = []
    monkeypatch.setattr(low_level_keyboard, "note_foreign_ctrl_c_copy", notes.append)
    hook = LowLevelKeyboardHook(HotkeyBinding.parse("alt+e"), primary=False)
    hook.start()
    assert low_level_keyboard._ACTIVE_CHORD_TRACKER is marker
    hook.process_key_event(vk=0xA2, is_down=True, poe_foreground=True)
    hook.process_key_event(vk=0x43, is_down=True, poe_foreground=True)
    assert notes == []
    LowLevelKeyboardHook(HotkeyBinding.parse("alt+c")).start()
    assert low_level_keyboard._ACTIVE_CHORD_TRACKER is not marker


def test_the_chord_fires_only_in_the_game() -> None:
    hook = LowLevelKeyboardHook(HotkeyBinding.parse("alt+e"), primary=False)
    fired: list[bool] = []
    hook.triggered.connect(lambda: fired.append(True))
    hook.process_key_event(vk=0xA4, is_down=True, poe_foreground=False)
    assert hook.process_key_event(vk=0x45, is_down=True, poe_foreground=False).consume is False and not fired
    hook.process_key_event(vk=0x45, is_down=False, poe_foreground=False)
    assert hook.process_key_event(vk=0x45, is_down=True, poe_foreground=True).consume is True and fired == [True]


# --- settings and words -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("item_check", "stored", "expected"), [
    ("alt+c", None, "alt+e"), ("alt+c", "ctrl+f9", "ctrl+f9"), ("alt+e", "alt+e", "alt+shift+e"),
    ("alt+c", "e", "alt+e"), ("alt+c", 5, "alt+e"),
])
def test_the_stored_chord_never_collides(tmp_path, monkeypatch, item_check, stored, expected) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    settings = AppSettings(price_check_hotkey=item_check)
    settings.equipped_item_hotkey = stored
    save_settings(settings)
    assert load_settings().equipped_item_hotkey == expected


def test_the_label_says_whether_the_compared_item_is_worn() -> None:
    info = {"slots": ["Helmet"], "hotkey": "Alt + E"}
    assert worn_gear_note(info, "Helmet") == "worn"
    assert worn_gear_note(info, "Ring 1") == "from saved build, press Alt + E on the one you wear"
    assert worn_gear_note(info, "Jewel 11184") == worn_gear_note(None, "Helmet") == worn_gear_note(info, "") == ""


def test_weapons_follow_the_set_pob_calculates_the_loadout_in(shell: Shell) -> None:
    """The file says set 1, but the selected loadout calculates its main skill in set 2."""
    def equipment():
        root = ET.fromstring(shell.engine.data)
        items = {node.get("id"): node.text for node in root.iter("Item")}
        raw = {slot.get("name"): items.get(slot.get("itemId")) for slot in root.iter("Slot")}
        return {"equipment": [{"slot": "Weapon 1", "physical_slot": "Weapon 1 Swap", "raw": raw.get("Weapon 1 Swap")}]}

    shell.engine.get_equipment = equipment  # type: ignore[method-assign]
    shell.load()
    shell.scan(item("Bows"))
    shell.settle()
    assert shell.gear.worn_slots() == ("Weapon 1",) and shell.gear.unused_slots == ()
    assert [row[0] for row in shell.notices] == ["Remembered: Main hand"]


def test_forgetting_includes_an_item_the_build_does_not_use(shell: Shell) -> None:
    shell.load()
    shell.scan(item("Shields", "Odd Shield"))
    shell.settle()
    shell.engine.refused = {"Weapon 2"}
    shell.load()
    assert shell.gear.unused_slots == ("Weapon 2",)
    shell.gear.forget_all()
    shell.engine.refused = set()
    shell.load()
    assert b"Odd Shield" not in shell.engine.data and not published_gear()


def test_a_failure_that_happens_once_is_not_the_items_fault(shell: Shell) -> None:
    shell.load()
    metrics, failures = shell.engine.get_metrics, [RuntimeError("once")]

    def get_metrics(*args, **kwargs):
        if failures:
            raise failures.pop()
        return metrics(*args, **kwargs)

    shell.engine.get_metrics = get_metrics  # type: ignore[method-assign]
    shell.scan(item("Helmets"))
    shell.settle()
    assert not failures and shell.gear.worn_slots() == shell.gear.remembered.slots == ("Helmet",)
    assert len(shell.notices) == 1
