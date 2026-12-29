"""Exercise actual MCP stdio and loopback HTTP against a disposable controller."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path


class Wire(unittest.TestCase):
    def test_controller_failure(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            env = dict(os.environ, DEPLOY_HOME=tmp, DEPLOY_MAC="", TEST_PORT=str(port))
            code = """
import os,sys,subprocess
from deploy import cli,github
github.api=lambda repo,path:dict(ref="refs/heads/topic",object=dict(type="commit",sha="b"*40)) if path.startswith("git/ref/") else dict(tree=[dict(path=".github",type="tree",sha="c"*40)])
github.version=lambda repo,sha:"1.0.2"
from deploy.engine import Engine
cli.PORT=int(os.environ["TEST_PORT"])
cli.issue("controller","127.0.0.1")
def scan(self):
    msg=dict(os="test",capabilities=["capture","notes","app","safe","android","extension","chrome"])
    for h in ("mac","windows"):self.heartbeat(h,msg)
    for name in ("capture","app","notes","safe"):
        repo="perecix-"+name
        self.data["products"][repo]=dict(repo=repo,sha="a"*40,version="1.0.1",pending=True)
        while not any(r["repo"]==repo for r in self.data["runs"].values()):cli.time.sleep(.05)
        task=self.heartbeat("windows",msg)["task"]
        child=subprocess.run([sys.executable,"-c","assert False, 'broken check'"],text=True,capture_output=True)
        self.heartbeat("windows",msg|dict(result=dict(id=task["id"],code=child.returncode,state="failed",guest_failed=(name=="safe"),log=child.stderr+"\\nsecret=placeholder")))
Engine.scan=scan
cli.controller("127.0.0.1")
"""
            proc = subprocess.Popen(
                [sys.executable, "-c", code], env=env, stdout=subprocess.DEVNULL
            )
            try:

                def rpc(name, args):
                    script = 'import os;from deploy import cli,mcp;mcp.PORT=int(os.environ["TEST_PORT"]);mcp.stdio(cli.OPS)'
                    body = json.dumps(
                        dict(
                            id=1,
                            jsonrpc="2.0",
                            method="tools/call",
                            params=dict(name=name, arguments=args),
                        )
                    )
                    raw = subprocess.check_output(
                        [sys.executable, "-c", script],
                        env=env,
                        input=body + "\n",
                        text=True,
                        timeout=10,
                    )
                    return json.loads(raw)["result"]["structuredContent"]["result"]

                for _ in range(100):
                    if (Path(tmp) / "mcp.token").exists():
                        break
                    time.sleep(0.1)
                time.sleep(0.3)
                for name in ["capture", "app", "notes", "safe"]:
                    args = rpc(
                        "verify_candidate",
                        dict(
                            repo="perecix-" + name,
                            branch="topic",
                            commit_sha="b" * 40,
                            configuration=dict(mode="local"),
                        ),
                    )
                    self.assertEqual(
                        rpc("wait_for_deploy", args | dict(timeout=4))["state"],
                        "failed",
                    )
                    self.assertEqual(rpc("get_failed_steps", args), ["windows"])
                    data = rpc("get_error_log", args | dict(step_id="windows"))
                    self.assertIn("broken check", data["log"])
                    self.assertNotIn("placeholder", data["log"])
                    self.assertEqual(data["code"], 1)
                    status = rpc("get_deploy_status", args)
                    self.assertTrue(status["dry"])
                    self.assertEqual(status["branch"], "topic")
                    self.assertEqual(status["commit_sha"], "b" * 40)
                    if name == "safe":
                        self.assertEqual(
                            status["trial_routes"]["windows"],
                            dict(
                                where="windows",
                                provider="hyperv",
                                status="failed",
                                reason="guest_failed",
                            ),
                        )
                        self.assertEqual(status["steps"]["build"], "waiting")
                    if name in ("safe", "notes"):
                        self.assertEqual(status["locations"]["android"], "mac")
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/list_workers",
                        data=b"{}",
                        timeout=3,
                    )
                self.assertEqual(err.exception.code, 403)
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"http://127.0.0.1:{port}/",
                            headers={"Sec-Fetch-Site": "cross-site"},
                        ),
                        timeout=3,
                    )
                self.assertEqual(err.exception.code, 403)
                self.assertIn(b"address bar", err.exception.read())
            finally:
                proc.terminate()
                proc.wait(timeout=10)
