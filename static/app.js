"use strict";

const $ = (id) => document.getElementById(id);

// ---- Tabs ----
document.querySelectorAll(".tab").forEach((t) => {
  t.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((x) => x.classList.remove("active"));
    t.classList.add("active");
    const tab = t.dataset.tab;
    $("panel-url").hidden = tab !== "url";
    $("panel-image").hidden = tab !== "image";
  });
});

// ---- Settings (AI engine: Claude key / model / vision) ----
const MODEL_LABEL = {
  "claude-sonnet-5-5": "Sonnet 5.5",
  "claude-haiku-5-5": "Haiku 5.5",
  "claude-opus-5-5": "Opus 5.5",
};

function getSettings() {
  return {
    claude_key: localStorage.getItem("qc_claude_key") || "",
    claude_model: localStorage.getItem("qc_claude_model") || "claude-sonnet-5-5",
    vision: localStorage.getItem("qc_vision") !== "0",
  };
}

function updateAiStatus() {
  const el = $("aiStatus");
  if (!el) return;
  const s = getSettings();
  if (s.claude_key) {
    el.textContent = `Claude ${MODEL_LABEL[s.claude_model] || s.claude_model}${s.vision ? " · vision on" : ""}`;
    el.classList.add("claude");
  } else {
    el.textContent = "Free fallback (Groq · text only)";
    el.classList.remove("claude");
  }
}

function initSettings() {
  const s = getSettings();
  if ($("claudeKey")) $("claudeKey").value = s.claude_key;
  if ($("claudeModel")) $("claudeModel").value = s.claude_model;
  if ($("useVision")) $("useVision").checked = s.vision;
  updateAiStatus();
}

$("settingsBtn").addEventListener("click", () => {
  const p = $("settingsPanel");
  p.hidden = !p.hidden;
  $("settingsBtn").classList.toggle("on", !p.hidden);
});
$("saveSettings").addEventListener("click", () => {
  localStorage.setItem("qc_claude_key", $("claudeKey").value.trim());
  localStorage.setItem("qc_claude_model", $("claudeModel").value);
  localStorage.setItem("qc_vision", $("useVision").checked ? "1" : "0");
  updateAiStatus();
  $("settingsPanel").hidden = true;
  $("settingsBtn").classList.remove("on");
});
$("clearKey").addEventListener("click", () => {
  $("claudeKey").value = "";
  localStorage.removeItem("qc_claude_key");
  updateAiStatus();
});
initSettings();

// ---- helpers ----
function showLoader(text) { $("loaderText").textContent = text; $("loader").hidden = false; $("errorBox").hidden = true; }
function hideLoader() { $("loader").hidden = true; }
function showError(msg) { const e = $("errorBox"); e.textContent = msg; e.hidden = false; hideLoader(); }
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
function statClass(status) { return ({ Pass: "pass", Fail: "fail", Warning: "warn", Info: "info", Manual: "manual", "N/A": "na" }[status] || "manual"); }
function titleCase(s) { s = String(s || "").trim(); if (!s) return ""; if (s.toUpperCase() === "N/A") return "N/A"; return s.charAt(0).toUpperCase() + s.slice(1).toLowerCase(); }

// =================== URL SCAN ===================
$("runUrl").addEventListener("click", runUrl);
$("url").addEventListener("keydown", (e) => { if (e.key === "Enter") runUrl(); });

async function runUrl() {
  const url = $("url").value.trim();
  if (!url) { showError("Enter a URL to QC."); return; }
  $("results").hidden = true;
  $("runUrl").disabled = true;
  const s = getSettings();
  showLoader(s.claude_key && s.vision
    ? "Rendering the page, running 77 checkpoints, and asking Claude to read the screenshot and judge the copy & layout… (this can take 15–30s)"
    : "Rendering the page in a headless browser, running 77 checkpoints, pinning problems on a screenshot, and asking the AI auditor… (this can take 10–20s)");
  try {
    const r = await fetch("/api/scan", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, claude_key: s.claude_key, claude_model: s.claude_model, vision: s.vision }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "Scan failed");
    renderUrl(d);
  } catch (e) {
    showError(String(e.message || e));
  } finally { hideLoader(); $("runUrl").disabled = false; }
}

const BUCKET_LABEL = { pass: "Pass", fail: "Fail", warn: "Warning", info: "Info", manual: "Manual", na: "N/A" };
const BUCKET_ORDER = ["fail", "warn", "pass", "info", "manual", "na"];
let currentFilter = null; // null = show all
let currentFinalUrl = ""; // base for deep links into the scanned page

// ---- grade + health helpers ----
function gradeFor(score) {
  if (score == null) return { g: "—", color: "var(--manual)", bg: "var(--manual-bg)", tx: "var(--manual-tx)" };
  if (score >= 90) return { g: "A", color: "var(--pass)", bg: "var(--pass-bg)", tx: "var(--pass-tx)" };
  if (score >= 75) return { g: "B", color: "var(--pass)", bg: "var(--pass-bg)", tx: "var(--pass-tx)" };
  if (score >= 60) return { g: "C", color: "var(--warn)", bg: "var(--warn-bg)", tx: "var(--warn-tx)" };
  if (score >= 40) return { g: "D", color: "var(--warn)", bg: "var(--warn-bg)", tx: "var(--warn-tx)" };
  return { g: "F", color: "var(--fail)", bg: "var(--fail-bg)", tx: "var(--fail-tx)" };
}

function ringHtml(score, cap) {
  const r = 46, circ = 2 * Math.PI * r;
  const pct = score == null ? 0 : Math.max(0, Math.min(100, score));
  const off = circ * (1 - pct / 100);
  const col = gradeFor(score).color;
  return `<div class="ring">
    <svg width="104" height="104" viewBox="0 0 104 104">
      <circle cx="52" cy="52" r="${r}" fill="none" stroke="var(--line)" stroke-width="9"/>
      <circle cx="52" cy="52" r="${r}" fill="none" stroke="${col}" stroke-width="9"
        stroke-linecap="round" stroke-dasharray="${circ.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}"/>
    </svg>
    <div class="ring-label"><div class="ring-num" style="color:${col}">${score == null ? "—" : score}</div>
      <div class="ring-cap">${esc(cap)}</div></div>
  </div>`;
}

// Deep link into the scanned page using a text fragment (Chromium browsers
// scroll to and highlight the text). Falls back to just opening the page.
function fragmentLink(text) {
  const t = String(text || "").trim().replace(/\s+/g, " ").slice(0, 60);
  if (!currentFinalUrl) return "#";
  if (!t) return currentFinalUrl;
  return currentFinalUrl.split("#")[0] + "#:~:text=" + encodeURIComponent(t);
}

// Pick the most useful "take me to the problem" link for a checkpoint:
// the exact broken URL, the offending image, a deep link that highlights the
// text on the page, or — failing anything specific — the page itself.
function issueLink(r) {
  const ev = r.evidence;
  if (ev && ev.links && ev.links.length) {
    return { href: ev.links[0].url, label: ev.links.length > 1 ? `open ${ev.links.length} links ↗` : "open link ↗" };
  }
  if (ev && ev.fragments && ev.fragments.length) {
    return { href: fragmentLink(ev.fragments[0].text), label: "jump to it ↗" };
  }
  if (ev && ev.images && ev.images.length) {
    return { href: ev.images[0].src, label: ev.images.length > 1 ? `view ${ev.images.length} images ↗` : "view image ↗" };
  }
  return { href: currentFinalUrl || "#", label: "open page ↗" };
}

// ---- Located problem markers on the rendered screenshot ----
let MARKERS = [];

// Walk every checkpoint's evidence, collect each located box, assign it a
// number, and stamp that number back onto the evidence item so the pin on the
// screenshot and the item in the report share one label.
function collectMarkers(rows) {
  MARKERS = [];
  const add = (box, label, r) => {
    if (!box) return null;
    const n = MARKERS.length + 1;
    MARKERS.push({ n, box, label: label || "", sr: r.sr, bucket: r.bucket, checkpoint: r.checkpoint });
    return n;
  };
  rows.forEach((r) => {
    const ev = r.evidence;
    if (!ev) return;
    // Only pin actual problems — a pin must mark a Fail or Warning. Pinning
    // passing buttons, sliders and other located-but-fine elements scatters
    // markers all over the screenshot and reads as noise.
    if (r.bucket !== "fail" && r.bucket !== "warn") return;
    (ev.images || []).forEach((im) => { if (im.box) im._m = add(im.box, im.issue, r); });
    (ev.regions || []).forEach((rg) => { if (rg.box) rg._m = add(rg.box, rg.label, r); });
    (ev.fragments || []).forEach((fr) => { if (fr.box) fr._m = add(fr.box, fr.label, r); });
  });
}

function firstMarker(r) {
  const ev = r.evidence;
  if (!ev) return null;
  const all = [...(ev.images || []), ...(ev.regions || []), ...(ev.fragments || [])];
  const hit = all.find((x) => x._m);
  return hit ? hit._m : null;
}

// Choose the real rendered screenshot (with pins) when we have it; otherwise
// fall back to the external browser-framed screenshot.
function shotMarkup(d) {
  if (!(d.render_mode && d.screenshot)) return screenshotHtml(currentFinalUrl);
  const pins = MARKERS.map((m) => {
    const x = (m.box.x * 100).toFixed(2), y = (m.box.y * 100).toFixed(2);
    const w = Math.max(m.box.w * 100, 2).toFixed(2), h = Math.max(m.box.h * 100, 1.4).toFixed(2);
    return `<a class="pin pin-${m.bucket}" id="pin-${m.n}" data-m="${m.n}"
      style="left:${x}%;top:${y}%;width:${w}%;height:${h}%"
      title="#${m.sr} ${esc(m.checkpoint)}"><span class="pin-n">${m.n}</span></a>`;
  }).join("");
  const note = MARKERS.length
    ? `${MARKERS.length} issue${MARKERS.length > 1 ? "s" : ""} pinned — click a pin or a problem`
    : "real rendered screenshot";
  const clip = d.shot_clipped ? " · long page: screenshot clipped" : "";
  return `<div class="shot-frame rendered">
    <div class="shot-bar"><span class="dotrow"><i></i><i></i><i></i></span>
      <span class="shot-url">${esc(currentFinalUrl)}</span>
      <span class="shot-note">${esc(note)}${clip}</span></div>
    <div class="shot-scroll" id="shotScroll">
      <div class="shot-stage">
        <img src="${d.screenshot}" alt="Rendered screenshot of ${esc(currentFinalUrl)}"/>
        <div class="pin-layer">${pins}</div>
      </div>
    </div>
  </div>`;
}

// Scroll the screenshot so marker n is visible and flash its pin.
function focusMarker(n) {
  const pin = document.getElementById("pin-" + n);
  const scroll = document.getElementById("shotScroll");
  if (!pin || !scroll) return;
  const frame = scroll.closest(".shot-frame");
  if (frame) frame.scrollIntoView({ behavior: "smooth", block: "center" });
  const stage = pin.closest(".shot-stage");
  const top = (pin.offsetTop || 0) - scroll.clientHeight / 2 + pin.offsetHeight / 2;
  scroll.scrollTo({ top: Math.max(0, top), behavior: "smooth" });
  document.querySelectorAll(".pin.flash").forEach((p) => p.classList.remove("flash"));
  pin.classList.add("flash");
  setTimeout(() => pin.classList.remove("flash"), 2200);
}

function attachMarkerHandlers(root) {
  root.querySelectorAll(".pin").forEach((p) => p.addEventListener("click", (e) => {
    e.preventDefault(); focusMarker(p.dataset.m);
  }));
  root.querySelectorAll("[data-point]").forEach((b) => b.addEventListener("click", (e) => {
    e.preventDefault(); focusMarker(b.dataset.point);
  }));
}

// Build the browser-framed screenshot of the scanned page, trying free
// providers in turn and degrading gracefully if none respond.
function screenshotHtml(url) {
  return `<div class="shot-frame">
    <div class="shot-bar"><span class="dotrow"><i></i><i></i><i></i></span>
      <span class="shot-url">${esc(url)}</span></div>
    <div class="shot-img-wrap" id="shotWrap">
      <div class="shot-loading" id="shotLoading"><div class="shot-spinner"></div>Capturing a live screenshot…</div>
    </div>
  </div>`;
}

function mountScreenshot(url) {
  const wrap = document.getElementById("shotWrap");
  if (!wrap) return;
  const enc = encodeURIComponent(url);
  const providers = [
    `https://api.microlink.io/?url=${enc}&screenshot=true&embed=screenshot.url&meta=false&waitUntil=networkidle2`,
    `https://s0.wp.com/mshots/v1/${enc}?w=1280&h=900`,
    `https://image.thum.io/get/width/1280/crop/900/${url}`,
  ];
  let i = 0;
  const img = new Image();
  img.alt = "Screenshot of " + url;
  img.referrerPolicy = "no-referrer";
  img.onload = () => {
    const l = document.getElementById("shotLoading");
    if (l) l.remove();
    wrap.appendChild(img);
  };
  img.onerror = () => { i += 1; if (i < providers.length) img.src = providers[i]; else failShot(url); };
  img.src = providers[0];
}

function failShot(url) {
  const wrap = document.getElementById("shotWrap");
  if (!wrap) return;
  wrap.innerHTML = `<div class="shot-loading">Live screenshot unavailable.<br>
    <a class="linklike" href="${esc(url)}" target="_blank" rel="noopener">Open the page in a new tab →</a></div>`;
}

function renderUrl(d) {
  const c = d.summary.counts;
  const ai = d.ai;
  const health = d.summary.health;
  const grade = gradeFor(health);
  const parts = [];
  currentFinalUrl = d.final_url || d.url || "";

  collectMarkers(d.rows);

  // ---- Hero: screenshot + score rings ----
  parts.push(`<section class="card">
    <div class="hero">
      ${shotMarkup(d)}
      <div class="score-side">
        <div class="score-head">
          <h2><a href="${esc(currentFinalUrl)}" target="_blank" rel="noopener">${esc(currentFinalUrl)}</a></h2>
          <div class="sub">
            <span>HTTP <b>${esc(d.status_code)}</b></span>
            <span><b>${esc(d.page_kb)}</b> KB</span>
            ${d.wordpress ? "<span>WordPress</span>" : ""}
            ${d.render_mode
              ? '<span class="mode-badge rendered">⚡ Rendered — JS executed</span>'
              : '<span class="mode-badge fetch">Fetch only — JS not executed</span>'}
          </div>
          ${(!d.render_mode && d.render_error)
            ? `<p class="hint" style="color:var(--warn);margin-top:6px">Headless rendering unavailable, so sliders / animations / JS buttons may read inaccurately.</p>`
            : ""}
        </div>
        <div class="rings">
          ${ringHtml(health, "Health")}
          <div class="ring-meta">
            <span class="pill-grade" style="background:${grade.bg};color:${grade.tx}">Grade ${grade.g}</span>
            <div style="margin-top:8px">
              <span class="big" style="color:var(--fail)">${c.fail || 0}</span> failed ·
              <span class="big" style="color:var(--warn)">${c.warn || 0}</span> warnings
            </div>
            <div style="margin-top:4px"><span class="big" style="color:var(--pass)">${c.pass || 0}</span> passed${ai ? ` · AI copy <b>${esc(ai.content_score)}</b>/100` : ""}</div>
            <div style="margin-top:6px;font-size:11.5px">Health = automated pass rate over ${esc(d.summary.scored)} scored checks (manual / info / N-A excluded).</div>
          </div>
        </div>
      </div>
    </div>`);

  if (d.ai_error) parts.push(`<p class="hint" style="color:var(--fail)">AI verdict unavailable: ${esc(d.ai_error)}</p>`);
  if (ai) parts.push(renderVerdict(ai, aiVerdictTitle(ai)));

  // Filter chips
  parts.push(`<div class="filterbar"><span class="hintline">Click a status to show only those checkpoints:</span>`);
  BUCKET_ORDER.forEach((b) => {
    parts.push(`<button class="chip" data-filter="${b}" data-count="${c[b] || 0}">
      <span class="dotc dc-${b}"></span>${BUCKET_LABEL[b]} <span class="n">${c[b] || 0}</span></button>`);
  });
  parts.push(`</div></section>`);

  // ---- Problems to fix: every Fail/Warning with a direct link to the issue ----
  const problems = d.rows.filter((r) => r.bucket === "fail" || r.bucket === "warn");
  problems.sort((a, b) => (a.bucket === b.bucket ? a.sr - b.sr : a.bucket === "fail" ? -1 : 1));
  if (problems.length) {
    const items = problems.map((r) => {
      const find = esc(r.ai_finding || r.remarks || r.actual || "");
      const link = issueLink(r);
      const m = firstMarker(r);
      const point = m ? `<button class="ev-go point-btn" data-point="${m}" title="Show where it is on the screenshot">◎ point #${m}</button>` : "";
      return `<li class="issue" data-bucket="${r.bucket}">
        <span class="stat ${statClass(r.status)}">${esc(r.status)}</span>
        <div class="issue-body">
          <div class="issue-name"><span class="issue-sr">#${r.sr}</span> ${esc(r.checkpoint)}</div>
          ${find ? `<div class="issue-find">${find}</div>` : ""}
        </div>
        <div class="issue-actions">${point}
          <a class="ev-go issue-go" href="${esc(link.href)}" target="_blank" rel="noopener nofollow">${esc(link.label)}</a>
        </div>
      </li>`;
    }).join("");
    parts.push(`<section class="card">
      <h3 class="section-title">Problems to fix <span class="yl">(${problems.length})</span>
        <span class="muted" style="font-weight:500;font-size:12.5px"> — every failed or flagged check, with a link straight to it</span></h3>
      <ul class="issue-list">${items}</ul>
    </section>`);
  }

  // Checkpoints grouped by module
  const groups = {}; const order = [];
  d.rows.forEach((row) => { if (!groups[row.module]) { groups[row.module] = []; order.push(row.module); } groups[row.module].push(row); });

  const moduleHtml = order.map((mod) => {
    const rows = groups[mod];
    const mc = { pass: 0, fail: 0, warn: 0 };
    rows.forEach((r) => { if (mc[r.bucket] !== undefined) mc[r.bucket]++; });
    const cps = rows.map(cpRow).join("");
    return `<details class="module" data-buckets="${[...new Set(rows.map((r) => r.bucket))].join(" ")}" ${mc.fail ? "open" : ""}>
      <summary>
        <span class="mod-title">${esc(mod)}</span>
        <span class="mod-counts">
          ${mc.fail ? `<span class="dot fail">${mc.fail}✕</span>` : ""}
          ${mc.warn ? `<span class="dot warn">${mc.warn}!</span>` : ""}
          <span class="dot pass">${mc.pass}✓</span>
        </span>
      </summary>${cps}
    </details>`;
  }).join("");

  parts.push(`<section class="card"><h3 class="section-title">Checkpoint detail <span class="yl">(77)</span></h3>${moduleHtml}</section>`);
  parts.push(`<details class="raw card"><summary>Raw evidence (headings, contacts, broken links)</summary>
    <pre class="raw-json">${esc(JSON.stringify(d.raw, null, 2))}</pre></details>`);

  const res = $("results");
  res.innerHTML = parts.join("");
  res.hidden = false;
  currentFilter = null;
  if (d.render_mode && d.screenshot) attachMarkerHandlers(res);
  else mountScreenshot(currentFinalUrl);
  res.querySelectorAll(".chip").forEach((ch) => ch.addEventListener("click", () => applyFilter(ch.dataset.filter)));
  res.scrollIntoView({ behavior: "smooth", block: "start" });
}

function applyFilter(bucket) {
  const res = $("results");
  if (currentFilter === bucket) bucket = null; // toggle off
  currentFilter = bucket;
  res.querySelectorAll(".chip").forEach((ch) => ch.classList.toggle("active", ch.dataset.filter === bucket));
  res.querySelectorAll(".cp").forEach((cp) => {
    const show = !bucket || cp.dataset.bucket === bucket;
    cp.classList.toggle("hidden", !show);
  });
  res.querySelectorAll(".module").forEach((m) => {
    const buckets = (m.dataset.buckets || "").split(" ");
    const has = !bucket || buckets.includes(bucket);
    m.classList.toggle("hidden", !has);
    if (bucket && has) m.open = true;
  });
}

function cpRow(r) {
  const aiNote = r.ai_finding ? `<div class="ai-note"><span class="badge-ai">AI</span> ${esc(r.ai_finding)}</div>` : "";
  const actual = r.actual ? `<div class="detail"><b>Result:</b> ${esc(r.actual)}</div>` : "";
  const remarks = r.remarks ? `<div class="detail">${esc(r.remarks)}</div>` : "";
  const hasEv = r.evidence && (r.evidence.links || r.evidence.images || r.evidence.fragments);
  const evidence = r.evidence ? renderEvidence(r.evidence) : "";
  const needsLink = (r.bucket === "fail" || r.bucket === "warn") && !hasEv && currentFinalUrl;
  const openLink = needsLink
    ? `<div class="evidence"><a class="ev-go" href="${esc(currentFinalUrl)}" target="_blank" rel="noopener">open the page ↗</a></div>` : "";
  return `<div class="cp" data-bucket="${r.bucket}">
    <div class="sr">#${r.sr}</div>
    <div>
      <div class="cp-head">
        <span class="stat ${statClass(r.status)}">${esc(r.status)}</span>
        <span class="cp-name">${esc(r.checkpoint)}</span>
        ${r.ai ? '<span class="badge-ai">AI-judged</span>' : ""}
      </div>
      ${actual}${remarks}${aiNote}${evidence}${openLink}
    </div>
  </div>`;
}

// Turn a checkpoint's evidence into verifiable UI: clickable links that open
// the exact broken URL, image previews of the offending <img>, deep links that
// jump to the problem text on the live page, and raw code notes.
function renderEvidence(ev) {
  if (!ev) return "";
  const blocks = [];

  if (ev.links && ev.links.length) {
    const items = ev.links.map((l) => {
      const blocked = l.state === "blocked";
      const stStyle = blocked ? ' style="background:var(--warn-bg);color:var(--warn-tx)"' : "";
      const stTxt = blocked ? `${esc(l.status)} · blocked` : esc(l.status);
      const st = l.status != null && l.status !== "" ? `<span class="ev-status"${stStyle}>${stTxt}</span>` : "";
      const label = l.text ? `<span class="ev-label">${esc(l.text)}</span>` : "";
      return `<li>${st}${label}<a href="${esc(l.url)}" target="_blank" rel="noopener nofollow">${esc(l.url)}</a>
        <a class="ev-go" href="${esc(l.url)}" target="_blank" rel="noopener nofollow">open ↗</a></li>`;
    }).join("");
    blocks.push(`<div class="evidence"><p class="ev-title">↳ Go to the ${ev.links.length} link(s)</p>
      <ul class="ev-links">${items}</ul></div>`);
  }

  if (ev.images && ev.images.length) {
    const items = ev.images.map((im) => {
      const cap = im.issue === "no-alt" ? "missing alt text"
        : im.issue === "broken" ? ((im.state === "blocked" ? "CDN blocked checker" : "not loading") + (im.status ? " · " + im.status : ""))
        : im.issue === "distorted" ? (im.note || "distorted")
        : im.issue === "no-dims" ? "no width/height"
        : im.issue === "favicon" ? "favicon" : "";
      const pin = im._m ? `<button class="pin-badge" data-point="${im._m}" title="Point to it on the screenshot">#${im._m}</button>` : "";
      return `<a class="ev-shot" href="${esc(im.src)}" target="_blank" rel="noopener">
        ${pin}
        <span class="ev-imgbox"><img src="${esc(im.src)}" alt="" loading="lazy"
          onerror="this.style.display='none';this.parentNode.classList.add('broken')"/></span>
        <span class="ev-cap"><b>${esc(cap)}</b><br>${esc((im.src.split('/').pop() || '').slice(0, 24))}</span></a>`;
    }).join("");
    blocks.push(`<div class="evidence"><p class="ev-title">↳ The ${ev.images.length} image(s) in question</p>
      <div class="ev-images">${items}</div></div>`);
  }

  if (ev.regions && ev.regions.length) {
    const located = ev.regions.filter((rg) => rg._m);
    if (located.length) {
      const items = located.map((rg) =>
        `<button class="region-chip" data-point="${rg._m}" title="Point to it on the screenshot">
          <span class="region-n">#${rg._m}</span> ${esc(rg.label || "region")}</button>`).join("");
      blocks.push(`<div class="evidence"><p class="ev-title">↳ Where it is on the page</p>
        <div class="ev-regions">${items}</div></div>`);
    }
  }

  if (ev.fragments && ev.fragments.length) {
    const items = ev.fragments.map((f) => {
      const lbl = f.label ? `<span class="ev-label">${esc(f.label)}</span>` : "";
      const pin = f._m ? `<button class="ev-go point-btn" data-point="${f._m}">◎ #${f._m}</button>` : "";
      return `<li>${lbl}<span class="ev-code">${esc(f.text)}</span>
        ${pin}<a class="ev-go" href="${esc(fragmentLink(f.text))}" target="_blank" rel="noopener">jump to it ↗</a></li>`;
    }).join("");
    blocks.push(`<div class="evidence"><p class="ev-title">↳ Jump to it on the live page</p>
      <ul class="ev-links">${items}</ul></div>`);
  }

  if (ev.notes && ev.notes.length) {
    const items = ev.notes.map((n) => `<li>${esc(n)}</li>`).join("");
    blocks.push(`<div class="evidence"><p class="ev-title">↳ Details</p><ul class="ev-notes">${items}</ul></div>`);
  }

  return blocks.join("");
}

// Verdict heading that names the engine that actually ran (and whether it saw
// the screenshot), so the report is honest about how it was judged.
function aiVerdictTitle(ai) {
  if (ai && ai.provider === "anthropic") {
    const name = MODEL_LABEL[ai.model] || "Claude";
    return ai.vision
      ? `Claude ${name} verdict — copy & visual layout (screenshot analyzed)`
      : `Claude ${name} verdict — content & copy`;
  }
  return "AI content & copy verdict";
}

function renderVerdict(ai, title) {
  const issues = (ai.top_issues || []).map((i) => `<li>${esc(i)}</li>`).join("") || "<li>None flagged.</li>";
  const strengths = (ai.strengths || []).map((i) => `<li>${esc(i)}</li>`).join("") || "<li>—</li>";
  return `<div class="verdict">
    <p class="vhead"><span class="badge-ai">AI</span> ${esc(title)}</p>
    <p>${esc(ai.overall_summary || "")}</p>
    <div class="cols">
      <div><h4>Top issues</h4><ul>${issues}</ul></div>
      <div><h4>Strengths</h4><ul>${strengths}</ul></div>
    </div>
  </div>`;
}

// =================== IMAGE SCAN ===================
const images = []; // { displayUrl, meta:{name,width,height,aspect,sizeKB,format,source} }
const dropzone = $("dropzone");
const fileInput = $("fileInput");

$("browseBtn").addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", (e) => handleFiles(e.target.files));
["dragenter", "dragover"].forEach((ev) => dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.add("drag"); }));
["dragleave", "drop"].forEach((ev) => dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.remove("drag"); }));
dropzone.addEventListener("drop", (e) => handleFiles(e.dataTransfer.files));
window.addEventListener("paste", (e) => {
  if ($("panel-image").hidden) return;
  const items = e.clipboardData && e.clipboardData.items; if (!items) return;
  for (const it of items) if (it.type.startsWith("image/")) handleFiles([it.getAsFile()]);
});

function measure(url) {
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = () => resolve({ width: img.naturalWidth, height: img.naturalHeight });
    img.onerror = () => resolve({ width: null, height: null });
    img.src = url;
  });
}

async function handleFiles(fileList) {
  for (const f of Array.from(fileList || [])) {
    if (!f || !f.type.startsWith("image/")) continue;
    const displayUrl = URL.createObjectURL(f);
    const dims = await measure(displayUrl);
    images.push({
      displayUrl,
      meta: {
        name: f.name, source: "upload",
        format: (f.type.split("/")[1] || "").toUpperCase(),
        sizeKB: Math.round(f.size / 1024),
        width: dims.width, height: dims.height,
        aspect: dims.width && dims.height ? +(dims.width / dims.height).toFixed(2) : null,
      },
    });
    renderThumbs();
  }
}

$("addImgUrl").addEventListener("click", async () => {
  const u = $("imgUrl").value.trim();
  if (!u) return;
  if (!/^https?:\/\//i.test(u)) { showError("Image URL must start with http(s)://"); return; }
  const dims = await measure(u);
  const ext = (u.split(".").pop() || "").split(/[?#]/)[0].toUpperCase();
  images.push({
    displayUrl: u,
    meta: {
      name: u.split("/").pop() || "image", source: "url",
      format: ext.length <= 5 ? ext : "?", sizeKB: null,
      width: dims.width, height: dims.height,
      aspect: dims.width && dims.height ? +(dims.width / dims.height).toFixed(2) : null,
    },
  });
  $("imgUrl").value = "";
  renderThumbs();
});

function renderThumbs() {
  const t = $("thumbs");
  t.innerHTML = images.map((im, i) => {
    const m = im.meta;
    const dims = m.width ? `${m.width}×${m.height}` : "dims?";
    const size = m.sizeKB != null ? ` · ${m.sizeKB}KB` : "";
    return `<div class="thumb">
      <div class="imgwrap"><img src="${esc(im.displayUrl)}" alt="${esc(m.name)}"/></div>
      <div class="meta">${dims}${size}<br>${esc(m.format || "")}</div>
      <button class="rm" data-i="${i}" title="Remove">✕</button>
    </div>`;
  }).join("");
  t.querySelectorAll(".rm").forEach((b) => b.addEventListener("click", () => { images.splice(+b.dataset.i, 1); renderThumbs(); }));
}

$("runImg").addEventListener("click", async () => {
  if (!images.length) { showError("Add at least one image (upload, paste, or URL)."); return; }
  $("results").hidden = true;
  $("runImg").disabled = true;
  showLoader("Measuring each image and asking the AI reviewer to assess them for web use…");
  try {
    const s = getSettings();
    const r = await fetch("/api/scan-image", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ images: images.map((i) => i.meta), context: $("imgContext").value.trim(),
        claude_key: s.claude_key, claude_model: s.claude_model }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "Image QC failed");
    renderImage(d);
  } catch (e) {
    showError(String(e.message || e));
  } finally { hideLoader(); $("runImg").disabled = false; }
});

function renderImage(d) {
  const ai = d.ai;
  const imgResults = ai.images || {};
  const rows = images.map((im, i) => {
    const v = imgResults[i] || {};
    const status = titleCase(v.status);
    const m = im.meta;
    const specs = `${m.width ? m.width + "×" + m.height + "px" : "dimensions unknown"}` +
      `${m.aspect ? " · aspect " + m.aspect : ""}${m.sizeKB != null ? " · " + m.sizeKB + " KB" : ""}${m.format ? " · " + m.format : ""}`;
    return `<div class="cp">
      <div class="sr"><img src="${esc(im.displayUrl)}" alt="" style="width:36px;height:28px;object-fit:cover;border-radius:5px"/></div>
      <div>
        <div class="cp-head">
          <span class="stat ${statClass(status)}">${esc(status || "—")}</span>
          <span class="cp-name">${esc(m.name)}</span>
          <span class="badge-ai">AI</span>
        </div>
        <div class="detail"><b>Measured:</b> ${esc(specs)}</div>
        ${v.finding ? `<div class="ai-note"><span class="badge-ai">AI</span> ${esc(v.finding)}</div>` : ""}
      </div>
    </div>`;
  }).join("");

  const res = $("results");
  res.innerHTML = `<section class="card">
    <div class="score-head">
      <h2>Image QC — ${d.image_count} image${d.image_count > 1 ? "s" : ""}</h2>
      <div class="sub">AI image score <b>${esc(ai.design_score || 0)}/100</b></div>
    </div>
    ${renderVerdict(ai, "AI image verdict")}
  </section>
  <section class="card"><h3 class="section-title">Per-image assessment</h3><div>${rows}</div></section>`;
  res.hidden = false;
  res.scrollIntoView({ behavior: "smooth", block: "start" });
}

$("printBtn").addEventListener("click", () => window.print());
