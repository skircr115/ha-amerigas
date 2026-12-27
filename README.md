# AmeriGas Home Assistant Integration

[![hacs_badge](https://img.shields.io/badge/HACS-Default-orange.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/release/skircr115/ha-amerigas.svg)](https://github.com/skircr115/ha-amerigas/releases)
[![License](https://img.shields.io/github/license/skircr115/ha-amerigas.svg)](LICENSE)
![Status](https://img.shields.io/badge/status-production-green)

> **HACS custom component** for monitoring your AmeriGas propane account. Track tank levels, deliveries, payments, and integrate with the Energy Dashboard.

---

## ✨ What's New in v3.2.5

- **Lifetime Gallons no longer jumps when AmeriGas sends no tank level.** A missing level was read as 0%, which counted the whole tank as used. The tank level now shows as unknown, and Lifetime Gallons and delivery detection skip that update. Decimal levels such as `45.5` are now read correctly too.
- **New credentials take effect right away.** Saving them under Configure now reloads the integration, so you don't need to restart Home Assistant.
- **AmeriGas outages are no longer reported as a wrong password.** A failed response from the login page now shows "Failed to connect to AmeriGas" instead.

### Recent releases

- **v3.2.4:** If AmeriGas rejects a login with "unable to process your request", the integration retries once using the website's full login sequence. Accounts with more than one service location now get a clear error; [they aren't supported yet](https://github.com/skircr115/ha-amerigas/issues/38).
- **v3.2.2:** Logins that AmeriGas blocks as automated traffic are no longer reported as "Invalid authentication".
- **v3.2.0:** Added a Delivery Address sensor for customers whose billing address differs from their tank location.

See [CHANGELOG.md](CHANGELOG.md) for the full history.

---

## 🚀 Features

### Real-Time Monitoring
- **Tank Level** — current percentage and gallons remaining
- **Days Remaining** — estimated days until empty based on your actual usage
- **Delivery Tracking** — last and next delivery dates and amounts
- **Cost Tracking** — cost per gallon, cost since last delivery, estimated refill cost

### Accurate Consumption Tracking (v3.0.5+)
- **Automatic Pre-Delivery Capture** — detects deliveries and records the level before the fill, zero configuration
- **Lifetime Consumption** — total propane used since installation, protected against data loss
- **Daily Average Usage** — your average consumption per day
- **Energy Dashboard Integration** — track propane alongside electricity and other utilities

### Robust Data Integrity (v3.0.8+)
- Lifetime sensors **never reset to 0** on HA restart (race condition fixed)
- Data persists through API outages and integration reloads
- A missing tank reading is skipped, not counted as an empty tank (v3.2.5+)
- Energy Dashboard historical data permanently protected

### Smart Calculations (v3.0.7+)
- All sensors share the same pre-delivery level; changing it updates everything instantly
- Days Until Empty works correctly for any usage rate, including vacation homes
- Calculation transparency via sensor attributes

---

## 📦 Installation

Requires Home Assistant 2026.1.0 or later.

### HACS (Recommended)
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=skircr115&repository=ha-amerigas&category=Integration)

Or, in Home Assistant:

1. Open HACS
2. Search for "AmeriGas Propane"
3. Download it and restart Home Assistant

### Manual

1. Download the latest release from [GitHub Releases](https://github.com/skircr115/ha-amerigas/releases)
2. Copy `custom_components/amerigas` to your `config/custom_components/` directory
3. Restart Home Assistant

---

## ⚙️ Configuration

1. **Settings** → **Devices & Services** → **+ Add Integration**
2. Search "AmeriGas" and select it
3. Enter your MyAmeriGas account credentials and click **Submit**

### Updating Credentials (v3.1.0+)

If your password changes, go to **Settings → Devices & Services → AmeriGas → Configure** and re-enter your credentials. The integration reloads with the new credentials, and no historical data is lost. On versions before v3.2.5, restart Home Assistant after changing them.

### What Gets Created

**API sensors (16):** tank level, tank size, days remaining, amount due, account balance, last/next delivery date and gallons, last payment date/amount, last tank reading, auto-pay status, paperless billing, account number, service address, delivery address

**Calculated sensors (11):** gallons remaining, used since last delivery, energy consumption (display), daily average usage, days until empty, days since last delivery, cost per gallon, cost per cubic foot, cost since last delivery, estimated refill cost, days remaining difference

**Lifetime sensors (2):** Lifetime Gallons, Lifetime Energy (for Energy Dashboard)

**Diagnostic entity (1):** Pre-Delivery Tank Level number entity — auto-captured on each delivery, manually adjustable

> Entity IDs in this README are the ones a new installation creates, such as `sensor.amerigas_propane_tank_level`. Yours may differ if you renamed them or upgraded from an older setup.

---

## 📊 Energy Dashboard Integration

1. **Settings** → **Dashboards** → **Energy** → **Add Gas Source**
2. Select **Lifetime Energy** (`sensor.amerigas_propane_lifetime_energy`)
3. Click **Save**

> Update to v3.2.5 or later before using the Energy Dashboard. Earlier versions could add a full tank of usage to your statistics when AmeriGas sent no tank level.

---

## 🎯 How Automatic Pre-Delivery Detection Works

The integration uses two independent triggers to detect a delivery:

**Trigger 1 — Level jump:** Fires when the tank level rises by 10 gallons or more between two updates. The pre-delivery level is the last reading before the jump.

**Trigger 2 — Date change:** Fires when the last delivery date changes. If the level jump already captured the delivery, this only confirms it. Otherwise it calculates `pre_delivery = current_level - last_delivery_gallons`. If the portal has updated the date but not the gallons yet, the integration waits until the gallons change.

Both triggers compare one update with the next, so a delivery made while Home Assistant is off or restarting can be missed. Updates with no tank level are skipped (v3.2.5+).

The captured level is stored in `number.amerigas_propane_pre_delivery_tank_level`. All consumption sensors use it and recalculate immediately when it changes:

```
Used since delivery = (pre-delivery level + last delivery gallons) - current level
```

The starting level is capped at the tank size.

**Example (level jump):**
```
Pre-delivery level:   145 gal    ← last reading before the jump
Delivery amount:      255.9 gal  ← from AmeriGas
Starting level:       400.9 gal

Used since delivery:  400.9 - 395 (current) = 5.9 gal
```

**Example (date change):**
```
Level after delivery: 420 gal
Delivery amount:      255.9 gal  ← from AmeriGas
Pre-delivery level:   164.1 gal  ← 420 - 255.9

Used since delivery:  420 - 395 (current) = 25 gal
```

AmeriGas can take a day or more to post the delivery amount. Until it does, Used Since Last Delivery is based on the previous delivery's gallons and can be wrong. The sensor's `accuracy` and `calculation_method` attributes show how its value was worked out. If no pre-delivery level has been captured yet, the sensor uses an estimate.

---

## 🛠️ Manual Services

### `amerigas.set_pre_delivery_level`
Manually set the pre-delivery level — useful for a delivery made before you installed the integration, or if auto-capture missed one.

```yaml
action: amerigas.set_pre_delivery_level
data:
  gallons: 145.0
```

### `amerigas.refresh_data`
Force an immediate API fetch instead of waiting for the next scheduled refresh.

```yaml
action: amerigas.refresh_data
```

---

## 🔄 Update Schedule

Data refreshes automatically at **00:00, 06:00, 12:00, and 18:00** daily, plus immediately on HA startup. Use `amerigas.refresh_data` to trigger an on-demand update.

---

## 🔧 Troubleshooting

**Tank level shows unknown (v3.2.5+)** — AmeriGas didn't send a tank level in the last update. Sensors that depend on it also show unknown, and Lifetime Gallons keeps its value. They recover on the next update that includes a level.

**Lifetime Gallons or the Energy Dashboard shows a sudden jump** — Before v3.2.5, a missing tank level could be counted as a full tank of usage. Updating stops new jumps but doesn't remove old ones. To correct the Energy Dashboard, go to Developer Tools → Statistics and adjust the sum for Lifetime Energy at the time of the jump.

**Setup fails with "this account has more than one service location" (v3.2.4+)** — Your login worked, but AmeriGas sends accounts with several locations to a location picker, which the integration can't handle yet. Please comment on [issue #38](https://github.com/skircr115/ha-amerigas/issues/38) so support can be added. On v3.2.3 and earlier this showed up as "Failed to connect to AmeriGas."

**Login fails with "AmeriGas rejected this login attempt as automated traffic" (or, on v3.2.1 and earlier, a generic "Invalid authentication" even with correct credentials)** — AmeriGas's login endpoint occasionally flags non-browser requests as suspicious traffic and rejects them, independent of whether your username/password are correct. This is not a credentials problem. Things to try:
- Double check your credentials work by logging in directly at myamerigas.com in a normal browser first.
- Retry adding the integration — this rejection has been reported to be intermittent for some accounts.
- Check the Home Assistant logs (`custom_components.amerigas`) for the exact message AmeriGas returned; it's logged at `WARNING` level to help with diagnosis.
- If this persists, please comment on [issue #38](https://github.com/skircr115/ha-amerigas/issues/38) with your log line (redact your email/username first) — on v3.2.4 and later the integration retries a rejected login once using the portal's own login sequence; if you still see this, the log line helps narrow down what's different.

**Service address showing wrong address (Billing address instead of your tank location)** — Fixed in v3.2.0 for some customers. After updating, use `sensor.amerigas_propane_delivery_address` for your tank location. `sensor.amerigas_propane_service_address` reflects the `accountSummaryViewModel` JSON data and is unchanged.

**Sensors show wrong values right after a delivery** — If the integration was not running at delivery time (e.g. you just installed it, or Home Assistant was restarting), the delivery may not have been detected. Set the pre-delivery level manually: `amerigas.set_pre_delivery_level` with the tank level in gallons immediately before the delivery. Sensors recalculate immediately. They also depend on the delivery gallons from AmeriGas, which can take a day or more to appear.

**Cost per gallon looks wrong after a delivery** — Expected until the invoice is paid. The integration uses `account_balance` or `amount_due` as the cost basis when `last_payment_date` predates `last_delivery_date`. Once payment is recorded, it reverts to the standard calculation, which divides your last payment by the last delivery's gallons. A payment for something else, such as tank rental, will skew the result ([issue #22](https://github.com/skircr115/ha-amerigas/issues/22)).

**Need to update your password?** — Use Settings → Devices & Services → AmeriGas → Configure (v3.1.0+). No reinstall required.

**Daily Average Usage unit change prompt in Statistics** — Expected after upgrading to v3.1.0. Go to Developer Tools → Statistics, find Daily Average Usage, and accept the unit fix. Safe to confirm.

**Date sensors showing the wrong day (one day early)** — Fixed in v3.0.11. Update and restart.

**Next delivery date entity missing / HA prompting you to delete it** — Fixed in v3.0.11. Update and restart; the entity will be recreated automatically.

**Lifetime sensors reset to 0 on restart** — Fixed in v3.0.8. Update immediately. With info-level logging on, the log shows `Restored lifetime gallons: XXX.XX` at startup.

**Sensors not updating after setting pre-delivery level** — Fixed in v3.0.7. Verify you are on v3.0.7+ and restart.

**Daily Average Usage shows 0.0000 gal/day** — Fixed in v3.0.7. Check that the pre-delivery level entity has a non-zero value and that the `calculation_method` attribute shows `auto_captured`.

**Days Until Empty shows a very large number** — Expected for low-usage installations (e.g. vacation homes). The sensor caps at 9,999 days for usage below 0.001 gal/day. Check the `calculation` attribute for the exact math.

**API timeouts / sensors unavailable** — Login times out after 45 seconds and the dashboard after 90, with one automatic retry of the dashboard. If timeouts persist, use `amerigas.refresh_data` to retry manually.

**Finding the pre-delivery level entity** — Developer Tools → States → search `pre_delivery`. On a new installation it is `number.amerigas_propane_pre_delivery_tank_level`.

---

## 📱 Example Dashboard Card

```yaml
type: entities
title: Propane Tank
entities:
  - entity: sensor.amerigas_propane_tank_level
    name: Tank Level
  - entity: sensor.amerigas_propane_gallons_remaining
    name: Gallons Remaining
  - entity: sensor.amerigas_propane_used_since_last_delivery
    name: Used Since Delivery
    secondary_info: attribute:accuracy
  - entity: sensor.amerigas_propane_daily_average_usage
    name: Daily Average
  - entity: sensor.amerigas_propane_days_until_empty
    name: Days Until Empty
    secondary_info: attribute:calculation
  - type: divider
  - entity: sensor.amerigas_propane_estimated_refill_cost
    name: Est. Refill Cost
  - entity: sensor.amerigas_propane_cost_since_last_delivery
    name: Cost Since Delivery
  - entity: sensor.amerigas_propane_last_delivery_date
    name: Last Delivery
  - entity: sensor.amerigas_propane_next_delivery_date
    name: Next Delivery
```

---

## 🔄 Upgrading

### From any v3.0.x, v3.1.x, or v3.2.x
No breaking changes, including in v3.2.5. Update via HACS and restart. All sensors, entities, and automations continue working without modification.

### From v2.x (pyscript)
See [MIGRATION.md](MIGRATION.md) for detailed instructions.

---

## 🤝 Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Bug reports and PRs welcome via [GitHub Issues](https://github.com/skircr115/ha-amerigas/issues) and [Discussions](https://github.com/skircr115/ha-amerigas/discussions).

## 📜 License

MIT License — see [LICENSE](LICENSE)

## ⚠️ Disclaimer

**Unofficial integration, not affiliated with AmeriGas.** Use at your own risk. Always verify propane levels manually. May break if AmeriGas changes their website.

## 🙏 Acknowledgments

Built for [Home Assistant](https://www.home-assistant.io/). Thanks to all contributors (@Ricket and others) and to the community for testing and feedback.

---

<div align="center">

**If this integration helped you, please ⭐ star the repo!**

Made with ❤️ for the Home Assistant community

[Report Bug](https://github.com/skircr115/ha-amerigas/issues) · [Request Feature](https://github.com/skircr115/ha-amerigas/issues) · [Discussions](https://github.com/skircr115/ha-amerigas/discussions)

</div>
