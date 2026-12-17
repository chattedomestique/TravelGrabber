#!/usr/bin/env python3
"""Browser tests for the TravelGrabber PWA, driven against the mock webhook.

Starts test/mock-webhook.py, drives the real UI in a headless browser, and asserts
the behaviours that are easy to regress and invisible to a syntax check:

  - results render, third-party text is ESCAPED not executed
  - nothing is checked (/probe) until it is picked; a bot check means "couldn't check",
    never "unavailable", and the pause is shown
  - what happened to each link: waiting, downloading, saved, on hold, failed, retry
  - nothing is called downloaded while it is only queued
  - an older server (no /status) gets no downloads panel and no errors
  - first-run setup, wrong URL / token, share links, offline, polling only while visible
  - touch targets, contrast in light and dark, narrow screens, keyboard tabs
  - the service worker serves the app offline and caches nothing but the app
  - the original paste flow still works (it must never regress)

    pip install playwright && python -m playwright install chromium
    python3 test/test_ui.py                    # ENGINE=webkit for the iPhone engine

Set CHROME to override the browser binary, PORT to move the mock (uses PORT and PORT+1).
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PORT = int(os.environ.get("PORT", "8899"))
BASE = f"http://127.0.0.1:{PORT}"
ENGINE = os.environ.get("ENGINE", "chromium")
CHROME = os.environ.get("CHROME", "/opt/pw-browsers/chromium-1194/chrome-linux/chrome")
SHOTS = os.environ.get("SHOTS", "")          # optional folder for extra screenshots

OLD = ["search", "probe", "diag", "multi-add"]
YT = "https://www.youtube.com/watch?v="

fails, notes = [], []


def check(name, cond, extra=""):
    (notes if cond else fails).append(f"{'PASS' if cond else 'FAIL'}  {name} {'' if cond else extra}".rstrip())


def wait_up(url, tries=40):
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=1)
            return True
        except Exception:
            time.sleep(0.25)
    return False


def start_mock(port):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "mock-webhook.py"), str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    if not wait_up(f"http://127.0.0.1:{port}/health"):
        proc.terminate()
        raise RuntimeError("mock webhook did not start")
    return proc


def dead_port():
    """A loopback port with nothing listening on it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def mock(**patch):
    req = urllib.request.Request(BASE + "/__mock", data=json.dumps(patch).encode(),
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=5).read()


def calls(path):
    with urllib.request.urlopen(BASE + "/__mock", timeout=5) as r:
        return [c for c in json.load(r)["log"] if c["path"] == path]


def job(jid, state, url=None, source="youtube", code=None, message=None, title=None, files=None, age=60):
    now = int(time.time())
    return {"id": jid, "url": url or YT + jid, "source": source, "title": title, "state": state,
            "code": code, "message": message, "added_at": now - age, "updated_at": now - age,
            "attempts": 1, "files": files or []}


def pause(minutes=42):
    now = int(time.time())
    return {"code": "bot_check", "source": "youtube", "since": now - 60, "next_try_at": now + minutes * 60,
            "message": "YouTube asked for a sign-in to prove this isn't a bot."}


def track(rid, url, title, source="youtube", **extra):
    row = {"id": rid, "source": source, "url": url, "title": title, "artist": "A", "duration": 100,
           "thumbnail": "", "upload_date": None, "available": True, "reasons": [],
           "quality": {"state": "unprobed", "abr": None, "acodec": None, "label": None}}
    row.update(extra)
    return row


class Page:
    """One fresh browser context + page, with JS errors collected."""

    def __init__(self, browser, name, configured=True, token="testtoken", scheme="light",
                 width=390, height=844, sw="block", base=BASE, path="/"):
        self.name = name
        self.ctx = browser.new_context(viewport={"width": width, "height": height}, color_scheme=scheme,
                                       service_workers=sw)
        if configured:
            self.ctx.add_init_script(
                f"if (!sessionStorage.getItem('seeded')) {{ localStorage.setItem('downie.api', {json.dumps(base)});"
                f" localStorage.setItem('downie.token', {json.dumps(token)}); sessionStorage.setItem('seeded', '1'); }}")
        self.pg = self.ctx.new_page()
        self.errors = []
        self.pg.on("pageerror", lambda e: self.errors.append(str(e)))
        # The browser logs every non-2xx response; several tests cause those on purpose.
        self.pg.on("console", lambda m: self.errors.append(m.text)
                   if (m.type == "error" and "favicon" not in str(m.location)
                       and not re.search(r"Failed to load resource|access control checks|ERR_|Could not connect", m.text))
                   else None)
        self.pg.goto(base + path, wait_until="load")

    def text(self, sel):
        return self.pg.inner_text(sel)

    def until(self, js, timeout=10000):
        try:
            self.pg.wait_for_function(js, timeout=timeout)
            return True
        except Exception:
            return False

    def until_text(self, sel, pattern, timeout=10000):
        return self.until(f"() => /{pattern}/i.test(document.querySelector({json.dumps(sel)}).innerText)", timeout)

    def shot(self, name, full=True):
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True)
            self.pg.screenshot(path=os.path.join(SHOTS, f"{name}.png"), full_page=full)

    def search(self, q="boards of canada roygbiv"):
        self.pg.fill("#q", q)
        self.pg.click("#searchBtn")
        self.pg.wait_for_selector(".row", timeout=15000)

    def done(self):
        check(f"[{self.name}] no JS errors", not self.errors, "; ".join(self.errors[:3]))
        self.ctx.close()


def box(pg, sel):
    return pg.evaluate("(s) => { const r = document.querySelector(s).getBoundingClientRect();"
                       " return [Math.round(r.width), Math.round(r.height)]; }", sel)


def contrast(pg, sel):
    return pg.evaluate("""(sel) => {
      const rgb = (c) => c.match(/[\\d.]+/g).map(Number);
      const lum = (c) => { const [r,g,b] = rgb(c).map(v => { v /= 255;
          return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
        return 0.2126*r + 0.7152*g + 0.0722*b; };
      let n = document.querySelector(sel); const fg = getComputedStyle(n).color; let bg = '';
      for (; n; n = n.parentElement) { const c = getComputedStyle(n).backgroundColor; const p = rgb(c);
        if (p.length === 3 || p[3] === 1) { bg = c; break; } }
      const [a, b] = [lum(fg), lum(bg)].sort((x, y) => y - x);
      return Math.round((a + 0.05) / (b + 0.05) * 100) / 100;
    }""", sel)


# ── scenarios ──────────────────────────────────────────────────────────────

def main_flow(browser):
    """The original end-to-end path: search, pick, listen, download, albums, artists, paste."""
    mock(reset=True)
    p = Page(browser, "main", width=430, height=900)
    pg = p.pg
    check("search tab is default", pg.is_visible("#viewSearch"))
    check("settings hidden when configured", not pg.is_visible("#settings"))
    pg.wait_for_selector("#tabJobs:not([hidden])", timeout=5000)

    p.search()
    check("renders all results", len(pg.query_selector_all(".row")) == 4)
    body = pg.evaluate("() => document.getElementById('results').textContent")
    check("xss payload rendered as literal text", "<script>alert(1)</script>" in body)
    check("no script node injected",
          pg.evaluate("() => document.querySelectorAll('#results script').length") == 0)
    check("preview row disabled", len(pg.query_selector_all(".row.gone")) == 1)
    check("preview checkbox not selectable",
          pg.evaluate("() => [...document.querySelectorAll('.row.gone input')].every(i => i.disabled)"))

    time.sleep(1.2)
    check("a search checks nothing on its own", len(calls("/probe")) == 0, str(calls("/probe")))
    check("unchecked rows offer CHECK", len(pg.query_selector_all(".badge.UNPROBED")) == 2)
    check("degraded source surfaced", "bandcamp had a problem" in p.text("#srcStatus").lower(), p.text("#srcStatus"))
    check("hidden-by-filter banner", pg.is_visible("#banner") and "9" in p.text("#banner"))

    check("selection bar hidden initially", not pg.is_visible("#selbar"))
    pg.click(".row:first-child input[type=checkbox]")
    pg.wait_for_selector("#selbar:not([hidden])", timeout=5000)
    check("selection bar shows count", "1 selected" in p.text("#selInfo"))
    check("picking checks the pick", p.until_text("#results", "2002-01-22"), p.text("#results")[:200])
    check("the release date stays on one line", pg.evaluate(
        "() => { const d = document.querySelector('.row:first-child .sub .nw');"
        " return !!d && d.textContent === '2002-01-22' && d.getClientRects().length === 1; }"))
    probes = calls("/probe")
    check("exactly the picked link was checked",
          len(probes) == 1 and probes[0]["body"]["urls"] == [YT + "a1"], str(probes))
    check("quality badge filled in", pg.evaluate(
        "() => document.querySelector('.row:first-child .badge').classList.contains('GOOD')"))
    pg.click("#dlBtn")
    check("download queued", p.until_text("#srcStatus", "Queued"), p.text("#srcStatus"))
    check("queued is not called downloaded", "not downloaded yet" in p.text("#srcStatus").lower())
    check("toast confirms where the thumb is", pg.is_visible("#toast") and "Queued" in p.text("#toast"))
    p.shot("results-after-send", full=False)
    pg.click("#toast button")
    check("toast View opens Downloads", pg.is_visible("#viewJobs"))
    pg.click("#tabSearch")

    # ── audition player ───────────────────────────────────────────────────
    check("player hidden before use", not pg.is_visible("#player"))
    # YouTube rows get no preview button (its media fetch is what fails most); SoundCloud/Bandcamp keep theirs.
    check("previewable track rows have a play button",
          pg.evaluate("() => document.querySelectorAll('[data-play]').length") == 2)
    check("YouTube rows have no play button", pg.evaluate(
        "() => [...document.querySelectorAll('.row[data-url]')].filter(r => r.dataset.url.includes('youtube.com'))"
        ".length > 0 && [...document.querySelectorAll('.row[data-url]')]"
        ".filter(r => r.dataset.url.includes('youtube.com')).every(r => !r.querySelector('[data-play]'))"))
    check("YouTube rows can still be picked for download", pg.evaluate(
        "() => [...document.querySelectorAll('.row[data-url]')].filter(r => r.dataset.url.includes('youtube.com'))"
        ".every(r => r.querySelector('input[type=checkbox]:not(:disabled)'))"))
    check("unavailable row has no play button", pg.evaluate(
        "() => document.querySelectorAll('.row.gone [data-play]').length") == 0)
    pg.click("[data-play]")
    pg.wait_for_selector("#player:not([hidden])", timeout=10000)
    check("player bar appears", pg.is_visible("#player"))
    check("audio actually plays", p.until(
        "() => { const a = document.querySelector('audio'); return a && a.currentTime > 0.15; }", 15000))
    check("player shows the track title", "Roygbiv" in p.text("#pTitle"), p.text("#pTitle"))
    pg.click("#playPause")
    check("pause works", pg.evaluate("() => document.querySelector('audio').paused"))
    pg.click(".row:first-child input[type=checkbox]")
    pg.wait_for_selector("#selbar:not([hidden])")
    time.sleep(0.4)
    pg.evaluate("() => window.scrollTo(0, 1e6)")
    time.sleep(0.3)
    gap = pg.evaluate("""() => { const rows = document.querySelectorAll('.row');
        return document.getElementById('bars').getBoundingClientRect().top
             - rows[rows.length - 1].getBoundingClientRect().bottom; }""")
    check("last result not trapped behind the bars", gap >= 0, f"overlap {gap}px")
    check("player sits above the selection bar, no overlap", pg.evaluate("""() =>
        document.getElementById('player').getBoundingClientRect().bottom <=
        document.getElementById('selbar').getBoundingClientRect().top + 0.5"""))
    p.shot("player-and-selection", full=False)
    pg.click("#pClose")
    check("close hides the player", not pg.is_visible("#player"))
    check("player padding released", not pg.evaluate("() => document.body.classList.contains('has-player')"))
    pg.click("#clearSel")

    # ── album search (only because this server says it can) ───────────────
    pg.click('.chip[data-type="album"]')
    check("album rows tagged", p.until(
        "() => [...document.querySelectorAll('.kind')].filter(k => k.textContent.trim()==='album').length === 2"))
    check("album shows track count", "23 tracks" in p.text("#results"))
    check("albums/artists have no play button",
          pg.evaluate("() => document.querySelectorAll('[data-play]').length") == 0)
    check("albums are selectable (yt-dlp expands the URL)", pg.evaluate(
        "() => [...document.querySelectorAll('.row input[type=checkbox]')].some(i => !i.disabled)"))
    before = len(calls("/probe"))
    pg.click(".row:first-child input[type=checkbox]")
    time.sleep(1)
    check("picking an album does not open the whole playlist", len(calls("/probe")) == before)
    check("unsupported source surfaced", "unsupported" in p.text("#srcStatus").lower(), p.text("#srcStatus"))
    check("audio-first disabled for albums", pg.evaluate("() => document.getElementById('strictChip').disabled"))
    check("no audio-first banner on album search", not pg.is_visible("#banner"))

    # ── artist search, then drill into their releases ─────────────────────
    pg.click('.chip[data-type="artist"]')
    pg.wait_for_selector(".row.artist", timeout=15000)
    check("artist row rendered", len(pg.query_selector_all(".row.artist")) == 1)
    check("a new search clears the old selection", not pg.is_visible("#selbar"))
    check("artist row is not downloadable", pg.evaluate(
        "() => document.querySelectorAll('.row.artist input[type=checkbox]').length === 0"))
    pg.focus(".row.artist .artistbtn")
    pg.keyboard.press("Enter")
    check("artist can be opened from the keyboard", p.until(
        "() => [...document.querySelectorAll('.kind')].some(k => k.textContent.trim() === 'album')"))
    check("tapping an artist drills into albums",
          pg.evaluate("() => document.querySelector('.chip[data-type=album]').getAttribute('aria-pressed')") == "true")
    check("query box updated to the artist", "Boards of Canada" in pg.input_value("#q"))
    pg.click('.chip[data-type="any"]')
    pg.wait_for_selector(".row", timeout=15000)

    pg.click("#tabPaste")
    check("paste view shows", pg.is_visible("#viewPaste"))
    pg.fill("#url", "https://www.youtube.com/watch?v=aqz-KE-bpKQ")
    pg.click("#go")
    check("paste flow still queues", p.until_text("#status", "Queued"), p.text("#status"))
    check("paste box cleared once sent", pg.input_value("#url") == "")

    pg.click("#tabSearch")
    pg.screenshot(path=os.path.join(HERE, "screenshot.png"), full_page=True)
    p.done()


def row_checks(browser):
    """A failed check is not the same as unavailable."""
    mock(reset=True)
    rows = [track("yt:1", YT + "one", "First song"), track("yt:2", YT + "two", "Second song"),
            track("sc:p", "https://soundcloud.com/x/preview-only", "Preview only song", "soundcloud")]
    mock(results=rows, probe="bot_check")
    p = Page(browser, "checks")
    pg = p.pg
    p.search()
    pg.click(".row:nth-child(1) input[type=checkbox]")
    check("bot check says it couldn't check", p.until_text("#results", "Couldn't check right now"))
    check("row is NOT marked unavailable", len(pg.query_selector_all(".row.gone")) == 0
          and "UNAVAILABLE" not in p.text("#results"))
    check("row stays ticked and selectable",
          pg.is_checked(".row:nth-child(1) input") and pg.is_enabled(".row:nth-child(1) input"))
    check("pause from /probe is shown", pg.is_visible("#pauseNote") and "on hold" in p.text("#pauseNote"))
    check("pause says when it tries again", re.search(r"Tries again around .*\(in ", p.text("#pauseNote")),
          p.text("#pauseNote"))
    p.shot("bot-check", full=False)
    pg.click("#dlBtn")
    check("a blocked check can still be queued", p.until_text("#srcStatus", "Queued"))
    check("the link was sent", calls("/add")[-1]["body"] == {"urls": [YT + "one"]}, str(calls("/add")))

    mock(probe="ok", pause=None)
    pg.click(".row:nth-child(1) .badge.UNCHECKED")
    check("check again resolves it", p.until(
        "() => document.querySelector('.row:nth-child(1) .badge').classList.contains('GOOD')"))
    check("pause: null in a response clears the notice", not pg.is_visible("#pauseNote"))

    before = len(calls("/probe"))
    pg.click(".row:nth-child(2) input[type=checkbox]")
    pg.click(".row:nth-child(3) input[type=checkbox]")
    check("preview-only pick is unticked and disabled", p.until(
        "() => { const i = document.querySelector('.row:nth-child(3) input'); return i.disabled && !i.checked; }"))
    check("…and says why", "30-second preview" in p.text(".row:nth-child(3)"))
    check("two quick picks make one request", len(calls("/probe")) == before + 1, str(len(calls("/probe")) - before))

    mock(probe="timeout")
    p.search()
    pg.click(".row:nth-child(2) .sub")
    check("tapping the row ticks it", pg.is_checked(".row:nth-child(2) input"))
    check("a timed-out check keeps the row selectable", p.until_text("#results", "Couldn't check")
          and len(pg.query_selector_all(".row.gone")) == 0)

    # download tapped before the debounce fires: the check still runs first
    mock(probe="ok")
    p.search()
    pg.click(".row:nth-child(3) input[type=checkbox]")
    sent = len(calls("/add"))
    pg.click("#dlBtn")
    time.sleep(1.5)
    check("check finishes before queuing; a preview isn't sent", len(calls("/add")) == sent)

    # classified failures: only unavailable and unsupported mean it can't be had
    mock(probe="ok", results=[track("m1", YT + "private-video", "Private one"),
                              track("m2", YT + "bad-link", "Unsupported one"),
                              track("m3", YT + "net-down", "Network one"),
                              track("m4", YT + "odd-fail", "Odd one")])
    p.search()
    for n in range(1, 5):
        pg.click(f".row:nth-child({n}) input[type=checkbox]")
    check("every pick got an answer", p.until(
        "() => document.querySelectorAll('.row .note').length === 4"), p.text("#results"))
    state = pg.evaluate("() => [...document.querySelectorAll('.row')].map(r => { const i = r.querySelector('input');"
                        " return [r.classList.contains('gone'), i.disabled, i.checked]; })")
    check("unavailable and unsupported can't be picked", state[:2] == [[True, True, False]] * 2, str(state))
    check("network and other stay ticked and selectable", state[2:] == [[False, False, True]] * 2, str(state))
    check("…with the Mac's words on the refused ones",
          "Can't be downloaded. This one is private." in p.text(".row:nth-child(1)")
          and "Can't be downloaded. That link isn't something" in p.text(".row:nth-child(2)"),
          p.text("#results"))
    check("…and 'couldn't check' on the others",
          all("Couldn't check right now" in p.text(f".row:nth-child({n})") for n in (3, 4)))
    pg.click("#dlBtn")
    check("only the selectable ones are sent", p.until_text("#srcStatus", "Queued")
          and calls("/add")[-1]["body"] == {"urls": [YT + "net-down", YT + "odd-fail"]},
          str(calls("/add")[-1:]))

    mock(results=[])
    p.pg.fill("#q", "zzz")
    p.pg.click("#searchBtn")
    p.until_text("#results", "No results")
    check("a real empty search says so", "No results" in p.text("#results"))

    mock(results=rows, probe="ok", sources={"youtube": {"status": "degraded", "count": 0,
         "error": "ERROR: [youtube] Sign in to confirm you're not a bot"}})
    mock(results=[])
    p.pg.fill("#q", "nothing")
    p.pg.click("#searchBtn")
    check("all sources failing isn't reported as 'no results'", p.until_text("#results", "didn't answer"))
    check("raw yt-dlp text not shown", "ERROR:" not in p.text("#srcStatus")
          and "YouTube is blocking the Mac for now" in p.text("#srcStatus"), p.text("#srcStatus"))
    p.done()

    # an older server passes the raw bot-check message through
    mock(reset=True)
    mock(features=OLD, results=rows, probe="bot_check")
    p = Page(browser, "checks-old")
    p.search()
    p.pg.click(".row:nth-child(1) input[type=checkbox]")
    check("old server's bot check is 'couldn't check' too", p.until_text("#results", "Couldn't check right now")
          and len(p.pg.query_selector_all(".row.gone")) == 0)
    reasons = p.pg.evaluate("""() => [
        goneReason({state:'error', error:'ERROR: [youtube] x: Sign in to confirm your age', available:false}),
        goneReason({state:'error', error:'ERROR: [youtube] x: Private video. Sign in if you have access', available:false}),
        goneReason({state:'error', error:'purchase_required', available:false}),
        goneReason({state:'error', error:'ERROR: HTTP Error 429: Too Many Requests', available:false}),
        goneReason({state:'error', error:'bot_check', code:'bot_check', available:false}),
        goneReason({state:'error', error:'ERROR: something odd', available:false})]""")
    check("permanent refusals are unavailable, temporary ones are not",
          all(reasons[:3]) and reasons[3:] == ["", "", ""], str(reasons))
    p.done()


def downloads_panel(browser):
    mock(reset=True)
    jobs = [
        job("q1", "queued", age=10),
        job("d1", "downloading", url="https://soundcloud.com/x/olson", source="soundcloud", title="Olson", age=20),
        job("w1", "waiting", code="bot_check", message="YouTube asked for a sign-in to prove this isn't a bot.",
            title="Dayvan Cowboy", age=30),
        job("s1", "done", url="https://a.bandcamp.com/track/r", source="bandcamp", title="Roygbiv",
            message="Added to your music.", files=["Roygbiv.mp3"], age=40),
        job("a1", "done", code="already_have", title="Aquarius", age=50),
        job("f1", "failed", code="unavailable", message="That video isn't available.", title="Gone", age=60),
        job("f2", "failed", code="network", title=None, age=70),
    ]
    mock(jobs=jobs, pause=pause())
    p = Page(browser, "downloads")
    pg = p.pg
    pg.wait_for_selector("#tabJobs:not([hidden])", timeout=5000)
    check("badge counts new failures", p.until("() => document.getElementById('jobsCount').textContent === '2'"))
    check("pause shown on every tab", pg.is_visible("#pauseNote"))
    pg.click("#tabJobs")
    check("every job listed", p.until("() => document.querySelectorAll('#jobs .job').length === 7"))

    def card(i):
        return pg.inner_text(f"#jobs .job:nth-child({i})")

    check("queued under a pause reads on hold", "On hold" in card(1) and "not downloaded yet" in card(1), card(1))
    check("downloading", "Downloading" in card(2) and "Not finished" in card(2), card(2))
    check("waiting reads on hold with a time", "On hold" in card(3) and "Tries again around" in card(3), card(3))
    check("done reads saved", "Saved" in card(4) and "Added to your music" in card(4), card(4))
    check("already have it", "Already have it" in card(5), card(5))
    check("retry all counts only what can be retried",
          p.text("#retryAll").strip() == "Retry 1 of 2 failed", p.text("#retryAll"))
    check("failed shows a plain reason", "Failed" in card(6) and "isn't available" in card(6), card(6))
    check("failed without a message gets one from its code", "network problem" in card(7), card(7))
    check("untitled job shows its link", "youtube.com/watch f2" in card(7), card(7))
    check("only done items claim to be saved",
          pg.evaluate("() => [...document.querySelectorAll('#jobs .job:not(.tone-ok) .jstate')]"
                      ".every(e => !/saved|downloaded$/i.test(e.textContent))"))
    buttons = pg.evaluate("() => [...document.querySelectorAll('#jobs .job')]"
                          ".map(j => j.querySelector('[data-retry]')?.textContent || '')")
    check("retry only where the contract allows",
          buttons == ["", "", "Try now", "", "", "Retry", "Retry"], str(buttons))
    p.shot("downloads-with-pause")

    pg.click('[data-retry="f1"]')
    check("retry posts the id", p.until_text("#toast", "Asked the Mac to try it")
          and calls("/retry")[-1]["body"] == {"id": "f1"}, str(calls("/retry")))
    check("retried item no longer says failed",
          p.until("() => !document.querySelector('#jobs .job:nth-child(6)').innerText.includes('Failed')"))

    mock(retry_after=240)
    pg.click('[data-retry="w1"]')
    check("429 says how long to wait", p.until_text("#toast", "try again in 4 min"), p.text("#toast"))
    check("…and holds the YouTube buttons",
          p.until("() => { const b = document.querySelector('[data-retry=\"w1\"]');"
                  " return b.disabled && /Wait 4 min/.test(b.textContent); }"))
    pg.evaluate("() => { J.blocked = {}; renderJobs(); }")

    mock(retry_after=None, pause=None,
         jobs=[job("f1", "failed", title="One"), job("f2", "failed", title="Two"), job("f3", "failed", title="Three")])
    pg.click("#refreshJobs")
    check("retry all offered", p.until_text("#viewJobs", "Retry all failed \\(3\\)"))
    n = len(calls("/retry"))
    pg.click("#retryAll")
    time.sleep(0.4)
    check("first tap only asks", len(calls("/retry")) == n and "Tap again" in p.text("#retryAll"))
    mock(jobs=[job("f1", "done", title="One"), job("f2", "failed", title="Two")])
    pg.click("#retryAll")
    check("second tap retries all", p.until_text("#toast", "Back in line")
          and calls("/retry")[-1]["body"] == {"all_failed": True}, str(calls("/retry")[n:]))

    # buttons that went stale between polls
    mock(jobs=[job("f9", "failed", title="Stale")])
    pg.click("#refreshJobs")
    pg.wait_for_selector('[data-retry="f9"]')
    mock(jobs=[job("f9", "done", title="Stale")])
    pg.click('[data-retry="f9"]')
    check("409 explained", p.until_text("#toast", "can't be retried"), p.text("#toast"))
    mock(jobs=[job("f8", "failed", title="Vanishing")])
    pg.click("#refreshJobs")
    pg.wait_for_selector('[data-retry="f8"]')
    mock(jobs=[])
    pg.click('[data-retry="f8"]')
    check("404 explained", p.until_text("#toast", "no longer has"), p.text("#toast"))
    check("empty state", p.until_text("#jobsMsg", "Nothing sent yet"))

    mock(jobs=[job("d2", "downloading", title="Stuck")], worker={"alive": False, "seen_at": int(time.time()) - 600})
    pg.click("#refreshJobs")
    check("dead downloader is announced", p.until("() => !document.getElementById('workerNote').hidden"))
    check("its job isn't shown as downloading", p.until_text("#jobs", "Stalled"), p.text("#jobs"))
    p.shot("downloads-worker-down")

    waits = pg.evaluate("""() => { S.pause = null; return [
        jobView({state:'waiting', message:"Couldn't reach the site. Will try again shortly.", source:'bandcamp'}),
        jobView({state:'waiting', message:"SoundCloud is limiting requests. Waiting to try again.", source:'soundcloud'})]
        .map(v => v.when); }""")
    check("a held job without a pause says it retries, once", waits == ["", "It will try again by itself."], str(waits))

    mock(status_code=500)
    pg.click("#refreshJobs")
    check("a failing /status keeps the last answer and says so",
          p.until_text("#jobsMsg", "Showing what it said at") and "Stuck" in p.text("#jobs"), p.text("#jobsMsg"))
    p.done()

    mock(reset=True)
    p = Page(browser, "downloads-badtoken", token="wrong")
    p.pg.wait_for_selector("#tabJobs:not([hidden])", timeout=5000)
    p.pg.click("#tabJobs")
    check("bad token explained in the panel", p.until_text("#jobsMsg", "didn't accept the token"))
    time.sleep(1)                                   # let the request from opening the tab finish
    n = len(calls("/status"))
    time.sleep(6.5)
    check("no hammering with a bad token", len(calls("/status")) == n, str(len(calls("/status")) - n))
    p.done()


def retry_rules(browser):
    """What "Retry all" promises, and a 429 that belongs to one source only."""
    mock(reset=True)
    sc = "https://soundcloud.com/x/"
    jobs = [
        job("yw", "waiting", code="bot_check", title="YT held", age=10),
        dict(job("sw", "waiting", url=sc + "sw", source="soundcloud", code="bot_check", title="SC held", age=20,
                 message="SoundCloud is limiting requests from this connection."),
             next_try_at=int(time.time()) + 1500),
        job("yf", "failed", code="network", title="YT failed", age=30),
        job("sf", "failed", url=sc + "sf", source="soundcloud", code="other", title="SC failed", age=40),
        job("un", "failed", code="unavailable", title="Gone", age=50),
        job("ns", "failed", code="unsupported", title="Odd link", age=60),
    ]
    mock(jobs=jobs)
    p = Page(browser, "retry-rules")
    pg = p.pg
    pg.wait_for_selector("#tabJobs:not([hidden])", timeout=5000)
    pg.click("#tabJobs")
    check("only retryable failures are counted", p.until_text("#retryAll", "Retry 2 of 4 failed"), p.text("#retryAll"))
    check("a held job shows its own next try, with no pause",
          re.search(r"Tries again around .*\(in 2[45] min\)", p.text("#jobs .job:nth-child(2)")),
          p.text("#jobs .job:nth-child(2)"))

    def buttons():
        return pg.evaluate("() => Object.fromEntries([...document.querySelectorAll('#jobs [data-retry]')]"
                           ".map(b => [b.dataset.retry, b.disabled]))")

    mock(retry_after=300, retry_source="soundcloud")
    pg.click('[data-retry="sf"]')
    check("a SoundCloud 429 says SoundCloud", p.until_text("#toast", "SoundCloud is still on hold.*5 min")
          and "YouTube" not in p.text("#toast"), p.text("#toast"))
    p.until("() => document.querySelector('[data-retry=\"sw\"]').disabled")
    check("…and holds only SoundCloud's buttons",
          buttons() == {"yw": False, "sw": True, "yf": False, "sf": True, "un": False, "ns": False}, str(buttons()))
    pg.click('[data-retry="yf"]')
    check("YouTube can still be retried", p.until_text("#toast", "Back in line"), p.text("#toast"))

    pg.evaluate("() => { J.blocked = {}; renderJobs(); }")
    mock(retry_after=None, jobs=jobs)
    pg.click("#refreshJobs")
    p.until_text("#retryAll", "Retry 2 of 4 failed")
    pg.click("#retryAll")
    check("the confirm step says the same number", p.until_text("#retryAll", "Tap again to retry 2"), p.text("#retryAll"))
    pg.click("#retryAll")
    check("the Mac's retried and skipped counts are reported",
          p.until_text("#toast", "2 back in line.*2 left as failed"), p.text("#toast"))
    check("nothing left worth retrying hides the button", p.until("() => document.getElementById('retryAll').hidden"))

    many = [job(f"m{i:02d}", "failed", code="network", title=f"Song {i}", age=i + 1) for i in range(30)]
    mock(jobs=many)
    pg.click("#refreshJobs")
    check("one call's worth is promised", p.until_text("#retryAll", "Retry 25 failed"), p.text("#retryAll"))
    pg.click("#retryAll")
    pg.click("#retryAll")
    check("…and the rest are reported", p.until_text("#toast", "25 back in line.*5 left as failed"), p.text("#toast"))

    # retry-all refused: when one source is involved, only that source is held
    only_sc = [job("a1", "failed", url=sc + "a1", source="soundcloud", code="network", age=10),
               job("a2", "failed", code="unavailable", age=20)]
    mock(jobs=only_sc, retry_after=300, retry_source="soundcloud")
    pg.click("#refreshJobs")
    p.until_text("#retryAll", "Retry 1 of 2 failed")
    pg.click("#retryAll")
    check("retry-all 429 names the one source", p.until_text("#toast", "SoundCloud is still on hold"), p.text("#toast"))
    p.until("() => document.querySelector('[data-retry=\"a1\"]').disabled")
    check("…without holding the YouTube button", buttons() == {"a1": True, "a2": False}, str(buttons()))
    p.done()


def paste_tracking(browser):
    mock(reset=True)
    p = Page(browser, "paste")
    pg = p.pg
    pg.wait_for_selector("#tabJobs:not([hidden])", timeout=5000)
    pg.click("#tabPaste")
    url = YT + "abc12345678"
    pg.fill("#url", "Look at this " + url + ".")
    pg.click("#go")
    check("sent link tracked under the button", p.until_text("#sentList", "Waiting"), p.text("#viewPaste"))
    check("single link uses the single form", calls("/add")[-1]["body"] == {"url": url}, str(calls("/add")))
    check("status says queued, not downloaded", p.until_text("#status", "Queued — not downloaded"))
    p.shot("paste-queued")
    jid = pg.evaluate("() => J.justSent[0].id")
    for state, extra, expect in (("downloading", {}, "Downloading now"),
                                 ("waiting", {"code": "bot_check"}, "On hold"),
                                 ("failed", {"code": "bot_check"}, "Failed"),
                                 ("done", {"files": ["A.mp3"], "title": "A"}, "Done")):
        mock(jobs=[dict(job(jid, state, url=url), **extra)])
        pg.click("#tabJobs")
        pg.click("#tabPaste")
        check(f"paste status follows: {state}", p.until_text("#status", expect), p.text("#status"))
    check("saved only once done", "Saved" in p.text("#sentList"))

    pg.fill("#url", "https://open.spotify.com/track/xyz")
    pg.click("#go")
    check("unsupported link explained, not 'Error: 200'",
          p.until_text("#status", "only YouTube, SoundCloud and Bandcamp") and "200" not in p.text("#status"),
          p.text("#status"))
    check("unsent link kept in the box", "spotify" in pg.input_value("#url"))

    pg.fill("#url", f"{YT}one\nhttps://open.spotify.com/track/xyz\n{YT}two")
    pg.click("#go")
    check("several links all go", p.until_text("#status", "Queued 2. 1 not queued"), p.text("#status"))
    check("only the refused one remains", pg.input_value("#url") == "https://open.spotify.com/track/xyz")

    n = len(calls("/add"))
    pg.fill("#url", "\n".join(f"{YT}n{i}" for i in range(30)))
    pg.click("#go")
    check("more than 25 are all sent", p.until_text("#status", "Queued 30|Queued — not"), p.text("#status"))
    sizes = [len(c["body"]["urls"]) for c in calls("/add")[n:]]
    check("…in chunks the server accepts", sizes == [25, 5], str(sizes))

    pg.fill("#url", "not a link")
    pg.click("#go")
    check("non-link rejected", "doesn't look like a link" in p.text("#status"))
    p.done()


def untrusted(browser):
    mock(reset=True)
    evil = '<img src=x onerror="window.__pwned=1">'
    mock(jobs=[dict(job("x1", "failed", url="javascript:window.__pwned=2", title=evil, message=evil + "<script>1</script>"),
                    source='"><img src=x>', added_at=evil)],
         pause=dict(pause(), message=evil),
         sources={"youtube": {"status": "ok", "count": evil, "hidden_by_filter": evil},
                  "<img src=x onerror=window.__pwned=3>": {"status": "degraded", "error": evil}},
         results=[track("a\"><img src=x onerror=window.__pwned=4>", "javascript:window.__pwned=5", evil,
                        source=evil, thumbnail="javascript:window.__pwned=6", artist=evil,
                        duration=evil, track_count=evil, upload_date=evil)])
    p = Page(browser, "untrusted")
    pg = p.pg
    pg.wait_for_selector("#tabJobs:not([hidden])", timeout=5000)
    p.search()
    pg.click("#tabJobs")
    p.until("() => document.querySelectorAll('#jobs .job').length === 1")
    time.sleep(0.5)
    check("nothing from the server executes", pg.evaluate("() => window.__pwned === undefined"))
    check("no injected elements", pg.evaluate(
        "() => document.querySelectorAll('img[src=x], #viewJobs img, .notice img, #viewSearch script').length") == 0)
    check("server text shown literally", evil in pg.evaluate("() => document.getElementById('jobs').textContent"))
    check("no javascript: links or images", pg.evaluate(
        "() => document.querySelectorAll('[href^=\"javascript\"], [src^=\"javascript\"]').length") == 0)
    p.done()


def old_server(browser):
    mock(reset=True)
    mock(features=OLD)
    p = Page(browser, "old-server")
    pg = p.pg
    time.sleep(0.8)
    check("no downloads tab", not pg.is_visible("#tabJobs"))
    check("no artist/album chips it can't honour", not pg.is_visible("#typeChips"))
    p.search()
    check("no preview buttons it can't honour", len(pg.query_selector_all("[data-play]")) == 0)
    pg.click("#tabPaste")
    pg.fill("#url", YT + "abc")
    pg.click("#go")
    check("still queues", p.until_text("#status", "Queued on sunhouse-mini — not downloaded yet"), p.text("#status"))
    check("no tracker without /status", pg.evaluate("() => document.getElementById('sentList').children.length") == 0)
    time.sleep(0.5)
    check("never asks for /status", len(calls("/status")) == 0, str(len(calls("/status"))))
    pg.evaluate("() => localStorage.setItem('tg.type', 'album')")
    pg.reload()
    p.search()
    check("a saved Album choice is ignored where it can't work",
          pg.is_visible("#banner") and "type=any" in calls("/search")[-1]["query"], str(calls("/search")[-1:]))
    p.done()

    # the Mac couldn't be asked when the app opened, but is reachable by the time of sending
    mock(reset=True)
    p = Page(browser, "late-health", path="/index.html")
    p.pg.wait_for_selector("#tabJobs:not([hidden])", timeout=5000)
    p.pg.evaluate("() => { localStorage.removeItem('tg.server'); S.features = new Set(); applyCapabilities(); }")
    p.pg.click("#tabPaste")
    p.pg.fill("#url", YT + "late")
    p.pg.click("#go")
    check("features are re-read after a send, and the link is followed",
          p.until_text("#sentList", "Waiting") and p.pg.is_visible("#tabJobs"), p.text("#viewPaste"))
    p.done()


def setup(browser):
    mock(reset=True)
    p = Page(browser, "first-run", configured=False)
    pg = p.pg
    check("first run opens settings", pg.is_visible("#settings"))
    check("settings sit above the search card",
          pg.evaluate("() => document.getElementById('settings').getBoundingClientRect().top <"
                      " document.getElementById('viewSearch').getBoundingClientRect().top"))
    p.shot("first-run", full=False)
    cases = {"Https://Downie.Sunhouse.Media/health/": "https://downie.sunhouse.media",
             "downie.sunhouse.media": "https://downie.sunhouse.media",
             " https://downie.sunhouse.media// ": "https://downie.sunhouse.media"}
    for raw, want in cases.items():
        got = pg.evaluate("(r) => normaliseApi(r).url", raw)
        check(f"address {raw!r} normalised", got == want, str(got))

    def save(url, token):
        pg.fill("#api", url)
        pg.fill("#token", token)
        pg.click("#save")

    save("http://example.com", "t")
    check("http:// refused with a reason", p.until_text("#settingsMsg", "must start with https"))
    save(BASE, "")
    check("missing token refused", p.until_text("#settingsMsg", "Paste the token"))
    save(BASE, "two words")
    check("mangled token refused", p.until_text("#settingsMsg", "spaces or odd characters"))
    save(f"http://127.0.0.1:{dead_port()}", "t")
    check("unreachable address explained", p.until_text("#settingsMsg", "Couldn't reach the Mac", 20000))
    save(BASE + "/test", "t")
    check("wrong server explained", p.until_text("#settingsMsg", "isn't the TravelGrabber"), p.text("#settingsMsg"))
    save(BASE, "wrong")
    check("bad token explained", p.until_text("#settingsMsg", "didn't accept that token"), p.text("#settingsMsg"))
    check("settings stay open on failure", pg.is_visible("#settings"))
    p.shot("setup-bad-token", full=False)
    pg.focus("#token")
    pg.fill("#token", "goodtoken")
    pg.keyboard.press("Enter")
    check("keyboard submit saves and closes", p.until("() => document.getElementById('settings').hidden"))
    check("success confirmed", "Connected" in p.text("#toast"))
    check("token kept only in this device's storage",
          "goodtoken" not in pg.url and pg.evaluate("() => localStorage.getItem('downie.token')") == "goodtoken")
    pg.click("#gear")
    check("gear reopens settings", pg.is_visible("#settings")
          and pg.get_attribute("#gear", "aria-expanded") == "true")
    p.done()

    mock(features=OLD)
    p = Page(browser, "first-run-old", configured=False)
    p.pg.fill("#api", BASE)
    p.pg.fill("#token", "wrong")
    p.pg.click("#save")
    check("bad token caught on an older server too", p.until_text("#settingsMsg", "didn't accept that token"))
    p.done()


def share_links(browser):
    mock(reset=True)
    url = "https://youtu.be/share123"
    p = Page(browser, "share", path="/?title=A+Song&text=Listen+to+this+https%3A%2F%2Fyoutu.be%2Fshare123")
    check("shared link sends itself", p.until_text("#sentList", "Waiting"), p.text("#viewPaste"))
    check("…the right one", calls("/add")[-1]["body"] == {"url": url}, str(calls("/add")))
    check("query removed so a reload doesn't resend", "?" not in p.pg.url, p.pg.url)
    p.done()

    mock(reset=True)
    p = Page(browser, "share-first-run", configured=False, path="/?url=https%3A%2F%2Fyoutu.be%2Fshare123")
    check("unconfigured share waits", p.until_text("#status", "Not sent yet") and not calls("/add"))
    p.pg.fill("#api", BASE)
    p.pg.fill("#token", "t")
    p.pg.click("#save")
    check("…and sends after setup", p.until_text("#sentList", "Waiting") and len(calls("/add")) == 1)
    p.done()


def polling(browser):
    mock(reset=True)
    mock(jobs=[job("m1", "downloading", title="Moving")])
    p = Page(browser, "polling")
    pg = p.pg
    pg.wait_for_selector("#tabJobs:not([hidden])", timeout=5000)
    time.sleep(1)
    n = len(calls("/status"))
    time.sleep(6)
    moving = len(calls("/status")) - n
    check("polls while something is moving", 1 <= moving <= 2, str(moving))
    pg.evaluate("""() => { window.__hidden = true;
        Object.defineProperty(document, 'hidden', { configurable: true, get: () => window.__hidden });
        document.dispatchEvent(new Event('visibilitychange')); }""")
    time.sleep(0.5)
    n = len(calls("/status"))
    time.sleep(7)
    check("silent while the page is hidden", len(calls("/status")) == n, str(len(calls("/status")) - n))
    pg.evaluate("() => { window.__hidden = false; document.dispatchEvent(new Event('visibilitychange')); }")
    time.sleep(1)
    check("asks again as soon as it's visible", len(calls("/status")) == n + 1, str(len(calls("/status")) - n))

    mock(jobs=[job("m1", "done", title="Moving")])
    pg.click("#tabJobs")
    p.until_text("#jobs", "Saved")
    time.sleep(0.5)
    n = len(calls("/status"))
    time.sleep(7)
    check("slows right down when nothing is happening", len(calls("/status")) == n, str(len(calls("/status")) - n))

    p.ctx.set_offline(True)
    check("offline is announced", p.until("() => !document.getElementById('offlineNote').hidden"))
    pg.click("#tabPaste")
    pg.fill("#url", YT + "offline")
    pg.click("#go")
    check("offline send explained and link kept", p.until_text("#status", "offline")
          and pg.input_value("#url") == YT + "offline", p.text("#status"))
    p.ctx.set_offline(False)
    check("back online clears it", p.until("() => document.getElementById('offlineNote').hidden"))
    p.done()


def layout(browser):
    for scheme in ("light", "dark"):
        mock(reset=True)
        mock(jobs=[job("f1", "failed", title="A very long title " * 6, message="x" * 150),
                   job("s1", "done", title="Saved one"), job("w1", "waiting")], pause=pause())
        p = Page(browser, f"layout-{scheme}", scheme=scheme, width=320, height=640)
        pg = p.pg
        pg.wait_for_selector("#tabJobs:not([hidden])", timeout=5000)

        def overflow():
            return pg.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")

        p.search()
        pg.click(".row:first-child input[type=checkbox]")
        pg.wait_for_selector("#selbar:not([hidden])")
        pg.click("[data-play]")
        pg.wait_for_selector("#player:not([hidden])")
        check(f"{scheme} 320px: search fits", overflow() <= 0, f"{overflow()}px")
        title_w = pg.evaluate("() => document.querySelector('.row .ttl').getBoundingClientRect().width")
        check(f"{scheme} 320px: titles get real room", title_w >= 140, f"{title_w}px")
        for sel in ("#gear", "#tabSearch", "#tabJobs", ".row .pick", ".row .play", "#playPause", "#pClose",
                    "#dlBtn", "#clearSel", "#searchBtn"):
            w, h = box(pg, sel)
            check(f"{scheme} touch target {sel}", h >= 44 and w >= 30, f"{w}x{h}")
        for sel in ("#dlBtn", "#searchBtn", ".row .sub", ".pill.youtube", ".pill.soundcloud",
                    ".chip[aria-pressed=false], .chip[aria-pressed=true]", "#srcStatus .bad", "footer"):
            c = contrast(pg, sel)
            check(f"{scheme} contrast {sel}", c >= 4.5, str(c))
        pg.click("#pClose")
        pg.click("#tabPaste")
        check(f"{scheme} selection bar stays off other tabs", not pg.is_visible("#selbar"))
        check(f"{scheme} 320px: paste fits", overflow() <= 0, f"{overflow()}px")
        pg.click("#tabJobs")
        p.until("() => document.querySelectorAll('#jobs .job').length === 3")
        check(f"{scheme} 320px: downloads fits", overflow() <= 0, f"{overflow()}px")
        for sel in ("#retryAll", ".retry", "#refreshJobs"):
            w, h = box(pg, sel)
            check(f"{scheme} touch target {sel}", h >= 44, f"{w}x{h}")
        for sel in (".tone-err .jstate", ".tone-ok .jstate", ".tone-warn .jstate", ".jmsg",
                    "#tabSearch", "#pauseTitle"):
            c = contrast(pg, sel)
            check(f"{scheme} contrast {sel}", c >= 4.5, str(c))
        p.shot(f"{scheme}-320-downloads")
        pg.click("#gear")
        c = contrast(pg, "#save")
        check(f"{scheme} contrast Save button", c >= 4.5, str(c))
        check(f"{scheme} 320px: settings fits", overflow() <= 0, f"{overflow()}px")
        p.shot(f"{scheme}-320-settings", full=False)
        pg.click("#gear")
        pg.focus("#tabJobs")
        pg.keyboard.press("ArrowRight")
        check(f"{scheme} arrow keys move between tabs", pg.is_visible("#viewSearch")
              and pg.evaluate("() => document.activeElement.id") == "tabSearch")
        p.done()


def service_worker(browser):
    """Installed-app behaviour: opens offline, caches only the app, leaves other caches alone."""
    with open(os.path.join(ROOT, "app.js"), encoding="utf-8") as f:
        app_version = re.search(r'APP_VERSION = "(\w+)"', f.read()).group(1)
    with open(os.path.join(ROOT, "sw.js"), encoding="utf-8") as f:
        sw_version = re.search(r'const VERSION = "(\w+)"', f.read()).group(1)
    check("app and service worker versions match", app_version == sw_version, f"{app_version} / {sw_version}")

    port = PORT + 1
    base = f"http://127.0.0.1:{port}"
    own = start_mock(port)
    p = None
    try:
        p = Page(browser, "service-worker", sw="allow", base=base)
        pg = p.pg
        check("service worker takes control", p.until("() => !!navigator.serviceWorker.controller", 15000))
        pg.evaluate("() => caches.open('another-app-cache').then(c => c.put('x', new Response('y')))")
        pg.goto(base + "/?url=https%3A%2F%2Fyoutu.be%2Fcached", wait_until="load")
        p.until_text("#status", "Queued")
        time.sleep(0.5)
        keys = pg.evaluate("""async () => { const c = await caches.open('travelgrabber-pwa-v%s');
            return (await c.keys()).map(r => r.url); }""" % sw_version)
        check("shell cached", len(keys) >= 6, str(keys))
        check("no share links or API answers in the cache",
              not [k for k in keys if "?" in k or re.search(r"/(health|status|search|add|probe)", k)], str(keys))
        check("update notice stays quiet when current", not pg.is_visible("#updateNote"))
        own.terminate()
        own.wait(timeout=10)
        pg.goto(base + "/?url=https%3A%2F%2Fyoutu.be%2Fwhileoffline", wait_until="load")
        check("opens with the server gone, even from a share link",
              pg.is_visible("#viewPaste") and "whileoffline" in pg.input_value("#url"))
        check("…and says it couldn't send", p.until_text("#status", "Couldn't reach|offline", 20000), p.text("#status"))
        check("other apps' caches left alone",
              pg.evaluate("() => caches.keys().then(k => k.includes('another-app-cache'))"))
        p.errors = [e for e in p.errors if "FetchEvent" not in e and "Load failed" not in e]
        p.done()
    finally:
        if own.poll() is None:
            own.terminate()


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright not installed:  pip install playwright")
        return 2

    only = sys.argv[1:]
    mock_proc = start_mock(PORT)
    try:
        with sync_playwright() as pw:
            if ENGINE == "chromium":
                args = ["--autoplay-policy=no-user-gesture-required"]
                browser = pw.chromium.launch(executable_path=CHROME, args=args) \
                    if os.path.exists(CHROME) else pw.chromium.launch(args=args)
            else:
                browser = getattr(pw, ENGINE).launch()
            for scenario in (main_flow, row_checks, downloads_panel, retry_rules, paste_tracking, untrusted,
                             old_server,
                             setup, share_links, polling, layout, service_worker):
                if only and scenario.__name__ not in only:
                    continue
                try:
                    scenario(browser)
                except Exception as e:                       # one broken scenario mustn't hide the rest
                    check(f"{scenario.__name__} ran to the end", False, f"{type(e).__name__}: {str(e)[:300]}")
            browser.close()
    finally:
        mock_proc.terminate()

    print("\n".join(notes))
    if fails:
        print("\n" + "\n".join(fails))
        print(f"\n{len(fails)} FAILED / {len(fails) + len(notes)} checks ({ENGINE})")
        return 1
    print(f"\nALL {len(notes)} CHECKS PASSED ({ENGINE})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
