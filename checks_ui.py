"""Offline browser regression check. All network traffic is intercepted."""

import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from deploy.engine import new_run
from deploy.profiles import PRODUCTS

repo = "perecix-capture"
p = dict(repo=repo, version="1.5.2", latest="v1.5.1", pending=True, sha="a" * 40)
r = new_run(p, {})
r.update(state="success", end=r["start"])
data = dict(
    profiles=PRODUCTS,
    products={repo: p},
    runs={r["id"]: r},
    config={},
    workers={},
    errors={},
)
html = Path("deploy/ui.html").read_text(encoding="utf-8")
with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="msedge")
    page = browser.new_page(viewport={"width": 920, "height": 850})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
    page.add_init_script("""window.EventSource=class{constructor(){window.streamMock=this}}
    window.fetch=async (url,args)=>{window.sent=JSON.parse(args.body);return {json:async()=>({result:{run_id:'demo'}})}}
    """)
    page.goto("http://localhost/")
    js = page.evaluate

    def send():
        data["server_time"] = time.time()
        js("d=>window.streamMock.onmessage({data:JSON.stringify(d)})", data)
        assert not errors, errors

    send()
    assert "1.5.1 → 1.5.2" in page.inner_text("#target") and js("rid===''")
    baseline = page.locator("#hostsTitle").bounding_box()["y"]
    assert page.inner_text("#notice") == "Kiadásra vár"
    page.set_default_timeout(3000)
    assert not page.locator(".node").count()
    page.click("#plan")
    assert page.locator("#canvas").is_visible()
    page.click("#closeRun")
    page.on("dialog", lambda d: d.accept())
    page.click("#start")
    assert js(
        "sent.configuration.mode==='release' && sent.commit_sha===prod().sha && sent.configuration.version===prod().version"
    )
    live = new_run(p, {"dry": False})
    live.update(id="demo", branch="main")
    data["runs"]["demo"] = live
    s = live["steps"]["windows"]
    s.update(state="running", start=time.time(), log="line\n" * 150)
    send()
    assert page.locator("#banner.running").count() == 1
    assert not page.locator("#action button,#trials,#test,#local").count()
    assert "Windows" in page.inner_text("#revision")
    clock = page.inner_text("#action strong")
    assert page.locator("#hostsTitle").bounding_box()["y"] == baseline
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
        """refs[0]===document.querySelector('.selected')&&refs[1]===document.querySelector('.links path')&&refs[2]===document.querySelector('pre')&&refs[3]===document.activeElement&&initial[0]>0&&initial[0]===$('canvas').scrollLeft&&initial[1]===refs[2].scrollTop&&initial[2]===zoom&&rid==='demo'"""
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
    assert page.locator("#hostsTitle").bounding_box()["y"] == baseline
    page.click("[data-error]")
    assert page.locator("#modal").is_visible()
    page.keyboard.press("Escape")
    page.click("[data-retry]")
    assert js("sent.run_id==='demo' && sent.step_id==='windows'")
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
    assert not page.locator(".node").count()
    assert "1.5.2" in page.inner_text("#context")
    page.click("#trials")
    assert page.locator("#test").is_visible() and page.locator("#local").is_visible()
    page.keyboard.press("Escape")
    page.click('[data-tab="3"]')
    assert (
        page.locator("#view th").count()
        == page.locator("#view tr").last.locator("td").count()
    )
    page.click('#view [data-run="demo"]')
    assert page.locator("#canvas").is_visible()
    page.click('[data-tab="1"]')
    assert page.locator("#view th").count() == 5
    page.click('[data-tab="2"]')
    assert "more" in page.inner_text("#matches")
    page.click("#closeRun")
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
        y = page.locator("#hostsTitle").bounding_box()["y"]
        trial.update(state="running")
        trial.pop("end", None)
        send()
        assert page.locator("#hostsTitle").bounding_box()["y"] == y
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
    for name, spec in PRODUCTS.items():
        data["products"][name] = {**p, "repo": name}
        send()
        page.select_option("#repo", name)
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
                "—" in page.locator("#view tr").filter(has_text="Chrome").inner_text()
            )
        assert not errors, errors
    browser.close()
    print("UI checks passed")
