"""Constants for the ACWD Water Usage integration."""
from datetime import timedelta

DOMAIN = "acwd_water_usage"

CONF_MFA_METHOD = "mfa_method"
CONF_SESSION = "session"

# How often usage data is fetched from the portal.
SCAN_INTERVAL = timedelta(hours=3)
# The portal ends idle sessions after 20 minutes. Every new login needs a
# verification code, so the session is touched more often than that.
KEEPALIVE_INTERVAL = timedelta(minutes=10)
# Days of hourly usage fetched on each update.
USAGE_DAYS = 7
