"""API client for AmeriGas."""
from __future__ import annotations

import aiohttp
from aiohttp.http import SERVER_SOFTWARE as AIOHTTP_USER_AGENT
import base64
import json
import logging
import math
import re
from datetime import datetime
from typing import Any, Final
from urllib.parse import urljoin

from homeassistant.util import dt as dt_util

from .const import (
    API_BASE_URL,
    API_DASHBOARD_URL,
    API_LOGIN_PAGE_URL,
    API_LOGIN_URL,
    API_TIMEOUT,
    API_VALIDATE_EMAIL_URL,
    SELECT_LOCATIONS_PATH,
)

_LOGGER = logging.getLogger(__name__)


class AmeriGasAPIError(Exception):
    """Base exception for AmeriGas API errors."""


class AmeriGasAuthError(AmeriGasAPIError):
    """Authentication error — the portal explicitly rejected the credentials as wrong."""


class AmeriGasLoginBlockedError(AmeriGasAPIError):
    """Login request was rejected by the portal for a reason other than bad credentials.

    Added in v3.2.2. Prior to this, any ``success: false`` response from the login
    endpoint — regardless of the accompanying message — was raised as
    AmeriGasAuthError and surfaced to the user as "Invalid authentication," even
    when the credentials were correct. In practice AmeriGas's login endpoint
    returns a generic "Sorry, we are unable to process your request at this time"
    message when it suspects automated (non-browser) traffic, which is a distinct
    failure mode from an actual bad-password rejection ("The User ID or password
    is incorrect."). This exception lets config_flow.py surface an accurate error
    to the user instead of telling them their (correct) password is wrong.

    See: https://github.com/skircr115/ha-amerigas/issues/38
    """


class AmeriGasMultipleLocationsError(AmeriGasAPIError):
    """Login succeeded, but the account has more than one service location.

    Added in v3.2.4. Accounts with multiple locations are sent to
    /Dashboard/SelectLocationsV1 after login instead of the dashboard, so the
    dashboard page doesn't contain accountSummaryViewModel until a location is
    chosen. Choosing a location isn't supported yet; this exception lets the
    config flow say so clearly instead of reporting "Failed to connect".

    See: https://github.com/skircr115/ha-amerigas/issues/38
    """


# Substrings (matched case-insensitively) that AmeriGas's login endpoint has been
# observed to return when credentials are genuinely wrong. Any other `success:
# false` message is treated as AmeriGasLoginBlockedError rather than assumed to be
# a bad password — see AmeriGasLoginBlockedError docstring above. If AmeriGas adds
# a new wording for bad credentials that isn't caught here, it will currently be
# (safely) misclassified as "blocked" rather than "invalid auth"; if that turns
# out to happen, add the new phrase to this tuple.
KNOWN_INVALID_CREDENTIAL_PHRASES: Final[tuple[str, ...]] = (
    "user id or password is incorrect",
    "password is incorrect",
    "invalid credentials",
)


# v3.2.4: Browser identity sent with every portal request. Previously only the
# login POST set a truncated User-Agent. Keep the Chrome major version current:
# an outdated browser version is itself a common automation signal.
_CHROME_MAJOR: Final = "158"
_USER_AGENT: Final = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{_CHROME_MAJOR}.0.0.0 Safari/537.36"
)
_BASE_HEADERS: Final[dict[str, str]] = {
    "User-Agent": _USER_AGENT,
    "Accept-Language": "en-US,en;q=0.9",
    "sec-ch-ua": (
        f'"Chromium";v="{_CHROME_MAJOR}", "Not.A/Brand";v="24", '
        f'"Google Chrome";v="{_CHROME_MAJOR}"'
    ),
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}
# Headers for a full-page navigation (login page, post-login redirect, dashboard)
_NAVIGATE_HEADERS: Final[dict[str, str]] = {
    **_BASE_HEADERS,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
# Headers for the login page's jQuery AJAX calls (email check, login POST)
_XHR_HEADERS: Final[dict[str, str]] = {
    **_BASE_HEADERS,
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": API_BASE_URL,
    "Referer": API_LOGIN_PAGE_URL,
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}

# The exact headers v3.2.3 and earlier sent with the login POST. This direct
# login is tried first because it is known to work for most accounts; in live
# testing the full browser sequence below was rejected for an account that
# this direct login works for. See issue #38.
_DIRECT_LOGIN_HEADERS: Final[dict[str, str]] = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "X-Requested-With": "XMLHttpRequest",
}

_ACCOUNT_SUMMARY_PATTERN: Final = re.compile(
    r"accountSummaryViewModel\s*=\s*({.*?});", re.DOTALL
)


def _is_select_locations(url: Any) -> bool:
    """Return True if a URL (or path) points at the multi-location picker."""
    return SELECT_LOCATIONS_PATH in str(url).lower()


class AmeriGasAPI:
    """API client for AmeriGas customer portal."""

    def __init__(
        self, username: str, password: str, session: aiohttp.ClientSession
    ) -> None:
        """Initialize the API client.

        The session comes from Home Assistant (async_create_clientsession),
        which owns it and closes it when the config entry unloads. It must be
        a dedicated session, not HA's shared one, because the portal's login
        cookies live in its cookie jar.
        """
        self.username = username
        self.password = password
        self._session = session

    def _start_fresh_login(self) -> None:
        """Drop cookies from any earlier login, so every login starts clean.

        Before v3.2.5 each fetch used a brand-new aiohttp session; clearing
        the cookie jar keeps that behavior on a long-lived session.
        """
        self._session.cookie_jar.clear()

    async def async_get_data(self) -> dict[str, Any]:
        """Fetch data from AmeriGas portal."""
        try:
            # Login and get dashboard data
            account_data, dashboard_html = await self._async_fetch_dashboard()

            # Parse and return clean data
            return self._parse_account_data(account_data, dashboard_html)

        except aiohttp.ClientError as err:
            _LOGGER.error(f"Network error: {err}")
            raise AmeriGasAPIError(f"Network error: {err}") from err
        except json.JSONDecodeError as err:
            _LOGGER.error(f"JSON parsing error: {err}")
            raise AmeriGasAPIError(f"JSON parsing error: {err}") from err

    def _timeout(self) -> aiohttp.ClientTimeout:
        return aiohttp.ClientTimeout(total=API_TIMEOUT)

    async def _prime_login_session(self, session: aiohttp.ClientSession) -> None:
        """Load the login page before logging in, as a browser does.

        Added in v3.2.4. This is where the portal sets its .AspNetCore.Session
        and load-balancer affinity cookies; the session keeps them for the
        login POST. Best effort: if it fails, login continues as it did before
        v3.2.4 (which works for most accounts).
        """
        try:
            async with session.get(
                API_LOGIN_PAGE_URL, headers=_NAVIGATE_HEADERS, timeout=self._timeout()
            ) as response:
                await response.read()
                _LOGGER.debug("Login page GET returned status %s", response.status)
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Login page GET failed (%s); continuing without it", err)

    async def _validate_email(self, session: aiohttp.ClientSession) -> None:
        """Call the email check the login page runs before every login.

        Added in v3.2.4. Best effort, the result is only logged.
        """
        try:
            async with session.post(
                API_VALIDATE_EMAIL_URL,
                data={"emailAddress": self.username.strip()},
                headers=_XHR_HEADERS,
                timeout=self._timeout(),
            ) as response:
                body = await response.text()
                _LOGGER.debug(
                    "Email check returned status %s, body %s", response.status, body[:20]
                )
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Email check failed (%s); continuing without it", err)

    async def _get_page(
        self,
        session: aiohttp.ClientSession,
        url: str,
        headers: dict[str, str] | None,
    ) -> tuple[int, str, str]:
        """GET a portal page, following redirects. Returns (status, final URL, body)."""
        async with session.get(
            url, headers=headers, timeout=self._timeout()
        ) as response:
            return response.status, str(response.url), await response.text()

    async def _async_login(
        self, session: aiohttp.ClientSession, browser_flow: bool
    ) -> dict[str, Any]:
        """POST the credentials and return the portal's JSON response.

        browser_flow=False sends the login exactly as v3.2.3 did: one POST with
        fresh cookies. browser_flow=True first loads the login page and runs
        its email check, then posts with full browser headers, matching a HAR
        capture of a real browser login.

        Raises AmeriGasAuthError for a recognized bad-credentials message and
        AmeriGasLoginBlockedError for any other rejection.
        """
        if browser_flow:
            await self._prime_login_session(session)
            await self._validate_email(session)
            headers = _XHR_HEADERS
        else:
            headers = _DIRECT_LOGIN_HEADERS

        # The login page base64-encodes both values with btoa() before posting
        encoded_email = base64.b64encode(self.username.encode()).decode()
        encoded_password = base64.b64encode(self.password.encode()).decode()

        login_data = {
            'loginViewModel[EmailAddress]': encoded_email,
            'loginViewModel[Password]': encoded_password,
            'loginViewModel[SAPErrorMessage]': ''
        }

        async with session.post(
            API_LOGIN_URL,
            data=login_data,
            headers=headers,
            timeout=self._timeout(),
        ) as response:
            if response.status != 200:
                # A server error or maintenance page says nothing about the
                # credentials, so report it as a connection problem.
                raise AmeriGasAPIError(f"Login failed with status {response.status}")

            login_result = await response.json(content_type=None)

        if not login_result.get('success'):
            error_msg = login_result.get('message', 'Unknown error')
            error_msg_lower = error_msg.lower()

            if any(phrase in error_msg_lower for phrase in KNOWN_INVALID_CREDENTIAL_PHRASES):
                raise AmeriGasAuthError(f"Login failed: {error_msg}")

            # Not a recognized bad-credentials message, e.g. "Sorry, we are
            # unable to process your request at this time...". Log the raw
            # message for diagnosis and raise a distinct exception so the
            # user isn't told their password is wrong. See issue #38.
            # The direct attempt is retried, so only the final failure warns
            _LOGGER.log(
                logging.WARNING if browser_flow else logging.DEBUG,
                "AmeriGas login (%s) rejected with an unrecognized message "
                "(not a known bad-credentials response): %s",
                "full browser sequence" if browser_flow else "direct",
                error_msg,
            )
            raise AmeriGasLoginBlockedError(f"Login blocked: {error_msg}")

        return login_result

    async def _async_fetch_dashboard(self) -> tuple[dict[str, Any], str]:
        """Log in, then fetch the dashboard.

        v3.2.4: tries the direct login first (v3.2.3 behavior). Only if the
        portal rejects that with an unrecognized message does it retry once,
        with fresh cookies, using the full browser sequence.
        """
        session = self._session
        self._start_fresh_login()
        browser_flow = False
        try:
            login_result = await self._async_login(session, browser_flow=False)
        except AmeriGasLoginBlockedError:
            _LOGGER.info(
                "Direct login was rejected; retrying once with the login "
                "page's full request sequence"
            )
            self._start_fresh_login()
            browser_flow = True
            login_result = await self._async_login(session, browser_flow=True)
            _LOGGER.info("Login succeeded with the full browser request sequence")

        # Post-login pages get the same style of headers as the login that
        # worked: none for the direct login (as in v3.2.3), browser headers
        # for the full sequence.
        # Home Assistant sessions send a "HomeAssistant/..." User-Agent by
        # default; the direct path keeps the plain aiohttp one it always sent.
        page_headers = (
            _NAVIGATE_HEADERS if browser_flow else {"User-Agent": AIOHTTP_USER_AGENT}
        )

        # v3.2.4: Follow the redirect the portal asks for, as the browser does.
        # Single-location accounts get /eSign/eSign, which redirects to the
        # dashboard; multi-location accounts get /Dashboard/SelectLocationsV1.
        redirect_path = login_result.get('redirectUrl') or ''
        _LOGGER.debug("Login succeeded; portal redirect target: %s", redirect_path or "(none)")
        multi_location = _is_select_locations(redirect_path)

        dashboard_text: str | None = None
        final_url = ""
        if redirect_path and not multi_location:
            status, final_url, text = await self._get_page(
                session, urljoin(API_BASE_URL, redirect_path), page_headers
            )
            if _is_select_locations(final_url):
                multi_location = True
            elif status == 200 and _ACCOUNT_SUMMARY_PATTERN.search(text):
                dashboard_text = text
            else:
                _LOGGER.debug(
                    "Redirect target %s (status %s) has no account data; "
                    "requesting the dashboard directly",
                    final_url, status,
                )

        if dashboard_text is None:
            # Pre-v3.2.4 behavior, and the fallback for anything unexpected.
            # Also tried for multi-location accounts, in case the portal shows
            # a default location's dashboard.
            status, final_url, text = await self._get_page(
                session, API_DASHBOARD_URL, page_headers
            )
            if _is_select_locations(final_url):
                multi_location = True
            if status == 200 and _ACCOUNT_SUMMARY_PATTERN.search(text):
                dashboard_text = text
            elif multi_location:
                _LOGGER.warning(
                    "AmeriGas account has multiple service locations "
                    "(login redirected to %s), which this integration does not "
                    "support yet. See issue #38.",
                    redirect_path or final_url,
                )
                raise AmeriGasMultipleLocationsError(
                    "Account has multiple service locations"
                )
            elif status != 200:
                raise AmeriGasAPIError(f"Dashboard fetch failed with status {status}")
            else:
                _LOGGER.warning(
                    "Dashboard page (%s) did not contain accountSummaryViewModel; "
                    "login redirect target was %s",
                    final_url, redirect_path or "(none)",
                )
                raise AmeriGasAPIError("Could not find accountSummaryViewModel in page")

        match = _ACCOUNT_SUMMARY_PATTERN.search(dashboard_text)
        return json.loads(match.group(1)), dashboard_text

    def _parse_account_data(self, account_data: dict[str, Any], dashboard_html: str | None = None) -> dict[str, Any]:
        """Parse raw account data into clean format."""
        # Helper functions
        def safe_float(value, default=0.0):
            if value is None or value == '':
                return default
            if isinstance(value, str):
                value = value.replace('$', '').replace(',', '').strip()
            try:
                return float(value)
            except (ValueError, TypeError):
                return default

        def safe_int(value, default=0):
            try:
                return int(value) if value else default
            except (ValueError, TypeError):
                return default

        def parse_percent(value):
            """Parse a tank level percentage, or None if missing or unparseable.

            A missing level must stay None rather than defaulting to 0: a false
            0% reading looks like the tank emptied, which the lifetime sensor
            would count as real consumption and the delivery tracker would then
            treat as a delivery on the next good reading.
            """
            if value is None:
                return None
            try:
                pct = float(str(value).replace('%', '').strip())
            except (ValueError, TypeError):
                return None
            return max(0, min(100, round(pct)))

        def parse_date(date_str):
            """Parse AmeriGas date in multiple formats, always returns timezone-aware datetime.

            Naive datetimes (date-only strings like MM/DD/YYYY) are treated as local time
            using the HA-configured timezone, so dates never roll back a day due to UTC offset.
            Datetimes that already carry timezone info are left unchanged.
            """
            if not date_str or date_str in ['', 'N/A', 'Unknown', 'None']:
                return None

            try:
                dt_obj = None

                # ISO format with T
                if 'T' in str(date_str):
                    if date_str.endswith('Z'):
                        dt_obj = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
                    else:
                        dt_obj = datetime.fromisoformat(date_str)

                # US date format
                elif '/' in str(date_str):
                    parts = str(date_str).split('/')
                    if len(parts) == 3:
                        if len(parts[2]) == 2:
                            dt_obj = datetime.strptime(str(date_str), '%m/%d/%y')
                        else:
                            dt_obj = datetime.strptime(str(date_str), '%m/%d/%Y')

                # Fallback
                else:
                    dt_obj = datetime.fromisoformat(str(date_str))

                if dt_obj:
                    if dt_obj.tzinfo is None:
                        # Treat as local time — date-only strings have no timezone context,
                        # so attaching UTC would cause them to roll back a day for US timezones.
                        dt_obj = dt_obj.replace(tzinfo=dt_util.get_default_time_zone())
                    return dt_obj

                return None

            except (ValueError, AttributeError, TypeError) as e:
                _LOGGER.warning(f"Could not parse date '{date_str}': {e}")
                return None

        def parse_billing_activity(running_balance):
            """Return (bills, oldest activity date) from the account activity list.

            Each bill is {"id", "date", "amount"}. The portal doesn't say what a
            bill is for, and only includes the most recent activity. The oldest
            date is None when there is no usable activity.
            """
            activities = (
                running_balance.get('Activities')
                if isinstance(running_balance, dict) else None
            )
            bills = []
            dates = []
            for item in activities if isinstance(activities, list) else []:
                if not isinstance(item, dict):
                    continue
                activity_date = parse_date(item.get('Date'))
                if activity_date is None:
                    continue
                day = dt_util.as_local(activity_date).date()
                dates.append(day)
                if str(item.get('Activity')).strip().casefold() != 'bill issued':
                    continue
                # Credits are negative ("-$1.00" or "($1.00)", which doesn't parse)
                amount = safe_float(item.get('Amount'), 0.0)
                if not math.isfinite(amount) or amount <= 0:
                    continue
                document = str(item.get('DocumentNumber') or '').strip()
                bills.append({
                    'id': document or f"{day.isoformat()}/{amount:.2f}",
                    'date': day,
                    'amount': amount,
                })
            return bills, min(dates, default=None)

        bills, billing_activity_since = parse_billing_activity(
            account_data.get('runningBalanceViewModel')
        )

        # Extract delivery data
        my_orders = account_data.get('myOrdersViewModel', {})
        one_click = my_orders.get('OneClickOrderViewModel', {}) if my_orders else {}

        last_delivery_date_raw = one_click.get('LastDeliveryDate', '') if one_click else ''
        last_delivery_gallons = safe_float(one_click.get('LastDeliveredGallons'), 0.0) if one_click else 0.0

        # Parse dates
        last_tank_reading = parse_date(account_data.get('TMReadDate', ''))
        last_delivery_date = parse_date(last_delivery_date_raw)

        # v3.0.12: Parse payment date as a timezone-aware datetime for correlation logic.
        # The raw string is no longer exposed — the parsed datetime is the only form used,
        # consistent with all other date fields. Previously returned raw string which meant
        # AmeriGasLastPaymentDateSensor could not use SensorDeviceClass.TIMESTAMP correctly.
        last_payment_date = parse_date(account_data.get('LastPaymentDate', ''))

        # Next delivery date - check open orders first, then fall back
        next_delivery_date_raw = None
        if my_orders:
            open_orders = my_orders.get('LstOpenOrders', [])
            if open_orders and len(open_orders) > 0:
                # 1. Primary: firm end of delivery window
                next_delivery_date_raw = open_orders[0].get('estDeliveryWindowTo')
                # 2. Start of delivery window
                if not next_delivery_date_raw:
                    next_delivery_date_raw = open_orders[0].get('estDeliveryWindowFrom')
                # 3. General order date if window not set
                if not next_delivery_date_raw:
                    next_delivery_date_raw = open_orders[0].get('orderDate')

        # 4. OneClick fallback
        if not next_delivery_date_raw and one_click:
            next_delivery_date_raw = one_click.get('NextDeliveryDate')

        # 5. Account level final fallback
        if not next_delivery_date_raw and account_data:
            next_delivery_date_raw = account_data.get('NextDeliveryDate', '')

        next_delivery_date = parse_date(next_delivery_date_raw)

        # v3.0.12: Parse payment terms days from human-readable string e.g. "Due within 1 day".
        # Used by DeliveryCostTracker, when no bill list is available, to determine
        # whether last_payment_date is plausibly for a propane delivery vs an unrelated charge
        # such as an annual tank rental fee. Falls back to 30 days if missing or unparseable.
        payment_terms_str = account_data.get('PaymentTermsUpDate', '')
        terms_match = re.search(r'\d+', str(payment_terms_str))
        payment_terms_days = int(terms_match.group()) if terms_match else 30

        # Build service address from accountSummaryViewModel JSON (Street/City/State/Zip)
        street = account_data.get('Street', '')
        city = account_data.get('City', '')
        state_code = account_data.get('State', '')
        zip_code = account_data.get('Zip', '')
        service_address = f"{street}, {city}, {state_code} {zip_code}" if all([street, city, state_code, zip_code]) else None

        # Build delivery address from dashboard HTML — customers may have a separate
        # delivery address that only appears in page markup, not in accountSummaryViewModel.
        # Two locations are checked in priority order:
        #   1. "Delivery Address:" <span> — single element with full formatted address
        #   2. aria-label="Street/City/State/Zipcode" <label> cluster
        delivery_address = None
        if dashboard_html:
            # Strategy 1: "Delivery Address:" span — most reliable for will-call accounts
            delivery_span = re.search(
                r'Delivery Address:</div>\s*'
                r'<div[^>]*>\s*<span>([^<]+)</span>',
                dashboard_html,
                re.IGNORECASE,
            )
            if delivery_span:
                delivery_address = delivery_span.group(1).strip()
                _LOGGER.debug("Delivery address sourced from Delivery Address span: %s", delivery_address)

            # Strategy 2: aria-label label cluster (Street / City / State / Zipcode)
            if not delivery_address:
                s_match = re.search(r'aria-label="Street"[^>]*>\s*([^<]+)<', dashboard_html, re.IGNORECASE)
                c_match = re.search(r'aria-label="City"[^>]*>\s*([^<]+)<', dashboard_html, re.IGNORECASE)
                st_match = re.search(r'aria-label="State"[^>]*>\s*([^<]+)<', dashboard_html, re.IGNORECASE)
                z_match = re.search(r'aria-label="Zipcode"[^>]*>\s*([^<]+)<', dashboard_html, re.IGNORECASE)
                if s_match and c_match and st_match and z_match:
                    h_street = s_match.group(1).strip()
                    h_city = c_match.group(1).strip().rstrip(',').strip()
                    h_state = st_match.group(1).strip()
                    h_zip = z_match.group(1).strip()
                    if all([h_street, h_city, h_state, h_zip]):
                        delivery_address = f"{h_street}, {h_city}, {h_state} {h_zip}"
                        _LOGGER.debug("Delivery address sourced from aria-label labels: %s", delivery_address)

        return {
            # Tank Info
            'tank_level': parse_percent(account_data.get('ForecastTankLevel')),
            'tank_size': safe_int(account_data.get('TankSize'), 0),
            'days_remaining': safe_int(account_data.get('RunOutDays'), 0),

            # Financial
            'amount_due': safe_float(account_data.get('AmounDue'), 0.0),
            'account_balance': safe_float(account_data.get('AccountBalance'), 0.0),
            'last_payment_date': last_payment_date,
            'last_payment_amount': safe_float(account_data.get('LastPaymentAmount'), 0.0),
            'payment_terms': payment_terms_str,
            'payment_terms_days': payment_terms_days,
            'bills': bills,
            'billing_activity_since': billing_activity_since,

            # Tank Monitor
            'last_tank_reading': last_tank_reading,
            'tank_monitor': 'Yes' if account_data.get('TankMonitor') == '1' else 'No',

            # Delivery
            'last_delivery_date': last_delivery_date,
            'last_delivery_gallons': last_delivery_gallons,
            'next_delivery_date': next_delivery_date,

            # Account Settings
            'auto_pay': account_data.get('AutoPayment', 'Unknown'),
            'paperless': account_data.get('Paperless', 'Unknown'),
            'account_number': account_data.get('ShipToAccount', 'Unknown'),

            # Address
            'service_address': service_address,
            'delivery_address': delivery_address,
            'street': street,
            'city': city,
            'state': state_code,
            'zip': zip_code,

            # Metadata
            'delivery_type': account_data.get('ForecastLongName', 'Unknown'),
        }