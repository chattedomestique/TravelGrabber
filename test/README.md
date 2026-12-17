# TravelGrabber tests

The PWA (this repo) and the on-device webhook (on the Mac mini) are built separately.
If the webhook's `/search` response drifts from what the PWA expects, **the UI renders
nothing and the browser reports no error** — so these tools exist to make the contract
executable rather than prose.

None of this is part of the PWA: the Pages workflow builds its site from only the six runtime files
(`index.html`, `app.js`, `manifest.webmanifest`, `sw.js`, `icon.svg`, `apple-touch-icon.png`). Note that GitHub
Pages may *also* be publishing the whole repo root - see "Hosting" in the top-level README.

---

## `mock-webhook.py` — develop the front end without the mini

Serves the PWA *and* a fake `/health`, `/search`, `/probe`, `/add`, `/status`, `/retry`.

```sh
python3 test/mock-webhook.py            # http://127.0.0.1:8899
python3 test/mock-webhook.py --demo     # one download in every state, YouTube paused
python3 test/mock-webhook.py --old      # a webhook from before /status
```

Open it, set the webhook URL in ⚙ to `http://127.0.0.1:8899` and any token except `wrong`.
`POST /__mock` changes its state while it runs (see the file's header).

Its fixtures are deliberately awkward — they cover an unprobed YouTube row, a
fully-resolved SoundCloud row, a paywalled 30-second preview that must be
unselectable, a title containing an XSS payload, a degraded source, and
`hidden_by_filter > 0`. It doubles as a reference for the exact response shape.

## `validate_contract.py` — point it at the REAL webhook

Checks the live responses field by field and names anything that would break the app.

```sh
TG_TOKEN=$(cat /opt/homebrew/lib/downie-webhook/token) \
  python3 test/validate_contract.py http://127.0.0.1:8896 --status-only

TG_TOKEN=$(cat /opt/homebrew/lib/downie-webhook/token) \
  python3 test/validate_contract.py http://127.0.0.1:8896 "boards of canada"
```

`--status-only` covers `/status` and `/retry` without making the Mac contact any music site;
it never re-queues anything. The full run does one search and one check.

Exit code 0 = conforms. It never prints the token.

Things it catches that are otherwise silent:
- `quality.state` missing or not one of `unprobed` / `resolved` / `unavailable`
- `state: "resolved"` with a null `abr` or no `label` — the badge renders blank
- a row with `quality.state: "unavailable"` but `available` not `false` — the row
  stays enabled and the user queues a download that can't succeed
- no `hidden_by_filter` — the "show them" escape hatch never appears, so
  over-filtering silently hides the only copy of a track
- `/probe` returning `resolved` without `upload_date` — YouTube flat search has no
  date at all, so the probe is the only place it can come from
- a `/status` job with an unknown `state` or `code`, a pause without `next_try_at`,
  messages carrying raw yt-dlp output or file paths, `OPTIONS` not answering 204

## `test_ui.py` — browser tests

```sh
python3 -m venv /tmp/tg-venv && /tmp/tg-venv/bin/pip install playwright
/tmp/tg-venv/bin/python -m playwright install chromium webkit
/tmp/tg-venv/bin/python test/test_ui.py                 # Chromium
ENGINE=webkit /tmp/tg-venv/bin/python test/test_ui.py   # the iPhone's engine
```

Starts the mock (ports 8899 and 8900), drives the real UI headless, writes `screenshot.png`.
Covers escaping, checks only on pick, "couldn't check" vs unavailable, every download state
and retry answer (per source), the older webhook, first-run and bad settings, share links, offline and
polling, touch targets and contrast in light and dark, the service worker, and the original
paste flow (which must never regress). Name scenarios to run just those
(`test_ui.py downloads_panel`).

Set `CHROME=/path/to/chrome` to use a specific binary, `PORT` to move the mock, and
`SHOTS=/some/folder` to keep screenshots.
