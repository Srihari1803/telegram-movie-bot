cat << 'EOF' > /home/hari/telegram-movie-bot/bot.py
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
                    "chat_id": chat_
