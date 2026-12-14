# bf-notify

A simple Python watcher that checks
[Bostadsförmedlingen](https://bostad.stockholm.se) for new apartments
matching your criteria and emails you a daily summary.

The application can be run manually on a local machine, automatically
using GitHub Actions (once per day), or continuously in a Docker container.
It maintains state in flat JSON files, so you only get notified once per
listing.

## Table of Contents

1. [Features](#features)
2. [Prerequisites](#prerequisites)
3. [Installation](#installation)
4. [Configuration](#configuration)
5. [Usage](#usage)
6. [GitHub Actions](#github-actions)
7. [Docker](#docker)
8. [Custom Filters](#custom-filters)

## Features

- Fetches all listings from `https://bostad.stockholm.se/AllaAnnonser`.
- Supports multiple independent queries with different filter criteria.
- Filters by municipality, district, apartment type, size, room count, and rent.
- Include or exclude specific municipalities, districts, and apartment types.
- Includes grouped new-build listings, which only have rent/size ranges.
- Tracks seen listings per query in `seen_*.json` files (plus
  `pending_*.json`, `digest_state.json`, `destination.json` and
  `travel_cache.json`); a re-advertised
  apartment triggers a new notification.
- Queue-time filter: only listings you have a realistic chance of getting,
  from the queue-time history of similar apartments and the current top
  applicants on the listing page.
- Floor, balcony/elevator and distance filters; map and travel links.
- Area tiers to rank listings, and a weekly digest for broader queries.
- Sends separate email per query with matching apartments.
- Scheduled daily (08:00 UTC) with GitHub Actions, or every N minutes with
  `--interval` / Docker (optional).

## Prerequisites

- Python 3.8+
- An SMTP account that supports TLS (e.g. Gmail with App password)
- A GitHub account and a repository to host this code.

## Installation

1. Clone this repository:
   ```bash
   git clone https://github.com/sonofjon/bf-notify.git
   cd bf-notify
   ```
2. (Optional) Create and activate a virtual environment:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## Configuration

Export the required environment variables in your shell:

```bash
export SMTP_SERVER=smtp.example.com
export SMTP_PORT=587
export SMTP_USER=your_smtp_username
export SMTP_PASSWORD=your_smtp_password
export EMAIL_FROM=alerts@example.com
export EMAIL_TO=you@example.com
```

Optional variables:

- `SMTP_SECURITY`: `starttls` (default), `ssl` (implicit TLS, implied by
  port 465) or `none`.
- `BF_NOTIFY_CONFIG`: path to the config file (default: `config.json` next
  to `run.py`).
- `BF_NOTIFY_STATE_DIR`: directory for `seen_*.json` (default: the
  directory of `run.py`).
- `BF_NOTIFY_INTERVAL_MINUTES`: same as `--interval`.

## Usage

Run the apartment watcher:

```bash
python run.py
```

Or keep it running and check every hour:

```bash
python run.py --interval 60
```

On the first run for a query, existing matches are recorded without sending
an email, so you are only notified about listings that appear after that.
Set `"notify_existing_on_first_run": true` in `config.json` to get the
current matches too.

If sending an email fails, that query's listings are not marked as seen and
are retried on the next run; the other queries still run.

## GitHub Actions

To automate:

1. Fork or clone this repo into your own GitHub account.
2. In your fork, go to **Settings → Secrets and variables → Actions**.
3. Add new secrets for each of the six environment variables above.

The repo includes a workflow (`.github/workflows/daily.yml`) that:

1. Checks out your repo
2. Installs dependencies
3. Runs `python run.py`
4. Commits & pushes back any changes to `seen_*.json` files

To trigger it manually:

1. In your fork, go to **Actions → Daily apartment check**
2. Click **Run workflow**

The workflow runs automatically at 08:00 UTC every day.

Note that in a public repository, `config.json` and the `seen_*.json` files
are public too.

## Docker

```bash
cp .env.example .env     # fill in the SMTP settings
chmod 600 .env
docker compose up -d --build
docker compose logs -f
```

The container checks every 60 minutes (`BF_NOTIFY_INTERVAL_MINUTES`).
`config.json` is read from `./config` on the host (create it with
`mkdir -p config && cp config.json config/`); changes apply from the next
run. State is kept in `./state`.

### Emails

Emails are sent as HTML with a plain-text alternative. Each listing shows
address, area, facts, your chance in the queue (from last year's
allocations of similar apartments: good if your queue time beats the 75 %
mark, some if it beats the 25 % mark), travel time and links to the
listing and a map. With `PUBLIC_URL` set (and the admin page
running) the plain-text links are shortened to `PUBLIC_URL/l/<code>`;
codes are kept in `links.json` for 90 days after their last use.

### Internal exchange queue (internbyteskön)

Tenants of Stockholm's municipal housing companies can also watch the
internal exchange queue. Its listings are only in the feed when logged in,
so paste the `Cookie` header of a logged-in browser session on the admin
page (Inställningar → Internbyteskön) and tick the box. The login is
stored in `mina_sidor.json` in the state directory (mode 600, never shown
or logged), checked against `/minasidor/` before each run and renewed with
the cookies the site sends back. When it expires you get one email and
the public list is used until a new login is pasted. Settings:

```json
"internal_queue": {"enabled": true, "queue_start": "2025-03-16"}
```

`queue_start` here is your internal queue date; it is used for the chance
shown on internal listings (`Internko`, also usable as a type filter).

### Users

The admin page has users who log in with a username and password. The
main user (`ADMIN_USER`, default `admin`, password `ADMIN_PASSWORD`) is
an administrator and keeps `config.json` and the state directory, so a
single-user setup works as before. Administrators add, change and delete
other users under "Användare"; each user has their own settings, queries,
recipients, queue dates and Mina sidor login, stored in
`users/<name>/config.json` next to `config.json` and in
`users/<name>/` in the state directory. Passwords are stored as salted
scrypt hashes in `users.json` (mode 600). Every run checks all users;
users without any recipient are skipped. Only administrators see the log,
and `BF_QUEUE_START`/`EMAIL_TO` from the environment apply to the main
user only.

### Admin page

Set `ADMIN_PASSWORD` (at least 12 characters) in `.env` to start a small
admin page on port 8080 (`ADMIN_PORT`) in loop mode. It shows the status,
log and settings. Settings are a form (in Swedish) with checkboxes for
municipalities, districts (grouped by municipality, from the current feed)
and types, and fields for every limit; queries can be added and removed,
and a preview shows what each query matches right now. The raw
`config.json` can also be edited under "Avancerat". It can run the watcher
at once or send a test email.

Logging in sets a session cookie marked `Secure`, so put the page behind a
reverse proxy with HTTPS (or use it on `localhost`). Failed logins are
limited to 5 per IP per 5 minutes. Restarting the container logs everyone
out.

## Custom Filters

Define multiple queries in `config.json`. Each query runs independently with
its own tracking and sends a separate email.

### Example Configuration

```json
{
  "skip_incomplete": false,
  "queries": [
    {
      "id": 0,
      "name": "1-2 room apartments (with min size)",
      "include_municipalities": null,
      "exclude_municipalities": null,
      "include_districts": ["Södermalm", "Långholmen", "Reimersholme"],
      "exclude_districts": null,
      "include_types": null,
      "exclude_types": ["Ungdom", "Student", "Senior", "Korttid"],
      "size": {"min": 35, "max": null},
      "rooms": {"min": null, "max": 2},
      "rent": {"min": null, "max": null}
    },
    {
      "id": 1,
      "name": "3-room apartments (with max price)",
      "include_municipalities": null,
      "exclude_municipalities": null,
      "include_districts": ["Södermalm", "Långholmen", "Reimersholme"],
      "exclude_districts": null,
      "include_types": null,
      "exclude_types": ["Ungdom", "Student", "Senior", "Korttid"],
      "size": {"min": null, "max": null},
      "rooms": {"min": 3, "max": 3},
      "rent": {"min": null, "max": 12000}
    },
    {
      "id": 2,
      "name": "1-3 room apartments (short-term, with min size, max price)",
      "include_municipalities": null,
      "exclude_municipalities": null,
      "include_districts": ["Södermalm", "Långholmen", "Reimersholme"],
      "exclude_districts": null,
      "include_types": ["Korttid"],
      "exclude_types": null,
      "size": {"min": 35, "max": null},
      "rooms": {"min": null, "max": 3},
      "rent": {"min": null, "max": 15000}
    }
  ]
}
```

### Configuration Fields

**Global Settings**

**`skip_incomplete`**
- Whether to skip apartments with missing data (size, rent, etc.)
- Set to `false` to include apartments even if they have missing fields
- Grouped new-build listings have no exact size/rent, only a range
  (lowest/highest); the range is used for filtering and is not counted as
  missing. A range matches if it overlaps your limits.

**`email_to`**
- List of recipients, e.g. `["you@example.com", "partner@example.com"]`
- Overrides the `EMAIL_TO` environment variable (which may also hold
  several comma-separated addresses); editable on the admin page

**`notify_existing_on_first_run`**
- Default `false`: the first run only records current matches
- Set to `true` to be emailed all current matches on the first run

**Per-Query Settings**

**`id`**
- Unique identifier for the query (also used in the `seen_<id>.json` name)

**`name`**
- Human-readable query name

**`include_municipalities`**
- List of municipalities to include in results
- Example: `["Stockholm", "Solna"]`

**`exclude_municipalities`**
- List of municipalities to exclude from results
- Example: `["Järfälla", "Botkyrka"]`

**`include_districts`**
- List of districts to include in results
- Example: `["Södermalm", "Långholmen"]`
- A municipality name here stands for all of its districts, e.g.
  `["Södermalm", "Solna"]` is Södermalm plus all of Solna (this is what
  "Hela …" on the admin page saves)

**`exclude_districts`**
- List of districts to exclude from results
- Example: `["Farsta", "Skärholmen"]`

**`include_types`**
- List of apartment types to include in results
- Example: `["Vanlig", "Korttid"]`

**`exclude_types`**
- List of apartment types to exclude from results
- Example: `["Ungdom", "Student", "Senior", "BostadSnabbt"]`

**`size`**
- Square meter limits
- Example: `{"min": 35, "max": null}`

**`rooms`**
- Room count limits
- Example: `{"min": 3, "max": 3}`

**`rent`**
- Monthly rent limits in SEK
- Example: `{"min": null, "max": 15000}`

**Apartment types**

Types are flags on each listing and are **not** mutually exclusive: a
listing can have several (e.g. both `Vanlig` and `BostadSnabbt`) or none of
the common ones (e.g. only `Hyresradhus`). `include_types` matches if any
listed flag is set; `exclude_types` drops the listing if any listed flag is
set. Unknown type names are rejected.

- `Vanlig` - Regular apartments (most common)
- `Student`, `Studentlagenhet`, `Studentkorridor` - Student housing
- `Ungdom`, `KompisUngdom` - Youth housing
- `Senior` - Senior housing
- `Korttid` - Short-term rentals
- `BostadSnabbt`, `Bostadssnabben` - Fast housing program
- `Hyresradhus` - Rental terraced houses
- `Kollektivbostad` - Co-housing
- `Familjelagenhet` - Family apartments
- `Nyproduktion` - New builds
- `Balkong`, `Hiss` - Has balcony / elevator

### Queue time

Set your queue start date (the date your queue time counts from) globally:

```json
"queue_start": "2016-05-01"
```

or in the `BF_QUEUE_START` environment variable / GitHub secret, which
wins and keeps the date out of a public repository. Then, per query:

**`queue_history`**
- Each listing includes the queue-time distribution of similar apartments
  in the area during the last twelve months: 25 % went to someone with a
  queue time shorter than Q1 years, 75 % shorter than Q3 years (the listing
  page states the Q1 figure as "25 procent av dem hade en kötid kortare än
  X år"; Q3 being the 75 % mark is assumed from the name).
- `"q1"`: only listings where your queue time is at least Q1 (some chance).
- `"q3"`: only listings where it is at least Q3 (good chance).
- `null`: no filter. Listings without statistics always pass.

**`queue_top`**
- The listing page shows the queue dates of the (up to three) applicants
  with the longest queue time right now. `3` means: only notify if you
  would currently be among the top 3. Early in the advertising period
  there may be no applicants yet, so you will be number 1.
- Needs one page request per new matching listing, so it is only checked
  when a listing is new; a listing that fails it is not checked again.
  Pages that cannot be read pass. Grouped new-build listings do not show
  queue dates.

When `queue_start` is set, emails also show your queue time against the
history, and (for up to 40 listings per email) where you would be in the
queue right now.

### Floor, balcony, elevator and distance

**`floor`**
- Floor limits, e.g. `{"min": 1, "max": null}` to skip the ground floor.

**`require`**
- Flags that must all be set, e.g. `["Balkong", "Hiss"]`. Any type name
  listed below can be used.

**`destination`** (global), **`max_distance_km`** and
**`max_travel_minutes`** (per query)

```json
"destination": {"name": "Jobbet", "address": "Sveavägen 44, Stockholm",
                "arrive_by": "08:30"}
```

- Every listing in the email gets a map link and a public-transport
  directions link to the destination (Google Maps shows the travel time),
  plus the straight-line distance.
- `max_distance_km` drops listings farther away than this, as the crow
  flies.
- `max_travel_minutes` drops listings with a longer public-transport trip
  (door to door, walking included) arriving by `arrive_by` (default 08:30)
  on the next weekday. Travel times come from SL's journey planner
  (`journeyplanner.integration.sl.se`, no API key needed), are only looked
  up for new matching listings, and are cached per position for 60 days in
  `travel_cache.json`. Listings without a trip pass. Emails show the travel
  time for up to 40 listings.
- The address is looked up once with OpenStreetMap and cached in
  `destination.json`. You can give `lat` and `lon` instead.

### Ranking and weekly digest

**`area_tiers`**
- Lists of district or municipality names, best first, e.g.
  `[["Södermalm", "Kungsholmen"], ["Solna"]]`. Listings are sorted by tier,
  then by how much your queue time exceeds Q1, then by rent. Unlisted areas
  come last; nothing is excluded. Each listing is labelled with its tier.

**`notify`**
- `"instant"` (default): email as soon as new listings are found.
- `"daily"`: collect new listings and send them in one email a day, at
  the first check after `daily.hour` (default `{"hour": 18}`).
- `"digest"` (or `"weekly"`): collect new listings and send them in one
  weekly email, on `digest.weekday` after `digest.hour`.
  Listings that an instant query already notified about in the same run
  are left out, and listings that are no longer advertised or past their
  last day are dropped when the digest is sent.

**`digest`** (global)
- When to send the weekly digest, default
  `{"weekday": "sunday", "hour": 17}` (local time of the machine). It is
  sent on the first run at or after that hour; with GitHub Actions' daily
  08:00 UTC run, pick an hour before that.

A typical setup is one strict instant query (areas you want, a chance in
the queue) and one broad digest query.

### Important Notes

- Use `null` (or leave the field out) to disable any filter or limit
- Municipality and district names are matched case-insensitively; names not
  found in any current listing are reported as a warning (typo?)
- Each query ID must be unique
- For municipalities, districts, and types: only one of the include or exclude variants can be non-null in each query
- To add a new query, use the next available `id` number
