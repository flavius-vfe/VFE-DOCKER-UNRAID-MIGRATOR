"""Regression coverage for protocol-7 transaction and fencing safeguards."""
import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SPEC = importlib.util.spec_from_file_location("migrator_safety", Path(__file__).parents[1] / "app.py")
m = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(m)


class SafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for key, value in {
            "DATA_DIR": root / "data", "STATE_FILE": root / "data/state.json",
            "JOBS_DIR": root / "data/jobs", "TMP_DIR": root / "data/tmp",
            "RSYNC_DIR": root / "data/rsync", "HOST_PREFIX": root / "host",
            "SELF_CONTAINER_ID": "",
        }.items():
            p = patch.object(m, key, value)
            p.start()
            self.addCleanup(p.stop)
        (m.HOST_PREFIX / "mnt/user/appdata").mkdir(parents=True)
        self.job_id = "21cbe8b4-bfa4-48ec-863a-d5a9cc6fcebe"

    def test_symlinked_parent_rejected(self):
        external = m.DATA_DIR / "outside"
        external.mkdir(parents=True)
        (external / "important").write_text("do not delete")
        (m.HOST_PREFIX / "mnt/user/appdata/link").symlink_to(external, target_is_directory=True)
        with self.assertRaises(m.AppError):
            m.clear_destination_path("/mnt/user/appdata/link/important", is_file=True)
        self.assertEqual((external / "important").read_text(), "do not delete")

    def test_broad_and_agent_paths_rejected(self):
        for path in ["/mnt/user", "/mnt/disk1", "/mnt/user/appdata",
                     "/mnt/cache/appdata/vfe-docker-unraid-migrator/jobs",
                     "/mnt/user/appdata/vfe-docker-unraid-manager/jobs",
                     "/mnt/user/appdata/vfe-docker-unraid-manager-dev/jobs",
                     "/mnt/cache/appdata/vfe-docker-unraid-manager-dev/jobs",
                     "/mnt/user/appdata/vfe-docker-unraid-migrator-v003-beta/jobs"]:
            with self.subTest(path=path), self.assertRaises(m.AppError):
                m.host_to_local(path)

    def test_alias_overlap_is_detected(self):
        a = m.HOST_PREFIX / "mnt/user/appdata/demo"
        b = m.HOST_PREFIX / "mnt/cache/appdata/demo/subdir"
        self.assertTrue(m.paths_overlap(a, b))

    def test_reservations_persist_and_conflict(self):
        tx = m.reserve_destination(self.job_id, "peer1")
        self.assertEqual(m.read_transaction(self.job_id), tx)
        self.assertTrue(m.active_destination_transaction())
        with self.assertRaises(m.AppError):
            m.reserve_destination("48b52239-9092-4cd5-96cc-bf98178eb7fd", "peer2")
        with self.assertRaises(m.AppError):
            m.reserve_destination(self.job_id, "peer2")
        tx["status"] = "aborted"
        m.write_transaction(tx)
        self.assertFalse(m.active_destination_transaction())
        with self.assertRaises(m.AppError):
            m.reserve_destination(self.job_id, "peer1")

    def test_source_active_job_blocks_incoming_reservation(self):
        m.create_job({"container_id": "example"})
        with self.assertRaises(m.AppError):
            m.reserve_destination(self.job_id, "peer1")

    @unittest.skipUnless(shutil.which("rsync"), "rsync required")
    def test_destination_backup_restores_overwritten_and_new_paths(self):
        original = m.host_to_local("/mnt/user/appdata/existing")
        original.mkdir()
        (original / "old.txt").write_text("old")
        new = m.host_to_local("/mnt/user/appdata/new")
        plan = {"destination_name": "demo", "mounts": [
            {"type": "bind", "destination_path": "/mnt/user/appdata/existing", "existing_policy": "replace"},
            {"type": "bind", "destination_path": "/mnt/user/appdata/new"},
        ]}
        client = MagicMock()
        client.containers.return_value = []
        tx = m.reserve_destination(self.job_id, "peer1")
        with patch.object(m, "DockerClient", return_value=client), patch.object(m, "find_container_by_name", return_value=None):
            m.backup_destination(tx, plan)
            self.assertEqual(m.read_transaction(self.job_id)["status"], "prepared")
            self.assertEqual((original / "old.txt").read_text(), "old")
            (original / "old.txt").write_text("modified")
            (original / "other.txt").write_text("added")
            new.mkdir()
            (new / "new.txt").write_text("new")
            m.restore_destination(m.read_transaction(self.job_id))
        self.assertEqual((original / "old.txt").read_text(), "old")
        self.assertFalse((original / "other.txt").exists())
        self.assertFalse(new.exists())
        self.assertEqual(m.read_transaction(self.job_id)["status"], "aborted")

    def test_failed_snapshot_leaves_original_untouched(self):
        original = m.host_to_local("/mnt/user/appdata/existing")
        original.mkdir()
        (original / "old.txt").write_text("old")
        tx = m.reserve_destination(self.job_id, "peer1")
        plan = {"destination_name": "demo", "mounts": [
            {"type": "bind", "destination_path": "/mnt/user/appdata/existing", "existing_policy": "replace"},
        ]}
        client = MagicMock()
        client.containers.return_value = []
        with patch.object(m, "DockerClient", return_value=client), patch.object(m, "find_container_by_name", return_value=None), patch.object(m, "copy_snapshot", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                m.backup_destination(tx, plan)
            m.restore_destination(m.read_transaction(self.job_id))
        self.assertEqual((original / "old.txt").read_text(), "old")

    def test_unconfirmed_cleanup_never_restarts_source(self):
        job = m.create_job({"container_id": "source", "destination_server_id": "peer1", "restart_source_on_failure": True})
        m.update_job(job["id"], status="running", source_was_running=True, source_stop_intent=True,
                     source_restart_policy={"Name": "always"})
        client = MagicMock()
        with patch.object(m, "DockerClient", return_value=client), patch.object(m, "destination_call", return_value={"ok": False}):
            m.recover_interrupted_jobs()
        client.start_container.assert_not_called()
        client.set_restart_policy.assert_not_called()
        self.assertEqual(m.load_job(job["id"])["status"], "recovery_required")

    def test_uncertain_commit_never_requests_destructive_cleanup(self):
        job = m.create_job({"container_id": "source", "destination_server_id": "peer1"})
        m.update_job(job["id"], status="running", source_was_running=True, source_stop_intent=True, commit_attempted=True)
        with patch.object(m, "destination_call") as call, patch.object(m, "DockerClient") as docker:
            m.recover_interrupted_jobs()
        call.assert_not_called()
        docker.assert_not_called()
        self.assertEqual(m.load_job(job["id"])["status"], "recovery_required")

    def test_confirmed_cleanup_restores_source_restart_policy(self):
        job = m.create_job({"container_id": "source", "destination_server_id": "peer1"})
        m.update_job(job["id"], status="running", source_was_running=True, source_stop_intent=True,
                     source_restart_policy={"Name": "always"})
        client = MagicMock()
        with patch.object(m, "DockerClient", return_value=client), patch.object(m, "destination_call", return_value={"ok": True}):
            m.recover_interrupted_jobs()
        client.set_restart_policy.assert_called_once_with("source", {"Name": "always"})
        client.start_container.assert_called_once_with("source")
        self.assertEqual(m.load_job(job["id"])["status"], "failed")

    def test_health_waits_for_healthy_and_rejects_restarts(self):
        starting = {"running": True, "health": "starting", "restart_count": 0}
        healthy = {"running": True, "health": "healthy", "restart_count": 0}
        with patch.object(m, "HEALTH_STABLE_SECONDS", 0), patch.object(m.time, "sleep"), patch.object(m, "destination_call", side_effect=[starting, healthy]):
            self.assertEqual(m.wait_for_destination_health({}, "dest"), healthy)
        with patch.object(m, "destination_call", return_value={"running": True, "health": "healthy", "restart_count": 1}):
            with self.assertRaises(m.AppError):
                m.wait_for_destination_health({}, "dest")
        with patch.object(m, "destination_call", return_value={"running": True, "health": "unhealthy", "restart_count": 0}):
            with self.assertRaises(m.AppError):
                m.wait_for_destination_health({}, "dest")

    def test_image_prepared_before_source_stop(self):
        plan = {"container_id": "a" * 64, "container_name": "demo", "destination_server_id": "peer1",
                "destination_name": "demo", "image_mode": "existing", "mounts": []}
        job = m.create_job(plan)
        events = []
        running = {"Id": "a" * 64, "State": {"Running": True}, "HostConfig": {"RestartPolicy": {"Name": "always"}}}
        stopped = {**running, "State": {"Running": False}}
        client = MagicMock()
        client.inspect_container.side_effect = [running, running, stopped, stopped, stopped]
        client.stop_container.side_effect = lambda *args: events.append("stop")
        def peer_call(plan, path, payload=None, **kwargs):
            events.append(path)
            return {"/peer/preflight": {"ok": True}, "/peer/storage/prepare": {"mounts": []},
                    "/peer/container/create": {"container_id": "dest"},
                    "/peer/template/save": {"filename": "demo.xml"},
                    "/peer/job/commit": {"ok": True}}.get(path, {"ok": True})
        def image(*args):
            events.append("image")
            return "sha256:" + "1" * 64
        with patch.object(m, "DockerClient", return_value=client), patch.object(m, "destination_call", side_effect=peer_call), patch.object(m, "ensure_destination_image", side_effect=image), patch.object(m, "rewrite_unraid_template", return_value="<Container/>"), patch.object(m, "wait_for_destination_health", return_value={"running": True, "health": "healthy"}):
            m.migration_worker(job["id"])
        self.assertEqual(m.load_job(job["id"])["status"], "completed")
        self.assertLess(events.index("image"), events.index("/peer/storage/prepare"))
        self.assertLess(events.index("image"), events.index("stop"))
        self.assertLess(events.index("stop"), events.index("/peer/job/commit"))




class SharedMappingTests(unittest.TestCase):
    def test_identical_source_mounts_group_once(self):
        a = {"type": "bind", "source": "/mnt/user/appdata/prunemate", "destination_path": "/mnt/user/appdata/prunemate", "target": "/config"}
        b = {**a, "target": "/var/log"}
        groups = m.storage_groups({"mounts": [a, b]})
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]), 2)
        with self.assertRaises(m.AppError):
            m.storage_groups({"mounts": [a, {**b, "source": "/mnt/user/appdata/other"}]})

    def test_socket_is_not_storage(self):
        socket = {"type": "bind", "source": "/var/run/docker.sock", "destination_path": "/var/run/docker.sock", "target": "/var/run/docker.sock"}
        self.assertEqual(m.storage_groups({"mounts": [socket]}), [])
        with self.assertRaises(m.AppError):
            m.check_runtime_socket(socket)

    def test_registry_reports_missing(self):
        from types import SimpleNamespace
        with patch.object(m.subprocess, "run", return_value=SimpleNamespace(returncode=1, stderr="manifest unknown")):
            self.assertEqual(m.registry_image_status("example/app:stable")["status"], "missing")


class ImageDiscoveryTests(unittest.TestCase):
    def test_source_status_reads_actual_container_image(self):
        image_id = "sha256:" + "a" * 64
        client = MagicMock()
        client.inspect_container.return_value = {"Image": image_id, "Config": {"Image": "example/app:latest"}}
        client.inspect_image.return_value = {"Size": 1234}
        with patch.object(m, "DockerClient", return_value=client):
            status = m.source_image_status({"container_id": "example"})
        self.assertEqual(status["status"], "local")
        self.assertEqual(status["image_id"], image_id)
        self.assertEqual(status["size"], 1234)

    def test_matching_destination_and_duplicate_registry_checks(self):
        image_id = "sha256:" + "b" * 64
        client = MagicMock()
        client.inspect_image.side_effect = lambda ref: {"Id": image_id} if ref == image_id else None
        with patch.object(m, "DockerClient", return_value=client), patch.object(m, "registry_image_status", return_value={"status":"available","reference":"example/app:latest"}) as probe:
            result = m.image_availability({"source_image":"example/app:latest","source_image_id":image_id,"modes":["pull_configured","pull_latest","pull_source","existing"],"existing_image":image_id})
        self.assertEqual(result["matching_destination"]["status"], "local")
        self.assertEqual(result["existing"]["status"], "local")
        probe.assert_called_once_with("example/app:latest")


class ImagePeerCompatibilityTests(unittest.TestCase):
    def test_old_source_endpoint_falls_back_to_signed_inventory(self):
        image_id = "sha256:" + "c" * 64
        payload = {"source_server_id":"old", "destination_server_id":"local", "container_id":"demo"}
        with patch.object(m, "load_state", return_value={"server_id":"local"}), patch.object(m, "signed_peer_json", side_effect=m.PeerError("Peer endpoint not found", 404)), patch.object(m, "get_peer", return_value={"server_name":"Tower4"}), patch.object(m, "get_server_analysis", return_value={"container":{"image":"example/app:latest","image_id":image_id}}), patch.object(m, "get_server_images", return_value={"images":[{"image_id":image_id,"size":42}]}), patch.object(m, "image_availability", return_value={}):
            result = m.check_images_on_servers(payload)
        self.assertEqual(result["transfer"]["status"], "local")
        self.assertIn("Tower4", result["errors"][0])


if __name__ == "__main__":
    unittest.main()


class DeleteHistoryTests(unittest.TestCase):
    def test_status_specific_deletion_preserves_protected_jobs(self):
        import json
        import uuid
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ids = {status: str(uuid.uuid4()) for status in ("completed", "failed", "rolled_back", "running", "queued", "recovery_required")}
            for status, job_id in ids.items():
                (root / (job_id + ".json")).write_text(json.dumps({"id":job_id,"status":status,"logs":[{"message":"sample"}]}))
            with patch.object(m, "JOBS_DIR", root), patch.object(m, "JOB_THREADS", {}):
                self.assertEqual(m.delete_history_jobs("failed")["deleted"], [ids["failed"]])
                self.assertEqual(m.delete_history_jobs("finished", [ids["completed"]])["deleted"], [ids["completed"]])
                self.assertEqual(m.delete_history_jobs("finished")["deleted"], [ids["rolled_back"]])
                with self.assertRaises(m.AppError):
                    m.delete_history_jobs("finished", ["../invalid"])
            self.assertEqual({p.stem for p in root.glob("*.json")}, {ids[x] for x in ("running","queued","recovery_required")})

    def test_nested_bind_mapping_keeps_both_mounts_one_transfer(self):
        from unittest.mock import MagicMock, patch
        root="/mnt/user/appdata/pihole"
        child={"type":"bind","source":root+"/dnsmasq","destination_path":root+"/dnsmasq","target":"/etc/dnsmasq.d"}
        parent={"type":"bind","source":root,"destination_path":root,"target":"/etc/pihole"}
        plan={"mounts":[child,parent],"destination_name":"demo"}
        groups=m.storage_groups(plan)
        self.assertEqual(len(groups),1)
        self.assertEqual(groups[0],[parent,child])
        client=MagicMock()
        client.containers.return_value=[]
        with patch.object(m,"DockerClient",return_value=client):
            prepared=m.prepare_destination_storage(plan,transactional=True)
            entries=m.inspect_destination_storage(plan,client,None)
        self.assertEqual(len(entries),1)
        self.assertEqual(len(prepared),2)
        self.assertEqual([p["transfer_data"] for p in prepared],[True,False])
        self.assertEqual(prepared[1]["destination_path"],root+"/dnsmasq")
        self.assertEqual(prepared[1]["target"],"/etc/dnsmasq.d")

    def test_nested_bind_rejects_different_relative_paths_and_policy(self):
        root="/mnt/user/appdata/pihole"
        parent={"type":"bind","source":root,"destination_path":root}
        child={"type":"bind","source":root+"/other","destination_path":root+"/dnsmasq"}
        with self.assertRaises(m.AppError):
            m.storage_groups({"mounts":[parent,child]})
        child["source"]=root+"/dnsmasq"
        child["existing_policy"]="replace"
        child["destructive_confirmed"]=True
        with self.assertRaises(m.AppError):
            m.storage_groups({"mounts":[parent,child]})
