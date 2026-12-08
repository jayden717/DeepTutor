"""Small regression cases for handoff invariants that a two-home drill cannot manufacture."""
import json
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path

from snapshot import atomic_json, recover
from snapshot_archive import decrypt, encrypt
from snapshot_data import SnapshotError, clean_rel, copy_db, settings_view


class HandoffTests(unittest.TestCase):
    def test_database_copy_includes_committed_wal(self):
        with tempfile.TemporaryDirectory() as folder:
            source, dest = (Path(folder) / n for n in ("source.db", "received.db"))
            with closing(sqlite3.connect(source)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA wal_autocheckpoint=0")
                db.execute("CREATE TABLE reviews(id INTEGER PRIMARY KEY)")
                db.commit()
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                db.execute("INSERT INTO reviews VALUES (1)")
                db.commit()
                self.assertGreater(Path(str(source) + "-wal").stat().st_size, 0)
                copy_db(source, dest)
            with closing(sqlite3.connect(dest)) as restored:
                self.assertEqual(restored.execute("SELECT * FROM reviews").fetchall(), [(1,)])

    def test_credentials_match_identity_after_recipient_reorders_profiles(self):
        sender = [{"id": "A", "api_key": "source-A", "max_tokens": 240},
                  {"id": "B", "api_key": "source-B", "max_tokens": 180}]
        local = [{"id": "B", "api_key": "receiver-B"}, {"id": "A", "api_key": "receiver-A"}]
        portable = settings_view(sender)
        self.assertNotIn("source-", json.dumps(portable))
        self.assertEqual(settings_view(portable, local), [
            {"id": "A", "api_key": "receiver-A", "max_tokens": 240},
            {"id": "B", "api_key": "receiver-B", "max_tokens": 180}])

    def test_failed_swap_recovers_original_data(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            control = home / ".deeptutor-sync"
            old = control / "history" / uuid.uuid4().hex
            old.mkdir(parents=True)
            (old / "note").write_text("original")
            atomic_json(control / "pending.json", {"operation": "import", "backup_id": old.name})
            recover(home, control)
            self.assertEqual((home / "data/note").read_text(), "original")
            self.assertFalse((control / "pending.json").exists())

    def test_rejects_unsafe_archive_names(self):
        for value in ("../data", "A/../notes", "C:/x", "/x", "a:b", "x/CON", "x/a."):
            with self.subTest(value=value), self.assertRaises(SnapshotError):
                clean_rel(value)

    def test_recipient_and_passphrase_authenticated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain, cipher = root / "plain", root / "cipher"
            plain.write_bytes(b"portable")
            encrypt(plain, cipher, "drill password", {"to": "B"})
            for i, (password, header) in enumerate([("wrong password", {"to": "B"}),
                                                   ("drill password", {"to": "A"})]):
                with self.assertRaises(SnapshotError):
                    decrypt(cipher, root / str(i), password, header)


if __name__ == "__main__":
    unittest.main()
