#!/usr/bin/env python3
"""
Fandango / AMC seat monitor.

Polls a seat-selection page and notifies you whenever a seat outside a set
of excluded rows (default: A, B, C) becomes available -- both a macOS
desktop notification and a phone push via ntfy.sh (if NTFY_TOPIC is
configured).

Supported URLs:

- Fandango seat-selection page (tickets.fandango.com/...seatselection...).
  The seat map is rendered client-side as SVG: each seat element gets
  id="<row><number>" (e.g. "D14") and an aria-label / class indicating its
  status (availableSeat, reservedSeat, selectedSeat, unavailableSeat).
- AMC seat page (amctheatres.com/showtimes/<id>/seats). Each seat is an
  <input type="checkbox" name="<row><number>"> whose aria-label reads e.g.
  "AMC Signature Recliner D14", prefixed with "Occupied" (and the input
  disabled) when taken; wheelchair spaces / companion seats say so in the
  label.
- AMC theatre showtimes page (amctheatres.com/movie-theatres/.../showtimes
  ?date=YYYY-MM-DD). Every showtime on the page matching --format (e.g.
  "Dolby Cinema") and --movie is discovered and its seat page checked.

This script drives a real browser (Playwright) to the page so the site's
own JS populates that DOM, then reads it back -- far more robust than
reverse-engineering the sites' authenticated APIs, which sit behind token
exchanges and bot detection (Cloudflare blocks headless Chromium on AMC).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

try:
    from dotenv import load_dotenv
except ImportError:  # optional: settings can come from real env vars (e.g. CI)
    def load_dotenv():
        pass

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
except ImportError:
    # Only needed for Fandango/AMC pages; movieseatfinder.com searches are
    # plain HTTP, so they run without Playwright installed (e.g. GitHub Actions).
    sync_playwright = None

    class PlaywrightTimeoutError(Exception):
        pass

load_dotenv()

ROW_RE = re.compile(r"^[A-Za-z]+")
AMC_SEATS_PATH_RE = re.compile(r"^/showtimes/(\d+)(?:/seats)?/?$")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def parse_row(seat_id: str) -> str:
    m = ROW_RE.match(seat_id)
    return m.group(0).upper() if m else seat_id.upper()


def seat_sort_key(seat_id: str):
    """Sort seats by row, then numerically by seat number (A2 before A10)."""
    m = re.match(r"^([A-Za-z]+)(\d*)", seat_id)
    return (m.group(1).upper(), int(m.group(2) or 0)) if m else (seat_id, 0)


def _normalize(text: str) -> str:
    """Lowercase and drop everything but letters/digits, for loose matching."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def detect_site(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.endswith("movieseatfinder.com"):
        return "msf"
    if "fandango.com" in host:
        return "fandango"
    if "amctheatres.com" in host:
        if parsed.path.startswith("/movies/"):
            raise ValueError(
                f"{url!r} is an AMC movie page, which only shows showtimes for the "
                "theatre saved in your own browser's cookies. Use the theatre's "
                "showtimes page instead (amctheatres.com/movie-theatres/<city>/"
                "<theatre>/showtimes?date=...) with --format / --movie."
            )
        if AMC_SEATS_PATH_RE.match(parsed.path):
            return "amc-seats"
        if parsed.path.rstrip("/").endswith("/showtimes"):
            return "amc-showtimes"
    raise ValueError(
        f"Don't know how to monitor {url!r}. Expected a Fandango seat-selection "
        "URL, an AMC seat URL (amctheatres.com/showtimes/<id>/seats), or an AMC "
        "theatre showtimes URL (amctheatres.com/movie-theatres/.../showtimes?date=...)."
    )


def fetch_fandango_seats(page, url: str, timeout_ms: int = 30000):
    """Load a Fandango seat map page and return ({seat_id: info}, note).

    `note` is None on a normal successful load, or a short human-readable
    explanation when no seats were found (e.g. Fandango hasn't published a
    seat map for this showtime yet -- this happens even via the site's own
    "get tickets" flow, well before any script-vs-browser difference, so
    it's treated as a normal transient state rather than an error).
    """
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    try:
        page.wait_for_selector(".seat-map__seat[id]", timeout=timeout_ms)
        raw_seats = page.eval_on_selector_all(
            ".seat-map__seat[id]",
            """els => els.map(e => ({
                id: e.id,
                className: e.getAttribute('class') || '',
                ariaLabel: e.getAttribute('aria-label') || ''
            }))""",
        )
    except PlaywrightTimeoutError:
        body_text = page.inner_text("body").lower()
        if "not found" in body_text:
            return {}, (
                "Fandango returned 'not found' loading the seat map -- "
                "this showtime's seat map isn't published yet "
                "(happens even through the site's normal ticket flow)."
            )
        return {}, "Timed out waiting for the seat map to render."

    result = {}
    for s in raw_seats:
        cls = s["className"].lower()
        label = s["ariaLabel"].lower()
        if "availableseat" in cls or "is available" in label:
            status = "available"
        elif "selectedseat" in cls or "your selected seat" in label:
            status = "selected"
        elif "reservedseat" in cls:
            status = "reserved"
        elif "unavailableseat" in cls or "is unavailable" in label:
            status = "unavailable"
        else:
            status = "other"
        # Fandango adds a "wheelchair" class to wheelchair spaces (not an
        # actual seat) and a "companion" class to the adjacent
        # accessibility-paired seat -- both are flagged so they can be
        # excluded from regular-seat alerts by default.
        is_accessible = "wheelchair" in cls or "companion" in cls
        result[s["id"]] = {"status": status, "accessible": is_accessible}
    return result, None


SOLD_OUT = "Sold out (no seat map) -- will alert if seats are released."


def _amc_cloudflare_note(page):
    """Explain a Cloudflare block/challenge page, or None if not on one."""
    title = page.title().lower()
    if "cloudflare" in title:
        return "Blocked by Cloudflare (is HEADLESS=false?)."
    if "just a moment" in title:
        return (
            "Cloudflare 'Just a moment...' challenge (usually from polling too "
            "often) -- will try again next cycle."
        )
    return None


def _wait_out_cloudflare(page, timeout_s: float = 30):
    """Give Cloudflare's 'Just a moment...' interstitial time to clear by itself.

    In a real (non-headless) browser the challenge usually resolves and
    redirects to the real page within a few seconds; bailing out right after
    domcontentloaded treats that as a block. Returns the block note if it's
    still showing after timeout_s, else None.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            note = _amc_cloudflare_note(page)
        except Exception:
            note = "navigating"  # title unavailable mid-redirect; keep waiting
        if not note:
            return None
        if time.monotonic() >= deadline:
            return _amc_cloudflare_note(page)
        page.wait_for_timeout(1000)


def fetch_amc_seats(page, url: str, timeout_ms: int = 30000):
    """Load an AMC seat page and return ({seat_id: info}, note).

    A sold-out showtime has no seat map at all (just "This showtime is sold
    out, please choose another."), so it comes back as ({}, SOLD_OUT); the
    map reappears as soon as a seat is released.
    """
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    note = _wait_out_cloudflare(page)
    if note:
        return {}, note
    selector = 'input[type="checkbox"][name][aria-label]'
    sold_out = page.get_by_text(re.compile(r"showtime is sold out", re.I))
    try:
        page.locator(selector).or_(sold_out).first.wait_for(state="attached", timeout=timeout_ms)
        if not page.locator(selector).count():
            return {}, SOLD_OUT
        raw_seats = page.eval_on_selector_all(
            selector,
            """els => els.map(e => ({
                id: e.name,
                disabled: e.disabled,
                ariaLabel: e.getAttribute('aria-label') || ''
            }))""",
        )
    except PlaywrightTimeoutError:
        return {}, _amc_cloudflare_note(page) or "Timed out waiting for the AMC seat map to render."

    result = {}
    for s in raw_seats:
        label = s["ariaLabel"].lower()
        # Only real seats are named like "D14"; skip any other checkbox.
        if not re.fullmatch(r"[A-Za-z]+\d+", s["id"]):
            continue
        if label.startswith("occupied") or s["disabled"]:
            status = "reserved"
        else:
            status = "available"
        is_accessible = "wheelchair" in label or "companion" in label
        result[s["id"]] = {"status": status, "accessible": is_accessible}
    return result, None


def find_amc_showtimes(page, url: str, fmt: str = None, movie: str = None, timeout_ms: int = 30000):
    """List showtimes on an AMC theatre showtimes page.

    Returns (showtimes, note), where each showtime is a dict with id, url,
    movie, format and time, filtered by `fmt` / `movie` (loose,
    case-insensitive substring match; `fmt` is matched against the format
    heading, e.g. "Dolby Cinema at AMC: COMPLETELY CAPTIVATING", and may
    list several formats separated by commas -- any of them matches).
    """
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    note = _wait_out_cloudflare(page)
    if note:
        return [], note
    try:
        page.wait_for_selector('ul[aria-label="Showtime Group Results"]', timeout=timeout_ms)
    except PlaywrightTimeoutError:
        return [], _amc_cloudflare_note(page) or (
            "No showtimes listed on this page (none scheduled for that date yet?)."
        )

    # Each movie is a <ul aria-label="<theatre>, <movie> Showtimes by
    # Features..."> holding one <li aria-label="<format> Showtimes"> per
    # format, whose <h3> carries the format name + tagline. Each showtime is
    # a <div role="group"> holding either a link to /showtimes/<id> or, when
    # sold out, a disabled <button> -- in which case the id is only on the
    # sibling <div id="<id>-details">.
    raw = page.eval_on_selector_all(
        'ul[aria-label*="Showtimes by"] > li[aria-label]',
        """lis => lis.flatMap(li => {
            const group = li.parentElement.getAttribute('aria-label') || '';
            const h3 = li.querySelector('h3');
            const heading = h3 ? h3.innerText : (li.getAttribute('aria-label') || '');
            const groups = li.querySelectorAll(
                'ul[aria-label="Showtime Group Results"] [role="group"]');
            return [...groups].map(g => {
                const a = g.querySelector('a[href^="/showtimes/"]');
                const details = g.querySelector('[id$="-details"]');
                const m = a && a.getAttribute('href').match(/\\/showtimes\\/(\\d+)/);
                const id = m ? m[1] : (details ? details.id.replace(/-details$/, '') : null);
                const t = g.querySelector('time');
                return {
                    id: id,
                    group: group,
                    format: heading.replace(/\\s+/g, ' ').trim(),
                    time: t ? t.innerText.replace(/\\s+/g, '') : '',
                    soldOut: !a,
                };
            }).filter(x => x.id && /^\\d+$/.test(x.id));
        })""",
    )

    formats = [_normalize(f) for f in (fmt or "").split(",") if _normalize(f)]
    showtimes = []
    for r in raw:
        m = re.match(r"^.*?, (.*) Showtimes by", r["group"])
        movie_name = m.group(1) if m else r["group"]
        if formats and not any(f in _normalize(r["format"]) for f in formats):
            continue
        if movie and _normalize(movie) not in _normalize(movie_name):
            continue
        showtime_id = r["id"]
        showtimes.append({
            "id": showtime_id,
            "url": urljoin(url, f"/showtimes/{showtime_id}/seats"),
            "movie": movie_name,
            "format": r["format"],
            "time": r["time"],
        })
    if not showtimes:
        return [], (
            f"No showtimes on this page match format={fmt!r} movie={movie!r}."
        )
    return showtimes, None


MSF_ACCESSIBLE_TYPES = {"wheelchair", "companion"}


def fetch_msf_targets(url: str, timeout_s: int = 180):
    """Run a movieseatfinder.com search and return (targets, note).

    The site's own JSON API (/api/search, same query string as the page URL)
    returns every matching showtime with its live Fandango seat map, over
    plain HTTP -- no browser or Cloudflare involved. Only showtimes that
    currently have seats matching the search come back at all.
    """
    parsed = urlparse(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    targets, page = [], 1
    while page <= 10:
        query["page"] = [str(page)]
        api_url = parsed._replace(path="/api/search", query=urlencode(query, doseq=True)).geturl()
        req = urllib.request.Request(api_url, headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.load(resp)
        for m in data.get("matches", []):
            seats = {
                seat["id"]: {
                    "status": "available" if seat.get("status") == "A" else "reserved",
                    "accessible": seat.get("type") in MSF_ACCESSIBLE_TYPES,
                }
                for seat in (m.get("seatMap") or {}).get("layout", {}).get("seats", [])
                if re.fullmatch(r"[A-Za-z]+\d+", seat.get("id", ""))
            }
            theatre = m["theatre"]["name"]
            targets.append({
                "key": f"msf:{theatre}|{m['date']}|{m['time']}|{m.get('format', '')}",
                "label": f"{theatre} {m['date']} {m.get('displayTime', m['time'])} ({m.get('format', '')})",
                "url": m.get("ticketUrl") or url,
                "seats": seats,
                "note": None if seats else "no seat map returned.",
            })
        if not data.get("hasNextPage"):
            break
        page += 1
    note = None
    if data.get("failedSeatMaps"):
        note = f"{data['failedSeatMaps']} of {data.get('checkedSeatMaps')} seat maps failed to load on movieseatfinder's side."
    return targets, note


def _showtimes_date_label(url: str) -> str:
    """'Fri Dec 18 ' for an AMC showtimes URL with ?date=2026-12-18, else ''."""
    date = parse_qs(urlparse(url).query).get("date", [""])[0]
    try:
        return datetime.strptime(date, "%Y-%m-%d").strftime("%a %b %-d ")
    except ValueError:
        return ""


def collect_targets(urls, cfg: dict, fmt: str = None, movie: str = None):
    """Fetch seat maps for everything `urls` refer to.

    movieseatfinder.com searches go over plain HTTP; everything else needs
    the browser. Returns (targets, notes, msf_ok), where msf_ok says every
    movieseatfinder search succeeded (so showtimes missing from it really
    have no matching seats right now).
    """
    targets, notes, msf_ok = [], [], True
    for url in [u for u in urls if detect_site(u) == "msf"]:
        try:
            found, note = fetch_msf_targets(url)
            targets.extend(found)
            if note:
                notes.append(f"movieseatfinder: {note}")
        except Exception as exc:
            msf_ok = False
            notes.append(f"movieseatfinder search failed: {exc}")
    browser_urls = [u for u in urls if detect_site(u) != "msf"]
    if browser_urls:
        more, more_notes = _collect_browser_targets(browser_urls, cfg, fmt, movie)
        targets.extend(more)
        notes.extend(more_notes)
    return targets, notes, msf_ok


def _collect_browser_targets(urls, cfg: dict, fmt: str = None, movie: str = None):
    """Fetch seat maps for browser-only `urls`, in one browser session.

    Returns (targets, notes): targets is a list of
    {"key", "label", "url", "seats", "note"}; notes explain URLs that
    yielded no showtimes at all.
    """
    if sync_playwright is None:
        raise RuntimeError(
            "Fandango/AMC pages need Playwright: pip install -r requirements.txt "
            "&& playwright install chromium"
        )
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=cfg["headless"])
        page_loads = 0

        def run_in_fresh_context(fn, *args):
            # Space page loads out (PAGE_DELAY_SECONDS) so polling several
            # showtimes doesn't look like a burst to bot detection.
            nonlocal page_loads
            if page_loads and cfg.get("page_delay", 0) > 0:
                time.sleep(cfg["page_delay"])
            page_loads += 1
            # AMC's Cloudflare blocks the *second* page load within a browser
            # context (even spaced out), but lets a fresh context (clean
            # cookies) through -- so every page load gets its own context.
            context = browser.new_context(user_agent=DEFAULT_USER_AGENT)
            try:
                return fn(context.new_page(), *args)
            finally:
                context.close()

        try:
            targets, notes = [], []
            for url in urls:
                site = detect_site(url)
                fetch = fetch_fandango_seats if site == "fandango" else fetch_amc_seats
                if site == "amc-showtimes":
                    showtimes, note = run_in_fresh_context(find_amc_showtimes, url, fmt, movie)
                    if not showtimes:
                        notes.append(f"{url}: {note}")
                        continue
                    date = _showtimes_date_label(url)
                    jobs = [
                        (
                            f"amc:{s['id']}",
                            # Drop the marketing tagline: "DOLBY CINEMA AT AMC : COMPLETELY CAPTIVATING"
                            f"{s['movie']} {date}{s['time']} ({s['format'].split(':')[0].strip()})",
                            s["url"],
                        )
                        for s in showtimes
                    ]
                elif site == "amc-seats":
                    showtime_id = AMC_SEATS_PATH_RE.match(urlparse(url).path).group(1)
                    seat_url = urljoin(url, f"/showtimes/{showtime_id}/seats")
                    jobs = [(f"amc:{showtime_id}", f"AMC showtime {showtime_id}", seat_url)]
                else:
                    jobs = [(url, "Fandango showtime", url)]

                for key, label, seat_url in jobs:
                    seats, note = run_in_fresh_context(fetch, seat_url)
                    if not seats and note != SOLD_OUT:
                        # Seat map loads are occasionally flaky (time out) even in
                        # non-headless mode -- one quick retry clears most of those.
                        seats, note = run_in_fresh_context(fetch, seat_url)
                    targets.append(
                        {"key": key, "label": label, "url": seat_url, "seats": seats, "note": note}
                    )
            return targets, notes
        finally:
            browser.close()


def load_state(path: Path) -> dict:
    state = json.loads(path.read_text()) if path.exists() else {}
    state.setdefault("notified", {})
    return state


def save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, indent=2))


def _osascript_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def send_desktop_notification(subject: str, body: str) -> None:
    """Pop a macOS Notification Center alert via osascript."""
    script = (
        f'display notification "{_osascript_escape(body)}" '
        f'with title "{_osascript_escape(subject)}" sound name "Glass"'
    )
    subprocess.run(["osascript", "-e", script], check=True)


def send_ntfy_push(subject: str, body: str, cfg: dict, priority: str = "high", tags: str = "movie_camera") -> None:
    """Push a phone notification via ntfy.sh (https://ntfy.sh/<topic>)."""
    topic = cfg.get("ntfy_topic")
    if not topic:
        return
    url = f"{cfg['ntfy_server'].rstrip('/')}/{topic}"
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        method="POST",
        headers={
            "Title": subject,
            "Priority": priority,
            "Tags": tags,
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def send_notification(subject: str, body: str, cfg: dict) -> None:
    if cfg.get("desktop_notify", True):
        try:
            send_desktop_notification(subject, body)
        except Exception as exc:
            print(f"Desktop notification failed: {exc}", file=sys.stderr)
    try:
        send_ntfy_push(subject, body, cfg)
    except Exception as exc:
        print(f"ntfy push failed: {exc}", file=sys.stderr)


def _record_and_heartbeat(state: dict, cfg: dict, problems: list, snapshot: list, new_count: int, dry_run: bool):
    """Tally this check and, every HEARTBEAT_MINUTES, push a status summary.

    The summary (low-priority ntfy push) is how you know the tracker is still
    alive: if it stops arriving, checks have stopped running. The first check
    with no heartbeat on record sends one right away.
    """
    minutes = cfg.get("heartbeat_minutes", 0)
    if minutes <= 0:
        return
    now = datetime.now(timezone.utc)
    hb = state.get("heartbeat")
    first = hb is None
    if first:
        hb = {"since": now.isoformat(), "checks": 0, "failed": 0, "alerts": 0}
    hb["checks"] += 1
    hb["failed"] += 1 if problems else 0
    hb["alerts"] += new_count
    hb["last_problem"] = problems[-1] if problems else hb.get("last_problem")
    state["heartbeat"] = hb

    since = datetime.fromisoformat(hb["since"])
    if not first and (now - since).total_seconds() < minutes * 60:
        return

    with_seats = [f"{label}: {n}" for label, n in snapshot if n]
    lines = [
        f"{hb['checks']} check(s) since {since.astimezone().strftime('%-I:%M %p')}, "
        f"{hb['failed']} with problems, {hb['alerts']} seat alert(s) sent.",
        f"Last check {datetime.now().strftime('%-I:%M %p')}: {len(snapshot)} showtime(s) with any free seat, "
        f"{len(with_seats)} with seats outside the excluded rows.",
    ]
    lines += with_seats
    if hb["failed"] and hb.get("last_problem"):
        lines.append(f"Last problem: {hb['last_problem']}")
    ok = not hb["failed"]
    subject = ("Seat tracker OK" if ok else "Seat tracker: problems") + (" (started)" if first else "")
    body = "\n".join(lines)
    print(f"Heartbeat -- {subject}\n{body}")
    if not dry_run:
        try:
            send_ntfy_push(subject, body, cfg, priority="low" if ok else "default",
                           tags="white_check_mark" if ok else "warning")
        except Exception as exc:
            print(f"Heartbeat push failed: {exc}", file=sys.stderr)
    state["heartbeat"] = {"since": now.isoformat(), "checks": 0, "failed": 0, "alerts": 0}


def check_once(
    urls,
    excluded_rows,
    state_path: Path,
    cfg: dict,
    fmt: str = None,
    movie: str = None,
    dry_run: bool = False,
    verbose: bool = False,
):
    stamp = datetime.now().isoformat(timespec="seconds")
    targets, notes, msf_ok = collect_targets(urls, cfg, fmt, movie)
    for note in notes:
        print(f"[{stamp}] {note}")

    excluded = {r.upper() for r in excluded_rows}
    state = load_state(state_path)
    if msf_ok and any(detect_site(u) == "msf" for u in urls):
        # movieseatfinder only returns showtimes that have matching seats, so
        # a showtime missing from a successful search has none: forget its
        # alerts so a seat opening there later alerts again.
        current = {t["key"] for t in targets}
        for key in [k for k in state["notified"] if k.startswith("msf:") and k not in current]:
            del state["notified"][key]
        if not any(t["key"].startswith("msf:") for t in targets):
            print(f"[{stamp}] movieseatfinder: no showtimes with matching seats right now.")
    problems = [n for n in notes if "search failed" in n]
    snapshot = []
    all_new = []

    for t in targets:
        seats = t["seats"]
        if t["note"] == SOLD_OUT:
            # Nothing to see until seats are released; forget earlier alerts
            # so any seat that frees up afterwards alerts again.
            state["notified"][t["key"]] = []
            print(f"[{stamp}] {t['label']}: {SOLD_OUT}")
            continue
        if not seats:
            reason = t["note"] or "no seat elements found (page layout may have changed)."
            print(f"[{stamp}] {t['label']}: {reason}")
            continue

        available = {
            sid: info
            for sid, info in seats.items()
            if info["status"] == "available"
            and parse_row(sid) not in excluded
            and not (info["accessible"] and cfg.get("exclude_accessible", True))
        }
        snapshot.append((t["label"], len(available)))

        if verbose:
            print(f"{t['label']}  {t['url']}")
            by_row = {}
            for sid, info in seats.items():
                tag = " [accessible]" if info["accessible"] else ""
                by_row.setdefault(parse_row(sid), []).append((sid, info["status"] + tag))
            for row in sorted(by_row):
                line = ", ".join(
                    f"{sid}:{status}"
                    for sid, status in sorted(by_row[row], key=lambda x: seat_sort_key(x[0]))
                )
                print(f"  Row {row}: {line}")

        notified = set(state["notified"].get(t["key"], []))
        now_available = set(available)
        new_seats = sorted(now_available - notified, key=seat_sort_key)
        # Drop seats that are no longer available so a future re-opening re-alerts.
        notified &= now_available

        if new_seats:
            subject = f"{len(new_seats)} new seat(s): {t['label']}"
            notify_body = f"Seats: {', '.join(new_seats)}\n{t['url']}"
            print(f"[{stamp}] {subject}")
            print(
                f"  New seats available outside rows {', '.join(sorted(excluded))} "
                f"(wheelchair/companion seats excluded): {', '.join(new_seats)}\n"
                f"  {t['url']}"
            )
            if not dry_run:
                send_notification(subject, notify_body, cfg)
            notified |= set(new_seats)
            all_new.extend(f"{t['label']}: {s}" for s in new_seats)
        else:
            print(
                f"[{stamp}] {t['label']}: no new seats. {len(available)} available "
                f"outside rows {','.join(sorted(excluded))} right now."
            )
        state["notified"][t["key"]] = sorted(notified, key=seat_sort_key)

    _record_and_heartbeat(state, cfg, problems, snapshot, len(all_new), dry_run)
    state["last_checked"] = datetime.now(timezone.utc).isoformat()
    save_state(state_path, state)
    return all_new


def load_config() -> dict:
    def env(name, default=None):
        return os.environ.get(name, default)

    return {
        "headless": env("HEADLESS", "true").lower() != "false",
        "exclude_accessible": env("EXCLUDE_ACCESSIBLE", "true").lower() != "false",
        "desktop_notify": env("DESKTOP_NOTIFY", "true").lower() != "false",
        "ntfy_topic": env("NTFY_TOPIC"),
        "ntfy_server": env("NTFY_SERVER", "https://ntfy.sh"),
        "page_delay": float(env("PAGE_DELAY_SECONDS", "60")),
        # Push a status summary every N minutes (0 = off).
        "heartbeat_minutes": float(env("HEARTBEAT_MINUTES", "0")),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--url",
        default=os.environ.get("SEAT_URL"),
        help="Fandango seat-selection URL, AMC seat URL, or AMC theatre "
        "showtimes URL; several can be given separated by spaces or commas "
        "(or set SEAT_URL env var)",
    )
    parser.add_argument(
        "--format",
        default=os.environ.get("SHOWTIME_FORMAT") or None,
        help="AMC showtimes page only: only check showtimes whose format "
        "matches this, e.g. 'Dolby Cinema' or 'IMAX 70MM'; separate several "
        "with commas (or set SHOWTIME_FORMAT)",
    )
    parser.add_argument(
        "--movie",
        default=os.environ.get("SHOWTIME_MOVIE") or None,
        help="AMC showtimes page only: only check showtimes for movies "
        "matching this title (or set SHOWTIME_MOVIE)",
    )
    parser.add_argument(
        "--rows",
        default=os.environ.get("EXCLUDED_ROWS", "A,B,C"),
        help="Comma-separated rows to ignore (default: A,B,C)",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("POLL_INTERVAL_SECONDS", "300")),
        help="Seconds between checks in loop mode (default: 300)",
    )
    parser.add_argument(
        "--page-delay",
        type=float,
        default=None,
        help="Seconds to wait between page loads within one check, e.g. "
        "between showtimes (default: 60, or PAGE_DELAY_SECONDS)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Check a single time and exit instead of looping",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be sent instead of popping a notification",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print the full seat grid on every check",
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("STATE_FILE", "state.json"),
        help="Where to persist which seats have already been notified",
    )
    args = parser.parse_args()
    # Write log lines immediately even when output is redirected to a file
    # (`>> monitor.log`), instead of Python's default block buffering.
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)

    urls = [u for u in re.split(r"[\s,]+", args.url or "") if u]
    if not urls:
        parser.error("--url is required (or set SEAT_URL in .env)")
    for u in urls:
        try:
            detect_site(u)
        except ValueError as exc:
            parser.error(str(exc))

    cfg = load_config()
    if args.page_delay is not None:
        cfg["page_delay"] = args.page_delay
    excluded_rows = [r.strip() for r in args.rows.split(",") if r.strip()]
    state_path = Path(args.state_file)

    def run():
        check_once(
            urls, excluded_rows, state_path, cfg,
            args.format, args.movie, args.dry_run, args.verbose,
        )

    if args.once:
        run()
        return

    print(
        f"Monitoring seats every {args.interval}s, alerting on any available "
        f"seat outside rows {','.join(excluded_rows)}. Ctrl+C to stop."
    )
    while True:
        try:
            run()
        except Exception as exc:  # keep the loop alive across transient errors
            print(f"Error during check: {exc}", file=sys.stderr)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
