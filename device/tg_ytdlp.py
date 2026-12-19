#!/usr/bin/env python3
"""tg_ytdlp - a hardened access layer between the TravelGrabber webhook and yt-dlp.

Why this exists
---------------
Downloads from YouTube started failing and nothing said why: the webhook logged QUEUED before
yt-dlp ran, so every failure looked the same.  This module fixes the part that is fixable in
code and makes the rest visible:

  * finds yt-dlp / a JS runtime / ffmpeg by ABSOLUTE path (a LaunchAgent has a minimal PATH,
    the same trap as the `open -g` bug: works by hand, fails from the service)
  * passes the JS runtime explicitly - YouTube needs one to solve its player challenges
  * never retries into a bot check or a 429 (retrying deepens the block).  A per-host circuit
    breaker, persisted across restarts, fails fast with a retry-after instead
  * paces process launches per host and caps concurrency
  * caches results, including deterministic failures (DRM, purchase-only)
  * turns yt-dlp's stderr into a stable error code plus an actionable hint

What it cannot do: a bot check that comes from the machine's IP reputation is not fixable in
code.  It is detected, reported, and stopped from getting worse.

Stdlib only, Python 3.9+.  No shell is ever involved: every command is an argv list and the
target URL always follows a `--`.
"""
from __future__ import annotations

import ast
import copy
import errno
import hashlib
import json
import os
import random
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:  # advisory cross-process lock for the cookie file (POSIX only)
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

__version__ = "1.0.0"

FAMILIES = ("youtube", "soundcloud", "bandcamp")

# Restricting extractors stops yt-dlp's generic extractor from fetching arbitrary pages.
EXTRACTORS = "youtube.*,soundcloud.*,bandcamp.*"
# Previews want the stream CLOSEST to 128k.  A cap like `bestaudio[abr<=128]` does not do that: yt-dlp's
# default sort ranks codec above bitrate, so it prefers opus@74 over aac@130 (YouTube) and aac@96 over
# mp3@128 (SoundCloud).  Sorting by `abr~128` ("closest to 128") picks the right one on all three
# sources - verified against yt-dlp's real selector in test_tg_ytdlp.py.
PREVIEW_FORMAT = "bestaudio/best"
PREVIEW_SORT = "abr~128"
# Previews are not offered for YouTube: its media fetch is the step that fails most (HTTP 403 when
# extraction and download leave from different IPs) and an audition is not worth a request from a
# budget of ~300 videos/hour. Re-enable with TG_PREVIEW_SOURCES=youtube,soundcloud,bandcamp once
# `tg_doctor.py` shows a real YouTube download working on the machine.
PREVIEW_SOURCES = ("soundcloud", "bandcamp")
DOWNLOAD_FORMAT = "bestaudio/best"

# family -> (min seconds between process launches, jitter fraction, max concurrent processes)
DEFAULT_PACING: Dict[str, Tuple[float, float, int]] = {
    "youtube": (2.0, 0.5, 2),
    "soundcloud": (0.4, 0.5, 3),
    "bandcamp": (0.25, 0.5, 4),
}

_DOMAINS = {
    "youtube": ("youtube.com", "youtu.be"),
    "soundcloud": ("soundcloud.com",),
    "bandcamp": ("bandcamp.com",),
}
_CTRL = re.compile(r"[\x00-\x20\x7f]")

# Where tools tend to live when the service's PATH is minimal.
_SEARCH_DIRS = (
    "/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "/opt/local/bin",
    "~/.deno/bin", "~/.local/bin", "~/bin",
    "/opt/anaconda3/bin", "/opt/miniconda3/bin", "~/anaconda3/bin", "~/miniconda3/bin",
    "/usr/bin", "/bin",
)
_FALLBACK_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

# name, minimum, maximum supported by yt-dlp's EJS provider (None = no upper bound).
# Minimums are from the yt-dlp EJS wiki; bun's ceiling is in yt-dlp's own source.
_JS_RUNTIMES = (
    ("deno", (2, 3, 0), None),
    ("node", (22, 0, 0), None),
    ("bun", (1, 0, 0), (1, 3, 14)),
)


# --------------------------------------------------------------------------- URLs

def host_family(url: Any) -> Optional[str]:
    """Return 'youtube' | 'soundcloud' | 'bandcamp' for an allowed URL, else None.

    Rejects non-http(s) schemes, whitespace/control characters, userinfo tricks
    (https://youtube.com@evil.example/) and look-alike domains (evilyoutube.com).
    """
    if not isinstance(url, str) or not url or len(url) > 2000 or _CTRL.search(url):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.username or parts.password or not host:
        return None
    for family, domains in _DOMAINS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return family
    return None


def clean_query(q: Any, limit: int = 200) -> Optional[str]:
    if not isinstance(q, str):
        return None
    q = re.sub(r"[\x00-\x1f\x7f]+", " ", q)
    q = re.sub(r"\s+", " ", q).strip()
    return q[:limit] if q else None


# ------------------------------------------------------------------ classification

_URL_CREDS = re.compile(r"(?<=//)[^/?#\s]*@")  # greedy: up to the LAST '@' of the authority (a password may hold one)
_BARE_CREDS = re.compile(r"(?<![\w/@.-])[^\s/@:]+:[^\s/]*@(?=[\w.-]+(?::\d+)?(?:/|$))")


def redact(value: Any) -> str:
    """Mask credentials in a URL-ish string: `scheme://user:pass@host` AND scheme-less `user:pass@host:port`."""
    return _BARE_CREDS.sub("***@", _URL_CREDS.sub("***@", str(value)))


HINTS = {
    "bot_check": "YouTube is bot-checking this machine's IP. Do not retry - that deepens the block. "
                 "Open youtube.com in a browser on this machine and clear any CAPTCHA, then keep "
                 "request volume low. Signing in (python3 device/tg_login.py) is the supported way past it - "
                 "see device/README.md.",
    "rate_limited": "The service is throttling this IP (HTTP 429/402). Let it cool down. Per the yt-dlp FAQ "
                    "this is usually a soft block that lifts after solving a CAPTCHA in a browser on this machine.",
    "no_js_runtime": "yt-dlp found no JavaScript runtime, which YouTube needs to solve its player challenges. "
                     "Install deno (brew install deno) or point TG_JS_RUNTIME at deno/node.",
    "ejs_missing": "The YouTube challenge-solver script is missing. Install it with "
                   "pip install -U 'yt-dlp[default]', use the official yt-dlp binary (it bundles it), "
                   "or set TG_REMOTE_COMPONENTS=ejs:github to let yt-dlp download it.",
    "js_challenge_failed": "yt-dlp could not solve YouTube's JS challenge, so formats may be missing. "
                           "Update yt-dlp and yt-dlp-ejs together (pip install -U 'yt-dlp[default]').",
    "cookies_invalid": "The saved YouTube login looks expired or invalidated (YouTube rotated or revoked it), so "
                       "requests are going out logged out. Sign in again: python3 device/tg_login.py",
    "cookies_file_invalid": "yt-dlp rejected the saved cookies file as malformed (usually an export whose columns "
                            "disagree, e.g. a domain without a leading dot marked 'include subdomains'). Re-create "
                            "it: python3 device/tg_login.py (or --import FILE).",
    "client_challenge": "Bandcamp served a bot-challenge page even after impersonation. Update yt-dlp and make "
                        "sure curl_cffi is installed (pip install -U 'yt-dlp[default,curl-cffi]').",
    "impersonation_unavailable": "yt-dlp needs curl_cffi to pass Bandcamp's browser check: "
                                 "pip install -U 'yt-dlp[default,curl-cffi]' (or use the official binary).",
    "drm": "Label-owned track: DRM protected, so it can be neither downloaded nor previewed.",
    "no_formats": "Nothing downloadable: purchase-only or unreleased (Bandcamp), geo-blocked, or DRM protected.",
    "age_restricted": "Age-restricted: needs a signed-in account's cookies.",
    "private_or_login": "Private, members-only or login-gated content: needs a signed-in account's cookies.",
    "geo_blocked": "Not available from this country.",
    "unavailable": "The video/track was removed or is unavailable.",
    "not_found": "Not found (HTTP 404). The link may be wrong or the item deleted.",
    "forbidden": "HTTP 403. Often a stale signed URL or an anti-bot rule; retried once.",
    "ffmpeg_missing": "ffmpeg is missing. SoundCloud HLS streams and merging need it (brew install ffmpeg).",
    "media_forbidden": "Metadata was fine but the media server refused the download (HTTP 403). YouTube signs media "
                       "URLs to the IP that asked for them, so this usually means extraction and download left from "
                       "different addresses: a VPN, Tailscale exit node, Cloudflare WARP or rotating proxy in the path, "
                       "or a dual-stack IPv6/IPv4 split (try TG_FORCE_IPV4=1).",
    "preview_unsupported": "Previews are disabled for this source (see TG_PREVIEW_SOURCES).",
    "tls_error": "TLS certificate verification failed. yt-dlp checks certificates against its own certifi bundle, "
                 "NOT the macOS keychain, so a content filter / proxy / antivirus that intercepts HTTPS with its "
                 "own CA breaks yt-dlp while every browser still works. Remove or bypass the interceptor for "
                 "these hosts, and check the system clock.",
    "bad_request": "The request was malformed (empty query, bad kind, or unsafe output template).",
    "proxy_error": "A proxy is intercepting traffic and failing. yt-dlp inherits system proxies (content filters sometimes "
                   "install one); set TG_PROXY=direct to bypass them.",
    "dns_error": "DNS lookup failed. Check the machine's resolver (split-horizon DNS can make dig succeed where curl fails).",
    "network": "Network error talking to the service.",
    "unsupported_url": "Not a supported or allowed URL.",
    "disk": "Disk problem: full, read-only, or the destination is not writable.",
    "timeout": "yt-dlp did not finish in time and was killed.",
    "tool_missing": "yt-dlp was not found. Install it, or set TG_YTDLP to its absolute path.",
    "circuit_open": "Paused after repeated blocks, to avoid making the block worse. It will retry on its own.",
    "budget_exhausted": "Hourly request budget for this host is used up. yt-dlp's wiki puts YouTube at ~300 videos/hour "
                        "per guest session, so the app stays under it and reserves headroom for downloads.",
    "bad_output": "yt-dlp returned output that could not be parsed.",
    "unknown": "Unrecognised failure - see the message.",
}

# (code, pattern, retryable, blocks_host).  Order matters: specific before generic.
_I = re.IGNORECASE
ERROR_RULES: List[Tuple[str, "re.Pattern[str]", bool, bool]] = [
    ("drm", re.compile(r"DRM protected", _I), False, False),
    ("cookies_file_invalid", re.compile(r"cookies file rejected by yt-dlp", _I), False, False),
    ("bot_check", re.compile(r"confirm you.{1,3}re not a bot", _I), False, True),
    ("age_restricted", re.compile(r"confirm your age|age[- ]restricted|inappropriate for some users", _I), False, False),
    ("rate_limited", re.compile(r"HTTP Error (429|402)|Too Many Requests", _I), False, True),
    ("client_challenge", re.compile(r"client challenge", _I), False, False),
    ("impersonation_unavailable",
     re.compile(r"Impersonate target .* is not available|curl_cffi is not installed", _I), False, False),
    ("private_or_login", re.compile(r"private video|members[- ]only|join this channel|login required|"
                                    r"sign in to (view|watch)|requires? (a )?(login|authentication)", _I), False, False),
    ("geo_blocked", re.compile(r"available in your (country|region)|geo[- ]?restrict|"
                               r"blocked (it )?in your country", _I), False, False),
    ("unavailable", re.compile(r"video unavailable|this video is (not available|unavailable)|has been removed|"
                               r"account .* terminated|no longer available|does not exist", _I), False, False),
    ("not_found", re.compile(r"HTTP Error 404", _I), False, False),
    ("media_forbidden", re.compile(r"unable to download (video|media|fragment)[^\n]{0,20}data[^\n]{0,40}HTTP Error 403|"
                                   r"HTTP Error 403[^\n]{0,60}googlevideo", _I), False, False),
    ("forbidden", re.compile(r"HTTP Error 403", _I), True, False),
    ("no_formats", re.compile(r"No video formats found|Requested format is not available", _I), False, False),
    ("ffmpeg_missing", re.compile(r"ffmpeg(?: and ffprobe)? not found|ffprobe and ffmpeg not found", _I), False, False),
    ("unsupported_url", re.compile(r"Unsupported URL|No suitable extractor", _I), False, False),
    ("proxy_error", re.compile(r"Unable to connect to proxy|ProxyError|Tunnel connection failed", _I), False, False),
    ("tls_error", re.compile(r"CERTIFICATE_VERIFY_FAILED|certificate verify failed|self[- ]signed certificate|"
                             r"unable to get local issuer certificate|certificate has expired|"
                             r"hostname .{0,80} doesn.t match", _I), False, False),
    ("dns_error", re.compile(r"Name or service not known|nodename nor servname|Temporary failure in name "
                             r"resolution|Could not resolve host|getaddrinfo failed|\[Errno -?[23]\]", _I), True, False),
    ("disk", re.compile(r"No space left on device|Permission denied|Read-only file system|"
                        r"\[Errno (28|13|30)\]", _I), False, False),
    ("network", re.compile(r"timed out|Connection (reset|refused|aborted)|Network is unreachable|"
                           r"Remote end closed|IncompleteRead|SSL: |EOF occurred|ConnectionError|"
                           r"Unable to download (webpage|JSON|API)", _I), True, False),
]

# Findings that sit in WARNING lines (or alongside the final ERROR) and explain *why*.
CONTRIBUTING_RULES: List[Tuple[str, "re.Pattern[str]"]] = [
    ("no_js_runtime", re.compile(r"No supported JavaScript runtime", _I)),
    ("ejs_missing", re.compile(r"Remote components? .{0,120}(was|were) skipped|challenge solver script", _I)),
    ("js_challenge_failed", re.compile(r"(Signature|n challenge) solving failed", _I)),
    ("impersonation_unavailable", re.compile(r"Impersonate target .* is not available|curl_cffi is not installed", _I)),
    ("ffmpeg_missing", re.compile(r"ffmpeg(?: and ffprobe)? not found", _I)),
    ("client_challenge", re.compile(r"client challenge", _I)),
    ("cookies_invalid", re.compile(r"account cookies are no longer valid", _I)),
]

# Failures that will happen again for the same input - safe to cache for a long time.
DETERMINISTIC = frozenset({"drm", "no_formats", "not_found", "unavailable", "unsupported_url",
                           "age_restricted", "private_or_login", "geo_blocked"})
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_COOKIE_ECHO = re.compile(r"cookie file entry|Netscape format cookies file", _I)
COOKIE_MARKER = "cookies file rejected by yt-dlp (details withheld: they contain cookie values)"


def scrub(text: Any) -> str:
    """Strip ANSI codes and replace every line in which yt-dlp echoes a cookie row with a fixed marker.

    When yt-dlp rejects a cookies file it prints the whole offending row - VALUE INCLUDED ('invalid Netscape format
    cookies file ...', 'skipping cookie file entry ...').  Nothing downstream may see that text: it would end up in
    logs, /diag and the doctor output people are asked to paste.  Everything that reads yt-dlp's stderr goes through
    this first.
    """
    out = []
    for ln in _ANSI.sub("", text or "").splitlines():
        if _COOKIE_ECHO.search(ln):
            ln = "%s: %s" % ("ERROR" if ln.lstrip().startswith("ERROR") else "WARNING", COOKIE_MARKER)
        out.append(ln)
    return "\n".join(out)


class ErrorInfo(object):
    __slots__ = ("code", "message", "retryable", "blocks", "contributing")

    def __init__(self, code: str, message: str, retryable: bool, blocks: bool, contributing: List[str]):
        self.code, self.message, self.retryable = code, message, retryable
        self.blocks, self.contributing = blocks, contributing

    @property
    def hint(self) -> str:
        parts = [HINTS.get(self.code, "")]
        parts += [HINTS[c] for c in self.contributing if c in HINTS and c != self.code]
        return " ".join(p for p in parts if p)


def classify(stderr: str, returncode: int = 1, timed_out: bool = False) -> ErrorInfo:
    """Map yt-dlp output to a stable error code.

    The primary code comes from ERROR lines only: a failed YouTube extraction usually *also*
    carries WARNING lines about a missing JS runtime or a 429 on the watch page, and those
    explain the failure but are not the failure.  They are reported as `contributing`.
    """
    text = scrub(stderr)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.startswith("ERROR")]
    contributing = [code for code, pat in CONTRIBUTING_RULES if pat.search(text)]
    last = (errors[-1] if errors else (lines[-1] if lines else ""))[:300]
    message = re.sub(r"^ERROR:\s*", "", last)

    if timed_out:
        return ErrorInfo("timeout", "yt-dlp timed out and was killed", True, False, contributing)
    blob = "\n".join(errors) if errors else text
    for code, pat, retryable, blocks in ERROR_RULES:
        if pat.search(blob):
            return ErrorInfo(code, message, retryable, blocks, [c for c in contributing if c != code])
    return ErrorInfo("unknown", message or "yt-dlp failed (exit %s)" % returncode, False, False, contributing)


def contributing_warnings(stderr: str) -> List[str]:
    """Problems that did not stop a *successful* run but degrade it (e.g. formats missing)."""
    text = scrub(stderr)
    return [code for code, pat in CONTRIBUTING_RULES if pat.search(text)]


def error_counts(stderr: str) -> Dict[str, int]:
    """Classify every ERROR line separately.

    A search or playlist can partly succeed: yt-dlp exits 1 and prints entries as None for the
    ones that failed (e.g. nine label-owned SoundCloud tracks that are DRM protected).  This
    says *why* they went missing, so the UI can report it instead of showing a mysteriously
    short list.
    """
    counts: Dict[str, int] = {}
    for ln in scrub(stderr).splitlines():
        if ln.strip().startswith("ERROR"):
            code = classify(ln, 1).code
            counts[code] = counts.get(code, 0) + 1
    return counts


# yt-dlp decides a YouTube session is logged in with this rule (yt_dlp/extractor/youtube/_base.py,
# `_has_auth_cookies`, as of 2026.12.12): among the cookies a browser-like jar would SEND to
# https://www.youtube.com/ there is a LOGIN_INFO cookie AND a non-empty one of the SAPISID family.  "Sent to
# www.youtube.com/" means: domain youtube.com / .youtube.com / www.youtube.com, path "/", not expired.  A host-only
# cookie for music.youtube.com or accounts.youtube.com, or one scoped to another path, does NOT count.  Mirroring
# the rule (not just the cookie names) is what keeps "logged in" here equal to what yt-dlp concludes.
_LINE_BREAK = re.compile(r"\r\n|\r|\n")  # what the cookie loader (universal newlines) treats as a line end


def _lines(text: str) -> List[str]:
    return _LINE_BREAK.split(text or "")


AUTH_MARKER = "LOGIN_INFO"
AUTH_SID = ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")
COOKIE_HEADERS = ("# HTTP Cookie File", "# Netscape HTTP Cookie File")


def parse_netscape(text: str) -> List[Dict[str, Any]]:
    """Cookie entries from a Netscape cookies.txt (7 tab-separated fields; `#HttpOnly_` marks HttpOnly)."""
    out = []
    for ln in _lines(text):
        parts = ln.rstrip("\r").split("\t")
        if len(parts) != 7 or (ln.startswith("#") and not ln.startswith("#HttpOnly_")):
            continue
        http_only = parts[0].startswith("#HttpOnly_")
        try:
            exp = int(parts[4])
        except ValueError:
            exp = 0
        out.append({"domain": parts[0].replace("#HttpOnly_", "", 1), "include_subdomains": parts[1].upper() == "TRUE",
                    "path": parts[2], "secure": parts[3].upper() == "TRUE", "expires": exp, "name": parts[5],
                    "value": parts[6], "http_only": http_only})
    return out


def login_identity(text: str) -> Optional[str]:
    """Which login a cookies.txt holds: a hash of the values of its identity cookies (LOGIN_INFO + the SAPISID family).

    A refresh - yt-dlp rotating the __Secure-*PSIDTS cookies, merged back by ANY process: the service, the doctor,
    another worker - rewrites the file but leaves these alone; signing in again changes them.  Only the hash is ever
    kept in memory, and it is never shown or logged.
    """
    ids = sorted((e["name"], e["value"]) for e in parse_netscape(text)
                 if is_youtube_domain(e["domain"]) and e["name"] in (AUTH_MARKER,) + AUTH_SID)
    return hashlib.sha256(repr(ids).encode("utf-8", "replace")).hexdigest() if ids else None


def is_youtube_domain(domain: str) -> bool:
    d = (domain or "").lstrip(".").lower()
    return d == "youtube.com" or d.endswith(".youtube.com")


def _sent_to_youtube(e: Dict[str, Any]) -> bool:
    """Would a cookie jar attach this cookie to a request for https://www.youtube.com/ ?"""
    return ((e.get("domain") or "").lstrip(".").lower() in ("youtube.com", "www.youtube.com")
            and (e.get("path") or "/") == "/")


def auth_status(entries: List[Dict[str, Any]], now: Optional[float] = None) -> Dict[str, Any]:
    """Would yt-dlp treat these cookies as a logged-in YouTube session?  Reports which half is missing.

    A session cookie (expires 0/None) counts as valid; an expired one does not.  `value` is only consulted for the
    SAPISID family (yt-dlp ignores an empty one); a missing `value`/`path` key is treated as present / "/".
    """
    now = time.time() if now is None else now
    live = [e for e in entries if _sent_to_youtube(e) and (not e.get("expires") or e["expires"] > now)]
    names = {e["name"]: e for e in live}
    sid = [n for n in AUTH_SID if n in names and names[n].get("value", "x") != ""]
    missing = ([] if AUTH_MARKER in names else [AUTH_MARKER]) + ([] if sid else ["SAPISID"])
    expiries = [names[n]["expires"] for n in ([AUTH_MARKER] + sid) if n in names and names[n].get("expires")]
    return {"authenticated": not missing, "missing": missing,
            "expires": min(expiries) if expiries and not missing else None}


def to_netscape(cookies: List[Dict[str, Any]], domain_ok=is_youtube_domain) -> str:
    """Render CDP-style cookie dicts (name, value, domain, path, expires, httpOnly, secure) as cookies.txt.

    Only domains passing `domain_ok` are written - YouTube's, by default.  Google-wide cookies (.google.com)
    are deliberately left out: yt-dlp never reads them, so the file has no reason to hold them.
    """
    rows = ["# Netscape HTTP Cookie File", "# Written by tg_login.py. Treat it like a password."]
    for c in cookies:
        dom, name, val = c.get("domain", ""), str(c.get("name", "")), str(c.get("value", ""))
        if not domain_ok(dom) or not name or any(ch in name + val for ch in "\t\r\n"):
            continue
        exp = c.get("expires")
        exp = int(exp) if isinstance(exp, (int, float)) and exp > 0 and not c.get("session") else 0
        rows.append("\t".join([("#HttpOnly_" if c.get("httpOnly") else "") + dom,
                               "TRUE" if dom.startswith(".") else "FALSE", c.get("path") or "/",
                               "TRUE" if c.get("secure") else "FALSE", str(exp), name, val]))
    return "\n".join(rows) + "\n"


def _row_problems(text: str) -> Tuple[int, int, int]:
    """(malformed rows, rows whose include-subdomains flag disagrees with the leading dot, non-numeric expiries).

    The second kind makes yt-dlp (via CPython's cookie loader) refuse the WHOLE file; the other two are skipped
    with a warning.  Only counts are returned: yt-dlp echoes the offending row, value included, and so must not we.
    """
    bad_shape = bad_flag = bad_expiry = 0
    for ln in _lines(text):
        if not ln.strip() or (ln.startswith("#") and not ln.startswith("#HttpOnly_")):
            continue
        parts = ln.rstrip("\r").split("\t")
        if len(parts) != 7:
            bad_shape += 1
            continue
        dom = parts[0].replace("#HttpOnly_", "", 1)
        if (parts[1] == "TRUE") != dom.startswith("."):  # exactly as CPython's loader compares it: 'true' is FALSE there
            bad_flag += 1
        try:
            int(parts[4])
        except ValueError:
            bad_expiry += 1
    return bad_shape, bad_flag, bad_expiry


def validate_cookie_file(path: str, now: Optional[float] = None) -> Dict[str, Any]:
    """Check a cookies.txt for the mistakes that make yt-dlp reject, ignore, or silently not log in with it.

    Reports structure, counts and *which* auth cookie is missing - never a cookie VALUE, and never any text from the
    file (a diagnostic someone pastes into a chat must not be able to leak a credential, whatever the file holds).
    """
    now = time.time() if now is None else now
    res: Dict[str, Any] = {"ok": False, "problems": [], "warnings": [], "total": 0, "expired": 0,
                           "youtube_cookies": 0, "authenticated": False, "login_expires": None}
    try:
        st = os.stat(path)
        with open(path, "rb") as fh:
            raw = fh.read(2_000_000)
    except OSError as exc:
        res["problems"].append("cannot read %s: %s" % (path, exc.strerror or exc))
        return res
    text = raw.decode("utf-8", "replace")
    first = _lines(text)[0].strip() if text.strip() else ""
    if first not in COOKIE_HEADERS:
        res["problems"].append("first line must be '# HTTP Cookie File' or '# Netscape HTTP Cookie File' "
                               "(yt-dlp rejects the file otherwise); this file starts with a %d-character line "
                               "that is neither" % len(first))
    if b"\r" in raw and os.linesep == "\n":
        res["warnings"].append("file has CRLF line endings; convert to LF on macOS/Linux")
    bad_shape, bad_flag, bad_expiry = _row_problems(text)
    if bad_flag:
        res["problems"].append("%d row(s) mark 'include subdomains' inconsistently with the leading dot of the domain "
                               "(e.g. 'youtube.com' + TRUE); yt-dlp refuses the whole file for that" % bad_flag)
    if bad_shape or bad_expiry:
        res["warnings"].append("%d malformed row(s) will be skipped by yt-dlp (need 7 tab-separated fields and a "
                               "numeric expiry)" % (bad_shape + bad_expiry))
    entries = parse_netscape(text)
    res["total"] = len(entries)
    yt = [e for e in entries if is_youtube_domain(e["domain"])]
    res["expired"] = sum(1 for e in yt if e["expires"] and e["expires"] < now)
    res["youtube_cookies"] = len(yt) - res["expired"]
    others = {e["domain"].lstrip(".").lower() for e in entries if not is_youtube_domain(e["domain"])}
    res["other_sites"] = len(others)
    if others:
        res["warnings"].append("contains cookies for %d other site(s); only youtube.com is needed - "
                               "`tg_login.py --import` strips the rest" % len(others))
    auth = auth_status(entries, now)
    res["authenticated"], res["login_expires"] = auth["authenticated"], auth["expires"]
    if not entries:
        res["problems"].append("no cookie lines found (expected 7 tab-separated fields per line)")
    elif not res["youtube_cookies"]:
        res["problems"].append("no unexpired youtube.com cookies" +
                               (" (all %d are expired - sign in again)" % res["expired"] if res["expired"] else ""))
    elif not auth["authenticated"]:
        res["problems"].append("not a logged-in session: yt-dlp needs %s among the cookies sent to www.youtube.com "
                               "(.youtube.com, path /) and treats this as logged out"
                               % " and ".join(auth["missing"] if "SAPISID" not in auth["missing"]
                                              else [m if m != "SAPISID" else "one of SAPISID/__Secure-3PAPISID"
                                                    for m in auth["missing"]]))
    if auth["expires"]:
        res["login_days_left"] = int((auth["expires"] - now) // 86400)
        if res["login_days_left"] < 14:
            res["warnings"].append("the login expires in %d days; sign in again before then" % res["login_days_left"])
    if st.st_mode & 0o077:
        res["warnings"].append("file is readable by other users; chmod 600 it - these are login credentials")
    res["ok"] = not res["problems"]
    return res


# ------------------------------------------------------------------------ Outcome

class Outcome(object):
    """Result of any operation. `ok` False carries a stable `code`, a `hint` and `retry_after`."""

    def __init__(self, ok: bool, code: str = "ok", message: str = "", hint: str = "",
                 retryable: bool = False, retry_after: float = 0.0, data: Any = None,
                 warnings: Optional[List[str]] = None, elapsed: float = 0.0, cached: bool = False,
                 stderr_tail: str = "", attempts: int = 1, family: Optional[str] = None,
                 meta: Optional[Dict[str, Any]] = None):
        self.ok, self.code, self.message, self.hint = ok, code, message, hint
        self.retryable, self.retry_after, self.data = retryable, retry_after, data
        self.warnings, self.elapsed, self.cached = warnings or [], elapsed, cached
        self.stderr_tail, self.attempts, self.family = stderr_tail, attempts, family
        self.meta = meta or {}

    @classmethod
    def fail(cls, code: str, message: str = "", **kw: Any) -> "Outcome":
        kw.setdefault("hint", HINTS.get(code, ""))
        return cls(False, code, message or HINTS.get(code, code), **kw)

    def copy(self, **changes: Any) -> "Outcome":
        """Independent copy: a caller that mutates `data`/`meta` must not poison the cache."""
        fields = dict(self.__dict__)
        fields["data"] = copy.deepcopy(self.data)
        fields["meta"], fields["warnings"] = dict(self.meta), list(self.warnings)
        c = Outcome(**fields)
        for k, v in changes.items():
            setattr(c, k, v)
        return c

    def as_dict(self, debug: bool = False) -> Dict[str, Any]:
        d: Dict[str, Any] = {"ok": self.ok, "code": self.code, "message": self.message,
                             "hint": self.hint, "retryable": self.retryable,
                             "retry_after": int(round(self.retry_after)), "warnings": self.warnings,
                             "cached": self.cached, "elapsed": round(self.elapsed, 2), "meta": self.meta}
        if self.ok:
            d["data"] = self.data
        if debug:
            d.update(stderr_tail=self.stderr_tail, attempts=self.attempts, family=self.family)
        return d

    def __repr__(self) -> str:  # pragma: no cover
        return "Outcome(ok=%r, code=%r, message=%r)" % (self.ok, self.code, self.message[:60])


# ------------------------------------------------------------------ state helpers

class TTLCache(object):
    """Small thread-safe LRU with per-entry TTL."""

    def __init__(self, maxsize: int = 500, clock=time.time):
        self.maxsize, self.clock = maxsize, clock
        self._d: "OrderedDict[Any, Tuple[float, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self.hits = self.misses = 0

    def get(self, key: Any) -> Any:
        with self._lock:
            item = self._d.get(key)
            if item and item[0] > self.clock():
                self._d.move_to_end(key)
                self.hits += 1
                return item[1]
            if item:
                del self._d[key]
            self.misses += 1
            return None

    def set(self, key: Any, value: Any, ttl: float) -> None:
        with self._lock:
            self._d[key] = (self.clock() + ttl, value)
            self._d.move_to_end(key)
            while len(self._d) > self.maxsize:
                self._d.popitem(last=False)

    def drop_if(self, pred) -> int:
        """Forget every entry for which pred(key, value) is true; returns how many."""
        with self._lock:
            dead = [k for k, (_, v) in self._d.items() if pred(k, v)]
            for k in dead:
                del self._d[k]
            return len(dead)

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {"size": len(self._d), "hits": self.hits, "misses": self.misses}


class Pacer(object):
    """Spaces process launches per host and caps how many run at once.

    Start times are *reserved* under a lock, so a burst of threads is spread out
    rather than all sleeping the same interval and then firing together.
    """

    def __init__(self, policy: Optional[Dict[str, Tuple[float, float, int]]] = None,
                 clock=time.monotonic, sleep=time.sleep, rand=random.random):
        self.policy = dict(DEFAULT_PACING)
        self.policy.update(policy or {})
        self.clock, self.sleep, self.rand = clock, sleep, rand
        self._lock = threading.Lock()
        self._next: Dict[str, float] = {}
        self._sems = {f: threading.BoundedSemaphore(p[2]) for f, p in self.policy.items()}

    @contextmanager
    def slot(self, family: str) -> Iterator[None]:
        interval, jitter, _ = self.policy[family]
        sem = self._sems[family]
        sem.acquire()
        try:
            with self._lock:
                now = self.clock()
                start = max(now, self._next.get(family, 0.0))
                self._next[family] = start + interval * (1.0 + jitter * self.rand())
            if start > now:
                self.sleep(start - now)
            yield
        finally:
            sem.release()


class Breaker(object):
    """Per-host circuit breaker for *blocking* failures (bot check, 429).

    Retrying into a block makes it worse, so after `threshold` consecutive blocks the host is
    paused for `base` seconds, doubling on every re-trip up to `cap`.  When the pause ends ONE
    trial request is allowed; success closes the circuit, another block re-opens it for longer.
    State is persisted so a launchd KeepAlive restart does not forget and hammer again.
    """

    def __init__(self, threshold: int = 2, base: float = 600.0, cap: float = 7200.0,
                 clock=time.time, path: Optional[str] = None):
        self.threshold, self.base, self.cap, self.clock, self.path = threshold, base, cap, clock, path
        self._lock = threading.Lock()
        self._s: Dict[str, Dict[str, Any]] = {}
        self._trial: Dict[str, float] = {}
        self._loaded_sig: Optional[Tuple[int, int, int]] = None
        self._load()

    @staticmethod
    def _file_sig(path: Optional[str]) -> Optional[Tuple[int, int, int]]:
        try:
            st = os.stat(path or "")
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    def _maybe_reload(self) -> None:
        """Pick up a change another process made (tg_doctor --reset-breaker, tg_login clearing a pause).

        Without this a running service keeps its in-memory copy and quietly writes it back over the file, so a
        reset would need a restart.  Call with the lock held.
        """
        if self.path and self._file_sig(self.path) != self._loaded_sig:
            trial, self._s = self._trial, {}
            self._load()
            # a trial that is in flight stays in flight (or a second request would go out), unless the change closed it
            self._trial = {k: t for k, t in trial.items() if self._s.get(k, {}).get("open_until")}

    def reset(self, *keys: str) -> bool:
        """Forget the pause for `keys` (all hosts if none are given) and persist that.  False if it could not be saved."""
        with self._lock:
            self._maybe_reload()
            for k in (keys or list(self._s)):
                self._s.pop(k, None)
                self._trial.pop(k, None)
            return self._save()

    def mark_expired(self, key: str, expired: bool = True) -> None:
        """Remember that the pause on `key` is (also) because the saved login stopped working.

        It lives in the breaker's own state, so it survives a restart and every way of ending a pause
        (a success, reset(), a new login) ends it too.
        """
        with self._lock:
            self._maybe_reload()
            self._state(key)["expired"] = bool(expired)
            self._save()

    def _state(self, key: str) -> Dict[str, Any]:
        return self._s.setdefault(key, {"fails": 0, "trips": 0, "open_until": 0.0,
                                        "last_code": "", "last_at": 0.0, "opened_at": 0.0, "expired": False})

    def allow(self, key: str) -> Tuple[bool, float]:
        """(allowed, seconds_until_retry)."""
        with self._lock:
            self._maybe_reload()
            s, now = self._state(key), self.clock()
            if s["open_until"] and now < s["open_until"]:
                return False, s["open_until"] - now
            if s["open_until"]:  # cooldown over: half-open, exactly one trial at a time
                if now - self._trial.get(key, -1e9) < 120:
                    return False, 5.0
                self._trial[key] = now
            return True, 0.0

    def record(self, key: str, ok: bool, blocking: bool = False, code: str = "") -> None:
        with self._lock:
            self._maybe_reload()
            s, now = self._state(key), self.clock()
            was_trial = key in self._trial
            self._trial.pop(key, None)
            if ok:
                s.update(fails=0, trips=0, open_until=0.0, opened_at=0.0, expired=False)
            elif blocking:
                s["fails"] += 1
                s["last_code"], s["last_at"] = code, now
                if was_trial or s["fails"] >= self.threshold:
                    if not s["trips"]:
                        s["opened_at"] = now  # start of this episode; re-trips keep it
                    s["trips"] += 1
                    s["open_until"] = now + min(self.base * (2 ** (s["trips"] - 1)), self.cap)
                    s["fails"] = 0
            self._save()

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            self._maybe_reload()
            now = self.clock()
            return {k: {"open": bool(v["open_until"] and now < v["open_until"]),
                        "retry_after": max(0, int(v["open_until"] - now)) if v["open_until"] else 0,
                        "fails": v["fails"], "trips": v["trips"],
                        "last_code": v["last_code"], "last_at": v["last_at"], "opened_at": v.get("opened_at", 0.0),
                        "expired": bool(v.get("expired", False))}
                    for k, v in self._s.items()}

    def _load(self) -> None:
        if not self.path:
            return
        self._loaded_sig = self._file_sig(self.path)  # stat BEFORE reading: a write in between just reloads next time
        try:
            with open(self.path) as fh:
                raw = json.load(fh)
            for k, v in raw.items():
                self._s[k] = {"fails": int(v.get("fails", 0)), "trips": int(v.get("trips", 0)),
                              "open_until": float(v.get("open_until", 0.0)),
                              "last_code": str(v.get("last_code", "")), "last_at": float(v.get("last_at", 0.0)),
                              "opened_at": float(v.get("opened_at", 0.0)), "expired": bool(v.get("expired", False))}
        except (OSError, ValueError, TypeError, AttributeError):
            self._s = {}

    def _save(self) -> bool:
        """Persist; best-effort (a request is never failed over it) but it says whether it worked."""
        if not self.path:
            return True
        tmp = None
        try:
            d = os.path.dirname(self.path) or "."
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".breaker-")
            with os.fdopen(fd, "w") as fh:
                json.dump(self._s, fh)
            os.replace(tmp, self.path)
            self._loaded_sig = self._file_sig(self.path)  # our own write is not "another process's change"
            return True
        except OSError:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return False


class Budget(object):
    """Rolling-window request budget for a host that publishes a limit.

    yt-dlp's wiki puts YouTube at ~300 videos/hour per guest session (~2000 with an account).
    We stay under it on purpose.  User-initiated work (play, download) may use the whole
    allowance; background work (auto-probing search results) only `background_share` of it,
    so a burst of searches can never starve a download the user actually asked for.
    Not persisted: after a restart the window starts empty, which errs on the generous side.
    """

    def __init__(self, limit: int = 240, window: float = 3600.0, background_share: float = 0.5,
                 clock=time.time):
        self.limit, self.window, self.background_share, self.clock = limit, window, background_share, clock
        self._hits: List[float] = []
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        cut = now - self.window
        while self._hits and self._hits[0] <= cut:
            self._hits.pop(0)

    def acquire(self, priority: str = "interactive", cost: int = 1) -> Tuple[bool, float]:
        """(granted, seconds_until_it_would_be)."""
        with self._lock:
            now = self.clock()
            self._prune(now)
            cap = self.limit if priority == "interactive" else int(self.limit * self.background_share)
            need = len(self._hits) + cost - cap
            if need > 0:
                idx = min(need, len(self._hits)) - 1
                wait = (self._hits[idx] + self.window - now) if idx >= 0 else self.window
                return False, max(1.0, wait)
            self._hits.extend([now] * cost)
            return True, 0.0

    def used(self) -> int:
        with self._lock:
            self._prune(self.clock())
            return len(self._hits)


# ------------------------------------------------------------------------- tools

def _executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def find_tool(name: str, env_var: Optional[str] = None, dirs: Optional[Tuple[str, ...]] = None,
              path: Optional[str] = None) -> Optional[str]:
    """Absolute path to `name`: explicit env override, then PATH, then well-known dirs."""
    if env_var and os.environ.get(env_var):
        p = os.path.expanduser(os.environ[env_var])
        if _executable(p):
            return p
    found = shutil.which(name, path=path)
    if found:
        return found
    for d in (dirs if dirs is not None else _SEARCH_DIRS):
        cand = os.path.join(os.path.expanduser(d), name)
        if _executable(cand):
            return cand
    return None


def find_all(name: str, dirs: Optional[Tuple[str, ...]] = None, path: Optional[str] = None) -> List[str]:
    """Every distinct executable called `name` (duplicates - brew vs conda vs pipx - cause confusion)."""
    seen, out = set(), []
    candidates = [os.path.join(p, name) for p in (path if path is not None
                                                  else os.environ.get("PATH", "")).split(os.pathsep) if p]
    candidates += [os.path.join(os.path.expanduser(d), name) for d in (dirs if dirs is not None else _SEARCH_DIRS)]
    for c in candidates:
        if _executable(c):
            real = os.path.realpath(c)
            if real not in seen:
                seen.add(real)
                out.append(c)
    return out


def _vtuple(text: str) -> Optional[Tuple[int, int, int]]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def tool_version(path: str, flag: str = "--version", timeout: float = 10.0) -> str:
    try:
        r = subprocess.run([path, flag], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        return (r.stdout or r.stderr).decode("utf-8", "replace").strip().splitlines()[0][:120]
    except (OSError, subprocess.SubprocessError, IndexError):
        return ""


class Tools(object):
    """Resolved absolute paths.  `problems` explains anything that was set but unusable."""

    def __init__(self, ytdlp: Optional[str] = None, js: Optional[Tuple[str, str, str]] = None,
                 ffmpeg: Optional[str] = None, problems: Optional[List[str]] = None):
        self.ytdlp, self.js, self.ffmpeg = ytdlp, js, ffmpeg
        self.problems = problems or []

    @classmethod
    def discover(cls, dirs: Optional[Tuple[str, ...]] = None, path: Optional[str] = None) -> "Tools":
        """`dirs`/`path` default to the well-known dirs and $PATH; tests inject a launchd-like PATH."""
        problems: List[str] = []
        for var in ("TG_YTDLP", "TG_FFMPEG"):
            v = os.environ.get(var)
            if v and not _executable(os.path.expanduser(v)):
                problems.append("%s=%s is not an executable file; falling back to discovery" % (var, v))
        return cls(find_tool("yt-dlp", "TG_YTDLP", dirs, path), cls._pick_js(problems, dirs, path),
                   find_tool("ffmpeg", "TG_FFMPEG", dirs, path), problems)

    @staticmethod
    def _pick_js(problems: List[str], dirs: Optional[Tuple[str, ...]] = None,
                 path: Optional[str] = None) -> Optional[Tuple[str, str, str]]:
        want = os.environ.get("TG_JS_RUNTIME", "").strip()
        order = list(_JS_RUNTIMES)
        explicit: Optional[str] = None
        if want:
            name, _, p = want.partition(":")
            name = name if name in [r[0] for r in _JS_RUNTIMES] else os.path.basename(want)
            if name not in [r[0] for r in _JS_RUNTIMES]:
                problems.append("TG_JS_RUNTIME=%s is not a runtime this module supports (deno, node, bun); ignoring" % want)
            else:
                explicit = os.path.expanduser(p) if p else (want if os.sep in want else None)
                order = sorted(order, key=lambda r: r[0] != name)
        for name, lo, hi in order:
            exe = explicit if (explicit and name == order[0][0]) else find_tool(name, None, dirs, path)
            if not exe or not _executable(exe):
                continue
            ver = tool_version(exe)
            vt = _vtuple(ver)
            if vt is None or vt < lo or (hi is not None and vt > hi):
                problems.append("%s at %s is %s; yt-dlp supports %s-%s" % (
                    name, exe, ver or "unreadable", ".".join(map(str, lo)),
                    ".".join(map(str, hi)) if hi else "latest"))
                continue
            return (name, exe, ver)
        return None


# ----------------------------------------------------------- yt-dlp capability probe

def parse_debug_header(text: str) -> Dict[str, Any]:
    """Parse the `[debug]` header printed by `yt-dlp -v` (no network needed)."""
    out: Dict[str, Any] = {"version": None, "channel": None, "variant": None, "ffmpeg": None,
                           "libs": {}, "js_runtimes": [], "proxies": {}, "request_handlers": [], "python": None}
    for line in (text or "").splitlines():
        if not line.startswith("[debug] "):
            continue
        body = line[8:].strip()
        m = re.match(r"yt-dlp version (?:(\w+)@)?(\S+) from \S+ \[[0-9a-f]+\](?: \((\w+)\))?", body)
        if m:
            out["channel"], out["version"], out["variant"] = m.group(1), m.group(2), m.group(3)
        elif body.startswith("Python "):
            out["python"] = body.split(" ", 2)[1]
        elif body.startswith("exe versions:"):
            m = re.search(r"ffmpeg (\S+)", body)
            out["ffmpeg"] = m.group(1) if m else None
        elif body.startswith("Optional libraries:"):
            for item in body.split(":", 1)[1].split(","):
                item = item.strip()
                if item and item != "none":
                    name, _, ver = item.rpartition("-")
                    out["libs"][name or item] = ver if name else ""
        elif body.startswith("JS runtimes:"):
            val = body.split(":", 1)[1].strip()
            out["js_runtimes"] = [] if val == "none" else [v.strip() for v in val.split(",")]
        elif body.startswith("Proxy map:"):
            try:
                pm = ast.literal_eval(body.split(":", 1)[1].strip())
                out["proxies"] = {k: v for k, v in pm.items() if k in ("http", "https", "all", "ftp")} \
                    if isinstance(pm, dict) else {}
            except (ValueError, SyntaxError):
                out["proxies"] = {"?": "unparseable"}
        elif body.startswith("Request Handlers:"):
            out["request_handlers"] = [h.strip() for h in body.split(":", 1)[1].split(",") if h.strip()]
    return out


def version_age_days(version: Optional[str], today: Optional[float] = None) -> Optional[int]:
    """yt-dlp versions are dates (2026.12.12).  Days since release, or None if unparseable."""
    m = re.match(r"(\d{4})\.(\d{2})\.(\d{2})", version or "")
    if not m:
        return None
    try:
        released = time.mktime((int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0, 0, 0, -1))
    except (ValueError, OverflowError):
        return None
    return int(((today if today is not None else time.time()) - released) // 86400)


# ------------------------------------------------------------------------- Runner

def default_state_dir(env: Optional[Dict[str, str]] = None) -> str:
    """Where the service keeps its state (and the saved YouTube login).  `env` lets a CLI ask what the SERVICE's
    environment (the LaunchAgent plist) resolves to, instead of its own shell's."""
    env = os.environ if env is None else env
    if env.get("TG_STATE_DIR"):
        return os.path.expanduser(env["TG_STATE_DIR"])
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/travelgrabber")
    return os.path.expanduser("~/.local/state/travelgrabber")


@contextmanager
def cookie_lock(master: str, thread_lock: Optional["threading.Lock"] = None, wait: float = 10.0) -> Iterator[bool]:
    """Serialise access to the saved login across threads AND processes (the service, the doctor, tg_login).

    Advisory: it waits up to `wait` seconds for the other holder and then goes ahead WITHOUT the lock (yielding
    False) rather than ever hanging or failing a download over it - the signature check in the merge is the
    backstop.  The lock file sits next to the login so every process that can reach the login reaches the lock.
    """
    if thread_lock is not None:
        thread_lock.acquire()
    fd: Optional[int] = None
    held = False
    try:
        if fcntl is not None and master:
            try:
                fd = os.open(master + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
                deadline = time.monotonic() + wait
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        held = True
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() >= deadline:
                            break
                        time.sleep(0.05)
            except OSError:
                if fd is not None:
                    os.close(fd)
                fd = None
        yield held
    finally:
        if fd is not None:
            if held:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)
        if thread_lock is not None:
            thread_lock.release()


_RUN_DIR = re.compile(r"^cookies-run-(\d+)-")


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or not hasattr(os, "kill") or sys.platform == "win32":
        return pid > 0
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists, it just isn't ours
    except (OSError, OverflowError, ValueError):  # (an absurd pid in a stray directory name is not a live process)
        return False
    return True


def _jar_is_whole(data: bytes) -> bool:
    """A cookie jar yt-dlp finished writing: it ends with a newline and every cookie row has 7 fields.

    yt-dlp rewrites its --cookies file in place on exit, so a write cut off by a full disk or a kill leaves a jar
    that ends mid-row - and that must never replace a working login.
    """
    if not data.endswith(b"\n"):
        return False
    for ln in _lines(data.decode("utf-8", "replace")):
        if not ln.strip() or (ln.startswith("#") and not ln.startswith("#HttpOnly_")):
            continue
        if ln.count("\t") != 6:
            return False
    return True


# Login-dependent failures are cached for hours; a new login must not be answered from that cache.
_LOGIN_DEPENDENT = ("age_restricted", "private_or_login")


class _CookieRun(object):
    """One YouTube run's private cookie copy.  `discard` is True until the process has exited normally: a run that
    was killed (timeout, signal) or never started may have left a half-written copy, which says nothing about
    whether the login is still good."""
    __slots__ = ("path", "discard")

    def __init__(self, path: Optional[str]):
        self.path, self.discard = path, True


class Runner(object):
    def __init__(self, tools: Optional[Tools] = None, state_dir: Optional[str] = None,
                 cookies: Optional[str] = None, proxy: Optional[str] = None,
                 remote_components: Optional[str] = None, ignore_config: bool = True,
                 pacer: Optional[Pacer] = None, breaker: Optional[Breaker] = None,
                 cache: Optional[TTLCache] = None, budgets: Optional[Dict[str, Budget]] = None,
                 force_ipv4: Optional[bool] = None, preview_sources: Optional[Tuple[str, ...]] = None,
                 sleep=time.sleep):
        self.tools = tools or Tools.discover()
        self.state_dir, self.state_persistent = self._prepare_state_dir(state_dir or default_state_dir())
        self.cookies = os.path.expanduser(cookies if cookies is not None else os.environ.get("TG_COOKIES", ""))
        self.proxy = (proxy if proxy is not None else os.environ.get("TG_PROXY", "inherit")) or "inherit"
        self.remote_components = (remote_components if remote_components is not None
                                  else os.environ.get("TG_REMOTE_COMPONENTS", ""))
        self.ignore_config = ignore_config
        self.force_ipv4 = (os.environ.get("TG_FORCE_IPV4") == "1") if force_ipv4 is None else force_ipv4
        env_prev = os.environ.get("TG_PREVIEW_SOURCES")
        self.preview_sources = preview_sources if preview_sources is not None else (
            tuple(x.strip() for x in env_prev.split(",") if x.strip()) if env_prev is not None else PREVIEW_SOURCES)
        self.pacer = pacer or Pacer()
        self.breaker = breaker or Breaker(path=os.path.join(self.state_dir, "breaker.json"))
        self.cache = cache or TTLCache()
        self.budgets = budgets if budgets is not None else {"youtube": Budget()}
        self.sleep = sleep
        self._lock = threading.Lock()
        self._cookie_lock = threading.Lock()
        self._cookie_health: Dict[str, Any] = {}
        self._known_sig: Optional[Tuple[int, int, int]] = None  # the saved file as this process last saw/wrote it
        self._known_identity: Optional[str] = None  # ... and which LOGIN it held (see login_identity)
        self._sig_seen = False
        self._last_sweep = time.monotonic()
        self._sweep_cookie_copies()
        self._flight_guard = threading.Lock()
        self._flight: Dict[Any, List[Any]] = {}
        self._last: Dict[str, Dict[str, Any]] = {}
        self._caps: Optional[Tuple[float, Dict[str, Any]]] = None

    @staticmethod
    def _prepare_state_dir(path: str) -> Tuple[str, bool]:
        try:
            os.makedirs(path, mode=0o700, exist_ok=True)  # it holds a login: private if WE create it
            if os.access(path, os.W_OK):
                return path, True
        except OSError:
            pass
        return tempfile.mkdtemp(prefix="travelgrabber-"), False

    # ---- command construction -------------------------------------------------

    def _env(self) -> Dict[str, str]:
        env = dict(os.environ)
        dirs = [os.path.dirname(p) for p in (self.tools.ytdlp, self.tools.js[1] if self.tools.js else None,
                                              self.tools.ffmpeg) if p]
        parts = dirs + (env.get("PATH") or _FALLBACK_PATH).split(os.pathsep)
        env["PATH"] = os.pathsep.join(dict.fromkeys(p for p in parts if p))
        env.setdefault("HOME", os.path.expanduser("~"))
        env["NO_COLOR"] = "1"
        if self.proxy != "inherit":
            for k in [k for k in env if k.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")]:
                del env[k]
        return env

    def _base_args(self, family: str, heavy: bool = False, bulk: bool = False,
                   cookies: Optional[str] = None) -> List[str]:
        a: List[str] = ["--ignore-config"] if self.ignore_config else []
        a += ["--no-color", "--no-progress", "--socket-timeout", "20", "--retries", "2",
              "--extractor-retries", "2", "--fragment-retries", "4", "--retry-sleep", "exp=2:30",
              "--use-extractors", EXTRACTORS, "--cache-dir", os.path.join(self.state_dir, "yt-dlp-cache")]
        if self.tools.js:
            a += ["--js-runtimes", "%s:%s" % (self.tools.js[0], self.tools.js[1])]
        for comp in [c.strip() for c in self.remote_components.split(",") if c.strip()]:
            a += ["--remote-components", comp]
        if self.tools.ffmpeg:
            a += ["--ffmpeg-location", self.tools.ffmpeg]
        if self.force_ipv4:
            a += ["--force-ipv4"]
        if self.proxy == "direct":
            a += ["--proxy", ""]
        elif self.proxy != "inherit":
            a += ["--proxy", self.proxy]
        if family == "youtube":
            if cookies:  # a private per-run copy - see _cookie_session
                a += ["--cookies", cookies]
            if heavy:
                a += ["--sleep-requests", "0.75"]
            if bulk:  # many videos in one process: the wiki recommends 5-10 s between downloads
                a += ["--sleep-interval", "5", "--max-sleep-interval", "10"]
        return a

    # ---- the YouTube login (cookies) -------------------------------------------

    def default_cookie_path(self) -> str:
        return os.path.join(self.state_dir, "youtube-cookies.txt")

    def cookie_file(self) -> str:
        """The master cookie file: TG_COOKIES if set, else the one tg_login.py writes - but only if it exists.

        Looked up on every call, so signing in takes effect without restarting the service.
        """
        if self.cookies:
            return self.cookies if os.path.isfile(self.cookies) else ""
        p = self.default_cookie_path()
        return p if os.path.isfile(p) else ""

    def _cookie_guard(self, master: str):
        return cookie_lock(master, self._cookie_lock)

    def _maybe_sweep(self) -> None:
        if time.monotonic() - self._last_sweep >= 600.0:
            self._last_sweep = time.monotonic()
            self._sweep_cookie_copies()

    def _sweep_cookie_copies(self, stale: float = 600.0, orphan: float = 86400.0) -> None:
        """Delete credential copies a crashed or killed process left in the state dir.

        A run's private copy lives in `cookies-run-<pid>-xxxx/`.  It is swept only when that process is gone (or
        after `orphan` seconds, in case the pid was reused): a download can legitimately run for many minutes, and
        another Runner (the doctor, `tg_ytdlp.py status`, a restart) must never pull a live run's copy away.  The
        short-lived `.cookies-*` / `.youtube-cookies-*` temp files, and copies from older naming, go after `stale`.
        Every entry is handled on its own, so one that vanishes or can't be removed never stops the rest.
        """
        try:
            names = os.listdir(self.state_dir)
        except OSError:
            return
        now = time.time()
        for name in names:
            path = os.path.join(self.state_dir, name)
            try:
                age = now - os.lstat(path).st_mtime
                m = _RUN_DIR.match(name)
                if m:
                    pid = int(m.group(1))
                    if (pid == os.getpid() or _pid_alive(pid)) and age < orphan:
                        continue
                elif name.startswith(("cookies-run-", ".cookies-", ".youtube-cookies-")):
                    if age < stale:
                        continue
                else:
                    continue
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.remove(path)
            except OSError:
                continue

    @staticmethod
    def _signature(path: str) -> Optional[Tuple[int, int, int]]:
        try:
            st = os.stat(path)
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    @staticmethod
    def _atomic_write(path: str, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".cookies-")
        try:
            with os.fdopen(fd, "wb") as fh:  # mkstemp creates it 0600
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:  # (Ctrl-C too: the temp file holds the whole login)
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def _make_run_copy(self, data: bytes) -> str:
        """A private copy of the login for ONE yt-dlp run, inside its own 0700 directory.

        yt-dlp re-creates its --cookies file on exit even if it vanished, with the umask's mode (0644); inside a
        private directory that file is still unreachable by other users.  The directory name carries our pid so the
        sweep never touches a run that is still going.
        """
        d = tempfile.mkdtemp(prefix="cookies-run-%d-" % os.getpid(), dir=self.state_dir)  # 0700
        path = os.path.join(d, "cookies.txt")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                out = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with out:
                out.write(data)
        except BaseException:
            shutil.rmtree(d, ignore_errors=True)
            raise
        return path

    @contextmanager
    def _cookie_session(self, family: str) -> Iterator[_CookieRun]:
        """Hand yt-dlp a private COPY of the cookie file, and merge it back only if it is still a login.

        Why: yt-dlp rewrites its cookie file when it exits, with whatever the jar then holds - including the
        effect of YouTube clearing the session (measured: LOGIN_INFO and SAPISID were gone afterwards).  Pointed at
        the real file, one bad moment would destroy the login, and two concurrent runs could interleave their
        writes.  With a copy, a run that ends logged out cannot damage the saved login, and a run that ends
        logged in contributes its refreshed cookies atomically.
        """
        master = self.cookie_file() if family == "youtube" else ""
        tmp: Optional[str] = None
        had_auth = False
        sig: Optional[Tuple[int, int, int]] = None
        if master:
            self._maybe_sweep()
            try:
                with self._cookie_guard(master):
                    sig = self._signature(master)
                    with open(master, "rb") as src:
                        data = src.read()
                    had_auth = auth_status(parse_netscape(data.decode("utf-8", "replace")))["authenticated"]
                    tmp = self._make_run_copy(data)
            except OSError:  # unreadable cookies must not take downloads down with them: run logged out
                tmp = None
                self._cookie_health = {"state": "unreadable", "at": time.time()}
        run = _CookieRun(tmp)
        try:
            yield run
        finally:
            if tmp:
                try:
                    if not run.discard:
                        self._merge_cookies(master, tmp, had_auth, sig)
                finally:
                    shutil.rmtree(os.path.dirname(tmp), ignore_errors=True)

    def _merge_cookies(self, master: str, tmp: str, had_auth: bool, sig: Optional[Tuple[int, int, int]]) -> None:
        try:
            with open(tmp, "rb") as fh:
                data = fh.read()
        except OSError:
            return
        if not _jar_is_whole(data):
            return  # a save that was cut off says nothing about the login, and must not replace it
        now_auth = auth_status(parse_netscape(data.decode("utf-8", "replace")))["authenticated"]
        health = "ok" if now_auth else ("expired" if had_auth else "logged_out")
        try:
            with self._cookie_guard(master):
                if self._signature(master) != sig:
                    # The master changed while this run was going: the person signed in again, or another run
                    # already merged.  This run holds an OLDER jar, so it must not overwrite the newer one - and
                    # its verdict is about a session that is no longer the saved one, so health is left alone.
                    return
                if now_auth:
                    try:
                        with open(master, "rb") as fh:
                            current = fh.read()
                    except OSError:
                        current = b""
                    if data != current:  # YouTube refreshed some cookies during this run
                        self._atomic_write(master, data)
                        with self._lock:  # (our own write is not a "new login")
                            self._known_sig = self._signature(master)
                            self._known_identity = login_identity(data.decode("utf-8", "replace"))
                # else: the run ended logged out. Keep the saved login untouched - if it is truly dead
                # nothing is lost, and if the moment was transient it is still there for the next run.
        except OSError:
            pass
        self._cookie_health = {"state": health, "at": time.time()}

    @staticmethod
    def _read_identity(master: str) -> Optional[str]:
        try:
            with open(master, "rb") as fh:
                return login_identity(fh.read(2_000_000).decode("utf-8", "replace"))
        except OSError:
            return None

    def _notice_login_change(self, family: str) -> None:
        """A DIFFERENT login appearing on disk since this process last looked is new evidence.

        The pause, the 'login expired' verdict and any cached 'needs a signed-in account' answers were all decided
        WITHOUT it, so they are dropped: the next request runs with the new login straight away instead of sitting
        out a pause (up to two hours) that the person has just fixed.  A mere refresh of the same login - by this
        process or by ANY other (the doctor, another worker) - rewrites the file but is not a new login and changes
        nothing, which is why this compares the login's identity and not the file's size or timestamp.
        """
        if family != "youtube":
            return
        master = self.cookie_file()
        sig = self._signature(master) if master else None
        with self._lock:
            if self._sig_seen and sig == self._known_sig:
                return  # the file has not been touched (the common case costs two stat calls)
        identity = self._read_identity(master) if master else None
        with self._lock:
            first, known = not self._sig_seen, self._known_identity
            self._known_sig, self._known_identity, self._sig_seen = sig, identity, True
        if first or identity is None or identity == known:
            return
        self._cookie_health = {}
        self.breaker.reset("youtube", "youtube:search")
        self.cache.drop_if(lambda k, v: isinstance(v, Outcome) and not v.ok and v.family == "youtube"
                           and v.code in _LOGIN_DEPENDENT)

    # ---- process execution ----------------------------------------------------

    @staticmethod
    def _kill_group(proc: "subprocess.Popen[bytes]") -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
                return
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, AttributeError):
            proc.kill()

    def _spawn(self, argv: List[str], timeout: float) -> Tuple[int, str, str, bool, float]:
        t0 = time.monotonic()
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=self._env(), start_new_session=True)
        timed_out = False
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill_group(proc)
            try:
                out, err = proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError):
                out, err = b"", b""
        except BaseException:  # Ctrl-C, SystemExit, a signal handler's exception: don't leave yt-dlp running
            self._kill_group(proc)
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass
            raise
        return (proc.returncode if proc.returncode is not None else -9,
                out.decode("utf-8", "replace"), err.decode("utf-8", "replace"),
                timed_out, time.monotonic() - t0)

    def _note(self, family: str, out: Outcome) -> None:
        with self._lock:
            slot = self._last.setdefault(family, {})
            if out.ok:
                slot["ok_at"] = time.time()
            else:
                slot["error"] = {"code": out.code, "message": out.message[:200], "at": time.time()}

    def _run(self, family: str, mode: str, target: str, mode_args: List[str], *, cache_key: Any = None,
             **kw: Any) -> Outcome:
        """Single-flight wrapper: concurrent identical requests share one yt-dlp run.

        The UI auto-probes and people tap PROBE, so the same uncached URL often arrives twice at
        once; without this both would spend a request against a rate-limited host.
        """
        if cache_key is None:
            return self._run_once(family, mode, target, mode_args, cache_key=None, **kw)
        with self._flight_guard:
            entry = self._flight.setdefault(cache_key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:  # whoever is second waits, then finds the answer in the cache
                return self._run_once(family, mode, target, mode_args, cache_key=cache_key, **kw)
        finally:
            with self._flight_guard:
                entry[1] -= 1
                if entry[1] == 0:
                    self._flight.pop(cache_key, None)

    def _run_once(self, family: str, mode: str, target: str, mode_args: List[str], *, cache_key: Any = None,
                  timeout: float = 75.0, attempts: int = 2, ttl: float = 3600.0, heavy: bool = False,
                  bulk: bool = False, parse: str = "json", dest_dir: Optional[str] = None,
                  priority: str = "interactive", cost: int = 1, post=None) -> Outcome:
        """Run yt-dlp once (plus bounded retries) with every protection applied.

        Order matters: cache -> circuit breaker -> budget -> pacing -> spawn.  A cached answer is
        served even while a host is paused; nothing that is paused or over budget ever spawns.
        """
        self._notice_login_change(family)
        if cache_key is not None:
            hit = self.cache.get(cache_key)
            if hit is not None:
                return hit.copy(cached=True)
        if not self.tools.ytdlp:
            return Outcome.fail("tool_missing", family=family)

        bkey = "%s:search" % family if mode == "search" else family
        allowed, wait = self.breaker.allow(bkey)
        if not allowed:
            return Outcome.fail("circuit_open", "%s is paused for ~%d s after repeated blocks" % (family, wait),
                                retryable=True, retry_after=wait, family=family,
                                warnings=["cookies_invalid"] if (family == "youtube" and (
                                    self._cookie_health.get("state") == "expired"
                                    or self.breaker.snapshot().get(bkey, {}).get("expired"))) else [])

        budget = self.budgets.get(family) if mode != "search" else None  # flat search is not a "video"
        outcome: Optional[Outcome] = None
        recorded = False
        try:
            for attempt in range(1, attempts + 1):
                if budget is not None:
                    granted, wait = budget.acquire(priority, cost)
                    if not granted:
                        outcome = Outcome.fail("budget_exhausted", retryable=True, retry_after=wait,
                                               family=family, attempts=attempt)
                        break
                try:
                    with self.pacer.slot(family):
                        with self._cookie_session(family) as ck:
                            argv = [self.tools.ytdlp] + self._base_args(family, heavy, bulk, ck.path) + mode_args + ["--", target]
                            rc, out, err, timed_out, elapsed = self._spawn(argv, timeout)
                            ck.discard = timed_out or rc < 0  # a killed run's copy proves nothing
                except OSError as exc:  # vanished, lost its exec bit, bad interpreter in the shebang...
                    outcome = Outcome.fail("tool_missing", "cannot run %s: %s" % (self.tools.ytdlp, exc), family=family)
                    break
                parsed = None if timed_out else self._parse(parse, rc, out, err, elapsed, family, attempt, dest_dir)
                if parsed is not None and parsed.ok:
                    outcome = parsed
                    self.breaker.record(bkey, ok=True)
                    recorded = True
                    break
                info = classify(err, rc, timed_out)
                if parsed is not None:  # exit 0 but the output was unusable: that is the real cause
                    info = ErrorInfo(parsed.code, parsed.message, False, False, info.contributing)
                if info.code == "media_forbidden" and family == "youtube":
                    info.blocks = True  # every download will 403 until the cause is fixed; stop spending requests
                outcome = Outcome(False, info.code, info.message, info.hint, info.retryable, elapsed=elapsed,
                                  warnings=info.contributing, stderr_tail=scrub(err)[-1200:], attempts=attempt,
                                  family=family)
                if info.blocks:  # never retry into a block: it makes the block worse
                    self.breaker.record(bkey, ok=False, blocking=True, code=info.code)
                    if family == "youtube" and (self._cookie_health.get("state") == "expired"
                                                or "cookies_invalid" in info.contributing):
                        self.breaker.mark_expired(bkey)  # so a restart does not forget WHY it is paused
                    recorded = True
                    outcome.retry_after = self.breaker.snapshot().get(bkey, {}).get("retry_after", 0)
                    outcome.retryable = outcome.retry_after > 0
                    break
                if info.retryable and attempt < attempts:
                    self.sleep(min(2.0 ** attempt, 8.0) + random.random())
                    continue
                break
        finally:
            if not recorded:
                # Releases a half-open trial without counting it for or against the host.
                self.breaker.record(bkey, ok=bool(outcome and outcome.ok))
        assert outcome is not None
        if outcome.ok and post is not None:
            post(outcome)
        self._note(family, outcome)
        if cache_key is not None:
            # Store a private copy: the caller keeps `outcome` and may mutate it.
            if outcome.ok:
                self.cache.set(cache_key, outcome.copy(), ttl)
            elif outcome.code in DETERMINISTIC:
                self.cache.set(cache_key, outcome.copy(), 21600.0)
        return outcome

    def _parse(self, mode: str, rc: int, out: str, err: str, elapsed: float, family: str, attempt: int,
               dest_dir: Optional[str]) -> Optional[Outcome]:
        """Turn a finished process into an Outcome, or None if stderr should be classified instead.

        A *partial* result counts as success: a search or playlist where some entries failed
        exits 1 but still prints usable JSON, and a playlist download that fetched some files
        exits 1 with those files on disk.  What went wrong is reported in `meta`, not thrown away.
        """
        warns = contributing_warnings(err)
        meta: Dict[str, Any] = {}
        errs = error_counts(err)
        if errs:
            meta["error_codes"] = errs
        if mode == "json":
            try:
                data = json.loads(out)
            except ValueError:
                data = None
            if isinstance(data, dict):  # a failed single video prints `null` instead
                return Outcome(True, data=data, warnings=warns, elapsed=elapsed, attempts=attempt,
                               family=family, meta=dict(meta, partial=rc != 0) if rc != 0 else meta)
            return Outcome.fail("bad_output", "yt-dlp exited 0 but printed no JSON", elapsed=elapsed,
                                stderr_tail=scrub(err)[-1200:], attempts=attempt, family=family) if rc == 0 else None
        # download: yt-dlp printed the final path(s) via --print after_move:filepath
        root = os.path.realpath(dest_dir or ".")
        files = []
        for line in out.splitlines():
            p = line.strip()
            if p and os.path.isfile(p) and os.path.realpath(p).startswith(root + os.sep):
                files.append(p)
        if files:
            return Outcome(True, data={"files": files}, warnings=warns, elapsed=elapsed, attempts=attempt,
                           family=family, meta=dict(meta, partial=True) if rc != 0 else meta)
        return Outcome.fail("bad_output", "download reported success but no file was found", elapsed=elapsed,
                            stderr_tail=scrub(err)[-1200:], attempts=attempt, family=family) if rc == 0 else None

    # ---- public operations ----------------------------------------------------

    def extract(self, url: str, *, flat: bool = False, playlist: bool = False, timeout: float = 75.0,
                priority: str = "background") -> Outcome:
        """Metadata (`-J`).  For albums/playlists pass playlist=True, flat=True for a cheap listing.

        `priority` decides which share of the hourly budget this may use.  The default is
        "background" because the usual caller is /probe, which the UI fires automatically; pass
        "interactive" when a person explicitly asked for this one.
        """
        fam = host_family(url)
        if not fam:
            return Outcome.fail("unsupported_url", "URL is not an allowed youtube/soundcloud/bandcamp link")
        args = ["-J"] + (["--flat-playlist"] if flat else []) + (["--yes-playlist"] if playlist else ["--no-playlist"])
        return self._run(fam, "extract", url, args, cache_key=("x", url, flat, playlist), timeout=timeout,
                         priority=priority)

    def search(self, source: str, query: str, n: int = 20, *, flat: Optional[bool] = None,
               timeout: float = 60.0) -> Outcome:
        """yt-dlp-backed search.  Bandcamp has no search extractor - use bandcamp_search().

        `data` is the list of usable entries.  Entries yt-dlp could not extract come back as None
        (and exit code 1); they are dropped, and `meta` says how many and why - e.g. a query for a
        major artist on SoundCloud can lose nine of ten results to DRM, which the UI should say.

        Cost (measured): SoundCloud non-flat ~1.9 s + ~0.6 s/result; flat ~5 s for 15 but with no
        formats and no DRM detection.  YouTube is always flat here (formats need a probe).
        """
        q = clean_query(query)
        if source not in ("youtube", "soundcloud") or not q:
            return Outcome.fail("bad_request", "bad search source or empty query")
        try:
            n = max(1, min(int(n), 50))
        except (TypeError, ValueError):
            return Outcome.fail("bad_request", "n must be a number")
        flat = (source == "youtube") if flat is None else flat
        prefix = "ytsearch" if source == "youtube" else "scsearch"

        def keep_usable(out: Outcome) -> None:
            entries = (out.data or {}).get("entries") if isinstance(out.data, dict) else None
            entries = entries or []
            out.data = [e for e in entries if e]
            out.meta["dropped"] = len(entries) - len(out.data)

        return self._run(source, "search", "%s%d:%s" % (prefix, n, q),
                         (["--flat-playlist"] if flat else []) + ["-J"],
                         cache_key=("s", source, q, n, flat), timeout=timeout, ttl=900.0, post=keep_usable)

    def download(self, url: str, dest_dir: str, *, fmt: str = DOWNLOAD_FORMAT, sort: Optional[str] = None,
                 template: str = "%(title).150B [%(id)s].%(ext)s", playlist: bool = False,
                 timeout: float = 900.0) -> Outcome:
        """Download audio.  Returns data={'files': [...]} of paths verified to sit inside dest_dir."""
        fam = host_family(url)
        if not fam:
            return Outcome.fail("unsupported_url", "URL is not an allowed youtube/soundcloud/bandcamp link")
        if "/" in template or "\\" in template or ".." in template or "\x00" in template:
            return Outcome.fail("bad_request", "output template may not contain path separators")
        dest = os.path.abspath(os.path.expanduser(dest_dir))
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError as exc:
            return Outcome.fail("disk", "cannot create %s: %s" % (dest, exc))
        if not os.access(dest, os.W_OK):
            return Outcome.fail("disk", "destination %s is not writable" % dest)
        args = ["-f", fmt] + (["-S", sort] if sort else []) + [
            "-P", dest, "-o", template, "--print", "after_move:filepath",
            "--yes-playlist" if playlist else "--no-playlist"]
        bulk = playlist and fam == "youtube"
        # An album/playlist is many videos in one process; charge the budget accordingly.
        return self._run(fam, "download", url, args, timeout=timeout, heavy=True, bulk=bulk, parse="files",
                         dest_dir=dest, priority="interactive", cost=10 if bulk else 1)

    def preview(self, url: str, dest_dir: str, timeout: float = 120.0) -> Outcome:
        """~128k copy for auditioning; deliberately not transcoded.  Refused for sources not in
        `preview_sources` (YouTube by default) *before* anything is spawned or budgeted."""
        fam = host_family(url)
        if fam and fam not in self.preview_sources:
            return Outcome.fail("preview_unsupported", "previews are disabled for %s" % fam, family=fam)
        return self.download(url, dest_dir, fmt=PREVIEW_FORMAT, sort=PREVIEW_SORT, template="%(id)s.%(ext)s",
                             timeout=timeout)

    def bandcamp_search(self, query: str, kind: str = "track", limit: int = 20, timeout: float = 8.0) -> Outcome:
        """Bandcamp has no yt-dlp search extractor; this calls its JSON autocomplete endpoint."""
        q = clean_query(query)
        filt = {"track": "t", "album": "a", "artist": "b", "any": ""}.get(kind)
        if q is None or filt is None:
            return Outcome.fail("bad_request", "empty query or unknown kind")
        key = ("bc", q, kind, limit)
        hit = self.cache.get(key)
        if hit is not None:
            return hit.copy(cached=True)
        allowed, wait = self.breaker.allow("bandcamp:search")
        if not allowed:
            return Outcome.fail("circuit_open", retryable=True, retry_after=wait, family="bandcamp")
        outcome, recorded = None, False
        try:
            for attempt in (1, 2):
                with self.pacer.slot("bandcamp"):
                    outcome = self._bandcamp_call(q, filt, limit, timeout)
                if outcome.ok:
                    self.breaker.record("bandcamp:search", ok=True)
                    recorded = True
                    break
                if outcome.code in ("rate_limited", "forbidden"):
                    self.breaker.record("bandcamp:search", ok=False, blocking=True, code=outcome.code)
                    recorded = True
                    break
                if not outcome.retryable or attempt == 2:
                    break
                self.sleep(1.0 + random.random())
        finally:
            if not recorded:
                self.breaker.record("bandcamp:search", ok=False)
        assert outcome is not None
        self._note("bandcamp", outcome)
        if outcome.ok:
            self.cache.set(key, outcome.copy(), 900.0)
        return outcome

    def _opener(self) -> "urllib.request.OpenerDirector":
        if self.proxy == "direct":
            return urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if self.proxy != "inherit":
            return urllib.request.build_opener(urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy}))
        return urllib.request.build_opener()

    def _bandcamp_call(self, q: str, filt: str, limit: int, timeout: float) -> Outcome:
        body = json.dumps({"fan_id": None, "full_page": False, "search_filter": filt, "search_text": q}).encode()
        req = urllib.request.Request(
            "https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic", data=body,
            headers={"Content-Type": "application/json",
                     "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                                   "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"})
        t0 = time.monotonic()
        try:
            with self._opener().open(req, timeout=timeout) as resp:
                raw = json.load(resp)
        except urllib.error.HTTPError as exc:
            code = {429: "rate_limited", 403: "forbidden"}.get(exc.code, "network")
            return Outcome.fail(code, "Bandcamp HTTP %d" % exc.code, retryable=code == "network", family="bandcamp")
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            text = str(reason)
            if isinstance(reason, ssl.SSLCertVerificationError) or re.search(r"CERTIFICATE_VERIFY", text):
                code = "tls_error"
            elif re.search(r"proxy|tunnel", text, _I):
                code = "proxy_error"
            elif re.search(r"Name or service|nodename|getaddrinfo|Temporary failure", text, _I):
                code = "dns_error"
            else:
                code = "network"
            return Outcome.fail(code, text[:200], retryable=code in ("network", "dns_error"), family="bandcamp")
        except ValueError:
            return Outcome.fail("bad_output", "Bandcamp returned invalid JSON", family="bandcamp")
        results = ((raw or {}).get("auto") or {}).get("results")
        if not isinstance(results, list):
            return Outcome.fail("bad_output", "Bandcamp response had no auto.results (API may have changed)",
                                family="bandcamp")
        return Outcome(True, data=self._normalize_bandcamp(results)[:max(1, min(limit, 50))],
                       elapsed=time.monotonic() - t0, family="bandcamp")

    @staticmethod
    def _normalize_bandcamp(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        kinds = {"t": "track", "a": "album", "b": "artist"}
        out = []
        for r in results:
            kind = kinds.get(r.get("type"))
            if not kind:
                continue  # e.g. fans/labels: not something we can download
            url = r.get("item_url_root") if kind == "artist" else r.get("item_url_path")
            if not url or host_family(url) != "bandcamp":
                continue
            out.append({"id": "bc:%s%s" % (r["type"], r.get("id")), "kind": kind, "source": "bandcamp",
                        "url": url, "title": r.get("name"),
                        "artist": r.get("name") if kind == "artist" else r.get("band_name"),
                        "album": r.get("album_name"), "thumbnail": r.get("img"),
                        "genre": r.get("genre_name"), "location": r.get("location")})
        return out

    # ---- introspection --------------------------------------------------------

    def capabilities(self, max_age: float = 600.0) -> Dict[str, Any]:
        """What yt-dlp can actually do on this machine, as configured by *this* runner."""
        with self._lock:
            if self._caps and time.time() - self._caps[0] < max_age:
                return self._caps[1]
        if not self.tools.ytdlp:
            return {"error": "yt-dlp not found"}
        argv = [self.tools.ytdlp] + self._base_args("youtube") + ["-v", "--simulate", "--", "data:text/plain,x"]
        _, _, err, _, _ = self._spawn(argv, 30.0)
        caps = parse_debug_header(err)
        with self._lock:
            self._caps = (time.time(), caps)
        return caps

    def cookies_status(self) -> Dict[str, Any]:
        """Is there a YouTube login, and will yt-dlp accept it?  Never exposes values."""
        self._notice_login_change("youtube")
        master = self.cookie_file()
        info: Dict[str, Any] = {"configured": bool(self.cookies), "path": master or self.cookies or self.default_cookie_path(),
                                "exists": bool(master), "auto_detected": bool(master and not self.cookies),
                                "health": dict(self._cookie_health)}
        if master:
            info["validation"] = validate_cookie_file(master)
        return info

    def status(self, deep: bool = False) -> Dict[str, Any]:
        t = self.tools
        s: Dict[str, Any] = {
            "tg_ytdlp": __version__,
            "tools": {"yt-dlp": t.ytdlp, "ffmpeg": t.ffmpeg,
                      "js_runtime": ({"name": t.js[0], "path": t.js[1], "version": t.js[2]} if t.js else None),
                      "problems": t.problems},
            "proxy_mode": redact(self.proxy), "remote_components": self.remote_components or None,
            "force_ipv4": self.force_ipv4, "preview_sources": list(self.preview_sources),
            "cookies": self.cookies_status(), "state_dir": self.state_dir,
            "state_persistent": self.state_persistent,
            "breaker": self.breaker.snapshot(), "cache": self.cache.stats(), "last": dict(self._last),
            "budget": {f: {"used": b.used(), "limit": b.limit, "window_s": int(b.window)}
                       for f, b in self.budgets.items()},
        }
        if deep:
            s["capabilities"] = self.capabilities()
        return s


# ------------------------------------------------------- the app's contract (see test/validate_contract.py)
#
# Outcome.message / .hint are for logs and /diag: they hold yt-dlp's own words.  Anything that reaches the
# phone goes through the helpers below, which use the app's coarse codes and short plain messages.

_BLOCKS = ("bot_check", "rate_limited", "circuit_open")
_UNAVAILABLE = ("drm", "no_formats", "unavailable", "not_found", "age_restricted", "private_or_login", "geo_blocked")
_UNSUPPORTED = ("unsupported_url", "preview_unsupported", "bad_request")
_NETWORK = ("network", "dns_error", "proxy_error", "tls_error", "timeout", "forbidden")

PLAIN = {  # <= 200 chars, no yt-dlp output, no file paths
    "bot_check": "YouTube is asking for a bot check, so downloads are on hold. The Mac will try again by itself.",
    "rate_limited": "YouTube is limiting requests from the Mac right now, so downloads are on hold.",
    "media_forbidden": "YouTube refused to hand over the audio (HTTP 403).",
    "budget_exhausted": "Too many YouTube checks this hour. It will work again shortly.",
    "login_expired": "YouTube asked for a bot check and the saved YouTube login on the Mac looks expired. Signing in "
                     "again on the Mac should fix it.",
    "circuit_open": "YouTube downloads are on hold after repeated blocks. The Mac will try again by itself.",
    "cookies_file_invalid": "The saved YouTube login file on the Mac is damaged. It needs signing in again on the Mac.",
    "drm": "This track is label-protected (DRM), so it can't be saved.",
    "no_formats": "Nothing downloadable here - it may be purchase-only, unreleased or geo-blocked.",
    "unavailable": "This link isn't available any more.", "not_found": "This link isn't available any more.",
    "age_restricted": "This needs a signed-in account (age-restricted).",
    "private_or_login": "This needs a signed-in account (private or members-only).",
    "geo_blocked": "This isn't available in the Mac's country.",
    "unsupported_url": "That link isn't from YouTube, SoundCloud or Bandcamp.",
    "preview_unsupported": "Previews aren't offered for this source.",
    "bad_request": "That request wasn't understood.",
    "network": "Couldn't reach the site. It will try again.", "dns_error": "Couldn't reach the site. It will try again.",
    "proxy_error": "Couldn't reach the site (a proxy is in the way).",
    "tls_error": "Couldn't reach the site securely (something is intercepting HTTPS).",
    "timeout": "The site took too long to answer. It will try again.",
    "forbidden": "The site refused the request.",
    "ffmpeg_missing": "The Mac is missing ffmpeg, which this source needs.",
    "disk": "The Mac couldn't write the file (disk full or not writable).",
    "tool_missing": "The downloader isn't installed on the Mac.",
}


def contract_code(out: Outcome) -> Optional[str]:
    """The app's coarse failure code: bot_check | unavailable | unsupported | network | other (None if ok).

    "bot_check" means "YouTube is refusing right now, hold and retry", so it is only used for YouTube; the
    same underlying blocks from another source are reported as `network` (also retried) so the app never
    tells someone YouTube is blocking them when it is Bandcamp.
    """
    if out.ok:
        return None
    if out.code in _BLOCKS:
        return "bot_check" if out.family == "youtube" else "network"
    if out.code in _UNAVAILABLE:
        return "unavailable"
    if out.code in _UNSUPPORTED:
        return "unsupported"
    if out.code in _NETWORK:
        return "network"
    return "other"


def plain_message(out: Outcome) -> str:
    if out.code in _BLOCKS and out.family == "youtube" and "cookies_invalid" in out.warnings:
        return PLAIN["login_expired"]  # name the real cause: the login, not just "a bot check"
    code = out.code
    if code in _BLOCKS and out.family != "youtube":
        code = "network"
    return PLAIN.get(code, "Something went wrong on the Mac.")


def http_status(out: Outcome) -> int:
    """A consistent HTTP status for an Outcome.  Send `Retry-After: out.retry_after` with any 503."""
    if out.ok:
        return 200
    if out.code in _BLOCKS or out.code == "budget_exhausted":
        return 503
    return {"bad_request": 400, "unsupported_url": 400, "preview_unsupported": 400, "not_found": 404,
            "unavailable": 404, "drm": 422, "no_formats": 422, "age_restricted": 422, "private_or_login": 422,
            "geo_blocked": 422, "tool_missing": 500, "disk": 507, "timeout": 504}.get(out.code, 502)


def quality_label(abr: Optional[float], acodec: Optional[str]) -> str:
    """LOSSLESS | HIGH | GOOD | OK | LOW, as the PWA badges them.  Codec matters: opus@128 > mp3@128."""
    if (acodec or "").lower().startswith(("flac", "alac", "pcm")):
        return "LOSSLESS"
    if not abr:
        return "OK"
    return "HIGH" if abr >= 160 else "GOOD" if abr >= 128 else "OK" if abr >= 96 else "LOW"


def upload_date_of(info: Dict[str, Any]) -> Optional[str]:
    """YYYYMMDD from a full extraction (`upload_date`) or a flat SoundCloud entry (`timestamp`)."""
    d = info.get("upload_date")
    if isinstance(d, str) and re.match(r"^\d{8}$", d):
        return d
    ts = info.get("timestamp") or info.get("release_timestamp")
    if isinstance(ts, (int, float)) and ts > 0:
        return time.strftime("%Y%m%d", time.gmtime(ts))
    return None


def probe_result(out: Outcome) -> Dict[str, Any]:
    """One URL's `/probe` answer, in the shape test/validate_contract.py enforces.

    A YouTube block is exactly {state: error, error: bot_check, code: bot_check, available: false}: the
    app shows "couldn't check right now" and keeps the row pickable.  `unavailable`/`unsupported` are the only
    codes that disable a row.  Everything else ("network", "other") is also "couldn't check".
    """
    if out.ok and isinstance(out.data, dict):
        audio = [f for f in (out.data.get("formats") or []) if f.get("vcodec") in (None, "none") and f.get("abr")]
        best = max(audio, key=lambda f: f["abr"]) if audio else {}
        return {"state": "resolved", "available": True, "abr": best.get("abr"), "acodec": best.get("acodec"),
                "asr": best.get("asr"), "ext": best.get("ext"),
                "filesize": best.get("filesize") or best.get("filesize_approx"),
                "upload_date": upload_date_of(out.data), "duration": out.data.get("duration"),
                "label": quality_label(best.get("abr"), best.get("acodec"))}
    code = contract_code(out) or "other"
    res: Dict[str, Any] = {"state": "error", "code": code, "error": "bot_check" if code == "bot_check" else out.code,
                           "message": plain_message(out)}
    if code in ("bot_check", "unavailable", "unsupported"):
        res["available"] = False
    if out.retry_after:
        res["retry_after"] = int(round(out.retry_after))
    return res


def pause_info(runner: "Runner", now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """The `pause` object for /probe and /status, or None.  The app models one cool-down: YouTube's."""
    runner._notice_login_change("youtube")  # a login installed since the pause began ends it (and its wording)
    snap = runner.breaker.snapshot().get("youtube")
    if not snap or not snap["open"]:
        return None
    now = time.time() if now is None else now
    cause = snap.get("last_code") or "bot_check"
    message = PLAIN["login_expired"] if (runner._cookie_health.get("state") == "expired" or snap.get("expired")) \
        else PLAIN.get(cause if cause in PLAIN else "bot_check")
    return {"code": "bot_check", "source": "youtube", "message": message,
            "since": int(snap.get("opened_at") or snap.get("last_at") or now),
            "next_try_at": int(now + snap["retry_after"])}


def job_update(out: Outcome, now: Optional[float] = None) -> Dict[str, Any]:
    """state/code/message/next_try_at/files for a finished download attempt, per the app's job contract.

    `waiting` means "will be tried again at next_try_at"; transient failures with no hint of when get a
    5 minute default.  `files` are bare names, never paths.
    """
    now = time.time() if now is None else now
    if out.ok:
        files = [os.path.basename(f) for f in (out.data or {}).get("files", [])]
        return {"state": "done", "code": None, "message": "Saved.", "next_try_at": None, "files": files}
    code = contract_code(out)
    retry = int(out.retry_after) if out.retry_after else (300 if out.retryable else 0)
    held = retry > 0 and code in ("bot_check", "network", "other")
    return {"state": "waiting" if held else "failed", "code": code, "message": plain_message(out),
            "next_try_at": int(now + retry) if held else None, "files": []}


# ----------------------------------------------------------------------------- CLI

def _main(argv: List[str]) -> int:  # pragma: no cover - thin wrapper for poking at a machine
    usage = "usage: tg_ytdlp.py status | extract URL | search youtube|soundcloud QUERY | bandcamp QUERY [kind]"
    if not argv:
        print(usage)
        return 2
    r = Runner()
    cmd = argv[0]
    if cmd == "status":
        print(json.dumps(r.status(deep=True), indent=2, default=str))
        return 0
    if cmd == "extract" and len(argv) == 2:
        out = r.extract(argv[1])
    elif cmd == "search" and len(argv) >= 3:
        out = r.search(argv[1], " ".join(argv[2:]), 5)
    elif cmd == "bandcamp" and len(argv) >= 2:
        kind = argv[-1] if argv[-1] in ("track", "album", "artist", "any") and len(argv) > 2 else "track"
        out = r.bandcamp_search(" ".join(argv[1:-1] if kind == argv[-1] and len(argv) > 2 else argv[1:]), kind, 5)
    else:
        print(usage)
        return 2
    d = out.as_dict(debug=True)
    if out.ok and isinstance(out.data, (dict, list)):
        d["data"] = "<%s: %d items>" % (type(out.data).__name__, len(out.data)) \
            if isinstance(out.data, list) else "<info: %s>" % out.data.get("title")
    print(json.dumps(d, indent=2, default=str))
    return 0 if out.ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_main(sys.argv[1:]))
