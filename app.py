"""CrankLog - a small local app to track cycling expenses and expeditions.

Everything lives in the "data" folder next to this file:
  data/cranklog.db   the database
  data/photos/       every photo, in plain folders you can open in Finder
  data/exports/      copies of every Excel export
"""
import os
import re
import sys
import shutil
import sqlite3
import subprocess
import io
import csv
import zipfile
import threading
import logging
import secrets
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import (Flask, g, render_template, request, redirect, url_for,
                   flash, send_file, send_from_directory, abort, jsonify, session)

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
PHOTOS = DATA / "photos"
EXPORTS = DATA / "exports"
TRASH = DATA / "trash"
DB_PATH = DATA / "cranklog.db"
IMPORT_FILE = BASE / "import" / "Cycling_Expenses.xlsx"
STRAVA_DIR = DATA / "_strava"
IST = timedelta(hours=5, minutes=30)   # Strava stores times in UTC; this is India time
PORT = 5757

DEFAULT_CATEGORIES = [("Bike", "#1E9E92"), ("Biker", "#D6457A"),
                      ("Equipment", "#D98E04"), ("Event Fee", "#6556D3")]
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif"}

app = Flask(__name__)
app.secret_key = secrets.token_bytes(32)
app.config["MAX_CONTENT_LENGTH"] = 800 * 1024 * 1024
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"

LOCAL_HOSTS = {"127.0.0.1", "localhost", f"127.0.0.1:{PORT}", f"localhost:{PORT}"}


@app.before_request
def protect_local_requests():
    host = request.host.lower()
    if host not in LOCAL_HOSTS:
        abort(403, "CrankLog only accepts requests to its local address.")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("Origin")
        if origin is not None and origin.lower() != f"http://{host}":
            abort(403, "Cross-origin requests are not allowed.")
        expected = session.get("csrf_token")
        supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
        if not expected or not secrets.compare_digest(expected.encode(), supplied.encode()):
            abort(403, "Invalid or missing security token. Reload the page and try again.")


@app.context_processor
def security_context():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return {"csrf_token": session["csrf_token"]}


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS bikes (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0, sort INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
    color TEXT NOT NULL DEFAULT '#1E9E92', sort INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS expeditions (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, date TEXT NOT NULL, end_date TEXT,
    location TEXT, distance_km REAL, elevation_m REAL, duration_min INTEGER,
    bike_id INTEGER REFERENCES bikes(id), companions TEXT, notes TEXT,
    status TEXT NOT NULL DEFAULT 'completed', flag TEXT, strava_id TEXT, elapsed_min INTEGER,
    created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY, date TEXT NOT NULL, description TEXT NOT NULL, store TEXT,
    category_id INTEGER NOT NULL REFERENCES categories(id), amount REAL NOT NULL,
    bike_id INTEGER REFERENCES bikes(id),
    expedition_id INTEGER REFERENCES expeditions(id),
    notes TEXT, flag TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, ref_id INTEGER NOT NULL,
    path TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses(date);
CREATE INDEX IF NOT EXISTS idx_photos_ref ON photos(kind, ref_id);
"""


def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def q(sql, args=()):
    return db().execute(sql, args).fetchall()


def q1(sql, args=()):
    return db().execute(sql, args).fetchone()


def ex(sql, args=()):
    cur = db().execute(sql, args)
    db().commit()
    return cur


def init_db():
    for p in (DATA, PHOTOS, EXPORTS, TRASH):
        p.mkdir(parents=True, exist_ok=True)
    conn = connect()
    conn.executescript(SCHEMA)
    migrate(conn)
    if not conn.execute("SELECT 1 FROM categories").fetchone():
        for i, (n, c) in enumerate(DEFAULT_CATEGORIES):
            conn.execute("INSERT INTO categories(name,color,sort) VALUES(?,?,?)", (n, c, i))
    conn.commit()
    done = conn.execute("SELECT 1 FROM meta WHERE key='first_import'").fetchone()
    if not done and IMPORT_FILE.exists():
        try:
            import_xlsx(IMPORT_FILE, conn)
        except Exception as e:  # never stop the app from starting
            print("Could not import the starting spreadsheet:", e)
        conn.execute("INSERT OR REPLACE INTO meta VALUES('first_import', ?)",
                     (datetime.now().isoformat(),))
        conn.commit()
    if not conn.execute("SELECT 1 FROM meta WHERE key='events_v1'").fetchone():
        try:
            events_to_expeditions(conn)
            link_event_purchases(conn)
        except Exception as e:
            print("Could not build expeditions from event fees:", e)
        conn.execute("INSERT OR REPLACE INTO meta VALUES('events_v1', ?)",
                     (datetime.now().isoformat(),))
        conn.commit()
    conn.close()


def migrate(conn):
    """Bring an older database up to date without losing anything."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(expeditions)")}
    if "status" not in cols:
        conn.execute("ALTER TABLE expeditions ADD COLUMN status TEXT NOT NULL DEFAULT 'completed'")
        conn.execute("UPDATE expeditions SET status='planned' WHERE date > ?",
                     (date.today().isoformat(),))
    if "flag" not in cols:
        conn.execute("ALTER TABLE expeditions ADD COLUMN flag TEXT")
    if "strava_id" not in cols:
        conn.execute("ALTER TABLE expeditions ADD COLUMN strava_id TEXT")
    if "elapsed_min" not in cols:
        conn.execute("ALTER TABLE expeditions ADD COLUMN elapsed_min INTEGER")
    conn.commit()


def nominal_km(text):
    """'300K BRM' -> 300.0. Returns None when the name gives no distance."""
    m = re.search(r"\b(\d{2,3})\s*k\b", text or "", re.I) or re.search(r"\b(\d{3})\s*brm", text or "", re.I)
    return float(m.group(1)) if m else None


def events_to_expeditions(conn):
    """Every 'Event Fee' expense is a past expedition. Create it (once) and link the fee."""
    created = linked = 0
    fees = conn.execute("""SELECT e.id, e.date, e.description FROM expenses e
                           JOIN categories c ON c.id=e.category_id
                           WHERE lower(c.name)='event fee' AND e.expedition_id IS NULL
                           ORDER BY e.date, e.id""").fetchall()
    for e in fees:
        x = conn.execute("SELECT id FROM expeditions WHERE lower(name)=lower(?)",
                         (e["description"],)).fetchone()
        if x:
            x_id = x[0]
        else:
            km = nominal_km(e["description"])
            note = "This date is when the fee was paid. Please set the real ride date."
            if km:
                note += " The distance is the event's nominal distance."
            x_id = conn.execute("""INSERT INTO expeditions(name,date,distance_km,status,flag)
                                   VALUES(?,?,?,?,?)""",
                                (e["description"], e["date"], km, "completed", note)).lastrowid
            created += 1
        conn.execute("UPDATE expenses SET expedition_id=? WHERE id=?", (x_id, e["id"]))
        linked += 1
    conn.commit()
    return created, linked


def link_event_purchases(conn):
    """Link purchases mentioning an event distance to that event."""
    n = 0
    for x in conn.execute("SELECT id,name FROM expeditions").fetchall():
        m = re.search(r"\b(\d{3})\s*k?\s*brm", x["name"], re.I)
        if not m:
            continue
        km = m.group(1)
        cur = conn.execute("""UPDATE expenses SET expedition_id=? WHERE expedition_id IS NULL
                              AND (description LIKE ? OR description LIKE ?)""",
                           (x["id"], f"%{km}K BRM%", f"%{km} BRM%"))
        n += cur.rowcount
    conn.commit()
    return n


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------
def inr(n):
    """1234567 -> ₹12,34,567 (Indian digit grouping)."""
    if n is None or n == "":
        return "—"
    n = float(n)
    neg = n < 0
    whole, frac = f"{abs(n):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        whole = f"{head},{tail}"
    frac = "" if frac == "00" else "." + frac
    return f"{'-' if neg else ''}₹{whole}{frac}"


def nice_date(s):
    if not s:
        return ""
    return datetime.strptime(s, "%Y-%m-%d").strftime("%d %b %Y").lstrip("0")


def short_date(s):
    if not s:
        return ""
    return datetime.strptime(s, "%Y-%m-%d").strftime("%d %b").lstrip("0")


def hm(minutes):
    if not minutes:
        return "—"
    h, m = divmod(int(minutes), 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def num(n, unit=""):
    if n is None:
        return "—"
    s = f"{n:,.1f}".rstrip("0").rstrip(".") if n % 1 else f"{int(n):,}"
    return f"{s}{unit}"


def until(s):
    """Describe how far away a date is."""
    if not s:
        return ""
    d = (datetime.strptime(s, "%Y-%m-%d").date() - date.today()).days
    if d == 0:
        return "today"
    if d == 1:
        return "tomorrow"
    if d == -1:
        return "yesterday"
    return f"in {d} days" if d > 1 else f"{-d} days ago"


app.jinja_env.filters.update(inr=inr, nice_date=nice_date, short_date=short_date,
                             hm=hm, num=num, until=until)


@app.context_processor
def inject_globals():
    return dict(today=date.today().isoformat(), photo_url=photo_url)


def photo_url(path):
    return url_for("photo", p=path)


def to_float(s):
    s = (s or "").strip()
    if not s:
        return None
    s = re.sub(r"[₹,\s]", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def slug(s):
    return re.sub(r"[^A-Za-z0-9]+", "-", s or "").strip("-")[:40] or "item"


def valid_date(s):
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except (ValueError, TypeError):
        return False


# --------------------------------------------------------------------------
# Photos
# --------------------------------------------------------------------------
def unique_path(p: Path) -> Path:
    if not p.exists():
        return p
    i = 2
    while True:
        cand = p.with_name(f"{p.stem}-{i}{p.suffix}")
        if not cand.exists():
            return cand
        i += 1


def tidy_image(dest: Path) -> Path:
    """On a Mac: turn iPhone HEIC photos into JPEG and shrink huge photos."""
    if sys.platform != "darwin":
        return dest
    try:
        if dest.suffix.lower() in (".heic", ".heif"):
            out = unique_path(dest.with_suffix(".jpg"))
            r = subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "85",
                                str(dest), "--out", str(out)], capture_output=True)
            if r.returncode == 0 and out.exists():
                dest.unlink()
                dest = out
        r = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(dest)],
                           capture_output=True, text=True)
        dims = [int(x) for x in re.findall(r"pixel(?:Width|Height): (\d+)", r.stdout)]
        if dims and max(dims) > 2400:
            subprocess.run(["sips", "-Z", "2400", str(dest)], capture_output=True)
    except Exception:
        pass
    return dest


def record_folder(kind, ref_id):
    row = q1("SELECT path FROM photos WHERE kind=? AND ref_id=? ORDER BY id LIMIT 1",
             (kind, ref_id))
    return (PHOTOS / row["path"]).parent if row else None


def save_photos(kind, ref_id, label):
    files = [f for f in request.files.getlist("photos") if f and f.filename]
    saved = 0
    folder = record_folder(kind, ref_id)
    for f in files:
        ext = Path(f.filename).suffix.lower()
        if ext not in IMAGE_EXT:
            continue
        if folder is None:
            parent = "expenses" if kind == "expense" else "expeditions"
            folder = PHOTOS / parent / f"{label}_{ref_id}"
        folder.mkdir(parents=True, exist_ok=True)
        stem = slug(Path(f.filename).stem) or "photo"
        dest = unique_path(folder / f"{stem}{ext}")
        f.save(dest)
        dest = tidy_image(dest)
        ex("INSERT INTO photos(kind,ref_id,path) VALUES(?,?,?)",
           (kind, ref_id, dest.relative_to(PHOTOS).as_posix()))
        saved += 1
    return saved


def photos_for(kind, ref_id):
    return q("SELECT id, path FROM photos WHERE kind=? AND ref_id=? ORDER BY id", (kind, ref_id))


def remove_record_photos(kind, ref_id):
    folder = record_folder(kind, ref_id)
    ex("DELETE FROM photos WHERE kind=? AND ref_id=?", (kind, ref_id))
    if folder and folder.exists():
        TRASH.mkdir(exist_ok=True)
        shutil.move(str(folder), str(unique_path(TRASH / folder.name)))


@app.route("/photos/<path:p>")
def photo(p):
    return send_from_directory(PHOTOS, p)


@app.route("/photo/<int:pid>/delete", methods=["POST"])
def photo_delete(pid):
    row = q1("SELECT path FROM photos WHERE id=?", (pid,))
    if not row:
        return jsonify(ok=True)
    f = PHOTOS / row["path"]
    ex("DELETE FROM photos WHERE id=?", (pid,))
    if f.exists():
        TRASH.mkdir(exist_ok=True)
        shutil.move(str(f), str(unique_path(TRASH / f.name)))
    return jsonify(ok=True)


@app.route("/open-folder", methods=["POST"])
def open_folder():
    kind = request.form.get("kind", "data")
    ref = request.form.get("id", type=int)
    target = DATA
    if kind in ("expense", "expedition") and ref:
        target = record_folder(kind, ref) or PHOTOS
    elif kind == "photos":
        target = PHOTOS
    elif kind == "exports":
        target = EXPORTS
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", str(target)])
        elif sys.platform == "win32":
            os.startfile(str(target))
        else:
            flash(f"Folder is at {target}")
    except Exception:
        flash(f"Folder is at {target}")
    return redirect(request.referrer or url_for("settings"))


# --------------------------------------------------------------------------
# Lookups used by several pages
# --------------------------------------------------------------------------
def all_years():
    rows = q("SELECT DISTINCT substr(date,1,4) y FROM expenses "
             "UNION SELECT DISTINCT substr(date,1,4) FROM expeditions")
    return sorted({int(r[0]) for r in rows if r[0]}, reverse=True)


def active_bikes(include_id=None):
    return q("SELECT * FROM bikes WHERE archived=0 OR id=? ORDER BY sort, name", (include_id or 0,))


def categories():
    return q("SELECT * FROM categories ORDER BY sort, name")


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------
@app.route("/")
def dashboard():
    years = all_years()
    this_year = date.today().year
    year = request.args.get("year", type=int)
    if not year:
        year = this_year if (not years or this_year in years) else years[0]
    ys = str(year)

    total_row = q1("SELECT COALESCE(SUM(amount),0) t, COUNT(*) n FROM expenses "
                   "WHERE substr(date,1,4)=?", (ys,))
    by_cat = q("""SELECT c.name, c.color, COALESCE(SUM(e.amount),0) total, COUNT(e.id) n
                  FROM categories c LEFT JOIN expenses e
                    ON e.category_id=c.id AND substr(e.date,1,4)=?
                  GROUP BY c.id ORDER BY c.sort, c.name""", (ys,))
    by_bike = q("""SELECT COALESCE(b.name,'No bike tagged') name, SUM(e.amount) total, COUNT(*) n
                   FROM expenses e LEFT JOIN bikes b ON b.id=e.bike_id
                   WHERE substr(e.date,1,4)=? GROUP BY e.bike_id ORDER BY total DESC""", (ys,))
    months = [0.0] * 12
    for r in q("SELECT CAST(substr(date,6,2) AS INTEGER) m, SUM(amount) t FROM expenses "
               "WHERE substr(date,1,4)=? GROUP BY m", (ys,)):
        months[r["m"] - 1] = r["t"]
    all_trips = q("""SELECT x.*, b.name bike,
                   (SELECT path FROM photos p WHERE p.kind='expedition' AND p.ref_id=x.id
                    ORDER BY p.id LIMIT 1) cover
                 FROM expeditions x LEFT JOIN bikes b ON b.id=x.bike_id
                 WHERE substr(x.date,1,4)=? ORDER BY x.date DESC""", (ys,))
    trips = [t for t in all_trips if t["status"] == "completed"]
    ride_totals = dict(n=len(trips), planned=len(all_trips) - len(trips),
                       km=sum(t["distance_km"] or 0 for t in trips),
                       climb=sum(t["elevation_m"] or 0 for t in trips),
                       mins=sum(t["duration_min"] or 0 for t in trips))
    upcoming = q("""SELECT x.id, x.name, x.date, x.distance_km, b.name bike FROM expeditions x
                    LEFT JOIN bikes b ON b.id=x.bike_id
                    WHERE x.status='planned' ORDER BY x.date LIMIT 3""")
    biggest = q("""SELECT e.*, c.name cat, c.color FROM expenses e
                   JOIN categories c ON c.id=e.category_id
                   WHERE substr(e.date,1,4)=? ORDER BY e.amount DESC LIMIT 5""", (ys,))
    days = 366 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 365
    profile = dict(
        months=months, days=days, year=year,
        trips=[dict(doy=datetime.strptime(t["date"], "%Y-%m-%d").timetuple().tm_yday,
                    name=t["name"], km=t["distance_km"], date=nice_date(t["date"]),
                    id=t["id"], planned=t["status"] == "planned") for t in all_trips])
    all_time = q1("SELECT COALESCE(SUM(amount),0) t FROM expenses")["t"]
    return render_template("dashboard.html", year=year, years=years or [year],
                           total=total_row["t"], n_exp=total_row["n"], by_cat=by_cat,
                           by_bike=by_bike, trips=trips[:4], ride=ride_totals,
                           upcoming=upcoming, n_trips=len(all_trips),
                           biggest=biggest, profile=profile, all_time=all_time,
                           nav="dashboard")


# --------------------------------------------------------------------------
# Expenses
# --------------------------------------------------------------------------
@app.route("/expenses")
def expenses():
    years = all_years()
    this_year = str(date.today().year)
    year = request.args.get("year")
    if year is None:
        year = this_year if int(this_year) in years else "all"
    cat = request.args.get("cat", type=int)
    bike = request.args.get("bike", "")
    text = request.args.get("q", "").strip()
    where, args = [], []
    if year != "all":
        where.append("substr(e.date,1,4)=?")
        args.append(year)
    if cat:
        where.append("e.category_id=?")
        args.append(cat)
    if bike == "none":
        where.append("e.bike_id IS NULL")
    elif bike:
        where.append("e.bike_id=?")
        args.append(int(bike))
    if text:
        where.append("(e.description LIKE ? OR e.store LIKE ? OR e.notes LIKE ?)")
        args += [f"%{text}%"] * 3
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    rows = q(f"""SELECT e.*, c.name cat, c.color, b.name bike, x.name exp_name,
                   (SELECT COUNT(*) FROM photos p WHERE p.kind='expense' AND p.ref_id=e.id) nphotos,
                   (SELECT path FROM photos p WHERE p.kind='expense' AND p.ref_id=e.id
                    ORDER BY p.id LIMIT 1) thumb
                 FROM expenses e JOIN categories c ON c.id=e.category_id
                 LEFT JOIN bikes b ON b.id=e.bike_id
                 LEFT JOIN expeditions x ON x.id=e.expedition_id
                 {clause} ORDER BY e.date DESC, e.id DESC""", args)
    total = sum(r["amount"] for r in rows)
    return render_template("expenses.html", rows=rows, total=total, years=years,
                           year=year, cat=cat, bike=bike, text=text,
                           categories=categories(), bikes=q("SELECT * FROM bikes ORDER BY sort,name"),
                           nav="expenses")


@app.route("/expenses/new", methods=["GET", "POST"])
@app.route("/expenses/<int:eid>/edit", methods=["GET", "POST"])
def expense_edit(eid=None):
    row = q1("SELECT * FROM expenses WHERE id=?", (eid,)) if eid else None
    if eid and not row:
        abort(404)
    errors = {}
    if request.method == "POST":
        f = request.form
        d = f.get("date", "")
        desc = f.get("description", "").strip()
        amount = to_float(f.get("amount"))
        cat_id = f.get("category_id", type=int)
        bike_id = f.get("bike_id", type=int) or None
        exp_raw = f.get("expedition_id", "")
        make_trip = exp_raw == "new"
        exp_id = int(exp_raw) if exp_raw.isdigit() else None
        store = f.get("store", "").strip() or None
        notes = f.get("notes", "").strip() or None
        if not valid_date(d):
            errors["date"] = "Pick a date."
        if not desc:
            errors["description"] = "Say what you bought."
        if amount is None or amount < 0:
            errors["amount"] = "Enter the amount in rupees, e.g. 1550."
        if not cat_id:
            errors["category_id"] = "Choose a category."
        if not errors:
            if row:
                ex("""UPDATE expenses SET date=?,description=?,store=?,category_id=?,amount=?,
                      bike_id=?,expedition_id=?,notes=?,flag=NULL WHERE id=?""",
                   (d, desc, store, cat_id, amount, bike_id, exp_id, notes, eid))
                new_id = eid
            else:
                new_id = ex("""INSERT INTO expenses(date,description,store,category_id,amount,
                               bike_id,expedition_id,notes) VALUES(?,?,?,?,?,?,?,?)""",
                            (d, desc, store, cat_id, amount, bike_id, exp_id, notes)).lastrowid
            n = save_photos("expense", new_id, f"{d}_{slug(desc)}")
            flash(f"Saved {desc} ({inr(amount)})" + (f" with {n} photo{'s' if n != 1 else ''}" if n else ""))
            if make_trip:
                km = nominal_km(desc)
                x_id = ex("""INSERT INTO expeditions(name,date,distance_km,bike_id,status,flag)
                              VALUES(?,?,?,?,'planned',?)""",
                          (desc, d, km, bike_id,
                           "Set the real ride date. It starts as the day you paid the fee.")).lastrowid
                ex("UPDATE expenses SET expedition_id=? WHERE id=?", (x_id, new_id))
                flash("Planned expedition created. Set the date it takes place.")
                return redirect(url_for("expedition_edit", xid=x_id))
            if f.get("action") == "again":
                return redirect(url_for("expense_edit", date=d, bike=bike_id or ""))
            return redirect(url_for("expenses", year=d[:4]))
        row = dict(id=eid, date=d, description=desc, store=store, category_id=cat_id,
                   amount=f.get("amount"), bike_id=bike_id, expedition_id=exp_id, notes=notes)
    elif not row:
        row = dict(id=None, date=request.args.get("date") or date.today().isoformat(),
                   description="", store="", category_id=request.args.get("cat", type=int),
                   amount="", bike_id=request.args.get("bike", type=int),
                   expedition_id=request.args.get("expedition", type=int), notes="", flag=None)
    stores = [r[0] for r in q("SELECT DISTINCT store FROM expenses WHERE store IS NOT NULL "
                              "AND store!='' ORDER BY store")]
    trips = q("SELECT id,name,date FROM expeditions ORDER BY date DESC")
    return render_template("expense_form.html", row=row, errors=errors, stores=stores,
                           categories=categories(), bikes=active_bikes(row["bike_id"]),
                           trips=trips, photos=photos_for("expense", eid) if eid else [],
                           nav="expenses")


@app.route("/expenses/<int:eid>/delete", methods=["POST"])
def expense_delete(eid):
    row = q1("SELECT description FROM expenses WHERE id=?", (eid,))
    if row:
        remove_record_photos("expense", eid)
        ex("DELETE FROM expenses WHERE id=?", (eid,))
        flash(f"Deleted {row['description']}")
    return redirect(url_for("expenses"))


# --------------------------------------------------------------------------
# Expeditions
# --------------------------------------------------------------------------
@app.route("/expeditions")
def expeditions():
    years = all_years()
    year = request.args.get("year", "all")
    status = request.args.get("status", "all")
    where, args = [], []
    if year != "all":
        where.append("substr(x.date,1,4)=?")
        args.append(year)
    if status in ("planned", "completed"):
        where.append("x.status=?")
        args.append(status)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    rows = q(f"""SELECT x.*, b.name bike,
                   (SELECT path FROM photos p WHERE p.kind='expedition' AND p.ref_id=x.id
                    ORDER BY p.id LIMIT 1) cover,
                   (SELECT COUNT(*) FROM photos p WHERE p.kind='expedition' AND p.ref_id=x.id) nphotos,
                   (SELECT COALESCE(SUM(amount),0) FROM expenses e WHERE e.expedition_id=x.id) cost
                 FROM expeditions x LEFT JOIN bikes b ON b.id=x.bike_id
                 {clause} ORDER BY x.date DESC, x.id DESC""", args)
    planned = sorted([r for r in rows if r["status"] == "planned"], key=lambda r: r["date"])
    done = [r for r in rows if r["status"] != "planned"]
    unlinked = q1("""SELECT COUNT(*) n FROM expenses e JOIN categories c ON c.id=e.category_id
                     WHERE lower(c.name)='event fee' AND e.expedition_id IS NULL""")["n"]
    return render_template("expeditions.html", planned=planned, done=done, years=years,
                           year=year, status=status, unlinked=unlinked, nav="expeditions")


@app.route("/expeditions/from-events", methods=["POST"])
def expeditions_from_events():
    created, linked = events_to_expeditions(db())
    link_event_purchases(db())
    flash(f"Created {created} expedition{'s' if created != 1 else ''} from event fees"
          if created else "Linked the event fees to the expeditions you already have")
    return redirect(url_for("expeditions"))


@app.route("/expeditions/<int:xid>/complete", methods=["POST"])
def expedition_complete(xid):
    ex("UPDATE expeditions SET status='completed' WHERE id=?", (xid,))
    flash("Marked as done. Add the distance, time and photos while it's fresh.")
    return redirect(url_for("expedition_edit", xid=xid))


@app.route("/expeditions/new", methods=["GET", "POST"])
@app.route("/expeditions/<int:xid>/edit", methods=["GET", "POST"])
def expedition_edit(xid=None):
    row = q1("SELECT * FROM expeditions WHERE id=?", (xid,)) if xid else None
    if xid and not row:
        abort(404)
    errors = {}
    if request.method == "POST":
        f = request.form
        name = f.get("name", "").strip()
        d = f.get("date", "")
        end = f.get("end_date", "") or None
        dist = to_float(f.get("distance_km"))
        elev = to_float(f.get("elevation_m"))
        hrs = f.get("hours", type=int) or 0
        mins = f.get("minutes", type=int) or 0
        duration = hrs * 60 + mins or None
        bike_id = f.get("bike_id", type=int) or None
        status = "planned" if f.get("status") == "planned" else "completed"
        if not name:
            errors["name"] = "Give the expedition a name."
        if not valid_date(d):
            errors["date"] = "Pick a date."
        if end and not valid_date(end):
            errors["end_date"] = "That end date isn't valid."
        if not errors:
            vals = (name, d, end, f.get("location", "").strip() or None, dist, elev, duration,
                    bike_id, f.get("companions", "").strip() or None,
                    f.get("notes", "").strip() or None, status)
            if row:
                ex("""UPDATE expeditions SET name=?,date=?,end_date=?,location=?,distance_km=?,
                      elevation_m=?,duration_min=?,bike_id=?,companions=?,notes=?,status=?,flag=NULL
                      WHERE id=?""", vals + (xid,))
                new_id = xid
            else:
                new_id = ex("""INSERT INTO expeditions(name,date,end_date,location,distance_km,
                               elevation_m,duration_min,bike_id,companions,notes,status)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?)""", vals).lastrowid
            n = save_photos("expedition", new_id, f"{d}_{slug(name)}")
            flash(f"Saved {name}" + (f" with {n} photo{'s' if n != 1 else ''}" if n else ""))
            return redirect(url_for("expedition_view", xid=new_id))
        row = dict(id=xid, name=name, date=d, end_date=end, location=f.get("location"),
                   distance_km=f.get("distance_km"), elevation_m=f.get("elevation_m"),
                   duration_min=duration, bike_id=bike_id, companions=f.get("companions"),
                   notes=f.get("notes"), status=status, flag=None)
    elif not row:
        row = dict(id=None, name="", date=date.today().isoformat(), end_date=None, location="",
                   distance_km="", elevation_m="", duration_min=None,
                   bike_id=request.args.get("bike", type=int), companions="", notes="",
                   status="planned" if request.args.get("status") == "planned" else "completed",
                   flag=None)
    return render_template("expedition_form.html", row=row, errors=errors,
                           bikes=active_bikes(row["bike_id"]),
                           photos=photos_for("expedition", xid) if xid else [],
                           nav="expeditions")


@app.route("/expeditions/<int:xid>")
def expedition_view(xid):
    x = q1("""SELECT x.*, b.name bike FROM expeditions x
              LEFT JOIN bikes b ON b.id=x.bike_id WHERE x.id=?""", (xid,))
    if not x:
        abort(404)
    costs = q("""SELECT e.*, c.name cat, c.color FROM expenses e
                 JOIN categories c ON c.id=e.category_id
                 WHERE e.expedition_id=? ORDER BY e.date""", (xid,))
    speed = None
    if x["distance_km"] and x["duration_min"]:
        speed = x["distance_km"] / (x["duration_min"] / 60)
    return render_template("expedition_view.html", x=x, costs=costs,
                           cost_total=sum(c["amount"] for c in costs),
                           photos=photos_for("expedition", xid), speed=speed,
                           nav="expeditions")


@app.route("/expeditions/<int:xid>/delete", methods=["POST"])
def expedition_delete(xid):
    row = q1("SELECT name FROM expeditions WHERE id=?", (xid,))
    if row:
        remove_record_photos("expedition", xid)
        ex("UPDATE expenses SET expedition_id=NULL WHERE expedition_id=?", (xid,))
        ex("DELETE FROM expeditions WHERE id=?", (xid,))
        flash(f"Deleted {row['name']}")
    return redirect(url_for("expeditions"))


# --------------------------------------------------------------------------
# Settings: bikes, categories, import, data
# --------------------------------------------------------------------------
@app.route("/settings")
def settings():
    bikes = q("""SELECT b.*, (SELECT COUNT(*) FROM expenses e WHERE e.bike_id=b.id) n_exp,
                   (SELECT COUNT(*) FROM expeditions x WHERE x.bike_id=b.id) n_trips
                 FROM bikes b ORDER BY archived, sort, name""")
    cats = q("""SELECT c.*, (SELECT COUNT(*) FROM expenses e WHERE e.category_id=c.id) n_exp
                FROM categories c ORDER BY sort, name""")
    return render_template("settings.html", bikes=bikes, cats=cats, data_path=str(DATA),
                           nav="settings")


@app.route("/settings/<kind>/<action>", methods=["POST"])
@app.route("/settings/<kind>/<int:item_id>/<action>", methods=["POST"])
def settings_change(kind, action, item_id=None):
    if kind not in ("bike", "category"):
        abort(404)
    table = "bikes" if kind == "bike" else "categories"
    label = "bike" if kind == "bike" else "category"
    name = request.form.get("name", "").strip()
    try:
        if action == "add":
            if not name:
                flash(f"Type a name for the new {label}.")
            else:
                nxt = q1(f"SELECT COALESCE(MAX(sort),0)+1 n FROM {table}")["n"]
                if kind == "bike":
                    ex("INSERT INTO bikes(name,sort) VALUES(?,?)", (name, nxt))
                else:
                    ex("INSERT INTO categories(name,color,sort) VALUES(?,?,?)",
                       (name, request.form.get("color") or "#1E9E92", nxt))
                flash(f"Added {name}")
        elif action == "rename" and item_id:
            if name:
                ex(f"UPDATE {table} SET name=? WHERE id=?", (name, item_id))
                if kind == "category" and request.form.get("color"):
                    ex("UPDATE categories SET color=? WHERE id=?", (request.form["color"], item_id))
                flash(f"Renamed to {name}")
        elif action == "archive" and kind == "bike":
            ex("UPDATE bikes SET archived=1-archived WHERE id=?", (item_id,))
        elif action == "delete":
            used = q1(f"SELECT COUNT(*) n FROM expenses WHERE {'bike_id' if kind == 'bike' else 'category_id'}=?",
                      (item_id,))["n"]
            if kind == "bike":
                used += q1("SELECT COUNT(*) n FROM expeditions WHERE bike_id=?", (item_id,))["n"]
            if used:
                flash(f"That {label} is used by {used} entries, so it can't be deleted."
                      + (" Use Hide instead." if kind == "bike" else ""))
            else:
                ex(f"DELETE FROM {table} WHERE id=?", (item_id,))
                flash(f"Deleted the {label}")
    except sqlite3.IntegrityError:
        flash(f"There is already a {label} called {name}.")
    return redirect(url_for("settings"))


@app.route("/import", methods=["POST"])
def import_upload():
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith((".xlsx", ".xlsm")):
        flash("Choose an Excel (.xlsx) file to import.")
        return redirect(url_for("settings"))
    tmp = DATA / "_upload.xlsx"
    f.save(tmp)
    try:
        added, skipped, flagged = import_xlsx(tmp, db())
        msg = f"Imported {added} expenses"
        if skipped:
            msg += f", skipped {skipped} that were already here"
        if flagged:
            msg += f". {flagged} need a quick check (marked with a warning)"
        flash(msg)
    except Exception as e:
        flash(f"Couldn't read that file: {e}")
    finally:
        tmp.unlink(missing_ok=True)
    return redirect(url_for("expenses", year="all"))


def clean_text(v):
    if v is None:
        return ""
    s = re.sub(r"\s+", " ", str(v).replace("\xa0", " ")).strip()
    return s


def import_xlsx(path, conn):
    """Import a sheet shaped like: Date | Description | Store | <one column per category>.

    - Blank dates mean 'same day as the row above'.
    - A date that jumps far back (e.g. a typo'd year) is corrected and flagged.
    - Rows already present (same date, description, amount, category) are skipped.
    """
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.worksheets[0]
    head = [clean_text(c.value) for c in ws[1]]
    low = [h.lower() for h in head]
    if "date" not in low or "description" not in low:
        raise ValueError("The first row needs 'Date' and 'Description' columns.")
    i_date, i_desc = low.index("date"), low.index("description")
    i_store = low.index("store") if "store" in low else None
    skip = {"date", "description", "store", "notes", ""}
    cat_cols = [(i, h) for i, h in enumerate(head) if h.lower() not in skip]

    def one(sql, args=()):
        return conn.execute(sql, args).fetchone()

    cats = {}
    for i, h in cat_cols:
        r = one("SELECT id FROM categories WHERE lower(name)=lower(?)", (h,))
        if not r:
            n = one("SELECT COALESCE(MAX(sort),0)+1 FROM categories")[0]
            cur = conn.execute("INSERT INTO categories(name,color,sort) VALUES(?,?,?)",
                               (h, "#1E9E92", n))
            cats[i] = cur.lastrowid
        else:
            cats[i] = r[0]
    bikes = {r["name"]: r["id"] for r in conn.execute("SELECT id,name FROM bikes")}

    added = skipped = flagged = 0
    last = None
    for row in ws.iter_rows(min_row=2, values_only=True):
        desc = clean_text(row[i_desc]) if i_desc < len(row) else ""
        if not desc:
            continue
        desc = desc[0].upper() + desc[1:]
        raw = row[i_date] if i_date < len(row) else None
        flag = None
        if isinstance(raw, datetime):
            d = raw.date()
        elif isinstance(raw, date):
            d = raw
        else:
            d = None
        if d is None:
            d = last or date.today()
        elif last and (last - d).days > 60:
            try:
                fixed = d.replace(year=last.year)
            except ValueError:
                fixed = d.replace(year=last.year, day=28)
            flag = (f"The original sheet said {d.strftime('%d %b %Y')}. "
                    f"Changed to {fixed.strftime('%d %b %Y')} - please check.")
            d = fixed
        last = d
        store = clean_text(row[i_store]) if i_store is not None and i_store < len(row) else ""
        store = re.sub(r"(?i)decathalon", "Decathlon", store) or None
        bike_id = None
        for bname, bid in bikes.items():
            if bname and bname.casefold() in desc.casefold():
                bike_id = bid
                break
        for i, _h in cat_cols:
            v = row[i] if i < len(row) else None
            if isinstance(v, (int, float)) and v > 0:
                dup = one("SELECT 1 FROM expenses WHERE date=? AND description=? AND amount=? "
                          "AND category_id=?", (d.isoformat(), desc, float(v), cats[i]))
                if dup:
                    skipped += 1
                    continue
                conn.execute("""INSERT INTO expenses(date,description,store,category_id,amount,
                                bike_id,flag) VALUES(?,?,?,?,?,?,?)""",
                             (d.isoformat(), desc, store, cats[i], float(v), bike_id, flag))
                added += 1
                flagged += 1 if flag else 0
    conn.commit()
    return added, skipped, flagged


# --------------------------------------------------------------------------
# Strava archive import
# --------------------------------------------------------------------------
GENERIC_WORDS = {"brm", "ride", "the", "of", "and", "to", "in", "a", "km", "k",
                 "2025", "2026", "2027", "2028"}
RIDE_TYPES = {"Ride", "Gravel Ride", "Mountain Bike Ride", "E-Bike Ride"}


def strava_parse(csv_text):
    """Read Strava's activities.csv into a list of simple dicts (times converted to India time)."""
    rows = list(csv.reader(io.StringIO(csv_text)))
    if not rows:
        raise ValueError("That file is empty.")
    h = rows[0]

    def first(name):
        return h.index(name) if name in h else None

    def last(name):
        idx = [i for i, x in enumerate(h) if x == name]
        return idx[-1] if idx else None

    need = {"id": first("Activity ID"), "date": first("Activity Date"), "name": first("Activity Name"),
            "type": first("Activity Type")}
    if None in need.values():
        raise ValueError("This doesn't look like Strava's activities.csv.")
    ix = dict(need, desc=first("Activity Description"), elapsed=last("Elapsed Time"),
              dist=last("Distance"), moving=first("Moving Time"), climb=first("Elevation Gain"),
              media=first("Media"))

    def cell(r, key):
        i = ix.get(key)
        return r[i].strip() if i is not None and i < len(r) else ""

    def number(r, key):
        try:
            return float(cell(r, key))
        except ValueError:
            return None

    acts = []
    for r in rows[1:]:
        if not r or not cell(r, "id"):
            continue
        raw = cell(r, "date")
        start = None
        for fmt in ("%b %d, %Y, %I:%M:%S %p", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
            try:
                start = datetime.strptime(raw, fmt) + IST
                break
            except ValueError:
                continue
        if start is None:
            continue
        dist, moving, elapsed = number(r, "dist"), number(r, "moving"), number(r, "elapsed")
        acts.append(dict(
            id=cell(r, "id"), name=cell(r, "name"), type=cell(r, "type"), start=start,
            desc=cell(r, "desc"),
            km=round(dist / 1000, 2) if dist is not None else None,
            climb=round(number(r, "climb"), 0) if number(r, "climb") is not None else None,
            moving_min=round(moving / 60) if moving else None,
            elapsed_min=round(elapsed / 60) if elapsed else None,
            media=[m.strip() for m in cell(r, "media").split("|") if m.strip()]))
    return acts


def strava_open(path):
    """Return (activities, zipfile-or-None, folder-inside-zip)."""
    path = Path(path)
    if path.suffix.lower() == ".zip":
        z = zipfile.ZipFile(path)
        member = next((n for n in z.namelist() if n.lower().endswith("activities.csv")), None)
        if not member:
            raise ValueError("I couldn't find activities.csv inside that zip.")
        base = member[: -len("activities.csv")]
        return strava_parse(z.read(member).decode("utf-8-sig")), z, base
    return strava_parse(path.read_text(encoding="utf-8-sig")), None, ""


def media_in_zip(z, base, media):
    if z is None:
        return []
    names = {n.lower(): n for n in z.namelist()}
    return [names[(base + m).lower()] for m in media if (base + m).lower() in names]


def strava_tokens(text):
    t = (text or "").lower()
    t = re.sub(r"(\d+)\s*km?\b", r"\1k", t)
    return set(re.findall(r"[a-z]+|\d+k", t)) - GENERIC_WORDS


def match_score(x, a):
    """How well does Strava ride `a` fit expedition `x`? 0 means not at all."""
    if a["type"] not in RIDE_TYPES:
        return 0
    tx, ta = strava_tokens(x["name"]), strava_tokens(a["name"])
    nums = {t for t in tx if re.fullmatch(r"\d+k", t)}
    words = tx - nums
    shared = words & ta
    num_ok = bool(nums & ta)
    if nums and not num_ok:
        return 0
    if not nums and not shared:
        return 0
    days = (a["start"].date() - datetime.strptime(x["date"], "%Y-%m-%d").date()).days
    lo, hi = (-3, 60) if x["flag"] else (-3, 3)
    if not lo <= days <= hi:
        return 0
    if nums and a["km"]:
        nominal = int(next(iter(nums))[:-1])
        if abs(a["km"] - nominal) / nominal > 0.12:
            return 0
    return 3 * num_ok + 2 * len(shared) + 1


def strava_plan(acts, z, base):
    """Work out which Strava rides belong to which expeditions, and which others are worth adding."""
    known = {r[0] for r in q("SELECT strava_id FROM expeditions WHERE strava_id IS NOT NULL")}
    exps = [dict(r) for r in q("SELECT * FROM expeditions WHERE status='completed' ORDER BY date")]
    cands = []
    for x in exps:
        for a in acts:
            sc = match_score(x, a)
            if sc >= 4:
                cands.append((sc, a["km"] or 0, x["id"], a["id"]))
    cands.sort(reverse=True)
    used_x, used_a, best = set(), set(), {}
    for sc, _km, xid, aid in cands:
        if xid in used_x or aid in used_a:
            continue
        used_x.add(xid)
        used_a.add(aid)
        best[xid] = aid
    by_id = {a["id"]: a for a in acts}
    matches = []
    for x in exps:
        aid = best.get(x["id"])
        if not aid:
            continue
        a = by_id[aid]
        alts = [by_id[c[3]] for c in cands if c[2] == x["id"] and c[3] != aid]
        placeholder = bool(x["flag"])
        matches.append(dict(x=x, a=a, alts=alts, photos=len(media_in_zip(z, base, a["media"])),
                            done=x["strava_id"] == aid, placeholder=placeholder,
                            checked=(x["strava_id"] != aid) and (placeholder or
                                    abs((a["start"].date() - datetime.strptime(x["date"], "%Y-%m-%d").date()).days) <= 1)))
    used_all = set(used_a) | known
    others = []
    for a in acts:
        if a["id"] in used_all or a["type"] not in RIDE_TYPES:
            continue
        has_photos = bool(media_in_zip(z, base, a["media"])) if z else bool(a["media"])
        if (a["km"] or 0) >= 100 or has_photos:
            others.append(dict(a=a, photos=len(media_in_zip(z, base, a["media"])), checked=has_photos))
    others.sort(key=lambda o: o["a"]["start"], reverse=True)
    return matches, others


def import_media(z, base, names, kind, ref_id, label):
    """Copy photos out of the Strava zip into the record's photo folder."""
    if z is None or not names:
        return 0
    folder = record_folder(kind, ref_id)
    n = 0
    for member in names:
        ext = Path(member).suffix.lower()
        if ext not in IMAGE_EXT:
            continue
        if folder is None:
            parent = "expenses" if kind == "expense" else "expeditions"
            folder = PHOTOS / parent / f"{label}_{ref_id}"
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / Path(member).name
        if dest.exists():
            continue
        dest.write_bytes(z.read(member))
        dest = tidy_image(dest)
        ex("INSERT INTO photos(kind,ref_id,path) VALUES(?,?,?)",
           (kind, ref_id, dest.relative_to(PHOTOS).as_posix()))
        n += 1
    return n


def ride_end_date(a):
    if a["elapsed_min"]:
        end = (a["start"] + timedelta(minutes=a["elapsed_min"])).date()
        if end > a["start"].date():
            return end.isoformat()
    return None


@app.route("/strava", methods=["GET", "POST"])
def strava():
    if request.method == "GET":
        return render_template("strava.html", nav="expeditions")
    f = request.files.get("archive")
    if not f or not f.filename.lower().endswith((".zip", ".csv")):
        flash("Choose the Strava .zip you downloaded (or just activities.csv).")
        return redirect(url_for("strava"))
    STRAVA_DIR.mkdir(parents=True, exist_ok=True)
    for old in STRAVA_DIR.glob("upload.*"):
        old.unlink()
    dest = STRAVA_DIR / ("upload.zip" if f.filename.lower().endswith(".zip") else "upload.csv")
    f.save(dest)
    try:
        acts, z, base = strava_open(dest)
        matches, others = strava_plan(acts, z, base)
    except Exception as e:
        flash(f"Couldn't read that file: {e}")
        return redirect(url_for("strava"))
    finally:
        try:
            z.close()
        except Exception:
            pass
    return render_template("strava_preview.html", matches=matches, others=others,
                           total=len(acts), has_zip=dest.suffix == ".zip", nav="expeditions")


@app.route("/strava/apply", methods=["POST"])
def strava_apply():
    files = list(STRAVA_DIR.glob("upload.*")) if STRAVA_DIR.exists() else []
    if not files:
        flash("The upload expired. Please choose the Strava file again.")
        return redirect(url_for("strava"))
    acts, z, base = strava_open(files[0])
    by_id = {a["id"]: a for a in acts}
    updated = created = photos = 0
    for pair in request.form.getlist("match"):
        xid, aid = pair.split(":")
        a, x = by_id.get(aid), q1("SELECT * FROM expeditions WHERE id=?", (int(xid),))
        if not a or not x:
            continue
        placeholder = bool(x["flag"])
        notes = x["notes"] or a["desc"] or None
        ex("""UPDATE expeditions SET date=?, end_date=?, status='completed', flag=NULL,
              distance_km=?, elevation_m=?, duration_min=?, elapsed_min=?, notes=?, strava_id=?
              WHERE id=?""",
           (a["start"].date().isoformat(), ride_end_date(a),
            a["km"] if (x["distance_km"] is None or placeholder) else x["distance_km"],
            a["climb"] if (x["elevation_m"] is None or placeholder) else x["elevation_m"],
            a["moving_min"] if x["duration_min"] is None else x["duration_min"],
            a["elapsed_min"], notes, a["id"], x["id"]))
        photos += import_media(z, base, media_in_zip(z, base, a["media"]), "expedition", x["id"],
                               f"{a['start'].date().isoformat()}_{slug(x['name'])}")
        updated += 1
    for aid in request.form.getlist("new"):
        a = by_id.get(aid)
        if not a:
            continue
        new_id = ex("""INSERT INTO expeditions(name,date,end_date,distance_km,elevation_m,duration_min,
                       elapsed_min,notes,status,strava_id) VALUES(?,?,?,?,?,?,?,?,'completed',?)""",
                    (a["name"], a["start"].date().isoformat(), ride_end_date(a), a["km"], a["climb"],
                     a["moving_min"], a["elapsed_min"], a["desc"] or None, a["id"])).lastrowid
        photos += import_media(z, base, media_in_zip(z, base, a["media"]), "expedition", new_id,
                               f"{a['start'].date().isoformat()}_{slug(a['name'])}")
        created += 1
    if z:
        z.close()
    for old in STRAVA_DIR.glob("upload.*"):
        old.unlink()
    flash(f"Strava import done: {updated} expedition{'s' if updated != 1 else ''} updated, "
          f"{created} added, {photos} photo{'s' if photos != 1 else ''} copied.")
    return redirect(url_for("expeditions"))


# --------------------------------------------------------------------------
# Backup and handover
# --------------------------------------------------------------------------
SKIP_DIRS = {".venv", "__pycache__", "exports", "trash", "_strava", ".git"}


def where_to_save():
    desk = Path.home() / "Desktop"
    return desk if desk.exists() else BASE.parent


def build_zip(out_path, with_app):
    """with_app=False: just the data (a backup). with_app=True: the app plus the data, ready to hand over."""
    snap = DATA / "_snapshot.db"
    snap.unlink(missing_ok=True)
    src, dst = connect(), sqlite3.connect(snap)
    src.backup(dst)               # a consistent copy, even while the app is running
    dst.close()
    src.close()

    def add(z, path, arc):
        zi = zipfile.ZipInfo.from_file(path, arc)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = (0o755 if str(arc).endswith(".command") else 0o644) << 16
        z.writestr(zi, Path(path).read_bytes())

    prefix = "CrankLog/" if with_app else ""
    count = 0
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        if with_app:
            for p in sorted(BASE.rglob("*")):
                parts = p.relative_to(BASE).parts
                if not p.is_file() or any(x in SKIP_DIRS for x in parts):
                    continue
                if parts[0] in ("data", "import"):   # data is added below; the starter sheet isn't needed
                    continue
                add(z, p, prefix + "/".join(parts))
        add(z, snap, prefix + "data/cranklog.db")
        for p in sorted(PHOTOS.rglob("*")):
            if p.is_file():
                add(z, p, prefix + "data/photos/" + "/".join(p.relative_to(PHOTOS).parts))
                count += 1
    snap.unlink(missing_ok=True)
    return count


def reveal(path):
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", "-R", str(path)])
        elif sys.platform == "win32":
            subprocess.run(["explorer", f"/select,{path}"])
    except Exception:
        pass


@app.route("/backup", methods=["POST"])
def backup():
    with_app = request.form.get("kind") == "handover"
    stamp = datetime.now().strftime("%Y-%m-%d")
    name = f"CrankLog_for_Mac_{stamp}.zip" if with_app else f"CrankLog_backup_{stamp}.zip"
    out = where_to_save() / name
    try:
        n = build_zip(out, with_app)
    except Exception as e:
        flash(f"Couldn't make the file: {e}")
        return redirect(url_for("settings"))
    size = out.stat().st_size / (1024 * 1024)
    flash(f"Saved {name} ({size:.1f} MB, {n} photos) in {out.parent}")
    reveal(out)
    return redirect(url_for("settings"))


# --------------------------------------------------------------------------
# Excel export
# --------------------------------------------------------------------------
INR_FMT = '[>=10000000]"₹"##\\,##\\,##\\,##0;[>=100000]"₹"##\\,##\\,##0;"₹"##,##0'


def build_workbook():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter as L

    wb = Workbook()
    FONT = "Arial"
    f_base = Font(name=FONT, size=10)
    f_bold = Font(name=FONT, size=10, bold=True)
    f_head = Font(name=FONT, size=10, bold=True, color="FFFFFF")
    f_link = Font(name=FONT, size=10, color="0563C1", underline="single")
    f_title = Font(name=FONT, size=16, bold=True, color="10272C")
    f_input = Font(name=FONT, size=10, bold=True, color="0000FF")
    f_note = Font(name=FONT, size=9, italic=True, color="5E7378")
    fill_head = PatternFill("solid", fgColor="10272C")
    fill_total = PatternFill("solid", fgColor="E3EEEC")
    thin = Side(style="thin", color="C9D6D4")
    top_line = Border(top=Side(style="medium", color="10272C"))

    def text_safe_cell(ws, row, column, value):
        cell = ws.cell(row=row, column=column, value=value)
        if isinstance(value, str):
            cell.data_type = "s"
        return cell

    def header(ws, row, labels, start=1):
        for i, lab in enumerate(labels):
            c = text_safe_cell(ws, row, start + i, lab)
            c.font, c.fill = f_head, fill_head
            c.alignment = Alignment(horizontal="left" if i == 0 else "center",
                                    vertical="center", wrap_text=True)

    def key_of(name, d):
        return f"{name} ({datetime.strptime(d, '%Y-%m-%d'):%d-%b-%Y})"

    cats = categories()
    bikes = q("SELECT * FROM bikes ORDER BY sort, name")
    exp_rows = q("""SELECT e.*, c.name cat, b.name bike, x.name xname, x.date xdate
                    FROM expenses e JOIN categories c ON c.id=e.category_id
                    LEFT JOIN bikes b ON b.id=e.bike_id
                    LEFT JOIN expeditions x ON x.id=e.expedition_id
                    ORDER BY e.date, e.id""")
    trip_rows = q("""SELECT x.*, b.name bike FROM expeditions x
                     LEFT JOIN bikes b ON b.id=x.bike_id ORDER BY x.date, x.id""")
    n_exp = max(len(exp_rows) + 1, 2)      # last data row on Expenses
    n_trip = max(len(trip_rows) + 1, 2)

    # ---- Expenses -------------------------------------------------------
    ws = wb.active
    ws.title = "Expenses"
    header(ws, 1, ["Date", "Description", "Store", "Category", "Bike", "Amount",
                   "Expedition", "Photos", "Notes"])
    for r, e in enumerate(exp_rows, start=2):
        vals = [datetime.strptime(e["date"], "%Y-%m-%d"), e["description"], e["store"],
                e["cat"], e["bike"], e["amount"],
                key_of(e["xname"], e["xdate"]) if e["xname"] else None, None,
                " ".join(filter(None, [e["notes"], e["flag"]])) or None]
        for c, v in enumerate(vals, start=1):
            cell = text_safe_cell(ws, r, c, v)
            cell.font = f_base
        ws.cell(row=r, column=1).number_format = "DD-MMM-YYYY"
        ws.cell(row=r, column=6).number_format = INR_FMT
        folder = record_folder("expense", e["id"])
        if folder:
            n = q1("SELECT COUNT(*) n FROM photos WHERE kind='expense' AND ref_id=?", (e["id"],))["n"]
            cell = ws.cell(row=r, column=8, value=f"Open folder ({n})")
            cell.hyperlink = folder.as_uri()
            cell.font = f_link
    tr = n_exp + 2
    ws.cell(row=tr, column=1, value="Total of the rows you can see").font = f_bold
    c = ws.cell(row=tr, column=6, value=f"=SUBTOTAL(109,F2:F{n_exp})")
    c.font, c.number_format = f_bold, INR_FMT
    for col in range(1, 10):
        ws.cell(row=tr, column=col).fill = fill_total
        ws.cell(row=tr, column=col).border = top_line
    for col, w in zip("ABCDEFGHI", [13, 44, 22, 13, 16, 14, 36, 17, 40]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:I{n_exp}"
    ws.row_dimensions[1].height = 22

    # ---- Expeditions ----------------------------------------------------
    wx = wb.create_sheet("Expeditions")
    header(wx, 1, ["Date", "End date", "Status", "Expedition", "Location", "Bike", "Distance (km)",
                   "Climb (m)", "Moving time (h:mm)", "Elapsed time (h:mm)", "Avg speed (km/h)",
                   "Companions", "Linked costs", "Photos", "Notes", "Key"])
    for r, t in enumerate(trip_rows, start=2):
        vals = [datetime.strptime(t["date"], "%Y-%m-%d"),
                datetime.strptime(t["end_date"], "%Y-%m-%d") if t["end_date"] else None,
                "Planned" if t["status"] == "planned" else "Completed",
                t["name"], t["location"], t["bike"], t["distance_km"], t["elevation_m"],
                (t["duration_min"] / 1440) if t["duration_min"] else None,
                (t["elapsed_min"] / 1440) if t["elapsed_min"] else None,
                f'=IF(AND(ISNUMBER(I{r}),I{r}>0,ISNUMBER(G{r})),G{r}/(I{r}*24),"")',
                t["companions"],
                f"=SUMIFS(Expenses!$F$2:$F${n_exp},Expenses!$G$2:$G${n_exp},P{r})",
                None, " ".join(filter(None, [t["notes"], t["flag"]])) or None,
                key_of(t["name"], t["date"])]
        for c, v in enumerate(vals, start=1):
            cell = (wx.cell(row=r, column=c, value=v) if c in (11, 13)
                    else text_safe_cell(wx, r, c, v))
            cell.font = f_base
        wx.cell(row=r, column=1).number_format = "DD-MMM-YYYY"
        wx.cell(row=r, column=2).number_format = "DD-MMM-YYYY"
        wx.cell(row=r, column=7).number_format = "#,##0.0"
        wx.cell(row=r, column=8).number_format = "#,##0"
        wx.cell(row=r, column=9).number_format = "[h]:mm"
        wx.cell(row=r, column=10).number_format = "[h]:mm"
        wx.cell(row=r, column=11).number_format = "0.0"
        wx.cell(row=r, column=13).number_format = INR_FMT
        wx.cell(row=r, column=16).font = Font(name=FONT, size=9, color="8A9A9D")
        folder = record_folder("expedition", t["id"])
        if folder:
            n = q1("SELECT COUNT(*) n FROM photos WHERE kind='expedition' AND ref_id=?", (t["id"],))["n"]
            cell = wx.cell(row=r, column=14, value=f"Open folder ({n})")
            cell.hyperlink = folder.as_uri()
            cell.font = f_link
    for col, w in zip("ABCDEFGHIJKLMNOP", [13, 13, 12, 34, 24, 16, 14, 11, 14, 14, 15, 24, 14, 17, 50, 34]):
        wx.column_dimensions[col].width = w
    wx.freeze_panes = "A2"
    wx.auto_filter.ref = f"A1:P{n_trip}"
    wx.row_dimensions[1].height = 32

    # ---- Summary --------------------------------------------------------
    sm = wb.create_sheet("Summary", 0)
    years = sorted(all_years()) or [date.today().year]
    latest = years[-1]
    sm["A1"], sm["A1"].font = "CrankLog summary", f_title
    sm["A2"] = f"Exported {datetime.now():%d %b %Y, %H:%M}. Every number below is a formula over the Expenses and Expeditions sheets."
    sm["A3"] = f"Photos are stored in: {PHOTOS}"
    sm["A2"].font = sm["A3"].font = f_note

    rng = lambda col: f"Expenses!${col}$2:${col}${n_exp}"
    dates, amts = rng("A"), rng("F")

    # Table 1: category x year
    r0 = 5
    sm.cell(row=r0, column=1, value="Spend by category").font = Font(name=FONT, size=12, bold=True)
    hr = r0 + 1
    header(sm, hr, ["Category"] + years + ["All years"])
    for i, ccat in enumerate(cats):
        r = hr + 1 + i
        text_safe_cell(sm, r, 1, ccat["name"]).font = f_base
        for j in range(len(years)):
            col = L(2 + j)
            f = (f'=SUMIFS({amts},{rng("D")},$A{r},{dates},">="&DATE({col}${hr},1,1),'
                 f'{dates},"<="&DATE({col}${hr},12,31))')
            c = sm.cell(row=r, column=2 + j, value=f)
            c.font, c.number_format = f_base, INR_FMT
        c = sm.cell(row=r, column=2 + len(years), value=f"=SUM(B{r}:{L(1 + len(years))}{r})")
        c.font, c.number_format = f_bold, INR_FMT
    cat_total_row = hr + 1 + len(cats)
    sm.cell(row=cat_total_row, column=1, value="Total").font = f_bold
    for j in range(len(years) + 1):
        col = L(2 + j)
        c = sm.cell(row=cat_total_row, column=2 + j,
                    value=f"=SUM({col}{hr + 1}:{col}{cat_total_row - 1})")
        c.font, c.number_format = f_bold, INR_FMT
    for col in range(1, 3 + len(years)):
        sm.cell(row=cat_total_row, column=col).fill = fill_total
        sm.cell(row=cat_total_row, column=col).border = top_line

    # Table 2: bike x year
    r0 = cat_total_row + 3
    sm.cell(row=r0, column=1, value="Spend by bike").font = Font(name=FONT, size=12, bold=True)
    hb = r0 + 1
    header(sm, hb, ["Bike"] + years + ["All years"])
    for i, b in enumerate(bikes):
        r = hb + 1 + i
        text_safe_cell(sm, r, 1, b["name"]).font = f_base
        for j in range(len(years)):
            col = L(2 + j)
            f = (f'=SUMIFS({amts},{rng("E")},$A{r},{dates},">="&DATE({col}${hb},1,1),'
                 f'{dates},"<="&DATE({col}${hb},12,31))')
            c = sm.cell(row=r, column=2 + j, value=f)
            c.font, c.number_format = f_base, INR_FMT
        c = sm.cell(row=r, column=2 + len(years), value=f"=SUM(B{r}:{L(1 + len(years))}{r})")
        c.font, c.number_format = f_bold, INR_FMT
    nb = hb + 1 + len(bikes)
    sm.cell(row=nb, column=1, value="No bike tagged").font = f_base
    for j in range(len(years) + 1):
        col = L(2 + j)
        f = f"={col}{cat_total_row}-SUM({col}{hb + 1}:{col}{nb - 1})" if bikes else f"={col}{cat_total_row}"
        c = sm.cell(row=nb, column=2 + j, value=f)
        c.font, c.number_format = f_base, INR_FMT

    # Table 3: expeditions by year (distance and climb count completed ones only)
    r0 = nb + 3
    sm.cell(row=r0, column=1, value="Expeditions by year").font = Font(name=FONT, size=12, bold=True)
    he = r0 + 1
    header(sm, he, ["Year", "Completed", "Planned", "Distance (km)", "Climb (m)", "Linked costs"])
    xd = f"Expeditions!$A$2:$A${n_trip}"
    xs = f"Expeditions!$C$2:$C${n_trip}"
    for i, y in enumerate(years):
        r = he + 1 + i
        sm.cell(row=r, column=1, value=y).font = f_bold
        crit = f'{xd},">="&DATE($A{r},1,1),{xd},"<="&DATE($A{r},12,31)'
        forms = [f'=COUNTIFS({crit},{xs},"Completed")',
                 f'=COUNTIFS({crit},{xs},"Planned")',
                 f'=SUMIFS(Expeditions!$G$2:$G${n_trip},{crit},{xs},"Completed")',
                 f'=SUMIFS(Expeditions!$H$2:$H${n_trip},{crit},{xs},"Completed")',
                 f"=SUMIFS(Expeditions!$M$2:$M${n_trip},{crit})"]
        fmts = ["0", "0", "#,##0.0", "#,##0", INR_FMT]
        for j, (f, nf) in enumerate(zip(forms, fmts)):
            c = sm.cell(row=r, column=2 + j, value=f)
            c.font, c.number_format = f_base, nf
        sm.cell(row=r, column=1).alignment = Alignment(horizontal="left")

    # Table 4: month by month for a year you can change
    r0 = he + len(years) + 4
    sm.cell(row=r0, column=1, value="Month by month for year:").font = Font(name=FONT, size=12, bold=True)
    yc = sm.cell(row=r0, column=2, value=latest)
    yc.font = f_input
    yc.alignment = Alignment(horizontal="left")
    sm.cell(row=r0, column=3, value="(type another year in the blue cell)").font = f_note
    hm_ = r0 + 1
    header(sm, hm_, ["Month"] + [c["name"] for c in cats] + ["Total"])
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    for m in range(12):
        r = hm_ + 1 + m
        sm.cell(row=r, column=1, value=months[m]).font = f_base
        for j in range(len(cats)):
            col = L(2 + j)
            f = (f'=SUMIFS({amts},{rng("D")},{col}${hm_},{dates},">="&DATE($B${r0},{m + 1},1),'
                 f'{dates},"<"&DATE($B${r0},{m + 2},1))')
            c = sm.cell(row=r, column=2 + j, value=f)
            c.font, c.number_format = f_base, INR_FMT
        c = sm.cell(row=r, column=2 + len(cats), value=f"=SUM(B{r}:{L(1 + len(cats))}{r})")
        c.font, c.number_format = f_bold, INR_FMT
    mt = hm_ + 13
    sm.cell(row=mt, column=1, value="Total").font = f_bold
    for j in range(len(cats) + 1):
        col = L(2 + j)
        c = sm.cell(row=mt, column=2 + j, value=f"=SUM({col}{hm_ + 1}:{col}{mt - 1})")
        c.font, c.number_format = f_bold, INR_FMT
    for col in range(1, 3 + len(cats)):
        sm.cell(row=mt, column=col).fill = fill_total
        sm.cell(row=mt, column=col).border = top_line
    sm.column_dimensions["A"].width = 24
    for j in range(2, 12):
        sm.column_dimensions[L(j)].width = 16
    sm.sheet_view.showGridLines = False
    return wb


@app.route("/export")
def export():
    wb = build_workbook()
    EXPORTS.mkdir(parents=True, exist_ok=True)
    name = f"CrankLog_{datetime.now():%Y-%m-%d_%H%M}.xlsx"
    path = EXPORTS / name
    wb.save(path)
    return send_file(path, as_attachment=True, download_name=name)


# --------------------------------------------------------------------------
# Housekeeping
# --------------------------------------------------------------------------
@app.route("/ping")
def ping():
    return "cranklog"


@app.route("/quit", methods=["POST"])
def quit_app():
    threading.Timer(0.6, lambda: os._exit(0)).start()
    return render_template("quit.html", nav="")


@app.errorhandler(404)
def not_found(_e):
    return render_template("message.html", title="Not found",
                           text="That page doesn't exist. It may have been deleted.", nav=""), 404


if __name__ == "__main__":
    init_db()
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    try:
        from flask import cli
        cli.show_server_banner = lambda *a, **k: None
    except Exception:
        pass
    print("\n  CrankLog is running at http://127.0.0.1:%d" % PORT)
    print("  Keep this window open while you use it.")
    print("  To stop: click 'Quit CrankLog' in the app, or close this window.\n")
    app.run(host="127.0.0.1", port=PORT, threaded=True, debug=False)
