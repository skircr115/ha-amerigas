"""The price per gallon must come from the delivery's own bill (issue #22)."""
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.amerigas.api import AmeriGasAPI
from custom_components.amerigas.const import DOMAIN
from custom_components.amerigas.delivery_cost import (
    MAX_DELIVERIES,
    DeliveryCostTracker,
    storage_key,
)

DAY0 = date(2026, 5, 4)  # the delivery


def day(offset):
    return DAY0 + timedelta(days=offset)


def at(offset):
    d = day(offset)
    return datetime(d.year, d.month, d.day, tzinfo=dt_util.get_default_time_zone())


def bill(offset, amount, bill_id=None):
    return {"id": bill_id or f"{offset}/{amount}", "date": day(offset), "amount": amount}


def portal(delivered=0, gallons=200.0, bills=(), since=-60, **extra):
    return {
        "account_number": "A1",
        "last_delivery_date": None if delivered is None else at(delivered),
        "last_delivery_gallons": gallons,
        "bills": list(bills),
        "billing_activity_since": None if since is None else day(since),
        "payment_terms_days": 1,
        **extra,
    }


@pytest.fixture
def tracker():
    with patch("custom_components.amerigas.delivery_cost.Store"):
        return DeliveryCostTracker(MagicMock(), "entry")


def poll(tracker, now, data):
    """Process an update as if today were DAY0 + now."""
    with patch(
        "custom_components.amerigas.delivery_cost.dt_util.now", return_value=at(now)
    ):
        tracker.process(data)
    price = tracker.price
    return (None if price is None else round(price, 2)), tracker.source


FUEL = bill(1, 600.0, "fuel")  # $3.00/gal


# --- choosing the bill ------------------------------------------------------


def test_rental_paid_after_delivery_is_ignored(tracker):
    """The reported bug: a later rental payment replaced the fuel price."""
    assert poll(tracker, 1, portal(bills=[FUEL])) == (3.0, "delivery_bill")
    data = portal(
        bills=[FUEL, bill(40, 150.0)], last_payment_date=at(41), last_payment_amount=150.0
    )
    assert poll(tracker, 41, data) == (3.0, "delivery_bill")


def test_rental_billed_before_but_paid_after_delivery(tracker):
    data = portal(
        bills=[bill(-1, 500.0)], last_payment_date=at(1), last_payment_amount=500.0
    )
    assert poll(tracker, 1, data) == (None, None)


def test_price_survives_bill_dropping_off_the_list(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    data = portal(
        bills=[bill(200, 150.0)],
        since=200,
        last_payment_date=at(201),
        last_payment_amount=150.0,
    )
    assert poll(tracker, 201, data) == (3.0, "delivery_bill")


@pytest.mark.parametrize(
    ("offset", "expected"), [(-1, None), (0, 3.0), (14, 3.0), (15, None)]
)
def test_bill_window(tracker, offset, expected):
    assert poll(tracker, 20, portal(bills=[bill(offset, 600.0)]))[0] == expected


def test_old_bill_found_on_first_install_months_later(tracker):
    bills = [bill(100, 150.0), FUEL, bill(-10, 150.0)]  # any order
    assert poll(tracker, 200, portal(bills=bills)) == (3.0, "delivery_bill")


@pytest.mark.parametrize("amount", [50.0, 5000.0])
def test_absurd_first_price_is_rejected(tracker, amount):
    assert poll(tracker, 1, portal(bills=[bill(0, amount)])) == (None, None)
    assert poll(tracker, 1, portal(bills=[bill(0, amount), FUEL]))[0] == 3.0


# --- the next delivery ------------------------------------------------------


def test_previous_price_kept_until_new_bill(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    assert poll(tracker, 100, portal(100, 150.0, [FUEL])) == (3.0, "previous_delivery")
    bills = [FUEL, bill(102, 525.0)]
    assert poll(tracker, 102, portal(100, 150.0, bills)) == (3.5, "delivery_bill")


def test_rental_between_delivery_and_its_bill(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    bills = [FUEL, bill(101, 150.0)]  # $1.00/gal, vs $3.00 before
    assert poll(tracker, 101, portal(100, 150.0, bills)) == (3.0, "previous_delivery")
    bills.append(bill(103, 480.0))
    assert poll(tracker, 103, portal(100, 150.0, bills)) == (3.2, "delivery_bill")


def test_rental_on_same_bill_as_small_fill(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    bills = [FUEL, bill(101, 90.0 + 200.0)]  # 30 gal plus rental = $9.67/gal
    assert poll(tracker, 101, portal(100, 30.0, bills)) == (3.0, "previous_delivery")


def test_real_price_jump_accepted_on_second_delivery(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    bills = [FUEL, bill(101, 1400.0)]
    assert poll(tracker, 101, portal(100, 200.0 + 1, bills))[0] == 3.0
    bills.append(bill(201, 1450.0))
    assert poll(tracker, 201, portal(200, 202.0, bills)) == (7.18, "delivery_bill")


def test_two_deliveries_before_either_bill(tracker):
    poll(tracker, 0, portal(0, 200.0))
    poll(tracker, 3, portal(3, 100.0))
    first = bill(4, 600.0)
    assert poll(tracker, 4, portal(3, 100.0, [first])) == (3.0, "previous_delivery")
    bills = [first, bill(5, 310.0)]
    assert poll(tracker, 5, portal(3, 100.0, bills)) == (3.1, "delivery_bill")


def test_identical_bills_without_ids_are_not_confused(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    # Second delivery inside the first one's window must not reuse its bill
    assert poll(tracker, 3, portal(1, 190.0, [FUEL])) == (3.0, "previous_delivery")


# --- portal quirks ----------------------------------------------------------


def test_date_posted_before_gallons(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    bills = [FUEL, bill(101, 330.0)]
    # 330 / 200 (stale gallons) would look like a plausible $1.65
    assert poll(tracker, 101, portal(100, 200.0, bills)) == (3.0, "previous_delivery")
    assert poll(tracker, 102, portal(100, 100.0, bills)) == (3.3, "delivery_bill")


def test_two_fills_of_exactly_the_same_size(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    bills = [FUEL, bill(101, 640.0)]
    assert poll(tracker, 101, portal(100, 200.0, bills))[0] == 3.0
    assert poll(tracker, 115, portal(100, 200.0, bills)) == (3.2, "delivery_bill")


def test_gallons_posted_before_date(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    assert poll(tracker, 100, portal(0, 100.0, [FUEL])) == (3.0, "delivery_bill")
    assert poll(tracker, 101, portal(100, 100.0, [FUEL, bill(101, 330.0)]))[0] == 3.3


def test_small_corrections_are_followed(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    assert poll(tracker, 2, portal(gallons=192.0, bills=[FUEL]))[0] == 3.12
    assert poll(tracker, 3, portal(gallons=192.0, bills=[bill(1, 576.0, "fuel")]))[0] == 3.0
    # A credit months later doesn't rewrite the price
    assert poll(tracker, 90, portal(gallons=192.0, bills=[bill(1, 400.0, "fuel")]))[0] == 3.0


@pytest.mark.parametrize(
    "bad",
    [
        {"delivered": None},
        {"delivered": -30},  # stale page
        {"delivered": 3650},  # date typo in the future
        {"gallons": 0.0},
        {"gallons": -5.0},
        {"gallons": None},
        {"gallons": float("nan")},
        {"gallons": float("inf")},
    ],
)
def test_bad_delivery_data_keeps_price_and_recovers(tracker, bad):
    poll(tracker, 1, portal(bills=[FUEL]))
    assert poll(tracker, 2, portal(**{"bills": [FUEL], **bad})) == (3.0, "delivery_bill")
    bills = [FUEL, bill(101, 330.0)]
    assert poll(tracker, 101, portal(100, 100.0, bills)) == (3.3, "delivery_bill")


def test_changed_account_starts_over(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    for unknown in ("Unknown", None):
        assert poll(tracker, 2, portal(bills=[FUEL], account_number=unknown))[0] == 3.0
    assert poll(tracker, 2, portal(0, 50.0, account_number="B2")) == (None, None)


def test_many_unbilled_deliveries_keep_last_price(tracker):
    poll(tracker, 1, portal(bills=[FUEL]))
    for i in range(1, 30):
        result = poll(tracker, i * 30, portal(i * 30, 100.0 + i, [FUEL]))
        assert result == (3.0, "previous_delivery")
    assert len(tracker._deliveries) <= MAX_DELIVERIES + 1


# --- accounts without a usable bill list ------------------------------------


def paid(offset, amount):
    return {"last_payment_date": at(offset), "last_payment_amount": amount}


def test_payment_used_and_kept_when_no_bill_list(tracker):
    assert poll(tracker, 5, portal(since=None, **paid(5, 600.0))) == (3.0, "payment")
    assert poll(tracker, 60, portal(since=None, **paid(60, 150.0))) == (3.0, "payment")


def test_bill_replaces_payment(tracker):
    poll(tracker, 5, portal(since=None, **paid(5, 500.0)))
    assert poll(tracker, 6, portal(bills=[FUEL])) == (3.0, "delivery_bill")


def test_payment_long_after_delivery_is_not_used(tracker):
    assert poll(tracker, 60, portal(since=None, **paid(60, 500.0))) == (None, None)
    # Net-30 terms leave room for it
    data = portal(since=None, **paid(40, 500.0), )
    assert poll(tracker, 60, {**data, "payment_terms_days": 30})[1] == "payment"


def test_balance_used_only_until_paid(tracker):
    data = portal(since=None, **paid(-20, 150.0), account_balance=600.0)
    assert poll(tracker, 1, data) == (3.0, "account_balance")
    data = portal(since=None, **paid(-20, 150.0), account_balance=0.0, amount_due=0.0)
    assert poll(tracker, 2, data) == (None, None)
    assert poll(tracker, 3, portal(since=None, **paid(3, 610.0))) == (3.05, "payment")


def test_no_payment_date(tracker):
    data = portal(since=None, last_payment_date=None, last_payment_amount=600.0)
    assert poll(tracker, 1, data) == (None, None)


# --- parsing ----------------------------------------------------------------


def parse(running_balance):
    api = AmeriGasAPI("user@example.com", "pw", MagicMock())
    return api._parse_account_data({"runningBalanceViewModel": running_balance})


def test_parse_activity():
    data = parse({"Activities": [
        {"Date": "05/06/2026", "Activity": "Payment Received", "Amount": "-$1,234.50"},
        {"Date": "05/05/2026", "Activity": "Bill Issued", "Amount": "$1,234.50", "DocumentNumber": "9"},
        {"Date": "05/04/2026", "Activity": " bill issued ", "Amount": "$20.00", "DocumentNumber": None},
        {"Date": "05/03/2026", "Activity": "Bill Issued", "Amount": "-$20.00"},
        {"Date": "05/03/2026", "Activity": "Bill Issued", "Amount": "($20.00)"},
        {"Date": "05/03/2026", "Activity": "Bill Issued", "Amount": "nan"},
        {"Date": "05/03/2026", "Activity": "Bill Issued", "Amount": None},
        {"Date": "05/01/2026", "Activity": None, "Amount": "$1.00"},
        {"Date": "13/45/2026", "Activity": "Bill Issued", "Amount": "$1.00"},
        {"Date": None, "Activity": "Bill Issued", "Amount": "$1.00"},
        None,
        "text",
    ]})
    assert data["bills"] == [
        {"id": "9", "date": date(2026, 5, 5), "amount": 1234.5},
        {"id": "2026-05-04/20.00", "date": date(2026, 5, 4), "amount": 20.0},
    ]
    assert data["billing_activity_since"] == date(2026, 5, 1)


@pytest.mark.parametrize(
    "running_balance",
    [None, "", [], {}, {"Activities": None}, {"Activities": {}}, {"Activities": []}],
)
def test_parse_missing_activity(running_balance):
    data = parse(running_balance)
    assert data["bills"] == []
    assert data["billing_activity_since"] is None


# --- in Home Assistant ------------------------------------------------------


@pytest.fixture
def portal_data():
    """Data the mocked portal returns; tests change it between updates."""
    delivered = dt_util.now() - timedelta(days=3)
    data = parse(None)
    data.update(
        tank_size=500,
        tank_level=60,
        account_number="A1",
        last_delivery_date=delivered,
        last_delivery_gallons=200.0,
        bills=[{"id": "fuel", "date": dt_util.as_local(delivered).date(), "amount": 600.0}],
        billing_activity_since=date(2020, 1, 1),
    )
    with patch(
        "custom_components.amerigas.AmeriGasAPI.async_get_data",
        side_effect=lambda: dict(data),
    ):
        yield data


async def setup(hass, entry=None):
    if entry is None:
        entry = MockConfigEntry(
            domain=DOMAIN, data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "pw"}
        )
        entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def entity_id(hass, platform, unique_id):
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)


def cost(hass):
    return hass.states.get(entity_id(hass, "sensor", "propane_cost_per_gallon"))


async def test_price_and_override_survive_reload(hass, portal_data):
    entry = await setup(hass)
    assert (cost(hass).state, cost(hass).attributes["price_source"]) == ("3.0", "delivery_bill")
    refill = entity_id(hass, "sensor", "propane_estimated_refill_cost")
    assert float(hass.states.get(refill).state) == 300.0  # (400 - 300) gal

    async def override(value):
        number = entity_id(hass, "number", f"{entry.entry_id}_price_per_gallon_override")
        assert number == "number.amerigas_propane_price_per_gallon_override"
        await hass.services.async_call(
            "number", "set_value", {"entity_id": number, "value": value}, blocking=True
        )
        await hass.async_block_till_done()

    await override(2.5)
    assert (cost(hass).state, cost(hass).attributes["price_source"]) == ("2.5", "manual")
    assert float(hass.states.get(refill).state) == 250.0

    portal_data["bills"] = []  # the bill has dropped off the list
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert cost(hass).state == "2.5"

    await override(0)
    assert (cost(hass).state, cost(hass).attributes["price_source"]) == ("3.0", "delivery_bill")


async def test_override_works_without_any_delivery(hass, portal_data, hass_storage):
    portal_data.update(last_delivery_date=None, last_delivery_gallons=0.0, bills=[])
    entry = await setup(hass)
    assert cost(hass).state == "unavailable"
    await hass.data[DOMAIN][entry.entry_id]["cost_tracker"].async_set_manual_price(2.5)
    await hass.async_block_till_done()
    assert cost(hass).state == "2.5"


@pytest.mark.parametrize(
    "stored",
    [
        {},
        [],
        {"deliveries": None, "manual_price": 0},
        {"deliveries": [{"date": "x", "gallons": 1.0}], "manual_price": 0},
        {"deliveries": [{"date": "2026-01-01", "gallons": 0}], "manual_price": 0},
        {"deliveries": [{"date": "2026-01-01", "gallons": "9"}], "manual_price": 0},
        {"deliveries": [{"surprise": 1}], "manual_price": 0},
    ],
)
async def test_unreadable_storage_is_ignored(hass, portal_data, hass_storage, stored):
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "pw"}
    )
    key = storage_key(entry.entry_id)
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": stored}
    entry.add_to_hass(hass)
    await setup(hass, entry)
    assert cost(hass).state == "3.0"


async def test_unexpected_billing_data_does_not_break_other_sensors(
    hass, portal_data, caplog
):
    portal_data["bills"] = [{"nonsense": True}]
    await setup(hass)
    assert cost(hass).state == "unknown"
    level = entity_id(hass, "sensor", "amerigas_tank_level")
    assert hass.states.get(level).state == "60"
    assert "Could not work out the price per gallon" in caplog.text


async def test_removing_the_integration_deletes_saved_prices(
    hass, portal_data, hass_storage
):
    entry = await setup(hass)
    key = storage_key(entry.entry_id)
    assert hass_storage[key]["data"]["deliveries"][0]["amount"] == 600.0
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
