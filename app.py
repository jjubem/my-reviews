import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import ssl
import sqlite3
import threading
import time
import urllib.parse
from collections import OrderedDict
import requests
from flask import Flask, Response, jsonify, request, send_from_directory

app = Flask(__name__)
DATA_DIR = os.environ.get("DATA_DIR", ".")
DB_PATH = os.path.join(DATA_DIR, "reviews.db")
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
ADMIN_PIN = (os.environ.get("ADMIN_PIN") or "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))

HDR = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
}
WIKI_HDR = {
    "User-Agent": "PickleReviewBot/1.0 (https://pickle.ai)"
}
STEAM_CK = {
    "wants_mature_content": "1",
    "birthtime": "568022401",
    "Steam_Language": "koreana",
}


SCHEMA_COMMON_COLS = [
    ("steam_label", "TEXT DEFAULT ''"),
    ("steam_pct", "INTEGER"),
    ("steam_url", "TEXT DEFAULT ''"),
    ("cover_url", "TEXT DEFAULT ''"),
    ("tags", "TEXT DEFAULT ''"),
    ("release_date", "TEXT DEFAULT ''"),
]

SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '게임',
    rating REAL NOT NULL DEFAULT 4.0,
    metascore INTEGER,
    critic_source TEXT,
    critic_url TEXT,
    steam_label TEXT DEFAULT '',
    steam_pct INTEGER,
    steam_url TEXT DEFAULT '',
    comment TEXT DEFAULT '',
    created_at TEXT DEFAULT (date('now', 'localtime')),
    cover_url TEXT DEFAULT '',
    tags TEXT DEFAULT '',
    release_date TEXT DEFAULT ''
)
"""

SCHEMA_PG = """
CREATE TABLE IF NOT EXISTS reviews (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '게임',
    rating DOUBLE PRECISION NOT NULL DEFAULT 4.0,
    metascore INTEGER,
    critic_source TEXT,
    critic_url TEXT,
    steam_label TEXT DEFAULT '',
    steam_pct INTEGER,
    steam_url TEXT DEFAULT '',
    comment TEXT DEFAULT '',
    created_at TEXT DEFAULT to_char(now() AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD'),
    cover_url TEXT DEFAULT '',
    tags TEXT DEFAULT '',
    release_date TEXT DEFAULT ''
)
"""


SCHEMA_OW2 = """
CREATE TABLE IF NOT EXISTS ow2_state (
    id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL DEFAULT '{}',
    updated_at BIGINT NOT NULL DEFAULT 0
)
"""


class DB:
    """Thin sqlite/postgres wrapper: SQL uses '?' placeholders in both."""

    def __init__(self):
        self.pg = USE_PG
        if self.pg:
            import pg8000.dbapi as pgdb

            u = urllib.parse.urlparse(DATABASE_URL)
            qs = urllib.parse.parse_qs(u.query or "")
            sslmode = (qs.get("sslmode") or ["require"])[0]
            kwargs = dict(
                user=urllib.parse.unquote(u.username or ""),
                password=urllib.parse.unquote(u.password or ""),
                host=u.hostname,
                port=u.port or 5432,
                database=urllib.parse.unquote((u.path or "/postgres").lstrip("/")) or "postgres",
                timeout=15,
            )
            if sslmode != "disable":
                kwargs["ssl_context"] = ssl.create_default_context()
            self.conn = pgdb.connect(**kwargs)
        else:
            self.conn = sqlite3.connect(DB_PATH, timeout=15)
            self.conn.row_factory = sqlite3.Row

    def _sql(self, sql):
        return sql.replace("?", "%s") if self.pg else sql

    def query(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), params)
        cols = [d[0] for d in (cur.description or [])]
        return [dict(zip(cols, [v for v in row])) for row in cur.fetchall()]

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def run(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), params)
        return cur

    def commit(self):
        self.conn.commit()

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


_READY = {"done": False}


def ensure_schema(db):
    if _READY["done"]:
        return
    db.run(SCHEMA_PG if db.pg else SCHEMA_SQLITE)
    # 오버워치 통합판(ow2-archive) 폰·웹 동기화용 단일 레코드 테이블 (BIGINT는 SQLite에서도 허용)
    db.run(SCHEMA_OW2)
    if db.pg:
        for col, typ in SCHEMA_COMMON_COLS:
            db.run(f"ALTER TABLE reviews ADD COLUMN IF NOT EXISTS {col} {typ}")
    else:
        cols = [r["name"] for r in db.query("PRAGMA table_info(reviews)")]
        for col, typ in SCHEMA_COMMON_COLS:
            if col not in cols:
                db.run(f"ALTER TABLE reviews ADD COLUMN {col} {typ}")
    db.commit()
    _READY["done"] = True


def get_db():
    db = DB()
    ensure_schema(db)
    return db


def to_float(v, default=None):
    """문자열·None이 섞여 들어와도 500 대신 None(또는 기본값)을 돌려준다."""
    if v is None or (isinstance(v, str) and v.strip() in ("", "null", "None")):
        return default
    try:
        f = float(str(v).strip())
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def to_int(v, default=None):
    f = to_float(v, None)
    if f is None:
        return default
    return int(round(f))


def to_rating(v, default=4.0):
    f = to_float(v, None)
    if f is None:
        return default
    return min(5.0, max(0.0, f))


def to_date(v):
    """YYYY-MM-DD 형식만 통과시킨다(백업 복원용). 아니면 빈 문자열."""
    t = str(v or "").strip()[:10]
    return t if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t) else ""


def _given_pin():
    pin = request.headers.get("X-Admin-Pin")
    if pin:
        return pin.strip()
    body = request.get_json(silent=True)
    if isinstance(body, dict) and body.get("pin") is not None:
        return str(body.get("pin")).strip()
    return (request.args.get("pin") or "").strip()


def pin_ok():
    if not ADMIN_PIN:
        return False
    return hmac.compare_digest(_given_pin(), ADMIN_PIN)


def pin_required():
    if not ADMIN_PIN:
        return jsonify(ok=False, error="관리자 기능이 설정되지 않았어요.", error_code="pin_not_configured"), 503
    if pin_ok():
        return None
    msg = "PIN이 틀렸어요." if _given_pin() else "관리자 PIN이 필요해요."
    return jsonify(ok=False, error=msg, error_code="pin_required"), 401


@app.post("/api/auth")
def auth_check():
    if pin_ok():
        return jsonify(ok=True)
    return jsonify(ok=False, error="PIN이 틀렸어요.", error_code="pin_required"), 401


# ── CORS ────────────────────────────────────────────────────────────────
# 프런트를 GitHub Pages(https://jjubem.github.io/my-reviews/)에서도 열기 때문에
# 이 서버의 /api/* 를 다른 오리진에서 부를 수 있게 열어 준다.
# 쿠키·세션을 쓰지 않고 관리자 인증은 X-Admin-Pin 헤더뿐이라 '*' 허용으로 충분하다.
@app.after_request
def add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Admin-Pin"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    resp.headers["Access-Control-Expose-Headers"] = "Content-Disposition, Content-Length"
    resp.headers["Access-Control-Max-Age"] = "86400"
    resp.headers["Vary"] = "Origin"
    return resp


@app.route("/api/<path:_cors_path>", methods=["OPTIONS"])
def cors_preflight(_cors_path):
    # preflight(OPTIONS)는 본문 없이 204로 바로 끝낸다 (헤더는 after_request가 붙임)
    return ("", 204)


def get_small_cover_data(u):
    if not u:
        return ""
    if u.startswith("data:"):
        return u
    if not u.startswith(("https://www.metacritic.com/a/img/", "https://shared.akamai.steamstatic.com/", "https://upload.wikimedia.org/", "https://thumb.wikimedia.org/")):
        return ""
    cdir = os.path.join(DATA_DIR, "covers")
    os.makedirs(cdir, exist_ok=True)
    key = hashlib.sha256(u.encode()).hexdigest()[:24]
    fpath = os.path.join(cdir, key + "_xs.jpg")
    if os.path.exists(fpath) and os.path.getsize(fpath) < 10000:
        with open(fpath, "rb") as f:
            return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode("ascii")
    try:
        req_hdr = WIKI_HDR if "wikimedia.org" in u else HDR
        r = requests.get(u, headers=req_hdr, timeout=5)
        if r.status_code == 200 and r.content:
            from PIL import Image
            im = Image.open(io.BytesIO(r.content)).convert("RGB")
            im.thumbnail((110, 150))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=55)
            raw = buf.getvalue()
            with open(fpath, "wb") as f:
                f.write(raw)
            return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
    except Exception:
        pass
    return ""


def list_reviews(include_covers=False):
    db = get_db()
    items = db.query("SELECT * FROM reviews ORDER BY id DESC")
    db.close()
    if include_covers:
        budget = 45000
        for it in items:
            if budget <= 0:
                it["cover_data"] = ""
                continue
            cd = get_small_cover_data(it.get("cover_url") or "")
            if cd and len(cd) <= budget:
                it["cover_data"] = cd
                budget -= len(cd)
            else:
                it["cover_data"] = ""
    return items


@app.get("/api/load")
def load():
    return jsonify(items=list_reviews(include_covers=False), storage="postgres" if USE_PG else "sqlite")


@app.get("/api/search-critic")
def search_critic():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify(results=[])
    results = []
    has_ko = bool(re.search(r"[가-힣]", q))
    en_queries = [] if has_ko else [q]
    wiki_results = []

    # 1. Wikipedia (ko first, also resolves English titles for Hangul queries!)
    for lang in ("ko", "en"):
        try:
            wr = requests.get(
                f"https://{lang}.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "generator": "search",
                    "gsrsearch": q,
                    "gsrlimit": 4 if lang == "ko" else 2,
                    "prop": "pageimages|langlinks",
                    "piprop": "thumbnail",
                    "pithumbsize": 400,
                    "lllang": "en",
                    "format": "json",
                },
                headers=WIKI_HDR,
                timeout=4,
            )
            if wr.status_code == 200:
                pages = sorted(
                    ((wr.json().get("query") or {}).get("pages") or {}).values(),
                    key=lambda p: p.get("index", 99),
                )
                for pg in pages:
                    if lang == "ko":
                        for ll in pg.get("langlinks") or []:
                            en_t = re.sub(r"\s*\([^)]*\)$", "", ll.get("*") or "").strip()
                            if en_t and en_t not in en_queries:
                                en_queries.append(en_t)
                    thumb = (pg.get("thumbnail") or {}).get("source") or ""
                    if not thumb:
                        continue
                    wiki_results.append(
                        {
                            "title": pg.get("title") or "",
                            "kind": "위키백과",
                            "score": None,
                            "year": "",
                            "source": f"Wikipedia({lang})",
                            "url": f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote((pg.get('title') or '').replace(' ', '_'))}",
                            "cover_url": thumb,
                            "steam_label": "",
                            "steam_pct": None,
                            "steam_url": "",
                        }
                    )
        except Exception:
            pass

    # 2. Metacritic search using English queries (prevents Hangul symbol-album garbage)
    seen_mc = set()
    for mq in en_queries[:2]:
        try:
            url = f"https://backend.metacritic.com/finder/metacritic/search/{urllib.parse.quote(mq)}/web?offset=0&limit=4"
            r = requests.get(url, headers=HDR, timeout=5)
            if r.status_code == 200:
                items = (r.json().get("data") or {}).get("items") or []
                for x in items:
                    tp = x.get("type") or ""
                    if tp == "music-album":
                        continue
                    slug = x.get("slug") or ""
                    if slug in seen_mc:
                        continue
                    seen_mc.add(slug)
                    kind = "게임" if "game" in tp else "영화" if tp == "movie" else "시리즈" if "show" in tp or "tv" in tp else tp
                    path_seg = "game" if "game" in tp else "movie" if tp == "movie" else "tv"
                    score = (x.get("criticScoreSummary") or {}).get("score")
                    rel_full = (x.get("releaseDate") or "")[:10]
                    rel = rel_full[:4]
                    imgs = x.get("images") or []
                    bp = (imgs[0].get("bucketPath") or "") if imgs else ""
                    cover = f"https://www.metacritic.com/a/img/catalog{bp}" if bp else ""
                    results.append(
                        {
                            "title": x.get("title") or "",
                            "kind": kind,
                            "score": score,
                            "year": rel,
                            "release_date": rel_full,
                            "source": "Metacritic",
                            "url": f"https://www.metacritic.com/{path_seg}/{slug}/" if slug else "",
                            "cover_url": cover,
                            "steam_label": "",
                            "steam_pct": None,
                            "steam_url": "",
                        }
                    )
        except Exception:
            pass

    # 3. Steam search (top 2 matches + Korean review summary)
    try:
        sr = requests.get(
            f"https://store.steampowered.com/api/storesearch/?term={urllib.parse.quote(q)}&l=koreana&cc=KR",
            headers=HDR,
            timeout=5,
        )
        if sr.status_code == 200:
            s_items = (sr.json().get("items") or [])[:2]
            for it in s_items:
                appid = it.get("id")
                ms_raw = it.get("metascore")
                ms = int(ms_raw) if ms_raw and str(ms_raw).isdigit() else None
                s_label, s_pct, s_rdate = "", None, ""
                s_url = f"https://store.steampowered.com/app/{appid}/"
                try:
                    ap = requests.get(f"{s_url}?l=koreana", headers=HDR, cookies=STEAM_CK, timeout=4)
                    if ap.status_code == 200:
                        sums = re.findall(r"game_review_summary[^>]*>([^<]+)<", ap.text)
                        pcts = re.findall(r"(\d+)%가 긍정적", ap.text)
                        dm = re.search(r'<div class="date">\s*(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일\s*</div>', ap.text)
                        if sums:
                            s_label = sums[0].strip()
                        if pcts:
                            s_pct = int(pcts[0])
                        if dm:
                            s_rdate = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
                except Exception:
                    pass
                cover_url = it.get("tiny_image") or ""
                if appid:
                    hi_cover = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/library_600x900_2x.jpg"
                    try:
                        hr = requests.head(hi_cover, headers=HDR, timeout=3)
                        if hr.status_code == 200:
                            cover_url = hi_cover
                        else:
                            cover_url = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg"
                    except Exception:
                        pass
                results.append(
                    {
                        "title": it.get("name") or "",
                        "kind": "게임",
                        "score": ms,
                        "year": s_rdate[:4],
                        "release_date": s_rdate,
                        "source": "Steam",
                        "url": "",
                        "cover_url": cover_url,
                        "steam_label": s_label,
                        "steam_pct": s_pct,
                        "steam_url": s_url,
                    }
                )
    except Exception:
        pass

    # 4. Rotten Tomatoes search (movies & TV)
    rt_map = {}
    for mq in en_queries[:2]:
        if rt_map:
            break
        try:
            rr = requests.get(
                f"https://www.rottentomatoes.com/search?search={urllib.parse.quote(mq)}",
                headers=HDR,
                timeout=5,
            )
            if rr.status_code == 200:
                rows = re.findall(r"<search-page-media-row([^>]*)>(.*?)</search-page-media-row>", rr.text, re.S)
                for attrs, body in rows[:2]:
                    um = re.search(r'href="(https://www\.rottentomatoes\.com/(m|tv)/[^"]+)"', body)
                    tm = re.search(r'data-qa="info-name"[^>]*>(.*?)</a>', body, re.S)
                    if not um or not tm:
                        continue
                    rt_url = um.group(1)
                    rt_kind = "시리즈" if um.group(2) == "tv" else "영화"
                    rt_title = re.sub(r"\s+", " ", tm.group(1)).strip()
                    ym = re.search(r'releaseyear="(\d{4})"', attrs)
                    rt_year = ym.group(1) if ym else ""
                    tom_pct, pop_pct = None, None
                    try:
                        dp = requests.get(rt_url, headers=HDR, timeout=4)
                        if dp.status_code == 200:
                            cm = re.search(r'"criticsScore"\s*:\s*\{[^}]*"scorePercent"\s*:\s*"(\d+)%"', dp.text)
                            am = re.search(r'"audienceScore"\s*:\s*\{[^}]*"scorePercent"\s*:\s*"(\d+)%"', dp.text)
                            if cm:
                                tom_pct = int(cm.group(1))
                            if am:
                                pop_pct = int(am.group(1))
                    except Exception:
                        pass
                    if tom_pct is None and pop_pct is None:
                        continue
                    parts = []
                    if tom_pct is not None:
                        parts.append(f"🍅 {tom_pct}%")
                    if pop_pct is not None:
                        parts.append(f"🍿 {pop_pct}%")
                    rt_label = " · ".join(parts)
                    rt_map[rt_title.lower()] = (rt_label, tom_pct, rt_url)
                    results.append(
                        {
                            "title": rt_title,
                            "kind": rt_kind,
                            "score": None,
                            "year": rt_year,
                            "source": "Rotten Tomatoes",
                            "url": "",
                            "cover_url": "",
                            "steam_label": rt_label,
                            "steam_pct": tom_pct,
                            "steam_url": rt_url,
                        }
                    )
        except Exception:
            pass

    for r_item in results:
        if r_item.get("source") == "Metacritic" and r_item.get("kind") in ("영화", "시리즈"):
            hit = rt_map.get((r_item.get("title") or "").lower())
            if hit:
                r_item["steam_label"], r_item["steam_pct"], r_item["steam_url"] = hit

    results.extend(wiki_results[:4])
    return jsonify(results=results)


@app.get("/api/cover")
def cover_proxy():
    u = (request.args.get("u") or "").strip()
    if not u.startswith(("https://www.metacritic.com/a/img/", "https://shared.akamai.steamstatic.com/", "https://upload.wikimedia.org/", "https://thumb.wikimedia.org/")):
        return Response(status=404)
    cdir = os.path.join(DATA_DIR, "covers")
    os.makedirs(cdir, exist_ok=True)
    key = hashlib.sha256(u.encode()).hexdigest()[:24]
    fpath = os.path.join(cdir, key + "_hd2.jpg")
    if os.path.exists(fpath) and os.path.getsize(fpath) < 120000:
        with open(fpath, "rb") as f:
            return Response(f.read(), mimetype="image/jpeg")
    try:
        req_hdr = WIKI_HDR if "wikimedia.org" in u else HDR
        r = requests.get(u, headers=req_hdr, timeout=7)
        if r.status_code == 200 and r.content:
            raw = r.content
            if len(raw) > 115000:
                from PIL import Image
                im = Image.open(io.BytesIO(raw)).convert("RGB")
                im.thumbnail((500, 750))
                for q in (82, 70, 58, 45):
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=q)
                    raw = buf.getvalue()
                    if len(raw) <= 115000:
                        break
            with open(fpath, "wb") as f:
                f.write(raw)
            return Response(raw, mimetype="image/jpeg")
    except Exception:
        pass
    return Response(status=404)


# ── 공유카드 임시 PNG (메모리 캐시 · 5분 · 최대 30건) ─────────────────
# Android WebView(APK)는 data:/blob: <a download>와 <img> 길게 눌러 저장을 막는 경우가 많아
# 프런트가 만든 PNG를 잠깐 서버에 올려 두고, 첨부(attachment) 헤더가 붙은 URL로 내려받게 한다.
TEMP_PNG_TTL = 300          # 5분
TEMP_PNG_MAX = 30           # 최대 보관 건수
TEMP_PNG_MAX_B64 = 12 * 1024 * 1024  # base64 문자열 상한
TEMP_PNG_MAX_BYTES = 8 * 1024 * 1024  # 실제 PNG 바이트 상한
_TEMP_PNG = OrderedDict()   # token -> {bytes, expires, filename}
_TEMP_PNG_LOCK = threading.Lock()


def _temp_png_cleanup(now=None):
    now = time.time() if now is None else now
    for tok in [t for t, v in _TEMP_PNG.items() if v["expires"] <= now]:
        _TEMP_PNG.pop(tok, None)


def _temp_png_filename(name):
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", str(name or "")).strip(".-")
    if not base:
        base = "review-card.png"
    if not base.lower().endswith(".png"):
        base += ".png"
    return base[:80]


@app.post("/api/temp-png")
def temp_png_upload():
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify(ok=False, error="json_required"), 400
    raw = d.get("data") or d.get("blob") or d.get("image") or ""
    if not isinstance(raw, str) or not raw.strip():
        return jsonify(ok=False, error="image_required"), 400
    raw = raw.strip()
    if raw.startswith("data:"):
        m = re.match(r"^data:image/png;base64,(.*)$", raw, re.S | re.I)
        if not m:
            return jsonify(ok=False, error="png_data_url_required"), 400
        b64 = m.group(1)
    else:
        b64 = raw
    b64 = re.sub(r"\s+", "", b64)
    if len(b64) > TEMP_PNG_MAX_B64:
        return jsonify(ok=False, error="too_large"), 413
    try:
        png = base64.b64decode(b64, validate=True)
    except Exception:
        return jsonify(ok=False, error="bad_base64"), 400
    if len(png) > TEMP_PNG_MAX_BYTES:
        return jsonify(ok=False, error="too_large"), 413
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        return jsonify(ok=False, error="not_png"), 400
    token = secrets.token_urlsafe(16)
    filename = _temp_png_filename(d.get("filename") or d.get("name") or "review-card.png")
    now = time.time()
    with _TEMP_PNG_LOCK:
        _temp_png_cleanup(now)
        while len(_TEMP_PNG) >= TEMP_PNG_MAX:
            _TEMP_PNG.popitem(last=False)
        _TEMP_PNG[token] = {"bytes": png, "expires": now + TEMP_PNG_TTL, "filename": filename}
    return jsonify(
        ok=True,
        token=token,
        path="/api/temp-png/" + token + ".png",
        filename=filename,
        expires_in=TEMP_PNG_TTL,
    )


@app.get("/api/temp-png/<token>.png")
def temp_png_get(token):
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", token or ""):
        return jsonify(ok=False, error="not_found"), 404
    now = time.time()
    with _TEMP_PNG_LOCK:
        _temp_png_cleanup(now)
        entry = _TEMP_PNG.get(token)
    if not entry:
        return jsonify(ok=False, error="not_found_or_expired"), 404
    resp = Response(entry["bytes"], mimetype="image/png")
    resp.headers["Content-Disposition"] = 'attachment; filename="' + entry["filename"] + '"'
    resp.headers["Content-Length"] = str(len(entry["bytes"]))
    resp.headers["Cache-Control"] = "private, no-store, max-age=0"
    return resp


# ── 오버워치 통합판(ow2-archive) 동기화 ─────────────────────────────────
# 한 행(id = 1)에 통째로 JSON을 담는다. 읽기는 공개, 쓰기는 관리자 PIN 필요.
@app.get("/api/ow2/load")
def ow2_load():
    db = get_db()
    try:
        row = db.one("SELECT payload, updated_at FROM ow2_state WHERE id = 1")
    finally:
        db.close()
    if not row:
        return jsonify(ok=True, payload=None, updated_at=0)
    try:
        payload = json.loads(row.get("payload") or "null")
    except Exception:
        payload = None
    try:
        updated_at = int(row.get("updated_at") or 0)
    except Exception:
        updated_at = 0
    return jsonify(ok=True, payload=payload, updated_at=updated_at)


@app.post("/api/ow2/save")
def ow2_save():
    denied = pin_required()
    if denied:
        return denied
    d = request.get_json(silent=True) or {}
    payload = d.get("payload")
    if not isinstance(payload, dict):
        return jsonify(ok=False, error="payload_required"), 400
    try:
        client_ts = int(d.get("updated_at") or 0)
    except (TypeError, ValueError):
        client_ts = 0
    force = bool(d.get("force"))
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    db = get_db()
    try:
        row = db.one("SELECT payload, updated_at FROM ow2_state WHERE id = 1")
        try:
            server_ts = int((row or {}).get("updated_at") or 0)
        except Exception:
            server_ts = 0
        if row and not force and client_ts < server_ts:
            try:
                server_payload = json.loads(row.get("payload") or "null")
            except Exception:
                server_payload = None
            return (
                jsonify(
                    ok=False,
                    error="conflict",
                    server_updated_at=server_ts,
                    server_payload=server_payload,
                ),
                409,
            )
        db.run(
            """INSERT INTO ow2_state (id, payload, updated_at) VALUES (1, ?, ?)
               ON CONFLICT (id) DO UPDATE
               SET payload = EXCLUDED.payload, updated_at = EXCLUDED.updated_at""",
            (blob, client_ts),
        )
        db.commit()
    finally:
        db.close()
    return jsonify(ok=True, updated_at=client_ts)


@app.post("/api/reviews")
def add_review():
    denied = pin_required()
    if denied:
        return denied
    d = request.get_json(silent=True) or {}
    title = (d.get("title") or "").strip()
    if not title:
        return jsonify(ok=False, error="제목을 입력해 주세요."), 400
    category = (d.get("category") or "게임").strip()
    # 별점·점수는 어떤 값이 들어와도 500이 아니라 400/기본값으로 끝나게 한다.
    rating = to_rating(d.get("rating"), 4.0)
    metascore = to_int(d.get("metascore"), None)
    critic_source = (d.get("critic_source") or ("Metacritic" if metascore is not None else "")).strip()
    critic_url = (d.get("critic_url") or "").strip()
    steam_label = (d.get("steam_label") or "").strip()
    steam_pct = to_int(d.get("steam_pct"), None)
    steam_url = (d.get("steam_url") or "").strip()
    cover_url = (d.get("cover_url") or "").strip()
    raw_tags = d.get("tags") or ""
    tags = ", ".join(dict.fromkeys(t.strip().lstrip("#") for t in raw_tags.split(",") if t.strip()))
    release_date = (d.get("release_date") or "").strip()
    comment = (d.get("comment") or "").strip()
    # 백업 복원 때만 원래 작성일을 살려 넣는다(값이 없거나 형식이 틀리면 DB 기본값 = 오늘)
    created_at = to_date(d.get("created_at"))

    cols = ["title", "category", "rating", "metascore", "critic_source", "critic_url",
            "steam_label", "steam_pct", "steam_url", "cover_url", "tags", "release_date", "comment"]
    vals = [title, category, rating, metascore, critic_source, critic_url,
            steam_label, steam_pct, steam_url, cover_url, tags, release_date, comment]
    if created_at:
        cols_pos = cols + ["created_at"]
        vals_pos = vals + [created_at]
    else:
        cols_pos, vals_pos = cols, vals
    col_sql = ", ".join(cols_pos)
    ph_sql = ", ".join(["?"] * len(cols_pos))

    db = get_db()
    try:
        if db.pg:
            row = db.one(
                f"INSERT INTO reviews ({col_sql}) VALUES ({ph_sql}) RETURNING id",
                tuple(vals_pos),
            )
            new_id = row["id"] if row else None
        else:
            cur = db.run(
                f"INSERT INTO reviews ({col_sql}) VALUES ({ph_sql})",
                tuple(vals_pos),
            )
            new_id = cur.lastrowid
        db.commit()
    finally:
        db.close()
    return jsonify(ok=True, id=new_id, items=list_reviews(include_covers=False))


@app.put("/api/reviews/<int:rid>")
def update_review(rid):
    denied = pin_required()
    if denied:
        return denied
    d = request.get_json(silent=True) or {}
    db = get_db()
    try:
        row = db.one("SELECT * FROM reviews WHERE id = ?", (rid,))
        if not row:
            return jsonify(ok=False, error="not_found"), 404
        title = (d.get("title") or row["title"]).strip()
        category = (d.get("category") or row["category"]).strip()
        rating = to_rating(d.get("rating"), to_rating(row["rating"], 4.0))
        # 값이 이상하면(NaN·문자열) 기존 값을 지우지 않고 그대로 둔다
        if "metascore" in d:
            metascore = to_int(d.get("metascore"), None)
            if metascore is None:
                metascore = to_int(row["metascore"], None)
        else:
            metascore = to_int(row["metascore"], None)
        # 출처(Metascore/로튼/스팀 등)가 바뀌어도 같이 저장되게 한다 — 예전엔 빠져 있었다.
        critic_source = (d.get("critic_source") if "critic_source" in d else row.get("critic_source")) or ""
        if not str(critic_source).strip() and metascore is not None:
            critic_source = "Metacritic"
        critic_source = str(critic_source).strip()
        critic_url = d.get("critic_url", row["critic_url"])
        steam_label = d.get("steam_label", row["steam_label"])
        if "steam_pct" in d:
            steam_pct = to_int(d.get("steam_pct"), None)
            if steam_pct is None:
                steam_pct = to_int(row["steam_pct"], None)
        else:
            steam_pct = to_int(row["steam_pct"], None)
        steam_url = d.get("steam_url", row["steam_url"])
        cover_url = d.get("cover_url", row["cover_url"])
        if "tags" in d:
            raw_tags = d.get("tags") or ""
            tags = ", ".join(dict.fromkeys(t.strip().lstrip("#") for t in raw_tags.split(",") if t.strip()))
        else:
            tags = row.get("tags") or ""
        release_date = (d.get("release_date") if "release_date" in d else row.get("release_date")) or ""
        comment = d.get("comment", row["comment"])
        db.run(
            """UPDATE reviews
               SET title=?, category=?, rating=?, metascore=?, critic_source=?, critic_url=?,
                   steam_label=?, steam_pct=?, steam_url=?, cover_url=?, tags=?, release_date=?, comment=?
               WHERE id=?""",
            (title, category, rating, metascore, critic_source, critic_url, steam_label, steam_pct, steam_url, cover_url, tags, release_date.strip(), comment, rid),
        )
        db.commit()
    finally:
        db.close()
    return jsonify(ok=True, items=list_reviews(include_covers=False))


@app.delete("/api/reviews/<int:rid>")
def delete_review(rid):
    denied = pin_required()
    if denied:
        return denied
    db = get_db()
    try:
        db.run("DELETE FROM reviews WHERE id = ?", (rid,))
        db.commit()
    finally:
        db.close()
    return jsonify(ok=True, items=list_reviews(include_covers=False))


@app.get("/")
def serve_index():
    return send_from_directory(".", "index.html")

@app.get("/manifest.webmanifest")
def serve_manifest():
    return send_from_directory(".", "manifest.webmanifest")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
