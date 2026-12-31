import contextlib
import os
import plistlib
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from deploy import tart_mac as mac


class Entry(unittest.TestCase):
    def test_probe_shutdown(self):
        for frames, status, expected in [
            ([b"synthetic", BlockingIOError()], 0, 0),
            ([b"synthetic", ConnectionResetError()], 0, 0),
            ([ConnectionResetError()], 0, 1),
            ([TimeoutError()], 0, 1),
            ([b""], 0, 1),
            ([b"wrong"], 0, 1),
            ([b"synthetic", b"extra"], 0, 1),
            ([b"synthetic", b""], 0, 1),
            ([b"synthetic", OSError()], 0, 1),
            ([b"synthetic", ConnectionResetError()], 2, 1),
            ([b"synthetic"], subprocess.TimeoutExpired("sender", 5), 1),
        ]:
            peer, endpoint, child = MagicMock(), MagicMock(), Mock()
            peer.recv.side_effect = frames
            child.wait.side_effect = [status]
            child.poll.return_value = 0
            with (
                self.subTest(frames=frames, status=status),
                patch.object(mac, "preflight"),
                patch.object(mac.socket, "AF_UNIX", 1, create=True),
                patch.object(mac.socket, "socketpair", return_value=(peer, endpoint)),
                patch.object(subprocess, "Popen", return_value=child),
            ):
                self.assertEqual(mac.main(["--probe"]), expected)
                if frames[0] == b"synthetic":
                    child.wait.assert_called_once()
                    self.assertLessEqual(child.wait.call_args.kwargs["timeout"], 5)
                    self.assertEqual(peer.recv.call_count, 2 if status == 0 else 1)
                peer.send.assert_not_called()

    def test_sink_shutdown(self):
        for stopped, error, failed in [
            (False, ConnectionResetError(), True),
            (True, ConnectionResetError(), False),
            (True, OSError(), True),
            (True, b"short", True),
        ]:
            sink, peer = mac.Sink(), Mock()
            if stopped:
                sink.stopped.set()
            peer.recv.side_effect = [error]
            sink.drain(peer)
            self.assertEqual(sink.failed, failed)

    def test_guest_control(self):
        def run_guest():
            with patch("builtins.print") as out:
                exec(mac.ARP_CONTROL, {})  # noqa: S102 - fixed guest source with mocked sockets
            return out.call_args.args[0]

        address = "02:00:00:00:00:01"
        with (
            patch.object(sys, "argv", ["-c", "eth0", address, "2", "docker0"]),
            patch("pathlib.Path") as path,
            patch("socket.AF_PACKET", 17, create=True),
            patch("socket.if_nametoindex", return_value=2, create=True),
            patch("socket.socket") as factory,
        ):
            net = path.return_value
            net.iterdir.return_value = [Path(n) for n in ("lo", "eth0", "docker0")]
            leaf = net.__truediv__.return_value.__truediv__.return_value
            leaf.is_symlink.return_value = False
            leaf.iterdir.return_value = ["eth0"]
            sock = factory.return_value.__enter__.return_value
            sock.getsockname.return_value = (None,) * 4 + (
                bytes.fromhex(address.replace(":", "")),
            )
            sock.send.return_value = 42
            self.assertEqual(run_guest(), "changed")
            sock.send.assert_not_called()
            leaf.iterdir.return_value = []
            sock.recv.side_effect = TimeoutError
            self.assertEqual(run_guest(), "quiet")
            sock.bind.assert_called_with(("eth0", 0x0806))
            sock.send.assert_called_once_with(
                bytes.fromhex(
                    "ffffffffffff 020000000001 08060001080006040001 020000000001 00000000 000000000000 c0000201"
                )
            )
            sock.recv.side_effect = None
            self.assertEqual(run_guest(), "reply")

    def test_platform_stop(self):
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(subprocess, "Popen") as start,
        ):
            for args in ([], ["--probe"], ["--storage-only"], ["--vm-probe"]):
                self.assertEqual(mac.main(args), 1)
            start.assert_not_called()

    def test_cli_checks(self):
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(mac.platform, "machine", return_value="arm64"),
            patch.object(os, "geteuid", return_value=501, create=True),
            patch.object(os, "environ", {**os.environ, "TART_HOME": str(Path.cwd())}),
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

    def test_sender_faults(self):
        for replacement in [
            's.send(b"wrong")',
            's.send(b"synthetic"); s.send(b"extra")',
            's.send(b"synthetic"); sys.exit(2)',
        ]:
            code = mac.SENDER.replace('s.send(b"synthetic")', replacement)
            with (
                self.subTest(replacement=replacement),
                patch.object(mac, "preflight"),
                patch.object(mac, "SENDER", code),
            ):
                self.assertEqual(mac.main(["--probe"]), 1)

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
                if not path.is_relative_to(self.home):
                    return info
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
                if not path.is_relative_to(self.home):
                    return info
                if path == disk:
                    info.st_nlink = 2
                return info

            self.enterContext(patch.object(Path, "lstat", linked))
        else:
            os.link(disk, self.home / "alias")
        self.assertEqual(mac.main(["--storage-only"]), 1)
        self.space.assert_not_called()

    def fake_boot(self, fault="", update=None):
        import queue
        import time

        binary = sys.executable
        self.enterContext(
            patch.object(
                mac,
                "preflight",
                return_value=(self.home, binary, mac.stamp(os.stat(binary))),
            )
        )
        self.enterContext(patch.object(mac.socket, "AF_UNIX", 1, create=True))
        peer, end = MagicMock(), MagicMock()
        end.fileno.return_value = 19
        packets = queue.Queue()

        def receive(size):
            try:
                return packets.get(timeout=0.01)
            except queue.Empty:
                raise TimeoutError from None

        peer.recv.side_effect = receive
        self.enterContext(
            patch.object(mac.socket, "socketpair", return_value=(peer, end))
        )
        child = Mock(pid=77)
        child.poll.return_value = None

        calls = []

        def start(cmd, **opts):
            if cmd[1] == "exec":
                calls.append(cmd)
                self.assertEqual(opts["env"], self.env)
                self.assertNotIn("pass_fds", opts)
                reader, writer = os.pipe()

                def feed():
                    with (
                        contextlib.suppress(OSError),
                        os.fdopen(writer, "wb") as out,
                    ):
                        out.write(update["output"])

                threading.Thread(target=feed, daemon=True).start()
                process = Mock(stdout=os.fdopen(reader, "rb"), returncode=0)
                process.poll.return_value = 0
                return process
            share = [f"--dir=trial:{update['root']}:ro"] if update else []
            self.assertEqual(
                cmd, [binary, "run", cmd[2], "--no-graphics", "--net-fd=19", *share]
            )
            self.assertNotEqual(cmd[2], mac.TEMPLATE)
            self.assertEqual(opts["pass_fds"], (19,))
            self.env = opts["env"]
            self.clone_vm = Path(self.env["TART_HOME"]) / "vms" / cmd[2]
            for name in mac.FILES:
                (self.clone_vm / name).write_bytes(b"modified")
            if fault in ("stale", "active", "swapped", "regular"):
                (self.clone_vm / "control.sock").touch()
                if fault != "regular":
                    stamps = [1, 1, 2 if fault == "swapped" else 1]
                    self.enterContext(
                        patch.object(mac, "control_stamp", side_effect=stamps)
                    )
                    client = self.enterContext(patch.object(mac.socket, "socket"))
                    check = client.return_value.__enter__.return_value
                    check.connect_ex.return_value = (
                        0 if fault == "active" else mac.errno.ECONNREFUSED
                    )
            if fault == "foreign":
                (self.clone_vm / "unknown").touch()
            if fault == "replace":
                (self.clone_vm / "disk.img").rename(self.clone_vm / "old")
                (self.clone_vm / "disk.img").write_bytes(b"foreign")
            packets.put(bytes(6) + bytes.fromhex("020000000001") + bytes(48))
            return child

        def wait(timeout):
            self.assertTrue(self.clone_vm.exists())
            if fault == "stuck":
                raise subprocess.TimeoutExpired("run", timeout)
            child.poll.return_value = 1 if fault == "bad-stop" else 0
            return child.poll.return_value

        child.wait.side_effect = wait
        self.enterContext(patch.object(subprocess, "Popen", side_effect=start))

        snapshots = measured = 0

        def execute(cmd, **opts):
            nonlocal snapshots, measured
            if cmd[0] == "/usr/sbin/lsof":
                self.assertEqual(cmd[-1], str(self.clone_vm / "control.sock"))
                return subprocess.CompletedProcess(cmd, 1, b"", b"")
            self.assertEqual(cmd[:3], [binary, "exec", self.clone_vm.name])
            self.assertEqual(opts["env"], self.env)
            self.assertLessEqual(opts["timeout"], 20)
            if fault == "timeout":
                raise subprocess.TimeoutExpired("exec", 5)
            if "link" in cmd:
                out = b'[{"ifname":"lo","link_type":"loopback"},{"ifname":"enp0s1","ifindex":2,"link_type":"ether","address":"02:00:00:00:00:01"}]'
                self.assertEqual(
                    cmd[3:9], ["/usr/bin/sudo", "-n", "--", "/usr/sbin/ip", "-j", "-d"]
                )
                snapshots += 1
                if snapshots == 2:
                    if fault == "name":
                        out = out.replace(b"enp0s1", b"enp0s2")
                    if fault == "mac":
                        out = out.replace(b":01", b":02")
                    if fault == "ifindex":
                        out = out.replace(b'"ifindex":2', b'"ifindex":3')
                if (
                    fault in ("docker", "uplink", "fake", "gateway")
                    or (fault == "appears" and snapshots == 2)
                    or (fault in ("created", "creating") and snapshots > 1)
                    or (fault == "disappears" and snapshots == 1)
                ):
                    out = (
                        out[:-1]
                        + b',{"ifname":"docker0","link_type":"ether","operstate":"DOWN","linkinfo":{"info_kind":"bridge"}}]'
                    )
                    if fault == "uplink":
                        out = out.replace(b'"ifindex"', b'"master":"docker0","ifindex"')
                    if fault == "fake":
                        out = out.replace(b'"bridge"', b'"veth"')
                    if fault == "creating" and snapshots == 2:
                        out = out.replace(b"DOWN", b"UNKNOWN")
                if fault == "extra":
                    out = out[:-1] + b",{}]"
            elif "route" in cmd:
                out = (
                    b'[{"dev":"enp0s1","dst":"default"}]' if fault == "route" else b"[]"
                )
                if fault in ("docker", "gateway"):
                    out = (
                        b'[{"dev":"docker0","protocol":"kernel","dst":"172.17.0.0/16"}]'
                    )
                    if fault == "gateway":
                        out = out.replace(b"172.17.0.0/16", b"default")
            elif "/usr/bin/python3" in cmd:
                self.assertEqual(
                    cmd[-4:],
                    [
                        "enp0s1",
                        "02:00:00:00:00:01",
                        "2",
                        "docker0"
                        if fault in ("docker", "disappears")
                        or (fault in ("created", "creating") and measured)
                        else "-",
                    ],
                )
                compile(cmd[-5], "<guest>", "exec")
                self.assertNotIn(
                    fault, ("extra", "route", "root", "gateway", "uplink", "fake")
                )
                measured += 1
                if (fault in ("created", "creating") and measured == 1) or (
                    fault == "unstable"
                ):
                    return subprocess.CompletedProcess(cmd, 0, b"changed\n")
                if fault == "down" and measured == 1:
                    return subprocess.CompletedProcess(cmd, 0, b"error-100")
                if fault == "reply":
                    return subprocess.CompletedProcess(cmd, 0, b"reply")
                if fault != "missing":
                    packets.put(
                        bytes([255]) * 6
                        + bytes.fromhex("020000000001")
                        + bytes.fromhex("08060001080006040001")
                        + bytes.fromhex("020000000001")
                        + bytes(10)
                        + bytes([192, 0, 2, 1])
                    )
                time.sleep(0.04)
                out = b"quiet"
            elif cmd[-1] == "-m":
                time.sleep(0.03)
                out = b"aarch64"
            elif cmd[-1] == "-u":
                out = b"1" if fault == "root" else b"0"
            else:
                out = b"00000000-1111-4222-8333-000000000000"
                if fault == "reboot" and snapshots == 2:
                    out = out[:-1] + b"1"
            return subprocess.CompletedProcess(cmd, 0, out)

        self.enterContext(patch.object(subprocess, "run", side_effect=execute))
        self.enterContext(patch.object(mac, "SETTLE", 0))
        self.measured = lambda: measured
        if fault == "timeout":
            self.enterContext(
                patch.object(mac.time, "monotonic", side_effect=[0, 0, 0, 300])
            )
        if update:

            def ready(readers, *_):
                if fault == "deadline":
                    self.enterContext(
                        patch.object(mac.time, "monotonic", return_value=float("inf"))
                    )
                elif fault == "cancel":
                    update["inputs"]["stop"].set()
                elif fault == "lost":
                    child.poll.return_value = 1
                elif fault == "sink":
                    self.enterContext(
                        patch.object(
                            mac.threading.Thread, "is_alive", return_value=False
                        )
                    )
                return readers, [], []

            self.enterContext(patch.object(mac.select, "select", side_effect=ready))
            result = mac.run_update(**update["inputs"])
            self.assertEqual(
                calls, [[binary, "exec", self.clone_vm.name, *update["args"]]]
            )
        else:
            result = mac.main(["--vm-probe"])
        if fault != "lost":
            child.send_signal.assert_called_once_with(mac.signal.SIGINT)
        peer.send.assert_not_called()
        self.assertEqual(
            (self.vm / "disk.img").read_bytes(), b'{"os":"linux","arch":"arm64"}'
        )
        return result

    def test_boot(self):
        self.assertEqual(self.fake_boot(), 0)
        self.assertEqual(os.listdir(self.home), ["vms"])

    def test_empty_docker_bridge(self):
        self.assertEqual(self.fake_boot("docker"), 0)

    def test_bridge_appears(self):
        self.assertEqual(self.fake_boot("appears"), 0)

    def test_network_settles(self):
        for fault in ("created", "creating", "down"):
            with self.subTest(fault=fault):
                self.assertEqual(self.fake_boot(fault), 0)
                self.assertEqual(self.measured(), 2)
                self.assertEqual(os.listdir(self.home), ["vms"])

    def test_network_never_settles(self):
        self.assertEqual(self.fake_boot("unstable"), 1)
        self.assertEqual(self.measured(), 15)
        self.assertEqual(os.listdir(self.home), ["vms"])

    def test_bridge_disappears(self):
        self.assertEqual(self.fake_boot("disappears"), 0)

    def test_boot_rejected(self):
        for fault in (
            "root",
            "extra",
            "route",
            "missing",
            "reply",
            "bad-stop",
            "name",
            "mac",
            "ifindex",
            "reboot",
            "gateway",
            "uplink",
            "fake",
            "timeout",
        ):
            with self.subTest(fault=fault):
                self.assertEqual(self.fake_boot(fault), 1)
                self.assertEqual(os.listdir(self.home), ["vms"])

    def test_unconfirmed_stop(self):
        self.assertEqual(self.fake_boot("stuck"), 1)
        self.assertTrue((self.home / ".vm-probe.lock").exists())
        self.assertTrue((self.clone_vm / "disk.img").exists())
        self.assertEqual(mac.main(["--vm-probe"]), 1)

    def test_stale_control(self):
        self.assertEqual(self.fake_boot("stale"), 0)
        self.assertEqual(os.listdir(self.home), ["vms"])

    def check_preserved(self, fault):
        self.assertEqual(self.fake_boot(fault), 1)
        self.assertTrue((self.home / ".vm-probe.lock").exists())
        self.assertTrue((self.clone_vm / "control.sock").exists())
        self.assertTrue((self.clone_vm / "disk.img").exists())

    def test_active_control(self):
        self.check_preserved("active")

    def test_swapped_control(self):
        self.check_preserved("swapped")

    def test_regular_control(self):
        self.check_preserved("regular")

    def test_foreign(self):
        self.assertEqual(self.fake_boot("foreign"), 1)
        self.assertTrue((self.clone_vm / "unknown").exists())
        self.assertTrue((self.clone_vm / "disk.img").exists())

    @unittest.skipUnless(os.name == "posix", "rename open file")
    def test_replaced(self):
        self.assertEqual(self.fake_boot("replace"), 1)
        self.assertEqual((self.clone_vm / "disk.img").read_bytes(), b"foreign")


class ArpControl(unittest.TestCase):
    def measure(self, names=("lo", "enp0s1"), bridge="-", sent=42, reply=TimeoutError):
        import contextlib
        import io

        address = "02:00:00:00:00:01"
        net = MagicMock()
        net.iterdir.return_value = [Mock() for _ in names]
        for item, name in zip(net.iterdir.return_value, names, strict=True):
            item.name = name
        folder = net.__truediv__.return_value
        folder.iterdir.return_value = []
        folder.__truediv__.return_value.is_symlink.return_value = False
        folder.__truediv__.return_value.iterdir.return_value = []
        fake = MagicMock()
        fake.if_nametoindex.return_value = 2
        sock = fake.socket.return_value.__enter__.return_value
        sock.getsockname.return_value = (0, 0, 0, 0, bytes.fromhex("020000000001"))
        sock.send.return_value = sent
        sock.recv.side_effect = [reply]
        out = io.StringIO()
        with (
            patch.dict(
                sys.modules,
                {"socket": fake, "pathlib": Mock(Path=Mock(return_value=net))},
            ),
            patch.object(sys, "argv", ["-c", "enp0s1", address, "2", bridge]),
            contextlib.redirect_stdout(out),
        ):
            exec(compile(mac.ARP_CONTROL, "<guest>", "exec"), {})  # noqa: S102
        return out.getvalue().strip(), sock.send.called

    def test_words(self):
        docker = ("lo", "enp0s1", "docker0")
        self.assertEqual(self.measure(), ("quiet", True))
        self.assertEqual(self.measure(docker, "docker0"), ("quiet", True))
        # The likely boot race: nothing is sent once the interfaces differ.
        self.assertEqual(self.measure(docker), ("changed", False))
        self.assertEqual(self.measure(bridge="docker0"), ("changed", False))
        self.assertEqual(self.measure(sent=1), ("error-send", True))
        self.assertEqual(self.measure(reply=OSError(100, "")), ("error-100", True))
        self.assertEqual(self.measure(reply=b"frame"), ("reply", True))


class Provider(unittest.TestCase):
    def test_template_pin(self):
        encode = mac.transfer.guest.encode
        with tempfile.TemporaryFile() as config:
            config.write(b'{"x":1}')
            config.flush()
            sources = dict.fromkeys(mac.FILES, config)
            stamps = {name: ((1, i), 7, 10, 20) for i, name in enumerate(mac.FILES)}

            def check(template, **changes):
                current = {**stamps, **changes}
                proof = mac._HostProof(Path(), "", "", encode(template), b"", b"")
                with patch.object(mac, "stamp", side_effect=current.values()):
                    proof.check_template(sources)

            pinned = mac.template_pin(sources, stamps)
            touched = {"config.json": ((1, 0), 7, 10, 21)}
            check(stamps)
            check(pinned, **touched)
            with self.assertRaisesRegex(mac.Blocked, "template-pin"):
                check(stamps, **touched)
            for name, changed in (
                ("config.json", ((1, 9), 7, 10, 20)),
                ("config.json", ((1, 0), 7, 11, 20)),
                ("disk.img", ((1, 2), 7, 10, 21)),
                ("nvram.bin", ((1, 1), 7, 10, 21)),
            ):
                with (
                    self.subTest(name=name),
                    self.assertRaisesRegex(mac.Blocked, "template-pin"),
                ):
                    check(pinned, **{name: changed})
            config.seek(0)
            config.write(b'{"x":2}')
            with self.assertRaisesRegex(mac.Blocked, "template-pin"):
                check(pinned)

    def test_closed(self):
        inputs = dict.fromkeys(
            [
                "parent",
                "argv",
                "cwd",
                "home",
                "task",
                "run",
                "docker",
                "env",
                "expected_seal",
            ]
        )
        with patch.object(mac.stage, "stage_bundle") as stage:
            stopped = mac.run_update(**inputs)
            self.assertTrue(stopped.pop("reason"))
            self.assertEqual(stopped, mac.transfer.guest.STOP)
            with patch.object(mac, "_host_proof", return_value=True):
                self.assertEqual(mac.run_update(**inputs)["reason"], "assignment")
            stage.assert_not_called()

    def test_reason(self):
        self.assertEqual(mac.stop_reason(mac.Blocked("vm-timeout")), "vm-timeout")
        self.assertEqual(mac.stop_reason(mac.Blocked("/Users/x y")), "Blocked-unknown")
        try:
            mac.stage.require(False)
        except ValueError as exc:
            self.assertRegex(
                mac.stop_reason(exc), r"^ValueError-home_evidence\.require\.\d+$"
            )

    def test_space_named_before_staging(self):
        files = {name: {"size": 1 << 30} for name in (mac.IMAGE, *mac.PI_OUTPUTS)}
        task = {"build": {"files": files}}
        with patch.object(mac.shutil, "disk_usage") as disk:
            disk.return_value.free = 51 << 30
            mac.check_stage_space(Path(), task)
            disk.return_value.free -= 1
            with self.assertRaisesRegex(mac.Blocked, "^free-space-50GB-of-52GB$"):
                mac.check_stage_space(Path(), task)

    def test_update(self):
        import test_home_transfer as fixtures

        fixtures.Transfer.setUpClass()
        trial = fixtures.stage.TrialStage()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        trial.bundle_fixture()
        inputs = {
            "parent": trial.home,
            "argv": trial.argv,
            "cwd": trial.repo,
            "home": trial.home,
            "task": trial.task,
            "run": trial.task["run_id"],
            "docker": trial.fake.cli,
            "env": trial.fake.env,
        }
        passed = {"retry": False, "status": "passed"}
        answer = mac.transfer.guest.encode(passed)
        for output, fault in (
            (answer, ""),
            (b"+ cut 1: OK\n+ cut 2: OK\n" + answer, ""),
            (b"cut 1: OK\n" + answer, ""),
            (b"+ " + b"x" * 201 + b"\n" + answer, ""),
            (b"+ \x1b\n" + answer, ""),
            (b"+ x\n" * 18000 + answer, ""),
            (b"x" * mac.transfer.guest.REPLY, ""),
            (b"unknown", ""),
            *(
                (mac.transfer.guest.encode(passed), reason)
                for reason in ("stuck", "deadline", "lost", "sink", "cancel")
            ),
        ):
            with (
                self.subTest(output=output, fault=fault),
                unittest.mock.patch.object(
                    mac.stage, "stage_bundle", wraps=mac.stage.stage_bundle
                ) as bundle,
            ):
                staged = trial.bundle()
                root, receipt, seal, _ = staged
                inputs["expected_seal"] = seal
                inputs["stop"] = mac.threading.Event()
                inputs["report"] = report = Mock()
                good = output.endswith(b"OK\n" + answer) and output[:1] == b"+"
                bundle.reset_mock()
                bundle.return_value = staged
                fixture = Storage()
                try:
                    fixture.setUp()
                    with mac.locked_template(fixture.home) as sources:
                        stamps = {
                            k: mac.stamp((fixture.vm / k).lstat()) for k in mac.FILES
                        }
                        template = mac.transfer.guest.encode(
                            mac.template_pin(sources, stamps)
                        )
                    proof = mac._HostProof(
                        fixture.home,
                        "a" * 64,
                        "test",
                        template,
                        fixtures.Transfer.bootstrap,
                        fixtures.Transfer.package,
                    )
                    args = mac.transfer.update_args(
                        bootstrap=proof.bootstrap,
                        package=proof.package,
                        receipt=receipt,
                        expected_seal=seal,
                        run=inputs["run"],
                        task=trial.task,
                        boot="00000000-1111-4222-8333-000000000000",
                    )
                    with patch.object(mac, "_host_proof", return_value=proof):
                        result = fixture.fake_boot(
                            fault,
                            {
                                "root": root,
                                "inputs": inputs,
                                "args": args,
                                "output": output,
                            },
                        )
                    bundle.assert_called_once_with(
                        trial.home,
                        trial.argv,
                        trial.repo,
                        home=trial.home,
                        task=trial.task,
                        docker=trial.fake.cli,
                        env=trial.fake.env,
                        stop=inputs["stop"],
                    )
                    if fault:
                        self.assertTrue(result.pop("reason"))
                    if good:
                        self.assertEqual(
                            [call.args for call in report.call_args_list],
                            [("cut 1: OK",), ("cut 2: OK",)],
                        )
                    result.pop("reason", None)
                    self.assertEqual(
                        result,
                        passed
                        if not fault and (good or output == answer)
                        else mac.transfer.guest.STOP,
                    )
                    self.assertEqual(root.exists(), fault == "stuck")
                    self.assertEqual(fixture.clone_vm.exists(), fault == "stuck")
                finally:
                    fixture.doCleanups()
