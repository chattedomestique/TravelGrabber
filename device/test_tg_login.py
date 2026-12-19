#!/usr/bin/env python3
"""Tests for tg_login.

    python3 device/test_tg_login.py                    # offline: nothing here contacts Google or touches an account
    CHROME=/path/to/chrome python3 device/test_tg_login.py   # name the browser for the real-browser tests
    TG_LIVE=1 python3 device/test_tg_login.py          # also ask the real YouTube about an INVENTED login (one or two yt-dlp runs)

The browser tests drive a REAL headless Chromium against a local site that behaves like a sign-in (HttpOnly login
cookies set after a delay, and a script that keeps "rotating" a cookie the way YouTube's own scripts do).  They use
$CHROME, else a Playwright Chromium, else any Chrome-family browser tg_login itself can find, and are skipped (with
that reason) if there is none.

The suite is hermetic: it runs with every TG_* variable removed, a private HOME and a private temp directory, so it
neither depends on nor disturbs your own settings, and two runs can go at the same time.
"""
import glob
import io
import json
import os
import plistlib
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_login as L  # noqa: E402
import tg_ytdlp as tg  # noqa: E402

DEVICE_DIR = os.path.dirname(os.path.abspath(__file__))


def cookie_line(domain=".youtube.com", exp=4102444800, name="X", val="SECRETVALUE", http_only=False, path="/"):
    return "\t".join([("#HttpOnly_" if http_only else "") + domain, "TRUE" if domain.startswith(".") else "FALSE",
                      path, "TRUE", str(exp), name, val]) + "\n"


HDR = "# Netscape HTTP Cookie File\n"
LOGIN = cookie_line(name="LOGIN_INFO", http_only=True) + cookie_line(name="__Secure-3PAPISID")


def find_test_browser():
    if os.environ.get("CHROME") and os.path.isfile(os.environ["CHROME"]):
        return os.environ["CHROME"]
    hits = sorted(glob.glob("/opt/pw-browsers/chromium-*/chrome-linux*/chrome"))
    if hits:
        return hits[-1]
    b = L.find_browser()  # e.g. a Mac with Chrome installed: the same discovery the tool itself uses
    return b.binary if b else None


_BROWSER = find_test_browser()
try:
    import yt_dlp.cookies  # noqa: F401
    _YTDLP_COOKIES = True
except Exception:  # not installed, or too new for this Python
    _YTDLP_COOKIES = False
NO_BROWSER = "no Chrome-family browser found (set CHROME=/path/to/chrome, or install one)"

_ROOT = ""
_PATCHES = []
_SIGNALS_BEFORE = {}


def setUpModule():
    """Hermetic: no TG_* settings, a private HOME (so no LaunchAgent plist can be found) and a private temp dir."""
    global _ROOT
    # (under /tmp when there is one: the browser's own socket path has to fit in the profile path, so a long
    # $TMPDIR would send every profile to /tmp and the "nothing left behind" checks below would look in the wrong place)
    _ROOT = tempfile.mkdtemp(prefix="tgl-", dir="/tmp" if os.path.isdir("/tmp") else None)
    _PATCHES.append(mock.patch.object(tempfile, "tempdir", _ROOT))
    env = {k: v for k, v in os.environ.items() if not k.startswith("TG_")}
    env.update(TMPDIR=_ROOT, HOME=os.path.join(_ROOT, "home"))
    _PATCHES.append(mock.patch.dict(os.environ, env, clear=True))
    for p in _PATCHES:
        p.start()
    os.makedirs(os.environ["HOME"])
    # Start every test from the signal dispositions a person at a terminal has - not whatever this suite inherited (a
    # background job, `nohup` or a harness leaves SIGINT / SIGHUP ignored, and then "press Ctrl-C" tests test nothing).
    for n in ("SIGINT", "SIGTERM", "SIGHUP"):
        _SIGNALS_BEFORE[n] = signal.signal(getattr(signal, n), signal.default_int_handler if n == "SIGINT" else signal.SIG_DFL)


def tearDownModule():
    for n, h in _SIGNALS_BEFORE.items():
        signal.signal(getattr(signal, n), h)
    for p in reversed(_PATCHES):
        p.stop()
    shutil.rmtree(_ROOT, ignore_errors=True)


def mode(path):
    return oct(os.stat(path).st_mode & 0o777)


# A driver script is a fresh process: it must not inherit "SIGINT ignored" from however the suite was started (a
# background job, `nohup`, a harness) - the tests are about what happens when a person at a terminal presses Ctrl-C.
DRIVER_PRELUDE = ("import signal\nfor _n in ('SIGINT', 'SIGTERM', 'SIGHUP'):\n"
                  "    signal.signal(getattr(signal, _n), signal.default_int_handler if _n == 'SIGINT' else signal.SIG_DFL)\n")


def make_repo(parent):
    """A directory that git would call a work tree (a .git entry is all the guard looks for)."""
    repo = os.path.join(parent, "checkout")
    os.makedirs(os.path.join(repo, ".git"))
    os.makedirs(os.path.join(repo, "sub"))
    return repo


# ------------------------------------------------------------------------------- WebSocket / CDP

def ws_frame(opcode, payload, fin=True):
    """A server->client frame (unmasked)."""
    head = bytes([(0x80 if fin else 0) | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + payload


class FakeWS(threading.Thread):
    """A scripted WebSocket server: completes the handshake, sends `script`, records what the client sent."""

    def __init__(self, script, bad_accept=False, refuse=False):
        super().__init__(daemon=True)
        self.script, self.bad_accept, self.refuse = script, bad_accept, refuse
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.received = []
        self.start()

    @property
    def url(self):
        return "ws://127.0.0.1:%d/devtools/browser/x" % self.port

    def run(self):
        try:
            self._serve()
        finally:
            self.srv.close()

    def _serve(self):
        import base64
        import hashlib
        conn, _ = self.srv.accept()
        conn.settimeout(5)
        req = b""
        while b"\r\n\r\n" not in req:
            req += conn.recv(4096)
        key = [ln.split(": ", 1)[1] for ln in req.decode().split("\r\n") if ln.lower().startswith("sec-websocket-key")][0]
        if self.refuse:
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            conn.close()
            return
        accept = base64.b64encode(hashlib.sha1((key + L._WS_GUID).encode()).digest()).decode()
        if self.bad_accept:
            accept = "AAAA"
        conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
        try:
            for item in self.script:
                if callable(item):  # a reply that depends on what the client sent
                    item(conn, self.received)
                else:
                    conn.sendall(item)
            while True:  # collect the client's frames until it closes
                b1, b2 = conn.recv(2)
                n, masked = b2 & 0x7F, b2 & 0x80
                if n == 126:
                    n = struct.unpack(">H", conn.recv(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", conn.recv(8))[0]
                mask = conn.recv(4) if masked else b""
                data = b""
                while len(data) < n:
                    data += conn.recv(n - len(data))
                if mask:
                    data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                self.received.append((b1 & 0x0F, bool(masked), data))
                if b1 & 0x0F == 0x8:
                    break
        except (OSError, ValueError):
            pass
        conn.close()


class WebSocketTests(unittest.TestCase):
    def connect(self, srv):
        ws = L.WebSocket(srv.url)
        self.addCleanup(ws.close)
        return ws

    def test_text_roundtrip_and_clients_must_mask(self):
        srv = FakeWS([ws_frame(0x1, b'{"hello":"world"}')])
        ws = self.connect(srv)
        self.assertEqual(ws.recv_text(), '{"hello":"world"}')
        ws.send_text("x" * 200)  # needs the 16-bit length form
        ws.close()
        srv.join(3)
        op, masked, data = srv.received[0]
        self.assertEqual((op, masked, data), (0x1, True, b"x" * 200))  # unmasked client frames are a protocol error

    def test_large_message_uses_the_64_bit_length(self):
        big = ("a" * 70000).encode()
        srv = FakeWS([ws_frame(0x1, big)])
        ws = self.connect(srv)
        self.assertEqual(len(ws.recv_text()), 70000)  # a full cookie dump can be this big
        ws.send_text("y" * 70000)
        ws.close()
        srv.join(3)
        self.assertEqual(len(srv.received[0][2]), 70000)

    def test_fragmented_messages_are_reassembled(self):
        srv = FakeWS([ws_frame(0x1, b"he", fin=False), ws_frame(0x0, b"llo ", fin=False), ws_frame(0x0, b"there")])
        self.assertEqual(self.connect(srv).recv_text(), "hello there")

    def test_pings_are_answered_and_skipped(self):
        srv = FakeWS([ws_frame(0x9, b"are-you-there"), ws_frame(0x1, b"after")])
        ws = self.connect(srv)
        self.assertEqual(ws.recv_text(), "after")
        ws.close()
        srv.join(3)
        self.assertEqual(srv.received[0][:3], (0xA, True, b"are-you-there"))  # a pong with the same payload

    def test_a_close_frame_is_an_error_not_a_hang(self):
        srv = FakeWS([ws_frame(0x8, b"")])  # the server then keeps the connection OPEN
        ws = self.connect(srv)
        ws.sock.settimeout(2)
        with self.assertRaises(OSError) as cm:
            ws.recv_text()
        self.assertIn("closed the connection", str(cm.exception))  # from the close frame, not from a later EOF

    def test_a_forged_handshake_is_refused(self):
        with self.assertRaises(OSError):
            L.WebSocket(FakeWS([], bad_accept=True).url)
        with self.assertRaises(OSError):
            L.WebSocket(FakeWS([], refuse=True).url)

    def test_only_loopback_endpoints_are_accepted(self):
        for url in ("ws://example.com:9222/x", "wss://127.0.0.1:9222/x", "http://127.0.0.1:9222/x", "ws://10.0.0.5:9222/x"):
            with self.assertRaises(ValueError):
                L.WebSocket(url)

    def test_a_read_timeout_breaks_the_connection_for_good(self):
        def half_a_frame(conn, received):
            conn.sendall(b"\x81")  # the first byte of a frame, then silence
            time.sleep(1.5)
        ws = self.connect(FakeWS([half_a_frame]))
        ws.sock.settimeout(0.3)
        with self.assertRaises(socket.timeout):
            ws.recv_text()
        self.assertTrue(ws.broken)  # the stream is half-consumed: it must never be read again as if it were framed
        cdp = L.CDP.__new__(L.CDP)
        cdp.ws, cdp._next = ws, 0
        with self.assertRaises(L.CDPError) as cm:
            cdp.call("Storage.getCookies")
        self.assertIn("lost", str(cm.exception))

    def test_the_size_cap_covers_the_whole_fragmented_message(self):
        srv = FakeWS([ws_frame(0x1, b"a" * 600, fin=False), ws_frame(0x0, b"b" * 600)])
        ws = self.connect(srv)
        with mock.patch.object(L.WebSocket, "MAX_MESSAGE", 1000):
            with self.assertRaises(OSError) as cm:
                ws.recv_text()
        self.assertIn("too large", str(cm.exception))

    def test_a_flood_of_pings_still_hits_the_deadline(self):
        def pings(conn, received):
            end = time.time() + 3
            while time.time() < end:
                try:
                    conn.sendall(ws_frame(0x9, b"x"))
                except OSError:
                    return
                time.sleep(0.01)
        ws = self.connect(FakeWS([pings]))
        started = time.time()
        with self.assertRaises(socket.timeout):
            ws.recv_text(deadline=time.time() + 0.4)
        self.assertLess(time.time() - started, 2.5)


class CDPTests(unittest.TestCase):
    @staticmethod
    def read_request(conn):
        conn.settimeout(5)
        b1, b2 = conn.recv(2)
        n = b2 & 0x7F
        mask = conn.recv(4)
        return json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(conn.recv(n))))

    def test_call_matches_ids_and_skips_events(self):
        def respond(conn, received):
            mid = self.read_request(conn)["id"]
            conn.sendall(ws_frame(0x1, json.dumps({"method": "Target.targetCreated", "params": {}}).encode()))
            conn.sendall(ws_frame(0x1, json.dumps({"id": 999, "result": {"not": "mine"}}).encode()))
            conn.sendall(ws_frame(0x1, json.dumps({"id": mid, "result": {"cookies": [1, 2]}}).encode()))
        srv = FakeWS([respond])
        cdp = L.CDP(srv.url)
        self.addCleanup(cdp.close)
        self.assertEqual(cdp.call("Storage.getCookies"), {"cookies": [1, 2]})

    def test_protocol_errors_surface_with_the_method_name(self):
        def respond(conn, received):
            mid = self.read_request(conn)["id"]
            conn.sendall(ws_frame(0x1, json.dumps({"id": mid, "error": {"message": "nope"}}).encode()))
        cdp = L.CDP(FakeWS([respond]).url)
        self.addCleanup(cdp.close)
        with self.assertRaises(L.CDPError) as cm:
            cdp.call("Target.closeTarget")
        self.assertIn("Target.closeTarget", str(cm.exception))
        self.assertIn("nope", str(cm.exception))

    def test_a_reply_that_is_not_json_is_a_protocol_error_not_a_crash(self):
        def respond(conn, received):
            self.read_request(conn)
            conn.sendall(ws_frame(0x1, b"<html>not json</html>"))
        cdp = L.CDP(FakeWS([respond]).url)
        self.addCleanup(cdp.close)
        with self.assertRaises(L.CDPError) as cm:
            cdp.call("Storage.getCookies")
        self.assertIn("not JSON", str(cm.exception))

    def test_a_silent_browser_times_out_and_poisons_the_connection(self):
        cdp = L.CDP(FakeWS([lambda conn, received: time.sleep(1.5)]).url)
        self.addCleanup(cdp.close)
        with self.assertRaises(OSError):  # socket.timeout
            cdp.call("Storage.getCookies", timeout=0.3)
        with self.assertRaises(L.CDPError):
            cdp.call("Storage.getCookies", timeout=0.3)


# --------------------------------------------------------------------------------- the browser

class BrowserDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def exe(self, *parts):
        p = os.path.join(self.tmp, *parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(p, 0o755)
        return p

    def test_finds_a_mac_app_bundle_and_remembers_it_for_open(self):
        binary = self.exe("Applications", "Google Chrome.app", "Contents", "MacOS", "Google Chrome")
        b = L.find_browser(mac_roots=(os.path.join(self.tmp, "Applications"),), path="/nonexistent")
        self.assertEqual((b.binary, b.app), (binary, os.path.join(self.tmp, "Applications", "Google Chrome.app")))

    def test_prefers_chrome_over_other_chromium_browsers(self):
        self.exe("Applications", "Brave Browser.app", "Contents", "MacOS", "Brave Browser")
        chrome = self.exe("Applications", "Google Chrome.app", "Contents", "MacOS", "Google Chrome")
        self.assertEqual(L.find_browser(mac_roots=(os.path.join(self.tmp, "Applications"),), path="/x").binary, chrome)

    def test_finds_a_linux_browser_on_path(self):
        c = self.exe("bin", "chromium")
        self.assertEqual(L.find_browser(mac_roots=(), path=os.path.dirname(c)).binary, c)

    def test_nothing_installed_is_none_and_a_bad_explicit_path_is_an_error(self):
        self.assertIsNone(L.find_browser(mac_roots=(), path="/nonexistent"))
        with self.assertRaises(L.LoginError):
            L.find_browser("/no/such/browser")
        with mock.patch.dict(os.environ, {"TG_BROWSER": "/also/missing"}):
            with self.assertRaises(L.LoginError):
                L.find_browser()

    def test_explicit_beats_discovery(self):
        mine = self.exe("custom", "my-chrome")
        self.assertEqual(L.find_browser(mine).binary, mine)

    def test_an_app_bundle_is_accepted_as_what_a_mac_user_types(self):
        binary = self.exe("Applications", "Fancy.app", "Contents", "MacOS", "FancyExe")
        app = os.path.join(self.tmp, "Applications", "Fancy.app")
        with open(os.path.join(app, "Contents", "Info.plist"), "wb") as fh:
            plistlib.dump({"CFBundleExecutable": "FancyExe"}, fh)
        for given in (app, app + "/"):
            b = L.find_browser(given)
            self.assertEqual((b.binary, b.app), (binary, app))
        with mock.patch.dict(os.environ, {"TG_BROWSER": app}):
            self.assertEqual(L.find_browser().binary, binary)
        # no Info.plist: the executable is named after the bundle
        self.exe("Applications", "Plain.app", "Contents", "MacOS", "Plain")
        self.assertTrue(L.find_browser(os.path.join(self.tmp, "Applications", "Plain.app")).binary.endswith("/Plain"))

    def test_mac_launches_through_open_so_it_reaches_the_desktop(self):
        b = L.Browser("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Google Chrome.app")
        cmd = L.launch_command(b, ["--a", "--b"], "https://x/", platform="darwin")
        self.assertEqual(cmd[:6], ["open", "-n", "-a", "/Applications/Google Chrome.app", "--args", "--a"])
        self.assertEqual(cmd[-1], "https://x/")
        self.assertEqual(L.launch_command(b, ["--a"], "u", platform="linux")[0], b.binary)
        self.assertEqual(L.launch_command(b, ["--a"], "u", platform="darwin", headless=True)[0], b.binary)

    def test_flags_isolate_the_profile_and_keep_the_debugger_local(self):
        flags = L.browser_flags("/tmp/p", 9222)
        self.assertIn("--user-data-dir=/tmp/p", flags)  # Chrome ignores the debug port on the default profile
        self.assertIn("--remote-debugging-address=127.0.0.1", flags)
        self.assertIn("--remote-debugging-port=9222", flags)
        self.assertTrue(any(f in flags for f in ("--use-mock-keychain", "--password-store=basic")))  # no keychain prompt
        self.assertNotIn("--headless=new", flags)
        self.assertIn("--headless=new", L.browser_flags("/tmp/p", 1, headless=True))
        self.assertEqual(L._app_bundle("/Applications/X.app/Contents/MacOS/X"), "/Applications/X.app")
        self.assertIsNone(L._app_bundle("/usr/bin/chromium"))


class LaunchFailureTests(unittest.TestCase):
    """What the person sees when the browser never comes up - the usual state of an SSH-only Mac."""

    def launcher(self, rc, text=b""):
        err = tempfile.TemporaryFile()
        err.write(text)
        self.addCleanup(err.close)
        proc = mock.Mock()
        proc.poll.return_value = rc
        return proc, err

    def test_a_launcher_that_fails_is_reported_at_once_in_its_own_words(self):
        proc, err = self.launcher(3, b"LSOpenURLsWithRole() failed: no GUI session")
        started = time.time()
        with self.assertRaises(L.LoginError) as cm:
            L.debugger_url(L.free_port(), timeout=30, proc=proc, launcher_err=err)
        self.assertLess(time.time() - started, 5)  # not after the full 30 s
        msg = str(cm.exception)
        self.assertIn("exit 3", msg)
        self.assertIn("no GUI session", msg)
        self.assertIn("Screen Sharing", msg)  # the fix: someone must be able to see the screen

    def test_open_exiting_zero_is_normal_and_only_the_missing_port_gives_up(self):
        proc, err = self.launcher(0)
        started = time.time()
        with self.assertRaises(L.LoginError) as cm:
            L.debugger_url(L.free_port(), timeout=1.0, proc=proc, launcher_err=err)
        self.assertGreaterEqual(time.time() - started, 0.9)  # it kept trying for the whole allowance
        self.assertIn("did not open its debugging port", str(cm.exception))
        self.assertIn("Screen Sharing", str(cm.exception))


# ----------------------------------------------------------------------------- the login detector

class DetectorTests(unittest.TestCase):
    """has_youtube_login adapts CDP cookie dicts to yt-dlp's rule; it is what decides when sign-in is over."""

    @staticmethod
    def c(name, domain=".youtube.com", expires=4102444800.0, value="v", path="/", **kw):
        return dict({"name": name, "domain": domain, "expires": expires, "value": value, "path": path}, **kw)

    def test_the_login_needs_both_halves_on_youtube(self):
        ok = [self.c("LOGIN_INFO", httpOnly=True), self.c("__Secure-3PAPISID")]
        self.assertTrue(L.has_youtube_login(ok))
        self.assertFalse(L.has_youtube_login([self.c("LOGIN_INFO")]))  # LOGIN_INFO alone
        self.assertFalse(L.has_youtube_login([self.c("SAPISID")]))  # SAPISID alone
        self.assertFalse(L.has_youtube_login([]))

    def test_google_wide_cookies_are_not_a_youtube_login(self):
        self.assertFalse(L.has_youtube_login([self.c("LOGIN_INFO", ".google.com"), self.c("SAPISID", ".google.com")]))
        self.assertFalse(L.has_youtube_login([self.c("LOGIN_INFO", "accounts.google.com"), self.c("SAPISID")]))

    def test_session_cookies_count_and_expired_ones_do_not(self):
        # CDP reports a session cookie as expires -1 (some versions 0): it is alive for as long as the browser is
        self.assertTrue(L.has_youtube_login([self.c("LOGIN_INFO", expires=-1), self.c("SAPISID", expires=-1)]))
        self.assertTrue(L.has_youtube_login([self.c("LOGIN_INFO", expires=0), self.c("SAPISID", expires=0)]))
        self.assertFalse(L.has_youtube_login([self.c("LOGIN_INFO"), self.c("SAPISID", expires=time.time() - 100)]))

    def test_it_follows_ytdlps_rule_about_where_a_cookie_applies(self):
        self.assertFalse(L.has_youtube_login([self.c("LOGIN_INFO", "music.youtube.com"), self.c("SAPISID")]))
        self.assertFalse(L.has_youtube_login([self.c("LOGIN_INFO", path="/watch"), self.c("SAPISID")]))
        self.assertFalse(L.has_youtube_login([self.c("LOGIN_INFO"), self.c("SAPISID", value="")]))  # empty is not a sid
        self.assertTrue(L.has_youtube_login([self.c("LOGIN_INFO", "www.youtube.com"), self.c("SAPISID", "www.youtube.com")]))


# ------------------------------------------------------------------------------- saving safely

class RepoGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_inside_git_repo_finds_the_work_tree(self):
        repo = make_repo(self.tmp)
        self.assertEqual(L.inside_git_repo(os.path.join(repo, "sub", "x.txt")), os.path.realpath(repo))
        self.assertEqual(L.inside_git_repo(os.path.join(repo, "not", "yet", "created.txt")), os.path.realpath(repo))
        self.assertIsNone(L.inside_git_repo(os.path.join(self.tmp, "state", "x")))

    def test_a_symlink_into_a_checkout_does_not_hide_it(self):
        repo = make_repo(self.tmp)
        link = os.path.join(self.tmp, "innocent-looking")
        os.symlink(os.path.join(repo, "sub"), link)
        self.assertEqual(L.inside_git_repo(os.path.join(link, "cookies.txt")), os.path.realpath(repo))

    def test_a_tilde_is_expanded_before_the_check(self):
        repo = make_repo(os.environ["HOME"])
        self.assertEqual(L.inside_git_repo("~/checkout/sub/x"), os.path.realpath(repo))

    def test_preflight_refuses_names_the_way_out_and_creates_nothing(self):
        repo = make_repo(self.tmp)
        target = os.path.join(repo, "sub", "state", "youtube-cookies.txt")
        with self.assertRaises(L.LoginError) as cm:
            L.preflight(target)
        self.assertIn("git repository", str(cm.exception))
        self.assertIn("--allow-in-repo", str(cm.exception))  # the escape hatch is no longer a secret
        self.assertIn("--out", str(cm.exception))
        self.assertFalse(os.path.exists(os.path.dirname(target)))
        self.assertEqual(L.preflight(target, allow_in_repo=True), target)

    def test_preflight_makes_a_private_folder_and_rejects_an_unwritable_one(self):
        out = L.preflight(os.path.join(self.tmp, "a", "b", "c.txt"))
        self.assertEqual(mode(os.path.dirname(out)), "0o700")
        with mock.patch.object(L.os, "access", return_value=False):
            with self.assertRaises(L.LoginError) as cm:
                L.preflight(os.path.join(self.tmp, "a", "b", "d.txt"))
        self.assertIn("not writable", str(cm.exception))
        with mock.patch.object(L.os, "makedirs", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(L.LoginError) as cm:
                L.preflight(os.path.join(self.tmp, "x", "y.txt"))
        self.assertIn("Permission denied", str(cm.exception))


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = os.path.join(self.tmp, "state", "youtube-cookies.txt")

    def stray(self):
        return sorted(set(os.listdir(os.path.dirname(self.out))) - {"youtube-cookies.txt", "youtube-cookies.txt.lock",
                                                                    "youtube-cookies.txt.prev"})

    def read(self, p):
        with open(p) as fh:
            return fh.read()

    def test_written_private_atomically_with_no_stray_files(self):
        v = L.install(HDR + LOGIN, self.out)
        self.assertTrue(v["ok"] and v["authenticated"])
        self.assertEqual(mode(self.out), "0o600")
        self.assertEqual(mode(os.path.dirname(self.out)), "0o700")
        self.assertEqual(self.stray(), [])

    def test_the_staged_file_is_private_when_it_becomes_the_login(self):
        seen = []
        real = os.replace

        def spy(src, dst):
            seen.append((os.path.basename(dst), mode(src)))  # the mode at the moment it appears under its real name
            return real(src, dst)
        L.install(HDR + LOGIN, self.out)
        with mock.patch.object(L.os, "replace", spy):
            L.install(HDR + cookie_line(name="LOGIN_INFO", val="NEWER") + cookie_line(name="SAPISID", val="NEWER"), self.out)
        self.assertEqual({d for d, _ in seen}, {"youtube-cookies.txt", "youtube-cookies.txt.prev"})
        self.assertEqual({m for _, m in seen}, {"0o600"})  # .prev included: never 0644-then-chmod

    def test_a_relogin_keeps_the_previous_login_as_prev(self):
        L.install(HDR + LOGIN, self.out)
        newer = HDR + cookie_line(name="LOGIN_INFO", val="NEWER") + cookie_line(name="SAPISID", val="NEWER")
        L.install(newer, self.out)
        self.assertIn("NEWER", self.read(self.out))
        self.assertIn("SECRETVALUE", self.read(self.out + ".prev"))
        self.assertEqual(mode(self.out + ".prev"), "0o600")

    def test_a_structurally_bad_login_never_replaces_a_working_one(self):
        L.install(HDR + LOGIN, self.out)
        good = self.read(self.out)
        with self.assertRaises(L.LoginError) as cm:
            L.install(HDR + cookie_line(name="PREF"), self.out)  # visited YouTube but isn't signed in
        self.assertIn("LOGIN_INFO", str(cm.exception))
        self.assertEqual(self.read(self.out), good)
        self.assertEqual(self.stray(), [])  # temp file cleaned up

    def test_a_login_youtube_rejects_never_replaces_a_working_one_and_never_rotates_prev(self):
        L.install(HDR + LOGIN, self.out)
        L.install(HDR + cookie_line(name="LOGIN_INFO", val="L1") + cookie_line(name="SAPISID", val="L1"), self.out)
        good, prev = self.read(self.out), self.read(self.out + ".prev")
        dead = HDR + cookie_line(name="LOGIN_INFO", val="DEAD") + cookie_line(name="SAPISID", val="DEAD")
        reject = lambda p: {"status": "rejected", "detail": "YouTube rejected this session."}  # noqa: E731
        for _ in range(3):  # however many times it is tried
            with self.assertRaises(L.LoginError) as cm:
                L.install(dead, self.out, verify=True, verifier=reject)
            self.assertIn("is still the one in use", str(cm.exception))
        self.assertEqual((self.read(self.out), self.read(self.out + ".prev")), (good, prev))
        self.assertEqual(self.stray(), [])

    def test_with_nothing_saved_a_rejected_login_says_nothing_was_saved(self):
        with self.assertRaises(L.LoginError) as cm:
            L.install(HDR + LOGIN, self.out, verify=True, verifier=lambda p: {"status": "rejected", "detail": "No."})
        self.assertIn("Nothing was saved", str(cm.exception))
        self.assertFalse(os.path.exists(self.out))

    def test_the_candidate_is_what_gets_tried_and_it_is_private_while_tried(self):
        L.install(HDR + LOGIN, self.out)
        before = self.read(self.out)
        tried = []

        def verifier(path):
            tried.append((path, mode(path), self.read(path), self.read(self.out)))
            open(path + ".lock", "w").close()  # what the Runner's cookie_lock leaves beside the file it was given
            return {"status": "works", "detail": "ok"}
        newer = HDR + cookie_line(name="LOGIN_INFO", val="NEWER") + cookie_line(name="SAPISID", val="NEWER")
        v = L.install(newer, self.out, verify=True, verifier=verifier)
        path, m, candidate, master_then = tried[0]
        self.assertNotEqual(path, self.out)  # the candidate, not the login in use
        self.assertEqual((m, candidate, master_then), ("0o600", newer, before))  # master untouched until it passed
        self.assertEqual(v["verify"]["status"], "works")
        self.assertEqual(self.read(self.out), newer)
        self.assertEqual(self.stray(), [])
        self.assertFalse(os.path.exists(path + ".lock"))  # the candidate's lock file is not left behind

    def test_blocked_or_unknown_logins_are_still_installed_because_the_login_is_not_the_problem(self):
        for status in ("logged_in_but_blocked", "unknown"):
            out = os.path.join(self.tmp, status, "c.txt")
            v = L.install(HDR + LOGIN, out, verify=True, verifier=lambda p, s=status: {"status": s, "detail": "x"})
            self.assertEqual(v["verify"]["status"], status)
            self.assertTrue(os.path.isfile(out))

    def test_installing_waits_for_whoever_holds_the_login_lock(self):
        L.install(HDR + LOGIN, self.out)
        done = threading.Event()

        def late():
            L.install(HDR + cookie_line(name="LOGIN_INFO", val="L2") + cookie_line(name="SAPISID", val="L2"), self.out)
            done.set()
        with tg.cookie_lock(self.out) as held:
            self.assertTrue(held)
            t = threading.Thread(target=late)
            t.start()
            self.assertFalse(done.wait(0.7))  # blocked on the lock, not racing a merge-back
            self.assertIn("SECRETVALUE", self.read(self.out))
        t.join(10)
        self.assertTrue(done.is_set())
        self.assertIn("L2", self.read(self.out))

    def test_a_credential_is_never_written_inside_a_git_repo(self):
        repo = make_repo(self.tmp)
        inside = os.path.join(repo, "sub", "should-never-exist.txt")
        with self.assertRaises(L.LoginError) as cm:
            L.install(HDR + LOGIN, inside)
        self.assertIn("git repository", str(cm.exception))
        self.assertFalse(os.path.exists(inside))

    def test_import_keeps_only_youtube_and_says_how_much_it_dropped(self):
        src = os.path.join(self.tmp, "export.txt")
        with open(src, "w") as fh:
            fh.write(HDR + LOGIN + cookie_line(".google.com", name="SID", val="GOOGLE-SECRET") +
                     cookie_line(".example.com", name="t", val="OTHER"))
        text, dropped = L.read_import(src)
        L.install(text, self.out)
        self.assertEqual(dropped, 2)
        body = self.read(self.out)
        self.assertNotIn("GOOGLE-SECRET", body)  # an everything-export is cut down to what yt-dlp can use
        self.assertNotIn("OTHER", body)
        self.assertTrue(tg.validate_cookie_file(self.out)["authenticated"])

    def test_import_errors_are_plain(self):
        for body, msg in (("", "no youtube.com cookies"), (HDR + cookie_line(".example.com"), "no youtube.com cookies"),
                          (HDR + cookie_line(name="PREF"), "LOGIN_INFO")):
            src = os.path.join(self.tmp, "e.txt")
            with open(src, "w") as fh:
                fh.write(body)
            with self.assertRaises(L.LoginError) as cm:
                L.install(L.read_import(src)[0], self.out)
            self.assertIn(msg, str(cm.exception))
        with self.assertRaises(L.LoginError):
            L.read_import(os.path.join(self.tmp, "missing.txt"))
        self.assertFalse(os.path.exists(self.out))

    def test_what_to_tell_the_person_about_the_export_they_imported_from(self):
        src = os.path.join(self.tmp, "export.txt")
        with open(src, "w") as fh:
            fh.write(HDR + LOGIN)
        os.chmod(src, 0o644)
        notes = "\n".join(L.import_notes(src, 3))
        self.assertIn("rm %s" % shlex.quote(src), notes)  # the exact command, with the real path
        self.assertIn("3 cookies for other sites", notes)
        self.assertEqual(mode(src), "0o600")  # a world-readable credential is made private ...
        self.assertIn("now owner-only", notes)
        self.assertTrue(os.path.exists(src))  # ... but never deleted behind the person's back
        repo = make_repo(self.tmp)
        inside = os.path.join(repo, "sub", "x.txt")
        open(inside, "w").close()
        self.assertIn("do not commit", "\n".join(L.import_notes(inside, 0)))

    def test_the_delete_hint_is_safe_to_paste_whatever_the_file_is_called(self):
        work = tempfile.mkdtemp(dir=self.tmp)
        for name in ("a$(touch PWNED).txt", "it's `id`.txt", 'say "hi" ; touch PWNED2.txt', "plain.txt"):
            src = os.path.join(work, name)
            with open(src, "w") as fh:
                fh.write(HDR + LOGIN)
            line = [ln for ln in L.import_notes(src, None) if "delete it now" in ln][0]
            command = line.split(":  rm ", 1)[1]
            # run the pasted text with `printf %s` in place of `rm`: the shell must hand back exactly the file's path
            r = subprocess.run(["sh", "-c", "printf %s " + command], capture_output=True, text=True, cwd=work)
            self.assertEqual((r.returncode, r.stdout), (0, src), name)
        self.assertEqual(sorted(f for f in os.listdir(work) if f.startswith("PWNED")), [])  # nothing was executed

    def test_a_count_is_only_claimed_when_it_is_known(self):
        src = os.path.join(self.tmp, "x.txt")
        open(src, "w").close()
        self.assertNotIn("cookies for other sites", "\n".join(L.import_notes(src)))  # (the failure path has no count)

    def test_the_destination_is_vetted_completely_before_anyone_signs_in(self):
        os.makedirs(os.path.dirname(self.out))
        os.makedirs(self.out)  # --out was given a directory
        with self.assertRaises(L.LoginError) as cm:
            L.preflight(self.out)
        self.assertIn(self.out, str(cm.exception))
        self.assertIn("FILE name", str(cm.exception))
        os.rmdir(self.out)
        os.makedirs(self.out + ".prev")  # the backup's place is taken by a directory
        with self.assertRaises(L.LoginError) as cm:
            L.preflight(self.out)
        self.assertIn(self.out + ".prev", str(cm.exception))
        os.rmdir(self.out + ".prev")
        with open(self.out, "w") as fh:  # an existing login this user can't touch (e.g. left by `sudo`)
            fh.write(HDR + LOGIN)
        real = os.access
        with mock.patch.object(L.os, "access", lambda p, m: False if str(p) == self.out else real(p, m)):
            with self.assertRaises(L.LoginError) as cm:
                L.preflight(self.out)
        self.assertIn(self.out, str(cm.exception))
        self.assertIn("sudo", str(cm.exception))
        self.assertEqual(L.preflight(self.out), self.out)  # and a normal existing login is fine

    def test_a_signal_during_the_swap_waits_until_the_swap_is_done(self):
        L.install(HDR + LOGIN, self.out)
        newer = HDR + cookie_line(name="LOGIN_INFO", val="NEWER") + cookie_line(name="SAPISID", val="NEWER")
        fd, staged = tempfile.mkstemp(dir=os.path.dirname(self.out), prefix=".youtube-cookies-")
        with os.fdopen(fd, "w") as fh:
            fh.write(newer)
        real_replace = os.replace
        progress = {}

        def kill_myself_then_replace(src, dst):
            os.kill(os.getpid(), signal.SIGTERM)  # arrives mid-swap: must be held back, not delivered yet
            self.assertNotIn("committed", progress)
            return real_replace(src, dst)
        prev = L._catch_hangups()
        self.addCleanup(L._restore_signals, prev)
        with mock.patch.object(L.os, "replace", kill_myself_then_replace):
            with self.assertRaises(KeyboardInterrupt):  # delivered the moment the swap is over
                L.commit(staged, self.out, progress=progress)
        self.assertTrue(progress["committed"])
        self.assertIn("NEWER", self.read(self.out))  # the swap completed in full ...
        self.assertIn("SECRETVALUE", self.read(self.out + ".prev"))  # ... including the backup

    def test_a_signal_that_was_already_ignored_stays_ignored(self):
        before = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # e.g. `nohup tg_login.py ...`
        try:
            prev = L._catch_hangups()
            self.assertNotIn(signal.SIGHUP, prev)
            self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)  # nobody asked us to override that
            L._restore_signals(prev)
        finally:
            signal.signal(signal.SIGHUP, before)

    def test_a_second_stop_request_while_unwinding_changes_nothing(self):
        prev = L._catch_hangups()
        self.addCleanup(L._restore_signals, prev)
        with self.assertRaises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(1)
        os.kill(os.getpid(), signal.SIGINT)  # impatient: it must not raise again before the cleanup has even begun
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.2)
        L._restore_signals(prev)
        prev2 = L._catch_hangups()  # (a fresh run starts afresh)
        self.addCleanup(L._restore_signals, prev2)
        with self.assertRaises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)

    def test_a_self_import_keeps_no_backup_of_the_wide_file(self):
        L.install(HDR + LOGIN, self.out)
        L.install(HDR + LOGIN, self.out, keep_prev=False)
        self.assertEqual(os.path.exists(self.out + ".prev"), False)


# ------------------------------------------------------------------------- is the login working?

FAKE_YTDLP = r'''#!@PY@
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
if "-v" in argv:
    sys.exit(1)
cfg = json.load(open(os.path.join(here, "behaviour.json")))
ck = argv[argv.index("--cookies") + 1] if "--cookies" in argv else None
if ck and "write" in cfg:
    open(ck, "w").write(cfg["write"])
sys.stderr.write(cfg.get("stderr", ""))
sys.stdout.write(cfg.get("stdout", "null"))
sys.exit(cfg.get("rc", 0))
'''
STALE = ("WARNING: [youtube] The provided YouTube account cookies are no longer valid. They have likely been rotated "
         "in the browser as a security measure.\n")
BOT = "ERROR: [youtube] jNQXAC9IVRw: Sign in to confirm you\u2019re not a bot. Use --cookies for the authentication.\n"


class FakeYtdlpCase(unittest.TestCase):
    """A yt-dlp that behaves as behaviour.json says (what YouTube said, and what it did to the cookie jar)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        fake = os.path.join(self.tmp, "yt-dlp")
        with open(fake, "w") as fh:
            fh.write(FAKE_YTDLP.replace("@PY@", sys.executable))
        os.chmod(fake, 0o755)
        self.fake = fake
        self.cookies = os.path.join(self.tmp, "c.txt")
        with open(self.cookies, "w") as fh:
            fh.write(HDR + LOGIN)
        os.chmod(self.cookies, 0o600)
        p = mock.patch.object(tg.Tools, "discover", return_value=tg.Tools(ytdlp=fake, js=None, ffmpeg=None))
        p.start()
        self.addCleanup(p.stop)

    def behave(self, **cfg):
        with open(os.path.join(self.tmp, "behaviour.json"), "w") as fh:
            json.dump(cfg, fh)


class VerifyTests(FakeYtdlpCase):
    def test_works(self):
        self.behave(stdout=json.dumps({"title": "Me at the zoo"}), write=HDR + LOGIN)
        self.assertEqual(L.verify_login(self.cookies)["status"], "works")

    def test_a_rejected_session_is_named_even_though_the_result_is_also_a_bot_check(self):
        # What YouTube really did to cookies it had invalidated: warning, then the bot check.
        self.behave(stderr=STALE + BOT, rc=1, write=HDR + cookie_line(name="PREF"))
        res = L.verify_login(self.cookies)
        self.assertEqual(res["status"], "rejected")
        self.assertIn("Sign in again", res["detail"])
        with open(self.cookies) as fh:
            self.assertEqual(fh.read(), HDR + LOGIN)  # and the verification did not damage the file

    def test_the_warning_alone_is_enough_to_reject(self):
        self.behave(stderr=STALE + BOT, rc=1, write=HDR + LOGIN)  # the jar still looks logged in; YouTube said otherwise
        self.assertEqual(L.verify_login(self.cookies)["status"], "rejected")

    def test_a_valid_login_on_a_distrusted_ip_is_a_different_problem(self):
        self.behave(stderr=BOT, rc=1, write=HDR + LOGIN)  # still logged in at the end, still bot-checked
        res = L.verify_login(self.cookies)
        self.assertEqual(res["status"], "logged_in_but_blocked")
        self.assertIn("can't fix", res["detail"])
        self.assertNotIn("login is valid", res["detail"])  # YouTube did not VOUCH for it, it merely did not invalidate it

    def test_a_bot_check_without_proof_the_login_survived_is_unknown_not_blocked(self):
        # yt-dlp's save was cut off: a half-written jar says nothing about the session
        self.behave(stderr=BOT, rc=1, write=HDR + LOGIN.rstrip("\n"))
        self.assertEqual(L.verify_login(self.cookies)["status"], "unknown")

    def test_anything_else_is_unknown_not_a_false_verdict(self):
        self.behave(stderr="ERROR: [youtube] x: Video unavailable\n", rc=1, write=HDR + LOGIN)
        self.assertEqual(L.verify_login(self.cookies)["status"], "unknown")

    def test_verification_never_pauses_the_service(self):
        self.behave(stderr=BOT, rc=1, write=HDR + LOGIN)
        real_state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, real_state, True)
        with mock.patch.dict(os.environ, {"TG_STATE_DIR": real_state}):
            L.verify_login(self.cookies)
        self.assertEqual(os.listdir(real_state), [])  # the service's breaker/state dir was never touched

    def test_a_check_never_rewrites_the_login_it_checks(self):
        rotated = HDR + LOGIN + cookie_line(name="__Secure-1PSIDTS", val="ROTATED")
        self.behave(stdout=json.dumps({"title": "x"}), write=rotated)  # YouTube refreshed a cookie during the check
        def snapshot():
            with open(self.cookies) as fh:
                return (fh.read(), os.stat(self.cookies).st_ino, os.stat(self.cookies).st_mtime_ns)
        before = snapshot()
        self.assertEqual(L.verify_login(self.cookies)["status"], "works")
        self.assertEqual(snapshot(), before)
        self.assertFalse(os.path.exists(self.cookies + ".lock"))  # no lock file beside it either

    def test_the_scratch_directory_is_removed(self):
        self.behave(stdout=json.dumps({"title": "x"}), write=HDR + LOGIN)
        before = set(os.listdir(tempfile.gettempdir()))
        L.verify_login(self.cookies)
        self.assertEqual(set(os.listdir(tempfile.gettempdir())), before)


class ClearPauseTests(unittest.TestCase):
    def test_a_pause_left_by_the_old_login_is_cleared_and_other_hosts_are_left_alone(self):
        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state, True)
        path = os.path.join(state, "breaker.json")
        b = tg.Breaker(path=path)
        for key in ("youtube", "youtube:search", "bandcamp"):
            b.record(key, ok=False, blocking=True, code="bot_check")
            b.record(key, ok=False, blocking=True, code="bot_check")
        self.assertTrue(b.snapshot()["youtube"]["open"])
        self.assertTrue(L.clear_youtube_pause(state))
        again = tg.Breaker(path=path).snapshot()
        self.assertNotIn("youtube", again)
        self.assertNotIn("youtube:search", again)
        self.assertTrue(again["bandcamp"]["open"])
        self.assertFalse(L.clear_youtube_pause(state))  # nothing left to clear
        self.assertFalse(L.clear_youtube_pause(os.path.join(state, "missing")))

    def test_a_pause_that_could_not_be_cleared_is_not_reported_as_cleared(self):
        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state, True)
        b = tg.Breaker(path=os.path.join(state, "breaker.json"))
        b.record("youtube", ok=False, blocking=True)
        b.record("youtube", ok=False, blocking=True)
        with mock.patch.object(tg.Breaker, "_save", return_value=False):
            self.assertIsNone(L.clear_youtube_pause(state))  # None: it was there and is STILL there
        self.assertTrue(tg.Breaker(path=os.path.join(state, "breaker.json")).snapshot()["youtube"]["open"])


# -------------------------------------------------------------------------------- the CLI

class TargetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def plist(self, env, name="com.example.downie-webhook.plist"):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as fh:
            plistlib.dump({"Label": "com.example.downie-webhook", "EnvironmentVariables": env}, fh)
        return p

    def test_the_service_environment_wins_over_the_shell(self):
        p = self.plist({"TG_STATE_DIR": "/srv/tg-state"})
        with mock.patch.dict(os.environ, {"TG_STATE_DIR": "/somewhere/else"}):
            t = L.resolve_target(p)
        self.assertEqual(t["path"], "/srv/tg-state/youtube-cookies.txt")
        self.assertEqual(t["state_dir"], "/srv/tg-state")
        self.assertIn(p, t["source"])

    def test_it_resolves_the_login_exactly_as_the_runner_does(self):
        old = os.path.join(self.tmp, "old.txt")
        open(old, "w").close()
        for env in ({"TG_STATE_DIR": os.path.join(self.tmp, "state")},
                    {"TG_STATE_DIR": os.path.join(self.tmp, "state"), "TG_COOKIES": old}):
            t = L.resolve_target(self.plist(env))
            with mock.patch.dict(os.environ, env):  # the service's own view of the same settings
                runner = tg.Runner(tools=tg.Tools())
            self.assertEqual(t["state_dir"], runner.state_dir)
            self.assertEqual(t["path"], runner.cookies or runner.default_cookie_path())
        self.assertEqual(t["path"], old)  # TG_COOKIES beats the state dir ...
        self.assertEqual(t["state_dir"], os.path.join(self.tmp, "state"))  # ... but the pause still lives in the state dir

    def test_with_no_plist_the_shell_decides(self):
        with mock.patch.dict(os.environ, {"TG_STATE_DIR": os.path.join(self.tmp, "mine")}):
            t = L.resolve_target()
        self.assertEqual(t["path"], os.path.join(self.tmp, "mine", "youtube-cookies.txt"))
        self.assertIn("this shell", t["source"])

    def test_a_plist_that_cannot_be_read_is_an_error_naming_the_file_never_a_guess(self):
        cases = {"truncated.plist": b"<?xml version='1.0'?><plist version='1.0'><dict><key>EnvironmentVariables",
                 "empty.plist": b"",
                 "garbage.plist": b"\x00\x01 not a plist",
                 "toplevel-array.plist": plistlib.dumps(["a", "b"]),
                 "env-array.plist": plistlib.dumps({"EnvironmentVariables": ["TG_STATE_DIR=/x"]})}
        for name, body in cases.items():
            path = os.path.join(self.tmp, name)
            with open(path, "wb") as fh:
                fh.write(body)
            with self.assertRaises(L.LoginError) as cm:
                L.resolve_target(path)
            self.assertTrue(name in str(cm.exception) or "EnvironmentVariables" in str(cm.exception), (name, str(cm.exception)))

    def test_a_valid_plist_without_settings_means_defaults_and_says_it_read_the_plist(self):
        path = os.path.join(self.tmp, "x-downie-webhook.plist")
        with open(path, "wb") as fh:
            plistlib.dump({"Label": "x"}, fh)  # parsed fine, just no EnvironmentVariables
        with mock.patch.dict(os.environ, {"TG_STATE_DIR": "/shell/only"}):
            t = L.resolve_target(path)
        self.assertNotEqual(t["state_dir"], "/shell/only")  # the service would not see the shell's variable
        self.assertIn(path, t["source"])

    def test_the_services_tg_settings_apply_to_a_check_and_are_put_back(self):
        with mock.patch.dict(os.environ, {"TG_PROXY": "inherit"}):
            with L._service_settings({"TG_PROXY": "direct", "TG_STATE_DIR": "/not/this", "PATH": "/nowhere", "TG_NEW": "1"}):
                self.assertEqual(os.environ["TG_PROXY"], "direct")  # a check is judged the way the service would see it
                self.assertEqual(os.environ["TG_NEW"], "1")
                self.assertNotEqual(os.environ.get("TG_STATE_DIR"), "/not/this")  # (a check has its own state and login)
                self.assertNotEqual(os.environ["PATH"], "/nowhere")  # (and only TG_* settings, never PATH or HOME)
            self.assertEqual(os.environ["TG_PROXY"], "inherit")
            self.assertNotIn("TG_NEW", os.environ)
        with L._service_settings(None):
            pass

    def test_a_plist_that_was_named_but_is_not_there_is_an_error_not_a_silent_fallback(self):
        with self.assertRaises(L.LoginError):
            L.resolve_target(os.path.join(self.tmp, "nope.plist"))

    def test_the_default_location_is_outside_any_repo(self):
        self.assertIsNone(L.inside_git_repo(L.resolve_target()["path"]))


class CLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = os.path.join(self.tmp, "s", "youtube-cookies.txt")
        self.state = os.path.join(self.tmp, "svc")
        env = mock.patch.dict(os.environ, {"TG_STATE_DIR": self.state})
        env.start()
        self.addCleanup(env.stop)
        reap = mock.patch.object(L, "reap_stale_profiles", return_value=0)  # (the real one scans and kills in /tmp)
        self.reaper = reap.start()
        self.addCleanup(reap.stop)
        self.target = os.path.join(self.state, "youtube-cookies.txt")

    def run_main(self, *argv):
        o, e = io.StringIO(), io.StringIO()
        with redirect_stdout(o), redirect_stderr(e):
            code = L.main(list(argv))
        return code, o.getvalue(), e.getvalue()

    @staticmethod
    def read(path):
        with open(path) as fh:
            return fh.read()

    def export(self, body=None, name="x.txt"):
        src = os.path.join(self.tmp, name)
        with open(src, "w") as fh:
            fh.write(body if body is not None else HDR + LOGIN + cookie_line(".example.com", val="OTHERSITE"))
        return src

    def test_import_then_check(self):
        src = self.export()
        code, out, err = self.run_main("--import", src, "--out", self.out, "--no-verify")
        self.assertEqual(code, 0, err)
        self.assertIn("Saved: %s" % self.out, out)
        self.assertIn("NOT tried on YouTube", out)  # --no-verify says so, instead of implying it works
        self.assertIn("1 cookies for other sites", out)
        self.assertIn("rm %s" % shlex.quote(src), out)  # and how to get rid of the all-sites export
        self.assertNotIn("SECRETVALUE", out + err)  # values never printed
        code, out, _ = self.run_main("--check", "--out", self.out)
        self.assertEqual(code, 0)
        self.assertIn("logged in per yt-dlp's rule: yes", out)
        self.assertIn("structure and expiry only", out)  # --check does not pretend to ask YouTube

    def test_saving_somewhere_the_webhook_does_not_read_is_called_out(self):
        code, out, err = self.run_main("--import", self.export(), "--out", self.out, "--no-verify")
        self.assertEqual(code, 0, err)
        self.assertIn("The webhook reads its login from: %s" % self.target, out)
        self.assertIn("WARNING: you saved the login somewhere else", out)
        code, out, err = self.run_main("--import", self.export(), "--no-verify")  # the default: where it reads
        self.assertEqual(code, 0, err)
        self.assertIn("Saved: %s" % self.target, out)
        self.assertNotIn("WARNING: you saved", out)

    def test_a_rejected_login_exits_1_saves_nothing_and_keeps_the_working_one(self):
        self.run_main("--import", self.export(), "--no-verify")
        before = self.read(self.target)
        newer = self.export(HDR + cookie_line(name="LOGIN_INFO", val="NEW") + cookie_line(name="SAPISID", val="NEW"), "n.txt")
        with mock.patch.object(L, "verify_login", return_value={"status": "rejected", "detail": "YouTube said no."}):
            code, out, err = self.run_main("--import", newer)
        self.assertEqual(code, 1)
        self.assertIn("YouTube said no.", err)
        self.assertIn("still the one in use", err)
        self.assertNotIn("Saved:", out)
        self.assertNotIn("Nothing else to configure", out + err)
        self.assertEqual(self.read(self.target), before)

    def test_a_login_that_could_not_be_tried_is_saved_but_exits_2(self):
        with mock.patch.object(L, "verify_login", return_value={"status": "unknown", "detail": "dns_error: no network"}):
            code, out, _ = self.run_main("--import", self.export())
        self.assertEqual(code, 2)
        self.assertIn("unknown - dns_error: no network", out)
        self.assertTrue(os.path.isfile(self.target))

    def test_a_good_login_exits_0_and_ends_a_pause_the_old_one_caused(self):
        os.makedirs(self.state)
        b = tg.Breaker(path=os.path.join(self.state, "breaker.json"))
        b.record("youtube", ok=False, blocking=True, code="bot_check")
        b.record("youtube", ok=False, blocking=True, code="bot_check")
        with mock.patch.object(L, "verify_login", return_value={"status": "works", "detail": "fine"}):
            code, out, err = self.run_main("--import", self.export())
        self.assertEqual(code, 0, err)
        self.assertIn("YouTube says: works", out)
        self.assertIn("pause left by the old login was cleared", out)
        self.assertNotIn("youtube", tg.Breaker(path=os.path.join(self.state, "breaker.json")).snapshot())

    def test_the_closing_note_does_not_promise_what_it_cannot_know(self):
        code, out, _ = self.run_main("--import", self.export(), "--no-verify")
        self.assertEqual(code, 0)
        self.assertIn("If the webhook runs on device/tg_ytdlp.py", out)  # a condition, not a guarantee
        self.assertNotIn("Nothing else to configure", out)

    def test_importing_the_saved_login_onto_itself_neither_tells_you_to_delete_it_nor_deletes_it(self):
        wide = self.export(HDR + LOGIN + cookie_line(".google.com", name="SID", val="GOOGLE-SECRET"))
        self.run_main("--import", wide, "--no-verify")
        self.assertTrue(os.path.exists(self.target + ".prev") is False)  # (first install: nothing to back up)
        with open(self.target, "a") as fh:  # the saved file picks up other-site cookies by hand
            fh.write(cookie_line(".example.com", name="t", val="OTHER-SITE"))
        code, out, err = self.run_main("--import", self.target, "--no-verify")
        self.assertEqual(code, 0, err)
        self.assertNotIn("rm ", out)  # it would delete the live login
        self.assertIn("IS the saved login", out)
        self.assertNotIn("OTHER-SITE", self.read(self.target))  # stripped in place
        self.assertTrue(tg.validate_cookie_file(self.target)["authenticated"])
        self.assertFalse(os.path.exists(self.target + ".prev"))  # and the wide copy was not kept as a backup either
        code, out, err = self.run_main("--import", self.target, "--no-verify", "--delete-source")
        self.assertEqual(code, 1)
        self.assertIn("would delete the saved login itself", err)
        self.assertTrue(os.path.exists(self.target))  # the login is still there
        code, out, err = self.run_main("--import", os.path.relpath(self.target), "--no-verify", "--out", self.target)
        self.assertEqual(code, 0, err)  # the same file by another spelling is recognised too

    def test_a_failed_import_still_says_what_to_do_with_the_export(self):
        src = self.export()
        with mock.patch.object(L, "verify_login", return_value={"status": "rejected", "detail": "YouTube said no."}):
            code, out, err = self.run_main("--import", src)
        self.assertEqual(code, 1)
        self.assertIn("rm %s" % shlex.quote(src), err)  # the export is just as dangerous when the login was rejected
        self.assertTrue(os.path.exists(src))  # (and never deleted for the person)
        code, out, err = self.run_main("--import", os.path.join(self.tmp, "missing.txt"))
        self.assertEqual(code, 1)
        self.assertNotIn("rm ", err)  # nothing to delete

    def test_a_bad_destination_is_named_with_its_path_not_just_its_reason(self):
        with mock.patch.object(L, "install", side_effect=PermissionError(13, "Permission denied", "/some/dir/file")):
            code, _, err = self.run_main("--import", self.export(), "--out", self.out)
        self.assertEqual(code, 1)
        self.assertIn("Permission denied: /some/dir/file", err)
        os.makedirs(self.out)
        launched = []
        with mock.patch.object(L, "find_browser", side_effect=lambda *a: launched.append(1) or L.Browser("/x")):
            code, _, err = self.run_main("--out", self.out)  # a directory where the login file should go
        self.assertEqual((code, launched), (1, []))
        self.assertIn(self.out, err)

    def test_the_pause_is_only_cleared_when_the_login_went_where_the_service_reads_it(self):
        os.makedirs(self.state)

        def pause():
            b = tg.Breaker(path=os.path.join(self.state, "breaker.json"))
            b.record("youtube", ok=False, blocking=True, code="bot_check")
            b.record("youtube", ok=False, blocking=True, code="bot_check")
        pause()
        code, out, _ = self.run_main("--import", self.export(), "--out", self.out, "--no-verify")  # NOT where it reads
        self.assertEqual(code, 0)
        self.assertNotIn("pause left by the old login was cleared", out)
        self.assertTrue(tg.Breaker(path=os.path.join(self.state, "breaker.json")).snapshot()["youtube"]["open"])
        code, out, _ = self.run_main("--import", self.export(), "--no-verify")  # where it reads
        self.assertIn("pause left by the old login was cleared", out)

    def test_the_pause_that_is_cleared_is_the_services_not_the_shells(self):
        svc = os.path.join(self.tmp, "plist-state")
        os.makedirs(svc)
        os.makedirs(self.state)
        plist = os.path.join(self.tmp, "x-downie-webhook.plist")
        with open(plist, "wb") as fh:
            plistlib.dump({"EnvironmentVariables": {"TG_STATE_DIR": svc}}, fh)
        for d in (svc, self.state):
            b = tg.Breaker(path=os.path.join(d, "breaker.json"))
            b.record("youtube", ok=False, blocking=True, code="bot_check")
            b.record("youtube", ok=False, blocking=True, code="bot_check")
        code, out, err = self.run_main("--import", self.export(), "--no-verify", "--plist", plist)
        self.assertEqual(code, 0, err)
        self.assertIn("Saved: %s" % os.path.join(svc, "youtube-cookies.txt"), out)
        self.assertNotIn("youtube", tg.Breaker(path=os.path.join(svc, "breaker.json")).snapshot())  # the service's: cleared
        self.assertTrue(tg.Breaker(path=os.path.join(self.state, "breaker.json")).snapshot()["youtube"]["open"])  # the shell's: not

    def test_a_pause_that_cannot_be_cleared_is_said_not_hidden(self):
        os.makedirs(self.state)
        b = tg.Breaker(path=os.path.join(self.state, "breaker.json"))
        b.record("youtube", ok=False, blocking=True)
        b.record("youtube", ok=False, blocking=True)
        with mock.patch.object(tg.Breaker, "_save", return_value=False):
            code, out, _ = self.run_main("--import", self.export(), "--no-verify")
        self.assertEqual(code, 0)  # the login WAS saved
        self.assertNotIn("pause left by the old login was cleared", out)
        self.assertIn("could not be cleared", out)
        self.assertIn("--reset-breaker", out)

    def test_the_reaper_runs_on_every_sign_in_path_and_never_on_a_read_only_one(self):
        self.run_main("--import", self.export(), "--no-verify")
        self.assertEqual(self.reaper.call_count, 1)
        self.run_main("--check")
        self.run_main("--logout")
        self.assertEqual(self.reaper.call_count, 1)
        with mock.patch.object(L, "find_browser", return_value=L.Browser("/x")), \
                mock.patch.object(L, "capture_cookies", side_effect=L.LoginError("stop here")):
            self.run_main("--out", self.out)
        self.assertEqual(self.reaper.call_count, 2)

    def test_checking_a_login_uses_the_services_settings_and_leaves_the_shell_alone(self):
        self.run_main("--import", self.export(), "--no-verify")
        plist = os.path.join(self.tmp, "x-downie-webhook.plist")
        with open(plist, "wb") as fh:
            plistlib.dump({"EnvironmentVariables": {"TG_STATE_DIR": self.state, "TG_PROXY": "direct"}}, fh)
        seen = []

        def verify(path):
            seen.append(os.environ.get("TG_PROXY"))
            return {"status": "works", "detail": "d"}
        with mock.patch.object(L, "verify_login", verify):
            code, _, _ = self.run_main("--check", "--verify", "--plist", plist)
        self.assertEqual((code, seen), (0, ["direct"]))
        self.assertNotIn("TG_PROXY", os.environ)

    def test_a_broken_plist_is_a_message_through_the_cli(self):
        plist = os.path.join(self.tmp, "x-downie-webhook.plist")
        with open(plist, "w") as fh:
            fh.write("<?xml version='1.0'?><plist><dict><key>")
        for argv in (["--check"], ["--logout"], ["--import", self.export(), "--no-verify"]):
            code, out, err = self.run_main(*(argv + ["--plist", plist]))
            self.assertEqual(code, 1, argv)
            self.assertIn("x-downie-webhook.plist", err)
            self.assertNotIn("Traceback", err)

    def test_what_a_cancelled_run_says_depends_on_whether_the_login_was_already_saved(self):
        def saved_then_interrupted(*a, **k):
            k["progress"]["committed"] = True
            raise KeyboardInterrupt
        with mock.patch.object(L, "install", side_effect=saved_then_interrupted):
            code, _, err = self.run_main("--import", self.export(), "--out", self.out)
        self.assertEqual(code, 130)
        self.assertIn("WAS saved", err)
        self.assertNotIn("Nothing was saved", err)

    def test_the_whole_run_catches_hangups_and_puts_the_callers_handlers_back(self):
        sentinel = signal.signal(signal.SIGTERM, signal.SIG_DFL)
        seen = []
        real = L._run

        def spy(args, progress):
            seen.append(signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, signal.SIG_IGN))
            return real(args, progress)
        try:
            with mock.patch.object(L, "_run", spy):
                self.run_main("--logout")
            self.assertEqual(seen, [True])  # a handler was in place for the whole run, not just the browser part
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)  # and the caller's is back afterwards
        finally:
            signal.signal(signal.SIGTERM, sentinel)

    def test_a_timeout_under_a_minute_is_not_called_zero_minutes(self):
        self.assertEqual(L._duration(30), "30 seconds")
        self.assertEqual(L._duration(600), "10 minutes")
        self.assertEqual(L._duration(59.9)[:2], "59")

    def test_delete_source_is_opt_in(self):
        src = self.export()
        self.run_main("--import", src, "--no-verify")
        self.assertTrue(os.path.exists(src))  # by default the person's file is never deleted
        code, out, _ = self.run_main("--import", src, "--no-verify", "--delete-source")
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(src))
        self.assertIn("deleted it, as asked", out)

    def test_check_with_nothing_saved_says_how_to_fix_it(self):
        code, _, err = self.run_main("--check", "--out", self.out)
        self.assertEqual(code, 1)
        self.assertIn("run without --check", err)

    def test_check_flags_a_file_that_is_not_a_login(self):
        os.makedirs(os.path.dirname(self.out))
        with open(self.out, "w") as fh:
            fh.write(HDR + cookie_line(name="PREF"))
        code, out, _ = self.run_main("--check", "--out", self.out)
        self.assertEqual(code, 1)
        self.assertIn("logged in per yt-dlp's rule: NO", out)

    def test_check_verify_exit_codes_follow_what_youtube_says(self):
        self.run_main("--import", self.export(), "--no-verify")
        for status, want in (("works", 0), ("logged_in_but_blocked", 0), ("rejected", 1), ("unknown", 1)):
            with mock.patch.object(L, "verify_login", return_value={"status": status, "detail": "d"}):
                code, out, _ = self.run_main("--check", "--verify")
            self.assertEqual(code, want, status)
            self.assertIn("YouTube says: %s" % status, out)

    def test_no_browser_is_an_actionable_message(self):
        with mock.patch.object(L, "find_browser", return_value=None):
            code, _, err = self.run_main("--out", self.out)
        self.assertEqual(code, 1)
        self.assertIn("--import", err)  # the way out for Safari/Firefox-only machines

    def test_a_bad_destination_is_found_before_the_browser_opens(self):
        repo = make_repo(self.tmp)
        launched = []
        with mock.patch.object(L, "find_browser", side_effect=lambda *a: launched.append("find") or L.Browser("/x")), \
                mock.patch.object(L, "capture_cookies", side_effect=lambda *a, **k: launched.append("capture")):
            code, _, err = self.run_main("--out", os.path.join(repo, "sub", "c.txt"))
        self.assertEqual(code, 1)
        self.assertIn("git repository", err)
        self.assertEqual(launched, [])  # nobody was asked to sign in just to be told no

    def test_repo_paths_are_refused_through_the_cli_with_a_real_login(self):
        repo = make_repo(self.tmp)
        code, _, err = self.run_main("--import", self.export(), "--out", os.path.join(repo, "creds.txt"))
        self.assertEqual(code, 1)
        self.assertIn("git repository", err)  # the GUARD said no - not 'no youtube.com cookies'
        self.assertFalse(os.path.exists(os.path.join(repo, "creds.txt")))

    def test_a_symlink_into_a_repo_is_refused_through_the_cli_too(self):
        repo = make_repo(self.tmp)
        link = os.path.join(self.tmp, "state-link")
        os.symlink(os.path.join(repo, "sub"), link)
        code, _, err = self.run_main("--import", self.export(), "--out", os.path.join(link, "c.txt"))
        self.assertEqual(code, 1)
        self.assertIn("git repository", err)
        self.assertEqual(os.listdir(os.path.join(repo, "sub")), [])

    def test_allow_in_repo_is_an_explicit_override_and_documented(self):
        repo = make_repo(self.tmp)
        out = os.path.join(repo, "sub", "c.txt")
        code, _, err = self.run_main("--import", self.export(), "--out", out, "--no-verify", "--allow-in-repo")
        self.assertEqual(code, 0, err)
        o = io.StringIO()
        with redirect_stdout(o), self.assertRaises(SystemExit):
            L.main(["--help"])
        self.assertIn("--allow-in-repo", o.getvalue())

    def test_logout_removes_the_login_its_backup_and_lock(self):
        self.run_main("--import", self.export(), "--no-verify")
        self.run_main("--import", self.export(), "--no-verify")  # now there is a .prev too
        for suffix in ("", ".prev", ".lock"):
            self.assertTrue(os.path.exists(self.target + suffix), suffix)
        code, out, _ = self.run_main("--logout")
        self.assertEqual(code, 0)
        for suffix in ("", ".prev", ".lock"):
            self.assertFalse(os.path.exists(self.target + suffix), suffix)
        self.assertIn("device-activity", out)  # how to end the session on Google's side
        self.assertEqual(self.run_main("--logout")[0], 0)  # idempotent

    def test_ctrl_c_and_a_closed_terminal_end_quietly(self):
        with mock.patch.object(L, "find_browser", return_value=L.Browser("/x")), \
                mock.patch.object(L, "capture_cookies", side_effect=KeyboardInterrupt):
            code, _, err = self.run_main("--out", self.out)
        self.assertEqual((code, "Nothing was saved" in err), (130, True))
        real_print = print

        def closed(*a, **k):
            if k.get("file") is sys.stderr:
                raise OSError(5, "Input/output error")  # the SSH session is gone
            return real_print(*a, **k)
        with mock.patch.object(L, "find_browser", return_value=L.Browser("/x")), \
                mock.patch.object(L, "capture_cookies", side_effect=KeyboardInterrupt), \
                mock.patch("builtins.print", closed):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(L.main(["--out", self.out]), 130)  # no traceback from trying to say so

    def test_a_filesystem_problem_is_a_message_not_a_traceback(self):
        with mock.patch.object(L, "install", side_effect=PermissionError(13, "Permission denied")):
            code, _, err = self.run_main("--import", self.export(), "--out", self.out)
        self.assertEqual(code, 1)
        self.assertIn("Could not finish: Permission denied", err)


# ------------------------------------------------------------ the real thing: an actual browser

class SignInSite(BaseHTTPRequestHandler):
    state = {"rotations": 0}

    def do_GET(self):
        self.send_response(200)
        page = self.path.startswith("/start")
        self.send_header("Content-Type", "text/html" if page else "text/plain")
        if self.path.startswith("/login"):  # HttpOnly + persistent + session, like a real sign-in
            self.send_header("Set-Cookie", "LOGIN_INFO=li-secret; Path=/; HttpOnly; Max-Age=86400")
            self.send_header("Set-Cookie", "SAPISID=sap-secret; Path=/; Max-Age=86400")
            self.send_header("Set-Cookie", "SESS=session-only; Path=/")
        if self.path.startswith("/rotate"):
            self.state["rotations"] += 1
            self.send_header("Set-Cookie", "ROTATE=%d; Path=/; Max-Age=86400" % self.state["rotations"])
        self.end_headers()
        self.wfile.write(b"<script>setTimeout(()=>fetch('/login'),1200);setInterval(()=>fetch('/rotate'),250)</script>"
                         if page else b"static")

    def log_message(self, *a):
        pass


def serve_site(case):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), SignInSite)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    case.addCleanup(srv.server_close)
    case.addCleanup(srv.shutdown)
    return srv


def profiles():
    return set(glob.glob(os.path.join(tempfile.gettempdir(), "tg-login-*")))


@unittest.skipUnless(_BROWSER, NO_BROWSER)
class RealBrowserTests(unittest.TestCase):
    def browser(self):
        return L.Browser(_BROWSER)

    def test_signs_in_freezes_the_session_exports_and_cleans_up(self):
        srv = serve_site(self)
        base = "http://localhost:%d" % srv.server_port
        calls, at_close = [], {}
        real_call = L.CDP.call

        def spy(self_, method, params=None, timeout=None):
            calls.append((method, params))
            if method == "Target.closeTarget":
                at_close.setdefault("rotations", SignInSite.state["rotations"])
            return real_call(self_, method, params, timeout)
        before = profiles()
        # the PRODUCTION detector, fed real browser cookies (re-domained, because 'localhost' is not YouTube)
        detect = lambda cs: L.has_youtube_login([dict(c, domain=".youtube.com") for c in cs])  # noqa: E731
        with mock.patch.object(L.CDP, "call", spy):
            cookies = L.capture_cookies(self.browser(), start_url=base + "/start", robots_url=base + "/robots.txt",
                                        detect=detect, headless=True, timeout=60, settle=0.5, say=lambda m: None)
        order = [m for m, _ in calls]
        by = {c["name"]: c for c in cookies}
        # it noticed the (delayed) sign-in by itself and captured every kind of cookie
        self.assertTrue(by["LOGIN_INFO"]["httpOnly"])
        self.assertGreater(by["SAPISID"]["expires"], time.time())
        self.assertTrue(by["SESS"].get("session"))
        # the static page is what the session was frozen ON: it is the target createTarget was asked to open
        self.assertEqual([p["url"] for m, p in calls if m == "Target.createTarget"], [base + "/robots.txt"])
        # frozen BEFORE the final read: static tab opened, the page tab closed, then cookies read
        self.assertLess(order.index("Target.createTarget"), order.index("Target.closeTarget"))
        self.assertLess(order.index("Target.closeTarget"), len(order) - 1 - order[::-1].index("Storage.getCookies"))
        self.assertEqual(order[-1], "Browser.close")
        # ... and it WORKED: the page's rotating script (a request every 250 ms) stopped when its tab closed - at
        # most the request already in flight got through - so the cookies were read from a session nothing rotates
        time.sleep(0.5)
        self.assertLessEqual(SignInSite.state["rotations"] - at_close["rotations"], 2)
        # the browser was closed for good and the throwaway profile deleted
        self.assertEqual(profiles(), before)
        # what comes out of it is a login yt-dlp would accept
        text = tg.to_netscape([dict(c, domain=".youtube.com") for c in cookies])
        self.assertTrue(tg.auth_status(tg.parse_netscape(text))["authenticated"])

    @unittest.skipUnless(_YTDLP_COOKIES, "yt-dlp is not importable here (it needs Python 3.11+): its loader is not exercised")
    def test_ytdlps_own_loader_accepts_and_sends_what_was_captured(self):
        srv = serve_site(self)
        base = "http://localhost:%d" % srv.server_port
        detect = lambda cs: {"LOGIN_INFO", "SAPISID"} <= {c["name"] for c in cs}  # noqa: E731
        cookies = L.capture_cookies(self.browser(), start_url=base + "/start", robots_url=base + "/robots.txt",
                                    detect=detect, headless=True, timeout=60, settle=0.5, say=lambda m: None)
        # The captured cookies keep their real attributes (HttpOnly, persistent, session) but move to YouTube's dotted
        # domain: Python's cookie jar treats a dotless host like "localhost" as "localhost.local", which says
        # nothing about YouTube.
        text = tg.to_netscape([dict(c, domain=".youtube.com") for c in cookies])
        import urllib.request
        from yt_dlp.cookies import YoutubeDLCookieJar
        path = os.path.join(tempfile.mkdtemp(), "c.txt")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        with open(path, "w") as fh:
            fh.write(text)
        jar = YoutubeDLCookieJar(path)
        jar.load(ignore_discard=True, ignore_expires=True)
        req = urllib.request.Request("https://www.youtube.com/watch?v=x")
        jar.add_cookie_header(req)
        sent = req.get_header("Cookie") or ""
        for name in ("LOGIN_INFO", "SAPISID", "SESS"):  # incl. the HttpOnly one and the expiry-0 session cookie
            self.assertIn(name + "=", sent)

    def test_a_closed_browser_is_a_plain_message_not_a_stack_trace(self):
        srv = serve_site(self)
        real_call = L.CDP.call
        calls = {"n": 0}

        def spy(self_, method, params=None, timeout=None):
            calls["n"] += 1
            if calls["n"] == 2:  # the person closes the window while we wait
                real_call(self_, "Browser.close", None, 3)
            return real_call(self_, method, params, timeout)
        with mock.patch.object(L.CDP, "call", spy):
            with self.assertRaises(L.LoginError) as cm:
                L.capture_cookies(self.browser(), start_url="http://localhost:%d/robots.txt" % srv.server_port,
                                  detect=lambda cs: False, headless=True, timeout=30, say=lambda m: None)
        self.assertIn("closed", str(cm.exception))

    def test_closing_the_browser_right_after_sign_in_is_a_message_too(self):
        srv = serve_site(self)
        base = "http://localhost:%d" % srv.server_port
        real_call = L.CDP.call

        def spy(self_, method, params=None, timeout=None):
            if method == "Target.createTarget":  # the window goes away during the freeze
                real_call(self_, "Browser.close", None, 3)
            return real_call(self_, method, params, timeout)
        before = profiles()
        with mock.patch.object(L.CDP, "call", spy):
            with self.assertRaises(L.LoginError) as cm:  # (not a CDPError traceback, and not partial cookies)
                L.capture_cookies(self.browser(), start_url=base + "/start", robots_url=base + "/robots.txt",
                                  detect=lambda cs: {"LOGIN_INFO", "SAPISID"} <= {c["name"] for c in cs},
                                  headless=True, timeout=60, settle=0.2, say=lambda m: None)
        self.assertIn("before the session could be saved", str(cm.exception))
        self.assertEqual(profiles(), before)

    def test_giving_up_is_clean_too(self):
        srv = serve_site(self)
        before = profiles()
        with self.assertRaises(L.LoginError) as cm:
            L.capture_cookies(self.browser(), start_url="http://localhost:%d/robots.txt" % srv.server_port,
                              detect=lambda cs: False, headless=True, timeout=3, say=lambda m: None)
        self.assertIn("no sign-in", str(cm.exception))
        self.assertEqual(profiles(), before)  # nothing left behind

    @unittest.skipUnless(shutil.which("pgrep"), "needs pgrep to look for left-over browser processes")
    def test_kill_and_hangup_unwind_through_the_cleanup_like_ctrl_c(self):
        srv = serve_site(self)
        driver = os.path.join(_ROOT, "driver.py")
        with open(driver, "w") as fh:
            fh.write(DRIVER_PRELUDE + "import sys\nsys.path.insert(0, %r)\nimport tg_login as L\n"
                     "try:\n    L.capture_cookies(L.Browser(%r), start_url=%r, detect=lambda cs: False, headless=True,\n"
                     "                       timeout=120, say=lambda m: print(m, flush=True))\n"
                     "except KeyboardInterrupt:\n    print('UNWOUND', flush=True)\n    sys.exit(130)\n"
                     % (DEVICE_DIR, _BROWSER, "http://localhost:%d/robots.txt" % srv.server_port))
        for name in ("SIGTERM", "SIGHUP"):
            with self.subTest(signal=name):
                proc = subprocess.Popen([sys.executable, driver], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, env=dict(os.environ, PYTHONUNBUFFERED="1"))
                self.addCleanup(lambda p=proc: p.poll() is None and p.kill())
                line = proc.stdout.readline()  # "Browser is open..." once the browser is up
                self.assertIn("Browser is open", line)
                proc.send_signal(getattr(signal, name))
                out = proc.communicate(timeout=60)[0]
                self.assertEqual(proc.returncode, 130, out)
                self.assertIn("UNWOUND", out)
                self.assertEqual(profiles(), set(), "the profile (a whole Google session) was left behind")
                left = subprocess.run(["pgrep", "-f", "--", _ROOT + "/tg-login-"], capture_output=True, text=True)
                self.assertEqual(left.stdout.split(), [], "a browser was left running")


@unittest.skipUnless(_BROWSER, NO_BROWSER)
class RealBrowserCleanupTests(unittest.TestCase):
    """The parts of the cleanup that only show with a real browser and real signals."""

    def browser(self):
        return L.Browser(_BROWSER)

    def driver(self, srv, body):
        path = os.path.join(_ROOT, "driver-%d.py" % len(os.listdir(_ROOT)))
        with open(path, "w") as fh:
            fh.write(DRIVER_PRELUDE + "import sys\nsys.path.insert(0, %r)\nimport tg_login as L\n%s" %
                     (DEVICE_DIR, body % {"browser": _BROWSER, "url": "http://localhost:%d/robots.txt" % srv.server_port}))
        return path

    @unittest.skipUnless(shutil.which("pgrep"), "needs pgrep to look for left-over browser processes")
    def test_a_second_ctrl_c_during_the_cleanup_does_not_cut_it_short(self):
        srv = serve_site(self)
        script = self.driver(srv, "try:\n    L.capture_cookies(L.Browser(%(browser)r), start_url=%(url)r,\n"
                                  "        detect=lambda cs: False, headless=True, timeout=120, say=lambda m: print(m, flush=True))\n"
                                  "except KeyboardInterrupt:\n    print('UNWOUND', flush=True)\n    sys.exit(130)\n")
        proc = subprocess.Popen([sys.executable, script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                env=dict(os.environ, PYTHONUNBUFFERED="1"))
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertIn("Browser is open", proc.stdout.readline())
        proc.send_signal(signal.SIGINT)
        time.sleep(0.05)
        proc.send_signal(signal.SIGINT)  # the impatient one: it used to abort _shutdown and leave the profile behind
        out = proc.communicate(timeout=90)[0]
        self.assertEqual(proc.returncode, 130, out)
        self.assertIn("UNWOUND", out)
        self.assertEqual(profiles(), set(), "the profile (a whole Google session) was left behind")
        left = subprocess.run(["pgrep", "-f", "--", _ROOT + "/tg-login-"], capture_output=True, text=True)
        self.assertEqual(left.stdout.split(), [], "a browser was left running")

    def test_signals_are_ignored_during_the_cleanup_and_restored_after(self):
        srv = serve_site(self)
        seen = {}
        real_shutdown = L._shutdown

        def watching(*a, **k):
            seen["during"] = {n: signal.getsignal(getattr(signal, n)) for n in ("SIGINT", "SIGTERM", "SIGHUP")}
            return real_shutdown(*a, **k)

        def callers(signum, frame):
            pass
        before = {n: signal.signal(getattr(signal, n), callers if n != "SIGINT" else signal.default_int_handler)
                  for n in ("SIGINT", "SIGTERM", "SIGHUP")}
        try:
            with mock.patch.object(L, "_shutdown", watching):
                with self.assertRaises(L.LoginError):
                    L.capture_cookies(self.browser(), start_url="http://localhost:%d/robots.txt" % srv.server_port,
                                      detect=lambda cs: False, headless=True, timeout=1, say=lambda m: None)
            after = {n: signal.getsignal(getattr(signal, n)) for n in ("SIGINT", "SIGTERM", "SIGHUP")}
        finally:
            for n, h in before.items():
                signal.signal(getattr(signal, n), h)
        self.assertEqual(set(seen["during"].values()), {signal.SIG_IGN})
        self.assertIs(after["SIGTERM"], callers)  # the CALLER's handlers are back, not ours and not the default
        self.assertIs(after["SIGHUP"], callers)
        self.assertIs(after["SIGINT"], signal.default_int_handler)

    def test_a_profile_in_use_is_kept_young_so_the_reaper_leaves_it_alone(self):
        srv = serve_site(self)
        errors = []

        def run():
            try:
                L.capture_cookies(self.browser(), start_url="http://localhost:%d/robots.txt" % srv.server_port,
                                  detect=lambda cs: False, headless=True, timeout=9, say=lambda m: None)
            except L.LoginError as exc:
                errors.append(str(exc))
        t = threading.Thread(target=run)
        before = profiles()
        t.start()
        mine = None
        for _ in range(200):
            new = profiles() - before
            if new:
                mine = new.pop()
                break
            time.sleep(0.05)
        self.assertTrue(mine)
        long_ago = time.time() - 3 * 3600
        os.utime(mine, (long_ago, long_ago))  # as if it had been sitting there for three hours
        time.sleep(3.5)  # (the wait loop touches it every ~2 s)
        age = time.time() - os.stat(mine).st_mtime
        self.assertLess(age, 60)
        self.assertEqual(L.reap_stale_profiles(7200.0, tmp=_ROOT), 0)  # so a second run in another terminal leaves it be
        t.join(60)
        self.assertEqual(errors and errors[0].startswith("no sign-in"), True)

    def test_the_wait_loop_really_touches_its_profile_every_few_seconds(self):
        # (the outcome test above can be fooled: Chrome itself writes into the profile for its first seconds)
        srv = serve_site(self)
        touched = []
        real_utime = os.utime

        def spy(path, times=None, **kw):
            if times is None and os.path.basename(str(path)).startswith("tg-login-"):
                touched.append(time.time())
            return real_utime(path, times, **kw)
        with mock.patch.object(L.os, "utime", spy):
            with self.assertRaises(L.LoginError):
                L.capture_cookies(self.browser(), start_url="http://localhost:%d/robots.txt" % srv.server_port,
                                  detect=lambda cs: False, headless=True, timeout=7, say=lambda m: None)
        self.assertGreaterEqual(len(touched), 2, touched)  # waited ~7 s, touching it about every 2 s
        self.assertLess(max(b - a for a, b in zip(touched, touched[1:])), 4)

    def test_what_the_browser_says_that_this_tool_does_not_expect_is_not_called_a_closed_browser(self):
        srv = serve_site(self)
        base = "http://localhost:%d" % srv.server_port
        real_call = L.CDP.call

        def odd(self_, method, params=None, timeout=None):
            if method == "Target.createTarget":
                return {}  # no targetId: a protocol this tool was not written for
            return real_call(self_, method, params, timeout)
        with mock.patch.object(L.CDP, "call", odd):
            with self.assertRaises(L.LoginError) as cm:
                L.capture_cookies(self.browser(), start_url=base + "/start", robots_url=base + "/robots.txt",
                                  detect=lambda cs: {"LOGIN_INFO", "SAPISID"} <= {c["name"] for c in cs},
                                  headless=True, timeout=60, settle=0.2, say=lambda m: None)
        self.assertIn("not what this tool expects", str(cm.exception))
        self.assertNotIn("closed", str(cm.exception))


class SignalDuringTheTryTests(unittest.TestCase):
    """A dropped SSH session or a kill while the new login is being tried (not only while the browser is open)."""

    @staticmethod
    def slurp(path):
        with open(path) as fh:
            return fh.read()

    SLOW_YTDLP = "#!%s\nimport os, sys, time\nopen(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pid'), 'w').write(str(os.getpid()))\ntime.sleep(60)\n"

    def test_it_unwinds_cleanly_and_leaves_nothing_behind(self):
        for name in ("SIGTERM", "SIGHUP"):
            with self.subTest(signal=name):
                work = tempfile.mkdtemp(dir=_ROOT)
                self.addCleanup(shutil.rmtree, work, True)
                fake = os.path.join(work, "yt-dlp")
                with open(fake, "w") as fh:
                    fh.write(self.SLOW_YTDLP % sys.executable)
                os.chmod(fake, 0o755)
                export = os.path.join(work, "export.txt")
                with open(export, "w") as fh:
                    fh.write(HDR + LOGIN)
                out = os.path.join(work, "state", "youtube-cookies.txt")
                driver = os.path.join(work, "driver.py")
                with open(driver, "w") as fh:
                    fh.write(DRIVER_PRELUDE + "import sys\nsys.path.insert(0, %r)\nimport tg_login as L\nL.reap_stale_profiles = lambda *a, **k: 0\n"
                             "sys.exit(L.main(sys.argv[1:]))\n" % DEVICE_DIR)
                env = dict(os.environ, TG_YTDLP=fake, TG_STATE_DIR=os.path.join(work, "state"), TMPDIR=_ROOT)
                proc = subprocess.Popen([sys.executable, driver, "--import", export, "--out", out], env=env,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.addCleanup(lambda p=proc: p.poll() is None and p.kill())
                pidfile = os.path.join(work, "pid")
                for _ in range(300):  # until the fake yt-dlp is running: the try is under way
                    if os.path.exists(pidfile) and self.slurp(pidfile):
                        break
                    time.sleep(0.05)
                else:
                    self.fail("the try never started")
                child = int(self.slurp(pidfile))
                proc.send_signal(getattr(signal, name))
                stdout, stderr = proc.communicate(timeout=60)
                self.assertEqual(proc.returncode, 130, stderr)
                self.assertIn("Nothing was saved", stderr)
                self.assertEqual([f for f in os.listdir(os.path.dirname(out)) if f.startswith(".youtube-cookies-")], [])
                self.assertEqual([d for d in os.listdir(_ROOT) if d.startswith("tg-login-verify-")], [])
                self.assertFalse(os.path.exists(out))
                time.sleep(0.3)
                with self.assertRaises(ProcessLookupError):  # and the yt-dlp it started was not left running
                    os.kill(child, 0)


class ShutdownTests(unittest.TestCase):
    def test_a_browser_nobody_asked_to_quit_is_not_waited_for(self):
        profile = tempfile.mkdtemp(prefix="tg-login-")
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        t0 = time.time()
        L._shutdown(None, proc, L.free_port(), profile)  # no debugger connection: Browser.close was never sent
        self.assertLess(time.time() - t0, 5)  # (it used to sit through a silent 10 s wait first)
        self.assertIsNotNone(proc.poll())
        self.assertFalse(os.path.exists(profile))

    @unittest.skipUnless(shutil.which("pgrep") and shutil.which("pkill"), "needs pgrep/pkill")
    def test_a_browser_that_ignores_the_polite_request_is_killed(self):
        profile = tempfile.mkdtemp(prefix="tg-login-")
        stubborn = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                                     "time.sleep(120)", "--user-data-dir=" + profile], start_new_session=True)
        self.addCleanup(lambda: stubborn.poll() is None and stubborn.kill())
        time.sleep(0.4)
        L._shutdown(None, None, L.free_port(), profile)
        self.assertIsNotNone(stubborn.wait(timeout=10))  # SIGTERM was ignored: only the SIGKILL escalation ends it
        self.assertEqual(stubborn.returncode, -signal.SIGKILL)
        self.assertFalse(os.path.exists(profile))

    def test_the_profile_is_not_deleted_while_the_debugging_port_still_answers(self):
        profile = tempfile.mkdtemp(prefix="tg-login-")
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        port = srv.getsockname()[1]
        closed_at = []

        def close_later():
            time.sleep(1.2)
            closed_at.append(time.time())
            srv.close()
        t = threading.Thread(target=close_later)
        t.start()
        L._shutdown(None, None, port, profile)
        t.join()
        self.assertTrue(closed_at)
        self.assertGreaterEqual(time.time(), closed_at[0])
        self.assertFalse(os.path.exists(profile))

    def test_a_stale_profile_with_a_live_browser_on_it_is_stopped_and_removed(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        stale = os.path.join(root, "tg-login-abandoned")
        os.makedirs(stale)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "--user-data-dir=" + stale],
                                start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        long_ago = time.time() - 3 * 3600
        os.utime(stale, (long_ago, long_ago))
        time.sleep(0.3)
        self.assertEqual(L.reap_stale_profiles(7200.0, tmp=root), 1)
        self.assertIsNotNone(proc.wait(timeout=10))
        self.assertFalse(os.path.exists(stale))

    def test_a_profile_that_cannot_be_deleted_is_reported_not_silently_left(self):
        profile = tempfile.mkdtemp(prefix="tg-login-")
        self.addCleanup(shutil.rmtree, profile, True)
        err = io.StringIO()
        with mock.patch.object(L.shutil, "rmtree"), mock.patch.object(L.time, "sleep"), redirect_stderr(err):
            L._shutdown(None, None, L.free_port(), profile)
        self.assertIn("could not delete the throwaway browser profile", err.getvalue())
        self.assertIn(profile, err.getvalue())
        self.assertIn("Google session", err.getvalue())

    @unittest.skipUnless(shutil.which("pgrep") and shutil.which("pkill"), "needs pgrep/pkill")
    def test_a_browser_that_will_not_go_is_stopped_by_its_profile_path_before_the_profile_is_deleted(self):
        profile = tempfile.mkdtemp(prefix="tg-login-")
        stubborn = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "--user-data-dir=" + profile],
                                    start_new_session=True)
        self.addCleanup(lambda: stubborn.poll() is None and stubborn.kill())
        time.sleep(0.3)
        self.assertEqual(L._profile_pids(profile), [stubborn.pid])
        L._shutdown(None, None, L.free_port(), profile)
        self.assertIsNotNone(stubborn.wait(timeout=10))  # on macOS `proc` is only `open`: this is the real stop
        self.assertFalse(os.path.exists(profile))

    def test_a_long_temp_dir_does_not_stop_the_browser_from_starting(self):
        long_root = os.path.join(_ROOT, "x" * 90)
        os.makedirs(long_root)
        with mock.patch.object(tempfile, "tempdir", long_root):
            d = L._new_profile_dir()
        self.addCleanup(shutil.rmtree, d, True)
        self.assertLessEqual(len(d), L._MAX_PROFILE_PATH)  # Chrome's single-instance socket must fit inside it
        self.assertEqual((os.path.dirname(d), mode(d)), ("/tmp", "0o700"))
        self.assertEqual(os.listdir(long_root), [])  # the over-long one was not left behind
        short = L._new_profile_dir()  # a normal temp dir is used as it is
        self.addCleanup(shutil.rmtree, short, True)
        self.assertEqual(os.path.dirname(short), _ROOT)

    def test_regex_metacharacters_in_a_path_are_escaped(self):
        self.assertEqual(L._regex_literal("/a.b/c+d"), "/a\\.b/c\\+d")

    def test_stale_profiles_and_verify_scratch_dirs_are_reaped_but_fresh_ones_are_not(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        old, fresh, verify_old, other = (os.path.join(root, n) for n in ("tg-login-old", "tg-login-new",
                                                                         "tg-login-verify-old", "unrelated"))
        for d in (old, fresh, verify_old, other):
            os.makedirs(d)
        long_ago = time.time() - 3 * 3600
        for d in (old, verify_old, other):
            os.utime(d, (long_ago, long_ago))
        self.assertEqual(L.reap_stale_profiles(7200.0, tmp=root), 2)
        self.assertEqual(sorted(os.listdir(root)), ["tg-login-new", "unrelated"])
        self.assertEqual(L.reap_stale_profiles(7200.0, tmp=os.path.join(root, "missing")), 0)


@unittest.skipUnless(os.environ.get("TG_LIVE") == "1", "set TG_LIVE=1 to ask the real YouTube (one or two yt-dlp runs)")
class LiveVerifyTests(unittest.TestCase):
    def test_an_invalid_session_is_reported_as_rejected_not_as_a_plain_bot_check(self):
        if not tg.Tools.discover().ytdlp:
            self.skipTest("yt-dlp not installed")
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "c.txt")
        with open(path, "w") as fh:  # invented values: YouTube will not recognise them, never a real credential
            fh.write(HDR + LOGIN)
        os.chmod(path, 0o600)
        res = L.verify_login(path)
        self.assertNotEqual(res["status"], "works", res)  # a made-up login must never look valid
        self.assertIn(res["status"], ("rejected", "unknown"), res)  # unknown only if the network was unusable
        if res["status"] == "rejected":
            self.assertIn("Sign in again", res["detail"])
        with open(path) as fh:
            self.assertEqual(fh.read(), HDR + LOGIN)  # and asking did not touch the file


if __name__ == "__main__":
    unittest.main(verbosity=2)
