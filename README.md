# TravelGrabber

Search for music — or paste a link — on your phone, and it downloads on the Mac mini.
TravelGrabber is a small installable PWA (static HTML/JS, no build step, hosted on GitHub
Pages) that talks to a token-gated webhook on the Mac over a Cloudflare Tunnel.

## How it works

```
 iPhone: TravelGrabber PWA (this repo, served by GitHub Pages)
    │
    │  GET  /search?q=…            ← find tracks across YouTube / SoundCloud / Bandcamp
    │  POST /probe {urls:[…]}      ← fill in bitrate + upload date for what you pick
    │  POST /add   {urls:[…]}      ← queue the ones you ticked
    │  GET  /status                ← what happened to each link
    │  POST /retry                 ← try a failed or held one again
    │  … each with  Authorization: Bearer <token>
    ▼
 https://downie.sunhouse.media          (Cloudflare Tunnel → the Mac mini)
    ▼
 downie-webhook  (127.0.0.1:8896 on the mini, yt-dlp backend)
    ▼
 the media is downloaded locally on the mini.
```

No inbound ports are opened — the Mac dials out to Cloudflare, the same pattern as the other
`*.sunhouse.media` services. The webhook binds to loopback only, so the tunnel is the sole way
in. Auth is a bearer **token** plus a CORS allow-list.

## Two ways to grab something

**Search** — type an artist, album or song. Results come from YouTube, SoundCloud and Bandcamp,
each source degrading independently so one failure never blanks the page. Tick any number of rows
and hit Download.

Only what you tick (or tap **CHECK** on) is checked, because every check is a real request to the
source. A checked row gains an upload date and an audio-quality badge (`LOSSLESS` / `HIGH` /
`GOOD` / `OK` / `LOW`) with the bitrate. If the check is blocked (YouTube's bot check, a rate
limit, a timeout) the row says *couldn't check* and can still be sent; only a definite refusal
(the webhook's `unavailable` or `unsupported`, or a 30-second preview) disables it.

An **Audio-first** filter is on by default: it hides official music videos, reactions, karaoke
and covers in favour of official audio, lyric videos and visualisers. Because that can
occasionally hide the only copy of a track, anything it removes is reported as
*"N results hidden — show them"*.

**Paste** — paste one link or several and hit *Send to the mini*. A link opened as
`…/TravelGrabber/?url=<link>` is sent straight away.

> The manifest also registers a share target, which Android honours. iPhone Safari does not offer
> web apps in the share sheet (as far as we know), so on an iPhone copy the link and paste it.

## What happened to a link

Sending only **queues** it. When the webhook lists `status` in `/health`, the app follows each
link: *Waiting*, *Downloading*, *On hold* (with the next try time), *Saved*, *Already have it* or
*Failed* (with the reason, and Retry; the retry-all button counts only failures worth another try,
25 at a time). A **Downloads** tab holds the last 50, and a notice appears
while YouTube is paused or the downloader isn't running. It polls only while the app is on screen.
With an older webhook the tab is simply not there.

The preview player and the Artist / Album / Song chips appear only if `/health` lists `preview`
and `search-types`; without them those controls would do nothing. Previews are offered for SoundCloud and
Bandcamp only: YouTube's media fetch is the step of YouTube access that fails most often, and an audition
isn't worth a request from its ~300 videos/hour budget, so YouTube rows have no play button (they can still
be downloaded).

## Install on your phone

1. Open `https://chattedomestique.github.io/TravelGrabber/` in Safari →
   **Share → Add to Home Screen**.
2. Open the installed app → tap **⚙** and enter:
   - **Webhook URL** — `https://downie.sunhouse.media` (must be **https**, or the browser blocks
     it as mixed content)
   - **Token** — the value from the Mac (`/opt/homebrew/lib/downie-webhook/token`)

Both are stored only in that phone's `localStorage`. **No secrets live in this repo.**

## Files

| File | Purpose |
|---|---|
| `index.html` | App shell + styles (search, paste and downloads views, settings) |
| `app.js` | Search, checks, selection, sending, status + retry, settings, share links |
| `manifest.webmanifest` | PWA metadata + `share_target` |
| `sw.js` | Service worker — network-first, with the shell cached for offline. On any shell change bump `VERSION` there and `APP_VERSION` in `app.js` |
| `icon.svg`, `apple-touch-icon.png` | App icon (iOS needs the PNG) |
| `.github/workflows/pages.yml` | Deploys the six runtime files to Pages on every push to `main` |
| `test/` | Mock webhook, contract validator and browser tests — see `test/README.md` |
| `device/` | Runs **on the downloading machine**, not in the PWA: a hardened yt-dlp access layer (circuit breaker, request budget, plain-language errors) `tg_doctor.py` (a one-command diagnosis) and `tg_login.py` (signs the Mac in to YouTube). See `device/README.md` |

## Development

```sh
python3 test/mock-webhook.py --demo   # serves the PWA + a fake webhook on :8899
python3 test/test_ui.py               # browser tests (see test/README.md)
```

`test/validate_contract.py` points at the **real** webhook and checks its `/search` response
against what the client expects — worth running whenever the on-device half changes.

## Hosting

`.github/workflows/pages.yml` builds a site of just the six PWA files and deploys it on every push to `main`.

> **Check this setting.** Every push also triggers GitHub's own *"pages build and deployment"* run, which only
> exists when Settings → Pages → Source is **Deploy from a branch**. In that mode Pages publishes the **whole
> repository root**, so `device/`, `test/` and the READMEs are served as static files too (verified: they return
> HTTP 200 on the live site). Nothing in them is executed or secret - the repo is public - but if you want only the
> PWA published, set Source to **GitHub Actions**. (The setting couldn't be read from the tooling that wrote this,
> so this is inferred from the extra run and the served files.)
