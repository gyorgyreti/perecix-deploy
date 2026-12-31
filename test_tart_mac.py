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
            for args in ([], ["--probe"]):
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
                plistlib.dumps({"FilesystemType": "apfs"}),
            ]
            self.assertEqual(mac.main([]), 0)
            template.assert_called_once()
            self.assertEqual(
                [call.args[1] for call in read.call_args_list],
                ["--version", "run", "info"],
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
