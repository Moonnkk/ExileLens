"""The small boundary between a build's origin and PoB's load input.

Only LOCAL_POB is implemented. A source supplies a stable logical identity, a
revision observation, and validated bytes for the existing PoB loader.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Protocol

from exilelens.build_source import BuildSource as LocalPobSnapshot
from exilelens.build_source import read_build_source, read_build_stat
from exilelens.equipped_gear import EquippedGear, GearApplyError, apply_to_build_xml, published_gear

logger = logging.getLogger(__name__)
#: Separates the file part of a revision from the identity of the remembered worn gear written into the build.
_GEAR_MARK = "|gear:"


class BuildSourceKind(str, Enum):
    LOCAL_POB = "LOCAL_POB"
    API_CHARACTER = "API_CHARACTER"


@dataclass(frozen=True)
class BuildSourceRef:
    kind: BuildSourceKind
    identity: str

    @property
    def key(self) -> str:
        return f"{self.kind.value}:{self.identity}"


@dataclass(frozen=True)
class BuildRevision:
    # The worker's parse-reuse token may include a content hash. The cheap
    # freshness observation can be a file stat today or an API revision later.
    token: str
    freshness_token: str


@dataclass(frozen=True)
class PobEngineInput:
    source_ref: BuildSourceRef
    revision: BuildRevision
    data: bytes
    locator: str
    local_snapshot: LocalPobSnapshot | None = None


class BuildSource(Protocol):
    @property
    def ref(self) -> BuildSourceRef: ...

    def current_revision(self) -> BuildRevision | None: ...

    def prepare_engine_input(self) -> PobEngineInput: ...


def _with_gear(revision: str, gear: EquippedGear) -> str:
    return f"{revision}{_GEAR_MARK}{gear.token}" if gear else revision


def gear_in_revision(revision_token: str) -> str:
    """Identity (``EquippedGear.token``) of the worn gear a loaded build carries; "" when it has only its own gear."""
    return revision_token.partition(_GEAR_MARK)[2]


def refreshed_freshness(freshness_token: str, *, mtime_ns: int, size: int) -> str:
    """The freshness token after only the file's metadata moved: the gear part describes what is loaded and stays."""
    _file, mark, gear = freshness_token.partition(_GEAR_MARK)
    return f"{mtime_ns}:{size}{mark}{gear}"


def local_input_from_snapshot(snapshot: LocalPobSnapshot) -> PobEngineInput:
    """The saved build with the remembered worn gear in it (``equipped_gear``); the file itself is never written."""
    gear = published_gear()
    data, worn = snapshot.data, EquippedGear()
    if gear:
        try:
            data, worn = apply_to_build_xml(snapshot.data, gear), gear
        except GearApplyError as exc:
            # The build still works with its saved gear. The app checks what PoB equipped, so nothing is shown as worn.
            logger.warning("equipped_gear_not_applied reason=%s", exc)
    return PobEngineInput(
        source_ref=BuildSourceRef(BuildSourceKind.LOCAL_POB, os.path.normcase(snapshot.path)),
        # The freshness follows the published gear, applied or not: a build it does not fit must not reload forever.
        revision=BuildRevision(
            _with_gear(snapshot.revision, worn), _with_gear(f"{snapshot.mtime_ns}:{snapshot.size}", gear)
        ),
        data=data,
        locator=snapshot.path,
        local_snapshot=snapshot,
    )


@dataclass(frozen=True)
class LocalPobBuildSource:
    path: str | Path
    _resolved_path: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_resolved_path", str(Path(self.path).resolve()))

    @property
    def resolved_path(self) -> str:
        return self._resolved_path

    @property
    def ref(self) -> BuildSourceRef:
        return BuildSourceRef(BuildSourceKind.LOCAL_POB, os.path.normcase(self.resolved_path))

    def current_revision(self) -> BuildRevision | None:
        stat = read_build_stat(self.resolved_path)
        if stat is None:
            return None
        freshness = _with_gear(f"{stat[0]}:{stat[1]}", published_gear())
        return BuildRevision(freshness, freshness)

    def prepare_engine_input(self) -> PobEngineInput:
        return local_input_from_snapshot(read_build_source(self.resolved_path))
