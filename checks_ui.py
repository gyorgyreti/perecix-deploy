"""Offline browser regression check. All network traffic is intercepted."""

import sys
import time

from playwright.sync_api import sync_playwright

from deploy.cli import DEPLOY_LINE, FAVICON, ui_html, ui_path
from deploy.engine import new_run
from deploy.home_status import public_run
from deploy.profiles import DEPLOYABLE, PRODUCTS

repo = "perecix-capture"
p = dict(repo=repo, version="1.5.2", latest="v1.5.1", pending=True, sha="a" * 40)
r = new_run(p, {})
r.update(state="success", end=r["start"])
data = dict(
    profiles=DEPLOYABLE,
    products={repo: p},
    runs={r["id"]: r},
    config={},
    workers={},
    errors={},
)
html = ui_html()
assert DEPLOY_LINE in FAVICON and DEPLOY_LINE in html
with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="msedge")
    page = browser.new_page(viewport={"width": 920, "height": 850})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
    page.add_init_script("""window.EventSource=class{constructor(){window.streamMock=this}}
    window.fetch=async (url,args)=>{window.endpoint=url;window.sent=JSON.parse(args.body);return {json:async()=>({result:{run_id:'0123456789abcdef0123456789abcdef'}})}}
    """)
    page.goto("http://localhost/")
    js = page.evaluate

    def send():
        data["server_time"] = time.time()
        js("d=>window.streamMock.onmessage({data:JSON.stringify(d)})", data)
        assert not errors, errors

    if "--home" in sys.argv:
        page.set_default_timeout(2500)
        home = "perecix-home"
        data["profiles"] = PRODUCTS
        product = data["products"][home] = dict(p, repo=home, read_only=True)
        send()
        card = page.locator('[data-app="perecix-home"]')
        assert page.locator(".tile").count() == 6 and card.is_visible()
        assert "Csak olvasás" in card.inner_text()
        card.click()
        assert ui_path("/apps/perecix-home") and page.url.endswith("/apps/" + home)
        assert page.locator(".node").count() == len(PRODUCTS[home]["stages"]) + 1
        assert not page.locator("#action button").count()
        product.update(read_only=False, eligible_modes=["local"])
        for host in ("mac", "windows"):
            data["workers"][host] = {
                "online": True,
                "busy": False,
                "seen": time.time(),
                "capabilities": [
                    "home",
                    "home-arm64",
                    "home-chrome",
                    "python311",
                    "python313",
                ],
            }
        send()
        assert "vendéggép" in page.inner_text("#notice")
        product.update(guest_ready=True)
        send()
        assert page.locator("#action button").count() == 1
        page.click("#local")
        assert js("sent.configuration") == {"mode": "local", "version": p["version"]}
        for worker in data["workers"].values():
            worker["capabilities"].remove("python313")
        send()
        assert not page.locator("#action button").count()
        product.update(eligible_modes=["local", "trial"])
        send()
        assert "GitHub" in page.inner_text("#notice")
        assert page.locator("#test").is_visible() and not page.locator("#local").count()
        product.update(read_only=True, eligible_modes=[])
        run = new_run(product, {"mode": "trial"})
        stage = run["steps"]["python311"]
        stage.update(
            state="running", start=time.time(), where="mac", reason="other_local"
        )
        data["runs"][run["id"]] = public_run(run)
        send()
        assert not page.locator("#action button").count()
        assert "Mac" in page.inner_text("#node-python311")
        page.once("dialog", lambda dialog: dialog.accept())
        page.click("#cancel")
        assert js("endpoint") == "/api/cancel_deploy"
        assert js("sent") == {"run_id": run["id"]}
        page.click("#back")
        assert card.locator(".track").is_visible()
        assert "Python 3.11" in card.inner_text() and "1.5.1" in card.inner_text()
        card.click()
        stage["reason"] = "fetch"
        stage.update(state="failed", end=stage["start"] + 2, proof="private-fixture")
        run.update(state="failed", end=stage["end"])
        data["runs"][run["id"]] = public_run(run)
        send()
        assert "Igazolás rögzítve" in page.inner_text("#issue")
        assert "private-fixture" not in page.content()
        for tab in range(1, 5):
            page.click(f'[data-tab="{tab}"]')
            assert not errors, errors
        page.go_back()
        page.click("#view [data-run]")
        assert run["id"] in page.url
        page.click("#back")
        assert "Forráshiba" in card.inner_text()
        page.go_back()
        assert page.locator("#node-python311.failed").is_visible()
        assert not errors, errors
        product.update(read_only=False, eligible_modes=["release", "trial"])
        send()
        assert page.locator("#start, #test").count() == 2
        js("localStorage.lang='en'")
        page.reload()
        send()
        assert "GitHub fallback" in page.inner_text("#notice")
        html = html.replace('data-monitor="off"', 'data-monitor="on"')
        js("localStorage.lang='en'")
        page.goto("http://localhost/apps/perecix-home")
        send()
        assert "LAN monitor" in page.inner_text("#notice")
        assert not page.locator("#action button").count()
        run.update(state="running")
        data["runs"][run["id"]] = public_run(run)
        send()
        assert not page.locator("#cancel").count()
        assert "Owner signing" in page.inner_text("#node-sign")
        assert not errors, errors
        browser.close()
        sys.exit(0)

    if "--dashboard" not in sys.argv:
        send()
        assert page.locator(".tile").count() == 6
        page.click('[data-app="perecix-capture"]')
        assert page.url.endswith("/apps/perecix-capture")
        assert "1.5.1 → 1.5.2" in page.inner_text("#target") and js("rid") == r["id"]
        baseline = js("document.querySelector('#hostsTitle').offsetTop")
        assert page.inner_text("#notice") == "Kiadásra vár"
        page.set_default_timeout(3000)
        assert page.locator("#canvas").is_visible()
        page.click("#plan")
        assert page.locator("#canvas").is_visible()
        assert js("preview && !rid")
        page.click("#closeRun")
        assert js("rid") == r["id"]
        page.on("dialog", lambda d: d.accept())
        page.click("#start")
        assert js(
            "sent.configuration.mode==='release' && sent.commit_sha===prod().sha && sent.configuration.version===prod().version"
        )
        live = new_run(p, {"dry": False})
        live.update(id="0123456789abcdef0123456789abcdef", branch="main")
        data["runs"]["0123456789abcdef0123456789abcdef"] = live
        s = live["steps"]["windows"]
        s.update(state="running", start=time.time(), log="line\n" * 150)
        send()
        data["trial_routes"] = {
            live["id"]: {
                "windows": dict(where="windows", provider="hyperv", status="waiting"),
                "mac": dict(
                    where="github",
                    job=dict(name="macos-trial", labels=["macos-15-intel"]),
                    reason="guest_missing",
                    status="running",
                ),
            }
        }
        send()
        trials = page.inner_text("#jobs")
        assert (
            "Hyper-V" in trials and "macos-15-intel" in trials and "eldobható" in trials
        )
        data.pop("trial_routes")
        send()
        assert page.locator("#banner.running").count() == 1
        assert not page.locator("#action button,#trials,#test,#local").count()
        assert "Windows" in page.inner_text("#revision")
        clock = page.inner_text("#action strong")
        assert js("document.querySelector('#hostsTitle').offsetTop") == baseline
        for _ in range(4):
            page.click('[data-zoom="1"]')
        page.click('[data-step="windows"]')
        js("""()=>{
            window.refs=[document.querySelector('.selected'),document.querySelector('.links path'),document.querySelector('pre'),document.activeElement]
            $('canvas').scrollLeft=75;refs[2].scrollTop=50
            window.initial=[$('canvas').scrollLeft,refs[2].scrollTop,zoom]
        }""")
        first = page.inner_text(".selected small")
        page.wait_for_timeout(330)
        assert clock != page.inner_text("#action strong")
        assert first != page.inner_text(".selected small")
        p.update(version="1.5.3", sha="b" * 40)
        s["log"] += "more"
        send()
        assert js(
            """refs[0]===document.querySelector('.selected')&&refs[1]===document.querySelector('.links path')&&refs[2]===document.querySelector('pre')&&refs[3]===document.activeElement&&initial[0]>0&&initial[0]===$('canvas').scrollLeft&&initial[1]===refs[2].scrollTop&&initial[2]===zoom&&rid==='0123456789abcdef0123456789abcdef'"""
        )
        assert "1.5.2" in page.inner_text("#target") and "1.5.3" in page.inner_text(
            "#subtitle"
        )
        data["workers"]["windows"] = dict(online=False, capabilities=[])
        send()
        assert js("$('node-windows').dataset.state === 'offline'")
        data["workers"]["windows"]["online"] = True
        send()
        assert js("$('node-windows').dataset.state === 'running'")
        for state in ("success", "cancelled", "failed"):
            s.update(end=s["start"] + 0.3, state=state)
            send()
            page.wait_for_timeout(200)
            assert page.inner_text(".selected small") == "00:00.3"
            if state == "failed":
                assert page.locator("#copyIssue").count() == 1
        page.keyboard.press("Escape")
        for tab in [1, 2, 3, 4, 0]:
            page.click(f'[data-tab="{tab}"]')
            send()
            if tab == 2:
                page.fill("#search", "more")
                send()
                assert js(
                    "document.activeElement===$('search')&&$('search').value==='more'"
                )
        p.update(version="1.5.2", sha="a" * 40)
        live.update(state="failed", end=time.time())
        send()
        assert page.locator("#banner.failed").count()
        assert js("document.querySelector('#hostsTitle').offsetTop") == baseline
        page.click("[data-error]")
        assert page.locator("#modal").is_visible()
        page.keyboard.press("Escape")
        page.click("#action [data-retry]")
        assert js(
            "sent.run_id==='0123456789abcdef0123456789abcdef' && sent.step_id==='windows'"
        )
        live.update(state="running")
        live.pop("end")
        s.update(state="success")
        live["steps"]["publish"].update(state="running", verifying=True)
        send()
        assert page.inner_text("#revision") == "Publikálás ellenőrzése"
        live.update(state="success", end=time.time())
        live["steps"]["publish"].update(state="success", verifying=False)
        p.update(latest="v1.5.2", pending=False)
        send()
        assert not page.locator("#banner").is_visible()
        assert page.locator("#canvas").is_visible()
        assert "1.5.2" in page.inner_text("#context")
        assert page.locator("#tabs button").count() == 5
        assert not page.locator("#closeRun,#portfolio").count()
        page.click("#trials")
        assert (
            page.locator("#test").is_visible() and page.locator("#local").is_visible()
        )
        page.keyboard.press("Escape")
        page.click('[data-tab="3"]')
        assert (
            page.locator("#view th").count()
            == page.locator("#view tr").last.locator("td").count()
        )
        page.click('#view [data-run="0123456789abcdef0123456789abcdef"]')
        assert page.locator("#canvas").is_visible()
        page.click('[data-tab="1"]')
        assert page.locator("#view th").count() == 5
        page.click('[data-tab="2"]')
        assert "more" in page.inner_text("#matches")
        assert page.url.endswith("/runs/" + live["id"] + "/logs")
        assert ui_path(js("location.pathname"))
        page.go_back()
        assert page.url.endswith("/timeline") and page.locator("#view th").count() == 5
        page.go_forward()
        page.reload()
        send()
        assert "more" in page.inner_text("#matches") and js("rid") == live["id"]
        page.click("#back")
        page.click('[data-app="perecix-capture"]')
        p.update(version="1.5.3", sha="b" * 40, pending=True)
        trial = new_run(p, {})
        trial.update(state="success", end=time.time())
        data["runs"][trial["id"]] = trial
        send()
        assert page.locator("#start").is_enabled()
        for width in (390, 1280):
            page.set_viewport_size({"width": width, "height": 850})
            trial.update(state="success")
            send()
            y = js("document.querySelector('#hostsTitle').offsetTop")
            trial.update(state="running")
            trial.pop("end", None)
            send()
            assert js("document.querySelector('#hostsTitle').offsetTop") == y
            assert js("$('banner').scrollWidth <= $('banner').clientWidth")
            trial.update(state="success", end=time.time())
        js("localStorage.theme='dark'")
        js("localStorage.lang='en'")
        page.reload()
        send()
        assert page.inner_text("#notice") == "Pending release" and js(
            "document.body.classList.contains(\u0027dark\u0027)"
        )
        data["workers"] = {
            h: dict(
                online=True,
                capabilities=["app", "notes", "safe", "capture"]
                + ["extension"]
                + (["android", "chrome"] if h == "mac" else []),
            )
            for h in ["mac", "windows"]
        }
        for name, spec in DEPLOYABLE.items():
            data["products"][name] = {**p, "repo": name}
            send()
            page.click("#back")
            page.click(f'[data-app="{name}"]')
            assert page.url.endswith("/apps/" + name) and ui_path(
                js("location.pathname")
            )
            page.click("#plan")
            assert page.locator(".node").count() == len(spec["stages"]) + 3
            assert page.locator(".links path").count() == 2 * len(spec["stages"]) + 1
            page.click('[data-tab="4"]')
            if spec["mobile"]:
                assert js("Array.from($('host-android').options,x=>x.value)") == [
                    "auto",
                    "mac",
                ]
            page.click('[data-tab="0"]')
            if name == "perecix-safe":
                page.click("#plan")
                assert "Mac" in page.inner_text("#node-chrome")
                old = new_run(data["products"][name], {})
                del old["steps"]["chrome"]
                old["steps"]["build"]["needs"].remove("chrome")
                old.update(state="success", end=time.time())
                data["runs"][old["id"]] = old
                send()
                page.click('[data-tab="3"]')
                assert page.locator("#view td").nth(7).inner_text() == "—"
                page.click("#view [data-run]")
                assert not page.locator("#node-chrome").count()
                page.click('[data-tab="1"]')
                assert (
                    "—"
                    in page.locator("#view tr").filter(has_text="Chrome").inner_text()
                )
            assert not errors, errors
        page.click("#back")
    data["products"] = {
        name: {**p, "repo": name, "version": "1.5.3"} for name in DEPLOYABLE
    }
    data["workers"] = {
        k: {"online": True, "busy": False, "capabilities": []}
        for k in ("mac", "windows")
    }
    data["runs"] = {}
    page.set_default_timeout(3500)
    for x in data["products"].values():
        x.update(pending=False, latest="v1.5.3")
    data["products"]["perecix-safe"].update(pending=True, latest="v1.5.2")
    for k in ("app", "capture", "notes"):
        product = data["products"]["perecix-" + k]
        run = new_run(product, {"dry": False})
        data["runs"][run["id"]] = run
        if k == "notes":
            run.update(state="failed", end=time.time())
            run["steps"]["mac"].update(state="failed", log="Fixture failure")
        if k == "capture":
            run["steps"]["windows"].update(state="running", start=time.time())
            run["steps"]["mac"].update(state="running", start=time.time())
    send()
    assert page.locator(".host").count() == 3
    assert "Offline" in page.inner_text('[data-worker="github"]')
    assert all(
        any(v in page.inner_text(f'[data-worker="{h}"]') for v in ("Busy", "Foglalt"))
        for h in ("mac", "windows")
    )
    assert page.locator(".tile.running .detail small").count() == 3
    assert js(
        "Array.from(document.querySelectorAll('.tile perecix-logo'),el=>el.variant)"
    ) == ["mark", "capture", "notes", "safe", "scripts", "home"]
    assert js(
        "Array.from(document.querySelectorAll('.tile perecix-logo')).every(el=>el.shadowRoot.querySelector('svg[data-sized] path.l'))"
    )
    assert js("document.querySelector('.tile.failed perecix-logo').status==='error'")
    assert page.locator(".tile.waiting").count() == 1
    assert page.locator(".tile.pending").count() == 1
    assert "Fixture failure" in page.inner_text(".tile.failed")
    message = js(
        "log=>failureMessage({log})",
        'Get "https://api.github.com/repos/example/app/commits/main": net/http: TLS handshake timeout',
    )
    assert "TLS" in message and "https" not in message
    assert "GitHub API" in js("networkText({state:'running',network_wait:2})")
    assert "GitHub API" in js(
        "failureMessage({state:'failed',uncertain:true,intent:'v1'})"
    )
    assert "Mac" in js("locationName({where:'mac',api_error:true})")
    assert js("locationName({where:'github',uncertain:true,intent:'v1'})") in (
        "Controller",
        "Vezérlő",
    )
    data["errors"] = {"repo": "https://api.github.com/long/path"}
    send()
    assert "GitHub API" in page.inner_text("#error summary")
    assert "https" not in page.inner_text("#error summary")
    data["errors"] = {}
    send()
    assert all(x in page.inner_text(".tile.running") for x in ("Windows", "Mac"))
    js("window.cards=[...document.querySelectorAll('.tile')]")
    clock = page.inner_text(".tile.running [data-clock]")
    page.wait_for_timeout(225)
    send()
    assert page.inner_text(".tile.running [data-clock]") != clock
    assert js("cards.every((x,i)=>x===document.querySelectorAll('.tile')[i])")
    assert not page.locator("#canvas:visible,#matches:visible").count()
    # A missing host and a late heartbeat must not move any tiles.
    before = js("cards.map(el=>el.offsetTop)")
    data["workers"]["github"] = {"online": True, "busy": False}
    data["workers"]["mac"]["online"] = False
    send()
    assert "Offline" in page.inner_text('[data-worker="mac"]')
    assert js("document.querySelector('.tile.running perecix-logo').status==='offline'")
    data["workers"]["mac"]["online"] = True
    safe = new_run(data["products"]["perecix-safe"], {"dry": True})
    data["runs"][safe["id"]] = safe
    send()
    assert before == js("cards.map(el=>el.offsetTop)")
    assert page.locator('[data-app="perecix-safe"] .detail small').count() == 4
    for width in (1280, 390, 320):
        page.set_viewport_size({"width": width, "height": 850})
        for theme in ("light", "dark"):
            js("theme=>document.body.classList.toggle('dark',theme==='dark')", theme)
            send()
            assert js("document.documentElement.scrollWidth<=innerWidth")
            assert js("new Set(cards.map(el=>el.offsetHeight)).size===1")
            assert js("cards.every(x=>x.scrollWidth<=x.clientWidth)")
            assert js(
                "cards.every(x=>x.querySelector('.detail').getBoundingClientRect().bottom<=x.querySelector('.meta').getBoundingClientRect().top)"
            )
            assert (
                js("document.querySelector('.brand path').getAttribute('d')")
                == DEPLOY_LINE
            )
    previous = js("document.documentElement.lang")
    page.click("#lang")
    page.wait_for_function("old=>document.documentElement.lang!==old", arg=previous)
    send()
    assert js("document.documentElement.scrollWidth<=innerWidth")
    page.set_viewport_size({"width": 1280, "height": 860})
    page.click('[data-app="perecix-capture"]')
    assert page.locator("#canvas").is_visible()
    assert page.locator("#tabs button").count() == 5
    assert len(page.inner_text("#revision").splitlines()) == 3
    assert js(
        "getComputedStyle(document.querySelector('#revision')).whiteSpace==='pre-line'"
    )
    for i, slug in enumerate(["timeline", "logs", "history", "settings"], 1):
        page.click(f'[data-tab="{i}"]')
        path = "/apps/perecix-capture/" + slug
        assert ui_path(path) and page.url.endswith(path)
        page.goto("http://localhost" + path)
        send()
        assert page.locator(f'[data-tab="{i}"].on').count() == 1
    page.go_back()
    send()
    page.click('[data-tab="3"]')
    page.locator("#view [data-run]").first.click()
    page.click('[data-tab="2"]')
    url = page.url
    assert "/runs/" in url and url.endswith("/logs")
    page.go_back()
    assert page.locator("#canvas").is_visible()
    page.go_forward()
    assert page.url == url
    page.reload()
    send()
    assert page.locator("#search").is_visible() and js("rid") in url
    # Detail base routes pick real runs. Failures expose diagnostics and only a safe continuation.
    page.click("#back")
    page.click('[data-app="perecix-notes"]')
    assert page.locator("#node-mac.failed").is_visible()
    assert page.locator("#node-publish.not_run").is_visible()
    page.click("#node-mac")
    assert "Fixture failure" in page.inner_text("#detail")
    page.keyboard.press("Escape")
    failed = next(x for x in data["runs"].values() if x["repo"] == "perecix-notes")
    for item in failed["steps"].values():
        item.update(state="success", start=failed["start"], end=failed["start"] + 1)
    failed["steps"]["publish"].update(state="failed", log="API timeout")
    data["publication_blocks"] = {failed["id"]: "signing"}
    send()
    assert not page.locator("#action [data-retry]").count()
    assert any(x in page.inner_text("#action") for x in ("aláírás", "Signing"))
    data["publication_blocks"][failed["id"]] = ""
    send()
    assert page.locator("#action [data-retry]").is_visible()
    page.on("dialog", lambda d: d.accept()) if "--dashboard" in sys.argv else None
    page.click("#action [data-retry]")
    assert js("sent.step_id") == "publish" and js("sent.run_id") == failed["id"]
    failed.update(state="success")
    failed["steps"]["publish"].update(state="success")
    send()
    assert page.locator(".node.success").count() == len(failed["steps"]) + 1
    assert page.locator("#node-publish small").inner_text() == "00:01.0"
    assert not errors, errors
    for invalid in [
        "/api/foo",
        "/events",
        "/apps/perecix-app/runs/../logs",
    ]:
        assert not ui_path(invalid)
    browser.close()
    print("UI checks passed")
