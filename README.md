# Fandango / AMC Seat Monitor

Watches a Fandango or AMC showtime's seat map and notifies you the moment
a seat opens up outside a set of excluded rows (default: rows A-C) -- a
macOS desktop notification, and a real phone push via
[ntfy.sh](https://ntfy.sh) if you set it up (see below).

## How it works

Fandango's seat picker is a single-page app: the actual seat availability
comes from an authenticated JSON API gated behind a CSRF/access-token
exchange plus bot detection. Rather than fight that, this script drives a
real Chromium browser to the actual seat-selection page you'd open in a
mobile browser, waits for the site's own JavaScript to render the seat map,
then reads the rendered seats back out of the DOM:

- Each seat is an SVG element with `id="<row><number>"` (e.g. `D14`).
- Its CSS class / `aria-label` says whether it's `availableSeat`,
  `reservedSeat`, `selectedSeat`, or `unavailableSeat`.

The script polls on an interval, diffs the currently-available seats
against what it already notified you about (tracked in `state.json`), and
only sends a notification when a *new* seat outside the excluded rows
shows up (if that seat later gets booked and reopens again, you'll get
alerted again). Wheelchair spaces and their adjacent companion seats are
excluded from alerts by default (`EXCLUDE_ACCESSIBLE=true`).

## AMC

AMC works the same way (real browser, read the rendered DOM), with three
kinds of `SEAT_URL` supported:

- **AMC seat page** -- `https://www.amctheatres.com/showtimes/<id>/seats`
  (a single showtime). Each seat is an `<input type="checkbox" name="D14">`
  whose `aria-label` starts with "Occupied" when it's taken and names
  wheelchair spaces / companion seats.
- **AMC theatre showtimes page** -- e.g.
  `https://www.amctheatres.com/movie-theatres/new-york-city/amc-lincoln-square-13/showtimes?date=2026-12-18`.
  Every showtime on it matching `SHOWTIME_FORMAT` (e.g. `Dolby Cinema`,
  `IMAX 70MM`, `Laser at AMC`) and `SHOWTIME_MOVIE` is discovered and its
  seat page checked, so you get one alert per showtime that opens up.
  Matching is loose (case/punctuation-insensitive substring), so
  `Dolby Cinema at AMC: COMPLETELY CAPTIVATING` works too. List several
  formats separated by commas (`Dolby Cinema, IMAX 70MM`) to check all of
  them.
- AMC *movie* pages (`amctheatres.com/movies/<movie>/showtimes`) are **not**
  supported: they only show showtimes for the theatre saved in your own
  browser's cookies. Use the theatre's showtimes page plus `--format` /
  `--movie` instead.
- **Fandango seat-selection URL** -- as before.

AMC sits behind Cloudflare, which blocks headless Chromium outright and
also blocks a *second* page load within the same browser session. The
script therefore loads every page (showtimes list + each seat map) in a
fresh browser context; keep `HEADLESS=false`. Page loads within a check are also
spaced out by `PAGE_DELAY_SECONDS` (default 60), so a check of 6 showtimes
takes ~6 minutes, and the next check starts `POLL_INTERVAL_SECONDS` after
that one finishes.

## movieseatfinder.com searches (no browser)

`SEAT_URL` can also be a [movieseatfinder.com](https://movieseatfinder.com)
search URL -- set up the search (movie, format, dates, zip, excluded
theatres...) on the site and paste the page's URL. The script calls the
site's own JSON API (`/api/search`, same query string) over plain HTTP; it
returns every matching showtime with its live Fandango seat map, so no
browser, Playwright or Cloudflare is involved. Only showtimes that currently
have seats matching the search come back; the usual `EXCLUDED_ROWS` /
`EXCLUDE_ACCESSIBLE` filtering is applied on top. List several searches
separated by spaces.

## Running on GitHub Actions (computer off)

[.github/workflows/seat-tracker.yml](.github/workflows/seat-tracker.yml)
checks the searches. It's started every 5 minutes by a free outside timer
([cron-job.org](https://cron-job.org)) through the GitHub API, and each run
waits a random 0-5 minutes first, so checks land 5-10 minutes apart. (GitHub's
own `schedule:` trigger is unreliable -- here it never started at all -- so
it isn't used.) Only movieseatfinder URLs work there (AMC/Fandango pages
need a visible browser). Alerts go to your phone via ntfy; already-alerted
seats are remembered between runs in the Actions cache.

Setup, in the repo's **Settings > Secrets and variables > Actions**:

- Secret `SEAT_URL` -- the movieseatfinder search URL(s), space-separated.
- Secret `NTFY_TOPIC` -- your ntfy topic.
- Optional variable `EXCLUDED_ROWS` (default `A,B,C`; set to `-` to exclude none).
- Optional variable `HEARTBEAT_MINUTES` (default `60`; `0` = off).

**Is it working?** Every hour (`HEARTBEAT_MINUTES`) a low-priority "Seat
tracker OK" push arrives on the same ntfy topic: how many checks ran since
the last one, how many had problems, alerts sent, and what's currently open.
It says "Seat tracker: problems" (normal priority) if a search failed. If the
hourly push stops arriving, runs have stopped -- check the Actions tab.
GitHub also emails you when a run fails. Locally, set `HEARTBEAT_MINUTES` in
`.env` to get the same summary.

Then **Actions > Seat tracker > Run workflow** to test.

The timer: create a fine-grained GitHub token (Settings > Developer settings >
Fine-grained tokens) with access to only this repository and the
**Actions: Read and write** permission. Then a cron-job.org job, every 5
minutes, that sends:

```
POST https://api.github.com/repos/<owner>/<repo>/actions/workflows/seat-tracker.yml/dispatches
Authorization: Bearer <token>
Accept: application/vnd.github+json
X-GitHub-Api-Version: 2022-11-28
Content-Type: application/json

{"ref": "main", "inputs": {"random_delay": "true"}}
```

GitHub answers `204 No Content` when it worked. To pause tracking, disable
the cron-job.org job.

Keep the repo public (unlimited free Actions minutes; a private repo's 2,000 free minutes a
month run out in about 10 days at this rate) -- the searches and topic stay in
secrets, but run logs are public and list theatres and showtimes checked.
To stop, disable the cron-job.org job (or the workflow in the Actions tab).

## Setup

```bash
cd Fandango-Parser
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
cp .env.example .env
```

Edit `.env`:
- `SEAT_URL` — the Fandango seat-selection URL, AMC seat URL, or AMC
  theatre showtimes URL to monitor (see [AMC](#amc)). List several,
  separated by commas or spaces, to watch e.g. multiple dates at once.
- `SHOWTIME_FORMAT` / `SHOWTIME_MOVIE` — for an AMC showtimes URL, which
  showtimes to check (blank = all). Also available as `--format` / `--movie`.
- `EXCLUDED_ROWS` — rows to ignore, default `A,B,C`.
- `EXCLUDE_ACCESSIBLE` — skip wheelchair/companion seats, default `true`.
- `DESKTOP_NOTIFY` — macOS Notification Center alert, default `true`, no
  setup needed.
- `NTFY_TOPIC` — set this to get a **real phone push notification** via
  [ntfy.sh](https://ntfy.sh), free with no account:
  1. Pick a hard-to-guess topic name (anyone who knows it can read/post to
     it -- avoid something obvious like `my-fandango-seats`).
  2. Install the **ntfy** app (iOS App Store / Google Play), open it, tap
     "+", and subscribe to that same topic name.
  3. Put the topic name in `NTFY_TOPIC` in `.env`.
  Leave it blank to skip phone push and only get the desktop notification.

## Usage

Single check (good for testing your config):

```bash
python3 seat_monitor.py --once --verbose --dry-run
```

One-off check of every Dolby Cinema showtime at an AMC on a date, with no
rows excluded:

```bash
python3 seat_monitor.py --once --dry-run --verbose --rows "" \
  --url "https://www.amctheatres.com/movie-theatres/new-york-city/amc-lincoln-square-13/showtimes?date=2026-12-18" \
  --format "Dolby Cinema"
```

Drop `--dry-run` once you're happy with the output to actually pop notifications,
and drop `--verbose` for quieter logs.

Run continuously, checking every 5 minutes (or whatever `POLL_INTERVAL_SECONDS`
is set to):

```bash
python3 seat_monitor.py
```

Leave it running in a terminal, `tmux`/`screen` session, or as a background
process. Ctrl+C to stop.

## Notes / caveats

- **`HEADLESS` must stay `false`.** Fandango's bot detection silently
  serves a broken/empty seat map to headless browsers -- no CAPTCHA, no
  visible error, it just quietly 404s the seat-map request while a real
  browser window gets correct data. This means the script needs a real
  (visible) Chromium window to pop up on every check -- expect a browser
  window to briefly appear and close each poll cycle.
- Since a browser window pops up on every check, running this unattended
  works best if you're okay with occasional window flashes, or you run it
  in its own Space/display you're not actively using.
- Even non-headless, the seat map load is occasionally flaky (a timeout
  with no data). The script retries once automatically before giving up
  for that cycle.
- Be a considerate poller: the default 5-minute interval is deliberately
  not aggressive. Hammering the page faster increases the chance of
  getting rate-limited or bot-blocked, and isn't necessary for a single
  showtime.
- `state.json` is created next to the script and tracks which seats you've
  already been alerted about (per showtime), so you don't get spammed on
  every poll.
