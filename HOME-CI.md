# Offline Home CI / Offline Home CI előkészítése

## Worker routing / Feladatkiosztás

[Home in Deploy](README.md#home-in-deploy) · [Home a Deployban](README.hu.md#home-a-deployban)

The Controller prefers capable local workers. `local` requires local capacity throughout. In `trial` and `release`, missing local Python capacity can route eligible steps to GitHub. Offline seed preparation does not guarantee a GitHub-free run. A failed test or unknown result after submission must be investigated before further action. These images do not replace the isolated ARM64 guest with 32 GiB free disk required before the first full trial.

A Controller először alkalmas helyi workert keres. A `local` módhoz minden lépésre kell helyi kapacitás. A `trial` és `release` módban hiányzó helyi Python-környezet esetén a megfelelő lépéseket a GitHub veheti át. Az offline előkészítés nem garantál GitHub nélküli futást. Sikertelen tesztet vagy beküldés után ismeretlen eredményt folytatás előtt vizsgálj ki. Ezek az image-ek nem helyettesítik az első teljes próbához szükséges elkülönített ARM64 vendéggépet 32 GiB szabad lemezhellyel.

## English

1. Only after separate owner approval of sources, sizes, licences and disk budget. Use a dedicated local daemon with empty Docker config, no remote context, credentials, proxy secrets, socket mounts or host profile. Check `docker info --format '{{.OSType}}/{{.Architecture}}'` first. Only linux/amd64 or linux/x86_64 qualifies. Check host staging (8 GiB free minimum), Worker temp (4 GiB) and Docker VM disk and memory separately against the measured inputs, layers and 4 GiB tmpfs. These are screening limits, not capacity guarantees. On failure leave the variables unset for targeted GitHub fallback.
2. Repeat separately for python311 and python313. Verify the trusted Home commit with `git rev-parse HEAD`. Export the three requirements files named in home_linux.REQUIREMENTS from that commit with git archive, preserving bytes. Compare against home_seed.PINS in order. Review any change including includes and URLs before updating pins. Record the official CPython Debian slim linux/amd64 manifest digest and patch version. In a disposable environment on that exact base run the seed command below with only those files. Keep every resolved wheel including transitives. No source distributions. Obtain matching signed Debian and Microsoft packages for git, nodejs, powershell, diffutils, coreutils, grep and all missing dependencies using apt-get --download-only install in the disposable base with verified repositories. Python supplies venv and ensurepip.
3. Verify wheel SHA-256 against publisher metadata and deb SHA-256 against signed indexes. Record package versions, origins, snapshot dates, sizes and licences. Put only those regular files in a fresh flat CONTEXT. Keep the lock outside. Include every filename and SHA-256 in files. Have the owner review the exact lock and retain its independent SHA-256. The example is a schema, with no approved digest supplied.
4. Use the shared commands below. Save generator stdout as plain UTF-8 Dockerfile outside CONTEXT (PowerShell 5 needs explicit encoding). Check success, review and hash it before building. Use only a preloaded base and disconnected builder, since --network=none alone covers RUN. Build checks a fresh offline venv using the Worker's install sequence. Keep lock, inputs, source and Deploy commits, Dockerfile hash, build log and inspected output ID. Compare ID with the iidfile and verify platform. Unversioned repositories and build timestamps preclude a byte identity guarantee.
5. Only the operator sets the matching variable below in the Worker process to the full inspected sha256 ID. Run the probe below with HOST replaced by windows or mac. Require the matching step. This uses the Worker CHECK with no pull, network or host mounts. Only an authorized candidate job uses JOB and its original tests. A missing hash or different candidate blocks local execution. Unset the variable and restart the Worker to revoke.

## Magyar

1. Előbb a tulajdonos külön hagyja jóvá a forrást, méretet, licenceket és tárhelyet. Elkülönített helyi daemon, üres Docker-konfiguráció kell. Ne adj át távoli környezetet, hitelesítést, proxytitkot, socketet vagy profilt. Először ellenőrizd a `docker info --format '{{.OSType}}/{{.Architecture}}'` eredményét. Csak linux/amd64 vagy linux/x86_64 jó. Ellenőrizd külön az előkészítés helyét (legalább 8 GiB szabad), a Worker ideiglenes könyvtárát (4 GiB), a Docker VM lemezét és memóriáját a mért bemenetek, rétegek és 4 GiB tmpfs alapján. A küszöbök önmagukban nem garantálnak elegendő helyet. Hiba esetén maradjanak üresen a változók a célzott GitHub-futáshoz.
2. Külön végezd el a python311 és python313 előkészítését. Ellenőrizd a megbízható Home commitot a `git rev-parse HEAD` paranccsal. A home_linux.REQUIREMENTS három fájlját git archive segítségével változatlan bájtokkal vedd ki. Sorrendben vesd össze a home_seed.PINS értékeivel. Eltérésnél a rögzítés előtt vizsgáld át a hivatkozásokat és URL-eket is. Rögzítsd a hivatalos CPython Debian slim linux/amd64 manifest digestjét és pontos verzióját. Pontosan ezen az alapon, eldobható környezetben csak a három fájllal futtasd az alábbi pip parancsot. Minden közvetett wheel is kell, forráscsomag nem használható. Ellenőrzött Debian és Microsoft tárolóból az eldobható alapon apt-get --download-only install segítségével gyűjtsd ki a git, nodejs, powershell, diffutils, coreutils, grep és hiányzó függőségeik csomagjait. A venv és ensurepip a Python része.
3. A wheel SHA-256 értékét a kiadó adataival, a deb fájlokét az aláírt indexszel ellenőrizd. Rögzítsd a verziókat, eredetet, tároló dátumát, méretet és licencet. A friss CONTEXT könyvtárba csak ezek a fájlok kerüljenek, alkönyvtár nélkül. A külső lock files mezője minden fájl nevét és SHA-256 értékét tartalmazza. A tulajdonos nézze át a pontos lockot, a jóváhagyott SHA-256 értéket külön őrizd meg. A minta csak séma, jóváhagyott digest még nincs.
4. Az alábbi közös parancsokat használd. A generátor kimenetét sima UTF-8 Dockerfile-ként mentsd a CONTEXT mellé (PowerShell 5-ben külön állíts be kódolást). Ellenőrizd a sikeres kilépést, a fájl tartalmát és hashét. Előre betöltött alap és leválasztott építő kell, a --network=none csak a RUN lépéseket fedi. Az építés a Worker telepítési sorával friss offline venv-et ellenőriz. Őrizd meg a lockot, bemeneteket, Home és Deploy commitokat, Dockerfile-hasht, építési naplót és a kapott ID-t. Vesd össze az inspect ID-t az iidfile tartalmával és ellenőrizd a platformot. Verziózatlan tárolók és eltérő időbélyegek mellett bájtazonosság nem garantált.
5. Csak a kezelő állítsa be a megfelelő változót a Worker folyamatában a teljes ellenőrzött sha256 ID-ra. Az alábbi próbában HOST helyére windows vagy mac kerül. A megfelelő lépésnek meg kell jelennie. A Worker CHECK letöltés, hálózat és gazdagépes csatolás nélkül fut. A JOB eredeti próbái csak engedélyezett feladattal indulnak. Hiányzó vagy eltérő hash letiltja a helyi futást. Visszavonáshoz töröld a változót és indítsd újra a Workert.

## Commands / Parancsok

```text
python -m pip download --only-binary=:all: -r requirements-dev.txt -d wheels

{"step":"python311","base":"python@sha256:HEX64","files":{"requirements-dev.txt":"HEX64","requirements.txt":"HEX64","requirements-controller.txt":"HEX64","PACKAGE.whl":"HEX64","TOOL.deb":"HEX64"}}

python -m deploy.home_seed REPO SHA40 STEP CONTEXT LOCK APPROVED_SHA256
docker build --platform linux/amd64 --network=none --pull=false --iidfile IDFILE -f Dockerfile CONTEXT
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' IMAGE_ID

PERECIX_HOME_PYTHON311_IMAGE
PERECIX_HOME_PYTHON313_IMAGE
python -c "from deploy.home_linux import linux_capabilities; print(list(linux_capabilities('HOST')))"
```
