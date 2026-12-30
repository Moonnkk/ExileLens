"""Remembered worn gear: slots, writing it into the build the worker loads and what a save changed (no Qt, no PoB)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from exilelens.build_source import read_build_source
from exilelens.build_sources import LocalPobBuildSource, gear_in_revision, local_input_from_snapshot, refreshed_freshness
from exilelens.equipped_gear import (
    EquippedGear,
    GearApplyError,
    GearError,
    GearMemory,
    apply_to_build_xml,
    clean_item_text,
    item_name,
    publish_gear,
    same_item,
    saved_item_changed,
    saved_items,
)


def item(cls: str, name: str = "Grim Mark", base: str = "Iron Thing", extra: str = "+20 to maximum Life") -> str:
    return "\n".join([
        f"Item Class: {cls}", "Rarity: Rare", name, base, "--------", "Item Level: 60", "--------", extra,
    ])


BUILD = b"""<?xml version="1.0" encoding="UTF-8"?>
<PathOfBuilding2>
\t<Build level="80" note="a &gt; b"/>
\t<Items activeItemSet="2" x="a > b">
\t\t<Item id="3">
Rarity: RARE
Old Helmet
\t\t</Item>
\t\t<Item id="9">
Rarity: RARE
Old Ring
\t\t</Item>
\t\t<ItemSet id="1" title="one" useSecondWeaponSet="false">
\t\t\t<Slot itemPbURL="" name="Helmet" itemId="3"/>
\t\t\t<Slot name="Ring 1" itemId="9" itemPbURL=""></Slot>
\t\t\t<SocketIdURL nodeId="4" name="Jewel 4" itemPbURL=""/>
\t\t</ItemSet>
\t\t<ItemSet id="2" title="two" useSecondWeaponSet="true"/>
\t</Items>
\t<Config><Input name="customMods" string="line one
line two"/></Config>
</PathOfBuilding2>
"""


@pytest.fixture(autouse=True)
def _nothing_published():
    publish_gear(EquippedGear())
    yield
    publish_gear(EquippedGear())


def slots_of(xml: bytes, set_id: str) -> dict[str, str]:
    root = ET.fromstring(xml)
    items = {node.get("id"): (node.text or "").strip() for node in root.iter("Item")}
    item_set = next(node for node in root.iter("ItemSet") if node.get("id") == set_id)
    return {slot.get("name"): items.get(slot.get("itemId"), "") for slot in item_set.iter("Slot")}


# --- slots --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("cls", "slot"), [
    ("Helmets", "Helmet"), ("Body Armours", "Body Armour"), ("Gloves", "Gloves"), ("Boots", "Boots"),
    ("Belts", "Belt"), ("Amulets", "Amulet"), ("Rings", "Ring 1"), ("Bows", "Weapon 1"), ("Quarterstaves", "Weapon 1"),
    ("Wands", "Weapon 1"), ("Quivers", "Weapon 2"), ("Shields", "Weapon 2"), ("Foci", "Weapon 2"),
])
def test_each_class_goes_into_its_slot(cls: str, slot: str) -> None:
    assert GearMemory().remember(item(cls), now=0).slot == slot


@pytest.mark.parametrize("text", [
    item("Jewels"), item("Life Flasks"), item("Charms"), item("Map Fragments"), "hello", "", "Rarity: Rare\nX\nY",
])
def test_anything_else_is_refused_and_changes_nothing(text: str) -> None:
    memory = GearMemory()
    with pytest.raises(GearError):
        memory.remember(text, now=0)
    assert not memory.snapshot()


def test_rings_fill_the_free_slot_then_replace_and_can_be_moved() -> None:
    memory = GearMemory()
    a, b, c = (item("Rings", name) for name in ("Ring A", "Ring B", "Ring C"))
    assert memory.remember(a, now=0).slot == "Ring 1"
    assert memory.remember(b, now=1).slot == "Ring 2"
    first = memory.remember(c, now=2)
    assert (first.slot, first.other_slot) == ("Ring 1", "Ring 2")
    moved = memory.remember(c, now=5)
    assert moved.moved and moved.slot == "Ring 2"
    assert memory.items == {"Ring 1": a, "Ring 2": c}  # Ring 1 got its own ring back
    assert memory.remember(c, now=6).changed is False


def test_a_late_second_press_does_not_move_the_item() -> None:
    memory = GearMemory()
    ring = item("Rings")
    memory.remember(ring, now=0)
    again = memory.remember(ring, now=60)
    assert again.changed is False and memory.items == {"Ring 1": ring}


def test_a_one_hander_moves_to_the_off_hand_on_a_second_press() -> None:
    memory = GearMemory()
    mace, claw = item("One Hand Maces", "Mace"), item("Claws", "Claw")
    memory.remember(mace, now=0)
    memory.remember(claw, now=1)
    memory.remember(claw, now=2)
    assert memory.items == {"Weapon 1": mace, "Weapon 2": claw}


def test_a_two_hander_keeps_the_remembered_off_hand() -> None:
    """Whether both can be worn depends on the passive tree, so PoB decides it after the load."""
    memory = GearMemory()
    memory.remember(item("Shields"), now=0)
    memory.remember(item("Two Hand Maces"), now=1)
    assert set(memory.items) == {"Weapon 1", "Weapon 2"}


def test_long_runs_of_blanks_are_not_kept() -> None:
    assert clean_item_text("a" + " " * 9000 + "b  \r\n\t c ") == "a b\nc"


def test_an_item_is_recognised_after_pob_changed_its_letters() -> None:
    assert same_item("Mjölner\n+5 – 6 [x] é", "Mjolner\n+5 - 6 [x] ??")
    assert not same_item("+5 to Life", "+6 to Life") and not same_item("", "")


def test_item_name_is_the_name_and_base() -> None:
    assert item_name(item("Quivers", "Corpse Impaler", "Fire Quiver")) == "Corpse Impaler, Fire Quiver"


# --- into the build -----------------------------------------------------------------------------------------------------


def test_worn_items_are_equipped_in_every_item_set_and_nothing_else_changes() -> None:
    helmet, ring = item("Helmets", "New Helmet"), item("Rings", "New Ring")
    result = apply_to_build_xml(BUILD, EquippedGear.from_mapping({"Helmet": helmet, "Ring 1": ring}))
    for set_id in ("1", "2"):
        slots = slots_of(result, set_id)
        assert (slots["Helmet"], slots["Ring 1"]) == (helmet, ring)
    assert b'string="line one\nline two"' in result and b'<SocketIdURL nodeId="4"' in result
    assert b"Old Helmet" in result and b'x="a > b"' in result


def test_weapons_go_into_the_active_weapon_set() -> None:
    bow = item("Bows")
    result = apply_to_build_xml(BUILD, EquippedGear.from_mapping({"Weapon 1": bow}))
    assert slots_of(result, "1")["Weapon 1"] == bow
    assert slots_of(result, "2") == {"Weapon 1 Swap": bow}


@pytest.mark.parametrize(("groups", "main", "slots"), [
    ('<Skill set1="false" set2="true"/>', 1, ("Weapon 1 Swap", "Weapon 1 Swap")),
    ('<Skill set1="false" set2="true"/><Skill/>', 2, ("Weapon 1", "Weapon 1 Swap")),
    ('<Skill set1="true" set2="false"/>', 1, ("Weapon 1", "Weapon 1")),
    ('<Skill set1="true" set2="true" set3="true"/>', 9, ("Weapon 1", "Weapon 1 Swap")),
])
def test_weapons_follow_the_set_the_main_skill_is_locked_to(groups: str, main: int, slots: tuple[str, str]) -> None:
    skills = f'<Skills activeSkillSet="5"><SkillSet id="1"><Skill/></SkillSet><SkillSet id="5">{groups}</SkillSet></Skills>'
    build = BUILD.replace(b"<Build ", f'<Build mainSocketGroup="{main}" '.encode())
    build = build.replace(b"</PathOfBuilding2>", skills.encode() + b"</PathOfBuilding2>")
    bow = item("Bows")
    result = apply_to_build_xml(build, EquippedGear.from_mapping({"Weapon 1": bow}))
    assert [next(slot for slot, raw in slots_of(result, set_id).items() if raw == bow) for set_id in ("1", "2")] == list(slots)


def test_item_text_cannot_break_out_of_its_element() -> None:
    evil = item("Helmets", "</Item><Item id=\"1\">", "]]> & <!-- \" ' &lt;")
    result = apply_to_build_xml(BUILD, EquippedGear.from_mapping({"Helmet": evil}))
    assert slots_of(result, "1")["Helmet"] == evil
    assert len(ET.fromstring(result).findall("Items/Item")) == 3


@pytest.mark.parametrize("data", [
    b"", b"<PathOfBuilding2/>", b"<PathOfBuilding2><Items/></PathOfBuilding2>", b"<PathOfBuilding2><Items>",
    "<PathOfBuilding2><Items><ItemSet id='1'/></Items></PathOfBuilding2>".encode("utf-16"),
])
def test_a_build_it_does_not_fit_is_refused(data: bytes) -> None:
    with pytest.raises(GearApplyError):
        apply_to_build_xml(data, EquippedGear.from_mapping({"Helmet": item("Helmets")}))


def test_without_gear_the_build_is_loaded_exactly_as_saved(tmp_path: Path) -> None:
    path = tmp_path / "b.xml"
    path.write_bytes(BUILD)
    snapshot = read_build_source(str(path))
    prepared = local_input_from_snapshot(snapshot)
    assert prepared.data == BUILD
    assert prepared.revision.freshness_token == f"{snapshot.mtime_ns}:{snapshot.size}"
    assert "gear" not in prepared.revision.token


def test_changing_the_gear_makes_the_loaded_build_stale_and_leaves_the_file_alone(tmp_path: Path) -> None:
    path = tmp_path / "b.xml"
    path.write_bytes(BUILD)
    source = LocalPobBuildSource(str(path))
    plain = local_input_from_snapshot(read_build_source(str(path))).revision
    publish_gear(EquippedGear.from_mapping({"Helmet": item("Helmets")}))
    worn = local_input_from_snapshot(read_build_source(str(path)))
    assert worn.revision.token != plain.token and b"Grim Mark" in worn.data
    assert gear_in_revision(worn.revision.token) == EquippedGear.from_mapping({"Helmet": item("Helmets")}).token
    assert gear_in_revision(plain.token) == ""
    assert source.current_revision().freshness_token == worn.revision.freshness_token != plain.freshness_token
    assert path.read_bytes() == BUILD
    assert refreshed_freshness(worn.revision.freshness_token, mtime_ns=1, size=2).startswith("1:2|gear:")
    assert refreshed_freshness("5:6", mtime_ns=1, size=2) == "1:2"


# --- what a save changed ------------------------------------------------------------------------------------------------


def changed_slots(after: bytes, before: bytes = BUILD) -> set[str]:
    old, new = saved_items(before), saved_items(after)
    return {slot for slot in old if saved_item_changed(old[slot], new[slot])}


def test_only_the_slot_with_another_item_counts_as_changed() -> None:
    assert saved_items(BUILD)["Helmet"] == {"1": ("Rarity: RARE Old Helmet",), "2": ("",), "active": ("",)}
    assert changed_slots(BUILD) == set()
    assert changed_slots(BUILD.replace(b"Old Helmet", b"New Helmet")) == {"Helmet"}
    assert changed_slots(BUILD.replace(b'name="Ring 1" itemId="9"', b'name="Ring 1" itemId="0"')) == {"Ring 1"}


def test_new_numbers_blanks_and_notes_are_no_other_item() -> None:
    """PoB gives the same items new numbers after an import, and saves the rest of the build too."""
    after = BUILD.replace(b'id="3"', b'id="30"').replace(b'itemId="3"', b'itemId="30"')
    after = after.replace(b"Old Helmet", b"  Old   Helmet\n").replace(b"line one", b"other config").replace(b'"80"', b'"81"')
    assert changed_slots(after) == set()


def test_what_pob_rewrites_in_a_crafted_item_is_no_other_item() -> None:
    crafted = b"Old Helmet\nUnique ID: 1f\nPrefix: {range:0.6}Life2\nPrefix: None\nSuffix: None\nImplicits: 0\n36% more"
    saved = b"Old Helmet\nUnique ID: 2e\nPrefix: {range:0.6}Life2\nSuffix: None\nImplicits: 0\n{tags:life}{prefix}36% more"
    before = BUILD.replace(b"Old Helmet", crafted)
    assert changed_slots(BUILD.replace(b"Old Helmet", saved), before) == set()
    assert changed_slots(BUILD.replace(b"Old Helmet", saved.replace(b"0.6", b"0.7")), before) == {"Helmet"}
    assert changed_slots(BUILD.replace(b"Old Helmet", saved.replace(b"36%", b"37%")), before) == {"Helmet"}


def test_a_new_item_set_is_no_change_but_another_active_one_is() -> None:
    added = BUILD.replace(b"\t</Items>", b'<ItemSet id="3"><Slot name="Boots" itemId="9"/></ItemSet>\t</Items>')
    assert changed_slots(added) == set()
    assert changed_slots(BUILD.replace(b'activeItemSet="2"', b'activeItemSet="1"')) == {"Helmet", "Ring 1"}


def test_a_weapon_of_any_weapon_set_counts() -> None:
    swap = BUILD.replace(b'title="one" useSecondWeaponSet="false">', b'title="one"><Slot name="Weapon 1 Swap" itemId="9"/>')
    assert changed_slots(swap, BUILD) == {"Weapon 1"}


def test_an_unreadable_build_says_nothing() -> None:
    assert saved_items(b"<PathOfBuilding2><Items>") == {}
