"""Constants for the AmeriGas integration."""
from typing import Final

DOMAIN: Final = "amerigas"

# Configuration
CONF_SCAN_INTERVAL: Final = "scan_interval"
DEFAULT_SCAN_INTERVAL: Final = 6  # hours

# API Constants
# v3.2.4: The login sequence mirrors what a browser does on myamerigas.com
# (confirmed from a HAR capture of a successful login, Dec 2026):
#   1. GET  /Login/Login?BrandId=002          (sets .AspNetCore.Session cookie)
#   2. POST /Profile/ValidateEmailExpression  (page's own email check)
#   3. POST /Login/Login                       (returns JSON with redirectUrl)
#   4. GET  <redirectUrl>                      (/eSign/eSign -> /Dashboard/Dashboard,
#                                              or /Dashboard/SelectLocationsV1 for
#                                              accounts with multiple locations)
# See issue #38.
API_BASE_URL: Final = "https://www.myamerigas.com"
API_LOGIN_PAGE_URL: Final = "https://www.myamerigas.com/Login/Login?BrandId=002"
API_VALIDATE_EMAIL_URL: Final = "https://www.myamerigas.com/Profile/ValidateEmailExpression"
API_LOGIN_URL: Final = "https://www.myamerigas.com/Login/Login"
API_DASHBOARD_URL: Final = "https://www.myamerigas.com/Dashboard/Dashboard"
# Path fragment of the location picker that multi-location accounts are sent to
SELECT_LOCATIONS_PATH: Final = "/dashboard/selectlocations"
API_TIMEOUT: Final = 45 #seconds; increase if you have a slow connection (or AmeriGas is slow)
# Pages after login are much slower than the login itself (about 10 seconds for
# the dashboard and 23 for /eSign/eSign in the HAR capture), so they get longer.
API_PAGE_TIMEOUT: Final = 90  # seconds, including any redirects
API_PAGE_ATTEMPTS: Final = 2  # tries per page when the portal times out

# Sensor Keys
TANK_LEVEL: Final = "tank_level"
TANK_SIZE: Final = "tank_size"
DAYS_REMAINING: Final = "days_remaining"
AMOUNT_DUE: Final = "amount_due"
ACCOUNT_BALANCE: Final = "account_balance"
LAST_PAYMENT_DATE: Final = "last_payment_date"
LAST_PAYMENT_AMOUNT: Final = "last_payment_amount"
LAST_TANK_READING: Final = "last_tank_reading"
LAST_DELIVERY_DATE: Final = "last_delivery_date"
LAST_DELIVERY_GALLONS: Final = "last_delivery_gallons"
NEXT_DELIVERY_DATE: Final = "next_delivery_date"
AUTO_PAY: Final = "auto_pay"
PAPERLESS: Final = "paperless"
ACCOUNT_NUMBER: Final = "account_number"
SERVICE_ADDRESS: Final = "service_address"

# Calculated Sensor Keys
GALLONS_REMAINING: Final = "gallons_remaining"
USED_SINCE_DELIVERY: Final = "used_since_delivery"
ENERGY_CONSUMPTION: Final = "energy_consumption"
DAILY_AVERAGE_USAGE: Final = "daily_average_usage"
DAYS_UNTIL_EMPTY: Final = "days_until_empty"
COST_PER_GALLON: Final = "cost_per_gallon"
COST_PER_CUBIC_FOOT: Final = "cost_per_cubic_foot"
COST_SINCE_DELIVERY: Final = "cost_since_delivery"
ESTIMATED_REFILL_COST: Final = "estimated_refill_cost"
DAYS_SINCE_DELIVERY: Final = "days_since_delivery"
DAYS_REMAINING_DIFFERENCE: Final = "days_remaining_difference"

# Lifetime Tracking
LIFETIME_GALLONS: Final = "lifetime_gallons"
LIFETIME_ENERGY: Final = "lifetime_energy"

# Conversion Constants
GALLONS_TO_CUBIC_FEET: Final = 36.3888
DEFAULT_FILL_PERCENTAGE: Final = 0.8
DEFAULT_TANK_SIZE: Final = 500
NOISE_THRESHOLD_GALLONS: Final = 0.5
