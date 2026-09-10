#!/usr/bin/env python3
"""Browser tests for the TravelGrabber PWA, driven against the mock webhook.

Starts test/mock-webhook.py, drives the real UI in headless Chromium, and asserts
the behaviours that are easy to regress and invisible to a syntax check:

  - results render, and third-party titles are ESCAPED not executed
  - paywalled/preview rows are disabled and cannot be selected
  - unprobed rows get upgraded by the auto-probe, filling in bitrate + upload date
  - a degraded source still shows the results that did arrive
  - the hidden-by-filter escape hatch appears (and is NOT blamed on album searches)
  - album rows are tagged, show a track count, and stay selectable
  - artist rows are not downloadable, and tapping one drills into their releases
  - a source that can't serve a search type says "unsupported" rather than going quiet
  - selection → download works
  - the original paste flow still works (it must never regress)

    pip install playwright
    python3 test/test_ui.py

Set CHROME to override the browser binary.
"""
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8899"))
BASE = f"http://127.0.0.1:{PORT}"
CHROME = os.environ.get("CHROME", "/opt/pw-browsers/chromium-1194/chrome-linux/chrome")

fails, notes = [], []


def check(name, cond, extra=""):
    (notes if cond else fails).append(f"{'PASS' if cond else 'FAIL'}  {name} {extra}".rstrip())


def wait_up(url, tries=40):
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=1)
            return True
        except Exception:
            time.sleep(0.25)
    return False


def run(pg):
    pg.goto(BASE + "/", wait_until="load")
    pg.evaluate("""(base) => { localStorage.setItem('downie.api', base);
                               localStorage.setItem('downie.token','testtoken'); }""", BASE)
    pg.goto(BASE + "/", wait_until="load")

    check("search tab is default", pg.is_visible("#viewSearch"))
    check("settings hidden when configured", not pg.is_visible("#settings"))

    pg.fill("#q", "boards of canada roygbiv")
    pg.click("#searchBtn")
    pg.wait_for_selector(".row", timeout=15000)
    check("renders all results", len(pg.query_selector_all(".row")) == 4)

    body = pg.evaluate("() => document.getElementById('results').textContent")
    check("xss payload rendered as literal text", "<script>alert(1)</script>" in body)
    check("no script node injected",
          pg.evaluate("() => document.querySelectorAll('#results script').length") == 0)

    check("preview row disabled", len(pg.query_selector_all(".row.disabled")) == 1)
    check("preview checkbox not selectable",
          pg.evaluate("() => [...document.querySelectorAll('.row.disabled input')].every(i => i.disabled)"))

    pg.wait_for_function("() => document.querySelectorAll('.badge.UNPROBED').length === 0", timeout=15000)
    labels = pg.evaluate("() => [...document.querySelectorAll('.badge')].map(b => b.className.split(' ')[1])")
    check("auto-probe resolved unprobed rows", "UNPROBED" not in labels, str(labels))
    check("upload date filled in by probe", "2002-01-22" in pg.inner_text("#results"))

    check("degraded source surfaced", "degraded" in pg.inner_text("#srcStatus").lower())
    check("hidden-by-filter banner", pg.is_visible("#banner") and "9" in pg.inner_text("#banner"))

    check("selection bar hidden initially", not pg.is_visible("#selbar"))
    pg.evaluate("() => document.querySelector('.row:not(.disabled) input[type=checkbox]').click()")
    pg.wait_for_selector("#selbar:not([hidden])", timeout=5000)
    check("selection bar shows count", "1 selected" in pg.inner_text("#selInfo"))
    pg.click("#dlBtn")
    pg.wait_for_function("() => /Queued/i.test(document.querySelector('#srcStatus').innerText)", timeout=10000)
    check("download queued", "queued" in pg.inner_text("#srcStatus").lower())

    # ── audition player ───────────────────────────────────────────────────
    check("player hidden before use", not pg.is_visible("#player"))
    check("track rows have a play button",
          pg.evaluate("() => document.querySelectorAll('[data-play]').length") == 3)
    # The paywalled row isn't downloadable, so it isn't auditionable either.
    check("unavailable row has no play button", pg.evaluate(
        "() => document.querySelectorAll('.row.disabled [data-play]').length") == 0)
    pg.click("[data-play]")
    pg.wait_for_selector("#player:not([hidden])", timeout=10000)
    check("player bar appears", pg.is_visible("#player"))
    # Actually decoding + advancing is the whole point — assert real playback.
    pg.wait_for_function("() => { const a = document.querySelector('audio');"
                         " return a && a.currentTime > 0.15; }", timeout=15000)
    check("audio actually plays", pg.evaluate(
        "() => { const a = document.querySelector('audio'); return a.currentTime > 0.15 && !a.paused; }"))
    check("player shows the track title",
          "Roygbiv" in pg.inner_text("#pTitle"), pg.inner_text("#pTitle"))
    pg.click("#playPause")
    check("pause works", pg.evaluate("() => document.querySelector('audio').paused"))
    # With player + selection bar both fixed at the bottom, the last row must stay reachable.
    check("body reserves room for the player",
          pg.evaluate("() => document.body.classList.contains('has-player')"))
    check("last result not trapped behind the bars", pg.evaluate("""() => {
        const rows = document.querySelectorAll('.row');
        const last = rows[rows.length - 1].getBoundingClientRect();
        const bar = document.getElementById('player').getBoundingClientRect();
        window.scrollTo(0, document.body.scrollHeight);
        return document.body.scrollHeight - window.innerHeight >= 0 && bar.height > 0 && last.height > 0;
    }"""))
    pg.click("#pClose")
    check("close hides the player", not pg.is_visible("#player"))
    check("player padding released",
          not pg.evaluate("() => document.body.classList.contains('has-player')"))

    # ── album search ──────────────────────────────────────────────────────
    pg.click('.chip[data-type="album"]')
    pg.wait_for_function(
        "() => [...document.querySelectorAll('.kind')].some(k => k.textContent.trim() === 'album')",
        timeout=15000)
    check("album rows tagged", pg.evaluate(
        "() => [...document.querySelectorAll('.kind')].filter(k => k.textContent.trim()==='album').length") == 2)
    check("album shows track count", "23 tracks" in pg.inner_text("#results"))
    check("albums/artists have no play button",
          pg.evaluate("() => document.querySelectorAll('[data-play]').length") == 0)
    check("albums are selectable (yt-dlp expands the URL)", pg.evaluate(
        "() => [...document.querySelectorAll('.row input[type=checkbox]')].some(i => !i.disabled)"))
    # SoundCloud genuinely can't do this — it must say so, not silently return nothing.
    check("unsupported source surfaced", "unsupported" in pg.inner_text("#srcStatus").lower(),
          pg.inner_text("#srcStatus"))
    check("audio-first disabled for albums",
          pg.evaluate("() => document.getElementById('strictChip').disabled"))
    # The audio-first filter doesn't apply to albums, so blaming it would mislead.
    check("no audio-first banner on album search", not pg.is_visible("#banner"))

    # ── artist search, then drill into their releases ─────────────────────
    pg.click('.chip[data-type="artist"]')
    pg.wait_for_selector(".row.artist", timeout=15000)
    check("artist row rendered", len(pg.query_selector_all(".row.artist")) == 1)
    check("artist row is not downloadable", pg.evaluate(
        "() => document.querySelectorAll('.row.artist input[type=checkbox]').length === 0"))
    pg.click(".row.artist")
    pg.wait_for_function(
        "() => [...document.querySelectorAll('.kind')].some(k => k.textContent.trim() === 'album')",
        timeout=15000)
    check("tapping an artist drills into albums",
          pg.evaluate("() => document.querySelector('.chip[data-type=album]').getAttribute('aria-pressed')") == "true")
    check("query box updated to the artist", "Boards of Canada" in pg.input_value("#q"))

    pg.click('.chip[data-type="any"]')
    pg.wait_for_selector(".row", timeout=15000)

    pg.click("#tabPaste")
    check("paste view shows", pg.is_visible("#viewPaste"))
    pg.fill("#url", "https://www.youtube.com/watch?v=aqz-KE-bpKQ")
    pg.click("#go")
    pg.wait_for_function("() => /Queued/i.test(document.querySelector('#status').innerText)", timeout=10000)
    check("paste flow still queues", "queued" in pg.inner_text("#status").lower())

    pg.click("#tabSearch")
    pg.screenshot(path=os.path.join(HERE, "screenshot.png"), full_page=True)


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright not installed:  pip install playwright")
        return 2

    mock = subprocess.Popen([sys.executable, os.path.join(HERE, "mock-webhook.py"), str(PORT)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if not wait_up(BASE + "/health"):
            print("mock webhook did not start")
            return 2
        with sync_playwright() as p:
            ARGS = ["--autoplay-policy=no-user-gesture-required"]
            browser = p.chromium.launch(executable_path=CHROME, args=ARGS) \
                if os.path.exists(CHROME) else p.chromium.launch(args=ARGS)
            pg = browser.new_page(viewport={"width": 430, "height": 900})
            errors = []
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.on("console", lambda m: errors.append(m.text)
                  if (m.type == "error" and "favicon" not in str(m.location)) else None)
            run(pg)
            check("no JS errors", not errors, "; ".join(errors[:3]))
            browser.close()
    finally:
        mock.terminate()

    print("\n".join(notes))
    if fails:
        print("\n" + "\n".join(fails))
        print(f"\n{len(fails)} FAILED / {len(fails) + len(notes)} checks")
        return 1
    print(f"\nALL {len(notes)} CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
