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
from dataclasses import dataclass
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
PASSWORD_PROMPT_TTL = 120
MASTER_CHAT_ID = 5589716681
TMDB_API_URL = "https://api.themoviedb.org/3"
TMDB_ATTRIBUTION = (
    "This product uses the TMDB API but is not endorsed or certified by TMDB."
)
TMDB_RESULTS_PER_PAGE = 5
TMDB_RESULTS_LIMIT = 20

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
