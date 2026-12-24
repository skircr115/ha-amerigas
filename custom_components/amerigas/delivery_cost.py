"""Works out the price per gallon by matching each delivery to its own bill.

The portal never says what a bill or payment was for, so tank rental and other
charges have to be told apart from fuel by date and by price (issue #22).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
import logging
import math
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1

# A delivery's bill is dated on the delivery date or within this many days after it.
BILL_WINDOW = timedelta(days=14)

# Prices outside this range (USD/gal) are never a fuel price.
MIN_PRICE = 0.50
MAX_PRICE = 20.0

# A bill whose price differs from the previous delivery's by more than this
# factor is assumed to be for something else.
MAX_PRICE_RATIO = 2.0

# Once a delivery is priced, a larger change in its gallons means the portal has
# posted the next delivery's gallons ahead of its date, not a correction.
MAX_GALLONS_CORRECTION = 0.10

MAX_DELIVERIES = 6

SOURCE_BILL = "delivery_bill"
SOURCE_PAYMENT = "payment"
SOURCE_BALANCE = "account_balance"
SOURCE_PREVIOUS = "previous_delivery"
SOURCE_MANUAL = "manual"


def signal_price_updated(entry_id: str) -> str:
    """Return the dispatcher signal sent when the price setting changes."""
    return f"{DOMAIN}_{entry_id}_price_updated"


def storage_key(entry_id: str) -> str:
    """Return the storage key for a config entry."""
    return f"{DOMAIN}.{entry_id}.delivery_cost"


@dataclass
class Delivery:
    """A delivery and, once known, what it cost."""

    date: str  # ISO date
    gallons: float
    amount: float | None = None
    source: str | None = None
    bill_id: str | None = None
    # Price of a bill that was turned down as implausible
    rejected_price: float | None = None

    @property
    def day(self) -> date:
        """Return the delivery date."""
        return date.fromisoformat(self.date)

    @property
    def price(self) -> float | None:
        """Return the price per gallon, or None if not known yet."""
        return None if self.amount is None else self.amount / self.gallons


def _positive(value: Any) -> float | None:
    """Return value as a float if it is a finite number above zero."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _local_day(value: Any) -> date | None:
    """Return the local calendar day of a datetime."""
    return dt_util.as_local(value).date() if isinstance(value, datetime) else None


def _is_plausible(price: float, references: list[float]) -> bool:
    """Return whether a price could be for fuel, given earlier prices."""
    if not MIN_PRICE <= price <= MAX_PRICE:
        return False
    return not references or any(
        ref / MAX_PRICE_RATIO <= price <= ref * MAX_PRICE_RATIO for ref in references
    )


class DeliveryCostTracker:
    """Remembers what each delivery cost, across restarts and later bills."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize the tracker."""
        self._hass = hass
        self._entry_id = entry_id
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, storage_key(entry_id)
        )
        self._account: str | None = None
        self._deliveries: list[Delivery] = []
        self._balance_estimate: float | None = None
        self.manual_price: float = 0.0

    # ------------------------------------------------------------------
    # Results
    # ------------------------------------------------------------------

    @property
    def price(self) -> float | None:
        """Return the price per gallon to use, unrounded."""
        return self._resolve()[0]

    @property
    def source(self) -> str | None:
        """Return where the price came from."""
        return self._resolve()[1]

    def _resolve(self) -> tuple[float | None, str | None]:
        if self.manual_price > 0:
            return self.manual_price, SOURCE_MANUAL
        for delivery in reversed(self._deliveries):
            if delivery.price is not None:
                if delivery is self._deliveries[-1]:
                    return delivery.price, delivery.source
                return delivery.price, SOURCE_PREVIOUS
        if self._balance_estimate is not None:
            return self._balance_estimate, SOURCE_BALANCE
        return None, None

    # ------------------------------------------------------------------
    # Storage
    # ------------------------------------------------------------------

    async def async_load(self) -> None:
        """Load saved deliveries. Unusable data is discarded, not fatal."""
        stored = await self._store.async_load()
        if not stored:
            return
        try:
            deliveries = [Delivery(**item) for item in stored["deliveries"]]
            for delivery in deliveries:
                date.fromisoformat(delivery.date)
                numbers = [delivery.gallons]
                if delivery.amount is not None:
                    numbers.append(delivery.amount)
                if any(_positive(number) != number for number in numbers):
                    raise ValueError(f"bad numbers for {delivery.date}")
            manual_price = _positive(stored["manual_price"]) or 0.0
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            _LOGGER.warning("Ignoring unreadable saved delivery prices: %s", err)
            return
        self._account = stored.get("account")
        self._deliveries = deliveries
        self.manual_price = manual_price

    def _as_dict(self) -> dict[str, Any]:
        return {
            "account": self._account,
            "manual_price": self.manual_price,
            "deliveries": [asdict(delivery) for delivery in self._deliveries],
        }

    async def async_set_manual_price(self, value: float) -> None:
        """Set the price to use instead of the calculated one; 0 clears it."""
        self.manual_price = value
        async_dispatcher_send(self._hass, signal_price_updated(self._entry_id))
        await self._store.async_save(self._as_dict())

    async def async_update(self, data: dict[str, Any]) -> None:
        """Process a portal update and save anything learned from it."""
        before = self._as_dict()
        try:
            self.process(data)
        except Exception:  # noqa: BLE001
            # The price is one sensor group; odd billing data must not take
            # tank level and everything else down with it.
            _LOGGER.exception("Could not work out the price per gallon")
        if (after := self._as_dict()) != before:
            await self._store.async_save(after)

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------

    def process(self, data: dict[str, Any]) -> None:
        """Update delivery prices from parsed portal data."""
        self._balance_estimate = None

        account = data.get("account_number")
        if account and account != "Unknown":
            if self._account not in (None, account):
                _LOGGER.info("Account changed; discarding saved delivery prices")
                self._deliveries = []
            self._account = account

        today = dt_util.now().date()
        if not self._record_delivery(data, today):
            return

        self._match_bills(data.get("bills") or [], today)

        latest = self._deliveries[-1]
        if latest.price is None and not self._gallons_pending(latest, today):
            self._use_payment(latest, data)
        self._prune()

    def _record_delivery(self, data: dict[str, Any], today: date) -> bool:
        """Record the portal's last delivery. Returns False if it isn't usable."""
        day = _local_day(data.get("last_delivery_date"))
        gallons = _positive(data.get("last_delivery_gallons"))
        if day is None or gallons is None or day > today + timedelta(days=1):
            return False

        latest = self._deliveries[-1] if self._deliveries else None
        if latest is None or day > latest.day:
            self._deliveries.append(Delivery(day.isoformat(), gallons))
            return True
        if day < latest.day:
            # A stale page: keep what we know rather than going backwards.
            return False

        if gallons != latest.gallons:
            change = abs(gallons - latest.gallons) / latest.gallons
            if latest.price is None or (
                change <= MAX_GALLONS_CORRECTION and today <= day + BILL_WINDOW
            ):
                latest.gallons = gallons
        return True

    def _gallons_pending(self, delivery: Delivery, today: date) -> bool:
        """Return whether a delivery may still show the previous one's gallons.

        The portal can post a new delivery date before its gallons.
        """
        index = self._deliveries.index(delivery)
        return (
            index > 0
            and delivery.gallons == self._deliveries[index - 1].gallons
            and today <= delivery.day + BILL_WINDOW
        )

    def _match_bills(self, bills: list[dict[str, Any]], today: date) -> None:
        """Give each delivery without a bill the first plausible unused one."""
        bills = sorted(bills, key=lambda bill: bill["date"])
        by_id = {bill["id"]: bill for bill in bills}
        used = {d.bill_id for d in self._deliveries if d.bill_id}
        latest = self._deliveries[-1]
        reference: float | None = None
        previous_rejected: float | None = None

        for delivery in self._deliveries:
            # A second delivery in a row at an "implausible" price means the
            # price really changed, or that the earlier match was wrong.
            references = [
                price for price in (reference, previous_rejected) if price is not None
            ]
            if delivery.bill_id:
                self._apply_correction(delivery, by_id.get(delivery.bill_id), today)
            elif (
                delivery is latest or delivery.price is None
            ) and not self._gallons_pending(delivery, today):
                delivery.rejected_price = None
                for bill in bills:
                    if (
                        bill["id"] in used
                        or not delivery.day <= bill["date"] <= delivery.day + BILL_WINDOW
                    ):
                        continue
                    price = bill["amount"] / delivery.gallons
                    if not _is_plausible(price, references):
                        if delivery.rejected_price is None:
                            delivery.rejected_price = price
                        continue
                    delivery.amount = bill["amount"]
                    delivery.source = SOURCE_BILL
                    delivery.bill_id = bill["id"]
                    delivery.rejected_price = None
                    used.add(bill["id"])
                    break

            previous_rejected = delivery.rejected_price
            if delivery.price is not None:
                reference = delivery.price

    @staticmethod
    def _apply_correction(
        delivery: Delivery, bill: dict[str, Any] | None, today: date
    ) -> None:
        """Follow a change to an already matched bill's amount."""
        if (
            bill
            and today <= delivery.day + BILL_WINDOW
            and _is_plausible(bill["amount"] / delivery.gallons, [delivery.price])
        ):
            delivery.amount = bill["amount"]

    def _use_payment(self, delivery: Delivery, data: dict[str, Any]) -> None:
        """Fall back to payments when the portal's list can't show the bill."""
        since = data.get("billing_activity_since")
        if since is not None and since <= delivery.day:
            # The list goes back far enough to show this delivery's bill, so a
            # payment without a matching bill is for something else.
            return

        references = [d.price for d in self._deliveries if d.price is not None][-1:]
        paid_on = _local_day(data.get("last_payment_date"))
        if paid_on is None:
            return

        if paid_on >= delivery.day:
            terms = timedelta(days=data.get("payment_terms_days") or 0)
            amount = _positive(data.get("last_payment_amount"))
            if (
                amount is not None
                and paid_on <= delivery.day + BILL_WINDOW + terms
                and _is_plausible(amount / delivery.gallons, references)
            ):
                delivery.amount = amount
                delivery.source = SOURCE_PAYMENT
        elif since is None:
            # Not paid yet and no bill list at all: use what is owed. This is
            # never saved, since the balance changes with every charge.
            owed = _positive(data.get("account_balance")) or _positive(
                data.get("amount_due")
            )
            if owed is not None and _is_plausible(owed / delivery.gallons, references):
                self._balance_estimate = owed / delivery.gallons

    def _prune(self) -> None:
        """Drop old deliveries, always keeping the newest known price."""
        recent = self._deliveries[-MAX_DELIVERIES:]
        if not any(d.price is not None for d in recent):
            older = [
                d for d in self._deliveries[:-MAX_DELIVERIES] if d.price is not None
            ]
            recent = older[-1:] + recent
        self._deliveries = recent
