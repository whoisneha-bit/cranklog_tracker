import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

import app as cranklog


class PrivacyCleanupTests(unittest.TestCase):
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
            IMPORT_FILE=data / "starter.xlsx",
        )
        paths.start()
        self.addCleanup(paths.stop)

    def test_new_install_has_no_personal_defaults(self):
        cranklog.init_db()
        with cranklog.app.app_context():
            self.assertEqual(cranklog.q("SELECT * FROM bikes"), [])
            self.assertEqual(cranklog.q("SELECT * FROM expeditions"), [])

    def test_restart_preserves_existing_bikes_and_expeditions(self):
        cranklog.init_db()
        with cranklog.app.app_context():
            cranklog.ex("INSERT INTO bikes(name) VALUES ('My bike')")
            cranklog.ex("INSERT INTO expeditions(name, date) VALUES ('My ride', '2001-01-01')")
        cranklog.init_db()
        with cranklog.app.app_context():
            self.assertEqual(cranklog.q1("SELECT name FROM bikes")["name"], "My bike")
            self.assertEqual(cranklog.q1("SELECT name FROM expeditions")["name"], "My ride")

    def test_import_uses_existing_bike_names_without_seeding_a_dated_ride(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["Date", "Description", "Store", "Event Fee"])
        sheet.append([datetime(2001, 1, 1), "600K BRM on Example Cycle", "", 100])
        workbook.save(cranklog.IMPORT_FILE)

        cranklog.init_db()
        with cranklog.app.app_context():
            self.assertIsNone(cranklog.q1("SELECT id FROM expeditions WHERE status='planned'"))
            cranklog.ex("INSERT INTO bikes(name) VALUES ('Example Cycle')")
            conn = cranklog.db()
            conn.execute("DELETE FROM expenses")
            conn.commit()
            cranklog.import_xlsx(cranklog.IMPORT_FILE, conn)
            expense = cranklog.q1("SELECT bike_id FROM expenses")
            self.assertEqual(expense["bike_id"], cranklog.q1("SELECT id FROM bikes")["id"])


if __name__ == "__main__":
    unittest.main()
