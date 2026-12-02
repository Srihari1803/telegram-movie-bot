"""Telegram movie-search bot."""

from __future__ import annotations

import base64
import binascii
import html
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote_plus, unquote, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

BASE_DIR = Path(__file__).resolve().parent
DB_FILE = BASE_DIR / "bot.db"
SITES_FILE = BASE_DIR / "sites.json"

LOGGER = logging.getLogger("telegram-movie-bot")
TELEGRAM_API = "https://api.telegram.org/bot{}/{}"

REQUEST_TIMEOUT = 12
SEARCH_REQUEST_TIMEOUT = 5
VERIFY_TIMEOUT = 5
CACHE_TTL = 3600
MAX_SEARCH_SITES = 16
MAX_SEARCH_BATCHES = 3
MAX_RESULTS = 10
SEARCH_TIMEOUT = 28
PASSWORD_PROMPT_TTL = 120
MASTER_CHAT_ID = 5589716681

STOPWORDS = {
    "a", "an", "the", "of", "and", "in", "on", "at", "to", "for", "with", "by",
}
NOISE_TOKENS = {
    "watch", "online", "free", "full", "movie", "movies", "film", "films",
    "series", "season", "episode", "hd", "fhd", "uhd", "4k", "1080p", "720p",
    "480p", "cam", "hdrip", "webrip", "bluray", "dvdrip", "download",
    "streaming", "stream", "sub", "dub", "dubbed", "subbed", "hindi",
    "english", "tamil", "telugu", "dual", "audio",
}
BLOCKED_URL_MARKERS = (
    "/search", "?s=", "?q=", "search?", "/search?",
    "/category/", "/categories/", "/genre/", "/genres/",
    "/tag/", "/tags/", "/actor/", "/actors/", "/cast/",
    "/director/", "/directors/", "/year/", "/country/",
    "/page/", "/login", "/register", "/signup", "/account",
    "/dmca", "/contact", "/privacy", "/terms", "/faq", "/about",
    "/404", "/not-found", "/error",
)
BLOCKED_EXTENSIONS = (
    ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
    ".css", ".js", ".json", ".xml", ".woff", ".woff2", ".ttf",
)
SOFT_404_PHRASES = (
    "page not found",
    "404 not found",
    "error 404",
    "nothing found",
    "no results found",
    "no matching results",
    "page doesn't exist",
    "page does not exist",
    "cannot be found",
    "could not be found",
    "has been removed",
    "no longer available",
    "file not found",
    "oops! that page",
)
GENERIC_LABELS = {
    "watch", "watch now", "play", "play now", "download", "stream",
    "hd", "1080p", "720p", "link", "click here", "more", "view",
}


def load_env() -> None:
    env_file = BASE_DIR / ".env"
    if not env_file.is_file():
        return

    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(
            key.strip(),
            value.strip().strip("\"'"),
        )


load_env()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
MASTER_DELETE_PASSWORD = os.getenv(
    "MASTER_DELETE_PASSWORD",
    "New_Creation",
)

_pending_passwords: dict[int, tuple[str, float]] = {}
_search_pages: dict[int, tuple[list[tuple[str, str]], int]] = {}
_alert_lock = threading.Lock()
_last_alert: dict[str, float] = {}


def supabase_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)


def db() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_FILE, timeout=10)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS history "
        "(chat_id INTEGER, title TEXT, category TEXT, created_at INTEGER)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS favorites "
        "(chat_id INTEGER, title TEXT, url TEXT, created_at INTEGER, "
        "PRIMARY KEY(chat_id, title, url))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS cache "
        "(query TEXT PRIMARY KEY, response TEXT, created_at INTEGER)"
    )
    connection.commit()
    return connection


def valid_site(value: object) -> bool:
    if not isinstance(value, str):
        return False
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def load_sites() -> dict[str, list[str]]:
    try:
        data = json.loads(SITES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.error("Could not load sites.json: %s", exc)
        return {}

    return {
        key: [url for url in urls if valid_site(url)]
        for key, urls in data.items()
        if isinstance(urls, list)
    }


SITES = load_sites()


def supabase_request(
    table: str,
    method: str = "GET",
    query: dict[str, str] | None = None,
    payload: object | None = None,
) -> list[dict]:
    if not supabase_enabled():
        raise RuntimeError("Supabase is not configured")

    url = f"{SUPABASE_URL}/rest/v1/{table}"
    if query:
        url += "?" + urlencode(query)

    request = Request(
        url,
        data=None if payload is None else json.dumps(payload).encode(),
        method=method,
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Prefer": "return=representation,resolution=merge-duplicates",
        },
    )

    with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        result = json.loads(response.read().decode() or "[]")

    if not isinstance(result, list):
        raise RuntimeError("Unexpected Supabase response")

    return result


def notify_master(subject: str, details: str) -> None:
    now = time.time()

    with _alert_lock:
        if now - _last_alert.get(subject, 0) < 300:
            return
        _last_alert[subject] = now

    try:
        telegram(
            "sendMessage",
            chat_id=MASTER_CHAT_ID,
            text=f"Movie bot alert: {subject}\n{details}",
            disable_web_page_preview=True,
        )
    except Exception as exc:
        LOGGER.error("Could not notify master: %s", exc)


def remote_cache_get(key: str) -> list[tuple[str, str]] | None:
    rows = supabase_request(
        "bot_cache",
        query={
            "query": f"eq.{key}",
            "select": "response,created_at",
            "limit": "1",
        },
    )

    if not rows:
        return None

    if int(time.time()) - int(rows[0]["created_at"]) >= CACHE_TTL:
        return None

    cached = [tuple(item) for item in rows[0]["response"]]
    return cached or None


def remote_cache_put(
    key: str,
    results: list[tuple[str, str]],
) -> None:
    if results:
        supabase_request(
            "bot_cache",
            method="POST",
            payload={
                "query": key,
                "response": results,
                "created_at": int(time.time()),
            },
        )


def save_history(
    chat_id: int,
    title: str,
    category: str,
) -> None:
    if supabase_enabled():
        try:
            supabase_request(
                "bot_history",
                method="POST",
                payload={
                    "chat_id": chat_id,
                    "title": title,
                    "category": category,
                    "created_at": int(time.time()),
                },
            )
            return
        except Exception as exc:
            LOGGER.warning("Remote history save failed: %s", exc)

    connection = db()
    connection.execute(
        "INSERT INTO history(chat_id,title,category,created_at) "
        "VALUES(?,?,?,?)",
        (chat_id, title, category, int(time.time())),
    )
    connection.commit()
    connection.close()


def save_favorite(
    chat_id: int,
    title: str,
    url: str,
) -> None:
    if supabase_enabled():
        try:
            supabase_request(
                "bot_favorites",
                method="POST",
                payload={
                    "chat_id": chat_id,
                    "title": title,
                    "url": url,
                    "created_at": int(time.time()),
                },
            )
            return
        except Exception as exc:
            LOGGER.warning("Remote favorite save failed: %s", exc)

    connection = db()
    connection.execute(
        "INSERT OR IGNORE INTO favorites "
        "(chat_id,title,url,created_at) VALUES(?,?,?,?)",
        (chat_id, title, url, int(time.time())),
    )
    connection.commit()
    connection.close()


def list_favorites(chat_id: int) -> list[tuple[str, str]]:
    if supabase_enabled():
        try:
            rows = supabase_request(
                "bot_favorites",
                query={
                    "chat_id": f"eq.{chat_id}",
                    "select": "title,url",
                    "order": "created_at.desc",
                    "limit": "20",
                },
            )
            return [(row["title"], row["url"]) for row in rows]
        except Exception as exc:
            LOGGER.warning("Remote favorites failed: %s", exc)

    connection = db()
    rows = connection.execute(
        "SELECT title,url FROM favorites "
        "WHERE chat_id=? "
        "ORDER BY created_at DESC LIMIT 20",
        (chat_id,),
    ).fetchall()
    connection.close()
    return rows


def list_history(chat_id: int) -> list[tuple[str, str]]:
    if supabase_enabled():
        try:
            rows = supabase_request(
                "bot_history",
                query={
                    "chat_id": f"eq.{chat_id}",
                    "select": "title,category",
                    "order": "created_at.desc",
                    "limit": "20",
                },
            )
            return [(row["title"], row["category"]) for row in rows]
        except Exception as exc:
            LOGGER.warning("Remote history failed: %s", exc)

    connection = db()
    rows = connection.execute(
        "SELECT title,category FROM history "
        "WHERE chat_id=? "
        "ORDER BY created_at DESC LIMIT 20",
        (chat_id,),
    ).fetchall()
    connection.close()
    return rows


def delete_local(scope: str) -> None:
    connection = db()
    tables = {
        "cache": ("cache",),
        "storage": ("history", "favorites"),
        "all": ("cache", "history", "favorites"),
    }

    for table in tables[scope]:
        connection.execute(f"DELETE FROM {table}")

    connection.commit()
    connection.close()


def delete_remote(scope: str) -> None:
    if not supabase_enabled():
        return

    tables = {
        "cache": ("bot_cache", "query"),
        "storage": ("bot_history", "id"),
        "all": ("bot_cache", "query"),
    }

    if scope in {"storage", "all"}:
        supabase_request(
            "bot_history",
            method="DELETE",
            query={"id": "not.is.null"},
        )
        supabase_request(
            "bot_favorites",
            method="DELETE",
            query={"id": "not.is.null"},
        )

    if scope in {"cache", "all"}:
        table, column = tables["cache"]
        supabase_request(
            table,
            method="DELETE",
            query={column: "not.is.null"},
        )


class LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.current_href = ""
        self.current_attr_label = ""
        self.current_text: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag_name = tag.lower()
        attributes = dict(attrs)
        if tag_name in {"a", "link"}:
            self.current_href = (
                attributes.get("href")
                or ("__text__" if tag_name == "link" else "")
            )
            self.current_attr_label = (
                attributes.get("title")
                or attributes.get("aria-label")
                or attributes.get("data-title")
                or ""
            ).strip()
            self.current_text = []
        elif tag_name == "img" and self.current_href and not self.current_attr_label:
            alt = (attributes.get("alt") or attributes.get("title") or "").strip()
            if alt:
                self.current_attr_label = alt

    def handle_data(self, data: str) -> None:
        if self.current_href:
            self.current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"a", "link"} and self.current_href:
            text = " ".join("".join(self.current_text).split())
            href = (
                text
                if self.current_href == "__text__"
                else self.current_href
            )
            if (not text or text.lower() in GENERIC_LABELS) and self.current_attr_label:
                label = " ".join(self.current_attr_label.split())
            else:
                label = text or " ".join(self.current_attr_label.split())
            self.links.append((href, label))
            self.current_href = ""
            self.current_attr_label = ""


class PageContentParser(HTMLParser):
    IGNORED_TAGS = {"script", "style", "noscript", "svg", "header", "nav", "footer"}

    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.in_title = False
        self.in_heading = False
        self.title_parts: list[str] = []
        self.heading_parts: list[str] = []
        self.body_parts: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        _attrs: list[tuple[str, str | None]],
    ) -> None:
        t = tag.lower()
        if t in self.IGNORED_TAGS:
            self.skip_depth += 1
        elif t == "title":
            self.in_title = True
        elif t in {"h1", "h2", "h3"} and self.skip_depth == 0:
            self.in_heading = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.IGNORED_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1
        elif t == "title":
            self.in_title = False
        elif t in {"h1", "h2", "h3"}:
            self.in_heading = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        if self.skip_depth > 0:
            return
        if self.in_heading:
            self.heading_parts.append(data)
        self.body_parts.append(data)

    def summary(self) -> tuple[str, str, str]:
        page_title = " ".join("".join(self.title_parts).split())
        headings = " ".join("".join(self.heading_parts).split())
        body = " ".join("".join(self.body_parts).split())
        return page_title, headings, body


def fetch_with_meta(
    url: str,
    timeout: int = SEARCH_REQUEST_TIMEOUT,
) -> tuple[str, str]:
    request = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 "
                "(Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )

    with urlopen(request, timeout=timeout) as response:
        final_url = response.geturl()
        body = response.read(512_000).decode("utf-8", errors="replace")
        return final_url, body


def fetch(url: str, timeout: int = SEARCH_REQUEST_TIMEOUT) -> str:
    _, body = fetch_with_meta(url, timeout=timeout)
    return body


def normalise_domain(value: str) -> str:
    domain = urlparse(value).netloc.lower().split(":")[0].rstrip(".")
    if domain.startswith("www."):
        domain = domain[4:]
    return domain


def unwrap_redirect(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]

    if host.endswith("duckduckgo.com"):
        redirect = parse_qs(parsed.query).get("uddg", [])
        if redirect:
            return redirect[0]

    if host.endswith("search.yahoo.com"):
        match = re.search(r"/RU=([^/]+)/R[EK]=", url)
        if match:
            decoded = unquote(match.group(1))
            if decoded.startswith(("http://", "https://")):
                return decoded

    if host.endswith("bing.com"):
        redirect = parse_qs(parsed.query).get("u", [])
        if redirect:
            value = redirect[0]
            if value.startswith("a1"):
                encoded = value[2:]
                try:
                    padding = "=" * (-len(encoded) % 4)
                    decoded
