#!/usr/bin/env python3
"""Mock of the on-device webhook — an executable version of the API contract.

Serves the PWA from the repo root AND implements /health, /search, /probe, /add,
/status and /retry with representative fixtures, so the front end can be developed and
tested without the Mac mini. The fixtures deliberately include the awkward cases:

  - a YouTube row that arrives "unprobed" (no bitrate, no upload_date)
  - a SoundCloud row that arrives fully "resolved" (SoundCloud is cheap to extract)
  - a paywalled 30s preview that must render disabled and be unselectable
  - a title containing an XSS payload, which must render as literal text
  - a "degraded" source, which must not blank out the results that did arrive
  - hidden_by_filter > 0, which drives the "show them" escape hatch

Usage:  python3 test/mock-webhook.py [port] [--demo] [--old]      (default port 8899)
  --demo  start with one download in every state and a YouTube pause
  --old   behave like a server from before /status (no downloads panel in the app)
Then open http://127.0.0.1:8899/ and set the webhook URL to the same origin.
Any token works except "wrong".

Test control (mock only): POST /__mock {"reset": true, "features": [...], "jobs": [...],
"pause": {...}|null, "worker": {...}, "probe": "ok"|"bot_check"|"timeout",
"retry_after": seconds|null, "retry_source": "youtube", "status_code": 500|null,
"results": [...]|null, "sources": {...}|null}; GET /__mock returns the state and a log of the
API calls received. A /probe URL containing private-video, bad-link, net-down or odd-fail gets
that classified failure; retry_after makes retries of retry_source answer 429.
"""
import json
import os
import re
import sys
import time
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
PORT = int(ARGS[0]) if ARGS else 8899

OLD_FEATURES = ["search", "probe", "diag", "multi-add"]          # what the mini ran before /status
NEW_FEATURES = OLD_FEATURES + ["status", "preview", "search-types"]
ALLOWED_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
                 "youtu.be", "soundcloud.com", "m.soundcloud.com", "on.soundcloud.com", "bandcamp.com")
BOT_MESSAGE = "YouTube asked for a sign-in to prove this isn't a bot."
# URL marker -> (code, message) for a classified /probe failure
PROBE_FAILS = {"private-video": ("unavailable", "This one is private."),
               "bad-link": ("unsupported", "That link isn't something the grabber can download."),
               "net-down": ("network", "Couldn't reach the site."),
               "odd-fail": ("other", "Something went wrong with this download.")}
NOT_RETRYABLE = ("unavailable", "unsupported", "already_have")
MAX_RETRY = 25

RESULTS = [
    {"id": "yt:a1", "source": "youtube", "url": "https://www.youtube.com/watch?v=a1",
     "title": "Boards of Canada - Roygbiv (Official Audio)", "artist": "Boards of Canada",
     "uploader": "Warp Records", "channel_verified": True, "duration": 154, "thumbnail": "",
     "upload_date": None, "view_count": 812344,
     "quality": {"state": "unprobed", "abr": None, "acodec": None, "label": None},
     "score": 78, "reasons": ["title:+official audio", "channel:verified"], "available": True},

    {"id": "sc:b2", "source": "soundcloud", "url": "https://soundcloud.com/x/roygbiv",
     "title": "Roygbiv (slowed)", "artist": "A", "uploader": "A", "duration": 245,
     "thumbnail": "", "upload_date": "20180527", "view_count": 1201,
     "quality": {"state": "resolved", "abr": 160, "acodec": "mp4a.40.2", "label": "HIGH"},
     "score": 40, "reasons": [], "available": True},

    # Paywalled preview: yt-dlp exposes it as *_preview formats with a 30s duration.
    {"id": "sc:c3", "source": "soundcloud", "url": "https://soundcloud.com/x/preview",
     "title": "Roygbiv (paywalled preview)", "artist": "Warp", "uploader": "Warp", "duration": 30,
     "thumbnail": "", "upload_date": "20160520", "view_count": 99,
     "quality": {"state": "unavailable", "abr": 128, "acodec": "mp3", "label": None},
     "score": 10, "reasons": ["format:_preview"], "available": False},

    # Titles come from third-party APIs — the client must escape, never execute.
    {"id": "bc:d4", "source": "bandcamp", "url": "https://artist.bandcamp.com/track/roygbiv",
     "title": "Roygbiv <script>alert(1)</script>", "artist": "Indie Act", "uploader": "Indie Act",
     "duration": 200, "thumbnail": "", "upload_date": None, "view_count": None,
     "quality": {"state": "unprobed", "abr": None, "acodec": None, "label": None},
     "score": 55, "reasons": [], "available": True},
]

SOURCES = {
    "youtube":    {"status": "ok", "count": 1, "hidden_by_filter": 9},
    "soundcloud": {"status": "ok", "count": 2, "hidden_by_filter": 0},
    "bandcamp":   {"status": "degraded", "count": 1, "error": "timeout"},
}

# type=album / type=artist. SoundCloud genuinely cannot search either (no set or user
# search extractor), so it reports "unsupported" rather than silently returning nothing.
ALBUMS = [
    {"id": "bc:alb1", "kind": "album", "source": "bandcamp",
     "url": "https://boardsofcanada.bandcamp.com/album/geogaddi",
     "title": "Geogaddi", "artist": "Boards of Canada", "uploader": "Boards of Canada",
     "track_count": 23, "duration": None, "thumbnail": "", "upload_date": "20020218",
     "quality": {"state": "unprobed", "abr": None, "acodec": None, "label": None},
     "reasons": [], "available": True},
    {"id": "yt:alb2", "kind": "album", "source": "youtube",
     "url": "https://www.youtube.com/playlist?list=PLxA687tYuMWh",
     "title": "Boards of Canada - Inferno (Full Album)", "artist": "Boards of Canada",
     "uploader": "Warp", "track_count": 12, "duration": None, "thumbnail": "",
     "upload_date": None,
     "quality": {"state": "unprobed", "abr": None, "acodec": None, "label": None},
     "reasons": ["playlist:full album"], "available": True},
]

ARTISTS = [
    {"id": "bc:art1", "kind": "artist", "source": "bandcamp",
     "url": "https://boardsofcanada.bandcamp.com",
     "title": "Boards of Canada", "artist": "Boards of Canada", "uploader": None,
     "genre": "electronic", "location": "Scotland", "duration": None, "thumbnail": "",
     "upload_date": None, "quality": {"state": "unprobed"}, "reasons": [], "available": True},
]

ALT_SOURCES = {
    "youtube":    {"status": "ok", "count": 1, "hidden_by_filter": 2},
    "bandcamp":   {"status": "ok", "count": 1, "hidden_by_filter": 0},
    "soundcloud": {"status": "unsupported", "count": 0,
                   "error": "SoundCloud has no album/artist search"},
}


def _make_wav(seconds=6, rate=8000):
    """A real, playable WAV so the <audio> element genuinely decodes something."""
    import io
    import math
    import struct
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(
            struct.pack("<h", int(9000 * math.sin(2 * math.pi * 440 * i / rate)))
            for i in range(rate * seconds)))
    return buf.getvalue()


PREVIEW_AUDIO = _make_wav()
PREVIEWS = {}          # id -> source url


def source_of(url):
    host = urllib.parse.urlsplit(url).netloc.lower().split(":")[0]
    if host.endswith("youtube.com") or host == "youtu.be":
        return "youtube"
    if host.endswith("soundcloud.com"):
        return "soundcloud"
    if host.endswith("bandcamp.com"):
        return "bandcamp"
    return "other"


def host_allowed(url):
    host = urllib.parse.urlsplit(url).netloc.lower().split(":")[0]
    return host in ALLOWED_HOSTS or host.endswith(".bandcamp.com")


def job(n, url, state, code=None, message=None, title=None, files=None, age=0):
    now = int(time.time()) - age
    return {"id": f"{now}000-{n:08x}", "url": url, "source": source_of(url), "title": title,
            "state": state, "code": code, "message": message, "added_at": now,
            "updated_at": now, "attempts": 0 if state == "queued" else 1, "files": files or []}


def make_pause(minutes=42):
    now = int(time.time())
    return {"code": "bot_check", "source": "youtube", "message": BOT_MESSAGE,
            "since": now - 600, "next_try_at": now + minutes * 60}


def demo_jobs():
    yt = "https://www.youtube.com/watch?v="
    return [
        job(1, yt + "queued00001", "queued", age=20),
        job(2, "https://soundcloud.com/x/moving", "downloading", title="Olson", age=60),
        job(3, yt + "held0000001", "waiting", "bot_check", BOT_MESSAGE, "Dayvan Cowboy", age=300),
        job(4, "https://artist.bandcamp.com/track/roygbiv", "done", message="Added to your music.",
            title="Roygbiv", files=["Roygbiv.mp3"], age=900),
        job(5, yt + "have0000001", "done", "already_have", "You already downloaded this one.",
            "Aquarius", age=1800),
        job(6, yt + "gone0000001", "failed", "unavailable", "That video isn't available.", age=3600),
        job(7, "https://soundcloud.com/x/broken", "failed", "network",
            "The Mac had a network problem.", "Kid for Today", age=7200),
    ]


STATE, LOG = {}, []


def reset(old=False, demo=False):
    STATE.clear()
    STATE.update({"features": list(OLD_FEATURES if old else NEW_FEATURES),
                  "jobs": demo_jobs() if demo else [], "pause": make_pause() if demo else None,
                  "worker": {"alive": True, "seen_at": int(time.time())},
                  "probe": "ok", "retry_after": None, "retry_source": "youtube",
                  "status_code": None, "next": 100,
                  "results": None, "sources": None})
    LOG.clear()


reset(old="--old" in sys.argv, demo="--demo" in sys.argv)


def has(feature):
    return feature in STATE["features"]


def probe_result(url):
    """One /probe answer, including the "could not check" shapes."""
    mode = STATE["probe"]
    paused = STATE["pause"] and source_of(url) == "youtube"
    if source_of(url) == "youtube" and (mode == "bot_check" or paused):
        if has("status"):
            STATE["pause"] = STATE["pause"] or make_pause(60)
            return {"state": "error", "error": "bot_check", "code": "bot_check",
                    "available": False, "message": BOT_MESSAGE}
        # An older server passes yt-dlp's own words through.
        return {"state": "error", "available": False,
                "error": "ERROR: [youtube] a1: Sign in to confirm you\u2019re not a bot. Use --cookies"}
    # A newer server says what kind of failure it was; an older one only has yt-dlp's words.
    classed = lambda code, message: {"code": code, "message": message} if has("status") else {}
    if mode == "timeout":
        return {"state": "error", "error": "timeout", "available": False,
                **classed("network", "Couldn't reach the site.")}
    for marker, (code, message) in PROBE_FAILS.items():
        if marker in url:
            return {"state": "error", "error": "ERROR: [mock] " + message, "available": False,
                    **classed(code, message)}
    if "preview-only" in url:
        return {"state": "resolved", "abr": 128, "acodec": "mp3", "upload_date": "20160520",
                "label": "GOOD", "available": False, "error": "preview_only"}
    return {"state": "resolved", "abr": 129.5, "acodec": "opus", "asr": 48000,
            "ext": "webm", "upload_date": "20020122", "label": "GOOD", "available": True}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=ROOT, **k)

    def _serve_preview(self, pid):
        """Range-capable audio delivery — the client seeks, so 206 must work."""
        if pid not in PREVIEWS:
            return self._json({"ok": False, "error": "unknown preview"}, 404)
        data = PREVIEW_AUDIO
        rng = self.headers.get("Range")
        start, end = 0, len(data) - 1
        code = 200
        if rng and rng.startswith("bytes="):
            part = rng[6:].split("-")
            if part[0]:
                start = int(part[0])
            if len(part) > 1 and part[1]:
                end = min(int(part[1]), end)
            code = 206
        chunk = data[start:end + 1]
        self.send_response(code)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self._cors()
        self.send_header("Content-Length", str(len(chunk)))
        self.end_headers()
        self.wfile.write(chunk)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._cors()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # /probe and /add send JSON, which triggers a CORS preflight. Unhandled, it fails
    # silently in the browser — answer OPTIONS on every route.
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def _authed(self):
        auth = self.headers.get("Authorization", "")
        return auth.startswith("Bearer ") and auth[7:].strip() not in ("", "wrong")

    def _unauthorized(self):
        return self._json({"ok": False, "error": "unauthorized"}, 401)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path == "/__mock":
            return self._json({"state": STATE, "log": LOG})
        if path == "/health":
            return self._json({"ok": True, "service": "downie-webhook", "backend": "ytdlp",
                               "features": STATE["features"]})
        if path.startswith("/preview/"):
            return self._serve_preview(urllib.parse.unquote(path.split("/preview/", 1)[1]))
        if path == "/status":
            LOG.append({"method": "GET", "path": path})
            if not has("status"):
                return self._json({"ok": False, "error": "not found"}, 404)
            if not self._authed():
                return self._unauthorized()
            if STATE["status_code"]:
                return self._json({"ok": False, "error": "mock failure"}, STATE["status_code"])
            jobs = sorted(STATE["jobs"], key=lambda j: j.get("added_at", 0), reverse=True)[:50]
            return self._json({"ok": True, "worker": STATE["worker"], "pause": STATE["pause"], "jobs": jobs})
        if path == "/search":
            qs = urllib.parse.parse_qs(parts.query)
            if not self._authed():
                return self._unauthorized()
            q = (qs.get("q") or [""])[0].strip()
            if not q:
                return self._json({"ok": False, "error": "bad_query"}, 400)
            LOG.append({"method": "GET", "path": path, "query": parts.query})
            kind = (qs.get("type") or ["any"])[0] if has("search-types") else "any"
            if kind == "album":
                body = {"query": q, "took_ms": 2100, "sources": ALT_SOURCES, "results": ALBUMS}
            elif kind == "artist":
                body = {"query": q, "took_ms": 900, "sources": ALT_SOURCES, "results": ARTISTS}
            else:
                body = {"query": q, "took_ms": 4120, "sources": STATE["sources"] or SOURCES,
                        "results": RESULTS if STATE["results"] is None else STATE["results"]}
            if has("status"):
                body = dict(body, pause=STATE["pause"])
            return self._json(body)
        return super().do_GET()

    def do_POST(self):
        try:
            data = self._body()
        except ValueError:
            return self._json({"ok": False, "error": "bad json"}, 400)
        path = urllib.parse.urlsplit(self.path).path

        if path == "/__mock":
            if data.pop("reset", False):
                reset()
            STATE.update(data)
            return self._json({"ok": True})

        LOG.append({"method": "POST", "path": path, "body": data})
        if not self._authed():
            return self._unauthorized()

        if path == "/probe":
            results = {u: probe_result(u) for u in data.get("urls", [])[:10]}
            body = {"results": results}
            if has("status"):
                body["pause"] = STATE["pause"]
            return self._json(body)

        if path == "/preview" and has("preview"):
            u = data.get("url", "")
            if source_of(u) == "youtube":  # server contract: previews are not offered for YouTube
                return self._json({"ok": False, "error": "preview_unsupported"}, 400)
            pid = "pv" + str(abs(hash(u)) % 10**12)
            PREVIEWS[pid] = u
            return self._json({"id": pid, "expires_in": 3600,
                               "content_type": "audio/wav", "abr": 128})

        if path == "/add":
            # Accept both the legacy single-url form and the batch form.
            single = not isinstance(data.get("urls"), list)
            urls = ([data["url"]] if data.get("url") else []) if single else data["urls"]
            urls = [u.strip() for u in urls if isinstance(u, str) and u.strip()][:25]
            if not urls:
                return self._json({"ok": False, "error": "url must be a valid http(s) link"}, 400)
            items, queued = [], 0
            for u in urls:
                if not re.match(r"^https?://\S+$", u, re.I):
                    items.append({"url": u, "ok": False, "error": "invalid_url"})
                    continue
                if not host_allowed(u):
                    items.append({"url": u, "ok": False, "error": "unsupported_url"})
                    continue
                STATE["next"] += 1
                new = job(STATE["next"], u, "queued")
                if has("status"):
                    STATE["jobs"].append(new)
                items.append({"url": u, "ok": True, "id": new["id"]})
                queued += 1
            body = {"ok": queued > 0, "queued": queued, "items": items}
            if has("status") and single and queued:
                body["id"] = items[0]["id"]
            return self._json(body)

        if path == "/retry" and has("status"):
            now = int(time.time())
            every = data.get("all_failed") is True
            failed = [j for j in STATE["jobs"] if j["state"] == "failed"]
            if every:
                chosen = [j for j in failed if j["code"] not in NOT_RETRYABLE][:MAX_RETRY]
            elif data.get("id"):
                chosen = [j for j in STATE["jobs"] if j["id"] == data["id"]]
                if not chosen:
                    return self._json({"ok": False, "error": "unknown id"}, 404)
                if chosen[0]["state"] not in ("failed", "waiting"):
                    return self._json({"ok": False, "error": "not retryable"}, 409)
            else:
                return self._json({"ok": False, "error": "id or all_failed required"}, 400)
            eligible = [j for j in chosen
                        if not (STATE["retry_after"] and j["source"] == STATE["retry_source"])]
            if chosen and not eligible:
                return self._json({"ok": False, "error": "Still paused.",
                                   "retry_after": STATE["retry_after"]}, 429)
            for j in eligible:
                j.update(state="queued", code=None, message=None, updated_at=now)
            body = {"ok": True, "retried": len(eligible)}
            if every:
                body["skipped"] = len(failed) - len(eligible)
            return self._json(body)

        return self._json({"ok": False, "error": "not found"}, 404)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"mock webhook + PWA on http://127.0.0.1:{PORT}/  (serving {ROOT})")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
