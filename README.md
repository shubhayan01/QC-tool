# Justwords QC tool

An AI-assisted website **quality-control dashboard**. Paste a URL (or add
images), and it runs the full **77-point QC checklist** and layers an AI expert
verdict on top — no setup, no keys to enter.

- **Professional light UI** — a clean, SaaS-style audit report (indigo on white).
- **Headless-browser rendering** — each page is loaded in a real (read-only)
  Chromium that runs its JavaScript and scrolls top-to-bottom, so sliders,
  scroll-triggered animations, lazy-loaded images and JS-wired buttons are seen
  correctly instead of missed or wrongly flagged. Image "broken" / "distorted"
  verdicts come from the browser's actual load state and native-vs-displayed
  pixels; contrast and font size come from computed styles. If Chromium can't
  run, the tool falls back to a plain fetch automatically (set `QC_RENDER=0` to
  force fetch mode) and says so in the report.
- **Screenshot with pinned problems** — the real rendered screenshot is shown
  with a numbered pin on every located issue (broken/distorted/no-alt images,
  sliders, overflowing elements, dead `#` links vs working JS buttons, the H1…).
  Click a pin — or **"point #n"** next to a problem — to jump to exactly where it
  is on the page.
- **Verifiable evidence** — findings link straight to the problem: every broken
  URL is clickable, every offending image is previewed inline, and on-page issues
  (wrong H1, placeholder text) get a *jump-to-it* deep link into the live page
  (Chromium text-fragment highlight).
- **Health score + grade** — an at-a-glance 0–100 health ring (automated pass
  rate over the checks that produced a verdict) with an A–F grade.
- **Accurate broken-link detection** — a host that blocks the checker (401 / 403 /
  429 / 999 / timeout) is reported as *unverified*, not *broken*, so the common
  fetch-based false positive is gone.
- **Fetch-based** — the scanned page's HTML and a few stylesheets are downloaded
  and parsed. Nothing on the page is ever executed.
- **Choose your AI engine** — in **⚙ Settings**, paste a **Claude API key** to use
  Anthropic's models. Claude is multimodal, so it also **reads the screenshot** and
  judges the visual checkpoints (alignment, spacing, backgrounds/borders, overlap,
  text cut-off, desktop layout) that were previously Manual. The key is stored only
  in your browser and sent to this app's server with each scan. With no key, the
  tool uses a free text-only fallback (Groq). Default Claude model is
  **Claude Sonnet 5.5** (Haiku 5.5 for lowest cost, Opus 5.5 for most capable).
- **Clickable status filters** — click *Fail / Warning / Pass / Info / Manual /
  N/A* to show only those checkpoints.

## What it checks

Every checkpoint from the QC checklist:

| Area | Examples |
|------|----------|
| Page Layout & UI | fonts, horizontal scroll |
| Content | headings, spelling/grammar (AI), placeholder text, duplication, ≥16px body |
| Navigation & Links | broken links/404s, header/footer/internal/external, logo, breadcrumbs |
| Buttons & CTA | clickable, destinations resolve, labels match actions (AI) |
| Images & Icons | load, alt text, social icons, sliders, media |
| Forms | fields/labels, required, consent checkboxes |
| Responsive | viewport, media queries, mobile menu, oversized widths |
| Browser & Functionality | load, refresh, timing, cookie/popup markup |
| Footer | links, phone/email, copyright year |
| Basic SEO & Accessibility | title, URL, H1 hierarchy, keyboard focus |
| Technical & SEO | HTTPS, mixed content, meta description, canonical, robots, OG, favicon, duplicate IDs, WordPress detection |

Most checks are **automated from the fetched HTML/CSS** — including ones that used
to be manual: layout system (flex/grid), spacing scale, borders/backgrounds,
horizontal-scroll risk from oversized widths, hover/focus states, WCAG text
contrast (computed from CSS colours), form input-type validation, interactive
components, and basic spelling/grammar signals. Only **five checks stay Manual**
because a fetch genuinely cannot perform them: matching an approved design,
browser Back behaviour, cross-browser rendering, console errors, and
page-specific intent. Real form-submission rows are **N/A** when a page has no
form, and **Manual** only when one exists.

A **Problems to fix** panel lists every failed or flagged check with a link
straight to it, and the **AI layer** judges the subjective text rows (headings,
spelling/grammar, CTA/contact correctness, title, URL) and writes an overall
verdict with a content score, top issues, and strengths.

**Image QC** measures each image you add (dimensions, file weight, format, aspect
ratio) in the browser, then the AI reviewer assesses fitness for web use —
resolution, page-weight, format suitability and distortion risk.

## Run locally

```bash
pip install -r requirements.txt
python -m playwright install chromium   # headless browser for rendering
python app.py
# open http://localhost:5000 and paste your Claude API key in ⚙ Settings

# Optional: preconfigure a key on the server instead of the UI —
#   Claude:  export ANTHROPIC_API_KEY=sk-ant-...   (or a gitignored claude_key.txt)
#   Groq:    export GROQ_API_KEY=gsk_...           (or a gitignored groq_key.txt)
# QC_CLAUDE_MODEL overrides the default claude-sonnet-5-5.
```

## Deploy on Render

This repo includes a `render.yaml` blueprint.

1. Push to GitHub.
2. In Render: **New → Blueprint**, point it at the repo. Render runs
   `gunicorn app:app` on the free plan.
3. In the service's **Environment** tab, set `GROQ_API_KEY` to your key (the
   blueprint already declares it with `sync: false`, so Render will prompt for
   it). `QC_MODEL` defaults to `openai/gpt-oss-120b`.

## Project layout

```
app.py            Flask app: routes, scoring, AI merge, server-side key/model
qc_core.py        77-point scanner (render-aware; fetch fallback)
render_engine.py  Headless-Chromium render: JS, screenshot, element geometry
ai_engine.py      AI calls: content verdict + image assessment
static/           Frontend (index.html, style.css, app.js)
render.yaml       Render blueprint
requirements.txt  Python deps
```

## API

| Method | Path | Body | Returns |
|--------|------|------|---------|
| POST | `/api/scan` | `{url}` | 77 checkpoints + AI verdict |
| POST | `/api/scan-image` | `{images[], context?}` | AI image assessment |
