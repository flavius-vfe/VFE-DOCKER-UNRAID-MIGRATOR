import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location("backup_test_app",Path(__file__).parents[1]/"app.py")
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
class BackupTests(unittest.TestCase):
    def test_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"sample"
            p.write_bytes(b"abc")
            self.assertEqual(m.backup_digest(p),"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
    def test_active_recovery_blocks_migration(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m,"DATA_DIR",Path(tmp)):
            m.backup_save({"id":"test","status":"recovery_required","created_at":"now"})
            self.assertTrue(m.backup_active())
            self.assertTrue(m.active_source_job())
