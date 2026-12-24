# BPL Room Finder

See which Brooklyn Public Library rooms are free, across every branch at once. The library's own site shows one branch at a time.

- Search one date and time, or a time range across up to 7 days.
- Filter by length of stay and group size.
- Star your favorite branches and search only those.
- Open the library's booking form with the room, day and time filled in.

The app never books anything itself. You review and submit the form on the library's site.

This is an unofficial project and isn't connected to the library.

## Run it

You need a library card that works at [rooms.bklynlibrary.org](https://rooms.bklynlibrary.org), and Python 3.9 or later. There is nothing else to install.

```bash
git clone https://github.com/plempert/bpl-room-availability.git
cd bpl-room-availability
python3 bpl_rooms.py
```

Your browser opens `http://127.0.0.1:8765`. Sign in with your barcode and PIN. Searching every branch can take 10 to 20 seconds the first time. Press Control-C in the terminal to stop.

If it says port 8765 is in use, the app is already running in another terminal window.

## Your barcode and PIN

The app runs on your computer and sends them only to the library's site. They are never saved or logged. Please don't run this as a public website: other people would be trusting your server with their PINs.

## Status

New, and tested mostly against a simulated copy of the library's site. Check the library's schedule before you rely on a result. The app reads the library's web pages, so a redesign could break it.

[DESIGN.md](DESIGN.md) explains how it works and its known limits.
