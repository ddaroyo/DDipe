#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DDipe WebApp Server
Modeled on NewPipe v0.29.3 (NewPipeExtractor v0.26.2)
Universal YouTube/Media Web App for iPad 1st Gen (iOS 5.1.1), modern iOS/iPadOS, and Android.
Zero external Python dependencies (100% Python 3 standard library).
"""

import base64
import collections
import concurrent.futures
import hashlib
import html
import http.client
import json
import os
import random
import re
import sqlite3
import ssl
import string
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8088"))
LAN_HOST = os.environ.get("LAN_HOST", "192.168.0.23")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "ddipe.db")

os.makedirs(DATA_DIR, exist_ok=True)

# ---------------------------------------------------------------------------
# Constants from NewPipe v0.29.3 / NewPipeExtractor v0.26.2
# ---------------------------------------------------------------------------
WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0"
VISIONOS_UA = "com.google.visionos.youtube/1.04(RealityDevice17,1; U; CPU visionOS 26_6_0 like Mac OS X; KR)"
ANDROID_UA = "com.google.android.youtube/20.10.38 (Linux; U; Android 14) gzip"
DEFAULT_WEB_CLIENT_VERSION = "2.20260805.01.00"

SSL_CTX = ssl.create_default_context()

# ---------------------------------------------------------------------------
# Thread-safe Caches
# ---------------------------------------------------------------------------
class LRUCache:
    def __init__(self, maxsize=256, ttl=3600):
        self.maxsize = maxsize
        self.ttl = ttl
        self.data = collections.OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            item = self.data.get(key)
            if not item:
                return None
            val, exp = item
            if exp < time.time():
                del self.data[key]
                return None
            self.data.move_to_end(key)
            return val

    def set(self, key, val, ttl=None):
        exp = time.time() + (ttl if ttl is not None else self.ttl)
        with self.lock:
            if key in self.data:
                self.data.move_to_end(key)
            self.data[key] = (val, exp)
            while len(self.data) > self.maxsize:
                self.data.popitem(last=False)

    def clear(self):
        with self.lock:
            self.data.clear()


VISITOR_CACHE = LRUCache(maxsize=16, ttl=1800)
KIOSK_CACHE = LRUCache(maxsize=32, ttl=300)
SEARCH_CACHE = LRUCache(maxsize=128, ttl=180)
VIDEO_CACHE = LRUCache(maxsize=128, ttl=1800)
STREAM_TOKENS = LRUCache(maxsize=4096, ttl=10800)  # Maps short token -> {url, ua, mime, title}
HLS_MASTER_CACHE = LRUCache(maxsize=128, ttl=1800)
THUMB_CACHE = LRUCache(maxsize=300, ttl=86400)


def rand_str(n):
    chars = string.ascii_letters + string.digits + "-_"
    return "".join(random.choice(chars) for _ in range(n))


def register_proxy_url(url, ua=VISIONOS_UA, mime="application/octet-stream", title="ddipe"):
    tok = hashlib.sha1((url + "|" + ua).encode("utf-8")).hexdigest()[:24]
    STREAM_TOKENS.set(tok, {"url": url, "ua": ua, "mime": mime, "title": title})
    return tok


# ---------------------------------------------------------------------------
# SQLite Local Database (Modeled on NewPipe AppDatabase: Subscriptions, Bookmarks, History)
# ---------------------------------------------------------------------------
DB_LOCK = threading.Lock()


def init_db():
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                channel_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                avatar TEXT DEFAULT '',
                subscriber_text TEXT DEFAULT '',
                url TEXT DEFAULT '',
                created_at INTEGER DEFAULT 0
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS bookmarks (
                video_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                uploader TEXT DEFAULT '',
                channel_id TEXT DEFAULT '',
                duration INTEGER DEFAULT 0,
                duration_text TEXT DEFAULT '',
                views_text TEXT DEFAULT '',
                created_at INTEGER DEFAULT 0
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS watch_history (
                video_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                uploader TEXT DEFAULT '',
                channel_id TEXT DEFAULT '',
                duration INTEGER DEFAULT 0,
                duration_text TEXT DEFAULT '',
                views_text TEXT DEFAULT '',
                progress_sec INTEGER DEFAULT 0,
                watched_at INTEGER DEFAULT 0
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS search_history (
                query TEXT PRIMARY KEY,
                searched_at INTEGER DEFAULT 0
            )
        """)
        conn.commit()
        conn.close()


init_db()


def db_query(sql, params=(), fetch=True):
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()] if fetch else None
        if not fetch:
            conn.commit()
        conn.close()
        return rows


# ---------------------------------------------------------------------------
# HTTP & InnerTube Helpers (NewPipeExtractor v0.26.2 Compatible)
# ---------------------------------------------------------------------------
def http_json(url, payload=None, headers=None, timeout=10):
    hdrs = {"User-Agent": WEB_UA, "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7"}
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        if raw.startswith(")]}'"):
            raw = raw[4:]
        return json.loads(raw)


def get_web_headers(hl="ko", gl="KR"):
    return {
        "User-Agent": WEB_UA,
        "Origin": "https://www.youtube.com",
        "Referer": "https://www.youtube.com",
        "X-YouTube-Client-Name": "1",
        "X-YouTube-Client-Version": DEFAULT_WEB_CLIENT_VERSION,
        "Cookie": "SOCS=CAE=",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
    }


def make_web_context(hl="ko", gl="KR"):
    return {
        "client": {
            "hl": hl,
            "gl": gl,
            "clientName": "WEB",
            "clientVersion": DEFAULT_WEB_CLIENT_VERSION,
            "originalUrl": "https://www.youtube.com",
            "platform": "DESKTOP",
            "utcOffsetMinutes": 540,
        },
        "request": {"internalExperimentFlags": [], "useSsl": True},
        "user": {"lockedSafetyMode": False},
    }


def get_visitor_data(client_key, client_obj, ua):
    cached = VISITOR_CACHE.get(client_key)
    if cached:
        return cached
    try:
        data = http_json(
            "https://www.youtube.com/youtubei/v1/visitor_id?prettyPrint=false",
            payload={"context": {"client": client_obj}},
            headers={"User-Agent": ua, "X-Goog-Api-Format-Version": "2"},
            timeout=6,
        )
        v = data.get("responseContext", {}).get("visitorData")
        if v:
            VISITOR_CACHE.set(client_key, v)
            return v
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Parsing Utilities (YoutubeParsingHelper + LockupViewModel + VideoRenderer)
# ---------------------------------------------------------------------------
def get_text(obj):
    if not obj:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        if "simpleText" in obj:
            return str(obj["simpleText"])
        if "content" in obj and isinstance(obj["content"], str):
            return obj["content"]
        if "runs" in obj and isinstance(obj["runs"], list):
            return "".join(str(r.get("text", "")) for r in obj["runs"] if isinstance(r, dict))
    return ""


def parse_duration_sec(text):
    if not text:
        return 0
    t = text.strip()
    if not re.search(r"\d", t):
        return 0
    parts = re.split(r"[:.]", t)
    sec = 0
    for p in parts:
        digits = re.sub(r"\D+", "", p)
        val = int(digits) if digits else 0
        sec = sec * 60 + val
    return sec


def format_duration(sec):
    try:
        sec = int(sec)
    except Exception:
        return ""
    if sec <= 0:
        return ""
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    if h > 0:
        return "%d:%02d:%02d" % (h, m, s)
    return "%d:%02d" % (m, s)


def format_korean_count(n):
    try:
        n = int(n)
    except Exception:
        return ""
    if n <= 0:
        return ""
    if n >= 100000000:
        return "%.1f억회" % (n / 100000000.0)
    if n >= 10000:
        return "%.1f만회" % (n / 10000.0)
    if n >= 1000:
        return "%s회" % format(n, ",")
    return "%d회" % n


def extract_Youtube(text):
    if not text:
        return None
    s = text.strip()
    if re.match(r"^[A-Za-z0-9_-]{11}$", s):
        return None  # treat raw 11-char words as search unless URL, unless prefixed
    patterns = [
        r"(?:youtube\.com/watch\?.*?v=|youtu\.be/|youtube\.com/shorts/|youtube\.com/live/|youtube\.com/embed/)([A-Za-z0-9_-]{11})",
    ]
    for pat in patterns:
        m = re.search(pat, s)
        if m:
            return m.group(1)
    return None


def parse_video_renderer(vr):
    vid = vr.get("videoId")
    if not vid or len(vid) != 11:
        return None
    title = get_text(vr.get("title"))
    if not title:
        title = get_text(vr.get("headline"))
    if not title:
        return None

    uploader_obj = vr.get("ownerText") or vr.get("longBylineText") or vr.get("shortBylineText")
    uploader = get_text(uploader_obj)
    channel_id = ""
    if isinstance(uploader_obj, dict):
        for r in uploader_obj.get("runs", []):
            be = r.get("navigationEndpoint", {}).get("browseEndpoint", {})
            if be.get("browseId", "").startswith("UC"):
                channel_id = be["browseId"]
                break

    dur_text = get_text(vr.get("lengthText"))
    if not dur_text:
        for ov in vr.get("thumbnailOverlays", []):
            tr = ov.get("thumbnailOverlayTimeStatusRenderer")
            if tr:
                dur_text = get_text(tr.get("text"))
                if dur_text:
                    break

    is_live = False
    for b in vr.get("badges", []):
        lbl = b.get("metadataBadgeRenderer", {}).get("style", "")
        if "LIVE" in lbl:
            is_live = True
    if dur_text.upper() in ("LIVE", "실시간"):
        is_live = True

    views_text = get_text(vr.get("shortViewCountText")) or get_text(vr.get("viewCountText"))
    pub_text = get_text(vr.get("publishedTimeText"))

    return {
        "type": "video",
        "id": vid,
        "title": title,
        "uploader": uploader or "YouTube",
        "channelId": channel_id,
        "duration": parse_duration_sec(dur_text) if not is_live else -1,
        "durationText": "LIVE" if is_live else dur_text,
        "viewsText": views_text,
        "publishedText": pub_text,
        "isLive": is_live,
        "thumbnail": "/api/thumb/%s.jpg" % vid,
    }


def parse_lockup_viewmodel(lvm):
    # Modeled on NewPipe v0.29.3 YoutubeStreamInfoItemLockupExtractor
    ctype = lvm.get("contentType", "")
    if ctype and ctype != "LOCKUP_CONTENT_TYPE_VIDEO":
        if ctype in ("LOCKUP_CONTENT_TYPE_PLAYLIST", "LOCKUP_CONTENT_TYPE_PODCAST"):
            pid = lvm.get("contentId", "")
            meta = lvm.get("metadata", {}).get("lockupMetadataViewModel", {})
            title = get_text(meta.get("title"))
            if pid and title:
                thumb_url = ""
                try:
                    srcs = (
                        lvm.get("contentImage", {})
                        .get("collectionThumbnailViewModel", {})
                        .get("primaryThumbnail", {})
                        .get("thumbnailViewModel", {})
                        .get("image", {})
                        .get("sources", [])
                    )
                    if srcs:
                        thumb_url = srcs[-1].get("url", "")
                except Exception:
                    pass
                return {
                    "type": "playlist",
                    "id": pid,
                    "title": title,
                    "uploader": "재생목록",
                    "thumbnail": ("/api/img?u=" + base64.urlsafe_b64encode(thumb_url.encode()).decode()) if thumb_url else "",
                }
        return None

    vid = lvm.get("contentId", "")
    if not vid or len(vid) != 11:
        return None
    meta = lvm.get("metadata", {}).get("lockupMetadataViewModel", {})
    title = get_text(meta.get("title"))
    if not title:
        return None

    uploader = ""
    views_text = ""
    pub_text = ""
    channel_id = ""

    # Extract channelId from avatar endpoint if present
    try:
        img_obj = meta.get("image", {}).get("decoratedAvatarViewModel", {})
        be = (
            img_obj.get("rendererContext", {})
            .get("commandContext", {})
            .get("onTap", {})
            .get("innertubeCommand", {})
            .get("browseEndpoint", {})
        )
        if be.get("browseId", "").startswith("UC"):
            channel_id = be["browseId"]
    except Exception:
        pass

    rows = (
        meta.get("metadata", {})
        .get("contentMetadataViewModel", {})
        .get("metadataRows", [])
    )
    parts_list = []
    for row in rows:
        pts = [get_text(p.get("text")) for p in row.get("metadataParts", []) if get_text(p.get("text"))]
        if pts:
            parts_list.append(pts)
    if len(parts_list) >= 1 and parts_list[0]:
        uploader = parts_list[0][0]
    if len(parts_list) >= 2:
        if len(parts_list[1]) >= 1:
            views_text = parts_list[1][0]
        if len(parts_list[1]) >= 2:
            pub_text = parts_list[1][1]

    dur_text = ""
    is_live = False
    try:
        overlays = (
            lvm.get("contentImage", {})
            .get("thumbnailViewModel", {})
            .get("overlays", [])
        )
        for ov in overlays:
            badges = ov.get("thumbnailOverlayBadgeViewModel", {}).get("thumbnailBadges", [])
            for b in badges:
                t = b.get("thumbnailBadgeViewModel", {}).get("text", "")
                style = b.get("thumbnailBadgeViewModel", {}).get("badgeStyle", "")
                if "LIVE" in style or t in ("LIVE", "실시간"):
                    is_live = True
                elif t and re.search(r"\d", t):
                    dur_text = t
    except Exception:
        pass

    return {
        "type": "video",
        "id": vid,
        "title": title,
        "uploader": uploader or "YouTube",
        "channelId": channel_id,
        "duration": parse_duration_sec(dur_text) if not is_live else -1,
        "durationText": "LIVE" if is_live else dur_text,
        "viewsText": views_text,
        "publishedText": pub_text,
        "isLive": is_live,
        "thumbnail": "/api/thumb/%s.jpg" % vid,
    }


def parse_channel_renderer(cr):
    cid = cr.get("channelId")
    title = get_text(cr.get("title"))
    if not cid or not title:
        return None
    sub_text = get_text(cr.get("subscriberCountText")) or get_text(cr.get("videoCountText"))
    avatar = ""
    thumbs = cr.get("thumbnail", {}).get("thumbnails", [])
    if thumbs:
        u = thumbs[-1].get("url", "")
        if u.startswith("//"):
            u = "https:" + u
        if u:
            avatar = "/api/img?u=" + base64.urlsafe_b64encode(u.encode("utf-8")).decode("ascii")
    return {
        "type": "channel",
        "id": cid,
        "channelId": cid,
        "title": title,
        "uploader": title,
        "subscriberText": sub_text,
        "avatar": avatar,
        "thumbnail": avatar,
    }


def parse_playlist_renderer(pr):
    pid = pr.get("playlistId")
    title = get_text(pr.get("title"))
    if not pid or not title:
        return None
    uploader = get_text(pr.get("shortBylineText")) or get_text(pr.get("longBylineText"))
    count_text = get_text(pr.get("videoCountText")) or str(pr.get("videoCount", ""))
    thumb = ""
    thumbs = pr.get("thumbnails", [{}])[0].get("thumbnails", []) if pr.get("thumbnails") else pr.get("thumbnail", {}).get("thumbnails", [])
    if thumbs:
        u = thumbs[-1].get("url", "")
        if u.startswith("//"):
            u = "https:" + u
        if u:
            thumb = "/api/img?u=" + base64.urlsafe_b64encode(u.encode("utf-8")).decode("ascii")
    return {
        "type": "playlist",
        "id": pid,
        "title": title,
        "uploader": uploader or "재생목록",
        "countText": count_text,
        "thumbnail": thumb,
    }


def walk_extract_items(node, out_list, seen_ids, allow_channels=False, allow_playlists=False, max_items=60):
    if len(out_list) >= max_items:
        return
    if isinstance(node, dict):
        for vkey in ("videoRenderer", "compactVideoRenderer", "gridVideoRenderer", "playlistVideoRenderer"):
            if vkey in node and isinstance(node[vkey], dict):
                item = parse_video_renderer(node[vkey])
                if item and item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    out_list.append(item)
                return
        if "lockupViewModel" in node and isinstance(node["lockupViewModel"], dict):
            item = parse_lockup_viewmodel(node["lockupViewModel"])
            if item:
                if item["type"] == "video" and item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    out_list.append(item)
                elif item["type"] == "playlist" and allow_playlists and item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    out_list.append(item)
            return
        if allow_channels and "channelRenderer" in node and isinstance(node["channelRenderer"], dict):
            ch = parse_channel_renderer(node["channelRenderer"])
            if ch and ch["id"] not in seen_ids:
                seen_ids.add(ch["id"])
                out_list.append(ch)
            return
        if allow_playlists and "playlistRenderer" in node and isinstance(node["playlistRenderer"], dict):
            pl = parse_playlist_renderer(node["playlistRenderer"])
            if pl and pl["id"] not in seen_ids:
                seen_ids.add(pl["id"])
                out_list.append(pl)
            return
        for v in node.values():
            if isinstance(v, (dict, list)):
                walk_extract_items(v, out_list, seen_ids, allow_channels, allow_playlists, max_items)
                if len(out_list) >= max_items:
                    return
    elif isinstance(node, list):
        for elem in node:
            walk_extract_items(elem, out_list, seen_ids, allow_channels, allow_playlists, max_items)
            if len(out_list) >= max_items:
                return


def find_continuation_token(node):
    if isinstance(node, dict):
        if "continuationItemRenderer" in node:
            cir = node["continuationItemRenderer"]
            tok = (
                cir.get("continuationEndpoint", {})
                .get("continuationCommand", {})
                .get("token")
            )
            if not tok:
                tok = (
                    cir.get("button", {})
                    .get("buttonRenderer", {})
                    .get("command", {})
                    .get("continuationCommand", {})
                    .get("token")
                )
            if tok:
                return tok
        for v in node.values():
            if isinstance(v, (dict, list)):
                t = find_continuation_token(v)
                if t:
                    return t
    elif isinstance(node, list):
        for elem in reversed(node):
            t = find_continuation_token(elem)
            if t:
                return t
    return None


# ---------------------------------------------------------------------------
# Search, Suggestions, Kiosk, Channel, Playlist, Feed, Comments
# ---------------------------------------------------------------------------
SEARCH_FILTER_PARAMS = {
    "all": "8AEB",
    "videos": "EgIQAQ%3D%3D",
    "channels": "EgIQAg%3D%3D",
    "playlists": "EgIQAw%3D%3D",
    "live": "EgJAAQ%3D%3D",
    "music": "EgIQAQ%3D%3D",
}


def youtube_search(query, content_filter="all", continuation=""):
    cache_key = "%s|%s|%s" % (query, content_filter, continuation)
    cached = SEARCH_CACHE.get(cache_key)
    if cached:
        return cached

    payload = {"context": make_web_context("ko", "KR")}
    if continuation:
        payload["continuation"] = continuation
    else:
        payload["query"] = query
        params = SEARCH_FILTER_PARAMS.get(content_filter, "8AEB")
        if params:
            payload["params"] = urllib.parse.unquote(params)

    data = http_json(
        "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
        payload=payload,
        headers=get_web_headers(),
        timeout=10,
    )

    items = []
    seen = set()
    allow_ch = content_filter in ("all", "channels")
    allow_pl = content_filter in ("all", "playlists")
    walk_extract_items(data, items, seen, allow_channels=allow_ch, allow_playlists=allow_pl, max_items=40)
    next_tok = find_continuation_token(data)
    res = {"items": items, "nextPage": next_tok or ""}
    SEARCH_CACHE.set(cache_key, res)
    return res


def youtube_suggestions(query):
    if not query.strip():
        return []
    url = (
        "https://suggestqueries-clients6.youtube.com/complete/search?client=youtube&ds=yt&gl=KR&hl=ko&q="
        + urllib.parse.quote(query.strip())
        + "&xhr=t"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": WEB_UA,
            "Origin": "https://www.youtube.com",
            "Referer": "https://www.youtube.com",
        },
    )
    with urllib.request.urlopen(req, timeout=5, context=SSL_CTX) as r:
        arr = json.loads(r.read().decode("utf-8", errors="replace"))
        if isinstance(arr, list) and len(arr) > 1 and isinstance(arr[1], list):
            return [str(x[0]) for x in arr[1] if isinstance(x, list) and x][:10]
    return []


def youtube_kiosk(kiosk_type="popular"):
    cached = KIOSK_CACHE.get(kiosk_type)
    if cached:
        return cached

    items = []
    seen = set()

    try:
        if kiosk_type == "live":
            # Exact NewPipe v0.29.3 YoutubeLiveExtractor browse endpoint
            data = http_json(
                "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false",
                payload={
                    "context": make_web_context("ko", "KR"),
                    "browseId": "UC4R8DWoMoI7CAwX8_LjQHig",
                    "params": "EgdsaXZldGFikgEDCKEK",
                },
                headers=get_web_headers(),
                timeout=10,
            )
            walk_extract_items(data, items, seen, max_items=36)
        elif kiosk_type == "podcasts":
            # Exact NewPipe v0.29.3 Podcasts Kiosk browse endpoint
            data = http_json(
                "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false",
                payload={
                    "context": make_web_context("ko", "KR"),
                    "browseId": "FEpodcasts_destination",
                    "params": "qgcCCAM%3D",
                },
                headers=get_web_headers(),
                timeout=10,
            )
            walk_extract_items(data, items, seen, max_items=36)
        elif kiosk_type == "music":
            data = http_json(
                "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false",
                payload={
                    "context": make_web_context("ko", "KR"),
                    "browseId": "UC-9-kyTW8ZkZNDHQJ6FgpwQ",
                },
                headers=get_web_headers(),
                timeout=10,
            )
            walk_extract_items(data, items, seen, max_items=36)
    except Exception:
        pass

    # Enrich or fallback using targeted Korean queries so kiosks are never empty
    fallback_queries = {
        "popular": ["한국 인기 급상승 동영상 최신", "요즘 뜨는 인기 영상"],
        "music": ["한국 인기 음악 플레이리스트 MV"],
        "live": ["실시간 라이브 방송 한국"],
        "news": ["실시간 한국 뉴스 주요뉴스 오늘"],
        "gaming": ["한국 인기 게임 실황 하이라이트"],
        "podcasts": ["한국 인기 팟캐스트 토크"],
    }
    if len(items) < 12:
        for fq in fallback_queries.get(kiosk_type, ["인기 동영상"]):
            try:
                f_filter = "live" if kiosk_type == "live" else "videos"
                sr = youtube_search(fq, content_filter=f_filter)
                for it in sr.get("items", []):
                    if it["type"] == "video" and it["id"] not in seen:
                        seen.add(it["id"])
                        items.append(it)
                if len(items) >= 32:
                    break
            except Exception:
                pass

    res = {"kiosk": kiosk_type, "items": items[:40]}
    if items:
        KIOSK_CACHE.set(kiosk_type, res)
    return res


def youtube_channel(channel_id, continuation=""):
    payload = {"context": make_web_context("ko", "KR")}
    if continuation:
        payload["continuation"] = continuation
    else:
        payload["browseId"] = channel_id
        # Videos tab params ("EgZ2aWRlb3PyBgQKAjoA")
        payload["params"] = "EgZ2aWRlb3PyBgQKAjoA"

    data = http_json(
        "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false",
        payload=payload,
        headers=get_web_headers(),
        timeout=10,
    )

    header = data.get("header", {})
    ch_name = ""
    sub_text = ""
    avatar_url = ""
    desc = ""

    # Parse c4TabbedHeaderRenderer or pageHeaderRenderer (2025/2026 YouTube)
    if "c4TabbedHeaderRenderer" in header:
        h = header["c4TabbedHeaderRenderer"]
        ch_name = get_text(h.get("title"))
        sub_text = get_text(h.get("subscriberCountText"))
        thumbs = h.get("avatar", {}).get("thumbnails", [])
        if thumbs:
            avatar_url = thumbs[-1].get("url", "")
    elif "pageHeaderRenderer" in header:
        phr = header["pageHeaderRenderer"]
        ch_name = phr.get("pageTitle", "") or get_text(phr.get("content", {}).get("pageHeaderViewModel", {}).get("title", {}).get("dynamicTextViewModel", {}).get("text"))
        phvm = phr.get("content", {}).get("pageHeaderViewModel", {})
        desc = get_text(phvm.get("description", {}).get("descriptionPreviewViewModel", {}).get("description"))
        rows = phvm.get("metadata", {}).get("contentMetadataViewModel", {}).get("metadataRows", [])
        for r in rows:
            for p in r.get("metadataParts", []):
                t = get_text(p.get("text"))
                if "구독자" in t or "subscriber" in t.lower():
                    sub_text = t
        try:
            srcs = phvm.get("image", {}).get("decoratedAvatarViewModel", {}).get("avatar", {}).get("avatarViewModel", {}).get("image", {}).get("sources", [])
            if srcs:
                avatar_url = srcs[-1].get("url", "")
        except Exception:
            pass

    meta_r = data.get("metadata", {}).get("channelMetadataRenderer", {})
    if not ch_name:
        ch_name = meta_r.get("title", "")
    if not desc:
        desc = meta_r.get("description", "")
    if not avatar_url:
        thumbs = meta_r.get("avatar", {}).get("thumbnails", [])
        if thumbs:
            avatar_url = thumbs[-1].get("url", "")

    if avatar_url.startswith("//"):
        avatar_url = "https:" + avatar_url
    proxied_avatar = (
        "/api/img?u=" + base64.urlsafe_b64encode(avatar_url.encode("utf-8")).decode("ascii")
        if avatar_url
        else ""
    )

    items = []
    seen = set()
    walk_extract_items(data, items, seen, max_items=40)
    # Fill uploader name if missing
    for it in items:
        if not it.get("uploader") or it["uploader"] == "YouTube":
            it["uploader"] = ch_name or "YouTube"
        if not it.get("channelId"):
            it["channelId"] = channel_id

    next_tok = find_continuation_token(data)
    sub_rows = db_query("SELECT 1 FROM subscriptions WHERE channel_id = ?", (channel_id,))
    return {
        "channelId": channel_id,
        "name": ch_name or channel_id,
        "subscriberText": sub_text,
        "description": desc,
        "avatar": proxied_avatar,
        "isSubscribed": bool(sub_rows),
        "items": items,
        "nextPage": next_tok or "",
    }


def youtube_playlist(playlist_id):
    browse_id = playlist_id if playlist_id.startswith("VL") else "VL" + playlist_id
    data = http_json(
        "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false",
        payload={"context": make_web_context("ko", "KR"), "browseId": browse_id},
        headers=get_web_headers(),
        timeout=10,
    )
    title = get_text(data.get("metadata", {}).get("playlistMetadataRenderer", {}).get("title")) or "재생목록"
    items = []
    seen = set()
    walk_extract_items(data, items, seen, max_items=80)
    return {"playlistId": playlist_id, "title": title, "items": items}


def fetch_channel_rss_feed(sub):
    cid = sub["channel_id"]
    ch_name = sub["name"]
    url = "https://www.youtube.com/feeds/videos.xml?channel_id=" + urllib.parse.quote(cid)
    out = []
    try:
        req = urllib.request.Request(url, headers={"User-Agent": WEB_UA})
        with urllib.request.urlopen(req, timeout=6, context=SSL_CTX) as r:
            xml_bytes = r.read()
        root = ET.fromstring(xml_bytes)
        ns = {
            "atom": "http://www.w3.org/2005/Atom",
            "yt": "http://www.youtube.com/xml/schemas/2015",
            "media": "http://search.yahoo.com/mrss/",
        }
        for entry in root.findall("atom:entry", ns)[:10]:
            vid_el = entry.find("yt:videoId", ns)
            title_el = entry.find("atom:title", ns)
            pub_el = entry.find("atom:published", ns)
            stat_el = entry.find("media:group/media:community/media:statistics", ns)
            if vid_el is None or title_el is None:
                continue
            vid = vid_el.text.strip()
            pub_raw = pub_el.text.strip() if pub_el is not None and pub_el.text else ""
            pub_short = pub_raw[:10] if pub_raw else ""
            views = ""
            if stat_el is not None and stat_el.attrib.get("views"):
                views = format_korean_count(stat_el.attrib["views"])
            out.append({
                "type": "video",
                "id": vid,
                "title": title_el.text.strip(),
                "uploader": ch_name,
                "channelId": cid,
                "duration": 0,
                "durationText": "",
                "viewsText": views,
                "publishedText": pub_short,
                "sortKey": pub_raw,
                "isLive": False,
                "thumbnail": "/api/thumb/%s.jpg" % vid,
            })
    except Exception:
        pass
    return out


def get_subscription_feed():
    subs = db_query("SELECT channel_id, name, avatar FROM subscriptions ORDER BY created_at DESC")
    if not subs:
        return {"items": [], "subscriptionCount": 0}
    all_items = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for res in ex.map(fetch_channel_rss_feed, subs):
            all_items.extend(res)
    all_items.sort(key=lambda x: x.get("sortKey", ""), reverse=True)
    return {"items": all_items[:60], "subscriptionCount": len(subs)}


def youtube_comments(continuation):
    if not continuation:
        return {"comments": [], "nextPage": ""}
    data = http_json(
        "https://www.youtube.com/youtubei/v1/next?prettyPrint=false",
        payload={"context": make_web_context("ko", "KR"), "continuation": continuation},
        headers=get_web_headers(),
        timeout=10,
    )
    comments = []
    next_tok = ""

    # 1. Check new 2025/2026 EntityBatchUpdate commentEntityPayload
    mutations = (
        data.get("frameworkUpdates", {})
        .get("entityBatchUpdate", {})
        .get("mutations", [])
    )
    payload_map = {}
    likes_map = {}
    for m in mutations:
        pl = m.get("payload", {})
        if "commentEntityPayload" in pl:
            cep = pl["commentEntityPayload"]
            key = m.get("entityKey", "")
            payload_map[key] = cep
        if "engagementToolbarStateEntityPayload" in pl:
             pass

    if payload_map:
        for cep in payload_map.values():
            props = cep.get("properties", {})
            author = cep.get("author", {})
            toolbar = cep.get("toolbar", {})
            text = props.get("content", {}).get("content", "")
            if not text:
                continue
            av = author.get("avatarThumbnailUrl", "")
            prox_av = "/api/img?u=" + base64.urlsafe_b64encode(av.encode()).decode() if av else ""
            comments.append({
                "author": author.get("displayName", ""),
                "avatar": prox_av,
                "time": props.get("publishedTime", ""),
                "text": text,
                "likes": toolbar.get("likeCountNotliked", "") or toolbar.get("likeCountA11y", ""),
            })

    # 2. Fallback to classic commentRenderer
    if not comments:
        def walk_comments(node):
            if isinstance(node, dict):
                if "commentRenderer" in node:
                    cr = node["commentRenderer"]
                    txt = get_text(cr.get("contentText"))
                    if txt:
                        thumbs = cr.get("authorThumbnail", {}).get("thumbnails", [])
                        av = thumbs[-1].get("url", "") if thumbs else ""
                        if av.startswith("//"):
                            av = "https:" + av
                        comments.append({
                            "author": get_text(cr.get("authorText")),
                            "avatar": "/api/img?u=" + base64.urlsafe_b64encode(av.encode()).decode() if av else "",
                            "time": get_text(cr.get("publishedTimeText")),
                            "text": txt,
                            "likes": get_text(cr.get("voteCount")),
                        })
                    return
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        walk_comments(v)
            elif isinstance(node, list):
                for el in node:
                    walk_comments(el)
        walk_comments(data)

    next_tok = find_continuation_token(data) or ""
    return {"comments": comments[:40], "nextPage": next_tok}


# ---------------------------------------------------------------------------
# Dual-Engine Video & Audio Stream Extractor (VISIONOS + ANDROID + WEB Next)
# ---------------------------------------------------------------------------
def fetch_visionos_player(video_id):
    client_obj = {
        "clientName": "VISIONOS",
        "clientVersion": "1.04",
        "clientScreen": "WATCH",
        "platform": "MOBILE",
        "deviceMake": "Apple",
        "deviceModel": "RealityDevice17,1",
        "osName": "visionOS",
        "osVersion": "26.6.0.23O770",
        "hl": "ko",
        "gl": "KR",
        "utcOffsetMinutes": 540,
    }
    vdata = get_visitor_data("VISIONOS", client_obj, VISIONOS_UA)
    if vdata:
        client_obj["visitorData"] = vdata
    cpn = rand_str(16)
    payload = {
        "context": {
            "client": client_obj,
            "request": {"internalExperimentFlags": [], "useSsl": True},
            "user": {"lockedSafetyMode": False},
        },
        "videoId": video_id,
        "cpn": cpn,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }
    data = http_json(
        "https://youtubei.googleapis.com/youtubei/v1/player?prettyPrint=false&t=%s&id=%s"
        % (rand_str(12), urllib.parse.quote(video_id)),
        payload=payload,
        headers={"User-Agent": VISIONOS_UA, "X-Goog-Api-Format-Version": "2"},
        timeout=10,
    )
    return data, cpn


def fetch_android_player(video_id):
    client_obj = {
        "clientName": "ANDROID",
        "clientVersion": "20.10.38",
        "androidSdkVersion": 34,
        "osName": "Android",
        "osVersion": "14",
        "hl": "ko",
        "gl": "KR",
        "utcOffsetMinutes": 540,
    }
    vdata = get_visitor_data("ANDROID", client_obj, ANDROID_UA)
    if vdata:
        client_obj["visitorData"] = vdata
    cpn = rand_str(16)
    payload = {
        "context": {
            "client": client_obj,
            "request": {"internalExperimentFlags": [], "useSsl": True},
            "user": {"lockedSafetyMode": False},
        },
        "videoId": video_id,
        "cpn": cpn,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }
    data = http_json(
        "https://youtubei.googleapis.com/youtubei/v1/player?prettyPrint=false&t=%s&id=%s"
        % (rand_str(12), urllib.parse.quote(video_id)),
        payload=payload,
        headers={"User-Agent": ANDROID_UA, "X-Goog-Api-Format-Version": "2"},
        timeout=10,
    )
    return data, cpn


def fetch_web_next(video_id):
    payload = {
        "context": make_web_context("ko", "KR"),
        "videoId": video_id,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }
    return http_json(
        "https://www.youtube.com/youtubei/v1/next?prettyPrint=false",
        payload=payload,
        headers=get_web_headers(),
        timeout=10,
    )


def parse_hls_resolutions(master_m3u8_text):
    """Extract available H.264 (avc1) resolutions from master.m3u8."""
    res_set = set()
    for line in master_m3u8_text.splitlines():
        if line.startswith("#EXT-X-STREAM-INF:") and "avc1." in line:
            m = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
            if m:
                h = int(m.group(2))
                res_set.add(h)
    return sorted(res_set, reverse=True)


def extract_video_details(video_id, force=False):
    if not force:
        cached = VIDEO_CACHE.get(video_id)
        if cached:
            # Refresh dynamic DB flags (subscribed/bookmarked)
            cid = cached.get("channelId", "")
            cached["isSubscribed"] = bool(db_query("SELECT 1 FROM subscriptions WHERE channel_id = ?", (cid,))) if cid else False
            cached["isBookmarked"] = bool(db_query("SELECT 1 FROM bookmarks WHERE video_id = ?", (video_id,)))
            return cached

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        fut_vis = ex.submit(fetch_visionos_player, video_id)
        fut_and = ex.submit(fetch_android_player, video_id)
        fut_nxt = ex.submit(fetch_web_next, video_id)

        vis_data, vis_cpn = None, ""
        and_data, and_cpn = None, ""
        nxt_data = None
        err_reason = ""

        try:
            vis_data, vis_cpn = fut_vis.result()
        except Exception as e:
            err_reason = str(e)
        try:
            and_data, and_cpn = fut_and.result()
        except Exception:
            pass
        try:
            nxt_data = fut_nxt.result()
        except Exception:
            pass

    # Retry ANDROID once if transient timeout or empty formats occurred (essential 360p MP4 for iPad mini 1 / iPad 1)
    if not and_data or not and_data.get("streamingData", {}).get("formats"):
        try:
            and_data, and_cpn = fetch_android_player(video_id)
        except Exception:
            pass

    primary_player = vis_data if (vis_data and vis_data.get("playabilityStatus", {}).get("status") == "OK") else and_data
    if not primary_player or primary_player.get("playabilityStatus", {}).get("status") != "OK":
        ps = (vis_data or and_data or {}).get("playabilityStatus", {})
        reason = ps.get("reason") or err_reason or "재생할 수 없는 동영상입니다."
        raise RuntimeError(reason)

    vdetails = primary_player.get("videoDetails", {})
    title = vdetails.get("title", "제목 없음")
    uploader = vdetails.get("author", "YouTube")
    channel_id = vdetails.get("channelId", "")
    length_sec = int(vdetails.get("lengthSeconds", "0") or "0")
    view_count = int(vdetails.get("viewCount", "0") or "0")
    short_desc = vdetails.get("shortDescription", "")
    is_live = bool(vdetails.get("isLiveContent") and primary_player.get("playabilityStatus", {}).get("liveStreamability"))

    # 1. Progressive MP4 (itag=18, 360p H.264 Baseline + AAC-LC) -> Essential for iPad 1st Gen (iOS 5.1.1)!
    mp4_streams = []
    for pdata, pcpn, pua in ((and_data, and_cpn, ANDROID_UA), (vis_data, vis_cpn, VISIONOS_UA)):
        if not pdata:
            continue
        for fmt in pdata.get("streamingData", {}).get("formats", []):
            u = fmt.get("url")
            mime = fmt.get("mimeType", "")
            if u and "video/mp4" in mime:
                full_u = "%s&cpn=%s" % (u, pcpn)
                tok = register_proxy_url(full_u, ua=pua, mime="video/mp4", title=title)
                h = int(fmt.get("height") or 360)
                mp4_streams.append({
                    "itag": fmt.get("itag"),
                    "quality": fmt.get("qualityLabel") or ("%dp" % h),
                    "height": h,
                    "url": "/api/proxy/media/%s.mp4" % tok,
                    "downloadUrl": "/api/proxy/media/%s.mp4?download=1" % tok,
                })
    # Deduplicate by height
    seen_h = set()
    uniq_mp4 = []
    for s in sorted(mp4_streams, key=lambda x: x["height"], reverse=True):
        if s["height"] not in seen_h:
            seen_h.add(s["height"])
            uniq_mp4.append(s)

    # 2. Audio-Only M4A Streams (itag=140 128kbps AAC-LC / itag=139 48kbps) -> Background Audio Mode!
    audio_streams = []
    for pdata, pcpn, pua in ((vis_data, vis_cpn, VISIONOS_UA), (and_data, and_cpn, ANDROID_UA)):
        if not pdata:
            continue
        for fmt in pdata.get("streamingData", {}).get("adaptiveFormats", []):
            u = fmt.get("url")
            mime = fmt.get("mimeType", "")
            itag = fmt.get("itag")
            if u and "audio/mp4" in mime and itag in (140, 139, 141):
                full_u = "%s&cpn=%s" % (u, pcpn)
                tok = register_proxy_url(full_u, ua=pua, mime="audio/mp4", title=title)
                br = int(fmt.get("bitrate") or 128000) // 1000
                audio_streams.append({
                    "itag": itag,
                    "bitrateKbps": br,
                    "label": "%dkbps M4A" % br,
                    "codec": "mp4a.40.2" if itag == 140 else "mp4a.40.5",
                    "url": "/api/proxy/audio/%s.m4a" % tok,
                    "downloadUrl": "/api/proxy/audio/%s.m4a?download=1" % tok,
                })
        if audio_streams:
            break
    # Prefer itag 140 (AAC-LC, 100% compatible with iPad 1st Gen iOS 5.1.1 + all modern devices)
    audio_streams.sort(key=lambda x: (1 if x["itag"] == 140 else 0, x["bitrateKbps"]), reverse=True)

    # 3. VISIONOS HLS Master Manifest (240p / 360p / 480p / 720p / 1080p H.264 + AAC)
    hls_url = ""
    hls_resolutions = []
    raw_hls = (vis_data or {}).get("streamingData", {}).get("hlsManifestUrl") or (and_data or {}).get("streamingData", {}).get("hlsManifestUrl")
    if raw_hls:
        try:
            req = urllib.request.Request(raw_hls, headers={"User-Agent": VISIONOS_UA})
            with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
                m3u8_text = r.read().decode("utf-8", errors="replace")
            HLS_MASTER_CACHE.set(video_id, {"m3u8": m3u8_text, "url": raw_hls, "ua": VISIONOS_UA})
            hls_resolutions = parse_hls_resolutions(m3u8_text)
            hls_url = "/api/hls/%s/master.m3u8" % urllib.parse.quote(video_id)
        except Exception:
            pass

    # 4. Captions / Subtitles (VTT proxied)
    subtitles = []
    try:
        tracks = (
            primary_player.get("captions", {})
            .get("playerCaptionsTracklistRenderer", {})
            .get("captionTracks", [])
        )
        for tr in tracks[:8]:
            burl = tr.get("baseUrl", "")
            lang = tr.get("languageCode", "")
            name = get_text(tr.get("name")) or lang
            if burl and lang:
                vtt_u = re.sub(r"&fmt=[^&]*", "", burl) + "&fmt=vtt"
                tok = register_proxy_url(vtt_u, ua=WEB_UA, mime="text/vtt; charset=utf-8", title=lang)
                subtitles.append({"lang": lang, "label": name, "url": "/api/proxy/vtt/%s.vtt" % tok})
    except Exception:
        pass

    # 5. Parse Next Response (Upload date, Subscriber count, Avatar, Related videos, Chapters, Comments token)
    upload_date = ""
    sub_count_text = ""
    uploader_avatar = ""
    related_items = []
    chapters = []
    comments_token = ""

    if nxt_data:
        try:
            contents = (
                nxt_data.get("contents", {})
                .get("twoColumnWatchNextResults", {})
                .get("results", {})
                .get("results", {})
                .get("contents", [])
            )
            for c in contents:
                if "videoPrimaryInfoRenderer" in c:
                    vpi = c["videoPrimaryInfoRenderer"]
                    upload_date = get_text(vpi.get("dateText"))
                elif "videoSecondaryInfoRenderer" in c:
                    vsi = c["videoSecondaryInfoRenderer"]
                    owner = vsi.get("owner", {}).get("videoOwnerRenderer", {})
                    sub_count_text = get_text(owner.get("subscriberCountText"))
                    thumbs = owner.get("thumbnail", {}).get("thumbnails", [])
                    if not thumbs:
                        try:
                            thumbs = owner["avatarStack"]["avatarStackViewModel"]["avatars"][0]["avatarViewModel"]["image"]["sources"]
                        except Exception:
                            thumbs = []
                    if thumbs:
                        au = thumbs[-1].get("url", "")
                        if au.startswith("//"):
                            au = "https:" + au
                        if au:
                            uploader_avatar = "/api/img?u=" + base64.urlsafe_b64encode(au.encode("utf-8")).decode("ascii")
                elif "itemSectionRenderer" in c:
                    isr = c["itemSectionRenderer"]
                    if isr.get("sectionIdentifier") == "comment-item-section" or "comments-entry" in json.dumps(isr)[:400]:
                        comments_token = find_continuation_token(isr) or ""
                    elif not comments_token:
                        tok_cand = find_continuation_token(isr)
                        if tok_cand:
                            comments_token = tok_cand

            # Related videos
            sec_res = (
                nxt_data.get("contents", {})
                .get("twoColumnWatchNextResults", {})
                .get("secondaryResults", {})
                .get("secondaryResults", {})
                .get("results", [])
            )
            seen_rel = {video_id}
            walk_extract_items(sec_res, related_items, seen_rel, max_items=24)

            # Chapters (engagementPanels macroMarkersListItemRenderer)
            for panel in nxt_data.get("engagementPanels", []):
                plist = (
                    panel.get("engagementPanelSectionListRenderer", {})
                    .get("content", {})
                    .get("macroMarkersListRenderer", {})
                    .get("contents", [])
                )
                for mitem in plist:
                    mm = mitem.get("macroMarkersListItemRenderer", {})
                    ctitle = get_text(mm.get("title"))
                    cstart = mm.get("onTap", {}).get("watchEndpoint", {}).get("startTimeSeconds")
                    if ctitle and cstart is not None:
                        chapters.append({
                            "title": ctitle,
                            "start": int(cstart),
                            "timeText": format_duration(int(cstart)) or "0:00",
                        })
        except Exception:
            pass

    result = {
        "id": video_id,
        "title": title,
        "uploader": uploader,
        "channelId": channel_id,
        "uploaderAvatar": uploader_avatar,
        "subscriberText": sub_count_text,
        "duration": length_sec,
        "durationText": "LIVE" if is_live else format_duration(length_sec),
        "viewCount": view_count,
        "viewsText": format_korean_count(view_count),
        "uploadDate": upload_date,
        "description": short_desc,
        "isLive": is_live,
        "thumbnail": "/api/thumb/%s.jpg?hq=1" % video_id,
        "mp4Streams": uniq_mp4,
        "audioStreams": audio_streams,
        "hlsUrl": hls_url,
        "hlsResolutions": hls_resolutions,
        "subtitles": subtitles,
        "chapters": chapters,
        "related": related_items,
        "commentsToken": comments_token,
        "isSubscribed": bool(db_query("SELECT 1 FROM subscriptions WHERE channel_id = ?", (channel_id,))) if channel_id else False,
        "isBookmarked": bool(db_query("SELECT 1 FROM bookmarks WHERE video_id = ?", (video_id,))),
    }

    # Cache shorter if progressive MP4 was unavailable (e.g. live stream or transient throttle)
    cache_ttl = 1800 if (uniq_mp4 or is_live) else 60
    VIDEO_CACHE.set(video_id, result, ttl=cache_ttl)
    return result


# ---------------------------------------------------------------------------
# HLS Manifest Rewriter (Enables TLS 1.0 Legacy Devices, Remote Access & Quality Selection)
# ---------------------------------------------------------------------------
def build_rewritten_master_m3u8(video_id, target_res="auto"):
    entry = HLS_MASTER_CACHE.get(video_id)
    if not entry:
        extract_video_details(video_id, force=True)
        entry = HLS_MASTER_CACHE.get(video_id)
    if not entry:
        return None

    raw_m3u8 = entry["m3u8"]
    base_url = entry["url"]
    ua = entry["ua"]

    lines = raw_m3u8.splitlines()
    media_lines = []
    variants = []  # list of (height, bandwidth, audio_group, inf_line, url_line)

    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXT-X-MEDIA:"):
            # Rewrite URI="..." inside #EXT-X-MEDIA (keep AUDIO only; drop SUBTITLES to keep old HLS parsers clean)
            if "TYPE=AUDIO" in line:
                def repl_uri(m):
                    u = urllib.parse.urljoin(base_url, m.group(1))
                    tok = register_proxy_url(u, ua=ua, mime="application/vnd.apple.mpegurl")
                    return 'URI="../playlist/%s.m3u8"' % tok
                media_lines.append(re.sub(r'URI="([^"]+)"', repl_uri, line))
        elif line.startswith("#EXT-X-STREAM-INF:"):
            if i + 1 < len(lines):
                u_line = lines[i + 1].strip()
                i += 1
                # Keep H.264 (avc1) streams; skip VP9/AV1 which break Safari / iPad / legacy decoders
                if "avc1." in line:
                    m_res = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
                    m_bw = re.search(r"BANDWIDTH=(\d+)", line)
                    m_aud = re.search(r'AUDIO="([^"]+)"', line)
                    h = int(m_res.group(2)) if m_res else 0
                    bw = int(m_bw.group(1)) if m_bw else 0
                    ag = m_aud.group(1) if m_aud else ""
                    # Strip SUBTITLES="vtt" since we stripped subtitle media lines
                    clean_inf = re.sub(r',SUBTITLES="[^"]*"', "", line)
                    full_u = urllib.parse.urljoin(base_url, u_line)
                    tok = register_proxy_url(full_u, ua=ua, mime="application/vnd.apple.mpegurl")
                    variants.append((h, bw, ag, clean_inf, "../playlist/%s.m3u8" % tok))
        i += 1

    if not variants:
        return None

    selected = variants
    if target_res and target_res != "auto":
        try:
            tr = int(re.sub(r"\D+", "", target_res))
            exact = [v for v in variants if v[0] == tr]
            if exact:
                # Pick highest bandwidth for that resolution (prefer mp4a.40.2 audio group 234)
                exact.sort(key=lambda x: x[1], reverse=True)
                selected = [exact[0]]
            else:
                # Closest resolution <= target_res
                lower = [v for v in variants if v[0] <= tr]
                if lower:
                    lower.sort(key=lambda x: (x[0], x[1]), reverse=True)
                    selected = [lower[0]]
        except Exception:
            pass

    used_audio_groups = {v[2] for v in selected if v[2]}
    out = ["#EXTM3U", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for ml in media_lines:
        if not used_audio_groups or any(('GROUP-ID="%s"' % g) in ml for g in used_audio_groups):
            out.append(ml)
    for _, _, _, inf, purl in selected:
        out.append(inf)
        out.append(purl)
    return "\n".join(out) + "\n"


def build_rewritten_media_m3u8(tok):
    info = STREAM_TOKENS.get(tok)
    if not info:
        return None
    playlist_url = info["url"]
    ua = info["ua"]
    req = urllib.request.Request(playlist_url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as r:
        text = r.read().decode("utf-8", errors="replace")

    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            if 'URI="' in s:
                def repl_map(m):
                    u = urllib.parse.urljoin(playlist_url, m.group(1))
                    stok = register_proxy_url(u, ua=ua, mime="video/mp2t")
                    return 'URI="../seg/%s.ts"' % stok
                s = re.sub(r'URI="([^"]+)"', repl_map, s)
            out.append(s)
        else:
            seg_u = urllib.parse.urljoin(playlist_url, s)
            stok = register_proxy_url(seg_u, ua=ua, mime="video/mp2t")
            out.append("../seg/%s.ts" % stok)
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# HTTP Request Handler
# ---------------------------------------------------------------------------
class DDipeHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=PUBLIC_DIR, **kwargs)

    def log_message(self, fmt, *args):
        # Quiet noisy segment/thumb logs; keep errors and main API calls concise
        path = getattr(self, "path", "")
        if path.startswith("/api/hls/seg/") or path.startswith("/api/thumb/") or path.startswith("/api/img"):
            return
        sys.stdout.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, text, content_type="text/plain; charset=utf-8", status=200, cache="no-store", head_only=False):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def handle_thumb(self, video_id, hq=False):
        vid = re.sub(r"[^A-Za-z0-9_-]", "", video_id)[:11]
        if len(vid) != 11:
            self.send_error(404)
            return
        qual = "hqdefault" if hq else "mqdefault"
        ckey = "%s_%s" % (vid, qual)
        cached = THUMB_CACHE.get(ckey)
        if not cached:
            turl = "https://i.ytimg.com/vi/%s/%s.jpg" % (vid, qual)
            try:
                req = urllib.request.Request(turl, headers={"User-Agent": WEB_UA})
                with urllib.request.urlopen(req, timeout=6, context=SSL_CTX) as r:
                    cached = r.read()
                THUMB_CACHE.set(ckey, cached)
            except Exception:
                self.send_error(404)
                return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(cached)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(cached)

    def handle_img_proxy(self, b64_u):
        try:
            pad = b64_u + "=" * ((4 - len(b64_u) % 4) % 4)
            raw_u = base64.urlsafe_b64decode(pad.encode("ascii")).decode("utf-8")
            parsed = urllib.parse.urlparse(raw_u)
            allowed_hosts = ("ytimg.com", "ggpht.com", "googleusercontent.com")
            if not any(parsed.hostname and parsed.hostname.endswith(h) for h in allowed_hosts):
                self.send_error(403)
                return
            cached = THUMB_CACHE.get(raw_u)
            if not cached:
                req = urllib.request.Request(raw_u, headers={"User-Agent": WEB_UA})
                with urllib.request.urlopen(req, timeout=6, context=SSL_CTX) as r:
                    cached = (r.read(), r.headers.get("Content-Type", "image/jpeg"))
                THUMB_CACHE.set(raw_u, cached)
            img_bytes, ctype = cached
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(img_bytes)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(img_bytes)
        except Exception:
            self.send_error(404)

    def handle_stream_proxy(self, tok, default_mime="video/mp4", download=False, ext="mp4", buffer_small=False, head_only=False):
        info = STREAM_TOKENS.get(tok)
        if not info:
            self.send_error(404, "Stream token expired")
            return

        upstream_url = info["url"]
        ua = info["ua"]
        mime = info.get("mime") or default_mime
        hdrs = {"User-Agent": ua, "Accept": "*/*"}

        client_range = self.headers.get("Range")
        if client_range:
            hdrs["Range"] = client_range
        elif head_only:
            # Fetch minimal byte range from upstream to inspect exact size/type without downloading body
            hdrs["Range"] = "bytes=0-0"

        try:
            req = urllib.request.Request(upstream_url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as up:
                status = getattr(up, "status", 200)
                clen = up.headers.get("Content-Length")
                crange = up.headers.get("Content-Range")
                up_ctype = up.headers.get("Content-Type", mime)
                if ext == "ts" or default_mime == "video/mp2t":
                    out_ctype = "video/mp2t"
                else:
                    out_ctype = up_ctype

                if head_only and not client_range and crange and "/" in crange:
                    total_sz = crange.split("/")[-1].strip()
                    if total_sz.isdigit():
                        status = 200
                        clen = total_sz
                        crange = None

                # Under HTTP/1.1 without Content-Length (e.g., YouTube HLS .ts segments),
                # Python's BaseHTTPRequestHandler keeps the TCP socket open after streaming,
                # causing reverse proxies (Tailscale Funnel) and browsers to hang waiting for EOF!
                buffered_body = None
                if not head_only and not clen and buffer_small:
                    buffered_body = up.read()
                    clen = str(len(buffered_body))

                self.send_response(status)
                self.send_header("Content-Type", out_ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Access-Control-Allow-Origin", "*")
                if clen:
                    self.send_header("Content-Length", clen)
                else:
                    self.close_connection = True
                    self.send_header("Connection", "close")
                if crange:
                    self.send_header("Content-Range", crange)
                if download:
                    safe_title = re.sub(r'[\\/*?:"<>|\r\n]+', "_", info.get("title", "ddipe"))[:80].strip() or "ddipe"
                    encoded_fn = urllib.parse.quote("%s.%s" % (safe_title, ext))
                    self.send_header(
                        "Content-Disposition",
                        "attachment; filename=\"ddipe.%s\"; filename*=UTF-8''%s" % (ext, encoded_fn),
                    )
                self.end_headers()
                if head_only:
                    return
                if buffered_body is not None:
                    self.wfile.write(buffered_body)
                else:
                    while True:
                        chunk = up.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # Normal when <video> seeks and closes previous Range request
            pass
        except urllib.error.HTTPError as e:
            try:
                self.send_error(e.code, str(e.reason))
            except Exception:
                pass
        except Exception:
            pass

    def _normalize_subpath(self):
        # Allow both direct root (/api/...) and subpath (/ddipe/api/..., /DDipe/api/...)
        if self.path.lower() == "/ddipe":
            self.path = "/"
        elif self.path.lower().startswith("/ddipe/"):
            self.path = self.path[6:] or "/"

    def do_HEAD(self):
        try:
            self._normalize_subpath()
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                idx_path = os.path.join(PUBLIC_DIR, "index.html")
                body_len = os.path.getsize(idx_path)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(body_len))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                return

            if path.startswith("/api/proxy/media/"):
                tok = path.split("/api/proxy/media/", 1)[1].split(".")[0]
                dl = qs.get("download", ["0"])[0] == "1"
                return self.handle_stream_proxy(tok, "video/mp4", download=dl, ext="mp4", head_only=True)

            if path.startswith("/api/proxy/audio/"):
                tok = path.split("/api/proxy/audio/", 1)[1].split(".")[0]
                dl = qs.get("download", ["0"])[0] == "1"
                return self.handle_stream_proxy(tok, "audio/mp4", download=dl, ext="m4a", head_only=True)

            if path.startswith("/api/hls/") and path.endswith("/master.m3u8"):
                vid = urllib.parse.unquote(path[len("/api/hls/") : -len("/master.m3u8")])
                res = qs.get("res", ["auto"])[0]
                m3u8 = build_rewritten_master_m3u8(vid, target_res=res)
                if not m3u8:
                    return self.send_error(404, "HLS manifest unavailable")
                body = m3u8.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return

            if path.startswith("/api/hls/playlist/"):
                tok = path.split("/api/hls/playlist/", 1)[1].split(".")[0]
                m3u8 = build_rewritten_media_m3u8(tok)
                if not m3u8:
                    return self.send_error(404, "Playlist expired")
                body = m3u8.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return

            if path.startswith("/api/hls/seg/"):
                tok = path.split("/api/hls/seg/", 1)[1].split(".")[0]
                return self.handle_stream_proxy(tok, "video/mp2t", ext="ts", head_only=True)

            return super().do_HEAD()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            pass

    def do_GET(self):
        try:
            self._normalize_subpath()
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                idx_path = os.path.join(PUBLIC_DIR, "index.html")
                with open(idx_path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.end_headers()
                self.wfile.write(body)
                return

            # 1. Thumbnail & Image Proxies (TLS 1.0 Legacy Safe!)
            if path.startswith("/api/thumb/"):
                vid = path.split("/api/thumb/", 1)[1].split(".")[0]
                hq = qs.get("hq", ["0"])[0] == "1"
                return self.handle_thumb(vid, hq=hq)

            if path == "/api/img":
                return self.handle_img_proxy(qs.get("u", [""])[0])

            # 2. Media & HLS Streaming Proxies
            if path.startswith("/api/proxy/media/"):
                tok = path.split("/api/proxy/media/", 1)[1].split(".")[0]
                dl = qs.get("download", ["0"])[0] == "1"
                return self.handle_stream_proxy(tok, "video/mp4", download=dl, ext="mp4")

            if path.startswith("/api/proxy/audio/"):
                tok = path.split("/api/proxy/audio/", 1)[1].split(".")[0]
                dl = qs.get("download", ["0"])[0] == "1"
                return self.handle_stream_proxy(tok, "audio/mp4", download=dl, ext="m4a")

            if path.startswith("/api/proxy/vtt/"):
                tok = path.split("/api/proxy/vtt/", 1)[1].split(".")[0]
                return self.handle_stream_proxy(tok, "text/vtt; charset=utf-8", download=False, ext="vtt", buffer_small=True)

            if path.startswith("/api/hls/") and path.endswith("/master.m3u8"):
                vid = urllib.parse.unquote(path[len("/api/hls/") : -len("/master.m3u8")])
                res = qs.get("res", ["auto"])[0]
                m3u8 = build_rewritten_master_m3u8(vid, target_res=res)
                if not m3u8:
                    return self.send_error(404, "HLS manifest unavailable")
                return self.send_text(m3u8, "application/vnd.apple.mpegurl")

            if path.startswith("/api/hls/playlist/"):
                tok = path.split("/api/hls/playlist/", 1)[1].split(".")[0]
                m3u8 = build_rewritten_media_m3u8(tok)
                if not m3u8:
                    return self.send_error(404, "Playlist expired")
                return self.send_text(m3u8, "application/vnd.apple.mpegurl")

            if path.startswith("/api/hls/seg/"):
                tok = path.split("/api/hls/seg/", 1)[1].split(".")[0]
                return self.handle_stream_proxy(tok, "video/mp2t", ext="ts", buffer_small=True)

            # 3. JSON API Endpoints
            if path == "/api/kiosk":
                ktype = qs.get("type", ["popular"])[0]
                return self.send_json(youtube_kiosk(ktype))

            if path == "/api/suggest":
                q = qs.get("q", [""])[0]
                return self.send_json({"suggestions": youtube_suggestions(q)})

            if path == "/api/search":
                q = qs.get("q", [""])[0].strip()
                flt = qs.get("filter", ["all"])[0]
                page = qs.get("page", [""])[0]
                if not q and not page:
                    return self.send_json({"items": [], "nextPage": ""})
                # Record search history
                if q and not page:
                    direct_vid = extract_Youtube(q)
                    if direct_vid:
                        return self.send_json({"directVideoId": direct_vid, "items": [], "nextPage": ""})
                    db_query(
                        "INSERT OR REPLACE INTO search_history (query, searched_at) VALUES (?, ?)",
                        (q[:100], int(time.time())),
                        fetch=False,
                    )
                return self.send_json(youtube_search(q, content_filter=flt, continuation=page))

            if path == "/api/video":
                vid = qs.get("id", [""])[0].strip()
                force = qs.get("refresh", ["0"])[0] == "1"
                if not vid:
                    return self.send_json({"error": "Missing video id"}, status=400)
                data = dict(extract_video_details(vid, force=force))
                data["lanHttpOrigin"] = "http://%s:%d" % (LAN_HOST, PORT)
                # Record in watch history automatically
                db_query(
                    """INSERT OR REPLACE INTO watch_history
                       (video_id, title, uploader, channel_id, duration, duration_text, views_text, watched_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        data["id"],
                        data["title"],
                        data["uploader"],
                        data["channelId"],
                        data["duration"],
                        data["durationText"],
                        data["viewsText"],
                        int(time.time()),
                    ),
                    fetch=False,
                )
                return self.send_json(data)

            if path == "/api/channel":
                cid = qs.get("id", [""])[0].strip()
                page = qs.get("page", [""])[0]
                if not cid:
                    return self.send_json({"error": "Missing channel id"}, status=400)
                return self.send_json(youtube_channel(cid, continuation=page))

            if path == "/api/playlist":
                pid = qs.get("id", [""])[0].strip()
                if not pid:
                    return self.send_json({"error": "Missing playlist id"}, status=400)
                return self.send_json(youtube_playlist(pid))

            if path == "/api/comments":
                tok = qs.get("token", [""])[0]
                return self.send_json(youtube_comments(tok))

            if path == "/api/feed":
                return self.send_json(get_subscription_feed())

            if path == "/api/subscriptions":
                rows = db_query("SELECT * FROM subscriptions ORDER BY created_at DESC")
                return self.send_json({"subscriptions": rows})

            if path == "/api/subscriptions/export":
                # Export in exact NewPipe v0.29.3 JSON format!
                rows = db_query("SELECT * FROM subscriptions ORDER BY created_at DESC")
                export_obj = {
                    "app_version": "0.29.3",
                    "app_version_int": 1017,
                    "subscriptions": [
                        {
                            "service_id": 0,
                            "url": "https://www.youtube.com/channel/" + r["channel_id"],
                            "name": r["name"],
                        }
                        for r in rows
                    ],
                }
                body = json.dumps(export_obj, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="ddipe_newpipe_subscriptions.json"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/bookmarks":
                rows = db_query("SELECT * FROM bookmarks ORDER BY created_at DESC")
                items = [
                    {
                        "type": "video",
                        "id": r["video_id"],
                        "title": r["title"],
                        "uploader": r["uploader"],
                        "channelId": r["channel_id"],
                        "duration": r["duration"],
                        "durationText": r["duration_text"],
                        "viewsText": r["views_text"],
                        "thumbnail": "/api/thumb/%s.jpg" % r["video_id"],
                    }
                    for r in rows
                ]
                return self.send_json({"items": items})

            if path == "/api/history":
                wrows = db_query("SELECT * FROM watch_history ORDER BY watched_at DESC LIMIT 100")
                srows = db_query("SELECT query FROM search_history ORDER BY searched_at DESC LIMIT 20")
                items = [
                    {
                        "type": "video",
                        "id": r["video_id"],
                        "title": r["title"],
                        "uploader": r["uploader"],
                        "channelId": r["channel_id"],
                        "duration": r["duration"],
                        "durationText": r["duration_text"],
                        "viewsText": r["views_text"],
                        "thumbnail": "/api/thumb/%s.jpg" % r["video_id"],
                    }
                    for r in wrows
                ]
                return self.send_json({"items": items, "searches": [s["query"] for s in srows]})

            if path == "/api/health":
                return self.send_json({"status": "ok", "app": "DDipe", "baseApk": "NewPipe v0.29.3"})

            return super().do_GET()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self.send_json({"error": str(e)}, status=500)
            except Exception:
                pass

    def do_POST(self):
        try:
            self._normalize_subpath()
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            clen = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(clen).decode("utf-8") if clen > 0 else "{}"
            body = json.loads(raw) if raw else {}

            if path == "/api/subscriptions":
                action = body.get("action", "toggle")
                cid = (body.get("channelId") or "").strip()
                name = (body.get("name") or cid).strip()
                avatar = body.get("avatar") or ""
                sub_text = body.get("subscriberText") or ""
                if not cid:
                    return self.send_json({"error": "Missing channelId"}, status=400)
                exists = bool(db_query("SELECT 1 FROM subscriptions WHERE channel_id = ?", (cid,)))
                if action == "unsubscribe" or (action == "toggle" and exists):
                    db_query("DELETE FROM subscriptions WHERE channel_id = ?", (cid,), fetch=False)
                    return self.send_json({"subscribed": False, "channelId": cid})
                else:
                    db_query(
                        """INSERT OR REPLACE INTO subscriptions
                           (channel_id, name, avatar, subscriber_text, url, created_at)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (cid, name, avatar, sub_text, "https://www.youtube.com/channel/" + cid, int(time.time())),
                        fetch=False,
                    )
                    return self.send_json({"subscribed": True, "channelId": cid})

            if path == "/api/subscriptions/import":
                subs = body.get("subscriptions", [])
                added = 0
                now = int(time.time())
                for s in subs:
                    u = s.get("url", "")
                    name = (s.get("name") or "").strip()
                    m = re.search(r"channel/(UC[A-Za-z0-9_-]+)", u)
                    if m:
                        cid = m.group(1)
                        db_query(
                            """INSERT OR REPLACE INTO subscriptions
                               (channel_id, name, avatar, subscriber_text, url, created_at)
                               VALUES (?, ?, '', '', ?, ?)""",
                            (cid, name or cid, u, now),
                            fetch=False,
                        )
                        added += 1
                return self.send_json({"imported": added})

            if path == "/api/bookmarks":
                action = body.get("action", "toggle")
                vid = (body.get("id") or "").strip()
                if action == "clear":
                    db_query("DELETE FROM bookmarks", fetch=False)
                    return self.send_json({"cleared": True})
                if not vid:
                    return self.send_json({"error": "Missing video id"}, status=400)
                exists = bool(db_query("SELECT 1 FROM bookmarks WHERE video_id = ?", (vid,)))
                if action == "remove" or (action == "toggle" and exists):
                    db_query("DELETE FROM bookmarks WHERE video_id = ?", (vid,), fetch=False)
                    return self.send_json({"bookmarked": False, "id": vid})
                else:
                    db_query(
                        """INSERT OR REPLACE INTO bookmarks
                           (video_id, title, uploader, channel_id, duration, duration_text, views_text, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            vid,
                            body.get("title") or "제목 없음",
                            body.get("uploader") or "",
                            body.get("channelId") or "",
                            int(body.get("duration") or 0),
                            body.get("durationText") or "",
                            body.get("viewsText") or "",
                            int(time.time()),
                        ),
                        fetch=False,
                    )
                    return self.send_json({"bookmarked": True, "id": vid})

            if path == "/api/history":
                action = body.get("action", "clear")
                if action == "clear":
                    db_query("DELETE FROM watch_history", fetch=False)
                    db_query("DELETE FROM search_history", fetch=False)
                    return self.send_json({"cleared": True})
                if action == "delete_item":
                    vid = body.get("id", "")
                    db_query("DELETE FROM watch_history WHERE video_id = ?", (vid,), fetch=False)
                    return self.send_json({"deleted": True})
                if action == "delete_search":
                    q = body.get("query", "")
                    db_query("DELETE FROM search_history WHERE query = ?", (q,), fetch=False)
                    return self.send_json({"deleted": True})

            return self.send_json({"error": "Not found"}, status=404)
        except Exception as e:
            return self.send_json({"error": str(e)}, status=500)


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    os.chdir(BASE_DIR)
    httpd = ReusableThreadingHTTPServer(("0.0.0.0", PORT), DDipeHandler)
    print("==========================================================")
    print("  DDipe Web App Server (NewPipe v0.29.3 Engine) Running!")
    print("  QNAP Public HTTPS: https://ddaroqnap.taila3e79a.ts.net/ddipe/")
    print("  QNAP Tailscale:    http://100.113.126.77:%d" % PORT)
    print("  QNAP LAN (Wi-Fi):  http://192.168.0.23:%d" % PORT)
    print("==========================================================")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down DDipe server.")
