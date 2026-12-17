# device/ - hardened yt-dlp access for the webhook

Code that runs **on the machine that downloads** (the Mac mini), not in the PWA:

| File | What it is |
|---|---|
| `tg_ytdlp.py` | The access layer the webhook should call instead of spawning yt-dlp itself. Stdlib only, Python 3.9+. |
| `tg_doctor.py` | One command that diagnoses why YouTube / Bandcamp / SoundCloud access is failing, on the real machine. |
| `test_tg_ytdlp.py` | 103 offline tests (fake yt-dlp, fixtures, fake clocks) + 6 opt-in live ones (`TG_LIVE=1`). |

None of this is part of the PWA, and it isn't meant to be served: the Pages workflow builds its site from only the PWA files. (GitHub Pages may also be publishing the whole repo root as static files - see "Hosting" in the top-level README. They're inert there: nothing is executed, and the repo is public anyway.)

## Do this first

```sh
python3 device/tg_doctor.py                # as you
python3 device/tg_doctor.py --as-service   # with the environment the LaunchAgent really gives the webhook
```

Almost every failure in this project has been "works by hand, fails from the service", so run both and
compare. The doctor never prints tokens or cookie values, and it respects the circuit breaker (if YouTube is
paused it says so rather than sending another request). Paste its output back to whoever is debugging.

## What was wrong, and what is verified

Evidence tiers are stated because the part that matters most (your mini) could not be tested from where this was written.

| Problem | Cause | Status |
|---|---|---|
| YouTube formats missing / failing | yt-dlp needs a **JS runtime** (deno >= 2.3 or node >= 22) to solve YouTube's player challenges. | **Reproduced** (`No supported JavaScript runtime…`); the warning disappeared once deno was installed. |
| Same, with deno installed | A plain `pip install yt-dlp` does **not** include the challenge solver (`yt-dlp-ejs`). Needs `yt-dlp[default]`, the official binary, or `TG_REMOTE_COMPONENTS=ejs:github`. | **Reproduced** (`yt_dlp_ejs` missing); present after `yt-dlp[default]`. |
| Runtime installed but "not found" under launchd | A LaunchAgent's PATH is `/usr/bin:/bin:/usr/sbin:/sbin`. Same class as the `open -g` bug. | **Tested** with a simulated minimal PATH. `tg_ytdlp` resolves absolute paths and passes `--js-runtimes deno:/abs/path`. |
| Bandcamp intermittently refusing | Bandcamp sometimes serves a **"Client Challenge"** page; yt-dlp retries with browser impersonation, which needs `curl_cffi` (also not in a plain pip install). | Mechanism **read from yt-dlp's source**; the impersonated path **verified working**. The challenge itself did not occur from the test machine, so the exact failure on yours is unconfirmed. |
| YouTube "Sign in to confirm you're not a bot" / HTTP 429 | **IP reputation.** Not fixable in code. | **Reproduced** from a datacenter IP on every PO-token-free client; later the same machine succeeded, so it is *intermittent*. The runner stops it getting worse (below). |
| YouTube download: metadata fine, media `HTTP 403` | YouTube signs media URLs to the requesting IP; fails when extraction and download leave from different addresses. | **Reproduced only in the test sandbox**, whose egress splits them (the signed URL carried an IPv6 private address while egress was IPv4). `-4` did not help there. **Not verified on the mini**: `tg_doctor` stage 3 tests a real download. |
| Search silently missing results | yt-dlp prints failed search entries as `null` and exits 1. 9 of 10 SoundCloud results for a major-label artist were DRM-protected. | **Reproduced**; the runner returns the usable ones and reports `dropped` + reasons. |
| Hitting YouTube too hard | yt-dlp's wiki puts YouTube at ~300 videos/hour per guest session, and every check is a full request. My first PWA auto-probed up to 10 rows per search. | The PWA now checks only what a person ticks (changed by a parallel session; better than the cap of 3 I had written). The runner adds a budget as a server-side backstop. |

**Not verified at all:** anything on the mini itself; a successful YouTube *download* anywhere; the Bandcamp challenge.

## Setting up the mini

1. **A JS runtime**: `brew install deno` (or `curl -fsSL https://deno.land/install.sh | sh`).
2. **yt-dlp with its extras**, using the method it was installed with (`tg_doctor` prints the exact command):
   - official binary: `yt-dlp -U` (bundles the solver)
   - pipx: `pipx install --force 'yt-dlp[default,curl-cffi]'`
   - pip/conda: `<that-python> -m pip install -U 'yt-dlp[default,curl-cffi]'`
   - Homebrew: `brew upgrade yt-dlp`, then check the doctor; if `yt_dlp_ejs`/`curl_cffi` are missing, use one of the above.
3. **ffmpeg**: `brew install ffmpeg` (SoundCloud serves most tracks as HLS).
4. Wire in `tg_ytdlp` (below), set any `TG_*` variables in the LaunchAgent's `EnvironmentVariables`, restart the service.

## Using it from the webhook

The webhook already has its own job queue, `/status`, `/retry` and a YouTube hold (the app's Downloads tab shows them),
and I have never seen that `server.py`. So `tg_ytdlp` is meant as the **engine underneath it**, not a replacement:
call it where the webhook currently runs yt-dlp, and use the helpers to turn its answers into the contract's words.

```python
import tg_ytdlp as tg
RUNNER = tg.Runner()                      # once, at import; reads TG_* from the environment

out = RUNNER.search("soundcloud", q, 8)   # also "youtube"; Bandcamp: RUNNER.bandcamp_search(q, "album")
out = RUNNER.extract(url)                 # /probe      -> tg.probe_result(out)
out = RUNNER.preview(url, PREVIEW_DIR)    # /preview    (SoundCloud + Bandcamp only)
out = RUNNER.download(url, DEST, playlist=is_album)   # the worker -> tg.job_update(out)
tg.pause_info(RUNNER)                     # the `pause` object for /probe and /status, or None
RUNNER.status(deep=True)                  # /diag
```

`Outcome.message` and `.hint` hold yt-dlp's own words and are for logs and `/diag`. **What reaches the phone goes through
the helpers**, which follow `test/validate_contract.py` (and are tested against its real `check_job` / `check_pause` /
`check_message`): coarse codes, a plain message under 200 characters, no file paths.

| runner code(s) | app code | notes |
|---|---|---|
| `bot_check` `rate_limited` `circuit_open` (YouTube) | `bot_check` | job `waiting` with `next_try_at`; probe is exactly `{state:error, error:bot_check, code:bot_check, available:false}` |
| the same, from SoundCloud/Bandcamp | `network` | never tell someone YouTube is blocking them when it's Bandcamp |
| `drm` `no_formats` `unavailable` `not_found` `age_restricted` `private_or_login` `geo_blocked` | `unavailable` | disables the row; job `failed` |
| `unsupported_url` `preview_unsupported` `bad_request` | `unsupported` | disables the row |
| `network` `dns_error` `proxy_error` `tls_error` `timeout` `forbidden` | `network` | "couldn't check"; job `waiting` (5 min default) |
| `budget_exhausted` `media_forbidden` `ffmpeg_missing` `disk` `tool_missing` `unknown` | `other` | |

What it does for you, in order, on every call: **cache** (even while a host is paused, and concurrent identical requests share
one run) -> **circuit breaker** (fail fast with `retry_after`, persisted across restarts) -> **budget** (YouTube ~240/hour; background
work gets half so a burst can't starve a download someone asked for) -> **pacing** (min gap + jitter + concurrency cap per host)
-> **spawn** (absolute paths, `--ignore-config`, explicit `--js-runtimes`, extractors restricted so the generic extractor can't
fetch arbitrary pages, URL always after `--`, whole process group killed on timeout) -> **classify** the failure.

A bot check or 429 is **never retried** and trips the breaker after two in a row (10 min, doubling to 2 h, one trial request after
each pause). A YouTube media 403 behaves the same way. SoundCloud, Bandcamp and YouTube *search* have independent breakers.

### Error codes

`bot_check` `rate_limited` `media_forbidden` `circuit_open` `budget_exhausted` (transient: `retry_after` says when) -
`drm` `no_formats` `unavailable` `not_found` `age_restricted` `private_or_login` `geo_blocked` `unsupported_url` (permanent:
disable the row) - `tls_error` `proxy_error` `dns_error` `network` `timeout` `forbidden` (environment) - `ffmpeg_missing`
`impersonation_unavailable` `client_challenge` `disk` `tool_missing` (setup) - `bad_request` `bad_output` `unknown`.
Every code has a `hint`. `unknown` always carries yt-dlp's own last error line; it is never silent.

## Configuration (all optional)

Set these in the **LaunchAgent plist**, not your shell: the service does not read your shell's environment.

| Variable | Meaning |
|---|---|
| `TG_YTDLP`, `TG_FFMPEG` | Absolute path override (use it when several yt-dlp installs exist). |
| `TG_JS_RUNTIME` | `deno`, `node`, or `deno:/abs/path`. Versions are checked (deno >= 2.3, node >= 22). |
| `TG_REMOTE_COMPONENTS` | e.g. `ejs:github` to let yt-dlp download the challenge solver. Off by default: it executes a downloaded script (sandboxed in deno), so prefer installing `yt-dlp[default]`. |
| `TG_PROXY` | `inherit` (default), `direct` (ignore system/env proxies), or a proxy URL. |
| `TG_FORCE_IPV4` | `1` adds `--force-ipv4`. Opt-in, **untested against a real YouTube 403**. |
| `TG_PREVIEW_SOURCES` | Default `soundcloud,bandcamp`. **YouTube previews are off by design**: the media fetch is the step that fails most and an audition isn't worth a request. Re-enable only after the doctor's stage 3 passes on the mini. |
| `TG_COOKIES` | Path to a Netscape `cookies.txt` for YouTube **only** (see below). |
| `TG_STATE_DIR` | Breaker state + yt-dlp cache (default `~/Library/Application Support/travelgrabber`). |

## Cookies: a last resort, not a fix

yt-dlp's wiki says YouTube cookies are for *account-gated* content (private playlists, age-restricted, members-only), and warns that
using an account with yt-dlp risks it being banned. They are **not** the general answer to the bot check. If you still want them:

1. Use a **throwaway** Google account.
2. In a **private window**: log in, then in the *same tab* open `https://www.youtube.com/robots.txt`, export `youtube.com` cookies
   with a "cookies.txt" browser extension, then **close the window** (YouTube rotates cookies in open tabs; this keeps the export valid).
3. **Do not** use `yt-dlp --cookies-from-browser … --cookies file` to export: the wiki says it exports your regular session, not that one.
4. `chmod 600` the file, set `TG_COOKIES`, run `python3 device/tg_doctor.py --check-cookies`. It validates the format
   (header line, 7 tab-separated fields, unexpired youtube/google entries, permissions, age) without ever printing a value.

## Clearing a block

The yt-dlp FAQ: a 429 is "usually a soft block" that lifts after solving a CAPTCHA. On the downloading machine, open youtube.com in a
browser and clear any CAPTCHA, wait ~10 minutes, then `python3 device/tg_doctor.py --reset-breaker` and restart the service. If the
machine routes through a VPN, Tailscale exit node or Cloudflare WARP, YouTube sees *that* IP: `tg_doctor --ip` shows it.

## Corrections to the earlier on-device specs

Three claims in `ONDEVICE-SEARCH-SPEC.md` / the preview addendum were wrong or have changed:

- **DRM detection.** The preview addendum said DRM only surfaces at *download* time. Wrong for single extraction: `-J` on a DRM
  SoundCloud track fails immediately with `This video is DRM protected`, so `/probe` detects it without downloading (`probe_result` does).
  In a non-flat *search* those tracks come back as `null` entries instead, which is what `meta.dropped` reports.
- **SoundCloud search cost.** Non-flat is ~1.9 s + ~0.6 s per result (15 results: 10.7 s, over the 8 s per-source deadline; 8 results: 7.1 s).
  Flat is ~5 s for 15 and already includes upload timestamps, but no formats and no DRM detection. Use `n <= 8` non-flat.
- **Previews:** not offered for YouTube. And "128k" is selected with `-S abr~128`, **not** `bestaudio[abr<=128]`: yt-dlp ranks codec above
  bitrate, so a cap picks opus@74 over aac@130 and aac@96 over mp3@128 (verified against yt-dlp's real selector in the tests).

## Tests

```sh
python3 device/test_tg_ytdlp.py            # offline, ~5 s
TG_LIVE=1 python3 device/test_tg_ytdlp.py  # also hits real Bandcamp / SoundCloud / YouTube
```
Error-text fixtures are marked `CAPTURED` (copied from a real run) or `DERIVED` (taken from yt-dlp's source because it couldn't be provoked).
