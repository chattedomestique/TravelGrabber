#!/usr/bin/env python3
"""tg_login - sign in to YouTube once, so yt-dlp stops being bot-checked.

yt-dlp can no longer log in to YouTube by itself (YouTube disabled OAuth for it), so the supported route is the
cookies of a signed-in browser session.  This does the careful version of that, on the machine that downloads:

    python3 device/tg_login.py                  # open a browser, sign in, done
    python3 device/tg_login.py --import FILE    # you exported a cookies.txt elsewhere
    python3 device/tg_login.py --check          # what is saved?  (--verify also asks YouTube)
    python3 device/tg_login.py --logout         # forget the saved login

What happens, and why it is built this way
  * A browser window opens on THIS machine's screen with a FRESH, THROWAWAY profile (not your everyday one), so you
    must be able to see that screen: sit at it, or use Screen Sharing.  An SSH session alone has no screen to sign
    in on.  Your password goes to Google in that window and never passes through this script.
  * The moment yt-dlp's own definition of "logged in" is met (a LOGIN_INFO cookie plus one of the SAPISID family),
    this notices.  It then swaps the tab for a static page, so YouTube's own scripts can't rotate the session,
    reads the cookies, and closes the browser for good.  That is the procedure yt-dlp's wiki prescribes
    (private window -> youtube.com/robots.txt -> export -> close), automated.  YouTube rotates cookies of any
    session that stays open, which is what silently kills hand-exported logins.
  * Only youtube.com cookies are saved: yt-dlp never reads .google.com, so the file has no reason to hold it.
  * The new login is TRIED before it is installed: a login YouTube rejects on arrival is not saved over a working
    one (add --no-verify to skip the try).  The file is created private (0600) and replaced atomically; the login it
    replaces is kept as `.prev`.
  * It works out where the WEBHOOK reads its login (the LaunchAgent plist's environment, else your shell's), says
    so, and refuses to write inside a git repository: this file is a credential.

The honest caveat (yt-dlp's wiki): using an account with yt-dlp risks it being flagged or banned, temporarily or
permanently.  TravelGrabber keeps volume low (a request budget, pacing, nothing probed automatically) and only
ever sends the login to YouTube.  Google will probably also email you about a "new sign-in".

Stdlib only; Python 3.9+.  The browser must be Chrome-family (Chrome, Chromium, Brave, Edge, Vivaldi, Arc).  If you
only have Safari/Firefox, export with a cookies.txt extension and use --import.

Exit codes: 0 saved (and accepted by YouTube, unless --no-verify was given) or --check passed; 1 nothing saved or
the check failed; 2 saved but not confirmed by YouTube (it could not be reached, or yt-dlp could not run the check -
argparse also uses 2 for a usage error); 130 cancelled.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from typing import IO, Any, Callable, Dict, Iterator, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_ytdlp as tg  # noqa: E402

START_URL = "https://www.youtube.com/"
ROBOTS_URL = "https://www.youtube.com/robots.txt"  # static text: no YouTube JS runs here, so nothing rotates
VERIFY_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"  # 19 s video, the same canary the doctor uses
DEVICES_URL = "https://myaccount.google.com/device-activity"

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK = ("127.0.0.1", "localhost")  # (no "::1": the Host header below is not bracketed)


class LoginError(Exception):
    """Something the person can act on; the message is written for them."""


# ----------------------------------------------------------------------------------- WebSocket (RFC 6455)

class WebSocket(object):
    """Just enough of a WebSocket client to talk to Chrome's DevTools endpoint on this machine."""

    MAX_MESSAGE = 64 * 1024 * 1024

    def __init__(self, url: str, timeout: float = 15.0):
        u = urllib.parse.urlsplit(url)
        if u.scheme != "ws" or (u.hostname or "") not in _LOOPBACK:
            raise ValueError("refusing a non-local debugger endpoint: %s" % url)
        self.timeout = timeout
        self.broken = False  # set once a read timed out: the stream may be half-consumed and can't be trusted again
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        self._buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + ("?" + u.query if u.query else "")
        self.sock.sendall(("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                           % (path, u.hostname, u.port or 80, key)).encode())
        head = self._read_until(b"\r\n\r\n").decode("latin-1")
        if " 101 " not in head.split("\r\n", 1)[0]:
            self.sock.close()
            raise OSError("WebSocket upgrade refused: %s" % head.split("\r\n", 1)[0])
        accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        if ("sec-websocket-accept: " + accept).lower() not in head.lower():
            self.sock.close()
            raise OSError("WebSocket handshake failed (bad accept header)")

    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self._buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("connection closed during handshake")
            self._buf += chunk
        head, _, self._buf = self._buf.partition(marker)
        return head

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                raise OSError("connection closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)  # clients must mask every frame
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, deadline: Optional[float] = None) -> str:
        """The next complete text message: reassembles fragments, answers pings, honours an overall deadline."""
        message = b""
        try:
            while True:
                if deadline is not None and time.time() > deadline:
                    raise socket.timeout("timed out waiting for the browser")
                b1, b2 = self._read_exact(2)
                fin, opcode, masked, n = b1 & 0x80, b1 & 0x0F, b2 & 0x80, b2 & 0x7F
                if n == 126:
                    n = struct.unpack(">H", self._read_exact(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", self._read_exact(8))[0]
                if n > self.MAX_MESSAGE or len(message) + n > self.MAX_MESSAGE:
                    raise OSError("WebSocket message too large")
                key = self._read_exact(4) if masked else b""
                payload = self._read_exact(n)
                if key:
                    payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
                if opcode == 0x9:  # ping
                    self._send_frame(0xA, payload)
                elif opcode == 0x8:  # close
                    raise OSError("browser closed the connection")
                elif opcode in (0x1, 0x2, 0x0):
                    message += payload
                    if fin:
                        return message.decode("utf-8", "replace")
        except socket.timeout:
            self.broken = True
            raise

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class CDPError(Exception):
    pass


class CDP(object):
    """Chrome DevTools Protocol over a browser-level WebSocket."""

    def __init__(self, ws_url: str, timeout: float = 15.0):
        self.ws = WebSocket(ws_url, timeout)
        self._next = 0

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None) -> Dict[str, Any]:
        if self.ws.broken:
            raise CDPError("%s: the connection to the browser was lost" % method)
        self._next += 1
        mid = self._next
        self.ws.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + (timeout or self.ws.timeout)
        while True:
            self.ws.sock.settimeout(max(0.1, deadline - time.time()))
            try:
                msg = json.loads(self.ws.recv_text(deadline))
            except ValueError:
                raise CDPError("%s: the browser sent something that is not JSON" % method)
            if isinstance(msg, dict) and msg.get("id") == mid:  # anything else is an event we did not ask for
                if "error" in msg:
                    raise CDPError("%s: %s" % (method, (msg["error"] or {}).get("message", msg["error"])))
                return msg.get("result", {})
            if time.time() > deadline:
                self.ws.broken = True
                raise CDPError("%s: timed out" % method)

    def close(self) -> None:
        self.ws.close()


# ------------------------------------------------------------------------------------------- the browser

class Browser(object):
    def __init__(self, binary: str, app: Optional[str] = None):
        self.binary, self.app = binary, app

    def __repr__(self) -> str:  # pragma: no cover
        return "Browser(%s)" % self.binary


_MAC_APPS = ("Google Chrome", "Chromium", "Brave Browser", "Microsoft Edge", "Vivaldi", "Arc")
_LINUX_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave-browser",
                "microsoft-edge", "vivaldi")


def _bundle_executable(path: str) -> str:
    """`/Applications/Google Chrome.app` -> the binary inside it (what a Mac user naturally types)."""
    if os.path.isdir(path) and path.rstrip("/").endswith(".app"):
        name = os.path.basename(path.rstrip("/"))[:-4]
        try:
            with open(os.path.join(path, "Contents", "Info.plist"), "rb") as fh:
                name = plistlib.load(fh).get("CFBundleExecutable") or name
        except (OSError, ValueError, plistlib.InvalidFileException):
            pass
        return os.path.join(path, "Contents", "MacOS", name)
    return path


def find_browser(explicit: Optional[str] = None, mac_roots: Optional[Tuple[str, ...]] = None,
                 path: Optional[str] = None) -> Optional[Browser]:
    """A Chrome-family browser.  `explicit` (or TG_BROWSER) wins; otherwise the usual install locations."""
    explicit = explicit or os.environ.get("TG_BROWSER")
    if explicit:
        p = _bundle_executable(os.path.expanduser(explicit))
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return Browser(p, _app_bundle(p))
        raise LoginError("--browser/TG_BROWSER is not an executable file or an .app bundle: %s" % explicit)
    roots = mac_roots if mac_roots is not None else ("/Applications", os.path.expanduser("~/Applications"))
    for root in roots:
        for name in _MAC_APPS:
            binary = os.path.join(root, name + ".app", "Contents", "MacOS", name)
            if os.path.isfile(binary) and os.access(binary, os.X_OK):
                return Browser(binary, os.path.join(root, name + ".app"))
    for name in _LINUX_NAMES:
        found = shutil.which(name, path=path)
        if found:
            return Browser(found, None)
    return None


def _app_bundle(binary: str) -> Optional[str]:
    marker = ".app/Contents/MacOS/"
    return binary.split(marker)[0] + ".app" if marker in binary else None


def browser_flags(profile: str, port: int, headless: bool = False) -> List[str]:
    """A fresh profile (Chrome ignores --remote-debugging-port on the default profile since v136)."""
    flags = ["--user-data-dir=" + profile, "--remote-debugging-port=%d" % port,
             "--remote-debugging-address=127.0.0.1",  # the debugger is this machine's alone
             "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-background-networking"]
    flags.append("--use-mock-keychain" if sys.platform == "darwin" else "--password-store=basic")  # no keychain prompt
    if headless:
        flags += ["--headless=new", "--no-sandbox", "--disable-gpu"]
    return flags


def launch_command(browser: Browser, flags: List[str], url: str, platform: Optional[str] = None,
                   headless: bool = False) -> List[str]:
    """macOS goes through `open`, which starts the app in the logged-in desktop session (SSH sessions have none)."""
    if (platform or sys.platform) == "darwin" and browser.app and not headless:
        return ["open", "-n", "-a", browser.app, "--args"] + flags + [url]
    return [browser.binary] + flags + [url]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _local_opener() -> "urllib.request.OpenerDirector":
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never route localhost via a proxy


_NEEDS_DESKTOP = ("A browser can only sign you in on a screen: this needs a logged-in desktop session on this "
                  "machine (sit at it, or use Screen Sharing - an SSH session alone has none), with any first-run or "
                  "'downloaded from the Internet' dialog dismissed.")


def _launch_failure(rc: Optional[int], err: Optional[IO[bytes]], waited: float) -> str:
    tail = ""
    if err is not None:
        try:
            err.seek(0)
            tail = err.read().decode("utf-8", "replace").strip()[-300:]
        except (OSError, ValueError):
            pass
    head = ("the browser could not be started (exit %d)" % rc if rc is not None
            else "the browser did not open its debugging port within %d s" % waited)
    return "%s%s. %s" % (head, (": " + tail) if tail else "", _NEEDS_DESKTOP)


def debugger_url(port: int, timeout: float = 30.0, proc: Optional["subprocess.Popen[bytes]"] = None,
                 launcher_err: Optional[IO[bytes]] = None) -> str:
    """The browser's DevTools WebSocket URL; fails fast and in plain words if the launcher itself failed."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            with _local_opener().open("http://127.0.0.1:%d/json/version" % port, timeout=2) as r:
                return json.load(r)["webSocketDebuggerUrl"]
        except (OSError, ValueError, KeyError):
            pass
        rc = proc.poll() if proc is not None else None
        if rc not in (None, 0):  # (`open` exits 0 at once on a Mac; only a failing exit says anything)
            raise LoginError(_launch_failure(rc, launcher_err, timeout))
        time.sleep(0.3)
    raise LoginError(_launch_failure(None, launcher_err, timeout))


# ---------------------------------------------------------------------------------------- capturing a login

def has_youtube_login(cookies: List[Dict[str, Any]]) -> bool:
    """yt-dlp's own rule for 'logged in', applied to CDP cookies (see tg_ytdlp.auth_status)."""
    entries = [{"domain": c.get("domain", ""), "name": c.get("name", ""), "path": c.get("path") or "/",
                "value": c.get("value", ""),
                "expires": c["expires"] if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0 else 0}
               for c in cookies]
    return tg.auth_status(entries)["authenticated"]


_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")


_SIGNAL_HIT = [False]  # the first stop request unwinds the run; any that arrive while it does are ignored


def _catch_hangups() -> Dict[int, Any]:
    """Ctrl-C, SIGTERM and SIGHUP (kill, a closed terminal, a dropped SSH session) unwind through the cleanup.

    They become ONE KeyboardInterrupt: a second signal that arrives while it is unwinding (even before the cleanup has
    had the chance to ignore signals) is a no-op, so an impatient second Ctrl-C can't cut the cleanup short.  A signal
    that was ALREADY ignored when we started (`nohup`, a background job) stays ignored: that was somebody's choice.
    Returns the handlers that were in place, to put back.
    """
    _SIGNAL_HIT[0] = False

    def _raise(signum: int, frame: Any) -> None:
        if _SIGNAL_HIT[0]:
            return
        _SIGNAL_HIT[0] = True
        raise KeyboardInterrupt()
    prev: Dict[int, Any] = {}
    for name in _SIGNALS:
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                if signal.getsignal(sig) == signal.SIG_IGN:
                    continue
                prev[sig] = signal.signal(sig, _raise)
            except (ValueError, OSError):  # not the main thread
                pass
    return prev


def _ignore_signals() -> Dict[int, Any]:
    """Ignore Ctrl-C, SIGTERM and SIGHUP while cleaning up (returns what was in place).

    A second signal must not cut the cleanup short: that is what leaves a signed-in browser, or the profile that
    holds its whole Google session, behind.
    """
    prev: Dict[int, Any] = {}
    for name in _SIGNALS:
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                prev[sig] = signal.signal(sig, signal.SIG_IGN)
            except (ValueError, OSError):
                pass
    return prev


def _restore_signals(prev: Dict[int, Any]) -> None:
    for sig, handler in prev.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError, TypeError):
            pass


@contextmanager
def _signals_deferred() -> Iterator[None]:
    """Hold Ctrl-C / SIGTERM / SIGHUP until the block is over, so a kill can't land between a commit's two renames.

    (Python-level, not pthread_sigmask: a process-directed signal can be taken by ANY thread, and the Python handler
    would still run at once in the main one.)  The first signal that arrived is re-delivered when the block ends, to
    whatever handler is then back in place - so Ctrl-C still ends the run, just not in the middle of a swap.
    """
    pending: List[int] = []
    prev: Dict[int, Any] = {}

    def hold(signum: int, frame: Any) -> None:
        pending.append(signum)
    for name in _SIGNALS:
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                prev[sig] = signal.signal(sig, hold)
            except (ValueError, OSError):  # not the main thread: nothing to defer with
                pass
    try:
        yield
    finally:
        _restore_signals(prev)
        if pending:
            os.kill(os.getpid(), pending[0])


_MAX_PROFILE_PATH = 80  # Chrome keeps a unix socket inside the profile (+ "/SingletonSocket"); sun_path holds ~104 bytes


def _tmp_roots() -> List[str]:
    """Where throwaway profiles can be (the reaper looks in the same places they are made)."""
    return list(dict.fromkeys([tempfile.gettempdir(), "/tmp"]))


def _new_profile_dir() -> str:
    """The throwaway profile: private (0700), and short enough for the browser's own socket to fit in it.

    A long $TMPDIR makes Chrome fail to start with no explanation; /tmp is always short.
    """
    d = tempfile.mkdtemp(prefix="tg-login-")
    if len(d) <= _MAX_PROFILE_PATH:
        return d
    shutil.rmtree(d, ignore_errors=True)
    return tempfile.mkdtemp(prefix="tg-login-", dir="/tmp")


def _duration(seconds: float) -> str:
    return "%d seconds" % seconds if seconds < 60 else "%d minutes" % (seconds // 60)


def capture_cookies(browser: Browser, start_url: str = START_URL, robots_url: str = ROBOTS_URL,
                    detect: Callable[[List[Dict[str, Any]]], bool] = has_youtube_login, timeout: float = 600.0,
                    headless: bool = False, say: Callable[[str], None] = print,
                    settle: float = 3.0) -> List[Dict[str, Any]]:
    """Open a throwaway profile, wait for a login, freeze the session, return ALL its cookies, close the browser."""
    profile: Optional[str] = None
    port = 0
    proc: Optional["subprocess.Popen[bytes]"] = None
    cdp: Optional[CDP] = None
    launcher_err = tempfile.TemporaryFile()
    prev_handlers = _catch_hangups()
    try:
        profile = _new_profile_dir()
        port = free_port()
        cmd = launch_command(browser, browser_flags(profile, port, headless), start_url, headless=headless)
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=launcher_err, start_new_session=True)
        cdp = CDP(debugger_url(port, 30.0, proc, launcher_err))
        say("Browser is open. Sign in there; this will notice by itself.")
        deadline = time.time() + timeout
        while True:
            try:
                cookies = cdp.call("Storage.getCookies")["cookies"]
            except socket.timeout:
                raise LoginError("the browser stopped answering while you were signing in")
            except (OSError, CDPError) as exc:
                raise LoginError("the browser was closed before you finished signing in (%s)" % exc)
            if detect(cookies):
                break
            if time.time() > deadline:
                raise LoginError("no sign-in within %s" % _duration(timeout))
            try:
                os.utime(profile, None)  # a heartbeat: a profile in use never looks abandoned to reap_stale_profiles
            except OSError:
                pass
            time.sleep(2.0)
        say("Signed in. Freezing the session so YouTube can't rotate it...")
        time.sleep(settle)
        try:
            # Swap the tab for a static page and close the rest: with no YouTube page running, nothing rotates cookies.
            new = cdp.call("Target.createTarget", {"url": robots_url})["targetId"]
            for _ in range(40):
                infos = cdp.call("Target.getTargets")["targetInfos"]
                mine = [t for t in infos if t.get("targetId") == new]
                if mine and mine[0].get("url", "").startswith(robots_url.split("?")[0]):
                    break
                time.sleep(0.25)
            for t in cdp.call("Target.getTargets")["targetInfos"]:
                if t.get("type") == "page" and t.get("targetId") != new:
                    try:
                        cdp.call("Target.closeTarget", {"targetId": t["targetId"]})
                    except CDPError:
                        pass
            time.sleep(1.0)
            return cdp.call("Storage.getCookies")["cookies"]
        except (OSError, CDPError) as exc:
            # Not falling back to the cookies read while YouTube's page was still running: that is exactly the state
            # the freeze exists to avoid.
            raise LoginError("the browser closed or stopped answering before the session could be saved (%s) - "
                             "sign in again and leave the window alone until this finishes" % exc)
        except (KeyError, ValueError) as exc:
            raise LoginError("the browser's answer was not what this tool expects (%s) - it may be a browser version "
                             "this was not written for; try another browser, or --import" % exc)
    finally:
        ignored = _ignore_signals()  # a second Ctrl-C / SIGTERM must not cut the cleanup short
        try:
            if profile is not None:
                try:
                    say("Closing the browser and deleting its profile - please wait...")
                except OSError:  # (a closed terminal)
                    pass
                _shutdown(cdp, proc, port, profile)
        finally:
            launcher_err.close()
            _restore_signals(prev_handlers)  # whatever the CALLER had for SIGTERM/SIGHUP...
            _restore_signals({s: h for s, h in ignored.items() if s not in prev_handlers})  # ...and for Ctrl-C


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _regex_literal(text: str) -> str:
    return "".join("\\" + c if c in ".^$*+?{}[]|()\\" else c for c in text)


def _profile_pids(profile: str) -> List[int]:
    """Processes started with this throwaway profile (the path is unique to this run)."""
    try:
        r = subprocess.run(["pgrep", "-f", "--", "--user-data-dir=" + _regex_literal(profile)],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        return [int(x) for x in r.stdout.split() if x.isdigit()]
    except (OSError, subprocess.SubprocessError):
        return []


def _signal_profile(sig: str, profile: str) -> None:
    try:
        subprocess.run(["pkill", "-" + sig, "-f", "--", "--user-data-dir=" + _regex_literal(profile)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _shutdown(cdp: Optional[CDP], proc: Optional["subprocess.Popen[bytes]"], port: int, profile: str) -> None:
    """Close the browser (so the session is never opened again) and delete the throwaway profile.

    On macOS `proc` is only the short-lived `open`, so it says nothing about the browser: wait for the debugging
    port to stop answering instead, and if the browser is still there, stop it by its (unique) profile path - the
    profile holds the whole Google session, so it must not be left behind or deleted from under a running browser.
    """
    asked = False  # was the browser actually told to quit?  If not, there is nothing to wait politely for
    if cdp is not None:
        try:
            cdp.call("Browser.close", timeout=3)
            asked = True
        except (OSError, CDPError):
            pass
        cdp.close()
    if proc is not None and proc.poll() is None:
        try:
            proc.wait(timeout=10 if asked else 0.2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    end = time.time() + 10
    while _port_open(port) and time.time() < end:
        time.sleep(0.2)
    if _port_open(port) or _profile_pids(profile):
        _signal_profile("TERM", profile)
        time.sleep(1.5)
        if _profile_pids(profile):
            _signal_profile("KILL", profile)
            time.sleep(0.5)
    for _ in range(20):  # the browser may still be flushing for a moment
        shutil.rmtree(profile, ignore_errors=True)
        if not os.path.exists(profile):
            break
        time.sleep(0.25)
    if os.path.exists(profile):
        _say_err("WARNING: could not delete the throwaway browser profile %s - it holds your Google session; "
                 "delete it by hand" % profile)


def reap_stale_profiles(max_age: float = 7200.0, tmp: Optional[str] = None) -> int:
    """Remove throwaway profiles (and verify scratch dirs) an earlier run left behind - e.g. after `kill -9`.

    They can hold a whole Google session, so nothing should wait around for the OS to clear its temp dir.  A profile
    in use is touched every few seconds by its own sign-in (see capture_cookies), so only an abandoned one is old.
    """
    n = 0
    for root in ([tmp] if tmp else _tmp_roots()):
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            path = os.path.join(root, name)
            try:
                if name.startswith("tg-login-") and os.path.isdir(path) and not os.path.islink(path) \
                        and time.time() - os.lstat(path).st_mtime > max_age:
                    if not name.startswith("tg-login-verify-"):
                        _signal_profile("TERM", path)  # a browser still running on it is an orphan
                        time.sleep(0.3)
                    shutil.rmtree(path, ignore_errors=True)
                    n += 1
            except OSError:
                continue
    return n


# ------------------------------------------------------------------------------------------ saving it safely

def inside_git_repo(path: str) -> Optional[str]:
    """The git work tree containing `path` (symlinks resolved, so a link into a checkout can't hide it), if any."""
    d = os.path.dirname(os.path.realpath(os.path.expanduser(path)))
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _same_file(a: str, b: str) -> bool:
    """Are these the same file (through symlinks, `~`, relative paths)?  Falls back to comparing resolved paths."""
    a, b = os.path.expanduser(a), os.path.expanduser(b)
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


def resolve_target(plist: Optional[str] = None) -> Dict[str, Any]:
    """Where the WEBHOOK reads its login.

    The service gets its TG_* settings from its LaunchAgent plist, not from your shell, so that is where the answer
    comes from when a plist exists; otherwise from this shell.  TG_COOKIES (if set) wins over the state dir, exactly
    as in tg_ytdlp.Runner.cookie_file().  A plist that exists but can't be read is an ERROR, not a reason to guess:
    guessing is how a login ends up where the service never looks.
    """
    found: Optional[str] = None
    env: Optional[Dict[str, str]] = None
    try:
        import tg_doctor
    except ImportError:  # pragma: no cover - tg_doctor ships next to this file
        tg_doctor = None  # type: ignore
    if tg_doctor is not None:
        found = tg_doctor.find_plist(plist)
        if plist and not found:
            raise LoginError("the LaunchAgent plist you named does not exist: %s" % plist)
        if found:
            try:
                env = tg_doctor.service_env_from(tg_doctor.load_plist(found, strict=True))
            except tg_doctor.PlistError as exc:
                raise LoginError("%s (fix it, or pass --out/--plist)" % exc)
    use: Dict[str, str] = env if env is not None else dict(os.environ)
    state = tg.default_state_dir(use)
    cookies = os.path.expanduser(use["TG_COOKIES"]) if use.get("TG_COOKIES") else ""
    return {"path": cookies or os.path.join(state, "youtube-cookies.txt"), "state_dir": state, "env": env,
            "source": ("the LaunchAgent plist %s" % found) if env is not None
            else "this shell's environment (no LaunchAgent plist found)"}


@contextmanager
def _service_settings(env: Optional[Dict[str, str]]) -> Iterator[None]:
    """Run a check the way the SERVICE would: with the TG_* settings of its plist (proxy, yt-dlp path, JS runtime...).

    (Not TG_COOKIES / TG_STATE_DIR: a check uses its own scratch state and the login it was handed.)
    """
    keys = [k for k in (env or {}) if k.startswith("TG_") and k not in ("TG_COOKIES", "TG_STATE_DIR")]
    saved = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ[k] = (env or {})[k]
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def preflight(out: str, allow_in_repo: bool = False) -> str:
    """Everything that can be checked BEFORE the person signs in, so a bad destination never throws a sign-in away."""
    out = os.path.abspath(os.path.expanduser(out))
    repo = inside_git_repo(out)
    if repo and not allow_in_repo:
        raise LoginError("refusing to write a login credential inside the git repository at %s. Pass --out with a "
                         "path outside it, or --allow-in-repo if that repository ignores the file" % repo)
    folder = os.path.dirname(out)
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise LoginError("cannot create %s: %s" % (folder, exc.strerror or exc))
    if not os.access(folder, os.W_OK | os.X_OK):
        raise LoginError("%s is not writable by you (check `ls -ld %s`; a root-owned state directory left by an "
                         "earlier `sudo` run is the usual cause)" % (folder, shlex.quote(folder)))
    if os.path.isdir(out):
        raise LoginError("%s is a directory - pass --out with a FILE name (for example %s)" %
                         (out, os.path.join(out, "youtube-cookies.txt")))
    if os.path.isdir(out + ".prev"):
        raise LoginError("%s is a directory, where the previous login is kept as a file - move it away" % (out + ".prev"))
    if os.path.lexists(out) and not os.access(out, os.R_OK | os.W_OK):
        raise LoginError("%s exists but you can't read and write it, so it can't be replaced safely (a root-owned file "
                         "left by an earlier `sudo` run? see `ls -l %s`)" % (out, shlex.quote(out)))
    return out


def _copy_private(src: str, dst: str) -> None:
    """Copy a credential so that it is 0600 from the moment it exists (and appears all at once)."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dst), prefix=".youtube-cookies-")
    try:
        with open(src, "rb") as s, os.fdopen(fd, "wb") as d:
            shutil.copyfileobj(s, d)
            d.flush()
            os.fsync(d.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def commit(tmp: str, out: str, keep_prev: bool = True, progress: Optional[Dict[str, bool]] = None) -> None:
    """Make the staged login THE login: the previous one becomes .prev, the swap is atomic, under the shared lock.

    Signals are held while the two renames happen, so a kill can't leave a half-done swap; `progress["committed"]`
    is set before they are let through, so the caller can say truthfully whether the login was saved.
    """
    with tg.cookie_lock(out):
        with _signals_deferred():
            if keep_prev and os.path.isfile(out):
                _copy_private(out, out + ".prev")
            os.replace(tmp, out)
            if progress is not None:
                progress["committed"] = True


def install(text: str, out: str, allow_in_repo: bool = False, verify: bool = False,
            verifier: Optional[Callable[[str], Dict[str, str]]] = None, keep_prev: bool = True,
            progress: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
    """Validate `text`, TRY it (when `verify`), and only then replace `out`.

    Order matters: the candidate is staged beside the target and checked first, so a login that is malformed or that
    YouTube rejects on arrival never takes the place of one that works.  Raises LoginError (and changes nothing)
    in those cases.  `verdict["verify"]` carries the verify_login result when verification ran.
    """
    out = preflight(out, allow_in_repo)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(out), prefix=".youtube-cookies-")  # mkstemp: 0600, never wider
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        verdict = tg.validate_cookie_file(tmp)
        if not verdict["ok"]:
            raise LoginError("; ".join(verdict["problems"]) or "the cookies did not validate")
        check = None
        if verify:
            check = (verifier or verify_login)(tmp)
            if check["status"] == "rejected":
                raise LoginError("%s %s" % (check["detail"], "Nothing was changed: the login that was saved before "
                                            "is still the one in use." if os.path.isfile(out) else "Nothing was saved."))
        commit(tmp, out, keep_prev, progress)
        verdict["verify"] = check
        return verdict
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    finally:
        try:
            os.remove(tmp + ".lock")  # the Runner's lock file for the candidate
        except OSError:
            pass


def read_import(src: str) -> Tuple[str, int]:
    """(cookies.txt text holding ONLY youtube.com cookies, how many other-site cookies were dropped)."""
    try:
        with open(os.path.expanduser(src), "r", errors="replace") as fh:
            entries = tg.parse_netscape(fh.read())
    except OSError as exc:
        raise LoginError("cannot read %s: %s" % (src, exc.strerror or exc))
    yt = [e for e in entries if tg.is_youtube_domain(e["domain"])]
    if not yt:
        raise LoginError("that file has no youtube.com cookies (%d cookies for other sites)" % len(entries))
    cookies = [{"name": e["name"], "value": e["value"], "domain": e["domain"], "path": e["path"],
                "expires": e["expires"], "httpOnly": e["http_only"], "secure": e["secure"],
                "session": not e["expires"]} for e in yt]
    return tg.to_netscape(cookies), len(entries) - len(yt)


def import_notes(src: str, dropped: Optional[int] = None) -> List[str]:
    """What to tell the person about the file they imported FROM: it is usually the most dangerous artefact."""
    src = os.path.abspath(os.path.expanduser(src))
    notes = ["The export you imported is ALSO a login credential%s, and this tool leaves it where it is:" %
             (" (it still holds %d cookies for other sites - your wider Google session)" % dropped if dropped else ""),
             "  delete it now (and from any synced or backed-up folder):  rm %s" % shlex.quote(src)]
    try:
        if os.stat(src).st_mode & 0o077:
            os.chmod(src, 0o600)
            notes.append("  (it was readable by other users; it is now owner-only)")
    except OSError:
        pass
    repo = inside_git_repo(src)
    if repo:
        notes.append("  WARNING: it sits inside the git repository at %s - do not commit it" % repo)
    return notes


# ------------------------------------------------------------------------------------- checking it works

def verify_login(path: str) -> Dict[str, str]:
    """Ask YouTube whether this login works.  Uses a private state dir so it can never pause the service.

    It checks a private COPY: the runner merges refreshed cookies back into the file it is given, and a check must
    never rewrite (or appear to the service to have changed) the login being checked.

    The discriminator is yt-dlp's own stale-session warning, not the final result: a valid login on an IP that
    YouTube still distrusts also ends in a bot check, and that is a different problem with a different fix.  One or
    two yt-dlp runs (a transient failure is retried once); each run is a few HTTP requests.
    """
    state = tempfile.mkdtemp(prefix="tg-login-verify-")
    try:
        copy = os.path.join(state, "login.txt")
        _copy_private(path, copy)
        runner = tg.Runner(state_dir=state, cookies=copy)
        if not runner.tools.ytdlp:
            return {"status": "unknown", "detail": "yt-dlp was not found, so the login could not be tested"}
        out = runner.extract(VERIFY_URL, priority="interactive")
        health = runner._cookie_health.get("state")
        if "cookies_invalid" in out.warnings or health == "expired":
            return {"status": "rejected", "detail": "YouTube rejected this session right away (it was invalidated or "
                                                    "rotated). Sign in again, and leave the sign-in window alone "
                                                    "until the tool says it is finished."}
        if out.ok:
            return {"status": "works", "detail": "YouTube accepted the login and served a video's details."}
        if out.code in ("bot_check", "rate_limited", "circuit_open") and health == "ok":
            return {"status": "logged_in_but_blocked", "detail": "YouTube did not invalidate the login, but it is still "
                    "refusing this machine's IP. A login can't fix that: clear any CAPTCHA at youtube.com on this "
                    "machine, wait, and check for a VPN/Tailscale exit node/Cloudflare WARP in the path."}
        return {"status": "unknown", "detail": "%s: %s" % (out.code, out.message[:120])}
    finally:
        shutil.rmtree(state, ignore_errors=True)


def clear_youtube_pause(state_dir: str) -> Optional[bool]:
    """End a YouTube pause the old (dead) login caused.  A running webhook notices the change by itself.

    True: there was a pause and it is cleared.  False: there was none.  None: there was one and it could not be
    cleared (the state file can't be written).
    """
    path = os.path.join(state_dir, "breaker.json")
    if not os.path.isfile(path):
        return False
    b = tg.Breaker(path=path)
    snap = b.snapshot()
    paused = bool(snap.get("youtube", {}).get("open") or snap.get("youtube:search", {}).get("open"))
    saved = b.reset("youtube", "youtube:search")
    if paused and not saved:
        return None
    return paused


def describe(verdict: Dict[str, Any]) -> List[str]:
    lines = ["  logged in per yt-dlp's rule: %s" % ("yes" if verdict.get("authenticated") else "NO"),
             "  youtube.com cookies: %d" % verdict.get("youtube_cookies", 0)]
    if verdict.get("login_days_left") is not None:
        lines.append("  login expires in about %d days" % verdict["login_days_left"])
    for p in verdict.get("problems", []):
        lines.append("  PROBLEM: " + p)
    for w in verdict.get("warnings", []):
        lines.append("  note: " + w)
    return lines


INTRO = """\
YouTube login for yt-dlp
------------------------
A browser window will open on THIS machine's screen with a fresh, throwaway profile - so you need to be able to
see this machine's screen (sit at it, or use Screen Sharing; an SSH session alone has none).
  1. Click "Sign in" (top right) and sign in as usual. Your password goes to Google in that window only.
  2. Wait until you see your avatar. This script notices and finishes by itself; leave the window alone until then.
Only your youtube.com cookies are saved, to a private file, and the browser is then closed for good.

Heads-up (yt-dlp's wiki): using an account with yt-dlp risks it being flagged or banned. TravelGrabber keeps
volume low and only uses the login for YouTube. Google will probably email you about a "new sign-in" - that is this.
"""


def _say_err(text: str) -> None:
    try:
        print(text, file=sys.stderr)
    except OSError:  # a closed terminal (dropped SSH session): nobody is listening, and the cleanup has already run
        pass


def _report_where(out: str, target: Dict[str, Any]) -> None:
    print("The webhook reads its login from: %s  (from %s)" % (target["path"], target["source"]))
    if not _same_file(out, target["path"]):
        print("WARNING: you saved the login somewhere else (--out). The webhook will NOT use it until it is at:\n"
              "  %s" % target["path"])


def _describe_error(exc: BaseException) -> str:
    if isinstance(exc, OSError) and exc.strerror:
        return "%s: %s" % (exc.strerror, exc.filename) if exc.filename else exc.strerror
    return str(exc)


def _run(args: argparse.Namespace, progress: Dict[str, bool]) -> int:
    target = resolve_target(args.plist)
    out = os.path.expanduser(args.out) if args.out else target["path"]

    if args.logout:
        gone = [p for p in (out, out + ".prev", out + ".lock") if os.path.isfile(p)]
        for p in gone:
            os.remove(p)
        print("Removed %s." % (", ".join(gone) if gone else "nothing (no saved login at %s)" % out))
        print("To end the Google session itself, remove this device at %s" % DEVICES_URL)
        return 0

    if args.check:
        if not os.path.isfile(out):
            raise LoginError("no saved login at %s - run without --check to sign in" % out)
        verdict = tg.validate_cookie_file(out)
        print("Saved login: " + out)
        print("\n".join(describe(verdict)))
        print("  (this checks the file's structure and expiry only - --verify asks YouTube)")
        _report_where(out, target)
        ok = verdict["ok"]
        if args.verify and ok:
            with _service_settings(target.get("env")):
                res = verify_login(out)
            print("  YouTube says: %s - %s" % (res["status"], res["detail"]))
            ok = res["status"] in ("works", "logged_in_but_blocked")
        return 0 if ok else 1

    out = preflight(out, args.allow_in_repo)  # fail now, not after the person has signed in
    reap_stale_profiles()  # leftovers of an earlier run that was killed outright
    dropped = 0
    self_import = False
    if args.import_from:
        # `--import` of the saved login itself (the doctor suggests it to strip a wide file): not a second file
        self_import = any(os.path.exists(p) and _same_file(args.import_from, p) for p in (out, target["path"]))
        progress["self_import"] = self_import
        if self_import and args.delete_source:
            raise LoginError("--delete-source would delete the saved login itself: %s" % args.import_from)
        text, dropped = read_import(args.import_from)
    else:
        browser = find_browser(args.browser)
        if browser is None:
            raise LoginError("no Chrome-family browser found. Install one (brew install --cask google-chrome), "
                             "pass --browser PATH, or export a cookies.txt with an extension and use --import FILE")
        print(INTRO)
        text = tg.to_netscape(capture_cookies(browser, timeout=args.timeout))

    if not args.no_verify:
        print("Trying the login on YouTube before saving it (one or two yt-dlp runs)...")
    with _service_settings(target.get("env")):
        verdict = install(text, out, args.allow_in_repo, verify=not args.no_verify, keep_prev=not self_import,
                          progress=progress)
    print("Saved: %s (private, owner-only)" % out)
    print("\n".join(describe(verdict)))
    res = verdict.get("verify")
    if res:
        print("  YouTube says: %s - %s" % (res["status"], res["detail"]))
    elif args.no_verify:
        print("  NOT tried on YouTube (--no-verify): the first real request will show whether it works.")
    if args.import_from and self_import:
        print("(the file you named IS the saved login: it was rewritten in place, keeping only youtube.com cookies)")
    elif args.import_from:
        if dropped:
            print("Dropped %d cookies for other sites; only youtube.com is kept." % dropped)
        print("\n".join(import_notes(args.import_from, dropped)))
        if args.delete_source:
            try:
                os.remove(os.path.expanduser(args.import_from))
                print("  (deleted it, as asked)")
            except OSError as exc:
                print("  could not delete it: %s" % (exc.strerror or exc))
    if _same_file(out, target["path"]):  # a login saved elsewhere does not change what the service uses
        cleared = clear_youtube_pause(target["state_dir"])
        if cleared:
            print("The YouTube pause left by the old login was cleared, so the next request uses the new one.")
        elif cleared is None:
            print("NOTE: a YouTube pause is in effect and could not be cleared (is %s writable?): run "
                  "`python3 device/tg_doctor.py --reset-breaker`." % target["state_dir"])
    _report_where(out, target)
    print("\nIf the webhook runs on device/tg_ytdlp.py (see device/README.md) it uses this login on its next\n"
          "YouTube request, with no restart. A webhook that still calls yt-dlp itself needs --cookies pointed\n"
          "at a COPY of this file (yt-dlp rewrites the file it is given).")
    return 2 if (res and res["status"] == "unknown") else 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=None, help="where to save (default: where the webhook reads its login)")
    ap.add_argument("--plist", help="LaunchAgent plist to read the webhook's settings from "
                                    "(default: the first ~/Library/LaunchAgents/*downie-webhook*.plist)")
    ap.add_argument("--browser", help="a Chrome-family browser: its executable or its .app (or set TG_BROWSER)")
    ap.add_argument("--import", dest="import_from", metavar="FILE", help="use a cookies.txt exported elsewhere")
    ap.add_argument("--delete-source", action="store_true", help="with --import: delete FILE once it is saved")
    ap.add_argument("--check", action="store_true",
                    help="report on the saved login instead of signing in (structure and expiry only; see --verify)")
    ap.add_argument("--verify", action="store_true", help="with --check: also ask YouTube whether it accepts the login")
    ap.add_argument("--logout", action="store_true", help="delete the saved login (and its .prev backup)")
    ap.add_argument("--no-verify", action="store_true", help="skip trying the new login on YouTube before saving it")
    ap.add_argument("--timeout", type=int, default=600, help="seconds to wait for you to sign in (default 600)")
    ap.add_argument("--allow-in-repo", action="store_true",
                    help="write inside a git repository anyway (only if that repository ignores the file!)")
    args = ap.parse_args(argv)

    progress: Dict[str, bool] = {}
    prev_handlers = _catch_hangups()  # for the WHOLE run: a dropped SSH session while the login is being tried unwinds too
    try:
        return _run(args, progress)
    except (LoginError, CDPError, OSError) as exc:
        _say_err("\nCould not finish: %s" % _describe_error(exc))
        src = os.path.expanduser(args.import_from) if args.import_from else ""
        if src and os.path.isfile(src) and not progress.get("self_import"):
            _say_err("\n".join(import_notes(src)))  # the export is just as dangerous when the import failed
        return 1
    except KeyboardInterrupt:
        _say_err("\nCancelled. The new login WAS saved before that." if progress.get("committed")
                 else "\nCancelled. Nothing was saved.")
        return 130
    finally:
        _restore_signals(prev_handlers)


if __name__ == "__main__":
    sys.exit(main())
