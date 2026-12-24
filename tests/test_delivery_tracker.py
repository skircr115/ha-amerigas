"""Delivery detection, from everyday fills to the odd things portals do."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
)

from custom_components.amerigas.api import AmeriGasAPI
from custom_components.amerigas.const import DOMAIN
from custom_components.amerigas.delivery_tracker import storage_key

USED = "sensor.amerigas_propane_used_since_last_delivery"
AVERAGE = "sensor.amerigas_propane_daily_average_usage"
NUMBER = "number.amerigas_propane_pre_delivery_tank_level"


class Account:
    """A fake AmeriGas account on a 500 gal tank (1% = 5 gal)."""

    def __init__(self, hass, freezer, name="user"):
        self.hass = hass
        self.freezer = freezer
        self.entry = MockConfigEntry(
            domain=DOMAIN, data={"username": name, "password": "pw"}
        )
        self.entry.add_to_hass(hass)
        self.data = {
            "tank_size": 500,
            "tank_level": 20,
            "last_delivery_date": self.days_ago(60),
            "last_delivery_gallons": 350.0,
        }
        self.fail = False

    def days_ago(self, days):
        return dt_util.now() - timedelta(days=days)

    async def start(self):
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done()

    async def stop(self):
        assert await self.hass.config_entries.async_unload(self.entry.entry_id)
        await self.hass.async_block_till_done()

    async def poll(self, level, hours=6, **changes):
        """Let time pass, then fetch new data."""
        self.freezer.tick(timedelta(hours=hours))
        self.data.update(tank_level=level, **changes)
        await self.runtime["coordinator"].async_refresh()
        await self.hass.async_block_till_done()

    @property
    def runtime(self):
        return self.hass.data[DOMAIN][self.entry.entry_id]

    @property
    def levels(self):
        """Captured (pre-delivery, after-fill) gallons."""
        tracker = self.runtime["tracker"]
        return tracker.pre_delivery_level, tracker.post_fill_gallons

    def used(self):
        return float(self.hass.states.get(USED).state)


@pytest.fixture
def make_account(hass, freezer):
    accounts = {}

    async def get_data(api):
        account = accounts[api.username]
        if account.fail:
            raise ConnectionError("portal down")
        return dict(account.data)

    def make(name="user"):
        accounts[name] = Account(hass, freezer, name)
        return accounts[name]

    with patch.object(AmeriGasAPI, "async_get_data", get_data):
        yield make


@pytest.fixture
async def account(make_account):
    account = make_account()
    await account.start()
    return account


# --- The reported bug ------------------------------------------------------


async def test_usage_follows_the_tank_while_the_api_lags(hass, account):
    await account.poll(80)
    assert account.used() == 0
    assert hass.states.get(USED).attributes["calculation_method"] == "tank_monitor"
    number = hass.states.get(NUMBER)
    assert float(number.state) == 100
    assert number.attributes["post_fill_gallons"] == 400
    assert number.attributes["delivered_gallons_monitor"] == 300

    await account.poll(78)
    assert account.used() == 10
    await account.poll(
        76, last_delivery_date=account.days_ago(1), last_delivery_gallons=285.0
    )
    assert account.used() == 20
    await account.poll(70)
    assert account.used() == 50


async def test_daily_average_ignores_the_previous_deliverys_date(hass, account):
    """Usage since the fill must not be spread over 60 days."""
    await account.poll(80)
    await account.poll(78, hours=48)
    assert float(hass.states.get(AVERAGE).state) == 5  # 10 gal over 2 days


async def test_manual_level_overrides_the_capture(hass, account):
    await account.poll(80)
    await hass.services.async_call(
        DOMAIN, "set_pre_delivery_level", {"gallons": 60}, blocking=True
    )
    await hass.async_block_till_done()
    assert account.levels == (60, 0)
    assert account.used() == 10  # 60 + 350 - 400

    # AmeriGas confirming the delivery must not undo the user's value
    await account.poll(
        80, last_delivery_date=account.days_ago(0), last_delivery_gallons=345.0
    )
    assert account.levels == (60, 0)


# --- Restarts --------------------------------------------------------------


async def test_fill_right_after_startup(account):
    """The startup reading is the baseline, not the first scheduled poll."""
    await account.poll(80)
    assert account.levels == (100, 400)


async def test_fill_while_home_assistant_was_off(account, freezer):
    await account.stop()
    freezer.tick(timedelta(days=14))
    account.data.update(
        tank_level=70,
        last_delivery_date=account.days_ago(10),
        last_delivery_gallons=300.0,
    )
    await account.start()
    assert account.levels == (100, 350)


async def test_capture_survives_restart(hass, account, hass_storage):
    await account.poll(80)
    await account.stop()
    assert DOMAIN not in hass.data or not hass.data[DOMAIN]
    await account.start()
    await account.poll(78)
    assert account.levels == (100, 400)
    assert account.used() == 10


async def test_level_from_older_version_is_kept(hass, make_account):
    account = make_account()
    er.async_get(hass).async_get_or_create(
        "number",
        DOMAIN,
        f"{account.entry.entry_id}_pre_delivery_level",
        suggested_object_id="amerigas_propane_pre_delivery_tank_level",
    )
    mock_restore_cache(hass, [State(NUMBER, "42.5")])
    await account.start()
    assert account.levels == (42.5, 0)


@pytest.mark.parametrize(
    "content", [{}, {"fill": "?"}, ["not", "a", "dict"], {"previous_tank_gallons": "x"}]
)
async def test_corrupt_storage_does_not_block_setup(
    make_account, hass_storage, content
):
    account = make_account()
    key = storage_key(account.entry.entry_id)
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": content}
    await account.start()
    await account.poll(80)
    assert account.levels == (100, 400)


async def test_removing_the_account_deletes_its_storage(hass, account, hass_storage):
    await account.poll(80)
    await account.stop()
    key = storage_key(account.entry.entry_id)
    assert key in hass_storage
    await hass.config_entries.async_remove(account.entry.entry_id)
    assert key not in hass_storage


async def test_two_accounts_do_not_share_levels(make_account):
    first, second = make_account("a"), make_account("b")
    await first.start()  # sets up both entries
    await first.poll(80)
    assert first.levels == (100, 400)
    assert second.levels == (None, 0)


# --- Odd tank readings -----------------------------------------------------


async def test_reading_taken_during_the_fill(account):
    await account.poll(50)
    await account.poll(80, last_delivery_date=account.days_ago(0))
    assert account.levels == (100, 400)


async def test_gauge_settling_after_a_fill(account):
    await account.poll(80)
    await account.poll(81)
    assert account.levels == (100, 405)
    await account.poll(82, hours=30)  # too late to be the same fill
    assert account.levels == (100, 405)


@pytest.mark.parametrize("dropout", [(0,), (0, 0, 0), (0, 40), (10,), (None, 0, None)])
async def test_dropout_is_not_a_delivery(account, dropout):
    await account.poll(80, last_delivery_date=account.days_ago(0))
    await account.poll(70, hours=100)
    for level in dropout:
        await account.poll(level)
    await account.poll(69)
    assert account.levels == (100, 400)
    assert account.used() == 55


async def test_fill_during_a_dropout(account):
    await account.poll(0)
    await account.poll(80)
    assert account.levels == (100, 400)


async def test_long_absence_is_not_a_dropout(account):
    """A big drop across a long gap is real usage, so the refill counts."""
    await account.poll(80, last_delivery_date=account.days_ago(0))
    await account.poll(20, hours=24 * 40)
    await account.poll(80)
    assert account.levels == (100, 400)
    assert account.used() == 0
    assert account.runtime["tracker"].unposted_fill_time is not None


async def test_spike_is_undone(account):
    await account.poll(80, last_delivery_date=account.days_ago(0))
    await account.poll(40, hours=24 * 30)
    await account.poll(95)
    await account.poll(39)
    assert account.levels == (100, 400)
    assert account.used() == 205
    # A real fill straight after the spike still counts
    await account.poll(80)
    assert account.levels == (195, 400)


@pytest.mark.parametrize(("rise", "detected"), [(2, False), (3, True)])
async def test_small_rises_on_a_large_tank(make_account, rise, detected):
    """1% of 1,000 gal is 10 gal, so 10 gal alone can just be gauge noise."""
    account = make_account()
    account.data["tank_size"] = 1000
    await account.start()
    await account.poll(20 + rise)
    assert (account.levels[0] is not None) is detected


async def test_corrected_tank_size_is_not_a_delivery(account):
    await account.poll(80, last_delivery_date=account.days_ago(0))
    await account.poll(70, tank_size=1000)
    assert account.levels == (200, 800)
    assert account.used() == 100
    await account.poll(70, tank_size=0)  # briefly missing
    await account.poll(70, tank_size=1000)
    assert account.levels == (200, 800)


async def test_failed_update_changes_nothing(account):
    await account.poll(80)
    account.fail = True
    await account.poll(0)
    account.fail = False
    await account.poll(79)
    assert account.levels == (100, 400)


# --- Odd AmeriGas records --------------------------------------------------


async def test_api_only_delivery(account):
    """A top-up hidden by usage never shows as a rise in the level."""
    await account.poll(
        21, last_delivery_date=account.days_ago(0), last_delivery_gallons=30.0
    )
    assert account.levels == (75, 0)
    assert account.used() == 0


async def test_gallons_posted_after_the_date(account):
    account.data["last_delivery_gallons"] = 40.0
    await account.poll(20)
    await account.poll(21, last_delivery_date=account.days_ago(0))
    assert account.levels == (None, 0)
    await account.poll(20, last_delivery_gallons=30.0)
    assert account.levels == (75, 0)
    assert account.used() == 5  # burned while waiting for the gallons


async def test_identical_gallons_twice_in_a_row(account):
    await account.poll(20, last_delivery_gallons=50.0)
    await account.poll(20, last_delivery_date=account.days_ago(0))
    assert account.levels == (None, 0)
    await account.poll(20, hours=73)
    assert account.levels == (50, 0)


async def test_api_ahead_of_the_tank_monitor(account):
    """300 gal can't be in a tank that reads 100, so wait for the monitor."""
    await account.poll(
        20, last_delivery_date=account.days_ago(0), last_delivery_gallons=300.0
    )
    assert account.levels == (None, 0)
    await account.poll(80)
    assert account.levels == (100, 400)


async def test_date_then_level_then_gallons(account):
    """The late gallons must not replace the monitor's levels."""
    await account.poll(20, last_delivery_date=account.days_ago(0))
    await account.poll(80)
    await account.poll(79, last_delivery_gallons=300.0)
    assert account.levels == (100, 400)
    assert account.used() == 5


async def test_portal_revises_a_confirmed_delivery(account):
    await account.poll(80, last_delivery_date=account.days_ago(1))
    await account.poll(79, last_delivery_date=account.days_ago(0))
    await account.poll(75, hours=100, last_delivery_gallons=290.0)
    assert account.levels == (100, 400)


@pytest.mark.parametrize("days_ago", [200, -30000])
async def test_impossible_date_is_ignored(account, days_ago):
    real = account.data["last_delivery_date"]
    await account.poll(
        20, last_delivery_date=account.days_ago(days_ago), last_delivery_gallons=30.0
    )
    await account.poll(20, last_delivery_date=real, last_delivery_gallons=350.0)
    await account.poll(20, last_delivery_date=None)
    assert account.levels == (None, 0)
    # and doesn't block the next real one
    await account.poll(
        20, last_delivery_date=account.days_ago(0), last_delivery_gallons=30.0
    )
    assert account.levels == (70, 0)


async def test_unconfirmed_fill_does_not_hide_a_later_delivery(account):
    await account.poll(80)  # AmeriGas never posts this one
    await account.poll(30, hours=24 * 60)
    await account.poll(
        31, last_delivery_date=account.days_ago(0), last_delivery_gallons=40.0
    )
    assert account.levels == (115, 0)
