#!/usr/bin/env python3
"""BPL Room Finder: which Brooklyn Public Library rooms are free at a given time?

Run:  python3 bpl_rooms.py      (Python 3.9+, nothing to install)

Runs only on this computer. Your barcode and PIN go straight to
rooms.bklynlibrary.org to sign in, and are never saved or logged.
It only reads availability; it never makes or changes a booking.
"""
import http.cookiejar
import json
import re
import secrets
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

SITE = "https://rooms.bklynlibrary.org"
NY = ZoneInfo("America/New_York")
PORT = 8765
WORKERS = 4          # be gentle with the library's server
LAYOUT_TTL = 600     # seconds to reuse a day's rooms and open hours
BOOKINGS_TTL = 60    # seconds to reuse a day's bookings
MAX_DAYS = 7         # the most days in one flexible search; BPL shows a week per page
SIGNED_OUT = "Your session ended. Please sign in again."


class ApiError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward a PIN or session cookie to a different address."""
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def fetch(path, params=None, form=None, cookie=None, opener=None):
    """Return (status, text). A redirect comes back as its 3xx status, not followed."""
    url = SITE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    headers = {"User-Agent": "bpl-room-finder/1.0 (personal use)"}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(
        url, data=None if form is None else urllib.parse.urlencode(form).encode(), headers=headers)
    try:
        with (opener or OPENER).open(req, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        e.close()
        if 300 <= e.code < 400:
            return e.code, ""
        if e.code in (403, 429):
            raise ApiError(f"BPL's website turned this app away (HTTP {e.code}). Wait a few minutes and try again.")
        raise ApiError(f"BPL's room system returned an error (HTTP {e.code}).")
    except (urllib.error.URLError, OSError) as e:
        if isinstance(getattr(e, "reason", e), ssl.SSLCertVerificationError):
            raise ApiError("Python can't verify secure connections yet. On a Mac, open "
                           "Applications > Python and run 'Install Certificates.command'.")
        raise ApiError("Couldn't reach BPL's room system. Check your connection and try again.")


class SchedulePage(HTMLParser):
    """Pulls the branch list, rooms, time slots and bookings form out of schedule.php."""
    def __init__(self, text):
        super().__init__()
        self.schedules = {}   # schedule id -> branch name
        self.rooms = {}       # room id -> name
        self.slots = {}       # room id -> [(start, end, kind)], times in epoch seconds
        self.form = []        # fields the page sends when it asks for bookings
        self.current = None   # id of the schedule this page shows
        self._select = self._form = False
        self._text = None     # (dict, key) receiving text
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "select":
            self._select = a.get("id") == "schedules"
        elif tag == "option" and self._select and a.get("value"):
            self._text = (self.schedules, a["value"])
        elif tag == "form":
            self._form = a.get("id") == "fetchReservationsForm"
        elif tag == "input":
            if self._form and a.get("name"):
                self.form.append((a["name"], a.get("value") or ""))
            if a.get("id") == "scheduleId":
                self.current = a.get("value")
        elif tag in ("a", "span") and "resourceNameSelector" in classes and a.get("resourceid"):
            self._text = (self.rooms, a["resourceid"])
        elif tag == "td" and a.get("data-min") and a.get("data-max") and a.get("data-resourceid"):
            kind = ("free" if "reservable" in classes else
                    "past" if "pasttime" in classes else "closed")
            self.slots.setdefault(a["data-resourceid"], []).append(
                (int(a["data-min"]), int(a["data-max"]), kind))

    def handle_data(self, data):
        if self._text and data.strip():
            target, key = self._text
            target[key] = " ".join(data.split())

    def handle_endtag(self, tag):
        if tag in ("option", "a", "span"):
            self._text = None
        elif tag == "select":
            self._select = False
        elif tag == "form":
            self._form = False


def classify(slots, bookings, at, minutes):
    """Return (status, until) for one room at one moment. Times are epoch seconds.

    slots     [(start, end, "free" | "past" | "closed")], the room's opening pattern
    bookings  [(start, end, is_reservation)]; False means blocked by the library

    free    bookable from `at` for at least `minutes`; until = when that ends
    short   free at `at`, but not for long enough
    booked  someone has it;  until = when that booking ends
    closed  outside bookable hours, or blocked by the library
    past    that time has gone by
    unknown BPL returned nothing covering that moment
    """
    now = [s for s in slots if s[0] <= at < s[1]]
    if not now:
        return "unknown", None
    # If anything overlapping says "not free", believe it.
    taken = [b for b in bookings if b[0] <= at < b[1]]
    if any(not b[2] for b in taken):
        return "closed", None
    if taken:
        return "booked", max(b[1] for b in taken)
    if any(s[2] == "closed" for s in now):
        return "closed", None
    if any(s[2] == "past" for s in now):
        return "past", None
    until = max(s[1] for s in now)
    for start, end, kind in sorted(slots):
        if kind == "free" and start <= until < end:
            until = end
    blockers = [s[0] for s in slots if s[2] != "free" and s[0] > at] + [b[0] for b in bookings if b[0] > at]
    until = min([until] + blockers)
    return ("free" if until >= at + minutes * 60 else "short"), until


def find_openings(slots, bookings, start, end, minutes):
    """Stretches of at least `minutes` that can be booked between start and end.

    Works in whole BPL time slots, because a booking has to start and end on one.
    """
    runs = []
    for s, e, kind in sorted(set(slots)):
        if kind != "free" or s < start or e > end or any(b[0] < e and b[1] > s for b in bookings):
            continue
        if any(x[2] != "free" and x[0] < e and x[1] > s for x in slots):
            continue
        if runs and s <= runs[-1][1]:
            runs[-1][1] = max(runs[-1][1], e)
        else:
            runs.append([s, e])
    return [(s, e) for s, e in runs if e - s >= minutes * 60]


def booking_times(slots, start, end, minutes):
    """The (begin, finish) to fill in on BPL's form for a stay of `minutes` from `start`.

    Both must fall on slot edges, so a stay that ends mid-slot is rounded up.
    """
    free = [s for s in slots if s[2] == "free"]
    begin = max((s[0] for s in free if s[0] <= start), default=start)
    ends = [s[1] for s in free if start < s[1] <= end]
    return begin, min((e for e in ends if e >= start + minutes * 60), default=max(ends, default=end))


def iso(epoch):
    return datetime.fromtimestamp(epoch, NY).isoformat()


class Library:
    def __init__(self):
        self.lock = threading.Lock()
        self.auth = None      # the Cookie header for this session
        self.cache = {}
        self.details = {}     # room id -> capacity and time limits, kept until the app stops

    def login(self, username, password):
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPCookieProcessor(jar))
        fetch("/index.php", opener=opener)
        # The website answers a good sign-in with a redirect, a bad one with the form again.
        status, _ = fetch("/index.php", opener=opener, form={
            "email": username, "password": password, "captcha": "", "login": "submit", "resume": ""})
        if status == 200:
            raise ApiError("BPL didn't accept that barcode and PIN.", 401)
        # Cookies are fixed here on purpose. The site sets another one for every schedule
        # viewed, and after about 40 its server rejects the request as too large.
        cookie = "; ".join(f"{c.name}={c.value}" for c in jar if not c.name.startswith("resource_filter"))
        status, text = fetch("/schedule.php", cookie=cookie)
        if status != 200:
            raise ApiError("BPL didn't accept that barcode and PIN.", 401)
        if not SchedulePage(text).schedules:
            raise ApiError("BPL let you sign in but didn't show any schedules.")
        with self.lock:
            self.cache = {}
            self.auth = cookie

    def logout(self):
        with self.lock:
            auth, self.auth, self.cache = self.auth, None, {}
        if auth:
            try:
                fetch("/logout.php", cookie=auth)
            except ApiError:
                pass

    def get(self, path, params=None, form=None):
        with self.lock:
            auth = self.auth
        if not auth:
            raise ApiError("Please sign in.", 401)
        status, text = fetch(path, params, form, auth)
        if status != 200:     # signed-out visitors are redirected to the login page
            with self.lock:
                if self.auth is auth:
                    self.auth, self.cache = None, {}
            raise ApiError(SIGNED_OUT, 401)
        return text

    def cached(self, key, ttl, load):
        with self.lock:
            hit, auth = self.cache.get(key), self.auth
        if hit and hit[0] > time.time():
            return hit[1]
        value = load()
        with self.lock:
            if self.auth is auth:
                self.cache = {k: v for k, v in self.cache.items() if v[0] > time.time()}
                self.cache[key] = (time.time() + ttl, value)
        return value

    def schedules(self):
        return self.cached("schedules", LAYOUT_TTL,
                           lambda: SchedulePage(self.get("/schedule.php")).schedules)

    def layout(self, sid, days):
        """One branch's rooms and open hours for up to a week. Bookings are NOT in here."""
        def load():
            page = SchedulePage(self.get("/schedule.php", {"sid": sid, "sd": days[0], "sds": ",".join(days)}))
            if page.current != sid or not page.slots:
                raise ApiError("BPL sent a schedule page this app doesn't understand.")
            return page
        return self.cached(("layout", sid, days), LAYOUT_TTL, load)

    def bookings(self, days, form):
        """Every branch's bookings for those days: {room id: [(start, end, is_reservation)]}."""
        def load():
            fields = [(k, v) for k, v in form if k != "scheduleId"] + [("scheduleId", "-1")]  # -1 = all
            text = self.get("/schedule.php", {"dr": "reservations"}, fields)
            try:
                rows = json.loads(text)
            except ValueError:
                rows = None
            if not isinstance(rows, list):
                raise ApiError("BPL didn't share its bookings, so there's no way to tell what's free. Try again.")
            found = {}
            for r in rows:    # keep times only; the reply can also name who booked
                found.setdefault(str(r["ResourceId"]), []).append(
                    (int(r["StartDate"]), int(r["EndDate"]), bool(r["IsReservation"])))
            return found
        return self.cached(("bookings", days), BOOKINGS_TTL, load)

    def gather(self, days, only):
        """Load schedules and bookings for those days: (names, pages, bookings, failed)."""
        names = self.schedules()
        if only is not None:
            names = {sid: name for sid, name in names.items() if sid in only}
            if not names:
                raise ApiError("Star at least one branch first, or turn off favorites only.", 400)

        def load(sid):
            try:
                return sid, self.layout(sid, days)
            except ApiError as e:
                if e.status == 401:
                    raise
                return sid, None

        with ThreadPoolExecutor(WORKERS) as pool:
            loaded = list(pool.map(load, names))
        pages = {sid: page for sid, page in loaded if page}
        failed = [names[sid] for sid, page in loaded if not page]
        if not pages:
            raise ApiError("BPL let you sign in but wouldn't share any schedules. Try again in a few minutes.")
        return names, pages, self.bookings(days, next(iter(pages.values())).form), failed

    def room(self, rid, page, sid, names, day):
        # Only room facts leave this class, never who booked what.
        return {"id": rid, "name": page.rooms.get(rid) or "Room", "branch": names[sid], "sid": sid,
                "url": self.link(sid, day), **self.details.get(rid, {"capacity": None, "limit": ""})}

    @staticmethod
    def link(sid, day):
        return f"{SITE}/schedule.php?" + urllib.parse.urlencode({"sid": sid, "sd": day})

    @staticmethod
    def book(sid, rid, times):
        """BPL's new-reservation form with room, day and times filled in. Opening it books nothing."""
        begin, finish = (datetime.fromtimestamp(t, NY).strftime("%Y-%m-%d %H:%M:%S") for t in times)
        return f"{SITE}/reservation.php?" + urllib.parse.urlencode(
            {"rid": rid, "sid": sid, "rd": begin[:10], "sd": begin, "ed": finish}, quote_via=urllib.parse.quote)

    def search(self, at, minutes, only=None):
        """`only` limits the search to those schedule ids; None checks every branch."""
        day, moment = at.strftime("%Y-%m-%d"), int(at.timestamp())
        names, pages, booked, failed = self.gather((day,), only)
        out = []
        for sid, page in pages.items():
            for rid, slots in page.slots.items():
                status, until = classify(slots, booked.get(rid, []), moment, minutes)
                if status == "free" and at < datetime.now(NY):
                    status, until = "past", None
                out.append({**self.room(rid, page, sid, names, day),
                            "status": status, "until": until and iso(until),
                            "book": self.book(sid, rid, booking_times(slots, moment, until, minutes))
                                    if status == "free" else None})
        return {"at": at.isoformat(), "rooms": out, "failed": failed}

    def flexible(self, windows, minutes, only=None):
        """Every opening of at least `minutes` inside any of the windows, one (start, end) per day."""
        days = tuple(start.strftime("%Y-%m-%d") for start, _ in windows)
        names, pages, booked, failed = self.gather(days, only)
        now, out = int(time.time()), []
        for sid, page in pages.items():
            gaps = False
            for rid, slots in page.slots.items():
                openings = []
                for day, (start, end) in zip(days, windows):
                    a, z = int(start.timestamp()), int(end.timestamp())
                    if not any(s[0] < z and s[1] > a for s in slots):
                        gaps = True     # BPL sent nothing for this day
                        continue
                    found = find_openings(slots, booked.get(rid, []), max(a, now), z, minutes)
                    if found:
                        openings.append({"day": iso(a), "url": self.link(sid, day),
                                         "times": [
                                             [iso(s), iso(e), self.book(sid, rid, booking_times(slots, s, e, minutes))]
                                             for s, e in found]})
                out.append({**self.room(rid, page, sid, names, days[0]),
                            "status": "free" if openings else "none", "openings": openings})
            if gaps:
                failed.append(names[sid] + " (some days)")
        return {"from": windows[0][0].isoformat(), "to": windows[-1][1].isoformat(),
                "rooms": out, "failed": failed}

    def room_details(self, ids):
        """Capacity and longest booking for each room, fetched once per run of the app."""
        def load(rid):
            try:
                text = self.get("/ajax/resource_details.php", {"rid": rid})
            except ApiError as e:
                if e.status == 401:
                    raise
                return
            text = " ".join(re.sub(r"<[^>]*>", " ", text).split())
            people = re.search(r"Capacity:\s*(\d+)", text)
            limit = re.search(r"Maximum Reservation Time:\s*((?:\d+ (?:days?|hours?|minutes?)[ ,]*)+)", text)
            self.details[rid] = {"capacity": int(people[1]) if people else None,
                                 "limit": limit[1].strip(" ,") if limit else ""}

        with ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(load, [i for i in ids if i not in self.details]))
        return {i: self.details[i] for i in ids if i in self.details}


LIB = Library()
KEY = secrets.token_urlsafe(24)   # stops other websites from talking to this app


def moment(date, clock):
    return datetime.strptime(f"{date} {clock}", "%Y-%m-%d %H:%M").replace(tzinfo=NY)


def day_windows(first, last, earliest, latest, minutes):
    """[(start, end)] for each day from first to last, in New York time."""
    start, end = moment(first, earliest), moment(first, latest)
    count = (moment(last, earliest).date() - start.date()).days + 1
    if count < 1:
        raise ApiError("The last day is before the first day.", 400)
    if count > MAX_DAYS:
        raise ApiError(f"Pick {MAX_DAYS} days or fewer.", 400)
    if end <= start:
        raise ApiError("The latest time has to be after the earliest time.", 400)
    if end - start < timedelta(minutes=minutes):
        raise ApiError("That time range is shorter than the stay you asked for.", 400)
    return [(start + timedelta(days=n), end + timedelta(days=n)) for n in range(count)]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def local(self):
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self):
        if not self.local() or self.path.split("?")[0] != "/":
            return self.send(404, {"error": "Not found"})
        page = PAGE.replace("__KEY__", KEY).replace("__SIGNED_IN__", "true" if LIB.auth else "false")
        self.send(200, page, "text/html")

    def do_POST(self):
        if not self.local() or not secrets.compare_digest(self.headers.get("X-App-Key", ""), KEY):
            return self.send(403, {"error": "Please reload this page."})
        try:
            size = min(int(self.headers.get("Content-Length") or 0), 10000)
            body = json.loads(self.rfile.read(size) or b"{}")
            if self.path == "/login":
                user, pin = str(body.get("username", "")).strip(), str(body.get("password", ""))
                if not user or not pin:
                    raise ApiError("Enter your barcode and PIN.", 400)
                LIB.login(user.replace(" ", ""), pin)
                self.send(200, {})
            elif self.path == "/logout":
                LIB.logout()
                self.send(200, {})
            elif self.path in ("/search", "/flexible"):
                try:
                    minutes = max(1, min(int(body.get("minutes") or 1), 1440))
                    only = body.get("branches")
                    only = None if only is None else {str(i) for i in only}
                    if self.path == "/search":
                        at = moment(body["date"], body["time"])
                    else:
                        windows = day_windows(body["from"], body["to"], body["earliest"], body["latest"], minutes)
                except (KeyError, ValueError, TypeError):
                    raise ApiError("Pick a date and a time.", 400)
                self.send(200, LIB.search(at, minutes, only) if self.path == "/search"
                          else LIB.flexible(windows, minutes, only))
            elif self.path == "/branches":
                self.send(200, [{"id": i, "name": n} for i, n in LIB.schedules().items()])
            elif self.path == "/details":
                ids = [str(i) for i in body.get("ids") or [] if str(i).isdigit()][:300]
                self.send(200, LIB.room_details(ids))
            else:
                self.send(404, {"error": "Not found"})
        except ApiError as e:
            self.send(e.status, {"error": str(e)})
        except (KeyError, ValueError, TypeError, AttributeError) as e:
            self.send(502, {"error": f"BPL's reply wasn't in the expected format ({type(e).__name__}: {e})."})


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>BPL Room Finder</title>
<style>
:root{color-scheme:light dark;--bg:#f5f6f3;--card:#fff;--ink:#1d2420;--dim:#5b665f;--line:#d9ded9;--go:#17693f;--goink:#fff;--warn:#8a4b08}
@media(prefers-color-scheme:dark){:root{--bg:#141816;--card:#1d2320;--ink:#e9eeea;--dim:#a0aca4;--line:#343d38;--go:#6fcf97;--goink:#0d1a12;--warn:#f0b56a}}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:28px 18px 60px}
header{display:flex;justify-content:space-between;align-items:baseline;gap:12px}
h1{font-size:1.6rem;margin:0 0 18px;letter-spacing:-.01em}h2{font-size:1.02rem;margin:26px 0 8px}
form{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:12px}
label{display:block;font-size:.86rem;color:var(--dim)}
input,select{width:100%;margin-top:4px;padding:10px;font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:8px;min-height:44px}
button{font:inherit;font-weight:600;min-height:44px;padding:0 20px;border:0;border-radius:8px;background:var(--go);color:var(--goink);cursor:pointer;margin-top:14px}
button:disabled{opacity:.6}button.plain{background:none;color:var(--dim);font-weight:400;padding:0;margin:0;text-decoration:underline}
:focus-visible{outline:3px solid var(--go);outline-offset:2px}
#summary{font-size:1.2rem;font-weight:600;margin:26px 0 10px}
.tools{display:flex;gap:16px;flex-wrap:wrap;align-items:center}.tools input[type=search]{flex:1 1 200px;width:auto;margin:0}
.check{display:flex;align-items:center;gap:8px}.check input{width:18px;min-height:18px;margin:0}
ul{list-style:none;margin:0;padding:0;background:var(--card);border:1px solid var(--line);border-radius:12px}
li{display:flex;justify-content:space-between;gap:14px;align-items:center;padding:12px 16px}li+li{border-top:1px solid var(--line)}
.dim,.note{font-size:.88rem;color:var(--dim)}.note{color:var(--warn)}.state{text-align:right;flex:none}.free .state strong{color:var(--go)}
.mode{border:0;padding:0;margin:0 0 12px;display:flex;gap:18px;flex-wrap:wrap}.mode legend{padding:0;margin-bottom:4px}.mode .check{color:var(--ink);min-height:32px}.more{margin-top:12px}
.times{margin-top:4px}.times a{white-space:nowrap}
.favs{margin-top:14px}summary{cursor:pointer;padding:10px 0}
#branches{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:0 12px;max-height:300px;overflow:auto}
button.star{background:none;color:var(--ink);font-weight:400;text-align:left;padding:0 6px;margin:0;display:flex;align-items:center;gap:8px}
button.star::before{content:"☆";font-size:1.25rem;color:var(--dim)}button.star[aria-pressed=true]::before{content:"★";color:var(--go)}
h2{display:flex;align-items:center;gap:4px}h2 button.star{min-width:44px;justify-content:center}
a{color:inherit}.error{color:var(--warn);margin:12px 0 0}
</style></head><body><main>
<header><h1>BPL Room Finder</h1><button class="plain" id="out" hidden>Sign out</button></header>
<form id="login" hidden>
 <div class="row"><label>Library card barcode or username<input id="user" autocomplete="username" required></label>
 <label>PIN<input id="pin" type="password" autocomplete="current-password" required></label></div>
 <button>Sign in</button>
 <p class="dim">Sent only to rooms.bklynlibrary.org. Not saved.</p>
</form>
<form id="search" hidden>
 <fieldset class="mode"><legend class="dim">When</legend><label class="check"><input type="radio" name="mode" id="exact" checked>One time</label>
 <label class="check"><input type="radio" name="mode" id="flex">Flexible times</label></fieldset>
 <div class="row" id="exactrow"><label>Date<input id="date" type="date" required></label><label>Time<input id="time" type="time" step="900" required></label></div>
 <div class="row" id="flexrow" hidden><label>First day<input id="from" type="date" required></label><label>Last day (up to 7 days)<input id="to" type="date" required></label>
 <label>Earliest start<input id="earliest" type="time" step="900" value="12:00" required></label><label>Latest finish<input id="latest" type="time" step="900" value="18:00" required></label></div>
 <div class="row more">
 <label>For at least<select id="mins"><option value="1">Any length</option><option value="30">30 minutes</option><option value="60">1 hour</option><option value="90">1½ hours</option><option value="120">2 hours</option><option value="180">3 hours</option></select></label>
 <label>People<input id="people" type="number" min="1" placeholder="Any"></label></div>
 <div class="favs"><label class="check"><input id="onlyfavs" type="checkbox"><span id="favcount"></span></label>
 <details id="picker"><summary>Choose favorite branches</summary><div id="branches"></div></details></div>
 <button>Find rooms</button></form>
<p class="error" id="error" role="alert"></p>
<section id="results" hidden><p id="summary" role="status"></p><p class="dim" id="hint"></p><p class="note" id="failed"></p><p class="dim" id="sizes" role="status"></p>
 <div class="tools"><input id="filter" type="search" placeholder="Filter by branch or room" aria-label="Filter by branch or room">
 <label class="check"><input id="all" type="checkbox">Show unavailable rooms</label></div><div id="list"></div></section>
</main><script>
const KEY="__KEY__",$=id=>document.getElementById(id);let data=null;
const fmt=(o,d)=>new Intl.DateTimeFormat("en-US",{timeZone:"America/New_York",...o}).format(new Date(d));
const clock=d=>fmt({hour:"numeric",minute:"2-digit"},d);
function el(tag,text,cls){const e=document.createElement(tag);if(text)e.textContent=text;if(cls)e.className=cls;return e}
let branches=[],favs=new Set();
try{favs=new Set(JSON.parse(localStorage.getItem("favs")||"[]"));$("onlyfavs").checked=localStorage.getItem("onlyfavs")=="1"}catch{}
function save(){try{localStorage.setItem("favs",JSON.stringify([...favs]));localStorage.setItem("onlyfavs",$("onlyfavs").checked?"1":"0")}catch{}}
function star(id,name,label){const b=el("button",label,"star");b.type="button";b.dataset.sid=id;b.setAttribute("aria-label","Favorite "+name);b.setAttribute("aria-pressed",favs.has(id));
 b.onclick=()=>{favs.has(id)?favs.delete(id):favs.add(id);save();showFavs()};return b}
function showFavs(){for(const b of document.querySelectorAll("button.star"))b.setAttribute("aria-pressed",favs.has(b.dataset.sid));
 $("favcount").textContent=`Search only my favorite branches (${favs.size})`;$("onlyfavs").disabled=!favs.size;if(!favs.size&&$("onlyfavs").checked){$("onlyfavs").checked=false;save()}}
async function loadBranches(){try{branches=await post("/branches")}catch(e){$("error").textContent=e.message;return}
 $("branches").replaceChildren(...branches.map(b=>star(b.id,b.name,b.name)));showFavs()}
$("onlyfavs").onchange=save;
function signedIn(y){if(y)loadBranches();$("login").hidden=y;$("search").hidden=!y;$("out").hidden=!y;if(!y){$("results").hidden=true;data=null}}
async function post(path,body){let r,j;
 try{r=await fetch(path,{method:"POST",headers:{"X-App-Key":KEY,"Content-Type":"application/json"},body:JSON.stringify(body||{})});j=await r.json()}
 catch{throw Error("The app has stopped. Start it again in Terminal, then reload this page.")}
 if(!r.ok){if(r.status==401)signedIn(false);throw Error(j.error)}return j}
async function busy(form,text,fn){const b=form.querySelector("button:not(.star)"),t=b.textContent;b.disabled=true;b.textContent=text;$("error").textContent="";
 try{await fn()}catch(e){$("error").textContent=e.message}finally{b.disabled=false;b.textContent=t}}
$("login").onsubmit=e=>{e.preventDefault();busy(e.target,"Signing in…",async()=>{const password=$("pin").value;$("pin").value="";await post("/login",{username:$("user").value,password});signedIn(true)})};
$("out").onclick=async()=>{try{await post("/logout")}catch{}signedIn(false)};
function mode(){const f=$("flex").checked;$("flexrow").hidden=!f;$("exactrow").hidden=f;
 for(const i of $("flexrow").querySelectorAll("input"))i.disabled=!f;for(const i of $("exactrow").querySelectorAll("input"))i.disabled=f}
$("exact").onchange=$("flex").onchange=mode;
$("from").onchange=()=>{if($("to").value<$("from").value)$("to").value=$("from").value};
$("search").onsubmit=e=>{e.preventDefault();const only=$("onlyfavs").checked,flex=$("flex").checked,mins=+$("mins").value;
 const when=flex?{from:$("from").value,to:$("to").value,earliest:$("earliest").value,latest:$("latest").value}:{date:$("date").value,time:$("time").value};
 busy(e.target,only?"Checking your branches…":"Checking every branch…",async()=>{$("results").hidden=true;
 const d=data=await post(flex?"/flexible":"/search",{...when,minutes:mins,...(only?{branches:[...favs]}:{})});d.mins=mins;draw();sizes(d)})};
async function sizes(d){const ids=d.rooms.filter(r=>!r.capacity&&!r.limit).map(r=>r.id);if(!ids.length)return;
 $("sizes").textContent="Loading room sizes…";let msg="";
 try{const got=await post("/details",{ids});for(const r of d.rooms)Object.assign(r,got[r.id]);if(ids.some(i=>!got[i]))msg="Some room sizes couldn't be loaded."}catch(e){msg="Room sizes couldn't be loaded. "+e.message}
 if(data===d){$("sizes").textContent=msg;draw()}}
for(const id of["filter","all","people"])$(id).addEventListener("input",draw);
function link(text,href,label){const a=el("a",text);a.href=href;a.target="_blank";a.rel="noopener";a.title=label;a.setAttribute("aria-label",label);return a}
function draw(){if(!data)return;const n=+$("people").value||0,q=$("filter").value.trim().toLowerCase();
 const fits=data.rooms.filter(r=>(!n||!r.capacity||r.capacity>=n)&&(!q||(r.branch+" "+r.name).toLowerCase().includes(q)));
 const free=fits.filter(r=>r.status=="free"),shown=$("all").checked?fits:free;
 const dayf={weekday:"short",month:"short",day:"numeric"};
 if(data.from){const a=fmt(dayf,data.from),z=fmt(dayf,data.to),len=data.mins>1?$("mins").querySelector(`[value="${data.mins}"]`).textContent:"";
  $("summary").textContent=`${free.length} of ${fits.length} rooms have an opening${len?` of at least ${len}`:""}, ${a==z?a:a+" to "+z}, ${clock(data.from)} to ${clock(data.to)}`}
 else $("summary").textContent=`${free.length} of ${fits.length} rooms free on ${fmt(dayf,data.at)} at ${clock(data.at)}`;
 $("hint").textContent=!free.length?"":data.from?"Click a time to open the library's booking form. Nothing is booked until you submit it there.":"Book opens the library's booking form. Nothing is booked until you submit it there.";
 $("failed").textContent=data.failed.length?"Couldn't check: "+data.failed.join(", "):"";
 const groups=new Map();for(const r of shown)groups.set(r.branch,[...(groups.get(r.branch)||[]),r]);
 const count=g=>g.filter(r=>r.status=="free").length;
 const list=$("list");list.replaceChildren();
 for(const[b,g]of[...groups].sort((x,y)=>(count(y[1])>0)-(count(x[1])>0)||x[0].localeCompare(y[0]))){
  const h=el("h2",b);h.append(star(g[0].sid,b,""));list.append(h);const ul=el("ul");
  for(const r of g.sort((a,b)=>(b.status=="free")-(a.status=="free")||a.name.localeCompare(b.name,"en",{numeric:true}))){
   const li=el("li","",r.status),L=el("div"),R=el("div","","state");L.append(el("div",r.name));
   const facts=[r.capacity?`Up to ${r.capacity} people`:"",r.limit?`${r.limit} max per booking`:""].filter(Boolean).join(" · ");if(facts)L.append(el("div",facts,"dim"));
   if(r.openings){for(const o of r.openings){const p=el("div","","times"),day=fmt(dayf,o.day);p.append(day+": ");
     o.times.forEach(([s,e,u],i)=>{const t=clock(s)+"–"+clock(e);p.append(i?", ":"",link(t,u,`Book ${r.name}, ${b}, ${day}, ${t}, on BPL`))});
     p.append(" · ",link("Schedule",o.url,`${b} schedule for ${day} on BPL`));L.append(p)}
    if(!r.openings.length)R.append(el("strong","No openings"));li.append(L,R);ul.append(li);continue}
   const t=r.until?clock(r.until):"";
   R.append(el("strong",{free:`Free until ${t}`,short:`Free only until ${t}`,booked:`Booked until ${t}`,closed:"Not bookable then",past:"Already past",unknown:"No information"}[r.status]));
   if(r.status=="free"){const d=el("div","","dim");d.append(link("Book",r.book,`Book ${r.name}, ${b}, on BPL`)," · ",link("Schedule",r.url,`${b} schedule on BPL`));R.append(d)}
   li.append(L,R);ul.append(li)}list.append(ul)}
 if(!shown.length)list.append(el("p",fits.length?data.from?"Nothing is open in that range. Try more days, a wider time range or a shorter stay.":"Nothing is free then. Try another time or a shorter stay, or show unavailable rooms to see why.":"No rooms match those filters.","dim"));
 $("results").hidden=false}
const p=Object.fromEntries(new Intl.DateTimeFormat("en-CA",{timeZone:"America/New_York",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hourCycle:"h23"}).formatToParts(new Date(Math.ceil(Date.now()/18e5)*18e5)).map(x=>[x.type,x.value]));
$("date").value=`${p.year}-${p.month}-${p.day}`;$("time").value=`${p.hour}:${p.minute}`;$("from").value=$("date").value;
{const d=new Date($("date").value+"T12:00Z");d.setUTCDate(d.getUTCDate()+2);$("to").value=d.toISOString().slice(0,10)}mode();signedIn(__SIGNED_IN__);
</script></body></html>"""


def main():
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit(f"Port {PORT} is in use. The app may already be running: http://127.0.0.1:{PORT}")
    url = f"http://127.0.0.1:{PORT}"
    print(f"BPL Room Finder is running at {url}\nPress Control-C to stop.")
    threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nSigning out.")
        LIB.logout()


if __name__ == "__main__":
    main()
