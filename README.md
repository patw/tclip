# tclip

A tiny self-hosted text clipping service. Paste formatted text, get a short URL back. No database required — clip bodies are stored as plain files; metadata lives in an embedded [moofile](https://github.com/patw/moofile) document store.

## Features

- Paste rich/formatted text from any source (Google Docs, Notion, web pages, etc.)
- Public clips appear in the index; **unlisted** clips are accessible by URL but hidden from the list
- IP-restricted posting — safe to expose publicly while keeping writes private
- Accepts both HTML form submission and JSON API requests
- HTML sanitized via `bleach` — no XSS, safe to render

## Requirements

- Python 3.10+
- pip dependencies (see `requirements.txt`)

## Installation

```bash
git clone <repo>
cd tclip
pip install -r requirements.txt
```

## Running

```bash
python app.py   # starts on :5000
# or use tclip.sh which handles venv setup automatically
```

tclip runs Flask's built-in single-threaded server. It's intentionally low-traffic — no production WSGI server needed.

## Configuration

All settings are read from environment variables or a `.env` file in the project root.

| Variable | Default | Description |
|---|---|---|
| `BASE_URL` | `http://localhost:5000` | Public base URL, used in redirects and API responses |
| `MAX_CLIP_SIZE` | `8192` | Maximum raw body size in bytes (before sanitization) |
| `CLIPS_PER_PAGE` | `50` | Number of clips shown on the index page |
| `ALLOWED_POST_CIDR` | `127.0.0.1/32` | Comma-separated CIDRs allowed to create/delete clips. Leave unset to allow all. |
| `DEBUG` | `false` | Enable Flask debug mode |

Example `.env`:

```ini
BASE_URL=https://clip.example.com
ALLOWED_POST_CIDR=10.0.0.0/8,192.168.1.50/32
```

## API

### `GET /`

Returns the index page listing recent public clips.

### `GET /clip`

Returns the new-clip HTML form.

### `POST /clip`

Create a clip. Accepts JSON or `application/x-www-form-urlencoded` / multipart form data.

**JSON request:**

```bash
curl -s https://clip.example.com/clip \
  -H 'Content-Type: application/json' \
  -d '{"title": "My note", "user": "pat", "body": "<p>Hello <b>world</b></p>", "unlisted": false}'
```

**JSON response (`201`):**

```json
{ "ok": true, "slug": "a3f9c", "url": "https://clip.example.com/a3f9c" }
```

**Fields:**

| Field | Type | Required | Description |
|---|---|---|---|
| `title` | string | no | Display title (shown in index and page heading) |
| `user` | string | no | Author label, defaults to `anon` |
| `body` | string | yes | HTML body content (will be sanitized) |
| `unlisted` | boolean | no | If `true`, clip is hidden from the index (default `false`) |

### `GET /<slug>`

View a clip. Slugs are 5 lowercase hex characters (e.g. `a3f9c`).

### `POST /<slug>/delete`

Delete a clip. IP-restricted to the same CIDRs as posting.

## Storage layout

```
clips/
  clips.bson       ← moofile document store (metadata for all clips)
  clips.bson.meta  ← moofile index config
  <slug>.html      ← sanitized HTML body for each clip
```

Clip bodies are stored as individual `.html` files. Metadata (title, user, created_at, unlisted flag) is stored in the embedded moofile collection.

## Proxy / reverse proxy

The app reads `X-Forwarded-For` and `X-Real-IP` headers for IP allowlist checks. Example nginx config:

```nginx
location / {
    proxy_pass http://127.0.0.1:5000;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

## License

MIT — see [LICENSE](LICENSE).
