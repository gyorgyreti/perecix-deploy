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

A **Helyi próba** a két saját gépen futtatja a Capture helyi szkriptjét feltöltés nélkül. A **Teljes próba** ideiglenes csomagokat is átadhat, és GitHub Actions-perceket használ. A **Kiadás indítása** csak kiadásra váró verziónál aktív. A tárolót, verziót és teljes main SHA-t indításkor hagyod jóvá. Sikeres ellenőrzések után a publikálás automatikus. Megváltozott main, létező címke vagy hibás teszt esetén a folyamat megáll. Az aláírás GitHubon történik. Az App, Notes és Safe a meglévő GitHub-munkafolyamatait használja.

A felső sáv mindig a legfrissebb main verziót jelzi. Az Előzmények alatt nyithatod meg a régi futásokat. A Beállítások alatt vagy a tervben egy csomópontra kattintva módosíthatod a futás helyét. A futás közben az adott lépés állapota és naplója nyílik meg. A rendszer a legutóbbi 4000 karaktert tárolja lépésenként és próbálkozásonként. A Naplók nézetben kereshetsz, a diagnosztikát átmásolhatod a fejlesztői beszélgetésbe.

Ha a gép még a kiosztás előtt offline, a teljes próbában a GitHub veszi át a hiányzó részt. Futás közbeni hálózati hibánál a Worker megőrzi az állapotot. Ha maga a Worker áll le, ellenőrizd a korábbi folyamatot és a zárolást újrapróbálás előtt. Bizonytalan GitHub-indításnál a rendszer biztonsági okból nem indít új példányt. A már elindított publikálás nem vonható vissza a felületen.

## Claude Code és Codex

Az [MCP-példák](README.md#optional-mcp) a vezérlő gépén futó klienshez valók. A `perecix-deploy mcp` parancs a helyi hitelesítést használja. Az indítás azonnal visszaadja a futásazonosítót. A `wait_for_deploy` legfeljebb 60 másodpercig vár. A start_deploy a list_repositories által visszaadott repo és commit_sha értéket várja. A configuration lehet {"mode":"local"}, {"mode":"trial"} (alapértelmezés) vagy {"mode":"release","version":"1.2.3"}. Éles indításhoz a tényleges verziót add meg v nélkül. Csak megbízható, kiadásra jogosult kliensnek adj hozzáférést. Az új kódot külön ágon kell javítani, majd felülvizsgálat és beolvasztás után új main commitból indítható a folyamat.

Az ellenőrző tesztek parancsa `python -m unittest -v`.

A verify_candidate(repo, branch, commit_sha, configuration) a saját tárolóba feltöltött, megbízható fejlesztői ág legutolsó commitját ellenőrzi. A .github mappa egyezzen a main ággal. Csak local vagy trial választható. Nincs automatikus beolvasztás vagy kiadás. Az eredményhez használd a get_deploy_status és get_failed_steps eszközöket, a hiba részleteihez a get_error_log(run_id, step_id) hívást. Éles indításkor az azonos verzió legutóbbi sikeres fejlesztői buildje csak azonos Git-forrásfa, igazolt GitHub-futás, érvényes csomagazonosítók, egyező SHA-256 értékek és tesztjelölő esetén használható újra. Egyébként új ellenőrzés indul.

## Frissítés

Üresjáratban mindkét gépen a main ágon git pull --ff-only, majd Windowson a Controller újraindítása a meglévő környezettel, MCP újracsatlakoztatása és a böngésző frissítése. A Worker protokollja változatlan. Csomagból telepítve ismételd meg a telepítést, majd indítsd újra az érintett szolgáltatásokat. Az állapotkönyvtár maradjon meg. Ha egy külső hivatkozás 403-at ad, a vezérlő gépén új lap címsorába írd be közvetlenül a http://127.0.0.1:14640/ címet. A böngészős próba Playwright és Edge mellett a python checks_ui.py paranccsal futtatható.
