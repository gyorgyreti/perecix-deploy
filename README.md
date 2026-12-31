# Perecix Deploy

[Magyar útmutató](README.hu.md)

A local release controller for the Perecix desktop apps. The controller runs without any AI client. SQLite stores jobs, attempts, timestamps and redacted diagnostic tails. A browser uses SSE and a loopback API. Workers use mutually authenticated WebSockets with TLS 1.3. An optional MCP process forwards a small allowlist of tools to the same API.

## Installation

Use Python 3.11+, Git, an authenticated GitHub CLI and the project's existing build prerequisites. The controller needs permission to read workflows, dispatch Build, create temporary branches and, after explicit release authorization, create release tags. Workers need Git, Bash (Git for Windows on Windows), Node, Rust, jq and the product's local build tools. Keep signing keys in GitHub Actions. Use trusted user accounts and a private LAN.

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

The controller scans main about every two minutes. Capture, App, Notes, Safe and Scripts support local Windows and Mac builds. Notes and Safe add a separate Android step. Only registered profiles in deploy/profiles.py are eligible. Extend the allowlist and fixed worker adapter for new products. No arbitrary commands are accepted from the UI, worker messages or MCP.

The banner targets current main. History opens older runs, Settings chooses compatible hosts. Graph selection and viewport persist across snapshots. Timers interpolate server timestamps locally every 100 ms.

- Local trial runs only the safe worker steps locally with --no-hand. It never uploads installers or dispatches Build.
- Full trial (default) may stage unpublished drafts and dispatch Build on a temporary branch pinned to the selected SHA. GitHub minutes may apply.
- Start release authorizes the displayed repository, version and full main SHA up front. Successful checks automatically trigger protected GitHub signing and publication by the controller via the Releases API. A changed main, failed check or existing tag blocks a new tag. Protect main and tags.

The paired workers fetch the exact revision in distinct directories. Capture's existing script reuses a locked platform-specific build cache. A pre-assignment outage or failed fetch can transfer the missing build to GitHub. Full trials require the clean OS jobs below. A failed command stops the pipeline. A disconnected active worker retains its assignment and reports after reconnecting. If a worker process itself dies, inspect the prior job and its build lock before retrying. Do not remove a lock while a build is active. Uncertain remote dispatches fail closed rather than automatically dispatching twice. Inspect the unique deploy branch, draft and Actions run before recovery. Cancellation after publication submission is unavailable. The UI shows the last 4,000 characters per step and attempt. Inspect hosted logs in GitHub for more information. Never put secrets in command output.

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

Use list_repositories, list_releases, list_workers, get_release_plan, verify_candidate, start_deploy, get_deploy_status, wait_for_deploy, get_failed_steps, get_error_log, retry_step and cancel_deploy. Use the exact main commit_sha. Configuration accepts windows or mac mapped to its own host or github, plus mode and version. Repeated requests for a given SHA and mode return the same run_id. The web UI assigns fresh request IDs for deliberate new trials. Use wait_for_deploy with timeout 45 (maximum 60). No polling is required to complete work. Grant MCP access only to trusted clients with release authority. The default total attempt limit is three per step, adjustable with DEPLOY_ATTEMPTS. Remediate code failures on a reviewed branch, merge normally, then start a new run for the new main SHA.

Run `python -m unittest -v` for offline tests, including a separate stdio client and a temporary HTTP server. No product releases are made by this test suite.

Pass repo and commit_sha from list_repositories to start_deploy. Configuration examples are {"mode":"local"}, {"mode":"trial"} or {"mode":"release","version":"1.2.3"}. Only the last authorizes publication. Supply the actual main version without a v prefix. Legacy dry=false is rejected.

Use verify_candidate(repo, branch, commit_sha, configuration) for trusted code pushed to the same repository. The full SHA must match the development branch tip and the .github tree must match main. This executes project code on the selected workers. Only trial and local modes are accepted. Query run_id with get_deploy_status and get_failed_steps, then get_error_log(run_id, step_id). Merge separately via review. Production checks successful candidate or main Builds of the same version for exact Git tree equality, workflow provenance and unexpired matching artifact IDs, names and SHA-256 digests including the tested marker. Missing evidence triggers fresh verification. Release selects tested packages and signs on GitHub.

## Updating

Run git pull --ff-only on main on both machines when idle. Restart the Windows controller with its existing environment, reconnect MCP clients and refresh the browser. Upgrade both workers before enabling package handoff. Restart the Windows worker and the listening Mac worker with their existing arguments. Keep the existing certificates and SQLite state. For installed packages repeat installation and restart updated services. Keep the private state directory. For a blocked external link open a new tab on the controller and type http://127.0.0.1:14640/ directly. Run python -m unittest -v and optionally python checks_ui.py with Playwright and Edge. The browser check intercepts all requests.

### Protected Mac Worker

The Mac Worker with the isolated Home update trial lives in the root-owned `/Library/Perecix/worker` and starts from the owner's LaunchAgent. It is not updated by git pull. Build the offline package with `python build_mac_owner.py mac-worker-update.zip WHEEL_FOLDER` from a reviewed main (needs `websockets==15.0.1` and the three macOS wheels pinned by SHA-256 in that script, which let the Worker check Home signatures), and check it with `python -I -B -S mac-worker-update.zip --check-package`, which prints its SHA-256.

The owner runs `python3.13 -I -B -S mac-worker-update.zip SHA256` in Terminal on the Mac. It boots one disposable VM and runs the whole guest path there with a small synthetic Home (`deploy/home_rehearsal.py`: share, copy, Docker import, kernel modules, a privileged container), then asks for the administrator password, stops the idle Worker, installs the new release, checks it and starts the Worker again. It refuses to run while the Worker holds a task. If the check of the new release fails, the previous one comes back by itself when it could still start, and the refused one stays as `/Library/Perecix/rejected.*`. Otherwise the new one serves the other products without VM trials. A finished Home step deletes its own checkout, and a successful build its Docker volume. The outputs stay in `home-cache`. The VM trial needs about 53 GB of free disk space. The previous release always stays as `/Library/Perecix/worker.*` with its own proof. Run the same package again after a Homebrew update of Python 3.13 or Tart, since the proof pins both.

The same work can be split. `... SHA256 --rehearse` does everything up to the password and changes nothing on the Worker; anyone with a session on the Mac may run it, as often as needed. It ends with the hash of its proof. The owner then runs `... SHA256 --install PROOF`, which only swaps the Worker. It refuses a proof with another hash or made for another package, and the new Worker still checks the VM template, Tart and Python against the proof before it is kept.

When a Home update stops inside the VM, its log ends with `Home update STOP: guest-stopped`, `guest-failed` or `guest-timeout`. Above it stands the place of the failed check, or the end of the trial's own output (at most 1500 printable characters). Such a step can be retried alone, in a new clone. Any other reason is uncertain and needs a new run.

After changing a file that `home_bootstrap.MANIFEST` lists, commit it, set `REVISION`, `PACKAGE` and the hashes to that commit, then `BOOTSTRAP` in `home_transfer.py`. Check it on a real ARM64 Ubuntu before the owner runs anything: push the commit to a branch named `linux-guest/...` (`check_linux_guest.py`, about a minute), and delete the branch.

## Product profiles and handoff

The controller, settings, graph and worker share a trusted registry in deploy/profiles.py. No API accepts a command. Each step declares compatible hosts, dependencies, expected files and hosted outputs. The platform script performs compilation and tests together. The Build workflow validates its inputs and covers missing isolated trials. Only the existing Release workflow publishes.

| Profile | Windows | Mac | Android |
| --- | --- | --- | --- |
| Capture | NSIS and local checks | Universal binary and local checks | — |
| App | NSIS, tests and hub.exe | DMG, archive, tests and hub | — |
| Notes | NSIS and notes-core | DMG, archive and workspace tests | APK and emulator trials |
| Safe | NSIS and vault-core | DMG, archive, vault-core and compiled keychain test | APK and emulator trials |
| Scripts | NSIS, Rust and Python tests | DMG, archive, Rust and Python tests (needs python3.13) | — |

App runs the build-here pair under .github. Notes and Safe use .github/scripts with PERECIX_PART set to windows, mac or android. The adapter always invokes these three products with --no-hand. A unique checkout and test home are used per task. The existing per-product build caches and machine lock remain. Only disposable machines may exercise credential stores and installers. Android uses a product-specific emulator directory and a separate ADB server. Only start jobs from trusted source. A separate profile is not an OS sandbox.

For Notes or Safe, configure {"mode":"trial","windows":"windows","mac":"mac","android":"auto"}. Android selects one capable worker (Mac first, then Windows) or GitHub. Settings express a preference. A compatible local worker takes precedence even over a legacy github selection. Local trial needs local capacity for all steps. An unavailable machine before assignment can fall back in trial or release mode. A failing command, incorrect manifest or emulator assertion stops the run. Use list_workers to check capabilities and get_release_plan for routing. Verify that the existing build root contains the product toolchain, build-time OAuth client configuration for mobile products, JDK, NDK, SDK tools and the API 35 emulator image for the host. Keep signing credentials on GitHub.

Deploy gives each platform an independent unpublished input draft tied to a random Build ID. The worker verifies filenames, commit, test coverage and SHA-256, uploads the manifest last and checks GitHub digests. A conflicting draft stops the task. The receiver on the pinned deploy branch checks the manifest, exact file set, hashes and required emulator trials before promoting artifacts. The platform suffix tells Build which hosted compilations to omit. Consumed drafts are removed. A manual retry of a failed hosted job uses the original run ID. Capture uses the same manifest protocol. Upgrade the product workflows and both workers together.

If the automatically selected Android host disconnects before claiming its task, the controller first looks for another capable local worker. A running task stays on its original machine and reports on reconnection. Keep both machines awake until the trial finishes.

## Local-first release gate

Run fast checks on the development machine and review the diff before merging. Only explicit dispatch starts Actions. A pull request, push, tag or timer does not start a runner. Deploy discovers main and keeps the queue in SQLite. A busy host waits. Before assignment or after a source-fetch outage, another compatible worker takes priority over GitHub. A failed test or bad manifest stops publication. Local mode forbids hosted work.

Capture tests Chrome in a temporary profile. Windows prepares the package in the isolated build shell and runs the browser checks directly with native pipe handles. The package is accepted only after the checks pass. Notes and Safe run one Android task, including emulator tests. The Worker does not provision or start VMs. The [experimental drivers](GUESTS.md) are disabled in production, including when a guest configuration exists. Local mode never dispatches, and cannot certify a clean installation.

### Progress inside a step

A running step shows the finished share of its sub-steps: tests and checks on a worker, job steps on GitHub. Test runners print `PROGRESS <part> <done> [<total>]` on a line of its own, the controller reads these from the live log. A runner that cannot tell its total is measured by the last successful run of the same step, so its first run shows only a count, and later totals are marked as an estimate ("kb."). Nothing is estimated from time. Steps without such lines only show that they are running.

A futó lépés a kész al-lépések arányát mutatja: a gépeken a tesztekét és ellenőrzésekét, a GitHubon a feladat lépéseiét. A tesztfuttató `PROGRESS <rész> <kész> [<összes>]` sort ír ki. Ha az összeset nem tudja, az azonos lépés utolsó sikeres futása a mérce, ezért az első futás csak darabszámot mutat. Időből semmit nem becslünk.

### Hosted work with all workers available

| Product | Build jobs | Why they remain |
| --- | --- | --- |
| App | windows-trial, macos-trial | Install, upgrade and exercise the hub with the other installed applications. |
| App | linux-and-missing-windows (ubuntu-latest) | Native Linux dependencies, web integration and workspace tests. The Windows matrix entry is omitted. |
| Capture | windows, macos | Use verified binaries for installer, real screen, clipboard and recording tests. macOS also needs LaunchServices, the signing certificate, final DMG packaging and a launch check. Sample screens and Chrome stay local. |
| Notes | windows-trial, macos-trial | Migrate legacy Post-it data, start and check the installed application in a clean profile. |
| Safe | windows-trial, macos-trial | Exercise the OS credential store, settings, installation and legacy upgrade. The browser bridge is tested locally. |
| Scripts | windows-trial, macos-trial | Install, approve and run a script, update; on Windows as administrator with a real mouse, then uninstall. |
| Notes, Safe | android-sign | Sign the verified APK with a protected key. No hosted emulator or second compilation. |

Full trials do not run Release. Authorized publication uses the protected Release job to sign and verify updater files, then the Controller publishes via the Releases API. App list and mobile workflows are independent manual operations. An unavailable platform can add its missing work only. Busy workers wait, failed tests stop. The Controller checks actual job and step evidence against the local handoff before accepting Build. Inspect web or MCP `trial_routes` and Build jobs for observed locations, reasons and timings. Skipped jobs do not represent runner use.

## Read-only phone view

On a trusted LAN run `python -m deploy.monitor ADDRESS/PREFIX` on the controller using its private IPv4 address and subnet prefix. Open `http://ADDRESS:14640/` on the same subnet. Stop with Ctrl+C. Restart manually after reboot and after each Deploy update, because it loads the page and the product list only at startup. Use `python.exe`: the firewall may block `pythonw.exe`. The same dashboard, deep links and browser history work over unencrypted HTTP. Anyone on the subnet can see live SSE status, run history, job names, versions, branches and host preferences. Logs show attempt summaries only. Raw logs and controller actions stay on the PC. Do not forward the port.

## Home in Deploy

Open `/apps/perecix-home` on the dashboard or use MCP. Both use the same Controller, worker queue and run history. Home starts read-only. Check `list_repositories`, `list_workers` and `get_release_plan` first. A plan grants no permission. For an authorized run use the local UI or `start_deploy` and follow its run ID with `get_deploy_status`. The LAN monitor is read-only.

Only the owner can authorize one exact mode at Controller startup. Syntax template for `python -m deploy.cli start --mode controller`:

- `--home-grant MODE,VERSION,SHA,UNIX_EXPIRY` for `local` or `trial`
- `--home-grant release,VERSION,SHA,UNIX_EXPIRY,owner_approved=true` only with explicit release approval

Use the exact Home `VERSION` (x.y.z), current main SHA (40 lowercase hex digits) and absolute expiry (10-digit Unix seconds in the future, at most 24 hours from startup). A mismatch or expiry blocks new starts. Restart without the option to remove authority. Neither UI nor MCP can grant it.

Before the first full trial obtain separate approval and verify a real isolated ARM64 guest with its own disposable kernel and at least 32 GiB free disk. See [Home CI](HOME-CI.md) for worker preparation and fallback limits.

### Home release checks

The owner alone keeps both signing keys. Never give private keys to AI, workers or CI. The Mac worker verifies the staged files against public keys and the bound manifest and streams the exact original bytes without rebuilding. Record S as the declared and tested source. The release tag points to M, a direct child of S changing only `RELEASE.json` at the same version.

On a blocker inspect the step reason and restore the missing prerequisite. On an uncertain write stop and read back the tag, release ID and all eight assets (size and SHA-256). Reuse confirmed results. If anything is missing or conflicts, investigate before proceeding. Never repeat an ambiguous upload or create a duplicate release.

## Manual Home signing

Owner only, after separate approval and setup of the public key list and trusted Home modules on the Mac. From the trusted Deploy checkout, use your own terminal and the full output ID independently confirmed from the Controller binding. Never use an ID solely from the inbox.

`python -m deploy.home_owner --dry-run OUTPUT_ID` checks the local handoff without a key. Run the same command without `--dry-run` to sign. Check version, commit and ID before typing `SIGN`. Enter the private key only at the hidden prompt. Never share it or pass it through a command, environment, file or automation. Existing outputs are verified. On STOP, investigate and preserve the files for review.
