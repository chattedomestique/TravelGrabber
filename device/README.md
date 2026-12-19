# device/ - hardened yt-dlp access for the webhook

Code that runs **on the machine that downloads** (the Mac mini), not in the PWA:

| File | What it is |
|---|---|
| `tg_ytdlp.py` | The access layer the webhook should call instead of spawning yt-dlp itself. Stdlib only, Python 3.9+. |
| `tg_doctor.py` | One command that diagnoses why YouTube / Bandcamp / SoundCloud access is failing, on the real machine. |
| `tg_login.py` | **Signs in to YouTube** (see below): a throwaway browser profile, you sign in, it saves the login safely. |
| `test_tg_ytdlp.py` | About 190 offline tests (fake yt-dlp, fixtures, fake clocks) + 6 opt-in live ones (`TG_LIVE=1`). |
| `test_tg_login.py` | About 120 tests, including a real headless Chromium driven through a simulated sign-in, and killing the tool with SIGTERM/SIGHUP/Ctrl-C mid-way (+ 1 opt-in live). |

None of this is part of the PWA, and it isn't meant to be served: the Pages workflow builds its site from only the PWA files. (GitHub Pages may also be publishing the whole repo root as static files - see "Hosting" in the top-level README. They're inert there: nothing is executed, and the repo is public anyway.)

## Do this first

```sh
python3 device/tg_doctor.py                # as you
python3 device/tg_doctor.py --as-service   # with the environment the LaunchAgent really gives the webhook
```

Almost every failure in this project has been "works by hand, fails from the service", so run both and
compare. The doctor never prints tokens or cookie values, and it respects the circuit breaker (if YouTube is
paused it says so and sends **no yt-dlp request to YouTube**, a search included; its plain DNS/TLS reachability checks still connect to the host).
Paste its output back to whoever is debugging.

## What was wrong, and what is verified

Evidence tiers are stated because the part that matters most (your mini) could not be tested from where this was written.

| Problem | Cause | Status |
|---|---|---|
| YouTube formats missing / failing | yt-dlp needs a **JS runtime** (deno >= 2.3 or node >= 22) to solve YouTube's player challenges. | **Reproduced** (`No supported JavaScript runtime…`); the warning disappeared once deno was installed. |
| Same, with deno installed | A plain `pip install yt-dlp` does **not** include the challenge solver (`yt-dlp-ejs`). Needs `yt-dlp[default]`, the official binary, or `TG_REMOTE_COMPONENTS=ejs:github`. | **Reproduced** (`yt_dlp_ejs` missing); present after `yt-dlp[default]`. |
| Runtime installed but "not found" under launchd | A LaunchAgent's PATH is `/usr/bin:/bin:/usr/sbin:/sbin`. Same class as the `open -g` bug. | **Tested** with a simulated minimal PATH. `tg_ytdlp` resolves absolute paths and passes `--js-runtimes deno:/abs/path`. |
| Bandcamp intermittently refusing | Bandcamp sometimes serves a **"Client Challenge"** page; yt-dlp retries with browser impersonation, which needs `curl_cffi` (also not in a plain pip install). | Mechanism **read from yt-dlp's source**; the impersonated path **verified working**. The challenge itself did not occur from the test machine, so the exact failure on yours is unconfirmed. |
| YouTube "Sign in to confirm you're not a bot" / HTTP 429 | **IP reputation.** Code can't change that; signing in (below) is the supported way past it, and the runner stops it getting worse. | **Reproduced** from a datacenter IP on every PO-token-free client; later the same machine succeeded, so it is *intermittent*. Whether a login clears it on **your** machine is unknown until you try (the doctor's stages tell you in one run). |
| YouTube download: metadata fine, media `HTTP 403` | YouTube signs media URLs to the requesting IP; fails when extraction and download leave from different addresses. | **Reproduced only in the test sandbox**, whose egress splits them (the signed URL carried an IPv6 private address while egress was IPv4). `-4` did not help there. **Not verified on the mini**: `tg_doctor` stage 3 tests a real download. |
| Search silently missing results | yt-dlp prints failed search entries as `null` and exits 1. 9 of 10 SoundCloud results for a major-label artist were DRM-protected. | **Reproduced**; the runner returns the usable ones and reports `dropped` + reasons. |
| Hitting YouTube too hard | yt-dlp's wiki puts YouTube at ~300 videos/hour per guest session, and every check is a full request. My first PWA auto-probed up to 10 rows per search. | The PWA now checks only what a person ticks (changed by a parallel session; better than the cap of 3 I had written). The runner adds a budget as a server-side backstop. |

**Not verified at all:** anything on the mini itself; a successful YouTube *download* anywhere; the Bandcamp challenge; a real Google
sign-in (see "Logging in to YouTube" for the exact list).

## Setting up the mini

1. **A JS runtime**: `brew install deno` (or `curl -fsSL https://deno.land/install.sh | sh`).
2. **yt-dlp with its extras**, using the method it was installed with (`tg_doctor` prints the exact command):
   - official binary: `yt-dlp -U` (bundles the solver)
   - pipx: `pipx install --force 'yt-dlp[default,curl-cffi]'`
   - pip/conda: `<that-python> -m pip install -U 'yt-dlp[default,curl-cffi]'`
   - Homebrew: `brew upgrade yt-dlp`, then check the doctor; if `yt_dlp_ejs`/`curl_cffi` are missing, use one of the above.
3. **ffmpeg**: `brew install ffmpeg` (SoundCloud serves most tracks as HLS).
4. **Wire in `tg_ytdlp`** (below) - **nothing in this repo does that yet**: `server.py` is not in this repo and I have never seen it - set any
   `TG_*` variables in the LaunchAgent's `EnvironmentVariables`, restart the service.
5. For the YouTube login: a Chrome-family browser (`brew install --cask google-chrome`) and a way to see the mini's screen. See below.

## Using it from the webhook

The webhook already has its own job queue, `/status`, `/retry` and a YouTube hold (the app's Downloads tab shows them),
and I have never seen that `server.py`. So `tg_ytdlp` is meant as the **engine underneath it**, not a replacement:
call it where the webhook currently runs yt-dlp, and use the helpers to turn its answers into the contract's words.

```python
import tg_ytdlp as tg
RUNNER = tg.Runner()                      # once, at import; reads TG_* from the environment
                                          # (an environment that is NOT the shell's: see Configuration)

out = RUNNER.search("soundcloud", q, 8)   # also "youtube"; Bandcamp: RUNNER.bandcamp_search(q, "album")
out = RUNNER.extract(url)                 # /probe      -> tg.probe_result(out)
out = RUNNER.preview(url, PREVIEW_DIR)    # /preview    (SoundCloud + Bandcamp only)
out = RUNNER.download(url, DEST, playlist=is_album)   # the worker -> tg.job_update(out)
tg.pause_info(RUNNER)                     # the `pause` object for /probe and /status, or None
RUNNER.status(deep=True)                  # /diag
```

`Outcome.message` and `.hint` hold yt-dlp's own words and are for logs and `/diag` (with any cookie row yt-dlp quotes replaced by a
fixed marker: the runner never lets a cookie value reach them). **What reaches the phone goes through
the helpers**, which follow `test/validate_contract.py` (and are tested against its real `check_job` / `check_pause` /
`check_message`): coarse codes, a plain message under 200 characters, no file paths.

| runner code(s) | app code | notes |
|---|---|---|
| `bot_check` `rate_limited` `circuit_open` (YouTube) | `bot_check` | job `waiting` with `next_try_at`; probe is exactly `{state:error, error:bot_check, code:bot_check, available:false}` |
| the same, from SoundCloud/Bandcamp | `network` | never tell someone YouTube is blocking them when it's Bandcamp |
| `drm` `no_formats` `unavailable` `not_found` `age_restricted` `private_or_login` `geo_blocked` | `unavailable` | disables the row; job `failed` |
| `unsupported_url` `preview_unsupported` `bad_request` | `unsupported` | disables the row |
| `network` `dns_error` `proxy_error` `tls_error` `timeout` `forbidden` | `network` | "couldn't check"; job `waiting` (5 min default) |
| `budget_exhausted` `media_forbidden` `ffmpeg_missing` `disk` `tool_missing` `cookies_file_invalid` `unknown` | `other` | |

What it does for you, in order, on every call: **cache** (even while a host is paused, and concurrent identical requests share
one run) -> **circuit breaker** (fail fast with `retry_after`, persisted across restarts) -> **budget** (YouTube ~240/hour; background
work gets half so a burst can't starve a download someone asked for) -> **pacing** (min gap + jitter + concurrency cap per host)
-> **spawn** (absolute paths, `--ignore-config`, explicit `--js-runtimes`, extractors restricted so the generic extractor can't
fetch arbitrary pages, URL always after `--`, whole process group killed on timeout - and on Ctrl-C) -> **classify** the failure.

A bot check or 429 is **never retried** and trips the breaker after two in a row (10 min, doubling to 2 h, one trial request after
each pause). A YouTube media 403 behaves the same way. SoundCloud, Bandcamp and YouTube *search* have independent breakers.
The pause state lives in `breaker.json`, and a running webhook **re-reads it when it changes**: `tg_doctor.py --reset-breaker` and a
new login both end a pause immediately, no restart.

### Error codes

`bot_check` `rate_limited` `media_forbidden` `circuit_open` `budget_exhausted` (transient: `retry_after` says when) -
`drm` `no_formats` `unavailable` `not_found` `age_restricted` `private_or_login` `geo_blocked` `unsupported_url` (permanent:
disable the row) - `tls_error` `proxy_error` `dns_error` `network` `timeout` `forbidden` (environment) - `ffmpeg_missing`
`impersonation_unavailable` `client_challenge` `disk` `tool_missing` `cookies_file_invalid` (setup) - `bad_request` `bad_output` `unknown`.
Every code has a `hint`. `unknown` always carries yt-dlp's own last error line; it is never silent.

## Configuration (all optional)

Set these in the **LaunchAgent plist** (`EnvironmentVariables`): the service does not read your shell's environment.
`tg_login.py` and `tg_doctor.py --as-service` read that same plist, so they agree with the service about where things are; if you
want the doctor or `tg_login.py` to use a different plist, pass `--plist FILE`.

| Variable | Meaning |
|---|---|
| `TG_YTDLP`, `TG_FFMPEG` | Absolute path override (use it when several yt-dlp installs exist). |
| `TG_JS_RUNTIME` | `deno`, `node`, or `deno:/abs/path`. Versions are checked (deno >= 2.3, node >= 22). |
| `TG_REMOTE_COMPONENTS` | e.g. `ejs:github` to let yt-dlp download the challenge solver. Off by default: it executes a downloaded script (sandboxed in deno), so prefer installing `yt-dlp[default]`. |
| `TG_PROXY` | `inherit` (default), `direct` (ignore system/env proxies), or a proxy URL. |
| `TG_FORCE_IPV4` | `1` adds `--force-ipv4`. Opt-in, **untested against a real YouTube 403**. |
| `TG_PREVIEW_SOURCES` | Default `soundcloud,bandcamp`. **YouTube previews are off by design**: the media fetch is the step that fails most and an audition isn't worth a request. Re-enable only after the doctor's stage 3 passes on the mini. |
| `TG_COOKIES` | Optional. Path to the YouTube login file. It wins over the default below. Without it the service uses the file `tg_login.py` writes, found on every request, so signing in needs no restart. |
| `TG_STATE_DIR` | The state directory (default `~/Library/Application Support/travelgrabber`, created private): the circuit-breaker state, the yt-dlp cache, and the saved YouTube login (`youtube-cookies.txt`, its `.prev` backup and `.lock`). |
| `TG_BROWSER` | Read by `tg_login.py` only (so it is the one setting that belongs in your shell, not the plist). A Chrome-family browser's executable or `.app`, instead of searching. |

## Logging in to YouTube

yt-dlp can't log in to YouTube by itself any more (YouTube disabled OAuth for it); its wiki says to use the cookies of a signed-in
browser session instead. And the error message itself ("Sign in to confirm you're not a bot... use --cookies") points the same way.
`tg_login.py` does that carefully, on the machine that downloads:

```sh
python3 device/tg_login.py                # a window opens: click Sign in, finish, then wait - it notices by itself
python3 device/tg_login.py --check        # what is saved?  (structure and expiry only; --verify also asks YouTube)
python3 device/tg_login.py --import FILE  # no Chrome-family browser: use a cookies.txt exported elsewhere (see below)
python3 device/tg_login.py --logout       # forget the saved login
```

**Before you start**
- **You must be able to see the mini's screen** - sit at it, or use Screen Sharing. The browser opens on that screen; an SSH session alone
  has none (on a Mac it is launched with `open`, which reaches the logged-in desktop, but someone has to be there to sign in).
- A Chrome-family browser must be installed there (`brew install --cask google-chrome`). Chromium is the one it has been run against (on
  Linux); Chrome, Brave, Edge, Vivaldi and Arc speak the same protocol and are looked for, but **none of them has been run**.
  `--browser PATH` / `TG_BROWSER` take its executable or its `.app`.
- Run it as the user the webhook runs as.
- It finds **where the webhook reads its login** - `TG_COOKIES`, else `TG_STATE_DIR/youtube-cookies.txt`, from the LaunchAgent plist if there is
  one, else from your shell - and prints it. If you pass an `--out` the webhook doesn't read, it says so. A plist that exists but can't be
  parsed stops it with a message that names the file (it never guesses: a guess is how a login ends up where the service doesn't look).
- **The webhook has to be running on `tg_ytdlp`** ("Using it from the webhook"). A `server.py` that still calls yt-dlp itself ignores this
  file; give *it* `--cookies` pointing at a **copy** (yt-dlp rewrites the file it is given).

**What it does, and why**
- Opens a **fresh throwaway browser profile** (never your everyday one). Your password goes to Google in that window and never passes
  through this script.
- It notices the moment yt-dlp's own definition of "logged in" is met: among the cookies sent to `www.youtube.com`, a `LOGIN_INFO` plus
  one of `SAPISID` / `__Secure-1PAPISID` / `__Secure-3PAPISID` (mirrored from yt-dlp's `_has_auth_cookies`, and compared with the real
  thing in the tests wherever yt-dlp can be imported). It then swaps the tab for `youtube.com/robots.txt`, closes the others, reads the cookies and **closes the browser
  for good**. That is the procedure yt-dlp's wiki prescribes (private window -> robots.txt -> export -> close), automated: YouTube rotates
  the cookies of any session that stays open, which is what silently kills hand-exported logins.
- Saves **only `youtube.com` cookies**: yt-dlp never reads `.google.com`, so the file has no reason to hold it. (The youtube.com cookies are
  themselves login credentials: treat the file like a password.) It is private from birth (0600, atomic write) and refuses to be written
  inside a git repository (`--allow-in-repo` overrides that, for a repo that ignores it).
- **Tries the new login on YouTube before installing it** (one or two yt-dlp runs; `--no-verify` skips that). A login YouTube rejects on
  arrival is *not* installed, the one you had keeps working, and the command exits 1. Otherwise the login it replaces is kept as `.prev`.
  The try runs on a private copy of the login (so a check never rewrites yours) with the plist's `TG_*` settings, i.e. the way the service
  would run it. Exit codes: 0 saved (and accepted by YouTube, unless you passed `--no-verify`); 1 nothing saved; 2 saved but not confirmed
  (YouTube couldn't be reached, or yt-dlp couldn't run the check - argparse also uses 2 for a usage error); 130 cancelled.
- If the webhook was paused because of the old login, the pause is cleared and the next request uses the new one - but only when the login
  went where the webhook reads it (not with some other `--out`).
- The destination is checked **before** the browser opens (git repository, a directory in the way, a login file you can't write...), so a bad
  path can't cost you a sign-in.
- Cleanup is part of the design, for the whole run - also while the new login is being tried: Ctrl-C, `kill` and a dropped SSH session unwind
  cleanly (the browser is closed, its profile deleted, no staged copy of the login left, the yt-dlp it started stopped), and a second Ctrl-C
  during that cleanup is ignored. A profile left behind by `kill -9` is removed by a later run once it has been untouched for two hours (a live
  sign-in touches its profile every couple of seconds, so one in another terminal is never mistaken for an abandoned one).
- A symlinked login file isn't supported: it is replaced by a regular file, and the old target is left as it was.

**No Chrome-family browser** (Safari/Firefox only)? Export a `cookies.txt` with a browser extension on any computer, following the wiki's
private-window steps, then `python3 device/tg_login.py --import that-file.txt`. It strips everything except youtube.com, checks the rest,
and tells you to **delete the export** - also when the import fails: it usually holds your whole Google session, and it is the most dangerous
file in the whole flow (`--delete-source` removes it for you, but only after a successful import). Importing the *saved login itself* (the
doctor suggests that to strip a wide file) rewrites it in place, keeps no backup of the wide copy, and never offers to delete it.

**What `tg_ytdlp` does to keep the login alive.** yt-dlp rewrites its cookie file when it exits, with whatever its jar then holds, and
observed with an invented login (which YouTube clears; a real login was never tried), that includes *YouTube clearing the session*
(`LOGIN_INFO` and `SAPISID` were gone from the file afterwards).
Handed the real file, one bad moment would destroy your login, and two concurrent runs could interleave their writes. So every
YouTube run gets a **private copy** (in its own 0700 directory, named for the process that owns it so a long download is never swept),
and the copy is merged back only if it is a whole file and still a login (so refreshed cookies are kept, atomically, and a run that ends
logged out - or is cut off - cannot damage the saved login). The runner and `tg_login.py` try to take an advisory lock beside the file before
writing it (they wait up to 10 s and then go ahead; a signature check in the merge is the backstop; `--logout` simply deletes). If YouTube
does reject the session the app says *"the saved YouTube login on the Mac looks expired"* - and keeps saying so across a restart, because the
reason is stored with the pause - instead of a generic bot check. A **different** login on disk (new `LOGIN_INFO` / `SAPISID` values) ends the
pause at once; a mere refresh of the same login - by this process or any other, the doctor included - does not. **Every YouTube request**
carries the login (searches and checks too, not only downloads), and no other site ever sees it.

**The risk, once, plainly.** yt-dlp's wiki warns that using an account with yt-dlp risks it being flagged or banned, temporarily or
permanently, and suggests a throwaway account. It's your account and your call. What reduces the risk here: a low request rate (a
budget of ~240 videos/hour against YouTube's ~2000/hour for accounts, pacing, nothing probed automatically) and the login only ever going
to YouTube. Google will probably also email you about a "new sign-in": that is this. `tg_login.py --logout` deletes the file; to end
the session on Google's side remove the device at https://myaccount.google.com/device-activity.

**What I could not verify.** A real Google sign-in needs a real account, so none of this has been run end to end. Verified instead,
against a real Chromium (on Linux): detecting a delayed `HttpOnly` login, freezing and exporting the session in the right order, closing
the browser and deleting the profile (also under SIGTERM/SIGHUP and two quick Ctrl-Cs), and that yt-dlp's own cookie loader accepts and sends
what is written. The
"logged in" rule and the cookie-file checks are compared with yt-dlp's real code in the tests. **Not verified:** Google's sign-in page in a
browser started with a debugging port (it may refuse: use `--import`); any browser but Chromium (see above); the macOS side - `open -n -a ... --args`, Chrome >= 136's rule that
remote debugging needs a non-default profile (the flags always pass one), `--use-mock-keychain`, Gatekeeper/first-run dialogs, how the app
quits on `Browser.close` (it falls back to stopping the browser by its profile path) - none of it has run on a Mac; how soon YouTube rotates a
session after sign-in (the 3 s settle + robots.txt step is reasoned from the wiki, not observed); and whether a login clears *your*
machine's bot check.

**A known limit.** While the sign-in window is open (up to `--timeout`, default 10 minutes) the browser's debugging port listens on
127.0.0.1, unauthenticated: any process on the machine can read that throwaway browser's cookies (the whole Google session, not just the
saved subset). On a single-user mini that is you; on a shared Mac, don't run it while someone else is logged in.

## Clearing a block

The yt-dlp FAQ: a 429 is "usually a soft block" that lifts after solving a CAPTCHA. On the downloading machine, open youtube.com in a
browser and clear any CAPTCHA, wait ~10 minutes, then `python3 device/tg_doctor.py --reset-breaker` (add `--as-service` to clear the
LaunchAgent's own state; a running webhook notices at once). If the machine routes through a VPN, Tailscale exit node or Cloudflare WARP,
YouTube sees *that* IP: `tg_doctor --ip` shows it. A new login also ends the pause by itself.

## Corrections to the earlier on-device specs

Three claims in the earlier on-device spec documents (the search spec and the preview addendum, handed over separately and not in this
repo) were wrong or have changed:

- **DRM detection.** The preview addendum said DRM only surfaces at *download* time. Wrong for single extraction: `-J` on a DRM
  SoundCloud track fails immediately with `This video is DRM protected`, so `/probe` detects it without downloading (`probe_result` does).
  In a non-flat *search* those tracks come back as `null` entries instead, which is what `meta.dropped` reports.
- **SoundCloud search cost.** Non-flat is ~1.9 s + ~0.6 s per result (15 results: 10.7 s, over the 8 s per-source deadline; 8 results: 7.1 s).
  Flat is ~5 s for 15 and already includes upload timestamps, but no formats and no DRM detection. Use `n <= 8` non-flat.
- **Previews:** not offered for YouTube. And "128k" is selected with `-S abr~128`, **not** `bestaudio[abr<=128]`: yt-dlp ranks codec above
  bitrate, so a cap picks opus@74 over aac@130 and aac@96 over mp3@128 (verified against yt-dlp's real selector in the tests).

## Tests

```sh
python3 device/test_tg_ytdlp.py            # offline, ~15 s
python3 device/test_tg_login.py            # offline, ~50 s; the real-browser tests need a Chrome-family browser
CHROME=/path/to/chrome python3 device/test_tg_login.py   # ...and CHROME names the one to use if it isn't found
TG_LIVE=1 python3 device/test_tg_ytdlp.py  # also hits real Bandcamp / SoundCloud / YouTube
TG_LIVE=1 python3 device/test_tg_login.py  # also asks the real YouTube about an INVENTED login (one or two yt-dlp runs)
```
The suites are hermetic (no `TG_*` variables, a private HOME and temp dir), so they don't depend on your settings and can run side by side.
Without a browser the real-browser tests are skipped with that reason, not passed. Error-text fixtures are marked `CAPTURED` (copied
from a real run) or `DERIVED` (taken from yt-dlp's source because it couldn't be provoked).
