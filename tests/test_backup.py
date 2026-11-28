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

    def test_folder_components(self):
        self.assertEqual(m.backup_component("Tower4"),"Tower4")
        self.assertNotIn("/",m.backup_component("../escape"))
    def test_verify_detects_corruption(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            (p/"container.json").write_text("{}")
            manifest={"format":"vfe-docker-backup","schema":2,"files":[{"name":"container.json","bytes":2,"sha256":m.backup_digest(p/"container.json")}],"mounts":[]}
            (p/"manifest.json").write_text(json.dumps(manifest))
            self.assertEqual(m.verify_backup_folder(p)["schema"],2)
            (p/"container.json").write_text("xx")
            with self.assertRaises(m.AppError):
                m.verify_backup_folder(p)
    def test_manifest_traversal_rejected(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            (p/"manifest.json").write_text(json.dumps({"format":"vfe-docker-backup","schema":2,"files":[{"name":"../escape","bytes":0,"sha256":""}]}))
            with self.assertRaises(m.AppError):
                m.verify_backup_folder(p)

    def test_restore_rejects_traversal_and_symlinks(self):
        import tarfile
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            for name,kind in [("../escape",tarfile.REGTYPE),("app/link",tarfile.SYMTYPE)]:
                archive=p/"bad.tar.gz"
                with tarfile.open(archive,"w:gz") as t:
                    info=tarfile.TarInfo(name)
                    info.type=kind
                    info.linkname="/etc"
                    t.addfile(info)
                with self.assertRaises(m.AppError):
                    m.extract_restore_archive(archive,p,"app")
