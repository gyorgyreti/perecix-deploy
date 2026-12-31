"""MCP stdio transport. The local client authenticates to the controller."""

import json
import sys
import urllib.request

from .base import HOME, PORT, clean
from .profiles import DEPLOYABLE


def stdio(ops):
    token = (HOME / "mcp.token").read_text().strip()

    def tool(name, fields):
        result = dict(
            name=name,
            description=name.replace("_", " ")
            + (
                ". Defaults to trial. Set configuration.mode=release and configuration.version to the exact main version to authorize automatic signing and publication after success."
                if name == "start_deploy"
                else ". Only same-repository branch tips. Never publishes or merges."
                if name == "verify_candidate"
                else ""
            ),
            inputSchema=dict(
                type="object",
                properties={
                    f: {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "mode": {
                                "type": "string",
                                "enum": ["local", "trial"]
                                + ([] if name == "verify_candidate" else ["release"]),
                            },
                            "version": {"type": "string"},
                            **{
                                k: {
                                    "enum": spec["hosts"]
                                    + ["github"]
                                    + (["auto"] if len(spec["hosts"]) > 1 else [])
                                }
                                for product in DEPLOYABLE.values()
                                for k, spec in product["stages"].items()
                            },
                        },
                    }
                    if f == "configuration"
                    else {
                        "type": {"timeout": "integer", "configuration": "object"}.get(
                            f, "string"
                        )
                    }
                    for f in fields
                },
                required=[
                    f
                    for f in fields
                    if f
                    not in ("timeout", "configuration", "manifest_sha256", "request_id")
                ],
                additionalProperties=False,
            ),
        )

        if name == "start_deploy":
            schema = result["inputSchema"]
            schema["properties"]["request_id"].update(
                pattern="^[a-zA-Z0-9_-]{1,64}$",
                description="For trial or local mode only. Reuse for retries, change to repeat a finished trial.",
            )
            schema["if"] = {"required": ["request_id"]}
            schema["then"] = {
                "properties": {
                    "configuration": {
                        "properties": {"mode": {"enum": ["local", "trial"]}}
                    }
                }
            }
        return result

    for line in sys.stdin:
        request = {}
        try:
            request = json.loads(line)
            if "id" not in request:
                continue
            m = request["method"]
            p = request.get("params", {})
            if m == "initialize":
                v = p.get("protocolVersion")
                result = dict(
                    protocolVersion=v
                    if v in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
                    else "2025-06-18",
                    capabilities={"tools": {}},
                    serverInfo={"name": "perecix-deploy", "version": "0.1.0"},
                )
            elif m == "ping":
                result = {}
            elif m == "tools/list":
                result = {"tools": [tool(k, v) for k, v in ops.items()]}
            elif m == "tools/call" and p["name"] in ops:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{PORT}/api/" + p["name"],
                    json.dumps(p.get("arguments", {})).encode(),
                    {
                        "Authorization": "Bearer " + token,
                        "Content-Type": "application/json",
                    },
                )
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                    req, timeout=70
                ) as res:
                    body = json.load(res)
                result = {
                    "content": [dict(type="text", text=json.dumps(body))],
                    "structuredContent": body,
                    "isError": "error" in body,
                }
            else:
                raise ValueError("Unknown method")
            out = dict(result=result)
        except Exception as e:
            out = dict(error=dict(code=-32603, message=clean(e)))
        print(json.dumps(dict(jsonrpc="2.0", id=request.get("id"), **out)), flush=True)
