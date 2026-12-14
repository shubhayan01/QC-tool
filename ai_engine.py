#!/usr/bin/env python3
"""
ai_engine.py -- AI judging layer for the Justwords QC tool.

Two providers, chosen per request by the server (app.py):

  * Claude  (Anthropic official SDK) -- preferred when a Claude API key is
    configured (in the UI Settings, or ANTHROPIC_API_KEY on the server). Claude
    is multimodal, so it also looks at the real rendered screenshot and judges
    the visual checkpoints (alignment, spacing, overlap, text cut-off, layout)
    that a text-only model cannot.
  * Groq    (OpenAI-compatible HTTP) -- the zero-cost fallback. Text only.

Public entry points (both dispatch on which key is supplied):

  * judge_content(scan, *, claude_key, claude_model, groq_key, groq_model, use_vision)
  * judge_images(images_meta, context, *, claude_key, claude_model, groq_key, groq_model)
"""

import base64
import json
import os
import re
from io import BytesIO

import requests

try:
    import anthropic  # official Anthropic SDK
except ImportError:  # pragma: no cover - only if the dep isn't installed yet
    anthropic = None

# ---- Groq (OpenAI-compatible) config ----
GROQ_API_BASE = "https://api.groq.com/openai/v1"
TIMEOUT = 90

# ---- Claude config ----
CLAUDE_EFFORT = os.environ.get("QC_CLAUDE_EFFORT", "medium")  # low|medium|high|xhigh|max
CLAUDE_MAX_EDGE = int(os.environ.get("QC_CLAUDE_MAX_EDGE", "1568"))  # screenshot long-edge px

# Checkpoints the AI can judge from the fetched TEXT evidence (any provider).
TEXT_JUDGE_ROWS = {
    8:  "Headings and subheadings are correct, meaningful and free of typos.",
    9:  "Spelling, grammar and punctuation across the visible page text.",
    10: "Content reads as complete and is not accidentally duplicated or thin.",
    13: "Labels, CTA wording and contact details (emails/phones) look correct and professional.",
    23: "Each button label matches where it actually links / what it does.",
    57: "The page <title> is appropriate, descriptive and well written.",
    58: "The URL is clean, readable and human-friendly.",
}

# Checkpoints only a VISION model can judge, from the rendered screenshot.
# These are normally left "Manual" by the scanner; Claude fills them in.
VISION_JUDGE_ROWS = {
    2:  "Sections, columns and content are properly aligned (no ragged or broken grid).",
    4:  "Spacing, margins and padding look consistent and balanced between sections.",
    5:  "Backgrounds, borders and divider lines display correctly (nothing missing or broken).",
    6:  "No content overlaps, is clipped, or spills outside its container.",
    11: "Text is fully visible and not cut off, truncated or colliding with other elements.",
    41: "The desktop layout looks correct, complete and visually professional.",
}


class AIError(Exception):
    pass


# ======================================================================
# Shared helpers
# ======================================================================

def _extract_json(text):
    if not text:
        raise AIError("Empty response from the AI model.")
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.M).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    raise AIError("The AI model did not return valid JSON.")


def _content_evidence(scan):
    """Build the text evidence block + whether the excerpt was trimmed."""
    raw = scan.get("raw", {})
    # Prefer the cleaned main-content text (nav/header/footer/widgets removed) and
    # trim it at a sentence boundary so a mid-word cut is never read as the page
    # "ending abruptly" / being incomplete.
    main = raw.get("main_text") or raw.get("page_text", "")
    excerpt = main[:6500]
    cut = max(excerpt.rfind(". "), excerpt.rfind("! "), excerpt.rfind("? "), excerpt.rfind(".\n"))
    if cut > 2500:
        excerpt = excerpt[:cut + 1]
    content_is_excerpt = len(main) > len(excerpt)
    headings = [h for h in raw.get("headings", []) if (h.get("text") or "").strip()][:36]
    evidence = {
        "url": scan.get("final_url") or scan.get("url"),
        "title": raw.get("title", ""),
        "meta_description": raw.get("meta_description", ""),
        "headings": headings,
        "buttons": raw.get("buttons", [])[:30],
        "emails": raw.get("emails", []),
        "phones": raw.get("phones", []),
        "broken_links": raw.get("broken_links", [])[:10],
        "images_total": raw.get("images_total", 0),
        "is_wordpress": raw.get("wordpress", False),
        "main_content_excerpt": excerpt,
        "main_content_is_excerpt": content_is_excerpt,
    }
    return evidence


def _system_prompt(has_vision):
    base = (
        "You are a meticulous senior website QC (quality-control) auditor. "
        "Judge ONLY from the evidence provided. For text checkpoints, judge only the "
        "main body content — navigation, header, footer, menus and widgets have already "
        "been removed. Quote the exact text you flag; if you cannot quote it from the "
        "evidence, do NOT flag it. Never invent problems.\n"
        "IMPORTANT guards against false positives:\n"
        "- The content may be an EXCERPT (see main_content_is_excerpt). If true, do NOT "
        "say the page is incomplete, thin, or 'ends abruptly' — judge only what is shown.\n"
        "- Do NOT treat a list of service/section names or any repeated menu as 'duplicated content'.\n"
        "- Treat a trailing '…' or '..' on a card/teaser as an intentional 'read more' "
        "truncation, not a punctuation error.\n"
    )
    if has_vision:
        base += (
            "\nSCREENSHOT SECTIONS of the rendered page are attached, stacked top-to-bottom "
            "(they are slices of one continuous page, not separate pages). Use them — and "
            "only them — to judge the VISUAL checkpoints (alignment, spacing, backgrounds/"
            "borders, overlap/clipping, text cut-off, overall desktop layout).\n"
            "IMPORTANT visual guards:\n"
            "- A section boundary is just where the slice was cut — do NOT treat it as text "
            "being cut off or content ending.\n"
            "- The capture is compressed, so fine text can look soft — do NOT flag "
            "blurriness or anti-aliasing, and do NOT guess at tiny details you cannot see.\n"
            "- Generous whitespace, full-width sections and modern minimal layouts are "
            "intentional — judge whether it looks deliberate and professional, not whether "
            "it is dense.\n"
            "- Only flag a visual problem you can actually SEE: elements clearly overlapping, "
            "text visibly cut off or running outside its box, obviously broken/misaligned "
            "sections, a missing/broken background. When in doubt, Pass.\n"
        )
    base += (
        "Severity (apply these thresholds consistently every time — identical evidence "
        "must always give the identical verdict):\n"
        "- 'Fail' ONLY for a serious, concrete defect a client would reject: broken, wrong, "
        "or clearly unprofessional. You must be able to point to the specific offending text "
        "or element.\n"
        "- 'Warning' for a minor polish issue (one typo, a double space, slightly uneven "
        "spacing).\n"
        "- 'Pass' when it is clean, OR when the evidence is insufficient to prove a defect. "
        "Never guess: absence of evidence is a Pass, not a Fail.\n"
        "Every 'finding' must clearly STATE the reason for the verdict in one plain sentence: "
        "for Pass say briefly why it is fine; for Fail/Warning name the exact problem and quote "
        "or locate it. Do not leave a finding vague or empty. Respond ONLY with JSON."
    )
    return base


def _user_prompt(evidence, rows):
    rows_spec = "\n".join(f'  "{sr}": "{desc}"' for sr, desc in rows.items())
    return f"""Audit this web page using the evidence below.

EVIDENCE (JSON):
{json.dumps(evidence, ensure_ascii=False)}

For each checkpoint id, decide a status of "Pass", "Fail" or "Warning" and give a
short, specific finding. For text rows, quote the exact text you are flagging (and
only text that appears in the evidence). For visual rows, describe what you see in
the screenshot and roughly where on the page it is.

Checkpoints:
{{
{rows_spec}
}}

Also provide:
- "overall_summary": 2-4 sentence plain-English verdict on this page's quality.
- "top_issues": array of the most important concrete problems (strings), worst first.
- "strengths": array of what is done well (strings).
- "content_score": integer 0-100 for overall content, copy and (if judged) visual quality.

Return EXACTLY this JSON shape:
{{
  "checkpoints": {{ "8": {{"status":"...","finding":"..."}}, ... }},
  "overall_summary": "...",
  "top_issues": ["..."],
  "strengths": ["..."],
  "content_score": 0
}}"""


def _normalise_checkpoints(result):
    cps = {}
    for k, v in (result.get("checkpoints") or {}).items():
        try:
            cps[int(k)] = v
        except (ValueError, TypeError):
            continue
    result["checkpoints"] = cps
    return result


# ======================================================================
# Groq (OpenAI-compatible) provider -- text only
# ======================================================================

def _groq_chat(api_key, model, messages, temperature=0.0, max_tokens=4000):
    payload = {"model": model, "messages": messages, "temperature": temperature,
               "max_tokens": max_tokens, "response_format": {"type": "json_object"}}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        r = requests.post(f"{GROQ_API_BASE}/chat/completions", headers=headers,
                          json=payload, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise AIError(f"Could not reach the AI service: {e}")
    if r.status_code == 401:
        raise AIError("The AI service rejected the configured key (401).")
    if r.status_code == 404:
        raise AIError(f"Model '{model}' is not available (404).")
    if r.status_code == 429:
        raise AIError("AI rate limit reached (429). Try again in a moment.")
    if not r.ok:
        detail = ""
        try:
            detail = r.json().get("error", {}).get("message", "")
        except Exception:
            detail = r.text[:200]
        raise AIError(f"AI service error {r.status_code}: {detail}")
    return r.json()["choices"][0]["message"]["content"]


def _judge_content_groq(scan, api_key, model):
    evidence = _content_evidence(scan)
    content = _groq_chat(api_key, model, [
        {"role": "system", "content": _system_prompt(has_vision=False)},
        {"role": "user", "content": _user_prompt(evidence, TEXT_JUDGE_ROWS)},
    ])
    result = _normalise_checkpoints(_extract_json(content))
    result["model"] = model
    result["provider"] = "groq"
    result["vision"] = False
    return result


# ======================================================================
# Claude (Anthropic SDK) provider -- text + vision
# ======================================================================

def _split_data_url(data_url):
    m = re.match(r"data:(image/[A-Za-z0-9.+-]+);base64,(.*)", data_url or "", re.S)
    if not m:
        return None, None
    return m.group(1), m.group(2)


CLAUDE_TILE_W = int(os.environ.get("QC_CLAUDE_TILE_W", "1280"))   # tile width px (readable)
CLAUDE_TILE_H = int(os.environ.get("QC_CLAUDE_TILE_H", "1500"))   # tile height px (<=1568 avoids re-downscale)
CLAUDE_MAX_TILES = int(os.environ.get("QC_CLAUDE_MAX_TILES", "8"))  # cap cost on very long pages


def _screenshot_image_blocks(scan):
    """Slice the full-page screenshot into top-to-bottom tiles for the vision pass.

    A tall full-page capture sent as ONE image is downscaled by the API to a
    ~1568px long edge, which for a 7000px+ page leaves it only a couple of
    hundred pixels wide — far too small to judge layout. Tiling into
    viewport-sized sections keeps each tile at full, readable width while
    staying within the API's per-image pixel limit, so Claude can actually see
    alignment, spacing, overlap and cut-off text. Returns a list of image blocks
    (possibly empty), plus how many tiles / whether the page was truncated.
    """
    media_type, b64 = _split_data_url(scan.get("screenshot", ""))
    if not b64:
        return [], 0, False
    try:
        from PIL import Image
        img = Image.open(BytesIO(base64.b64decode(b64)))
        if img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        if w > CLAUDE_TILE_W:  # scale down to a readable, token-sane width
            img = img.resize((CLAUDE_TILE_W, max(1, round(h * CLAUDE_TILE_W / float(w)))))
            w, h = img.size
        blocks, y = [], 0
        while y < h and len(blocks) < CLAUDE_MAX_TILES:
            tile = img.crop((0, y, w, min(h, y + CLAUDE_TILE_H)))
            buf = BytesIO()
            tile.save(buf, "JPEG", quality=72)
            blocks.append({"type": "image", "source": {"type": "base64",
                           "media_type": "image/jpeg",
                           "data": base64.b64encode(buf.getvalue()).decode()}})
            y += CLAUDE_TILE_H
        truncated = y < h
        return blocks, len(blocks), truncated
    except Exception:
        # No Pillow (or decode failed): send the original only if it's clearly
        # within pixel limits; otherwise skip vision rather than error.
        sw, sh = scan.get("shot_w") or 0, scan.get("shot_h") or 0
        if sw and sh and max(sw, sh) > 7500:
            return [], 0, False
        return [{"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}}], 1, False


def _claude_create(client, kwargs):
    """Create a message, opting into effort control where supported and falling
    back cleanly if this SDK (TypeError) or API version (400) doesn't accept it.

    `kwargs` carries a low `temperature` so verdicts are reproducible. If the API
    rejects the effort/temperature combination (effort or 'thinking' can forbid a
    custom temperature), we retry WITHOUT the effort knob and keep the low
    temperature -- for QC, a stable verdict matters more than the effort setting."""
    try:
        return client.messages.create(output_config={"effort": CLAUDE_EFFORT}, **kwargs)
    except TypeError:
        return client.messages.create(**kwargs)
    except anthropic.BadRequestError as e:
        msg = str(getattr(e, "message", e) or "").lower()
        if any(w in msg for w in ("output_config", "effort", "temperature", "thinking")):
            return client.messages.create(**kwargs)
        raise


def _claude_text(client, model, system, blocks, max_tokens=8000, temperature=0.0):
    kwargs = dict(model=model, max_tokens=max_tokens, system=system, temperature=temperature,
                  messages=[{"role": "user", "content": blocks}])
    try:
        resp = _claude_create(client, kwargs)
    except anthropic.AuthenticationError:
        raise AIError("Claude rejected the API key (401). Check the key in Settings.")
    except anthropic.NotFoundError:
        raise AIError(f"Claude model '{model}' is not available to this key (404).")
    except anthropic.RateLimitError:
        raise AIError("Claude rate limit reached (429). Try again in a moment.")
    except anthropic.BadRequestError as e:
        # e.g. an old API version rejecting output_config or an unknown model.
        raise AIError(f"Claude rejected the request (400): {getattr(e, 'message', str(e))}")
    except anthropic.APIStatusError as e:
        raise AIError(f"Claude API error {getattr(e, 'status_code', '')}: {getattr(e, 'message', str(e))}")
    except anthropic.APIConnectionError as e:
        raise AIError(f"Could not reach Claude: {e}")
    return "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", None) == "text")


def _judge_content_claude(scan, api_key, model, use_vision):
    if anthropic is None:
        raise AIError("The 'anthropic' package is not installed on the server (pip install anthropic).")
    evidence = _content_evidence(scan)
    blocks = []
    tiles, n_tiles, truncated = ([], 0, False)
    if use_vision:
        tiles, n_tiles, truncated = _screenshot_image_blocks(scan)
    has_vision = bool(tiles)
    if has_vision:
        note = (f"Below are {n_tiles} screenshot section(s) of the page, stacked "
                f"top-to-bottom (section 1 is the top of the page)."
                + (" The page is longer than shown; later sections are omitted." if truncated else ""))
        blocks.append({"type": "text", "text": note})
        blocks.extend(tiles)
    rows = dict(TEXT_JUDGE_ROWS)
    if has_vision:
        rows.update(VISION_JUDGE_ROWS)
    blocks.append({"type": "text", "text": _user_prompt(evidence, rows)})
    client = anthropic.Anthropic(api_key=api_key)
    text = _claude_text(client, model, _system_prompt(has_vision), blocks)
    result = _normalise_checkpoints(_extract_json(text))
    result["model"] = model
    result["provider"] = "anthropic"
    result["vision"] = has_vision
    result["vision_tiles"] = n_tiles
    return result


# ======================================================================
# Dispatchers
# ======================================================================

def judge_content(scan, *, claude_key=None, claude_model="claude-sonnet-5-5",
                  groq_key=None, groq_model="openai/gpt-oss-120b", use_vision=True):
    if claude_key:
        return _judge_content_claude(scan, claude_key, claude_model, use_vision)
    if groq_key:
        return _judge_content_groq(scan, groq_key, groq_model)
    raise AIError("No AI key configured.")


# ----------------------------------------------------------------------
# Image metadata assessment (both providers; no pixels, metadata only)
# ----------------------------------------------------------------------

_IMG_SYSTEM = (
    "You are a senior web QC and performance reviewer assessing images for use "
    "on a website, from their technical metadata (you cannot see the pixels). "
    "Apply web best practice: heroes/banners want >=1600px wide; content images "
    "720-1200px; file weight ideally <300KB and a warning sign over ~500KB; modern "
    "formats (WebP/AVIF) preferred over PNG/JPEG for photos; extreme aspect ratios "
    "or tiny dimensions risk stretching/blur. Respond ONLY with JSON."
)


def _img_user(images_meta, context):
    return f"""Assess these image(s) for website quality.
{('Context: ' + context) if context else ''}

IMAGES (JSON):
{json.dumps(images_meta, ensure_ascii=False)}

For EACH image (by its index, starting at 0), give:
- "status": "Pass" / "Fail" / "Warning"
- "finding": concrete note on resolution, file weight, format and aspect fitness.

Then provide an overall read.

Return EXACTLY this JSON:
{{
  "images": {{ "0": {{"status":"...","finding":"..."}}, ... }},
  "overall_summary": "...",
  "top_issues": ["..."],
  "strengths": ["..."],
  "design_score": 0
}}"""


def _normalise_images(result, model, provider):
    imgs = {}
    for k, v in (result.get("images") or {}).items():
        try:
            imgs[int(k)] = v
        except (ValueError, TypeError):
            continue
    result["images"] = imgs
    result["model"] = model
    result["provider"] = provider
    return result


def judge_images(images_meta, context="", *, claude_key=None, claude_model="claude-sonnet-5-5",
                 groq_key=None, groq_model="openai/gpt-oss-120b"):
    if not images_meta:
        raise AIError("No image details supplied.")
    if claude_key:
        if anthropic is None:
            raise AIError("The 'anthropic' package is not installed on the server (pip install anthropic).")
        client = anthropic.Anthropic(api_key=claude_key)
        text = _claude_text(client, claude_model, _IMG_SYSTEM,
                            [{"type": "text", "text": _img_user(images_meta, context)}],
                            max_tokens=4000)
        return _normalise_images(_extract_json(text), claude_model, "anthropic")
    if groq_key:
        content = _groq_chat(groq_key, groq_model, [
            {"role": "system", "content": _IMG_SYSTEM},
            {"role": "user", "content": _img_user(images_meta, context)},
        ], max_tokens=3000)
        return _normalise_images(_extract_json(content), groq_model, "groq")
    raise AIError("No AI key configured.")
