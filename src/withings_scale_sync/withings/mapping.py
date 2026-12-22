"""Withings measure groups -> ``WeighIn`` domain objects (DESIGN.md §6.1).

Type codes and ``attrib`` values are from the Measure - Getmeas section of the official API
reference.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from withings_scale_sync.config import Settings
from withings_scale_sync.models import SkipReason, WeighIn
from withings_scale_sync.units import decode_withings_value
from withings_scale_sync.withings.errors import WithingsDataError

WEIGHT = 1
FAT_FREE_MASS = 5
FAT_RATIO = 6
FAT_MASS = 8
MUSCLE_MASS = 76
HYDRATION = 77
BONE_MASS = 88
VISCERAL_FAT = 170

REQUESTED_MEASURE_TYPES = (
    WEIGHT,
    FAT_FREE_MASS,
    FAT_RATIO,
    FAT_MASS,
    MUSCLE_MASS,
    HYDRATION,
    BONE_MASS,
    VISCERAL_FAT,
)

# attrib 2: "entered manually for this particular user"; 4: "entered manually during user
# creation (and may not be accurate)". Everything else was captured by a device.
MANUAL_ATTRIBS = frozenset({2, 4})


@dataclass(frozen=True, slots=True)
class MappedGroup:
    """One measure group. ``weigh_in`` is ``None`` when the group holds no usable weight."""

    grpid: int
    modified: int
    weigh_in: WeighIn | None


def _require_int(group: dict[str, Any], key: str) -> int:
    value = group.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise WithingsDataError(f"measure group has no integer {key!r}")
    return value


def map_group(group: dict[str, Any]) -> MappedGroup:
    if not isinstance(group, dict):
        raise WithingsDataError("measure group is not an object")
    grpid = _require_int(group, "grpid")
    measured_epoch = _require_int(group, "date")
    # `modified` drives the fetch cursor. Fall back to when the group was stored or measured.
    modified = next(
        (
            value
            for key in ("modified", "created")
            if isinstance(value := group.get(key), int) and not isinstance(value, bool)
        ),
        measured_epoch,
    )

    values: dict[int, float] = {}
    measures = group.get("measures")
    if not isinstance(measures, list):
        raise WithingsDataError(f"measure group {grpid} has no measures list")
    for measure in measures:
        try:
            code, value, unit = measure["type"], measure["value"], measure["unit"]
        except (KeyError, TypeError) as exc:
            raise WithingsDataError(f"measure group {grpid} has a malformed measure") from exc
        if not all(
            isinstance(item, int) and not isinstance(item, bool) for item in (code, value, unit)
        ):
            raise WithingsDataError(f"measure group {grpid} has a non-integer measure")
        values.setdefault(code, float(decode_withings_value(value, unit)))

    weight = values.get(WEIGHT)
    if weight is None or weight <= 0:
        return MappedGroup(grpid=grpid, modified=modified, weigh_in=None)

    attrib = group.get("attrib")
    return MappedGroup(
        grpid=grpid,
        modified=modified,
        weigh_in=WeighIn(
            grpid=grpid,
            measured_at=datetime.fromtimestamp(measured_epoch, tz=UTC),
            weight_kg=weight,
            fat_ratio_pct=values.get(FAT_RATIO),
            fat_mass_kg=values.get(FAT_MASS),
            fat_free_mass_kg=values.get(FAT_FREE_MASS),
            muscle_mass_kg=values.get(MUSCLE_MASS),
            bone_mass_kg=values.get(BONE_MASS),
            hydration_kg=values.get(HYDRATION),
            visceral_fat_index=values.get(VISCERAL_FAT),
            source_attrib=attrib if isinstance(attrib, int) else None,
        ),
    )


def map_groups(groups: list[dict[str, Any]]) -> list[MappedGroup]:
    """Map every group, oldest measurement first. A group listed twice is mapped once."""
    mapped: dict[int, tuple[int, MappedGroup]] = {}
    for group in groups:
        item = map_group(group)
        mapped[item.grpid] = (group["date"], item)
    return [item for _, item in sorted(mapped.values(), key=lambda pair: (pair[0], pair[1].grpid))]


def is_manual_entry(weigh_in: WeighIn) -> bool:
    return weigh_in.source_attrib in MANUAL_ATTRIBS


def skip_reason(weigh_in: WeighIn, settings: Settings) -> SkipReason | None:
    """Why this weigh-in must not be uploaded, or ``None`` if it should be."""
    if not settings.weight_min_kg <= weigh_in.weight_kg <= settings.weight_max_kg:
        return SkipReason.IMPLAUSIBLE
    percent_fat = weigh_in.percent_fat
    if percent_fat is not None and not settings.fat_min_pct <= percent_fat <= settings.fat_max_pct:
        return SkipReason.IMPLAUSIBLE
    if not settings.sync_manual_entries and is_manual_entry(weigh_in):
        return SkipReason.MANUAL_ENTRY
    return None
