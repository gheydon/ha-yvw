"""Constants for the Yarra Valley Water integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "yvw"

# --- Portal endpoints -------------------------------------------------------

BASE_URL = "https://myaccount.yvw.com.au"
COMMUNITY_PATH = "/myaccount/s"
AURA_ENDPOINT = f"{BASE_URL}{COMMUNITY_PATH}/sfsites/aura"
USAGE_PAGE = f"{BASE_URL}{COMMUNITY_PATH}/usage"
LOGIN_PAGE = f"{BASE_URL}{COMMUNITY_PATH}/login/"

# Salesforce's own endpoint for how much idle time a session has left. The
# portal's session-timeout warning polls it. Its response shape is not
# documented, so it is only logged, never parsed for control flow.
SESSION_TIME_URL = f"{BASE_URL}/myaccount/_nc_external/system/security/session/SessionTimeServlet"

# Every Apex call is routed through one generic dispatcher.
DISPATCH_CLASS = "MyAccountGenericNavFWController"
DISPATCH_METHOD = "invokeMethod"

CONTROLLER_USAGE = "MyAccountUsageController"
METHOD_GET_USAGE = "getDMUsage"
CONTROLLER_ACCOUNT = "MyAccountGetAccountController"
METHOD_GET_ACCOUNT = "getAccountForSearch"

# The bills, each carrying the meter reading period it covers. Water is charged
# in rising steps measured across that whole period rather than per day, so
# pricing an hour means knowing which period it falls in and how long the
# period is. The portal's own billing page is what this call serves.
METHOD_GET_BILLED_USAGE = "getBilledUsage"

# Called directly rather than through the dispatcher; returns the account id
# currently selected in the portal, which seeds discovery during setup.
APEX_CACHE_CLASS = "MyAccountPlatformCacheController"
APEX_CACHE_METHOD = "getCache"
APEX_CACHE_KEY = "payload"

# Lists every account the signed-in person holds, with no arguments. This is
# what the portal's account switcher uses.
APEX_ACCOUNTS_CLASS = "MyAccountGetAccountController"
APEX_ACCOUNTS_METHOD = "getAccountsForPerson"

# Called with no arguments: the portal works out which account is meant from the
# session, so its answer names the account when the cache does not.
APEX_BALANCE_CLASS = "MyAccountBalanceController"
APEX_BALANCE_METHOD = "getAccountBalance"

# Sign-in is a direct Apex call too, answering with the MFA type and the URL of
# the verification-code page.
APEX_AUTH_CLASS = "MyAccountCommunityAuthController"
APEX_AUTH_METHOD = "doLogin"

AURA_APP = "siteforce:communityApp"

# MyAccount is a browser-only site with no API contract, and Salesforce edge
# rules are unfriendly to clients that do not look like one. Every request
# therefore carries a consistent set of Chrome headers.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "en-AU,en;q=0.9",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "Upgrade-Insecure-Requests": "1",
}

# --- Config entry keys ------------------------------------------------------
# Only the session is persisted. The email/password are used once during the
# config flow to sign in and are deliberately never written to the entry.

CONF_SID = "sid"

# Signing in leaves a set of cookies, not just a session id: Salesforce pairs
# the session with sid_Client, clientSrc and others, and a client presenting the
# id alone is refused — even through frontdoor.jsp. Home Assistant builds a new
# cookie jar on every restart, so the whole set is kept and restored, otherwise
# the session works only until something forces a fresh page load.
CONF_COOKIES = "cookies"

# Analytics cookies the portal's pages collect. Storing them would be keeping
# tracking identifiers for no reason.
IGNORED_COOKIE_PREFIXES = ("_ga", "_gcl", "_fbp", "mp_", "fs_uid", "__Host-ERIC")
CONF_ACCOUNT_ID = "account_id"
CONF_METER_SERIAL = "meter_serial"
CONF_ADDRESS = "address"

# The external statistics series this entry writes to, where it is not the one
# the account id gives. Only older entries carry it: they were recording
# against a name built from the meter serial before identity moved to the
# account, and that name is kept rather than moved. Home Assistant will only
# rename a statistics series it owns itself, so moving an external one means
# copying every hour across and deleting the original — and a water history
# that has been accruing for years is not worth risking to tidy up a name
# nobody reads. Writing it down here is what stops it drifting again when the
# meter is next replaced.
CONF_STATISTIC_ID = "statistic_id"

# When the user last signed in, so the session sensor can say how old the
# session is rather than only when it was last touched.
CONF_SIGNED_IN_AT = "signed_in_at"

# --- Behaviour --------------------------------------------------------------

# Readings for a day appear the following morning, but not at a time the portal
# publishes, so polling is aimed rather than blind: from early morning, look
# every ten minutes until yesterday is complete, then stop until tomorrow.
CONF_CATCHUP_FROM_HOUR = "catchup_from_hour"
DEFAULT_CATCHUP_FROM_HOUR = 4
CATCHUP_RETRY = timedelta(minutes=10)

# Home Assistant re-arms the next poll from the coordinator's interval whatever
# the outcome, so a failure has to choose its own. Inheriting the interval a
# successful morning set means a single timed-out request stops the integration
# looking again for a day, with every entity unavailable in the meantime. When
# readings are still owed the window's own cadence applies; otherwise this, so
# the entities come back without asking the portal every few minutes.
FAILURE_RETRY = timedelta(minutes=30)

# Doubling from there, so a portal that is down for hours is asked a handful of
# times rather than fifty. Capped so that recovery is still noticed promptly.
MAX_FAILURE_RETRY = timedelta(hours=2)

# Nothing is gained by looking before the small hours, and the give-up hour has
# to stay ahead of the start.
MIN_CATCHUP_FROM_HOUR = 0

# How long to keep looking each morning. A meter that reported only part of a
# day is not going to finish it, and without a stopping point the integration
# would ask every ten minutes until midnight for readings that are not coming.
CONF_CATCHUP_HOURS = "catchup_hours"
DEFAULT_CATCHUP_HOURS = 6

# When readings are published is not documented, drifts as more meters are
# rolled out, and differs between meters. Rather than asking everyone to guess
# it, the start can steer itself: aim to begin shortly before the readings
# appear, so the first few attempts find them without a long run of empty ones.
CONF_ADAPTIVE_START = "adaptive_start"
DEFAULT_ADAPTIVE_START = True

# Found on the very first attempt means the readings were already waiting and
# the start could have been earlier. Taking longer than this to find them means
# it began too early and spent the difference on empty requests.
ADAPTIVE_TARGET_MAX = timedelta(hours=1)

# How far the start moves in a day. Small enough not to chase a single unusual
# morning, large enough to cross an hour in a couple of days.
ADAPTIVE_STEP = timedelta(minutes=30)

# The start is never learned outside these hours: before midnight it would
# belong to the wrong day, and past mid-morning something else is wrong.
ADAPTIVE_EARLIEST_MINUTES = 0
ADAPTIVE_LATEST_MINUTES = 10 * 60

SCHEDULE_STORAGE_KEY = f"{DOMAIN}.schedule"


# Fallback when the schedule cannot be worked out.
UPDATE_INTERVAL = timedelta(hours=12)

# The session expires server-side on idle, not in the browser. Measured against
# the real portal, a session survived a 120 minute idle gap without complaint,
# so an hour is the default: comfortably inside what is proven, and a sixth of
# the requests the original ten minute guess made. Losing a session costs the
# user a verification code, so the margin is deliberate.
DEFAULT_KEEPALIVE_MINUTES = 60
MIN_KEEPALIVE_MINUTES = 1

# The most a person may configure. Beyond what has been measured there is no
# evidence to stand on, so the ceiling sits a little above it rather than far.
MAX_KEEPALIVE_MINUTES = 240

# Calibration may climb further than anyone should configure: the point of it is
# to find where the limit actually is, and stopping at the configurable ceiling
# would only ever report that ceiling back.
MAX_PROBE_MINUTES = 480

CONF_KEEPALIVE_MINUTES = "keepalive_minutes"

# Fraction of the interval the ping may be brought forward by, so the traffic
# is not perfectly periodic.
KEEPALIVE_JITTER = 0.2

# A ping that fails leaves the session untouched, so waiting a whole interval
# before trying again doubles the idle gap: it risks losing a session that was
# fine, and while measuring it reports a gap far longer than the one intended.
KEEPALIVE_RETRY = timedelta(minutes=2)

# A cheap local check that the keep-alive is still running. It makes no
# requests: it only compares the clock against when the portal was last
# touched, because a loop that has stopped is silent by definition and would
# otherwise go unnoticed until the next poll, half a day later.
WATCHDOG_INTERVAL = timedelta(minutes=5)

# How far past due the keep-alive must be before the loop is presumed stopped.
WATCHDOG_GRACE = 2.5

# Calibration. The portal does not publish its idle timeout, so it can be found
# by holding a session open at steadily longer intervals until one lapses. That
# costs a verification code when it succeeds, which is why it is opt-in.
CONF_PROBE_ENABLED = "probe_session_timeout"
CONF_PROBE_STEP_MINUTES = "probe_step_minutes"
DEFAULT_PROBE_STEP_MINUTES = 5

# Once the timeout is known, sit this far inside it rather than on the edge.
PROBE_SAFETY_MARGIN = 0.75

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.probe"

# The last Aura context that worked, so a restart need not load a page to
# get one. Kept separately from the entry: it changes on every page load.
CONTEXT_STORAGE_KEY = f"{DOMAIN}.context"

# getDMUsage refuses any window starting more than 30 days before today.
MAX_HISTORY_DAYS = 30

# Readings are timestamped in the portal's local time, not UTC.
PORTAL_TIMEZONE = "Australia/Melbourne"

# usages[].measureStatus for a reading that actually happened. Anything else is
# zero-filled padding and must not be recorded.
STATUS_ACTUAL = "ACTUAL"

# dmUsageResponse.status when the requested window is outside the served range.
STATUS_NOT_AVAILABLE = "Not available"

# Fired once per poll that recorded new hours, so automations can react to
# fresh consumption data rather than polling entities.
EVENT_NEW_READINGS = f"{DOMAIN}_new_readings"

# Fired once a day's hours are all in, carrying the shape of that day's use.
# A daily total cannot say whether the water ever stopped; the hour-by-hour
# figures can, which is what makes a leak visible.
EVENT_DAY_COMPLETE = f"{DOMAIN}_day_complete"

# Fired when the portal session lapses. Re-authenticating needs a person and an
# verification code, so it is worth being able to notify rather than waiting
# to notice.
EVENT_AUTH_FAILED = f"{DOMAIN}_auth_failed"

# Fired after every keep-alive attempt, whatever came of it, so the run can be
# followed without reading a log.
EVENT_KEEPALIVE = f"{DOMAIN}_keepalive"


# How little water in an hour still counts as the water having stopped.
#
# Exactly zero was the first answer and it was too strict. A meter that reports
# 0.4 L for an hour has, for every purpose anyone cares about, stopped: nothing
# in the house was running, and a figure that small is the meter's own
# resolution rather than a flow. Holding out for a true zero means a household
# whose meter never quite reads nothing looks, permanently, like a leak.
#
# It is an option because the right figure depends on the meter and the house,
# and because the person reading it is better placed to judge than this is.
CONF_QUIET_UNDER_LITRES = "quiet_under_litres"
DEFAULT_QUIET_UNDER_LITRES = 1.0

# Far enough above the default to be useful on a house with a trickle nobody
# intends to chase, and not so far that a real baseline disappears into it.
MAX_QUIET_UNDER_LITRES = 20.0

# How far back to look for the last quiet hour.
#
# The figure is only interesting while it is small. Once the water has not
# stopped for a month, knowing whether it was 31 days or 54 changes nothing
# that was not already obvious, and reading further costs a longer query every
# poll for an answer nobody acts on differently.
QUIET_LOOKBACK_DAYS = 30

# How close to the quietest hour another hour has to be to count as the same
# trickle. A leak is not a metronome: pressure moves through the day, and a
# split worsens. Demanding the identical figure hour after hour describes a
# machine rather than a pipe, which was the substance of issue 5.
#
# A fraction rather than a fixed volume, because the point is proportion: 10 L
# an hour and 10.5 L an hour are plainly the same leak, while 0.5 L and 1.0 L
# are not plainly anything. The floor keeps the smallest baselines from being
# held to a tolerance narrower than the meter can resolve.
STEADY_TOLERANCE = 0.25
STEADY_TOLERANCE_FLOOR = 0.5

# Returns the per-day quiet-hour counts over a window, so a threshold can be
# chosen against the house's own history instead of guessed and waited out.
SERVICE_GET_QUIET_HOURS = "get_quiet_hours"

# Which set of rates the address is charged, and whether to price it at all.
# The default prices nothing: the two residential tariffs differ by about a
# quarter, so guessing which applies would put a wrong number on the Water
# dashboard without anyone having been asked. Choosing a customer type is how
# the cost series is turned on.
CONF_CUSTOMER_TYPE = "customer_type"
CUSTOMER_TYPE_NONE = "not_priced"
DEFAULT_CUSTOMER_TYPE = CUSTOMER_TYPE_NONE
