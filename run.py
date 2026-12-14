"""Watch Stockholm housing site for new apartments and email summaries.

Fetches listings from bostad.stockholm.se, applies user-defined filters,
tracks seen listings in JSON files, and sends notifications via SMTP.
Supports multiple independent queries, each with its own filter criteria
and tracking. Queries either notify at once or are collected into a daily
or weekly summary.

Run once (e.g. from cron or GitHub Actions):

    python run.py

Or keep running and check every N minutes (e.g. in a container):

    python run.py --interval 60

Author: Andreas Jonsson
Contact: ajdev8@gmail.com
GitHub: https://github.com/sonofjon/bf-notify
"""

import argparse
import html
import json
import math
import os
import re
import smtplib
import sys
import tempfile
import threading
import time
import traceback
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import requests

LISTINGS_URL = "https://bostad.stockholm.se/AllaAnnonser"
BASE_URL = "https://bostad.stockholm.se"
GEOCODE_URL = "https://nominatim.openstreetmap.org/search"
# SL's journey planner (keyless). Covers Stockholm County and trips from
# just outside it.
SL_TRIPS_URL = "https://journeyplanner.integration.sl.se/v2/trips"
# Keep computed travel times this many days.
TRAVEL_CACHE_DAYS = 60
USER_AGENT = "bf-notify (+https://github.com/sonofjon/bf-notify)"

# Paths default to the directory of this script, so the watcher works the
# same no matter which directory it is started from (cron, systemd, Docker).
SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("BF_NOTIFY_CONFIG", SCRIPT_DIR / "config.json"))
STATE_DIR = Path(os.environ.get("BF_NOTIFY_STATE_DIR", SCRIPT_DIR))

# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
# The main user (ADMIN_USER, default "admin") keeps config.json and the
# state directory itself, so a single-user setup works as before. Other
# users (added on the admin page, listed in users.json next to config.json)
# get users/<name>/config.json and a state directory users/<name>/.

MAIN_USER = (os.environ.get("ADMIN_USER") or "admin").strip().lower()
USERS_FILE = CONFIG_PATH.parent / "users.json"
USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,31}")
_CTX = threading.local()


def current_user():
    """Return the user whose settings and state are in use in this thread."""
    return getattr(_CTX, "user", MAIN_USER)


def config_path(user=None):
    """Return the config.json path of a user (default: the current one)."""
    user = user or current_user()
    if user == MAIN_USER:
        return CONFIG_PATH
    return CONFIG_PATH.parent / "users" / user / "config.json"


def state_dir(user=None):
    """Return the state directory of a user (default: the current one)."""
    user = user or current_user()
    if user == MAIN_USER:
        return STATE_DIR
    return STATE_DIR / "users" / user


class as_user:  # pylint: disable=invalid-name
    """Context manager: use a user's settings and state in this thread."""

    def __init__(self, user):
        self.user, self.previous = user, None

    def __enter__(self):
        self.previous = getattr(_CTX, "user", None)
        _CTX.user = self.user
        return self

    def __exit__(self, *exc):
        if self.previous is None:
            del _CTX.user
        else:
            _CTX.user = self.previous


def read_users():
    """Return users.json: {name: {"password": hash, "admin": bool}}."""
    try:
        with USERS_FILE.open(encoding="utf-8") as f:
            users = json.load(f)
        return users if isinstance(users, dict) else {}
    except FileNotFoundError:
        return {}


def write_users(users):
    """Write users.json atomically (mode 600: it holds password hashes)."""
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=USERS_FILE.parent, prefix="users.json", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(users, f, indent=1)
    os.replace(tmp, USERS_FILE)


def all_users():
    """Return the main user followed by the added users."""
    return [MAIN_USER] + sorted(u for u in read_users() if u != MAIN_USER)

# Boolean flags in the listing data. A listing can have several of these
# set at once (e.g. both "Vanlig" and "BostadSnabbt"), or none of the
# common ones (e.g. only "Hyresradhus").
KNOWN_TYPES = {
    "Vanlig",
    "Internko",
    "Student",
    "Studentlagenhet",
    "Studentkorridor",
    "Ungdom",
    "KompisUngdom",
    "Senior",
    "Korttid",
    "BostadSnabbt",
    "Bostadssnabben",
    "Hyresradhus",
    "Kollektivbostad",
    "Familjelagenhet",
    "Nyproduktion",
    "Balkong",
    "Hiss",
    "BehallerKotid",
    "KortKotid",
}

FILTER_PAIRS = ("municipalities", "districts", "types")
# instant: email at once; daily/digest: collect for the daily/weekly summary.
NOTIFY_MODES = ("instant", "daily", "digest")
SUMMARIES = {
    "daily": {"title": "Daglig sammanfattning", "log": "daily summary",
              "state": "daily_last_sent"},
    "digest": {"title": "Veckosammanfattning", "log": "weekly digest",
               "state": "last_sent"},
}
EMAIL_RE = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")
RANGE_FIELDS = ("size", "rooms", "rent", "floor")
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday",
            "saturday", "sunday"]

# Forget listings that have not been seen in the feed for this many days.
SEEN_RETENTION_DAYS = 180

# Pause between requests for listing pages (queue dates), in seconds.
DETAIL_PAUSE = 1.0
# Look up the current top applicants for at most this many listings per
# email (one page request each).
LIVE_QUEUE_MAX = 40
# The listing page shows at most this many queue dates.
QUEUE_DATES_SHOWN = 3

session = requests.Session()
session.headers["User-Agent"] = USER_AGENT


class ConfigError(Exception):
    """Invalid configuration or state; the message says what to fix."""


def fail(message):
    """Stop with an error message (shown by main or the admin page)."""
    raise ConfigError(message)


# Shared with the admin page (admin.py) when running in a loop.
RUN_LOCK = threading.Lock()
WAKE = threading.Event()
STATUS = {
    "started": None,      # when the last run started
    "finished": None,     # when it finished
    "ok": None,           # True, False, or None if it never finished
    "error": None,        # last error message, if any
    "listings": None,     # number of listings in the feed
    "next_run": None,     # when the loop runs next
    "users": {},          # user -> {"queries", "login", "internal_listings", "error"}
}


def user_status(user=None):
    """Return the status entry of a user (created on first use)."""
    return STATUS["users"].setdefault(user or current_user(), {
        "queries": {},          # query id -> one-line summary
        "login": None,          # Mina sidor login: inloggad, utgången, saknas
        "internal_listings": None,
        "error": None,
    })


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def parse_date(value, label):
    """Parse an ISO date, or exit with an error."""
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        fail(f"{label} must be a date like 2015-06-30, got {value!r}")


def load_config(raw=None):
    """Load and validate configuration.

    Reads config.json, or validates raw (a JSON string) instead. Returns
    the parsed configuration dictionary. Raises ConfigError with a message
    if the configuration is invalid.
    """
    try:
        if raw is None:
            with config_path().open(encoding="utf-8") as f:
                raw = f.read()
        config = json.loads(raw)
    except FileNotFoundError:
        fail(f"{config_path()} not found")
    except json.JSONDecodeError as e:
        fail(f"Invalid JSON: {e}")
    if not isinstance(config, dict):
        fail("The configuration must be a JSON object")

    queries = config.get("queries")
    if not isinstance(queries, list) or not queries:
        fail("config must contain a non-empty 'queries' list")

    # Your queue start date. The environment variable wins, so it can be
    # kept out of a public repository.
    # BF_QUEUE_START (from .env) belongs to the main user only.
    env_start = os.environ.get("BF_QUEUE_START") if current_user() == MAIN_USER else None
    queue_start = env_start or config.get("queue_start")
    config["queue_start"] = (
        parse_date(queue_start, "queue_start") if queue_start else None
    )

    digest = config.get("digest") or {}
    weekday = str(digest.get("weekday", "sunday")).lower()
    if weekday not in WEEKDAYS:
        fail(f"digest.weekday must be one of {WEEKDAYS}")
    config["digest"] = {
        "weekday": WEEKDAYS.index(weekday),
        "hour": int(digest.get("hour", 17)),
    }
    internal = config.get("internal_queue") or {}
    start = internal.get("queue_start")
    config["internal_queue"] = {
        "enabled": bool(internal.get("enabled")),
        "queue_start": parse_date(start, "internal_queue.queue_start") if start else None,
    }

    daily = config.get("daily") or {}
    config["daily"] = {"hour": int(daily.get("hour", 18))}

    email_to = config.get("email_to")
    if email_to is not None:
        if isinstance(email_to, str):
            email_to = [email_to]
        if not isinstance(email_to, list):
            fail("email_to must be a list of email addresses")
        email_to = [str(a).strip() for a in email_to if str(a).strip()]
        bad = [a for a in email_to if not EMAIL_RE.fullmatch(a)]
        if bad:
            fail(f"Not a valid email address: {', '.join(bad)}")
        config["email_to"] = email_to

    destination = config.get("destination")
    if destination is not None:
        if not destination.get("address") and (
            destination.get("lat") is None or destination.get("lon") is None
        ):
            fail("destination needs an address or lat and lon")
        destination.setdefault("name", destination.get("address", "destination"))
        arrive_by = str(destination.get("arrive_by", "08:30"))
        if not re.fullmatch(r"\d{1,2}:\d{2}", arrive_by):
            fail("destination.arrive_by must be a time like 08:30")
        destination["arrive_by"] = arrive_by

    ids = []
    for query in queries:
        if "id" not in query:
            fail(f"Query {query.get('name', '?')!r} has no 'id'")
        ids.append(query["id"])
        query.setdefault("name", f"Query {query['id']}")
        label = f"Query {query['id']} ({query['name']!r})"

        for kind in FILTER_PAIRS:
            include = query.get(f"include_{kind}")
            exclude = query.get(f"exclude_{kind}")
            if include is not None and exclude is not None:
                fail(
                    f"{label} has both exclude_{kind} and include_{kind} "
                    f"set. Only one can be non-null."
                )
            for name in (f"include_{kind}", f"exclude_{kind}"):
                value = query.get(name)
                if value is not None and not isinstance(value, list):
                    fail(f"{label}: {name} must be a list or null")

        for name in ("include_types", "exclude_types", "require"):
            unknown = set(query.get(name) or []) - KNOWN_TYPES
            if unknown:
                fail(
                    f"{label}: unknown type(s) in {name}: "
                    f"{sorted(unknown)}. Known types: {sorted(KNOWN_TYPES)}"
                )

        # Range filters are optional; a missing one means "no limit".
        for field in RANGE_FIELDS:
            limits = query.get(field) or {}
            query[field] = {
                "min": limits.get("min"),
                "max": limits.get("max"),
            }

        notify = query.setdefault("notify", "instant")
        if notify == "weekly":
            query["notify"] = notify = "digest"
        if notify not in NOTIFY_MODES:
            fail(f"{label}: notify must be 'instant', 'daily' or 'digest' (weekly)")

        history = query.get("queue_history")
        if history not in (None, "q1", "q3"):
            fail(f"{label}: queue_history must be 'q1', 'q3' or null")
        top = query.get("queue_top")
        if top is not None and (not isinstance(top, int) or top < 1):
            fail(f"{label}: queue_top must be a positive number or null")
        if (history or top) and not config["queue_start"]:
            fail(
                f"{label} uses a queue filter, so queue_start (or the "
                f"BF_QUEUE_START environment variable) must be set"
            )

        for name in ("max_distance_km", "max_travel_minutes"):
            if query.get(name) is not None and destination is None:
                fail(f"{label} uses {name}, so destination must be set")

        tiers = query.get("area_tiers") or []
        if not all(isinstance(t, list) for t in tiers):
            fail(f"{label}: area_tiers must be a list of lists of names")

    duplicates = {id_ for id_ in ids if ids.count(id_) > 1}
    if duplicates:
        fail(f"Duplicate query IDs found: {duplicates}")

    return config


# ---------------------------------------------------------------------------
# Known places
# ---------------------------------------------------------------------------
# All municipalities and districts, not only those with listings today:
# from Bostadsförmedlingen's statistics (every area where apartments were
# let since 2017, refreshed weekly) plus every place seen in the listings.

PLACES_FILE = "places.json"
STATS_AREAS_URL = f"{BASE_URL}/statistik/data/omraden"
STATS_QUEUES = ("Bostadskön", "Interna byteskön", "Värmdökön")
STATS_FIRST_YEAR = 2017
PLACES_REFRESH_DAYS = 7


def known_places():
    """Return {municipality: [districts]} of all known places, sorted."""
    data = read_json(STATE_DIR / PLACES_FILE, {})
    return {m: sorted(ds) for m, ds in sorted((data.get("places") or {}).items())}


def update_known_places(apartments):
    """Add places from the listings; refresh from the statistics weekly."""
    data = read_json(STATE_DIR / PLACES_FILE, {})
    places = {m: set(ds) for m, ds in (data.get("places") or {}).items()}
    before = {m: set(ds) for m, ds in places.items()}
    refreshed = data.get("refreshed")
    stale = (not refreshed or date.fromisoformat(refreshed)
             < date.today() - timedelta(days=PLACES_REFRESH_DAYS))
    if stale:
        try:
            for year in range(STATS_FIRST_YEAR, date.today().year + 1):
                for queue in STATS_QUEUES:
                    r = session.get(STATS_AREAS_URL, params={"year": year, "queue": queue},
                                    headers={"X-Requested-With": "XMLHttpRequest"}, timeout=30)
                    if r.status_code != 200:
                        continue
                    for area in r.json():
                        muni = (area.get("Kommun") or "").strip()
                        for district in area.get("Stadsdelar") or []:
                            if muni and district.strip():
                                places.setdefault(muni, set()).add(district.strip())
            refreshed = date.today().isoformat()
            print(f"  Known places refreshed: {sum(len(d) for d in places.values())} districts")
        except (requests.RequestException, ValueError) as e:
            print(f"  Could not read the area list from the statistics: {e}", file=sys.stderr)
        session.cookies.clear()
    for apt in apartments:
        muni, district = (apt.get("Kommun") or "").strip(), (apt.get("Stadsdel") or "").strip()
        if muni and district:
            places.setdefault(muni, set()).add(district)
    if places != before or refreshed != data.get("refreshed"):
        write_json(STATE_DIR / PLACES_FILE, {
            "refreshed": refreshed,
            "places": {m: sorted(ds) for m, ds in sorted(places.items())},
        })


def warn_unknown_places(config, apartments):
    """Warn about municipality/district names that are not known places.

    A misspelled name otherwise silently matches nothing. Known places are
    those in the listings and in the statistics since 2017; a new area
    can still be missing, so this is a warning, not an error.
    """
    present = {_norm(a.get("Kommun")) for a in apartments} | {
        _norm(a.get("Stadsdel")) for a in apartments
    }
    for muni, districts in known_places().items():
        present.add(_norm(muni))
        present.update(_norm(d) for d in districts)
    for query in config["queries"]:
        names = []
        for kind in ("municipalities", "districts"):
            names += query.get(f"include_{kind}") or []
            names += query.get(f"exclude_{kind}") or []
        for tier in query.get("area_tiers") or []:
            names += tier
        for name in dict.fromkeys(names):
            if _norm(name) not in present:
                print(
                    f"Warning: query {query['id']}: {name!r} is not a "
                    f"known place (misspelled?)",
                    file=sys.stderr,
                )


def _norm(value):
    """Normalize a place name for comparison."""
    return value.strip().casefold() if isinstance(value, str) else value


# ---------------------------------------------------------------------------
# State files
# ---------------------------------------------------------------------------

def state_path(name):
    """Return the path of a state file (a Path is used as it is)."""
    return name if isinstance(name, Path) else state_dir() / name


def read_json(name, default):
    """Read a JSON state file, or return default if it does not exist."""
    path = state_path(name)
    try:
        with path.open(encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        fail(f"{path} is corrupt ({e}). Delete it to start over.")


def write_json(name, data):
    """Write a JSON state file atomically, so a crash cannot corrupt it."""
    path = state_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=0, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def listing_key(apt):
    """Return the key identifying one advertisement of one apartment.

    The same apartment can be advertised again later (new AnnonsId); that
    is a new chance to apply, so it should trigger a new notification.
    """
    return f"{apt['LagenhetId']}:{apt['AnnonsId']}"


def load_seen(query_id):
    """Load seen listings for a specific query.

    Returns (seen, legacy, exists): seen maps listing keys to the ISO date
    they were last present in the feed; legacy is a set of LagenhetId
    values from the old list-based file format; exists tells whether a
    seen file was found.
    """
    data = read_json(f"seen_{query_id}.json", None)
    if data is None:
        return {}, set(), False
    if isinstance(data, list):
        # Old format: a list of LagenhetId values.
        return {}, set(data), True
    return dict(data), set(), True


def save_seen(query_id, seen):
    """Save seen listings for a specific query."""
    write_json(f"seen_{query_id}.json", dict(sorted(seen.items())))


# ---------------------------------------------------------------------------
# Listing data
# ---------------------------------------------------------------------------

def value_range(apt, exact, low, high):
    """Return (low, high) for a numeric field, or (None, None) if unknown.

    Listings that group several new-build apartments have no exact size or
    rent, only lowest/highest values; use those as a range.
    """
    value = apt.get(exact)
    if value is not None:
        return value, value
    lo = apt.get(low) if low else None
    hi = apt.get(high) if high else None
    if lo is None and hi is None:
        return None, None
    return (lo if lo is not None else hi), (hi if hi is not None else lo)


def in_limits(bounds, limits):
    """Check whether a (low, high) range overlaps the [min, max] limits.

    Unknown values (None, None) pass, so incomplete listings are only
    dropped when skip_incomplete is set.
    """
    low, high = bounds
    if low is None:
        return True
    if limits["min"] is not None and high < limits["min"]:
        return False
    if limits["max"] is not None and low > limits["max"]:
        return False
    return True


def apartment_ranges(apt):
    """Return the size, rooms, rent and floor ranges of a listing."""
    return {
        "size": value_range(apt, "Yta", "LagstaYtan", "HogstaYtan"),
        "rooms": value_range(apt, "AntalRum", "LagstaAntalRum", "HogstaAntalRum"),
        "rent": value_range(apt, "Hyra", "LagstaHyran", "HogstaHyran"),
        "floor": value_range(apt, "Vaning", None, None),
    }


def queue_start_for(config, apt=None):
    """Return the queue start date that applies to a listing.

    Listings in the internal exchange queue (Internko) count from
    internal_queue.queue_start when it is set.
    """
    internal = (config.get("internal_queue") or {}).get("queue_start")
    if apt is not None and apt.get("Internko") and internal:
        return internal
    return config["queue_start"]


def queue_years(config, on=None, apt=None):
    """Return your queue time in years, or None if queue_start is unset."""
    start = queue_start_for(config, apt)
    if start is None:
        return None
    return ((on or date.today()) - start).days / 365.25


def queue_history(apt):
    """Return (q1, q3) queue years for similar apartments, or (None, None).

    Q1: a quarter of similar apartments in the area in the last twelve
    months went to someone with a shorter queue time than this.
    """
    stats = apt.get("LiknadeLagenhetStatistik") or {}
    return stats.get("KotidFordelningQ1"), stats.get("KotidFordelningQ3")


def distance_km(apt, destination):
    """Return the straight-line distance in km to the destination."""
    lat, lon = apt.get("KoordinatLatitud"), apt.get("KoordinatLongitud")
    if lat is None or lon is None or destination is None:
        return None
    lat1, lon1 = math.radians(lat), math.radians(lon)
    lat2 = math.radians(destination["lat"])
    lon2 = math.radians(destination["lon"])
    a = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(a))


def resolve_destination(config):
    """Fill in lat/lon for the destination, geocoding the address once.

    The result is cached in destination.json in the state directory, so
    OpenStreetMap's geocoder is only asked when the address changes.
    """
    destination = config.get("destination")
    if destination is None or destination.get("lat") is not None:
        return
    cache = read_json("destination.json", {})
    if cache.get("address") != destination["address"]:
        r = session.get(
            GEOCODE_URL,
            params={"q": destination["address"], "format": "json", "limit": 1},
            timeout=30,
        )
        r.raise_for_status()
        hits = r.json()
        if not hits:
            fail(f"Could not find the destination {destination['address']!r}")
        cache = {
            "address": destination["address"],
            "lat": float(hits[0]["lat"]),
            "lon": float(hits[0]["lon"]),
        }
        write_json("destination.json", cache)
    destination["lat"], destination["lon"] = cache["lat"], cache["lon"]


def next_weekday(today=None):
    """Return the next Monday-Friday after today."""
    day = (today or date.today()) + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def fetch_travel_minutes(lat, lon, destination):
    """Ask SL's journey planner for the shortest public-transport trip.

    Plans a trip arriving by destination.arrive_by on the next weekday and
    returns the shortest door-to-door duration in minutes (walking
    included), or None if no trip was found.
    """
    hour, minute = destination["arrive_by"].split(":")

    def coord(la, lo):
        return f"{lo:.6f}:{la:.6f}:WGS84[dd.ddddd]"

    params = {
        "type_origin": "coord",
        "name_origin": coord(lat, lon),
        "type_destination": "coord",
        "name_destination": coord(destination["lat"], destination["lon"]),
        "calc_number_of_trips": 3,
        "itd_date": next_weekday().strftime("%Y%m%d"),
        "itd_time": f"{int(hour):02d}{minute}",
        "itd_trip_date_time_dep_arr": "arr",
    }
    try:
        r = session.get(SL_TRIPS_URL, params=params, timeout=30)
        r.raise_for_status()
        journeys = r.json().get("journeys") or []
    except (requests.RequestException, ValueError) as e:
        print(f"  Travel time lookup failed: {e}", file=sys.stderr)
        return None
    finally:
        time.sleep(DETAIL_PAUSE)
    durations = [j["tripDuration"] for j in journeys if j.get("tripDuration")]
    return round(min(durations) / 60) if durations else None


def travel_minutes(apt, config):
    """Return the public-transport travel time to the destination.

    Cached per position and destination in travel_cache.json.
    """
    destination = config.get("destination")
    lat, lon = apt.get("KoordinatLatitud"), apt.get("KoordinatLongitud")
    if destination is None or lat is None or lon is None:
        return None
    cache = config.setdefault("_travel_cache", read_json("travel_cache.json", {}))
    key = (f"{lat:.5f},{lon:.5f}>{destination['lat']:.5f},"
           f"{destination['lon']:.5f}@{destination['arrive_by']}")
    cutoff = (date.today() - timedelta(days=TRAVEL_CACHE_DAYS)).isoformat()
    hit = cache.get(key)
    if hit is None or hit["date"] < cutoff:
        hit = {"minutes": fetch_travel_minutes(lat, lon, destination),
               "date": date.today().isoformat()}
        cache[key] = hit
        config["_travel_cache_dirty"] = True
    return hit["minutes"]


def save_travel_cache(config):
    """Write the travel-time cache if it changed, dropping old entries."""
    if not config.get("_travel_cache_dirty"):
        return
    cutoff = (date.today() - timedelta(days=TRAVEL_CACHE_DAYS)).isoformat()
    cache = {k: v for k, v in config["_travel_cache"].items() if v["date"] >= cutoff}
    write_json("travel_cache.json", cache)


def fetch_queue_dates(apt):
    """Return the queue start dates of the current top applicants.

    The listing page shows "Längsta anmälda kötider på denna bostad" (up to
    three dates, longest first) without logging in. Returns a list of
    dates, or None if the page could not be read.
    """
    try:
        headers = login_headers() if apt.get("Internko") else {}
        r = session.get(f"{BASE_URL}{apt['Url']}", timeout=30, headers=headers)
        remember_cookies(r)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"  Could not read {apt['Url']}: {e}", file=sys.stderr)
        return None
    finally:
        time.sleep(DETAIL_PAUSE)
    page = html.unescape(r.text)
    match = re.search(r"Längsta anmälda kötider.*?</ul>", page, re.S)
    if match is None:
        # No applicants yet, or the page layout changed.
        return [] if "Kötider" in page else None
    return [
        date.fromisoformat(d)
        for d in re.findall(r"<li>\s*(\d{4}-\d{2}-\d{2})\s*</li>", match.group(0))
    ]


def queue_position(apt, config):
    """Return (position, total_shown) if you applied now, or None.

    position 1 means you would have the longest queue time of everyone
    shown. The page shows at most three applicants, so a position after
    them is reported as total_shown + 1.
    """
    if "_queue_dates" not in apt:
        apt["_queue_dates"] = fetch_queue_dates(apt)
    dates = apt["_queue_dates"]
    start = queue_start_for(config, apt)
    if dates is None or start is None:
        return None
    ahead = sum(1 for d in dates if d < start)
    return ahead + 1, len(dates)


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def matches_query(apt, query, skip_incomplete, config=None):
    """Check if apartment matches the query's criteria from the feed.

    The live queue check (queue_top) needs a page request per listing, so
    it is done separately, only for new listings (see passes_queue_top).
    """
    municipality = _norm(apt.get("Kommun"))
    district = _norm(apt.get("Stadsdel"))
    ranges = apartment_ranges(apt)

    # Skip items with missing data (if enabled)
    if skip_incomplete:
        if municipality is None or district is None:
            return False
        if any(ranges[f][0] is None for f in ("size", "rooms", "rent")):
            return False

    # A municipality name in the district lists means all its districts.
    for kind, values in (("municipalities", {municipality}),
                         ("districts", {district, municipality})):
        include = query.get(f"include_{kind}")
        exclude = query.get(f"exclude_{kind}")
        if exclude is not None and values & {_norm(x) for x in exclude}:
            return False
        if include is not None and not values & {_norm(x) for x in include}:
            return False

    # Type flags are not mutually exclusive: a listing can have several.
    exclude_types = query.get("exclude_types")
    include_types = query.get("include_types")
    if exclude_types is not None:
        if any(apt.get(flag, False) for flag in exclude_types):
            return False
    if include_types is not None:
        if not any(apt.get(flag, False) for flag in include_types):
            return False

    # Every flag in require must be set (e.g. ["Balkong", "Hiss"]).
    if not all(apt.get(flag, False) for flag in query.get("require") or []):
        return False

    if not all(in_limits(ranges[f], query[f]) for f in RANGE_FIELDS):
        return False

    if config is not None:
        # History: how long a queue time similar apartments went for.
        history = query.get("queue_history")
        if history:
            q1, q3 = queue_history(apt)
            limit = q1 if history == "q1" else q3
            if limit is not None and queue_years(config, apt=apt) < limit:
                return False

        max_km = query.get("max_distance_km")
        if max_km is not None:
            km = distance_km(apt, config.get("destination"))
            if km is not None and km > max_km:
                return False

    return True


def passes_travel(apt, query, config):
    """Check the public-transport travel time against max_travel_minutes.

    Listings whose travel time cannot be found pass.
    """
    limit = query.get("max_travel_minutes")
    if limit is None:
        return True
    minutes = travel_minutes(apt, config)
    return minutes is None or minutes <= limit


def passes_queue_top(apt, query, config):
    """Check the live queue: would you be among the top N applicants?

    Listings whose page cannot be read pass, so nothing is lost silently.
    """
    top = query.get("queue_top")
    if not top:
        return True
    position = queue_position(apt, config)
    return position is None or position[0] <= top


def tier_of(apt, query):
    """Return the area tier index (0 is best); unlisted areas rank last."""
    tiers = query.get("area_tiers") or []
    names = {_norm(apt.get("Stadsdel")), _norm(apt.get("Kommun"))}
    for i, tier in enumerate(tiers):
        if names & {_norm(n) for n in tier}:
            return i
    return len(tiers)


def rank(apartments, query, config):
    """Sort listings: area tier, then queue margin, then rent."""
    def key(apt):
        years = queue_years(config, apt=apt)
        q1, _ = queue_history(apt)
        margin = -(years - q1) if years is not None and q1 is not None else 0
        rent = apartment_ranges(apt)["rent"][0]
        return (tier_of(apt, query), margin, rent if rent is not None else 1e9)

    return sorted(apartments, key=key)


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

def _num(value):
    """Format a number the Swedish way (decimal comma)."""
    return f"{value:g}".replace(".", ",")


def _fmt_range(bounds, unit):
    """Format a (low, high) range for the email."""
    low, high = bounds
    if low is None:
        return f"? {unit}"
    if low == high:
        return f"{_num(low)} {unit}"
    return f"{_num(low)}-{_num(high)} {unit}"


MONTHS_SV = ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep",
             "okt", "nov", "dec"]
CHANCE_COLORS = {"god chans": "#1a7f37", "viss chans": "#9a6700",
                 "liten chans": "#b42318"}


def _short_date(text):
    """Format an ISO date as '14 dec'."""
    try:
        d = date.fromisoformat(str(text)[:10])
    except ValueError:
        return str(text)
    return f"{d.day} {MONTHS_SV[d.month - 1]}"


def describe_apartment(apt, query, config, live=False):
    """Collect what the email says about one listing.

    With live=True (and queue_start set), the listing page is read to show
    where you would be in the queue right now, and the travel time is
    looked up.
    """
    ranges = apartment_ranges(apt)
    info = {
        "address": apt.get("Gatuadress") or "?",
        "area": f"{apt.get('Stadsdel')}, {apt.get('Kommun')}",
        "url": f"{BASE_URL}{apt.get('Url', '')}",
        "tier": None,
    }
    tiers = query.get("area_tiers") or []
    if tiers:
        tier = tier_of(apt, query)
        info["tier"] = f"prio {tier + 1}" if tier < len(tiers) else None

    facts = [
        _fmt_range(ranges["rooms"], "rum"),
        _fmt_range(ranges["size"], "m²"),
        _fmt_range(ranges["rent"], "kr/mån"),
    ]
    if apt.get("Vaning") is not None:
        facts.append("bottenvåning" if apt["Vaning"] == 0 else f"vån {apt['Vaning']}")
    facts += [name for flag, name in (("Balkong", "balkong"), ("Hiss", "hiss"))
              if apt.get(flag)]
    facts += [name for flag, name in (
        ("Internko", "internbyteskön"), ("Nyproduktion", "nyproduktion"), ("Korttid", "korttid"),
        ("BostadSnabbt", "bostad snabbt"), ("BehallerKotid", "behåller kötid"),
        ("Ungdom", "ungdom"), ("Student", "student"), ("Senior", "senior"),
    ) if apt.get(flag)]
    count = apt.get("Antal") or 1
    if count > 1:
        facts.append(f"{count} lägenheter")
    info["facts"] = facts

    # Queue: where similar apartments went last year, and your chance.
    years = queue_years(config, apt=apt)
    q1, q3 = queue_history(apt)
    info["queue"] = info["chance"] = None
    if q1 is not None:
        span = f"{_num(q1)}–{_num(q3)} år" if q3 is not None and q3 != q1 else f"{_num(q1)} år"
        if years is not None:
            info["queue"] = f"du har {_num(round(years, 1))} år, liknande gick till {span} förra året"
            info["chance"] = ("god chans" if q3 is not None and years >= q3
                              else "viss chans" if years >= q1 else "liten chans")
        else:
            info["queue"] = f"liknande gick till {span} förra året"
    info["now"] = None
    if years is not None and (live or "_queue_dates" in apt):
        position = queue_position(apt, config)
        if position is not None:
            pos, shown = position
            if pos <= shown or shown < QUEUE_DATES_SHOWN:
                info["now"] = f"du vore nr {pos} i kön"
            else:
                info["now"] = f"du vore nr {shown + 1} eller senare i kön"

    # Location.
    info["travel"] = None
    links = [("Annonsen", info["url"])]
    km = distance_km(apt, config.get("destination"))
    lat, lon = apt.get("KoordinatLatitud"), apt.get("KoordinatLongitud")
    if km is not None:
        dest = config["destination"]
        minutes = travel_minutes(apt, config) if live else None
        parts = ([f"{minutes} min kollektivt"] if minutes is not None else [])
        parts.append(f"{_num(round(km, 1))} km fågelväg")
        info["travel"] = f"Till {dest['name']}: " + ", ".join(parts)
    if lat is not None and lon is not None:
        links.append(("Karta", f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"))
    info["links"] = links
    info["deadline"] = (_short_date(apt["AnnonseradTill"])
                        if apt.get("AnnonseradTill") else None)
    return info


def format_apartment(apt, query, config, live=False, shorten=False):
    """Format one listing as plain text (the text part of the email)."""
    info = describe_apartment(apt, query, config, live)
    link = short_url if shorten else (lambda u: u)
    title = f"{info['address']}, {info['area']}"
    if info["tier"]:
        title += f"  [{info['tier']}]"
    lines = [title, "  " + " · ".join(info["facts"])]
    if info["queue"]:
        chance = f" → {info['chance']}" if info["chance"] else ""
        lines.append(f"  Kötid: {info['queue']}{chance}")
    if info["now"]:
        lines.append(f"  Anmälda nu: {info['now']}")
    if info["travel"]:
        lines.append(f"  {info['travel']}")
    if info["deadline"]:
        lines.append(f"  Sista dag att anmäla: {info['deadline']}")
    lines += [f"  {name}: {link(url)}" for name, url in info["links"]]
    return "\n".join(lines)


def format_apartment_html(apt, query, config, live=False):
    """Format one listing as an HTML block (inline styles for mail clients)."""
    e = html.escape
    info = describe_apartment(apt, query, config, live)
    tier = (f' <span style="font-size:12px;color:#fff;background:#0969da;border-radius:8px;'
            f'padding:1px 7px">{e(info["tier"])}</span>' if info["tier"] else "")
    rows = [f'<div style="color:#444">{e(" · ".join(info["facts"]))}</div>']
    if info["queue"]:
        chance = ""
        if info["chance"]:
            color = CHANCE_COLORS[info["chance"]]
            chance = f' – <b style="color:{color}">{e(info["chance"])}</b>'
        rows.append(f'<div>Kötid: {e(info["queue"])}{chance}</div>')
    if info["now"]:
        rows.append(f'<div>Anmälda nu: {e(info["now"])}</div>')
    if info["travel"]:
        rows.append(f'<div>{e(info["travel"])}</div>')
    links = " · ".join(f'<a href="{e(url)}" style="color:#0969da">{e(name)}</a>'
                       for name, url in info["links"])
    deadline = (f' <span style="color:#666">· sista dag {e(info["deadline"])}</span>'
                if info["deadline"] else "")
    rows.append(f'<div style="margin-top:4px">{links}{deadline}</div>')
    return (f'<div style="margin:0 0 18px;padding:10px 12px;border-left:3px solid #0969da;'
            f'background:#f6f8fa">'
            f'<div style="font-size:16px"><a href="{e(info["url"])}" style="color:#111;'
            f'font-weight:bold;text-decoration:none">{e(info["address"])}</a>{tier}'
            f'<span style="color:#666"> · {e(info["area"])}</span></div>'
            + "".join(rows) + "</div>")


def html_email(title, sections):
    """Wrap (heading, [blocks]) sections in a simple HTML email."""
    e = html.escape
    body = "".join(
        (f'<h2 style="font-size:17px;margin:22px 0 10px">{e(heading)}</h2>' if heading else "")
        + "".join(blocks)
        for heading, blocks in sections
    )
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"></head><body style="margin:0;padding:16px;font-family:-apple-system,'
            f'Segoe UI,Helvetica,Arial,sans-serif;font-size:14px;line-height:1.45;color:#111">'
            f'<div style="max-width:640px">{f"<h1 style=\"font-size:19px\">{e(title)}</h1>" if title else ""}'
            f'{body}<p style="color:#888;font-size:12px;margin-top:24px">Skickat av bf-notify. '
            f'Sorterat efter prioritet, chans i kön och hyra.</p></div></body></html>')


# ---------------------------------------------------------------------------
# Short links
# ---------------------------------------------------------------------------

SHORT_LINK_DAYS = 90
_LINK_LOCK = threading.Lock()


def short_url(url):
    """Return a short link for the plain-text email.

    Needs PUBLIC_URL (where the admin server is reachable, e.g.
    https://bostad.example.com); it then redirects /l/<code> to the URL.
    Without it the URL is returned as is.
    """
    public = (os.environ.get("PUBLIC_URL") or "").rstrip("/")
    if not public:
        return url
    import base64
    import hashlib
    code = base64.urlsafe_b64encode(hashlib.sha256(url.encode()).digest())[:7].decode()
    today = date.today().isoformat()
    with _LINK_LOCK:
        links = read_json(STATE_DIR / "links.json", {})
        cutoff = (date.today() - timedelta(days=SHORT_LINK_DAYS)).isoformat()
        links = {k: v for k, v in links.items() if v[1] >= cutoff}
        links[code] = [url, today]
        write_json(STATE_DIR / "links.json", links)
    return f"{public}/l/{code}"


def resolve_short(code):
    """Return the URL for a short-link code, or None."""
    entry = read_json(STATE_DIR / "links.json", {}).get(code)
    return entry[0] if entry else None


def smtp_connection():
    """Open an SMTP connection according to the environment.

    SMTP_SECURITY selects the mode: "starttls" (default), "ssl" (implicit
    TLS, usually port 465) or "none". Port 465 implies "ssl" if unset.
    """
    server = os.environ["SMTP_SERVER"]
    port = int(os.environ.get("SMTP_PORT") or 587)
    security = os.environ.get("SMTP_SECURITY") or (
        "ssl" if port == 465 else "starttls"
    )
    timeout = 30
    if security == "ssl":
        smtp = smtplib.SMTP_SSL(server, port, timeout=timeout)
    else:
        smtp = smtplib.SMTP(server, port, timeout=timeout)
        if security == "starttls":
            smtp.starttls()
    if os.environ.get("SMTP_USER"):
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
    return smtp


def recipients(config=None):
    """Return the email recipients.

    email_to in config.json (editable on the admin page) wins; otherwise
    the EMAIL_TO environment variable (comma-separated).
    """
    if config and config.get("email_to"):
        return list(config["email_to"])
    if current_user() != MAIN_USER:
        return []
    return [a.strip() for a in os.environ.get("EMAIL_TO", "").split(",") if a.strip()]


def send_mail(subject, body, to=None, html_body=None):
    """Send one email (plain text, plus HTML if given) to the recipients."""
    to = to or recipients()
    if not to:
        fail("No email recipients: set email_to in config.json or EMAIL_TO")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ["EMAIL_FROM"]
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    with smtp_connection() as smtp:
        smtp.send_message(msg)


def send_email(query, apartments, config):
    """Send an email about new apartments for one query."""
    live = len(apartments) <= LIVE_QUEUE_MAX
    ranked = rank(apartments, query, config)
    body = "\n\n".join(format_apartment(a, query, config, live, True) for a in ranked)
    page = html_email("", [(f"{query['name']}: {len(ranked)} nya",
                            [format_apartment_html(a, query, config, live) for a in ranked])])
    word = "ny lägenhet" if len(ranked) == 1 else "nya lägenheter"
    send_mail(f"{len(ranked)} {word}: {query['name']}", body, recipients(config), page)


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

def fetch_apartments(config=None, public=None):
    """Fetch all current listings.

    With the internal exchange queue enabled and a working login to Mina
    sidor, the list is fetched logged in, which adds the internal listings
    (Internko). Otherwise, or if the login has expired, the public list.
    """
    if config is None:
        try:
            config = load_config()
        except ConfigError:
            config = {}
    headers = {}
    user_status().update(login=None, internal_listings=None)
    if (config.get("internal_queue") or {}).get("enabled") and check_login(config):
        headers = login_headers()
    elif public is not None:
        return public
    r = session.get(LISTINGS_URL, timeout=30, headers=headers)
    r.raise_for_status()
    remember_cookies(r)
    apartments = r.json()
    if not isinstance(apartments, list):
        raise ValueError(f"Unexpected response from {LISTINGS_URL}")
    if headers:
        internal = sum(1 for a in apartments if a.get("Internko"))
        user_status()["internal_listings"] = internal
        print(f"  Logged in to Mina sidor: {internal} internal exchange listing(s)")
    return apartments


# ---------------------------------------------------------------------------
# Login to Mina sidor (for the internal exchange queue)
# ---------------------------------------------------------------------------

LOGIN_FILE = "mina_sidor.json"
LOGIN_CHECK_URL = f"{BASE_URL}/minasidor/"
_LOGIN_LOCK = threading.Lock()


def _cookie_dict(text):
    """Parse a Cookie header value ("a=1; b=2") into a dict."""
    text = (text or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[7:]
    cookies = {}
    for part in text.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            cookies[name.strip()] = value.strip()
    return cookies


def load_login():
    """Return the stored login state (never logged or shown)."""
    return read_json(LOGIN_FILE, {})


def save_login(cookie_text):
    """Store a pasted Cookie header from a logged-in browser."""
    cookies = _cookie_dict(cookie_text)
    if not cookies:
        fail("Hittade ingen cookie i det du klistrade in (väntade mig namn=värde; namn=värde).")
    with _LOGIN_LOCK:
        write_json(LOGIN_FILE, {"cookies": cookies, "saved": datetime.now().isoformat(
            timespec="minutes"), "status": "unknown"})
    try:
        os.chmod(state_path(LOGIN_FILE), 0o600)
    except OSError:
        pass


def clear_login():
    """Forget the stored login."""
    with _LOGIN_LOCK:
        try:
            state_path(LOGIN_FILE).unlink()
        except FileNotFoundError:
            pass


def login_headers():
    """Return a Cookie header for the stored login, or {}."""
    cookies = load_login().get("cookies") or {}
    if not cookies:
        return {}
    return {"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())}


def remember_cookies(response):
    """Keep cookies the site renews, so the login can stay alive.

    The shared session's own cookie jar is cleared, so a login never leaks
    into requests that should be anonymous.
    """
    session.cookies.clear()
    # Only a successful logged-in answer renews the login; a redirect to
    # the login page sets cookies for a new sign-in that are of no use.
    if (response.status_code != 200 or not response.cookies
            or not response.request.headers.get("Cookie")):
        return
    with _LOGIN_LOCK:
        state = load_login()
        if not state.get("cookies"):
            return
        state["cookies"].update({c.name: c.value for c in response.cookies})
        write_json(LOGIN_FILE, state)


def check_login(config):
    """Check whether the stored login still works; warn once when it expires."""
    state = load_login()
    if not state.get("cookies"):
        user_status()["login"] = "saknas"
        return False
    try:
        r = session.get(LOGIN_CHECK_URL, headers=login_headers(), timeout=30,
                        allow_redirects=False)
    except requests.RequestException as e:
        print(f"  Could not check the Mina sidor login: {e}", file=sys.stderr)
        user_status()["login"] = "kunde inte kontrolleras"
        return False
    ok = r.status_code == 200
    remember_cookies(r)
    with _LOGIN_LOCK:
        state = load_login()
        if not state.get("cookies"):
            return False
        now = datetime.now().isoformat(timespec="minutes")
        state["checked"] = now
        if ok:
            state.update(status="ok", last_ok=now, warned=False)
        else:
            state["status"] = "expired"
        warn = not ok and not state.get("warned")
        if warn:
            state["warned"] = True
        write_json(LOGIN_FILE, state)
    user_status()["login"] = "inloggad" if ok else "utgången"
    if warn:
        print("  The Mina sidor login has expired; using the public list")
        public = (os.environ.get("PUBLIC_URL") or "").rstrip("/")
        where = f"{public}/config#internal" if public else "admin-sidan"
        try:
            send_mail(
                "bf-notify: logga in på Mina sidor igen",
                "Inloggningen till Mina sidor har gått ut, så bf-notify ser inte "
                "längre annonserna i internbyteskön. Vanliga annonser bevakas som "
                f"vanligt.\n\nLogga in igen och klistra in en ny cookie här: {where}\n",
                recipients(config),
            )
        except Exception:
            traceback.print_exc()
    return ok


def process_query(query, apartments, config, instant_keys):
    """Find new matches for one query, notify or queue them, save state.

    instant_keys collects listings that instant queries matched in this
    run, so digest queries do not repeat them.
    """
    query_id = query["id"]
    print(f"Processing query {query_id}: {query['name']} ({query['notify']})")
    skip_incomplete = config.get("skip_incomplete", True)
    notify_first_run = config.get("notify_existing_on_first_run", False)
    first_run_silent = False

    seen, legacy, exists = load_seen(query_id)
    if not exists and not notify_first_run:
        first_run_silent = True
    today = date.today().isoformat()

    new_items = []
    for apt in apartments:
        if not matches_query(apt, query, skip_incomplete, config):
            continue
        key = listing_key(apt)
        if key not in seen and apt["LagenhetId"] not in legacy:
            new_items.append(apt)
        seen[key] = today

    # The live queue check needs one page request per listing, so only do
    # it for new listings. A listing that fails it stays "seen": it is
    # not re-checked later, which keeps the number of requests small.
    if new_items and not first_run_silent and query.get("queue_top"):
        new_items = [a for a in new_items if passes_queue_top(a, query, config)]
    # Likewise for the travel time: one planner request per position.
    if new_items and not first_run_silent and query.get("max_travel_minutes"):
        new_items = [a for a in new_items if passes_travel(a, query, config)]

    # Forget listings that have been gone from the feed for a long time.
    cutoff = (date.today() - timedelta(days=SEEN_RETENTION_DAYS)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}

    if first_run_silent:
        summary = (
            f"First run: recorded {len(new_items)} existing match(es) "
            f"without notifying (set notify_existing_on_first_run to change)"
        )
    elif query["notify"] in ("daily", "digest"):
        new_items = [a for a in new_items if listing_key(a) not in instant_keys]
        pending = read_json(f"pending_{query_id}.json", {})
        for apt in new_items:
            pending.setdefault(listing_key(apt), today)
        write_json(f"pending_{query_id}.json", pending)
        which = SUMMARIES[query["notify"]]["log"]
        summary = f"{len(new_items)} new for the {which} ({len(pending)} waiting)"
    elif new_items:
        print(f"  Sending {len(new_items)} new apartment(s)")
        # Send before saving: if sending fails, the listings are retried
        # on the next run instead of being lost.
        send_email(query, new_items, config)
        summary = f"Emailed {len(new_items)} new apartment(s)"
    else:
        summary = "No new apartments"
    print(f"  {summary}")
    user_status()["queries"][query_id] = summary

    if query["notify"] == "instant" and not first_run_silent:
        instant_keys.update(listing_key(a) for a in new_items)

    save_seen(query_id, seen)


def digest_due(config, now, kind="digest"):
    """Check whether the daily or weekly summary should be sent now."""
    if kind == "daily":
        if now.hour < config["daily"]["hour"]:
            return False
    else:
        digest = config["digest"]
        if now.weekday() != digest["weekday"] or now.hour < digest["hour"]:
            return False
    state = read_json("digest_state.json", {})
    return state.get(SUMMARIES[kind]["state"]) != now.date().isoformat()


def send_digest(config, apartments, now, kind="digest"):
    """Send the daily or weekly summary of its queries, if anything waits.

    Listings that are no longer advertised, or whose last day has passed,
    are dropped; the rest are shown with today's data from the feed.
    """
    info = SUMMARIES[kind]
    queries = [q for q in config["queries"] if q["notify"] == kind]
    by_key = {listing_key(a): a for a in apartments}
    today = now.date().isoformat()
    sections, html_sections, total = [], [], 0
    pending_count = sum(
        len(read_json(f"pending_{q['id']}.json", {})) for q in queries
    )
    live = pending_count <= LIVE_QUEUE_MAX
    for query in queries:
        pending = read_json(f"pending_{query['id']}.json", {})
        current = [
            by_key[k] for k in pending
            if k in by_key and (by_key[k].get("AnnonseradTill") or today) >= today
        ]
        if current:
            total += len(current)
            ranked = rank(current, query, config)
            blocks = [format_apartment(a, query, config, live, True) for a in ranked]
            header = f"== {query['name']} ({len(current)}) =="
            sections.append(header + "\n\n" + "\n\n".join(blocks))
            html_sections.append((f"{query['name']} ({len(current)})",
                                  [format_apartment_html(a, query, config, live) for a in ranked]))

    if sections:
        print(f"Sending {info['log']} ({total} listing(s))")
        send_mail(f"{info['title']}: {total} lägenheter", "\n\n\n".join(sections),
                  recipients(config), html_email(info["title"], html_sections))
    else:
        print(f"{info['log'].capitalize()}: nothing to send")

    for query in queries:
        write_json(f"pending_{query['id']}.json", {})
    state = read_json("digest_state.json", {})
    state[info["state"]] = today
    write_json("digest_state.json", state)


def run_once():
    """Run all queries once. Returns True if everything succeeded.

    Runs one at a time (the loop and the admin page's "run now" share a
    lock) and records the outcome in STATUS.
    """
    with RUN_LOCK:
        STATUS.update(started=datetime.now(), finished=None, ok=None, error=None)
        try:
            ok = _run_once()
        except ConfigError as e:
            STATUS.update(ok=False, error=str(e))
            raise
        except Exception as e:
            STATUS.update(ok=False, error=f"{type(e).__name__}: {e}")
            raise
        STATUS.update(ok=ok, finished=datetime.now())
        if not ok:
            STATUS["error"] = "One or more queries failed; see the log."
        return ok


def _run_once():
    """Run every user's queries once (see run_once)."""
    print(f"{datetime.now():%Y-%m-%d %H:%M} Fetching apartment data...")
    public = fetch_apartments({})
    STATUS["listings"] = len(public)
    print(f"  {len(public)} listing(s)")
    try:
        update_known_places(public)
    except Exception:  # the list of places is only a help
        traceback.print_exc()
    users = all_users()
    ok = True
    for user in users:
        with as_user(user):
            status = user_status()
            status.update(queries={}, error=None)
            if user != MAIN_USER and not config_path().exists():
                continue  # no settings saved yet
            if len(users) > 1:
                print(f"[{user}]")
            try:
                ok = _run_user(public) and ok
            except ConfigError as e:
                ok = False
                status["error"] = str(e)
                print(f"  Error: {e}", file=sys.stderr)
            except Exception as e:
                ok = False
                status["error"] = f"{type(e).__name__}: {e}"
                traceback.print_exc()
    print("Done")
    return ok


def _run_user(public):
    """Run the current user's queries against the listings."""
    config = load_config()
    if not recipients(config):
        user_status()["error"] = "Ingen mottagare angiven (Inställningar → Mejlen skickas till)."
        print("  Skipped: no email recipients")
        return True
    resolve_destination(config)
    apartments = fetch_apartments(config, public)
    warn_unknown_places(config, apartments)

    ok = True
    instant_keys = set()
    # Instant queries first, so digest queries can skip what they sent.
    ordered = sorted(config["queries"], key=lambda q: q["notify"] != "instant")
    for query in ordered:
        try:
            process_query(query, apartments, config, instant_keys)
        except Exception:
            # One failing query (e.g. an SMTP error) must not stop the rest.
            ok = False
            print(f"  Query {query['id']} failed:", file=sys.stderr)
            traceback.print_exc()

    now = datetime.now()
    for kind in SUMMARIES:
        if any(q["notify"] == kind for q in config["queries"]) and digest_due(config, now, kind):
            try:
                send_digest(config, apartments, now, kind)
            except Exception:
                ok = False
                print(f"  {SUMMARIES[kind]['log'].capitalize()} failed:", file=sys.stderr)
                traceback.print_exc()

    save_travel_cache(config)
    return ok


def main():
    """Parse arguments and run once or in a loop."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--interval",
        type=float,
        default=float(os.environ.get("BF_NOTIFY_INTERVAL_MINUTES") or 0),
        help="keep running and check every N minutes (default: run once)",
    )
    args = parser.parse_args()

    if args.interval <= 0:
        try:
            sys.exit(0 if run_once() else 1)
        except ConfigError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    if os.environ.get("ADMIN_PASSWORD"):
        import admin  # pylint: disable=import-outside-toplevel
        # Pass this module: when started as a script it is __main__, and
        # "import run" in admin.py would load a second copy.
        admin.start(sys.modules[__name__])

    while True:
        try:
            run_once()
        except ConfigError as e:
            print(f"Error: {e}", file=sys.stderr)
        except Exception:
            traceback.print_exc()
        sys.stdout.flush()
        STATUS["next_run"] = datetime.now() + timedelta(minutes=args.interval)
        # The admin page can wake the loop to run at once.
        WAKE.wait(args.interval * 60)
        WAKE.clear()


if __name__ == "__main__":
    main()
