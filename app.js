// TravelGrabber — search across YouTube/SoundCloud/Bandcamp, audit quality, send picks to the mini,
// and show what the mini actually did with them.
// Config (webhook URL + token) lives only in this device's localStorage — never in the repo.
const $ = (id) => document.getElementById(id);
// Keys kept as "downie.*" so existing installs don't lose their saved settings.
const LS = { api: "downie.api", token: "downie.token", src: "tg.sources", strict: "tg.strict",
             type: "tg.type", server: "tg.server", seenFail: "tg.seenFail" };

const APP_VERSION = "5";                          // keep in step with VERSION in sw.js
const DEFAULT_API = "https://downie.sunhouse.media";
const SOURCE_NAMES = { youtube: "YouTube", soundcloud: "SoundCloud", bandcamp: "Bandcamp" };
const MAX_ADD = 25;                               // server drops anything past this in one /add
const MAX_CHECK = 10;                             // …and past this in one /probe
const MAX_RETRY = 25;                             // …and retries no more than this in one /retry
// "Retry all failed" leaves these alone on the server: trying again can't change them.
const NOT_RETRYABLE = new Set(["unavailable", "unsupported", "already_have"]);
const AUTH_ERR = "The Mac didn't accept the token — check Settings (⚙).";
const SETUP_ERR = "Set the webhook URL and token first (⚙).";

const S = {
  mode: "search",
  results: [],
  sel: new Set(),                                  // selected urls
  sources: { youtube: true, soundcloud: true, bandcamp: true },
  strict: true,
  type: "any",                                     // any | artist | album | track
  features: new Set(),                             // from /health
  pause: null,                                     // server's YouTube cool-down, when there is one
  nowPlaying: null,                                // source url currently auditioned
  ctrl: null,                                      // AbortController for the in-flight search
  searched: false,
  searching: false,
  searchFailed: false,
  sourceMeta: {},
  sending: false,
  pendingShare: false,                             // a shared link waiting for first-run settings
};

/* ── helpers ───────────────────────────────────────────────────────────── */

// Result text comes from YouTube/SoundCloud/Bandcamp — untrusted. Always escape before interpolating.
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// Only ever link to (or load) plain web addresses — never javascript:, data:, etc.
const safeHttp = (u) => (/^https?:\/\//i.test(String(u ?? "")) ? String(u) : "");

// DOM builder for the downloads list: server text only ever goes in as text, never as HTML.
function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "text") n.textContent = v;
    else if (k === "class") n.className = v;
    else n.setAttribute(k, v === true ? "" : String(v));
  }
  n.append(...kids.filter(Boolean));
  return n;
}

function fmtDur(sec) {
  if (sec === null || sec === undefined || sec === "" || !Number.isFinite(Number(sec))) return "";
  const s = Math.round(Number(sec)), m = Math.floor(s / 60);
  return m + ":" + String(s % 60).padStart(2, "0");
}

// Server sends YYYYMMDD (yt-dlp's format); may be null until checked.
function fmtDate(d) {
  if (!d) return "";
  const m = /^(\d{4})(\d{2})(\d{2})$/.exec(String(d));
  if (!m) return String(d);
  return `${m[1]}-${m[2]}-${m[3]}`;
}

// Epoch seconds → "3:40 PM", with the day when it isn't today.
function fmtClock(sec) {
  const d = new Date(Number(sec) * 1000);
  if (!Number.isFinite(d.getTime())) return "";
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return d.toDateString() === new Date().toDateString()
    ? time : d.toLocaleDateString([], { month: "short", day: "numeric" }) + ", " + time;
}

function fmtSpan(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return "under a minute";
  const min = Math.ceil(s / 60);
  if (min < 60) return `${min} min`;
  const h = Math.floor(min / 60), m = min % 60;
  return m ? `${h} h ${m} min` : `${h} h`;
}

function nextTryText(at) {
  if (!Number(at)) return "It will try again by itself.";
  const left = Number(at) - Date.now() / 1000;
  return left <= 0 ? "Trying again any moment."
                   : `Tries again around ${fmtClock(at)} (in ${fmtSpan(left)}).`;
}

function announce(msg) { $("live").textContent = msg; }

let toastTimer = 0;
function toast(msg, cls, action) {
  const t = $("toast");
  t.replaceChildren(el("span", { text: msg }));
  t.className = "toast" + (cls === "err" ? " bad" : "");
  if (action) {
    const b = el("button", { type: "button", text: action.label });
    b.onclick = () => { t.hidden = true; action.run(); };
    t.append(b);
  }
  t.hidden = false;
  announce(msg);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, action ? 9000 : 6000);
}

function setStatus(msg, cls) {
  const s = $("status");
  if (s.textContent !== msg) s.textContent = msg;
  s.className = "msg " + (cls || "");
}

/* ── settings + transport ──────────────────────────────────────────────── */

// Accepts what a phone keyboard produces ("Https://…", no scheme, trailing slash, "/health").
function normaliseApi(raw) {
  let s = (raw || "").trim();
  if (!s) return { error: "Enter the webhook URL." };
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) s = "https://" + s;
  let u;
  try { u = new URL(s); } catch (e) { return { error: "That doesn't look like a web address." }; }
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(u.hostname);
  if (u.protocol !== "https:" && !(u.protocol === "http:" && local))
    return { error: "The address must start with https://" };
  if (!local && !u.hostname.includes(".")) return { error: "That doesn't look like a web address." };
  const path = u.pathname.replace(/\/+$/, "").replace(/\/(health|add|status)$/i, "");
  return { url: u.origin + path };
}

const apiBase = () => normaliseApi(localStorage.getItem(LS.api)).url || "";
const token = () => localStorage.getItem(LS.token) || "";
const settingsOk = () => !!(apiBase() && token());
const supports = (feature) => S.features.has(feature);
// A saved "Album" preference mustn't act on a server that can't search by type.
const searchType = () => (supports("search-types") ? S.type : "any");

// Every request has a deadline: a hung tunnel must not leave the app saying "Sending…" for ever.
async function api(path, { timeout = 20000, signal, auth = true, headers = {}, ...opts } = {}) {
  const ctrl = new AbortController();
  const abort = () => ctrl.abort();
  const timer = setTimeout(abort, timeout);
  if (signal) signal.addEventListener("abort", abort, { once: true });
  try {
    return await fetch(apiBase() + path, {
      ...opts,
      signal: ctrl.signal,
      cache: "no-store",
      headers: { ...(opts.body ? { "Content-Type": "application/json" } : {}),
                 ...(auth ? { Authorization: "Bearer " + token() } : {}), ...headers },
    });
  } finally { clearTimeout(timer); }
}

const reachErr = () =>
  navigator.onLine === false
    ? "You're offline — search and downloads both need the mini."
    : "Couldn't reach the Mac. It may be off or asleep, or the address in Settings (⚙) is wrong.";

async function fetchHealth() {
  const r = await api("/health", { auth: false, timeout: 10000 });
  const d = await r.json().catch(() => null);
  return r.ok && d && d.service === "downie-webhook" ? d : null;
}

function loadFeatures() {
  try {
    const saved = JSON.parse(localStorage.getItem(LS.server) || "null");
    if (saved && saved.api === apiBase()) S.features = new Set(saved.features);
  } catch (e) { /* a bad cache just means "ask again" */ }
}

let featuresAt = 0;
function applyFeatures(list) {
  const next = (Array.isArray(list) ? list : []).filter((f) => typeof f === "string");
  featuresAt = Date.now();
  const changed = next.join() !== [...S.features].join();
  S.features = new Set(next);
  localStorage.setItem(LS.server, JSON.stringify({ api: apiBase(), features: next }));
  if (changed) applyCapabilities();
}

async function refreshFeatures() {
  if (!apiBase()) return;
  try {
    const d = await fetchHealth();
    if (d) applyFeatures(d.features);
  } catch (e) { /* offline: keep what we knew */ }
}

// Show only what this particular server can actually do.
function applyCapabilities() {
  $("tabJobs").hidden = !supports("status");
  if (!supports("status")) {
    if (S.mode === "jobs") showMode("paste");
    resetJobs();
  }
  $("typeChips").hidden = !supports("search-types");
  if (!supports("preview") && S.nowPlaying) stopPlayer();
  syncChips();
  if (S.results.length) render();
  pollSoon(0);
}

async function checkConnection() {
  let health;
  try { health = await fetchHealth(); } catch (e) { return reachErr(); }
  if (!health) return "That address answered, but it isn't the TravelGrabber webhook.";
  applyFeatures(health.features);
  try {
    // Any cheap authorised route will do: only a 401 means the token is wrong. An empty search is
    // rejected before it runs, so it costs older servers nothing.
    const r = await api(supports("status") ? "/status" : "/search?q=", { timeout: 15000 });
    if (r.status === 401) return "The Mac didn't accept that token. Copy it again.";
    if (r.status >= 500) return `The Mac answered with an error (${r.status}).`;
  } catch (e) { return reachErr(); }
  return "";
}

function settingsMessage(msg, cls) {
  $("settingsMsg").textContent = msg;
  $("settingsMsg").className = "msg " + (cls || "");
}

async function saveSettings(ev) {
  ev.preventDefault();
  const parsed = normaliseApi($("api").value);
  if (parsed.error) return settingsMessage(parsed.error, "err");
  const tok = $("token").value.trim().replace(/^Bearer\s+/i, "");
  if (!tok) return settingsMessage("Paste the token from the Mac.", "err");
  if (!/^[\x21-\x7e]+$/.test(tok)) return settingsMessage("That token has spaces or odd characters — copy it again.", "err");

  const changed = parsed.url !== apiBase() || tok !== token();
  localStorage.setItem(LS.api, parsed.url);
  localStorage.setItem(LS.token, tok);
  $("api").value = parsed.url;
  $("token").value = tok;
  if (changed) {                                   // a different Mac or token: forget what the old one said
    previewIds.clear();
    resetJobs();
    setPause(null);
    S.features = new Set();
    applyCapabilities();
  }

  $("save").disabled = true;
  settingsMessage("Saved. Checking the connection…", "busy");
  const problem = await checkConnection();
  $("save").disabled = false;
  if (problem) return settingsMessage("Saved, but not working yet: " + problem, "err");

  settingsMessage("");
  showSettings(false);
  setStatus("Settings saved.", "ok");
  setSrcStatus("");
  toast("Connected to the Mac.");
  pollSoon(0);
  if (S.pendingShare) sendPasted();
}

/* ── sending links ─────────────────────────────────────────────────────── */

// Share sheets often dump "title + url" together — pull the real links out.
function extractLinks(text) {
  const found = String(text || "").match(/https?:\/\/[^\s<>"']+/gi) || [];
  return [...new Set(found.map((u) => {
    u = u.replace(/[.,;:!?\]}]+$/, "");
    while (u.endsWith(")") && u.split("(").length < u.split(")").length) u = u.slice(0, -1);
    return u;
  }))];
}

const ADD_REASONS = {
  unsupported_url: "only YouTube, SoundCloud and Bandcamp links work",
  invalid_url: "that isn't a valid link",
};

// One place that talks to /add. Nothing counts as sent unless the server says so for that link.
async function addLinks(urls, single) {
  const out = { sent: [], rejected: [], error: "" };
  for (let i = 0; i < urls.length && !out.error; i += MAX_ADD) {
    const chunk = urls.slice(i, i + MAX_ADD);
    try {
      const r = await api("/add", { method: "POST",
        body: JSON.stringify(single && urls.length === 1 ? { url: chunk[0] } : { urls: chunk }) });
      if (r.status === 401) { out.error = AUTH_ERR; break; }
      const d = await r.json().catch(() => null);
      const items = d && Array.isArray(d.items) ? d.items : null;
      if (r.ok && items) {
        items.forEach((it, k) => {
          const url = it.url || chunk[k];
          if (it.ok === false) out.rejected.push({ url, reason: ADD_REASONS[it.error] || "the Mac couldn't queue it" });
          else out.sent.push({ url, id: it.id || (items.length === 1 ? d.id : null) });
        });
      } else if (r.ok && d && d.ok === true) {
        chunk.forEach((url) => out.sent.push({ url, id: chunk.length === 1 ? d.id : null }));
      } else {
        out.error = r.status === 400 ? "The Mac didn't accept that as a link."
          : r.ok ? "That address didn't answer like the TravelGrabber webhook."
          : `The Mac answered with an error (${r.status}).`;
      }
    } catch (e) {
      out.error = e.name === "AbortError"
        ? "The Mac didn't answer in time. It may have queued it — check before sending again."
        : reachErr();
    }
  }
  return out;
}

// "Queued" is all /add can promise. Never say downloaded here.
function sendSummary(out) {
  const n = out.sent.length, bad = out.rejected.length;
  if (!n) return { text: out.error || `Not sent — ${bad ? out.rejected[0].reason : "nothing to send"}.`, cls: "err" };
  if (out.error) return { text: `Queued ${n}. The rest weren't sent: ${out.error}`, cls: "err" };
  if (bad) return { text: `Queued ${n}. ${bad} not queued: ${out.rejected[0].reason}.`, cls: "err" };
  return { text: n === 1 ? "✓ Queued on sunhouse-mini — not downloaded yet."
                         : `✓ Queued ${n} on sunhouse-mini — not downloaded yet.`, cls: "ok" };
}

async function sendPasted() {
  if ($("go").disabled) return;
  const links = extractLinks($("url").value);
  if (!links.length) { setStatus("That doesn't look like a link.", "err"); return; }
  if (!settingsOk()) { setStatus(SETUP_ERR, "err"); showSettings(true); return; }
  S.pendingShare = false;
  $("go").disabled = true;
  J.justSent = [];
  renderSent();
  setStatus("Sending…", "busy");
  const out = await addLinks(links, true);
  const sum = sendSummary(out);
  setStatus(sum.text, sum.cls);
  // Keep whatever didn't go, so nothing is silently lost.
  const done = new Set(out.sent.map((s) => s.url));
  $("url").value = links.filter((u) => !done.has(u)).join("\n");
  if (out.sent.length && !S.features.size) await refreshFeatures();   // couldn't be asked at launch
  $("go").disabled = false;
  if (supports("status")) {
    J.justSent = out.sent.filter((s) => s.id);
    J.justSentAt = Date.now();
    J.followStatus = !out.rejected.length && !out.error;   // don't paint over an error message
    renderSent();
    pollSoon(0);
  }
}

/* ── search ────────────────────────────────────────────────────────────── */

async function doSearch(ev) {
  if (ev) ev.preventDefault();
  const q = $("q").value.trim();
  if (!q) return;
  if (!settingsOk()) { showSettings(true); setSrcStatus(SETUP_ERR, true); return; }

  const sources = Object.keys(S.sources).filter((k) => S.sources[k]);
  if (!sources.length) { setSrcStatus("Pick at least one source.", true); return; }
  if (ev) $("q").blur();                           // put the keyboard away so results are visible

  if (S.ctrl) S.ctrl.abort();                      // a new search supersedes the old one
  const ctrl = S.ctrl = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; ctrl.abort(); }, 30000);   // server deadline is 25s

  S.searched = S.searching = true;
  S.searchFailed = false;
  S.results = [];
  S.sel.clear();
  toCheck.clear();
  updateSelBar();
  $("searchBtn").disabled = true;
  $("banner").hidden = true;
  setSrcStatus("Searching " + sources.map((s) => SOURCE_NAMES[s] || s).join(", ") + "…");
  renderSkeletons();

  const qs = new URLSearchParams({ q, sources: sources.join(","),
                                   type: searchType(),
                                   strict: S.strict ? "1" : "0", limit: "20" });
  const fail = (msg) => {
    S.searching = false;
    S.searchFailed = true;                         // so nothing later paints "No results" over this
    $("results").replaceChildren();
    setSrcStatus(msg, true);
  };
  try {
    const r = await api("/search?" + qs.toString(), { signal: ctrl.signal, timeout: 35000 });
    const data = await r.json().catch(() => null);
    if (S.ctrl !== ctrl) return;
    if (r.status === 401) return fail(AUTH_ERR);
    if (r.status === 404) return fail("This webhook can't search yet. Paste a link instead.");
    if (!r.ok) return fail(`Search failed (the Mac answered ${r.status}). Try again.`);
    if (!data || !Array.isArray(data.results)) return fail("That address didn't answer like the TravelGrabber webhook.");

    S.searching = false;
    S.results = data.results.filter((x) => x && typeof x.url === "string");
    S.sourceMeta = Object.fromEntries(Object.entries(data.sources || {}).map(([k, v]) => [k, v || {}]));
    if ("pause" in data) setPause(data.pause);
    renderSourceStatus(S.sourceMeta, data.took_ms);
    renderBanner(S.sourceMeta);
    render();
    announce(S.results.length === 1 ? "1 result" : `${S.results.length} results`);
    if (!S.features.size) refreshFeatures();
  } catch (e) {
    if (S.ctrl !== ctrl) return;                    // superseded — don't clobber the newer search
    fail(timedOut ? "The search took too long. Try again." : reachErr());
  } finally {
    clearTimeout(timer);
    if (S.ctrl === ctrl) { S.searching = false; $("searchBtn").disabled = false; }
  }
}

function setSrcStatus(msg, bad) {
  $("srcStatus").replaceChildren(...(msg ? [el("span", { class: bad ? "bad" : "", text: msg })] : []));
  if (msg) announce(msg);
}

// A bot check or rate limit: "couldn't check right now". (Not "sign in to confirm your age" —
// that one is permanent.)
const BLOCKED = /bot_check|not a bot|captcha|429|too many requests|rate.?limit/i;

// Search errors can be raw yt-dlp output; say what it means instead.
function sourceProblem(error) {
  const s = String(error || "");
  if (BLOCKED.test(s)) return "is blocking the Mac for now";
  if (/time(d)? ?out/i.test(s)) return "too slow";
  return "didn't answer";
}

function renderSourceStatus(sources, took) {
  const parts = Object.entries(sources).map(([name, s]) => {
    const label = esc(SOURCE_NAMES[name] || name);
    if (s.status === "ok") return `${label} ${Number(s.count) || 0}`;
    // "unsupported" is a fact about the source (SoundCloud can't search albums),
    // not a failure — don't alarm the user with it.
    if (s.status === "unsupported") return `<span>${label} unsupported (${esc(s.error || "can't do this search")})</span>`;
    const why = sourceProblem(s.error);
    return why.startsWith("is ") ? `<span class="bad">${label} ${esc(why)}</span>`
                                 : `<span class="bad">${label} had a problem (${esc(why)})</span>`;
  });
  const t = Number(took) ? ` · ${(Number(took) / 1000).toFixed(1)}s` : "";
  $("srcStatus").innerHTML = parts.join(" · ") + t;
}

// Over-filtering can hide the only copy of a track — always offer the escape hatch.
function renderBanner(sources) {
  const hidden = Object.values(sources).reduce((n, s) => n + (Number(s.hidden_by_filter) || 0), 0);
  const b = $("banner");
  // The audio-first filter only applies to tracks — never blame it on an album/artist search.
  const applies = searchType() !== "album" && searchType() !== "artist";
  if (!hidden || !S.strict || !applies) { b.hidden = true; return; }
  b.hidden = false;
  b.innerHTML = `${hidden} result${hidden === 1 ? "" : "s"} hidden by the audio-first filter. ` +
    `<button type="button" id="showHidden">Show them</button>`;
  $("showHidden").onclick = () => { S.strict = false; syncChips(); doSearch(); };
}

/* ── rendering ─────────────────────────────────────────────────────────── */

function renderSkeletons() {
  $("results").innerHTML = Array.from({ length: 5 }, () => `<div class="skel" aria-hidden="true"></div>`).join("");
}

const findRow = (url) => S.results.find((r) => r.url === url);
const kindOf = (r) => r.kind || "track";
const isGone = (r) => r.available === false || (r.quality || {}).state === "unavailable";

function qualityCell(r) {
  const q = r.quality || {};
  if (isGone(r)) return `<span class="badge UNAVAILABLE">UNAVAILABLE</span>`;
  // Albums are whole playlists — checking one would mean opening every track on it.
  if (kindOf(r) !== "track") return "";
  if (q.state === "resolved") {
    const lab = esc(q.label || "GOOD");
    const detail = [q.abr ? Math.round(q.abr) + " kbps" : null, q.acodec].filter(Boolean).join(" · ");
    return `<span class="badge ${lab}" title="${esc(detail)}">${lab}${q.abr ? " " + Math.round(q.abr) : ""}</span>`;
  }
  const busy = checking.has(r.url) || toCheck.has(r.url);
  const failed = q.state === "error";
  return `<button type="button" class="badge ${failed ? "UNCHECKED" : "UNPROBED"}" data-check="${esc(r.url)}"
     data-fk="check" aria-label="${failed ? "Check again" : "Check quality"}: ${esc(r.title)}"
     ${busy ? "disabled" : ""}>${busy ? "CHECKING…" : failed ? "CHECK AGAIN" : "CHECK"}</button>`;
}

// `why` is either a few words of ours or a whole sentence from the Mac.
const because = (lead, why) => !why ? `${lead}.` : /[.!?]$/.test(why) ? `${lead}. ${why}` : `${lead} — ${why}.`;

function rowNote(r) {
  if (isGone(r)) return because("Can't be downloaded", r.why);
  if ((r.quality || {}).state === "error") return "Couldn't check right now — you can still pick it and send it.";
  return "";
}

function rowHtml(r, i) {
  const kind = kindOf(r);
  const isArtist = kind === "artist";
  const gone = !isArtist && isGone(r);
  const source = SOURCE_NAMES[r.source] ? r.source : "other";
  const title = r.title || "(no title)";
  const date = fmtDate(r.upload_date);
  // Each part is escaped here, so the line below can keep a real date from breaking at its hyphens.
  const sub = isArtist
    ? esc([r.genre, r.location].filter(Boolean).join(" · ") || "artist")
    : [esc(r.artist || r.uploader || ""),
       esc(kind === "album" ? (Number(r.track_count) ? Number(r.track_count) + " tracks" : "album") : fmtDur(r.duration)),
       /^\d{4}-\d{2}-\d{2}$/.test(date) ? `<span class="nw">${date}</span>` : esc(date)].filter(Boolean).join(" · ");
  const id = "c_" + i;
  const thumb = safeHttp(r.thumbnail), link = safeHttp(r.url);
  // No preview for YouTube even when the server offers previews: its media fetch is the step that fails most
  // (HTTP 403 when extraction and download leave from different IPs), and an audition isn't worth a request
  // from its ~300 videos/hour budget. The server refuses YouTube previews too (device/tg_ytdlp.py).
  const canPlay = supports("preview") && kind === "track" && !gone && r.source !== "youtube";
  const note = isArtist ? "" : rowNote(r);

  return `
    <div class="row${gone ? " gone" : ""}${isArtist ? " artist" : ""}" data-url="${esc(r.url)}">
      ${isArtist ? `<span></span>` : `<label class="pick" for="${id}"><input type="checkbox" id="${id}" data-fk="pick"
             data-url="${esc(r.url)}" ${gone ? "disabled" : ""}
             aria-label="Select ${esc(title)}"></label>`}
      <span class="art">
        ${thumb ? `<img class="thumb" src="${esc(thumb)}" alt="" loading="lazy" referrerpolicy="no-referrer">`
                : `<span class="thumb"></span>`}
        ${canPlay ? `<button type="button" class="play" data-play="${esc(r.url)}" data-fk="play"
             data-title="${esc(title)}">▶</button>` : ""}
      </span>
      <div class="meta">
        <div class="ttl">${isArtist
          ? `<button type="button" class="artistbtn" data-fk="artist">${esc(title)}</button>`
          : `<label for="${id}">${esc(title)}</label>`}</div>
        <div class="sub">${sub}</div>
        <div class="tags">
          <span class="pill ${source}">${esc(r.source)}</span>
          ${kind !== "track" ? `<span class="kind">${esc(kind)}</span>` : ""}
          ${isArtist ? `<span class="browse">releases ›</span>` : qualityCell(r)}
          ${link ? `<a class="open" href="${esc(link)}" target="_blank" rel="noopener noreferrer"
                       aria-label="Open ${esc(title)} on ${esc(SOURCE_NAMES[r.source] || "the web")}">open ↗</a>` : ""}
        </div>
        ${note ? `<div class="note">${esc(note)}</div>` : ""}
      </div>
    </div>`;
}

// Ticks and play state live outside the row markup, so toggling them rebuilds nothing.
function syncRows() {
  [...$("results").children].forEach((row) => {
    const url = row.dataset.url;
    const cb = row.querySelector('input[type="checkbox"]');
    if (cb) cb.checked = S.sel.has(url);
    const play = row.querySelector("[data-play]");
    if (!play) return;
    const current = S.nowPlaying === url, on = current && !audio.paused;
    play.setAttribute("aria-pressed", String(current));
    play.setAttribute("aria-label", `${on ? "Pause" : "Preview"} ${play.dataset.title}`);
    if (play.textContent !== (on ? "❚❚" : "▶")) play.textContent = on ? "❚❚" : "▶";
  });
}

// Rows are replaced one at a time, so a quality check doesn't reload every thumbnail
// or throw away where a keyboard / VoiceOver user was.
function render() {
  const box = $("results");
  if (S.searching) return;                          // skeletons are up; leave them
  if (!S.results.length) {
    renderEmpty(box);
    updateSelBar();
    return;
  }
  const html = S.results.map(rowHtml);
  const old = [...box.children];
  if (old.length !== html.length || old.some((n) => !n.classList.contains("row"))) {
    box.innerHTML = html.join("");
    [...box.children].forEach((n, i) => { n.tgHtml = html[i]; });
  } else {
    old.forEach((node, i) => {
      if (node.tgHtml === html[i]) return;
      const focus = node.contains(document.activeElement) ? document.activeElement.dataset.fk : null;
      const t = document.createElement("template");
      t.innerHTML = html[i].trim();
      const next = t.content.firstElementChild;
      next.tgHtml = html[i];
      const oldArt = node.querySelector("img.thumb"), newArt = next.querySelector("img.thumb");
      if (oldArt && newArt && oldArt.src === newArt.src) newArt.replaceWith(oldArt);
      node.replaceWith(next);
      if (focus) (next.querySelector(`[data-fk="${focus}"]`) || next.querySelector("input,button"))?.focus({ preventScroll: true });
    });
  }
  syncRows();
  updateSelBar();
}

function renderEmpty(box) {
  if (!S.searched || S.searchFailed) { box.replaceChildren(); return; }
  const meta = Object.values(S.sourceMeta);
  const allFailed = meta.length && meta.every((s) => s.status !== "ok" && s.status !== "unsupported");
  box.innerHTML = allFailed
    ? `<div class="empty">The sources didn't answer, so this isn't a real "no results".<br>
         <button type="button" id="again">Try again</button></div>`
    : `<div class="empty">No results.${S.strict && searchType() !== "album" && searchType() !== "artist"
         ? ` <button type="button" id="loosen">Try without the audio-first filter</button>` : ""}</div>`;
  if ($("again")) $("again").onclick = () => doSearch();
  if ($("loosen")) $("loosen").onclick = () => { S.strict = false; syncChips(); doSearch(); };
}

function updateSelBar() {
  const n = S.sel.size;
  const show = n > 0 && S.mode === "search";
  $("selbar").hidden = !show;
  document.body.classList.toggle("has-sel", show);
  syncDock();
  if (!n) return;
  const total = S.results.filter((r) => S.sel.has(r.url)).reduce((t, r) => t + (Number(r.duration) || 0), 0);
  $("selInfo").textContent = `${n} selected${total ? " · " + fmtDur(total) : ""}`;
  if (!S.sending) $("dlBtn").textContent = "Download " + n;
}

function syncDock() {
  const any = !$("selbar").hidden || !$("player").hidden;
  $("bars").hidden = !any;
  $("dock").classList.toggle("has-bars", any);
}

function onResultsChange(e) {
  const cb = e.target.closest('input[type="checkbox"]');
  if (!cb) return;
  const url = cb.dataset.url;
  if (cb.checked) { S.sel.add(url); requestCheck(url); }
  else { S.sel.delete(url); toCheck.delete(url); }
  render();
}

function onResultsClick(e) {
  const row = e.target.closest(".row");
  if (!row) return;
  const url = row.dataset.url;
  const check = e.target.closest("[data-check]");
  if (check) return requestCheck(url);
  if (e.target.closest("[data-play]")) { const r = findRow(url); return togglePlay(url, r && r.title); }
  if (e.target.closest("a")) return;
  if (row.classList.contains("artist")) {
    // Tapping an artist re-runs the search scoped to their releases — no extra endpoint needed.
    const r = findRow(url);
    $("q").value = r ? r.title : "";
    if (supports("search-types")) S.type = "album";
    syncChips();
    return doSearch();
  }
  if (e.target.closest("label,input")) return;      // the browser toggles these itself
  row.querySelector('input[type="checkbox"]')?.click();
}

/* ── checking a pick (quality + date, and whether it can be had at all) ──── */

// Each check is a full yt-dlp run against the source, so only what the person picks is checked.
const toCheck = new Set();                         // waiting for the debounce
const checking = new Map();                        // url -> in-flight promise
let checkTimer = 0;

function requestCheck(url) {
  const r = findRow(url);
  if (!r || kindOf(r) !== "track" || isGone(r)) return;
  if ((r.quality || {}).state === "resolved" || checking.has(url)) return;
  toCheck.add(url);
  clearTimeout(checkTimer);
  checkTimer = setTimeout(flushChecks, 350);       // several quick ticks become one request
  render();
}

function flushChecks() {
  clearTimeout(checkTimer);
  while (toCheck.size) {
    const batch = [...toCheck].slice(0, MAX_CHECK);
    batch.forEach((u) => toCheck.delete(u));
    const done = probe(batch).finally(() => { batch.forEach((u) => checking.delete(u)); render(); });
    batch.forEach((u) => checking.set(u, done));
  }
  render();
}

async function probe(urls) {
  let results = {};
  try {
    const r = await api("/probe", { method: "POST", body: JSON.stringify({ urls }), timeout: 90000 });
    if (r.status === 401) setSrcStatus(AUTH_ERR, true);
    if (r.ok) {
      const data = await r.json();
      results = data.results || {};
      if ("pause" in data) setPause(data.pause);
    }
  } catch (e) { /* shown per row as "couldn't check" */ }
  urls.forEach((u) => applyCheck(u, results[u]));
}

// Why a source will never hand this over — or "" if we simply don't know.
function goneReason(p) {
  if (p.code === "bot_check" || p.error === "bot_check") return "";      // "couldn't check", not "unavailable"
  if (p.error === "preview_only") return "only a 30-second preview is offered";
  // A Mac that sorts its failures: only these two codes mean it can't be had, and it says why.
  // Anything else it names (network, other…) is just a check that didn't work.
  if (p.state === "error" && p.code) {
    if (p.code !== "unavailable" && p.code !== "unsupported") return "";
    return String(p.message || (p.code === "unsupported" ? "That link isn't supported." : "It isn't available."));
  }
  // An older one passes yt-dlp's own words through.
  if (p.error === "purchase_required") return "it has to be bought first";
  if (p.state === "unavailable" || (p.state === "resolved" && p.available === false)) return "the source won't provide it";
  const text = [p.error, p.message].filter(Boolean).join(" ");
  if (p.state === "error" && !BLOCKED.test(text)) {
    if (/drm/i.test(text)) return "it's copy-protected";
    if (/confirm your age|age.?restricted/i.test(text)) return "it's age-restricted";
    if (/members.?only|join this channel/i.test(text)) return "it's for channel members only";
    if (/private video|video unavailable|has been removed|not available in your country/i.test(text))
      return "it isn't available";
  }
  return "";
}

function applyCheck(url, p) {
  const r = findRow(url);
  if (!r) return;                                   // a newer search replaced it
  if (!p) { r.quality = { state: "error" }; return; }
  const why = goneReason(p);
  if (why) {
    r.quality = { state: "unavailable" };
    r.available = false;
    r.why = why;
    if (S.sel.delete(url)) toast(because(`Unticked “${r.title}”`, why), "err");
  } else if (p.state === "resolved") {
    r.quality = p;
    r.upload_date = p.upload_date || r.upload_date;
  } else {
    r.quality = { state: "error", code: p.code || null };
  }
}

/* ── download selected ─────────────────────────────────────────────────── */

async function downloadSelected() {
  if (!S.sel.size || S.sending) return;
  S.sending = true;
  $("dlBtn").disabled = true;
  // Give checks the person's picks already started a moment to finish, so a
  // 30-second preview doesn't get queued. Never hold the send hostage to them.
  flushChecks();
  const pending = [...S.sel].map((u) => checking.get(u)).filter(Boolean);
  if (pending.length) {
    $("dlBtn").textContent = "Checking…";
    await Promise.race([Promise.allSettled(pending), new Promise((done) => setTimeout(done, 8000))]);
  }
  const urls = [...S.sel];
  if (urls.length) {
    $("dlBtn").textContent = "Sending…";
    const out = await addLinks(urls, false);
    out.sent.forEach((s) => S.sel.delete(s.url));   // anything not sent stays ticked
    if (out.sent.length && !S.features.size) await refreshFeatures();
    const sum = sendSummary(out);
    setSrcStatus(sum.text, sum.cls === "err");
    toast(sum.text, sum.cls, supports("status") && out.sent.length
      ? { label: "View", run: () => showMode("jobs") } : null);
    pollSoon(0);
  }
  S.sending = false;
  $("dlBtn").disabled = false;
  render();
}

/* ── notices ───────────────────────────────────────────────────────────── */

function setPause(p) {
  S.pause = p && typeof p === "object" ? p : null;
  renderNotices();
}

function renderNotices() {
  const set = (id, text) => { if ($(id).textContent !== text) $(id).textContent = text; };
  const offline = navigator.onLine === false;
  $("offlineNote").hidden = !offline;

  const p = S.pause;
  if (p) {
    const yt = !p.source || p.source === "youtube";
    set("pauseTitle", yt ? "YouTube downloads are on hold" : "Some downloads are on hold");
    set("pauseText", [String(p.message || "YouTube asked the Mac to prove it isn't a bot."),
      nextTryText(p.next_try_at), yt ? "This only affects YouTube." : ""].filter(Boolean).join(" "));
  }
  $("pauseNote").hidden = !p;

  const w = J.data && J.data.worker;
  const dead = !!(w && w.alive === false);
  if (dead) set("workerText", "Anything you send waits in line until it's back." +
    (Number(w.seen_at) ? ` Last seen ${fmtClock(w.seen_at)}.` : ""));
  $("workerNote").hidden = !dead;
}

/* ── downloads: what the mini actually did (GET /status, POST /retry) ───── */

const J = {
  data: null,            // last good /status answer
  at: 0,                 // …and when it arrived
  error: "",             // "" | auth | net | bad
  fails: 0,
  timer: 0,
  ctrl: null,
  again: false,
  gen: 0,                // bumps when settings change, so late answers are dropped
  justSent: [],
  justSentAt: 0,
  followStatus: false,
  labels: new Map(),     // job id -> last label, to announce changes
  busy: new Set(),
  blocked: {},           // source -> until when the server said not to retry it (a 429)
  boostUntil: 0,         // just after a retry: look often, the worker is about to move
  confirmAll: 0,
};

const CODE_TEXT = {
  bot_check: "YouTube asked for a sign-in to prove this isn't a bot.",
  unavailable: "That video or track isn't available.",
  unsupported: "That link isn't supported.",
  network: "The Mac had a network problem.",
  already_have: "Downloaded before, so nothing new was saved.",
  other: "The download didn't work.",
};

const jobList = () => (J.data ? J.data.jobs.filter((j) => j && j.id !== undefined) : []);
const canPoll = () => supports("status") && settingsOk() && !document.hidden && navigator.onLine !== false;

function stopPolling() {
  clearTimeout(J.timer);
  J.timer = 0;
  if (J.ctrl) J.ctrl.abort();
  J.ctrl = null;
}

function pollSoon(ms) {
  clearTimeout(J.timer);
  J.timer = 0;
  if (ms === null || !canPoll()) return;
  J.timer = setTimeout(poll, ms);
}

// Quick while something is moving, slow when it's only waiting, slower when nothing is happening.
function nextDelay() {
  if (J.error === "auth") return null;              // only new settings can fix this
  if (J.error) return Math.min(60000, 5000 * 2 ** Math.min(J.fails - 1, 4));
  const jobs = jobList();
  const alive = !J.data || !J.data.worker || J.data.worker.alive !== false;
  const held = (j) => S.pause && j.source === S.pause.source;
  if (alive && jobs.some((j) => j.state === "downloading" || (j.state === "queued" && !held(j)))) return 5000;
  if (Date.now() < J.boostUntil) return 5000;
  if (Date.now() - J.justSentAt < 60000 && J.justSent.some((s) => !jobs.some((j) => j.id === s.id))) return 5000;
  if (S.pause || jobs.some((j) => j.state === "waiting" || j.state === "queued")) return 30000;
  return 60000;
}

async function poll() {
  if (!canPoll()) return;
  if (J.ctrl) { J.again = true; return; }           // never two at once
  const ctrl = J.ctrl = new AbortController();
  const gen = J.gen;
  try {
    const r = await api("/status", { signal: ctrl.signal, timeout: 15000 });
    const d = r.ok ? await r.json().catch(() => null) : null;
    if (gen !== J.gen || ctrl.signal.aborted) return;
    if (r.status === 404) {                         // an older server: quietly drop the panel
      applyFeatures([...S.features].filter((f) => f !== "status"));
      return;
    }
    if (r.status === 401) J.error = "auth";
    else if (d && Array.isArray(d.jobs)) {
      J.data = d; J.at = Date.now(); J.error = ""; J.fails = 0;
      S.pause = d.pause && typeof d.pause === "object" ? d.pause : null;
    } else { J.error = "bad"; J.fails++; }
  } catch (e) {
    if (gen !== J.gen || ctrl.signal.aborted) return;
    J.error = "net"; J.fails++;
  } finally {
    if (J.ctrl === ctrl) J.ctrl = null;
  }
  renderJobs();
  const again = J.again;
  J.again = false;
  pollSoon(again ? 0 : nextDelay());
}

function resetJobs() {
  stopPolling();
  J.gen++;
  Object.assign(J, { data: null, at: 0, error: "", fails: 0, justSent: [], followStatus: false,
                     blocked: {}, boostUntil: 0 });
  J.labels.clear();
  J.busy.clear();
  renderJobs();
}

function shortUrl(url) {
  try {
    const u = new URL(url);
    const v = u.searchParams.get("v") || u.searchParams.get("list");
    const s = u.hostname.replace(/^www\./, "") + u.pathname.replace(/\/$/, "") + (v ? " " + v : "");
    return s.length > 70 ? s.slice(0, 69) + "…" : s;
  } catch (e) { return String(url || "link"); }
}

function jobTitle(job) {
  if (job.title) return String(job.title);
  if (Array.isArray(job.files) && job.files.length === 1) return String(job.files[0]).replace(/\.[a-z0-9]{2,4}$/i, "");
  return shortUrl(job.url);
}

// Turns one server job into the words on its card. "Saved" only ever means state=done.
function jobView(job) {
  const alive = !J.data || !J.data.worker || J.data.worker.alive !== false;
  const paused = !!(S.pause && job.source === S.pause.source);
  const reason = String(job.message || "") || CODE_TEXT[job.code] || "";
  const v = { label: "Unknown", tone: "idle", msg: reason, when: "", retry: "" };
  switch (job.state) {
    case "queued":
      v.label = paused ? "On hold" : "Waiting";
      v.tone = paused ? "warn" : "idle";
      v.msg = alive ? "In line — not downloaded yet." : "Not downloaded yet. The downloader isn't running.";
      if (paused) v.when = nextTryText(S.pause.next_try_at);
      break;
    case "downloading":
      v.label = alive ? "Downloading" : "Stalled";
      v.tone = alive ? "busy" : "warn";
      v.msg = alive ? "Not finished yet." : "The downloader stopped responding part-way.";
      break;
    case "waiting":
      v.label = "On hold"; v.tone = "warn";
      v.msg = reason || "Waiting to try again.";
      // The job's own time if it has one, else its source's pause.
      v.when = Number(job.next_try_at) ? nextTryText(job.next_try_at)
             : paused ? nextTryText(S.pause.next_try_at)
             : /try again (shortly|by itself)/i.test(v.msg) ? "" : "It will try again by itself.";
      v.retry = "Try now";
      break;
    case "done": {
      v.tone = "ok";
      const files = Array.isArray(job.files) ? job.files : [];
      if (job.code === "already_have") { v.label = "Already have it"; v.msg = reason; }
      else {
        v.label = "Saved";
        v.msg = String(job.message || "") ||
          (files.length > 1 ? `${files.length} files saved on the Mac.` : "Saved on the Mac.");
      }
      break;
    }
    case "failed":
      v.label = "Failed"; v.tone = "err";
      v.msg = reason || CODE_TEXT.other;
      v.retry = "Retry";
      break;
  }
  return v;
}

// A 429 belongs to one source; the others can still be retried.
const blockedLeft = (source) => Math.max(0, (J.blocked[source] || 0) - Date.now());
const retryableFailed = () => jobList().filter((j) => j.state === "failed" && !NOT_RETRYABLE.has(j.code));

function jobNode(job, v) {
  const source = SOURCE_NAMES[job.source] ? job.source : "other";
  const link = safeHttp(job.url);
  const wait = blockedLeft(job.source), blocked = wait > 0;
  const title = jobTitle(job);
  let retry = null;
  if (v.retry) {
    const busy = J.busy.has(job.id);
    retry = el("button", { class: "ghost retry", type: "button", "data-retry": job.id,
      disabled: busy || blocked, "aria-label": `${v.retry}: ${title}`,
      text: busy ? "Asking…" : blocked ? `Wait ${fmtSpan(wait / 1000)}` : v.retry });
  }
  return el("li", { class: "job tone-" + v.tone },
    el("div", { class: "jhead" },
      el("span", { class: "jstate", text: v.label }),
      el("span", { text: Number(job.added_at) ? "sent " + fmtClock(job.added_at) : "" })),
    el("div", { class: "jtitle", text: title }),
    v.msg ? el("div", { class: "jmsg", text: v.msg }) : null,
    v.when ? el("div", { class: "jwhen", text: v.when }) : null,
    el("div", { class: "jfoot" },
      el("span", { class: "pill " + source, text: SOURCE_NAMES[source] || "link" }),
      link ? el("a", { class: "open", href: link, target: "_blank", rel: "noopener noreferrer",
                       "aria-label": "Open the link for " + title, text: "open ↗" }) : null,
      retry));
}

// Only cards whose words changed are rebuilt, so polling doesn't move focus or flicker.
function renderList(box, jobs) {
  const old = new Map([...box.children].map((n) => [n.dataset.key, n]));
  const focused = box.contains(document.activeElement)
    ? { key: document.activeElement.closest("li")?.dataset.key, tag: document.activeElement.tagName } : null;
  const next = jobs.map((job) => {
    const key = String(job.id);
    const v = job.placeholder ? job.view : jobView(job);
    const sig = JSON.stringify([v, jobTitle(job), job.url, job.added_at, J.busy.has(job.id),
      Math.ceil(blockedLeft(job.source) / 60000)]);
    const prev = old.get(key);
    if (prev && prev.tgSig === sig) return prev;
    const node = jobNode(job, v);
    node.dataset.key = key;
    node.tgSig = sig;
    return node;
  });
  if (next.length !== box.children.length || next.some((n, i) => box.children[i] !== n)) {
    box.replaceChildren(...next);
    if (focused) {
      const li = next.find((n) => n.dataset.key === focused.key);
      li?.querySelector(focused.tag)?.focus({ preventScroll: true });
    }
  }
}

function renderSent() {
  const jobs = jobList();
  const rows = J.justSent.map((s) => jobs.find((j) => j.id === s.id) || {
    id: s.id, url: s.url, source: "", placeholder: true,
    view: { label: "Sent", tone: "idle", msg: "Not downloaded yet — waiting for the Mac to list it.", when: "", retry: "" },
  });
  renderList($("sentList"), rows);

  // The line under the Send button follows the truth, not the moment of sending.
  if (!J.followStatus || !J.justSent.length || !J.data) return;
  const states = rows.map((r) => (r.placeholder ? "queued" : r.state));
  const labels = rows.map((r) => (r.placeholder ? r.view.label : jobView(r).label));
  if (states.includes("failed")) setStatus("Failed — see below.", "err");
  else if (labels.includes("On hold") || labels.includes("Stalled")) setStatus("On hold — not downloaded yet. See below.", "busy");
  else if (states.includes("downloading")) setStatus("Downloading now — not finished yet.", "busy");
  else if (states.every((s) => s === "done")) setStatus("✓ Done — details below.", "ok");
  else setStatus("Queued — not downloaded yet.", "busy");
}

function renderJobs() {
  const jobs = jobList();

  let msg = "";
  if (J.error === "auth") msg = AUTH_ERR;
  else if (J.error) msg = (J.error === "net" ? reachErr() : "The Mac's answer didn't make sense.") +
    (J.at ? ` Showing what it said at ${fmtClock(J.at / 1000)}.` : "");
  else if (!J.data) msg = settingsOk() ? "Asking the Mac…" : SETUP_ERR;
  else if (!jobs.length) msg = "Nothing sent yet. Links you send show up here with what happened to them.";
  if ($("jobsMsg").textContent !== msg) $("jobsMsg").textContent = msg;
  $("jobsMsg").className = "hint " + (J.error ? "err" : "");

  // The button promises only what one /retry call will do.
  const failed = jobs.filter((j) => j.state === "failed").length;
  const can = retryableFailed().length, now = Math.min(can, MAX_RETRY);
  $("retryAll").hidden = now === 0;
  $("retryAll").textContent = Date.now() < J.confirmAll ? `Tap again to retry ${now}`
    : can > MAX_RETRY ? `Retry ${now} failed`
    : now < failed ? `Retry ${now} of ${failed} failed` : `Retry all failed (${now})`;
  $("retryAll").disabled = J.busy.has("*");

  renderList($("jobs"), jobs);
  renderSent();
  renderBadge(jobs);
  renderNotices();

  // Say out loud when something finishes, fails or gets held.
  jobs.forEach((j) => {
    const label = jobView(j).label;
    const before = J.labels.get(j.id);
    if (before && before !== label && ["Saved", "Already have it", "Failed", "On hold"].includes(label))
      announce(`${jobTitle(j)}: ${label}`);
    J.labels.set(j.id, label);
  });
}

// Tab badge: new failures in red, otherwise how many aren't finished.
function renderBadge(jobs) {
  const failed = jobs.filter((j) => j.state === "failed");
  if (S.mode === "jobs" && failed.length)
    localStorage.setItem(LS.seenFail, String(Math.max(...failed.map((j) => Number(j.updated_at) || 0))));
  const seen = Number(localStorage.getItem(LS.seenFail)) || 0;
  const fresh = failed.filter((j) => (Number(j.updated_at) || 0) > seen).length;
  const open = jobs.filter((j) => ["queued", "downloading", "waiting"].includes(j.state)).length;
  const n = fresh || open;
  $("jobsCount").hidden = !n;
  $("jobsCount").textContent = n || "";
  $("jobsCount").classList.toggle("bad", !!fresh);
  $("tabJobs").setAttribute("aria-label",
    "Downloads" + (open ? `, ${open} not finished` : "") + (fresh ? `, ${fresh} newly failed` : ""));
}

async function retry(body, key) {
  if (J.busy.has(key)) return;
  J.busy.add(key);
  // Noted before asking, because the list can change while we wait.
  const target = body.id ? jobList().find((j) => j.id === body.id) : null;
  const sources = [...new Set((body.id ? [target] : retryableFailed()).filter(Boolean).map((j) => j.source))];
  renderJobs();
  let msg, cls = "err";
  try {
    const r = await api("/retry", { method: "POST", body: JSON.stringify(body) });
    const d = await r.json().catch(() => ({}));
    if (r.ok && d.ok) {
      const n = Number(d.retried) || 0, skipped = Number(d.skipped) || 0;
      const held = !!(target && S.pause && target.source === S.pause.source);
      msg = n === 0 ? (skipped ? "Nothing was retried." : "Nothing needed retrying.")
          : held && n === 1 ? "Asked the Mac to try it — not downloaded yet."
          : n === 1 ? "Back in line — not downloaded yet."
          : `${n} back in line — not downloaded yet.`;
      if (skipped) msg += ` ${skipped} left as failed.`;
      cls = n ? "ok" : "";
      J.boostUntil = Date.now() + 30000;
    } else if (r.status === 429) {
      const wait = Math.max(1, Number(d.retry_after) || 300);
      // Only hold buttons when it's clear which source refused.
      const only = sources.length === 1 ? sources[0] : "";
      if (only) {
        J.blocked[only] = Date.now() + wait * 1000;
        setTimeout(renderJobs, wait * 1000 + 500);
      }
      msg = `${SOURCE_NAMES[only] ? SOURCE_NAMES[only] + " is s" : "S"}till on hold. You can try again in ${fmtSpan(wait)}.`;
    } else if (r.status === 404) msg = "The Mac no longer has that one.";
    else if (r.status === 409) msg = "That one can't be retried right now.";
    else if (r.status === 401) msg = AUTH_ERR;
    else msg = `The Mac answered with an error (${r.status}).`;
  } catch (e) {
    msg = reachErr();
  }
  J.busy.delete(key);
  toast(msg, cls);
  renderJobs();
  stopPolling();
  pollSoon(0);
}

function onRetryClick(e) {
  const b = e.target.closest("[data-retry]");
  if (b) retry({ id: b.dataset.retry }, b.dataset.retry);
}

// Retrying a long list is a lot of downloading — ask for a second tap.
function onRetryAll() {
  if (retryableFailed().length > 1 && Date.now() >= J.confirmAll) {
    J.confirmAll = Date.now() + 4000;
    setTimeout(renderJobs, 4100);
    renderJobs();
    return;
  }
  J.confirmAll = 0;
  retry({ all_failed: true }, "*");
}

/* ── audition player ───────────────────────────────────────────────────── */

// An <audio> element cannot send an Authorization header, so /preview returns an
// unguessable, expiring id and the resulting URL is itself the capability.
// Only offered when the server lists "preview" in /health.
const audio = new Audio();
audio.preload = "auto";
// Keep it in the DOM: more predictable media handling, and inspectable by tests.
audio.hidden = true;
window.addEventListener("DOMContentLoaded", () => document.body.appendChild(audio));
const previewIds = new Map();                    // source url -> preview id

async function requestPreview(url) {
  if (previewIds.has(url)) return previewIds.get(url);
  const r = await api("/preview", { method: "POST", body: JSON.stringify({ url }), timeout: 60000 });
  if (!r.ok) throw new Error("preview " + r.status);
  const d = await r.json().catch(() => ({}));
  if (!d.id) throw new Error("no preview id");
  previewIds.set(url, d.id);
  return d.id;
}

async function togglePlay(url, title) {
  if (S.nowPlaying === url && audio.src) {       // same row → pause/resume
    if (audio.paused) audio.play().catch(() => {}); else audio.pause();
    syncPlayer(); return;
  }
  S.nowPlaying = url;
  audio.pause();
  audio.removeAttribute("src");
  $("player").hidden = false;
  document.body.classList.add("has-player");
  syncDock();
  $("pTitle").textContent = title || "…";
  $("pTime").textContent = "buffering…";
  $("pSeek").value = "0";
  syncPlayer();
  try {
    const id = await requestPreview(url);
    if (S.nowPlaying !== url) return;             // user moved on while we were fetching
    audio.src = apiBase() + "/preview/" + encodeURIComponent(id);
    await audio.play();
    prebufferNext(url);
  } catch (e) {
    if (S.nowPlaying !== url) return;
    // iPhones may refuse to start audio after a wait; the file is ready, so one more tap does it.
    if (e.name === "NotAllowedError") { $("pTime").textContent = "tap ▶"; syncPlayer(); return; }
    $("pTitle").textContent = "Couldn't preview this one";
    $("pTime").textContent = "";
    S.nowPlaying = null;
    syncPlayer();
  }
}

// Warm the next track's preview so skipping down the list is instant — but never on YouTube,
// where an unasked-for fetch counts against the Mac.
function prebufferNext(url) {
  const i = S.results.findIndex((r) => r.url === url);
  const next = S.results.slice(i + 1).find((r) => kindOf(r) === "track" && !isGone(r));
  if (next && next.source !== "youtube") requestPreview(next.url).catch(() => {});
}

function stopPlayer() {
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  S.nowPlaying = null;
  $("player").hidden = true;
  document.body.classList.remove("has-player");
  syncDock();
  syncPlayer();
}

// Keep the row buttons and the player bar in agreement.
function syncPlayer() {
  const playing = !!(S.nowPlaying && !audio.paused);
  $("playPause").textContent = playing ? "❚❚" : "▶";
  $("playPause").setAttribute("aria-label", playing ? "Pause" : "Play");
  syncRows();
}

/* ── chrome: tabs, chips, settings ─────────────────────────────────────── */

const TABS = [["search", "tabSearch", "viewSearch"], ["paste", "tabPaste", "viewPaste"], ["jobs", "tabJobs", "viewJobs"]];

function showMode(mode) {
  S.mode = mode;
  TABS.forEach(([m, tab, view]) => {
    $(view).hidden = m !== mode;
    $(tab).setAttribute("aria-selected", String(m === mode));
    $(tab).tabIndex = m === mode ? 0 : -1;
  });
  updateSelBar();
  if (mode === "jobs") { renderJobs(); pollSoon(0); }
}

function onTabKey(e) {
  const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
  if (!step) return;
  e.preventDefault();
  const open = TABS.filter(([, tab]) => !$(tab).hidden);
  const i = open.findIndex(([m]) => m === S.mode);
  const [mode, tab] = open[(i + step + open.length) % open.length];
  showMode(mode);
  $(tab).focus();
}

function showSettings(on) {
  const open = on === undefined ? $("settings").hidden : on;
  $("settings").hidden = !open;
  $("gear").setAttribute("aria-expanded", String(open));
  if (open) window.scrollTo(0, 0);
}

function syncChips() {
  document.querySelectorAll(".chip[data-src]").forEach((c) => {
    c.setAttribute("aria-pressed", String(!!S.sources[c.dataset.src]));
  });
  const type = searchType();
  document.querySelectorAll(".chip[data-type]").forEach((c) => {
    c.setAttribute("aria-pressed", String(c.dataset.type === type));
  });
  $("strictChip").setAttribute("aria-pressed", String(S.strict));
  // The audio-first filter only sorts video-vs-audio among tracks; it's moot for albums/artists.
  $("strictChip").disabled = type === "album" || type === "artist";
  $("strictHint").textContent =
    type === "artist" ? "Searching artists — tap one to see their albums & EPs. SoundCloud can't search artists."
    : type === "album" ? "Searching albums & EPs. SoundCloud can't search albums, so it won't contribute."
    : S.strict ? "Audio-first hides music videos & reactions — official audio, lyric and visualiser uploads only."
    : "Showing everything, music videos included.";
  localStorage.setItem(LS.src, JSON.stringify(S.sources));
  localStorage.setItem(LS.strict, S.strict ? "1" : "0");
  localStorage.setItem(LS.type, S.type);
}

/* ── installed app: updates ────────────────────────────────────────────── */

function registerServiceWorker() {
  if (!("serviceWorker" in navigator)) return;
  const sw = navigator.serviceWorker;
  // A running app keeps its old code until reloaded — say so rather than reloading under someone.
  sw.addEventListener("message", (e) => {
    if (e.data && e.data.version && e.data.version !== APP_VERSION) $("updateNote").hidden = false;
  });
  sw.addEventListener("controllerchange", () => sw.controller?.postMessage("version"));
  sw.startMessages?.();
  sw.register("sw.js", { updateViaCache: "none" }).then((reg) => {
    sw.controller?.postMessage("version");
    document.addEventListener("visibilitychange", () => { if (!document.hidden) reg?.update().catch(() => {}); });
  }).catch(() => {});
}

/* ── boot ──────────────────────────────────────────────────────────────── */

window.addEventListener("DOMContentLoaded", () => {
  $("version").textContent = "v" + APP_VERSION;
  $("api").value = localStorage.getItem(LS.api) || DEFAULT_API;
  $("token").value = token();
  try {
    const saved = JSON.parse(localStorage.getItem(LS.src) || "null");
    if (saved) S.sources = { ...S.sources, ...saved };
  } catch (e) { /* ignore malformed prefs */ }
  if (localStorage.getItem(LS.strict) === "0") S.strict = false;
  const savedType = localStorage.getItem(LS.type);
  if (["any", "artist", "album", "track"].includes(savedType)) S.type = savedType;
  loadFeatures();

  $("gear").onclick = () => showSettings();
  $("settings").onsubmit = saveSettings;
  $("tabSearch").onclick = () => showMode("search");
  $("tabPaste").onclick = () => showMode("paste");
  $("tabJobs").onclick = () => showMode("jobs");
  document.querySelector('[role="tablist"]').addEventListener("keydown", onTabKey);
  $("searchForm").onsubmit = doSearch;
  $("results").addEventListener("change", onResultsChange);
  $("results").addEventListener("click", onResultsClick);
  $("go").onclick = sendPasted;
  $("url").addEventListener("keydown", (e) => { if ((e.metaKey || e.ctrlKey) && e.key === "Enter") sendPasted(); });
  $("url").addEventListener("input", () => { J.followStatus = false; setStatus(""); });
  $("dlBtn").onclick = downloadSelected;
  $("clearSel").onclick = () => { S.sel.clear(); toCheck.clear(); render(); };
  $("jobs").addEventListener("click", onRetryClick);
  $("sentList").addEventListener("click", onRetryClick);
  $("retryAll").onclick = onRetryAll;
  $("refreshJobs").onclick = () => { refreshFeatures(); stopPolling(); pollSoon(0); };
  $("reloadApp").onclick = () => location.reload();

  document.querySelectorAll(".chip[data-src]").forEach((c) => {
    c.onclick = () => { S.sources[c.dataset.src] = !S.sources[c.dataset.src]; syncChips(); };
  });
  $("strictChip").onclick = () => { S.strict = !S.strict; syncChips(); if (S.searched) doSearch(); };
  document.querySelectorAll(".chip[data-type]").forEach((c) => {
    c.onclick = () => { S.type = c.dataset.type; syncChips(); if (S.searched) doSearch(); };
  });

  if ("ResizeObserver" in window) new ResizeObserver(() =>
    document.documentElement.style.setProperty("--dock", $("bars").offsetHeight + "px")).observe($("bars"));

  // Poll only while someone can see the page.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { stopPolling(); return; }
    if (Date.now() - featuresAt > 5 * 60 * 1000) refreshFeatures();
    pollSoon(0);
  });
  window.addEventListener("online", () => { renderNotices(); refreshFeatures(); pollSoon(0); });
  window.addEventListener("offline", () => { renderNotices(); stopPolling(); });
  setInterval(() => { if (!document.hidden) renderNotices(); }, 30000);

  $("tabJobs").hidden = !supports("status");
  $("typeChips").hidden = !supports("search-types");
  syncChips();
  renderNotices();

  // Share-target / deep link: ?url=… (or ?text=… from share sheets) → paste tab, auto-send.
  const p = new URLSearchParams(location.search);
  const shared = ["url", "text", "title"].map((k) => extractLinks(p.get(k))).find((l) => l.length);
  if (shared) {
    showMode("paste");
    $("url").value = shared.join("\n");
    history.replaceState({}, "", location.pathname);
  } else {
    showMode("search");
  }

  if (!settingsOk()) {
    showSettings(true);
    const stored = localStorage.getItem(LS.api);
    const problem = stored ? normaliseApi(stored).error : "";
    settingsMessage(problem || (shared ? "Add the Mac's address and token, and your link is sent." : ""),
                    problem ? "err" : "busy");
    if (shared) { S.pendingShare = true; setStatus("Not sent yet — finish Settings first.", "busy"); }
    refreshFeatures();
  } else if (shared) {
    if (S.features.size) { refreshFeatures(); sendPasted(); }
    else {
      // Learn what the server can do before sending, so the result can be followed.
      setStatus("Sending…", "busy");
      $("go").disabled = true;
      refreshFeatures().then(() => { $("go").disabled = false; sendPasted(); });
    }
  } else {
    refreshFeatures();
    pollSoon(0);
  }

  audio.addEventListener("timeupdate", () => {
    if (!audio.duration || !isFinite(audio.duration)) return;
    $("pSeek").value = String(Math.round((audio.currentTime / audio.duration) * 1000));
    $("pTime").textContent = fmtDur(audio.currentTime) + " / " + fmtDur(audio.duration);
  });
  audio.addEventListener("play", syncPlayer);
  audio.addEventListener("pause", syncPlayer);
  audio.addEventListener("ended", syncPlayer);
  audio.addEventListener("error", () => {
    if (!S.nowPlaying || !audio.getAttribute("src")) return;
    $("pTitle").textContent = "Preview failed to load";
    S.nowPlaying = null; syncPlayer();
  });
  $("playPause").onclick = () => { audio.paused ? audio.play().catch(() => {}) : audio.pause(); };
  $("pClose").onclick = stopPlayer;
  $("pSeek").oninput = () => {
    if (audio.duration && isFinite(audio.duration)) {
      audio.currentTime = (Number($("pSeek").value) / 1000) * audio.duration;
    }
  };

  registerServiceWorker();
});
