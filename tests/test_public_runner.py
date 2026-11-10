import importlib.util
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from run_public import needs_admin


class AdminBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {'data_dir': self.temp.name}

    def test_entrypoint_works_with_embedded_python_path_isolation(self):
        result = subprocess.run([sys.executable, '-s', '-B', str(ROOT / 'run_public.py'), '--help'],
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        self.assertIn(b'CardParser', result.stdout)

    def test_fresh_instance_requires_password_without_creating_database(self):
        self.assertTrue(needs_admin(self.config))
        self.assertFalse((Path(self.temp.name) / 'report.db').exists())

    def test_existing_admin_is_not_reset_and_missing_admin_can_be_created(self):
        path = Path(self.temp.name) / 'report.db'
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('CREATE TABLE accounts (role TEXT)')
            conn.commit()
        self.assertTrue(needs_admin(self.config))
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("INSERT INTO accounts VALUES ('admin')")
            conn.commit()
        before = path.read_bytes()
        self.assertFalse(needs_admin(self.config))
        self.assertEqual(before, path.read_bytes())

    def test_corrupt_database_is_not_reinitialized(self):
        path = Path(self.temp.name) / 'report.db'
        path.write_bytes(b'not a database')
        with self.assertRaises(sqlite3.DatabaseError):
            needs_admin(self.config)
        self.assertEqual(path.read_bytes(), b'not a database')


if __name__ == '__main__':
    unittest.main()
