#!/usr/bin/env python3
"""
Justwords QC tool -- Flask backend.

Endpoints
  GET  /                -> the dashboard (static frontend)
  GET  /api/health      -> liveness probe
  POST /api/scan        -> { url } -> full 77-point QC + AI verdict
  POST /api/scan-image  -> { images[], context } -> AI assessment of image metrics

The AI key and model are configured on the server (env vars, with a built-in
default) so the tool works out of the box with no setup in the UI.
"""

import os

from flask import Flask, jsonify, request, send_from_directory

import qc_core
import ai_engine

app = Flask(__name__, static_folder="static", static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB

# ---- AI configuration (server-side; no key is ever committed) ----
# Two providers:
#   * Claude (Anthropic) -- preferred; multimodal (judges the screenshot too).
#     Key comes from the UI Settings per request, or ANTHROPIC_API_KEY / a local
#     gitignored "claude_key.txt" on the server.
#   * Groq -- zero-cost text-only fallback (GROQ_API_KEY / "groq_key.txt").
def _load_key(env_names, filename):
    for name in env_names:
        env = os.environ.get(name, "").strip()
        if env:
            return env
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""

GROQ_KEY = _load_key(["GROQ_API_KEY"], "groq_key.txt")
GROQ_MODEL = os.environ.get("QC_MODEL", "openai/gpt-oss-120b")

CLAUDE_KEY = _load_key(["ANTHROPIC_API_KEY", "CLAUDE_API_KEY"], "claude_key.txt")
CLAUDE_MODEL = os.environ.get("QC_CLAUDE_MODEL", "claude-sonnet-5-5")
# Models the UI is allowed to request (prevents an arbitrary string being sent on).
CLAUDE_MODELS = {"claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"}

BUCKET = {
    "Pass": "pass", "Fail": "fail", "Warning": "warn",
    "Info": "info", "Manual": "manual", "N/A": "na",
}

# Checkpoints where the deterministic scanner's verdict wins and the AI is only
# advisory (it misjudges these from a text excerpt): content duplication/completeness.
AI_ADVISORY_ONLY = {10}

# Visual checkpoints Claude's vision pass fills in. It may only turn a "Manual"
# row into a real verdict — it must never overturn a deterministic scanner
# verdict that is already backed by located evidence (e.g. overflow pins).
VISION_FILL_ONLY = set(ai_engine.VISION_JUDGE_ROWS)


def merge_ai_into_rows(scan, ai):
    meta = {m["sr"]: m for m in qc_core.checklist_meta()}
    ai_cps = (ai or {}).get("checkpoints", {}) if ai else {}
    evidence = scan.get("evidence", {}) or {}
    rows_out = []
    for sr in sorted(meta):
        base = scan["rows"].get(sr, {})
        status = base.get("status", "Manual")
        actual = base.get("actual", "")
        remarks = base.get("remarks", "")
        ai_entry = ai_cps.get(sr)
        ai_status = None
        ai_finding = None
        if ai_entry and isinstance(ai_entry, dict):
            ai_status = (ai_entry.get("status") or "").strip().title() or None
            ai_finding = ai_entry.get("finding")
            # For structurally-measured checks (duplication/completeness) the
            # deterministic scanner is authoritative — the AI neither overrides
            # nor annotates, since it tends to misread a text excerpt here.
            if sr in AI_ADVISORY_ONLY:
                ai_finding = None
                ai_entry = None
            elif ai_status in ("Pass", "Fail", "Warning"):
                # Vision rows only fill in a check the scanner left Manual; they
                # never overturn a deterministic verdict already made.
                if sr in VISION_FILL_ONLY and status != "Manual":
                    pass  # keep scanner's verdict; AI finding stays as an advisory note
                else:
                    status = ai_status
        rows_out.append({
            "sr": sr,
            "module": meta[sr]["module"],
            "checkpoint": meta[sr]["checkpoint"],
            "mode": meta[sr]["mode"],
            "status": status,
            "bucket": BUCKET.get(status, "manual"),
            "actual": actual,
            "remarks": remarks,
            "ai": bool(ai_entry),
            "ai_status": ai_status,
            "ai_finding": ai_finding,
            "evidence": evidence.get(sr) or None,
        })
    return rows_out


def summarise(rows):
    counts = {"pass": 0, "fail": 0, "warn": 0, "info": 0, "manual": 0, "na": 0}
    for r in rows:
        counts[r["bucket"]] = counts.get(r["bucket"], 0) + 1
    # Health = automated pass rate over the checks that produced a verdict
    # (Pass/Fail/Warning). Manual / Info / N/A rows are excluded — they aren't
    # judgements, so counting them would distort the score.
    scored = counts["pass"] + counts["fail"] + counts["warn"]
    # Warnings count as a half-pass; fails as zero.
    earned = counts["pass"] + 0.5 * counts["warn"]
    health = round(100 * earned / scored) if scored else None
    return {"counts": counts, "health": health, "scored": scored}


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True})


@app.post("/api/scan")
def api_scan():
    data = request.get_json(force=True, silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Enter a URL to QC."}), 400
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    scan = qc_core.scan_url(url)
    if scan.get("error"):
        return jsonify({"error": f"Could not fetch the page: {scan['error']}", "url": url}), 502

    # A Claude key supplied from the UI Settings takes precedence over the server's.
    claude_key = (data.get("claude_key") or "").strip() or CLAUDE_KEY
    req_model = (data.get("claude_model") or "").strip()
    claude_model = req_model if req_model in CLAUDE_MODELS else CLAUDE_MODEL
    use_vision = data.get("vision", True) is not False

    ai, ai_error = None, None
    if not claude_key and not GROQ_KEY:
        ai_error = ("No AI configured. Add your Claude API key in Settings, or set "
                    "ANTHROPIC_API_KEY / GROQ_API_KEY on the server.")
    else:
        try:
            ai = ai_engine.judge_content(
                scan,
                claude_key=claude_key, claude_model=claude_model,
                groq_key=GROQ_KEY, groq_model=GROQ_MODEL,
                use_vision=use_vision,
            )
        except ai_engine.AIError as e:
            ai_error = str(e)

    rows = merge_ai_into_rows(scan, ai)
    return jsonify({
        "type": "url",
        "url": scan.get("url"),
        "final_url": scan.get("final_url"),
        "status_code": scan.get("status_code"),
        "load_ms": scan.get("load_ms"),
        "page_kb": scan.get("page_kb"),
        "wordpress": scan.get("wordpress"),
        "render_mode": scan.get("render_mode", False),
        "render_error": scan.get("render_error"),
        "screenshot": scan.get("screenshot", ""),
        "shot_w": scan.get("shot_w", 0),
        "shot_h": scan.get("shot_h", 0),
        "shot_clipped": scan.get("shot_clipped", False),
        "rows": rows,
        "summary": summarise(rows),
        "ai": ai,
        "ai_error": ai_error,
        "raw": {
            "title": scan["raw"].get("title"),
            "meta_description": scan["raw"].get("meta_description"),
            "emails": scan["raw"].get("emails"),
            "phones": scan["raw"].get("phones"),
            "broken_links": scan["raw"].get("broken_links"),
            "headings": scan["raw"].get("headings", [])[:40],
        },
    })


@app.post("/api/scan-image")
def api_scan_image():
    data = request.get_json(force=True, silent=True) or {}
    images = data.get("images") or []
    context = (data.get("context") or "").strip()
    if not images:
        return jsonify({"error": "Add at least one image."}), 400
    claude_key = (data.get("claude_key") or "").strip() or CLAUDE_KEY
    req_model = (data.get("claude_model") or "").strip()
    claude_model = req_model if req_model in CLAUDE_MODELS else CLAUDE_MODEL
    if not claude_key and not GROQ_KEY:
        return jsonify({"error": "No AI configured. Add your Claude API key in Settings."}), 400
    try:
        result = ai_engine.judge_images(
            images, context,
            claude_key=claude_key, claude_model=claude_model,
            groq_key=GROQ_KEY, groq_model=GROQ_MODEL,
        )
    except ai_engine.AIError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"type": "image", "ai": result, "image_count": len(images)})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=bool(os.environ.get("QC_DEBUG")))
