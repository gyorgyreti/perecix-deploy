import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import home_seed as seed


class Seed(unittest.TestCase):
    def test_render(self):
        with tempfile.TemporaryDirectory() as root:
            context = Path(root)
            pins = []
            files = {}
            for name in (*seed.REQUIREMENTS, "tool.deb", "package.whl"):
                (context / name).write_bytes(name.encode())
                files[name] = hashlib.sha256(name.encode()).hexdigest()
                if name in seed.REQUIREMENTS:
                    pins.append(files[name])
            before = dict(files)
            base = "python@sha256:" + "1" * 64

            def render(step, image):
                lock = json.dumps(
                    {"step": step, "base": image, "files": files}
                ).encode()
                args = [
                    "seed",
                    root,
                    "2" * 40,
                    step,
                    root,
                    "fixture.json",
                    hashlib.sha256(lock).hexdigest(),
                ]
                with (
                    patch.object(sys, "argv", args),
                    patch.object(Path, "read_bytes", return_value=lock),
                    patch("sys.stdout", new_callable=io.StringIO) as out,
                ):
                    seed.main()
                    return out.getvalue()

            with (
                patch.object(seed, "PINS", pins),
                patch.object(seed, "source_hashes", return_value=pins),
                patch("subprocess.Popen") as process,
                patch("shutil.disk_usage") as disk,
            ):
                disk.return_value.free = 10**11
                for step in seed.PYTHONS:
                    script = render(step, base)
                    self.assertIn("FROM " + base, script)
                    self.assertIn("--no-index", script)
                    self.assertIn("pip check", script)
                    self.assertIn(seed.PYTHONS[step], script)
                with self.assertRaises(ValueError):
                    render(step, "python:latest")
                files["package.whl"] = "0" * 64
                with self.assertRaises(ValueError):
                    render(step, base)
                process.assert_not_called()
            self.assertEqual(
                before,
                {
                    p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in context.iterdir()
                },
            )
