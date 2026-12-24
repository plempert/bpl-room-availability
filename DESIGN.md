# BPL Room Finder: design spec

Last updated: 2026-12-24

## Purpose

Pick a date and time, or a range of days and times, and see which Brooklyn Public Library (BPL) rooms are free, across every branch that takes online reservations.

BPL's rooms site requires a login. This app asks for every schedule at once and answers one question: what's free then?

**Out of scope:** making, changing or cancelling bookings; showing who booked a room; rooms that aren't in the online system (BPL says to call or visit the branch for those).

## Status

- Built, and tested against a simulated BPL server.
- The pages it reads were checked on the real site while signed in with a library card: 53 schedules, 92 rooms.
- **The app's own sign-in has not yet been confirmed with a real card.** See [Open questions](#open-questions).

## Running it

```
python3 bpl_rooms.py
```

Needs Python 3.9 or later, with no packages to install. It opens `http://127.0.0.1:8765` in your browser. Press Control-C to stop.

## How it works

```
Browser page  <-->  bpl_rooms.py on this computer  <-->  rooms.bklynlibrary.org
```

Everything is in one file: a small local web server, the BPL website client, the availability logic and the page itself.

A local server is used because BPL's rooms site needs a login, and the PIN shouldn't pass through anyone else's server. It also avoids depending on BPL allowing calls from other websites' pages.

### Local routes

| Route | Input | Result |
|---|---|---|
| `GET /` | | The page |
| `POST /login` | `username`, `password` | Signs in to BPL; keeps the session in memory |
| `POST /branches` | | Every branch's ID and name |
| `POST /search` | `date`, `time`, `minutes`, optional `branches` (IDs) | Every room with its status, in all branches or just those |
| `POST /flexible` | `from`, `to`, `earliest`, `latest`, `minutes`, optional `branches` | Every room with its openings on each day |
| `POST /details` | `ids` | Capacity and longest booking for those rooms |
| `POST /logout` | | Signs out of BPL and clears the cache |

## The BPL website

BPL runs a customized [LibreBooking](https://github.com/LibreBooking/librebooking) 2.8.6, an open-source scheduler. The app signs in and reads pages the way a browser does. This is unofficial: a site redesign could break it.

| Request | Used for |
|---|---|
| `POST /index.php` | Sign in. Success is a redirect; failure shows the form again |
| `GET /schedule.php` | List of schedules, used as branch names |
| `GET /schedule.php?sid=&sd=&sds=` | One branch's rooms and time slots. `sds` takes one date or several, separated by commas |
| `POST /schedule.php?dr=reservations` | Bookings. This only reads, despite being a POST |
| `GET /ajax/resource_details.php?rid=` | One room's capacity and longest booking |
| `GET /logout.php` | End the session |

Things to know:

- **Booked times look free in the schedule page.** The page shows opening hours only; bookings and closings arrive in the second request. If that request fails, the search fails, so a booked room is never shown as free.
- **One request covers every branch's bookings.** Sending `scheduleId=-1` means all schedules. It matched the single-branch results for the 4 branches compared.
- **The site sets a cookie for every schedule viewed.** After about 40, its server rejects requests as too large (HTTP 400). The app keeps only the cookies from sign-in.

### Why not the API?

LibreBooking has an API at `/Services/index.php`, and the first version used it. It rejected a barcode and PIN that work on the website.

## Search logic

1. Read the chosen date and time as New York time.
2. Load the list of schedules, then each one's slots for that day.
3. Load that day's bookings for all branches.
4. Give each room a status:

| Status | Meaning |
|---|---|
| `free` | Bookable then, for at least the minimum length |
| `short` | Free then, but not for long enough |
| `booked` | Reserved then |
| `closed` | Outside bookable hours, or blocked by the library (such as holidays) |
| `past` | That time has gone by |
| `unknown` | BPL returned nothing covering that moment |

5. For free rooms, join back-to-back free slots to work out "free until".
6. After results appear, load each room's capacity and longest booking. This happens once per run of the app.

The site doesn't show how far ahead a room can be booked, or whether it needs approval, so the app can't warn about either. BPL checks when you book.

When data conflicts, the app assumes the room is not free. Missing data shows as `unknown`, never as free or closed.

Minimum length is applied by the server. The people, text and "show unavailable" filters run in the page, so changing them doesn't call BPL again. A room with no listed capacity is kept when filtering by people.

## Flexible times

Finds every opening of at least the minimum length, between an earliest start and a latest finish, on up to 7 days in a row.

- It counts whole BPL time slots only, since bookings start and end on them. With hour-long slots, a search from 11:30 starts at 12:00.
- A slot that overlaps any booking or closing, even partly, doesn't count. Neither does one that has already started.
- It makes no more requests than a one-time search: BPL returns all the days in one page per branch, and all bookings in one more.
- If BPL sends nothing for a day, the branch is listed under "Couldn't check" as "(some days)".

## Booking links

Each free room or opening links to BPL's own form, `/reservation.php?rid=&sid=&rd=&sd=&ed=` (room, schedule, day, start, end). The app only builds the link; it never opens the form or submits a booking. The form was checked on the real site for one room: it fills in the times it's given.

- The stay is the minimum length you searched for, or one time slot for "Any length".
- Start and end must fall on BPL's time slots, so the start moves back to the slot's beginning and the end rounds up.
- You must be signed in to BPL in the same browser. If not, its login page comes first. The app's own sign-in is separate.

## Favorite branches

Star branches under "Choose favorite branches" or next to a branch in the results. With "Search only my favorite branches" on, the app loads only those schedules, so it's faster and sends BPL fewer requests.

Stars are saved in the browser by schedule ID, for the address `http://127.0.0.1:8765`. They don't carry over to another browser, and clearing browser data removes them.

## Privacy and security

- The PIN is sent only to BPL. It is never saved or logged. The session cookie stays in memory.
- BPL's bookings data can include the names of people who booked. `search()` returns only room facts and status, so names never reach the page.
- The server listens only on `127.0.0.1` and checks the `Host` header. Each action needs a random key created at launch, so other websites can't use the app.
- Redirects from BPL are refused, so a PIN or cookie can't be forwarded to another address.

## Load on BPL

- At most 4 requests at a time.
- The first search of every branch for a date makes about 55 requests; a favorites-only search makes about one per favorite. Rooms and hours are then reused for 10 minutes, and bookings for 1 minute.
- Room sizes take one request per room, once per run of the app.
- Requests identify themselves as `bpl-room-finder/1.0 (personal use)`.

## Errors

| Situation | What the user sees |
|---|---|
| Wrong barcode or PIN | Sign-in form with a message |
| BPL blocks the app or limits requests | A message to wait and try again |
| Bookings can't be loaded | An error, not a list of rooms that may be taken |
| Session ended | Asked to sign in again |
| One branch fails | Other results, plus "Couldn't check: *branch*" |
| All branches fail | An error, not an empty list |
| BPL down or unexpected reply | A plain message |

## Tested so far

Against a simulated website: free, booked, closed and holiday-blocked rooms; minimum length; slot boundaries; a failing branch; missing bookings; wrong PIN; signed-out search; an ended session; oversized cookies; favorites-only search; flexible search, including split days, blocked days, invalid ranges and clock changes; booking links; and that bookers' names don't leak. The page was also checked in a browser from sign-in to results.

## Open questions

1. **Does the app's sign-in work with a real card?** It sends the same fields as the website's form.
2. **Are there rooms this account can't see?** Results cover only the ones it can. The bookings data mentions more rooms than the schedule pages show.

Answered: each schedule is one branch, except Central, which has several. Holiday closings are blocked in the system (checked for December 25 and January 1).

## Before sharing it with others

This is a personal tool: each person signs in with their own card. Ask BPL before running a public version, because it would send everyone's searches through one account.
