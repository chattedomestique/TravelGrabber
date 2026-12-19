#!/usr/bin/env python3
"""tg_doctor - one command that says why YouTube / Bandcamp / SoundCloud access is failing.

Run it on the machine that does the downloading:

    python3 device/tg_doctor.py                  # as you, in your shell
    python3 device/tg_doctor.py --as-service     # with the environment the LaunchAgent really gives the webhook
    python3 device/tg_doctor.py --json           # machine-readable
    python3 device/tg_doctor.py --ip             # also show the public IP YouTube sees (prints your IP)
    python3 device/tg_doctor.py --reset-breaker  # forget a pause after you have fixed something

Almost every failure in this project has been "works by hand, fails from the service", so run it
both ways and compare.  It uses the same code path as the webhook (tg_ytdlp.Runner), never
prints tokens or cookie values, and respects the circuit breaker: if YouTube is paused it says
so instead of sending ANY yt-dlp request to YouTube (a search included; the plain DNS/TLS reachability checks
still connect to the host).

Exit code: 0 everything works, 1 something is degraded/blocked/broken, 2 usage error.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import platform
import plistlib
import re
import shlex
import shutil
import socket
import ssl
import sys
import tempfile
import time
import urllib.request
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_ytdlp as tg  # noqa: E402

CANARY_YT = "https://www.youtube.com/watch?v=jNQXAC9IVRw"  # 19 s: a real download stays tiny
HOSTS = ("www.youtube.com", "bandcamp.com", "soundcloud.com")
PLIST_GLOB = "~/Library/LaunchAgents/*downie-webhook*.plist"
STALE_DAYS = 45


class Report(object):
    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []
        self.verdicts: Dict[str, Dict[str, Any]] = {}
        self.fixes: List[Dict[str, Any]] = []
        self.facts: Dict[str, Any] = {}

    def add(self, section: str, name: str, status: str, detail: str = "") -> None:
        self.checks.append({"section": section, "name": name, "status": status, "detail": detail})

    def fix(self, priority: int, title: str, commands: Optional[List[str]] = None, why: str = "",
            steps: Optional[List[str]] = None) -> None:
        """`commands` are shell lines to run; `steps` are things a person has to do."""
        if not any(f["title"] == title for f in self.fixes):
            self.fixes.append({"priority": priority, "title": title, "commands": commands or [],
                               "steps": steps or [], "why": why})

    def verdict(self, source: str, status: str, detail: str) -> None:
        self.verdicts[source] = {"status": status, "detail": detail}


redact = tg.redact  # masks `scheme://user:pass@host` and scheme-less `user:pass@host:port`

# TG_* settings whose VALUE is safe to print.  Anything else TG_* is shown by name only: this repo's own webhook
# token is TG_TOKEN, and the report is something people paste into chats.
SHOWABLE_TG = ("TG_YTDLP", "TG_FFMPEG", "TG_JS_RUNTIME", "TG_REMOTE_COMPONENTS", "TG_PROXY", "TG_FORCE_IPV4",
               "TG_PREVIEW_SOURCES", "TG_STATE_DIR", "TG_BROWSER")


def find_plist(explicit: Optional[str]) -> Optional[str]:
    if explicit:
        p = os.path.expanduser(explicit)
        return p if os.path.isfile(p) else None
    hits = sorted(glob.glob(os.path.expanduser(PLIST_GLOB)))
    return hits[0] if hits else None


class PlistError(Exception):
    """A LaunchAgent plist that exists but can't be used; the message says which file and why."""


def load_plist(path: Optional[str], strict: bool = False) -> Dict[str, Any]:
    """The plist as a dict.  A plist that can't be read is {} - or, with `strict`, a PlistError that names it."""
    if not path:
        return {}
    try:
        with open(path, "rb") as fh:
            data = plistlib.load(fh)
        if not isinstance(data, dict):
            raise ValueError("the top level is not a dictionary")
        return data
    except Exception as exc:  # OSError, InvalidFileException, ExpatError (broken XML), ValueError ...
        if strict:
            raise PlistError("cannot read the LaunchAgent plist %s: %s" % (path, exc))
        return {}


def service_env_from(data: Dict[str, Any]) -> Dict[str, str]:
    env = data.get("EnvironmentVariables") or {}
    if not isinstance(env, dict):
        raise PlistError("EnvironmentVariables in the LaunchAgent plist is not a dictionary")
    return {str(k): str(v) for k, v in env.items()}


def install_method(ytdlp: str, variant: Optional[str]) -> Dict[str, Any]:
    real = os.path.realpath(ytdlp)
    interpreter = None
    try:
        with open(real, "rb") as fh:
            first = fh.readline(200)
        if first.startswith(b"#!"):
            interpreter = first[2:].decode("utf-8", "replace").strip().split()[0]
    except OSError:
        pass
    if "/Cellar/" in real or "/Homebrew/" in real:
        kind = "homebrew"
    elif "/pipx/venvs/" in real or "/pipx/" in real:
        kind = "pipx"
    elif re.search(r"conda", real, re.I):
        kind = "conda"
    elif variant and (variant.endswith("_exe") or variant == "zip"):
        kind = "official-binary"
    elif variant == "pip" or interpreter:
        kind = "pip"
    else:
        kind = "unknown"
    return {"kind": kind, "interpreter": interpreter, "realpath": real}


def upgrade_commands(method: Dict[str, Any], need_extras: bool) -> List[str]:
    spec = "yt-dlp[default,curl-cffi]"
    kind, py = method["kind"], method.get("interpreter") or "python3"
    if kind == "official-binary":
        return ["yt-dlp -U"]
    if kind == "pipx":
        return ["pipx install --force '%s'" % spec] if need_extras else ["pipx upgrade yt-dlp"]
    if kind == "homebrew":
        cmds = ["brew upgrade yt-dlp"]
        if need_extras:
            cmds.append("# if deno/ejs/curl_cffi are still missing afterwards, the Homebrew build does not bundle "
                        "them: either use the official binary (yt-dlp -U) or `pipx install '%s'` and set TG_YTDLP "
                        "to the pipx path" % spec)
        return cmds
    return ["%s -m pip install -U '%s'" % (py, spec)]


def check_environment(rep: Report, as_service: bool, service_env: Optional[Dict[str, str]]) -> None:
    rep.add("environment", "platform", "info", "%s, python %s, user %s" % (
        platform.platform(), platform.python_version(), os.environ.get("USER") or os.environ.get("LOGNAME", "?")))
    if as_service:
        rep.add("environment", "service environment", "info" if service_env is not None else "warn",
                "using EnvironmentVariables from the LaunchAgent plist %s" % rep.facts.get("plist")
                if service_env is not None
                else "no *downie-webhook*.plist found (pass --plist FILE) - using launchd's default PATH only")
    tg_vars = sorted(k for k in os.environ if k.startswith("TG_"))
    rep.add("environment", "TG_* settings", "info",
            ", ".join("%s=%s" % (k, redact(os.environ[k]) if k in SHOWABLE_TG else "<set>") for k in tg_vars)
            or "none set (defaults)")
    if not as_service:
        rep.add("environment", "service reads its own env", "info",
                "the webhook gets TG_* only from the LaunchAgent plist - set them there, not in your shell "
                "(or run with --as-service to see exactly what it sees)")


def check_state_dir(rep: Report, runner: tg.Runner) -> None:
    """The directory holding the saved login and the pause state must be writable, or both silently stop working."""
    want = tg.default_state_dir()
    if runner.state_persistent:
        rep.add("environment", "state directory", "ok", runner.state_dir)
        return
    rep.add("environment", "state directory", "fail",
            "%s is not writable, so this process fell back to a temporary directory: the saved YouTube login is NOT "
            "found and pauses are forgotten on restart (a root-owned directory left by an earlier `sudo` run is the "
            "usual cause)" % want)
    rep.fix(1, "Fix the state directory's ownership", [], "nothing that lives there is being used",
            steps=["ls -ld \"%s\"   (it must belong to the user the webhook runs as)" % want])


def check_tools(rep: Report, runner: tg.Runner) -> Dict[str, Any]:
    t = runner.tools
    launchd_path = "/usr/bin:/bin:/usr/sbin:/sbin"
    bare = tg.Tools.discover((), launchd_path)
    here = {"yt-dlp": t.ytdlp, "deno/node": t.js[1] if t.js else None, "ffmpeg": t.ffmpeg}
    plain = {"yt-dlp": bare.ytdlp, "deno/node": bare.js[1] if bare.js else None, "ffmpeg": bare.ffmpeg}
    lost = [k for k in here if here[k] and not plain[k]]
    rep.add("tools", "PATH a LaunchAgent gets", "warn" if lost else "ok",
            "plain PATH lookup (%s) FAILS to find: %s - the webhook must use absolute paths (tg_ytdlp does)"
            % (launchd_path, ", ".join(lost)) if lost else "everything is findable even on a minimal PATH")
    if not t.ytdlp:
        rep.add("tools", "yt-dlp", "fail", "not found on PATH or in the usual install dirs")
        rep.fix(1, "Install yt-dlp", ["pipx install 'yt-dlp[default,curl-cffi]'"],
                "or set TG_YTDLP to its absolute path")
        return {}
    dups = tg.find_all("yt-dlp")
    if len(dups) > 1:
        rep.add("tools", "multiple yt-dlp installs", "warn",
                "; ".join("%s (%s)" % (d, tg.tool_version(d)) for d in dups) +
                "  -> which one runs depends on PATH; pin it with TG_YTDLP")
        rep.fix(3, "Pin one yt-dlp", ["set TG_YTDLP=%s in the LaunchAgent plist" % t.ytdlp],
                "several installs exist and an old one can shadow the new one")
    caps = runner.capabilities()
    ver = caps.get("version") or tg.tool_version(t.ytdlp)
    age = tg.version_age_days(ver)
    stale = age is not None and age > STALE_DAYS
    rep.add("tools", "yt-dlp", "warn" if stale else "ok",
            "%s at %s%s" % (ver, t.ytdlp, " - %d days old; YouTube breaks old versions" % age if stale else ""))
    method = install_method(t.ytdlp, caps.get("variant"))
    rep.add("tools", "install method", "info", "%s (variant %s)" % (method["kind"], caps.get("variant")))
    for p in t.problems:
        rep.add("tools", "configuration", "warn", p)

    libs = caps.get("libs", {})
    missing_ejs = "yt_dlp_ejs" not in libs and not runner.remote_components
    missing_cffi = "curl_cffi" not in libs
    if t.js:
        rep.add("tools", "JS runtime", "ok", "%s at %s" % (t.js[0], t.js[1]))
    else:
        rep.add("tools", "JS runtime", "fail", "none usable - YouTube needs deno >= 2.3 or node >= 22")
        rep.fix(1, "Install a JavaScript runtime for YouTube",
                ["brew install deno   # or: curl -fsSL https://deno.land/install.sh | sh"],
                "yt-dlp solves YouTube's player challenges in JS; without one formats go missing")
    if "yt_dlp_ejs" in libs:
        rep.add("tools", "EJS challenge solver", "ok", "yt-dlp-ejs %s" % libs["yt_dlp_ejs"])
    elif runner.remote_components:
        rep.add("tools", "EJS challenge solver", "ok", "downloaded on demand (%s)" % runner.remote_components)
    else:
        rep.add("tools", "EJS challenge solver", "fail" if method["kind"] in ("pip", "pipx", "conda") else "warn",
                "yt-dlp-ejs is not installed (official binaries bundle it; pip installs do not)")
    if "curl_cffi" in libs:
        rep.add("tools", "browser impersonation", "ok", "curl_cffi %s (lets yt-dlp pass Bandcamp's challenge)" % libs["curl_cffi"])
    else:
        rep.add("tools", "browser impersonation", "warn",
                "curl_cffi missing - Bandcamp's 'Client Challenge' page cannot be passed when it appears")
    if missing_ejs or missing_cffi:
        rep.fix(1, "Install yt-dlp's optional components", upgrade_commands(method, True),
                "adds the YouTube challenge solver (yt-dlp-ejs) and curl_cffi for Bandcamp")
    elif stale:
        rep.fix(2, "Update yt-dlp", upgrade_commands(method, False), "old versions stop working as YouTube changes")
    if t.ffmpeg:
        rep.add("tools", "ffmpeg", "ok", t.ffmpeg)
    else:
        rep.add("tools", "ffmpeg", "warn", "missing - SoundCloud HLS streams and any merging need it")
        rep.fix(2, "Install ffmpeg", ["brew install ffmpeg"], "SoundCloud serves most tracks as HLS")
    return caps


def tls_probe(host: str) -> Dict[str, Any]:
    """Compare system trust with certifi (what yt-dlp uses).  Differing = something intercepts TLS."""
    out: Dict[str, Any] = {}
    contexts = [("system", ssl.create_default_context())]
    try:
        import certifi  # type: ignore
        contexts.append(("certifi", ssl.create_default_context(cafile=certifi.where())))
    except ImportError:
        out["certifi"] = "not importable by this python"
    for label, ctx in contexts:
        try:
            with socket.create_connection((host, 443), timeout=8) as raw:
                with ctx.wrap_socket(raw, server_hostname=host) as s:
                    issuer = dict(x[0] for x in s.getpeercert().get("issuer", ()))
                    out[label] = "ok (issuer: %s)" % issuer.get("organizationName", "?")
        except ssl.SSLCertVerificationError as exc:
            out[label] = "FAILED: %s" % (exc.verify_message or exc)
        except OSError as exc:
            out[label] = "unreachable: %s" % exc
    return out


def check_network(rep: Report, runner: tg.Runner, caps: Dict[str, Any], show_ip: bool) -> None:
    for host in HOSTS:
        t0 = time.time()
        try:
            addrs = sorted({a[4][0] for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
            rep.add("network", "DNS " + host, "ok", "%s (%.0f ms)" % (", ".join(addrs[:2]), (time.time() - t0) * 1000))
        except socket.gaierror as exc:
            rep.add("network", "DNS " + host, "fail", str(exc))
            rep.fix(2, "Fix DNS resolution for " + host, [],
                    "getaddrinfo fails here (with split-horizon DNS, dig can succeed where curl fails)")
    sys_proxies = {k: redact(v) for k, v in urllib.request.getproxies().items() if k in ("http", "https", "all", "ftp")}
    ytdlp_proxies = {k: redact(str(v)) for k, v in (caps.get("proxies") or {}).items()}
    if sys_proxies or ytdlp_proxies:
        rep.add("network", "proxies in effect", "warn",
                "system/env: %s | yt-dlp will use: %s" % (sys_proxies or "none", ytdlp_proxies or "none"))
        rep.fix(3, "Rule out a proxy", [], "yt-dlp inherits system proxies, and content filters sometimes install one",
                steps=["set TG_PROXY=direct in the LaunchAgent plist's EnvironmentVariables, restart the service, "
                       "and re-run this. If downloads then work, the proxy was the problem."])
    else:
        rep.add("network", "proxies in effect", "ok", "none (direct connections)")
    if runner.proxy != "inherit":
        rep.add("network", "TG_PROXY", "info", "mode=%s" % ("direct" if runner.proxy == "direct" else redact(runner.proxy)))
    intercept = False
    for host in ("bandcamp.com", "www.youtube.com"):
        res = tls_probe(host)
        sysr, cer = res.get("system", ""), res.get("certifi", "")
        if sysr.startswith("ok") and cer.startswith("FAILED"):
            intercept = True
            overrides = [v for v in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE") if os.environ.get(v)]
            rep.add("network", "TLS " + host, "warn",
                    "HTTPS is being intercepted (system trust OK, certifi fails: %s). %s" % (
                        cer.replace("FAILED: ", ""),
                        "yt-dlp may still cope because %s is set; the live checks below decide." % "/".join(overrides)
                        if overrides else "Browsers trust it; yt-dlp's certifi bundle does not."))
        elif sysr.startswith("FAILED") or cer.startswith("FAILED"):
            rep.add("network", "TLS " + host, "fail", "; ".join("%s: %s" % kv for kv in res.items()) +
                    " - check the system clock and any HTTPS-intercepting software")
        else:
            rep.add("network", "TLS " + host, "ok", "; ".join("%s: %s" % kv for kv in res.items()))
    rep.facts["intercept"] = intercept
    if show_ip:
        try:
            ip = urllib.request.urlopen("https://api.ipify.org", timeout=8).read().decode().strip()
            try:
                rdns = socket.gethostbyaddr(ip)[0]
            except OSError:
                rdns = "no reverse DNS"
            rep.add("network", "public IP (what YouTube sees)", "info",
                    "%s (%s) - hosting names like amazonaws/googleusercontent/vultr mean a datacenter IP; "
                    "also check this machine is not behind a VPN, Tailscale exit node or Cloudflare WARP" % (ip, rdns))
        except OSError as exc:
            rep.add("network", "public IP", "warn", "lookup failed: %s" % exc)


def describe(out: tg.Outcome) -> str:
    return "%s: %s" % (out.code, out.message[:120])


def _tls_fix(rep: Report) -> None:
    rep.fix(1, "Stop HTTPS interception for these hosts", [],
            "a filter, proxy or antivirus re-signs traffic with a CA that macOS trusts but yt-dlp's certifi bundle "
            "does not (reported as tls_error)",
            steps=["disable HTTPS scanning for bandcamp.com, youtube.com and soundcloud.com in that software, "
                   "or remove it, then re-run this"])


def _login_cmd(rep: Report) -> str:
    """The sign-in command, naming the plist the person pointed us at (so it reads the same settings we did)."""
    return "python3 device/tg_login.py" + (" --plist %s" % shlex.quote(rep.facts["plist_arg"])
                                           if rep.facts.get("plist_arg") else "")


def _youtube_blocked(rep: Report, out: tg.Outcome, stage: str, runner: tg.Runner) -> None:
    st = runner.cookies_status()
    logged_in = bool(st.get("exists") and st.get("validation", {}).get("authenticated"))
    expired = "cookies_invalid" in out.warnings or st.get("health", {}).get("state") == "expired"
    env_ok = not any(w in out.warnings for w in ("no_js_runtime", "ejs_missing", "js_challenge_failed"))
    if expired:
        rep.verdict("youtube", "BLOCKED", "%s during %s - YouTube seems to have rejected the saved login (expired or "
                    "rotated)" % (out.code, stage))
        rep.fix(1, "Sign in to YouTube again", [_login_cmd(rep)],
                "YouTube stopped honouring the saved login (it rotates or revokes sessions after a while, or when one "
                "is reused somewhere else). tg_login.py tries a new login before it replaces this one, and keeps "
                "the old file as .prev")
        return
    if logged_in:
        rep.verdict("youtube", "BLOCKED", "%s during %s - logged in, but YouTube still refuses this machine's IP" %
                    (out.code, stage))
    else:
        rep.verdict("youtube", "BLOCKED", "%s during %s - YouTube is refusing this machine's IP" % (out.code, stage))
        rep.fix(1 if env_ok else 3, "Sign in to YouTube", [_login_cmd(rep)],
                "a signed-in session is the supported way past the bot check: the error itself says to use cookies. "
                "It opens a throwaway browser profile on this machine, you sign in, it saves only youtube.com cookies",
                steps=["it needs a screen: sit at this machine or use Screen Sharing (an SSH session alone has none)",
                       "yt-dlp's wiki warns that using an account risks it being flagged or banned; TravelGrabber keeps "
                       "request volume low, but the risk is yours to accept",
                       "no Chrome-family browser here? export a cookies.txt with an extension on any computer and run "
                       "`%s --import that-file.txt`" % _login_cmd(rep)])
    _clear_block_fix(rep, 2 if (logged_in and env_ok) else 4)


def _clear_block_fix(rep: Report, priority: int) -> None:
    rep.fix(priority, "Clear the block", [],
            "if the login is valid and YouTube still refuses, this is the machine's IP reputation, which no login can fix",
            steps=["On THIS machine open https://www.youtube.com in a browser and solve any CAPTCHA "
                   "(yt-dlp FAQ: a 429 is usually a soft block that this clears)",
                   "Check this machine isn't behind a VPN, Tailscale exit node or Cloudflare WARP "
                   "(`tg_doctor.py --ip` shows the IP YouTube sees)",
                   "Leave it ~10 minutes: repeated attempts make it worse, which is why the breaker pauses",
                   "python3 device/tg_doctor.py --reset-breaker   (takes effect at once, no restart) then re-run"])


def check_sources(rep: Report, runner: tg.Runner, do_youtube: bool) -> None:
    # --- Bandcamp
    s = runner.bandcamp_search("boards of canada", "track", 3)
    if not s.ok:
        rep.add("bandcamp", "search API", "fail", describe(s))
        rep.verdict("bandcamp", "BROKEN", "search failed: " + describe(s))
        rep.fix(2, "Bandcamp search failed (%s)" % s.code, [], s.hint)
        if s.code == "tls_error":
            _tls_fix(rep)
    else:
        rep.add("bandcamp", "search API", "ok", "%d results in %.1fs" % (len(s.data), s.elapsed))
        e = runner.extract(s.data[0]["url"])
        if e.ok:
            fm = [f for f in (e.data.get("formats") or []) if f.get("abr")]
            rep.add("bandcamp", "extract + formats", "ok", "%s; best %s kbps %s" % (
                e.data.get("title", "?")[:50], fm[-1].get("abr") if fm else "?", fm[-1].get("ext") if fm else "?"))
            rep.verdict("bandcamp", "OK", "search and extraction work")
        else:
            rep.add("bandcamp", "extract + formats", "fail", describe(e))
            rep.verdict("bandcamp", "BROKEN", describe(e))
            rep.fix(1 if e.code in ("client_challenge", "impersonation_unavailable", "tls_error") else 2,
                    "Bandcamp extraction failed (%s)" % e.code, [], e.hint)
            if e.code == "tls_error":
                _tls_fix(rep)
    # --- SoundCloud
    sc = runner.search("soundcloud", "boards of canada slowed", 3)
    if sc.ok:
        dropped = sc.meta.get("dropped", 0)
        rep.add("soundcloud", "search + extract", "ok",
                "%d usable%s" % (len(sc.data), (", %d dropped (%s)" % (dropped, sc.meta.get("error_codes"))) if dropped else ""))
        rep.verdict("soundcloud", "OK", "search works (label-owned tracks are DRM protected and are skipped)")
    else:
        rep.add("soundcloud", "search + extract", "fail", describe(sc))
        rep.verdict("soundcloud", "BROKEN", describe(sc))
        rep.fix(2, "SoundCloud failed (%s)" % sc.code, [], sc.hint)
        if sc.code == "tls_error":
            _tls_fix(rep)
    # --- YouTube, in stages so the report says WHERE it fails: search, metadata, then the media fetch
    if not do_youtube:
        rep.verdict("youtube", "SKIPPED", "--no-youtube")
        return
    snaps = runner.breaker.snapshot()
    snap = snaps.get("youtube", {})
    if snap.get("open") or snaps.get("youtube:search", {}).get("open"):
        left = max(snap.get("retry_after", 0), snaps.get("youtube:search", {}).get("retry_after", 0))
        code = snap.get("last_code") or snaps.get("youtube:search", {}).get("last_code")
        rep.add("youtube", "circuit breaker", "warn", "PAUSED for another %d s after repeated blocks (%s)" % (left, code))
        rep.verdict("youtube", "BLOCKED", "paused (%s); sent no YouTube request" % code)
        logged_in = runner.cookies_status().get("validation", {}).get("authenticated")
        if not logged_in:
            rep.fix(1, "Sign in to YouTube", [_login_cmd(rep)],
                    "a signed-in session is the supported way past a bot check; signing in also ends this pause",
                    steps=["it needs a screen: sit at this machine or use Screen Sharing (an SSH session alone has none)"])
        else:
            rep.fix(3, "Sign in to YouTube again (only if the app said the login looks expired, or the login is old)",
                    [_login_cmd(rep)],
                    "a saved login can look fine here and still be dead: the doctor can't tell without sending a request, "
                    "which it won't while paused",
                    steps=["to find out first, after the cool-down: %s --check --verify   (one or two yt-dlp runs)" %
                           _login_cmd(rep)])
        rep.fix(2, "YouTube is paused to avoid deepening a block", ["python3 device/tg_doctor.py --reset-breaker"],
                "only after you have cleared the cause (a new login does this by itself)",
                steps=["the reset takes effect at once - a running webhook notices it, no restart needed"])
        _clear_block_fix(rep, 2 if logged_in else 4)
        return
    ys = runner.search("youtube", "radiohead creep", 3)
    rep.add("youtube", "stage 1: flat search", "ok" if ys.ok else "fail",
            ("%d results" % len(ys.data)) if ys.ok else describe(ys))
    ext = runner.extract(CANARY_YT, priority="interactive")
    if not ext.ok:
        rep.add("youtube", "stage 2: metadata", "fail", describe(ext) +
                (" | also: %s" % ", ".join(ext.warnings) if ext.warnings else ""))
        if ext.code in ("bot_check", "rate_limited", "circuit_open"):
            _youtube_blocked(rep, ext, "metadata extraction", runner)
        else:
            rep.verdict("youtube", "BROKEN", describe(ext))
            rep.fix(1, "YouTube extraction failed (%s)" % ext.code, [], ext.hint)
        for w in ext.warnings:
            if w in tg.HINTS and w not in ("cookies_invalid", "cookies_file_invalid"):  # (those have a dedicated fix)
                rep.fix(1, {"no_js_runtime": "Install a JavaScript runtime for YouTube",
                            "ejs_missing": "Install yt-dlp's optional components"}.get(w, "YouTube: " + w), [], tg.HINTS[w])
        return
    audio = [f for f in (ext.data.get("formats") or []) if f.get("vcodec") == "none" and f.get("abr")]
    rep.add("youtube", "stage 2: metadata", "ok", "%d audio formats, best %s kbps%s" % (
        len(audio), max((round(f["abr"]) for f in audio), default="?"),
        "; degraded: " + ", ".join(ext.warnings) if ext.warnings else ""))
    tmp = tempfile.mkdtemp(prefix="tg-doctor-")
    try:  # a real (19 s, ~300 KB) download: metadata working says nothing about the media server
        dl = runner.download(CANARY_YT, tmp, fmt=tg.PREVIEW_FORMAT, sort=tg.PREVIEW_SORT, template="%(id)s.%(ext)s")
        if dl.ok:
            size = os.path.getsize(dl.data["files"][0]) // 1024
            rep.add("youtube", "stage 3: media download", "ok", "%d KB downloaded and deleted" % size)
            if "cookies_invalid" in ext.warnings + dl.warnings:
                rep.verdict("youtube", "DEGRADED", "works, but only as a guest: the saved YouTube login was rejected")
                rep.fix(2, "Sign in to YouTube again", [_login_cmd(rep)],
                        "the saved login seems to have expired or been rotated; downloads are running logged out, which "
                        "gets bot-checked sooner")
            else:
                rep.verdict("youtube", "DEGRADED" if ext.warnings else "OK",
                            ("works, but formats may be missing: " + ", ".join(ext.warnings)) if ext.warnings
                            else "search, metadata and real downloads all work" +
                            (" (logged in)" if runner.cookies_status().get("validation", {}).get("authenticated") else ""))
        elif dl.code in ("bot_check", "rate_limited", "circuit_open"):
            rep.add("youtube", "stage 3: media download", "fail", describe(dl))
            _youtube_blocked(rep, dl, "download", runner)
        else:
            rep.add("youtube", "stage 3: media download", "fail", describe(dl))
            if dl.code in ("media_forbidden", "forbidden"):
                rep.verdict("youtube", "BROKEN", "metadata works but the media server refuses downloads (HTTP 403)")
                rep.fix(1, "YouTube downloads are refused (HTTP 403) although metadata works", [], tg.HINTS["media_forbidden"],
                        steps=["Is this machine behind a VPN, Tailscale exit node or Cloudflare WARP? YouTube must see "
                               "the same IP for extraction and download",
                               "re-run with --ip to see the public IP and its reverse DNS (hosting names mean datacenter)",
                               "on a dual-stack network set TG_FORCE_IPV4=1 in the plist, restart, re-run"])
            else:
                rep.verdict("youtube", "BROKEN", describe(dl))
                rep.fix(1, "YouTube download failed (%s)" % dl.code, [], dl.hint)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_cookies(rep: Report, runner: tg.Runner) -> None:
    st = runner.cookies_status()
    if not st.get("exists"):
        if st.get("configured"):
            rep.add("youtube login", "TG_COOKIES", "fail", "%s does not exist" % st["path"])
            rep.fix(1, "Create the YouTube login", ["%s --out %s" % (_login_cmd(rep), shlex.quote(st["path"]))],
                    "TG_COOKIES points at a file that isn't there")
        else:
            rep.add("youtube login", "signed in", "info",
                    "no (running as a guest). If YouTube bot-checks this machine: %s" % _login_cmd(rep))
        return
    v = st["validation"]
    where = st["path"] + (" (found automatically)" if st.get("auto_detected") else " (TG_COOKIES)")
    if v["authenticated"]:
        left = v.get("login_days_left")
        detail = "%s: logged in per yt-dlp's rule%s" % (where, "; expires in ~%d days" % left if left is not None else "")
        if not v["ok"]:
            detail += " - BUT yt-dlp would reject the file: " + "; ".join(v["problems"])
            rep.fix(1, "Re-create the YouTube login file", [_login_cmd(rep) + (" --out %s" % shlex.quote(st["path"]) if st["configured"] else "")],
                    "the file has structural problems yt-dlp refuses")
        rep.add("youtube login", "signed in", "ok" if v["ok"] else "fail", detail)
    else:
        rep.add("youtube login", "signed in", "fail", "%s: NOT a login - %s" % (where, "; ".join(v["problems"]) or "?"))
        rep.fix(1, "Sign in to YouTube", [_login_cmd(rep) + (" --out %s" % shlex.quote(st["path"]) if st["configured"] else "")],
                "the saved file isn't a logged-in session")
    for w in v["warnings"]:
        rep.add("youtube login", "note", "warn", w)


def _needs_restart(fix: Dict[str, Any]) -> bool:
    """Does this fix change the service's environment or install something (so the webhook must be restarted)?"""
    text = " ".join([fix["title"], fix["why"]] + fix["commands"] + fix["steps"]).lower()
    return any(w in text for w in ("plist", "install", "brew ", "pip ", "pipx", "yt-dlp -u", "upgrade"))


def render(rep: Report) -> str:
    tag = {"ok": "  OK  ", "warn": " WARN ", "fail": " FAIL ", "info": " info "}
    lines: List[str] = []
    section = None
    for c in rep.checks:
        if c["section"] != section:
            section = c["section"]
            lines += ["", "== %s ==" % section.upper()]
        lines.append("[%s] %-26s %s" % (tag.get(c["status"], c["status"]), c["name"], c["detail"]))
    if rep.verdicts:
        lines += ["", "== VERDICT =="]
    for src in ("youtube", "bandcamp", "soundcloud"):
        v = rep.verdicts.get(src)
        if v:
            lines.append("  %-11s %-9s %s" % (src, v["status"], v["detail"]))
    if rep.fixes:
        lines += ["", "== WHAT TO DO (in order) =="]
        for i, f in enumerate(sorted(rep.fixes, key=lambda f: f["priority"]), 1):
            lines.append("%d. %s" % (i, f["title"]))
            if f["why"]:
                lines.append("     why: %s" % f["why"])
            for c in f["commands"]:
                lines.append("     - %s" % c.lstrip("# ") if c.startswith("#") else "     $ %s" % c)
            for st in f["steps"]:
                lines.append("     - %s" % st)
        if any(_needs_restart(f) for f in rep.fixes):
            label = rep.facts.get("label") or "<your-launchagent-label>"
            lines += ["", "After changing the service's environment or installing anything, restart the webhook:",
                      "     $ launchctl kickstart -k gui/$(id -u)/%s" % label]
    return "\n".join(lines).lstrip("\n")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--as-service", action="store_true", help="use the LaunchAgent's environment")
    ap.add_argument("--plist", help="LaunchAgent plist (default: the first ~/Library/LaunchAgents/*downie-webhook*.plist)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--ip", action="store_true", help="look up the public IP (sends a request to api.ipify.org)")
    ap.add_argument("--no-youtube", action="store_true", help="skip the YouTube extraction canary")
    ap.add_argument("--reset-breaker", action="store_true", help="clear a circuit-breaker pause and exit")
    ap.add_argument("--check-cookies", action="store_true", help="only report on the saved YouTube login")
    ap.add_argument("--state-dir", help="state directory (default: same as the service)")
    args = ap.parse_args(argv)

    plist_path = find_plist(args.plist)
    if args.plist and not plist_path:
        print("--plist %s does not exist" % args.plist, file=sys.stderr)
        return 2
    plist_error = None
    try:
        plist_data = load_plist(plist_path, strict=True)
        service_env = service_env_from(plist_data) if plist_path else None
    except PlistError as exc:
        plist_error, plist_data, service_env = str(exc), {}, None
    if plist_error and args.as_service:
        print("%s\nFix it (or pass another --plist), then re-run: running --as-service on a guess would tell you "
              "about an environment the service does not have." % plist_error, file=sys.stderr)
        return 2
    if args.as_service:
        base = {"HOME": os.path.expanduser("~"), "USER": os.environ.get("USER", ""),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
        os.environ.clear()
        os.environ.update(base)
        os.environ.update(service_env or {})
    if args.state_dir:
        os.environ["TG_STATE_DIR"] = args.state_dir

    runner = tg.Runner()
    if args.reset_breaker:
        want = tg.default_state_dir()
        if not runner.state_persistent:
            shutil.rmtree(runner.state_dir, ignore_errors=True)  # the throwaway directory the Runner just made
            print("cannot reset: %s is not writable by you, so there is no saved pause to clear there (a running "
                  "webhook using that directory is running as a guest too). Check `ls -ld %s`." % (want, shlex.quote(want)),
                  file=sys.stderr)
            return 1
        if not runner.breaker.reset():
            print("could not write breaker.json in %s (disk full? read-only?): the pause is still in effect" %
                  runner.state_dir, file=sys.stderr)
            return 1
        print("YouTube/Bandcamp/SoundCloud pauses cleared in %s%s.\n"
              "A running webhook notices this by itself - no restart needed." % (
                  runner.state_dir, "" if args.as_service else " (this shell's state dir; add --as-service to use the "
                  "LaunchAgent's)"))
        return 0

    rep = Report()
    rep.facts["label"] = plist_data.get("Label")
    rep.facts["plist"] = plist_path
    rep.facts["plist_arg"] = args.plist
    if plist_error:
        rep.add("environment", "LaunchAgent plist", "fail", plist_error)
        rep.fix(1, "Repair the LaunchAgent plist", [], "the doctor (and tg_login.py) can't tell what the service's "
                "environment is until it parses", steps=["plutil -lint <the plist>   (macOS) shows the error"])
    if args.check_cookies:
        check_cookies(rep, runner)
        print(json.dumps(rep.checks, indent=2) if args.json else render(rep))
        return 0 if all(c["status"] != "fail" for c in rep.checks) else 1

    check_environment(rep, args.as_service, service_env)
    check_state_dir(rep, runner)
    caps = check_tools(rep, runner)
    check_network(rep, runner, caps, args.ip)
    if runner.tools.ytdlp:
        check_cookies(rep, runner)  # before the YouTube stages, so the report reads login -> result
        check_sources(rep, runner, not args.no_youtube)
    bad = [v for v in rep.verdicts.values() if v["status"] not in ("OK", "SKIPPED")] or \
          [c for c in rep.checks if c["status"] == "fail"]
    if args.json:
        print(json.dumps({"checks": rep.checks, "verdicts": rep.verdicts, "fixes": rep.fixes,
                          "status": runner.status()}, indent=2, default=str))
    else:
        print(render(rep))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
