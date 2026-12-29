# Disposable desktop trials / Eldobható asztali próbák

**Experimental only. Disabled for Deploy jobs. / Kísérleti funkció. A Deploy-feladatokban letiltva.**

A configured driver is not proof of isolation. Require one real guest receipt per desktop and product plus a recorded reset before enabling production use. Mock results and previous hosted runs do not qualify.

Az éles használat feltétele termékenként és asztali platformonként egy valódi vendégpróba és az alaphelyzet visszaállításának ellenőrzése. Korábbi GitHub-futás vagy szimuláció ezt nem igazolja.

## Host / Gazdagép

- Windows x64 requires [Hyper-V](https://learn.microsoft.com/en-us/windows-server/virtualization/hyper-v/get-started/install-hyper-v), its PowerShell module and VM management rights. Use one dedicated VM named `PerecixTrial` with notes exactly `perecix-disposable-v1`. Record its GUID. Create a powered-off clean checkpoint named `PerecixClean` and record that GUID. Give the guest a fixed private IP. The driver checks the names, GUIDs and marker, waits for Off, restores before boot and resets after the trial. No other user or process should operate this disposable VM. Never point it at a personal VM.
- Windowson a Hyper-V szolgáltatás, a PowerShell-kezelőmodul és a VM kezelésének joga szükséges. A fenti nevű és megjegyzésű külön próbagépen kikapcsolt állapotban készíts tiszta ellenőrzőpontot. A beállításba a két GUID és a vendég fix privát IP-címe kerül. A gép tartalma minden próba után törlődik az ellenőrzőpontra való visszaállítással.
- Apple silicon requires [Tart](https://tart.run/quick-start/) on the Worker's PATH and an offline local macOS ARM64 template named `perecix-clean`. Allow space for the base image, a writable clone, package copies, dependencies and captures. Install Rosetta **inside the guest** for Intel helpers. The Worker starts a unique clone without shared clipboard or directory mounts and deletes that clone on exit.
- Apple siliconon a Worker érje el a Tart parancsot. A kikapcsolt helyi macOS ARM64 sablon neve `perecix-clean`. A sablon mellett a klónhoz, csomagokhoz, függőségekhez és felvételekhez is kell szabad tárhely. Az Intel segédprogramokhoz a vendégen szükséges Rosetta. A Worker a próba végén törli a klónt.

## Image / Vendégkép

1. Use a fresh, licensed OS with a synthetic local account named `perecixtrial`, a disposable credential store and automatic interactive login. No personal accounts, cloud sync, real apps, shared drives, clipboard, host keychains or signing credentials. Isolate guest networking from personal services. Allow only the required package and public release downloads, and host-to-guest SFTP.

   Tiszta, jogszerűen használható rendszert készíts automatikusan belépő helyi tesztfelhasználóval és üres kulcstárral. Ne kapcsolj hozzá személyes fiókot, megosztott mappát, vágólapot vagy kulcsot. A vendég ne érje el a személyes hálózati szolgáltatásokat.
2. Use an unlocked desktop at least 1280 × 800, Python 3.11+ with Tk and `PyYAML==6.0.3`, Node 22 and Bash. On Windows include PowerShell 7, Git Bash ahead of WSL, pythonw, WebView2 and multimedia support. On macOS include python and python3, npm, jq, Apple command-line tools, Cargo for Tauri metadata and the GUI permissions needed by the **guest** for mouse events, screen recording and audio capture. Verify the input, display and sound devices in the guest before freezing the image.

   A vendég asztala legyen feloldva. A fenti eszközök a bejelentkezési munkamenetben is legyenek elérhetők. A képernyő-, hang- és egérpróbákhoz kizárólag a vendégben legyenek meg a szükséges jogosultságok és virtuális eszközök.
3. Put a short image revision such as `desktop-v1` in the protected guest file `C:\ProgramData\perecix-disposable` or `/etc/perecix-disposable`. Install the unchanged bytes of `deploy/guest.py` from the corresponding Worker. Start it with the guest Python **at GUI login**, outside SSH, via a logon task or LaunchAgent. Do not start it during template preparation. Freeze the clean image with no `PerecixInbox` in the guest home. Update the image when the agent changes.

   A jelzőfájlba a kép azonosítója kerüljön. A Workerrel bájtra azonos vendégprogram a grafikus belépéskor egyszer induljon. A mentett képen ne legyen korábbi beérkező mappa.
4. The Worker needs OpenSSH scp with SFTP support. Pin the verified guest SSH host public key under alias `perecix-trial` in `guest_known_hosts` in the Worker's Deploy data directory. Put only a dedicated client **public** key in `guest_identity.pub` there and authorize it for SFTP in the guest. Authentication uses the local agent. Do not copy private keys or forward the agent. SFTP paths must resolve relative to the test account's home.

   A Worker adatkönyvtárába csak az ellenőrzött nyilvános gazdakulcs és a külön kliens nyilvános kulcsa kerülhet. A vendég SFTP-kezdőkönyvtára a tesztfelhasználó saját mappája legyen. Privát kulcsot ne másolj.

## Worker configuration / Worker-beállítás

Choose exactly one matching `guest.json` in the Worker data directory. Replace the illustrative fields with the approved disposable machine coordinates.

A Worker adatkönyvtárában a megfelelő minta alapján készül a `guest.json`. Kizárólag a külön tesztgép adatait használd.

```json
{"provider":"hyperv","image":"desktop-v1","machine":"<VM GUID>","checkpoint":"<checkpoint GUID>","ip":"<private IPv4>"}
```

```json
{"provider":"tart","image":"desktop-v1"}
```

## Verification / Ellenőrzés

```text
python -m deploy.rehearse REPO STEP_ID COMMIT_SHA MANIFEST_SHA256
python -m deploy.rehearse REPO STEP_ID COMMIT_SHA MANIFEST_SHA256 --guest
```

Use the original desktop **step** ID and the manifest digest from the Controller. The first command checks the completed Worker spool, pinned checkout, manifest and every package hash. The second runs the guest suite only. No rebuild, hosted fallback, Release API, publication or change to the original database. The result is a separate diagnostic in `rehearsals/STEP_ID`, never authorization to publish. A second attempt at the same ID is blocked. Inspect incomplete attempts and verify cleanup before any recovery. After a host crash inspect the dedicated VM or orphaned clone before resuming.

Az eredeti platformlépés azonosítóját és a Controllerben tárolt jegyzék SHA-256 értékét add meg. Az első parancs csak ellenőriz, a második kizárólag a vendégpróbát indítja. A külön eredmény nem írja át az előzményeket és nem jogosít kiadásra. Megszakadás után ellenőrizd az eldobható gép visszaállítását vagy a klón törlését. Azonos lépésre a parancs nem indul el még egyszer.

For an integrated run compare `get_deploy_status.trial_routes` with the actual Build jobs and their step conclusions. Require zero unexpected Windows/macOS jobs, the matching promotion steps, and no Capture screen tests on the Mac signing runner when its guest succeeded.

Az integrált ellenőrzésnél vesd össze az MCP-útvonalakat a GitHub tényleges feladataival, a csomagátvételi lépésekkel és az esetleg megmaradó aláíró feladatokkal.
