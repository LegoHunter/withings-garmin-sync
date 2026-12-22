from datetime import UTC, datetime
from typing import Any

import pytest

from withings_scale_sync.config import Settings
from withings_scale_sync.models import SkipReason, WeighIn
from withings_scale_sync.withings.errors import WithingsDataError
from withings_scale_sync.withings.mapping import is_manual_entry, map_group, map_groups, skip_reason

from .helpers import fixture

AT = datetime(2026, 7, 1, 11, 30, tzinfo=UTC)


def settings(**overrides: Any) -> Settings:
    return Settings(withings_client_id="id", withings_client_secret="secret", **overrides)


def groups() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = fixture("getmeas_single_page.json")["body"]["measuregrps"]
    return result


def by_grpid(grpid: int) -> dict[str, Any]:
    return next(group for group in groups() if group["grpid"] == grpid)


def test_full_body_scan_group() -> None:
    mapped = map_group(by_grpid(5000000001))

    assert mapped.grpid == 5000000001
    assert mapped.modified == 1782905420
    assert mapped.weigh_in == WeighIn(
        grpid=5000000001,
        measured_at=datetime.fromtimestamp(1782905400, tz=UTC),
        weight_kg=75.75,
        fat_ratio_pct=18.5,
        fat_mass_kg=14.014,
        fat_free_mass_kg=61.736,
        muscle_mass_kg=58.6,
        bone_mass_kg=3.1,
        hydration_kg=42.2,
        visceral_fat_index=4.0,
        source_attrib=0,
    )


def test_weight_only_group_has_no_body_composition() -> None:
    weigh_in = map_group(by_grpid(5000000002)).weigh_in

    assert weigh_in is not None
    assert weigh_in.weight_kg == 75.5
    assert weigh_in.fat_ratio_pct is None
    assert weigh_in.muscle_mass_kg is None
    assert weigh_in.percent_fat is None
    assert weigh_in.percent_hydration is None


def test_fat_percent_is_derived_and_hydration_percent_calculated() -> None:
    weigh_in = map_group(by_grpid(5000000003)).weigh_in

    assert weigh_in is not None
    assert weigh_in.fat_ratio_pct is None
    assert weigh_in.percent_fat == pytest.approx(20.0)
    assert weigh_in.percent_hydration == pytest.approx(55.0)


def test_unit_exponent_is_applied() -> None:
    weigh_in = map_group(by_grpid(5000000004)).weigh_in

    assert weigh_in is not None
    assert weigh_in.weight_kg == 75.4


def test_group_without_weight_maps_to_no_weigh_in() -> None:
    mapped = map_group(by_grpid(5000000005))

    assert mapped.weigh_in is None
    assert mapped.modified == 1783251020


def test_zero_weight_is_treated_as_no_weight() -> None:
    group = by_grpid(5000000002)
    group["measures"][0]["value"] = 0

    assert map_group(group).weigh_in is None


def test_modified_falls_back_to_created_then_date() -> None:
    group = by_grpid(5000000002)
    del group["modified"]
    assert map_group(group).modified == group["created"]
    del group["created"]
    assert map_group(group).modified == group["date"]


def test_map_groups_returns_oldest_first_and_drops_repeats() -> None:
    listed = groups()

    mapped = map_groups([*listed, listed[0]])

    assert [item.grpid for item in mapped] == [5000000001 + n for n in range(6)]


@pytest.mark.parametrize(
    "broken",
    [
        {"date": 1, "measures": []},
        {"grpid": "abc", "date": 1, "measures": []},
        {"grpid": 1, "measures": []},
        {"grpid": 1, "date": 1},
        {"grpid": 1, "date": 1, "measures": [{"type": 1, "value": 75000}]},
        {"grpid": 1, "date": 1, "measures": [{"type": 1, "value": "75", "unit": 0}]},
        {"grpid": 1, "date": 1, "measures": ["nope"]},
    ],
)
def test_malformed_group_fails_loudly(broken: dict[str, Any]) -> None:
    with pytest.raises(WithingsDataError):
        map_group(broken)


def test_manual_entry_detection() -> None:
    assert is_manual_entry(WeighIn(1, AT, 80, source_attrib=2))
    assert is_manual_entry(WeighIn(1, AT, 80, source_attrib=4))
    for attrib in (0, 1, 7, 8, None):
        assert not is_manual_entry(WeighIn(1, AT, 80, source_attrib=attrib))


def test_plausible_weigh_in_is_not_skipped() -> None:
    assert skip_reason(WeighIn(1, AT, 75.75, fat_ratio_pct=18.5), settings()) is None
    assert skip_reason(WeighIn(1, AT, 30), settings()) is None
    assert skip_reason(WeighIn(1, AT, 300), settings()) is None


@pytest.mark.parametrize(
    "weigh_in",
    [
        WeighIn(1, AT, 6.2),
        WeighIn(1, AT, 29.99),
        WeighIn(1, AT, 300.01),
        WeighIn(1, AT, 80, fat_ratio_pct=1.9),
        WeighIn(1, AT, 80, fat_ratio_pct=70.1),
        WeighIn(1, AT, 80, fat_mass_kg=60),
    ],
)
def test_implausible_values_are_skipped(weigh_in: WeighIn) -> None:
    assert skip_reason(weigh_in, settings()) is SkipReason.IMPLAUSIBLE


def test_plausibility_bounds_are_configurable() -> None:
    assert skip_reason(WeighIn(1, AT, 6.2), settings(weight_min_kg=5)) is None
    custom = settings(weight_max_kg=70)
    assert skip_reason(WeighIn(1, AT, 75), custom) is SkipReason.IMPLAUSIBLE


def test_manual_entries_are_synced_by_default_and_can_be_excluded() -> None:
    manual = map_group(by_grpid(5000000004)).weigh_in
    device = map_group(by_grpid(5000000001)).weigh_in
    assert manual is not None
    assert device is not None

    assert skip_reason(manual, settings()) is None
    assert skip_reason(manual, settings(sync_manual_entries=False)) is SkipReason.MANUAL_ENTRY
    assert skip_reason(device, settings(sync_manual_entries=False)) is None
