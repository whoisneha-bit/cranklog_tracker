import io
import re
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from flask import render_template
from openpyxl import load_workbook

import app as cranklog


class FormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.current = {"method": attrs.get("method", "get").lower(), "tokens": []}
            self.forms.append(self.current)
        elif tag == "input" and self.current is not None and attrs.get("name") == "csrf_token":
            self.current["tokens"].append(attrs.get("value"))

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        data = Path(self.directory.name)
        paths = patch.multiple(
            cranklog,
            DATA=data,
            DB_PATH=data / "cranklog.db",
            PHOTOS=data / "photos",
            EXPORTS=data / "exports",
            TRASH=data / "trash",
            IMPORT_FILE=data / "missing.xlsx",
        )
        paths.start()
        self.addCleanup(paths.stop)
        cranklog.init_db()
        with cranklog.app.app_context():
            cranklog.ex("INSERT INTO bikes(name, sort) VALUES ('Test bike', 0)")
        cranklog.app.config["TESTING"] = True
        self.client = cranklog.app.test_client()

    def token(self):
        response = self.client.get("/settings")
        self.assertEqual(response.status_code, 200)
        match = re.search(r'<meta name="csrf-token" content="([^"]+)">', response.get_data(as_text=True))
        self.assertIsNotNone(match)
        return match.group(1)

    def test_only_local_hosts_are_accepted(self):
        for host in ("127.0.0.1:5757", "localhost:5757"):
            self.assertEqual(self.client.get("/ping", headers={"Host": host}).status_code, 200)
        for host in ("attacker.example:5757", "localhost.attacker.example:5757",
                     "127.0.0.1:9999"):
            self.assertEqual(self.client.get("/ping", headers={"Host": host}).status_code, 403)

    def test_writes_require_session_token_and_reject_cross_origin(self):
        token = self.token()
        url = "/settings/bike/add"
        for data, headers in (
            ({"name": "No token"}, {}),
            ({"name": "Wrong token", "csrf_token": "wrong"}, {}),
            ({"name": "Foreign origin", "csrf_token": token}, {"Origin": "https://evil.example"}),
            ({"name": "Other port", "csrf_token": token}, {"Origin": "http://localhost:9999"}),
            ({"name": "Null origin", "csrf_token": token}, {"Origin": "null"}),
        ):
            self.assertEqual(self.client.post(url, data=data, headers=headers).status_code, 403)
        response = self.client.post(url, data={"name": "Local bike", "csrf_token": token},
                                    headers={"Origin": "http://localhost"})
        self.assertEqual(response.status_code, 302)
        with cranklog.app.app_context():
            names = [row["name"] for row in cranklog.q("SELECT name FROM bikes")]
        self.assertIn("Local bike", names)
        self.assertNotIn("No token", names)
        self.assertNotIn("Foreign origin", names)
        other_client = cranklog.app.test_client()
        self.assertEqual(other_client.post(url, data={"name": "Other", "csrf_token": token}).status_code, 403)

    def test_photo_delete_accepts_token_header(self):
        token = self.token()
        with cranklog.app.app_context():
            cranklog.ex("INSERT INTO photos(kind, ref_id, path) VALUES ('expense', 1, 'sample.jpg')")
        self.assertEqual(self.client.post("/photo/1/delete").status_code, 403)
        self.assertEqual(self.client.post("/photo/1/delete", headers={"X-CSRF-Token": token}).status_code, 200)
        with cranklog.app.app_context():
            self.assertIsNone(cranklog.q1("SELECT id FROM photos WHERE id=1"))

    def test_multipart_expense_form_still_saves(self):
        response = self.client.post(
            "/expenses/new",
            data={"csrf_token": self.token(), "date": "2026-01-01",
                  "description": "Tyre", "amount": "500", "category_id": "1"},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 302)
        with cranklog.app.app_context():
            self.assertIsNotNone(cranklog.q1("SELECT id FROM expenses WHERE description='Tyre'"))

    def test_post_forms_include_security_token(self):
        with cranklog.app.app_context():
            cranklog.ex("INSERT INTO expeditions(name, date, status) VALUES ('Ride', '2000-01-01', 'planned')")
            cranklog.ex("INSERT INTO expenses(date, description, category_id, amount) "
                        "VALUES ('2000-01-01', 'Expense', 1, 10)")
            cranklog.ex("INSERT INTO photos(kind, ref_id, path) VALUES ('expense', 1, 'expense.jpg')")
            cranklog.ex("INSERT INTO photos(kind, ref_id, path) VALUES ('expedition', 1, 'ride.jpg')")
        token = self.token()
        pages = ["/", "/settings", "/expenses", "/expenses/new", "/expenses/1/edit",
                 "/expeditions", "/expeditions/new", "/expeditions/1/edit",
                 "/expeditions/1", "/strava"]
        html_pages = []
        for path in pages:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            html_pages.append(response.get_data(as_text=True))
        with cranklog.app.test_request_context("/strava"):
            html_pages.append(render_template("strava_preview.html", total=0, has_zip=False,
                                              matches=[], others=[]))
        count = 0
        for html in html_pages:
            parser = FormParser()
            parser.feed(html)
            for form in parser.forms:
                if form["method"] == "post":
                    count += 1
                    self.assertEqual(len(form["tokens"]), 1)
                    self.assertTrue(form["tokens"][0])
        self.assertGreater(count, 20)
        self.assertTrue(token)

    def test_workbook_untrusted_strings_remain_text_and_formulas_work(self):
        formula = "=1+2"
        with cranklog.app.app_context():
            cranklog.ex("UPDATE bikes SET name=? WHERE id=1", (formula,))
            cranklog.ex("UPDATE categories SET name=? WHERE id=1", (formula,))
            cranklog.ex("INSERT INTO expeditions(name, date, location, bike_id, companions, notes) "
                        "VALUES (?, '2026-01-01', ?, 1, ?, ?)", (formula,) * 4)
            cranklog.ex("INSERT INTO expenses(date, description, store, category_id, amount, bike_id, "
                        "expedition_id, notes) VALUES ('2026-01-01', ?, ?, 1, 10, 1, 1, ?)",
                        (formula,) * 3)
        response = self.client.get("/export")
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(io.BytesIO(response.data))
        response.close()
        expenses = workbook["Expenses"]
        trips = workbook["Expeditions"]
        for address in ("B2", "C2", "D2", "E2", "G2", "I2"):
            self.assertEqual(expenses[address].data_type, "s", address)
            self.assertTrue(expenses[address].value.startswith(formula), address)
        for address in ("D2", "E2", "F2", "L2", "O2", "P2"):
            self.assertEqual(trips[address].data_type, "s", address)
            self.assertTrue(trips[address].value.startswith(formula), address)
        self.assertEqual(trips["K2"].data_type, "f")
        self.assertEqual(trips["M2"].data_type, "f")
        summary_cells = [cell for row in workbook["Summary"] for cell in row if cell.value == formula]
        self.assertGreaterEqual(len(summary_cells), 3)
        self.assertTrue(all(cell.data_type == "s" for cell in summary_cells))
        self.assertEqual(expenses["F4"].data_type, "f")


if __name__ == "__main__":
    unittest.main()
