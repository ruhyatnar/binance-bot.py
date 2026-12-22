from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.restore_db import restore_database


class TestRestoreDb(unittest.TestCase):
    def test_dry_run_and_atomic_restore_with_safety_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            backup = root / "bot_audit_20261222T000000Z.db"
            target = root / "bot_audit.db"

            conn = sqlite3.connect(str(backup))
            conn.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, symbol TEXT);")
            conn.execute("INSERT INTO positions (id, symbol) VALUES (1, 'BTCUSDT');")
            conn.commit()
            conn.close()

            conn = sqlite3.connect(str(target))
            conn.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, symbol TEXT);")
            conn.execute("INSERT INTO positions (id, symbol) VALUES (99, 'OLDUSDT');")
            conn.commit()
            conn.close()

            dry = restore_database(backup, target, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["tables"], ["positions"])

            # Target unchanged on dry run
            conn = sqlite3.connect(str(target))
            self.assertEqual(conn.execute("SELECT symbol FROM positions;").fetchone()[0], "OLDUSDT")
            conn.close()

            res = restore_database(backup, target, dry_run=False, safety_backup=True)
            self.assertTrue(res["ok"])
            self.assertIsNotNone(res["safety_backup"])
            self.assertTrue(Path(str(res["safety_backup"])).is_file())

            conn = sqlite3.connect(str(target))
            self.assertEqual(conn.execute("SELECT symbol FROM positions;").fetchone()[0], "BTCUSDT")
            conn.close()


if __name__ == "__main__":
    unittest.main()
