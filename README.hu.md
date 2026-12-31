# Perecix Deploy

A kiadást a Controller vezérli. A böngésző és az AI-kliens bezárható. A Controllernek és a munkát végző gépeknek működniük kell. A GitHubos lépésekhez internet szükséges.

## Első indítás

Python 3.11 vagy újabb, Git, bejelentkezett GitHub CLI és a helyi fordítóeszközök szükségesek. A meglévő termékszkriptek használatához legyen elérhető a Bash, Node, Rust, jq és a PERECIX_BUILD könyvtár.

1. Aktiválj egy saját Python virtuális környezetet. A tárolóban a vezérlőn a `python -m pip install ".[controller]"`, a Macen a `python -m pip install .` parancs telepíti a programot. Meglévő függőségek esetén közvetlenül használható a `python -m deploy.cli` is.
2. A vezérlőn futtasd a `perecix-deploy init --address VEZÉRLŐ_LAN_IP` parancsot. A beállítások helye a saját felhasználói mappában a `.perecix-deploy` könyvtár.
3. A Macen ugyanilyen, csak a tulajdonosnak elérhető üres könyvtárban futtasd a `umask 077`, majd az `openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj /CN=mac -keyout worker.key -out worker.crt` parancsot. Meglévő kulcsot ne írj felül. A Mac worker.crt tanúsítványát mac.crt néven másold a vezérlőre, a controller.crt fájlt pedig a Macre. Ellenőrizd az ujjlenyomatokat. A .key fájlok a saját gépükön maradnak. Évente meg kell újítani a tanúsítványokat.
4. A Windows vezérlőhöz használd a `perecix-deploy start --mode controller`, a helyi Workerhez a `perecix-deploy start --mode worker` parancsot. Ha a Windows kezdeményezi a kapcsolatot, indítás előtt a DEPLOY_MAC változóban add meg a Mac helyi IP-címét. A Macen a `perecix-deploy start --mode worker --address MAC_LAN_IP --listen` parancs fogadja a kapcsolatot. A másik irányt és a pontos beállításokat az [angol útmutató](README.md) tartalmazza. Kizárólag helyi hálózaton használd, a webes API maradjon a helyi gépen.
5. Nyisd meg a [kezelőfelületet](http://127.0.0.1:14640/). A services.json beállítása után a `python launch.pyw` újraindítja a háttérfolyamatokat. A Windows alatt dupla kattintással is indítható. A bejelentkezéskori automatikus indítást a program nem állítja át. Frissítés előtt várd meg az aktív folyamatok végét, állítsd le az azonosított szolgáltatásokat, futtasd a `git pull --ff-only` parancsot, ismételd meg a telepítést, majd indítsd újra az alkalmazást.

## Használat

A **Helyi próba** a két saját gépen futtatja a kiválasztott termék helyi lépéseit feltöltés nélkül. A **Teljes próba** ideiglenes csomagokat is átadhat, és GitHub Actions-perceket használ. A **Kiadás indítása** csak kiadásra váró verziónál aktív. A tárolót, verziót és teljes main SHA-t indításkor hagyod jóvá. Sikeres ellenőrzések után a publikálás automatikus. Megváltozott main, létező címke vagy hibás teszt esetén a folyamat megáll. Az aláírás GitHubon történik. Az App, Notes és Safe a meglévő GitHub-munkafolyamatait használja.

A felső sáv mindig a legfrissebb main verziót jelzi. Az Előzmények alatt nyithatod meg a régi futásokat. A Beállítások alatt vagy a tervben egy csomópontra kattintva módosíthatod a futás helyét. A futás közben az adott lépés állapota és naplója nyílik meg. A rendszer a legutóbbi 4000 karaktert tárolja lépésenként és próbálkozásonként. A Naplók nézetben kereshetsz, a diagnosztikát átmásolhatod a fejlesztői beszélgetésbe.

Ha a gép még a kiosztás előtt offline, a teljes próbában először másik kompatibilis helyi gépet keres a vezérlő, majd szükség esetén a GitHub veszi át a hiányzó részt. Futás közbeni hálózati hibánál a Worker megőrzi az állapotot. Ha maga a Worker áll le, ellenőrizd a korábbi folyamatot és a zárolást újrapróbálás előtt. Bizonytalan GitHub-indításnál a rendszer biztonsági okból nem indít új példányt. A már elindított publikálás nem vonható vissza a felületen.

## Claude Code és Codex

Az [MCP-példák](README.md#optional-mcp) a vezérlő gépén futó klienshez valók. A `perecix-deploy mcp` parancs a helyi hitelesítést használja. Az indítás azonnal visszaadja a futásazonosítót. A `wait_for_deploy` legfeljebb 60 másodpercig vár. A start_deploy a list_repositories által visszaadott repo és commit_sha értéket várja. A configuration lehet {"mode":"local"}, {"mode":"trial"} (alapértelmezés) vagy {"mode":"release","version":"1.2.3"}. Éles indításhoz a tényleges verziót add meg v nélkül. Csak megbízható, kiadásra jogosult kliensnek adj hozzáférést. Az új kódot külön ágon kell javítani, majd felülvizsgálat és beolvasztás után új main commitból indítható a folyamat.

Az ellenőrző tesztek parancsa `python -m unittest -v`.

A verify_candidate(repo, branch, commit_sha, configuration) a saját tárolóba feltöltött, megbízható fejlesztői ág legutolsó commitját ellenőrzi. A .github mappa egyezzen a main ággal. Csak local vagy trial választható. Nincs automatikus beolvasztás vagy kiadás. Az eredményhez használd a get_deploy_status és get_failed_steps eszközöket, a hiba részleteihez a get_error_log(run_id, step_id) hívást. Éles indításkor az azonos verzió sikeres fejlesztői vagy main buildje csak azonos Git-forrásfa, igazolt GitHub-futás, érvényes csomagazonosítók, egyező SHA-256 értékek és tesztjelölő esetén használható újra. Egyébként új ellenőrzés indul.

## Frissítés

Üresjáratban mindkét gépen a main ágon git pull --ff-only, majd Windowson a Controller újraindítása a meglévő környezettel, MCP újracsatlakoztatása és a böngésző frissítése. Az új csomagátadás előtt a Windows és a Mac Workert is indítsd újra a korábbi argumentumokkal. A tanúsítványok maradjanak meg. Csomagból telepítve ismételd meg a telepítést, majd indítsd újra az érintett szolgáltatásokat. Az állapotkönyvtár maradjon meg. Ha egy külső hivatkozás 403-at ad, a vezérlő gépén új lap címsorába írd be közvetlenül a http://127.0.0.1:14640/ címet. A böngészős próba Playwright és Edge mellett a python checks_ui.py paranccsal futtatható.

### Védett Mac Worker

Az izolált Home frissítési próbát futtató Mac Worker a root tulajdonú `/Library/Perecix/worker` mappában van, és a tulajdonos LaunchAgentje indítja. A git pull nem frissíti. A csomagot ellenőrzött main változatból a `python build_mac_owner.py mac-worker-update.zip KÖNYVTÁRMAPPA` készíti (`websockets==15.0.1` kell hozzá, és a szkriptben SHA-256 szerint rögzített három macOS-csomag, amelyekkel a Worker a Home aláírásait ellenőrzi), a `python -I -B -S mac-worker-update.zip --check-package` pedig ellenőrzi és kiírja az SHA-256 értékét.

A tulajdonos a Mac Termináljában a `python3.13 -I -B -S mac-worker-update.zip SHA256` parancsot futtatja. Ez elindít egy eldobható VM-et, bekéri a rendszergazdai jelszót, leállítja a tétlen Workert, telepíti és ellenőrzi az új változatot, majd újraindítja a Workert. Ha a Workernél feladat van, nem indul el. Ha az új változat ellenőrzése hibázik, az előző magától visszakerül, amennyiben még el tudna indulni, az elutasított pedig `/Library/Perecix/rejected.*` néven megmarad. Különben az új változat VM-próba nélkül szolgálja ki a többi terméket. A lezárult Home-lépés törli a saját munkamappáját, a sikeres build pedig a Docker-kötetét is. A kimenetek a `home-cache` mappában maradnak. A VM-próbához kb. 53 GB szabad hely kell. Az előző változat mindig megmarad `/Library/Perecix/worker.*` néven, a saját igazolásával. Ugyanezt a csomagot kell újra futtatni, ha a Homebrew frissíti a Python 3.13-at vagy a Tartot, mert az igazolás mindkettőt rögzíti.

Ugyanez két részben is megy. A `... SHA256 --rehearse` a jelszóig mindent elvégez, és nem nyúl a Workerhez; a Macen futó bármelyik munkamenet indíthatja, akárhányszor. A végén kiírja az igazolása ellenőrző összegét. A tulajdonos ezután a `... SHA256 --install IGAZOLÁS` parancsot futtatja, ez csak kicseréli a Workert. Más összegű vagy más csomaghoz készült igazolást nem fogad el.

## Termékprofilok

A deploy/profiles.py tartalmazza a támogatott gépeket, a rögzített parancsokat, a függőségeket és az elvárt csomagokat. A Beállítások és a folyamatábra ugyanazt a profilt használja. Az MCP és a felület nem fogad el tetszőleges parancsot.

| Termék | Windows | Mac | Android |
| --- | --- | --- | --- |
| Capture | NSIS és helyi tesztek | Univerzális bináris és helyi tesztek | — |
| App | NSIS, tesztek és hub.exe | DMG, archívum, tesztek és hub | — |
| Notes | NSIS és notes-core | DMG, archívum és helyi tesztek | APK és emulátorpróbák |
| Safe | NSIS és vault-core | DMG, archívum, vault-core és a kulcskarika tesztprogramja | APK és emulátorpróbák |
| Scripts | NSIS, Rust- és Python-tesztek | DMG, archívum, Rust- és Python-tesztek (python3.13 kell hozzá) | — |

A Notes és Safe esetén a {"mode":"trial","windows":"windows","mac":"mac","android":"auto"} egyetlen Android-lépést indít. Az automatikus sorrend Mac, Windows, majd GitHub. A kiválasztott gép elsőbbséget kap. A korábbi github beállítás mellett is a kompatibilis helyi gép az első. A helyi próba minden szükséges platformhoz saját gépet igényel. A list_workers mutatja a képességeket, a get_release_plan a kiosztást. Az Androidhoz szükséges a meglévő JDK, SDK, NDK, a megfelelő API 35 emulátorkép és a termék buildhez használt klienskonfigurációja.

A Worker minden feladathoz külön forrásmappát és tesztprofilt használ. A fordítási gyorsítótár termékenként elkülönül. Az emulátor saját adatkönyvtárban, külön ADB-kiszolgálóval fut. Telepítést, frissítést és kulcstártesztet csak eldobható rendszeren végzünk. A tesztprofil nem operációs rendszer szintű elszigetelés, ezért csak saját ellenőrzött kódot futtass.

Először a termékek Build munkafolyamatát frissítsd. Az App, Notes és Safe helyi szkriptjei feltöltés nélkül dolgoznak. Teljes próbánál és kiadásnál a Worker a csomagokat platformonként külön, nem publikált vázlatba tölti, utoljára a jegyzéket. Ellenőrzi a commitot és a fájlok SHA-256 értékeit. A GitHub az átvett csomagoknál kihagyja az adott fordítást, ellenőrzi a fájlokat és az emulátorteszteket, majd törli a felhasznált vázlatokat. Hibás teszt vagy eltérő csomag megállítja a futást. A Capture is ezt a csomagátadást használja.

Automatikus Android-kiosztásnál, ha a kiválasztott gép a feladat átvétele előtt elérhetetlenné válik, a vezérlő előbb a másik alkalmas helyi gépet keresi. A már futó feladat a gépén marad, és újracsatlakozáskor jelenti az eredményét. A két gépet a próba végéig tartsd ébren.

## Helyi végrehajtás és kivételek

A fejlesztő a módosítás gyors próbáit helyben végzi el. A PR, a push, a címke és az időzítő önmagában nem indít futtatógépet. A Deploy észleli a main változását, és az indítás után önállóan kezeli a sort. Foglalt gépre vár. Forrásletöltési hibánál másik kompatibilis gépet keres. Teszthiba vagy hibás csomag megállítja a kiadást.

A Capture Chrome-próbája külön ideiglenes profilban fut. Windowson a csomag elkészítése után a Worker közvetlenül indítja a tesztet. Csak sikeres próba után adja át a csomagot. A Notes és Safe androidos próbái egyetlen helyi feladathoz tartoznak.

A Worker nem hoz létre és nem indít virtuális gépet. A [kísérleti megoldás](GUESTS.md) meglévő VM-beállítás esetén is le van tiltva. Helyi próbában nincs GitHub-futtatás és tiszta telepítési igazolás.

### GitHub-feladatok, amikor minden Worker elérhető

| Termék | Build-feladatok | Indok |
| --- | --- | --- |
| App | windows-trial, macos-trial | Telepítés, frissítés és a központ együttműködése a többi telepített alkalmazással. |
| App | linux-and-missing-windows (ubuntu-latest) | Natív Linux-függőségek, webes integráció és platformtesztek. A Windows-változat kimarad. |
| Capture | windows, macos | Az ellenőrzött binárisokkal telepítés, valódi képernyő, vágólap és felvétel. Macen fájltársítás, tanúsítvány, végleges DMG és indítási próba is kell. A mintaképes és Chrome-tesztek helyiek. |
| Notes | windows-trial, macos-trial | Post-it adatok átvétele és a telepített alkalmazás próbája tiszta profillal. |
| Safe | windows-trial, macos-trial | Rendszerkulcstár, beállítások, telepítés és korábbi változat frissítése. A böngészőkapcsolat próbája helyi. |
| Scripts | windows-trial, macos-trial | Telepítés, egy script jóváhagyása és futtatása, frissítés; Windowson rendszergazdaként, valódi egérrel, a végén eltávolítással. |
| Notes, Safe | android-sign | Az igazolt APK aláírása védett kulccsal. Nincs újrafordítás vagy felhős emulátor. |

Teljes próbában nincs Release. Jóváhagyott kiadáskor a védett Release feladat aláírja és ellenőrzi a frissítőfájlokat. A Controller a Releases API-val publikál. Az App lista- és mobilfolyamata külön kézi művelet. Kieséskor csak a hiányzó platform munkája kerülhet át. Foglalt gépre várunk, teszthibánál megállunk. A Controller a helyi átadás alapján ellenőrzi a GitHub-feladatok tényleges lépéseit. A webes felület és az MCP `trial_routes` mezője, valamint a Build feladatlistája mutatja a helyeket, indokokat és időket. A kihagyott feladat nem jelent géphasználatot.

## Mobilnézet csak megfigyelésre

Megbízható helyi hálózaton a vezérlő gépén indítsd a `python -m deploy.monitor CÍM/PREFIX` paranccsal, a gép privát IPv4-címével és az alhálózat előtaghosszával. Telefonon ugyanazon az alhálózaton nyisd meg a `http://CÍM:14640/` címet. Leállítás Ctrl+C-vel. A gép újraindítása és minden Deploy-frissítés után kézzel indítsd újra, mert az oldalt és a terméklistát csak induláskor tölti be. A `python.exe`-t használd: a `pythonw.exe`-t a tűzfal letilthatja. Ugyanaz a felület, közvetlen aloldalak és böngészőelőzmények működnek titkosítatlan HTTP-n. Az alhálózaton bárki láthatja az élő SSE-állapotot, az előzményeket, a feladatneveket, a verziókat, az ágakat és a gépválasztást. A Naplók fül a próbálkozások összegzését mutatja. A nyers napló és a vezérlés a PC-n marad. Ne állíts be porttovábbítást.

## Home a Deployban

Nyisd meg a Dashboardon az `/apps/perecix-home` oldalt vagy használd az MCP-t. Közös a Controller, a workerek feladatsora és a futáselőzmény. A Home alapból csak olvasható. Először ellenőrizd a `list_repositories`, `list_workers` és `get_release_plan` eredményét. A terv nem ad engedélyt. Engedélyezett futást a helyi felületen vagy a `start_deploy` hívással indíthatsz. A futásazonosítóval a `get_deploy_status` mutatja az állapotot. A LAN-monitor csak olvasható.

Csak a tulajdonos engedélyezhet egy konkrét módot a Controller indításakor. A `python -m deploy.cli start --mode controller` parancs kiegészítésének mintája:

- `--home-grant MODE,VERSION,SHA,UNIX_EXPIRY` a `local` vagy `trial` módhoz
- `--home-grant release,VERSION,SHA,UNIX_EXPIRY,owner_approved=true` kizárólag kifejezett kiadási jóváhagyással

A Home pontos `VERSION` értéke (x.y.z), az aktuális main SHA (40 kisbetűs hexadecimális számjegy) és abszolút lejárat kell (10 jegyű Unix-idő másodpercben, a jövőben, indítástól legfeljebb 24 órára). Eltérés vagy lejárat esetén új futás nem indulhat. Visszavonáshoz indítsd újra a kapcsoló nélkül. Sem a felület, sem az MCP nem adhat engedélyt.

Az első teljes próbához kérj külön jóváhagyást, és előtte igazolj valódi, elkülönített ARM64 vendéggépet saját eldobható kernellel és legalább 32 GiB szabad lemezhellyel. A workerek előkészítését és az átvétel korlátait a [Home CI](HOME-CI.md) írja le.

### A Home kiadásának ellenőrzése

Mindkét aláírókulcsot kizárólag a tulajdonos őrzi. Privát kulcsot AI, worker vagy CI soha nem kaphat. A Mac worker a nyilvános kulcsok és a futáshoz kötött leltár alapján ellenőrzi az előkészített fájlokat, majd újraépítés nélkül az eredeti bájtfolyamot továbbítja. A megadott és tesztelt forrás S. A kiadási címke M-re mutat, amely S közvetlen gyermeke, azonos verzióval és kizárólag a `RELEASE.json` módosításával.

Tiltáskor nézd meg a lépés okát és pótold a hiányzó feltételt. Bizonytalan írásnál állj meg, olvasd vissza a címkét, a kiadásazonosítót és mind a nyolc fájl méretét és SHA-256 értékét. Használd fel az igazolt eredményt. Hiányt vagy eltérést folytatás előtt vizsgálj ki. Bizonytalan feltöltést ne ismételj meg, és ne hozz létre második kiadást.

## Kézi Home-aláírás

Csak a tulajdonosnak, a nyilvános kulcslista és a megbízható Home-modulok külön jóváhagyott Mac-beállítása után. Saját terminálban, a megbízható Deploy forrásmappából dolgozz. A teljes kimeneti azonosítót külön ellenőrizd a Controllerben rögzített érték alapján. Önmagában a bejövő fájl neve nem elég.

A `python -m deploy.home_owner --dry-run OUTPUT_ID` kulcs nélkül ellenőriz. Aláíráshoz hagyd el a `--dry-run` kapcsolót. A `SIGN` beírása előtt ellenőrizd a verziót, a commitot és az azonosítót. A privát kulcsot csak a rejtett beviteli kérésnél add meg. Ne oszd meg, ne kerüljön parancsba, környezeti változóba, fájlba vagy automatizálásba. A meglévő kimenetet a program ellenőrzi. STOP esetén őrizd meg a fájlokat a hiba kivizsgálásához.
