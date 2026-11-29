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

    def test_schedule_slot_deduplication(self):
        from datetime import datetime, timezone
        now=datetime(2026,11,28,3,0,tzinfo=timezone.utc)
        p={"time":"03:00","frequency":"daily","last_slot":""}
        self.assertTrue(m.schedule_due(p,now))
        p["last_slot"]="2026-11-28T03:00Z"
        self.assertFalse(m.schedule_due(p,now))
        p.update(frequency="weekly",weekday=0,last_slot="")
        self.assertFalse(m.schedule_due(p,now))
        p["weekday"]=5
        self.assertTrue(m.schedule_due(p,now))
    def test_pins_block_deletion(self):
        with patch.object(m,"backup_pins",return_value={"protected"}):
            with self.assertRaises(m.AppError):
                m.delete_backup_version({"id":"protected"})

    def test_recreate_payload_fences_restart_and_preserves_socket(self):
        image="sha256:"+"a"*64
        info={"Config":{"Env":["A=B"]},"HostConfig":{"NetworkMode":"bridge","RestartPolicy":{"Name":"always"}},"Mounts":[{"Source":"/var/run/docker.sock","Destination":"/var/run/docker.sock","Type":"bind","RW":True}]}
        result=m.recreate_payload(info,{"image_id":image},"job")
        self.assertEqual(result["Image"],image)
        self.assertEqual(result["HostConfig"]["RestartPolicy"]["Name"],"no")
        self.assertIn("/var/run/docker.sock:/var/run/docker.sock:rw",result["HostConfig"]["Binds"])
        self.assertEqual(result["Labels"]["vfe.restore.job"],"job")

    def test_named_volume_restore_payload_uses_volume_name(self):
        image="sha256:"+"a"*64
        info={"Config":{},"HostConfig":{"NetworkMode":"bridge"},"Mounts":[{"Source":"/var/lib/docker/volumes/demo/_data","Destination":"/data","Type":"volume","Name":"demo","RW":True}]}
        result=m.recreate_payload(info,{"image_id":image},"job")
        self.assertEqual(result["HostConfig"]["Binds"],["demo:/data:rw"])
    def test_volume_restore_rejects_nonlocal_or_changed_mountpoint(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_volume.return_value={"Driver":"nfs","Mountpoint":"/var/lib/docker/volumes/demo/_data"}
        with self.assertRaises(m.AppError):
            m.validate_restore_volume(client,"demo","/var/lib/docker/volumes/demo/_data")
        client.inspect_volume.return_value={"Driver":"local","Mountpoint":"/different"}
        with self.assertRaises(m.AppError):
            m.validate_restore_volume(client,"demo","/var/lib/docker/volumes/demo/_data")

    def test_remote_journal_rejects_traversal(self):
        with self.assertRaises(m.AppError):
            m.remote_backup_journal("../escape")
    def test_remote_backup_reservation_blocks_other_operations(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m,"DATA_DIR",Path(tmp)):
            import uuid
            p=m.remote_backup_journal(str(uuid.uuid4()))
            m.atomic_write_json(p,{"status":"receiving"})
            self.assertTrue(m.active_destination_transaction())
            m.atomic_write_json(p,{"status":"completed"})
            self.assertFalse(m.remote_backup_active())

    def test_kernel_modules_are_runtime_only(self):
        mount={"Type":"bind","Source":"/lib/modules","Destination":"/lib/modules","RW":True}
        dependency=m.backup_runtime_dependency(mount)
        self.assertEqual(dependency["kind"],"kernel_modules")
        self.assertFalse(dependency["archive"])
        self.assertEqual(dependency["restore_mode"],"ro")
        for source in ("/lib","/lib/modules-extra","/etc","/dev","/proc"):
            self.assertIsNone(m.backup_runtime_dependency({**mount,"Source":source}))
        self.assertIsNone(m.backup_runtime_dependency({**mount,"Destination":"/other"}))
    def test_recreate_kernel_mount_read_only(self):
        image="sha256:"+"a"*64
        info={"Config":{},"HostConfig":{"NetworkMode":"bridge"},"Mounts":[{"Type":"bind","Source":"/lib/modules","Destination":"/lib/modules","RW":True}]}
        result=m.recreate_payload(info,{"image_id":image},"job")
        self.assertEqual(result["HostConfig"]["Binds"],["/lib/modules:/lib/modules:ro"])

    def test_remote_root_creates_only_under_existing_pool(self):
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"mnt/user").mkdir(parents=True)
            client=MagicMock()
            client.containers.return_value=[]
            with patch.object(m,"HOST_PREFIX",root), patch.object(m,"DockerClient",return_value=client):
                folder=m.remote_backup_root("/mnt/user/backups/docker",create=True)
                self.assertTrue(folder.is_dir())
                with self.assertRaises(m.AppError):
                    m.remote_backup_root("/mnt/missing/backups/docker",create=True)
                self.assertFalse((root/"mnt/missing").exists())
    def test_remote_abort_unknown_creates_tombstone(self):
        import uuid
        with tempfile.TemporaryDirectory() as tmp, patch.object(m,"DATA_DIR",Path(tmp)):
            job=str(uuid.uuid4())
            result=m.remote_backup_endpoint("/peer/backup/abort",{"job_id":job},"peer",{})
            self.assertEqual(result["status"],"aborted")
            self.assertTrue(m.remote_backup_journal(job).is_file())

    def test_vpn_dependency_order_requires_complete_group(self):
        provider={"Id":"a"*64,"Name":"/gluetun","State":{"Running":True},"HostConfig":{"NetworkMode":"bridge"}}
        dependent={"Id":"b"*64,"Name":"/client","State":{"Running":True},"HostConfig":{"NetworkMode":"container:"+provider["Id"]}}
        order,edges=m.backup_dependency_order([dependent,provider],{provider["Id"],dependent["Id"]})
        self.assertEqual(order,[provider["Id"],dependent["Id"]])
        self.assertEqual(edges[dependent["Id"]],provider["Id"])
        with self.assertRaises(m.AppError):
            m.backup_dependency_order([dependent,provider],{provider["Id"]})
        with self.assertRaises(m.AppError):
            m.backup_dependency_order([dependent,provider],{dependent["Id"]})
    def test_vpn_dependency_cycle_rejected(self):
        a={"Id":"a"*64,"Name":"/a","HostConfig":{"NetworkMode":"container:b"}}
        b={"Id":"b"*64,"Name":"/b","HostConfig":{"NetworkMode":"container:a"}}
        with self.assertRaises(m.AppError):
            m.backup_dependency_order([a,b],{a["Id"],b["Id"]})

    def test_clear_operation_logs_preserves_internal_records(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m,"DATA_DIR",Path(tmp)):
            m.backup_save({"id":"done","created_at":"now","status":"completed","phase":"completed","versions":[{"id":"archive"}]})
            with patch.object(m,"active_destination_transaction",return_value=False):
                self.assertEqual(m.clear_backup_operation_logs()["cleared"],1)
            job=m.backup_records()[0]
            self.assertTrue(job["history_hidden"])
            self.assertEqual(job["versions"],[{"id":"archive"}])
            self.assertNotIn("events",job)
            m.backup_save({"id":"active","created_at":"now","status":"running"})
            with self.assertRaises(m.AppError):
                m.clear_backup_operation_logs()
    def test_progress_persists_phase_and_events(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m,"DATA_DIR",Path(tmp)):
            job={"id":"progress","created_at":"now","status":"running"}
            m.backup_progress(job,"archiving","container one",0,2)
            m.backup_progress(job,"verifying","container one",1,2)
            stored=m.backup_records()[0]
            self.assertEqual(stored["units_done"],1)
            self.assertEqual([e["phase"] for e in stored["events"]],["archiving","verifying"])

    def test_group_restore_order(self):
        provider={"container_id":"a","container_name":"vpn"}
        dependent={"container_id":"b","container_name":"client","network_provider":"a"}
        self.assertEqual(m.group_restore_order([dependent,provider]),["a","b"])
        with self.assertRaises(m.AppError):
            m.group_restore_order([dependent])
        with self.assertRaises(m.AppError):
            m.group_restore_order([dependent,{**provider,"network_provider":"b"}])

    def test_cross_server_existing_path_requires_exact_approval(self):
        info={"_restore_cross_server":True}
        items=[{"source":"/mnt/user/appdata/prunemate","existed":True,"volume":None}]
        with self.assertRaises(m.AppError):
            m.require_restore_storage_approval({},info,items)
        with self.assertRaises(m.AppError):
            m.require_restore_storage_approval({"preserve_existing_paths":["/mnt/user/appdata/other"]},info,items)
        m.require_restore_storage_approval({"preserve_existing_paths":["/mnt/user/appdata/prunemate"]},info,items)
        with self.assertRaises(m.AppError):
            m.require_restore_storage_approval({"preserve_existing_paths":["/mnt/user/appdata/prunemate"]},info,[])

    def test_delete_restore_requires_extra_confirmation(self):
        info={"_restore_cross_server":True}
        items=[{"source":"/mnt/user/appdata/demo","existed":True,"volume":None}]
        payload={"existing_storage_policy":"delete","preserve_existing_paths":["/mnt/user/appdata/demo"]}
        with self.assertRaises(m.AppError):
            m.require_restore_storage_approval(payload,info,items)
        payload["delete_confirmation"]="DELETE ORIGINAL DATA"
        m.require_restore_storage_approval(payload,info,items)
        with self.assertRaises(m.AppError):
            m.require_restore_storage_approval(payload,{"_restore_cross_server":False},items)

    def test_group_rollback_refuses_unowned_container(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_container.return_value={"Config":{"Labels":{"vfe.restore.job":"different"}},"State":{"Running":False}}
        with patch.object(m,"find_container_by_name",return_value={"Id":"demo"}):
            with self.assertRaises(m.AppError):
                m.group_restore_rollback({"id":"job","group_create_intents":["demo"]},client)
        client.remove_container.assert_not_called()

    def test_group_rollback_refuses_running_container(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_container.return_value={"Config":{"Labels":{"vfe.restore.job":"job"}},"State":{"Running":True}}
        with patch.object(m,"find_container_by_name",return_value={"Id":"demo"}):
            with self.assertRaises(m.AppError):
                m.group_restore_rollback({"id":"job","group_create_intents":["demo"]},client)
        client.remove_container.assert_not_called()

    def test_group_rollback_moves_owned_storage_back_to_stage(self):
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            local=root/"app"
            local.mkdir()
            (local/"data").write_text("keep")
            stage=root/".vfe-restore-group-job-0"
            stage.mkdir()
            entry={"source":"/mnt/user/appdata/app","stage":str(stage),"installing":True,"identity":[local.stat().st_dev,local.stat().st_ino]}
            client=MagicMock()
            client.containers.return_value=[]
            with patch.object(m,"host_to_local",return_value=local),patch.object(m,"backup_save"):
                m.group_restore_rollback({"id":"job","group_storage":[entry]},client)
            self.assertFalse(local.exists())
            self.assertEqual((stage/"app"/"data").read_text(),"keep")

    def test_existing_cross_server_container_requires_exact_identity(self):
        info={"_restore_cross_server":True,"_restore_existing_id":"destination-id"}
        items=[{"source":"/mnt/user/appdata/demo","existed":True,"volume":None}]
        payload={"preserve_existing_paths":["/mnt/user/appdata/demo"]}
        with self.assertRaises(m.AppError):
            m.require_restore_storage_approval(payload,info,items)
        payload.update(existing_container_id="destination-id",existing_container_confirmed=True)
        m.require_restore_storage_approval(payload,info,items)
        payload["existing_storage_policy"]="delete"
        with self.assertRaises(m.AppError):
            m.require_restore_storage_approval(payload,info,items)

    def test_alternate_restore_uses_distinct_bind_paths(self):
        info={"HostConfig":{"NetworkMode":"bridge"}}
        manifest={"container_name":"demo","mounts":[{"source":"/mnt/user/appdata/demo","type":"bind"}]}
        with patch.object(m,"host_to_local",side_effect=lambda x:Path(x)):
            result=m.alternate_restore_config(info,manifest,"demo-copy")
            self.assertEqual(result["/mnt/user/appdata/demo"],"/mnt/user/appdata/demo-restore-demo-copy")
            with self.assertRaises(m.AppError):
                m.alternate_restore_config(info,manifest,"demo")
            with self.assertRaises(m.AppError):
                m.alternate_restore_config({"HostConfig":{"NetworkMode":"host"}},manifest,"demo-copy")

    def test_custom_alternate_storage_rejects_original(self):
        info={"HostConfig":{"NetworkMode":"bridge"}}
        manifest={"container_name":"demo","mounts":[{"source":"/mnt/user/appdata/demo","type":"bind"}]}
        with patch.object(m,"host_to_local",side_effect=lambda x:Path(x)):
            self.assertEqual(m.alternate_restore_config(info,manifest,"copy",{"/mnt/user/appdata/demo":"/mnt/user/appdata/custom"})["/mnt/user/appdata/demo"],"/mnt/user/appdata/custom")
            with self.assertRaises(m.AppError):
                m.alternate_restore_config(info,manifest,"copy",{"/mnt/user/appdata/demo":"/mnt/user/appdata/demo"})
    def test_alternate_ports_reject_reserved_and_unknown(self):
        info={"HostConfig":{"PortBindings":{"8080/tcp":[{"HostPort":"8080"}]}}}
        inventory=[{"HostConfig":{"PortBindings":{"80/tcp":[{"HostPort":"8080"}]}}}]
        self.assertEqual(m.alternate_port_bindings(info,{"8080/tcp":8180},inventory)["8080/tcp"][0]["HostPort"],"8180")
        for request in ({"8080/tcp":8080},{"999/tcp":8180},{"8080/tcp":0},{"8080/tcp":True}):
            with self.assertRaises(m.AppError):
                m.alternate_port_bindings(info,request,inventory)

    def test_replacement_requires_identity_and_preservation(self):
        info={"_restore_replace_id":"old"}
        items=[{"source":"/mnt/user/appdata/demo","existed":True}]
        payload={"replace_container_id":"old","replace_confirmation":"REPLACE CONTAINER","preserve_existing_paths":["/mnt/user/appdata/demo"]}
        m.require_restore_storage_approval(payload,info,items)
        for bad in ({**payload,"replace_container_id":"other"},{**payload,"replace_confirmation":""},{**payload,"existing_storage_policy":"delete"}):
            with self.assertRaises(m.AppError):
                m.require_restore_storage_approval(bad,info,items)

    def test_permanent_replace_requires_second_confirmation(self):
        info={"_restore_replace_id":"old"}
        items=[{"source":"/mnt/user/appdata/demo","existed":True}]
        payload={"replace_container_id":"old","replace_confirmation":"REPLACE CONTAINER","preserve_existing_paths":["/mnt/user/appdata/demo"],"permanent_replace":True}
        with self.assertRaises(m.AppError):
            m.require_restore_storage_approval(payload,info,items)
        payload["permanent_confirmation"]="DELETE PREVIOUS CONTAINER"
        m.require_restore_storage_approval(payload,info,items)
        with self.assertRaises(m.AppError):
            m.require_restore_storage_approval(payload,{},items)
    def test_permanent_cleanup_refuses_running_previous_container(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_container.return_value={"Name":"/saved","State":{"Running":True}}
        with self.assertRaises(m.AppError):
            m.permanent_replacement_cleanup({"replacement_old":{"id":"old","saved_name":"saved"}},client)
        client.remove_container.assert_not_called()

    def test_recovered_template_updates_paths_and_removes_stale_ports(self):
        xml='<Container><Name>old</Name><Config Type="Port" Target="80" Mode="tcp">80</Config><Config Type="Path" Target="/data">/old</Config><WebUI>http://old</WebUI></Container>'
        info={"Config":{"Env":["TOKEN=secret"]},"HostConfig":{"NetworkMode":"bridge","PortBindings":{"8080/tcp":[{"HostPort":"7177"}]}},"Mounts":[{"Type":"bind","Source":"/mnt/user/appdata/new","Destination":"/data","RW":True}]}
        root=m.ET.fromstring(m.recovered_unraid_xml(xml,info,{"image":"demo:latest"},"new"))
        self.assertEqual(root.findtext("Name"),"new")
        self.assertEqual([(x.get("Target"),x.text) for x in root.findall("Config") if x.get("Type")=="Port"],[("8080","7177")])
        self.assertEqual(root.find("Config[@Type='Path']").text,"/mnt/user/appdata/new")
        self.assertEqual(root.find("Config[@Type='Variable']").get("Mask"),"false")
    def test_recovered_template_rejects_opaque_arguments(self):
        with self.assertRaises(m.AppError):
            m.recovered_unraid_xml("<Container><ExtraParams>--custom</ExtraParams></Container>",{},{"image":"demo:latest"},"new")

    def test_restore_destination_is_explicit_and_local(self):
        with patch.object(m,"public_server_info",return_value={"server_id":"tower4","server_name":"Tower4"}):
            self.assertEqual(m.confirm_backup_restore_destination({"destination_server_id":"tower4"})["destination_server_name"],"Tower4")
            for payload in ({},{"destination_server_id":"tower3"}):
                with self.assertRaises(m.AppError):
                    m.confirm_backup_restore_destination(payload)

    def test_restore_network_mapping_drops_old_ip_and_ports(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_network.return_value={"Name":"br0","Id":"new","Scope":"local","Driver":"macvlan"}
        info={"HostConfig":{"NetworkMode":"old","PortBindings":{"80/tcp":[{"HostPort":"80"}]}},"NetworkSettings":{"Networks":{"old":{"IPAddress":"192.168.0.2"}}}}
        m.apply_restore_network(info,{"restore_network":"br0","restore_network_id":"new"},client)
        self.assertEqual(info["HostConfig"]["NetworkMode"],"br0")
        self.assertEqual(info["HostConfig"]["PortBindings"],{})
        self.assertEqual(info["NetworkSettings"]["Networks"],{})
        with self.assertRaises(m.AppError):
            m.apply_restore_network(info,{"restore_network":"br0","restore_network_id":"wrong"},client)

    def test_restore_static_ipv4_validates_subnet_and_reservations(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.containers.return_value=[]
        network={"Name":"br0","Id":"net","Driver":"macvlan","IPAM":{"Config":[{"Subnet":"192.168.0.0/24","Gateway":"192.168.0.1","AuxiliaryAddresses":{"reserved":"192.168.0.5"}}]},"Containers":{}}
        self.assertEqual(m.validate_restore_static_ipv4(client,network,"192.168.0.210"),"192.168.0.210")
        for ip in ("192.168.0.0","192.168.0.255","192.168.0.1","192.168.0.5","192.168.1.210","bad"):
            with self.assertRaises(m.AppError):
                m.validate_restore_static_ipv4(client,network,ip)
        network["Containers"]={"other":{"IPv4Address":"192.168.0.210/24"}}
        with self.assertRaises(m.AppError):
            m.validate_restore_static_ipv4(client,network,"192.168.0.210")
        network["Containers"]={}
        client.containers.return_value=[{"Id":"stopped"}]
        client.inspect_container.return_value={"NetworkSettings":{"Networks":{"br0":{"NetworkID":"net","IPAMConfig":{"IPv4Address":"192.168.0.210"}}}}}
        with self.assertRaises(m.AppError):
            m.validate_restore_static_ipv4(client,network,"192.168.0.210")
    def test_restore_static_ipv4_payload(self):
        info={"HostConfig":{"NetworkMode":"br0"},"_restore_network_id":"net","_restore_ipv4":"192.168.0.210"}
        result=m.recreate_payload(info,{"image_id":"sha256:"+"a"*64},"job")
        self.assertEqual(result["NetworkingConfig"]["EndpointsConfig"]["br0"]["IPAMConfig"]["IPv4Address"],"192.168.0.210")

    def test_restore_bridge_creation_rejects_overlap_and_reserved_names(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_network.return_value=None
        client.json_request.return_value=[{"Name":"existing","IPAM":{"Config":[{"Subnet":"172.29.50.0/24"}]}}]
        with patch.object(m.Path,"read_text",return_value="Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"):
            result=m.plan_restore_bridge_creation(client,{"name":"recovery","subnet":"172.29.51.0/24"})
            self.assertEqual(result["Driver"],"bridge")
            for spec in ({"name":"recovery","subnet":"172.29.50.0/24"},{"name":"bridge","subnet":"172.29.51.0/24"},{"name":"recovery","subnet":"8.8.8.0/24"}):
                with self.assertRaises(m.AppError):
                    m.plan_restore_bridge_creation(client,spec)
        with patch.object(m.Path,"read_text",return_value="Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\neth0 00331DAC 00000000 0001 0 0 0 00FFFFFF 0 0 0\n"):
            with self.assertRaises(m.AppError):
                m.plan_restore_bridge_creation(client,{"name":"recovery","subnet":"172.29.51.0/24"})

    def test_multi_network_restore_mapping_and_payload(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_network.side_effect=lambda name:{"Name":name,"Id":name+"-id","Scope":"local","Driver":"bridge"}
        info={"HostConfig":{"NetworkMode":"front"},"NetworkSettings":{"Networks":{"front":{},"back":{}}}}
        mapping={"front":{"name":"new-front","id":"new-front-id"},"back":{"name":"new-back","id":"new-back-id"}}
        m.apply_restore_network(info,{"restore_networks":mapping,"restore_networks_confirmed":True},client)
        self.assertEqual(info["HostConfig"]["NetworkMode"],"new-front")
        payload=m.recreate_payload(info,{"image_id":"sha256:"+"a"*64},"job")
        self.assertEqual(payload["NetworkingConfig"]["EndpointsConfig"],{"new-front":{},"new-back":{}})
    def test_multi_network_restore_rejects_missing_and_duplicate_mapping(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_network.return_value={"Name":"new","Id":"id","Scope":"local","Driver":"bridge"}
        info={"HostConfig":{"NetworkMode":"front"},"NetworkSettings":{"Networks":{"front":{},"back":{}}}}
        for mapping in ({"front":{"name":"new","id":"id"}},{"front":{"name":"new","id":"id"},"back":{"name":"new","id":"id"}}):
            with self.assertRaises(m.AppError):
                m.plan_restore_network_attachments(info,mapping,client)

    def test_restore_repository_from_archived_xml(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            (folder/"my-demo.xml").write_text("<Container><Name>demo</Name><Repository>example/demo:latest</Repository><Config Type='Path' Target='/var/run/docker.sock'>/var/run/docker.sock</Config></Container>")
            manifest={"container_name":"demo","image":"sha256:"+"a"*64}
            self.assertEqual(m.backup_restore_repository(manifest,folder),"example/demo:latest")
            self.assertTrue(m.archived_socket_option({"Mounts":[]},manifest,folder))

    def test_restore_comparison_requires_exact_review(self):
        view=[{"original":{"Name":"old"},"proposed":{"Name":"new"}}]
        digest=m.restore_comparison_digest(view)
        m.require_restore_comparison({"comparison_digest":digest},view)
        with self.assertRaises(m.AppError):
            m.require_restore_comparison({},view)
        with self.assertRaises(m.AppError):
            m.require_restore_comparison({"comparison_digest":digest},[{"original":{"Name":"old"},"proposed":{"Name":"changed"}}])
    def test_restore_comparison_environment_visible_and_mounts(self):
        info={"Name":"/demo","Config":{"Env":["TZ=Europe/Bucharest"]},"HostConfig":{"PortBindings":{"80/tcp":[{"HostPort":"8080"}]}},"Mounts":[{"Source":"/data","Destination":"/config","Type":"bind","RW":True}]}
        view=m.restore_configuration_view(info)
        self.assertEqual(view["Environment"],["TZ=Europe/Bucharest"])
        self.assertEqual(view["Mounts"][0]["target"],"/config")
        self.assertEqual(view["Ports"]["80/tcp"][0]["HostPort"],"8080")

    def test_restore_configuration_edits_keep_exact_image_and_keys(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_image.return_value={"Id":"exact"}
        info={"_restore_recreate":True,"Config":{"Env":["TZ=UTC"]},"HostConfig":{}}
        m.apply_restore_config_edits(info,{"configuration_edits":{"environment":{"TZ":"Europe/Bucharest"},"repository":"demo:latest","memory":67108864}},client,{"image_id":"exact"})
        self.assertEqual(info["Config"]["Env"],["TZ=Europe/Bucharest"])
        self.assertEqual(info["HostConfig"]["Memory"],67108864)
        self.assertEqual(info["_restore_repository"],"demo:latest")
        with self.assertRaises(m.AppError):
            m.apply_restore_config_edits(info,{"configuration_edits":{"environment":{"NEW":"x"}}},client,{"image_id":"exact"})
        with self.assertRaises(m.AppError):
            m.apply_restore_config_edits(info,{"configuration_edits":{"repository":"demo:latest"}},client,{"image_id":"different"})
    def test_verify_recreated_config_detects_environment_mismatch(self):
        with self.assertRaises(m.AppError):
            m.verify_recreated_config({"Config":{"Env":["TOKEN=expected"]}},{"Config":{"Env":["TOKEN=other"]}})

    def test_configuration_report_does_not_expose_values(self):
        info={"Config":{"Env":["TOKEN=private"]},"HostConfig":{"NetworkMode":"bridge"}}
        observed={"Name":"/demo","Image":"exact","Config":{"Env":["TOKEN=wrong"]},"HostConfig":{"NetworkMode":"bridge"}}
        report=m.restored_configuration_report(info,observed,{"image_id":"exact"},"demo")
        self.assertEqual(report["checks"]["Environment values"],"mismatch")
        self.assertEqual(report["checks"]["Exact image"],"matched")
        self.assertNotIn("private",str(report))
        self.assertNotIn("wrong",str(report))
        with patch.object(m,"backup_save"):
            with self.assertRaises(m.AppError):
                m.record_restored_configuration({},report)

    def test_configuration_report_checks_mount_access_and_group_network(self):
        info={"Mounts":[{"Type":"bind","Source":"/mnt/demo","Destination":"/data","Mode":"ro","RW":False}],"HostConfig":{"NetworkMode":"container:old"}}
        observed={"Name":"/demo","Image":"exact","Mounts":[{"Type":"bind","Source":"/mnt/demo","Destination":"/data","Mode":"rw","RW":True}],"HostConfig":{"NetworkMode":"container:new"}}
        report=m.restored_configuration_report(info,observed,{"image_id":"exact"},"demo","container:new")
        self.assertEqual(report["checks"]["Network mode"],"matched")
        self.assertEqual(report["checks"]["Mount mappings and access"],"mismatch")

    def test_restore_manager_adapts_only_existing_host_metadata(self):
        info={"Config":{"Env":["HOST_HOSTNAME=Tower3","HOST_CONTAINERNAME=original","TZ=Europe/Bucharest","TOKEN=a=b"]}}
        m.adapt_restored_host_metadata(info,"Tower4","recovered")
        self.assertEqual(info["Config"]["Env"],["HOST_HOSTNAME=Tower4","HOST_CONTAINERNAME=recovered","TZ=Europe/Bucharest","TOKEN=a=b"])
        info={"Config":{"Env":["TZ=UTC"]}}
        m.adapt_restored_host_metadata(info,"Tower4","recovered")
        self.assertEqual(info["Config"]["Env"],["TZ=UTC"])

    def test_restore_service_ports_separate_from_publication(self):
        info={"Config":{"ExposedPorts":{"8080/tcp":{},"53/udp":{}}},"HostConfig":{"NetworkMode":"br0","PortBindings":{}},"_restore_network_driver":"ipvlan","_restore_ipv4":"192.168.0.33"}
        view=m.restore_configuration_view(info)
        self.assertEqual(view["Service ports"],["53/udp","8080/tcp"])
        self.assertEqual(view["Ports"],{})
        root=m.ET.fromstring("<Container><WebUI>http://[IP]:[PORT:8080]/</WebUI></Container>")
        self.assertEqual(m.recovered_webui(root,info),"http://[IP]:8080/")
        self.assertEqual(m.recovered_webui(root,{"Config":{"ExposedPorts":{"8080/tcp":{}}}}),"")
    def test_restore_dependency_view_is_generic(self):
        info={"Mounts":[{"Type":"bind","Source":"/var/run/docker.sock","Destination":"/var/run/docker.sock","Mode":"rw"},{"Type":"bind","Source":"/lib/modules","Destination":"/lib/modules","Mode":"ro"}]}
        self.assertEqual({d["kind"] for d in m.restore_dependency_view(info)},{"docker_socket","kernel_modules"})

    def test_remote_restore_discovery_missing_and_ambiguous_are_read_only(self):
        payload={"root":"/mnt/user/backups/docker","id":"backup","origin_id":"origin","manifest_digest":"digest"}
        v={"id":"backup","server_id":"origin"}
        with patch.object(m,"public_server_info",return_value={"server_id":"target"}), patch.object(m,"backup_catalog",return_value=[]):
            self.assertEqual(m.remote_restore_discovery(payload)["status"],"missing")
        with patch.object(m,"public_server_info",return_value={"server_id":"target"}), patch.object(m,"backup_catalog",return_value=[v,v]):
            self.assertEqual(m.remote_restore_discovery(payload)["status"],"ambiguous")
    def test_remote_restore_discovery_rejects_non_backup_root(self):
        with self.assertRaises(m.AppError):
            m.remote_restore_discovery({"root":"/etc"})

    def test_existing_copy_identity_rejects_unsafe_stamp(self):
        import uuid
        spec={k:str(uuid.uuid4()) for k in ("origin_id","group_id","id")}
        spec.update(origin_name="Tower3",container_name="demo",stamp="../unsafe",manifest_sha256="a"*64)
        with self.assertRaises(m.AppError):
            m.existing_copy_spec(spec)
        spec["stamp"]="2026-11-28_12-00-00_1234abcd"
        self.assertEqual(m.existing_copy_spec(spec),spec)

    def test_remote_restore_preview_rejects_execution_and_wrong_destination(self):
        with patch.object(m,"load_state",return_value={"server_id":"target"}):
            for payload in ({"destination_server_id":"other","route":"plan"},{"destination_server_id":"target","route":"start"}):
                with self.assertRaises(m.AppError):
                    m.remote_restore_plan_preview(payload)

    def test_remote_restore_preview_requires_explicit_consent(self):
        with self.assertRaises(m.AppError):
            m.remote_restore_plan_request({"route":"plan"})

    def test_remote_restore_status_is_peer_scoped(self):
        import uuid
        rid=str(uuid.uuid4())
        job={"remote_request_id":rid,"remote_request_peer":"peer-a","id":"job","status":"running"}
        with patch.object(m,"backup_records",return_value=[job]), patch.object(m,"load_state",return_value={"server_id":"target"}), patch.object(m,"public_server_info",return_value={"server_id":"target"}):
            payload={"request_id":rid,"destination_server_id":"target"}
            self.assertEqual(m.remote_restore_status(payload,"peer-a")["status"],"running")
            self.assertEqual(m.remote_restore_status(payload,"peer-b")["status"],"not_found")

    def test_remote_restore_duplicate_request_returns_existing_job(self):
        import uuid,hashlib,json
        payload={"request_id":str(uuid.uuid4()),"destination_server_id":"target","route":"start"}
        job={"remote_request_id":payload["request_id"],"remote_request_peer":"peer-a","remote_request_digest":hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).hexdigest(),"id":"job","status":"running"}
        with patch.object(m,"backup_records",return_value=[job]),patch.object(m,"load_state",return_value={"server_id":"target"}),patch.object(m,"public_server_info",return_value={"server_id":"target"}),patch.object(m,"start_restore") as start:
            self.assertEqual(m.remote_restore_start(payload,"peer-a")["id"],"job")
            start.assert_not_called()
            with self.assertRaises(m.AppError):
                m.remote_restore_start({**payload,"configuration":{"changed":True}},"peer-a")

    def test_independent_copy_from_group(self):
        manifest={"group_id":"g","backup_id":"a","container_id":"c"}
        group={"group_id":"g","versions":[{"id":"a"},{"id":"b"}],"network_dependencies":[]}
        m.validate_independent_copy(manifest,group)
        group["network_dependencies"]=[{"container_id":"other","provider_id":"c"}]
        with self.assertRaises(m.AppError):
            m.validate_independent_copy(manifest,group)

    def test_restore_plan_does_not_require_original_server_pairing(self):
        # Stop at the next planning boundary; an unpaired origin must not block it.
        version={"id":"backup","path":"/mnt/user/backups/demo"}
        manifest={"server_id":"lost-origin","container_name":"demo"}
        with patch.object(m,"backup_catalog",return_value=[version]), patch.object(m,"host_to_local",return_value="/archive"), patch.object(m,"verify_backup_folder",return_value=manifest), patch.object(m,"load_state",return_value={"server_id":"destination","peers":{}}), patch.object(m,"get_peer",side_effect=AssertionError("Origin must not be contacted")) as peer, patch.object(m,"find_container_by_name",side_effect=m.AppError("Reached destination inventory",409)):
            with self.assertRaisesRegex(m.AppError,"Reached destination inventory"):
                m.restore_plan({"root":"/mnt/user/backups","id":"backup","path":version["path"]})
            peer.assert_not_called()

    def test_single_compose_service_guard(self):
        info={"Id":"a","Config":{"Labels":{"com.docker.compose.project":"demo","com.docker.compose.service":"web","com.docker.compose.config-hash":"hash"}},"State":{"Running":False}}
        self.assertEqual(m.validate_single_compose_service(info,[info]),("demo","web","hash"))
        with self.assertRaises(m.AppError):
            m.validate_single_compose_service(info,[info,{**info,"Id":"b"}])
        with self.assertRaises(m.AppError):
            m.validate_single_compose_service({**info,"State":{"Running":True}},[info])
        dependent={"Config":{"Labels":{**info["Config"]["Labels"],"com.docker.compose.depends_on":"db:service_started:false"}}}
        with self.assertRaises(m.AppError):
            m.compose_identity(dependent)

    def test_non_compose_identity_is_none(self):
        self.assertIsNone(m.compose_identity({"Config":{"Labels":{}}}))

    def test_delete_group_member_preserves_other_versions_and_dependency(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            server=Path(tmp)/"Tower3"
            folder=server/"provider"/"stamp"
            sibling=server/"consumer"/"stamp"
            folder.mkdir(parents=True)
            sibling.mkdir(parents=True)
            group=server/"_backup_groups"/"stamp.json"
            group.parent.mkdir()
            data={"format":"vfe-backup-group","group_id":"g","versions":[{"id":"a"},{"id":"b"}],"network_dependencies":[{"container_id":"consumer","provider_id":"provider"}]}
            group.write_text(json.dumps(data))
            manifest={"backup_id":"a","group_id":"g","container_id":"provider","files":[]}
            for name in ("manifest.json","checksums.sha256"):
                (folder/name).write_text("")
            with patch.object(m,"backup_pins",return_value=set()),patch.object(m,"backup_records",return_value=[]),patch.object(m,"host_to_local",return_value=folder),patch.object(m,"verify_backup_folder",return_value=manifest),patch.object(m,"assert_no_nested_mounts"):
                self.assertEqual(m.delete_backup_version({"id":"a","path":"unused"})["status"],"deleted")
            self.assertFalse(folder.exists())
            self.assertTrue(sibling.exists())
            updated=json.loads(group.read_text())
            self.assertEqual(updated["versions"],[{"id":"b"}])
            self.assertEqual(updated["network_dependencies"],data["network_dependencies"])
            with self.assertRaises(m.AppError):
                m.group_restore_order([{"container_id":"consumer","container_name":"consumer","network_provider":"provider"}])


class PartialBackupTests(unittest.TestCase):
    def test_stop_components_keep_shared_storage_and_vpn_together(self):
        from unittest.mock import patch
        plans=[{"id":"a","mounts":[{"source":"/mnt/user/appdata/shared"}],"network_provider":None},
               {"id":"b","mounts":[],"network_provider":"a"},
               {"id":"c","mounts":[{"source":"/mnt/user/appdata/shared/sub"}],"network_provider":None},
               {"id":"d","mounts":[{"source":"/mnt/user/appdata/other"}],"network_provider":None}]
        with patch.object(m,"host_to_local",side_effect=Path):
            groups=m.backup_stop_components(plans)
        self.assertEqual(groups["b"],{"a","b","c"})
        self.assertEqual(groups["d"],{"d"})

    def test_worker_keeps_verified_members_on_archive_and_runtime_failure(self):
        from unittest.mock import MagicMock, patch
        from contextlib import ExitStack
        import uuid
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root=Path(tmp)/"mnt/user/backups"
            plans=[{"id":x,"name":x,"mounts":[],"network_provider":None,"running":True,"restart":{"Name":"always"}} for x in ("good","bad","last")]
            client=MagicMock()
            client.inspect_container.return_value={"State":{"Running":False}}
            job={"id":str(uuid.uuid4()),"created_at":"now"}
            def capture(job,payload,client,server,server_dir,stage,stamp,index,plans,p):
                folder=stage/p["name"];folder.mkdir()
                if p["name"]=="bad":raise OSError("archive failure")
                parent=server_dir/p["name"];parent.mkdir()
                return folder,parent/stamp,{"backup_id":p["id"],"container_id":p["id"],"container_name":p["name"],"files":[]}
            for name,value in {"HOST_PREFIX":Path(tmp),"DATA_DIR":Path(tmp)/"data"}.items():stack.enter_context(patch.object(m,name,value))
            stack.enter_context(patch.object(m,"backup_plan",return_value=(root,plans)))
            stack.enter_context(patch.object(m,"load_state",return_value={"server_id":"local","server_name":"Tower"}))
            stack.enter_context(patch.object(m,"DockerClient",return_value=client))
            stack.enter_context(patch.object(m,"backup_capture_member",side_effect=capture))
            stack.enter_context(patch.object(m,"backup_recover_runtime",return_value=["bad: unhealthy"]))
            # Redirect only the shared lock open; actual JSON writes use Path.open.
            stack.enter_context(patch.object(m,"open",create=True,side_effect=lambda *args,**kw:__import__("builtins").open(Path(tmp)/"lock","a")))
            m.backup_worker(job,{"destination_server_id":"local"})
            self.assertEqual(job["status"],"recovery_required")
            self.assertEqual([x["container_name"] for x in job["versions"]],["good","last"])
            self.assertEqual(job["member_failures"][0]["container_name"],"bad")
            self.assertTrue(job["runtime"])
            self.assertTrue(m.backup_active())
            self.assertTrue((Path(tmp)/job["versions"][0]["path"].lstrip("/")).is_dir())


    def test_stop_failure_skips_related_provider_but_keeps_independent_member(self):
        from unittest.mock import MagicMock, patch
        from contextlib import ExitStack
        import uuid
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root=Path(tmp)/"mnt/user/backups"
            plans=[{"id":x,"name":x,"mounts":[],"network_provider":"provider" if x=="consumer" else None,"running":True,"restart":{"Name":"always"}} for x in ("provider","consumer","independent")]
            client=MagicMock()
            client.inspect_container.side_effect=lambda cid:{"State":{"Running":cid=="consumer"}}
            client.stop_container.side_effect=lambda cid: (_ for _ in ()).throw(OSError("cannot stop")) if cid=="consumer" else None
            job={"id":str(uuid.uuid4()),"created_at":"now"}
            def capture(job,payload,client,server,server_dir,stage,stamp,index,plans,p):
                folder=stage/p["name"];folder.mkdir()
                parent=server_dir/p["name"];parent.mkdir()
                return folder,parent/stamp,{"backup_id":p["id"],"container_id":p["id"],"container_name":p["name"],"files":[]}
            for name,value in {"HOST_PREFIX":Path(tmp),"DATA_DIR":Path(tmp)/"data"}.items():stack.enter_context(patch.object(m,name,value))
            stack.enter_context(patch.object(m,"backup_plan",return_value=(root,plans)))
            stack.enter_context(patch.object(m,"load_state",return_value={"server_id":"local","server_name":"Tower"}))
            stack.enter_context(patch.object(m,"DockerClient",return_value=client))
            stack.enter_context(patch.object(m,"backup_capture_member",side_effect=capture))
            stack.enter_context(patch.object(m,"backup_recover_runtime",return_value=[]))
            stack.enter_context(patch.object(m,"open",create=True,side_effect=lambda *args,**kw:__import__("builtins").open(Path(tmp)/"lock","a")))
            m.backup_worker(job,{"destination_server_id":"local"})
            self.assertEqual(job["status"],"completed_with_errors")
            self.assertEqual([x["container_name"] for x in job["versions"]],["independent"])
            self.assertEqual({f["container_name"] for f in job["member_failures"]},{"consumer","provider"})
            self.assertFalse(m.backup_active())
            self.assertNotIn("provider",[call.args[0] for call in client.stop_container.call_args_list])


class FailedBackupStorageTests(unittest.TestCase):
    def test_failed_catalog_and_delete_do_not_touch_verified_sibling(self):
        import uuid
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.object(m,"HOST_PREFIX",Path(tmp)), patch.object(m,"DATA_DIR",Path(tmp)/"state"):
            root=Path(tmp)/"mnt/user/backups"
            root.mkdir(parents=True)
            server={"server_id":"origin","server_name":"Tower"}
            sd=m.backup_server_dir(root,server)
            job={"id":str(uuid.uuid4()),"created_at":"now","status":"failed","member_failures":[{"container_name":"bad","container_id":"b","phase":"archive","error":"tar failed"}],"versions":[]}
            stage=sd/(".partial-"+job["id"]);stage.mkdir()
            (stage/"bad").mkdir();(stage/"bad"/"broken.tar.gz").write_bytes(b"partial")
            good=sd/"good";good.mkdir();(good/"keep").write_bytes(b"correct")
            m.retain_failed_backup_members(job,server,sd,stage)
            failed=m.failed_backup_catalog("/mnt/user/backups")
            self.assertEqual(len(failed),1)
            self.assertTrue(failed[0]["has_partial_data"])
            self.assertEqual(m.backup_catalog("/mnt/user/backups"),[])
            with patch.object(m,"active_source_job",return_value=False),patch.object(m,"active_destination_transaction",return_value=False):
                m.delete_failed_backup({"root":"/mnt/user/backups","id":failed[0]["id"],"path":failed[0]["path"],"confirmed":True})
            self.assertEqual((good/"keep").read_bytes(),b"correct")
            self.assertEqual(m.failed_backup_catalog("/mnt/user/backups"),[])


class BackupServerNamingTests(unittest.TestCase):
    def test_exact_server_name_reused_without_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            server={"server_name":"Tower3","server_id":"identity-a"}
            folder=m.backup_server_dir(root,server)
            self.assertEqual(folder,root/"Tower3")
            self.assertEqual(m.backup_server_dir(root,server),folder)
            self.assertEqual([p.name for p in root.iterdir()],["Tower3"])

    def test_conflicting_identity_never_creates_suffix_or_changes_existing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            folder=m.backup_server_dir(root,{"server_name":"Tower3","server_id":"identity-a"})
            (folder/"keep").write_text("original")
            with self.assertRaises(m.AppError):
                m.backup_server_dir(root,{"server_name":"Tower3","server_id":"identity-b"})
            self.assertEqual([p.name for p in root.iterdir()],["Tower3"])
            self.assertEqual((folder/"keep").read_text(),"original")

    def test_legacy_suffix_preserved_and_unowned_folder_not_claimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            legacy=root/"Tower3-bfa8923b66";legacy.mkdir()
            (legacy/"keep").write_text("historical")
            canonical=root/"Tower3";canonical.mkdir()
            (canonical/"existing").write_text("unknown owner")
            with self.assertRaises(m.AppError):
                m.backup_server_dir(root,{"server_name":"Tower3","server_id":"identity-a"})
            self.assertEqual((legacy/"keep").read_text(),"historical")
            self.assertFalse((canonical/".vfe-server.json").exists())

    def test_unsafe_server_name_rejected_without_creating_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with self.assertRaises(m.AppError):
                m.backup_server_dir(root,{"server_name":"../Tower3","server_id":"identity-a"})
            self.assertEqual(list(root.iterdir()),[])


class ScheduledRemoteBackupTests(unittest.TestCase):
    def test_remote_schedule_configuration_does_not_contact_remote(self):
        with patch.object(m,"load_state",return_value={"server_id":"local"}),patch.object(m,"get_peer",return_value={}),patch.object(m,"signed_peer_json") as call:
            plan={}
            m.configure_schedule_destination(plan,{"destination_server_id":"remote","remote_path":"/mnt/user/backups/docker","remote_confirmed":True})
            self.assertEqual(plan["destination_server_id"],"remote")
            self.assertTrue(plan["remote_confirmed"])
            call.assert_not_called()

    def test_remote_schedule_requires_confirmation(self):
        with patch.object(m,"load_state",return_value={"server_id":"local"}),patch.object(m,"get_peer",return_value={}):
            with self.assertRaises(m.AppError):
                m.configure_schedule_destination({},{"destination_server_id":"remote","remote_path":"/mnt/user/backups/docker"})

    def test_remote_offline_preserves_local_versions(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(m,"get_peer",side_effect=m.AppError("offline",409)),patch.object(m,"DATA_DIR",Path(tmp)):
            job={"id":"test","created_at":"now","status":"running","versions":[{"id":"good"}],"remote_retry":True}
            m.replicate_backup(job,{"destination_server_id":"remote","remote_path":"/mnt/user/backups"},Path(tmp),"stamp")
            self.assertEqual(job["remote_status"],"failed")
            self.assertEqual(job["versions"],[{"id":"good"}])
            self.assertGreater(job["remote_next_attempt"],0)

    def test_pending_remote_copy_protects_local_archive(self):
        with patch.object(m,"backup_records",return_value=[{"remote_retry":True,"remote_status":"failed","versions":[{"id":"good"}]}]):
            with self.assertRaises(m.AppError):
                m.delete_backup_version({"id":"good","path":"/mnt/user/backups/good"})


class RemoteRetryLimitTests(unittest.TestCase):
    def pending(self,count=0):
        return {"remote_retry":True,"remote_retry_count":count,"remote_status":"failed","status":"completed","versions":[{"id":"good"}],"remote_stamp":"stamp"}

    def test_fifteen_minute_interval(self):
        job=self.pending()
        m.update_remote_retry_deadline(job,now=1000)
        self.assertEqual(job["remote_next_attempt"],1900)
        self.assertFalse(m.remote_retry_due(job,1899))
        self.assertTrue(m.remote_retry_due(job,1900))

    def test_twenty_fourth_retry_exhausts_budget(self):
        job=self.pending(23)
        m.update_remote_retry_deadline(job,now=0)
        self.assertTrue(m.remote_retry_due(job,900))
        job["remote_retry_count"]=24
        m.update_remote_retry_deadline(job,now=900)
        self.assertTrue(job["remote_retry_exhausted"])
        self.assertIsNone(job["remote_next_attempt"])
        self.assertFalse(m.remote_retry_due(job,999999))
        self.assertEqual(job["remote_status"],"failed")

    def test_success_on_final_retry_is_not_exhausted(self):
        job=self.pending(24)
        job["remote_status"]="completed"
        m.update_remote_retry_deadline(job,now=1000)
        self.assertFalse(job.get("remote_retry_exhausted",False))
        self.assertIsNone(job["remote_next_attempt"])

    def test_exhausted_local_archive_remains_protected(self):
        job=self.pending(24)
        m.update_remote_retry_deadline(job,now=1000)
        with patch.object(m,"backup_records",return_value=[job]):
            with self.assertRaises(m.AppError):
                m.delete_backup_version({"id":"good","path":"/mnt/user/backups/good"})


class RecoveryProgressTests(unittest.TestCase):
    def entry(self,cid,provider=None,group=None):
        return {"id":cid,"name":cid,"running":True,"restart":{"Name":"unless-stopped"},"network_provider":provider,"recovery_group":group}

    def test_recovery_groups_keep_dependencies_and_storage_together(self):
        entries=[self.entry("vpn"),self.entry("dependent","vpn","storage"),self.entry("shared",group="storage"),self.entry("other")]
        self.assertEqual([[e["id"] for e in group] for group in m.backup_recovery_groups(entries)],[["vpn","dependent","shared"],["other"]])

    def test_running_unhealthy_is_warning_but_stopped_dependent_stays_fenced(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_container.side_effect=lambda cid: {"State":{"Running":cid=="vpn","Health":{"Status":"unhealthy"}}}
        with patch.object(m,"DockerClient",return_value=client),patch.object(m,"HEALTH_TIMEOUT",0):
            errors,warnings=m.backup_recover_group([self.entry("vpn"),self.entry("dependent","vpn")],lambda *args:None)
        self.assertEqual(len(warnings),1)
        self.assertEqual(len(errors),1)
        client.start_container.assert_not_called()
        client.set_restart_policy.assert_called_once_with("vpn",{"Name":"unless-stopped"})

    def test_parallel_groups_report_progress_and_preserve_warning(self):
        from unittest.mock import MagicMock
        client=MagicMock()
        client.inspect_container.side_effect=lambda cid: {"State":{"Running":True,"Health":{"Status":"unhealthy" if cid=="vpn" else "healthy"}}}
        job={"runtime":[self.entry("vpn"),self.entry("other")],"phase":"restarting"}
        with patch.object(m,"DockerClient",return_value=client),patch.object(m,"HEALTH_TIMEOUT",0),patch.object(m,"backup_progress") as progress:
            self.assertEqual(m.backup_recover_runtime(job),[])
        self.assertEqual(len(job["recovery_warnings"]),1)
        self.assertEqual(client.set_restart_policy.call_count,2)
        self.assertEqual(progress.call_args.args[-2:],(2,2))
        self.assertNotIn("recovery_pending",job)


class LocalPurgeTests(unittest.TestCase):
    def test_requires_exact_confirmation(self):
        with self.assertRaises(m.AppError):
            m.purge_local_backups({"confirmation":"PURGE"})

    def test_active_operation_blocks_purge(self):
        with patch.object(m,"active_source_job",return_value=True):
            with self.assertRaises(m.AppError):
                m.purge_local_backups({"confirmation":m.PURGE_CONFIRMATION})

    def test_purge_removes_protected_data_and_keeps_outside_files(self):
        from contextlib import ExitStack
        import builtins
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            base=Path(tmp)
            root=base/"backups"
            root.mkdir()
            (root/"Tower3").mkdir()
            (root/"Tower3"/"protected").write_text("archive")
            outside=base/"outside"
            outside.write_text("keep")
            (root/"link").symlink_to(outside)
            state=base/"state"
            state.mkdir()
            stack.enter_context(patch.object(m,"DATA_DIR",state))
            stack.enter_context(patch.object(m,"active_source_job",return_value=False))
            stack.enter_context(patch.object(m,"active_destination_transaction",return_value=False))
            stack.enter_context(patch.object(m,"host_to_local",return_value=root))
            stack.enter_context(patch.object(m,"backup_catalog",return_value=[]))
            stack.enter_context(patch.object(m,"open",create=True,side_effect=lambda *a,**k:builtins.open(base/"lock","a")))
            job={"id":"purge-test","created_at":"now","status":"completed","backup_root":m.PURGE_BACKUP_ROOT,"remote_retry":True,"remote_status":"failed","versions":[]}
            m.backup_save(job)
            result=m.purge_local_backups({"confirmation":m.PURGE_CONFIRMATION})
            self.assertEqual(result["removed_entries"],2)
            self.assertEqual(list(root.iterdir()),[])
            self.assertEqual(outside.read_text(),"keep")
            saved=m.backup_records()[0]
            self.assertFalse(saved["remote_retry"])
            self.assertTrue(saved["history_hidden"])
            self.assertNotIn("events",saved)
