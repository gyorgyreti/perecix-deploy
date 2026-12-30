import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy.windows_smoke import IMPORTS, PYTHON, REQ, fingerprint, members, smoke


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

    def test_offline(self):
        req = b"cryptography==1.0"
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
