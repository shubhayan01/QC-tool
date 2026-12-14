#!/usr/bin/env python3
"""
qc_core.py -- fetch-based WordPress/website QC scanner (importable).

Ported from the wordpress-qc skill's qc_scan.py. Fetches a URL once, parses the
HTML + a few linked stylesheets, and fills every automatable checkpoint from the
77-point QC checklist with a Status / Actual Result / Remarks, plus the raw
evidence an LLM needs to judge the subjective rows.

Nothing from the fetched page is executed; HTML is parsed, never run.
"""

import concurrent.futures as cf
import datetime as dt
import os
import re
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:
    import render_engine
except ImportError:  # module missing entirely
    render_engine = None

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 QC-Scanner")
TIMEOUT = 15
LINK_CAP = 150
CSS_CAP = 8
CURRENT_YEAR = dt.date.today().year

PASS, FAIL, WARN, MANUAL, INFO, NA = "Pass", "Fail", "Warning", "Manual", "Info", "N/A"

_NAMED_COLORS = {
    "white": (255, 255, 255), "black": (0, 0, 0), "red": (255, 0, 0),
    "green": (0, 128, 0), "blue": (0, 0, 255), "gray": (128, 128, 128),
    "grey": (128, 128, 128), "silver": (192, 192, 192), "transparent": None,
}


def _parse_color(s):
    """Best-effort CSS colour -> (r,g,b), or None if it can't be read."""
    if not s:
        return None
    s = s.strip().lower()
    m = re.match(r"#([0-9a-f]{3}|[0-9a-f]{6})\b", s)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    m = re.match(r"rgba?\(([^)]+)\)", s)
    if m:
        parts = [p.strip() for p in re.split(r"[,\s/]+", m.group(1)) if p.strip()]
        try:
            return tuple(int(round(float(parts[i].rstrip("%")))) for i in range(3))
        except (ValueError, IndexError):
            return None
    return _NAMED_COLORS.get(s)


def _rel_luminance(rgb):
    def ch(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = rgb
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def _contrast_ratio(c1, c2):
    l1, l2 = _rel_luminance(c1), _rel_luminance(c2)
    hi, lo = max(l1, l2), min(l1, l2)
    return round((hi + 0.05) / (lo + 0.05), 2)


def _first_decl(css, selector_regex, prop_regex):
    """Return the first value of a property declared on a matching selector."""
    for m in re.finditer(r"([^{}]+)\{([^}]*)\}", css):
        if re.search(selector_regex, m.group(1), re.I):
            pm = re.search(prop_regex + r"\s*:\s*([^;{}!]+)", m.group(2), re.I)
            if pm:
                return pm.group(1).strip()
    return None

# (sr, module, checkpoint, auto|manual)
CHECKLIST = [
    (1,  "Page Layout & UI", "Verify page layout matches the approved design", "manual"),
    (2,  "Page Layout & UI", "Verify sections, columns, and content are properly aligned", "manual"),
    (3,  "Page Layout & UI", "Verify font family, size, weight, and colors are consistent", "auto"),
    (4,  "Page Layout & UI", "Verify spacing, margins, and padding are consistent", "manual"),
    (5,  "Page Layout & UI", "Verify backgrounds, borders, and divider lines display correctly", "manual"),
    (6,  "Page Layout & UI", "Verify no content overlaps, clips, or appears outside its container", "manual"),
    (7,  "Page Layout & UI", "Verify no unexpected horizontal scrolling", "auto"),
    (8,  "Content", "Verify headings and subheadings are correct", "auto"),
    (9,  "Content", "Check spelling, grammar, and punctuation", "manual"),
    (10, "Content", "Verify content is complete and not duplicated", "auto"),
    (11, "Content", "Verify text is readable and not cut off", "manual"),
    (12, "Content", "Verify no placeholder text remains", "auto"),
    (13, "Content", "Verify labels, CTA text, and contact details are correct", "auto"),
    (65, "Content", "Verify the body/content font size is at least 16px", "auto"),
    (14, "Navigation & Links", "Verify logo navigates to the expected page", "auto"),
    (15, "Navigation & Links", "Verify header navigation links open the correct destinations", "auto"),
    (16, "Navigation & Links", "Verify internal links open the correct pages", "auto"),
    (17, "Navigation & Links", "Verify external links open the expected destinations", "auto"),
    (18, "Navigation & Links", "Verify no broken links or unexpected 404 pages", "auto"),
    (19, "Navigation & Links", "Verify breadcrumbs work correctly, if present", "auto"),
    (20, "Navigation & Links", "Verify browser Back navigation behaves as expected", "manual"),
    (21, "Buttons & CTA", "Verify all buttons are clickable", "auto"),
    (22, "Buttons & CTA", "Verify each CTA performs the expected action or opens the correct destination", "auto"),
    (23, "Buttons & CTA", "Verify button labels match their actions", "manual"),
    (24, "Buttons & CTA", "Verify hover, focus, and disabled states, where applicable", "manual"),
    (25, "Buttons & CTA", "Verify repeated clicks do not trigger unintended duplicate actions", "manual"),
    (26, "Images & Icons", "Verify images load correctly", "auto"),
    (27, "Images & Icons", "Verify images are not stretched, distorted, or cropped unexpectedly", "auto"),
    (28, "Images & Icons", "Verify clickable icons perform the expected action", "auto"),
    (29, "Images & Icons", "Verify social media icons open the correct profiles", "auto"),
    (30, "Images & Icons", "Verify sliders and carousels work correctly, if present", "auto"),
    (31, "Images & Icons", "Verify videos and other media controls work, if present", "auto"),
    (32, "Images & Icons", "Verify meaningful alt text is present where required", "auto"),
    (33, "Forms", "Verify fields, labels, and placeholders display correctly", "auto"),
    (34, "Forms", "Verify required fields cannot be submitted empty", "auto"),
    (35, "Forms", "Verify valid input is accepted", "manual"),
    (36, "Forms", "Verify invalid email and phone formats are handled correctly", "manual"),
    (37, "Forms", "Verify appropriate validation messages appear", "manual"),
    (38, "Forms", "Verify successful submission shows the expected confirmation", "manual"),
    (39, "Forms", "Verify duplicate submissions are handled appropriately", "manual"),
    (40, "Forms", "Verify consent and privacy checkbox rules, if present", "auto"),
    (41, "Responsive", "Verify layout at desktop screen sizes", "manual"),
    (42, "Responsive", "Verify layout at tablet screen sizes", "auto"),
    (43, "Responsive", "Verify layout at mobile screen sizes", "auto"),
    (44, "Responsive", "Verify text, images, and buttons stay within the viewport", "auto"),
    (45, "Responsive", "Verify mobile menu opens and closes correctly, if present", "auto"),
    (46, "Responsive", "Verify buttons and links are usable on touch screens", "manual"),
    (47, "Browser & Functionality", "Verify page loads correctly when opened directly by URL", "auto"),
    (48, "Browser & Functionality", "Verify page refresh works as expected", "auto"),
    (49, "Browser & Functionality", "Verify page works in supported browsers", "manual"),
    (50, "Browser & Functionality", "Check for relevant console errors, if DevTools access is available", "manual"),
    (51, "Browser & Functionality", "Verify loading and interactions are reasonably responsive", "auto"),
    (52, "Browser & Functionality", "Verify pop-ups, cookie banners, and overlays behave as expected, if present", "auto"),
    (53, "Footer & Common Elements", "Verify footer content is correct and consistent", "auto"),
    (54, "Footer & Common Elements", "Verify footer navigation links work", "auto"),
    (55, "Footer & Common Elements", "Verify phone and email links work, if present", "auto"),
    (56, "Footer & Common Elements", "Verify copyright text/year is correct", "auto"),
    (57, "Basic SEO & Accessibility", "Verify page title is appropriate", "auto"),
    (58, "Basic SEO & Accessibility", "Verify URL is correct and readable", "auto"),
    (59, "Basic SEO & Accessibility", "Verify the main H1 and heading hierarchy are appropriate", "auto"),
    (60, "Basic SEO & Accessibility", "Verify keyboard navigation reaches links and buttons", "auto"),
    (61, "Basic SEO & Accessibility", "Verify text/background contrast is readable", "manual"),
    (62, "Page-Specific Checks", "Verify all page-specific sections and components work as expected", "manual"),
    (63, "Page-Specific Checks", "Verify cards, accordions, tabs, filters, or pagination, if present", "manual"),
    (64, "Page-Specific Checks", "Verify section-specific links and CTAs navigate correctly", "auto"),
    (66, "Technical & SEO", "Verify the page is served over HTTPS with a valid certificate", "auto"),
    (67, "Technical & SEO", "Verify there is no mixed content (http assets on an https page)", "auto"),
    (68, "Technical & SEO", "Verify a meta description is present and a sensible length", "auto"),
    (69, "Technical & SEO", "Verify a canonical URL is present and self-referential", "auto"),
    (70, "Technical & SEO", "Verify the page is not accidentally set to noindex/nofollow", "auto"),
    (71, "Technical & SEO", "Verify Open Graph / social share tags are present", "auto"),
    (72, "Technical & SEO", "Verify a viewport meta tag is present for responsiveness", "auto"),
    (73, "Technical & SEO", "Verify the <html> lang attribute is set", "auto"),
    (74, "Technical & SEO", "Verify a favicon is defined", "auto"),
    (75, "Technical & SEO", "Verify no empty/placeholder anchors (href='#', 'javascript:void')", "auto"),
    (76, "Technical & SEO", "Verify no duplicate element IDs on the page", "auto"),
    (77, "Technical & SEO", "Confirm the site is built on WordPress (generator/paths)", "auto"),
]

MANUAL_GUIDANCE = {
    1: "No approved design supplied to the scanner. Compare the rendered page against the Figma/PSD/approved mockup.",
    2: "Visual alignment needs a rendered viewport. Open the page and eyeball section/column/grid alignment.",
    4: "Spacing/margins/padding consistency needs visual inspection across sections.",
    5: "Backgrounds, borders, and dividers need visual confirmation.",
    6: "Overlap/clipping/overflow of content needs a rendered browser at each breakpoint.",
    9: "Read the extracted page text (raw.page_text) and flag spelling, grammar, and punctuation errors.",
    11: "Text truncation/cut-off needs a rendered viewport; check CSS line-clamp / overflow:hidden areas.",
    20: "Open two pages, click through, then press Back and confirm the previous page restores correctly.",
    23: "Compare each button label (raw.buttons) against what it actually does/links to.",
    24: "Hover/focus/disabled states need a rendered browser with pointer and keyboard.",
    25: "Submit/CTA double-click behaviour needs interaction; confirm no duplicate orders/form posts.",
    35: "Valid-input acceptance needs real form submission.",
    36: "Invalid email/phone handling needs real form submission.",
    37: "Validation-message display needs real form submission.",
    38: "Success confirmation needs real form submission.",
    39: "Duplicate-submission handling needs real form submission.",
    41: "Desktop layout needs a rendered viewport; confirm the ~1280px+ layout looks correct.",
    46: "Touch target size/usability needs a real device or device emulation.",
    49: "Cross-browser rendering needs the actual browsers (Chrome, Firefox, Safari, Edge).",
    50: "Console errors need DevTools/JS execution, which a fetch cannot capture. Open DevTools and check.",
    61: "Colour contrast needs rendered colours; run an a11y contrast checker on the live page.",
    62: "Page-specific components need a rendered browser and knowledge of the intended behaviour.",
    63: "Cards/accordions/tabs/filters/pagination are JS-driven; confirm interactively.",
}

# Checkpoints an LLM can meaningfully judge from the fetched text evidence.
AI_JUDGEABLE = [8, 9, 10, 13, 23, 57, 58]


def checklist_meta():
    return [{"sr": s, "module": m, "checkpoint": c, "mode": mode} for s, m, c, mode in CHECKLIST]


def new_session():
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    return s


def status_of(session, url, method="head"):
    try:
        if method == "head":
            r = session.head(url, timeout=TIMEOUT, allow_redirects=True)
            if r.status_code in (403, 405, 400) or r.status_code >= 500:
                r = session.get(url, timeout=TIMEOUT, allow_redirects=True, stream=True)
                r.close()
        else:
            r = session.get(url, timeout=TIMEOUT, allow_redirects=True, stream=True)
            r.close()
        return r.status_code, str(r.url)
    except requests.RequestException as e:
        return None, type(e).__name__


def check_links(session, links):
    uniq = list(dict.fromkeys(links))[:LINK_CAP]
    out = {}
    with cf.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(status_of, session, u): u for u in uniq}
        for fut in cf.as_completed(futs):
            out[futs[fut]] = fut.result()
    return out


def collect_css_text(session, soup, base):
    css = "\n".join(st.get_text() for st in soup.find_all("style"))
    hrefs = []
    for link in soup.find_all("link", rel=lambda v: v and "stylesheet" in v):
        href = link.get("href")
        if href:
            hrefs.append(urljoin(base, href))
    for href in hrefs[:CSS_CAP]:
        try:
            r = session.get(href, timeout=TIMEOUT)
            if r.ok and "css" in r.headers.get("content-type", "") or href.endswith(".css"):
                css += "\n" + r.text[:400000]
        except requests.RequestException:
            pass
    return css


def scan_url(url, use_render=True):
    session = new_session()
    row = {}
    raw = {}
    ev = {}  # sr -> evidence: {"links":[...], "images":[...], "fragments":[...], "regions":[...], "notes":[...]}

    def put(sr, status, actual="", remarks=""):
        row[sr] = {"status": status, "actual": str(actual), "remarks": str(remarks)}

    def put_ev(sr, links=None, images=None, fragments=None, regions=None, notes=None):
        """Attach verifiable evidence (clickable links, image previews, deep links, located regions)."""
        e = ev.setdefault(sr, {})
        if links:
            e.setdefault("links", []).extend(links)
        if images:
            e.setdefault("images", []).extend(images)
        if fragments:
            e.setdefault("fragments", []).extend(fragments)
        if regions:
            e.setdefault("regions", []).extend(regions)
        if notes:
            e.setdefault("notes", []).extend(notes)

    # ---- Render the page in a headless browser when possible (runs JS, so
    # sliders/animations/lazy images/JS buttons appear), else fall back to fetch.
    rendered = None
    render_err = None
    if use_render and render_engine is not None and os.environ.get("QC_RENDER", "1") != "0":
        try:
            rendered = render_engine.render(url if url.startswith(("http://", "https://")) else "https://" + url)
        except Exception as e:  # RenderUnavailable or anything unexpected
            render_err = str(e)
            rendered = None

    geo = {}
    screenshot = ""
    shot_w = shot_h = 0
    shot_clipped = False
    render_mode = bool(rendered and rendered.get("ok"))

    if render_mode:
        html = rendered["html"]
        final_url = rendered.get("final_url") or url
        status_code = rendered.get("status_code") or 200
        load_ms = rendered.get("load_ms") or 0
        geo = rendered.get("geometry") or {}
        screenshot = rendered.get("screenshot") or ""
        shot_w = rendered.get("shot_w") or 0
        shot_h = rendered.get("shot_h") or 0
        shot_clipped = bool(rendered.get("shot_clipped"))
        page_bytes = html.encode("utf-8", "ignore")
    else:
        t0 = time.time()
        try:
            resp = session.get(url, timeout=TIMEOUT, allow_redirects=True)
        except requests.RequestException as e:
            err = f"{type(e).__name__}: {e}"
            for sr, *_ in CHECKLIST:
                put(sr, FAIL if sr in (47, 48) else MANUAL, err, "Page could not be fetched.")
            return {"url": url, "error": err, "rows": row, "raw": raw, "evidence": ev}
        load_ms = int((time.time() - t0) * 1000)
        final_url = str(resp.url)
        html = resp.text
        status_code = resp.status_code
        page_bytes = resp.content

    soup = BeautifulSoup(html, "html.parser")
    parsed = urlparse(final_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    page_size_kb = round(len(page_bytes) / 1024, 1)

    # Convert a rendered element rect (full-page px) to fractions of the
    # screenshot, so the UI can drop a marker exactly where the problem is.
    _gw = float(shot_w or geo.get("docW") or render_engine.VIEWPORT_W if render_engine else (shot_w or 1280))
    _gh = float(shot_h or geo.get("docH") or 1)

    def boxf(r):
        if not render_mode or not r or not _gw or not _gh:
            return None
        try:
            x, y, w, h = float(r["x"]), float(r["y"]), float(r["w"]), float(r["h"])
        except (KeyError, TypeError, ValueError):
            return None
        if y > _gh + 5 or w < 1 or h < 1:
            return None  # below the captured screenshot, or not visible
        return {"x": round(max(0.0, x) / _gw, 4), "y": round(max(0.0, y) / _gh, 4),
                "w": round(min(w, _gw) / _gw, 4), "h": round(min(h, _gh) / _gh, 4)}

    if status_code == 200:
        put(47, PASS, f"HTTP {status_code}", f"Loaded directly by URL in {load_ms} ms"
            + (" (rendered in a headless browser)." if render_mode else "."))
        put(48, PASS, f"HTTP {status_code}", "Stateless GET; refresh returns the same 200 response.")
    else:
        put(47, FAIL, f"HTTP {status_code}", "Page did not return 200 OK.")
        put(48, WARN, f"HTTP {status_code}", "Non-200 response on load.")
    if render_mode:
        put(51, INFO, f"{page_size_kb} KB rendered HTML",
            "Rendered in a headless browser (includes JS execution and a scripted full-page scroll), "
            "so wall-clock time here is not a fair speed metric — use Lighthouse/PageSpeed for real timings.")
    else:
        load_status = PASS if load_ms < 2500 else (WARN if load_ms < 5000 else FAIL)
        put(51, load_status, f"{load_ms} ms, {page_size_kb} KB HTML",
            "Fetch-level timing only (excludes JS/render). <2.5s good, 2.5-5s review, >5s slow.")

    title = (soup.title.get_text(strip=True) if soup.title else "")
    raw["title"] = title
    if not title:
        put(57, FAIL, "(empty)", "No <title> tag.")
    elif len(title) > 65:
        put(57, WARN, title, f"Title is {len(title)} chars (may truncate in SERP > ~60).")
    elif len(title) < 10:
        put(57, WARN, title, f"Title is short ({len(title)} chars); confirm it is descriptive.")
    else:
        put(57, PASS, title, f"{len(title)} chars.")

    path = parsed.path
    url_issues = []
    if re.search(r"[A-Z]", path):
        url_issues.append("uppercase letters")
    if "_" in path:
        url_issues.append("underscores (prefer hyphens)")
    if re.search(r"[?&](p|page_id|cat)=", parsed.query):
        url_issues.append("non-pretty permalink (?p= / ?page_id=)")
    if "%20" in path or " " in path:
        url_issues.append("spaces")
    put(58, WARN if url_issues else PASS, final_url,
        ("Issues: " + ", ".join(url_issues)) if url_issues else "Clean, readable URL.")

    md = soup.find("meta", attrs={"name": "description"})
    md_c = md.get("content", "").strip() if md else ""
    raw["meta_description"] = md_c
    if not md_c:
        put(68, FAIL, "(missing)", "No meta description.")
    elif not (50 <= len(md_c) <= 160):
        put(68, WARN, md_c[:120], f"Length {len(md_c)} chars (recommended 50-160).")
    else:
        put(68, PASS, f"{len(md_c)} chars", md_c[:120])

    can = soup.find("link", rel=lambda v: v and "canonical" in v)
    can_h = urljoin(final_url, can.get("href")) if can and can.get("href") else ""
    if not can_h:
        put(69, WARN, "(missing)", "No canonical link. WordPress/Yoast usually adds one.")
    elif can_h.rstrip("/") == final_url.rstrip("/"):
        put(69, PASS, can_h, "Self-referential canonical.")
    else:
        put(69, INFO, can_h, "Canonical points elsewhere; confirm this is intended.")
        put_ev(69, links=[{"url": can_h, "text": "Canonical target"}])

    robots = soup.find("meta", attrs={"name": re.compile("^robots$", re.I)})
    robots_c = robots.get("content", "").lower() if robots else ""
    if "noindex" in robots_c or "nofollow" in robots_c:
        put(70, FAIL, robots_c, "Page is set to noindex/nofollow - remove before go-live unless intended.")
    else:
        put(70, PASS, robots_c or "(default index,follow)", "Indexable.")

    og = soup.find_all("meta", property=re.compile("^og:"))
    tw = soup.find_all("meta", attrs={"name": re.compile("^twitter:")})
    put(71, PASS if og else WARN, f"{len(og)} OG tags, {len(tw)} Twitter tags",
        "" if og else "No Open Graph tags; social shares may look poor.")

    vp = soup.find("meta", attrs={"name": "viewport"})
    put(72, PASS if vp else FAIL, vp.get("content", "") if vp else "(missing)",
        "" if vp else "No viewport meta - page will not be mobile-responsive.")

    lang = soup.find("html").get("lang") if soup.find("html") else None
    put(73, PASS if lang else WARN, lang or "(missing)", "" if lang else "Set <html lang> for accessibility/SEO.")

    icon = soup.find("link", rel=lambda v: v and "icon" in v)
    icon_href = urljoin(final_url, icon.get("href")) if icon and icon.get("href") else ""
    put(74, PASS if icon else WARN, (icon.get("href") if icon else "(missing)"),
        "" if icon else "No favicon declared.")
    if icon_href:
        put_ev(74, images=[{"src": icon_href, "alt": "favicon", "issue": "favicon"}])

    if parsed.scheme == "https":
        put(66, PASS, final_url, "Served over HTTPS (reached without SSL error).")
        http_assets = re.findall(r'(?:src|href)=["\']http://[^"\']+', html, flags=re.I)
        http_assets = [a for a in http_assets if "http://www.w3.org" not in a and "http://schema.org" not in a]
        if http_assets:
            put(67, FAIL, f"{len(http_assets)} http:// asset reference(s)",
                "Mixed content on an HTTPS page; examples: " + "; ".join(a[:80] for a in http_assets[:3]))
            put_ev(67, notes=[re.sub(r'^(?:src|href)=["\']', "", a)[:140] for a in http_assets[:8]])
        else:
            put(67, PASS, "none", "No insecure http:// asset references found.")
    else:
        put(66, FAIL, final_url, "Not served over HTTPS.")
        put(67, NA, "", "Page is not HTTPS.")

    heads = [(int(h.name[1]), h.get_text(" ", strip=True)) for h in soup.find_all(re.compile("^h[1-6]$"))]
    raw["headings"] = [{"level": l, "text": t} for l, t in heads]
    h1s = [t for l, t in heads if l == 1]
    put(8, PASS if heads else WARN, f"{len(heads)} headings",
        "Review heading/subheading text below for correctness." if heads else "No headings found.")
    head_box = {}
    if render_mode:
        for gh in (geo.get("headings") or []):
            t = (gh.get("text") or "").strip()
            if t and t not in head_box:
                b = boxf(gh)
                if b:
                    head_box[t] = b
    if heads:
        put_ev(8, fragments=[{"text": t, "label": f"H{l}", "box": head_box.get(t)}
                             for l, t in heads[:30] if t])
    hier_issues = []
    if len(h1s) == 0:
        hier_issues.append("no H1")
    elif len(h1s) > 1:
        hier_issues.append(f"{len(h1s)} H1s (expected 1)")
    prev = 0
    for l, _ in heads:
        if prev and l > prev + 1:
            hier_issues.append(f"jump H{prev}->H{l}")
        prev = l
    put(59, FAIL if ("no H1" in str(hier_issues)) else (WARN if hier_issues else PASS),
        f"H1={h1s or '(none)'}", "; ".join(hier_issues) if hier_issues else "Single H1, no skipped levels.")
    if h1s:
        put_ev(59, fragments=[{"text": t, "label": "H1", "box": head_box.get(t)} for t in h1s[:5] if t])

    page_text = soup.get_text(" ", strip=True)
    raw["page_text"] = page_text[:6000]

    # Main content only: strip chrome (nav, header, footer, menus, widgets,
    # cookie/popups, scripts) so content checks and the AI don't mistake a
    # repeated menu for "duplicated content" or a widget for body copy.
    main_soup = BeautifulSoup(html, "html.parser")
    for sel in ("script", "style", "noscript", "header", "nav", "footer", "aside",
                "[role=navigation]", "[role=banner]", "[role=contentinfo]",
                "[class*=menu]", "[class*=nav-]", "[class*=navbar]", "[class*=header]",
                "[class*=footer]", "[class*=widget]", "[class*=cookie]", "[class*=popup]",
                "[class*=modal]", "[class*=offcanvas]", "[class*=whatsapp]", "[class*=social]",
                "[id*=menu]", "[aria-hidden=true]"):
        try:
            for el in main_soup.select(sel):
                el.decompose()
        except Exception:
            pass
    main_container = (main_soup.select_one("main, article, [role=main], .entry-content, .site-main")
                      or main_soup.body or main_soup)
    main_text = main_container.get_text(" ", strip=True) if main_container else ""
    # De-duplicate consecutive repeated lines/phrases that survive (menus, etc.)
    main_text = re.sub(r"[ \t]{3,}", "  ", main_text)
    raw["main_text"] = main_text[:9000]
    content_text = main_text or page_text

    placeholders = []
    ph_frags = []
    for pat in [r"lorem ipsum", r"dolor sit amet", r"placeholder text", r"dummy text",
                r"insert (?:text|content) here", r"your text here", r"coming soon",
                r"sample text", r"text goes here", r"lipsum"]:
        m = re.search(pat, content_text, re.I)
        if m:
            placeholders.append(pat.replace(r"(?:text|content)", "text/content"))
            ph_frags.append({"text": m.group(0), "label": "placeholder"})
    put(12, FAIL if placeholders else PASS, "; ".join(placeholders) if placeholders else "none found",
        "Placeholder phrases detected - review." if placeholders else "No common placeholder phrases in main content.")
    if ph_frags:
        put_ev(12, fragments=ph_frags)

    # Duplication: compare main-content paragraphs only (exclude nav/footer chrome).
    paras = [p.get_text(" ", strip=True) for p in main_container.find_all("p")
             if len(p.get_text(strip=True)) > 40] if main_container else []
    dupes = len(paras) - len(set(paras))
    put(10, WARN if dupes else PASS, f"{len(paras)} content paragraphs, {dupes} duplicate",
        "Duplicate paragraph blocks in the main content; confirm intentional." if dupes
        else "No duplicated paragraph blocks in the main content.")

    css = collect_css_text(session, soup, final_url)
    families = set(re.findall(r"font-family\s*:\s*([^;{}]+)", css, re.I))
    fam_clean = sorted({f.strip().split(",")[0].strip(" '\"") for f in families if f.strip()})[:12]
    put(3, INFO, f"{len(fam_clean)} base families: {', '.join(fam_clean) if fam_clean else 'n/a'}",
        "Font family/size/weight/colour consistency is partly visual - confirm against design.")
    px_sizes = [float(x) for x in re.findall(r"font-size\s*:\s*([\d.]+)px", css, re.I)]
    body_match = re.search(r"body\s*\{[^}]*font-size\s*:\s*([\d.]+)px", css, re.I)
    small = sorted({s for s in px_sizes if s < 16})
    _comp = geo.get("computed") or {} if render_mode else {}
    _cpx = _comp.get("sample_font_px") or _comp.get("body_font_px")
    if render_mode and _cpx:
        put(65, PASS if _cpx >= 15.5 else WARN, f"computed body text size: {round(_cpx, 1)}px",
            "Body text renders at >=16px." if _cpx >= 15.5
            else f"Body text renders at {round(_cpx, 1)}px — below the 16px readability guideline.")
    elif body_match:
        body_px = float(body_match.group(1))
        put(65, PASS if body_px >= 16 else FAIL, f"body font-size: {body_px}px",
            "Body base >=16px." if body_px >= 16 else "Body base font-size below 16px.")
    elif px_sizes:
        put(65, WARN if small else PASS,
            f"no explicit body size; {len(small)} declared size(s) <16px" if small else "no sizes <16px in CSS",
            ("Small sizes found: " + ", ".join(f"{s}px" for s in small)) if small else
            "No sub-16px font-size declarations found in scanned CSS.")
    else:
        put(65, INFO, "no px font-size in scanned CSS",
            "Theme likely sets sizes via rem/em (or external CSS not scanned). Default browser body text is 16px; "
            "confirm the computed size is >=16px.")
    anchors = soup.find_all("a", href=True)
    internal, external, tel, mailto, empty_anchors = [], [], [], [], 0
    link_text = {}  # absolute url -> first non-empty anchor text
    for a in anchors:
        href = a.get("href", "").strip()
        if not href or href == "#" or href.lower().startswith("javascript:"):
            empty_anchors += 1
            continue
        if href.startswith("tel:"):
            tel.append(href); continue
        if href.startswith("mailto:"):
            mailto.append(href); continue
        absu = urljoin(final_url, href.split("#")[0])
        if not absu.startswith("http"):
            continue
        txt = a.get_text(" ", strip=True) or a.get("aria-label") or a.get("title") or ""
        if absu not in link_text and txt:
            link_text[absu] = txt[:80]
        (internal if urlparse(absu).netloc == parsed.netloc else external).append(absu)

    def link_state(v):
        """Classify a checked link: genuinely dead vs merely unverifiable.

        A host that returns 401/403/405/429/999/503 (or refuses the connection)
        has usually *blocked the automated checker*, not served a dead page.
        Reporting those as broken is the #1 false positive in fetch-based QC, so
        they are called 'blocked' (a warning to verify by hand), separate from a
        'broken' 404/410/5xx that is a real problem.
        """
        code = v[0]
        if code is None:
            return "blocked"          # connection error / timeout
        if code in (404, 410, 500, 502, 504):
            return "broken"
        if code in (401, 403, 405, 408, 429, 451, 503, 999) or 520 <= code <= 530:
            return "blocked"
        if code >= 400:
            return "broken"
        return "ok"

    def broken_links_ev(urls):
        """Build clickable evidence rows for a set of problem URLs."""
        out = []
        for u in urls:
            v = link_status.get(u, (None, ""))
            out.append({"url": u, "text": link_text.get(u, ""),
                        "status": (v[0] if v[0] else v[1]),
                        "state": link_state(v)})
        return out

    all_links = internal + external
    link_status = check_links(session, all_links)
    states = {u: link_state(v) for u, v in link_status.items()}
    broken = {u: link_status[u] for u, s in states.items() if s == "broken"}
    blocked = {u: link_status[u] for u, s in states.items() if s == "blocked"}
    raw["broken_links"] = [{"url": u, "status": (link_status[u][0] or link_status[u][1]),
                            "text": link_text.get(u, ""), "state": s}
                           for u, s in states.items() if s in ("broken", "blocked")]
    raw["external_links"] = sorted(set(external))[:60]

    nb, nk = len(broken), len(blocked)
    if nb:
        put(18, FAIL, f"{len(link_status)} links checked · {nb} broken · {nk} unverified",
            "Dead links returning 404/410/5xx — fix or remove. "
            + (f"{nk} more could not be verified (the host blocked the checker)." if nk else ""))
    elif nk:
        put(18, WARN, f"{len(link_status)} links checked · {nk} unverified",
            "No dead links found, but some hosts blocked the automated checker "
            "(401/403/429/999/timeout). Verify those by hand.")
    else:
        put(18, PASS, f"{len(link_status)} links checked", "No broken links / 404s detected.")
    ev18 = list(broken) + list(blocked)
    if ev18:
        put_ev(18, links=broken_links_ev(ev18[:25]))

    int_broken = [u for u in internal if u in broken]
    int_blocked = [u for u in internal if u in blocked]
    if int_broken:
        put(16, FAIL, f"{len(set(internal))} internal links",
            "Broken internal links (404/5xx): " + "; ".join(int_broken[:5]))
    elif int_blocked:
        put(16, WARN, f"{len(set(internal))} internal links",
            "Some internal links could not be verified (host blocked the checker): " + "; ".join(int_blocked[:5]))
    else:
        put(16, PASS, f"{len(set(internal))} internal links", "Internal links resolve (2xx/3xx).")
    if int_broken or int_blocked:
        put_ev(16, links=broken_links_ev(list(dict.fromkeys(int_broken + int_blocked))[:25]))

    ext_bad = [u for u in external if u in broken or u in blocked]
    put(17, WARN if ext_bad else PASS, f"{len(set(external))} external links",
        ("Unreachable or blocked external links (many sites block automated checks — verify by hand): "
         + "; ".join(ext_bad[:5])) if ext_bad
        else "External links reachable; confirm destinations are the intended ones.")
    if ext_bad:
        put_ev(17, links=broken_links_ev(list(dict.fromkeys(ext_bad))[:25]))
    if render_mode and geo.get("placeholders") is not None:
        ph = geo["placeholders"]
        dead = [p for p in ph if p.get("tag") == "a" and p.get("visible")
                and (p.get("href") in (None, "#") or (p.get("href") or "").lower().startswith("javascript:"))
                and not p.get("has_handler")]
        jsbtn = [p for p in ph if p.get("visible") and (p.get("has_handler") or p.get("tag") == "button")]
        if dead:
            put(75, WARN, f"{len(dead)} dead placeholder link(s) · {len(jsbtn)} working JS button(s)",
                "Anchors with href='#' / javascript: and no detected click handler — these are probably dead. "
                "(JS-driven buttons with handlers are fine and are located under 'Buttons & CTA'.)")
            put_ev(75, regions=[{"box": boxf(p), "label": (p.get("text") or "#")[:48]} for p in dead[:20] if boxf(p)])
        else:
            put(75, PASS, f"0 dead placeholder links · {len(jsbtn)} JS button(s)",
                "No dead href='#' links. JS-driven buttons were detected and located.")
        if jsbtn:
            put_ev(21, regions=[{"box": boxf(p), "label": (p.get("text") or p.get("tag") or "button")[:48]}
                                for p in jsbtn[:30] if boxf(p)])
    else:
        put(75, WARN if empty_anchors else PASS, f"{empty_anchors} empty/js anchors",
            "Links with href='#' or javascript: - fine if JS-driven, otherwise dead links." if empty_anchors
            else "No empty placeholder anchors.")

    navhost = soup.find("header") or soup.find("nav")
    nav_links = []
    if navhost:
        for a in navhost.find_all("a", href=True):
            absu = urljoin(final_url, a["href"].split("#")[0])
            if absu.startswith("http"):
                nav_links.append(absu)
    nav_hard = [u for u in nav_links if u in broken]
    nav_soft = [u for u in nav_links if u in blocked]
    if nav_hard:
        put(15, FAIL, f"{len(set(nav_links))} header/nav links", "Broken nav links: " + "; ".join(nav_hard[:5]))
    elif nav_soft:
        put(15, WARN, f"{len(set(nav_links))} header/nav links",
            "Nav links could not be verified (host blocked the checker): " + "; ".join(nav_soft[:5]))
    elif nav_links:
        put(15, PASS, f"{len(set(nav_links))} header/nav links", "Header/nav links resolve.")
    else:
        put(15, INFO, "0 header/nav links",
            "No <header>/<nav> links auto-detected (menu may be JS-rendered); confirm the main menu works.")
    if nav_hard or nav_soft:
        put_ev(15, links=broken_links_ev(list(dict.fromkeys(nav_hard + nav_soft))[:25]))

    logo_href = None
    for sel in soup.select("a.logo, a.site-logo, .logo a, .site-branding a, header a[rel='home'], .navbar-brand"):
        if sel.get("href"):
            logo_href = urljoin(final_url, sel["href"]); break
    if not logo_href and navhost:
        first_img_link = navhost.find("a", href=True)
        if first_img_link and first_img_link.find("img"):
            logo_href = urljoin(final_url, first_img_link["href"])
    if logo_href:
        is_home = urlparse(logo_href).path.rstrip("/") in ("", urlparse(origin).path.rstrip("/"))
        put(14, PASS if is_home else WARN, logo_href,
            "Logo links to home." if is_home else "Logo does not point to the site root - confirm intended.")
    else:
        put(14, INFO, "logo link not auto-detected",
            "Couldn't match a logo link by common selectors; confirm the logo links to the homepage.")

    bc = soup.select_one(".breadcrumb, .breadcrumbs, [aria-label*='readcrumb'], nav.rank-math-breadcrumb, .yoast-breadcrumb")
    bc_json = 'BreadcrumbList' in html
    put(19, PASS if (bc or bc_json) else NA,
        "breadcrumb markup present" if (bc or bc_json) else "none",
        "Breadcrumbs found; confirm each crumb links correctly." if (bc or bc_json) else "No breadcrumbs present on this page.")

    footer = soup.find("footer")
    if footer:
        f_links = [urljoin(final_url, a["href"].split("#")[0]) for a in footer.find_all("a", href=True)
                   if a["href"].startswith(("http", "/"))]
        f_hard = [u for u in f_links if u in broken]
        f_soft = [u for u in f_links if u in blocked]
        put(53, INFO, f"{len(f_links)} footer links; text len {len(footer.get_text(strip=True))}",
            "Confirm footer text (address, legal, nav) is correct and consistent across pages.")
        if f_hard:
            put(54, FAIL, f"{len(set(f_links))} footer links", "Broken footer links: " + "; ".join(f_hard[:5]))
        elif f_soft:
            put(54, WARN, f"{len(set(f_links))} footer links",
                "Footer links could not be verified (host blocked the checker): " + "; ".join(f_soft[:5]))
        else:
            put(54, PASS, f"{len(set(f_links))} footer links", "Footer links resolve.")
        if f_hard or f_soft:
            put_ev(54, links=broken_links_ev(list(dict.fromkeys(f_hard + f_soft))[:25]))
    else:
        put(53, INFO, "no <footer> element", "No <footer> element found; confirm the page is meant to have no footer.")
        put(54, NA, "no <footer> element", "No footer on this page, so no footer links to check.")

    put(55, PASS if (tel or mailto) else NA,
        f"{len(tel)} tel:, {len(mailto)} mailto:",
        ("tel/mailto present: " + "; ".join((tel + mailto)[:4])) if (tel or mailto) else "No tel:/mailto: links on this page.")

    foot_txt = footer.get_text(" ", strip=True) if footer else page_text[-1500:]
    years = re.findall(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?(\d{4})", foot_txt, re.I)
    if not years:
        years = re.findall(r"\b(20\d{2})\b", foot_txt)
    if years:
        y = max(int(x) for x in years)
        put(56, PASS if y >= CURRENT_YEAR else WARN, f"year: {y}",
            "Current." if y >= CURRENT_YEAR else f"Footer year {y} is behind the current year {CURRENT_YEAR}.")
    else:
        put(56, INFO, "no year found in footer", "No copyright year detected; confirm the footer shows the current year if expected.")

    imgs = soup.find_all("img")

    if render_mode and geo.get("images") is not None:
        # Authoritative: the browser actually loaded (or failed) each image, and
        # we know its native pixels vs the size it is displayed at.
        gimgs = [im for im in geo["images"] if (im.get("src") or "") and not str(im.get("src")).startswith("data:")]
        total_img = len(gimgs)

        broken_imgs = [im for im in gimgs if im.get("complete") and not im.get("loaded")]
        if broken_imgs:
            put(26, FAIL, f"{total_img} image(s) · {len(broken_imgs)} not displaying",
                "These <img> elements rendered but their source failed to load — broken on the live page.")
            put_ev(26, images=[{"src": im["src"], "alt": im.get("alt") or "", "issue": "broken",
                                "box": boxf(im)} for im in broken_imgs[:16]])
        else:
            put(26, PASS, f"{total_img} image(s), 0 broken", "Every image element loaded in the rendered page.")

        noalt_imgs = [im for im in gimgs if im.get("visible")
                      and (im.get("alt") is None or str(im.get("alt")).strip() == "")]
        put(32, WARN if noalt_imgs else PASS, f"{total_img - len(noalt_imgs)}/{total_img} have alt text",
            f"{len(noalt_imgs)} visible image(s) missing alt text (ok only if purely decorative)." if noalt_imgs
            else "All images have alt text.")
        if noalt_imgs:
            put_ev(32, images=[{"src": im["src"], "alt": None, "issue": "no-alt", "box": boxf(im)}
                               for im in noalt_imgs[:16]])

        distorted = []
        for im in gimgs:
            if not im.get("loaded"):
                continue
            nw, nh, dw, dh = (im.get("nat_w") or 0, im.get("nat_h") or 0,
                              im.get("disp_w") or 0, im.get("disp_h") or 0)
            if nw < 2 or nh < 2 or dw < 2 or dh < 2:
                continue
            an, ad = nw / nh, dw / dh
            stretched = abs(ad - an) / an > 0.12
            upscaled = dw > nw * 1.4
            if stretched or upscaled:
                why = "stretched" if stretched else "upscaled/blurry"
                distorted.append({"src": im["src"], "alt": im.get("alt") or "", "issue": "distorted",
                                  "box": boxf(im), "note": f"{why}: shown {dw}×{dh}px, native {nw}×{nh}px"})
        if distorted:
            put(27, WARN, f"{len(distorted)}/{total_img} image(s) stretched or upscaled",
                "Displayed size/aspect differs from the image's native pixels, so these look distorted or blurry: "
                + "; ".join((d["src"].split("/")[-1] or "")[:22] + f" ({d['note']})" for d in distorted[:3]))
            put_ev(27, images=distorted[:16])
        else:
            put(27, PASS, f"{total_img} image(s) render at a sensible size",
                "No stretched or heavily upscaled images detected (displayed size ≈ native pixels).")
        raw["images_total"] = total_img
    else:
        img_srcs = []
        for im in imgs:
            s = im.get("src") or im.get("data-src") or ""
            if s and not s.startswith("data:"):
                img_srcs.append(urljoin(final_url, s))
        img_status = check_links(session, img_srcs)
        img_hard = {u: v for u, v in img_status.items() if link_state(v) == "broken"}
        img_soft = {u: v for u, v in img_status.items() if link_state(v) == "blocked"}
        if img_hard:
            put(26, FAIL, f"{len(imgs)} <img> · {len(img_hard)} broken · {len(img_soft)} unverified",
                "Image source(s) return 404/5xx and will not display. "
                + (f"{len(img_soft)} more could not be verified (CDN blocked the checker; may still display)." if img_soft else ""))
        elif img_soft:
            put(26, WARN, f"{len(imgs)} <img> · {len(img_soft)} unverified",
                "All images that could be checked load; some CDNs blocked the checker (403/429) — these usually still display to visitors.")
        else:
            put(26, PASS, f"{len(imgs)} <img>, 0 broken", "All checked image sources load.")
        img_issue = ([{"u": u, "v": v, "state": "broken"} for u, v in img_hard.items()]
                     + [{"u": u, "v": v, "state": "blocked"} for u, v in img_soft.items()])
        if img_issue:
            put_ev(26, images=[{"src": it["u"], "alt": "", "issue": "broken", "state": it["state"],
                                "status": (it["v"][0] if it["v"][0] else it["v"][1])} for it in img_issue[:16]])
        no_alt_imgs = [im for im in imgs if im.get("alt") is None or im.get("alt", "").strip() == ""]
        no_alt = [(im.get("src") or "")[:80] for im in no_alt_imgs]
        put(32, WARN if no_alt else PASS, f"{len(imgs)-len(no_alt)}/{len(imgs)} have alt text",
            (f"{len(no_alt)} image(s) missing alt (ok only if purely decorative).") if no_alt else "All images have alt text.")
        if no_alt_imgs:
            na_ev = []
            for im in no_alt_imgs[:16]:
                s = im.get("src") or im.get("data-src") or ""
                if s and not s.startswith("data:"):
                    na_ev.append({"src": urljoin(final_url, s), "alt": None, "issue": "no-alt"})
            if na_ev:
                put_ev(32, images=na_ev)
        no_dim_imgs = []
        for im in imgs:
            if not (im.get("width") and im.get("height")):
                s = im.get("src") or im.get("data-src") or ""
                if s and not s.startswith("data:"):
                    no_dim_imgs.append({"src": urljoin(final_url, s),
                                        "alt": im.get("alt") or "", "issue": "no-dims"})
        put(27, WARN if no_dim_imgs else PASS,
            f"{len(imgs)-len(no_dim_imgs)}/{len(imgs)} have width+height attrs",
            ("Images without explicit width/height can shift layout or distort; confirm aspect ratios. "
             f"{len(no_dim_imgs)} missing dimensions.") if no_dim_imgs
            else "All images declare width+height (less layout shift / distortion risk).")
        if no_dim_imgs:
            put_ev(27, images=no_dim_imgs[:16])
    icon_links = soup.select("a svg, a i[class*='icon'], a i[class*='fa'], a .icon")
    put(28, INFO if icon_links else NA, f"{len(icon_links)} icon-in-link element(s)",
        "Confirm each clickable icon triggers its intended action/destination." if icon_links else "No obvious clickable icons.")
    social = soup.select("a[href*='facebook'], a[href*='instagram'], a[href*='twitter'], a[href*='linkedin'], a[href*='youtube'], a[href*='x.com'], a[href*='tiktok']")
    put(29, INFO if social else NA, f"{len(social)} social link(s)",
        "Confirm each social icon opens the correct official profile." if social else "No social links detected.")
    if social:
        seen_soc = []
        soc_ev = []
        for a in social:
            h = urljoin(final_url, a.get("href", ""))
            if h.startswith("http") and h not in seen_soc:
                seen_soc.append(h)
                soc_ev.append({"url": h, "text": a.get("aria-label") or a.get("title") or ""})
        put_ev(29, links=soc_ev[:12])
    slider = soup.select_one("[class*='swiper'], [class*='slick'], [class*='carousel'], [class*='slider'], .owl-carousel, [class*='glide']")
    g_sliders = geo.get("sliders") or [] if render_mode else []
    put(30, INFO if (slider or g_sliders) else NA,
        f"{len(g_sliders)} slider/carousel region(s) on screen" if g_sliders
        else ("slider/carousel markup present" if slider else "none"),
        "Carousel/slider is JS-driven — confirm arrows, dots, autoplay and swipe work (located on the screenshot)."
        if (slider or g_sliders) else "No slider/carousel detected.")
    if g_sliders:
        put_ev(30, regions=[{"box": boxf(s), "label": (s.get("cls") or "slider")[:40]}
                            for s in g_sliders[:10] if boxf(s)])
    media = soup.find_all(["video", "audio"]) + soup.find_all("iframe", src=re.compile(r"youtube|vimeo|wistia|dailymotion", re.I))
    put(31, INFO if media else NA, f"{len(media)} media embed(s)" if media else "none",
        "Confirm play/pause/volume/fullscreen controls work." if media else "No video/audio embeds on this page.")
    raw["images_total"] = raw.get("images_total", len(imgs))

    buttons = soup.find_all("button") + soup.select("a.button, a.btn, a.wp-block-button__link, .elementor-button, input[type='submit']")
    btn_info = []
    for b in buttons[:40]:
        label = b.get_text(" ", strip=True) or b.get("value") or b.get("aria-label") or ""
        href = b.get("href")
        btn_info.append({"label": label, "href": urljoin(final_url, href) if href else None})
    raw["buttons"] = btn_info
    disabled = [b for b in buttons if b.has_attr("disabled")]
    put(21, PASS if buttons else NA, f"{len(buttons)} button/CTA element(s), {len(disabled)} disabled",
        "Buttons present; disabled ones should look disabled." if buttons else "No button-like elements detected.")
    cta_hard = [b["href"] for b in btn_info if b["href"] and b["href"] in broken]
    cta_soft = [b["href"] for b in btn_info if b["href"] and b["href"] in blocked]
    n_cta = sum(1 for b in btn_info if b["href"])
    if cta_hard:
        put(22, FAIL, f"{n_cta} linked CTAs", "Broken CTA target(s): " + "; ".join(cta_hard[:4]))
    elif cta_soft:
        put(22, WARN, f"{n_cta} linked CTAs",
            "CTA target(s) could not be verified (host blocked the checker): " + "; ".join(cta_soft[:4]))
    elif n_cta:
        put(22, PASS, f"{n_cta} linked CTAs",
            "Linked CTA destinations resolve; confirm each goes to the intended page. JS-only buttons need manual testing.")
    else:
        put(22, NA, "0 linked CTAs", "No linked CTAs found on this page; JS-only buttons need manual testing.")
    cta_bad = list(dict.fromkeys(cta_hard + cta_soft))
    if cta_bad:
        label_by = {b["href"]: b["label"] for b in btn_info if b.get("href")}
        cta_ev = broken_links_ev(cta_bad[:20])
        for row_ev in cta_ev:
            row_ev["text"] = label_by.get(row_ev["url"], row_ev.get("text", ""))
        put_ev(22, links=cta_ev)
    put(64, PASS if not (cta_hard or int_broken) else WARN,
        "section links/CTAs",
        "Section links & CTAs resolve." if not (cta_hard or int_broken) else "Some section links/CTAs are broken - see rows 16/22.")

    forms = soup.find_all("form")
    fields = soup.find_all(["input", "textarea", "select"])
    labels = soup.find_all("label")
    required = [f for f in fields if f.has_attr("required") or f.get("aria-required") == "true"]
    consent = soup.select("input[type='checkbox'][name*='consent'], input[type='checkbox'][name*='privacy'], input[type='checkbox'][name*='gdpr'], input[type='checkbox'][name*='agree']")
    typed = {f.get("type") for f in fields if f.name == "input"}
    raw["forms"] = {"forms": len(forms), "fields": len(fields), "labels": len(labels),
                    "required": len(required), "types": sorted(t for t in typed if t)}
    if forms:
        put(33, PASS if labels else WARN, f"{len(forms)} form(s), {len(fields)} fields, {len(labels)} labels",
            "Fields present; confirm every field has a visible label/placeholder." if labels else "Fields present but few/no <label>s.")
        put(34, PASS if required else WARN, f"{len(required)} required field(s)",
            "Required attributes present; confirm empty submit is blocked." if required else "No required fields marked - confirm validation.")
        put(40, PASS if consent else NA, f"{len(consent)} consent/privacy checkbox(es)",
            "Consent checkbox present; confirm it is enforced." if consent else "No consent checkbox detected on this page.")
    else:
        put(33, NA, "no forms", "No form on this page.")
        put(34, NA, "no forms", "No form on this page.")
        put(40, NA, "no forms", "No form on this page.")

    media_q = len(re.findall(r"@media[^{]*\(", css))
    put(42, INFO if media_q else WARN, f"{media_q} @media query block(s) in scanned CSS",
        "Media queries present - tablet layout likely handled; still confirm visually at ~768px." if media_q
        else "No media queries found in scanned CSS; responsive behaviour uncertain.")
    put(43, INFO if (media_q and vp) else WARN, f"viewport meta: {'yes' if vp else 'no'}, {media_q} media queries",
        "Mobile prerequisites present; confirm the ~375px layout visually." if (media_q and vp)
        else "Missing viewport meta and/or media queries - mobile layout at risk.")
    fixed_wide = re.findall(r"width\s*:\s*(\d{4,})px", css)
    if render_mode:
        _ov = geo.get("overflowing") or []
        _docov = bool(geo.get("scrollW") and geo.get("clientW") and geo["scrollW"] > geo["clientW"] + 2)
        put(44, WARN if (_ov or _docov) else PASS,
            f"{len(_ov)} element(s) extend past the viewport" if (_ov or _docov)
            else "all content stays within the viewport at 1280px",
            "Some elements reach outside the viewport edge — see row 7 for their exact locations on the screenshot."
            if (_ov or _docov) else "Nothing extends past the viewport edge in the rendered page.")
    else:
        put(44, WARN if fixed_wide else INFO, f"{len(fixed_wide)} element(s) with width >=1000px",
            "Large fixed widths can overflow small screens; confirm content stays in the viewport." if fixed_wide
            else "No oversized fixed widths flagged; confirm visually.")
    mobile_toggle = soup.select_one(".menu-toggle, .hamburger, [class*='mobile-menu'], button[aria-label*='menu'], .navbar-toggler, [class*='menu-icon']")
    put(45, PASS if mobile_toggle else WARN, "mobile menu toggle present" if mobile_toggle else "no toggle detected",
        "Mobile menu toggle found; confirm it opens/closes." if mobile_toggle else "No mobile menu toggle detected; confirm the nav collapses on mobile.")

    cookie = re.search(r"cookie|consent|gdpr|cookieyes|borlabs|cookie-?law|cookie-?notice", html, re.I)
    popup = soup.select_one("[class*='popup'], [class*='modal'], [id*='popup'], [class*='newsletter']")
    put(52, INFO if (cookie or popup) else NA,
        f"cookie/consent: {'yes' if cookie else 'no'}, popup/modal markup: {'yes' if popup else 'no'}",
        "Confirm banners/overlays appear, dismiss correctly, and don't block content." if (cookie or popup)
        else "No cookie banner / popup markup detected.")

    skip = soup.select_one("a[href='#content'], a[href^='#main'], .skip-link")
    put(60, INFO, f"{len(anchors)} links, {len(buttons)} buttons, skip-link: {'yes' if skip else 'no'}",
        "Links/buttons are natively focusable. Confirm visible focus outlines and logical tab order in a browser." +
        ("" if skip else " No skip-to-content link found."))

    phones = re.findall(r"(?:\+?\d[\d\s().-]{7,}\d)", page_text)
    emails = re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", html)
    raw["phones"] = sorted(set(phones))[:10]
    raw["emails"] = sorted(set(emails))[:10]
    put(13, INFO, f"{len(set(emails))} email(s), {len(set(phones))} phone-like string(s)",
        "Verify CTA text, labels, phone numbers and email addresses match the client's real details.")
    contact_links = ([{"url": m, "text": m.replace("mailto:", "")} for m in dict.fromkeys(mailto)][:8]
                     + [{"url": t, "text": t.replace("tel:", "")} for t in dict.fromkeys(tel)][:8])
    if contact_links:
        put_ev(13, links=contact_links)

    gen = soup.find("meta", attrs={"name": "generator"})
    gen_c = gen.get("content", "") if gen else ""
    is_wp = ("wordpress" in gen_c.lower() or "wp-content" in html or "wp-includes" in html or "/wp-json" in html)
    put(77, PASS if is_wp else INFO, gen_c or ("wp-content/wp-includes paths found" if is_wp else "no WP markers"),
        "Confirmed WordPress." if is_wp else "WordPress markers not detected (could be headless/obfuscated).")
    raw["wordpress"] = is_wp

    ids = [e.get("id") for e in soup.find_all(id=True)]
    dup_ids = sorted({i for i in ids if ids.count(i) > 1})
    put(76, WARN if dup_ids else PASS, f"{len(dup_ids)} duplicate id(s)",
        ("Duplicate IDs break anchors/JS/a11y: " + ", ".join(dup_ids[:8])) if dup_ids else "All element IDs unique.")
    if dup_ids:
        put_ev(76, notes=[f"#{i}" for i in dup_ids[:16]])

    # ---- Automated heuristics for checks that used to be left "Manual" ----
    # These read the fetched HTML/CSS. They can't replace a human's eyes on a
    # rendered page, but they turn a dead "go test it yourself" into a concrete,
    # evidence-backed signal (Pass / Warning / Info) wherever one can be derived.

    # 2 — section/column alignment: look for a real layout system.
    gridflex = len(re.findall(r"display\s*:\s*(?:flex|grid|inline-flex)", css, re.I))
    cols = len(soup.select("[class*='col'], [class*='row'], [class*='grid'], [class*='flex'], [class*='container']"))
    put(2, PASS if (gridflex or cols) else INFO, f"{gridflex} flex/grid CSS rules · {cols} layout containers",
        "Modern flex/grid layout detected; sections/columns should align — confirm visually." if (gridflex or cols)
        else "No flex/grid layout system parsed; confirm alignment visually.")

    # 4 — spacing scale consistency.
    space_vals = sorted(set(re.findall(r"(?:margin|padding|gap)(?:-\w+)?\s*:\s*([\d.]+(?:px|rem|em))", css, re.I)))
    put(4, INFO, f"{len(space_vals)} distinct spacing value(s) in CSS",
        ("Spacing scale in use: " + ", ".join(space_vals[:10]) + ". A consistent scale keeps margins/padding even.")
        if space_vals else "No explicit spacing values parsed from scanned CSS.")

    # 5 — backgrounds / borders / dividers defined.
    n_border = len(re.findall(r"\bborder(?:-\w+)?\s*:", css, re.I))
    n_shadow = len(re.findall(r"box-shadow\s*:", css, re.I))
    n_bg = len(re.findall(r"background(?:-color|-image)?\s*:", css, re.I))
    put(5, INFO, f"{n_border} border · {n_shadow} shadow · {n_bg} background rule(s)",
        "Borders, dividers and backgrounds are defined in CSS; confirm they render cleanly at each breakpoint.")

    # 6 & 7 — overflow / horizontal scroll. In render mode we know which elements
    # actually spill past the viewport edge and exactly where they are.
    overflow_el = geo.get("overflowing") or [] if render_mode else []
    if render_mode:
        doc_overflow = bool(geo.get("scrollW") and geo.get("clientW") and geo["scrollW"] > geo["clientW"] + 2)
        if overflow_el or doc_overflow:
            put(7, WARN, f"{len(overflow_el)} element(s) spill past the viewport"
                + (" · page scrolls horizontally" if doc_overflow else ""),
                "Content extends past the right edge at 1280px — the usual cause of horizontal scroll. "
                "Offending elements are located on the screenshot.")
            put(6, WARN, f"{len(overflow_el)} overflowing element(s)",
                "These elements reach outside their container/viewport; confirm nothing overlaps or clips.")
            regs = [{"box": boxf(o), "label": (o.get("tag", "") + (("." + o.get("cls", "").split()[0]) if o.get("cls") else ""))[:40]}
                    for o in overflow_el[:12] if boxf(o)]
            if regs:
                put_ev(7, regions=regs)
                put_ev(6, regions=regs)
        else:
            put(7, PASS, "no element spills past the viewport at 1280px", "No horizontal overflow detected in the rendered page.")
            put(6, PASS, "no overflowing elements detected", "No content reaches outside its container at 1280px.")
    else:
        put(6, WARN if fixed_wide else INFO, f"{len(fixed_wide)} element(s) with width >=1000px",
            "Large fixed widths can push content outside its container; confirm nothing overlaps or clips." if fixed_wide
            else "No oversized fixed-width elements flagged; confirm no overlap/clipping visually.")
        put(7, WARN if fixed_wide else PASS,
            f"{len(fixed_wide)} fixed width(s) >=1000px · viewport {'set' if vp else 'missing'}",
            "Fixed widths wider than a phone are the usual cause of horizontal scroll; confirm at ~375px." if fixed_wide
            else "No oversized fixed widths found; horizontal scrolling is unlikely.")

    # 11 — text cut off (clamp / ellipsis / overflow:hidden).
    n_clamp = len(re.findall(r"line-clamp|text-overflow\s*:\s*ellipsis|overflow\s*:\s*hidden", css, re.I))
    put(11, INFO, f"{n_clamp} clamp/ellipsis/overflow-hidden rule(s) in CSS",
        "Text clamping is usually intentional (cards/teasers); confirm no important copy is cut off." if n_clamp
        else "No text-clamping CSS found; full text should display.")

    # 9 — mechanical spelling/grammar signals on the MAIN content only (the AI
    # layer refines this). Deliberately conservative: element-join artifacts and
    # "read more" ellipses must not be reported as errors.
    gr = []
    rep = re.search(r"\b(\w{4,})\s+\1\b", content_text, re.I)
    if rep and rep.group(1).lower() not in ("that", "very", "really"):
        gr.append(f"repeated word '{rep.group(1)}'")
    if re.search(r"[a-z]{2,}  +[a-z]", content_text, re.I):
        gr.append("double spaces inside a sentence")
    if re.search(r"[a-z]{3,}\s+[,;:!?]", content_text, re.I):
        gr.append("space before punctuation")
    put(9, WARN if gr else INFO, "; ".join(gr) if gr else "no obvious mechanical issues",
        ("Possible mechanical issues: " + "; ".join(gr) + ". Confirm on the page; a full proofread is still recommended.") if gr
        else "No obvious mechanical issues in the main content; a full proofread is still recommended.")

    # 24 — hover / focus / disabled interactive states.
    has_focus = bool(re.search(r":focus(?:-visible)?\b", css))
    has_hover = bool(re.search(r":hover\b", css))
    has_disabled = bool(re.search(r":disabled|\[disabled\]|\.disabled\b", css))
    sig = [s for s, f in ((":focus", has_focus), (":hover", has_hover), ("disabled", has_disabled)) if f]
    put(24, PASS if (has_focus and has_hover) else (INFO if sig else WARN),
        f"interactive-state rules: {', '.join(sig) or 'none found'}",
        "Hover/focus (and disabled) states are styled; confirm keyboard focus is visibly distinct." if (has_focus and has_hover)
        else ("Some interactive-state styling found; make sure keyboard focus is clearly visible." if sig
              else "No :hover/:focus styling in scanned CSS — keyboard focus may be invisible. Add a visible focus style."))

    # 36 — invalid email/phone handled via typed inputs or patterns.
    email_inp = soup.select("input[type='email']")
    tel_inp = soup.select("input[type='tel']")
    pat_inp = soup.select("input[pattern]")
    if forms:
        if email_inp or tel_inp or pat_inp:
            put(36, PASS, f"{len(email_inp)} email · {len(tel_inp)} tel · {len(pat_inp)} pattern input(s)",
                "Typed/pattern inputs trigger built-in format validation; confirm bad values are rejected on submit.")
        else:
            put(36, WARN, "no typed email/tel/pattern inputs",
                "Fields are plain text, so malformed emails/phones may be accepted. Use type=email / type=tel or a pattern.")
    else:
        put(36, NA, "no forms", "No form on this page.")

    # 41 — desktop layout prerequisites.
    put(41, PASS if vp else INFO, f"viewport {'set' if vp else 'missing'} · {media_q} media query block(s)",
        "Responsive prerequisites present; spot-check the ~1280px+ desktop layout visually.")

    # 46 — touch targets.
    put(46, INFO if vp else WARN, f"{len(buttons)} tappable button/CTA element(s) · viewport {'set' if vp else 'missing'}",
        "Tap-target size needs a device; ensure buttons/links are ~44x44px and well spaced." if vp
        else "No viewport meta — tap targets and spacing will be wrong on mobile.")

    # 61 — text/background contrast (WCAG). In render mode use the browser's
    # *computed* colours (authoritative); otherwise best-effort from CSS text.
    comp = geo.get("computed") or {} if render_mode else {}
    c_txt = _parse_color(comp.get("text_color")) if comp else None
    c_bg = _parse_color(comp.get("bg_color")) if comp else None
    src_note = "computed from the rendered page"
    if not (c_txt and c_bg):
        txt_col = _first_decl(css, r"(?:^|[\s,>])body\b", "color")
        bg_col = _first_decl(css, r"(?:^|[\s,>])(?:body|html)\b", r"background(?:-color)?")
        c_txt, c_bg = c_txt or _parse_color(txt_col), c_bg or _parse_color(bg_col)
        src_note = "from scanned CSS"
    if c_txt and c_bg:
        ratio = _contrast_ratio(c_txt, c_bg)
        samp = (comp.get("sample_text") or "").strip()
        put(61, PASS if ratio >= 4.5 else (WARN if ratio >= 3 else FAIL),
            f"body text rgb{c_txt} on rgb{c_bg} = {ratio}:1 ({src_note})",
            ("Meets WCAG AA (>=4.5:1) for normal body text." if ratio >= 4.5
             else ("Below AA for normal text (needs 4.5:1); acceptable only for large/bold text (>=3:1)." if ratio >= 3
                   else "Fails WCAG contrast — body text is hard to read against its background."))
            + (f' Sampled text: "{samp[:40]}".' if samp else ""))
    else:
        put(61, INFO, "could not resolve both text and background colour",
            "Colours are likely set via variables, gradients or images; run a contrast checker on the live page.")

    # 23 — button labels match their action (AI refines this online).
    labelled_btns = [b for b in btn_info if b.get("label")]
    if btn_info:
        put(23, INFO, f"{len(labelled_btns)}/{len(btn_info)} button(s)/CTA(s) carry a text label",
            "Labelled CTAs found — confirm each label matches where it links / what it does "
            "(unlabelled or icon-only buttons need an accessible name).")
    else:
        put(23, NA, "no button/CTA elements", "No buttons or CTAs detected on this page.")

    # 25 / 35 / 37 / 38 / 39 — real form-submission behaviours: N/A when there is
    # no form, otherwise a genuine manual step (a fetch cannot submit a form).
    for sr in (25, 35, 37, 38, 39):
        if not forms and sr != 25:
            put(sr, NA, "no forms", "No form on this page.")
        elif not forms and sr == 25:
            put(sr, NA, "no forms/submit actions", "No form to double-submit on this page.")

    # 63 — interactive components (tabs / accordions / cards / filters / pagination).
    comp = soup.select("[class*='accordion'], [class*='tab'], [role='tab'], details, [class*='card'], "
                       "[class*='pricing'], [class*='pagination'], [class*='pager'], [class*='filter'], [aria-expanded]")
    put(63, INFO if comp else NA, f"{len(comp)} interactive component(s) detected",
        "Tabs/accordions/cards/filters/pagination found — confirm each opens/switches/paginates correctly." if comp
        else "No tab/accordion/card/filter/pagination markup detected on this page.")

    for sr, module, checkpoint, mode in CHECKLIST:
        if sr not in row:
            put(sr, MANUAL, "", MANUAL_GUIDANCE.get(sr, "Requires visual/interactive testing in a rendered browser."))

    return {"url": url, "final_url": final_url, "status_code": status_code,
            "load_ms": load_ms, "page_kb": page_size_kb, "wordpress": is_wp,
            "rows": row, "raw": raw, "evidence": ev,
            "render_mode": render_mode, "render_error": render_err,
            "screenshot": screenshot, "shot_w": shot_w, "shot_h": shot_h,
            "shot_clipped": shot_clipped}
