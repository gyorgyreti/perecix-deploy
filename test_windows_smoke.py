import io
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import windows_smoke
from deploy.windows_smoke import IMPORTS, PYTHON, REQ, fingerprint, members, smoke

EPOCH = "wheels/winrt_windows_devices_bluetooth-4!10.0.28000.3231-py3-none-any.whl"


def bundle(entries):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name, value in entries:
            item = tarfile.TarInfo(name)
            if isinstance(value, bytes):
                item.size = len(value)
                archive.addfile(item, io.BytesIO(value))
            else:
                item.type = value[0]
                item.linkname = "python/python.exe"
                archive.addfile(item)
    return data.getvalue()


class WindowsSmoke(unittest.TestCase):
    def test_child_cleanup(self):
        def child(args, *, check):
            self.assertTrue(check)
            self.assertEqual(
                args[:-1],
                [
                    sys.executable,
                    "-I",
                    str(Path(windows_smoke.__file__).resolve()),
                    "--child",
                    "runtime",
                    "pin",
                ],
            )
            root = Path(args[-1])
            self.assertTrue(root.is_dir())
            (root / "module.pyd").touch()
            raise subprocess.CalledProcessError(1, args)

        with patch.object(subprocess, "run", side_effect=child) as invoke:
            with self.assertRaises(subprocess.CalledProcessError):
                windows_smoke.run_smoke("runtime", "pin")
            self.assertFalse(Path(invoke.call_args.args[0][-1]).exists())
        with (
            patch.object(subprocess, "run"),
            patch.object(tempfile, "TemporaryDirectory") as tmp,
        ):
            tmp.return_value.__exit__.side_effect = PermissionError
            with self.assertRaises(PermissionError):
                windows_smoke.run_smoke("runtime", "pin")

    def test_archives(self):
        for inner in (True, False):
            prefix = "python/" if inner else "wheels/"
            for name, value in [
                ("../out", b"x"),
                ("C:/bad", b"x"),
                ("a\\b", b"x"),
                ("a:b", b"x"),
                ("LPT1 .txt", b"x"),
                ("con", b"x"),
                ("a.", b"x"),
                ("a ", b"x"),
                ("link", (tarfile.SYMTYPE,)),
                ("link", (tarfile.LNKTYPE,)),
                ("PYTHON.EXE", b"x"),
            ]:
                data = bundle([(prefix + "python.exe", b"x"), (prefix + name, value)])
                with (
                    self.subTest(name=name, inner=inner),
                    self.assertRaises(ValueError),
                ):
                    members(data, inner)
        with self.assertRaises(ValueError):
            members(bundle([("python/other", b"x")]), True)

    def test_epoch(self):
        base = [(REQ, b"x"), (PYTHON, b"x")]
        entries = members(bundle(base + [(EPOCH, b"x")]))
        pin = fingerprint(entries)
        changed = EPOCH.replace("4!", "5!")
        self.assertNotEqual(pin, fingerprint(members(bundle(base + [(changed, b"x")]))))
        for bad in (
            EPOCH.replace("4!", "4!2!"),
            EPOCH.replace("4!", "!"),
            EPOCH.replace("4!", "x!"),
            EPOCH.replace("!10", "!foo"),
            EPOCH.replace("!10", "!10."),
            EPOCH.replace("py3", "py!3"),
            EPOCH.replace("winrt", "win!rt"),
            EPOCH.replace("winrt", "NUL.winrt"),
            EPOCH.replace("winrt", "../winrt"),
            "wheels/x!y.whl",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    members(bundle(base + [(bad, b"x")]))
                with self.assertRaises(ValueError):
                    fingerprint(entries | {bad: entries[EPOCH]})
        with self.assertRaises(ValueError):
            members(
                bundle([("python/python.exe", b"x"), ("python/" + EPOCH, b"x")]), True
            )

    def test_bad_requirements(self):
        for req in (
            b"-r other.txt",
            b"--index-url https://example.invalid",
            b"x @ https://example.invalid",
            b"x[extra]==1",
            b"--option==1",
            b'x==1; sys_platform == "darwin" and platform_machine == "arm64"',
            b'x==1; sys_platform != "darwin" or platform_machine != "x86_64" or os_name == "nt"',
        ):
            data = bundle([(REQ, req), (PYTHON, b"x"), (EPOCH, b"x")])
            with (
                self.subTest(req=req),
                patch.object(Path, "read_bytes", return_value=req),
            ):
                package = Mock()
                package.stat.return_value.st_size = len(data)
                package.read_bytes.return_value = data
                with self.assertRaises(ValueError):
                    smoke(package, fingerprint(members(data)), Path("."))

    def test_offline(self):
        req = (
            b'cryptography==48.0.1; sys_platform == "darwin" and platform_machine == "x86_64"\n'
            b'cryptography==50.0.2; sys_platform != "darwin" or platform_machine != "x86_64"\n'
            b'bleak==3.1.0; sys_platform == "darwin" or sys_platform == "win32"\n'
        )
        entries = [
            (REQ, req),
            (PYTHON, bundle([("python/python.exe", b"fixture")])),
            ("wheels/cryptography-1.whl", b"fixture"),
        ]
        data = bundle(entries)
        pin = fingerprint(members(data))
        for index in range(3):
            with self.assertRaises(ValueError):
                fingerprint(members(bundle(entries[:index] + entries[index + 1 :])))
        with self.assertRaises(ValueError):
            fingerprint(members(bundle(entries + [("extra", b"x")])))

        entries.append((EPOCH, b"fixture"))
        data = bundle(entries)
        pin = fingerprint(members(data))
        updater = Mock(WINDOWS=True)
        updater.venv_python = lambda path: path / "venv/Scripts/python.exe"

        def unpack(raw, folder):
            self.assertEqual(raw, data)
            (folder / "wheels").mkdir(parents=True)
            for name, content in entries:
                (folder / name).write_bytes(content)

        def build(folder):
            (folder / PYTHON).unlink()
            (folder / "python").mkdir()
            (folder / "python/python.exe").write_bytes(b"fixture")
            python = str(updater.venv_python(folder))
            run = updater.subprocess.run
            run([str(folder / "python/python.exe"), "-m", "venv", str(folder / "venv")])
            run(
                [
                    python,
                    "-m",
                    "pip",
                    "install",
                    "--quiet",
                    "--no-index",
                    "--find-links",
                    str(folder / "wheels"),
                    "-r",
                    str(folder / REQ),
                ]
            )
            run([python, "-c", "import websockets, cryptography"])

        updater.unpack = unpack
        updater.build_runtime = build
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict("sys.modules", {"controller": Mock(updater=updater)}),
            patch("subprocess.run") as run,
        ):
            root = Path(tmp)
            package = root / "runtime.tar.gz"
            package.write_bytes(data)
            with self.assertRaises(ValueError):
                smoke(package, "0" * 64, root)
            run.assert_not_called()
            with patch.object(
                Path,
                "read_bytes",
                autospec=True,
                side_effect=lambda p: req if p.name == REQ else data,
            ):
                smoke(package, pin, root)
            self.assertEqual(
                run.call_args.args[0],
                [str(updater.venv_python(root / "trial")), "-I", "-c", IMPORTS],
            )
            self.assertIn("--no-index", run.call_args_list[2].args[0])
