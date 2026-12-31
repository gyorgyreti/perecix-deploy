import json
import os
import stat
import struct
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import test_home_export as fixtures
from deploy import home_import as guest


class ImportTest(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ExportTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root = fixture.root
        if self._testMethodName == "test_classic_import":
            fixture.classic()
        self.path, data = fixture.run_export()
        self.pin = data["workshop"]
        self.boot = str(uuid4())
        self.run_id = uuid4().hex
        self.task = uuid4().hex
        self.record = guest.seal({"run_id": self.run_id, "task_id": self.task, **data})
        self.log = self.root / "log"
        self.log.touch()
        fake = self.root / "docker.py"
        fake.write_text("""
import sys,json,os
from pathlib import Path
base=Path(__file__).parent
args=sys.argv[1:]
assert args[:2]==["--host","unix:///run/docker.sock"]
assert "DOCKER_HOST" not in os.environ
cmd=" ".join(args[2:])
with (base/"log").open("a") as out: print(cmd,file=out)
state=base/"loaded"
image=json.loads((base/"image").read_text())
iid=image["Id"]
if (base/"containerd").exists() or (base/"foreign").exists(): iid=image["Id"]="sha256:"+"9"*64
tag=image["RepoTags"][0]
if cmd=="container ls --all --quiet": pass
elif cmd=="image ls --all --quiet --no-trunc":
    if state.exists() or (base/"dirty").exists(): print(iid)
elif cmd=="image load":
    assert sys.stdin.buffer.read()==(base/"fixture").read_bytes()
    state.touch()
elif cmd=="info --format {{json .DriverStatus}}":
    print('[["driver-type","io.containerd.snapshotter.v1"]]' if (base/"containerd").exists() else '[["Backing Filesystem","extfs"]]')
elif cmd=="image inspect "+iid:
    image["RepoTags"]=[]
    if (base/"wrong").exists(): image["Id"]="wrong"
    print(json.dumps([image]))
elif cmd=="image ls --all --quiet --no-trunc "+tag:
    if (base/"collision").exists(): print("foreign")
elif cmd=="image tag "+iid+" "+tag: (base/"tagged").touch()
elif cmd=="image inspect "+tag:
    assert (base/"tagged").exists()
    if (base/"arch").exists(): image["Architecture"]="amd64"
    print(json.dumps([image]))
else: sys.exit(3)
""")
        layers = json.loads(fixture.files[fixture.row["Config"]])["rootfs"]["diff_ids"]
        self.image = dict(fixture.image, RootFS={"Type": "layers", "Layers": layers})
        (self.root / "image").write_text(json.dumps(self.image))
        self.enterContext(
            patch.object(guest, "CLI", (sys.executable, str(fake), *guest.CLI[1:]))
        )
        self.enterContext(patch.object(guest, "local_daemon"))
        self.enterContext(patch.object(guest, "STAGE", self.path.parent))
        self.marker = self.root / "marker"
        self.marker.write_bytes(f"{self.boot} {self.task}".encode())
        self.enterContext(patch.object(guest, "MARKER", self.marker))
        self.enterContext(patch.object(guest, "current_boot", return_value=self.boot))
        self.enterContext(patch.object(guest, "private"))
        self.enterContext(
            patch.object(guest, "open_private", lambda path: path.open("rb"))
        )
        self.disk = guest.shutil.disk_usage

    def invoke(self):
        return guest.import_workshop(
            json.dumps(self.record).encode(),
            expected_seal=self.record["manifest_sha256"],
            run=self.run_id,
            task=self.task,
            boot=self.boot,
        )

    def test_classic_import(self):
        self.assertEqual(self.invoke()["HOME_WORKSHOP_ID"], self.pin["id"])

    def test_import(self):
        with patch.dict(os.environ, DOCKER_HOST="tcp://invalid"):
            self.assertEqual(
                self.invoke(),
                {
                    "HOME_WORKSHOP_ID": self.pin["id"],
                    "PERECIX_BOOT_TAG": ":deploy-" + "a" * 32,
                },
            )
        self.assertTrue(self.path.exists())

    def test_containerd_store(self):
        # Docker 29 names the same image by its manifest.
        (self.root / "containerd").touch()
        self.assertEqual(self.invoke()["HOME_WORKSHOP_ID"], "sha256:" + "9" * 64)

    def test_other_id_or_layers(self):
        self.reject_tag("foreign")
        (self.root / "foreign").unlink()
        (self.root / "loaded").unlink()
        (self.root / "containerd").touch()
        self.image["RootFS"]["Layers"] = ["sha256:" + "8" * 64]
        (self.root / "image").write_text(json.dumps(self.image))
        self.assertRaises(ValueError, self.invoke)
        self.assertFalse((self.root / "tagged").exists())

    def test_bad_seal(self):
        self.record["size"] += 1
        self.assertRaises(ValueError, self.invoke)
        self.assertFalse(self.log.read_text())

    def test_bad_digest(self):
        self.path.write_bytes(bytes(self.record["size"]))
        self.assertRaises(ValueError, self.invoke)
        self.assertFalse(self.log.read_text())

    def test_dirty(self):
        (self.root / "dirty").touch()
        self.assertRaises(ValueError, self.invoke)
        self.assertFalse((self.root / "loaded").exists())

    def reject_tag(self, reason):
        (self.root / reason).touch()
        self.assertRaises(ValueError, self.invoke)
        self.assertFalse((self.root / "tagged").exists())

    def test_wrong_id(self):
        self.reject_tag("wrong")

    def test_existing_tag(self):
        self.reject_tag("collision")

    def test_wrong_final_arch(self):
        (self.root / "arch").touch()
        self.assertRaises(ValueError, self.invoke)

    def test_space(self):
        self.disk.return_value.free = guest.RESERVE - 1
        self.assertRaises(ValueError, self.invoke)
        self.assertFalse(self.log.read_text())
        self.disk.side_effect = [
            SimpleNamespace(free=n) for n in (guest.RESERVE, guest.RESERVE - 1)
        ]
        self.assertRaises(ValueError, self.invoke)
        self.assertTrue((self.root / "tagged").exists())

    def test_missing_marker(self):
        self.marker.unlink()
        self.assertRaises(FileNotFoundError, self.invoke)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.log.read_text())

    def test_stale_marker(self):
        for marker in (f"{uuid4()} {self.task}", f"{self.boot} {self.run_id}"):
            self.marker.write_bytes(marker.encode())
            self.assertRaises(ValueError, self.invoke)
        self.assertFalse(self.log.read_text())

    def test_invalid_archive_with_matching_digest(self):
        data = bytes(self.record["size"])
        self.path.write_bytes(data)
        del self.record["manifest_sha256"]
        self.record["sha256"] = fixtures.digest(data)
        self.record = guest.seal(self.record)
        self.assertRaises(ValueError, self.invoke)
        self.assertFalse(self.log.read_text())


class Daemon(unittest.TestCase):
    def check(self, peer, uid=0, files=None, main=b"42\n"):
        files = files or {1: "/usr/lib/systemd/systemd", 42: "/usr/bin/dockerd"}
        sock = MagicMock()
        sock.__enter__.return_value.getsockopt.return_value = struct.pack(
            "iII", peer, uid, 0
        )
        info = SimpleNamespace(st_mode=stat.S_IFSOCK | 0o660, st_uid=0)
        with (
            patch.object(guest, "SOCKET", Mock(lstat=lambda: info)),
            patch.object(guest.socket, "socket", return_value=sock),
            patch.object(guest.socket, "AF_UNIX", 1, create=True),
            patch.object(guest.socket, "SO_PEERCRED", 17, create=True),
            patch.object(guest, "executable", files.get),
            patch.object(guest.subprocess, "run") as start,
            patch.object(guest.subprocess, "check_output", return_value=main),
        ):
            guest.local_daemon()
            return start.call_count

    def test_direct(self):
        self.assertEqual(self.check(42), 0)

    def test_socket_activation(self):
        self.assertEqual(self.check(1), 1)

    def test_refused(self):
        for options in (
            {"peer": 42, "uid": 1000},
            {"peer": 1, "main": b"0\n"},
            {"peer": 1, "files": {1: "/sbin/other", 42: "/usr/bin/dockerd"}},
            {"peer": 1, "files": {1: "/usr/lib/systemd/systemd", 42: "/tmp/dockerd"}},
        ):
            with self.subTest(options), self.assertRaises(ValueError):
                self.check(**options)
