#!/usr/bin/env python3
"""Tests for tg_ytdlp.

    python3 device/test_tg_ytdlp.py            # offline: fake yt-dlp, fixtures, fake clocks
    TG_LIVE=1 python3 device/test_tg_ytdlp.py  # also hit the real services (needs network + yt-dlp)

Fixture provenance matters for error text, so each fixture says which it is:
  CAPTURED - stderr copied from a real yt-dlp 2026.12.12 run
  DERIVED  - text taken from yt-dlp's source (we could not provoke it for real)
"""
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_ytdlp as tg  # noqa: E402

LIVE = os.environ.get("TG_LIVE") == "1"

# --------------------------------------------------------------------------- fixtures

CAPTURED_BOT_CHECK = (  # YouTube from a datacenter IP, no cookies; note the curly apostrophe
    "WARNING: [youtube] aqz-KE-bpKQ: Unable to download webpage: HTTP Error 429: Too Many Requests "
    "(caused by <HTTPError 429: Too Many Requests>)\n"
    "WARNING: [youtube] No supported JavaScript runtime could be found. Only deno is enabled by default; "
    "to use another runtime add  --js-runtimes RUNTIME[:PATH]  to your command/config. YouTube extraction "
    "without a JS runtime has been deprecated, and some formats may be missing. See  "
    "https://github.com/yt-dlp/yt-dlp/wiki/EJS  for details on installing one\n"
    "WARNING: [youtube] No title found in player responses; falling back to title from initial data. "
    "Other metadata may also be missing\n"
    "ERROR: [youtube] aqz-KE-bpKQ: Sign in to confirm you\u2019re not a bot. Use --cookies-from-browser or "
    "--cookies for the authentication. See  https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp"
    "  for how to manually pass cookies. Also see  https://github.com/yt-dlp/yt-dlp/wiki/Extractors"
    "#exporting-youtube-cookies  for tips on effectively exporting YouTube cookies\n")
CAPTURED_DRM = (
    "WARNING: [soundcloud] 2328667388: hls_mp3 format not found\n"
    "WARNING: [soundcloud] 2328667388: http_mp3 format not found\n"
    "ERROR: [soundcloud] 2328667388: This video is DRM protected\n")
CAPTURED_404 = (
    "[soundcloud] this-user-does-not-exist-zz/nope-nope: Downloading info JSON\n"
    "ERROR: [soundcloud] this-user-does-not-exist-zz/nope-nope: Unable to download JSON metadata: "
    "HTTP Error 404: Not Found (caused by <HTTPError 404: Not Found>)\n")
CAPTURED_PROXY = (
    "ERROR: [generic] x: Unable to download webpage: ('Unable to connect to proxy', OSError('Tunnel "
    "connection failed: 502 Bad Gateway')) (caused by ProxyError(\"('Unable to connect to proxy', "
    "OSError('Tunnel connection failed: 502 Bad Gateway'))\"))\n")
CAPTURED_MEDIA_403 = "ERROR: unable to download video data: HTTP Error 403: Forbidden\n"  # YouTube, every client/format
CAPTURED_NO_EXTRACTOR = "ERROR: No suitable extractor found for URL https://example.com/x\n"
CAPTURED_TLS = (  # prefix captured with proxies bypassed; the tail is the standard OpenSSL text
    "ERROR: [Bandcamp] sisters-boards-of-canada-remix: Unable to download webpage: [SSL: CERTIFICATE_VERIFY_FAILED] "
    "certificate verify failed: unable to get local issuer certificate (_ssl.c:1010) (caused by SSLError)\n")

DERIVED = {
    "ejs_missing": "WARNING: [youtube] Remote component challenge solver script (deno) was skipped. It may be "
                   "required to solve JS challenges. You can enable the download with  --remote-components "
                   "ejs:github  (recommended). For more information and alternatives, refer to  "
                   "https://github.com/yt-dlp/yt-dlp/wiki/EJS\n",
    "solver_failed": "WARNING: [youtube] abc: n challenge solving failed: Some (or all) formats may be missing. x\n",
    "ffmpeg": "ERROR: ffmpeg not found. Please install or provide the path using --ffmpeg-location\n",
    "ffmpeg2": "ERROR: ffprobe and ffmpeg not found. Please install or provide the path using --ffmpeg-location\n",
    "impersonate": 'ERROR: [Bandcamp] x: Impersonate target "chrome" is not available. Use --list-impersonate-targets\n',
    "challenge": "ERROR: [Bandcamp] x: Got client challenge webpage response with chrome-136\n",
    "no_formats": "ERROR: [Bandcamp] 123: No video formats found!\n",
    "format_na": "ERROR: [youtube] abc: Requested format is not available. Use --list-formats for a list\n",
}

CAPTURED_HEADER = """\
[debug] Command-line config: ['-v', '--ignore-config', '--simulate', '--no-warnings', 'data:text/plain,x']
[debug] yt-dlp version stable@2026.12.12 from yt-dlp/yt-dlp [0a046790f] (pip)
[debug] Python 3.13.18 (CPython x86_64 64bit) - Linux-6.18.44-fc-v2771-x86_64-with-glibc2.39 (OpenSSL 3.5.9 29 Sep 2026, glibc 2.39)
[debug] exe versions: ffmpeg 6.1.1 (setts), ffprobe 6.1.1
[debug] Optional libraries: Cryptodome-3.24.2, brotli-1.2.1, certifi-2026.11.20, curl_cffi-0.17.1, mutagen-1.48.1, requests-2.34.2, sqlite3-3.53.1, urllib3-2.8.0, websockets-17.4, yt_dlp_ejs-0.9.0
[debug] JS runtimes: deno-2.9.9
[debug] Proxy map: {}
[debug] Request Handlers: urllib, requests, websockets, curl_cffi
[debug] Plugin directories: none
ERROR: No suitable extractor found for URL data:text/plain,x
"""
# DERIVED: what a bare `pip install yt-dlp` with a system proxy and no ffmpeg looks like.
BARE_HEADER = """\
[debug] yt-dlp version stable@2026.09.01 from yt-dlp/yt-dlp [deadbeef0] (pip)
[debug] exe versions: none
[debug] Optional libraries: certifi-2026.11.20, requests-2.34.2
[debug] JS runtimes: none
[debug] Proxy map: {'http': 'http://127.0.0.1:8118', 'https': 'http://127.0.0.1:8118', 'no': 'localhost'}
[debug] Request Handlers: urllib, requests
"""

FAKE_YTDLP = r'''#!@PY@
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(argv) + "\n")
if "-v" in argv:
    sys.stderr.write(open(os.path.join(here, "header.txt")).read())
    sys.exit(1)
cfg = json.load(open(os.path.join(here, "scenario.json")))
sp = os.path.join(here, "state.json")
n = json.load(open(sp))["n"] if os.path.exists(sp) else 0
json.dump({"n": n + 1}, open(sp, "w"))
q = cfg.get("queue", [])
step = q[n] if n < len(q) else cfg.get("default", {"rc": 0, "stdout": "{}", "stderr": ""})
if step.get("spawn_child"):
    c = subprocess.Popen(["sleep", "60"])
    open(os.path.join(here, "child.pid"), "a").write(str(c.pid) + "\n")
if step.get("sleep"):
    time.sleep(step["sleep"])
sys.stderr.write(step.get("stderr", ""))
sys.stdout.write(step.get("stdout", ""))
sys.exit(step.get("rc", 0))
'''

OK = {"rc": 0, "stdout": json.dumps({"title": "T", "formats": []}), "stderr": ""}
BOT = {"rc": 1, "stdout": "null", "stderr": CAPTURED_BOT_CHECK}
YT1 = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
YT2 = "https://www.youtube.com/watch?v=bbbbbbbbbbb"
YT3 = "https://www.youtube.com/watch?v=ccccccccccc"
SC1 = "https://soundcloud.com/artist/track-one"
BC1 = "https://artist.bandcamp.com/track/one"


class Clock(object):
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


# ------------------------------------------------------------------- pure functions

class UrlTests(unittest.TestCase):
    def test_families(self):
        for url, fam in [("https://www.youtube.com/watch?v=x", "youtube"), ("https://youtu.be/x", "youtube"),
                         ("https://music.youtube.com/watch?v=x", "youtube"),
                         ("https://soundcloud.com/a/b", "soundcloud"), ("https://on.soundcloud.com/abc", "soundcloud"),
                         ("https://artist.bandcamp.com/track/x", "bandcamp"), ("http://bandcamp.com/x", "bandcamp")]:
            self.assertEqual(tg.host_family(url), fam, url)

    def test_rejections(self):
        for url in ["https://example.com/x", "https://evilyoutube.com/watch", "https://youtube.com.evil.io/x",
                    "https://youtube.com@evil.example/watch", "https://user:pw@youtube.com/x",
                    "ftp://youtube.com/x", "file:///etc/passwd", "javascript:alert(1)", "--exec rm -rf /",
                    "-J", "", None, 42, "https://youtube.com/x y", "https://youtube.com/\nx",
                    "https://youtube.com/" + "a" * 2100]:
            self.assertIsNone(tg.host_family(url), repr(url))

    def test_clean_query(self):
        self.assertEqual(tg.clean_query("  boards \t of\ncanada \x00 "), "boards of canada")
        self.assertIsNone(tg.clean_query("   "))
        self.assertIsNone(tg.clean_query(None))
        self.assertEqual(len(tg.clean_query("a" * 500)), 200)


class ClassifyTests(unittest.TestCase):
    def test_bot_check_is_primary_and_warnings_only_contribute(self):
        info = tg.classify(CAPTURED_BOT_CHECK)
        self.assertEqual(info.code, "bot_check")  # NOT rate_limited: the 429 was only a WARNING
        self.assertTrue(info.blocks)
        self.assertFalse(info.retryable)
        self.assertIn("no_js_runtime", info.contributing)
        self.assertIn("deno", info.hint)  # the contributing fix is surfaced alongside the primary one
        self.assertIn("CAPTCHA", info.hint)

    def test_table(self):
        # The first rows are CAPTURED/DERIVED fixtures; the later one-liners use typical yt-dlp
        # wording and exist to pin the *patterns* - they are not claimed to be verbatim captures.
        D = DERIVED
        cases = [
            ("drm", CAPTURED_DRM, "drm", False), ("404", CAPTURED_404, "not_found", False),
            ("proxy", CAPTURED_PROXY, "proxy_error", False), ("no extractor", CAPTURED_NO_EXTRACTOR, "unsupported_url", False),
            ("tls", CAPTURED_TLS, "tls_error", False),
            ("media 403", CAPTURED_MEDIA_403, "media_forbidden", False),
            ("ffmpeg", D["ffmpeg"], "ffmpeg_missing", False), ("ffprobe", D["ffmpeg2"], "ffmpeg_missing", False),
            ("impersonate", D["impersonate"], "impersonation_unavailable", False),
            ("challenge", D["challenge"], "client_challenge", False),
            ("no formats", D["no_formats"], "no_formats", False), ("format n/a", D["format_na"], "no_formats", False),
            ("429 as error", "ERROR: [youtube] x: HTTP Error 429: Too Many Requests\n", "rate_limited", True),
            ("age", "ERROR: [youtube] x: Sign in to confirm your age. This video may be inappropriate\n", "age_restricted", False),
            ("private", "ERROR: [youtube] x: Private video. Sign in if you've been granted access\n", "private_or_login", False),
            ("geo", "ERROR: [youtube] x: The uploader has not made this video available in your country\n", "geo_blocked", False),
            ("removed", "ERROR: [youtube] x: Video unavailable. This video has been removed by the uploader\n", "unavailable", False),
            ("403", "ERROR: [Bandcamp] x: unable to download: HTTP Error 403: Forbidden\n", "forbidden", False),
            ("dns", "ERROR: [x] y: Unable to download webpage: <urlopen error [Errno -2] Name or service not known>\n", "dns_error", False),
            ("disk", "ERROR: unable to open for writing: [Errno 28] No space left on device\n", "disk", False),
            ("timeout text", "ERROR: [x] y: Unable to download webpage: The read operation timed out\n", "network", False),
        ]
        for label, text, code, blocks in cases:
            with self.subTest(label):
                info = tg.classify(text)
                self.assertEqual(info.code, code)
                self.assertEqual(info.blocks, blocks)

    def test_specific_beats_generic(self):
        # Every one of these also contains "Unable to download webpage", which alone means `network`.
        self.assertEqual(tg.classify(CAPTURED_PROXY).code, "proxy_error")
        self.assertEqual(tg.classify(CAPTURED_TLS).code, "tls_error")
        self.assertEqual(tg.classify(CAPTURED_404).code, "not_found")

    def test_contributing_without_changing_primary(self):
        info = tg.classify(DERIVED["ejs_missing"] + DERIVED["solver_failed"] + CAPTURED_BOT_CHECK)
        self.assertEqual(info.code, "bot_check")
        for c in ("ejs_missing", "js_challenge_failed", "no_js_runtime"):
            self.assertIn(c, info.contributing)

    def test_unknown_is_never_silent(self):
        info = tg.classify("ERROR: [youtube] x: something nobody has seen before\n", 1)
        self.assertEqual(info.code, "unknown")
        self.assertIn("nobody has seen", info.message)
        self.assertEqual(tg.classify("", 7).code, "unknown")

    def test_timeout_wins(self):
        self.assertEqual(tg.classify(CAPTURED_BOT_CHECK, -9, timed_out=True).code, "timeout")

    def test_error_counts_per_line(self):
        text = CAPTURED_DRM + CAPTURED_DRM.replace("2328667388", "111") + CAPTURED_404
        self.assertEqual(tg.error_counts(text), {"drm": 2, "not_found": 1})

    def test_successful_run_warnings(self):
        self.assertEqual(tg.contributing_warnings(DERIVED["solver_failed"]), ["js_challenge_failed"])
        self.assertEqual(tg.contributing_warnings(""), [])


class HeaderTests(unittest.TestCase):
    def test_captured_header(self):
        h = tg.parse_debug_header(CAPTURED_HEADER)
        self.assertEqual((h["channel"], h["version"], h["variant"]), ("stable", "2026.12.12", "pip"))
        self.assertEqual(h["ffmpeg"], "6.1.1")
        self.assertEqual(h["libs"]["curl_cffi"], "0.17.1")
        self.assertEqual(h["libs"]["yt_dlp_ejs"], "0.9.0")
        self.assertEqual(h["js_runtimes"], ["deno-2.9.9"])
        self.assertEqual(h["proxies"], {})
        self.assertIn("curl_cffi", h["request_handlers"])
        self.assertEqual(h["python"], "3.13.18")

    def test_bare_pip_install_shows_every_gap(self):
        h = tg.parse_debug_header(BARE_HEADER)
        self.assertNotIn("curl_cffi", h["libs"])
        self.assertNotIn("yt_dlp_ejs", h["libs"])
        self.assertEqual(h["js_runtimes"], [])
        self.assertIsNone(h["ffmpeg"])
        self.assertEqual(h["proxies"]["https"], "http://127.0.0.1:8118")  # the 'no' entry is excluded

    def test_proxy_map_keeps_only_schemes_ytdlp_matches_on(self):
        # urllib.getproxies() returns an entry for EVERY *_proxy env var (YARN_HTTPS_PROXY -> 'yarn_https', ...).
        noisy = "[debug] Proxy map: {'https': 'http://p:1', 'no': 'x', 'yarn_https': 'http://q:2', 'electron_get_use': '1'}"
        self.assertEqual(tg.parse_debug_header(noisy)["proxies"], {"https": "http://p:1"})

    def test_garbage_is_harmless(self):
        self.assertIsNone(tg.parse_debug_header("not a header at all")["version"])
        self.assertEqual(tg.parse_debug_header("[debug] Proxy map: {oops")["proxies"], {"?": "unparseable"})

    def test_version_age(self):
        today = time.mktime((2026, 12, 17, 0, 0, 0, 0, 0, -1))
        self.assertEqual(tg.version_age_days("2026.12.12", today), 5)
        self.assertEqual(tg.version_age_days("2026.09.01", today), 107)
        self.assertIsNone(tg.version_age_days("nightly", today))


# -------------------------------------------------------------------- state machines

class BreakerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.clock = Clock()
        self.path = os.path.join(self.tmp, "b.json")

    def make(self, **kw):
        return tg.Breaker(threshold=2, base=100, cap=1000, clock=self.clock, path=self.path, **kw)

    def test_opens_after_threshold_then_doubles_up_to_cap(self):
        b = self.make()
        b.record("yt", False, True, "bot_check")
        self.assertTrue(b.allow("yt")[0])  # one block is not yet a pattern
        b.record("yt", False, True, "bot_check")
        ok, wait = b.allow("yt")
        self.assertFalse(ok)
        self.assertAlmostEqual(wait, 100, delta=1)
        for expected in (200, 400, 800, 1000, 1000):  # trial fails each time: doubles, then capped
            self.clock.advance(wait + 1)
            self.assertTrue(b.allow("yt")[0])  # half-open trial
            b.record("yt", False, True, "bot_check")
            ok, wait = b.allow("yt")
            self.assertFalse(ok)
            self.assertAlmostEqual(wait, expected, delta=1)

    def test_only_one_trial_at_a_time(self):
        b = self.make()
        for _ in range(2):
            b.record("yt", False, True, "bot_check")
        self.clock.advance(101)
        self.assertTrue(b.allow("yt")[0])
        self.assertFalse(b.allow("yt")[0])  # a trial is already in flight
        b.record("yt", True)
        self.assertTrue(b.allow("yt")[0])

    def test_success_closes_and_resets_escalation(self):
        b = self.make()
        for _ in range(2):
            b.record("yt", False, True, "bot_check")
        self.clock.advance(101)
        b.allow("yt")
        b.record("yt", True)
        self.assertEqual(b.snapshot()["yt"]["trips"], 0)
        for _ in range(2):
            b.record("yt", False, True, "bot_check")
        self.assertAlmostEqual(b.allow("yt")[1], 100, delta=1)  # back to the base cooldown

    def test_non_blocking_failures_never_open_it(self):
        b = self.make()
        for _ in range(20):
            b.record("yt", False, False, "not_found")
        self.assertTrue(b.allow("yt")[0])

    def test_neutral_result_releases_a_trial(self):
        b = self.make()
        for _ in range(2):
            b.record("yt", False, True, "bot_check")
        self.clock.advance(101)
        self.assertTrue(b.allow("yt")[0])
        b.record("yt", False, False)  # e.g. the trial hit a 404 - says nothing about the block
        self.assertTrue(b.allow("yt")[0])  # next call may try again instead of waiting 2 minutes

    def test_keys_are_independent(self):
        b = self.make()
        for _ in range(2):
            b.record("youtube", False, True, "bot_check")
        self.assertFalse(b.allow("youtube")[0])
        self.assertTrue(b.allow("youtube:search")[0])
        self.assertTrue(b.allow("soundcloud")[0])

    def test_persists_across_restart(self):
        b = self.make()
        for _ in range(2):
            b.record("yt", False, True, "bot_check")
        b2 = self.make()  # "restart"
        self.assertFalse(b2.allow("yt")[0])
        self.assertEqual(b2.snapshot()["yt"]["last_code"], "bot_check")

    def test_corrupt_state_file_is_ignored(self):
        with open(self.path, "w") as fh:
            fh.write("{not json")
        self.assertTrue(self.make().allow("yt")[0])

    def test_unwritable_state_never_raises(self):
        b = tg.Breaker(clock=self.clock, path="/proc/definitely/not/writable.json")
        b.record("yt", False, True, "bot_check")
        b.record("yt", False, True, "bot_check")
        self.assertFalse(b.allow("yt")[0])  # still works in memory


class PacerTests(unittest.TestCase):
    def test_spaces_launches_by_reserving_start_times(self):
        sleeps = []
        p = tg.Pacer({"youtube": (2.0, 0.0, 4)}, clock=lambda: 0.0, sleep=sleeps.append, rand=lambda: 0.0)
        for _ in range(3):
            with p.slot("youtube"):
                pass
        self.assertEqual(sleeps, [2.0, 4.0])  # first goes immediately; the rest are queued, not bunched

    def test_jitter_widens_the_gap(self):
        sleeps = []
        p = tg.Pacer({"youtube": (2.0, 0.5, 4)}, clock=lambda: 0.0, sleep=sleeps.append, rand=lambda: 1.0)
        for _ in range(2):
            with p.slot("youtube"):
                pass
        self.assertEqual(sleeps, [3.0])

    def test_concurrency_cap_holds_under_threads(self):
        p = tg.Pacer({"youtube": (0.0, 0.0, 2)})
        lock, state = threading.Lock(), {"cur": 0, "max": 0}

        def work():
            with p.slot("youtube"):
                with lock:
                    state["cur"] += 1
                    state["max"] = max(state["max"], state["cur"])
                time.sleep(0.03)
                with lock:
                    state["cur"] -= 1
        ts = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(state["max"], 2)

    def test_slot_released_when_the_body_raises(self):
        p = tg.Pacer({"youtube": (0.0, 0.0, 1)})
        with self.assertRaises(RuntimeError):
            with p.slot("youtube"):
                raise RuntimeError("boom")
        with p.slot("youtube"):  # would deadlock if the semaphore leaked
            pass


class BudgetTests(unittest.TestCase):
    def test_background_gets_only_its_share(self):
        b = tg.Budget(limit=10, background_share=0.5, clock=Clock())
        self.assertEqual([b.acquire("background")[0] for _ in range(6)], [True] * 5 + [False])
        self.assertTrue(all(b.acquire("interactive")[0] for _ in range(5)))  # reserved headroom is still there
        self.assertFalse(b.acquire("interactive")[0])

    def test_window_slides_and_reports_wait(self):
        c = Clock()
        b = tg.Budget(limit=2, window=100, clock=c)
        b.acquire()
        c.advance(30)
        b.acquire()
        ok, wait = b.acquire()
        self.assertFalse(ok)
        self.assertAlmostEqual(wait, 70, delta=1)  # when the oldest hit leaves the window
        c.advance(71)
        self.assertTrue(b.acquire()[0])

    def test_cost_is_charged_and_never_partially(self):
        b = tg.Budget(limit=10, clock=Clock())
        self.assertTrue(b.acquire("interactive", 10)[0])
        self.assertFalse(b.acquire("interactive", 1)[0])
        self.assertEqual(b.used(), 10)
        self.assertFalse(tg.Budget(limit=5, clock=Clock()).acquire("interactive", 6)[0])


class CacheTests(unittest.TestCase):
    def test_ttl_and_lru(self):
        c = Clock()
        cache = tg.TTLCache(maxsize=2, clock=c)
        cache.set("a", 1, 10)
        cache.set("b", 2, 10)
        cache.get("a")
        cache.set("c", 3, 10)  # evicts the least recently used: b
        self.assertIsNone(cache.get("b"))
        self.assertEqual(cache.get("a"), 1)
        c.advance(11)
        self.assertIsNone(cache.get("a"))
        self.assertEqual(cache.stats()["size"], 1)


class CookieTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write(self, body, mode=0o600, name="c.txt"):
        p = os.path.join(self.tmp, name)
        with open(p, "w", newline="") as fh:
            fh.write(body)
        os.chmod(p, mode)
        return p

    @staticmethod
    def line(domain=".youtube.com", exp=4102444800, name="X", val="SECRETVALUE"):
        return "\t".join([domain, "TRUE", "/", "TRUE", str(exp), name, val]) + "\n"

    def test_good_file(self):
        r = tg.validate_cookie_file(self.write("# Netscape HTTP Cookie File\n" + self.line() + self.line(".google.com")))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["youtube_cookies"], 2)
        self.assertNotIn("SECRETVALUE", json.dumps(r))  # values are never read into the report

    def test_each_mistake_is_named(self):
        r = tg.validate_cookie_file(self.write(self.line()))
        self.assertFalse(r["ok"])
        self.assertIn("first line", r["problems"][0])
        r = tg.validate_cookie_file(self.write("# Netscape HTTP Cookie File\n" + self.line(".example.com")))
        self.assertIn("no unexpired youtube.com/google.com cookies", r["problems"][0])
        r = tg.validate_cookie_file(self.write("# Netscape HTTP Cookie File\n" + self.line(exp=1000)))
        self.assertIn("expired", r["problems"][0])
        r = tg.validate_cookie_file(self.write("# Netscape HTTP Cookie File\njust text\n"))
        self.assertIn("no cookie lines", r["problems"][0])
        r = tg.validate_cookie_file(os.path.join(self.tmp, "missing.txt"))
        self.assertIn("cannot read", r["problems"][0])

    def test_warnings(self):
        r = tg.validate_cookie_file(self.write("# HTTP Cookie File\n" + self.line(), mode=0o644))
        self.assertTrue(r["ok"])
        self.assertTrue(any("chmod 600" in w for w in r["warnings"]))
        r = tg.validate_cookie_file(self.write("# HTTP Cookie File\r\n" + self.line().replace("\n", "\r\n")))
        self.assertTrue(any("CRLF" in w for w in r["warnings"]))
        old = self.write("# HTTP Cookie File\n" + self.line())
        r = tg.validate_cookie_file(old, now=time.time() + 90 * 86400)
        self.assertTrue(any("re-export" in w for w in r["warnings"]))

    def test_httponly_prefix_is_understood(self):
        r = tg.validate_cookie_file(self.write("# Netscape HTTP Cookie File\n" + self.line("#HttpOnly_.youtube.com")))
        self.assertEqual(r["youtube_cookies"], 1)


# --------------------------------------------------------------- tool discovery

class ToolDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "brew-bin")
        os.makedirs(self.bin)

    def tool(self, name, version_text="", d=None):
        p = os.path.join(d or self.bin, name)
        with open(p, "w") as fh:
            fh.write("#!/bin/sh\necho '%s'\n" % version_text)
        os.chmod(p, 0o755)
        return p

    def test_finds_tools_a_minimal_launchd_path_cannot_see(self):
        yt, deno = self.tool("yt-dlp", "2026.12.12"), self.tool("deno", "deno 2.9.9 (stable)")
        launchd_path = "/usr/bin:/bin:/usr/sbin:/sbin"  # what a LaunchAgent actually gets
        self.assertIsNone(tg.find_tool("yt-dlp", None, (), launchd_path))
        self.assertEqual(tg.find_tool("yt-dlp", None, (self.bin,), launchd_path), yt)
        t = tg.Tools.discover((self.bin,), launchd_path)
        self.assertEqual(t.ytdlp, yt)
        self.assertEqual(t.js, ("deno", deno, "deno 2.9.9 (stable)"))

    def test_env_override_beats_search_but_a_broken_one_falls_through(self):
        good = self.tool("custom-ytdlp", "x")
        os.environ["TG_YTDLP"] = good
        self.addCleanup(os.environ.pop, "TG_YTDLP", None)
        self.assertEqual(tg.find_tool("yt-dlp", "TG_YTDLP", (self.bin,), "/nonexistent"), good)
        os.environ["TG_YTDLP"] = "/no/such/file"
        t = tg.Tools.discover((), "/nonexistent")
        self.assertIsNone(t.ytdlp)
        self.assertTrue(any("TG_YTDLP" in p for p in t.problems))  # misconfiguration is reported, not silent

    def test_js_runtime_versions_are_gated(self):
        self.tool("deno", "deno 1.46.3 (stable)")  # too old for yt-dlp (needs >= 2.3.0)
        good_node = self.tool("node", "v22.22.2")
        t = tg.Tools.discover((self.bin,), "/nonexistent")
        self.assertEqual(t.js[0], "node")  # falls through to the next supported runtime
        self.assertEqual(t.js[1], good_node)
        self.assertTrue(any("deno" in p and "1.46.3" in p for p in t.problems))

    def test_no_supported_runtime(self):
        self.tool("node", "v18.0.0")
        t = tg.Tools.discover((self.bin,), "/nonexistent")
        self.assertIsNone(t.js)
        self.assertTrue(t.problems)

    def test_find_all_reports_duplicates(self):
        other = os.path.join(self.tmp, "conda-bin")
        os.makedirs(other)
        self.tool("yt-dlp", "a")
        self.tool("yt-dlp", "b", other)
        self.assertEqual(len(tg.find_all("yt-dlp", (self.bin, other), "/nonexistent")), 2)


# ----------------------------------------------- Runner against a scripted fake yt-dlp

class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake_dir = os.path.join(self.tmp, "fake")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.fake_dir)
        self.fake = os.path.join(self.fake_dir, "yt-dlp")
        with open(self.fake, "w") as fh:
            fh.write(FAKE_YTDLP.replace("@PY@", sys.executable))
        os.chmod(self.fake, 0o755)
        with open(os.path.join(self.fake_dir, "header.txt"), "w") as fh:
            fh.write(CAPTURED_HEADER)
        self.clock = Clock()

    def scenario(self, queue=None, default=OK):
        with open(os.path.join(self.fake_dir, "scenario.json"), "w") as fh:
            json.dump({"queue": queue or [], "default": default}, fh)
        for f in ("state.json", "calls.jsonl", "child.pid"):
            try:
                os.remove(os.path.join(self.fake_dir, f))
            except OSError:
                pass

    def runner(self, queue=None, default=OK, **kw):
        self.scenario(queue, default)
        tools = tg.Tools(ytdlp=self.fake, js=("deno", "/opt/x/deno", "deno 2.9.9"), ffmpeg="/opt/x/ffmpeg")
        kw.setdefault("pacer", tg.Pacer({f: (0.0, 0.0, 8) for f in tg.FAMILIES}))
        kw.setdefault("breaker", tg.Breaker(threshold=2, base=600, cap=7200, clock=self.clock,
                                            path=os.path.join(self.state, "breaker.json")))
        kw.setdefault("cookies", "")
        return tg.Runner(tools=tools, state_dir=self.state, sleep=lambda s: None, **kw)

    def calls(self):
        p = os.path.join(self.fake_dir, "calls.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]

    def spawns(self):
        return [c for c in self.calls() if "-v" not in c]

    # ---- how yt-dlp is invoked

    def test_argv_is_hardened(self):
        r = self.runner()
        out = r.extract(SC1)
        self.assertTrue(out.ok)
        argv = self.spawns()[0]
        self.assertEqual(argv[0], "--ignore-config")
        self.assertEqual(argv[argv.index("--js-runtimes") + 1], "deno:/opt/x/deno")  # explicit: launchd PATH is minimal
        self.assertEqual(argv[argv.index("--ffmpeg-location") + 1], "/opt/x/ffmpeg")
        self.assertEqual(argv[argv.index("--use-extractors") + 1], tg.EXTRACTORS)  # no generic extractor
        self.assertTrue(argv[argv.index("--cache-dir") + 1].startswith(self.state))
        self.assertEqual(argv[-2:], ["--", SC1])  # the URL can never be parsed as an option
        self.assertIn("--no-playlist", argv)

    def test_option_looking_queries_are_inert(self):
        r = self.runner(default={"rc": 0, "stdout": json.dumps({"entries": []}), "stderr": ""})
        r.search("youtube", "--exec touch /tmp/pwned", 5)
        argv = self.spawns()[0]
        self.assertEqual(argv[-2:], ["--", "ytsearch5:--exec touch /tmp/pwned"])
        self.assertNotIn("--exec", argv[:-2])

    def test_disallowed_urls_never_reach_yt_dlp(self):
        r = self.runner()
        for bad in ("https://example.com/x", "--exec x", "file:///etc/passwd", "https://youtube.com@evil.io/x"):
            self.assertEqual(r.extract(bad).code, "unsupported_url")
        self.assertEqual(self.spawns(), [])

    def test_cookies_go_to_youtube_only(self):
        ck = os.path.join(self.tmp, "cookies.txt")
        with open(ck, "w") as fh:
            fh.write("# Netscape HTTP Cookie File\n")
        r = self.runner(cookies=ck)
        r.extract(YT1)
        r.extract(BC1)
        yt, bc = self.spawns()
        self.assertEqual(yt[yt.index("--cookies") + 1], ck)
        self.assertNotIn("--cookies", bc)

    def test_proxy_modes(self):
        self.assertIn("--proxy", self.runner(proxy="direct")._base_args("youtube"))
        self.assertEqual(self.runner(proxy="direct")._base_args("youtube")[
            self.runner(proxy="direct")._base_args("youtube").index("--proxy") + 1], "")
        self.assertNotIn("--proxy", self.runner(proxy="inherit")._base_args("youtube"))
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
        self.addCleanup(os.environ.pop, "HTTPS_PROXY", None)
        self.assertNotIn("HTTPS_PROXY", self.runner(proxy="direct")._env())
        self.assertIn("HTTPS_PROXY", self.runner(proxy="inherit")._env())

    def test_child_path_includes_tool_dirs(self):
        env = self.runner()._env()
        self.assertTrue(env["PATH"].startswith(self.fake_dir + os.pathsep + "/opt/x"))

    # ---- blocking, the breaker, and not making things worse

    def test_block_is_not_retried_and_trips_the_breaker(self):
        r = self.runner(queue=[BOT, BOT, OK])
        a = r.extract(YT1, priority="interactive")
        self.assertEqual((a.code, len(self.spawns())), ("bot_check", 1))  # attempts=2, but never retry a block
        b = r.extract(YT2, priority="interactive")
        self.assertEqual(b.code, "bot_check")
        self.assertTrue(b.retryable)
        self.assertGreater(b.retry_after, 500)
        c = r.extract(YT3, priority="interactive")
        self.assertEqual(c.code, "circuit_open")
        self.assertEqual(len(self.spawns()), 2)  # the third call sent nothing to YouTube
        self.assertIn("no_js_runtime", a.warnings)

    def test_pause_survives_a_restart_and_a_fresh_trial_closes_it(self):
        r = self.runner(queue=[BOT, BOT])
        r.extract(YT1)
        r.extract(YT2)
        r2 = tg.Runner(tools=r.tools, state_dir=self.state, cookies="", sleep=lambda s: None,
                       pacer=r.pacer, breaker=tg.Breaker(threshold=2, base=600, cap=7200, clock=self.clock,
                                                          path=os.path.join(self.state, "breaker.json")))
        self.assertEqual(r2.extract(YT3).code, "circuit_open")  # remembered across the "restart"
        self.clock.advance(601)
        ok = r2.extract(YT3, priority="interactive")  # half-open trial; the fake now succeeds
        self.assertTrue(ok.ok)
        self.assertTrue(r2.extract(YT1).ok)  # closed again

    def test_pause_is_per_host_and_does_not_block_search(self):
        r = self.runner(queue=[BOT, BOT], default={"rc": 0, "stdout": json.dumps({"entries": [{"id": "1"}]}), "stderr": ""})
        r.extract(YT1)
        r.extract(YT2)
        self.assertEqual(r.extract(YT3).code, "circuit_open")
        self.assertTrue(r.extract(SC1).ok)
        self.assertTrue(r.search("youtube", "radiohead", 3).ok)  # search is its own breaker key

    def test_transient_failure_is_retried_once(self):
        net = {"rc": 1, "stdout": "null", "stderr": "ERROR: [x] y: Unable to download webpage: The read operation timed out\n"}
        out = self.runner(queue=[net]).extract(SC1)
        self.assertTrue(out.ok)
        self.assertEqual(len(self.spawns()), 2)

    def test_non_retryable_failure_is_not_retried(self):
        out = self.runner(queue=[{"rc": 1, "stdout": "null", "stderr": CAPTURED_404}]).extract(SC1)
        self.assertEqual((out.code, len(self.spawns())), ("not_found", 1))

    def test_timeout_kills_the_whole_process_group(self):
        r = self.runner(queue=[{"sleep": 30, "spawn_child": True}])
        t0 = time.time()
        out = r.extract(SC1, timeout=1.0)
        self.assertLess(time.time() - t0, 15)
        self.assertTrue(out.ok)  # timeouts are retryable, and the second attempt succeeds
        self.assertEqual(out.attempts, 2)
        with open(os.path.join(self.fake_dir, "child.pid")) as fh:
            pid = int(fh.read().split()[0])
        for _ in range(40):  # SIGTERM is delivered to the group; give it a moment
            try:
                os.kill(pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                break
        else:
            self.fail("grandchild process survived the timeout")

    def test_persistent_timeout_is_reported_as_timeout(self):
        r = self.runner(queue=[{"sleep": 5}, {"sleep": 5}])
        self.assertEqual(r.extract(SC1, timeout=0.5).code, "timeout")

    def test_missing_yt_dlp_is_a_clear_error(self):
        r = tg.Runner(tools=tg.Tools(), state_dir=self.state, cookies="")
        out = r.extract(SC1)
        self.assertEqual(out.code, "tool_missing")
        self.assertIn("TG_YTDLP", out.hint)

    # ---- partial results, caching, budget

    def test_partial_search_is_success_with_the_reasons(self):
        partial = {"rc": 1, "stdout": json.dumps({"entries": [{"id": "1", "title": "ok"}, None, None, None]}),
                   "stderr": CAPTURED_DRM * 3}
        out = self.runner(default=partial).search("soundcloud", "boards of canada", 4)
        self.assertTrue(out.ok)
        self.assertEqual([e["id"] for e in out.data], ["1"])
        self.assertEqual(out.meta["dropped"], 3)
        self.assertEqual(out.meta["error_codes"], {"drm": 3})
        self.assertTrue(out.meta["partial"])

    def test_total_failure_prints_null_and_is_a_failure(self):
        out = self.runner(default={"rc": 1, "stdout": "null", "stderr": CAPTURED_DRM}).extract(SC1)
        self.assertEqual(out.code, "drm")

    def test_zero_exit_with_garbage_is_bad_output_not_success(self):
        out = self.runner(default={"rc": 0, "stdout": "<html>", "stderr": ""}).extract(SC1)
        self.assertEqual(out.code, "bad_output")

    def test_results_are_cached_and_cache_survives_an_open_circuit(self):
        r = self.runner(queue=[OK, BOT, BOT])
        first = r.extract(YT1)
        self.assertTrue(first.ok)
        self.assertFalse(first.cached)
        r.extract(YT2)
        r.extract(YT3)  # circuit now open
        again = r.extract(YT1)
        self.assertTrue(again.ok)
        self.assertTrue(again.cached)  # served from cache even though YouTube is paused
        self.assertEqual(len(self.spawns()), 3)

    def test_deterministic_failures_are_negatively_cached(self):
        r = self.runner(default={"rc": 1, "stdout": "null", "stderr": CAPTURED_DRM})
        self.assertEqual(r.extract(SC1).code, "drm")
        again = r.extract(SC1)
        self.assertEqual((again.code, again.cached, len(self.spawns())), ("drm", True, 1))

    def test_transient_failures_are_not_cached(self):
        r = self.runner(queue=[{"rc": 1, "stdout": "null", "stderr": "ERROR: [x] y: something odd\n"}])
        self.assertEqual(r.extract(SC1).code, "unknown")
        self.assertTrue(r.extract(SC1).ok)

    def test_budget_reserves_headroom_for_interactive_work(self):
        c = Clock()
        r = self.runner(budgets={"youtube": tg.Budget(limit=4, background_share=0.5, clock=c)})
        urls = ["https://www.youtube.com/watch?v=%011d" % i for i in range(6)]
        results = [r.extract(u) for u in urls[:3]]  # default priority: background (what /probe uses)
        self.assertEqual([x.ok for x in results], [True, True, False])
        self.assertEqual(results[2].code, "budget_exhausted")
        self.assertTrue(results[2].retryable)
        self.assertGreater(results[2].retry_after, 3000)
        self.assertTrue(r.extract(urls[3], priority="interactive").ok)  # a person asked for this one
        self.assertTrue(r.extract(urls[4], priority="interactive").ok)
        self.assertEqual(r.extract(urls[5], priority="interactive").code, "budget_exhausted")
        self.assertEqual(len(self.spawns()), 4)  # exhausted requests spawned nothing
        self.assertEqual(r.budgets["youtube"].used(), 4)

    def test_budget_does_not_apply_to_search_or_other_hosts(self):
        r = self.runner(budgets={"youtube": tg.Budget(limit=1, clock=Clock())},
                        default={"rc": 0, "stdout": json.dumps({"entries": []}), "stderr": ""})
        for i in range(5):
            self.assertTrue(r.search("youtube", "q%d" % i, 3).ok)
            self.assertTrue(r.extract("https://artist.bandcamp.com/track/t%d" % i).ok)

    # ---- downloads

    def test_download_returns_only_paths_inside_dest(self):
        dest = os.path.join(self.tmp, "music")
        os.makedirs(dest)
        good = os.path.join(dest, "a [1].mp3")
        outside = os.path.join(self.tmp, "outside.mp3")
        for path in (good, outside):
            with open(path, "w") as fh:
                fh.write("x")
        r = self.runner(default={"rc": 0, "stdout": "%s\n%s\n/etc/passwd\n" % (good, outside), "stderr": ""})
        out = r.download(BC1, dest)
        self.assertEqual(out.data["files"], [good])
        argv = self.spawns()[0]
        self.assertEqual(argv[argv.index("-P") + 1], os.path.abspath(dest))
        self.assertEqual(argv[argv.index("--print") + 1], "after_move:filepath")
        self.assertIn("--no-playlist", argv)

    def test_download_guards(self):
        r = self.runner()
        for tpl in ("../x.%(ext)s", "a/b.%(ext)s", "a\\b", "x\x00y"):
            self.assertEqual(r.download(BC1, self.tmp, template=tpl).code, "bad_request")
        ro = os.path.join(self.tmp, "ro")
        os.makedirs(ro)
        os.chmod(ro, stat.S_IREAD | stat.S_IEXEC)
        self.addCleanup(os.chmod, ro, 0o755)
        if os.geteuid() != 0:  # root ignores permission bits
            self.assertEqual(r.download(BC1, ro).code, "disk")
        self.assertEqual(self.spawns(), [])

    def test_successful_exit_with_no_file_is_not_success(self):
        out = self.runner(default={"rc": 0, "stdout": "", "stderr": ""}).download(BC1, os.path.join(self.tmp, "d"))
        self.assertEqual(out.code, "bad_output")

    def test_youtube_playlist_download_is_paced_and_charged(self):
        r = self.runner(budgets={"youtube": tg.Budget(limit=240, clock=Clock())},
                        default={"rc": 1, "stdout": "", "stderr": ""})
        r.download("https://www.youtube.com/playlist?list=PLx", os.path.join(self.tmp, "d"), playlist=True)
        argv = self.spawns()[0]
        self.assertEqual(argv[argv.index("--sleep-interval") + 1], "5")  # wiki: 5-10 s between downloads
        self.assertEqual(argv[argv.index("--max-sleep-interval") + 1], "10")
        self.assertIn("--yes-playlist", argv)
        self.assertGreaterEqual(r.budgets["youtube"].used(), 10)  # an album is many videos, not one
        self.runner()._base_args("youtube")
        self.assertNotIn("--sleep-interval", self.runner()._base_args("youtube", heavy=True))

    # ---- previews and media 403s

    def test_youtube_previews_are_refused_before_anything_runs(self):
        r = self.runner(budgets={"youtube": tg.Budget(limit=240, clock=Clock())})
        out = r.preview(YT1, os.path.join(self.tmp, "p"))
        self.assertEqual(out.code, "preview_unsupported")
        self.assertEqual(self.spawns(), [])  # nothing spawned...
        self.assertEqual(r.budgets["youtube"].used(), 0)  # ...and nothing charged to the YouTube budget

    def test_other_sources_still_preview_with_the_128k_selector(self):
        d = os.path.join(self.tmp, "p")
        os.makedirs(d)
        f = os.path.join(d, "t.mp3")
        with open(f, "w") as fh:
            fh.write("x")
        r = self.runner(default={"rc": 0, "stdout": f + "\n", "stderr": ""})
        self.assertTrue(r.preview(BC1, d).ok)
        self.assertTrue(r.preview(SC1, d).ok)
        for argv in self.spawns():
            self.assertEqual(argv[argv.index("-f") + 1], tg.PREVIEW_FORMAT)
            self.assertEqual(argv[argv.index("-S") + 1], tg.PREVIEW_SORT)

    def test_preview_sources_can_be_re_enabled(self):
        self.assertEqual(self.runner().preview_sources, ("soundcloud", "bandcamp"))
        self.assertEqual(self.runner(preview_sources=("youtube", "bandcamp")).preview_sources, ("youtube", "bandcamp"))
        os.environ["TG_PREVIEW_SOURCES"] = "youtube, soundcloud ,bandcamp"
        self.addCleanup(os.environ.pop, "TG_PREVIEW_SOURCES", None)
        self.assertEqual(self.runner().preview_sources, ("youtube", "soundcloud", "bandcamp"))

    def test_preview_selector_picks_the_stream_closest_to_128k_on_every_source(self):
        try:
            import yt_dlp
        except ImportError:
            self.skipTest("yt_dlp is not importable by this python")

        def mk(rows):
            return [{"format_id": i, "ext": e, "acodec": c, "vcodec": "none", "abr": a, "url": "http://x/%s" % i,
                     "protocol": "https"} for i, e, c, a in rows]

        def pick(rows, fmt, sort=None):
            opts = {"format": fmt, "quiet": True, "simulate": True}
            if sort:
                opts["format_sort"] = [sort]
            info = yt_dlp.YoutubeDL(opts).process_ie_result(
                {"id": "x", "title": "t", "formats": mk(rows), "extractor": "x", "webpage_url": "http://x"},
                download=False)
            return info["format_id"]
        # Real itags/bitrates captured from one YouTube video, and the SoundCloud/Bandcamp sets seen earlier.
        youtube = (("139", "m4a", "mp4a.40.5", 48.8), ("249", "webm", "opus", 57.3), ("250", "webm", "opus", 74.1),
                   ("140", "m4a", "mp4a.40.2", 129.5), ("251", "webm", "opus", 143.2))
        soundcloud = (("hls_mp3", "mp3", "mp3", 128), ("hls_aac_96k", "m4a", "mp4a.40.2", 96),
                      ("hls_aac_160k", "m4a", "mp4a.40.2", 160))
        bandcamp = (("mp3-128", "mp3", "mp3", 128),)
        # The trap: a cap does NOT mean "closest to the cap" - codec is ranked above bitrate.
        self.assertEqual(pick(youtube, "bestaudio[abr<=128]/bestaudio"), "250")  # opus@74 beats aac@129.5
        self.assertEqual(pick(soundcloud, "bestaudio[abr<=140]/bestaudio"), "hls_aac_96k")  # aac@96 beats mp3@128
        # The fix:
        for rows, want in ((youtube, "140"), (soundcloud, "hls_mp3"), (bandcamp, "mp3-128")):
            self.assertEqual(pick(rows, tg.PREVIEW_FORMAT, tg.PREVIEW_SORT), want)
        self.assertEqual(pick(soundcloud, tg.DOWNLOAD_FORMAT), "hls_aac_160k")  # real downloads still get the best

    def test_preview_passes_the_sort_to_yt_dlp(self):
        d = os.path.join(self.tmp, "p")
        os.makedirs(d)
        f = os.path.join(d, "t.mp3")
        with open(f, "w") as fh:
            fh.write("x")
        self.runner(default={"rc": 0, "stdout": f + "\n", "stderr": ""}).preview(BC1, d)
        argv = self.spawns()[0]
        self.assertEqual(argv[argv.index("-f") + 1], tg.PREVIEW_FORMAT)
        self.assertEqual(argv[argv.index("-S") + 1], "abr~128")

    def test_youtube_media_403_stops_the_requests_but_bandcamp_media_403_does_not(self):
        r = self.runner(default={"rc": 1, "stdout": "", "stderr": CAPTURED_MEDIA_403})
        dest = os.path.join(self.tmp, "d")
        self.assertEqual(r.download(YT1, dest).code, "media_forbidden")
        self.assertEqual(r.download(YT2, dest).code, "media_forbidden")
        self.assertEqual(r.download(YT3, dest).code, "circuit_open")  # every download would 403: stop asking
        yt_spawns = len(self.spawns())
        self.assertEqual(yt_spawns, 2)
        for i in range(4):  # a stale Bandcamp stream URL is a one-off, so it must never pause Bandcamp
            self.assertEqual(r.download("https://a.bandcamp.com/track/t%d" % i, dest).code, "media_forbidden")
        self.assertEqual(len(self.spawns()), yt_spawns + 4)

    def test_force_ipv4_is_opt_in(self):
        self.assertNotIn("--force-ipv4", self.runner()._base_args("youtube"))
        self.assertIn("--force-ipv4", self.runner(force_ipv4=True)._base_args("youtube"))
        os.environ["TG_FORCE_IPV4"] = "1"
        self.addCleanup(os.environ.pop, "TG_FORCE_IPV4", None)
        self.assertIn("--force-ipv4", self.runner()._base_args("soundcloud"))

    # ---- robustness found in self-review

    def test_cache_hits_are_independent_copies(self):
        r = self.runner(default={"rc": 0, "stdout": json.dumps({"title": "T", "formats": [1, 2]}), "stderr": ""})
        first = r.extract(SC1)
        first.data["formats"].append("POISON")
        first.warnings.append("x")
        second = r.extract(SC1)
        self.assertTrue(second.cached)
        self.assertEqual(second.data["formats"], [1, 2])  # the caller's mutation did not leak into the cache
        self.assertEqual(second.warnings, [])

    def test_unexecutable_yt_dlp_is_tool_missing_not_a_crash(self):
        r = self.runner()
        os.chmod(self.fake, 0o644)  # present, but no longer runnable
        out = r.extract(SC1)
        self.assertEqual(out.code, "tool_missing")
        self.assertIn("cannot run", out.message)

    def test_concurrent_identical_requests_share_one_run(self):
        r = self.runner(default={"rc": 0, "stdout": json.dumps({"title": "T"}), "stderr": "", "sleep": 0.6})
        results = []
        threads = [threading.Thread(target=lambda: results.append(r.extract(YT1, priority="interactive")))
                   for _ in range(4)]
        [th.start() for th in threads]
        [th.join() for th in threads]
        self.assertEqual(len(self.spawns()), 1)  # four callers, one request to the host
        self.assertEqual(sorted(x.cached for x in results), [False, True, True, True])
        self.assertTrue(all(x.ok for x in results))
        self.assertEqual(r._flight, {})  # no leaked locks

    def test_different_urls_are_not_serialised(self):
        r = self.runner(default={"rc": 0, "stdout": json.dumps({"title": "T"}), "stderr": "", "sleep": 0.5})
        t0 = time.time()
        ts = [threading.Thread(target=r.extract, args=("https://artist.bandcamp.com/track/t%d" % i,)) for i in range(3)]
        [th.start() for th in ts]
        [th.join() for th in ts]
        self.assertLess(time.time() - t0, 1.2)  # ran in parallel, not 3 x 0.5 s

    def test_a_failure_is_not_shared_as_success_and_waiters_retry(self):
        r = self.runner(queue=[{"rc": 1, "stdout": "null", "stderr": "ERROR: [x] y: something odd\n", "sleep": 0.3}],
                        default=OK)
        results = []
        ts = [threading.Thread(target=lambda: results.append(r.extract(SC1))) for _ in range(2)]
        [th.start() for th in ts]
        [th.join() for th in ts]
        self.assertEqual(sorted(x.ok for x in results), [False, True])  # transient failure was not cached for the waiter

    def test_unsupported_js_runtime_setting_is_reported_not_applied_to_deno(self):
        bindir = os.path.join(self.tmp, "b")
        os.makedirs(bindir)
        deno = os.path.join(bindir, "deno")
        with open(deno, "w") as fh:
            fh.write("#!/bin/sh\necho 'deno 2.9.9'\n")
        os.chmod(deno, 0o755)
        os.environ["TG_JS_RUNTIME"] = "quickjs:/usr/bin/quickjs"
        self.addCleanup(os.environ.pop, "TG_JS_RUNTIME", None)
        problems = []
        js = tg.Tools._pick_js(problems, (bindir,), "/nonexistent")
        self.assertEqual(js[1], deno)  # NOT /usr/bin/quickjs masquerading as deno
        self.assertTrue(any("not a runtime this module supports" in p for p in problems))

    def test_bad_n_is_a_clean_error(self):
        self.assertEqual(self.runner().search("youtube", "q", "lots").code, "bad_request")

    # ---- introspection

    def test_capabilities_and_status(self):
        r = self.runner()
        caps = r.capabilities()
        self.assertEqual(caps["version"], "2026.12.12")
        self.assertIn("yt_dlp_ejs", caps["libs"])
        argv = [c for c in self.calls() if "-v" in c][0]
        self.assertIn("deno:/opt/x/deno", argv)  # the probe reflects the real runtime configuration
        st = r.status(deep=True)
        self.assertEqual(st["tools"]["js_runtime"]["name"], "deno")
        self.assertIn("budget", st)
        self.assertIn("cookies", st)
        json.dumps(st, default=str)  # must be serialisable for /diag

    def test_status_never_leaks_cookie_values(self):
        ck = os.path.join(self.tmp, "c.txt")
        with open(ck, "w") as fh:
            fh.write("# Netscape HTTP Cookie File\n" + CookieTests.line(val="TOPSECRET"))
        os.chmod(ck, 0o600)
        self.assertNotIn("TOPSECRET", json.dumps(self.runner(cookies=ck).status(), default=str))


def _their_validator():
    """The app's own contract checker (test/validate_contract.py), imported so the helpers are held to the
    same rules the UI relies on rather than to my reading of them."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "test", "validate_contract.py")
    if not os.path.isfile(path):
        return None
    spec = importlib.util.spec_from_file_location("validate_contract", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ALL_CODES = sorted({r[0] for r in tg.ERROR_RULES} | {"timeout", "tool_missing", "circuit_open", "budget_exhausted",
                                                     "bad_output", "bad_request", "unknown", "preview_unsupported"})


class GlueTests(unittest.TestCase):
    # Real formats captured from one YouTube video; abr values are what yt-dlp reported.
    YT_INFO = {"upload_date": "20070502", "duration": 160, "formats": [
        {"format_id": "139", "vcodec": "none", "acodec": "mp4a.40.5", "abr": 48.8, "ext": "m4a"},
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 129.5, "ext": "m4a", "asr": 44100},
        {"format_id": "251", "vcodec": "none", "acodec": "opus", "abr": 143.2, "ext": "webm", "asr": 48000},
        {"format_id": "18", "vcodec": "avc1", "acodec": "mp4a.40.2", "abr": 96, "ext": "mp4"}]}

    @staticmethod
    def fail(code, family="youtube", **kw):
        return tg.Outcome.fail(code, "yt-dlp said: ERROR: [youtube] x /Users/me/secret/path", family=family, **kw)

    def test_probe_resolves_to_the_best_audio_only_format(self):
        r = tg.probe_result(tg.Outcome(True, data=self.YT_INFO))
        self.assertEqual((r["state"], r["acodec"], r["ext"], r["label"]), ("resolved", "opus", "webm", "GOOD"))
        self.assertEqual(r["abr"], 143.2)  # the muxed video format's audio (abr 96) is not considered
        self.assertEqual((r["upload_date"], r["available"]), ("20070502", True))

    def test_a_youtube_block_has_exactly_the_shape_the_contract_demands(self):
        for code in ("bot_check", "rate_limited", "circuit_open"):
            r = tg.probe_result(self.fail(code, retry_after=540))
            self.assertEqual((r["state"], r["error"], r["code"], r["available"]), ("error", "bot_check", "bot_check", False))
            self.assertEqual(r["retry_after"], 540)

    def test_only_unavailable_and_unsupported_disable_a_row(self):
        for code in ("drm", "no_formats", "unavailable", "not_found", "age_restricted", "geo_blocked", "private_or_login"):
            self.assertEqual(tg.probe_result(self.fail(code))["code"], "unavailable", code)
        self.assertEqual(tg.probe_result(self.fail("unsupported_url"))["code"], "unsupported")
        for code in ("network", "timeout", "dns_error", "tls_error"):
            r = tg.probe_result(self.fail(code))
            self.assertEqual(r["code"], "network", code)
            self.assertNotIn("available", r)  # "couldn't check" - must stay pickable
        for code in ("budget_exhausted", "media_forbidden", "unknown", "ffmpeg_missing", "disk"):
            self.assertEqual(tg.probe_result(self.fail(code))["code"], "other", code)

    def test_a_block_from_another_source_is_never_called_a_youtube_bot_check(self):
        for fam in ("bandcamp", "soundcloud"):
            out = self.fail("circuit_open", family=fam, retry_after=60)
            self.assertEqual(tg.contract_code(out), "network")
            self.assertNotIn("YouTube", tg.plain_message(out))

    def test_messages_never_carry_internals(self):
        for code in ALL_CODES:
            msg = tg.plain_message(self.fail(code))
            self.assertLessEqual(len(msg), 200, code)
            for bad in ("ERROR:", "Traceback", "/Users/", "/opt/", "/Volumes/", "yt-dlp", "[youtube]"):
                self.assertNotIn(bad, msg, code)
            self.assertTrue(msg.strip())

    def test_everything_passes_their_validator(self):
        v = _their_validator()
        if v is None:
            self.skipTest("test/validate_contract.py not present")
        now = time.time()
        # message rules apply to every answer the phone can receive
        for code in ALL_CODES:
            before = len(v.problems)
            v.check_message("msg[%s]" % code, tg.probe_result(self.fail(code, retry_after=30))["message"])
            self.assertEqual(v.problems[before:], [], code)
        # jobs, in every outcome the worker can produce
        jobs = []
        for i, out in enumerate([tg.Outcome(True, data={"files": ["/Users/me/Music/a [1].mp3"]})] +
                                [self.fail(c, retry_after=120 if c in ("bot_check", "circuit_open") else 0)
                                 for c in ALL_CODES]):
            u = tg.job_update(out, now)
            jobs.append(u)
            job = {"id": "j%d" % i, "url": "https://www.youtube.com/watch?v=x", "source": "youtube", "title": "t",
                   "added_at": now, "updated_at": now, "attempts": 1, "state": u["state"], "code": u["code"],
                   "message": u["message"], "files": u["files"]}
            if u["next_try_at"]:
                job["next_try_at"] = u["next_try_at"]
            before = len(v.problems)
            v.check_job(i, job)
            self.assertEqual(v.problems[before:], [], (out.code, u))
        self.assertEqual(jobs[0]["files"], ["a [1].mp3"])  # names, never paths
        self.assertEqual(jobs[0]["state"], "done")

    def test_job_states(self):
        now = 1_000_000
        held = tg.job_update(self.fail("circuit_open", retry_after=540), now)
        self.assertEqual((held["state"], held["code"], held["next_try_at"]), ("waiting", "bot_check", now + 540))
        retry = tg.job_update(self.fail("network", retryable=True), now)  # transient, no hint: default back-off
        self.assertEqual((retry["state"], retry["next_try_at"]), ("waiting", now + 300))
        for code in ("drm", "unsupported_url", "disk"):  # waiting would not help
            f = tg.job_update(self.fail(code), now)
            self.assertEqual((f["state"], f["next_try_at"]), ("failed", None), code)

    def test_pause_object_follows_the_breaker(self):
        v = _their_validator()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        clock = Clock()
        r = tg.Runner(tools=tg.Tools(), state_dir=tmp, cookies="",
                      breaker=tg.Breaker(threshold=2, base=600, clock=clock, path=os.path.join(tmp, "b.json")))
        self.assertIsNone(tg.pause_info(r, clock()))
        r.breaker.record("youtube", False, True, "bot_check")
        r.breaker.record("youtube", False, True, "bot_check")
        clock.advance(30)
        p = tg.pause_info(r, clock())
        self.assertEqual((p["code"], p["source"]), ("bot_check", "youtube"))
        self.assertEqual(p["next_try_at"], int(clock() + 570))
        self.assertEqual(p["since"], int(clock() - 30))  # when the episode began, not "now"
        if v:
            before = len(v.problems)
            v.check_pause("pause", p)
            self.assertEqual(v.problems[before:], [])
        r.breaker.record("youtube", True)
        self.assertIsNone(tg.pause_info(r, clock()))  # closed again

    def test_a_search_breaker_does_not_count_as_a_pause(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        r = tg.Runner(tools=tg.Tools(), state_dir=tmp, cookies="")
        for _ in range(2):
            r.breaker.record("youtube:search", False, True, "rate_limited")
        self.assertIsNone(tg.pause_info(r))  # searching can be paused while downloads are fine

    def test_http_status_mapping(self):
        self.assertEqual(tg.http_status(tg.Outcome(True)), 200)
        for code, want in (("bot_check", 503), ("circuit_open", 503), ("budget_exhausted", 503), ("drm", 422),
                           ("not_found", 404), ("bad_request", 400), ("timeout", 504), ("tls_error", 502),
                           ("something_new", 502)):
            self.assertEqual(tg.http_status(tg.Outcome.fail(code)), want, code)

    def test_quality_label_cares_about_the_codec(self):
        self.assertEqual(tg.quality_label(None, "flac"), "LOSSLESS")
        self.assertEqual([tg.quality_label(a, "opus") for a in (192, 160, 143, 128, 100, 96, 70)],
                         ["HIGH", "HIGH", "GOOD", "GOOD", "OK", "OK", "LOW"])
        self.assertEqual(tg.quality_label(None, "mp3"), "OK")

    def test_upload_date_from_timestamp_or_field(self):
        self.assertEqual(tg.upload_date_of({"upload_date": "20180527"}), "20180527")
        self.assertEqual(tg.upload_date_of({"timestamp": 1527456396}), "20180527")  # flat SoundCloud entry
        self.assertEqual(tg.upload_date_of({"upload_date": "garbage", "release_timestamp": 717033600}), "19920921")
        self.assertIsNone(tg.upload_date_of({}))


class OutcomeTests(unittest.TestCase):
    def test_as_dict_hides_internals_unless_debug(self):
        o = tg.Outcome.fail("bot_check", "x", stderr_tail="SECRET PATH /Users/x", family="youtube")
        self.assertNotIn("stderr_tail", o.as_dict())
        self.assertIn("stderr_tail", o.as_dict(debug=True))
        json.dumps(o.as_dict(debug=True))

    def test_copy_is_independent(self):
        o = tg.Outcome(True, data=[1], meta={"a": 1})
        c = o.copy(cached=True)
        self.assertTrue(c.cached)
        self.assertFalse(o.cached)

    def test_every_code_has_a_hint(self):
        codes = {r[0] for r in tg.ERROR_RULES} | {c for c, _ in tg.CONTRIBUTING_RULES}
        codes |= {"timeout", "tool_missing", "circuit_open", "budget_exhausted", "bad_output", "bad_request",
                  "unknown", "tls_error", "preview_unsupported", "media_forbidden"}
        self.assertEqual([c for c in sorted(codes) if c not in tg.HINTS], [])


class DoctorTests(unittest.TestCase):
    def setUp(self):
        import plistlib
        import tg_doctor
        self.d, self.plistlib = tg_doctor, plistlib
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_install_method_detection_picks_the_right_upgrade_path(self):
        d = self.d
        script = os.path.join(self.tmp, "yt-dlp")
        with open(script, "w") as fh:
            fh.write("#!/opt/anaconda3/bin/python3.11\n")
        os.chmod(script, 0o755)
        m = d.install_method(script, "pip")
        self.assertEqual(m["interpreter"], "/opt/anaconda3/bin/python3.11")  # the command must target THIS interpreter
        self.assertEqual(d.upgrade_commands(m, True),
                         ["/opt/anaconda3/bin/python3.11 -m pip install -U 'yt-dlp[default,curl-cffi]'"])
        self.assertEqual(d.upgrade_commands({"kind": "official-binary"}, True), ["yt-dlp -U"])
        self.assertEqual(d.upgrade_commands({"kind": "pipx"}, False), ["pipx upgrade yt-dlp"])
        self.assertIn("pipx install --force", d.upgrade_commands({"kind": "pipx"}, True)[0])
        conda_bin = os.path.join(self.tmp, "anaconda3", "bin")
        os.makedirs(conda_bin)
        in_conda = os.path.join(conda_bin, "yt-dlp")
        with open(in_conda, "w") as fh:
            fh.write("binary")
        self.assertEqual(d.install_method(in_conda, "pip")["kind"], "conda")  # decided by where it lives
        self.assertEqual(m["kind"], "pip")  # a conda *interpreter* in the shebang still means "pip install"
        plain = os.path.join(self.tmp, "yt2")
        with open(plain, "w") as fh:
            fh.write("binary")
        self.assertEqual(d.install_method(plain, "darwin_exe")["kind"], "official-binary")

    def test_redact_hides_proxy_credentials(self):
        self.assertEqual(self.d.redact("http://user:hunter2@proxy:8080"), "http://***@proxy:8080")
        self.assertEqual(self.d.redact("http://proxy:8080"), "http://proxy:8080")

    def test_plist_environment_is_read_without_a_hardcoded_label(self):
        path = os.path.join(self.tmp, "x-downie-webhook.plist")
        with open(path, "wb") as fh:
            self.plistlib.dump({"Label": "com.example.hook",
                                "EnvironmentVariables": {"TG_COOKIES": "/c.txt", "PATH": "/usr/bin"}}, fh)
        data = self.d.load_plist(self.d.find_plist(path))
        self.assertEqual(data["Label"], "com.example.hook")
        self.assertEqual(self.d.service_env_from(data), {"TG_COOKIES": "/c.txt", "PATH": "/usr/bin"})
        self.assertEqual(self.d.load_plist(os.path.join(self.tmp, "nope.plist")), {})
        self.assertIsNone(self.d.find_plist(os.path.join(self.tmp, "nope.plist")))

    def test_report_separates_commands_from_human_steps(self):
        rep = self.d.Report()
        rep.facts["label"] = "com.example.hook"
        rep.fix(1, "Do a thing", ["brew install deno", "# note: not a command"], "because", steps=["click the button"])
        rep.fix(1, "Do a thing", ["duplicate title is ignored"])
        out = self.d.render(rep)
        self.assertIn("$ brew install deno", out)
        self.assertNotIn("$ # note", out)
        self.assertIn("- click the button", out)
        self.assertNotIn("duplicate title", out)
        self.assertIn("kickstart -k gui/$(id -u)/com.example.hook", out)


# -------------------------------------------------------------------------- live

@unittest.skipUnless(LIVE, "set TG_LIVE=1 to run tests against the real services")
class LiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        os.environ["TG_STATE_DIR"] = cls.tmp
        cls.r = tg.Runner()
        if not cls.r.tools.ytdlp:
            raise unittest.SkipTest("yt-dlp not installed")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def test_bandcamp_search_kinds(self):
        for kind in ("track", "album", "artist"):
            out = self.r.bandcamp_search("boards of canada", kind, 5)
            self.assertTrue(out.ok, out.message)
            self.assertTrue(out.data, kind)
            self.assertTrue(all(x["kind"] == kind and tg.host_family(x["url"]) == "bandcamp" for x in out.data))

    def test_bandcamp_extract_and_download(self):
        url = self.r.bandcamp_search("boards of canada", "track", 3).data[0]["url"]
        info = self.r.extract(url)
        self.assertTrue(info.ok, info.message)
        self.assertTrue(any(f.get("abr") for f in info.data["formats"]))
        out = self.r.preview(url, os.path.join(self.tmp, "p"))
        self.assertTrue(out.ok, out.message)
        self.assertTrue(os.path.getsize(out.data["files"][0]) > 10_000)

    def test_soundcloud_label_query_reports_what_was_dropped(self):
        out = self.r.search("soundcloud", "boards of canada", 6)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(len(out.data) + out.meta["dropped"], 6)
        if out.meta["dropped"]:
            self.assertEqual(set(out.meta["error_codes"]), {"drm"})

    def test_soundcloud_drm_track_is_detected_by_extraction(self):
        out = self.r.extract("https://soundcloud.com/boardsofcanada/naraka")
        self.assertEqual(out.code, "drm")

    def test_youtube_flat_search(self):
        out = self.r.search("youtube", "radiohead creep", 5)
        self.assertTrue(out.ok, out.message)
        self.assertTrue(all(e.get("id") for e in out.data))

    def test_youtube_extract_either_works_or_is_classified(self):
        out = self.r.extract("https://www.youtube.com/watch?v=aqz-KE-bpKQ", priority="interactive")
        self.assertIn(out.code, {"ok", "bot_check", "rate_limited", "circuit_open"},
                      "unexpected YouTube failure: %s / %s" % (out.code, out.message))
        if not out.ok:
            self.assertTrue(out.hint)


if __name__ == "__main__":
    unittest.main(verbosity=2)
