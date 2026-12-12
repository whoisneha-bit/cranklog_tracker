# CrankLog

A small local app for tracking cycling **expenses** and **expeditions** (brevets, sportives, rides), with photos, Strava import and Excel export. It runs on your own computer in the browser. Nothing is uploaded anywhere.

Built with Python, Flask and SQLite. No accounts, no cloud.

## Features
- **Expenses:** date, item, store, category (Bike, Biker, Equipment, Event Fee; editable), amount in INR, bike, notes, photos.
- **Expeditions:** planned or completed, with distance, climb, moving and elapsed time, bike, companions, notes and photos. Event fees link to the expedition they paid for, so each expedition shows its cost.
- **Dashboard:** spend by category and by bike, ride totals, and a monthly spend "ride profile" with expedition flags.
- **Bikes:** add, rename or hide bikes; tag expenses and expeditions to them.
- **Strava import:** reads Strava's account download (`.zip`) and matches rides to expeditions. See below.
- **Excel export:** Summary, Expenses and Expeditions sheets. Totals are live formulas, and rows with photos link to their folder.
- **Backup and handover:** one click to back up the data, or to package app + data for another Mac.

## Run it
**Mac:** right-click `CrankLog.command` the first time and choose Open (later, double-click).
**Windows:** double-click `CrankLog.bat`.

Needs Python 3.9 or newer. First start creates a private `.venv` and installs Flask and openpyxl from the bundled `wheels/` folder (falls back to the internet). The browser opens at http://127.0.0.1:5757.

Manual start: `python3 -m venv .venv`, install `requirements.txt`, then `python app.py`.

New installations start without bikes. Add your bikes under Bikes & settings.
Excel imports match expense descriptions against the full names of bikes already
added to the app.

CrankLog only accepts requests to its local address and protects changes with a
per-session security token. If the app is restarted, reload open pages before
submitting forms. This is a local-only app, not a multi-user server; it does
not protect your data from other people or programs with access to your computer.

## Where things are
```
app.py            all routes, importers and the Excel export
templates/        pages (Jinja)
static/           style.css, app.js, profile.js (the ride-profile chart)
wheels/           offline copies of the Python packages (Windows and Mac)
import/            optional starter spreadsheet, git-ignored
data/             created on first run, git-ignored:
                    cranklog.db   the database
                    photos/       photos, in folders named by date and title
                    exports/      copies of Excel exports
```
**Back up the `data/` folder** (or use the in-app button). It is the only thing that can't be recreated.

## How the Strava import works
1. On strava.com: Settings, My Account, Download or Delete Your Account, Request Your Archive.
2. In CrankLog: Expeditions, Import from Strava, choose the `.zip`, review, import.

- Matching uses the expedition name and event distance, plus a date window and distance sanity check. Nothing is applied until you tick it on the review screen.
- Strava stores times in **UTC**. The importer converts to India time (UTC+5:30, `IST` in `app.py`). Change it if you ride elsewhere.
- Photos come from the archive's `media/` folder. Strava's live photo API is unreliable, so the archive is used instead.
- Imported rides keep a `strava_id`, so importing twice does not duplicate anything.
- Strava's export has no bike unless gear was set on the ride, so bikes are not imported.

## Updating a running install
Unzip the new version over the old folder. `data/` is never in an update, so nothing is lost. The database upgrades itself on start (`migrate()` in `app.py`).

## Handing over to someone else
Bikes & settings, then "Prepare package for a Mac". It saves one zip (app + data) on the Desktop. The recipient follows `START HERE (Mac).txt`.

## Ideas not built yet
- Import a GPX/FIT file directly (without Strava).
- Live Strava sync through its API (needs a Strava developer app).
