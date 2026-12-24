"""A missing tank level must never be treated as an empty tank."""
from unittest.mock import MagicMock, patch

import pytest

from custom_components.amerigas.api import AmeriGasAPI
from custom_components.amerigas.delivery_tracker import DeliveryTracker
from custom_components.amerigas.sensor import (
    AmeriGasSensorBase,
    PropaneLifetimeGallonsSensor,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("62", 62),
        ("45.5", 46),  # used to fail int() and become 0
        ("45%", 45),
        (62, 62),
        ("0", 0),
        ("150", 100),
        (None, None),
        ("", None),
        ("N/A", None),
    ],
)
def test_tank_level_parsing(raw, expected):
    api = AmeriGasAPI("user@example.com", "pw", MagicMock())
    data = api._parse_account_data({"ForecastTankLevel": raw})
    assert data["tank_level"] == expected


def test_used_since_delivery_unknown_without_level():
    coordinator = MagicMock()
    coordinator.data = {"tank_size": 500, "tank_level": None}
    sensor = AmeriGasSensorBase(coordinator, "test_entry")
    assert sensor._calculate_used_since_delivery() == (None, "unknown")


def _lifetime_sensor(coordinator):
    sensor = PropaneLifetimeGallonsSensor(coordinator, MagicMock(), "test_entry")
    sensor.hass = None  # no pre-delivery entity lookups
    sensor._restoration_complete = True
    sensor.async_write_ha_state = MagicMock()
    return sensor


def test_lifetime_gallons_ignores_missing_reading():
    coordinator = MagicMock()
    sensor = _lifetime_sensor(coordinator)

    for level in (60, None, 59):
        coordinator.data = {"tank_size": 500, "tank_level": level}
        sensor._handle_coordinator_update()

    # 300 gal -> (no reading) -> 295 gal: only the real 5 gal drop counts
    assert sensor.native_value == 5.0


def test_delivery_tracker_ignores_missing_reading():
    coordinator = MagicMock()
    tracker = DeliveryTracker(MagicMock(), coordinator, "test_entry")

    with patch.object(tracker, "_store_delivery_levels") as store:
        for level in (60, None, 60):
            coordinator.data = {"tank_size": 500, "tank_level": level}
            tracker._handle_coordinator_update()

    store.assert_not_called()
    assert tracker._previous_tank_gallons == 300.0
