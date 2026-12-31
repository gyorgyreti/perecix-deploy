import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import tart_mac as mac


class Entry(unittest.TestCase):
    def test_platform_stop(self):
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(subprocess, "Popen") as start,
        ):
            for args in ([], ["--probe"], ["--storage-only"]):
                self.assertEqual(mac.main(args), 1)
            start.assert_not_called()

    def test_cli_checks(self):
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(mac.platform, "machine", return_value="arm64"),
            patch.object(os, "geteuid", return_value=501, create=True),
            patch.dict(os.environ, {"TART_HOME": str(Path.cwd())}),
            patch.object(mac.shutil, "which", return_value="/bin/tart"),
            patch.object(mac, "check_template") as template,
            patch.object(
                mac.shutil, "disk_usage", return_value=Mock(free=32 * 1024**3)
            ) as space,
            patch.object(mac, "read_command") as read,
            patch.object(mac, "discard_child") as start,
        ):
            flags = b"  --net-fd <fd>\n  --no-graphics\n"
            read.side_effect = [
                b"2.43.0",
                flags,
                b"Filesystem blocks\n/dev/disk3s1 100",
                plistlib.dumps(
                    {
                        "FilesystemType": "apfs",
                        "DeviceNode": "/dev/disk3s1",
                        "MountPoint": str(Path.cwd()),
                    }
                ),
            ]
            self.assertEqual(mac.main([]), 0)
            template.assert_called_once()
            self.assertEqual(
                [call.args[1] for call in read.call_args_list],
                ["--version", "run", "-P", "info"],
            )
            read.side_effect = [b"2", flags.replace(b"--net-fd", b"--net-fd-other")]
            self.assertEqual(mac.main(["--probe"]), 1)
            space.return_value.free -= 1
            read.side_effect = [b"2", flags]
            self.assertEqual(mac.main(["--probe"]), 1)
            start.assert_not_called()


@unittest.skipUnless(os.name == "posix", "Unix descriptor passing and locks")
class Unix(unittest.TestCase):
    def test_sender_entry(self):
        with patch.object(mac, "preflight"):
            self.assertEqual(mac.main(["--probe"]), 0)

    def test_timeout_and_failure(self):
        for code, reason in [
            ("import time; time.sleep(10)", "timeout"),
            ("raise SystemExit(2)", "child"),
        ]:
            with self.assertRaisesRegex(mac.Blocked, reason):
                mac.discard_child([sys.executable, "-I", "-B", "-c", code], 1)

    def test_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            vm = home / "vms" / mac.TEMPLATE
            vm.mkdir(parents=True)
            for path in (vm.parent, vm):
                path.chmod(0o700)
            for name in ("config.json", "disk.img", "nvram.bin"):
                (vm / name).write_bytes(b'{"os":"linux","arch":"arm64"}')
            mac.check_template(home)
            code = "import sys,fcntl; f=open(sys.argv[1],'r+'); fcntl.lockf(f,fcntl.LOCK_EX); print('ready',flush=True); input()"
            with subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", code, str(vm / "config.json")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            ) as locker:
                try:
                    self.assertEqual(locker.stdout.readline(), b"ready\n")
                    with self.assertRaisesRegex(mac.Blocked, "busy"):
                        mac.check_template(home)
                finally:
                    locker.kill()
            (vm / "state.vzvmsave").touch()
            with self.assertRaisesRegex(mac.Blocked, "suspended"):
                mac.check_template(home)


class Storage(unittest.TestCase):
    def setUp(self):
        import contextlib

        stack = self.enterContext(contextlib.ExitStack())
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.vm = self.home / "vms" / mac.TEMPLATE
        self.vm.mkdir(parents=True, mode=0o700)
        self.vm.parent.chmod(0o700)
        for name in mac.FILES:
            (self.vm / name).write_bytes(b'{"os":"linux","arch":"arm64"}')
        if os.name == "nt":
            # Windows descriptor and path timestamps can differ.
            stack.enter_context(
                patch.object(
                    mac, "stamp", lambda info: (mac.identity(info), info.st_size)
                )
            )
            original = Path.lstat

            def unix_stat(path):
                info = original(path)
                result = Mock(
                    **{
                        name: getattr(info, name)
                        for name in (
                            "st_dev",
                            "st_ino",
                            "st_uid",
                            "st_nlink",
                            "st_size",
                        )
                    }
                )
                result.st_mode = info.st_mode & ~0o022
                return result

            stack.enter_context(patch.object(Path, "lstat", unix_stat))
            for key in ("O_NOFOLLOW", "O_NONBLOCK"):
                stack.enter_context(patch.object(os, key, 0, create=True))
            stack.enter_context(patch.object(os, "geteuid", lambda: 0, create=True))
            stack.enter_context(
                patch.object(
                    mac,
                    "check_folder",
                    side_effect=lambda path, *a, **kw: mac.identity(path.lstat()),
                )
            )
            stack.enter_context(patch.object(mac, "lock_config", self.lock))
        self.config = None
        self.space = stack.enter_context(patch.object(mac, "check_space"))
        stack.enter_context(patch.object(mac, "preflight", return_value=self.home))
        self.clone = stack.enter_context(
            patch.object(mac, "clone_file", self.copy_file)
        )

    def lock(self, stream):
        self.config = stream

    def copy_file(self, stream, path):
        if self.config is not None:
            self.assertFalse(self.config.closed)
        stream.seek(0)
        with path.open("xb") as output:
            output.write(stream.read(1024))

    def test_entry(self):
        self.assertEqual(mac.main([]), 0)
        self.space.assert_not_called()
        self.assertEqual(mac.main(["--storage-only"]), 0)
        self.assertEqual(self.space.call_count, 2)
        self.assertEqual(os.listdir(self.home), ["vms"])
        with mac.private_storage(self.home) as env:
            root = Path(env["TART_HOME"])
            self.assertNotEqual(root, self.home)
            self.assertEqual(env["TART_NO_AUTO_PRUNE"], "1")
            self.assertEqual(
                set(os.listdir(root / "vms" / mac.TEMPLATE)), set(mac.FILES)
            )
        self.assertFalse(root.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX record locks")
    def test_lock_during_each_copy(self):
        code = """
import fcntl, sys
with open(sys.argv[1], "r+") as stream:
    try:
        fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
    sys.exit(1)
"""

        def check_lock(stream, path):
            subprocess.run(
                [sys.executable, "-I", "-B", "-c", code, str(self.vm / "config.json")],
                check=True,
                timeout=3,
            )
            self.copy_file(stream, path)

        with patch.object(mac, "clone_file", check_lock):
            self.assertEqual(mac.main(["--storage-only"]), 0)

    def test_exclusive_directory(self):
        existing = self.home / ".probe-fixed"
        existing.mkdir()
        with patch.object(mac.secrets, "token_hex", return_value="fixed"):
            self.assertEqual(mac.main(["--storage-only"]), 1)
        self.assertTrue(existing.is_dir())

    def test_source_change(self):
        def change(stream, path):
            self.copy_file(stream, path)
            if path.name == "disk.img":
                (self.vm / "extra").touch()

        with patch.object(mac, "clone_file", change):
            self.assertEqual(mac.main(["--storage-only"]), 1)
        self.assertTrue((self.vm / "extra").exists())
        self.assertEqual(os.listdir(self.home), ["vms"])

    def test_space_loss(self):
        self.space.side_effect = [None, mac.Blocked("free-space")]
        self.assertEqual(mac.main(["--storage-only"]), 1)
        self.assertEqual(os.listdir(self.home), ["vms"])

    def test_failure_retains_unknown(self):
        def fail(stream, path):
            if path.name == "disk.img":
                path.write_bytes(b"unknown")
                raise OSError()
            self.copy_file(stream, path)

        with patch.object(mac, "clone_file", fail):
            self.assertEqual(mac.main(["--storage-only"]), 1)
        (root,) = self.home.glob(".probe-*")
        vm = root / "vms" / mac.TEMPLATE
        self.assertEqual(os.listdir(vm), ["disk.img"])
        self.assertEqual((vm / "disk.img").read_bytes(), b"unknown")

    def test_corruption(self):
        def corrupt(stream, path):
            self.copy_file(stream, path)
            if path.name == "disk.img":
                with path.open("r+b") as output:
                    output.write(b"!")

        with patch.object(mac, "clone_file", corrupt):
            self.assertEqual(mac.main(["--storage-only"]), 1)
        self.assertEqual(os.listdir(self.home), ["vms"])

    def test_hard_link(self):
        disk = self.vm / "disk.img"
        if os.name == "nt":
            original = Path.lstat

            def linked(path):
                info = original(path)
                if path == disk:
                    info.st_nlink = 2
                return info

            self.enterContext(patch.object(Path, "lstat", linked))
        else:
            os.link(disk, self.home / "alias")
        self.assertEqual(mac.main(["--storage-only"]), 1)
        self.space.assert_not_called()
