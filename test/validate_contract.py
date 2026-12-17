#!/usr/bin/env python3
"""Check a REAL webhook against the API contract the PWA expects.

Run this on the mini (or anywhere that can reach the tunnel) once /search exists.
It reports field-by-field conformance, so the two halves can't drift apart silently
— a missing `quality.state` or a renamed `hidden_by_filter` makes the UI render
nothing, with no error in the browser console.

Stdlib only. Never prints the token.

    python3 test/validate_contract.py https://downie.sunhouse.media "boards of canada"
    TG_TOKEN=... python3 test/validate_contract.py http://127.0.0.1:8896 roygbiv
    TG_TOKEN=... python3 test/validate_contract.py http://127.0.0.1:8896 --status-only

--status-only checks /health, /status and /retry and skips /search and /probe, so the Mac
makes no request to YouTube, SoundCloud or Bandcamp. The /retry checks only use an id that
doesn't exist and a missing token, so nothing is ever re-queued.

Exit code 0 = conforms, 1 = problems found.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
STATUS_ONLY = "--status-only" in sys.argv
BASE = (ARGS[0] if ARGS else "http://127.0.0.1:8896").rstrip("/")
QUERY = ARGS[1] if len(ARGS) > 1 else "boards of canada roygbiv"
TOKEN = os.environ.get("TG_TOKEN", "")

STATES = ("queued", "downloading", "waiting", "done", "failed")
CODES = (None, "bot_check", "unavailable", "unsupported", "network", "already_have", "other")
JOB_SOURCES = ("youtube", "soundcloud", "bandcamp", "other")

problems, notes = [], []


def bad(msg):
    problems.append(msg)


def ok(msg):
    notes.append(msg)


def call(path, payload=None, timeout=40):
    url = BASE + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data)
    if TOKEN:
        req.add_header("Authorization", "Bearer " + TOKEN)
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.load(r)


def raw(path, method="GET", payload=None, auth=True):
    """Like call(), but hands back error statuses and headers instead of raising."""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if auth and TOKEN:
        req.add_header("Authorization", "Bearer " + TOKEN)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            status, headers, text = r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        status, headers, text = e.code, e.headers, e.read()
    try:
        body = json.loads(text) if text else None
    except ValueError:
        body = None
    return status, headers, body


def is_time(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def check_message(where, text):
    """Messages go straight onto a phone screen: plain words, no internals."""
    if text is None:
        return
    if not isinstance(text, str):
        bad(f"{where}: must be a string")
        return
    if TOKEN and TOKEN in text:
        bad(f"{where}: contains the TOKEN")
    if any(s in text for s in ("Traceback", "ERROR:", "/opt/", "/Users/", "/Volumes/")):
        bad(f"{where}: looks like raw yt-dlp output or a file path")
    if len(text) > 200:
        bad(f"{where}: {len(text)} characters — too long for a phone")


def check_pause(where, p):
    if p is None:
        return
    if not isinstance(p, dict):
        bad(f"{where}: must be an object or null")
        return
    for f in ("code", "source", "message"):
        if not isinstance(p.get(f), str):
            bad(f"{where}.{f}: missing or not a string")
    for f in ("since", "next_try_at"):
        if not is_time(p.get(f)):
            bad(f"{where}.{f}: must be epoch seconds — the app shows when it will try again")
    check_message(where + ".message", p.get("message"))


def check_job(i, j):
    where = f"jobs[{i}]"
    if not isinstance(j, dict):
        bad(f"{where}: not an object")
        return
    for f in ("id", "url", "source", "title", "state", "code", "message",
              "added_at", "updated_at", "attempts", "files"):
        if f not in j:
            bad(f"{where}: missing field '{f}'")
    if not (isinstance(j.get("id"), str) and j.get("id")):
        bad(f"{where}.id: must be a non-empty string (Retry sends it back)")
    if j.get("source") not in JOB_SOURCES:
        bad(f"{where}.source={j.get('source')!r} — must be {'|'.join(JOB_SOURCES)}")
    if j.get("state") not in STATES:
        bad(f"{where}.state={j.get('state')!r} — must be {'|'.join(STATES)}")
    if j.get("code") not in CODES:
        bad(f"{where}.code={j.get('code')!r} is not in the contract")
    if j.get("code") == "already_have" and j.get("state") != "done":
        bad(f"{where}: already_have must have state done")
    if j.get("title") is not None and not isinstance(j.get("title"), str):
        bad(f"{where}.title: must be a string or null")
    for f in ("added_at", "updated_at"):
        if not is_time(j.get(f)):
            bad(f"{where}.{f}: must be epoch seconds")
    if j.get("next_try_at") is not None and not is_time(j.get("next_try_at")):
        bad(f"{where}.next_try_at: must be epoch seconds when present")
    files = j.get("files")
    if not isinstance(files, list) or any(not isinstance(x, str) or "/" in x for x in files):
        bad(f"{where}.files: must be a list of file names without folders")
    check_message(where + ".message", j.get("message"))


def check_status_api():
    """GET /status and POST /retry. Never re-queues anything."""
    for path in ("/status", "/retry"):
        status, headers, _ = raw(path, "OPTIONS", auth=False)
        if status != 204:
            bad(f"OPTIONS {path}: {status}, must be 204 or the browser blocks the call")
        elif "authorization" not in (headers.get("Access-Control-Allow-Headers") or "").lower():
            bad(f"OPTIONS {path}: Access-Control-Allow-Headers must allow Authorization")
        else:
            ok(f"OPTIONS {path} 204")

    status, _, _ = raw("/status", auth=False)
    ok("/status without a token is refused") if status == 401 else bad(f"/status without a token: {status}, want 401")
    status, _, _ = raw("/retry", "POST", {"id": "validator-no-such-job"}, auth=False)
    ok("/retry without a token is refused") if status == 401 else bad(f"/retry without a token: {status}, want 401")
    if not TOKEN:
        bad("TG_TOKEN not set — cannot check the contents of /status")
        return

    status, headers, body = raw("/status")
    if status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
        bad(f"/status: {status}, want 200 with ok:true")
        return
    if not headers.get("Access-Control-Allow-Origin"):
        bad("/status: no Access-Control-Allow-Origin header")
    worker = body.get("worker")
    if not isinstance(worker, dict) or not isinstance(worker.get("alive"), bool):
        bad("/status.worker.alive must be true or false")
    if "pause" not in body:
        bad("/status: 'pause' key missing (null when not paused)")
    check_pause("/status.pause", body.get("pause"))
    jobs = body.get("jobs")
    if not isinstance(jobs, list):
        bad("/status.jobs must be a list")
        return
    if len(jobs) > 50:
        bad(f"/status: {len(jobs)} jobs, at most 50")
    for i, j in enumerate(jobs):
        check_job(i, j)
    times = [j.get("added_at") for j in jobs if isinstance(j, dict) and is_time(j.get("added_at"))]
    if times != sorted(times, reverse=True):
        bad("/status.jobs must be newest added_at first")
    ok(f"/status {len(jobs)} job(s), worker alive={worker.get('alive') if isinstance(worker, dict) else '?'}")

    status, _, _ = raw("/retry", "POST", {"id": "validator-no-such-job"})
    ok("/retry unknown id is 404") if status == 404 else bad(f"/retry unknown id: {status}, want 404")


def check_result(i, r):
    """One search result must carry everything a row needs to render."""
    where = f"results[{i}]"
    for f in ("id", "source", "url", "title", "quality"):
        if f not in r:
            bad(f"{where}: missing required field '{f}'")
    if r.get("source") not in ("youtube", "soundcloud", "bandcamp"):
        bad(f"{where}: source={r.get('source')!r} — must be youtube|soundcloud|bandcamp "
            "(the UI keys its colour pill off this)")
    if not str(r.get("url", "")).startswith("http"):
        bad(f"{where}: url is not http(s)")

    kind = r.get("kind", "track")
    if kind not in ("track", "album", "artist"):
        bad(f"{where}.kind={kind!r} — must be track|album|artist (omit for a plain track)")
    if kind == "album" and not r.get("track_count"):
        ok(f"{where}: album with no track_count — the row will just say 'album'")
    # An artist is a browse target, not a download; the client renders it unselectable
    # and quality is meaningless for it.
    if kind == "artist":
        return

    q = r.get("quality")
    if not isinstance(q, dict):
        bad(f"{where}.quality: must be an object, got {type(q).__name__}")
        return
    state = q.get("state")
    if state not in ("unprobed", "resolved", "unavailable"):
        bad(f"{where}.quality.state={state!r} — must be unprobed|resolved|unavailable")
    if state == "resolved":
        if q.get("abr") is None:
            bad(f"{where}.quality: state=resolved but abr is null — the badge needs a number")
        if not q.get("label"):
            bad(f"{where}.quality: state=resolved but no label "
                "(LOSSLESS|HIGH|GOOD|OK|LOW)")
    # A row that can't be downloaded must say so, or the user queues a dead link.
    if state == "unavailable" and r.get("available") is not False:
        bad(f"{where}: quality.state=unavailable but available is not false — "
            "the row won't be disabled in the UI")


def main():
    print(f"→ {BASE}   query={QUERY!r}   token={'set' if TOKEN else 'NOT SET'}\n")

    # 1. health
    features = []
    try:
        st, h = call("/health")
        ok(f"/health {st} backend={h.get('backend')}")
        if h.get("service") != "downie-webhook":
            bad("/health: service must be 'downie-webhook' (the app and the watchdog check it)")
        features = h.get("features") or []
    except Exception as e:
        bad(f"/health failed: {type(e).__name__}: {e}")

    has_status = "status" in features
    if has_status:
        try:
            check_status_api()
        except Exception as e:
            bad(f"/status checks failed: {type(e).__name__}: {e}")
    elif STATUS_ONLY:
        bad("/health features has no 'status' — the app hides its downloads panel")
    else:
        ok("no 'status' feature (older server) — the app hides its downloads panel")
    for feature, what in (("preview", "play buttons"), ("search-types", "artist/album chips")):
        if feature not in features:
            ok(f"no '{feature}' feature — the app hides its {what}")
    if STATUS_ONLY:
        return report()

    # 2. search
    qs = urllib.parse.urlencode({"q": QUERY, "sources": "youtube,soundcloud,bandcamp",
                                 "strict": "1", "limit": "20"})
    try:
        st, s = call("/search?" + qs)
    except urllib.error.HTTPError as e:
        bad(f"/search HTTP {e.code} — {'no /search endpoint yet' if e.code == 404 else e.reason}")
        return report()
    except Exception as e:
        bad(f"/search failed: {type(e).__name__}: {e}")
        return report()

    ok(f"/search {st} in {s.get('took_ms', '?')}ms")

    if "results" not in s:
        bad("/search: no 'results' key — the PWA reads data.results")
    if "sources" not in s:
        bad("/search: no 'sources' key — per-source status drives the status strip "
            "and the hidden-by-filter banner")

    if has_status:
        if "pause" not in s:
            bad("/search: 'pause' key missing (null when not paused)")
        check_pause("/search.pause", s.get("pause"))

    srcs = s.get("sources", {})
    if isinstance(srcs, dict):
        for name, meta in srcs.items():
            if not isinstance(meta, dict):
                bad(f"sources.{name}: must be an object")
                continue
            if meta.get("status") not in ("ok", "degraded", "error", "unsupported"):
                bad(f"sources.{name}.status={meta.get('status')!r} — "
                    "must be ok|degraded|error|unsupported")
            # Only meaningful for a source that actually ran; a degraded/errored
            # source has no filtered count to report, and the client tolerates that.
            if meta.get("status") == "ok" and "hidden_by_filter" not in meta:
                bad(f"sources.{name}: status=ok but no 'hidden_by_filter' — without it "
                    "the user can't escape over-filtering")
            else:
                ok(f"sources.{name}: {meta.get('status')} "
                   f"count={meta.get('count')} hidden={meta.get('hidden_by_filter')}")

    results = s.get("results") or []
    ok(f"{len(results)} results returned")
    if not results:
        bad("/search returned zero results — can't validate row shape "
            "(try a broader query, or strict=0)")
    for i, r in enumerate(results[:10]):
        check_result(i, r)

    # 3. probe — only meaningful if something came back unprobed
    unprobed = [r["url"] for r in results
                if isinstance(r.get("quality"), dict) and r["quality"].get("state") == "unprobed"]
    if unprobed:
        try:
            # One is enough to prove the shape; every check is a real request to the source.
            st, p = call("/probe", {"urls": unprobed[:1]}, timeout=90)
            if has_status:
                if "pause" not in p:
                    bad("/probe: 'pause' key missing (null when not paused)")
                check_pause("/probe.pause", p.get("pause"))
            got = p.get("results")
            if not isinstance(got, dict):
                bad("/probe: expected {'results': {url: {...}}}")
            else:
                ok(f"/probe {st} answered {len(got)}/{len(unprobed[:1])}")
                for u, v in got.items():
                    if v.get("error") == "bot_check" or v.get("code") == "bot_check":
                        if (v.get("state"), v.get("error"), v.get("code"), v.get("available")) != \
                                ("error", "bot_check", "bot_check", False):
                            bad(f"/probe[{u}]: a blocked check must be state=error, error=code=bot_check, "
                                "available=false")
                        check_message(f"/probe[{u}].message", v.get("message"))
                        ok(f"/probe[{u}]: blocked right now (bot_check) — shown as 'couldn't check'")
                    if has_status and v.get("state") == "error":
                        # only unavailable / unsupported disable a row, so the code has to be there
                        if v.get("code") not in ("unavailable", "unsupported", "network", "bot_check", "other"):
                            bad(f"/probe[{u}]: failure code={v.get('code')!r} — must be "
                                "unavailable|unsupported|network|bot_check|other")
                        if not v.get("message"):
                            bad(f"/probe[{u}]: failure without a plain message")
                        check_message(f"/probe[{u}].message", v.get("message"))
                    if v.get("state") == "resolved" and v.get("abr") is None:
                        bad(f"/probe[{u}]: resolved but abr is null")
                    if v.get("state") == "resolved" and not v.get("upload_date"):
                        bad(f"/probe[{u}]: resolved but no upload_date — "
                            "YouTube flat search has none, so the probe must supply it")
        except urllib.error.HTTPError as e:
            bad(f"/probe HTTP {e.code}" + (" — endpoint not implemented" if e.code == 404 else ""))
        except Exception as e:
            bad(f"/probe failed: {type(e).__name__}: {e}")
    else:
        ok("no unprobed rows — nothing to probe (expected if only SoundCloud returned)")

    report()


def report():
    print("\n".join("  ok    " + n for n in notes))
    if problems:
        print()
        print("\n".join("  PROBLEM  " + p for p in problems))
        print(f"\n{len(problems)} problem(s) — the PWA may render incorrectly.")
        sys.exit(1)
    print("\nContract OK — the PWA should render this correctly.")
    sys.exit(0)


if __name__ == "__main__":
    main()
