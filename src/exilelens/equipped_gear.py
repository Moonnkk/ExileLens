"""The gear the player really wears, remembered from item text they copied in the game (no Qt).

A saved Path of Building build only knows the gear it was saved with. The player presses the "I'm wearing this" shortcut
on an equipped item; its text is remembered per slot (``GearMemory``) and written into the bytes the PoB worker loads
(``apply_to_build_xml``). The player's own build file is read, never written. Because the gear is part of the loaded
bytes and of the revision token, every baseline, fingerprint and cache in the app describes the same equipment.

Level, passive tree, skills, flasks, charms and jewels still come from the saved build.

Remembered items are kept in memory only. They are forgotten when ExileLens closes, with another build, loadout or item
set, and slot by slot when the saved build gets another item there (``saved_items``): what is newer always wins.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from typing import Mapping
from xml.parsers import expat
from xml.sax.saxutils import escape

#: A second press on the same item within this time moves it to the other slot of a pair (Ring 2, off-hand).
MOVE_WINDOW_S = 10.0

MAIN_HAND = "Weapon 1"
OFF_HAND = "Weapon 2"
SLOTS = (
    MAIN_HAND, OFF_HAND, "Helmet", "Body Armour", "Gloves", "Boots", "Amulet", "Ring 1", "Ring 2", "Belt",
)
_SLOT_LABELS = {MAIN_HAND: "Main hand", OFF_HAND: "Off-hand"}

_ONE_SLOT = {
    "helmets": "Helmet",
    "body armours": "Body Armour",
    "gloves": "Gloves",
    "boots": "Boots",
    "amulets": "Amulet",
    "belts": "Belt",
}
_ONE_HAND = frozenset({
    "wands", "sceptres", "spears", "flails", "claws", "daggers", "one hand maces", "one hand swords", "one hand axes",
})
_TWO_HAND = frozenset({
    "bows", "crossbows", "staves", "quarterstaves", "talismans", "two hand maces", "two hand swords", "two hand axes",
})
_OFF_HAND = frozenset({"quivers", "shields", "bucklers", "foci"})

#: Characters XML 1.0 cannot carry. PoB would reject the whole build over one of them.
_XML_ILLEGAL = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


class GearError(ValueError):
    """The item cannot be remembered; the message is written for the player."""


class GearApplyError(ValueError):
    """The remembered gear could not be written into this build's XML."""


def slot_label(slot: str) -> str:
    return _SLOT_LABELS.get(slot, slot)


def _lines(text: str) -> list[str]:
    return [line.strip() for line in str(text or "").splitlines() if line.strip()]


def item_class(text: str) -> str:
    """Lower-case item class of an English game copy, "" when it has none."""
    lines = _lines(text)
    if not lines or not lines[0].startswith("Item Class:"):
        return ""
    return lines[0].split(":", 1)[1].strip().lower()


def item_name(text: str) -> str:
    """"Corpse Impaler, Fire Quiver" from a game copy (the lines between the rarity and the first separator)."""
    names: list[str] = []
    seen_rarity = False
    for line in _lines(text):
        if line.startswith("Rarity:"):
            seen_rarity = True
        elif seen_rarity:
            if line.startswith("--"):
                break
            names.append(line)
    return ", ".join(names[:2])


def possible_slots(text: str) -> tuple[str, ...]:
    """Slots an item of this class can be worn in; the first one is the usual one. () when it is not remembered."""
    cls = item_class(text)
    if cls in _ONE_SLOT:
        return (_ONE_SLOT[cls],)
    if cls == "rings":
        return ("Ring 1", "Ring 2")
    if cls in _TWO_HAND:
        return (MAIN_HAND,)
    if cls in _ONE_HAND:
        return (MAIN_HAND, OFF_HAND)
    if cls in _OFF_HAND:
        return (OFF_HAND,)
    return ()


def clean_item_text(text: str) -> str:
    """Item text as it is stored: unix line ends, no characters XML cannot carry, no outer blank lines."""
    unix = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    # PoB's XML reader needs quadratic time for a long run of blanks inside an item.
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in _XML_ILLEGAL.sub("", unix).split("\n"))
    return "\n".join(lines).strip()


def _is_item(text: str) -> bool:
    """The same recognition (size, line and header limits included) every checked item goes through."""
    from exilelens.items.recognition import is_probable_poe2_item  # the items package imports the engine side

    return is_probable_poe2_item(text).recognized


@dataclass(frozen=True)
class EquippedGear:
    """An immutable set of remembered items: safe to hand to the PoB lane thread."""

    items: tuple[tuple[str, str], ...] = ()
    #: The weapon set the weapons are written into; 0: the one the build file says the main skill is calculated in.
    weapon_set: int = 0

    @classmethod
    def from_mapping(cls, items: Mapping[str, str]) -> EquippedGear:
        return cls(tuple((slot, items[slot]) for slot in SLOTS if slot in items))

    def __bool__(self) -> bool:
        return bool(self.items)

    @property
    def slots(self) -> tuple[str, ...]:
        return tuple(slot for slot, _raw in self.items)

    def get(self, slot: str) -> str:
        return dict(self.items).get(slot, "")

    def without(self, slots: Collection[str]) -> EquippedGear:
        return replace(self, items=tuple(row for row in self.items if row[0] not in slots))

    @property
    def token(self) -> str:
        """Identity of this gear for build revisions; "" without any, so builds keep their usual revision."""
        if not self.items:
            return ""
        payload = json.dumps([self.items, self.weapon_set], ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# --- What the player scanned ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RememberResult:
    slot: str
    name: str
    changed: bool
    #: Slot a second press would move the item to, "" when there is no choice.
    other_slot: str = ""
    moved: bool = False


@dataclass
class _LastPlacement:
    slot: str
    text: str
    before: dict[str, str]
    at: float


@dataclass
class GearMemory:
    """Which item is remembered in which slot, and where a new one goes."""

    items: dict[str, str] = field(default_factory=dict)
    _last: _LastPlacement | None = None

    def snapshot(self) -> EquippedGear:
        return EquippedGear.from_mapping(self.items)

    def replace_all(self, gear: EquippedGear) -> None:
        self.items = dict(gear.items)
        self._last = None

    def forget(self, slot: str) -> None:
        self.items.pop(slot, None)
        self._last = None

    def remember(self, text: str, *, now: float) -> RememberResult:
        """Put an item the player wears into its slot. Raises ``GearError`` with a message for the player."""
        raw = clean_item_text(text)
        if not _is_item(raw):
            raise GearError("That is not an item. Hover something you wear and press the shortcut again.")
        slots = possible_slots(raw)
        if not slots:
            raise GearError(
                "Only weapons, armour, rings, amulets and belts can be remembered. "
                "Jewels, flasks and charms come from your saved build."
            )
        name = item_name(raw)
        last, self._last = self._last, None
        if len(slots) == 2:
            first, second = slots
            if last is not None and last.text == raw and now - last.at <= MOVE_WINDOW_S and last.slot == first:
                # Pressed again on the same item: it belongs in the other slot; the first one gets its old item back.
                items = dict(last.before)
                items[second] = raw
                self.items = items
                return RememberResult(second, name, changed=True, moved=True)
            for slot in slots:
                if self.items.get(slot) == raw:
                    return RememberResult(slot, name, changed=False)
            slot = first
            if first == "Ring 1" and first in self.items and second not in self.items:
                slot = second
        else:
            slot = slots[0]
            if self.items.get(slot) == raw:
                return RememberResult(slot, name, changed=False)
        before = dict(self.items)
        self.items[slot] = raw
        other = slots[1] if len(slots) == 2 and slot == slots[0] else ""
        if other:
            self._last = _LastPlacement(slot, raw, before, now)
        return RememberResult(slot, name, changed=True, other_slot=other)


# --- Into the build the worker loads ----------------------------------------------------------------------------------


@dataclass
class _ItemSet:
    start: int
    end: int = -1
    weapon_set: int = 1
    slots: dict[str, int] = field(default_factory=dict)


@dataclass
class _ItemsLayout:
    """``main_group_sets``: weapon sets the main skill's gem group may be used in (all of them unless it is locked)."""

    start: int = -1
    main_group_sets: tuple[int, ...] = (1, 2, 3)
    max_item_id: int = 0
    item_sets: list[_ItemSet] = field(default_factory=list)


def _int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except ValueError:
        return default


def _group_weapon_sets(attrs: Mapping[str, str]) -> tuple[int, ...]:
    """The weapon sets a gem group is enabled in, read as PoB's SkillsTab does."""
    allowed = {number: attrs.get(f"set{number}", "true") == "true" for number in (1, 2, 3)}
    if "set3" not in attrs:
        allowed[3] = allowed[1] and allowed[2]
    return tuple(number for number, on in allowed.items() if on)


def _items_layout(data: bytes) -> _ItemsLayout:
    """Byte offsets of the tags to change.

    The build is spliced, not re-serialized: an XML writer would turn the line breaks PoB keeps inside attributes
    (custom modifiers in the Config tab) into spaces and so change the build.
    """
    layout = _ItemsLayout()
    parser = expat.ParserCreate()
    path: list[str] = []
    main_group, active_skill_set, skill_set = 1, "", ""
    groups: dict[str, list[tuple[int, ...]]] = {}

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal main_group, active_skill_set, skill_set
        path.append(name)
        depth = len(path)
        index = parser.CurrentByteIndex
        if depth == 2 and name == "Build":
            main_group = _int(attrs.get("mainSocketGroup"), 1)
        elif depth == 2 and name == "Skills":
            active_skill_set = attrs.get("activeSkillSet", "1")
            skill_set = active_skill_set  # builds without skill sets keep their groups directly in here
        elif depth == 3 and name == "SkillSet":
            skill_set = attrs.get("id", "1")
        elif name == "Skill" and path[1] == "Skills":
            groups.setdefault(skill_set, []).append(_group_weapon_sets(attrs))
        if depth == 2 and name == "Items" and layout.start < 0:
            layout.start = index
        elif layout.start < 0 or depth < 3 or path[1] != "Items":
            return
        elif depth == 3 and name == "Item":
            layout.max_item_id = max(layout.max_item_id, _int(attrs.get("id"), 0))
        elif depth == 3 and name == "ItemSet":
            fallback = 2 if attrs.get("useSecondWeaponSet") == "true" else 1
            layout.item_sets.append(_ItemSet(index, weapon_set=_int(attrs.get("weaponSet"), fallback)))
        elif depth == 4 and name == "Slot" and path[2] == "ItemSet":
            layout.item_sets[-1].slots[attrs.get("name", "")] = index

    def end(name: str) -> None:
        if len(path) == 3 and name == "ItemSet" and path[1] == "Items" and layout.item_sets:
            layout.item_sets[-1].end = parser.CurrentByteIndex
        path.pop()

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        raise GearApplyError(f"the build is not valid XML ({exc})") from exc
    active_groups = groups.get(active_skill_set, [])
    if 1 <= main_group <= len(active_groups):
        layout.main_group_sets = active_groups[main_group - 1]
    if layout.start < 0:
        raise GearApplyError("the build has no Items section")
    if not layout.item_sets:
        raise GearApplyError("the build has no item set")
    return layout


def _tag_end(data: bytes, start: int, name: bytes) -> int:
    """Offset just behind the ``>`` of the start tag at ``start`` (a ``>`` inside an attribute value is not it)."""
    if not data.startswith(b"<" + name, start):
        raise GearApplyError("the build's encoding is not supported")
    quote = 0
    for index in range(start, len(data)):
        char = data[index]
        if quote:
            if char == quote:
                quote = 0
        elif char in b"\"'":
            quote = char
        elif char == ord(">"):
            return index + 1
    raise GearApplyError("unterminated tag")


def _physical_slot(slot: str, weapon_set: int) -> str:
    """PoB keeps the weapons of each weapon set in their own slots."""
    if slot in (MAIN_HAND, OFF_HAND):
        return slot + {2: " Swap", 3: " Set 3"}.get(weapon_set, "")
    return slot


def weapon_set_of(physical_slot: str) -> int:
    """The weapon set a PoB weapon slot belongs to, 0 when it is none."""
    for weapon_set in (1, 2, 3):
        if physical_slot in (_physical_slot(MAIN_HAND, weapon_set), _physical_slot(OFF_HAND, weapon_set)):
            return weapon_set
    return 0


#: What PoB rewrites in an item that stays the same: empty affixes and tags of a crafted item when it saves, and the number
#: the game gives an item when it is imported. A roll ("{range:0.5}") is part of the item.
_POB_BOOKKEEPING = re.compile(r"^[ \t]*(?:(?:Prefix|Suffix):[ \t]*None|Unique ID:.*)[ \t]*$|\{(?!range:)[^{}\n]*\}", re.MULTILINE)


def saved_items(data: bytes) -> dict[str, dict[str, tuple[str, ...]]]:
    """Which items the saved build has: per slot, for each item set and for the active one ("active").

    A weapon slot holds the weapons of all weapon sets. {} when the build cannot be read; its load reports that.
    """
    texts: dict[str, str] = {}
    sets: dict[str, dict[str, str]] = {}
    path: list[str] = []
    parts: list[str] = []
    active, item_id, set_id = "", "", ""

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal active, item_id, set_id
        path.append(name)
        if len(path) == 2 and name == "Items":
            active = attrs.get("activeItemSet", "1")
        elif len(path) == 3 and path[1] == "Items" and name == "Item":
            item_id = attrs.get("id", "")
            parts.clear()
        elif len(path) == 3 and path[1] == "Items" and name == "ItemSet":
            set_id = attrs.get("id", "1")
            sets[set_id] = {}
        elif len(path) == 4 and path[1:3] == ["Items", "ItemSet"] and name == "Slot":
            sets[set_id][attrs.get("name", "")] = attrs.get("itemId", "0")

    def text(value: str) -> None:
        if len(path) == 3 and path[1:] == ["Items", "Item"]:
            parts.append(value)

    def end(name: str) -> None:
        if len(path) == 3 and path[1:] == ["Items", "Item"]:
            texts[item_id] = " ".join(_POB_BOOKKEEPING.sub(" ", "".join(parts)).split())
        path.pop()

    parser = expat.ParserCreate()
    parser.StartElementHandler, parser.CharacterDataHandler, parser.EndElementHandler = start, text, end
    try:
        parser.Parse(data, True)
    except expat.ExpatError:
        return {}
    if active in sets:
        sets["active"] = sets[active]
    return {
        slot: {
            key: tuple(
                texts.get(slots.get(name, "0"), "")
                for name in dict.fromkeys(_physical_slot(slot, weapon_set) for weapon_set in (1, 2, 3))
            )
            for key, slots in sets.items()
        }
        for slot in SLOTS
    }


def saved_item_changed(before: Mapping[str, tuple[str, ...]], after: Mapping[str, tuple[str, ...]]) -> bool:
    """Whether a slot of the saved build (one value of ``saved_items``) got another item. A new item set is no change."""
    return any(after[key] != items for key, items in before.items() if key in after)


def apply_to_build_xml(data: bytes, gear: EquippedGear) -> bytes:
    """``data`` with ``gear`` worn in every item set. Every other byte stays as PoB wrote it."""
    if not gear:
        return data
    layout = _items_layout(data)
    ids = {slot: layout.max_item_id + number for number, slot in enumerate(gear.slots, start=1)}
    edits: list[tuple[int, int, bytes]] = []

    items_end = _tag_end(data, layout.start, b"Items")
    new_items = "".join(f'\n\t\t<Item id="{ids[slot]}">\n{escape(raw)}\n\t\t</Item>' for slot, raw in gear.items)
    edits.append((items_end, items_end, new_items.encode("utf-8")))

    for item_set in layout.item_sets:
        set_tag_end = _tag_end(data, item_set.start, b"ItemSet")
        missing = b""
        # Items are compared in the set PoB calculates the main skill in: the active one unless the skill is locked to
        # another (SkillsTab:GetSocketGroupWeaponSet).
        weapon_set = gear.weapon_set or item_set.weapon_set
        if not gear.weapon_set and layout.main_group_sets and weapon_set not in layout.main_group_sets:
            weapon_set = layout.main_group_sets[0]
        for slot, item_id in ids.items():
            name = _physical_slot(slot, weapon_set)
            tag = f'<Slot itemId="{item_id}" itemPbURL="" name="{name}"'.encode("ascii")
            start = item_set.slots.get(name)
            if start is None:
                missing += b"\n\t\t\t" + tag + b"/>"
                continue
            end = _tag_end(data, start, b"Slot")
            edits.append((start, end, tag + (b"/>" if data[end - 2:end] == b"/>" else b">")))
        if missing:
            if data[set_tag_end - 2:set_tag_end] == b"/>":
                edits.append((set_tag_end - 2, set_tag_end, b">" + missing + b"\n\t\t</ItemSet>"))
            else:
                edits.append((set_tag_end, set_tag_end, missing))

    result = data
    for start, end, replacement in sorted(edits, key=lambda edit: edit[0], reverse=True):
        result = result[:start] + replacement + result[end:]
    _items_layout(result)  # what the worker gets must still be a build
    return result


# --- The gear in use --------------------------------------------------------------------------------------------------
# The UI thread publishes what is remembered. The PoB lane finds out during a load which of it the build can use
# (``app/worn_gear_load.py``): a refused item would leave its slot empty. Nothing is published in the command-line tools
# and tests, so they load builds exactly as saved.


@dataclass(frozen=True)
class PublishedGear:
    """``wanted``: what is remembered; ``before``: what was remembered before a change that is still unproven;
    ``used``: what is written into the build."""

    wanted: EquippedGear = field(default_factory=EquippedGear)
    before: EquippedGear | None = None
    used: EquippedGear = field(default_factory=EquippedGear)


_published_lock = threading.Lock()
_published = PublishedGear()


def publish_gear(gear: EquippedGear, before: EquippedGear | None = None) -> None:
    """Use ``gear`` from the next load on; ``before`` takes the place of the changed items PoB refuses."""
    global _published
    with _published_lock:
        _published = PublishedGear(gear, before, gear)


def accept_used_gear(gear: EquippedGear) -> None:
    """``gear`` is remembered now, after a load settled what is used; what is loaded stays as it is."""
    global _published
    with _published_lock:
        _published = PublishedGear(gear, None, _published.used)


def change_used_gear(expected: PublishedGear, used: EquippedGear) -> PublishedGear | None:
    """PoB lane: write ``used`` from now on. None when something else was published since ``expected`` was read."""
    global _published
    with _published_lock:
        if _published != expected:
            return None
        _published = PublishedGear(expected.wanted, expected.before, used)
        return _published


def publication() -> PublishedGear:
    with _published_lock:
        return _published


def published_gear() -> EquippedGear:
    """What a build loaded now gets."""
    return publication().used


def worn_slots(gear: EquippedGear, equipment: object) -> tuple[str, ...]:
    """The slots of ``gear`` whose item PoB reports as equipped (``equipment``: the engine's ``get_equipment``)."""
    by_slot = {str(row.get("slot")): row.get("raw") for row in equipment_rows(equipment)}
    return tuple(slot for slot, raw in gear.items if same_item(raw, by_slot.get(slot)))


def equipment_rows(equipment: object) -> list[dict[str, object]]:
    rows = equipment.get("equipment") if isinstance(equipment, dict) else equipment
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


_POB_LETTERS = str.maketrans("äöíó", "aoio")


def same_item(first: object, second: object) -> bool:
    """Whether two item texts are the same item after what PoB does to a text it loads (``sanitiseText`` in Common.lua):
    white space, dashes and tags change, a few accented letters lose the accent and others become question marks."""
    plain = [
        re.sub(r"[^0-9a-z]+", "", re.sub(r"<[^<>]*>", "", str(text or "")).translate(_POB_LETTERS).lower())
        for text in (first, second)
    ]
    return bool(plain[0]) and plain[0] == plain[1]
