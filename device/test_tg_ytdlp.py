#!/usr/bin/env python3
"""Tests for tg_ytdlp.

    python3 device/test_tg_ytdlp.py            # offline: fake yt-dlp, fixtures, fake clocks
    TG_LIVE=1 python3 device/test_tg_ytdlp.py  # also hit the real services (needs network + yt-dlp)

Fixture provenance matters for error text, so each fixture says which it is:
  CAPTURED - stderr copied from a real yt-dlp 2026.12.12 run
  DERIVED  - text taken from yt-dlp's source (we could not provoke it for real)
"""
import errno
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_ytdlp as tg  # noqa: E402

LIVE = os.environ.get("TG_LIVE") == "1"
DEVICE_DIR = os.path.dirname(os.path.abspath(__file__))

_PATCHES = []
_HOME = ""


def setUpModule():
    """Hermetic: no TG_* setting from the shell, and a private HOME so no real LaunchAgent plist can be found."""
    global _HOME
    _HOME = tempfile.mkdtemp(prefix="tgy-")
    env = {k: v for k, v in os.environ.items() if not k.startswith("TG_")}
    env["HOME"] = _HOME
    _PATCHES.append(mock.patch.dict(os.environ, env, clear=True))
    for p in _PATCHES:
        p.start()


def tearDownModule():
    for p in reversed(_PATCHES):
        p.stop()
    shutil.rmtree(_HOME, ignore_errors=True)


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
CAPTURED_STALE_LOGIN = (  # YouTube clearing a logged-in session mid-run: the warning repeats, then the bot check
    "WARNING: [youtube] The provided YouTube account cookies are no longer valid. They have likely been rotated in "
    "the browser as a security measure. For tips on how to effectively export YouTube cookies, refer to  "
    "https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies .\n"
    "ERROR: [youtube] jNQXAC9IVRw: Sign in to confirm you\u2019re not a bot. This helps protect our community. Use "
    "--cookies-from-browser or --cookies for the authentication.\n")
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

    def test_a_rotated_login_is_named_alongside_the_bot_check(self):
        info = tg.classify(CAPTURED_STALE_LOGIN)
        self.assertEqual(info.code, "bot_check")  # the failure is still the bot check...
        self.assertIn("cookies_invalid", info.contributing)  # ...but the reason is the dead login
        self.assertIn("tg_login.py", info.hint)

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


ECHO_REJECT = ("ERROR: invalid Netscape format cookies file '/state/cookies-run-1-x/cookies.txt': "
               "'youtube.com\tTRUE\t/\tTRUE\t4102444800\tSAPISID\tLEAK-VALUE-123'\n")
ECHO_SKIP = ("WARNING: skipping cookie file entry due to invalid length/expires: "
             "'.youtube.com\tTRUE\t/\tTRUE\tabc\tSAPISID\tLEAK-VALUE-123'\n")
ECHO_HEADER = "ERROR: '/state/c.txt' does not look like a Netscape format cookies file\n"


class ScrubTests(unittest.TestCase):
    """yt-dlp prints whole cookie rows - values included - when it rejects a cookies file."""

    def test_a_rejected_file_becomes_its_own_code_and_leaks_nothing(self):
        for text in (ECHO_REJECT, ECHO_HEADER, ECHO_SKIP + ECHO_REJECT):
            info = tg.classify(text)
            self.assertEqual(info.code, "cookies_file_invalid", text)
            self.assertNotIn("LEAK", info.message)
            self.assertNotIn("LEAK", tg.scrub(text))
            self.assertFalse(info.retryable or info.blocks)
            self.assertIn("tg_login.py", tg.HINTS["cookies_file_invalid"])
        self.assertEqual(tg.error_counts(ECHO_REJECT), {"cookies_file_invalid": 1})

    def test_a_skipped_row_warning_does_not_hide_the_real_error(self):
        info = tg.classify(ECHO_SKIP + CAPTURED_BOT_CHECK)
        self.assertEqual(info.code, "bot_check")
        self.assertNotIn("LEAK", info.message + " ".join(info.contributing))
        self.assertEqual(tg.contributing_warnings(ECHO_SKIP), [])

    def test_ordinary_output_passes_through_untouched(self):
        text = CAPTURED_BOT_CHECK.replace("\x1b", "")
        self.assertEqual(tg.scrub(text).strip(), text.strip())
        self.assertEqual(tg.scrub(None), "")
        self.assertEqual(tg.scrub("\x1b[0;31mERROR:\x1b[0m boom").strip(), "ERROR: boom")  # colour codes go

    def test_redact_masks_credentials_with_or_without_a_scheme(self):
        for given, want in (("http://user:hunter2@proxy:8080", "http://***@proxy:8080"),
                            ("socks5://u:p@h:1080", "socks5://***@h:1080"),
                            ("user:hunter2@proxy.example:3128", "***@proxy.example:3128"),
                            ("http://proxy:8080", "http://proxy:8080"), ("direct", "direct"), ("inherit", "inherit"),
                            ("https://example.com/a:b@c", "https://example.com/a:b@c"),
                            ("someone@example.com", "someone@example.com")):
            self.assertEqual(tg.redact(given), want, given)
        self.assertNotIn("hunter2", tg.redact("a=http://u:hunter2@x/ b=u2:hunter2@y:1"))
        for given, want in (("http://user:p@ss@proxy.example:3128", "http://***@proxy.example:3128"),
                            ("user:pa@ss@host:80", "***@host:80"),
                            ("http://h:80/x?mail=a@b.c", "http://h:80/x?mail=a@b.c")):
            self.assertEqual(tg.redact(given), want, given)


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


class BreakerReloadTests(unittest.TestCase):
    """tg_doctor --reset-breaker and tg_login clear a pause in the FILE; a running service must notice."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "breaker.json")
        self.clock = Clock()

    def tripped(self, key="youtube"):
        b = tg.Breaker(path=self.path, clock=self.clock)
        b.record(key, ok=False, blocking=True, code="bot_check")
        b.record(key, ok=False, blocking=True, code="bot_check")
        self.assertFalse(b.allow(key)[0])
        return b

    def test_a_reset_made_by_another_process_is_picked_up_without_a_restart(self):
        running = self.tripped()
        tg.Breaker(path=self.path, clock=self.clock).reset("youtube")  # what tg_login / --reset-breaker do
        self.assertTrue(running.allow("youtube")[0])
        running.record("youtube", ok=False, blocking=True, code="bot_check")  # one fresh block...
        self.assertTrue(running.allow("youtube")[0])  # ...is not two: its stale copy was not written back over the reset
        self.assertEqual(tg.Breaker(path=self.path).snapshot()["youtube"]["fails"], 1)

    def test_deleting_the_file_clears_every_pause(self):
        running = self.tripped()
        os.remove(self.path)
        self.assertTrue(running.allow("youtube")[0])
        self.assertEqual(running.snapshot(), {"youtube": running.snapshot()["youtube"]})  # (a fresh, closed entry)
        self.assertFalse(running.snapshot()["youtube"]["open"])

    def test_its_own_writes_are_not_mistaken_for_someone_elses(self):
        b = self.tripped()
        with mock.patch.object(b, "_load", wraps=b._load) as load:
            b.snapshot()
            b.allow("youtube")
            b.record("bandcamp", ok=True)
            b.snapshot()
        self.assertEqual(load.call_count, 0)

    def test_a_half_open_trial_survives_someone_elses_write(self):
        running = self.tripped()
        self.clock.advance(601)  # the pause is over: exactly ONE trial may go out
        self.assertTrue(running.allow("youtube")[0])
        self.assertFalse(running.allow("youtube")[0])
        tg.Breaker(path=self.path, clock=self.clock).record("soundcloud", ok=True)  # an unrelated write by another process
        self.assertFalse(running.allow("youtube")[0])  # still one trial at a time
        running.record("youtube", ok=False, blocking=True, code="bot_check")  # and when it is blocked...
        self.assertFalse(running.allow("youtube")[0])  # ...the circuit re-opens at once (it did not forget the trial)
        self.assertEqual(running.snapshot()["youtube"]["trips"], 2)

    def test_a_trial_the_other_process_closed_is_forgotten(self):
        running = self.tripped()
        self.clock.advance(601)
        self.assertTrue(running.allow("youtube")[0])
        tg.Breaker(path=self.path, clock=self.clock).reset("youtube")  # someone cleared the pause meanwhile
        self.assertTrue(running.allow("youtube")[0])
        self.assertTrue(running.allow("youtube")[0])  # no pause, so no trial to guard

    def test_the_reason_for_a_pause_is_remembered_with_it(self):
        b = self.tripped()
        self.assertFalse(b.snapshot()["youtube"]["expired"])
        b.mark_expired("youtube")
        self.assertTrue(tg.Breaker(path=self.path, clock=self.clock).snapshot()["youtube"]["expired"])  # a restart keeps it
        b.record("youtube", ok=True)  # a success ends the pause - and its reason
        self.assertFalse(tg.Breaker(path=self.path, clock=self.clock).snapshot()["youtube"]["expired"])
        b2 = self.tripped("bandcamp")
        b2.mark_expired("bandcamp")
        b2.reset("bandcamp")
        self.assertNotIn("bandcamp", tg.Breaker(path=self.path).snapshot())  # so does a reset

    def test_saving_says_whether_it_worked_and_leaves_no_temp_file(self):
        b = tg.Breaker(path=self.path, clock=self.clock)
        self.assertTrue(b.reset())
        with mock.patch.object(tg.os, "replace", side_effect=OSError(28, "No space left on device")):
            self.assertFalse(b.reset())
        self.assertEqual([f for f in os.listdir(self.tmp) if f.startswith(".breaker-")], [])
        self.assertTrue(tg.Breaker(clock=self.clock).reset())  # nothing to save: nothing to fail

    def test_reset_with_no_keys_clears_everything_and_other_keys_survive_a_keyed_reset(self):
        b = self.tripped()
        b.record("bandcamp", ok=False, blocking=True)
        b.record("bandcamp", ok=False, blocking=True)
        b.reset("youtube")
        snap = tg.Breaker(path=self.path, clock=self.clock).snapshot()
        self.assertNotIn("youtube", snap)
        self.assertTrue(snap["bandcamp"]["open"])
        b.reset()
        self.assertEqual(tg.Breaker(path=self.path).snapshot(), {})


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


def row(domain, name, val="v", exp=4102444800, path="/", http_only=False):
    """A well-formed cookies.txt row: 'include subdomains' agrees with the leading dot, as a real jar writes it."""
    return "\t".join([("#HttpOnly_" if http_only else "") + domain, "TRUE" if domain.startswith(".") else "FALSE",
                      path, "TRUE", str(exp), name, val]) + "\n"


# (what it is, cookie rows, does yt-dlp call this a logged-in YouTube session?)
AUTH_CASES = [
    ("the normal case", row(".youtube.com", "LOGIN_INFO", http_only=True) + row(".youtube.com", "SAPISID"), True),
    ("1PAPISID is enough", row(".youtube.com", "LOGIN_INFO") + row(".youtube.com", "__Secure-1PAPISID"), True),
    ("3PAPISID is enough", row(".youtube.com", "LOGIN_INFO") + row(".youtube.com", "__Secure-3PAPISID"), True),
    ("host-only www", row("www.youtube.com", "LOGIN_INFO") + row("www.youtube.com", "SAPISID"), True),
    ("host-only apex", row("youtube.com", "LOGIN_INFO") + row("youtube.com", "SAPISID"), True),
    ("session cookies (expiry 0)", row(".youtube.com", "LOGIN_INFO", exp=0) + row(".youtube.com", "SAPISID", exp=0), True),
    ("only LOGIN_INFO", row(".youtube.com", "LOGIN_INFO"), False),
    ("only SAPISID", row(".youtube.com", "SAPISID"), False),
    ("host-only music.youtube.com is not sent to www", row("music.youtube.com", "LOGIN_INFO") + row("music.youtube.com", "SAPISID"), False),
    ("SAPISID only on accounts.youtube.com", row(".youtube.com", "LOGIN_INFO") + row("accounts.youtube.com", "SAPISID"), False),
    ("LOGIN_INFO scoped to /watch", row(".youtube.com", "LOGIN_INFO", path="/watch") + row(".youtube.com", "SAPISID"), False),
    ("SAPISID scoped to /x", row(".youtube.com", "LOGIN_INFO") + row(".youtube.com", "SAPISID", path="/x"), False),
    ("an empty SAPISID is no sid", row(".youtube.com", "LOGIN_INFO") + row(".youtube.com", "SAPISID", val=""), False),
    ("an expired SAPISID", row(".youtube.com", "LOGIN_INFO") + row(".youtube.com", "SAPISID", exp=1000), False),
    ("an expired LOGIN_INFO", row(".youtube.com", "LOGIN_INFO", exp=1000) + row(".youtube.com", "SAPISID"), False),
    ("google-wide cookies", row(".google.com", "LOGIN_INFO") + row(".google.com", "SAPISID"), False),
]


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

    @classmethod
    def login(cls, **kw):  # the two halves yt-dlp requires to call a session "logged in"
        return (cls.line("#HttpOnly_.youtube.com", name="LOGIN_INFO", **kw) +
                cls.line(name="__Secure-3PAPISID", **kw))

    HDR = "# Netscape HTTP Cookie File\n"

    def test_a_real_login_is_authenticated_per_ytdlps_own_rule(self):
        r = tg.validate_cookie_file(self.write(self.HDR + self.login() + self.line(name="PREF")))
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["authenticated"])
        self.assertEqual(r["youtube_cookies"], 3)
        self.assertNotIn("SECRETVALUE", json.dumps(r))  # values are never read into the report

    def test_each_half_of_the_login_is_needed(self):
        for body, missing in ((self.line(name="LOGIN_INFO"), "one of SAPISID"),
                              (self.line(name="SAPISID"), "LOGIN_INFO"),
                              (self.line(name="PREF") + self.line(name="YSC"), "LOGIN_INFO")):
            r = tg.validate_cookie_file(self.write(self.HDR + body))
            self.assertFalse(r["ok"], body)
            self.assertFalse(r["authenticated"])
            self.assertIn(missing, " ".join(r["problems"]), body)

    def test_any_member_of_the_sapisid_family_counts(self):
        for name in ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"):
            r = tg.validate_cookie_file(self.write(self.HDR + self.line(name="LOGIN_INFO") + self.line(name=name)))
            self.assertTrue(r["authenticated"], name)

    def test_an_expired_half_is_no_login(self):
        r = tg.validate_cookie_file(self.write(self.HDR + self.line(name="LOGIN_INFO", exp=1000) + self.line(name="SAPISID")))
        self.assertFalse(r["authenticated"])
        r = tg.validate_cookie_file(self.write(self.HDR + self.line(name="LOGIN_INFO", exp=0) + self.line(name="SAPISID", exp=0)))
        self.assertTrue(r["authenticated"])  # session cookies (expiry 0) are valid for the life of the file

    def test_cookies_for_other_domains_never_count_and_are_flagged(self):
        r = tg.validate_cookie_file(self.write(self.HDR + self.line(".google.com", name="LOGIN_INFO") +
                                               self.line(".google.com", name="SAPISID")))
        self.assertFalse(r["authenticated"])  # Google-wide cookies don't log yt-dlp into YouTube
        r = tg.validate_cookie_file(self.write(self.HDR + self.login() + self.line(".example.com", name="x")))
        self.assertTrue(r["ok"])
        self.assertEqual(r["other_sites"], 1)
        self.assertTrue(any("1 other site" in w for w in r["warnings"]))
        self.assertNotIn("example.com", json.dumps(r))  # counted, never named: a browsing history does not belong in a report

    def test_each_structural_mistake_is_named(self):
        r = tg.validate_cookie_file(self.write(self.login()))
        self.assertIn("first line", r["problems"][0])
        self.assertNotIn("SECRETVALUE", json.dumps(r))  # a header-less file's first row (value and all) is not quoted back
        r = tg.validate_cookie_file(self.write(self.HDR + self.line(".example.com")))
        self.assertIn("no unexpired youtube.com cookies", r["problems"][0])
        r = tg.validate_cookie_file(self.write(self.HDR + self.line(exp=1000)))
        self.assertIn("expired", r["problems"][0])
        r = tg.validate_cookie_file(self.write(self.HDR + "just text\n"))
        self.assertIn("no cookie lines", r["problems"][0])
        r = tg.validate_cookie_file(os.path.join(self.tmp, "missing.txt"))
        self.assertIn("cannot read", r["problems"][0])

    def test_warnings(self):
        r = tg.validate_cookie_file(self.write("# HTTP Cookie File\n" + self.login(), mode=0o644))
        self.assertTrue(r["ok"])
        self.assertTrue(any("chmod 600" in w for w in r["warnings"]))
        r = tg.validate_cookie_file(self.write("# HTTP Cookie File\r\n" + self.login().replace("\n", "\r\n")))
        self.assertTrue(any("CRLF" in w for w in r["warnings"]))
        soon = time.time() + 5 * 86400
        r = tg.validate_cookie_file(self.write(self.HDR + self.login(exp=int(soon))))
        self.assertEqual(r["login_days_left"], 4)
        self.assertTrue(any("expires in" in w for w in r["warnings"]))

    def test_httponly_prefix_is_understood(self):
        e = tg.parse_netscape(self.HDR + self.line("#HttpOnly_.youtube.com", name="LOGIN_INFO"))
        self.assertEqual((e[0]["domain"], e[0]["http_only"], e[0]["name"]), (".youtube.com", True, "LOGIN_INFO"))

    def test_cdp_cookies_render_to_a_file_the_parser_and_rule_accept(self):
        cdp = [{"name": "LOGIN_INFO", "value": "a", "domain": ".youtube.com", "path": "/", "expires": 4102444800.5,
                "httpOnly": True, "secure": True},
               {"name": "SAPISID", "value": "b", "domain": ".youtube.com", "path": "/", "expires": 4102444800,
                "httpOnly": False, "secure": True},
               {"name": "SESS", "value": "c", "domain": "www.youtube.com", "path": "/x", "expires": -1, "session": True},
               {"name": "SID", "value": "SECRET-GOOGLE", "domain": ".google.com", "path": "/", "expires": 4102444800},
               {"name": "bad\tname", "value": "v", "domain": ".youtube.com", "path": "/", "expires": 1}]
        text = tg.to_netscape(cdp)
        self.assertNotIn("SECRET-GOOGLE", text)  # least privilege: yt-dlp never reads .google.com
        self.assertNotIn("bad", text)  # a cookie that can't be represented is dropped, not corrupted
        rows = {e["name"]: e for e in tg.parse_netscape(text)}
        self.assertEqual(set(rows), {"LOGIN_INFO", "SAPISID", "SESS"})
        self.assertTrue(rows["LOGIN_INFO"]["http_only"])
        self.assertEqual((rows["SESS"]["expires"], rows["SESS"]["include_subdomains"]), (0, False))
        self.assertTrue(rows["LOGIN_INFO"]["include_subdomains"])
        self.assertTrue(tg.auth_status(list(rows.values()))["authenticated"])
        self.assertTrue(tg.validate_cookie_file(self.write(text))["ok"])


    # ---- the rule, the loader, and what a report may say

    def test_the_auth_rule_gives_the_expected_verdict_for_every_case(self):
        for what, rows, want in AUTH_CASES:
            r = tg.validate_cookie_file(self.write(self.HDR + rows))
            self.assertEqual(r["authenticated"], want, what)

    def test_the_auth_rule_agrees_with_ytdlps_own_for_every_case(self):
        try:
            from yt_dlp import YoutubeDL
        except Exception:
            self.skipTest("yt-dlp is not importable here (it needs Python 3.11+): nothing to compare with")
        extra = [("an empty LOGIN_INFO is still present", row(".youtube.com", "LOGIN_INFO", val="") + row(".youtube.com", "SAPISID"))]
        for i, (what, rows) in enumerate([(w, r) for w, r, _ in AUTH_CASES] + extra):
            path = self.write(self.HDR + rows, name="diff%d.txt" % i)
            with YoutubeDL({"cookiefile": path, "quiet": True, "no_warnings": True}) as ydl:
                real = bool(ydl.get_info_extractor("Youtube")._has_auth_cookies)
            ours = tg.auth_status(tg.parse_netscape(self.HDR + rows))["authenticated"]
            self.assertEqual(ours, real, "%s: we say %s, yt-dlp says %s" % (what, ours, real))

    def test_a_row_yt_dlp_would_reject_is_a_problem_and_is_never_quoted(self):
        bad = "youtube.com\tTRUE\t/\tTRUE\t4102444800\tSAPISID\tLEAK-VALUE-123\n"  # no dot, yet "include subdomains"
        r = tg.validate_cookie_file(self.write(self.HDR + self.login() + bad))
        self.assertFalse(r["ok"])
        self.assertTrue(any("include subdomains" in pr for pr in r["problems"]), r["problems"])
        self.assertNotIn("LEAK", json.dumps(r))
        flip = ".youtube.com\tFALSE\t/\tTRUE\t4102444800\tPREF\tLEAK-VALUE-123\n"  # dot, yet "host only"
        self.assertFalse(tg.validate_cookie_file(self.write(self.HDR + self.login() + flip))["ok"])

    def test_the_flag_is_compared_exactly_as_ytdlps_loader_does(self):
        dotted_true = ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tPREF\tv\n"
        dotted_lower = ".youtube.com\ttrue\t/\tTRUE\t4102444800\tPREF\tv\n"  # the loader: 'true' != 'TRUE' -> host-only
        bare_lower = "youtube.com\ttrue\t/\tTRUE\t4102444800\tPREF\tv\n"  # ... which is consistent with no leading dot
        cases = ((dotted_true, True), (dotted_lower, False), (bare_lower, True))
        for row_text, fine in cases:
            r = tg.validate_cookie_file(self.write(self.HDR + self.login() + row_text))
            self.assertEqual(r["ok"], fine, row_text)
        try:
            from yt_dlp.cookies import YoutubeDLCookieJar
        except Exception:
            return
        for row_text, fine in cases:  # and the real loader agrees on each of them
            path = self.write(self.HDR + self.login() + row_text, name="loader.txt")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # (CPython prints "http.cookiejar bug!" when it refuses a row)
                try:
                    YoutubeDLCookieJar(path).load(ignore_discard=True, ignore_expires=True)
                    loaded = True
                except Exception:
                    loaded = False
            self.assertEqual(loaded, fine, row_text)

    def test_lines_end_where_the_loader_says_they_end(self):
        # a value holding U+2028 / \x0b / \x85 is one line to yt-dlp's loader (only \n, \r and \r\n end a line)
        odd = ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tPREF\ta\u2028b\x0bc\x85d\n"
        text = self.HDR + self.login() + odd
        self.assertTrue(tg._jar_is_whole(text.encode("utf-8")))
        self.assertEqual({e["name"] for e in tg.parse_netscape(text)}, {"LOGIN_INFO", "__Secure-3PAPISID", "PREF"})
        r = tg.validate_cookie_file(self.write(text))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["warnings"], [])  # not a "malformed row"
        self.assertTrue(tg._jar_is_whole((self.HDR + self.login()).replace("\n", "\r\n").encode()))  # CRLF is fine too
        self.assertFalse(tg._jar_is_whole((self.HDR + self.login()).encode().rstrip(b"\n")))  # a cut-off one is not

    def test_malformed_rows_are_counted_not_quoted(self):
        text = (self.HDR + self.login() + "short\tline\tLEAK-VALUE-123\n" +
                ".youtube.com\tTRUE\t/\tTRUE\tnot-a-number\tPREF\tLEAK-VALUE-123\n")
        r = tg.validate_cookie_file(self.write(text))
        self.assertTrue(r["ok"])  # skipped rows don't stop yt-dlp, but the person is told
        self.assertTrue(any("2 malformed row" in w for w in r["warnings"]), r["warnings"])
        self.assertNotIn("LEAK", json.dumps(r))

    def test_a_raw_dump_in_place_of_a_cookies_file_is_not_echoed(self):
        r = tg.validate_cookie_file(self.write("SAPISID=LEAK-VALUE-1234567890; __Secure-3PAPISID=LEAK-OTHER-99\n"))
        self.assertFalse(r["ok"])
        self.assertNotIn("LEAK", json.dumps(r))

    def test_only_real_youtube_hosts_count_as_youtube(self):
        for d in ("youtube.com", ".youtube.com", "www.youtube.com", "music.youtube.com", "WWW.YouTube.COM"):
            self.assertTrue(tg.is_youtube_domain(d), d)
        for d in ("notyoutube.com", "evilyoutube.com", "youtube.com.evil.io", "youtube.com.", "www.youtube-nocookie.com",
                  "accounts.google.com", ".google.com", "youtu.be", "", None):
            self.assertFalse(tg.is_youtube_domain(d), d)
        text = tg.to_netscape([{"name": "N", "value": "v", "domain": d, "path": "/", "expires": 4102444800}
                               for d in ("notyoutube.com", "evilyoutube.com", "youtube.com.evil.io", ".google.com")])
        self.assertEqual(tg.parse_netscape(text), [])  # none of them is written to the login file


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

    def test_cookies_go_to_youtube_only_and_as_a_private_copy(self):
        ck = os.path.join(self.tmp, "cookies.txt")
        with open(ck, "w") as fh:
            fh.write("# Netscape HTTP Cookie File\n" + CookieTests.login())
        os.chmod(ck, 0o600)
        r = self.runner(cookies=ck)
        r.extract(YT1)
        r.extract(BC1)
        yt, bc = self.spawns()
        given = yt[yt.index("--cookies") + 1]
        self.assertNotEqual(given, ck)  # yt-dlp never gets the real file: it rewrites it on exit
        self.assertTrue(given.startswith(self.state))
        self.assertNotIn("--cookies", bc)  # and Bandcamp never sees a YouTube login
        self.assertFalse(os.path.exists(given))  # the copy is gone afterwards

    def test_a_saved_login_is_picked_up_without_a_restart(self):
        r = self.runner()  # no TG_COOKIES
        r.extract(YT1)
        self.assertNotIn("--cookies", self.spawns()[0])
        with open(r.default_cookie_path(), "w") as fh:  # what tg_login.py writes
            fh.write("# Netscape HTTP Cookie File\n" + CookieTests.login())
        r.extract(YT2)
        self.assertIn("--cookies", self.spawns()[1])
        st = r.cookies_status()
        self.assertTrue(st["auto_detected"] and st["exists"] and st["validation"]["authenticated"])
        self.assertNotIn("SECRETVALUE", json.dumps(st, default=str))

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

    # ---- the YouTube login: private copy, safe merge-back ----------------------

    FAKE_COOKIE_WRITER = r'''#!@PY@
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(argv) + "\n")
if "-v" in argv:
    sys.exit(1)
cfg = json.load(open(os.path.join(here, "cookie_behaviour.json")))
ck = argv[argv.index("--cookies") + 1] if "--cookies" in argv else None
if ck and cfg.get("write_before_sleep"):  # a process killed mid-write leaves exactly this behind
    with open(ck, "w") as fh:
        fh.write(cfg["write"])
time.sleep(cfg.get("sleep", 0))
if ck and not cfg.get("write_before_sleep"):
    with open(ck, "w") as fh:  # yt-dlp rewrites the file it is given when it exits
        fh.write(cfg["write"])
sys.stderr.write(cfg.get("stderr", ""))
sys.stdout.write(cfg.get("stdout", json.dumps({"title": "T"})))
sys.exit(cfg.get("rc", 0))
'''

    def cookie_runner(self, master_text, writes, **kw):
        """A runner whose fake yt-dlp overwrites the cookie file it is handed with `writes`."""
        with open(self.fake, "w") as fh:
            fh.write(self.FAKE_COOKIE_WRITER.replace("@PY@", sys.executable))
        os.chmod(self.fake, 0o755)
        with open(os.path.join(self.fake_dir, "cookie_behaviour.json"), "w") as fh:
            json.dump({"write": writes, **kw}, fh)
        os.makedirs(self.state, exist_ok=True)
        master = os.path.join(self.tmp, "master.txt")
        with open(master, "w") as fh:
            fh.write(master_text)
        os.chmod(master, 0o600)
        tools = tg.Tools(ytdlp=self.fake, js=("deno", "/opt/x/deno", "deno 2.9.9"), ffmpeg=None)
        r = tg.Runner(tools=tools, state_dir=self.state, cookies=master, sleep=lambda s: None,
                      pacer=tg.Pacer({f: (0.0, 0.0, 8) for f in tg.FAMILIES}),
                      breaker=tg.Breaker(path=os.path.join(self.state, "b.json"), clock=self.clock), **kw.get("runner", {}))
        return r, master

    GOOD = "# Netscape HTTP Cookie File\n" + CookieTests.login()

    def read(self, path):
        with open(path) as fh:
            return fh.read()

    def test_a_run_that_ends_logged_out_cannot_destroy_the_saved_login(self):
        # Reproduces what yt-dlp really did to a session YouTube rejected: it saved the cleared jar.
        r, master = self.cookie_runner(self.GOOD, "# Netscape HTTP Cookie File\n" + CookieTests.line(name="PREF"),
                                       stderr=CAPTURED_STALE_LOGIN.split("ERROR")[0])
        out = r.extract(YT1)
        self.assertTrue(out.ok)
        self.assertEqual(self.read(master), self.GOOD)  # the real file is exactly as it was
        self.assertEqual(r._cookie_health["state"], "expired")
        self.assertIn("cookies_invalid", out.warnings)  # and the run says why it is degraded

    def test_a_run_that_ends_logged_in_merges_its_refreshed_cookies_atomically(self):
        refreshed = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="NEW")
        r, master = self.cookie_runner(self.GOOD, refreshed)
        self.assertTrue(r.extract(YT1).ok)
        self.assertEqual(self.read(master), refreshed)
        self.assertEqual(r._cookie_health["state"], "ok")
        self.assertEqual(oct(os.stat(master).st_mode & 0o777), "0o600")  # never loosened
        leftovers = [f for f in os.listdir(self.state) if f.startswith(("cookies-run-", ".cookies-"))]
        self.assertEqual(leftovers, [])  # no stray copies of the login lying around

    def test_signing_in_again_mid_download_is_not_overwritten_by_the_older_run(self):
        # A download starts with the old login; the person signs in again while it runs. When the old run
        # finishes it holds an OLDER jar and must not clobber the fresh login.
        old_refreshed = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="OLD")
        r, master = self.cookie_runner(self.GOOD, old_refreshed, sleep=0.8)
        fresh = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="FRESHLOGIN")

        def sign_in_again():
            time.sleep(0.3)
            tmp = master + ".new"
            with open(tmp, "w") as fh:
                fh.write(fresh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, master)  # exactly what tg_login.install() does
        th = threading.Thread(target=sign_in_again)
        th.start()
        self.assertTrue(r.extract(YT1).ok)
        th.join()
        self.assertEqual(self.read(master), fresh)  # the fresh login survived
        self.assertEqual(r._cookie_health, {})  # and the old run's verdict about the old session was not recorded

    def test_the_first_of_two_concurrent_runs_to_finish_wins_cleanly(self):
        refreshed = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="N")
        r, master = self.cookie_runner(self.GOOD, refreshed, sleep=0.2)
        ts = [threading.Thread(target=r.extract, args=("https://www.youtube.com/watch?v=%011d" % i,), kwargs={"priority": "interactive"})
              for i in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(self.read(master), refreshed)
        self.assertTrue(tg.validate_cookie_file(master)["authenticated"])

    def test_a_killed_run_leaves_the_login_and_its_health_alone(self):
        # yt-dlp is killed after truncating its copy: that proves nothing about the login, so nothing is merged,
        # and the login must not be reported "expired" because of a half-written file.
        r, master = self.cookie_runner(self.GOOD, "# Netscape HTTP Cookie File\n", write_before_sleep=True, sleep=5)
        r._cookie_health = {"state": "ok", "at": 1}
        out = r.extract(YT1, timeout=0.6)
        self.assertEqual(out.code, "timeout")
        self.assertEqual(self.read(master), self.GOOD)
        self.assertEqual(r._cookie_health, {"state": "ok", "at": 1})  # untouched
        self.assertEqual([f for f in os.listdir(self.state) if f.startswith("cookies-run-")], [])

    # ---- the private copy: where it lives, who may see it, when it is swept

    def dead_pid(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    def age(self, path, seconds):
        t = time.time() - seconds
        os.utime(path, (t, t))

    def test_the_sweep_removes_what_dead_processes_left_and_never_touches_the_login_itself(self):
        os.makedirs(self.state)
        keep, gone = set(), set()

        def put(name, age, kind="file", dest=None):
            path = os.path.join(self.state, name)
            if kind == "dir":
                os.makedirs(path)
                with open(os.path.join(path, "cookies.txt"), "w") as fh:
                    fh.write(self.GOOD)
            else:
                with open(path, "w") as fh:
                    fh.write(self.GOOD)
            self.age(path, age)
            (gone if dest == "gone" else keep).add(name)
        hours = 3 * 3600
        put("cookies-run-%d-abc" % self.dead_pid(), 5, "dir", "gone")  # its process is gone: no matter how fresh
        put("cookies-run-%d-def" % os.getpid(), hours, "dir")  # a live process (this one) may be mid-download
        put("cookies-run-1-ghi", hours, "dir")  # so may any other live one (init: alive, maybe not ours)
        put("cookies-run-%d-old" % os.getpid(), 2 * 86400, "dir", "gone")  # but not for ever (pid reuse)
        put(".cookies-aged", hours, dest="gone")  # atomic-write temps exist for milliseconds
        put(".youtube-cookies-aged", hours, dest="gone")  # tg_login's temp: it used to live for ever
        put(".cookies-fresh", 5)
        put("cookies-run-legacy.txt", hours, dest="gone")  # a copy from before the pid went into the name
        put("cookies-run-legacy-fresh.txt", 5)
        for name in ("youtube-cookies.txt", "youtube-cookies.txt.prev", "youtube-cookies.txt.lock", "breaker.json"):
            put(name, 30 * 86400)  # old, and still not the sweep's business
        put("yt-dlp-cache", hours, "dir")
        self.runner()  # constructing a Runner sweeps
        self.assertEqual(set(os.listdir(self.state)) & (keep | gone), keep)

    def test_one_entry_that_cannot_be_removed_does_not_stop_the_sweep(self):
        os.makedirs(self.state)
        for name in (".cookies-a", ".cookies-b", ".cookies-c"):
            path = os.path.join(self.state, name)
            open(path, "w").close()
            self.age(path, 3600)
        real = os.remove

        def picky(path, *a, **k):
            if str(path).endswith(".cookies-a"):
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **k)
        with mock.patch.object(tg.os, "remove", picky):
            self.runner()
        self.assertEqual(sorted(os.listdir(self.state)), [".cookies-a"])  # the others went anyway

    def test_a_download_that_outlives_the_old_ten_minute_rule_keeps_its_copy(self):
        refreshed = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="N")
        r, master = self.cookie_runner(self.GOOD, refreshed, sleep=1.2)
        t = threading.Thread(target=r.extract, args=(YT1,))
        t.start()
        run_dir = None
        for _ in range(250):
            dirs = [d for d in os.listdir(self.state) if d.startswith("cookies-run-")]
            if dirs:
                run_dir = os.path.join(self.state, dirs[0])
                break
            time.sleep(0.02)
        self.assertTrue(run_dir)
        self.age(run_dir, 2 * 3600)  # it has been "running" for two hours as far as mtimes can tell
        tg.Runner(tools=r.tools, state_dir=self.state, cookies=master)  # the doctor / a restart: its init sweeps
        self.assertTrue(os.path.isdir(run_dir), "another process swept a live run's credential copy")
        t.join(15)
        self.assertEqual(self.read(master), refreshed)  # and the run finished and merged as usual
        self.assertEqual(r._cookie_health["state"], "ok")
        self.assertEqual([d for d in os.listdir(self.state) if d.startswith("cookies-run-")], [])

    def test_the_sweep_also_runs_now_and_then_not_only_at_startup(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        with mock.patch.object(r, "_sweep_cookie_copies") as sweep:
            r.extract(YT1)
            self.assertEqual(sweep.call_count, 0)  # too soon
            r._last_sweep = time.monotonic() - 700
            r.extract(YT2)
            r.extract(YT3)
            self.assertEqual(sweep.call_count, 1)  # once per interval, not once per request

    FAKE_STATTER = r'''#!@PY@
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
if "-v" in argv:
    sys.exit(1)
ck = argv[argv.index("--cookies") + 1]
d = os.path.dirname(ck)
with open(os.path.join(here, "stat.json"), "w") as fh:
    json.dump({"file": oct(os.stat(ck).st_mode & 0o777), "dir": oct(os.stat(d).st_mode & 0o777),
               "dirname": os.path.basename(d), "parent": os.getppid()}, fh)
sys.stdout.write(json.dumps({"title": "T"}))
'''

    def test_the_copy_yt_dlp_is_given_is_private_and_carries_this_processs_pid(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        with open(self.fake, "w") as fh:
            fh.write(self.FAKE_STATTER.replace("@PY@", sys.executable))
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.assertTrue(r.extract(YT1).ok)
        with open(os.path.join(self.fake_dir, "stat.json")) as fh:
            st = json.load(fh)
        self.assertEqual((st["file"], st["dir"]), ("0o600", "0o700"))  # even a file yt-dlp re-creates is out of reach
        self.assertTrue(st["dirname"].startswith("cookies-run-%d-" % os.getpid()))
        self.assertEqual(st["parent"], os.getpid())
        self.assertEqual([d for d in os.listdir(self.state) if d.startswith("cookies-run-")], [])  # and gone afterwards

    def test_a_copy_that_cannot_be_written_leaves_nothing_behind_and_the_download_goes_ahead_logged_out(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        real = os.fdopen

        class Full(object):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def write(self, data):
                raise OSError(errno.ENOSPC, "No space left on device")

        def fdopen(fd, mode="r", *a, **k):
            return Full() if mode == "wb" else real(fd, mode, *a, **k)
        with mock.patch.object(tg.os, "fdopen", fdopen):
            out = r.extract(YT1)
        self.assertTrue(out.ok)
        self.assertNotIn("--cookies", self.calls()[-1])
        self.assertEqual([d for d in os.listdir(self.state) if d.startswith(("cookies-run-", ".cookies-"))], [])

    def test_a_new_state_dir_is_private_and_a_shared_one_is_left_alone(self):
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        fresh = os.path.join(self.tmp, "newstate")
        tg.Runner(tools=tg.Tools(), state_dir=fresh)
        self.assertEqual(oct(os.stat(fresh).st_mode & 0o777), "0o700")
        shared = os.path.join(self.tmp, "shared")
        os.makedirs(shared)
        os.chmod(shared, 0o755)
        tg.Runner(tools=tg.Tools(), state_dir=shared)
        self.assertEqual(oct(os.stat(shared).st_mode & 0o777), "0o755")  # not ours to tighten

    # ---- merging back: only a whole, still-logged-in jar, and only atomically

    def test_a_jar_that_was_cut_off_never_replaces_a_working_login(self):
        whole = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="N")
        for what, jar in (("ends mid-row", whole.rstrip("\n")[:-3]),
                          ("no final newline", whole.rstrip("\n")),
                          ("a short row", whole + ".youtube.com\tTRUE\t/\n")):
            r, master = self.cookie_runner(self.GOOD, jar)
            self.assertTrue(r.extract(YT1).ok, what)
            self.assertEqual(self.read(master), self.GOOD, what)
            self.assertEqual(r._cookie_health, {}, what)  # and a half-written jar proves nothing about the login

    def test_an_exception_inside_a_run_merges_nothing_and_records_nothing(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        inode = os.stat(master).st_ino
        with self.assertRaises(RuntimeError):
            with r._cookie_session("youtube"):
                raise RuntimeError("boom")  # e.g. the process could not even be started
        self.assertEqual(r._cookie_health, {})
        self.assertEqual(os.stat(master).st_ino, inode)
        self.assertEqual([d for d in os.listdir(self.state) if d.startswith("cookies-run-")], [])

    def test_a_refreshed_login_replaces_the_master_in_one_atomic_step(self):
        refreshed = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="N")
        r, master = self.cookie_runner(self.GOOD, refreshed)
        inode = os.stat(master).st_ino
        replaced = []
        real = os.replace
        with mock.patch.object(tg.os, "replace", lambda a, b: (replaced.append((os.path.basename(a), b)), real(a, b))[1]):
            r.extract(YT1)
        self.assertEqual(self.read(master), refreshed)
        self.assertNotEqual(os.stat(master).st_ino, inode)  # a new file renamed over it, never an in-place rewrite
        mine = [(a, b) for a, b in replaced if b == master]
        self.assertEqual(len(mine), 1)  # one rename over the login, nothing written into it
        self.assertTrue(mine[0][0].startswith(".cookies-"))

    def test_interrupting_the_caller_kills_yt_dlp_instead_of_orphaning_it(self):
        r = self.runner(default={"rc": 0, "stdout": "{}", "stderr": "", "sleep": 30})
        killed = []
        real_kill = r._kill_group

        def spy(proc):
            killed.append(proc.pid)
            real_kill(proc)
        with mock.patch.object(r, "_kill_group", spy), \
                mock.patch.object(subprocess.Popen, "communicate", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                r.extract(SC1)
        self.assertEqual(len(killed), 1)
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(killed[0], 0)  # not left running (nor left a zombie: _kill_group reaped it)

    # ---- the lock every process takes before it touches the saved login

    HOLD = ("import sys, time\nsys.path.insert(0, %r)\nimport tg_ytdlp as tg\n"
            "with tg.cookie_lock(sys.argv[1]) as held:\n    print('held' if held else 'not', flush=True)\n"
            "    time.sleep(float(sys.argv[2]))\n" % DEVICE_DIR)

    def holder(self, master, seconds):
        p = subprocess.Popen([sys.executable, "-c", self.HOLD, master, str(seconds)], stdout=subprocess.PIPE, text=True)

        def reap():
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdout.close()
        self.addCleanup(reap)
        self.assertEqual(p.stdout.readline().strip(), "held")
        return p

    def test_the_runner_waits_for_another_process_that_holds_the_login_lock(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        p = self.holder(master, 1.2)
        t0 = time.time()
        with r._cookie_guard(master) as held:
            self.assertTrue(held)
            self.assertGreaterEqual(time.time() - t0, 0.9)  # it queued behind the other process
        p.wait(10)

    def test_a_merge_back_queues_behind_the_lock_too(self):
        refreshed = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="N")
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        sig = r._signature(master)
        tmp = os.path.join(self.tmp, "run-copy.txt")
        with open(tmp, "w") as fh:
            fh.write(refreshed)
        p = self.holder(master, 1.2)
        t0 = time.time()
        r._merge_cookies(master, tmp, True, sig)
        self.assertGreaterEqual(time.time() - t0, 0.9)  # not "merge first, lock never"
        self.assertEqual(self.read(master), refreshed)
        p.wait(10)

    def test_the_lock_gives_up_rather_than_hanging_a_download(self):
        master = os.path.join(self.tmp, "m.txt")
        p = self.holder(master, 3)
        t0 = time.time()
        with tg.cookie_lock(master, wait=0.3) as held:
            self.assertFalse(held)  # carried on without it: advisory, and never a hang
        self.assertLess(time.time() - t0, 2.0)
        p.kill()

    # ---- a login that appears on disk ends what the old one caused

    def baseline(self, r):
        r.cookies_status()  # the first look is only a baseline
        return r

    def new_login(self, master, text=None):
        tmp = master + ".new"
        with open(tmp, "w") as fh:
            fh.write(text or ("# Netscape HTTP Cookie File\n" + CookieTests.login(val="ANOTHER-LOGIN") +
                              CookieTests.line(name="X", val="NEW")))
        os.chmod(tmp, 0o600)
        os.replace(tmp, master)  # exactly what tg_login.install() does

    def trip(self, r):
        for _ in range(2):
            r.breaker.record("youtube", ok=False, blocking=True, code="bot_check")
            r.breaker.record("youtube:search", ok=False, blocking=True, code="bot_check")

    def test_signing_in_again_ends_the_pause_and_the_expired_verdict_at_once(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        self.baseline(r)
        self.trip(r)
        r._cookie_health = {"state": "expired", "at": 1}
        info = tg.pause_info(r)
        self.assertIn("expired", info["message"])
        self.new_login(master)
        self.assertIsNone(tg.pause_info(r))  # a status poll alone is enough: no request, no restart
        self.assertEqual(r._cookie_health, {})
        self.assertTrue(r.breaker.allow("youtube")[0])
        self.assertTrue(r.breaker.allow("youtube:search")[0])
        self.assertTrue(r.extract(YT1).ok)  # and the very next request runs, with the new login

    def test_a_pause_survives_when_nothing_about_the_login_changed(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        self.baseline(r)
        self.trip(r)
        self.assertIsNotNone(tg.pause_info(r))
        self.assertEqual(r.extract(YT1).code, "circuit_open")

    def test_a_refresh_of_the_same_login_by_any_process_is_not_a_new_login(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        self.baseline(r)
        self.trip(r)
        r._cookie_health = {"state": "expired", "at": 1}
        # the doctor / another worker merges YouTube's rotated cookies: the same login, different bytes and inode
        self.new_login(master, "# Netscape HTTP Cookie File\n" + CookieTests.login() +
                       CookieTests.line(name="__Secure-1PSIDTS", val="ROTATED"))
        self.assertIsNotNone(tg.pause_info(r))  # the pause stands
        self.assertEqual(r._cookie_health["state"], "expired")
        self.assertFalse(r.breaker.allow("youtube")[0])
        self.new_login(master)  # whereas a different LOGIN is recognised even though the file was seen to change before
        self.assertIsNone(tg.pause_info(r))

    def test_a_second_process_merging_into_the_shared_login_does_not_end_the_services_pause(self):
        refreshed = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="N")
        service, master = self.cookie_runner(self.GOOD, refreshed)
        self.baseline(service)
        self.trip(service)
        other = tg.Runner(tools=service.tools, state_dir=self.state, cookies=master, sleep=lambda s: None,
                          pacer=tg.Pacer({f: (0.0, 0.0, 8) for f in tg.FAMILIES}),
                          breaker=tg.Breaker(path=os.path.join(self.state, "other.json"), clock=self.clock))
        inode = os.stat(master).st_ino
        self.assertTrue(other.extract(YT1).ok)  # e.g. `tg_login --check --verify` or the doctor: it merges a refresh
        self.assertNotEqual(os.stat(master).st_ino, inode)  # (the master really was rewritten)
        self.assertIsNotNone(tg.pause_info(service))
        self.assertEqual(service.extract(YT2).code, "circuit_open")

    def test_the_first_look_is_a_baseline_not_a_change(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        self.trip(r)  # paused before this process ever looked at the login
        self.assertIsNotNone(tg.pause_info(r))

    def test_this_processs_own_refresh_is_not_mistaken_for_a_new_login(self):
        refreshed = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="N")
        r, master = self.cookie_runner(self.GOOD, refreshed)
        self.baseline(r)
        self.assertTrue(r.extract(YT1).ok)  # merges: the master's signature changes, by our own hand
        self.assertEqual(self.read(master), refreshed)
        self.trip(r)
        self.assertIsNotNone(tg.pause_info(r))  # a block right after our own merge still pauses

    def test_removing_the_login_is_not_a_new_login(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        self.baseline(r)
        self.trip(r)
        os.remove(master)
        self.assertIsNotNone(tg.pause_info(r))

    def test_a_new_login_forgets_answers_that_needed_one_and_only_those(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        self.baseline(r)
        keys = {c: ("x", c, False, False) for c in ("age_restricted", "private_or_login", "drm", "not_found")}
        for code, key in keys.items():
            r.cache.set(key, tg.Outcome.fail(code, family="youtube"), 3600)
        r.cache.set(("x", "sc"), tg.Outcome.fail("age_restricted", family="soundcloud"), 3600)
        self.new_login(master)
        r.cookies_status()
        self.assertIsNone(r.cache.get(keys["age_restricted"]))  # "needs an account" was decided as a guest
        self.assertIsNone(r.cache.get(keys["private_or_login"]))
        self.assertIsNotNone(r.cache.get(keys["drm"]))  # a login changes nothing about DRM or a 404
        self.assertIsNotNone(r.cache.get(keys["not_found"]))
        self.assertIsNotNone(r.cache.get(("x", "sc")))  # nor about another site

    def test_a_restart_during_the_pause_still_says_the_login_looks_expired(self):
        logged_out = "# Netscape HTTP Cookie File\n" + CookieTests.line(name="PREF")
        r, master = self.cookie_runner(self.GOOD, logged_out, stderr=CAPTURED_STALE_LOGIN, rc=1, stdout="null")
        for _ in range(2):
            out = r.extract("https://www.youtube.com/watch?v=%011d" % _, priority="interactive")
            self.assertEqual(out.code, "bot_check")
        self.assertEqual(tg.pause_info(r)["message"], tg.PLAIN["login_expired"])
        self.assertEqual(self.read(master), self.GOOD)  # (the saved login was never overwritten by the logged-out jar)
        # the service restarts (launchd KeepAlive): new process, in-memory verdict gone, breaker.json still open
        again = tg.Runner(tools=r.tools, state_dir=self.state, cookies=master, sleep=lambda s: None,
                          pacer=tg.Pacer({f: (0.0, 0.0, 8) for f in tg.FAMILIES}),
                          breaker=tg.Breaker(path=os.path.join(self.state, "b.json"), clock=self.clock))
        self.assertEqual(again._cookie_health, {})
        self.assertEqual(tg.pause_info(again)["message"], tg.PLAIN["login_expired"])
        out = again.extract(YT3)
        self.assertEqual(out.code, "circuit_open")
        self.assertEqual(tg.plain_message(out), tg.PLAIN["login_expired"])
        self.new_login(master)  # and signing in still ends it
        self.assertIsNone(tg.pause_info(again))

    def test_a_stray_directory_with_an_absurd_pid_does_not_stop_the_service_starting(self):
        os.makedirs(os.path.join(self.state, "cookies-run-99999999999-x"))
        self.runner()  # (used to raise OverflowError from os.kill)
        self.assertFalse(os.path.exists(os.path.join(self.state, "cookies-run-99999999999-x")))
        self.assertFalse(tg._pid_alive(0))
        self.assertFalse(tg._pid_alive(-5))

    def test_a_live_process_we_may_not_signal_still_counts_as_alive(self):
        os.makedirs(os.path.join(self.state, "cookies-run-4242-x"))
        with mock.patch.object(tg.os, "kill", side_effect=PermissionError(1, "Operation not permitted")):
            self.runner()  # (as root, kill(1, 0) never raises this, so the branch is covered by hand)
        self.assertTrue(os.path.isdir(os.path.join(self.state, "cookies-run-4242-x")))

    def test_ctrl_c_while_writing_the_login_leaves_no_copy_of_it_beside_it(self):
        target = os.path.join(self.tmp, "login.txt")
        with mock.patch.object(tg.os, "fsync", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                tg.Runner._atomic_write(target, b"secret-bytes")
        self.assertEqual(os.listdir(self.tmp).count("login.txt"), 0)
        self.assertEqual([f for f in os.listdir(self.tmp) if f.startswith(".cookies-")], [])

    def test_a_pause_with_an_expired_login_says_so_even_on_requests_that_never_start_yt_dlp(self):
        r = self.runner()
        self.trip(r)
        out = r.extract(YT1)
        self.assertEqual(out.code, "circuit_open")
        self.assertEqual(tg.plain_message(out), tg.PLAIN["circuit_open"])  # it used to be "Something went wrong"
        r._cookie_health = {"state": "expired", "at": 1}
        out = r.extract(YT2)
        self.assertIn("cookies_invalid", out.warnings)
        self.assertEqual(tg.plain_message(out), tg.PLAIN["login_expired"])
        self.assertEqual(self.spawns(), [])  # (and neither of them started yt-dlp)

    def test_the_default_state_dir_follows_the_environment_it_is_given(self):
        self.assertEqual(tg.default_state_dir({"TG_STATE_DIR": "/srv/x"}), "/srv/x")
        with mock.patch.dict(os.environ, {"TG_STATE_DIR": "/shell"}):
            self.assertEqual(tg.default_state_dir(), "/shell")
            self.assertNotEqual(tg.default_state_dir({}), "/shell")  # the service's view, not the shell's
        self.assertTrue(tg.default_state_dir({}).endswith(("Application Support/travelgrabber", ".local/state/travelgrabber")))

    def test_a_proxy_password_containing_an_at_sign_is_still_masked(self):
        r = self.runner(proxy="http://user:p@ss@proxy.example:3128")
        self.assertNotIn("ss@", json.dumps(r.status(), default=str))
        self.assertNotIn("p@ss", json.dumps(r.status(), default=str))

    def test_a_proxy_with_credentials_is_not_reported_back(self):
        r = self.runner(proxy="user:hunter2@proxy.example:8080")
        self.assertNotIn("hunter2", json.dumps(r.status(), default=str))

    def test_a_rejected_cookies_file_is_reported_without_its_contents(self):
        r = self.runner(default={"rc": 1, "stdout": "null", "stderr": ECHO_REJECT + ECHO_SKIP})
        out = r.extract(YT1)
        self.assertEqual(out.code, "cookies_file_invalid")
        self.assertEqual(len(self.spawns()), 1)  # not retried: it will fail the same way
        seen = json.dumps([out.as_dict(debug=True), r.status(), tg.plain_message(out)], default=str) + out.stderr_tail
        self.assertNotIn("LEAK", seen)
        self.assertIn("damaged", tg.plain_message(out))
        self.assertEqual(tg.contract_code(out), "other")

    def test_a_file_that_never_had_a_login_is_reported_as_logged_out(self):
        r, master = self.cookie_runner("# Netscape HTTP Cookie File\n" + CookieTests.line(name="PREF"),
                                       "# Netscape HTTP Cookie File\n" + CookieTests.line(name="PREF"))
        r.extract(YT1)
        self.assertEqual(r._cookie_health["state"], "logged_out")

    def test_concurrent_runs_never_leave_a_corrupt_or_logged_out_master(self):
        refreshed = "# Netscape HTTP Cookie File\n" + CookieTests.login() + CookieTests.line(name="__Secure-1PSIDTS", val="N")
        r, master = self.cookie_runner(self.GOOD, refreshed, sleep=0.15)
        urls = ["https://www.youtube.com/watch?v=%011d" % i for i in range(10)]
        errs = []

        def work(u):
            out = r.extract(u, priority="interactive")
            if not out.ok:
                errs.append(out.code)
        ts = [threading.Thread(target=work, args=(u,)) for u in urls]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        v = tg.validate_cookie_file(master)  # whichever run wrote last, the file is whole and a login
        self.assertTrue(v["ok"] and v["authenticated"], v)

    def test_unreadable_cookies_run_logged_out_instead_of_failing_the_download(self):
        r, master = self.cookie_runner(self.GOOD, self.GOOD)
        real_open = open

        def deny(path, *a, **kw):  # root ignores permission bits, so simulate the failure directly
            if str(path) == master:
                raise PermissionError(13, "Permission denied", master)
            return real_open(path, *a, **kw)
        with mock.patch.object(tg, "open", deny, create=True):
            out = r.extract(YT1)
        self.assertTrue(out.ok)  # the download carried on, just logged out
        self.assertNotIn("--cookies", self.calls()[-1])
        self.assertEqual(r._cookie_health["state"], "unreadable")

    def test_an_expired_login_is_named_in_the_apps_wording(self):
        out = tg.Outcome.fail("bot_check", family="youtube", warnings=["cookies_invalid"])
        self.assertIn("login", tg.plain_message(out).lower())
        self.assertIn("expired", tg.plain_message(out))
        self.assertNotIn("expired", tg.plain_message(tg.Outcome.fail("bot_check", family="youtube")))
        v = _their_validator()
        if v:
            before = len(v.problems)
            v.check_message("m", tg.plain_message(out))
            self.assertEqual(v.problems[before:], [])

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


class MessageTests(unittest.TestCase):
    def test_every_message_the_phone_can_see_fits_the_apps_contract(self):
        v = _their_validator()
        for key, text in tg.PLAIN.items():
            self.assertLessEqual(len(text), 200, key)
            self.assertNotIn("/", text.replace("/s", ""), key)  # no paths, no yt-dlp output
            if v:
                before = len(v.problems)
                v.check_message(key, text)
                self.assertEqual(v.problems[before:], [], key)
        self.assertIn("looks expired", tg.PLAIN["login_expired"])  # a verdict from a guess is worded as one

    def test_a_paused_youtube_gets_a_pause_message_that_matches_its_cause(self):
        class R(object):  # the bits of a Runner pause_info reads
            _cookie_health = {}

            def __init__(self, health):
                self._cookie_health = health
                self.b = tg.Breaker(clock=Clock())
                self.b.record("youtube", ok=False, blocking=True, code="bot_check")
                self.b.record("youtube", ok=False, blocking=True, code="bot_check")
                self.breaker = self.b

            def _notice_login_change(self, family):
                pass
        generic = tg.pause_info(R({}), now=1.0)["message"]
        expired = tg.pause_info(R({"state": "expired"}), now=1.0)["message"]
        self.assertEqual(expired, tg.PLAIN["login_expired"])
        self.assertNotEqual(generic, expired)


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


HDR_COOKIES = "# Netscape HTTP Cookie File\n"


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

    # ---- the YouTube login in the doctor's advice

    def runner_with(self, cookie_text=None, health=None, explicit=False):
        state = tempfile.mkdtemp(dir=self.tmp)  # one per case: they must not see each other's files
        path = os.path.join(state, "youtube-cookies.txt")
        if cookie_text is not None:
            with open(path, "w") as fh:
                fh.write(cookie_text)
            os.chmod(path, 0o600)
        r = tg.Runner(tools=tg.Tools(), state_dir=state, cookies=path if explicit else "")
        if health:
            r._cookie_health = {"state": health, "at": time.time()}
        return r

    @staticmethod
    def titles(rep):
        return {f["title"]: f["priority"] for f in rep.fixes}

    def test_blocked_with_no_login_leads_with_signing_in(self):
        rep = self.d.Report()
        self.d._youtube_blocked(rep, tg.Outcome.fail("bot_check", family="youtube"), "metadata", self.runner_with())
        t = self.titles(rep)
        self.assertEqual(t["Sign in to YouTube"], 1)  # the first thing to do, ahead of waiting it out
        self.assertIn("Clear the block", t)
        self.assertLess(t["Sign in to YouTube"], t["Clear the block"])
        fix = [f for f in rep.fixes if f["title"] == "Sign in to YouTube"][0]
        self.assertEqual(fix["commands"], ["python3 device/tg_login.py"])
        self.assertTrue(any("risks it being flagged or banned" in st for st in fix["steps"]))  # said once, plainly
        self.assertTrue(any("Screen Sharing" in st for st in fix["steps"]))  # and that it needs a screen
        self.assertEqual(rep.verdicts["youtube"]["status"], "BLOCKED")

    def test_blocked_while_logged_in_is_an_ip_problem_and_does_not_ask_to_sign_in_again(self):
        rep = self.d.Report()
        r = self.runner_with(HDR_COOKIES + CookieTests.login())
        self.d._youtube_blocked(rep, tg.Outcome.fail("bot_check", family="youtube"), "download", r)
        self.assertNotIn("Sign in to YouTube", self.titles(rep))
        self.assertEqual(self.titles(rep)["Clear the block"], 2)
        self.assertIn("logged in, but YouTube still refuses", rep.verdicts["youtube"]["detail"])

    def test_a_rejected_login_says_so_and_keeps_the_old_one_noted(self):
        rep = self.d.Report()
        r = self.runner_with(HDR_COOKIES + CookieTests.login())
        self.d._youtube_blocked(rep, tg.Outcome.fail("bot_check", family="youtube", warnings=["cookies_invalid"]), "metadata", r)
        self.assertEqual(self.titles(rep), {"Sign in to YouTube again": 1})
        self.assertIn("rejected", rep.verdicts["youtube"]["detail"])
        self.assertIn(".prev", rep.fixes[0]["why"])
        rep = self.d.Report()  # same conclusion from the runner's own bookkeeping, no warning needed
        self.d._youtube_blocked(rep, tg.Outcome.fail("bot_check", family="youtube"), "download",
                                self.runner_with(HDR_COOKIES + CookieTests.login(), health="expired"))
        self.assertEqual(list(self.titles(rep)), ["Sign in to YouTube again"])

    def test_the_cookie_section_in_each_state(self):
        def run(r):
            rep = self.d.Report()
            self.d.check_cookies(rep, r)
            return rep
        rep = run(self.runner_with())
        self.assertEqual(rep.checks[0]["status"], "info")
        self.assertIn("guest", rep.checks[0]["detail"])
        self.assertEqual(rep.fixes, [])  # being logged out is not itself a problem
        rep = run(self.runner_with(HDR_COOKIES + CookieTests.login()))
        self.assertEqual(rep.checks[0]["status"], "ok")
        self.assertIn("found automatically", rep.checks[0]["detail"])
        rep = run(self.runner_with(HDR_COOKIES + CookieTests.login(), explicit=True))
        self.assertIn("TG_COOKIES", rep.checks[0]["detail"])
        rep = run(self.runner_with(HDR_COOKIES + CookieTests.line(name="PREF")))
        self.assertEqual(rep.checks[0]["status"], "fail")
        self.assertIn("NOT a login", rep.checks[0]["detail"])
        self.assertIn("Sign in to YouTube", self.titles(rep))
        bad_row = "youtube.com\tTRUE\t/\tTRUE\t4102444800\tPREF\tLEAK-VALUE-123\n"  # yt-dlp refuses the whole file
        rep = run(self.runner_with(HDR_COOKIES + CookieTests.login() + bad_row))
        self.assertEqual(rep.checks[0]["status"], "fail")  # "logged in" is not enough if yt-dlp would reject the file
        self.assertIn("would reject the file", rep.checks[0]["detail"])
        self.assertIn("include subdomains", rep.checks[0]["detail"])
        self.assertNotIn("LEAK", self.d.render(rep))
        self.assertIn("Re-create the YouTube login file", self.titles(rep))
        missing = self.runner_with(explicit=True)  # TG_COOKIES set, file absent
        rep = run(missing)
        self.assertEqual(rep.checks[0]["status"], "fail")
        self.assertIn("does not exist", rep.checks[0]["detail"])

    def test_the_report_never_contains_cookie_values(self):
        r = self.runner_with(HDR_COOKIES + CookieTests.login(val="TOPSECRETVALUE"), health="ok")
        rep = self.d.Report()
        self.d.check_cookies(rep, r)
        self.d._youtube_blocked(rep, tg.Outcome.fail("bot_check", family="youtube"), "x", r)
        self.assertNotIn("TOPSECRETVALUE", self.d.render(rep) + json.dumps(rep.checks))

    def test_redact_hides_proxy_credentials(self):
        self.assertEqual(self.d.redact("http://user:hunter2@proxy:8080"), "http://***@proxy:8080")
        self.assertEqual(self.d.redact("http://proxy:8080"), "http://proxy:8080")
        self.assertEqual(self.d.redact("user:hunter2@proxy:8080"), "***@proxy:8080")  # no scheme

    def test_the_environment_listing_shows_values_only_for_settings_known_to_be_safe(self):
        env = {"TG_TOKEN": "supersecret-bearer", "TG_PROXY": "user:hunter2@proxy:8080", "TG_STATE_DIR": "/x/state",
               "TG_COOKIES": "/c.txt", "TG_SOMETHING_NEW": "mystery"}
        rep = self.d.Report()
        with mock.patch.dict(os.environ, env):
            self.d.check_environment(rep, False, None)
        text = [c["detail"] for c in rep.checks if c["name"] == "TG_* settings"][0]
        for secret in ("supersecret-bearer", "hunter2", "mystery", "/c.txt"):
            self.assertNotIn(secret, text)
        self.assertIn("TG_TOKEN=<set>", text)
        self.assertIn("TG_PROXY=***@proxy:8080", text)
        self.assertIn("TG_STATE_DIR=/x/state", text)

    def test_every_sign_in_remedy_names_the_plist_the_person_pointed_us_at(self):
        rep = self.d.Report()
        rep.facts["plist_arg"] = "/tmp/x.plist"
        self.d._youtube_blocked(rep, tg.Outcome.fail("bot_check", family="youtube"), "metadata", self.runner_with())
        self.assertEqual([f for f in rep.fixes if f["title"] == "Sign in to YouTube"][0]["commands"],
                         ["python3 device/tg_login.py --plist /tmp/x.plist"])
        rep = self.d.Report()
        self.d.check_cookies(rep, self.runner_with(explicit=True))  # TG_COOKIES -> a file that is not there
        self.assertIn("--out", rep.fixes[0]["commands"][0])

    def test_a_state_directory_nobody_can_write_to_is_a_failure_not_a_footnote(self):
        r = self.runner_with()
        rep = self.d.Report()
        self.d.check_state_dir(rep, r)
        self.assertEqual([c["status"] for c in rep.checks], ["ok"])
        r.state_persistent = False
        rep = self.d.Report()
        self.d.check_state_dir(rep, r)
        self.assertEqual(rep.checks[0]["status"], "fail")
        self.assertIn("NOT found", rep.checks[0]["detail"])
        self.assertIn("Fix the state directory's ownership", self.titles(rep))

    def test_reset_breaker_takes_effect_in_a_running_webhook_and_says_which_directory(self):
        state = tempfile.mkdtemp(dir=self.tmp)
        running = tg.Breaker(path=os.path.join(state, "breaker.json"), clock=Clock())
        running.record("youtube", ok=False, blocking=True)
        running.record("youtube", ok=False, blocking=True)
        self.assertFalse(running.allow("youtube")[0])
        out = io.StringIO()
        with mock.patch.dict(os.environ), redirect_stdout(out):
            self.assertEqual(self.d.main(["--reset-breaker", "--state-dir", state]), 0)
        self.assertTrue(running.allow("youtube")[0])  # no restart
        self.assertIn(state, out.getvalue())
        self.assertIn("no restart needed", out.getvalue())

    # ---- the doctor sends nothing to YouTube while YouTube is paused

    def fake_runner(self, **kw):
        fake_dir = os.path.join(self.tmp, "fake%d" % len(os.listdir(self.tmp)))
        os.makedirs(fake_dir)
        fake = os.path.join(fake_dir, "yt-dlp")
        with open(fake, "w") as fh:
            fh.write(FAKE_YTDLP.replace("@PY@", sys.executable))
        os.chmod(fake, 0o755)
        with open(os.path.join(fake_dir, "header.txt"), "w") as fh:
            fh.write(CAPTURED_HEADER)
        with open(os.path.join(fake_dir, "scenario.json"), "w") as fh:
            json.dump({"queue": [], "default": {"rc": 0, "stdout": json.dumps({"title": "T", "formats": [], "entries": []}),
                                                "stderr": ""}}, fh)
        state = tempfile.mkdtemp(dir=self.tmp)
        r = tg.Runner(tools=tg.Tools(ytdlp=fake, js=("deno", "/opt/x/deno", "deno 2.9.9"), ffmpeg=None), state_dir=state,
                      cookies="", sleep=lambda s: None, pacer=tg.Pacer({f: (0.0, 0.0, 8) for f in tg.FAMILIES}), **kw)
        r.bandcamp_search = lambda *a, **k: tg.Outcome(True, data=[{"url": "https://a.bandcamp.com/track/x"}])
        def fake_calls():
            path = os.path.join(fake_dir, "calls.jsonl")
            if not os.path.exists(path):
                return []
            with open(path) as fh:
                return [json.loads(ln) for ln in fh if ln.strip()]
        r.fake_calls = fake_calls
        return r

    @staticmethod
    def youtube_argv(calls):
        """The yt-dlp runs aimed at YouTube (the target is the last argument, after `--`)."""
        return [c for c in calls if "youtube" in c[-1] or c[-1].startswith("ytsearch")]

    def test_a_paused_youtube_gets_no_request_at_all_and_the_report_still_says_how_to_fix_it(self):
        r = self.fake_runner()
        for key in ("youtube",):
            r.breaker.record(key, ok=False, blocking=True, code="bot_check")
            r.breaker.record(key, ok=False, blocking=True, code="bot_check")
        rep = self.d.Report()
        self.d.check_sources(rep, r, True)
        self.assertEqual(self.youtube_argv(r.fake_calls()), [])  # not even the "harmless" flat search
        self.assertEqual(rep.verdicts["youtube"]["status"], "BLOCKED")
        self.assertIn("sent no YouTube request", rep.verdicts["youtube"]["detail"])
        titles = self.titles(rep)
        self.assertEqual(titles["Sign in to YouTube"], 1)  # the login is the way out, not only --reset-breaker
        self.assertIn("YouTube is paused to avoid deepening a block", titles)
        reset = [f for f in rep.fixes if f["title"] == "YouTube is paused to avoid deepening a block"][0]
        self.assertIn("--reset-breaker", reset["commands"][0])
        self.assertIn("Clear the block", titles)  # what could have caused it, and how to clear it, even while paused

    def test_a_search_pause_alone_also_holds_the_doctor_back(self):
        r = self.fake_runner()
        for _ in range(2):
            r.breaker.record("youtube:search", ok=False, blocking=True, code="rate_limited")
        rep = self.d.Report()
        self.d.check_sources(rep, r, True)
        self.assertEqual(self.youtube_argv(r.fake_calls()), [])
        self.assertEqual(rep.verdicts["youtube"]["status"], "BLOCKED")

    def test_no_youtube_means_no_youtube_request(self):
        r = self.fake_runner()
        rep = self.d.Report()
        self.d.check_sources(rep, r, False)
        self.assertEqual(rep.verdicts["youtube"]["status"], "SKIPPED")
        self.assertEqual(self.youtube_argv(r.fake_calls()), [])
        self.assertTrue(r.fake_calls())  # (Bandcamp and SoundCloud were still checked)

    def test_a_paused_youtube_with_a_login_still_says_how_to_find_out_whether_the_login_died(self):
        r = self.fake_runner()
        with open(r.default_cookie_path(), "w") as fh:
            fh.write(HDR_COOKIES + CookieTests.login())
        os.chmod(r.default_cookie_path(), 0o600)
        for _ in range(2):
            r.breaker.record("youtube", ok=False, blocking=True, code="bot_check")
        rep = self.d.Report()
        rep.facts["plist_arg"] = "/tmp/my plist.plist"
        self.d.check_sources(rep, r, True)
        again = [f for f in rep.fixes if f["title"].startswith("Sign in to YouTube again")][0]
        self.assertEqual(again["commands"], ["python3 device/tg_login.py --plist '/tmp/my plist.plist'"])
        self.assertTrue(any("--check --verify" in st and "--plist '/tmp/my plist.plist'" in st for st in again["steps"]))
        self.assertGreater(again["priority"], self.titles(rep)["YouTube is paused to avoid deepening a block"])
        self.assertIn("Clear the block", self.titles(rep))

    def test_every_remedy_that_names_tg_login_carries_the_plist_it_was_given(self):
        plist_arg = "/tmp/my plist.plist"
        quoted = "--plist '%s'" % plist_arg
        reports = []
        blocked = tg.Outcome.fail("bot_check", family="youtube")
        for state in (None, HDR_COOKIES + CookieTests.login()):
            rep = self.d.Report()
            rep.facts["plist_arg"] = plist_arg
            self.d._youtube_blocked(rep, blocked, "metadata", self.runner_with(state))
            reports.append(rep)
        rep = self.d.Report()
        rep.facts["plist_arg"] = plist_arg
        self.d._youtube_blocked(rep, tg.Outcome.fail("bot_check", family="youtube", warnings=["cookies_invalid"]), "x",
                                self.runner_with(HDR_COOKIES + CookieTests.login()))
        reports.append(rep)
        for runner in (self.runner_with(explicit=True), self.runner_with(HDR_COOKIES + CookieTests.line(name="PREF")),
                       self.runner_with(HDR_COOKIES + CookieTests.login() +
                                        "youtube.com\tTRUE\t/\tTRUE\t4102444800\tPREF\tv\n")):
            rep = self.d.Report()
            rep.facts["plist_arg"] = plist_arg
            self.d.check_cookies(rep, runner)
            reports.append(rep)
        paused = self.fake_runner()
        for _ in range(2):
            paused.breaker.record("youtube", ok=False, blocking=True)
        for with_login in (False, True):
            if with_login:
                with open(paused.default_cookie_path(), "w") as fh:
                    fh.write(HDR_COOKIES + CookieTests.login())
            rep = self.d.Report()
            rep.facts["plist_arg"] = plist_arg
            self.d.check_sources(rep, paused, True)
            reports.append(rep)
        seen = 0
        for rep in reports:
            for fix in rep.fixes:
                for text in fix["commands"] + fix["steps"]:
                    if "tg_login.py" in text:
                        seen += 1
                        self.assertIn(quoted, text, (fix["title"], text))
        self.assertGreaterEqual(seen, 8)  # (the check above really did look at the remedies)

    def test_a_plist_that_cannot_be_read_is_reported_and_never_a_traceback(self):
        cases = {"truncated": "<?xml version='1.0'?><plist><dict><key>EnvironmentVariables",
                 "empty": "", "env-is-an-array": None}
        for name, body in cases.items():
            path = os.path.join(self.tmp, name + "-downie-webhook.plist")
            if body is None:
                with open(path, "wb") as fh:
                    self.plistlib.dump({"EnvironmentVariables": ["TG_STATE_DIR=/x"]}, fh)
            else:
                with open(path, "w") as fh:
                    fh.write(body)
            self.assertEqual(self.d.load_plist(path), {} if body is not None else {"EnvironmentVariables": ["TG_STATE_DIR=/x"]})
            with self.assertRaises(self.d.PlistError) as cm:
                self.d.service_env_from(self.d.load_plist(path, strict=True))
            self.assertTrue(path in str(cm.exception) or "EnvironmentVariables" in str(cm.exception), name)
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ), redirect_stdout(out), mock.patch("sys.stderr", err):
                rc = self.d.main(["--plist", path, "--check-cookies", "--state-dir", tempfile.mkdtemp(dir=self.tmp)])
            self.assertIn(rc, (0, 1), name)
            self.assertIn("LaunchAgent plist", out.getvalue(), name)  # a FAIL row in the report instead of a crash
            with mock.patch.dict(os.environ), redirect_stdout(io.StringIO()), mock.patch("sys.stderr", err):
                self.assertEqual(self.d.main(["--plist", path, "--as-service"]), 2, name)  # no running on a guess
            self.assertIn("Fix it", err.getvalue())

    def test_a_mistyped_plist_is_an_error_not_a_silently_ignored_option(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ), mock.patch("sys.stderr", err):
            self.assertEqual(self.d.main(["--plist", os.path.join(self.tmp, "typo.plist"), "--check-cookies"]), 2)
        self.assertIn("typo.plist", err.getvalue())
        self.assertIn("does not exist", err.getvalue())

    def _unwritable(self, state):
        real = os.access
        return mock.patch.object(tg.os, "access",
                                 lambda p, m, *a, **k: False if os.path.abspath(str(p)) == os.path.abspath(state) else real(p, m, *a, **k))

    def test_a_runner_given_a_state_dir_it_cannot_write_falls_back_and_says_so(self):
        state = tempfile.mkdtemp(dir=self.tmp)
        with self._unwritable(state):
            r = tg.Runner(tools=tg.Tools(), state_dir=state)
        self.addCleanup(shutil.rmtree, r.state_dir, True)
        self.assertFalse(r.state_persistent)
        self.assertNotEqual(r.state_dir, state)
        self.assertTrue(os.path.basename(r.state_dir).startswith("travelgrabber-"))

    def test_reset_breaker_on_a_state_dir_it_cannot_write_names_the_real_directory_and_cleans_up(self):
        state = tempfile.mkdtemp(dir=self.tmp)
        tmp_before = set(os.listdir(tempfile.gettempdir()))
        err = io.StringIO()
        with mock.patch.dict(os.environ), self._unwritable(state), mock.patch("sys.stderr", err):
            rc = self.d.main(["--reset-breaker", "--state-dir", state])
        self.assertEqual(rc, 1)
        self.assertIn(state, err.getvalue())  # the configured directory, not a throwaway one
        self.assertEqual({d for d in set(os.listdir(tempfile.gettempdir())) - tmp_before if d.startswith("travelgrabber-")}, set())

    def test_reset_breaker_does_not_claim_success_when_nothing_could_be_written(self):
        state = tempfile.mkdtemp(dir=self.tmp)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ), mock.patch.object(tg.Breaker, "_save", return_value=False), \
                redirect_stdout(out), mock.patch("sys.stderr", err):
            rc = self.d.main(["--reset-breaker", "--state-dir", state])
        self.assertEqual(rc, 1)
        self.assertIn("still in effect", err.getvalue())
        self.assertNotIn("cleared", out.getvalue())

    def test_the_exit_code_follows_the_verdicts(self):
        def run(status):
            out = io.StringIO()

            def sources(rep, runner, do_youtube):
                rep.verdict("youtube", status, "x")
            with mock.patch.dict(os.environ), \
                    mock.patch.object(tg.Tools, "discover", return_value=tg.Tools(ytdlp="/x/yt-dlp", js=None, ffmpeg=None)), \
                    mock.patch.object(self.d, "check_tools", return_value={}), \
                    mock.patch.object(self.d, "check_network"), mock.patch.object(self.d, "check_sources", sources), \
                    redirect_stdout(out):
                return self.d.main(["--state-dir", tempfile.mkdtemp(dir=self.tmp)])
        self.assertEqual(run("OK"), 0)
        self.assertEqual(run("SKIPPED"), 0)
        self.assertEqual(run("BLOCKED"), 1)
        self.assertEqual(run("DEGRADED"), 1)

    def test_the_report_only_mentions_a_restart_when_something_needs_one(self):
        rep = self.d.Report()
        rep.fix(1, "Sign in to YouTube", ["python3 device/tg_login.py"], "because")
        self.assertNotIn("restart the webhook", self.d.render(rep))
        self.assertNotIn("== VERDICT ==", self.d.render(rep))  # and no empty header either
        rep.fix(2, "Install a JavaScript runtime", ["brew install deno"], "needed")
        self.assertIn("restart the webhook", self.d.render(rep))
        rep = self.d.Report()
        rep.fix(1, "Rule out a proxy", [], "x", steps=["set TG_PROXY=direct in the LaunchAgent plist's EnvironmentVariables"])
        self.assertIn("restart the webhook", self.d.render(rep))
        rep.verdict("youtube", "OK", "fine")
        self.assertIn("== VERDICT ==", self.d.render(rep))

    def test_a_paused_youtube_with_a_login_does_not_ask_to_sign_in_again(self):
        r = self.fake_runner()
        with open(r.default_cookie_path(), "w") as fh:
            fh.write(HDR_COOKIES + CookieTests.login())
        os.chmod(r.default_cookie_path(), 0o600)
        for _ in range(2):
            r.breaker.record("youtube", ok=False, blocking=True, code="bot_check")
        rep = self.d.Report()
        self.d.check_sources(rep, r, True)
        self.assertNotIn("Sign in to YouTube", self.titles(rep))
        self.assertIn("YouTube is paused to avoid deepening a block", self.titles(rep))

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
        cls._env = mock.patch.dict(os.environ, {"TG_STATE_DIR": cls.tmp})
        cls._env.start()
        cls.addClassCleanup(cls._env.stop)  # (tearDownClass is not called when setUpClass skips)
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
