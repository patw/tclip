#!/usr/bin/env python3
"""tclip — a tiny formatted-text clipping service."""

import html
import json
import os
import re
import secrets
import ipaddress
from datetime import datetime, timezone
from pathlib import Path

import bleach
from bleach.css_sanitizer import CSSSanitizer
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, abort, jsonify
from moofile import Collection

load_dotenv()

app = Flask(__name__)

# --- config -----------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
# CLIPS_DIR defaults to the checkout (today's behaviour) but can be pointed anywhere via
# the environment. State beside code is convenient on a single box and wrong once the code
# is a git working tree; hosting it under ~/.local/share/<svc> keeps the two apart.
CLIPS_DIR = Path(os.getenv("CLIPS_DIR", BASE_DIR / "clips"))
CLIPS_DIR.mkdir(parents=True, exist_ok=True)

_db = Collection(str(CLIPS_DIR / "clips.bson"), indexes=["slug", "unlisted"])


def _migrate_json_clips():
    """Import any legacy per-clip .json files into moofile (runs once, idempotent)."""
    for jf in CLIPS_DIR.glob("*.json"):
        try:
            meta = json.loads(jf.read_text())
            slug = meta.get("slug")
            if not slug:
                continue
            if _db.find_one({"slug": slug}) is None:
                meta.setdefault("unlisted", False)
                _db.insert(meta)
        except Exception:
            pass


_migrate_json_clips()

MAX_CLIP_SIZE = int(os.getenv("MAX_CLIP_SIZE", 8192))
BASE_URL = os.getenv("BASE_URL", "http://localhost:5000").rstrip("/")
CLIPS_PER_PAGE = int(os.getenv("CLIPS_PER_PAGE", 50))
ALLOWED_POST_CIDR = os.getenv("ALLOWED_POST_CIDR", "127.0.0.1/32")

# parse allowed CIDRs
_parsed_cidrs = []
for cidr in ALLOWED_POST_CIDR.split(","):
    cidr = cidr.strip()
    if cidr:
        _parsed_cidrs.append(ipaddress.ip_network(cidr))

# HTML sanitizer: keep common formatting, strip everything scary
ALLOWED_TAGS = [
    "b", "i", "u", "s", "em", "strong", "sub", "sup", "mark",
    "p", "br", "hr", "pre", "code",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "dl", "dt", "dd",
    "a", "img", "blockquote",
    "table", "thead", "tbody", "tr", "th", "td", "caption",
    "span", "div",
    "font",  # some paste sources use <font>
]
ALLOWED_ATTRS = {
    "a": ["href", "title", "rel"],
    "code": ["class"],  # allow language markers (e.g. class="language-python") for future syntax highlighting
    "img": ["src", "alt", "width", "height"],
    "td": ["colspan", "rowspan"],
    "th": ["colspan", "rowspan"],
    "span": ["style"],
}
# strip all style except these CSS properties
ALLOWED_STYLES = ["color", "background-color", "text-align", "font-weight", "font-style", "text-decoration"]

def _sanitize(html_str: str) -> str:
    # Remove <style> and <script> blocks entirely before bleach runs — bleach's
    # strip=True removes the tags but keeps their text content, which turns
    # pasted CSS rules (from Notion, Google Docs, etc.) into visible text.
    html_str = re.sub(r'<style[^>]*>.*?</style>', '', html_str, flags=re.DOTALL | re.IGNORECASE)
    html_str = re.sub(r'<script[^>]*>.*?</script>', '', html_str, flags=re.DOTALL | re.IGNORECASE)
    css_sanitizer = CSSSanitizer(allowed_css_properties=ALLOWED_STYLES)
    return bleach.clean(
        html_str,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        css_sanitizer=css_sanitizer,
        strip=True,
    )


# --- heading anchors + table of contents ----------------------------------
# Long-form clips (research reports, audits) benefit from jump links and a TOC.
_HEADING_RE = re.compile(r'<h([1-6])([^>]*)>(.*?)</h\1>', re.IGNORECASE | re.DOTALL)


def _slugify(text: str) -> str:
    """Turn heading text into a URL-safe kebab-case fragment id."""
    s = re.sub(r'<[^>]+>', '', text)   # drop any inline tags
    s = html.unescape(s)
    s = s.lower()
    s = re.sub(r'[^a-z0-9]+', '-', s).strip('-')
    return s


def _build_heading_index(body: str):
    """Add stable id attributes to headings and build a table of contents.

    Returns (modified_body, toc_items) where toc_items is a list of
    {"level": int, "id": str, "text": str}, in document order.
    """
    used: dict[str, int] = {}
    toc: list[dict] = []

    def _repl(m):
        level = int(m.group(1))
        attrs = re.sub(r'\bid\s*=\s*["\'][^"\']*["\']', '', m.group(2))
        inner = m.group(3)
        base = _slugify(inner) or "section"
        count = used.get(base, 0) + 1
        used[base] = count
        uid = base if count == 1 else f"{base}-{count}"
        plain = re.sub(r'<[^>]+>', '', inner).strip()
        toc.append({"level": level, "id": uid, "text": plain})
        return f'<h{level} id="{uid}"{attrs}>{inner}</h{level}>'

    modified = _HEADING_RE.sub(_repl, body)
    return modified, toc


# --- IP check ----------------------------------------------------------
def _client_ip() -> str:
    """Get the real client IP, respecting X-Forwarded-For from nginx."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()
    return request.remote_addr or "127.0.0.1"


def _ip_allowed(ip_str: str) -> bool:
    if not _parsed_cidrs:
        return True  # no CIDRs configured → allow all
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in _parsed_cidrs)


# --- slug helpers ------------------------------------------------------
def _generate_slug() -> str:
    while True:
        slug = secrets.token_hex(3)[:5]  # 5 hex chars
        if _db.find_one({"slug": slug}) is None:
            return slug


# --- clip I/O ----------------------------------------------------------
def _save_clip(slug: str, title: str, user: str, body_html: str, unlisted: bool = False):
    _db.insert({
        "slug": slug,
        "title": title,
        "user": user,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "unlisted": unlisted,
    })
    (CLIPS_DIR / f"{slug}.html").write_text(body_html)


def _load_meta(slug: str) -> dict | None:
    return _db.find_one({"slug": slug})


def _load_body(slug: str) -> str:
    path = CLIPS_DIR / f"{slug}.html"
    if not path.exists():
        return ""
    return path.read_text()


def _recent_clips(limit: int = 50, skip: int = 0) -> list[dict]:
    """Return most recent public clips, newest first."""
    return (
        _db.find({"unlisted": False})
        .sort("created_at", descending=True)
        .skip(skip)
        .limit(limit)
        .to_list()
    )


def _public_clip_count() -> int:
    return _db.count({"unlisted": False})


# --- routes ------------------------------------------------------------
@app.route("/")
def index():
    per_page = CLIPS_PER_PAGE
    total = _public_clip_count()
    pages = max(1, (total + per_page - 1) // per_page)

    page = request.args.get("page", 1, type=int)
    if page < 1:
        page = 1
    elif page > pages:
        page = pages

    skip = (page - 1) * per_page
    clips = _recent_clips(limit=per_page, skip=skip)
    can_delete = _ip_allowed(_client_ip())
    return render_template(
        "index.html",
        clips=clips,
        base_url=BASE_URL,
        can_delete=can_delete,
        page=page,
        pages=pages,
        total=total,
    )


@app.route("/clip", methods=["GET", "POST"])
def clip():
    if request.method == "GET":
        return render_template("clip_form.html", base_url=BASE_URL)

    # POST — check IP restriction
    ip = _client_ip()
    if not _ip_allowed(ip):
        abort(403, description=f"Posting not allowed from {ip}")

    # Accept JSON or form data
    if request.is_json:
        data = request.get_json(force=True)
        title = (data.get("title") or "").strip()
        user = (data.get("user") or "anon").strip()
        body = data.get("body") or ""
        unlisted = bool(data.get("unlisted", False))
    else:
        title = (request.form.get("title") or "").strip()
        user = (request.form.get("user") or "anon").strip()
        body = request.form.get("body") or ""
        unlisted = bool(request.form.get("unlisted"))

    if not body.strip():
        # Re-show the form with a hint
        return render_template("clip_form.html", base_url=BASE_URL, error="Body is required."), 400

    # Size check (on raw body before sanitization)
    if len(body.encode("utf-8")) > MAX_CLIP_SIZE:
        return render_template(
            "clip_form.html", base_url=BASE_URL,
            error=f"Clip too large ({len(body.encode('utf-8'))} bytes). Max is {MAX_CLIP_SIZE}."
        ), 413

    safe_body = _sanitize(body)
    slug = _generate_slug()

    _save_clip(slug, title, user, safe_body, unlisted=unlisted)

    clip_url = f"{BASE_URL}/{slug}"

    # If JSON request, return JSON response
    if request.is_json:
        return jsonify({"ok": True, "slug": slug, "url": clip_url}), 201

    return redirect(clip_url)


@app.route("/<slug>")
def view_clip(slug: str):
    # basic slug validation
    if len(slug) > 20 or not all(c in "0123456789abcdef" for c in slug):
        abort(404)

    meta = _load_meta(slug)
    if meta is None:
        abort(404)

    body = _load_body(slug)
    body, toc = _build_heading_index(body)
    toc_min = min((i["level"] for i in toc), default=1)
    can_delete = _ip_allowed(_client_ip())
    return render_template(
        "view_clip.html",
        meta=meta, body=body, toc=toc, toc_min=toc_min,
        base_url=BASE_URL, can_delete=can_delete,
    )


@app.route("/print/<slug>")
def print_clip(slug: str):
    """Print/PDF-friendly view of a clip (no nav/delete, print stylesheet)."""
    if len(slug) > 20 or not all(c in "0123456789abcdef" for c in slug):
        abort(404)

    meta = _load_meta(slug)
    if meta is None:
        abort(404)

    body = _load_body(slug)
    body, _toc = _build_heading_index(body)
    return render_template("print_view.html", meta=meta, body=body, base_url=BASE_URL)


@app.route("/<slug>/delete", methods=["POST"])
def delete_clip(slug: str):
    if len(slug) > 20 or not all(c in "0123456789abcdef" for c in slug):
        abort(404)

    ip = _client_ip()
    if not _ip_allowed(ip):
        abort(403, description=f"Deletion not allowed from {ip}")

    if _db.find_one({"slug": slug}) is None:
        abort(404)

    _db.delete_one({"slug": slug})
    (CLIPS_DIR / f"{slug}.html").unlink(missing_ok=True)

    return redirect(url_for("index"))


@app.errorhandler(404)
def _not_found(e):
    total = _public_clip_count()
    pages = max(1, (total + CLIPS_PER_PAGE - 1) // CLIPS_PER_PAGE)
    return render_template(
        "index.html",
        clips=_recent_clips(limit=CLIPS_PER_PAGE),
        base_url=BASE_URL,
        error="Clip not found.",
        can_delete=_ip_allowed(_client_ip()),
        page=1,
        pages=pages,
        total=total,
    ), 404


# --- run ---------------------------------------------------------------
if __name__ == "__main__":
    debug = os.getenv("DEBUG", "false").lower() == "true"
    # HOST/PORT come from the environment so this file survives a host move unchanged;
    # 0.0.0.0:5000 stays the default, i.e. today's deployment behaviour.
    app.run(
        debug=debug,
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "5000")),
    )
