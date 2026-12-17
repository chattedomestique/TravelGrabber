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
so instead of sending another request.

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


def redact(value: str) -> str:
    return re.sub(r"//[^/@\s]*@", "//***@", value)


def find_plist(explicit: Optional[str]) -> Optional[str]:
    if explicit:
        p = os.path.expanduser(explicit)
        return p if os.path.isfile(p) else None
    hits = sorted(glob.glob(os.path.expanduser(PLIST_GLOB)))
    return hits[0] if hits else None


def load_plist(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    try:
        with open(path, "rb") as fh:
            return plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}


def service_env_from(data: Dict[str, Any]) -> Dict[str, str]:
    return {str(k): str(v) for k, v in (data.get("EnvironmentVariables") or {}).items()}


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
                "using EnvironmentVariables from the LaunchAgent plist" if service_env is not None
                else "no *downie-webhook*.plist found (pass --plist) - using launchd's default PATH only")
    tg_vars = sorted(k for k in os.environ if k.startswith("TG_"))
    rep.add("environment", "TG_* settings", "info",
            ", ".join("%s=%s" % (k, "<set>" if k == "TG_COOKIES" else redact(os.environ[k])) for k in tg_vars)
            or "none set (defaults)")
    if not as_service:
        rep.add("environment", "service reads its own env", "info",
                "the webhook gets TG_* only from the LaunchAgent plist - set them there, not in your shell "
                "(or run with --as-service to see exactly what it sees)")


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


def _youtube_blocked(rep: Report, out: tg.Outcome, stage: str) -> None:
    rep.verdict("youtube", "BLOCKED", "%s during %s - YouTube is refusing this machine's IP" % (out.code, stage))
    env_ok = not any(w in out.warnings for w in ("no_js_runtime", "ejs_missing", "js_challenge_failed"))
    rep.fix(2 if env_ok else 3, "Clear the block", [],
            "this is IP reputation, so it is not fixable in code - the runner only stops it getting worse",
            steps=["On THIS machine open https://www.youtube.com in a browser and solve any CAPTCHA "
                   "(yt-dlp FAQ: a 429 is usually a soft block that this clears)",
                   "Leave it ~10 minutes: repeated attempts make it worse, which is why the breaker pauses",
                   "python3 device/tg_doctor.py --reset-breaker   then re-run"])
    rep.fix(4, "Last resort: cookies from a THROWAWAY Google account", ["chmod 600 /path/to/cookies.txt"],
            "per the yt-dlp wiki cookies are only needed for account-gated content and risk a ban on the account; "
            "do NOT export with --cookies-from-browser (it exports the wrong session)",
            steps=["In a private window log in, open https://www.youtube.com/robots.txt in the SAME tab, export "
                   "youtube.com cookies with a cookies.txt extension, then close the window",
                   "set TG_COOKIES=/absolute/path/cookies.txt in the LaunchAgent plist, then run --check-cookies"])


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
    ys = runner.search("youtube", "radiohead creep", 3)
    rep.add("youtube", "stage 1: flat search", "ok" if ys.ok else "fail",
            ("%d results" % len(ys.data)) if ys.ok else describe(ys))
    if not do_youtube:
        rep.verdict("youtube", "SKIPPED", "--no-youtube")
        return
    snap = runner.breaker.snapshot().get("youtube", {})
    if snap.get("open"):
        rep.add("youtube", "circuit breaker", "warn", "PAUSED for another %d s after repeated blocks (%s)" % (
            snap["retry_after"], snap.get("last_code")))
        rep.verdict("youtube", "BLOCKED", "paused (%s); not sending another request" % snap.get("last_code"))
        rep.fix(2, "YouTube is paused to avoid deepening a block", ["python3 device/tg_doctor.py --reset-breaker"],
                "only after you have cleared the cause", steps=["see 'Clear the block' if it is listed below"])
        return
    ext = runner.extract(CANARY_YT, priority="interactive")
    if not ext.ok:
        rep.add("youtube", "stage 2: metadata", "fail", describe(ext) +
                (" | also: %s" % ", ".join(ext.warnings) if ext.warnings else ""))
        if ext.code in ("bot_check", "rate_limited", "circuit_open"):
            _youtube_blocked(rep, ext, "metadata extraction")
        else:
            rep.verdict("youtube", "BROKEN", describe(ext))
            rep.fix(1, "YouTube extraction failed (%s)" % ext.code, [], ext.hint)
        for w in ext.warnings:
            if w in tg.HINTS:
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
            rep.verdict("youtube", "DEGRADED" if ext.warnings else "OK",
                        ("works, but formats may be missing: " + ", ".join(ext.warnings)) if ext.warnings
                        else "search, metadata and real downloads all work")
        elif dl.code in ("bot_check", "rate_limited", "circuit_open"):
            rep.add("youtube", "stage 3: media download", "fail", describe(dl))
            _youtube_blocked(rep, dl, "download")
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
    if not st.get("configured"):
        rep.add("cookies", "TG_COOKIES", "info", "not configured (correct unless you need account-gated content)")
        return
    if not st.get("exists"):
        rep.add("cookies", "file", "fail", "%s does not exist" % st["path"])
        return
    v = st["validation"]
    rep.add("cookies", "file", "ok" if v["ok"] else "fail",
            "%s: %d cookies, %d youtube/google (%d expired), exported %d days ago%s" % (
                st["path"], v["total"], v["youtube_cookies"], v["expired"], v.get("age_days", 0),
                "; PROBLEMS: " + "; ".join(v["problems"]) if v["problems"] else ""))
    for w in v["warnings"]:
        rep.add("cookies", "warning", "warn", w)


def render(rep: Report) -> str:
    tag = {"ok": "  OK  ", "warn": " WARN ", "fail": " FAIL ", "info": " info "}
    lines: List[str] = []
    section = None
    for c in rep.checks:
        if c["section"] != section:
            section = c["section"]
            lines += ["", "== %s ==" % section.upper()]
        lines.append("[%s] %-26s %s" % (tag.get(c["status"], c["status"]), c["name"], c["detail"]))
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
    ap.add_argument("--check-cookies", action="store_true", help="only validate TG_COOKIES")
    ap.add_argument("--state-dir", help="state directory (default: same as the service)")
    args = ap.parse_args(argv)

    plist_path = find_plist(args.plist)
    plist_data = load_plist(plist_path)
    service_env = service_env_from(plist_data) if plist_path else None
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
        try:
            os.remove(os.path.join(runner.state_dir, "breaker.json"))
        except OSError:
            pass
        print("breaker state cleared (%s). A running webhook keeps its in-memory copy until restarted:\n"
              "  launchctl kickstart -k gui/$(id -u)/%s" % (runner.state_dir, plist_data.get("Label") or "<your-launchagent-label>"))
        return 0

    rep = Report()
    rep.facts["label"] = plist_data.get("Label")
    if args.check_cookies:
        check_cookies(rep, runner)
        print(json.dumps(rep.checks, indent=2) if args.json else render(rep))
        return 0 if all(c["status"] != "fail" for c in rep.checks) else 1

    check_environment(rep, args.as_service, service_env)
    caps = check_tools(rep, runner)
    check_network(rep, runner, caps, args.ip)
    if runner.tools.ytdlp:
        check_sources(rep, runner, not args.no_youtube)
        check_cookies(rep, runner)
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
