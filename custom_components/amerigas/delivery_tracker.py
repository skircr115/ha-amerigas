"""Delivery tracking and automatic pre-delivery level capture."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
SAVE_DELAY = 5  # seconds

# Minimum rise between two readings to be treated as a delivery: 10 gallons, or
# 2.5% of the tank if that is more. The portal reports whole percents, so on a
# 1,000 gal tank a single 1% wobble is already 10 gallons.
DELIVERY_LEVEL_JUMP_THRESHOLD: float = 10.0
DELIVERY_LEVEL_JUMP_FRACTION: float = 0.025

# No appliance burns this share of a tank between two readings a day or less
# apart, so a bigger drop (or a drop to zero) is treated as a sensor dropout.
DROPOUT_FRACTION: float = 0.25
DROPOUT_MAX_READING_GAP = timedelta(hours=24)

# How long a suspected dropout or spike may last and still be recognised when
# the level returns to where it was.
GLITCH_WINDOW = timedelta(days=7)

# Rises this soon after a detected fill belong to the same fill (a reading taken
# while the truck was pumping, or the gauge settling).
SAME_FILL_WINDOW = timedelta(hours=24)

# How far AmeriGas's delivery date may be from the readings that showed the fill
# and still describe that fill. The tank monitor can report late.
DATE_MATCH_BEFORE = timedelta(days=7)
DATE_MATCH_AFTER = timedelta(days=2)

# How long to wait for AmeriGas to post consistent figures for a delivery that
# the tank level didn't show, before using what is there.
API_CAPTURE_MAX_WAIT = timedelta(hours=72)


def storage_key(entry_id: str) -> str:
    """Return the storage key for a config entry's delivery state."""
    return f"{DOMAIN}.{entry_id}.delivery"


@dataclass
class Fill:
    """A fill seen in the tank level."""

    window_start: datetime  # last reading before the level rose
    detected_at: datetime  # most recent reading that showed the rise
    # Values this fill replaced, restored if it turns out to be a sensor spike
    replaced_pre: float | None = None
    replaced_post: float = 0.0
    posted: bool = False  # AmeriGas has posted this delivery


@dataclass
class PendingDelivery:
    """A delivery AmeriGas has dated but the tank level hasn't shown."""

    since: datetime
    gallons_before: float  # last_delivery_gallons before the date changed
    highest_level: float  # highest level seen since the date changed


@dataclass
class Dropout:
    """A drop too large to be consumption."""

    since: datetime
    level_before: float


class DeliveryTracker:
    """Tracks deliveries and automatically captures pre-delivery tank levels.

    Two independent trigger paths detect a delivery:

    1. **Level jump**: the tank level rises by at least the jump threshold
       between two readings. Both the pre-fill and post-fill levels come from
       the tank monitor, so they don't depend on the delivery slip or on
       AmeriGas posting the delivery.

    2. **Date change**: AmeriGas posts a newer last_delivery_date. If a level
       jump around that date already captured the delivery, this only confirms
       it. Otherwise the pre-delivery level is derived from the API's gallons.

    The tracker owns the captured levels and its comparison baseline. Both are
    stored on disk, so a delivery made while Home Assistant is off is still
    detected on the next start.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator,
        entry_id: str,
    ):
        """Initialize the delivery tracker."""
        self.hass = hass
        self.coordinator = coordinator
        self.entry_id = entry_id
        self._store: Store | None = None
        self._unsub: Any = None

        # Captured levels. None means nothing was ever captured or set.
        self._pre_delivery_level: float | None = None
        self._post_fill_gallons: float = 0.0

        # Comparison baseline
        self._previous_tank_gallons: float | None = None
        self._previous_tank_size: float | None = None
        self._previous_reading_at: datetime | None = None
        self._last_known_delivery_date: datetime | None = None
        self._last_known_delivery_gallons: float = 0.0

        self._fill: Fill | None = None
        self._pending: PendingDelivery | None = None
        self._dropout: Dropout | None = None

    # ------------------------------------------------------------------
    # Lifecycle and storage
    # ------------------------------------------------------------------

    async def async_start(self) -> None:
        """Load the stored state, process the startup reading and listen."""
        self._store = Store(self.hass, STORAGE_VERSION, storage_key(self.entry_id))
        try:
            if stored := await self._store.async_load():
                self._restore(stored)
        except Exception as err:  # noqa: BLE001 - never block setup on this
            _LOGGER.warning("Ignoring unreadable stored delivery state: %s", err)

        self._unsub = self.coordinator.async_add_listener(
            self._handle_coordinator_update
        )
        # The first refresh ran before this listener existed
        self._handle_coordinator_update()

    async def async_stop(self) -> None:
        """Stop listening and write the state to disk."""
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._store:
            await self._store.async_save(self._as_dict())

    def _save(self) -> None:
        if self._store:
            self._store.async_delay_save(self._as_dict, SAVE_DELAY)

    def _as_dict(self) -> dict[str, Any]:
        """Return the state as JSON-serializable data."""

        def iso(value: datetime | None) -> str | None:
            return value.isoformat() if value else None

        fill, pending, dropout = self._fill, self._pending, self._dropout
        return {
            "pre_delivery_level": self._pre_delivery_level,
            "post_fill_gallons": self._post_fill_gallons,
            "previous_tank_gallons": self._previous_tank_gallons,
            "previous_tank_size": self._previous_tank_size,
            "previous_reading_at": iso(self._previous_reading_at),
            "last_known_delivery_date": iso(self._last_known_delivery_date),
            "last_known_delivery_gallons": self._last_known_delivery_gallons,
            "fill": fill
            and {
                "window_start": iso(fill.window_start),
                "detected_at": iso(fill.detected_at),
                "replaced_pre": fill.replaced_pre,
                "replaced_post": fill.replaced_post,
                "posted": fill.posted,
            },
            "pending": pending
            and {
                "since": iso(pending.since),
                "gallons_before": pending.gallons_before,
                "highest_level": pending.highest_level,
            },
            "dropout": dropout
            and {
                "since": iso(dropout.since),
                "level_before": dropout.level_before,
            },
        }

    def _restore(self, data: dict[str, Any]) -> None:
        """Load state written by _as_dict. Raises without changing anything."""

        def number(value: Any) -> float | None:
            return None if value is None else float(value)

        def when(value: Any) -> datetime | None:
            return None if value is None else datetime.fromisoformat(value)

        fill, pending, dropout = data["fill"], data["pending"], data["dropout"]
        restored = {
            "_pre_delivery_level": number(data["pre_delivery_level"]),
            "_post_fill_gallons": float(data["post_fill_gallons"]),
            "_previous_tank_gallons": number(data["previous_tank_gallons"]),
            "_previous_tank_size": number(data["previous_tank_size"]),
            "_previous_reading_at": when(data["previous_reading_at"]),
            "_last_known_delivery_date": when(data["last_known_delivery_date"]),
            "_last_known_delivery_gallons": float(data["last_known_delivery_gallons"]),
            "_fill": fill
            and Fill(
                window_start=datetime.fromisoformat(fill["window_start"]),
                detected_at=datetime.fromisoformat(fill["detected_at"]),
                replaced_pre=number(fill["replaced_pre"]),
                replaced_post=float(fill["replaced_post"]),
                posted=bool(fill["posted"]),
            ),
            "_pending": pending
            and PendingDelivery(
                since=datetime.fromisoformat(pending["since"]),
                gallons_before=float(pending["gallons_before"]),
                highest_level=float(pending["highest_level"]),
            ),
            "_dropout": dropout
            and Dropout(
                since=datetime.fromisoformat(dropout["since"]),
                level_before=float(dropout["level_before"]),
            ),
        }
        self.__dict__.update(restored)

    # ------------------------------------------------------------------
    # Update handling
    # ------------------------------------------------------------------

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle coordinator data updates to detect new deliveries."""
        data = self.coordinator.data
        if not data or self.coordinator.last_update_success is False:
            return

        tank_size = data.get("tank_size")
        tank_level_pct = data.get("tank_level")
        if tank_level_pct is None or not tank_size or tank_size <= 0:
            # No usable level this poll. Skip delivery detection and keep the
            # previous level, so a missing reading can't look like a fill.
            return
        tank_level_pct = max(0, min(100, tank_level_pct))
        current = round(tank_size * (tank_level_pct / 100), 2)
        now = dt_util.utcnow()

        self._handle_tank_size(tank_size)
        self._handle_level(current, tank_size, now)
        self._previous_tank_gallons = current
        self._previous_tank_size = tank_size
        self._previous_reading_at = now

        self._handle_delivery_date(current, data, now)
        self._save()

    def _handle_tank_size(self, tank_size: float) -> None:
        """Rescale stored gallons when the reported tank size changes.

        The monitor measures a percentage, so a corrected tank size changes
        every gallon figure without any propane being delivered.
        """
        old_size = self._previous_tank_size
        if not old_size or old_size == tank_size:
            return
        ratio = tank_size / old_size
        _LOGGER.info("Tank size changed from %s to %s gal", old_size, tank_size)

        def scale(value: float | None) -> float | None:
            return None if value is None else round(value * ratio, 2)

        self._pre_delivery_level = scale(self._pre_delivery_level)
        self._post_fill_gallons = scale(self._post_fill_gallons)
        self._previous_tank_gallons = scale(self._previous_tank_gallons)
        if self._fill:
            self._fill.replaced_pre = scale(self._fill.replaced_pre)
            self._fill.replaced_post = scale(self._fill.replaced_post)
        if self._pending:
            self._pending.highest_level = scale(self._pending.highest_level)
        if self._dropout:
            self._dropout.level_before = scale(self._dropout.level_before)

    def _handle_level(self, current: float, tank_size: float, now: datetime) -> None:
        """Compare this reading with the previous one (level-jump trigger)."""
        previous = self._previous_tank_gallons
        if previous is None:
            return
        previous_at = self._previous_reading_at or now
        threshold = max(
            DELIVERY_LEVEL_JUMP_THRESHOLD, tank_size * DELIVERY_LEVEL_JUMP_FRACTION
        )
        change = current - previous

        if self._dropout and not _within(self._dropout.since, now, GLITCH_WINDOW):
            self._dropout = None

        if change <= -threshold:
            self._handle_drop(current, previous, previous_at, tank_size, threshold, now)
            return

        if change < threshold:
            # The gauge can settle slightly higher just after a fill
            if (
                self._fill
                and 0 < self._post_fill_gallons < current
                and _within(self._fill.detected_at, now, SAME_FILL_WINDOW)
            ):
                self._post_fill_gallons = current
            return

        pre_fill = previous
        if self._dropout:
            level_before = self._dropout.level_before
            if current < level_before + threshold:
                _LOGGER.info(
                    "Tank level back to %.1f gal after dropping from %.1f gal; "
                    "treating it as a sensor dropout, not a delivery",
                    current,
                    level_before,
                )
                if current > level_before - threshold:
                    self._dropout = None
                return
            # Filled during the dropout: the low reading wasn't the real level
            pre_fill = level_before
            self._dropout = None

        self._capture_from_level(pre_fill, current, previous_at, now)

    def _handle_drop(
        self,
        current: float,
        previous: float,
        previous_at: datetime,
        tank_size: float,
        threshold: float,
        now: datetime,
    ) -> None:
        """Recognise drops that can't be consumption."""
        if (
            self._fill
            and self._post_fill_gallons > 0
            and self._pre_delivery_level is not None
            and abs(current - self._pre_delivery_level) < threshold
            and _within(self._fill.detected_at, now, GLITCH_WINDOW)
            and not self._fill.posted
        ):
            _LOGGER.info(
                "Tank level fell straight back to %.1f gal; treating the earlier "
                "rise to %.1f gal as a sensor spike, not a delivery",
                current,
                self._post_fill_gallons,
            )
            self._pre_delivery_level = self._fill.replaced_pre
            self._post_fill_gallons = self._fill.replaced_post
            self._fill = None
            return

        if (
            self._dropout is None
            and _within(previous_at, now, DROPOUT_MAX_READING_GAP)
            and (current == 0 or previous - current >= tank_size * DROPOUT_FRACTION)
        ):
            self._dropout = Dropout(since=now, level_before=previous)

    def _capture_from_level(
        self, pre_fill: float, post_fill: float, previous_at: datetime, now: datetime
    ) -> None:
        """Store the levels of a fill seen in the tank level."""
        if self._fill and _within(self._fill.detected_at, now, SAME_FILL_WINDOW):
            # Second part of a fill that a reading split in two: the level
            # before the first part is still the pre-delivery level.
            self._fill.detected_at = now
        else:
            self._fill = Fill(
                window_start=previous_at,
                detected_at=now,
                replaced_pre=self._pre_delivery_level,
                replaced_post=self._post_fill_gallons,
            )
            self._pre_delivery_level = round(pre_fill, 2)

        self._post_fill_gallons = round(post_fill, 2)
        if self._pending:
            # AmeriGas posted this delivery before the monitor reported it
            self._fill.posted = True
            self._pending = None
        _LOGGER.info(
            "Delivery detected from the tank level: %.1f → %.1f gal",
            self._pre_delivery_level or 0.0,
            post_fill,
        )

    def _handle_delivery_date(
        self, current: float, data: dict[str, Any], now: datetime
    ) -> None:
        """Handle AmeriGas's own delivery record (date-change trigger)."""
        gallons = data.get("last_delivery_gallons") or 0.0
        date = data.get("last_delivery_date")
        if isinstance(date, datetime):
            date = dt_util.as_utc(date)
        else:
            date = None

        known = self._last_known_delivery_date
        # An older date is a portal correction or hiccup, and one in the future
        # would block every real delivery until then. Neither is a delivery.
        if date and date <= now + DATE_MATCH_AFTER and (known is None or date > known):
            self._last_known_delivery_date = date
            if self._matches_fill(date):
                _LOGGER.info(
                    "Delivery on %s confirmed by AmeriGas; keeping the levels "
                    "captured from the tank monitor",
                    date.date(),
                )
                self._fill.posted = True
                self._pending = None
            elif known is not None:
                self._pending = PendingDelivery(
                    since=now,
                    gallons_before=self._last_known_delivery_gallons,
                    highest_level=current,
                )

        if self._pending:
            self._capture_from_api(current, gallons, now)

        if gallons > 0:
            self._last_known_delivery_gallons = gallons

    def _capture_from_api(self, current: float, gallons: float, now: datetime) -> None:
        """Derive the pre-delivery level from AmeriGas's delivery gallons.

        Waits while the gallons still belong to the previous delivery, or while
        the tank holds less than was delivered (the monitor hasn't reported the
        fill yet, so a level jump should follow).
        """
        pending = self._pending
        pending.highest_level = max(pending.highest_level, current)
        if gallons <= 0:
            return
        if _within(pending.since, now, API_CAPTURE_MAX_WAIT) and (
            gallons == pending.gallons_before or pending.highest_level < gallons
        ):
            return

        # The highest level since the date changed is closest to the full level
        self._pre_delivery_level = round(max(0.0, pending.highest_level - gallons), 2)
        self._post_fill_gallons = 0.0  # Not available on this path
        self._fill = None
        self._pending = None
        _LOGGER.info(
            "Delivery detected from AmeriGas's records: pre-delivery level %.2f gal",
            self._pre_delivery_level,
        )

    def _matches_fill(self, date: datetime) -> bool:
        """Return if a delivery date describes the last fill seen in the level."""
        return (
            self._fill is not None
            and self._fill.window_start - DATE_MATCH_BEFORE
            <= date
            <= self._fill.detected_at + DATE_MATCH_AFTER
        )

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    @property
    def pre_delivery_level(self) -> float | None:
        """Return the pre-delivery level, or None if there has never been one."""
        return self._pre_delivery_level

    @property
    def post_fill_gallons(self) -> float:
        """Return the tank monitor reading after the last fill (0 if unknown)."""
        return self._post_fill_gallons

    @property
    def unposted_fill_time(self) -> datetime | None:
        """Return when the last fill was seen, if AmeriGas hasn't posted it yet."""
        if (
            self._fill is None
            or self._post_fill_gallons <= 0
            or self._fill.posted
        ):
            return None
        return self._fill.detected_at

    @callback
    def set_manual_level(self, value: float) -> None:
        """Set the pre-delivery level by hand.

        This replaces whatever was captured for the current delivery, so
        sensors use this level plus AmeriGas's delivery gallons.
        """
        self._pre_delivery_level = value
        self._post_fill_gallons = 0.0
        self._pending = None
        self._save()

    @callback
    def adopt_restored_level(self, value: float) -> None:
        """Take over a level saved by a version without stored tracker state."""
        if self._pre_delivery_level is None:
            self._pre_delivery_level = value
            self._save()


def _within(start: datetime, now: datetime, window: timedelta) -> bool:
    """Return if now is at most window after start (False if the clock went back)."""
    return timedelta(0) <= now - start <= window


class PreDeliveryLevelNumber(NumberEntity, RestoreEntity):
    """Number entity storing the auto-captured pre-delivery tank level.

    Automatically updated by DeliveryTracker on each delivery.
    Manually adjustable via the amerigas.set_pre_delivery_level service.

    The value lives in DeliveryTracker, which stores it across restarts. This
    entity shows it and lets the user override it.
    """

    _attr_has_entity_name = True  # Creates name based on device (e.g., "AmeriGas Propane Pre-Delivery Tank Level")
    _attr_name = "Pre-Delivery Tank Level"
    _attr_icon = "mdi:gauge-empty"
    _attr_native_unit_of_measurement = UnitOfVolume.GALLONS
    _attr_mode = NumberMode.BOX
    _attr_native_step = 0.1
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry, tracker: DeliveryTracker):
        """Initialize the number entity."""
        self.coordinator = coordinator
        self._tracker = tracker
        self._attr_unique_id = f"{entry.entry_id}_pre_delivery_level"  # Stable unique_id for entity registry lookups
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "AmeriGas Propane",
            "manufacturer": "AmeriGas",
            "model": "AmeriGas Account",
        }

        # Set min/max based on tank size when available
        self._attr_native_min_value = 0.0
        self._attr_native_max_value = 1000.0

    async def async_added_to_hass(self) -> None:
        """Restore last state when entity is added."""
        await super().async_added_to_hass()

        # Upgrading from a version where only this entity stored the level
        if (
            self._tracker.pre_delivery_level is None
            and (last_state := await self.async_get_last_state()) is not None
        ):
            try:
                level = float(last_state.state)
            except ValueError:  # unknown or unavailable
                level = 0.0
            if level > 0:
                self._tracker.adopt_restored_level(level)

        self._update_tank_limits()

        self.async_on_remove(
            self.coordinator.async_add_listener(self._handle_coordinator_update)
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_tank_limits()
        self.async_write_ha_state()

    def _update_tank_limits(self) -> None:
        """Update min/max based on current tank size."""
        if self.coordinator.data and (tank_size := self.coordinator.data.get("tank_size")):
            self._attr_native_max_value = float(tank_size)

    @property
    def native_value(self) -> float:
        """Return the current value (0 until a delivery is captured)."""
        return self._tracker.pre_delivery_level or 0.0

    async def async_set_native_value(self, value: float) -> None:
        """Set the level by hand. Automatic captures don't go through here."""
        self._tracker.set_manual_level(value)
        self.async_write_ha_state()
        _LOGGER.info("Pre-delivery level manually set to %s gal", value)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra attributes."""
        if not self.coordinator.data:
            return {}

        tank_size = self.coordinator.data.get("tank_size", 500)
        last_delivery = self.coordinator.data.get("last_delivery_gallons", 0)
        last_delivery_date = self.coordinator.data.get("last_delivery_date", "unknown")
        post_fill = self._tracker.post_fill_gallons

        attrs = {
            "tank_size": tank_size,
            "last_delivery_date": last_delivery_date,
            "last_delivery_gallons": last_delivery,
            "auto_capture_enabled": True,
            "post_fill_gallons": post_fill,
        }

        if post_fill > 0:
            attrs["delivered_gallons_monitor"] = round(post_fill - self.native_value, 2)
            attrs["capture_method"] = "tank_monitor"
        elif self.native_value > 0 and last_delivery > 0:
            attrs["capture_method"] = "api_fallback"
            # Show calculated starting level for transparency
            attrs["calculated_starting_level"] = round(
                min(self.native_value + last_delivery, tank_size), 2
            )

        return attrs
