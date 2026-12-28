# Perecix Deploy

[Magyar útmutató](README.hu.md)

A local release controller for the Perecix desktop apps. The controller runs without any AI client. SQLite stores jobs, attempts, timestamps and redacted diagnostic tails. A browser uses SSE and a loopback API. Workers use mutually authenticated WebSockets with TLS 1.3. An optional MCP process forwards a small allowlist of tools to the same API.

## Installation

Use Python 3.11+, Git, an authenticated GitHub CLI and the project's existing build prerequisites. The controller needs permission to read workflows, dispatch Build, create temporary branches and, only after approval, create release tags. Workers need Git, Bash (Git for Windows on Windows), Node, Rust, jq and the product's local build tools. Keep signing keys in GitHub Actions. Use trusted user accounts and a private LAN.

From a checkout, create and activate a private Python virtual environment. Install with `python -m pip install ".[controller]"` on the controller, or `python -m pip install .` on a worker. For a source checkout with dependencies already installed, replace `perecix-deploy` by `python -m deploy.cli`. Set PERECIX_BUILD before launching workers when the local build tools live outside the default location. Put gh and node on PATH.

1. On the controller, run `perecix-deploy init --address CONTROLLER_LAN_IP`. This creates local certificates for the controller and its local worker under `~/.perecix-deploy`. Use a stable LAN address. Keep the directory private. Never copy a .key file to another machine.
2. On the Mac, in a new private `~/.perecix-deploy` directory, run `umask 077` then `openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj /CN=mac -keyout worker.key -out worker.crt`. Do not replace existing keys. Exchange **public certificates only**, verifying their fingerprints in person. Copy worker.crt to the controller as mac.crt, and controller.crt to the Mac as controller.crt. Restart processes after pairing or rotating certificates. Renew before one year. Never commit credentials.
3. Start `perecix-deploy start --mode controller --address CONTROLLER_LAN_IP`, then `perecix-deploy start --mode worker` on the same host. Start `perecix-deploy start --mode worker --address CONTROLLER_LAN_IP` on the Mac. The only LAN port is TCP 14641, scoped to the paired peer. No internet endpoint is needed.
4. Alternatively let Windows initiate the connection. Set DEPLOY_MAC to the private Mac IPv4 address on the controller, bind the controller to loopback, and start `perecix-deploy start --mode worker --address MAC_LAN_IP --listen` on the Mac. Use only one connection direction.
5. Open [Deploy](http://127.0.0.1:14640/) on the controller. No browser key or GitHub token is required from the operator. Local access to this OS account is privileged. Do not expose the HTTP port.

## Start again

For a detached launch create `services.json` in the private state directory. On Windows use the following template. Replace the placeholders with local values.

```json
{"controller":"127.0.0.1","worker":"127.0.0.1","mac":"MAC_LAN_IP","build":"BUILD_TOOLS_DIRECTORY","python":"PYTHON_EXECUTABLE"}
```

On Mac use `{"worker":"MAC_LAN_IP","listen":true,"python":"PYTHON_EXECUTABLE"}`. An optional `path` string prepends directories to PATH. Run `python launch.pyw` from the checkout, or double-click it with Python on Windows. The launcher starts independent processes, with per-role locks, logs and PID files. It does not configure automatic startup at OS login. Do not start a second copy with another DEPLOY_HOME on the same machine. For updates, wait for workers to finish, stop the identified processes, run `git pull --ff-only`, repeat the installation command and relaunch. State is outside the checkout. Back up the private directory securely when stopped.

## Operation

The controller scans main about every two minutes. Capture supports local Windows and Mac builds. App, Notes and Safe use their own hosted workflows. Only registered profiles in deploy/base.py are eligible. Extend the allowlist and fixed worker adapter for new products. No arbitrary commands are accepted from the UI, worker messages or MCP.

Select New run and click a node to save its compatible target. Local test runs Capture on both local workers with --no-hand and never dispatches GitHub. Trial can stage temporary unpublished drafts and dispatch Build on a unique branch pinned to the selected main SHA. This can consume GitHub minutes. Release uses the same build pipeline and then waits for an explicit web confirmation of the exact version. Only then is the v-tag created for the existing signing, verification and publication workflow. Protect main and tags in the source repositories. The controller does not merge code or approve its own releases.

The paired workers fetch the exact revision in distinct directories. Capture's existing script reuses a locked platform-specific build cache. A pre-assignment outage or failed fetch can transfer the missing build to GitHub. Hosted workflows own their internal jobs and always perform their required clean-machine checks. A failed command stops the pipeline. A disconnected active worker retains its assignment and reports after reconnecting. If a worker process itself dies, inspect the prior job and its build lock before retrying. Do not remove a lock while a build is active. Uncertain remote dispatches fail closed rather than automatically dispatching twice. Inspect the unique deploy branch, draft and Actions run before recovery. Cancellation after publication submission is unavailable. The UI shows the last 4,000 characters per step and attempt. Inspect hosted logs in GitHub for more information. Never put secrets in command output.

## Optional MCP

Use stdio on the controller account. The process reads the private mcp.token and calls the loopback API. No credentials in client settings. For a source checkout, use the absolute path to the Python interpreter and set its working directory to the checkout. A pip-installed console entry point works from any directory.

Claude Code example

```sh
claude mcp add --transport stdio perecix-deploy -- perecix-deploy mcp
```

Codex example

```toml
[mcp_servers.perecix-deploy]
command = "perecix-deploy"
args = ["mcp"]
tool_timeout_sec = 75
```

Use list_repositories, list_releases, list_workers, get_release_plan, start_deploy, get_deploy_status, wait_for_deploy, get_failed_steps, get_error_log, retry_step and cancel_deploy. Use the exact main commit_sha. Configuration accepts windows or mac mapped to its own host or github, dry (default true), and local_only (default false). Repeated requests for a given SHA and mode return the same run_id. The web UI assigns fresh request IDs for deliberate new trials. Use wait_for_deploy with timeout 45 (maximum 60). No polling is required to complete work. Publishing approval is absent from MCP. The default total attempt limit is three per step, adjustable with DEPLOY_ATTEMPTS. Remediate code failures on a reviewed branch, merge normally, then start a new run for the new main SHA.

Run `python -m unittest -v` for offline tests, including a separate stdio client and a temporary HTTP server. No product releases are made by this test suite.
