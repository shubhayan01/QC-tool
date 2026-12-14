#!/usr/bin/env python3
"""
render_engine.py -- headless-browser rendering for the Justwords QC tool.

A plain fetch never runs JavaScript, so sliders, scroll-triggered animations,
lazy-loaded images and JS-wired buttons are missed or wrongly flagged. This
module drives a headless Chromium (via Playwright) to:

  * load the page and WAIT for it to settle,
  * scroll it top-to-bottom so lazy-load and on-scroll animations fire,
  * capture a full-page screenshot,
  * read the *rendered* DOM (so JS-injected content is included), and
  * record the on-screen rectangle of every element a check might flag, in
    full-page pixel coordinates, so the UI can point at exactly where each
    problem is.

If Playwright or its browser binary is unavailable, render() raises
RenderUnavailable and the caller falls back to the fetch-based scan.
"""

import base64
import time

VIEWPORT_W = 1280
VIEWPORT_H = 900
MAX_SHOT_H = 12000          # cap very tall pages so the screenshot stays sane
NAV_TIMEOUT_MS = 35000

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 QC-Scanner")


class RenderUnavailable(Exception):
    """Playwright / Chromium is not installed or failed to start."""


# Runs in the page: collect rendered geometry for everything a check may flag.
# Coordinates are document-relative (page is scrolled to 0,0 before this runs),
# so they line up with a full-page screenshot captured from the origin.
_COLLECT_JS = r"""
() => {
  const rectOf = (el) => {
    const r = el.getBoundingClientRect();
    return { x: r.left + window.scrollX, y: r.top + window.scrollY, w: r.width, h: r.height };
  };
  const onScreen = (r) => r.w > 1 && r.h > 1;

  const images = [...document.images].map((im) => {
    const r = rectOf(im);
    return {
      src: im.currentSrc || im.src || "",
      alt: im.getAttribute("alt"),
      nat_w: im.naturalWidth, nat_h: im.naturalHeight,
      disp_w: Math.round(r.w), disp_h: Math.round(r.h),
      complete: im.complete,
      loaded: im.complete && im.naturalWidth > 0,
      visible: onScreen(r),
      ...r,
    };
  });

  const placeholders = [...document.querySelectorAll(
    'a[href="#"], a[href^="javascript:"], a:not([href]), button')].map((a) => {
    const r = rectOf(a);
    const href = a.getAttribute("href");
    const hasHandler = !!(a.onclick || a.getAttribute("onclick") ||
      a.hasAttribute("data-toggle") || a.hasAttribute("data-bs-toggle") ||
      a.getAttribute("role") === "button");
    return {
      tag: a.tagName.toLowerCase(),
      text: (a.innerText || a.getAttribute("aria-label") || a.value || "").trim().slice(0, 80),
      href: href, has_handler: hasHandler, visible: onScreen(r), ...r,
    };
  });

  const sliders = [...document.querySelectorAll(
    "[class*='swiper'],[class*='slick'],[class*='carousel'],[class*='slider'],.owl-carousel,[class*='glide']")]
    .map((s) => { const r = rectOf(s); return { cls: String(s.className).slice(0, 60), visible: onScreen(r), ...r }; })
    .filter((s) => s.visible);

  const headings = [...document.querySelectorAll("h1,h2,h3,h4,h5,h6")].map((h) => {
    const r = rectOf(h);
    return { level: +h.tagName[1], text: (h.innerText || "").trim().slice(0, 160), visible: onScreen(r), ...r };
  });

  // Elements whose content overflows past the right edge of the viewport are
  // the usual cause of horizontal scroll — record the worst offenders.
  const vw = document.documentElement.clientWidth;
  const overflowing = [];
  for (const el of document.body.querySelectorAll("*")) {
    const r = el.getBoundingClientRect();
    if (r.width > 1 && r.right > vw + 2 && r.left >= 0 && r.width <= vw * 3) {
      overflowing.push({ x: r.left + window.scrollX, y: r.top + window.scrollY, w: r.width, h: r.height,
        tag: el.tagName.toLowerCase(), cls: String(el.className || "").slice(0, 40), right: Math.round(r.right) });
      if (overflowing.length >= 12) break;
    }
  }

  // Computed colours & font size — authoritative, unlike parsing raw CSS text.
  const effBg = (el) => {
    while (el) {
      const c = getComputedStyle(el).backgroundColor;
      if (c && c !== "rgba(0, 0, 0, 0)" && c !== "transparent") return c;
      el = el.parentElement;
    }
    return "rgb(255, 255, 255)";
  };
  const sample = document.querySelector("main p, article p, .entry-content p, section p, p") ||
                 document.querySelector("h2, h1") || document.body;
  const scs = getComputedStyle(sample);
  const bcs = getComputedStyle(document.body);
  const computed = {
    text_color: scs.color,
    bg_color: effBg(sample),
    sample_font_px: parseFloat(scs.fontSize) || null,
    body_font_px: parseFloat(bcs.fontSize) || null,
    sample_text: (sample.innerText || "").trim().slice(0, 60),
  };

  return {
    docW: document.documentElement.scrollWidth,
    docH: document.documentElement.scrollHeight,
    vw: window.innerWidth, vh: window.innerHeight,
    scrollW: document.documentElement.scrollWidth,
    clientW: document.documentElement.clientWidth,
    images, placeholders, sliders, headings, overflowing, computed,
  };
}
"""

# Runs in the page: dismiss cookie/consent banners, newsletter pop-ups and modal
# overlays, and UNDO any scroll-lock they set on <body>/<html>. This matters for
# two reasons: (1) an overlay left on screen is captured in the screenshot and
# then wrongly flagged as "content overlap / cut-off / broken layout", and
# (2) many modals set `body{overflow:hidden}`, which silently freezes the page so
# the auto-scroll below does nothing and lazy-loaded content never appears.
# Conservative: clicks only buttons/consent controls, and only hides fixed/sticky
# layers that are either huge or clearly named like an overlay.
_DISMISS_JS = r"""
() => {
  let n = 0;
  // 1. Release a scroll-lock a modal may have applied.
  for (const el of [document.documentElement, document.body]) {
    if (!el) continue;
    const cs = getComputedStyle(el);
    if (cs.overflow === "hidden" || cs.position === "fixed") {
      el.style.setProperty("overflow", "auto", "important");
      el.style.setProperty("position", "static", "important");
      el.style.height = ""; el.style.maxHeight = "";
    }
    el.classList.remove("modal-open", "no-scroll", "noscroll", "overflow-hidden",
      "menu-open", "lock-scroll", "stop-scrolling", "mfp-zoom-out-cur", "pum-open");
  }

  // 2. Click well-known consent / accept controls by selector.
  const acceptSel = [
    "#onetrust-accept-btn-handler", ".onetrust-close-btn-handler",
    "#accept-recommended-btn-handler", ".cky-btn-accept", "[data-cky-tag='accept-button']",
    ".cc-allow", ".cc-dismiss", ".cmplz-accept", ".gdpr-accept", ".wt-cli-accept-all-btn",
    "#cookie_action_close_header", "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
    "#CybotCookiebotDialogBodyButtonAccept", ".fc-cta-consent", ".qc-cmp2-summary-buttons button",
  ];
  for (const s of acceptSel) {
    document.querySelectorAll(s).forEach((b) => { try { b.click(); n++; } catch (e) {} });
  }

  // 3. Text-matched accept / close buttons (buttons & role=button only, short labels).
  const words = /^(accept all|accept cookies|accept|i agree|agree|i accept|got it|ok, got it|okay|ok|allow all|allow cookies|allow|understood|continue|no thanks|close|dismiss)$/i;
  document.querySelectorAll("button, [role='button'], a.button, .btn, input[type='button']").forEach((b) => {
    const t = (b.innerText || b.value || b.getAttribute("aria-label") || "").trim();
    if (t && t.length <= 24 && words.test(t)) { try { b.click(); n++; } catch (e) {} }
  });

  // 4. Generic modal / pop-up close controls.
  ["[aria-label='Close']", "[aria-label='close']", "[aria-label='Dismiss']", ".modal-close",
   ".close-modal", "[data-dismiss='modal']", "[data-bs-dismiss='modal']", ".mfp-close",
   ".pum-close", ".popmake-close", ".pum-overlay .pum-close"].forEach((s) =>
    document.querySelectorAll(s).forEach((b) => { try { b.click(); n++; } catch (e) {} }));

  // 5. Hide any leftover full-screen fixed/sticky overlay or backdrop.
  const vw = window.innerWidth, vh = window.innerHeight;
  for (const el of document.querySelectorAll("body *")) {
    const cs = getComputedStyle(el);
    if (cs.position !== "fixed" && cs.position !== "sticky") continue;
    if (cs.display === "none" || cs.visibility === "hidden") continue;
    const z = parseInt(cs.zIndex, 10) || 0;
    const r = el.getBoundingClientRect();
    const coversMost = r.width >= vw * 0.6 && r.height >= vh * 0.6;
    const named = /(cookie|consent|gdpr|ccpa|modal|popup|pop-up|overlay|backdrop|newsletter|subscribe|interstitial|lightbox|fancybox|mfp-|pum-)/i
      .test(((el.className || "") + " " + (el.id || "")).toString());
    if ((z >= 1000 && (coversMost || named)) || (named && (coversMost || z >= 100))) {
      el.style.setProperty("display", "none", "important");
      n++;
    }
  }
  return n;
}
"""

# Slow, settling auto-scroll: steps down ~70% of a viewport at a time, pausing
# long enough between steps for lazy-loaded images and on-scroll animations to
# fire and finish. The old 90ms version raced to the bottom before anything
# loaded (and captured a half-built page); this waits for the page to stop
# growing before it stops.
_AUTOSCROLL_JS = r"""
async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const step = Math.max(300, Math.round(window.innerHeight * 0.7));
  let y = 0, lastH = -1, stable = 0, guard = 0;
  while (guard++ < 300) {
    window.scrollTo(0, y);
    await sleep(240);
    const h = document.documentElement.scrollHeight;
    if (y + window.innerHeight >= h) {
      // Reached the bottom: wait for the height to stop growing (lazy content).
      stable = (h === lastH) ? stable + 1 : 0;
      lastH = h;
      if (stable >= 2) break;
    }
    y += step;
    if (y > h) y = h;
  }
  window.scrollTo(0, document.documentElement.scrollHeight);
  await sleep(400);
}
"""


def _dismiss_popups(page):
    """Best-effort: close cookie/consent/newsletter overlays and unlock scroll.

    Never raises — a page with no pop-ups (or one that errors) just no-ops."""
    from playwright.sync_api import Error as PWError
    try:
        page.evaluate(_DISMISS_JS)
    except PWError:
        pass
    # Escape closes many JS modals/lightboxes that ignore a click.
    try:
        page.keyboard.press("Escape")
    except PWError:
        pass


def render(url):
    """Render *url* and return a dict of rendered evidence, or raise."""
    try:
        from playwright.sync_api import sync_playwright, Error as PWError
    except ImportError as e:
        raise RenderUnavailable(f"Playwright is not installed: {e}")

    t0 = time.time()
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                )
            except PWError as e:
                raise RenderUnavailable(f"Could not launch Chromium: {e}")

            ctx = browser.new_context(
                viewport={"width": VIEWPORT_W, "height": VIEWPORT_H},
                user_agent=UA, locale="en-US", ignore_https_errors=True,
                device_scale_factor=1,
            )
            page = ctx.new_page()
            page.set_default_timeout(NAV_TIMEOUT_MS)

            status_code, final_url, err = None, url, None
            try:
                resp = page.goto(url, wait_until="load", timeout=NAV_TIMEOUT_MS)
                if resp is not None:
                    status_code = resp.status
                final_url = page.url
            except PWError as e:
                # Navigation may still have produced a usable DOM (e.g. a slow
                # sub-resource). Keep going if we have content; else report.
                err = str(e).split("\n")[0]

            # Let the network settle, then clear any cookie/consent/newsletter
            # overlay BEFORE scrolling or capturing — an overlay freezes the page
            # (so lazy-load never fires) and pollutes the screenshot.
            try:
                page.wait_for_load_state("networkidle", timeout=6000)
            except PWError:
                pass
            _dismiss_popups(page)
            page.wait_for_timeout(300)
            _dismiss_popups(page)  # second pass: banners that mount a beat late

            # Scroll slowly so lazy-load and on-scroll animations settle.
            try:
                page.evaluate(_AUTOSCROLL_JS)
            except PWError:
                pass
            # Scroll/exit-intent pop-ups often appear only after scrolling — clear them.
            _dismiss_popups(page)
            try:
                page.wait_for_load_state("networkidle", timeout=4000)
            except PWError:
                pass
            try:
                page.evaluate("() => window.scrollTo(0, 0)")
            except PWError:
                pass
            # Give the layout a moment to settle so the capture is not mid-animation.
            page.wait_for_timeout(700)

            html = ""
            try:
                html = page.content()
            except PWError as e:
                if err is None:
                    err = str(e).split("\n")[0]

            if not html:
                browser.close()
                raise RenderUnavailable(err or "No rendered content")

            try:
                data = page.evaluate(_COLLECT_JS)
            except PWError:
                data = {"docW": VIEWPORT_W, "docH": VIEWPORT_H, "images": [],
                        "placeholders": [], "sliders": [], "headings": [], "overflowing": []}

            doc_h = min(int(data.get("docH") or VIEWPORT_H), MAX_SHOT_H)
            shot_clipped = int(data.get("docH") or 0) > MAX_SHOT_H
            shot_b64 = ""
            try:
                if shot_clipped:
                    png = page.screenshot(type="jpeg", quality=62,
                                          clip={"x": 0, "y": 0, "width": data.get("docW", VIEWPORT_W), "height": doc_h})
                else:
                    png = page.screenshot(type="jpeg", quality=62, full_page=True)
                shot_b64 = "data:image/jpeg;base64," + base64.b64encode(png).decode("ascii")
            except PWError:
                shot_b64 = ""

            browser.close()

            return {
                "ok": True,
                "status_code": status_code,
                "final_url": final_url,
                "html": html,
                "load_ms": int((time.time() - t0) * 1000),
                "screenshot": shot_b64,
                "shot_w": int(data.get("docW") or VIEWPORT_W),
                "shot_h": doc_h,
                "shot_clipped": shot_clipped,
                "viewport_w": VIEWPORT_W,
                "viewport_h": VIEWPORT_H,
                "geometry": data,
                "nav_error": err,
            }
    except RenderUnavailable:
        raise
    except Exception as e:  # any unexpected Playwright/runtime failure
        raise RenderUnavailable(f"Rendering failed: {type(e).__name__}: {e}")
