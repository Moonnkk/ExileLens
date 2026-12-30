"""PoB lane: load a build with the remembered worn gear, leaving out what PoB does not accept.

PoB empties the slot of an item it cannot equip (an unknown base, an off-hand that does not go with the main hand) and
does not go back to the saved one. So the equipment is compared after the load, inside the same job: the build that is
reported as loaded is always one in which every written item is really worn.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from exilelens.app.baseline_capture import BaselineCapture
from exilelens.build_sources import gear_in_revision
from exilelens.equipped_gear import (
    MAIN_HAND,
    OFF_HAND,
    SLOTS,
    EquippedGear,
    PublishedGear,
    change_used_gear,
    equipment_rows,
    publication,
    weapon_set_of,
    worn_slots,
)
from exilelens.errors import WorkerUnhealthy

logger = logging.getLogger(__name__)


def load_with_worn_gear(
    engine: Any,
    *,
    path: str,
    context: str,
    load: Callable[[], None],
    capture: Callable[[], BaselineCapture],
) -> BaselineCapture:
    """``load`` (a build load or a loadout / item set switch) and ``capture``, repeated until the gear fits.

    Every round writes fewer items, an earlier item or the weapons into another weapon set once, so it ends. Without
    remembered gear this is exactly one ``load`` and one ``capture``.
    """
    # Another build, loadout or item set may take what the last one refused.
    published = publication()
    if published.used != published.wanted:
        published = change_used_gear(published, published.wanted) or publication()

    def attempt() -> BaselineCapture:
        load()
        if _reload_if_gear_differs(engine, published, path=path, context=context):
            load()  # a switch is made in the loaded build
        return capture()

    result: BaselineCapture | None = None
    try:
        result = attempt()
    except WorkerUnhealthy:
        raise
    except Exception as error:
        # Is it the gear? Then it fails again, and the build loads with the gear from before the change or with none.
        tried: list[EquippedGear] = []
        for used in (published.used, published.before, EquippedGear()):
            if not published.wanted or used is None or used in tried:
                continue
            tried.append(used)
            changed = change_used_gear(published, used)
            if changed is None:
                raise
            published = changed
            try:
                result = attempt()
            except WorkerUnhealthy:
                raise
            except Exception:  # noqa: BLE001 - the first error is the one to report
                continue
            logger.warning("equipped_gear_load_repeated error=%s slots=%s", type(error).__name__, ",".join(used.slots))
            break
        if result is None:
            change_used_gear(published, published.wanted)
            raise

    for _round in range(2 * len(SLOTS) + 1):
        used = _next_gear(engine, published, result.equipment)
        if used is None:
            break
        changed = change_used_gear(published, used)
        if changed is None:
            break  # newer gear was published; its own load is on the way
        published = changed
        result = attempt()
    return result


def _reload_if_gear_differs(engine: Any, published: PublishedGear, *, path: str, context: str) -> bool:
    """Load the same bytes again when the loaded build carries other gear (a loadout switch loads nothing itself)."""
    revision, source = getattr(engine, "loaded_revision", None), getattr(engine, "loaded_source", None)
    if revision is None or source is None:
        return False
    if gear_in_revision(revision.freshness_token) == (published.used.token if published.used else ""):
        return False
    engine.load_build(path, context=context, source=source)
    return True


def _next_gear(engine: Any, published: PublishedGear, equipment: Any) -> EquippedGear | None:
    """The gear to try next, or None when everything written is worn (or nothing can be said about it)."""
    used, rows = published.used, equipment_rows(equipment)
    revision = getattr(engine, "loaded_revision", None)
    if not used or not rows or revision is None or gear_in_revision(revision.token) != used.token:
        return None
    worn = worn_slots(used, equipment)
    missing = [slot for slot in used.slots if slot not in worn]
    if not missing:
        return None
    if not used.weapon_set and (MAIN_HAND in missing or OFF_HAND in missing):
        # PoB may calculate the main skill of the selected loadout in another weapon set than the file says.
        physical = {str(row.get("slot")): str(row.get("physical_slot") or "") for row in rows}
        weapon_set = weapon_set_of(physical.get(MAIN_HAND) or physical.get(OFF_HAND) or "")
        if weapon_set:
            return replace(used, weapon_set=weapon_set)
    logger.warning("equipped_gear_refused slots=%s", ",".join(missing))
    items = dict(used.items)
    for slot in missing:
        earlier = published.before.get(slot) if published.before is not None else None
        if earlier and items[slot] == published.wanted.get(slot) and earlier != items[slot]:
            items[slot] = earlier
        else:
            del items[slot]
    return replace(EquippedGear.from_mapping(items), weapon_set=used.weapon_set)
