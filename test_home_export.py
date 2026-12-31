import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import home_export as export


def encoded(value):
    return json.dumps(value).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def archive(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in files.items():
            item = tarfile.TarInfo(name)
            if name.endswith("/"):
                item.type = tarfile.DIRTYPE
            item.size = len(data)
            if name == "link":
                item.type = tarfile.SYMTYPE
                item.linkname = "../outside"
            tar.addfile(item, io.BytesIO(data))
    return out.getvalue()


class ExportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        cli = self.root / "fake.py"
        cli.write_text("""
import sys,os
from pathlib import Path
args=sys.argv[1:]
iid=os.environ["HOME_WORKSHOP_ID"]
base=Path(__file__).parent
if args==["image","inspect",iid]:
    print(os.environ["ROW"])
elif args==["image","save",iid]:
    (base/"called").touch()
    sys.stdout.buffer.write((base/"fixture").read_bytes())
    sys.exit(int(os.environ.get("FAIL",0)))
else:
    sys.exit(2)
""")
        self.cli = [sys.executable, str(cli)]
        layer = b"test layer"
        config = encoded(
            dict(
                os="linux",
                architecture="arm64",
                rootfs=dict(type="layers", diff_ids=["sha256:" + digest(layer)]),
            )
        )
        tag = ":deploy-" + "a" * 32
        iid = "sha256:" + digest(config)
        self.pin = export.workshop_identity(tag, iid)
        self.image = dict(
            Id=iid, Os="linux", Architecture="arm64", RepoTags=[self.pin["tag"]]
        )
        self.env = dict(os.environ, PERECIX_BOOT_TAG=tag, HOME_WORKSHOP_ID=iid)
        self.layer = export.BLOB + digest(layer)
        self.row = dict(
            Config=export.BLOB + digest(config), Layers=[self.layer], RepoTags=None
        )
        self.files = {
            self.layer: layer,
            self.row["Config"]: config,
            "manifest.json": encoded([self.row]),
        }
        disk = patch.object(export.shutil, "disk_usage")
        disk.start().return_value.free = 100 << 30
        self.addCleanup(disk.stop)

    def run_export(self):
        self.env["ROW"] = json.dumps([self.image])
        (self.root / "fixture").write_bytes(archive(self.files))
        return export.export_workshop(
            self.root, docker=self.cli, env=self.env, pin=self.pin
        )

    def reject(self):
        with self.assertRaises(ValueError):
            self.run_export()
        self.assertFalse(list(self.root.glob(".workshop-*")))

    def test_save(self):
        path, record = self.run_export()
        data = archive(self.files)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(
            record, dict(workshop=self.pin, size=len(data), sha256=digest(data))
        )
        self.assertNotEqual(path, self.run_export()[0])

    def test_preflight(self):
        export.shutil.disk_usage.return_value.free = 1
        self.reject()
        export.shutil.disk_usage.return_value.free = 100 << 30
        for key, bad in dict(
            Id="other", RepoTags=[], Architecture="amd64", Os="windows"
        ).items():
            with patch.dict(self.image, {key: bad}):
                self.reject()
        self.assertFalse((self.root / "called").exists())

    def test_bad_save(self):
        with patch.object(export, "LIMIT", 100):
            self.reject()
        self.env["FAIL"] = "1"
        self.reject()
        del self.env["FAIL"]
        for change in (
            {"link": b""},
            {"repositories": b"{}"},
            {self.layer: b"changed"},
            {self.row["Config"]: b"{}"},
            {"manifest.json": encoded([self.row] * 2)},
            {"manifest.json": encoded([dict(self.row, RepoTags=["other:latest"])])},
        ):
            with patch.dict(self.files, change):
                self.reject()

    def classic(self):
        layer = "b" * 64
        config = self.pin["id"][7:] + ".json"
        name = layer + "/layer.tar"
        self.row.update(Config=config, Layers=[name], RepoTags=None)
        self.files = {
            layer + "/": b"",
            layer + "/VERSION": b"1.0",
            layer + "/json": encoded(dict(id=layer, os="linux")),
            name: self.files[self.layer],
            config: self.files[export.BLOB + self.pin["id"][7:]],
            "manifest.json": encoded([self.row]),
        }

    def test_classic(self):
        self.classic()
        self.run_export()
        self.files["repositories"] = b"{}"
        self.run_export()
        layer = self.row["Layers"][0][:64]
        for change in (
            {"repositories": encoded({"foreign": {"latest": layer}})},
            {layer + "/layer.tar": b"other"},
            {layer + "/VERSION": b"2.0"},
            {layer + "/json": encoded(dict(id=layer, parent=layer))},
            {layer + "/json": b" " * (export.BLOCK + 1)},
            {self.row["Config"]: self.files[self.row["Config"]] + b" "},
            {"manifest.json": encoded([self.row, self.row])},
            {"manifest.json": encoded([dict(self.row, RepoTags=["other:tag"])])},
            {"a" * 64 + "/": b""},
        ):
            with self.subTest(key=next(iter(change))), patch.dict(self.files, change):
                with self.assertRaises(ValueError):
                    export.verify_archive(io.BytesIO(archive(self.files)), self.pin)

    def test_oci(self):
        def desc(name):
            return dict(
                size=len(self.files[name]), digest="sha256:" + name.split("/")[-1]
            )

        manifest = encoded(
            dict(
                schemaVersion=2,
                config=desc(self.row["Config"]),
                layers=[desc(self.layer)],
            )
        )
        name = export.BLOB + digest(manifest)
        self.files[name] = manifest
        self.files["oci-layout"] = encoded(dict(imageLayoutVersion="1.0.0"))
        entry = desc(name)
        self.files["index.json"] = encoded(dict(schemaVersion=2, manifests=[entry]))
        self.run_export()
        entry["annotations"] = {"org.opencontainers.image.ref.name": "foreign"}
        self.files["index.json"] = encoded(dict(schemaVersion=2, manifests=[entry]))
        with self.assertRaises(ValueError):
            self.run_export()

    def test_archive_boundaries(self):
        data = archive(self.files)
        for bad in (
            data[:1024],
            data + data,
            archive({**self.files, "../outside": b"x"}),
        ):
            with self.assertRaises(ValueError):
                export.verify_archive(io.BytesIO(bad), self.pin)
        self.assertFalse((self.root / "outside").exists())

    def test_wrong_config_platform_with_matching_digest(self):
        config = json.loads(self.files.pop(self.row["Config"]))
        config["architecture"] = "amd64"
        data = encoded(config)
        self.row["Config"] = export.BLOB + digest(data)
        self.files[self.row["Config"]] = data
        self.files["manifest.json"] = encoded([self.row])
        with self.assertRaises(ValueError):
            export.verify_archive(
                io.BytesIO(archive(self.files)),
                dict(self.pin, id="sha256:" + digest(data)),
            )
